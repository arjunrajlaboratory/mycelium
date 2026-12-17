"""TDD tests for PR 2: prefer declared workflow provenance over shell-attribution
ambiguity, and reconcile clean read-only / matches-run-covered `script-unreadable`
skips out of Stop `LINEAGE GAP` warnings.

All negative controls enforce strict fail-closed soundness:
- Direct edits, undeclared sole scripts, and drifted declared inputs still
  return `contradiction`.
- Conflicting observed writes, unfinished/background writes, corrupt manifests,
  and `declared-at-export`-only records still return `unverified`.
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


def _declared_step(
    *,
    step_id: str = "dvc:dvc.yaml:build",
    inputs: list[dict],
    outputs: list[dict],
    workflow_file: str = "dvc.yaml",
    step_name: str = "build",
) -> dict:
    return {
        "step_id": step_id,
        "tool": "dvc",
        "workflow_file": workflow_file,
        "step": step_name,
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


def test_standalone_declared_fallback_fails_closed_on_direct_edit_conflict_bg_at_export_drift_and_corrupt_manifest(
    tmp_path: Path,
) -> None:
    """All negative soundness controls MUST hold when standalone declared fallback runs."""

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

    # 1. Direct Edit tool write -> MUST stay contradiction!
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

    # 2. Conflicting unordered observed write (different sha) -> MUST stay unverified!
    r2 = _fresh("conflict_obs")
    _, out_sha = _write_file(r2, "out/result.csv", "a,b\n1,2\n")
    _write_file(r2, "scripts/build.py", "print('ok')\n")
    _write_store(r2, [
        _make_obs(
            r2, "c1", created=[("out/result.csv", out_sha)], pre=1, post=4, status="overlap",
            overlapping=[{"call": "c2", "host": "claude", "session": "s1", "background": False}],
        ),
        _make_obs(
            r2, "c2", modified=[("out/result.csv", _sha_text("OTHER\n"))], pre=2, post=3, status="overlap",
            overlapping=[{"call": "c1", "host": "claude", "session": "s1", "background": False}],
        ),
    ])
    _write_declared_record(r2, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res2 = cpv.verify_ledger_provenance(ledger, r2, default_mode="strict")["claims"]["C1"]
    assert res2["status"] == "unverified", res2

    # 3. Unfinished / background matching observed write -> MUST stay unverified!
    r3 = _fresh("bg_obs")
    _, out_sha = _write_file(r3, "out/result.csv", "a,b\n1,2\n")
    _write_file(r3, "scripts/build.py", "print('ok')\n")
    _write_store(r3, [
        _make_obs(r3, "c_bg", created=[("out/result.csv", out_sha)], pre=1, post=2, status="background"),
    ])
    _write_declared_record(r3, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res3 = cpv.verify_ledger_provenance(ledger, r3, default_mode="strict")["claims"]["C1"]
    assert res3["status"] == "unverified", res3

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

    # 7. P1 #1: Background matching observed write + DRIFTED declared input MUST STILL return contradiction!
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

    # 8. P1 #2: Failed observed call (outcome="failure", bash_exit=1) OR missing/expired journal MUST stay unverified!
    r8 = _fresh("failed_call")
    _, out_sha = _write_file(r8, "out/result.csv", "a,b\n1,2\n")
    _write_file(r8, "scripts/build.py", "print('ok')\n")
    _write_store(r8, [
        _make_obs(r8, "c_fail", created=[("out/result.csv", out_sha)], pre=1, post=2,
                  outcome="failure", bash_exit=1)
    ])
    _write_declared_record(r8, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res8 = cpv.verify_ledger_provenance(ledger, r8, default_mode="strict")["claims"]["C1"]
    assert res8["status"] == "unverified", res8

    # 9. P1 #3: Malformed declared step missing step-level `tool` (while dvc.lock is empty) MUST stay unverified!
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

    # 10. P2 #5: Corrupt data-lineage manifest JSON MUST block standalone certification consistently!
    r10 = _fresh("corrupt_lineage_manifest")
    _, out_sha = _write_file(r10, "out/result.csv", "a,b\n1,2\n")
    _write_file(r10, "scripts/build.py", "print('ok')\n")
    _write_store(r10, [_make_obs(r10, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    _write_declared_record(r10, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    _write_file(r10, ".living/log/data-lineage/broken.json", "{not json")
    res10 = cpv.verify_ledger_provenance(ledger, r10, default_mode="strict")["claims"]["C1"]
    assert res10["status"] == "unverified", res10

    # 11. Round-2 P1 #1: `outcome="success"` with non-zero `bash_exit=1` MUST stay unverified!
    r11 = _fresh("nonzero_exit_success_outcome")
    _, out_sha = _write_file(r11, "out/result.csv", "a,b\n1,2\n")
    _write_file(r11, "scripts/build.py", "print('ok')\n")
    _write_store(r11, [
        _make_obs(r11, "c_exit1", created=[("out/result.csv", out_sha)], pre=1, post=2,
                  outcome="success", bash_exit=1)
    ])
    _write_declared_record(r11, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res11 = cpv.verify_ledger_provenance(ledger, r11, default_mode="strict")["claims"]["C1"]
    assert res11["status"] == "unverified", res11

    # 12. Round-2 P1 #2: Conflicting step tool ("snakemake" inside DVC record) with empty dvc.lock MUST stay unverified!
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

    # 13. Round-2 P1 #3: Drifted declared input MUST still return contradiction even when
    #     single-event script evaluation ran (lacking script digest) or manifest has a gap!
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

    # 14. Round-2 P2 #5: Incomplete journal (`{"post_seq": 2}`) or inverted journal (`pre_seq > post_seq`) MUST stay unverified!
    for j_label, bad_j in (
        ("missing_pre_seq", {"id": "jid-1", "post_seq": 2, "expired": False}),
        ("inverted_seq", {"id": "jid-1", "pre_seq": 5, "post_seq": 2, "expired": False}),
    ):
        rj = _fresh(f"bad_journal_{j_label}")
        _, out_sha = _write_file(rj, "out/result.csv", "a,b\n1,2\n")
        _write_file(rj, "scripts/build.py", "print('ok')\n")
        obs_path_j = io.observations_path(rj / ".mycelium", "claude", "s1")
        obs_path_j.parent.mkdir(parents=True, exist_ok=True)
        obs_j = _make_obs(rj, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2, journal=bad_j)
        obs_path_j.write_text(json.dumps(obs_j) + "\n", encoding="utf-8")
        _write_declared_record(rj, [
            _declared_step(
                inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
                outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
            )
        ])
        resj = cpv.verify_ledger_provenance(ledger, rj, default_mode="strict")["claims"]["C1"]
        assert resj["status"] == "unverified", (j_label, resj)

    # 15. Round-3 P1 #1: Upstream step tool mismatch ("snakemake" inside DVC record) when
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

    # 16. Round-3 P1 #2a: Duplicate observation (success FIRST, failure SECOND) MUST stay unverified!
    r16 = _fresh("dup_obs_success_then_fail")
    _, out_sha = _write_file(r16, "out/result.csv", "a,b\n1,2\n")
    _write_file(r16, "scripts/build.py", "print('ok')\n")
    ok_obs = _make_obs(r16, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2, outcome="success", bash_exit=0)
    fail_obs = _make_obs(r16, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2, outcome="failure", bash_exit=1)
    _write_store(r16, [ok_obs, fail_obs])
    _write_declared_record(r16, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res16 = cpv.verify_ledger_provenance(ledger, r16, default_mode="strict")["claims"]["C1"]
    assert res16["status"] == "unverified", res16

    # 17. Round-3 P1 #2b: Linked manifest `skipped` record carrying `bash_exit=1` MUST stay unverified!
    r17 = _fresh("linked_failed_skip")
    _, out_sha = _write_file(r17, "out/result.csv", "a,b\n1,2\n")
    _write_file(r17, "scripts/build.py", "print('ok')\n")
    _write_store(r17, [_make_obs(r17, "c1", created=[("out/result.csv", out_sha)], pre=1, post=2)])
    (r17 / ".living" / "log" / "data-lineage" / "m17.json").write_text(
        json.dumps({
            "schema": "mycelium.data_lineage.v1",
            "session_id": "m17",
            "repo_root": str(r17),
            "actions": [],
            "data_commands": [],
            "skipped": [{
                "skip_id": "sk_fail",
                "skip_reason": "script-unreadable",
                "host_session_id": "s1",
                "observation_id": "claude:c1",
                "bash_exit": 1,
                "ts": "2026-12-17T12:00:00Z",
            }],
            "observations": [],
            "summary": {},
        }),
        encoding="utf-8",
    )
    _write_declared_record(r17, [
        _declared_step(
            inputs=[_declared_file("scripts/build.py", "print('ok')\n", "matches-run")],
            outputs=[_declared_file("out/result.csv", "a,b\n1,2\n", "matches-run")],
        )
    ])
    res17 = cpv.verify_ledger_provenance(ledger, r17, default_mode="strict")["claims"]["C1"]
    assert res17["status"] == "unverified", res17

    # 18. Round-4 P1: Standalone DVC directory output verification (with no dvc.lock) MUST
    #     validate parent `.dir` cryptographic digest (valid -> verified; wrong parent digest
    #     or incomplete member list -> unverified).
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
