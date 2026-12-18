"""TDD tests for authoritative Tier-1 declared workflow provenance over ambient
Bash-hook noise, and reconciliation of clean read-only / matches-run-covered
`script-unreadable` skips out of Stop `LINEAGE GAP` warnings.

All negative controls enforce the Tier-1 soundness contract:
- Direct edits matching current disk bytes (or unhashed), undeclared sole
  scripts, execution-bound workflow file drift, and drifted declared outputs /
  inputs / params still return `contradiction`.
- `declared-at-export`-only records, corrupt `.living/log/declared-steps/`,
  malformed step/dir metadata, wrong-Snakefile joins, and non-DVC gaps still
  return `unverified`.
- Non-`script-unreadable` skips, overlapping/capped/racy/incomplete observations,
  deletions, uncovered writes, and `at-export`-only coverage still emit
  `LINEAGE GAP:`.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
sys.path.insert(0, str(HERE))

import claim_ledger as cl  # noqa: E402
import claim_provenance_verifier as cpv  # noqa: E402
import export_declared_steps as eds  # noqa: E402
import extract_data_lineage as edl  # noqa: E402
import io_observer as io  # noqa: E402
import lineage_index as li  # noqa: E402


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_file(repo: Path, rel: str, content: str) -> tuple[Path, str]:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p, _sha_text(content)


def _make_obs(
    repo: Path,
    call: str,
    *,
    created: list[tuple[str, str | None]] | None = None,
    modified: list[tuple[str, str | None]] | None = None,
    edited: list[tuple[str, str | None]] | None = None,
    deleted: list[str] | None = None,
    pre: int = 1,
    post: int | None = 2,
    status: str = "no-known-overlap",
    tool: str = "Bash",
    outcome: str = "success",
    bash_exit: int | None = 0,
    overlapping: list[dict] | None = None,
    host: str = "claude",
    session: str = "s1",
    capped: bool = False,
    racy_unknown: list[str] | None = None,
    coverage_changed: list[str] | None = None,
    scope: dict | None = None,
    journal: dict | None = ...,
) -> dict:
    def _entries(pairs: list[tuple[str, str | None]] | None) -> list[dict]:
        out = []
        for path, digest in pairs or []:
            after: dict = {
                "sha256": digest,
                "hash_status": "hashed" if digest else "pending",
                "hash_origin": "observed" if digest else None,
            }
            disk_p = repo / path
            if digest and disk_p.is_file() and not disk_p.is_symlink():
                ident = io.identity_of(disk_p.lstat())
                after["identity"] = {
                    "dev": ident.dev, "ino": ident.ino, "size": ident.size,
                    "mtime_ns": ident.mtime_ns, "ctime_ns": ident.ctime_ns,
                }
            out.append({"path": path, "after": after})
        return out

    created_entries = _entries(created)
    modified_entries = _entries(modified)
    deleted_entries = [{"path": p, "after": None} for p in (deleted or [])]
    changes: dict = {
        "created": created_entries,
        "modified": modified_entries,
        "edited": _entries(edited),
        "deleted": deleted_entries,
        "rewritten": [],
        "rename_candidates": [],
        "counts": {
            "created": len(created_entries),
            "modified": len(modified_entries),
            "deleted": len(deleted_entries),
        },
        "capped": capped,
    }
    if racy_unknown:
        changes["racy_unknown"] = list(racy_unknown)
    if coverage_changed:
        changes["coverage_changed"] = list(coverage_changed)
    j_val = {"id": "jid-1", "pre_seq": pre, "post_seq": post, "expired": False} if journal is ... else journal
    rec: dict = {
        "kind": "observation",
        "version": 2,
        "observation_id": f"{host}:{call}",
        "host": host,
        "host_session_id": session,
        "tool": tool,
        "outcome": outcome,
        "status": "edit" if tool != "Bash" and status == "no-known-overlap" else status,
        "observed_at": "2026-12-17T12:00:00Z",
        "overlapping": overlapping or [],
        "scope": scope if scope is not None else {"entries": 1, "unwatched": [], "walk_ms": [1, 1]},
        "changes": changes,
        "journal": j_val,
        "repo_root": os.path.realpath(repo),
    }
    if tool == "Bash":
        rec["bash_exit"] = bash_exit
    return rec


def _write_store(repo: Path, observations: list[dict], *, host: str = "claude", session: str = "s1") -> None:
    obs_path = io.observations_path(repo / ".mycelium", host, session)
    obs_path.parent.mkdir(parents=True, exist_ok=True)
    with obs_path.open("w", encoding="utf-8") as handle:
        for obs in observations:
            handle.write(json.dumps(obs) + "\n")
    j_path = io.journal_path(repo / ".mycelium")
    j_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for obs in observations:
        j = obs.get("journal")
        if not isinstance(j, dict):
            continue
        call = str(obs["observation_id"]).split(":", 1)[1]
        bg = obs.get("status") == "background"
        lines.append(json.dumps({
            "seq": j["pre_seq"], "ev": "pre", "call": call,
            "host": obs["host"], "session": obs["host_session_id"],
            "tool": obs["tool"], "background": bg, "wall_ns": 1000, "jid": j["id"],
        }))
        if j.get("post_seq") is not None:
            lines.append(json.dumps({
                "seq": j["post_seq"], "ev": "launch" if bg else "post", "call": call,
                "host": obs["host"], "session": obs["host_session_id"],
                "tool": obs["tool"], "background": bg, "observe": True, "wall_ns": 2000, "jid": j["id"],
            }))
    if lines:
        j_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_declared_record(
    repo: Path, steps: list[dict], *, tool: str = "dvc", source: str = "dvc.yaml"
) -> None:
    p = repo / eds.record_path(tool, source)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(eds._render(tool, source, steps), encoding="utf-8")


def _declared_file(path: str, content: str, hash_status: str = "matches-run") -> dict:
    return {
        "path": path,
        "sha256": _sha_text(content),
        "hash_status": hash_status,
    }


def _write_manifest(repo: Path, name: str, *, actions: list[dict], session: str = "s1") -> Path:
    p = repo / ".living" / "log" / "data-lineage" / f"{name}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    enriched = [
        {"host_session_id": session, **act} if "host_session_id" not in act else act
        for act in actions
    ]
    p.write_text(json.dumps({"actions": enriched}), encoding="utf-8")
    return p


def _declared_step(
    *,
    step_id: str = "dvc:dvc.yaml:build",
    inputs: list[dict],
    outputs: list[dict],
    workflow_file: str = "dvc.yaml",
    step_name: str = "build",
    step: str | None = None,
    tool: str = "dvc",
) -> dict:
    return {
        "step_id": step_id,
        "tool": tool,
        "workflow_file": workflow_file,
        "step": step if step is not None else step_name,
        "inputs": inputs,
        "outputs": outputs,
        "params": {},
    }


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    (r / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (r / ".living" / "log" / "declared-steps").mkdir(parents=True)
    (r / ".mycelium").mkdir()
    (r / ".living" / "workflow.json").write_text(
        json.dumps({"workflow": {"tool": "dvc"}}), encoding="utf-8"
    )
    return r


# ---------------------------------------------------------------------------
# Part 1: claim_provenance_verifier — prefer standalone declared-tool-verified
# ---------------------------------------------------------------------------


def test_overlapping_unjoined_observed_write_verifies_via_standalone_declared_tool_verified(
    repo: Path,
) -> None:
    """When an observed write has attribution='shared' (overlap) and no joined
    declared step (e.g., wrapper/unmodeled runner), a matching standalone
    `declared-tool-verified` record with clean inputs verifies the table."""
    _, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    _write_file(repo, "scripts/build.py", "print('ok')\n")
    _write_file(repo, "dvc.yaml", "stages:\n  build:\n    cmd: python scripts/build.py\n")

    _write_store(repo, [
        _make_obs(
            repo, "c_run", created=[("out/result.csv", out_sha)], pre=1, post=4,
            status="overlap",
            overlapping=[{"call": "c_other", "host": "claude", "session": "s1", "background": False}],
        ),
        _make_obs(
            repo, "c_other", pre=2, post=3, status="overlap",
            overlapping=[{"call": "c_run", "host": "claude", "session": "s1", "background": False}],
        ),
    ])
    _write_declared_record(repo, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Overlapping unjoined DVC", scripts=["scripts/build.py"], tables=["out/result.csv"])
    ])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"


def test_multiple_unordered_matching_observed_writes_verify_via_standalone_declared_tool_verified(
    repo: Path,
) -> None:
    """When two overlapping observed writes both produced identical matching bytes
    (`multiple_current_writes`), a clean standalone `declared-tool-verified` step verifies."""
    _, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    _write_file(repo, "scripts/build.py", "print('ok')\n")

    _write_store(repo, [
        _make_obs(
            repo, "c1", created=[("out/result.csv", out_sha)], pre=1, post=4,
            status="overlap",
            overlapping=[{"call": "c2", "host": "claude", "session": "s1", "background": False}],
        ),
        _make_obs(
            repo, "c2", modified=[("out/result.csv", out_sha)], pre=2, post=3,
            status="overlap",
            overlapping=[{"call": "c1", "host": "claude", "session": "s1", "background": False}],
        ),
    ])
    _write_declared_record(repo, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Two matching observed writes + DVC", scripts=["scripts/build.py"], tables=["out/result.csv"])
    ])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"


def test_sole_unattributed_bash_write_verifies_via_standalone_declared_tool_verified(
    repo: Path,
) -> None:
    """When a sole observed Bash write has no linked manifest script event
    (e.g., `make all` or unconsolidated session), a matching clean
    `declared-tool-verified` step verifies the table."""
    _, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    _write_file(repo, "scripts/build.py", "print('ok')\n")

    _write_store(repo, [
        _make_obs(repo, "c_make", created=[("out/result.csv", out_sha)], pre=1, post=2),
    ])
    _write_declared_record(repo, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Unattributed Bash + DVC", scripts=["scripts/build.py"], tables=["out/result.csv"])
    ])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"


def test_tier1_declared_tool_verified_is_authoritative_over_ambient_hook_noise(
    tmp_path: Path,
) -> None:
    """Tier-1 Authoritative Declared Provenance contract:
    When a table matches a valid, transitive-chain-verified `declared-tool-verified`
    DVC/Snakemake step (with no contradictions and no matching direct Edit/Write),
    ambient Bash-hook noise MUST NOT veto certification:
    1. Solo `dvc repro` with a linked non-script CLI manifest event (`script=None`, C13 bug).
    2. Earlier unordered observed draft writes with different bytes or deletions (DA C1-C4).
    3. Matching observed Bash call tagged `background`, failed exit, or incomplete journal (OBC C1-C3).
    4. Compound shell wrapper (`dvc repro && export_declared_steps.py`).
    5. Corrupt unrelated `.living/log/data-lineage/*.json` manifest while declared-steps are intact.
    6. Out-of-hook terminal `dvc repro` after an earlier complete observed write of old bytes.
    7. Earlier direct Edit with DIFFERENT bytes superseded on disk by a clean DVC run.
    """

    def _fresh(name: str) -> Path:
        r = tmp_path / name
        r.mkdir()
        (r / ".living" / "log" / "data-lineage").mkdir(parents=True)
        (r / ".living" / "log" / "declared-steps").mkdir(parents=True)
        (r / ".mycelium").mkdir()
        return r

    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Tier-1 authoritative", scripts=["scripts/build.py"], tables=["out/result.csv"])
    ])

    # 1. Solo `dvc repro` with linked non-script CLI manifest event (memory-capacity-pilot C13!)
    r1 = _fresh("solo_dvc_cli_event")
    _, out_sha = _write_file(r1, "out/result.csv", "a,b\n1,2\n")
    _write_file(r1, "scripts/build.py", "print('ok')\n")
    _write_store(r1, [_make_obs(r1, "c_dvc_solo", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    (r1 / ".living" / "log" / "data-lineage" / "m1.json").write_text(
        json.dumps({
            "schema": "mycelium.data_lineage.v1",
            "session_id": "m1",
            "repo_root": str(r1),
            "actions": [{
                "ts": "2026-12-17T12:00:00Z",
                "event_id": "ev_dvc_solo",
                "host": "claude",
                "host_session_id": "s1",
                "repo_root": str(r1),
                "bash_cmd": ".venv/bin/dvc repro --force build",
                "script": None,
                "script_sha256": None,
                "observation_id": "claude:c_dvc_solo",
                "inputs": [],
                "outputs": [{"path": str(r1 / "out/result.csv"), "rel_path": "out/result.csv", "sha256": out_sha}],
            }],
            "data_commands": [],
            "skipped": [],
            "observations": [],
            "summary": {},
        }),
        encoding="utf-8",
    )
    _write_declared_record(r1, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res1 = cpv.verify_ledger_provenance(ledger, r1, default_mode="strict")["claims"]["C1"]
    assert res1["status"] == "verified", res1
    assert res1["tables"][0]["code"] == "declared_tool_verified"

    # 2. Earlier unordered draft writes with different bytes + deletion (disease-anticorrelation C1-C4!)
    r2 = _fresh("earlier_draft_and_delete")
    _, out_sha = _write_file(r2, "out/result.csv", "a,b\n1,2\n")
    _write_file(r2, "scripts/build.py", "print('ok')\n")
    _write_store(r2, [
        _make_obs(r2, "c_del", deleted=["out/result.csv"], pre=1, post=4, status="overlap",
                  overlapping=[{"call": "c_run", "host": "claude", "session": "s1", "background": False}]),
        _make_obs(r2, "c_draft", created=[("out/result.csv", _sha_text("DRAFT\n"))], pre=2, post=5, status="overlap",
                  overlapping=[{"call": "c_run", "host": "claude", "session": "s1", "background": False}]),
        _make_obs(r2, "c_run", modified=[("out/result.csv", out_sha)], pre=3, post=6, status="overlap",
                  overlapping=[{"call": "c_del", "host": "claude", "session": "s1", "background": False}]),
    ])
    _write_declared_record(r2, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res2 = cpv.verify_ledger_provenance(ledger, r2, default_mode="strict")["claims"]["C1"]
    assert res2["status"] == "verified", res2
    assert res2["tables"][0]["code"] == "declared_tool_verified"

    # 3. False-background / failed-exit / incomplete-journal observed Bash call (OBC C1-C3!)
    for label, obs_kwargs in (
        ("background", {"status": "background", "post": None}),
        ("nonzero_exit", {"outcome": "failure", "bash_exit": 1}),
        ("incomplete_journal", {"journal": {"id": "jid-1", "post_seq": 2, "expired": False}}),
    ):
        r3 = _fresh(f"hook_noise_{label}")
        _, out_sha = _write_file(r3, "out/result.csv", "a,b\n1,2\n")
        _write_file(r3, "scripts/build.py", "print('ok')\n")
        obs3 = _make_obs(r3, "c_noise", created=[("out/result.csv", out_sha)], pre=1, **obs_kwargs)
        obs_p = io.observations_path(r3 / ".mycelium", "claude", "s1")
        obs_p.parent.mkdir(parents=True, exist_ok=True)
        obs_p.write_text(json.dumps(obs3) + "\n", encoding="utf-8")
        _write_declared_record(r3, [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
            )
        ])
        res3 = cpv.verify_ledger_provenance(ledger, r3, default_mode="strict")["claims"]["C1"]
        assert res3["status"] == "verified", (label, res3)
        assert res3["tables"][0]["code"] == "declared_tool_verified"

    # 4. Compound shell wrapper (`dvc repro && export_declared_steps.py`)
    r4 = _fresh("compound_dvc_export")
    _, out_sha = _write_file(r4, "out/result.csv", "a,b\n1,2\n")
    _write_file(r4, "scripts/build.py", "print('ok')\n")
    _write_file(r4, "dvc.yaml", "stages:\n  build:\n    cmd: python scripts/build.py\n")
    _write_store(r4, [_make_obs(r4, "c_comp", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    (r4 / ".living" / "log" / "data-lineage" / "m4.json").write_text(
        json.dumps({
            "schema": "mycelium.data_lineage.v1",
            "session_id": "m4",
            "repo_root": str(r4),
            "actions": [{
                "ts": "2026-12-17T12:00:00Z",
                "event_id": "ev_comp",
                "host": "claude",
                "host_session_id": "s1",
                "repo_root": str(r4),
                "bash_cmd": "dvc repro dvc.yaml && python export_declared_steps.py dvc",
                "script": str(r4 / "dvc.yaml"),
                "script_sha256": None,
                "observation_id": "claude:c_comp",
                "inputs": [],
                "outputs": [{"path": str(r4 / "out/result.csv"), "rel_path": "out/result.csv", "sha256": out_sha}],
            }],
            "data_commands": [],
            "skipped": [],
            "observations": [],
            "summary": {},
        }),
        encoding="utf-8",
    )
    _write_declared_record(r4, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res4 = cpv.verify_ledger_provenance(ledger, r4, default_mode="strict")["claims"]["C1"]
    assert res4["status"] == "verified", res4
    assert res4["tables"][0]["code"] == "declared_tool_verified"

    # 5. Corrupt unrelated data-lineage manifest while declared-steps are intact
    r5 = _fresh("corrupt_lineage_manifest_ok_for_tier1")
    _, out_sha = _write_file(r5, "out/result.csv", "a,b\n1,2\n")
    _write_file(r5, "scripts/build.py", "print('ok')\n")
    _write_store(r5, [_make_obs(r5, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_file(r5, ".living/log/data-lineage/broken.json", "{not json")
    _write_declared_record(r5, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res5 = cpv.verify_ledger_provenance(ledger, r5, default_mode="strict")["claims"]["C1"]
    assert res5["status"] == "verified", res5
    assert res5["tables"][0]["code"] == "declared_tool_verified"

    # 6. Out-of-hook terminal `dvc repro` after earlier complete observed write of old bytes
    r6 = _fresh("terminal_dvc_after_observed")
    _, old_sha = _write_file(r6, "out/result.csv", "OLD\n")
    _write_file(r6, "scripts/build.py", "print('ok')\n")
    _write_store(r6, [_make_obs(r6, "c_old", created=[("out/result.csv", old_sha)], pre=1, post=2)])
    # User runs `dvc repro` in their own terminal outside hooks, updating disk + declared-steps:
    _, new_sha = _write_file(r6, "out/result.csv", "NEW\n")
    _write_declared_record(r6, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "NEW\n", "matches-run")],
        )
    ])
    res6 = cpv.verify_ledger_provenance(ledger, r6, default_mode="strict")["claims"]["C1"]
    assert res6["status"] == "verified", res6
    assert res6["tables"][0]["code"] == "declared_tool_verified"

    # 7. Earlier direct Edit of DIFFERENT bytes superseded on disk by a clean DVC run
    r7 = _fresh("old_edit_replaced_by_dvc")
    _, old_edit_sha = _write_file(r7, "out/result.csv", "BAD_EDIT\n")
    _write_file(r7, "scripts/build.py", "print('ok')\n")
    _write_store(r7, [_make_obs(r7, "c_edit_old", edited=[("out/result.csv", old_edit_sha)], pre=1, post=2, tool="Edit")])
    _write_file(r7, "out/result.csv", "CLEAN_DVC\n")
    _write_declared_record(r7, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "CLEAN_DVC\n", "matches-run")],
        )
    ])
    res7 = cpv.verify_ledger_provenance(ledger, r7, default_mode="strict")["claims"]["C1"]
    assert res7["status"] == "verified", res7
    assert res7["tables"][0]["code"] == "declared_tool_verified"


def test_standalone_declared_fallback_fails_closed_on_direct_edit_at_export_drift_and_declared_errors(
    tmp_path: Path,
) -> None:
    """All Tier-1 declared-side and direct-edit soundness controls MUST hold."""

    def _fresh(name: str) -> Path:
        r = tmp_path / name
        r.mkdir()
        (r / ".living" / "log" / "data-lineage").mkdir(parents=True)
        (r / ".living" / "log" / "declared-steps").mkdir(parents=True)
        (r / ".mycelium").mkdir()
        return r

    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Soundness guard", scripts=["scripts/build.py"], tables=["out/result.csv"])
    ])

    # 1. Direct Edit tool write matching disk bytes (sole OR under overlap/gap) -> MUST stay contradiction!
    r1 = _fresh("direct_edit")
    _, out_sha = _write_file(r1, "out/result.csv", "a,b\n1,2\n")
    _write_file(r1, "scripts/build.py", "print('ok')\n")
    _write_store(r1, [_make_obs(r1, "c_edit", edited=[("out/result.csv", out_sha)], pre=1, post=2, tool="Edit")])
    _write_declared_record(r1, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res1 = cpv.verify_ledger_provenance(ledger, r1, default_mode="strict")["claims"]["C1"]
    assert res1["status"] == "contradiction", res1
    assert res1["contradictions"][0]["code"] == "table_written_by_direct_edit"

    # 1b. Non-superseded unhashed direct Edit (`sha256=None`) -> MUST also stay contradiction!
    r1b = _fresh("direct_edit_unhashed")
    _write_file(r1b, "out/result.csv", "a,b\n1,2\n")
    _write_file(r1b, "scripts/build.py", "print('ok')\n")
    _write_store(r1b, [_make_obs(r1b, "c_edit_u", edited=[("out/result.csv", None)], pre=1, post=2, tool="Edit")])
    _write_declared_record(r1b, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res1b = cpv.verify_ledger_provenance(ledger, r1b, default_mode="strict")["claims"]["C1"]
    assert res1b["status"] == "contradiction", res1b
    assert res1b["contradictions"][0]["code"] == "table_written_by_direct_edit"

    # 4. declared-at-export only (not matches-run) -> MUST stay unverified!
    r4 = _fresh("at_export")
    _, out_sha = _write_file(r4, "out/result.csv", "a,b\n1,2\n")
    _write_file(r4, "scripts/build.py", "print('ok')\n")
    _write_store(r4, [_make_obs(r4, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r4, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "at-export")],
        )
    ])
    res4 = cpv.verify_ledger_provenance(ledger, r4, default_mode="strict")["claims"]["C1"]
    assert res4["status"] == "unverified", res4

    # 5. Drifted declared input -> MUST return contradiction!
    r5 = _fresh("drifted_input")
    _, out_sha = _write_file(r5, "out/result.csv", "a,b\n1,2\n")
    _write_file(r5, "scripts/build.py", "print('CHANGED')\n")
    _write_store(r5, [_make_obs(r5, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r5, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res5 = cpv.verify_ledger_provenance(ledger, r5, default_mode="strict")["claims"]["C1"]
    assert res5["status"] == "contradiction", res5
    assert res5["contradictions"][0]["code"] == "declared_input_drifted"

    # 6. Corrupt declared-step JSON (`has_declared_gap`) -> MUST stay unverified!
    r6 = _fresh("corrupt_declared")
    _, out_sha = _write_file(r6, "out/result.csv", "a,b\n1,2\n")
    _write_file(r6, "scripts/build.py", "print('ok')\n")
    _write_store(r6, [_make_obs(r6, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r6, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    _write_file(r6, ".living/log/declared-steps/dvc/broken.json", "{not json")
    res6 = cpv.verify_ledger_provenance(ledger, r6, default_mode="strict")["claims"]["C1"]
    assert res6["status"] == "unverified", res6

    # 7. Background matching observed write + DRIFTED declared input MUST STILL return contradiction!
    r7 = _fresh("bg_with_drift")
    _, out_sha = _write_file(r7, "out/result.csv", "a,b\n1,2\n")
    _write_file(r7, "scripts/build.py", "print('DRIFTED')\n")
    _write_store(r7, [_make_obs(r7, "c_bg", created=[("out/result.csv", out_sha)], pre=1, post=2, status="background")])
    _write_declared_record(r7, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res7 = cpv.verify_ledger_provenance(ledger, r7, default_mode="strict")["claims"]["C1"]
    assert res7["status"] == "contradiction", res7
    assert res7["contradictions"][0]["code"] == "declared_input_drifted"

    # 9. Malformed declared step missing step-level `tool` (while dvc.lock is empty) MUST stay unverified!
    r9 = _fresh("malformed_step_meta")
    _, out_sha = _write_file(r9, "out/result.csv", "a,b\n1,2\n")
    _write_file(r9, "scripts/build.py", "print('ok')\n")
    _write_file(r9, "dvc.lock", "stages: {}\n")
    _write_store(r9, [_make_obs(r9, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r9, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    decl_path = r9 / eds.record_path("dvc", "dvc.yaml")
    raw_doc = json.loads(decl_path.read_text(encoding="utf-8"))
    raw_doc["steps"][0].pop("tool")
    decl_path.write_text(json.dumps(raw_doc), encoding="utf-8")
    res9 = cpv.verify_ledger_provenance(ledger, r9, default_mode="strict")["claims"]["C1"]
    assert res9["status"] == "unverified", res9

    # 12. Conflicting step tool ("snakemake" inside DVC record) with empty dvc.lock MUST stay unverified!
    r12 = _fresh("conflicting_step_tool")
    _, out_sha = _write_file(r12, "out/result.csv", "a,b\n1,2\n")
    _write_file(r12, "scripts/build.py", "print('ok')\n")
    _write_file(r12, "dvc.lock", "stages: {}\n")
    _write_store(r12, [_make_obs(r12, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r12, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    decl_path12 = r12 / eds.record_path("dvc", "dvc.yaml")
    raw_doc12 = json.loads(decl_path12.read_text(encoding="utf-8"))
    raw_doc12["steps"][0]["tool"] = "snakemake"
    decl_path12.write_text(json.dumps(raw_doc12), encoding="utf-8")
    res12 = cpv.verify_ledger_provenance(ledger, r12, default_mode="strict")["claims"]["C1"]
    assert res12["status"] == "unverified", res12

    # 13. Drifted declared input MUST still return contradiction even when
    #     single-event script evaluation ran (lacking script digest)!
    r13 = _fresh("drift_with_script_event")
    _, out_sha = _write_file(r13, "out/result.csv", "a,b\n1,2\n")
    _write_file(r13, "scripts/build.py", "print('DRIFTED')\n")
    _write_store(r13, [_make_obs(r13, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    manifest13 = {
        "schema": "mycelium.data_lineage.v1",
        "session_id": "m13",
        "repo_root": str(r13),
        "actions": [{
            "ts": "2026-12-17T12:00:00Z",
            "event_id": "ev13",
            "host": "claude",
            "host_session_id": "s1",
            "repo_root": str(r13),
            "bash_cmd": "python3 scripts/build.py",
            "script": str(r13 / "scripts/build.py"),
            "script_sha256": None,
            "observation_id": "claude:c1",
            "inputs": [],
            "outputs": [{"path": str(r13 / "out/result.csv"), "rel_path": "out/result.csv", "sha256": out_sha}],
        }],
        "data_commands": [],
        "skipped": [],
        "observations": [],
        "summary": {},
    }
    (r13 / ".living" / "log" / "data-lineage" / "m13.json").write_text(
        json.dumps(manifest13), encoding="utf-8"
    )
    _write_declared_record(r13, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res13 = cpv.verify_ledger_provenance(ledger, r13, default_mode="strict")["claims"]["C1"]
    assert res13["status"] == "contradiction", res13
    assert any(c["code"] == "declared_input_drifted" for c in res13["contradictions"]), res13

    # 15. Upstream step tool mismatch ("snakemake" inside DVC record) when
    #     downstream `build` is valid in dvc.lock but upstream `prep` is absent MUST stay unverified!
    r15 = _fresh("upstream_tool_mismatch")
    _, raw_sha = _write_file(r15, "data/raw.csv", "x\n1\n")
    mid_p, mid_sha = _write_file(r15, "work/mid.csv", "y\n2\n")
    out_p, out_sha = _write_file(r15, "out/result.csv", "a,b\n1,2\n")
    bld_p, _ = _write_file(r15, "scripts/build.py", "print('ok')\n")
    mid_md5 = hashlib.md5(mid_p.read_bytes()).hexdigest()
    out_md5 = hashlib.md5(out_p.read_bytes()).hexdigest()
    bld_md5 = hashlib.md5(bld_p.read_bytes()).hexdigest()
    _write_file(
        r15,
        "dvc.lock",
        f"schema: '2.0'\nstages:\n  build:\n    cmd: python scripts/build.py\n"
        f"    deps:\n    - path: scripts/build.py\n      md5: {bld_md5}\n"
        f"    - path: work/mid.csv\n      md5: {mid_md5}\n"
        f"    outs:\n    - path: out/result.csv\n      md5: {out_md5}\n",
    )
    _write_store(r15, [_make_obs(r15, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r15, [
        _declared_step(
            step_id="dvc:dvc.yaml:prep",
            step_name="prep",
            inputs=[_declared_file("data/raw.csv", "x\n1\n", "matches-run")],
            outputs=[_declared_file("work/mid.csv", "y\n2\n", "matches-run")],
        ),
        _declared_step(
            step_id="dvc:dvc.yaml:build",
            step_name="build",
            inputs=[
                {**_declared_file("scripts/build.py", "print('ok')\n", "matches-run"), "tool_hash": {"md5": bld_md5}},
                {**_declared_file("work/mid.csv", "y\n2\n", "matches-run"), "tool_hash": {"md5": mid_md5}},
            ],
            outputs=[{**_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run"), "tool_hash": {"md5": out_md5}}],
        ),
    ])
    decl_path15 = r15 / eds.record_path("dvc", "dvc.yaml")
    raw_doc15 = json.loads(decl_path15.read_text(encoding="utf-8"))
    raw_doc15["steps"][0]["tool"] = "snakemake"  # upstream step mutated!
    decl_path15.write_text(json.dumps(raw_doc15), encoding="utf-8")
    res15 = cpv.verify_ledger_provenance(ledger, r15, default_mode="strict")["claims"]["C1"]
    assert res15["status"] == "unverified", res15

    # 18. Standalone DVC directory output verification (with no dvc.lock) MUST
    #     validate parent `.dir` cryptographic digest (valid -> verified; wrong parent digest
    #     or incomplete member list or stale member MD5 -> unverified).
    ledger_dir = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Dir member check", scripts=["scripts/build.py"], tables=["out/dir/a.csv"])
    ])
    for mode, expected in (
        ("valid", "verified"),
        ("wrong_parent_md5", "unverified"),
        ("incomplete_members", "unverified"),
        ("stale_member_md5", "unverified"),
    ):
        rd = _fresh(f"dir_member_{mode}")
        a_p, a_sha = _write_file(rd, "out/dir/a.csv", "a,1\n")
        b_p, b_sha = _write_file(rd, "out/dir/b.csv", "b,2\n")
        _write_file(rd, "scripts/build.py", "print('ok')\n")
        a_md5 = hashlib.md5(a_p.read_bytes()).hexdigest()
        b_md5 = hashlib.md5(b_p.read_bytes()).hexdigest()
        if mode == "stale_member_md5":
            # Overwrite disk bytes & update member sha256, keeping original member md5 + valid parent .dir!
            a_p, a_sha = _write_file(rd, "out/dir/a.csv", "a,TAMPERED\n")
        full_dir_md5 = (
            hashlib.md5(
                json.dumps(
                    [
                        {"md5": a_md5, "relpath": "a.csv"},
                        {"md5": b_md5, "relpath": "b.csv"},
                    ],
                    sort_keys=True,
                ).encode()
            ).hexdigest()
            + ".dir"
        )
        all_members = [
            {"path": "out/dir/a.csv", "sha256": a_sha, "tool_hash": {"md5": a_md5}, "hash_status": "matches-run"},
            {"path": "out/dir/b.csv", "sha256": b_sha, "tool_hash": {"md5": b_md5}, "hash_status": "matches-run"},
        ]
        dir_md5 = ("0" * 32 + ".dir") if mode == "wrong_parent_md5" else full_dir_md5
        members = all_members[:1] if mode == "incomplete_members" else all_members
        _write_store(rd, [_make_obs(rd, "c1", created=[("out/dir/a.csv", a_sha)], pre=1, post=2)])
        _write_declared_record(rd, [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[{
                    "path": "out/dir",
                    "hash_status": "directory",
                    "tool_hash": {"md5": dir_md5},
                    "members": members,
                }],
            )
        ])
        resd = cpv.verify_ledger_provenance(ledger_dir, rd, default_mode="strict")["claims"]["C1"]
        assert resd["status"] == expected, (mode, resd)


def test_tier1_codex_round1_soundness_guards(tmp_path: Path) -> None:
    """TDD regressions for Codex round-1 findings (3 P1 + 5 P2) under Tier-1 provenance."""

    def _fresh(name: str) -> Path:
        r = tmp_path / name
        (r / ".living").mkdir(parents=True)
        return r

    # P1-1a: Multi-event compound call (`dvc repro && python3 summarize.py`) with drifted
    # pre-run-proven `dvc.yaml` MUST emit `contradiction: producer_script_drifted`!
    r1a = _fresh("p1_1a_compound_drift")
    _, dvc_sha = _write_file(r1a, "analysis/ef/dvc.yaml", "stages:\n  build:\n    cmd: python scripts/build.py\n")
    _, sum_sha = _write_file(r1a, "scripts/summarize.py", "print('summary')\n")
    _write_file(r1a, "scripts/build.py", "print('ok')\n")
    _, out_sha = _write_file(r1a, "out/result.csv", "k,v\n1,2\n")
    _write_store(r1a, [_make_obs(r1a, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    cmd_comp = "dvc repro analysis/ef/dvc.yaml && python3 scripts/summarize.py"
    _write_manifest(
        r1a,
        "m1",
        actions=[
            {
                "event_id": "ev_dvc",
                "ts": "2026-12-18T10:00:00Z",
                "script": "analysis/ef/dvc.yaml",
                "script_sha256": dvc_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": cmd_comp,
                "bash_exit": 0,
                "observation_id": "claude:c1",
                "call_isolation": "unisolated",
            },
            {
                "event_id": "ev_sum",
                "ts": "2026-12-18T10:00:01Z",
                "script": "scripts/summarize.py",
                "script_sha256": sum_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": cmd_comp,
                "bash_exit": 0,
                "observation_id": "claude:c1",
                "call_isolation": "unisolated",
            },
        ],
    )
    _write_declared_record(
        r1a,
        [
            _declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:build",
                workflow_file="analysis/ef/dvc.yaml",
                step="build",
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
            )
        ],
        tool="dvc",
        source="analysis/ef/dvc.yaml",
    )
    # Mutate pre-run-proven dvc.yaml after the run!
    _write_file(r1a, "analysis/ef/dvc.yaml", "stages:\n  build:\n    cmd: python scripts/other.py\n")
    ledger1a = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Compound dvc drift", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res1a = cpv.verify_ledger_provenance(ledger1a, r1a, default_mode="strict")["claims"]["C1"]
    assert res1a["status"] == "contradiction", res1a
    assert res1a["contradictions"][0]["code"] == "producer_script_drifted", res1a

    # P1-1b: Multi-event compound Snakemake call running the WRONG Snakefile MUST stay `unverified`!
    r1b = _fresh("p1_1b_compound_wrong_smk")
    _, wrong_smk_sha = _write_file(r1b, "analysis/other/Snakefile", "rule all: pass\n")
    _write_file(r1b, "analysis/ef/Snakefile", "rule all: pass\n")
    _, sum_sha = _write_file(r1b, "scripts/summarize.py", "print('summary')\n")
    _, out_sha = _write_file(r1b, "out/result.csv", "k,v\n1,2\n")
    _write_store(r1b, [_make_obs(r1b, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    cmd_smk_comp = "snakemake -s analysis/other/Snakefile -c1 && python3 scripts/summarize.py"
    _write_manifest(
        r1b,
        "m1",
        actions=[
            {
                "event_id": "ev_smk",
                "ts": "2026-12-18T10:00:00Z",
                "script": "analysis/other/Snakefile",
                "script_sha256": wrong_smk_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": cmd_smk_comp,
                "bash_exit": 0,
                "observation_id": "claude:c1",
                "call_isolation": "unisolated",
            },
            {
                "event_id": "ev_sum",
                "ts": "2026-12-18T10:00:01Z",
                "script": "scripts/summarize.py",
                "script_sha256": sum_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": cmd_smk_comp,
                "bash_exit": 0,
                "observation_id": "claude:c1",
                "call_isolation": "unisolated",
            },
        ],
    )
    _write_declared_record(
        r1b,
        [
            _declared_step(
                step_id="snakemake:analysis/ef/Snakefile:s1",
                tool="snakemake",
                workflow_file="analysis/ef/Snakefile",
                step="s1",
                inputs=[],
                outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
            )
        ],
        tool="snakemake",
        source="analysis/ef/Snakefile",
    )
    ledger1b = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Compound wrong Snakefile", scripts=[], tables=["out/result.csv"])]
    )
    res1b = cpv.verify_ledger_provenance(ledger1b, r1b, default_mode="strict")["claims"]["C1"]
    assert res1b["status"] == "unverified", res1b
    assert res1b["unverified"][0]["code"] == "joined_workflow_file_mismatch", res1b

    # P1-2: Unrelated corrupt Bash-hook manifest MUST NOT suppress sole-script contradictions
    # (`undeclared_observed_producer` and pre-run-proven `producer_script_drifted`).
    for case in ("undeclared", "drifted"):
        r2 = _fresh(f"p1_2_{case}")
        _, runner_sha = _write_file(r2, "scripts/runner.py", "print('v1')\n")
        _write_file(r2, "scripts/build.py", "print('ok')\n")
        _, out_sha = _write_file(r2, "out/result.csv", "k,v\n1,2\n")
        _write_store(r2, [_make_obs(r2, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
        _write_manifest(
            r2,
            "m1",
            actions=[
                {
                    "event_id": "ev_run",
                    "ts": "2026-12-18T10:00:00Z",
                    "script": "scripts/runner.py",
                    "script_sha256": runner_sha,
                    "script_sha256_origin": "pre-run-proven",
                    "bash_cmd": "python3 scripts/runner.py",
                    "bash_exit": 0,
                    "observation_id": "claude:c1",
                    "call_isolation": "single-stage",
                }
            ],
        )
        _write_declared_record(
            r2,
            [
                _declared_step(
                    inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                    outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
                )
            ],
        )
        _write_file(r2, ".living/log/data-lineage/corrupt.json", "{not valid json")
        if case == "drifted":
            _write_file(r2, "scripts/runner.py", "print('v2')\n")
            scripts_decl = ["scripts/runner.py"]
            exp_code = "producer_script_drifted"
        else:
            scripts_decl = ["scripts/build.py"]
            exp_code = "undeclared_observed_producer"
        ledger2 = cl.ClaimLedger(
            claims=[cl.Claim(id="C1", title=f"Corrupt manifest {case}", scripts=scripts_decl, tables=["out/result.csv"])]
        )
        res2 = cpv.verify_ledger_provenance(ledger2, r2, default_mode="strict")["claims"]["C1"]
        assert res2["status"] == "contradiction", (case, res2)
        assert res2["contradictions"][0]["code"] == exp_code, (case, res2)

    # P1-3a & P1-3b: Rejected workflow joins MUST NOT be reconsidered as standalone proof
    # (neither for false verification nor for false contradiction from a mismatched workflow's drift!).
    for mode in ("clean_wrong_smk", "drifted_wrong_smk"):
        r3 = _fresh(f"p1_3_{mode}")
        _, smk_a_sha = _write_file(r3, "analysis/a/Snakefile", "rule all: pass\n")
        _write_file(r3, "analysis/b/Snakefile", "rule all: pass\n")
        _write_file(r3, "scripts/b_in.py", "x = 1\n")
        _, out_sha = _write_file(r3, "out/result.csv", "k,v\n1,2\n")
        _write_store(r3, [_make_obs(r3, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
        _write_manifest(
            r3,
            "m1",
            actions=[
                {
                    "event_id": "ev_a",
                    "ts": "2026-12-18T10:00:00Z",
                    "script": "analysis/a/Snakefile",
                    "script_sha256": smk_a_sha,
                    "script_sha256_origin": "pre-run-proven",
                    "bash_cmd": "snakemake -s analysis/a/Snakefile -c1",
                    "bash_exit": 0,
                    "observation_id": "claude:c1",
                    "call_isolation": "single-stage",
                }
            ],
        )
        _write_declared_record(
            r3,
            [
                _declared_step(
                    step_id="snakemake:analysis/a/Snakefile:r_a",
                    tool="snakemake",
                    workflow_file="analysis/a/Snakefile",
                    step="r_a",
                    inputs=[],
                    outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "at-export")],
                )
            ],
            tool="snakemake",
            source="analysis/a/Snakefile",
        )
        _write_declared_record(
            r3,
            [
                _declared_step(
                    step_id="snakemake:analysis/b/Snakefile:r_b",
                    tool="snakemake",
                    workflow_file="analysis/b/Snakefile",
                    step="r_b",
                    inputs=[_declared_file("scripts/b_in.py", "x = 1\n", "matches-run")],
                    outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
                )
            ],
            tool="snakemake",
            source="analysis/b/Snakefile",
        )
        if mode == "drifted_wrong_smk":
            _write_file(r3, "scripts/b_in.py", "x = 999\n")
        ledger3 = cl.ClaimLedger(
            claims=[cl.Claim(id="C1", title=f"Rejected join {mode}", scripts=[], tables=["out/result.csv"])]
        )
        res3 = cpv.verify_ledger_provenance(ledger3, r3, default_mode="strict")["claims"]["C1"]
        assert res3["status"] == "unverified", (mode, res3)
        assert not res3["contradictions"], (mode, res3)

    # P2-4: Superseded standalone Snakemake export MUST NOT falsely contradict a newer
    # background-tagged observation with matching bytes and newer live mtime!
    r4 = _fresh("p2_4_superseded_smk_bg")
    out4, out4_sha = _write_file(r4, "out/result.csv", "k,v\n1,2\n")
    st4 = out4.stat()
    live_mtime = st4.st_mtime
    older_mtime = live_mtime - 600.0
    from datetime import datetime, timezone
    obs4 = _make_obs(
        r4, "c_bg",
        created=[("out/result.csv", out4_sha)],
        pre=1, post=None, status="background",
    )
    obs4["observed_at"] = datetime.fromtimestamp(live_mtime + 1.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_store(r4, [obs4])
    out4_rec = _declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")
    out4_rec["expected_mtime"] = older_mtime
    _write_declared_record(
        r4,
        [
            _declared_step(
                step_id="snakemake:Snakefile:run",
                tool="snakemake",
                workflow_file="Snakefile",
                step="run",
                inputs=[],
                outputs=[out4_rec],
            )
        ],
        tool="snakemake",
        source="Snakefile",
    )
    ledger4 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Superseded smk bg", scripts=[], tables=["out/result.csv"])]
    )
    res4 = cpv.verify_ledger_provenance(ledger4, r4, default_mode="strict")["claims"]["C1"]
    assert res4["status"] != "contradiction", res4

    # P2-5: Deterministic out-of-hook DVC rerun reproducing bytes A after draft B MUST NOT
    # trigger `table_changed_outside_record` when DVC lock/export matches A!
    r5 = _fresh("p2_5_deterministic_out_of_hook_dvc")
    _write_file(r5, "scripts/build.py", "print('ok')\n")
    _, sha_a = _write_file(r5, "out/result.csv", "A\n")
    _, sha_b = _write_file(r5, "out/result.csv", "B\n")
    _write_store(
        r5,
        [
            _make_obs(r5, "c1", created=[("out/result.csv", sha_a)], pre=1, post=2),
            _make_obs(r5, "c2", modified=[("out/result.csv", sha_b)], pre=3, post=4),
        ],
    )
    # Terminal out-of-hook DVC reproduces A and exports matching declared-steps!
    _write_file(r5, "out/result.csv", "A\n")
    _write_declared_record(
        r5,
        [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "A\n", "matches-run")],
            )
        ],
    )
    ledger5 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Terminal DVC reproduces A", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res5 = cpv.verify_ledger_provenance(ledger5, r5, default_mode="strict")["claims"]["C1"]
    assert res5["status"] == "verified", res5
    assert res5["tables"][0]["code"] == "declared_tool_verified", res5

    # P2-6: Configured workflow tool in `.living/workflow.json` (`snakemake`) MUST NOT let
    # a retained DVC export certify a table!
    r6 = _fresh("p2_6_wrong_configured_tool")
    _write_file(r6, "scripts/build.py", "print('ok')\n")
    _, sha6 = _write_file(r6, "out/result.csv", "k,v\n1,2\n")
    _write_file(r6, ".living/workflow.json", json.dumps({"workflow": {"tool": "snakemake"}}))
    _write_store(r6, [_make_obs(r6, "c1", created=[("out/result.csv", sha6)], pre=1, post=None, status="background")])
    _write_declared_record(
        r6,
        [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
            )
        ],
        tool="dvc",
        source="dvc.yaml",
    )
    ledger6 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Wrong configured tool", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res6 = cpv.verify_ledger_provenance(ledger6, r6, default_mode="strict")["claims"]["C1"]
    assert res6["status"] == "unverified", res6
    assert res6["unverified"][0]["code"] == "table_not_in_declared_workflow", res6

    # P2-7: Inconsistent input digests (exported sha256 matches mutated input while
    # lock-bound comparable MD5 still reflects original bytes) MUST emit contradiction!
    r7 = _fresh("p2_7_inconsistent_input_digest")
    orig_md5 = hashlib.md5(b"print('original')\n").hexdigest()
    _write_file(r7, "scripts/build.py", "print('mutated')\n")
    _, sha7 = _write_file(r7, "out/result.csv", "k,v\n1,2\n")
    _write_store(r7, [_make_obs(r7, "c1", created=[("out/result.csv", sha7)], pre=1, post=2)])
    inp7 = _declared_file("scripts/build.py", "print('mutated')\n", "matches-run")
    inp7["tool_hash"] = {"md5": orig_md5}
    inp7["tool_hash_comparable"] = True
    _write_declared_record(
        r7,
        [
            _declared_step(
                inputs=[inp7],
                outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
            )
        ],
    )
    ledger7 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Inconsistent input digest", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res7 = cpv.verify_ledger_provenance(ledger7, r7, default_mode="strict")["claims"]["C1"]
    assert res7["status"] == "contradiction", res7
    assert res7["contradictions"][0]["code"] == "declared_input_drifted", res7

    # P2-8: Valid UPPERCASE DVC MD5 digests MUST pass joined verification!
    r8 = _fresh("p2_8_uppercase_dvc_md5")
    _, dvc8_sha = _write_file(r8, "dvc.yaml", "stages:\n  build:\n    cmd: python scripts/build.py\n")
    _write_file(r8, "scripts/build.py", "print('ok')\n")
    out8_p, sha8 = _write_file(r8, "out/result.csv", "k,v\n1,2\n")
    upper_md5 = hashlib.md5(out8_p.read_bytes()).hexdigest().upper()
    _write_store(r8, [_make_obs(r8, "c1", created=[("out/result.csv", sha8)], pre=1, post=2)])
    _write_manifest(
        r8,
        "m1",
        actions=[
            {
                "event_id": "ev8",
                "ts": "2026-12-18T10:00:00Z",
                "script": "dvc.yaml",
                "script_sha256": dvc8_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": "dvc repro",
                "bash_exit": 0,
                "observation_id": "claude:c1",
                "call_isolation": "single-stage",
            }
        ],
    )
    out8_rec = _declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")
    out8_rec["tool_hash"] = {"md5": upper_md5}
    _write_declared_record(
        r8,
        [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[out8_rec],
            )
        ],
    )
    ledger8 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Uppercase MD5", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res8 = cpv.verify_ledger_provenance(ledger8, r8, default_mode="strict")["claims"]["C1"]
    assert res8["status"] == "verified", res8
    assert res8["tables"][0]["code"] == "declared_tool_verified", res8


def test_tier1_codex_round2_three_p1_guards(tmp_path: Path) -> None:
    """TDD regressions for all 3 Codex round-2 P1 findings."""

    def _fresh(name: str) -> Path:
        r = tmp_path / name
        (r / ".living").mkdir(parents=True)
        return r

    # R2-P1-1: Two successive DVC runs produce identical bytes (so lineage_index leaves
    # declaration standalone); latest is compound `dvc repro && python3 summarize.py`
    # with nonzero exit; mutating pre-run-proven `dvc.yaml` MUST emit `producer_script_drifted`!
    r1 = _fresh("r2_p1_1_standalone_compound_drift")
    _, dvc_sha = _write_file(r1, "dvc.yaml", "stages:\n  build:\n    cmd: python scripts/build.py\n")
    _, sum_sha = _write_file(r1, "scripts/summarize.py", "print('sum')\n")
    _write_file(r1, "scripts/build.py", "print('ok')\n")
    _, out_sha = _write_file(r1, "out/result.csv", "k,v\n1,2\n")
    _write_store(
        r1,
        [
            _make_obs(r1, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2),
            _make_obs(r1, "c2", modified=[("out/result.csv", out_sha)], pre=3, post=4, bash_exit=1),
        ],
    )
    cmd2 = "dvc repro && python3 scripts/summarize.py"
    _write_manifest(
        r1,
        "m1",
        actions=[
            {
                "event_id": "ev1",
                "ts": "2026-12-18T10:00:00Z",
                "script": "dvc.yaml",
                "script_sha256": dvc_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": "dvc repro",
                "bash_exit": 0,
                "observation_id": "claude:c1",
                "call_isolation": "single-stage",
            },
            {
                "event_id": "ev2_dvc",
                "ts": "2026-12-18T10:01:00Z",
                "script": "dvc.yaml",
                "script_sha256": dvc_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": cmd2,
                "bash_exit": 1,
                "observation_id": "claude:c2",
                "call_isolation": "unisolated",
            },
            {
                "event_id": "ev2_sum",
                "ts": "2026-12-18T10:01:01Z",
                "script": "scripts/summarize.py",
                "script_sha256": sum_sha,
                "script_sha256_origin": "pre-run-proven",
                "bash_cmd": cmd2,
                "bash_exit": 1,
                "observation_id": "claude:c2",
                "call_isolation": "unisolated",
            },
        ],
    )
    _write_declared_record(
        r1,
        [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
            )
        ],
    )
    _write_file(r1, "dvc.yaml", "stages:\n  build:\n    cmd: python scripts/other.py\n")
    ledger1 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R2-P1-1", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res1 = cpv.verify_ledger_provenance(ledger1, r1, default_mode="strict")["claims"]["C1"]
    assert res1["status"] == "contradiction", res1
    assert res1["contradictions"][0]["code"] == "producer_script_drifted", res1

    # R2-P1-2: Unrelated open background call moves isolated sole-script observation to
    # non-current (`unknown`), plus unrelated corrupt manifest: undeclared producer and
    # drifted pre-run-proven producer MUST STILL emit `contradiction`!
    for case in ("undeclared", "drifted"):
        r2 = _fresh(f"r2_p1_2_{case}")
        _, run_sha = _write_file(r2, "scripts/runner.py", "print('v1')\n")
        _write_file(r2, "scripts/build.py", "print('ok')\n")
        _, out_sha = _write_file(r2, "out/result.csv", "k,v\n1,2\n")
        _write_store(
            r2,
            [
                _make_obs(r2, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2),
                _make_obs(r2, "c_bg", pre=3, post=None, status="background"),
            ],
        )
        _write_manifest(
            r2,
            "m1",
            actions=[
                {
                    "event_id": "ev_run",
                    "ts": "2026-12-18T10:00:00Z",
                    "script": "scripts/runner.py",
                    "script_sha256": run_sha,
                    "script_sha256_origin": "pre-run-proven",
                    "bash_cmd": "python3 scripts/runner.py",
                    "bash_exit": 0,
                    "observation_id": "claude:c1",
                    "call_isolation": "single-stage",
                }
            ],
        )
        _write_declared_record(
            r2,
            [
                _declared_step(
                    inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                    outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
                )
            ],
        )
        _write_file(r2, ".living/log/data-lineage/corrupt.json", "{bad json")
        if case == "drifted":
            _write_file(r2, "scripts/runner.py", "print('v2')\n")
            scripts_decl = ["scripts/runner.py"]
            exp_code = "producer_script_drifted"
        else:
            scripts_decl = ["scripts/build.py"]
            exp_code = "undeclared_observed_producer"
        ledger2 = cl.ClaimLedger(
            claims=[cl.Claim(id="C1", title=f"R2-P1-2 {case}", scripts=scripts_decl, tables=["out/result.csv"])]
        )
        res2 = cpv.verify_ledger_provenance(ledger2, r2, default_mode="strict")["claims"]["C1"]
        assert res2["status"] == "contradiction", (case, res2)
        assert res2["contradictions"][0]["code"] == exp_code, (case, res2)

    # R2-P1-3: Direct Edit writes current bytes, followed by pending-hash Bash metadata-only
    # modification (`superseded-unverified`): MUST STILL emit `table_written_by_direct_edit`!
    r3 = _fresh("r2_p1_3_pending_hash_after_edit")
    _write_file(r3, "scripts/build.py", "print('ok')\n")
    _, out_sha = _write_file(r3, "out/result.csv", "k,v\n1,2\n")
    _write_store(
        r3,
        [
            _make_obs(r3, "c_edit", edited=[("out/result.csv", out_sha)], pre=1, post=2, tool="Edit"),
            _make_obs(r3, "c_chmod", modified=[("out/result.csv", None)], pre=3, post=4, tool="Bash"),
        ],
    )
    _write_declared_record(
        r3,
        [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
            )
        ],
    )
    ledger3 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R2-P1-3", scripts=["scripts/build.py"], tables=["out/result.csv"])]
    )
    res3 = cpv.verify_ledger_provenance(ledger3, r3, default_mode="strict")["claims"]["C1"]
    assert res3["status"] == "contradiction", res3
    assert res3["contradictions"][0]["code"] == "table_written_by_direct_edit", res3


# ---------------------------------------------------------------------------
# Part 2: extract_data_lineage + mycelium-stop-check LINEAGE GAP reconciliation
# ---------------------------------------------------------------------------


def _write_events(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_format_lineage_gap_reconciles_readonly_script_unreadable_skip(repo: Path) -> None:
    """A `script-unreadable` skip whose clean `no-known-overlap` observation
    recorded zero file changes is suppressed from Stop's `LINEAGE GAP:` warning
    (while `summarize_skip_stream` still keeps it for the manifest)."""
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    _write_events(events, [
        {
            "kind": "skip",
            "skip_id": "sk1",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_ro",
            "host_session_id": "s1",
            "bash_cmd": "python3 $HELPER/inspect.py",
        }
    ])
    _write_store(repo, [_make_obs(repo, "call_ro", pre=1, post=2, host="codex", session="s1")],
                 host="codex", session="s1")

    # Without reconciliation context, existing 1-arg API still reports the gap.
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(events)
    # With repo_root + state_dir, clean zero-write script-unreadable is reconciled.
    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ) == ""
    # Manifest summary still preserves the skip record for full auditability.
    assert edl.summarize_skip_stream(events)["record_count"] == 1


def test_format_lineage_gap_reconciles_matches_run_covered_script_unreadable_skip(repo: Path) -> None:
    """In a DVC repo, a `script-unreadable` skip whose clean `no-known-overlap`
    observation wrote only bookkeeping files + files covered by `matches-run`
    declared steps (exact SHA-256) is reconciled out of `LINEAGE GAP:`."""
    _, out_sha = _write_file(repo, "out/result.csv", "k,v\n1,2\n")
    _, lock_sha = _write_file(repo, "dvc.lock", "schema: '2.0'\n")
    _write_declared_record(repo, [
        _declared_step(
            inputs=[],
            outputs=[_declared_file("out/result.csv", "k,v\n1,2\n", "matches-run")],
        )
    ])
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    _write_events(events, [
        {
            "kind": "skip",
            "skip_id": "sk_dvc",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_dvc",
            "host_session_id": "s1",
            "bash_cmd": "bash $RUNNER",
        }
    ])
    _write_store(
        repo,
        [
            _make_obs(
                repo, "call_dvc",
                created=[("out/result.csv", out_sha)],
                modified=[("dvc.lock", lock_sha)],
                pre=1, post=2, host="codex", session="s1",
            )
        ],
        host="codex", session="s1",
    )
    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ) == ""


def test_format_lineage_gap_never_suppresses_non_script_unreadable_or_uncovered_or_incomplete(
    repo: Path,
) -> None:
    """Fail-closed negative controls for LINEAGE GAP reconciliation."""
    _, out_sha = _write_file(repo, "out/result.csv", "k,v\n1,2\n")
    _, other_sha = _write_file(repo, "out/untracked.csv", "raw\n")
    _write_declared_record(repo, [
        _declared_step(
            inputs=[],
            outputs=[
                _declared_file("out/result.csv", "k,v\n1,2\n", "at-export"),
            ],
        )
    ])
    _write_store(
        repo,
        [
            # 1. Zero-write observation, but skip_reason is extractor-failed (NEVER suppressed).
            _make_obs(repo, "c_ext", pre=1, post=2, host="codex", session="s1"),
            # 2. Overlap observation (NEVER suppressed even with zero writes).
            _make_obs(repo, "c_ov", pre=3, post=4, status="overlap", host="codex", session="s1"),
            # 3. Capped observation (NEVER suppressed).
            _make_obs(repo, "c_cap", pre=5, post=6, capped=True, host="codex", session="s1"),
            # 4. Racy unknown (NEVER suppressed).
            _make_obs(repo, "c_racy", pre=7, post=8, racy_unknown=["out/x.csv"], host="codex", session="s1"),
            # 5. Only at-export declared output (not matches-run -> NEVER suppressed).
            _make_obs(repo, "c_ae", created=[("out/result.csv", out_sha)], pre=9, post=10, host="codex", session="s1"),
            # 6. Uncovered write (NEVER suppressed).
            _make_obs(repo, "c_uncov", created=[("out/untracked.csv", other_sha)], pre=11, post=12, host="codex", session="s1"),
            # 7. Deletion (NEVER suppressed).
            _make_obs(repo, "c_del", deleted=["out/old.csv"], pre=13, post=14, host="codex", session="s1"),
            # 8. Unreadable unwatched dir in scope (NEVER suppressed).
            _make_obs(
                repo, "c_unw", pre=15, post=16, host="codex", session="s1",
                scope={"truncated": False, "timed_out": False, "unwatched": [{"path": "secret", "why": "unreadable"}]},
            ),
        ],
        host="codex",
        session="s1",
    )
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    cases = [
        ("extractor-failed", "codex:c_ext"),
        ("script-unreadable", "codex:c_ov"),
        ("script-unreadable", "codex:c_cap"),
        ("script-unreadable", "codex:c_racy"),
        ("script-unreadable", "codex:c_ae"),
        ("script-unreadable", "codex:c_uncov"),
        ("script-unreadable", "codex:c_del"),
        ("script-unreadable", "codex:c_unw"),
    ]
    for reason, obs_id in cases:
        _write_events(events, [
            {
                "kind": "skip",
                "skip_id": f"sk-{obs_id}",
                "skip_reason": reason,
                "observation_id": obs_id,
                "host_session_id": "s1",
            }
        ])
        msg = edl.format_lineage_gap_from_stream(
            events, repo_root=repo, state_dir=repo / ".mycelium"
        )
        assert msg.startswith("LINEAGE GAP:"), f"expected LINEAGE GAP for {(reason, obs_id)}, got {msg!r}"
        assert f"{reason} x1" in msg


def test_format_lineage_gap_mixed_skips_suppresses_only_covered_records(repo: Path) -> None:
    """When one skip is a covered read-only `script-unreadable` and another is
    `extractor-failed`, only the covered skip is reconciled out."""
    _write_store(
        repo,
        [
            _make_obs(repo, "c_ro", pre=1, post=2, host="codex", session="s1"),
            _make_obs(repo, "c_fail", pre=3, post=4, host="codex", session="s1"),
        ],
        host="codex",
        session="s1",
    )
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    _write_events(events, [
        {
            "kind": "skip", "skip_id": "sk1", "skip_reason": "script-unreadable",
            "observation_id": "codex:c_ro", "host_session_id": "s1",
        },
        {
            "kind": "skip", "skip_id": "sk2", "skip_reason": "extractor-failed",
            "observation_id": "codex:c_fail", "host_session_id": "s1",
        },
    ])
    msg = edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    )
    assert "extractor-failed x1" in msg
    assert "script-unreadable" not in msg


def test_format_lineage_gap_reconciles_dvc_directory_members_and_rejects_malformed_or_symlinked_sources(
    repo: Path, tmp_path: Path,
) -> None:
    """P2 #6, #7, #8, #9 + P3 #10:
    - `coverage_changed`, empty `changes={}`, empty `scope={}`, missing/expired
      journal, conflicting duplicate observations, malformed `{"why": []}`,
      malformed declared records, and symlinked `state_dir`/`manifest_path`
      all fail closed (never suppress `LINEAGE GAP:` or hide unrelated skips).
    - Verified DVC directory `members` with `matches-run` DO cover writes."""
    # 1. P3 #10 + Round-3 P2 #4: DVC directory member coverage with cryptographically
    #    valid `.dir` MD5 digest covers writes; wrong `.dir` MD5 digest MUST NOT!
    mem_path, mem_sha = _write_file(repo, "out/dir/evidence.csv", "m,1\n")
    mem_md5 = hashlib.md5(mem_path.read_bytes()).hexdigest()
    valid_dir_md5 = (
        hashlib.md5(
            json.dumps([{"md5": mem_md5, "relpath": "evidence.csv"}], sort_keys=True).encode()
        ).hexdigest()
        + ".dir"
    )
    _write_declared_record(repo, [
        _declared_step(
            inputs=[],
            outputs=[{
                "path": "out/dir",
                "hash_status": "directory",
                "tool_hash": {"md5": "0" * 32 + ".dir"},  # WRONG parent .dir digest!
                "members": [{
                    "path": "out/dir/evidence.csv",
                    "sha256": mem_sha,
                    "tool_hash": {"md5": mem_md5},
                    "hash_status": "matches-run",
                }],
            }],
        )
    ])
    _write_store(
        repo,
        [_make_obs(repo, "c_mem", created=[("out/dir/evidence.csv", mem_sha)], pre=1, post=2, host="codex", session="s1")],
        host="codex", session="s1",
    )
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    _write_events(events, [
        {"kind": "skip", "skip_id": "sk_mem", "skip_reason": "script-unreadable",
         "observation_id": "codex:c_mem", "host_session_id": "s1"}
    ])
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    )
    _write_declared_record(repo, [
        _declared_step(
            inputs=[],
            outputs=[{
                "path": "out/dir",
                "hash_status": "directory",
                "tool_hash": {"md5": valid_dir_md5},
                "members": [{
                    "path": "out/dir/evidence.csv",
                    "sha256": mem_sha,
                    "tool_hash": {"md5": mem_md5},
                    "hash_status": "matches-run",
                }],
            }],
        )
    ])
    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ) == ""

    # 1b. Round-3 P2 #3: Archived `matches-run` record under subdirectory MUST NOT suppress
    #     warning when the active canonical record only has `at-export`!
    _, arch_sha = _write_file(repo, "out/archived.csv", "arch,1\n")
    _write_declared_record(repo, [
        _declared_step(
            inputs=[],
            outputs=[_declared_file("out/archived.csv", "arch,1\n", "at-export")],
        )
    ])
    archive_path = repo / ".living" / "log" / "declared-steps" / "dvc" / "archive" / "old.json"
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    archive_path.write_text(
        eds._render("dvc", "dvc.yaml", [
            _declared_step(
                inputs=[],
                outputs=[_declared_file("out/archived.csv", "arch,1\n", "matches-run")],
            )
        ]),
        encoding="utf-8",
    )
    _write_store(
        repo,
        [_make_obs(repo, "c_arch", created=[("out/archived.csv", arch_sha)], pre=1, post=2, host="codex", session="s1")],
        host="codex", session="s1",
    )
    _write_events(events, [
        {"kind": "skip", "skip_id": "sk_arch", "skip_reason": "script-unreadable",
         "observation_id": "codex:c_arch", "host_session_id": "s1"}
    ])
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    )
    archive_path.unlink()
    archive_path.parent.rmdir()

    # 2. P2 #6: coverage_changed, missing change lists, missing scope, missing journal -> MUST NOT suppress!
    bad_obs = [
        _make_obs(repo, "c_cov", coverage_changed=["out/x.csv"], pre=3, post=4, host="codex", session="s1"),
        {**_make_obs(repo, "c_empty_ch", pre=5, post=6, host="codex", session="s1"), "changes": {}},
        {**_make_obs(repo, "c_empty_sc", pre=7, post=8, host="codex", session="s1"), "scope": {}},
        _make_obs(repo, "c_noj", pre=9, post=10, host="codex", session="s1", journal=None),
        # P2 #7: malformed unwatched why=[] MUST NOT crash or hide unrelated extractor-failed!
        _make_obs(repo, "c_badwhy", pre=11, post=12, host="codex", session="s1",
                  scope={"entries": 1, "unwatched": [{"why": []}]}),
        # Round-2 P2 #6: failed outcome, non-zero exit, non-empty overlapping, and counts mismatch MUST NOT suppress!
        _make_obs(repo, "c_fail_out", pre=15, post=16, host="codex", session="s1", outcome="failure"),
        _make_obs(repo, "c_exit_nz", pre=17, post=18, host="codex", session="s1", bash_exit=1),
        _make_obs(repo, "c_ovl_nonempty", pre=19, post=20, host="codex", session="s1",
                  overlapping=[{"call": "other", "host": "codex", "session": "s1"}]),
        {
            **_make_obs(repo, "c_counts_mismatch", pre=21, post=22, host="codex", session="s1"),
            "changes": {
                "created": [], "modified": [], "deleted": [], "rewritten": [],
                "rename_candidates": [], "capped": False,
                "counts": {"created": 1, "modified": 0, "deleted": 0},
            },
        },
    ]
    # P2 #7: conflicting duplicate observations (clean first, uncovered write second) -> MUST NOT suppress!
    _, unc_sha = _write_file(repo, "out/sneaky.csv", "sneaky\n")
    bad_obs.extend([
        _make_obs(repo, "c_dup", pre=13, post=14, host="codex", session="s1"),
        _make_obs(repo, "c_dup", created=[("out/sneaky.csv", unc_sha)], pre=13, post=14, host="codex", session="s1"),
    ])
    _write_store(repo, bad_obs, host="codex", session="s1")
    for cid in (
        "c_cov", "c_empty_ch", "c_empty_sc", "c_noj", "c_badwhy", "c_dup",
        "c_fail_out", "c_exit_nz", "c_ovl_nonempty", "c_counts_mismatch",
    ):
        _write_events(events, [
            {"kind": "skip", "skip_id": f"sk-{cid}", "skip_reason": "script-unreadable",
             "observation_id": f"codex:{cid}", "host_session_id": "s1"},
            {"kind": "skip", "skip_id": f"sk-ext-{cid}", "skip_reason": "extractor-failed",
             "observation_id": "codex:other", "host_session_id": "s1"},
        ])
        msg = edl.format_lineage_gap_from_stream(
            events, repo_root=repo, state_dir=repo / ".mycelium"
        )
        assert "script-unreadable x1" in msg and "extractor-failed x1" in msg, (cid, msg)

    # 2b. Round-2 P2 #7: DVC directory member outside declared parent directory MUST NOT cover writes!
    _, esc_sha = _write_file(repo, "out/escaped.csv", "escaped\n")
    _write_declared_record(repo, [
        _declared_step(
            inputs=[],
            outputs=[{
                "path": "other",
                "hash_status": "directory",
                "tool_hash": {"md5": "0" * 32 + ".dir"},
                "members": [{
                    "path": "out/escaped.csv",
                    "sha256": esc_sha,
                    "hash_status": "matches-run",
                }],
            }],
        )
    ])
    _write_store(
        repo,
        [_make_obs(repo, "c_esc", created=[("out/escaped.csv", esc_sha)], pre=1, post=2, host="codex", session="s1")],
        host="codex", session="s1",
    )
    _write_events(events, [
        {"kind": "skip", "skip_id": "sk_esc", "skip_reason": "script-unreadable",
         "observation_id": "codex:c_esc", "host_session_id": "s1"}
    ])
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    )

    # 3. P2 #8: Malformed declared record lacking schema/tool/step_id/inputs MUST fail closed!
    bad_decl = repo / ".living" / "log" / "declared-steps" / "dvc" / "malformed.json"
    bad_decl.write_text(
        json.dumps({"steps": [{"outputs": [{"path": "out/sneaky.csv", "sha256": unc_sha, "hash_status": "matches-run"}]}]}),
        encoding="utf-8",
    )
    _write_store(
        repo,
        [_make_obs(repo, "c_maldecl", created=[("out/sneaky.csv", unc_sha)], pre=1, post=2, host="codex", session="s1")],
        host="codex", session="s1",
    )
    _write_events(events, [
        {"kind": "skip", "skip_id": "sk_md", "skip_reason": "script-unreadable",
         "observation_id": "codex:c_maldecl", "host_session_id": "s1"}
    ])
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    )
    bad_decl.unlink()

    # 4. P2 #9: Symlinked state_dir or symlinked manifest parent MUST fail closed!
    ext_state = tmp_path / "external_state"
    ext_obs = io.observations_path(ext_state, "codex", "s1")
    ext_obs.parent.mkdir(parents=True)
    ext_obs.write_text(
        json.dumps(_make_obs(repo, "c_sym", pre=1, post=2, host="codex", session="s1")) + "\n",
        encoding="utf-8",
    )
    sym_state = tmp_path / "sym_state"
    sym_state.symlink_to(ext_state)
    _write_events(events, [
        {"kind": "skip", "skip_id": "sk_sym", "skip_reason": "script-unreadable",
         "observation_id": "codex:c_sym", "host_session_id": "s1"}
    ])
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=sym_state
    )
    ext_manifest_dir = tmp_path / "ext_manifest_dir"
    ext_manifest_dir.mkdir()
    (ext_manifest_dir / "m.json").write_text(
        json.dumps({"observations": [_make_obs(repo, "c_sym", pre=1, post=2, host="codex", session="s1")]}),
        encoding="utf-8",
    )
    sym_mdir = tmp_path / "sym_mdir"
    sym_mdir.symlink_to(ext_manifest_dir)
    assert "script-unreadable x1" in edl.format_lineage_gap_from_stream(
        events, repo_root=repo, manifest_path=sym_mdir / "m.json"
    )


def test_stop_hook_suppresses_lineage_gap_for_readonly_script_unreadable_while_keeping_manifest_skip(
    repo: Path,
) -> None:
    """End-to-end hook test: `mycelium-stop-check.sh` suppresses the `LINEAGE GAP:`
    warning for a covered read-only `script-unreadable` skip while the consolidated
    manifest still records it in `skipped`."""
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "log" / "sessions").mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    # Set up a valid active session transaction so mycelium-stop-check.sh runs consolidation.
    (repo / ".living" / "log" / "LOG_REGISTRY.md").write_text(
        "# Log Registry\n\n| Date | Session | Branch | Summary |\n|---|---|---|---|\n",
        encoding="utf-8",
    )
    now = int(__import__("time").time())
    log_path = repo / ".living" / "log" / "2026-12-17-001-test.md"
    log_path.write_text(
        "---\nsession_id: 2026-12-17-001\nproject: test\nbranch: main\n"
        "started: 2026-12-17T12:00:00+0000\nended:\nduration_minutes:\nfiles_changed:\n---\n\n"
        "## Session Log\n",
        encoding="utf-8",
    )
    (repo / ".mycelium" / "session-start-ts.tmp").write_text(f"{now}\n", encoding="utf-8")
    (repo / ".mycelium" / "active-session-log.tmp").write_text(
        f"{log_path}\n{now}\n", encoding="utf-8"
    )
    (repo / ".mycelium" / "mycelium-session-activity.tmp").write_text(
        "scripts/check.py\n", encoding="utf-8"
    )
    subprocess.run(
        [
            sys.executable,
            str(HERE / "session_file_changes.py"),
            "snapshot",
            "--repo-root",
            str(repo),
            "--output",
            str(repo / ".mycelium" / "living-reminder-baseline.json"),
        ],
        check=True,
    )
    (repo / ".mycelium" / "mycelium-reminded.tmp").write_text(f"{now}\n", encoding="utf-8")

    # Touch learnings.md so Stop accepts the session cleanly.
    (repo / ".living" / "learnings.md").write_text("# Learnings\n- updated\n", encoding="utf-8")

    # Round-2 P1 #4: Use REAL `io_observer.pre()` + `io_observer.post()` (never a
    # synthetic observation dict) so real `scope` / `changes` schemas are tested end-to-end!
    sid = "sess-stop-pr2"
    io.pre(
        repo / ".mycelium", host="claude", session=sid, call_id="c_ro", tool="Bash",
        repo_root=repo, snapshot=True, command_checked=True,
    )
    real_obs = io.post(
        repo / ".mycelium", host="claude", session=sid, call_id="c_ro", tool="Bash",
        repo_root=repo, outcome="success", bash_exit=0, bash_cmd="python3 $HELPER/inspect.py",
    )
    assert real_obs is not None and real_obs["status"] == "no-known-overlap", real_obs
    _write_events(repo / ".mycelium" / "mycelium-data-events.tmp", [
        {
            "ts": "2026-12-17T12:01:00Z",
            "kind": "skip",
            "skip_id": "sk-ro-1",
            "skip_reason": "script-unreadable",
            "host": "claude",
            "observation_id": "claude:c_ro",
            "host_session_id": sid,
            "bash_cmd": "python3 $HELPER/inspect.py",
        }
    ])

    payload = {
        "cwd": str(repo),
        "hook_event_name": "Stop",
    }
    res = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-stop-check.sh")],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "LINEAGE GAP:" not in res.stdout, res.stdout
    manifests = list((repo / ".living" / "log" / "data-lineage").glob("*.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert len(manifest.get("skipped") or []) == 1
    assert manifest["skipped"][0]["skip_reason"] == "script-unreadable"
