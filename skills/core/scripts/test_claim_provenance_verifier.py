"""Tests for claim_provenance_verifier.py — read-only mechanical provenance & report-value verifier."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import claim_ledger as cl  # noqa: E402
import claim_provenance_verifier as cpv  # noqa: E402
import export_declared_steps as eds  # noqa: E402
import extract_data_lineage as stop  # noqa: E402
import extract_data_lineage_event as hook_ev  # noqa: E402
import io_observer as io  # noqa: E402
import lineage_index as li  # noqa: E402

JID = "j" * 32
_UNSET = object()


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_text(text: str) -> str:
    return sha_bytes(text.encode("utf-8"))


def write_file(repo: Path, rel: str, text: str) -> tuple[Path, str]:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path, sha_text(text)


def write_manifest(
    repo: Path,
    name: str,
    *,
    actions: list[dict[str, Any]] | None = None,
    data_commands: list[dict[str, Any]] | None = None,
    observations: list[dict[str, Any]] | None = None,
    skipped: list[dict[str, Any]] | None = None,
    summary: dict[str, Any] | None = None,
    repo_root: str | None = None,
) -> Path:
    manifest = {
        "schema": stop.MANIFEST_SCHEMA,
        "session_id": name,
        "repo_root": repo_root if repo_root is not None else str(repo),
        "actions": actions or [],
        "data_commands": data_commands or [],
        "skipped": skipped or [],
        "observations": observations or [],
        "summary": summary or {},
    }
    path = repo / ".living" / "log" / "data-lineage" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def synthesize_journal(repo: Path, records: list[dict[str, Any]], *, state_dir: Path | None = None) -> None:
    sdir = state_dir or (repo / ".mycelium")
    journal = io.journal_path(sdir)
    existing = io._journal_records(journal) if journal.exists() else []
    if any(r.get("jid") not in (None, JID) for r in existing):
        return
    known = {(r.get("call"), r.get("ev")) for r in existing}
    lines: list[dict[str, Any]] = []
    for record in records:
        bound = record.get("journal")
        if not isinstance(bound, dict) or bound.get("id") != JID:
            continue
        call = str(record.get("observation_id") or "").partition(":")[2]
        session = record.get("host_session_id") or "s1"
        tool = record.get("tool") or ("Edit" if record.get("status") == "edit" else "Bash")
        background = record.get("status") == "background"
        base = {
            "call": call,
            "host": "claude",
            "session": session,
            "tool": tool,
            "jid": JID,
            "background": background,
            "wall_ns": 0,
        }
        if isinstance(bound.get("pre_seq"), int) and (call, "pre") not in known:
            lines.append({**base, "seq": bound["pre_seq"], "ev": "pre"})
        post = bound.get("post_seq")
        if isinstance(post, int) and (call, "post") not in known:
            event = "expire" if bound.get("expired") else ("launch" if background else "post")
            lines.append({**base, "seq": post, "ev": event, "observe": True})
    if lines:
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open("a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")


def write_store(
    repo: Path,
    records: list[dict[str, Any]],
    *,
    session: str = "s1",
    state_dir: Path | None = None,
) -> None:
    sdir = state_dir or (repo / ".mycelium")
    path = io.observations_path(sdir, "claude", session)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    synthesize_journal(repo, records, state_dir=sdir)


def make_obs(
    repo: Path,
    call: str,
    *,
    created: list[tuple[str, str | None]] = (),
    modified: list[tuple[str, str | None]] = (),
    deleted: list[str] = (),
    edited: list[tuple[str, str | None]] = (),
    pre: int,
    post: int | None,
    status: str = "no-known-overlap",
    tool: str | None = None,
    expired: bool = False,
    jid: str = JID,
    identity_by_path: dict[str, dict[str, int]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    id_map = identity_by_path or {}

    def _entries(items: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p, h in items:
            after: dict[str, Any] = {"sha256": h, "hash_status": "hashed" if h else "pending"}
            if p in id_map:
                after["identity"] = id_map[p]
            out.append({"path": p, "before": None, "after": after})
        return out

    record: dict[str, Any] = {
        "kind": "observation",
        "version": 2,
        "observation_id": f"claude:{call}",
        "host": "claude",
        "host_session_id": "s1",
        "tool": tool or ("Edit" if edited else "Bash"),
        "status": status,
        "observed_at": f"2026-12-01T10:00:{pre:02d}Z",
        "repo_root": os.path.realpath(repo),
        "journal": {"id": jid, "pre_seq": pre, "post_seq": post, "expired": expired},
        "scope": {"unwatched": []},
        "changes": {
            "created": _entries(created),
            "modified": _entries(modified),
            "deleted": [{"path": p, "before": None, "after": None} for p in deleted],
            "metadata_only": [],
            "rename_candidates": [],
            "counts": {},
            "capped": False,
        },
    }
    if edited:
        record["status"] = "edit"
        record["outcome"] = "success"
        record["changes"] = {"edited": _entries(edited), "deleted": [], "refused": []}
    record.update(extra)
    return record


def make_action(
    repo: Path,
    event_id: str,
    call: str | None,
    *,
    script: str | None,
    script_sha256: str | None = None,
    script_sha256_origin: Any = _UNSET,
    outputs: list[tuple[str, str]] = (),
    inputs: list[tuple[str, str]] = (),
    **extra: Any,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "ts": "2026-12-01T10:00:00Z",
        "event_id": event_id,
        "host": "claude",
        "host_session_id": "s1",
        "repo_root": str(repo),
        "bash_cmd": f"python {script}" if script else "python -c '...'",
        "script": str(repo / script) if script else None,
        "script_sha256": script_sha256,
        "observation_id": f"claude:{call}" if call else None,
        "inputs": [
            {"path": str(repo / p), "rel_path": p, "sha256": h, "hash_origin": "pre-run-proven"}
            for p, h in inputs
        ],
        "outputs": [
            {"path": str(repo / p), "rel_path": p, "sha256": h, "hash_origin": "hook-post"}
            for p, h in outputs
        ],
    }
    if script_sha256_origin is _UNSET:
        if script_sha256 is not None:
            rec["script_sha256_origin"] = "pre-run-proven"
    elif script_sha256_origin is not None:
        rec["script_sha256_origin"] = script_sha256_origin
    rec.update(extra)
    return rec


def write_declared_record(
    repo: Path,
    steps: list[dict[str, Any]],
    *,
    tool: str = "dvc",
    source: str = "analysis/ef/dvc.yaml",
) -> Path:
    path = repo / eds.record_path(tool, source)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render(tool, source, steps), encoding="utf-8")
    return path


def make_declared_step(
    *,
    step_id: str = "dvc:analysis/ef/dvc.yaml:prepare",
    inputs: list[dict[str, Any]] = (),
    outputs: list[dict[str, Any]] = (),
) -> dict[str, Any]:
    tool, workflow, name = step_id.split(":")
    return {
        "step_id": step_id,
        "tool": tool,
        "step": name,
        "workflow_file": workflow,
        "inputs": list(inputs),
        "outputs": list(outputs),
    }


def make_declared_file(
    path: str,
    content: str | None,
    status: str = "matches-run",
    *,
    tool_hash: dict[str, str] | None = None,
    params_sha256: str | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "path": path,
        "sha256": sha_text(content) if content is not None else None,
        "size_bytes": len(content.encode("utf-8")) if content is not None else None,
        "hash_status": status,
    }
    if tool_hash is not None:
        rec["tool_hash"] = dict(tool_hash)
    if params_sha256 is not None:
        rec["params_sha256"] = params_sha256
    return rec


def make_number_entry(
    key: str,
    value: Any,
    *,
    source_path: str | None = None,
    source_sha256: str | None = None,
    locator: Any = None,
    sources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"key": key, "value": value}
    if sources is not None:
        entry["sources"] = sources
    elif source_path is not None:
        entry["source"] = {
            "path": source_path,
            "sha256": source_sha256,
            "locator": locator if locator is not None else "row=r1,col=val",
        }
    return entry


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".living").mkdir(parents=True)
    return root


# ---------------------------------------------------------------------------
# 1. Happy paths & transitive coverage & deterministic re-runs
# ---------------------------------------------------------------------------


def test_happy_path_sole_observed_write_and_fresh_numbers(repo: Path) -> None:
    _, script_sha = write_file(repo, "analysis/ef/scripts/run.py", "print('ok')\n")
    _, table_sha = write_file(repo, "analysis/ef/outputs/results.csv", "k,v\na,42\n")
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "effect_size",
                    42,
                    source_path="analysis/ef/outputs/results.csv",
                    source_sha256=table_sha,
                )
            ]
        }),
    )
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/results.csv", table_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(
                repo,
                "e1",
                "c1",
                script="analysis/ef/scripts/run.py",
                script_sha256=script_sha,
            )
        ],
    )
    ledger = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Main effect holds",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
            )
        ],
    )

    for mode in cpv.PROVENANCE_MODES:
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        c1 = res["claims"]["C1"]
        assert c1["status"] == "verified"
        assert c1["contradictions"] == []
        assert c1["unverified"] == []
        assert c1["blocking_reasons"] == []
        assert c1["advisory_warnings"] == []
        assert len(c1["tables"]) == 1 and c1["tables"][0]["code"] == "observed_sole_script_verified"
        assert len(c1["value_bindings"]) == 1 and c1["value_bindings"][0]["status"] == "verified"
        assert res["summary"] == {
            "verified": 1,
            "unverified": 0,
            "contradiction": 0,
            "not_applicable": 0,
            "total_contradictions": 0,
            "total_unverified": 0,
        }


def test_sha256_prefixed_script_hash_is_accepted(repo: Path) -> None:
    _, script_sha = write_file(repo, "scripts/fit.py", "x = 1\n")
    _, table_sha = write_file(repo, "outputs/fit.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/fit.csv", table_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(
                repo,
                "e1",
                "c1",
                script="scripts/fit.py",
                script_sha256=f"sha256:{script_sha.upper()}",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Prefixed hash", scripts=["scripts/fit.py"], tables=["outputs/fit.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C1"]["blocking_reasons"] == []


def test_deterministic_rerun_credits_latest_journal_write(repo: Path) -> None:
    # Call 1 runs script v1 -> writes H1; script is edited to v2 and re-run -> writes identical H1.
    # lineage_index leaves both writes `current`; verifier must credit the latest journal-ordered run.
    v1_sha = sha_text("# v1\nprint(1)\n")
    _, v2_sha = write_file(repo, "scripts/det.py", "# v2\nprint(1)\n")
    _, table_sha = write_file(repo, "outputs/det.csv", "val\n1\n")
    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("outputs/det.csv", table_sha)], pre=1, post=2),
            make_obs(repo, "c2", modified=[("outputs/det.csv", table_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1", "c1", script="scripts/det.py", script_sha256=v1_sha),
            make_action(repo, "e2", "c2", script="scripts/det.py", script_sha256=v2_sha),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Deterministic rerun", scripts=["scripts/det.py"], tables=["outputs/det.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C1"]["tables"][0]["call"] == "s1|claude:c2"


def test_transitive_upstream_producer_and_checks_allowed(repo: Path) -> None:
    _, prep_sha = write_file(repo, "scripts/prep.py", "prep = True\n")
    _, chk_sha = write_file(repo, "scripts/check_qc.py", "chk = True\n")
    write_file(repo, "scripts/plot.py", "plot = True\n")
    _, clean_sha = write_file(repo, "outputs/clean.csv", "x\n1\n")
    _, qc_sha = write_file(repo, "outputs/qc.csv", "ok\n1\n")

    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("outputs/clean.csv", clean_sha)], pre=1, post=2),
            make_obs(repo, "c2", created=[("outputs/qc.csv", qc_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1", "c1", script="scripts/prep.py", script_sha256=prep_sha),
            make_action(repo, "e2", "c2", script="scripts/check_qc.py", script_sha256=chk_sha),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Upstream prep",
                scripts=["scripts/prep.py"],
                checks=["scripts/check_qc.py"],
                tables=["outputs/clean.csv"],
            ),
            cl.Claim(
                id="C2",
                title="Downstream uses upstream tables",
                depends_on_claims=["C1"],
                scripts=["scripts/plot.py"],
                tables=["outputs/clean.csv", "outputs/qc.csv"],
            ),
            cl.Claim(
                id="C3",
                title="Unrelated claim without C1 dependency",
                scripts=["scripts/plot.py"],
                tables=["outputs/clean.csv"],
            ),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C2"]["status"] == "verified"
    assert res["claims"]["C3"]["status"] == "contradiction"
    assert res["claims"]["C3"]["contradictions"][0]["code"] == "undeclared_observed_producer"


# ---------------------------------------------------------------------------
# 2. Positive mechanical contradictions
# ---------------------------------------------------------------------------


def test_producer_script_drifted_is_contradiction(repo: Path) -> None:
    _, old_sha = write_file(repo, "scripts/model.py", "beta = 1.0\n")
    _, table_sha = write_file(repo, "outputs/model.csv", "beta\n1.0\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/model.csv", table_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/model.py", script_sha256=old_sha)],
    )
    # Edit script after table was written without rerunning.
    _, new_sha = write_file(repo, "scripts/model.py", "beta = 2.0\n")
    assert old_sha != new_sha

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Drifted script", scripts=["scripts/model.py"], tables=["outputs/model.csv"])]
    )
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res_nc["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "producer_script_drifted"
    assert c1["contradictions"][0]["recorded_sha256"] == old_sha
    assert c1["contradictions"][0]["disk_sha256"] == new_sha
    assert len(c1["blocking_reasons"]) == 1
    assert c1["advisory_warnings"] == []

    # Under advisory mode, contradictions never block.
    res_adv = cpv.verify_ledger_provenance(ledger, repo, default_mode="advisory")
    assert res_adv["claims"]["C1"]["status"] == "contradiction"
    assert res_adv["claims"]["C1"]["blocking_reasons"] == []
    assert len(res_adv["claims"]["C1"]["advisory_warnings"]) == 1


def test_undeclared_observed_producer_is_contradiction(repo: Path) -> None:
    write_file(repo, "scripts/declared.py", "a = 1\n")
    _, rogue_sha = write_file(repo, "scripts/rogue.py", "a = 2\n")
    _, table_sha = write_file(repo, "outputs/res.csv", "a\n2\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/res.csv", table_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/rogue.py", script_sha256=rogue_sha)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Rogue writer", scripts=["scripts/declared.py"], tables=["outputs/res.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "undeclared_observed_producer"
    assert c1["contradictions"][0]["script"] == "scripts/rogue.py"
    assert len(c1["blocking_reasons"]) == 1


@pytest.mark.parametrize("tool_name", ["Edit", "Write", "MultiEdit", "write_file", "edit_file", "apply_patch"])
def test_direct_edit_tool_overwrite_is_contradiction(repo: Path, tool_name: str) -> None:
    write_file(repo, "scripts/run.py", "x = 1\n")
    _, table_sha = write_file(repo, "outputs/table.csv", "x\n999\n")
    write_store(
        repo,
        [make_obs(repo, "c1", edited=[("outputs/table.csv", table_sha)], pre=1, post=2, tool=tool_name)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Manual table edit", scripts=["scripts/run.py"], tables=["outputs/table.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "table_written_by_direct_edit"
    assert len(c1["blocking_reasons"]) == 1


def test_table_changed_outside_complete_record_is_contradiction(repo: Path) -> None:
    _, script_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, old_table_sha = write_file(repo, "outputs/table.csv", "x\n1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/table.csv", old_table_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=script_sha)],
    )
    # Tamper with table on disk outside observation hooks.
    write_file(repo, "outputs/table.csv", "x\n999999\n")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Tampered outside record", scripts=["scripts/run.py"], tables=["outputs/table.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "table_changed_outside_record"
    assert len(c1["blocking_reasons"]) == 1


def test_missing_and_unsafe_tables_are_contradictions(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.csv"
    outside.write_text("x\n1\n", encoding="utf-8")
    (repo / "outputs").mkdir(parents=True)
    (repo / "outputs" / "link.csv").symlink_to(outside)
    (repo / "outputs" / "adir").mkdir()
    outside_dir = tmp_path / "ext_dir"
    outside_dir.mkdir()
    (outside_dir / "t.csv").write_text("x\n1\n", encoding="utf-8")
    (repo / "linked_dir").symlink_to(outside_dir, target_is_directory=True)

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_MISSING", title="Missing", tables=["outputs/nope.csv"]),
            cl.Claim(id="C_SYMLINK", title="Symlink file", tables=["outputs/link.csv"]),
            cl.Claim(id="C_DIRLINK", title="Symlink dir", tables=["linked_dir/t.csv"]),
            cl.Claim(id="C_TRAV", title="Traversal", tables=["../outside.csv"]),
            cl.Claim(id="C_ABS", title="Absolute", tables=[str(outside)]),
            cl.Claim(id="C_NUL", title="NUL byte", tables=["outputs/bad\x00.csv"]),
            cl.Claim(id="C_DIR", title="Directory", tables=["outputs/adir"]),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C_MISSING"]["contradictions"][0]["code"] == "table_missing"
    for cid in ("C_SYMLINK", "C_DIRLINK", "C_TRAV", "C_ABS", "C_NUL", "C_DIR"):
        c = res["claims"][cid]
        assert c["status"] == "contradiction", cid
        assert c["contradictions"][0]["code"] == "table_unsafe_path", cid
        assert len(c["blocking_reasons"]) == 1, cid


def test_superseded_bad_write_cleared_by_fresh_declared_run(repo: Path) -> None:
    _, ok_sha = write_file(repo, "scripts/ok.py", "x = 2\n")
    _, old_sha = write_file(repo, "outputs/t.csv", "x\n1\n")
    _, new_sha = write_file(repo, "outputs/t.csv", "x\n2\n")
    write_store(
        repo,
        [
            make_obs(repo, "c1", edited=[("outputs/t.csv", old_sha)], pre=1, post=2, tool="Edit"),
            make_obs(repo, "c2", modified=[("outputs/t.csv", new_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e2", "c2", script="scripts/ok.py", script_sha256=ok_sha)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Rerun fixes edit", scripts=["scripts/ok.py"], tables=["outputs/t.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"


# ---------------------------------------------------------------------------
# 3. Fable C2 Guardrail: incomplete/lossy records MUST stay `unverified`
# ---------------------------------------------------------------------------


def _assert_unverified_three_modes(
    ledger: cl.ClaimLedger,
    repo: Path,
    cid: str,
    expected_code: str,
) -> None:
    res_adv = cpv.verify_ledger_provenance(ledger, repo, default_mode="advisory")
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")

    for res in (res_adv, res_nc, res_strict):
        c = res["claims"][cid]
        assert c["status"] == "unverified", c
        assert c["contradictions"] == [], c
        assert any(u["code"] == expected_code for u in c["unverified"]), c["unverified"]

    # Advisory & no-contradictions: NEVER block on unverified!
    assert res_adv["claims"][cid]["blocking_reasons"] == []
    assert len(res_adv["claims"][cid]["advisory_warnings"]) >= 1
    assert res_nc["claims"][cid]["blocking_reasons"] == []
    assert len(res_nc["claims"][cid]["advisory_warnings"]) >= 1

    # Strict: blocks on unverified!
    assert len(res_strict["claims"][cid]["blocking_reasons"]) >= 1
    assert res_strict["claims"][cid]["advisory_warnings"] == []


def test_fable_c2_no_observations_stays_unverified(repo: Path) -> None:
    write_file(repo, "scripts/c2.py", "print('c2')\n")
    write_file(repo, "outputs/c2.csv", "a,1\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="No obs store", scripts=["scripts/c2.py"], tables=["outputs/c2.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C2", "no_observations")


def test_fable_c2_no_recorded_write_with_store_stays_unverified(repo: Path) -> None:
    write_file(repo, "scripts/c2.py", "print('c2')\n")
    write_file(repo, "outputs/c2.csv", "a,1\n")
    _, other_sha = write_file(repo, "outputs/other.csv", "b,2\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/other.csv", other_sha)], pre=1, post=2)])
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Unrecorded file", scripts=["scripts/c2.py"], tables=["outputs/c2.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C2", "no_recorded_write")


def test_fable_c2_inline_shell_variable_unattributed_bash_stays_unverified(repo: Path) -> None:
    # S=scripts/c2.py; python $S -> observer captures sole write, manifest has no linked script event.
    write_file(repo, "scripts/c2.py", "print('c2')\n")
    _, c2_sha = write_file(repo, "outputs/c2.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/c2.csv", c2_sha)], pre=1, post=2)])
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="Inline var bash", scripts=["scripts/c2.py"], tables=["outputs/c2.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C2", "unattributed_bash_write")


def test_fable_c2_overlapping_and_background_writes_stay_unverified(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/c2.py", "print('c2')\n")
    _, c2_sha = write_file(repo, "outputs/c2.csv", "a,1\n")
    _, bg_sha = write_file(repo, "outputs/bg.csv", "b,2\n")
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c1",
                created=[("outputs/c2.csv", c2_sha)],
                pre=1,
                post=4,
                status="overlap",
                overlapping=[{"call": "other", "host": "claude", "session": "s1"}],
            ),
            make_obs(
                repo,
                "c2",
                created=[("outputs/bg.csv", bg_sha)],
                pre=5,
                post=6,
                status="overlap",
                overlapping=[{"call": "bg1", "host": "claude", "session": "s1", "background": True}],
            ),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1", "c1", script="scripts/c2.py", script_sha256=s_sha),
            make_action(repo, "e2", "c2", script="scripts/c2.py", script_sha256=s_sha),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_OVERLAP", title="Overlap", scripts=["scripts/c2.py"], tables=["outputs/c2.csv"]),
            cl.Claim(id="C_BG", title="Background beside", scripts=["scripts/c2.py"], tables=["outputs/bg.csv"]),
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C_OVERLAP", "observed_write_shared")
    _assert_unverified_three_modes(ledger, repo, "C_BG", "observed_write_uncertain")


def test_fable_c2_inferred_only_and_missing_or_sanitized_script_sha_stay_unverified(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_inf_sha = write_file(repo, "outputs/inferred.csv", "i,1\n")
    _, t_nosha_sha = write_file(repo, "outputs/nosha.csv", "n,1\n")
    _, t_san_sha = write_file(repo, "outputs/san.csv", "s,1\n")

    write_store(
        repo,
        [
            make_obs(repo, "c2", created=[("outputs/nosha.csv", t_nosha_sha)], pre=1, post=2),
            make_obs(repo, "c3", created=[("outputs/san.csv", t_san_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1", None, script="scripts/run.py", script_sha256=s_sha, outputs=[("outputs/inferred.csv", t_inf_sha)]),
            make_action(repo, "e2", "c2", script="scripts/run.py", script_sha256=None),
            make_action(
                repo,
                "e3",
                "c3",
                script="scripts/run.py",
                script_sha256="f" * 64,
                script_sha256_of="sanitized",
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_INF", title="Inferred", scripts=["scripts/run.py"], tables=["outputs/inferred.csv"]),
            cl.Claim(id="C_NOSHA", title="Legacy missing sha", scripts=["scripts/run.py"], tables=["outputs/nosha.csv"]),
            cl.Claim(id="C_SAN", title="Sanitized sha", scripts=["scripts/run.py"], tables=["outputs/san.csv"]),
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C_INF", "inferred_write_only")
    _assert_unverified_three_modes(ledger, repo, "C_NOSHA", "producer_script_sha256_missing")
    _assert_unverified_three_modes(ledger, repo, "C_SAN", "producer_script_sha256_sanitized")


def test_conflicting_duplicate_event_ids_degrade_to_unverified(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "dup-ev", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )
    write_manifest(
        repo,
        "m2",
        actions=[make_action(repo, "dup-ev", "c1", script="scripts/run.py", script_sha256="0" * 64)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Duplicate conflicting event", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "conflicting_manifest_event_metadata")


def test_coverage_gap_prevents_false_changed_outside_record(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, old_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", old_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha),
            # Unbounded observation-unavailable gap in the checkout.
            make_action(repo, "e-gap", None, script="scripts/run.py", observation_status="unavailable"),
        ],
    )
    # File changed on disk, but the record has a repo gap -> cannot prove changed-outside-record!
    write_file(repo, "outputs/t.csv", "a,2\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Gap hides change", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "disk_bytes_unattributed_incomplete_record")


def test_nonzero_exit_prevents_false_verified(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "partial\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha, bash_exit=1)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Failed script", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "producer_nonzero_exit")


# ---------------------------------------------------------------------------
# 4. Pending observed writes resolved via file identity
# ---------------------------------------------------------------------------


def test_pending_observed_write_resolved_by_identity(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    t_path, _ = write_file(repo, "outputs/big.csv", "x\n12345\n")
    st = os.lstat(t_path)
    ident = {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
    }
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c1",
                created=[("outputs/big.csv", None)],
                pre=1,
                post=2,
                identity_by_path={"outputs/big.csv": ident},
            )
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Pending write", scripts=["scripts/run.py"], tables=["outputs/big.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"

    # If the file is replaced afterward so identity no longer matches, it degrades to unverified.
    write_file(repo, "outputs/big.csv", "x\n999999999\n")
    res2 = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res2["claims"]["C1"]["status"] == "unverified"
    assert res2["claims"]["C1"]["blocking_reasons"] == []


# ---------------------------------------------------------------------------
# 5. Multi-event Bash calls (`python a.py && python b.py`)
# ---------------------------------------------------------------------------


def test_multi_event_bash_call_all_verified_all_bad_or_mixed(repo: Path) -> None:
    _, a_sha = write_file(repo, "scripts/a.py", "a = 1\n")
    _, b_sha = write_file(repo, "scripts/b.py", "b = 2\n")
    _, r1_sha = write_file(repo, "scripts/r1.py", "r = 1\n")
    _, r2_sha = write_file(repo, "scripts/r2.py", "r = 2\n")
    _, t1_sha = write_file(repo, "outputs/t1.csv", "1\n")
    _, t2_sha = write_file(repo, "outputs/t2.csv", "2\n")
    _, t3_sha = write_file(repo, "outputs/t3.csv", "3\n")

    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("outputs/t1.csv", t1_sha)], pre=1, post=2),
            make_obs(repo, "c2", created=[("outputs/t2.csv", t2_sha)], pre=3, post=4),
            make_obs(repo, "c3", created=[("outputs/t3.csv", t3_sha)], pre=5, post=6),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1a", "c1", script="scripts/a.py", script_sha256=a_sha),
            make_action(repo, "e1b", "c1", script="scripts/b.py", script_sha256=b_sha),
            make_action(repo, "e2a", "c2", script="scripts/r1.py", script_sha256=r1_sha),
            make_action(repo, "e2b", "c2", script="scripts/r2.py", script_sha256=r2_sha),
            make_action(repo, "e3a", "c3", script="scripts/a.py", script_sha256=a_sha),
            make_action(repo, "e3b", "c3", script="scripts/b.py", script_sha256=None),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_OK", title="All ok", scripts=["scripts/a.py", "scripts/b.py"], tables=["outputs/t1.csv"]),
            cl.Claim(id="C_BAD", title="All undeclared", scripts=["scripts/a.py"], tables=["outputs/t2.csv"]),
            cl.Claim(id="C_MIX", title="Mixed", scripts=["scripts/a.py", "scripts/b.py"], tables=["outputs/t3.csv"]),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    for cid in ("C_OK", "C_BAD", "C_MIX"):
        assert res["claims"][cid]["status"] == "unverified", cid
        assert res["claims"][cid]["contradictions"] == [], cid
        assert res["claims"][cid]["unverified"][0]["code"] == "compound_or_unisolated_shell_call", cid
        assert res["claims"][cid]["blocking_reasons"] == [], cid


# ---------------------------------------------------------------------------
# 6. Declared Snakemake / DVC steps
# ---------------------------------------------------------------------------


def test_dvc_matches_run_verified_vs_changed_since_run_contradiction_vs_at_export_unverified(repo: Path) -> None:
    write_file(repo, "data/in.csv", "x\n1\n")
    write_file(repo, "analysis/ef/outputs/verified.csv", "ok\n")
    write_file(repo, "analysis/ef/outputs/drifted.csv", "edited\n")
    write_file(repo, "analysis/ef/outputs/at_export.csv", "exp\n")

    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_ok",
                inputs=[make_declared_file("data/in.csv", "x\n1\n", "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/verified.csv", "ok\n", "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_drift",
                inputs=[],
                outputs=[make_declared_file("analysis/ef/outputs/drifted.csv", "edited\n", "changed-since-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_exp",
                inputs=[],
                outputs=[make_declared_file("analysis/ef/outputs/at_export.csv", "exp\n", "at-export")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_OK", title="DVC verified", tables=["analysis/ef/outputs/verified.csv"]),
            cl.Claim(id="C_DRIFT", title="DVC drifted", tables=["analysis/ef/outputs/drifted.csv"]),
            cl.Claim(id="C_EXP", title="DVC at-export", tables=["analysis/ef/outputs/at_export.csv"]),
        ]
    )
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_nc["claims"]["C_OK"]["status"] == "verified"
    assert res_nc["claims"]["C_OK"]["tables"][0]["code"] == "declared_tool_verified"

    assert res_nc["claims"]["C_DRIFT"]["status"] == "contradiction"
    assert res_nc["claims"]["C_DRIFT"]["contradictions"][0]["code"] == "declared_output_drifted"
    assert len(res_nc["claims"]["C_DRIFT"]["blocking_reasons"]) == 1
    assert res_nc["claims"]["C_DRIFT"]["unverified"] == []

    assert res_nc["claims"]["C_EXP"]["status"] == "unverified"
    assert res_nc["claims"]["C_EXP"]["unverified"][0]["code"] == "declared_at_export"
    assert res_nc["claims"]["C_EXP"]["blocking_reasons"] == []

    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["claims"]["C_OK"]["blocking_reasons"] == []
    assert len(res_strict["claims"]["C_EXP"]["blocking_reasons"]) == 1


def test_dvc_params_changed_input_is_contradiction_while_missing_input_is_unverified(repo: Path) -> None:
    p_text = "p\n"
    p_md5 = hashlib.md5(p_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/pdrift.csv", p_text)
    write_file(repo, "analysis/ef/outputs/sparse.csv", "s\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  s_params:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  s_params:\n    cmd: python fit.py\n    params:\n      ../../params.yaml:\n        alpha: 1\n"
        f"    outs:\n    - path: outputs/pdrift.csv\n      hash: md5\n      md5: {p_md5}\n      size: {len(p_text.encode('utf-8'))}\n",
    )
    write_file(repo, "params.yaml", "alpha: 2\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_params",
                inputs=[
                    make_declared_file(
                        "params.yaml",
                        None,
                        "params-changed",
                        params_sha256=eds.params_fingerprint({"alpha": 1}),
                    )
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/pdrift.csv",
                        p_text,
                        "matches-run",
                        tool_hash={"md5": p_md5},
                    )
                ],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_sparse",
                inputs=[make_declared_file("data/huge.fastq", None, "missing")],
                outputs=[make_declared_file("analysis/ef/outputs/sparse.csv", "s\n", "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_PDRIFT", title="Params changed", tables=["analysis/ef/outputs/pdrift.csv"]),
            cl.Claim(id="C_SPARSE", title="Sparse checkout", tables=["analysis/ef/outputs/sparse.csv"]),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C_PDRIFT"]["status"] == "contradiction"
    assert res["claims"]["C_PDRIFT"]["contradictions"][0]["code"] == "declared_param_drifted"
    assert len(res["claims"]["C_PDRIFT"]["blocking_reasons"]) == 1

    assert res["claims"]["C_SPARSE"]["status"] == "unverified"
    assert res["claims"]["C_SPARSE"]["unverified"][0]["code"] == "declared_input_unverified"
    assert res["claims"]["C_SPARSE"]["blocking_reasons"] == []


def test_observed_write_joined_with_tool_verified_declared_step_verifies_without_script_sha(repo: Path) -> None:
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: python prepare.py\n")
    _, out_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", out_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/ef/dvc.yaml", script_sha256=None)],
    )
    write_declared_record(
        repo,
        [make_declared_step(outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")])],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="DVC observed join",
                scripts=["analysis/ef/scripts/prepare.py"],
                tables=["analysis/ef/outputs/clean.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"


def test_standalone_declared_write_verifies_even_if_earlier_observed_write_differs(repo: Path) -> None:
    """Tier-1 authoritative declared provenance: an earlier observed draft write with
    different bytes does not veto a clean `declared-tool-verified` step matching disk."""
    _, cur_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    other_sha = sha_text("DIFFERENT\n")
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", other_sha)], pre=1, post=2)])
    write_declared_record(
        repo,
        [make_declared_step(outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")])],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Draft observed vs verified DVC", tables=["analysis/ef/outputs/clean.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"
    assert res["claims"]["C1"]["tables"][0]["disk_sha256"] == cur_sha


# ---------------------------------------------------------------------------
# 7. Report-value bindings (auto-discovered & explicit)
# ---------------------------------------------------------------------------


def test_auto_discovered_stale_number_contradicts_even_when_table_lineage_verified(repo: Path) -> None:
    _, s_sha = write_file(repo, "analysis/qc/scripts/qc.py", "print('qc')\n")
    _, t_sha = write_file(repo, "analysis/qc/outputs/cell_qc.csv", "n\n900\n")
    _, other_sha = write_file(repo, "analysis/qc/outputs/other.csv", "n\n10\n")
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/qc/outputs/cell_qc.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/qc/scripts/qc.py", script_sha256=s_sha)],
    )
    # Register a stale value for cell_qc.csv (old hash), plus an unrelated stale value for other.csv.
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "n_cells",
                    812,
                    source_path="analysis/qc/outputs/cell_qc.csv",
                    source_sha256=sha_text("n\n812\n"),
                ),
                make_number_entry(
                    "other_metric",
                    5,
                    source_path="analysis/qc/outputs/other.csv",
                    source_sha256=sha_text("n\n5\n"),
                ),
                make_number_entry("unlinked_other", 99),
            ]
        }),
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="QC cell count",
                report="analysis/qc/reports/report.md",
                scripts=["analysis/qc/scripts/qc.py"],
                tables=["analysis/qc/outputs/cell_qc.csv"],
            ),
            cl.Claim(
                id="C_OTHER",
                title="Other table fresh check",
                tables=["analysis/qc/outputs/other.csv"],
            ),
        ]
    )
    # Make other.csv match only on C1 filtering check: C1 must only see n_cells (1 entry, not 3).
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["tables"][0]["status"] == "verified"
    assert c1["status"] == "contradiction"
    assert len(c1["value_bindings"]) == 1
    assert c1["value_bindings"][0]["checked_entries"] == 1
    assert c1["contradictions"][0]["code"] == "report_value_stale_value"
    assert c1["contradictions"][0]["number_id"] == "n_cells"
    assert len(c1["blocking_reasons"]) == 1
    assert other_sha != sha_text("n\n5\n")


def test_auto_discovered_report_manifest_and_sources_list(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t1_sha = write_file(repo, "outputs/t1.csv", "a,1\n")
    write_file(repo, "outputs/t2.csv", "b,2\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t1.csv", t1_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )
    write_file(
        repo,
        "reports/.manifest.json",
        json.dumps({
            "numbers": [
                {
                    "id": "ratio",
                    "value": 0.5,
                    "sources": [
                        {"path": "outputs/t1.csv", "sha256": t1_sha, "locator": "row=1"},
                        {"path": "outputs/t2.csv", "sha256": sha_text("b,OLD\n"), "locator": "row=1"},
                    ],
                }
            ]
        }),
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Multi-source number",
                report="reports/summary.md",
                scripts=["scripts/run.py"],
                tables=["outputs/t1.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "contradiction"
    assert res["claims"]["C1"]["contradictions"][0]["code"] == "report_value_stale_value"


def test_auto_discovered_malformed_json_emits_unverified_and_symlink_is_ignored(repo: Path, tmp_path: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )
    write_file(repo, "outputs/numbers.json", "{broken json")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Malformed auto numbers", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "value_file_malformed")

    # Replace malformed file with a symlink pointing outside repo -> auto-discovery skips it safely.
    outside = tmp_path / "ext_numbers.json"
    outside.write_text("{broken", encoding="utf-8")
    (repo / "outputs" / "numbers.json").unlink()
    (repo / "outputs" / "numbers.json").symlink_to(outside)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C1"]["value_bindings"] == []


def test_explicit_value_files_fresh_unchecked_missing_unsafe_invalid(repo: Path, tmp_path: Path) -> None:
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_file(
        repo,
        "outputs/good.json",
        json.dumps({"values": [make_number_entry("k1", 1, source_path="outputs/t.csv", source_sha256=t_sha)]}),
    )
    write_file(
        repo,
        "outputs/unchecked.json",
        json.dumps({"values": [make_number_entry("legacy_n", 42)]}),
    )
    write_file(repo, "outputs/bad.json", "{not valid json")
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"values": []}), encoding="utf-8")
    (repo / "outputs" / "sym.json").symlink_to(outside)

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_GOOD", title="Explicit fresh"),
            cl.Claim(id="C_UNCHECKED", title="Explicit unchecked"),
            cl.Claim(id="C_MISSING", title="Explicit missing"),
            cl.Claim(id="C_INVALID", title="Explicit invalid"),
            cl.Claim(id="C_SYMLINK", title="Explicit symlink"),
            cl.Claim(id="C_TRAV", title="Explicit traversal"),
            cl.Claim(id="C_NUL", title="Explicit NUL"),
        ]
    )
    vfs = {
        "C_GOOD": ["outputs/good.json"],
        "C_UNCHECKED": ["outputs/unchecked.json"],
        "C_MISSING": ["outputs/nope.json"],
        "C_INVALID": ["outputs/bad.json"],
        "C_SYMLINK": ["outputs/sym.json"],
        "C_TRAV": ["../outside.json"],
        "C_NUL": ["outputs/bad\x00.json"],
    }

    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions", value_files_by_claim=vfs)
    assert res_nc["claims"]["C_GOOD"]["status"] == "verified"
    assert res_nc["claims"]["C_UNCHECKED"]["status"] == "unverified"
    assert res_nc["claims"]["C_UNCHECKED"]["unverified"][0]["code"] == "report_value_unchecked"
    assert res_nc["claims"]["C_UNCHECKED"]["blocking_reasons"] == []
    assert res_nc["claims"]["C_MISSING"]["contradictions"][0]["code"] == "value_file_missing"
    assert res_nc["claims"]["C_INVALID"]["contradictions"][0]["code"] == "value_file_invalid"
    for cid in ("C_SYMLINK", "C_TRAV", "C_NUL"):
        assert res_nc["claims"][cid]["status"] == "contradiction"
        assert res_nc["claims"][cid]["contradictions"][0]["code"] == "value_file_unsafe_path"
        assert len(res_nc["claims"][cid]["blocking_reasons"]) == 1

    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict", value_files_by_claim=vfs)
    assert len(res_strict["claims"]["C_UNCHECKED"]["blocking_reasons"]) == 1


# ---------------------------------------------------------------------------
# 8. Modes, not_applicable, validation, formatting, read-only guarantee
# ---------------------------------------------------------------------------


def test_not_applicable_per_claim_modes_and_format_report(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/ok.py", "x = 1\n")
    _, t_ok_sha = write_file(repo, "outputs/ok.csv", "1\n")
    write_file(repo, "outputs/unv.csv", "2\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/ok.csv", t_ok_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/ok.py", script_sha256=s_sha)],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_NA", title="Conceptual claim without tables"),
            cl.Claim(id="C_OK", title="Verified claim", scripts=["scripts/ok.py"], tables=["outputs/ok.csv"]),
            cl.Claim(id="C_UNV", title="Unverified claim", scripts=["scripts/ok.py"], tables=["outputs/unv.csv"]),
            cl.Claim(id="C_BAD", title="Missing table", tables=["outputs/missing.csv"]),
        ]
    )
    res = cpv.verify_ledger_provenance(
        ledger,
        repo,
        default_mode="advisory",
        claim_modes={"C_UNV": "strict", "C_BAD": "no-contradictions"},
    )
    assert res["claims"]["C_NA"]["status"] == "not_applicable"
    assert res["claims"]["C_OK"]["status"] == "verified"
    assert res["claims"]["C_UNV"]["status"] == "unverified"
    assert res["claims"]["C_UNV"]["mode"] == "strict"
    assert len(res["claims"]["C_UNV"]["blocking_reasons"]) == 1
    assert res["claims"]["C_BAD"]["status"] == "contradiction"
    assert res["claims"]["C_BAD"]["mode"] == "no-contradictions"
    assert len(res["claims"]["C_BAD"]["blocking_reasons"]) == 1
    assert res["summary"] == {
        "verified": 1,
        "unverified": 1,
        "contradiction": 1,
        "not_applicable": 1,
        "total_contradictions": 1,
        "total_unverified": 1,
    }

    report = cpv.format_provenance_report(res)
    assert "[contradiction] C_BAD" in report
    assert "[unverified] C_UNV" in report
    assert "[verified] C_OK" in report
    assert "[n/a] C_NA" in report
    assert "Coverage:" in report
    # Contradictions appear before unverified, which appear before verified and n/a.
    assert report.index("[contradiction]") < report.index("[unverified]") < report.index("[verified]") < report.index("[n/a]")


def test_invalid_modes_and_order_raise_value_error(repo: Path) -> None:
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="T")])
    with pytest.raises(ValueError, match="default_mode"):
        cpv.verify_ledger_provenance(ledger, repo, default_mode="bogus")
    with pytest.raises(ValueError, match="claim"):
        cpv.verify_ledger_provenance(ledger, repo, claim_modes={"C1": "bogus"})
    with pytest.raises(ValueError, match="Unknown claim"):
        cpv.verify_ledger_provenance(ledger, repo, order=["NOPE"])


def test_strictly_read_only_never_creates_mycelium_cache(repo: Path, tmp_path: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", None, script="scripts/run.py", script_sha256=s_sha, outputs=[("outputs/t.csv", t_sha)])],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Read only", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )

    # Case 1: `.mycelium/` does not exist at all -> must not be created.
    assert not (repo / ".mycelium").exists()
    cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert not (repo / ".mycelium").exists()

    # Case 2: Observation store exists under `.mycelium/io/obs`, cache dir `.mycelium/lineage/` does not.
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])
    assert not (repo / ".mycelium" / "lineage").exists()
    cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert not (repo / ".mycelium" / "lineage").exists()
    assert not li.cache_file(repo, repo / ".mycelium").exists()

    # Case 3: Explicit `state_dir` -> no cache written inside `state_dir`.
    ext_state = tmp_path / "custom_state"
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)], state_dir=ext_state)
    cpv.verify_ledger_provenance(ledger, repo, state_dir=ext_state)
    assert not (ext_state / "lineage").exists()


def test_graceful_degradation_when_lineage_index_load_raises(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, t_sha = write_file(repo, "outputs/present.csv", "a,1\n")
    write_file(
        repo,
        "outputs/numbers.json",
        json.dumps({"values": [make_number_entry("k1", 1, source_path="outputs/present.csv", source_sha256=sha_text("OLD"))]}),
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("corrupt index")

    monkeypatch.setattr(cpv, "_build_safe_index_readonly", _boom)
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_PRESENT", title="Present with stale number", tables=["outputs/present.csv"]),
            cl.Claim(id="C_MISSING", title="Missing table", tables=["outputs/absent.csv"]),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert "error" in res["coverage"] and "RuntimeError" in res["coverage"]["error"]
    # Present table lineage is unverified, while stale value STILL triggers contradiction!
    assert res["claims"]["C_PRESENT"]["tables"][0]["code"] == "lineage_index_unavailable"
    assert res["claims"]["C_PRESENT"]["status"] == "contradiction"
    assert res["claims"]["C_PRESENT"]["contradictions"][0]["code"] == "report_value_stale_value"
    # Missing table STILL triggers contradiction!
    assert res["claims"]["C_MISSING"]["status"] == "contradiction"
    assert res["claims"]["C_MISSING"]["contradictions"][0]["code"] == "table_missing"
    assert t_sha != sha_text("OLD")
    report = cpv.format_provenance_report(res)
    assert "Coverage: unavailable" in report


# ---------------------------------------------------------------------------
# 9. Additional adversarial & integration edge cases
# ---------------------------------------------------------------------------


def test_v1_manifest_without_event_id_resolves_script_sha256(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/v1.py", "print('v1')\n")
    _, t_sha = write_file(repo, "outputs/v1.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/v1.csv", t_sha)], pre=1, post=2)])
    act = make_action(repo, "unused", "c1", script="scripts/v1.py", script_sha256=s_sha)
    del act["event_id"]  # v1 manifest without event_id -> synthetic `v1:m1.json#analysis:0`
    write_manifest(repo, "m1", actions=[act])

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="v1 synthetic event id", scripts=["scripts/v1.py"], tables=["outputs/v1.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"


def test_symlinked_manifest_and_lineage_dir_never_followed(repo: Path, tmp_path: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])

    # Place a valid-looking manifest OUTSIDE repo and symlink it into .living/log/data-lineage/.
    outside_manifest = tmp_path / "ext_manifest.json"
    outside_manifest.write_text(
        json.dumps({
            "schema": stop.MANIFEST_SCHEMA,
            "session_id": "ext",
            "repo_root": str(repo),
            "actions": [make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
        }),
        encoding="utf-8",
    )
    lineage_dir = repo / ".living" / "log" / "data-lineage"
    lineage_dir.mkdir(parents=True, exist_ok=True)
    (lineage_dir / "sym.json").symlink_to(outside_manifest)

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Symlinked manifest ignored", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "unverified"
    assert res["claims"]["C1"]["contradictions"] == []


@pytest.mark.parametrize("bad_status", ["changed-since-run", "missing", "unreadable", "params-changed"])
def test_declared_outputs_all_drift_statuses_contradict(repo: Path, bad_status: str) -> None:
    write_file(repo, "analysis/ef/outputs/out.csv", "x\n1\n")
    write_declared_record(
        repo,
        [make_declared_step(outputs=[make_declared_file("analysis/ef/outputs/out.csv", None, bad_status)])],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title=f"Drift {bad_status}", tables=["analysis/ef/outputs/out.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "declared_output_drifted"
    assert c1["contradictions"][0]["hash_status"] == bad_status
    assert len(c1["blocking_reasons"]) == 1


def test_joined_declared_step_drifted_dvc_yaml_and_snakemake_at_export(repo: Path) -> None:
    _, dvc_old = write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: v1\n")
    _, out_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    write_file(repo, "analysis/ef/Snakefile", "rule all:\n  output: 'analysis/ef/outputs/smk.csv'\n")
    _, smk_sha = write_file(repo, "analysis/ef/outputs/smk.csv", "S\n")

    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", out_sha)], pre=1, post=2),
            make_obs(repo, "c2", created=[("analysis/ef/outputs/smk.csv", smk_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(repo, "e1", "c1", script="analysis/ef/dvc.yaml", script_sha256=dvc_old),
            make_action(repo, "e2", "c2", script="analysis/ef/Snakefile", script_sha256=None),
        ],
    )
    # Edit dvc.yaml after the run -> producer_script_drifted!
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: v2\n")
    write_declared_record(
        repo,
        [make_declared_step(outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")])],
        tool="dvc",
        source="analysis/ef/dvc.yaml",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="snakemake:analysis/ef/Snakefile:fit",
                outputs=[make_declared_file("analysis/ef/outputs/smk.csv", "S\n", "at-export")],
            )
        ],
        tool="snakemake",
        source="fit",
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_DVC", title="Drifted dvc.yaml", tables=["analysis/ef/outputs/clean.csv"]),
            cl.Claim(
                id="C_SMK",
                title="Snakemake at-export not false contradiction",
                scripts=["analysis/ef/scripts/fit.py"],
                tables=["analysis/ef/outputs/smk.csv"],
            ),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C_DVC"]["status"] == "contradiction"
    assert res["claims"]["C_DVC"]["contradictions"][0]["code"] == "producer_script_drifted"
    assert res["claims"]["C_SMK"]["status"] == "unverified"
    assert res["claims"]["C_SMK"]["unverified"][0]["code"] == "declared_at_export"
    assert res["claims"]["C_SMK"]["blocking_reasons"] == []


def test_standalone_declared_disk_mismatch_without_drift_status_is_unverified(repo: Path) -> None:
    write_file(repo, "analysis/ef/outputs/clean.csv", "NEW_UNEXPORTED\n")
    write_declared_record(
        repo,
        [make_declared_step(outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "OLD\n", "matches-run")])],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Stale export", tables=["analysis/ef/outputs/clean.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_write_unverified")


def test_pending_direct_edit_resolved_as_contradiction(repo: Path) -> None:
    write_file(repo, "scripts/run.py", "x = 1\n")
    t_path, _ = write_file(repo, "outputs/table.csv", "x\n42\n")
    st = os.lstat(t_path)
    ident = {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
    }
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c1",
                edited=[("outputs/table.csv", None)],
                pre=1,
                post=2,
                tool="Edit",
                identity_by_path={"outputs/table.csv": ident},
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Pending edit", scripts=["scripts/run.py"], tables=["outputs/table.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "contradiction"
    assert res["claims"]["C1"]["contradictions"][0]["code"] == "table_written_by_direct_edit"


def test_explicit_value_file_deduplicates_auto_discovery_and_maps_crv_error_codes(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )
    write_file(
        repo,
        "outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry("fresh", 1, source_path="outputs/t.csv", source_sha256=t_sha),
                make_number_entry("missing_src", 2, source_path="outputs/gone.csv", source_sha256="a" * 64),
                {"key": "bad_src", "value": 3, "source": None},
            ]
        }),
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Deduplicated explicit + crv codes",
                scripts=["./scripts/run.py"],
                tables=["outputs/t.csv", "./outputs/t.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(
        ledger,
        repo,
        default_mode="no-contradictions",
        value_files_by_claim={"C1": ["outputs/numbers.json", "./outputs/numbers.json"]},
    )
    c1 = res["claims"]["C1"]
    assert len(c1["tables"]) == 1
    assert c1["tables"][0]["status"] == "verified"
    assert len(c1["value_bindings"]) == 1
    codes = {item["code"] for item in c1["contradictions"]}
    assert codes == {"report_value_source_missing", "report_value_source_invalid"}


def test_duck_typed_claim_attributes_and_explicit_override_precedence(repo: Path) -> None:
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_file(
        repo,
        "outputs/custom_vals.json",
        json.dumps({"values": [make_number_entry("n", 1, source_path="outputs/t.csv", source_sha256=t_sha)]}),
    )

    class _DuckClaim:
        def __init__(self) -> None:
            self.id = "C1"
            self.title = "Duck claim"
            self.analysis = ""
            self.report = None
            self.depends_on_claims: list[str] = []
            self.scripts: list[str] = []
            self.checks: list[str] = []
            self.tables: list[str] = []
            self.provenance_mode = "strict"
            self.value_files = ["outputs/custom_vals.json"]

    class _DuckLedger:
        def __init__(self) -> None:
            self.analysis = ""
            self.claims = [_DuckClaim()]

    ledger = _DuckLedger()
    res = cpv.verify_ledger_provenance(ledger, repo)
    assert res["claims"]["C1"]["mode"] == "strict"
    assert res["claims"]["C1"]["status"] == "verified"
    assert len(res["claims"]["C1"]["value_bindings"]) == 1

    # Explicit kwargs override claim attributes.
    res_override = cpv.verify_ledger_provenance(
        ledger,
        repo,
        claim_modes={"C1": "advisory"},
        value_files_by_claim={"C1": []},
    )
    assert res_override["claims"]["C1"]["mode"] == "advisory"
    assert res_override["claims"]["C1"]["status"] == "not_applicable"



# ---------------------------------------------------------------------------
# 10. Adversarial hardening tests (Codex review P1-4, P1-5, P1-6, P1-7, P2-1..5a)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bash_cmd", "expected"),
    [
        ("python3 scripts/run.py", True),
        ("OMP_NUM_THREADS=2 python3 scripts/run.py --seed 3", True),
        ("cd analysis/demo && python3 scripts/run.py", True),
        ("cd -P -- analysis/demo && python3 scripts/run.py --label <v>", False),
        ("cd -L 'analysis/my demo' && python3 scripts/run.py", True),
        ("cd <v> && python3 scripts/run.py --token <redacted> <comment>", False),
        ("python3 scripts/run.py < inputs.csv", False),
        ("bash -c 'python3 scripts/run.py && echo hack > table.csv'", False),
        ("eval 'python3 scripts/run.py'", False),
        ("python3 scripts/run.py --msg 'a > b && c; d | e'", True),
        ('python3 scripts/run.py --msg "a > b && c; d | e"', True),
        ('python3 scripts/run.py "\\$(literal)" "\\`literal\\`"', True),
        ("python3 scripts/run.py $'hello'", True),
        ("python3 declared.py $'\\'' && echo hack > table.csv #'", False),
        (None, False),
        ("", False),
        ("   ", False),
        (123, False),
        ("python3 declared.py && echo hack > table.csv", False),
        ("python3 declared.py && python3 other.py", False),
        ("cd a && cd b && python3 run.py", False),
        ("python3 declared.py > table.csv", False),
        ("python3 declared.py >> table.csv", False),
        ("python3 declared.py >| table.csv", False),
        ("python3 declared.py 1> table.csv", False),
        ("python3 declared.py 2> err.log", False),
        ("python3 declared.py &> out.log", False),
        ("python3 declared.py > <v>", False),
        ("python3 declared.py ><v>", False),
        ("python3 declared.py <v>table.csv", False),
        ("python3 declared.py | tee table.csv", False),
        ("python3 declared.py || echo hack", False),
        ("python3 declared.py ; echo hack", False),
        ("python3 declared.py &", False),
        ("python3 declared.py\necho hack", False),
        ("python3 declared.py $(echo hack)", False),
        ('python3 declared.py "$(echo hack > table.csv)"', False),
        ("python3 declared.py `echo hack`", False),
        ('python3 declared.py "`echo hack`"', False),
        ("python3 declared.py <(cat x)", False),
        ("python3 declared.py >(cat > table.csv)", False),
        ("(python3 declared.py)", False),
        ("{ python3 declared.py; }", False),
        ("cd && python3 scripts/run.py", False),
        ("cd a b && python3 scripts/run.py", False),
        ("VAR=1 cd analysis/demo && python3 scripts/run.py", False),
        ("cd analysis/demo < /dev/null && python3 scripts/run.py", False),
        ("cd -x analysis/demo && python3 scripts/run.py", False),
        ("python3 scripts/run.py 'unclosed", False),
    ],
)
def test_p1_4_is_isolated_single_script_cmd_matrix(bash_cmd: Any, expected: bool) -> None:
    assert cpv._is_isolated_single_script_cmd(bash_cmd) is expected


def test_p1_4_compound_or_unisolated_shell_calls_never_verify_or_false_contradict(repo: Path) -> None:
    _, decl_sha = write_file(repo, "analysis/demo/scripts/declared.py", "x = 1\n")
    _, rogue_sha = write_file(repo, "analysis/demo/scripts/rogue.py", "x = 2\n")
    _, t_compound_sha = write_file(repo, "analysis/demo/outputs/compound.csv", "hack\n")
    _, t_rogue_comp_sha = write_file(repo, "analysis/demo/outputs/rogue_compound.csv", "hack\n")
    _, t_snr_sha = write_file(repo, "analysis/demo/outputs/snr.csv", "snr\n")
    _, t_dc_sha = write_file(repo, "analysis/demo/outputs/dc.csv", "dc\n")
    _, t_skip_sha = write_file(repo, "analysis/demo/outputs/skip.csv", "skip\n")
    _, t_null_sha = write_file(repo, "analysis/demo/outputs/null_cmd.csv", "null\n")
    _, t_cd_sha = write_file(repo, "analysis/demo/outputs/cd_clean.csv", "clean\n")

    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("analysis/demo/outputs/compound.csv", t_compound_sha)], pre=1, post=2),
            make_obs(repo, "c2", created=[("analysis/demo/outputs/rogue_compound.csv", t_rogue_comp_sha)], pre=3, post=4),
            make_obs(repo, "c3", created=[("analysis/demo/outputs/snr.csv", t_snr_sha)], pre=5, post=6),
            make_obs(repo, "c4", created=[("analysis/demo/outputs/dc.csv", t_dc_sha)], pre=7, post=8),
            make_obs(repo, "c5", created=[("analysis/demo/outputs/skip.csv", t_skip_sha)], pre=9, post=10),
            make_obs(repo, "c6", created=[("analysis/demo/outputs/null_cmd.csv", t_null_sha)], pre=11, post=12),
            make_obs(repo, "c7", created=[("analysis/demo/outputs/cd_clean.csv", t_cd_sha)], pre=13, post=14),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            # (a) Compound command with unrecorded echo redirection (declared script -> must NOT verify).
            make_action(
                repo,
                "e1",
                "c1",
                script="analysis/demo/scripts/declared.py",
                script_sha256=decl_sha,
                bash_cmd="python3 analysis/demo/scripts/declared.py && echo hack > analysis/demo/outputs/compound.csv",
            ),
            # (a2) Compound command with undeclared script -> must NOT false-contradict either!
            make_action(
                repo,
                "e2",
                "c2",
                script="analysis/demo/scripts/rogue.py",
                script_sha256=rogue_sha,
                bash_cmd="python3 analysis/demo/scripts/rogue.py && echo hack > analysis/demo/outputs/rogue_compound.csv",
            ),
            # (b) stages_not_recorded > 0 on a single-looking action.
            make_action(
                repo,
                "e3",
                "c3",
                script="analysis/demo/scripts/declared.py",
                script_sha256=decl_sha,
                stages_not_recorded=2,
            ),
            # (c1) Action sharing observation_id with a data_command.
            make_action(
                repo,
                "e4",
                "c4",
                script="analysis/demo/scripts/declared.py",
                script_sha256=decl_sha,
            ),
            # (c2) Action sharing observation_id with a skipped entry (legacy sessionless skip).
            make_action(
                repo,
                "e5",
                "c5",
                script="analysis/demo/scripts/declared.py",
                script_sha256=decl_sha,
            ),
            # (d) Missing/null bash_cmd.
            make_action(
                repo,
                "e6",
                "c6",
                script="analysis/demo/scripts/declared.py",
                script_sha256=decl_sha,
                bash_cmd=None,
            ),
            # (e) Clean `cd analysis/demo && python3 scripts/run.py` MUST still verify!
            make_action(
                repo,
                "e7",
                "c7",
                script="analysis/demo/scripts/declared.py",
                script_sha256=decl_sha,
                bash_cmd="cd analysis/demo && python3 scripts/declared.py",
            ),
        ],
        data_commands=[
            {
                "ts": "2026-12-01T10:00:07Z",
                "event_id": "dc4",
                "host": "claude",
                "host_session_id": "s1",
                "repo_root": str(repo),
                "observation_id": "claude:c4",
                "signals": ["shell-io"],
                "bash_cmd": "cp x analysis/demo/outputs/dc.csv",
            }
        ],
        skipped=[
            {
                "ts": "2026-12-01T10:00:09Z",
                "skip_reason": "unreadable_script",
                "observation_id": "claude:c5",
            }
        ],
    )

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_COMP", title="Compound declared", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/compound.csv"]),
            cl.Claim(id="C_ROGUE_COMP", title="Compound rogue", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/rogue_compound.csv"]),
            cl.Claim(id="C_SNR", title="Stages not recorded", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/snr.csv"]),
            cl.Claim(id="C_DC", title="Shared data command", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/dc.csv"]),
            cl.Claim(id="C_SKIP", title="Shared skip", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/skip.csv"]),
            cl.Claim(id="C_NULL", title="Null bash_cmd", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/null_cmd.csv"]),
            cl.Claim(id="C_CD_OK", title="Clean cd && python3", scripts=["analysis/demo/scripts/declared.py"], tables=["analysis/demo/outputs/cd_clean.csv"]),
        ]
    )

    for cid in ("C_COMP", "C_ROGUE_COMP", "C_SNR", "C_DC", "C_SKIP", "C_NULL"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")

    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["claims"]["C_CD_OK"]["status"] == "verified"
    assert res_strict["claims"]["C_CD_OK"]["blocking_reasons"] == []


def test_p1_5_stop_backfilled_and_legacy_script_sha_degrade_to_unverified_and_drift_still_contradicts(
    repo: Path,
) -> None:
    script_path, cur_sha = write_file(repo, "scripts/model.py", "beta = 2.0\n")
    _, t_stop_sha = write_file(repo, "outputs/stop.csv", "b\n1\n")
    _, t_legacy_sha = write_file(repo, "outputs/legacy.csv", "b\n1\n")
    _, t_drift_sha = write_file(repo, "outputs/drift.csv", "b\n1\n")
    _, t_prerun_sha = write_file(repo, "outputs/prerun.csv", "b\n2\n")

    # Exercise real stop.normalize_event backfilling missing script_sha256 from current disk!
    raw_missing_sha = make_action(
        repo,
        "e_stop",
        "c1",
        script="scripts/model.py",
        script_sha256=None,
    )
    normalized = stop.normalize_event(raw_missing_sha, [], 0)
    assert normalized is not None
    assert normalized["script_sha256"] == cur_sha
    assert normalized["script_sha256_origin"] == "stop-backfill"

    # Also verify hook_ev._stamp_v2 stamps "hook-post" only when script_sha256 is set.
    import argparse

    dummy_args = argparse.Namespace(host="claude", host_session_id="s1", repo_root=str(repo), observation={})
    stamped_with_sha = hook_ev._stamp_v2(
        {"script_sha256": cur_sha, "inputs": [], "outputs": []}, dummy_args, repo
    )
    assert stamped_with_sha["script_sha256_origin"] == "hook-post"
    stamped_without_sha = hook_ev._stamp_v2({"script_sha256": None, "inputs": [], "outputs": []}, dummy_args, repo)
    assert "script_sha256_origin" not in stamped_without_sha
    stamped_data_cmd = hook_ev._stamp_v2({"signals": ["shell-io"], "inputs": [], "outputs": []}, dummy_args, repo)
    assert "script_sha256_origin" not in stamped_data_cmd

    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("outputs/stop.csv", t_stop_sha)], pre=1, post=2),
            make_obs(repo, "c2", created=[("outputs/legacy.csv", t_legacy_sha)], pre=3, post=4),
            make_obs(repo, "c3", created=[("outputs/drift.csv", t_drift_sha)], pre=5, post=6),
            make_obs(repo, "c4", created=[("outputs/prerun.csv", t_prerun_sha)], pre=7, post=8),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            normalized,
            make_action(repo, "e_legacy", "c2", script="scripts/model.py", script_sha256=cur_sha, script_sha256_origin=None),
            make_action(
                repo,
                "e_drift",
                "c3",
                script="scripts/model.py",
                script_sha256=sha_text("beta = 1.0\n"),
                script_sha256_origin="pre-run-proven",
            ),
            make_action(
                repo,
                "e_prerun",
                "c4",
                script="scripts/model.py",
                script_sha256=cur_sha,
                script_sha256_origin="pre-run-proven",
            ),
        ],
    )
    assert script_path.exists()
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_STOP", title="Stop backfilled", scripts=["scripts/model.py"], tables=["outputs/stop.csv"]),
            cl.Claim(id="C_LEGACY", title="Legacy origin", scripts=["scripts/model.py"], tables=["outputs/legacy.csv"]),
            cl.Claim(id="C_DRIFT", title="Pre-run drifted", scripts=["scripts/model.py"], tables=["outputs/drift.csv"]),
            cl.Claim(id="C_PRERUN", title="Pre-run proven", scripts=["scripts/model.py"], tables=["outputs/prerun.csv"]),
        ]
    )

    _assert_unverified_three_modes(ledger, repo, "C_STOP", "producer_script_not_pre_run_proven")
    _assert_unverified_three_modes(ledger, repo, "C_LEGACY", "producer_script_not_pre_run_proven")

    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["claims"]["C_DRIFT"]["status"] == "contradiction"
    assert res_strict["claims"]["C_DRIFT"]["contradictions"][0]["code"] == "producer_script_drifted"
    assert res_strict["claims"]["C_PRERUN"]["status"] == "verified"


def test_p1_6_declared_input_edited_after_export_flips_verified_to_contradiction(repo: Path) -> None:
    write_file(repo, "data/in.csv", "x\n1\n")
    write_file(repo, "analysis/ef/outputs/out.csv", "y\n2\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[make_declared_file("data/in.csv", "x\n1\n", "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "y\n2\n", "matches-run")],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="DVC input drift", tables=["analysis/ef/outputs/out.csv"])]
    )

    # Before editing input: verified!
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified"

    # Edit the `matches-run` input file AFTER export without re-running or re-exporting!
    write_file(repo, "data/in.csv", "x\n999\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C1"]["status"] == "contradiction"
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_input_drifted"
    assert len(res_drift["claims"]["C1"]["blocking_reasons"]) == 1

    # Deleting the `matches-run` input file after export also contradicts!
    (repo / "data" / "in.csv").unlink()
    res_del = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_del["claims"]["C1"]["status"] == "contradiction"
    assert res_del["claims"]["C1"]["contradictions"][0]["code"] == "declared_input_drifted"


def test_p1_6_dvc_params_match_live_verification_drift_and_unverifiable(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    lock_body = (
        "schema: '2.0'\n"
        "stages:\n"
        "  fit:\n"
        "    cmd: python fit.py\n"
        "    params:\n"
        "      ../params.yaml:\n"
        "        model.alpha: 0.05\n"
        "        model.seed: 42\n"
        "    outs:\n"
        "    - path: ../outputs/out.csv\n"
        "      hash: md5\n"
        f"      md5: {out_md5}\n"
        f"      size: {len(out_text.encode('utf-8'))}\n"
    )
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    wdir: sub\n    cmd: python fit.py\n")
    write_file(repo, "analysis/ef/dvc.lock", lock_body)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n  seed: 42\n  unrelated: 1\n")
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[
                    make_declared_file(
                        "analysis/ef/params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.alpha": 0.05, "model.seed": 42}),
                    )
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="DVC params live", tables=["analysis/ef/outputs/out.csv"])]
    )

    # 1. Matching tracked params (even with custom wdir + unrelated extra key) -> verified!
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified"

    # 2. Editing an UNTRACKED key keeps verified!
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n  seed: 42\n  unrelated: 999\n")
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # 3. Editing a TRACKED parameter after export flips verified -> contradiction (declared_param_drifted)!
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.25\n  seed: 42\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C1"]["status"] == "contradiction"
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_param_drifted"
    assert len(res_drift["claims"]["C1"]["blocking_reasons"]) == 1

    # 4. Missing parameter file -> contradiction (declared_param_drifted)!
    (repo / "analysis" / "ef" / "params.yaml").unlink()
    res_missing = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_missing["claims"]["C1"]["status"] == "contradiction"
    assert res_missing["claims"]["C1"]["contradictions"][0]["code"] == "declared_param_drifted"

    # 5. Unreadable/malformed parameter file -> unverified (declared_param_unverifiable)!
    write_file(repo, "analysis/ef/params.yaml", "model: [unterminated\n")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    # 6. Restore valid params, remove dvc.lock -> unverified (declared_param_unverifiable)!
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n  seed: 42\n")
    (repo / "analysis" / "ef" / "dvc.lock").unlink()
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    # 7. Restore dvc.lock, simulate missing YAML loader -> unverified (declared_param_unverifiable)!
    write_file(repo, "analysis/ef/dvc.lock", lock_body)
    monkeypatch.setattr(eds, "_yaml_loader", lambda: None)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")


def test_p1_6_declared_directory_input_and_wdir_warning_degrade_to_unverified(repo: Path) -> None:
    write_file(repo, "analysis/ef/outputs/dir_in.csv", "a\n1\n")
    write_file(repo, "analysis/ef/outputs/wdir_warn.csv", "b\n2\n")
    step_warn = make_declared_step(
        step_id="dvc:analysis/ef/dvc.yaml:wdir_stage",
        inputs=[],
        outputs=[make_declared_file("analysis/ef/outputs/wdir_warn.csv", "b\n2\n", "matches-run")],
    )
    step_warn["warnings"] = ["wdir-unresolved"]
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:dir_stage",
                inputs=[make_declared_file("data/folder", None, "directory")],
                outputs=[make_declared_file("analysis/ef/outputs/dir_in.csv", "a\n1\n", "matches-run")],
            ),
            step_warn,
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_DIR", title="Directory input", tables=["analysis/ef/outputs/dir_in.csv"]),
            cl.Claim(id="C_WARN", title="Unresolved wdir", tables=["analysis/ef/outputs/wdir_warn.csv"]),
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C_DIR", "declared_input_unverified")
    _assert_unverified_three_modes(ledger, repo, "C_WARN", "declared_input_unverified")


def test_p1_7_tampered_lineage_and_hash_caches_are_ignored(repo: Path) -> None:
    import marshal

    _, script_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    t_path, old_table_sha = write_file(repo, "outputs/table.csv", "x\n1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/table.csv", old_table_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=script_sha)],
    )

    # Tamper with table bytes on disk outside hooks!
    _, new_table_sha = write_file(repo, "outputs/table.csv", "x\n9999\n")
    assert new_table_sha != old_table_sha

    # Poison BOTH `.mycelium/io/hash-cache.marshal` (claiming new file's stat hashes to old_table_sha)
    # AND `.mycelium/lineage/index-*.json` (claiming store wrote new_table_sha)!
    ident = io.identity_of(os.lstat(t_path))
    cache_p = io.cache_path(repo / ".mycelium")
    cache_p.parent.mkdir(parents=True, exist_ok=True)
    cache_p.write_bytes(marshal.dumps({io._cache_key(ident): old_table_sha}))

    idx_cache = li.cache_file(repo, repo / ".mycelium")
    idx_cache.parent.mkdir(parents=True, exist_ok=True)
    store_p = io.observations_path(repo / ".mycelium", "claude", "s1")
    store_key = li._identity_key(store_p)
    poisoned_obs = make_obs(repo, "c1", created=[("outputs/table.csv", new_table_sha)], pre=1, post=2)
    idx_cache.write_text(
        json.dumps({
            "builder_version": li.BUILDER_VERSION,
            "root": os.path.realpath(repo),
            "sources": {
                "store:claude/s1.ndjson": {
                    "key": store_key,
                    "contribution": {
                        **li._empty(),
                        "observations": [{"record": li._slim_observation(poisoned_obs), "source": "store:claude/s1.ndjson"}],
                    },
                }
            },
        }),
        encoding="utf-8",
    )

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Tampered caches", scripts=["scripts/run.py"], tables=["outputs/table.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "table_changed_outside_record"
    assert c1["contradictions"][0]["disk_sha256"] == new_table_sha


def test_p2_1_fifos_and_symlinked_lineage_or_obs_dirs_never_hang_or_follow(
    repo: Path, tmp_path: Path
) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="FIFO & symlink hardening", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )

    # 1. Real FIFO at `.mycelium/lineage/index-*.json`: must NOT hang AND repo still verifies!
    idx_cache = li.cache_file(repo, repo / ".mycelium")
    idx_cache.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(idx_cache)
    res_cache_fifo = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_cache_fifo["claims"]["C1"]["status"] == "verified"

    # 2. Real FIFO at a manifest path & a store path: must NOT hang, records gap, degrades to unverified!
    fifo_manifest = repo / ".living" / "log" / "data-lineage" / "trap.json"
    os.mkfifo(fifo_manifest)
    fifo_store = repo / ".mycelium" / "io" / "obs" / "claude" / "trap.ndjson"
    os.mkfifo(fifo_store)
    res_src_fifo = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_src_fifo["claims"]["C1"]["status"] == "unverified"
    assert len(res_src_fifo["claims"]["C1"]["blocking_reasons"]) >= 1
    assert res_src_fifo["coverage"]["gaps"].get("source-unreadable", 0) >= 2

    # 3. Symlinked `.living/log/data-lineage` directory: never followed, records gap -> unverified!
    repo2 = tmp_path / "repo_sym_lineage"
    (repo2 / ".living" / "log").mkdir(parents=True)
    _, s2_sha = write_file(repo2, "scripts/run.py", "x = 1\n")
    _, t2_sha = write_file(repo2, "outputs/t.csv", "a,1\n")
    write_store(repo2, [make_obs(repo2, "c1", created=[("outputs/t.csv", t2_sha)], pre=1, post=2)])
    ext_lin = tmp_path / "ext_lineage"
    ext_lin.mkdir()
    (ext_lin / "m1.json").write_text(
        json.dumps({
            "schema": stop.MANIFEST_SCHEMA,
            "session_id": "m1",
            "repo_root": str(repo2),
            "actions": [make_action(repo2, "e1", "c1", script="scripts/run.py", script_sha256=s2_sha)],
        }),
        encoding="utf-8",
    )
    (repo2 / ".living" / "log" / "data-lineage").symlink_to(ext_lin, target_is_directory=True)
    res_sym_lin = cpv.verify_ledger_provenance(ledger, repo2, default_mode="strict")
    assert res_sym_lin["claims"]["C1"]["status"] == "unverified"
    assert len(res_sym_lin["claims"]["C1"]["blocking_reasons"]) >= 1
    assert res_sym_lin["coverage"]["gaps"].get("source-unreadable", 0) >= 1

    # 4. Symlinked `.mycelium/io/obs` directory: never followed, records gap -> unverified!
    repo3 = tmp_path / "repo_sym_obs"
    (repo3 / ".living").mkdir(parents=True)
    _, s3_sha = write_file(repo3, "scripts/run.py", "x = 1\n")
    _, t3_sha = write_file(repo3, "outputs/t.csv", "a,1\n")
    write_manifest(
        repo3,
        "m1",
        actions=[make_action(repo3, "e1", "c1", script="scripts/run.py", script_sha256=s3_sha)],
    )
    ext_obs = tmp_path / "ext_obs"
    (ext_obs / "claude").mkdir(parents=True)
    (ext_obs / "claude" / "s1.ndjson").write_text(
        json.dumps(make_obs(repo3, "c1", created=[("outputs/t.csv", t3_sha)], pre=1, post=2)) + "\n",
        encoding="utf-8",
    )
    (repo3 / ".mycelium" / "io").mkdir(parents=True)
    (repo3 / ".mycelium" / "io" / "obs").symlink_to(ext_obs, target_is_directory=True)
    res_sym_obs = cpv.verify_ledger_provenance(ledger, repo3, default_mode="strict")
    assert res_sym_obs["claims"]["C1"]["status"] == "unverified"
    assert len(res_sym_obs["claims"]["C1"]["blocking_reasons"]) >= 1
    assert res_sym_obs["coverage"]["gaps"].get("source-unreadable", 0) >= 1


def test_p2_2_fresh_observed_run_supersedes_older_changed_since_run_workflow_export(repo: Path) -> None:
    _, s_sha = write_file(repo, "analysis/ef/scripts/run.py", "print('fresh')\n")
    _, fresh_sha = write_file(repo, "analysis/ef/outputs/res.csv", "fresh\n2\n")
    # Older exported declared step says `changed-since-run`.
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:old_stage",
                outputs=[make_declared_file("analysis/ef/outputs/res.csv", None, "changed-since-run")],
            )
        ],
    )
    # Fresh clean observed run wrote the current disk bytes!
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/res.csv", fresh_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/ef/scripts/run.py", script_sha256=s_sha)],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Fresh run beats old workflow export",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/res.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified"
    assert res["claims"]["C1"]["contradictions"] == []

    # If the observed run matches disk but has a coverage gap (ambiguous order vs old export),
    # it must degrade to `unverified` rather than false `declared_output_drifted` contradiction!
    write_manifest(
        repo,
        "m2",
        actions=[make_action(repo, "e_gap", None, script="analysis/ef/scripts/run.py", observation_status="unavailable")],
    )
    res_gap = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_gap["claims"]["C1"]["status"] == "unverified"
    assert res_gap["claims"]["C1"]["contradictions"] == []
    assert res_gap["claims"]["C1"]["blocking_reasons"] == []


def test_p2_3_alias_safe_auto_discovery_and_discover_claim_value_files(repo: Path) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    t_path, t_sha = write_file(repo, "outputs/Result.csv", "a,999\n")
    # Create a POSIX hardlink alias (same dev/ino on every POSIX filesystem, Linux and macOS!).
    alias_path = repo / "outputs" / "result_alias.csv"
    os.link(t_path, alias_path)

    write_store(repo, [make_obs(repo, "c1", created=[("outputs/Result.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )

    # Test hardlink alias in outputs/numbers.json (stale hash!).
    write_file(
        repo,
        "outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "n_hardlink",
                    1,
                    source_path="outputs/result_alias.csv",
                    source_sha256=sha_text("a,OLD\n"),
                )
            ]
        }),
    )
    # Unrelated value file should NOT be returned by discover_claim_value_files.
    write_file(
        repo,
        "analysis/other/outputs/numbers.json",
        json.dumps({
            "values": [make_number_entry("other", 2, source_path="outputs/unrelated.csv", source_sha256="b" * 64)]
        }),
    )
    write_file(
        repo,
        "outputs/explicit.json",
        json.dumps({"values": [make_number_entry("exp", 3, source_path="outputs/Result.csv", source_sha256=t_sha)]}),
    )

    claim = cl.Claim(
        id="C1",
        title="Alias matched value",
        scripts=["scripts/run.py"],
        tables=["outputs/Result.csv"],
        value_files=["outputs/explicit.json", "outputs/missing_explicit.json"],
    )
    ledger = cl.ClaimLedger(claims=[claim])

    # Public helper returns existing contained explicit + alias-matched auto-discovered value files.
    discovered = cpv.discover_claim_value_files(claim, ledger, repo)
    assert discovered == ["outputs/explicit.json", "outputs/numbers.json"]

    # Auto-discovery detects stale number via hardlink alias AND preserves original spelling!
    claim_auto = cl.Claim(
        id="C1",
        title="Alias auto only",
        scripts=["scripts/run.py"],
        tables=["outputs/Result.csv"],
    )
    res_hl = cpv.verify_ledger_provenance(cl.ClaimLedger(claims=[claim_auto]), repo, default_mode="no-contradictions")
    c1 = res_hl["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert c1["contradictions"][0]["code"] == "report_value_stale_value"
    assert c1["contradictions"][0]["source_path"] == "outputs/result_alias.csv"

    # On case-insensitive volumes (macOS APFS), also verify case-alias `outputs/result.csv` vs `outputs/Result.csv`!
    lower_path = repo / "outputs" / "result.csv"
    if lower_path.exists() and os.lstat(lower_path).st_ino == os.lstat(t_path).st_ino:
        write_file(
            repo,
            "outputs/numbers.json",
            json.dumps({
                "values": [
                    make_number_entry(
                        "n_case",
                        1,
                        source_path="outputs/result.csv",
                        source_sha256=sha_text("a,OLD\n"),
                    )
                ]
            }),
        )
        assert cpv.discover_claim_value_files(claim_auto, cl.ClaimLedger(claims=[claim_auto]), repo) == [
            "outputs/numbers.json"
        ]
        res_case = cpv.verify_ledger_provenance(
            cl.ClaimLedger(claims=[claim_auto]), repo, default_mode="no-contradictions"
        )
        assert res_case["claims"]["C1"]["status"] == "contradiction"
        assert res_case["claims"]["C1"]["contradictions"][0]["code"] == "report_value_stale_value"
        assert res_case["claims"]["C1"]["contradictions"][0]["source_path"] == "outputs/result.csv"


def test_p2_5a_override_mode_takes_precedence_over_claim_and_claim_modes(repo: Path) -> None:
    write_file(repo, "outputs/unv.csv", "a,1\n")
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Advisory claim overridden by strict",
                tables=["outputs/unv.csv"],
                provenance_mode="advisory",
            )
        ]
    )

    # Without override_mode: claim's provenance_mode="advisory" wins over default_mode="strict".
    res_no_override = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_no_override["claims"]["C1"]["mode"] == "advisory"
    assert res_no_override["claims"]["C1"]["blocking_reasons"] == []

    # With override_mode="strict": overrides BOTH claim.provenance_mode="advisory" AND claim_modes!
    res_override = cpv.verify_ledger_provenance(
        ledger,
        repo,
        default_mode="advisory",
        override_mode="strict",
        claim_modes={"C1": "advisory"},
    )
    assert res_override["default_mode"] == "strict"
    assert res_override["claims"]["C1"]["mode"] == "strict"
    assert res_override["claims"]["C1"]["status"] == "unverified"
    assert len(res_override["claims"]["C1"]["blocking_reasons"]) == 1

    # Invalid override_mode raises ValueError.
    with pytest.raises(ValueError, match="override_mode"):
        cpv.verify_ledger_provenance(ledger, repo, override_mode="bogus")


# ---------------------------------------------------------------------------
# 11. Round-2 Codex hardening tests (R2-P1-1..4, R2-P2-2, R2-P2-4a, R2-P2-5a)
# ---------------------------------------------------------------------------


def _run_real_observed_call(
    repo: Path,
    call: str,
    command: str,
    effect: Any,
    *,
    events_file: Path | None = None,
) -> None:
    """Drive real Pre -> effect -> Post -> extract_data_lineage_event.py end-to-end."""
    import subprocess

    state = repo / ".mycelium"
    state.mkdir(parents=True, exist_ok=True)
    io.pre(
        state,
        host="claude",
        session="s1",
        call_id=call,
        tool="Bash",
        repo_root=repo,
        snapshot=True,
    )
    effect()
    obs = io.post(
        state,
        host="claude",
        session="s1",
        call_id=call,
        tool="Bash",
        repo_root=repo,
        bash_cmd=command,
        outcome="success",
        bash_exit=0,
        hash_seconds=5,
    )
    assert obs is not None
    summary = json.dumps({
        "status": obs["status"],
        "observation_id": obs["observation_id"],
        "host_session_id": "s1",
        "changed": True,
        "pre_snapshot": str(
            io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", call))
        ),
        "state_dir": str(state),
    })
    out_events = events_file or (repo / "events.tmp")
    subprocess.run(
        [
            sys.executable,
            str(HERE / "extract_data_lineage_event.py"),
            "--cwd",
            str(repo),
            "--ts",
            "2026-12-01T10:00:00Z",
            "--bash-cmd",
            command,
            "--bash-exit",
            "0",
            "--host",
            "claude",
            "--host-session-id",
            "s1",
            "--repo-root",
            str(repo),
            "--observation-json",
            summary,
            "--append-to",
            str(out_events),
        ],
        check=True,
        capture_output=True,
    )


def test_r2_p1_1_redacted_quoted_command_substitution_and_legacy_redaction_never_verify(
    repo: Path, tmp_path: Path
) -> None:
    import time

    write_file(repo, "analysis/demo/scripts/declared.py", "print('ok')\n")
    write_file(repo, "analysis/demo/scripts/rogue.py", "print('rogue')\n")
    (repo / "analysis" / "demo" / "outputs").mkdir(parents=True, exist_ok=True)
    # Wait past io_observer's racy-timestamp window so scripts are provable against Pre snapshot.
    time.sleep(0.05)

    # 1. Quoted command substitution inside a double-quoted arg: allowlist-v1 redacts it to `<v>`,
    #    but hook-time `_classify_call_isolation` MUST stamp `call_isolation == "unisolated"`!
    cmd_subst = 'python3 analysis/demo/scripts/declared.py --tag "$(echo hack > analysis/demo/outputs/hack.csv)"'
    _run_real_observed_call(
        repo,
        "c_subst",
        cmd_subst,
        lambda: write_file(repo, "analysis/demo/outputs/hack.csv", "hack\n"),
    )

    # 2. Same quoted command substitution with an UNDECLARED script -> must STILL be `unverified`,
    #    NEVER false `contradiction`!
    cmd_rogue_subst = 'python3 analysis/demo/scripts/rogue.py --tag "$(echo hack > analysis/demo/outputs/rogue_hack.csv)"'
    _run_real_observed_call(
        repo,
        "c_rogue_subst",
        cmd_rogue_subst,
        lambda: write_file(repo, "analysis/demo/outputs/rogue_hack.csv", "hack\n"),
    )

    # 3. Clean command with an opaque argument redacted by allowlist-v1 to `<v>` AND `cd &&`:
    #    hook-time `call_isolation == "single-stage"` + `pre-run-proven` MUST still verify!
    cmd_clean = 'cd analysis/demo && python3 scripts/declared.py --tag "safe opaque value"'
    _run_real_observed_call(
        repo,
        "c_clean",
        cmd_clean,
        lambda: write_file(repo, "analysis/demo/outputs/clean.csv", "ok\n"),
    )

    # Consolidate with real Stop extractor (applies allowlist-v1 redaction!).
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r2_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r2_p1_1.json", manifest
    )

    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_subst"]["call_isolation"] == "unisolated"
    assert "<v>" in (by_obs["claude:c_subst"]["bash_cmd"] or "")
    assert by_obs["claude:c_rogue_subst"]["call_isolation"] == "unisolated"
    assert by_obs["claude:c_clean"]["call_isolation"] == "single-stage"
    assert by_obs["claude:c_clean"]["script_sha256_origin"] == "pre-run-proven"
    assert "<v>" in (by_obs["claude:c_clean"]["bash_cmd"] or "")

    # 4. Legacy redacted manifest entry (contains `<v>`, NO `call_isolation` field) in a clean
    #    synthetic repo: MUST fail closed to `unverified` (`redacted_shell_call_unprovable`)!
    repo_leg = tmp_path / "repo_legacy_redacted"
    (repo_leg / ".living").mkdir(parents=True)
    _, s_sha = write_file(repo_leg, "analysis/demo/scripts/legacy.py", "x = 1\n")
    _, leg_t_sha = write_file(repo_leg, "analysis/demo/outputs/legacy.csv", "leg\n")
    write_store(
        repo_leg,
        [make_obs(repo_leg, "c_legacy", created=[("analysis/demo/outputs/legacy.csv", leg_t_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo_leg,
        "sess_legacy",
        actions=[
            make_action(
                repo_leg,
                "e_leg",
                "c_legacy",
                script="analysis/demo/scripts/legacy.py",
                script_sha256=s_sha,
                bash_cmd="python3 analysis/demo/scripts/legacy.py --arg <v>",
            )
        ],
    )

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C_SUBST",
                title="Quoted command substitution hidden by <v>",
                scripts=["analysis/demo/scripts/declared.py"],
                tables=["analysis/demo/outputs/hack.csv"],
            ),
            cl.Claim(
                id="C_ROGUE_SUBST",
                title="Quoted substitution on undeclared script",
                scripts=["analysis/demo/scripts/declared.py"],
                tables=["analysis/demo/outputs/rogue_hack.csv"],
            ),
            cl.Claim(
                id="C_CLEAN",
                title="Clean single-stage with redacted arg",
                scripts=["analysis/demo/scripts/declared.py"],
                tables=["analysis/demo/outputs/clean.csv"],
            ),
        ]
    )
    ledger_leg = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C_LEGACY",
                title="Legacy redacted bash_cmd without call_isolation",
                scripts=["analysis/demo/scripts/legacy.py"],
                tables=["analysis/demo/outputs/legacy.csv"],
            ),
        ]
    )

    _assert_unverified_three_modes(ledger, repo, "C_SUBST", "compound_or_unisolated_shell_call")
    _assert_unverified_three_modes(ledger, repo, "C_ROGUE_SUBST", "compound_or_unisolated_shell_call")
    _assert_unverified_three_modes(ledger_leg, repo_leg, "C_LEGACY", "redacted_shell_call_unprovable")

    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["claims"]["C_CLEAN"]["status"] == "verified"
    assert res_strict["claims"]["C_CLEAN"]["blocking_reasons"] == []

    # Verify placeholder-aware isolation helper directly as well.
    assert cpv._is_isolated_single_script_cmd("<v>/python3 scripts/run.py --arg <v>", allow_placeholders=False) is False
    assert cpv._is_isolated_single_script_cmd("<v>/python3 scripts/run.py --arg <v>", allow_placeholders=True) is True
    assert cpv._is_isolated_single_script_cmd("python3 scripts/run.py --arg <v> && echo x", allow_placeholders=True) is False
    assert cpv._is_isolated_single_script_cmd("python3 scripts/run.py <v>out.csv", allow_placeholders=True) is False


def test_r2_p1_2_pre_run_proven_script_proof_vs_self_rewriting_script_and_hook_post_origin(
    repo: Path, tmp_path: Path
) -> None:
    import time

    write_file(repo, "scripts/stable.py", "print('stable')\n")
    write_file(repo, "scripts/rewriter.py", "print('original v1')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    # 1. Real Pre/Post call where script is untouched across [Pre, Post] -> pre-run-proven -> verified!
    _run_real_observed_call(
        repo,
        "c_stable",
        "python3 scripts/stable.py",
        lambda: write_file(repo, "outputs/stable.csv", "ok\n"),
    )

    # 2. Real Pre/Post call where script is REWRITTEN during execution -> NOT pre-run-proven (hook-post) -> unverified!
    def _rewrite_and_write() -> None:
        write_file(repo, "outputs/rewritten.csv", "fake\n")
        write_file(repo, "scripts/rewriter.py", "print('clean-looking v2 that never ran')\n")

    _run_real_observed_call(
        repo,
        "c_rewrite",
        "python3 scripts/rewriter.py",
        _rewrite_and_write,
    )

    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r2_p1_2",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r2_p1_2.json", manifest
    )
    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_stable"]["script_sha256_origin"] == "pre-run-proven"
    assert by_obs["claude:c_rewrite"]["script_sha256_origin"] == "hook-post"

    # 3. Synthetic origins matching disk (`hook-post`, `stop-backfill`, `None`) ALL return `unverified`,
    #    while differing digest STILL returns `contradiction` (`producer_script_drifted`)!
    repo_synth = tmp_path / "repo_synth_origins"
    (repo_synth / ".living").mkdir(parents=True)
    _, s_sha = write_file(repo_synth, "scripts/synth.py", "v = 1\n")
    _, t_hp = write_file(repo_synth, "outputs/hp.csv", "1\n")
    _, t_sb = write_file(repo_synth, "outputs/sb.csv", "2\n")
    _, t_none = write_file(repo_synth, "outputs/none.csv", "3\n")
    _, t_drift = write_file(repo_synth, "outputs/drift.csv", "4\n")
    write_store(
        repo_synth,
        [
            make_obs(repo_synth, "c_hp", created=[("outputs/hp.csv", t_hp)], pre=1, post=2),
            make_obs(repo_synth, "c_sb", created=[("outputs/sb.csv", t_sb)], pre=3, post=4),
            make_obs(repo_synth, "c_none", created=[("outputs/none.csv", t_none)], pre=5, post=6),
            make_obs(repo_synth, "c_drift", created=[("outputs/drift.csv", t_drift)], pre=7, post=8),
        ],
    )
    write_manifest(
        repo_synth,
        "sess_synth",
        actions=[
            make_action(repo_synth, "e_hp", "c_hp", script="scripts/synth.py", script_sha256=s_sha, script_sha256_origin="hook-post"),
            make_action(repo_synth, "e_sb", "c_sb", script="scripts/synth.py", script_sha256=s_sha, script_sha256_origin="stop-backfill"),
            make_action(repo_synth, "e_none", "c_none", script="scripts/synth.py", script_sha256=s_sha, script_sha256_origin=None),
            make_action(repo_synth, "e_drift", "c_drift", script="scripts/synth.py", script_sha256=sha_text("OLD\n"), script_sha256_origin="pre-run-proven"),
        ],
    )

    ledger_real = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_STABLE", title="Unchanged pre-run-proven", scripts=["scripts/stable.py"], tables=["outputs/stable.csv"]),
            cl.Claim(id="C_REWRITE", title="Self-rewriting script", scripts=["scripts/rewriter.py"], tables=["outputs/rewritten.csv"]),
        ]
    )
    ledger_synth = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_HP", title="hook-post origin", scripts=["scripts/synth.py"], tables=["outputs/hp.csv"]),
            cl.Claim(id="C_SB", title="stop-backfill origin", scripts=["scripts/synth.py"], tables=["outputs/sb.csv"]),
            cl.Claim(id="C_NONE", title="None origin", scripts=["scripts/synth.py"], tables=["outputs/none.csv"]),
            cl.Claim(id="C_DRIFT", title="pre-run drifted", scripts=["scripts/synth.py"], tables=["outputs/drift.csv"]),
        ]
    )

    res_real = cpv.verify_ledger_provenance(ledger_real, repo, default_mode="strict")
    assert res_real["claims"]["C_STABLE"]["status"] == "verified"
    _assert_unverified_three_modes(ledger_real, repo, "C_REWRITE", "producer_script_not_pre_run_proven")

    res_synth = cpv.verify_ledger_provenance(ledger_synth, repo_synth, default_mode="strict")
    assert res_synth["claims"]["C_DRIFT"]["status"] == "contradiction"
    assert res_synth["claims"]["C_DRIFT"]["contradictions"][0]["code"] == "producer_script_drifted"
    for cid in ("C_HP", "C_SB", "C_NONE"):
        _assert_unverified_three_modes(ledger_synth, repo_synth, cid, "producer_script_not_pre_run_proven")


def test_r2_p1_3_dvc_params_refuses_mismatched_lock_from_different_run(repo: Path) -> None:
    if eds._yaml_loader() is None:
        pytest.skip("no YAML parser available")

    in_text = "x\n1\n"
    out_text = "y\n2\n"
    in_md5 = hashlib.md5(in_text.encode("utf-8")).hexdigest()
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()

    write_file(repo, "data/in.csv", in_text)
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    wdir: ../..\n    cmd: python fit.py\n")

    def _write_lock(*, dep_md5: str, out_md5_val: str, alpha: float, hash_field: str | None = "md5") -> None:
        h_line = f"      hash: {hash_field}\n" if hash_field else ""
        write_file(
            repo,
            "analysis/ef/dvc.lock",
            (
                "schema: '2.0'\n"
                "stages:\n"
                "  fit:\n"
                "    cmd: python fit.py\n"
                "    deps:\n"
                "    - path: data/in.csv\n"
                f"{h_line}"
                f"      md5: {dep_md5}\n"
                f"      size: {len(in_text.encode('utf-8'))}\n"
                "    params:\n"
                "      analysis/ef/params.yaml:\n"
                f"        model.alpha: {alpha}\n"
                "    outs:\n"
                "    - path: analysis/ef/outputs/out.csv\n"
                f"{h_line}"
                f"      md5: {out_md5_val}\n"
                f"      size: {len(out_text.encode('utf-8'))}\n"
            ),
        )

    _write_lock(dep_md5=in_md5, out_md5_val=out_md5, alpha=0.05)
    assert eds.main(["--root", str(repo), "dvc"]) == 0

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="DVC lock binding", tables=["analysis/ef/outputs/out.csv"])]
    )

    # Baseline: exported step, dvc.lock, params.yaml, and disk all agree -> verified!
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Case A: Replace dvc.lock + params.yaml with a NEWER pair that agree with each other (alpha=0.99)
    # while dvc.lock's output md5 differs from the exported step / table on disk!
    new_out_md5 = hashlib.md5(b"y\n999\n").hexdigest()
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.99\n")
    _write_lock(dep_md5=in_md5, out_md5_val=new_out_md5, alpha=0.99)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # Case B: Replace dvc.lock + params.yaml where output md5 happens to match OLD_MD5,
    # while `deps` md5 differs from the exported step's `inputs` `tool_hash`!
    new_in_md5 = hashlib.md5(b"x\n999\n").hexdigest()
    _write_lock(dep_md5=new_in_md5, out_md5_val=out_md5, alpha=0.99)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # Case C: DVC 2 uncomparable lock entry (missing `hash: md5`) -> refuses to verify!
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")
    _write_lock(dep_md5=in_md5, out_md5_val=out_md5, alpha=0.05, hash_field=None)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # Case D: Crafted exported step + dvc.lock share a fake `tool_hash` MD5 that disagrees with
    # the live bytes of `out.csv` on disk -> positive contradiction `declared_output_drifted`!
    for old_decl in (repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"):
        old_decl.unlink()
    fake_md5 = "a" * 32
    _write_lock(dep_md5=in_md5, out_md5_val=fake_md5, alpha=0.05)
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[
                    make_declared_file("data/in.csv", in_text, "matches-run", tool_hash={"md5": in_md5}),
                    make_declared_file("analysis/ef/params.yaml", None, "params-match"),
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": fake_md5},
                    )
                ],
            )
        ],
        tool="dvc",
        source="analysis/ef/dvc.yaml",
    )
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C1"]["status"] == "contradiction"
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_output_drifted"


def test_r2_p1_4_joined_workflow_blocks_compound_manifest_gap_and_wrong_workflow_path(
    repo: Path, tmp_path: Path
) -> None:
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: python prepare.py\n")
    write_file(repo, "analysis/other/dvc.yaml", "stages:\n  other:\n    cmd: python other.py\n")
    _, t_comp_sha = write_file(repo, "analysis/ef/outputs/comp.csv", "COMP\n")
    _, t_wrong_sha = write_file(repo, "analysis/ef/outputs/wrong_wf.csv", "WRONG\n")
    ok_path, t_ok_sha = write_file(repo, "analysis/ef/outputs/ok.csv", "OK\n")
    # Pin non-whole-second file identity so the write remains `current` via
    # `identity-unchanged-since-write` even when a manifest coverage gap is injected,
    # directly exercising `_evaluate_joined_declared_steps`'s `has_manifest_gap` gate!
    ok_st = os.lstat(ok_path)
    if ok_st.st_mtime_ns % 1_000_000_000 == 0 and ok_st.st_ctime_ns % 1_000_000_000 == 0:
        os.utime(ok_path, ns=(ok_st.st_atime_ns, ok_st.st_mtime_ns + 123_456))
        ok_st = os.lstat(ok_path)
    ok_ident = {
        "dev": ok_st.st_dev,
        "ino": ok_st.st_ino,
        "size": ok_st.st_size,
        "mtime_ns": ok_st.st_mtime_ns,
        "ctime_ns": ok_st.st_ctime_ns,
    }

    _, t_wrong_smk_sha = write_file(repo, "analysis/ef/outputs/wrong_smk.csv", "WRONG_SMK\n")
    write_file(repo, "analysis/other/Snakefile", "rule all:\n    output: 'out.csv'\n")
    write_file(repo, "analysis/ef/Snakefile", "rule all:\n    output: 'out.csv'\n")

    write_store(
        repo,
        [
            make_obs(repo, "c_comp", created=[("analysis/ef/outputs/comp.csv", t_comp_sha)], pre=1, post=2),
            make_obs(repo, "c_wrong", created=[("analysis/ef/outputs/wrong_wf.csv", t_wrong_sha)], pre=3, post=4),
            make_obs(
                repo,
                "c_ok",
                created=[("analysis/ef/outputs/ok.csv", t_ok_sha)],
                pre=5,
                post=6,
                identity_by_path={"analysis/ef/outputs/ok.csv": ok_ident},
            ),
            make_obs(
                repo,
                "c_wrong_smk",
                created=[("analysis/ef/outputs/wrong_smk.csv", t_wrong_smk_sha)],
                pre=7,
                post=8,
            ),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            # 1. Compound shell call running dvc.yaml && echo hack > comp.csv
            make_action(
                repo,
                "e_comp",
                "c_comp",
                script="analysis/ef/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/ef/dvc.yaml && echo hack > analysis/ef/outputs/comp.csv",
            ),
            # 2. Isolated call running WRONG DVC workflow file with same basename (`analysis/other/dvc.yaml`)
            make_action(
                repo,
                "e_wrong",
                "c_wrong",
                script="analysis/other/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/other/dvc.yaml",
            ),
            # 3. Clean isolated call running exact matching `analysis/ef/dvc.yaml`
            make_action(
                repo,
                "e_ok",
                "c_ok",
                script="analysis/ef/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            ),
            # 4. Isolated call running WRONG Snakemake workflow file with same basename (`analysis/other/Snakefile`)
            make_action(
                repo,
                "e_wrong_smk",
                "c_wrong_smk",
                script="analysis/other/Snakefile",
                script_sha256=None,
                bash_cmd="snakemake -s analysis/other/Snakefile -c1",
            ),
        ],
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_comp",
                outputs=[make_declared_file("analysis/ef/outputs/comp.csv", "COMP\n", "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_wrong",
                outputs=[make_declared_file("analysis/ef/outputs/wrong_wf.csv", "WRONG\n", "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_ok",
                outputs=[make_declared_file("analysis/ef/outputs/ok.csv", "OK\n", "matches-run")],
            ),
        ],
        tool="dvc",
        source="analysis/ef/dvc.yaml",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="snakemake:analysis/ef/Snakefile:s_wrong_smk",
                outputs=[make_declared_file("analysis/ef/outputs/wrong_smk.csv", "WRONG_SMK\n", "matches-run")],
            ),
        ],
        tool="snakemake",
        source="analysis/ef/Snakefile",
    )

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_COMP", title="Compound joined workflow", tables=["analysis/ef/outputs/comp.csv"]),
            cl.Claim(id="C_WRONG", title="Wrong same-basename DVC workflow", tables=["analysis/ef/outputs/wrong_wf.csv"]),
            cl.Claim(id="C_WRONG_SMK", title="Wrong same-basename Snakemake workflow", tables=["analysis/ef/outputs/wrong_smk.csv"]),
            cl.Claim(id="C_OK", title="Exact isolated workflow", tables=["analysis/ef/outputs/ok.csv"]),
        ]
    )

    # Tier-1 Authoritative Declared Provenance: compound DVC call whose output and inputs
    # cryptographically match `dvc.lock` (`matches-run`) verifies cleanly.
    res_comp = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C_COMP"]
    assert res_comp["status"] == "verified", res_comp
    assert res_comp["tables"][0]["code"] == "declared_tool_verified", res_comp
    # Cross-workflow DVC runs are refused at the lineage_index join layer, so
    # `analysis/other/dvc.yaml` never joins `dvc:analysis/ef/dvc.yaml:s_wrong` and
    # fails verification as a contradiction across all three modes.
    wrong_writes = [
        w for w in li.query_path(li.load(repo), "analysis/ef/outputs/wrong_wf.csv")["writes"]
        if w["evidence"] == "observed"
    ]
    assert len(wrong_writes) == 1
    assert wrong_writes[0].get("declared_steps") in (None, [])
    for mode in ("advisory", "no-contradictions", "strict"):
        res_wrong = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)["claims"]["C_WRONG"]
        assert res_wrong["status"] == "contradiction", (mode, res_wrong)
    # Defense-in-depth: a joined workflow with mismatched `workflow_file` still
    # triggers `joined_workflow_file_mismatch` across all three modes (even under
    # unrelated manifest gaps).
    _assert_unverified_three_modes(ledger, repo, "C_WRONG_SMK", "joined_workflow_file_mismatch")
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C_OK"]["status"] == "verified"

    # 4. An unrelated corrupt Bash-hook manifest does NOT invalidate Tier-1 `matches-run`
    #    DVC proof on `C_OK`, while `C_WRONG_SMK` STILL blocks on workflow mismatch;
    #    by contrast, a corrupt `.living/log/declared-steps/` record MUST block `C_OK`!
    write_file(repo, ".living/log/data-lineage/corrupt.json", "{not valid json")
    res_ok_gap = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C_OK"]
    assert res_ok_gap["status"] == "verified", res_ok_gap
    assert res_ok_gap["tables"][0]["code"] == "declared_tool_verified", res_ok_gap
    _assert_unverified_three_modes(ledger, repo, "C_WRONG_SMK", "joined_workflow_file_mismatch")

    write_file(repo, ".living/log/declared-steps/dvc/corrupt.json", "{not valid json")
    _assert_unverified_three_modes(ledger, repo, "C_OK", "declared_workflow_records_incomplete")
    assert tmp_path.exists()


def test_r2_p2_2_malformed_declared_inputs_and_at_export_inputs_never_verify(repo: Path) -> None:
    write_file(repo, "data/in.csv", "x\n1\n")
    write_file(repo, "analysis/ef/outputs/null_in.csv", "a\n1\n")
    write_file(repo, "analysis/ef/outputs/str_in.csv", "b\n2\n")
    write_file(repo, "analysis/ef/outputs/dict_in.csv", "c\n3\n")
    write_file(repo, "analysis/ef/outputs/atexp.csv", "d\n4\n")

    # Write raw declared-steps JSON directly so `[null]`, `["bad"]`, and `{}` inputs are preserved verbatim.
    raw_doc = {
        "schema": li.DECLARED_SCHEMA,
        "tool": "dvc",
        "source": "analysis/ef/dvc.yaml",
        "steps": [
            {
                "step_id": "dvc:analysis/ef/dvc.yaml:null_in",
                "tool": "dvc",
                "step": "null_in",
                "workflow_file": "analysis/ef/dvc.yaml",
                "inputs": [None],
                "outputs": [make_declared_file("analysis/ef/outputs/null_in.csv", "a\n1\n", "matches-run")],
            },
            {
                "step_id": "dvc:analysis/ef/dvc.yaml:str_in",
                "tool": "dvc",
                "step": "str_in",
                "workflow_file": "analysis/ef/dvc.yaml",
                "inputs": ["bad"],
                "outputs": [make_declared_file("analysis/ef/outputs/str_in.csv", "b\n2\n", "matches-run")],
            },
            {
                "step_id": "dvc:analysis/ef/dvc.yaml:dict_in",
                "tool": "dvc",
                "step": "dict_in",
                "workflow_file": "analysis/ef/dvc.yaml",
                "inputs": {},
                "outputs": [make_declared_file("analysis/ef/outputs/dict_in.csv", "c\n3\n", "matches-run")],
            },
            {
                "step_id": "dvc:analysis/ef/dvc.yaml:atexp",
                "tool": "dvc",
                "step": "atexp",
                "workflow_file": "analysis/ef/dvc.yaml",
                "inputs": [make_declared_file("data/in.csv", "x\n1\n", "at-export")],
                "outputs": [make_declared_file("analysis/ef/outputs/atexp.csv", "d\n4\n", "matches-run")],
            },
        ],
    }
    rec_path = repo / eds.record_path("dvc", "analysis/ef/dvc.yaml")
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_text(json.dumps(raw_doc), encoding="utf-8")

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_NULL", title="Null input", tables=["analysis/ef/outputs/null_in.csv"]),
            cl.Claim(id="C_STR", title="String input", tables=["analysis/ef/outputs/str_in.csv"]),
            cl.Claim(id="C_DICT", title="Non-list inputs", tables=["analysis/ef/outputs/dict_in.csv"]),
            cl.Claim(id="C_ATEXP", title="at-export input", tables=["analysis/ef/outputs/atexp.csv"]),
        ]
    )

    for cid in ("C_NULL", "C_STR", "C_DICT"):
        _assert_unverified_three_modes(ledger, repo, cid, "declared_input_malformed")
    _assert_unverified_three_modes(ledger, repo, "C_ATEXP", "declared_input_not_tool_verified")

    # Editing the `at-export` input on disk MUST still raise a `contradiction` (`declared_input_drifted`)!
    write_file(repo, "data/in.csv", "x\n999\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C_ATEXP"]["status"] == "contradiction"
    assert res_drift["claims"]["C_ATEXP"]["contradictions"][0]["code"] == "declared_input_drifted"

    # Deleting the `at-export` input also raises `declared_input_drifted`!
    (repo / "data" / "in.csv").unlink()
    res_del = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_del["claims"]["C_ATEXP"]["status"] == "contradiction"
    assert res_del["claims"]["C_ATEXP"]["contradictions"][0]["code"] == "declared_input_drifted"


def test_r2_p2_4a_value_file_hashes_exposed_per_claim_from_exact_parsed_bytes(
    repo: Path, tmp_path: Path
) -> None:
    _, s_sha = write_file(repo, "analysis/ef/scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "analysis/ef/outputs/res.csv", "a,1\n")
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/res.csv", t_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/ef/scripts/run.py", script_sha256=s_sha)],
    )

    auto_text = json.dumps({
        "values": [make_number_entry("n1", 1, source_path="analysis/ef/outputs/res.csv", source_sha256=t_sha)]
    })
    _, auto_sha = write_file(repo, "analysis/ef/outputs/numbers.json", auto_text)

    exp_text = json.dumps({
        "values": [make_number_entry("n2", 2, source_path="analysis/ef/outputs/res.csv", source_sha256=t_sha)]
    })
    _, exp_sha = write_file(repo, "outputs/explicit.json", exp_text)

    bad_text = "{invalid json"
    _, bad_sha = write_file(repo, "outputs/bad.json", bad_text)

    outside = tmp_path / "ext.json"
    outside.write_text("{}", encoding="utf-8")
    (repo / "outputs" / "sym.json").symlink_to(outside)

    ledger = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(id="C_NA", title="Not applicable"),
            cl.Claim(
                id="C_AUTO",
                title="Auto-discovered numbers.json",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/res.csv"],
            ),
            cl.Claim(
                id="C_BOTH",
                title="Explicit + auto value files",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/res.csv"],
                value_files=["./outputs/explicit.json"],
            ),
            cl.Claim(
                id="C_BAD_EXP",
                title="Explicit invalid JSON + missing + symlink",
                value_files=["outputs/bad.json", "outputs/missing.json", "outputs/sym.json"],
            ),
        ],
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C_NA"]["value_file_hashes"] == {}
    assert res["claims"]["C_AUTO"]["status"] == "verified"
    assert res["claims"]["C_AUTO"]["value_file_hashes"] == {
        "analysis/ef/outputs/numbers.json": f"sha256:{auto_sha}",
    }
    assert res["claims"]["C_BOTH"]["status"] == "verified"
    assert res["claims"]["C_BOTH"]["value_file_hashes"] == {
        "analysis/ef/outputs/numbers.json": f"sha256:{auto_sha}",
        "outputs/explicit.json": f"sha256:{exp_sha}",
    }
    assert res["claims"]["C_BAD_EXP"]["status"] == "contradiction"
    assert res["claims"]["C_BAD_EXP"]["value_file_hashes"] == {
        "outputs/bad.json": f"sha256:{bad_sha}",
    }


def test_r2_p2_5a_symlinked_ancestor_state_dir_and_fifos_at_numbers_json_and_dvc_lock(
    repo: Path, tmp_path: Path
) -> None:
    _, s_sha = write_file(repo, "scripts/run.py", "x = 1\n")
    _, t_sha = write_file(repo, "outputs/t.csv", "a,1\n")
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="scripts/run.py", script_sha256=s_sha)],
    )

    # 1. Symlinked ANCESTOR directory inside the checkout leading to explicit --state-dir!
    ext_parent = tmp_path / "ext_parent"
    ext_state = ext_parent / "custom_state"
    write_store(
        repo,
        [make_obs(repo, "c1", created=[("outputs/t.csv", t_sha)], pre=1, post=2)],
        state_dir=ext_state,
    )
    (repo / "linked_parent").symlink_to(ext_parent, target_is_directory=True)
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Symlinked ancestor state_dir", scripts=["scripts/run.py"], tables=["outputs/t.csv"])]
    )

    # Absolute explicit state_dir through symlinked ancestor inside repo -> NEVER followed, gap recorded!
    res_abs = cpv.verify_ledger_provenance(
        ledger, repo, default_mode="strict", state_dir=repo / "linked_parent" / "custom_state"
    )
    assert res_abs["claims"]["C1"]["status"] == "unverified"
    assert len(res_abs["claims"]["C1"]["blocking_reasons"]) >= 1
    assert res_abs["coverage"]["gaps"].get("source-unreadable", 0) >= 1

    # Relative explicit state_dir through symlinked ancestor inside repo -> NEVER followed, gap recorded!
    res_rel = cpv.verify_ledger_provenance(
        ledger, repo, default_mode="strict", state_dir=Path("linked_parent/custom_state")
    )
    assert res_rel["claims"]["C1"]["status"] == "unverified"
    assert len(res_rel["claims"]["C1"]["blocking_reasons"]) >= 1
    assert res_rel["coverage"]["gaps"].get("source-unreadable", 0) >= 1

    # Sanity check: the exact same external state dir passed directly outside repo DOES work!
    res_ext = cpv.verify_ledger_provenance(
        ledger, repo, default_mode="strict", state_dir=ext_state
    )
    assert res_ext["claims"]["C1"]["status"] == "verified"

    # 2. Real FIFO at `outputs/numbers.json` (both explicit AND auto-discovered): NEVER hangs!
    fifo_numbers = repo / "outputs" / "numbers.json"
    os.mkfifo(fifo_numbers)
    res_fifo_exp = cpv.verify_ledger_provenance(
        ledger,
        repo,
        default_mode="no-contradictions",
        state_dir=ext_state,
        value_files_by_claim={"C1": ["outputs/numbers.json"]},
    )
    assert res_fifo_exp["claims"]["C1"]["status"] == "contradiction"
    assert res_fifo_exp["claims"]["C1"]["contradictions"][0]["code"] == "value_file_unsafe_path"

    # Auto-discovered FIFO at `outputs/numbers.json` also returns promptly without blocking!
    res_fifo_auto = cpv.verify_ledger_provenance(
        ledger, repo, default_mode="strict", state_dir=ext_state
    )
    assert res_fifo_auto["claims"]["C1"]["status"] == "verified"
    assert res_fifo_auto["claims"]["C1"]["value_bindings"] == []

    # 3. Real FIFO at `analysis/ef/dvc.lock`: NEVER hangs, degrades to unverified!
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/dvc_out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    os.mkfifo(repo / "analysis" / "ef" / "dvc.lock")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[
                    make_declared_file(
                        "analysis/ef/params.yaml",
                        None,
                        "params-match",
                        params_sha256=eds.params_fingerprint({"model.alpha": 0.05, "model.seed": 42}),
                    )
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/dvc_out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    dvc_ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C_DVC_FIFO", title="FIFO dvc.lock", tables=["analysis/ef/outputs/dvc_out.csv"])]
    )
    _assert_unverified_three_modes(dvc_ledger, repo, "C_DVC_FIFO", "declared_param_unverifiable")

    # 4. Real FIFO at a declared table path: NEVER hangs, returns `table_unsafe_path`!
    os.mkfifo(repo / "outputs" / "fifo_table.csv")
    fifo_tbl_ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C_TBL_FIFO", title="FIFO table", tables=["outputs/fifo_table.csv"])]
    )
    res_tbl_fifo = cpv.verify_ledger_provenance(fifo_tbl_ledger, repo, default_mode="no-contradictions")
    assert res_tbl_fifo["claims"]["C_TBL_FIFO"]["status"] == "contradiction"
    assert res_tbl_fifo["claims"]["C_TBL_FIFO"]["contradictions"][0]["code"] == "table_unsafe_path"


def test_r3_p1_1_escaped_space_before_hash_rejected_as_unisolated(repo: Path) -> None:
    """[R3-P1-1] `\\ #` is NOT a shell comment: `#` after escaped whitespace must not hide `; ...`."""
    import extract_data_lineage_event as edle

    for attack in (
        "python3 scripts/run.py\\ #; echo hack",
        "python3 scripts/run.py\\ # && python3 scripts/other.py",
        "python3 scripts/run.py\\ # | cat",
        "python3 scripts/run.py <v>#; echo hack",
    ):
        assert edle._classify_call_isolation(attack, stage_count=1, dropped=0) == "unisolated", attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=False), attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=True), attack

    # Legitimate unescaped whitespace before `# comment` stays isolated.
    legit = "python3 scripts/run.py # trailing comment"
    assert edle._classify_call_isolation(legit, stage_count=1, dropped=0) == "single-stage"
    assert cpv._is_isolated_single_script_cmd(legit, allow_placeholders=False)

    # End-to-end provenance verification refuses to certify an event whose bash_cmd uses `\ #; ...`.
    _, s_sha = write_file(repo, "scripts/run.py", "print('ok')\n")
    _, t_sha = write_file(repo, "outputs/tbl.csv", "a\n1\n")
    write_manifest(
        repo,
        "m_r3_p1_1.json",
        actions=[
            make_action(
                repo,
                "ev-escaped-hash",
                "c_escaped_hash",
                script="scripts/run.py",
                script_sha256=s_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="python3 scripts/run.py\\ #; echo hack",
                outputs=[("outputs/tbl.csv", t_sha)],
            )
        ],
    )
    write_store(
        repo,
        [make_obs(repo, "c_escaped_hash", created=[("outputs/tbl.csv", t_sha)], pre=1, post=2)],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Escaped hash", scripts=["scripts/run.py"], tables=["outputs/tbl.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "compound_or_unisolated_shell_call")


def test_r3_p1_2_symlink_dotdot_script_never_gets_pre_run_proven(repo: Path) -> None:
    """[R3-P1-2] `symlink_dir/../other.py` collapses differently in abspath vs OS resolution;
    extractor must NOT stamp `script_sha256_origin == 'pre-run-proven'`."""
    import time

    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")

    write_file(repo, "scripts/real.py", "open('outputs/out.csv', 'w').write('v\\n1\\n')\n")
    write_file(repo, "other.py", "open('outputs/out.csv', 'w').write('v\\n2\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    (repo / "symlink_dir").symlink_to(repo / "scripts")
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_sym_dotdot",
        "python3 symlink_dir/../other.py",
        lambda: write_file(repo, "outputs/out.csv", "v\n2\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r3_p1_2",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    assert len(manifest["actions"]) == 1
    ev = manifest["actions"][0]
    assert ev.get("script_sha256_origin") != "pre-run-proven", ev
    assert "_raw_script_word" not in ev
    assert "_raw_script_uncollapsed" not in ev

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r3_p1_2.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Symlink dotdot", scripts=["other.py"], tables=["outputs/out.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "compound_or_unisolated_shell_call")


def test_r3_p1_3_dvc_params_binds_all_outputs_and_params_fingerprint(repo: Path) -> None:
    """[R3-P1-3] DVC params-match requires ALL stage outs + deps + exported params_sha256 to match."""
    in_text = "x\n1\n"
    out_text = "y\n2\n"
    aux_text = "z\n3\n"
    in_md5 = hashlib.md5(in_text.encode("utf-8")).hexdigest()
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    aux_md5 = hashlib.md5(aux_text.encode("utf-8")).hexdigest()
    write_file(repo, "data/in.csv", in_text)
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/outputs/aux.csv", aux_text)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n"
        "  fit:\n"
        "    cmd: python fit.py\n"
        "    deps: [../../data/in.csv]\n"
        "    params:\n"
        "      - params.yaml:\n"
        "          - model.alpha\n"
        "    outs: [outputs/out.csv, outputs/aux.csv]\n",
    )

    def _write_lock(*, aux_md5_val: str, alpha: float) -> None:
        write_file(
            repo,
            "analysis/ef/dvc.lock",
            "schema: '2.0'\n"
            "stages:\n"
            "  fit:\n"
            "    cmd: python fit.py\n"
            "    deps:\n"
            "    - path: ../../data/in.csv\n"
            "      hash: md5\n"
            f"      md5: {in_md5}\n"
            f"      size: {len(in_text.encode('utf-8'))}\n"
            "    params:\n"
            "      params.yaml:\n"
            f"        model.alpha: {alpha}\n"
            "    outs:\n"
            "    - path: outputs/out.csv\n"
            "      hash: md5\n"
            f"      md5: {out_md5}\n"
            f"      size: {len(out_text.encode('utf-8'))}\n"
            "    - path: outputs/aux.csv\n"
            "      hash: md5\n"
            f"      md5: {aux_md5_val}\n"
            f"      size: {len(aux_text.encode('utf-8'))}\n",
        )

    _write_lock(aux_md5_val=aux_md5, alpha=0.05)
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Multi-out DVC", tables=["analysis/ef/outputs/out.csv"])]
    )
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Case 1: Swapping secondary output (`aux.csv`) in dvc.lock breaks lock binding!
    _write_lock(aux_md5_val="f" * 32, alpha=0.05)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # Case 2: Swapping BOTH dvc.lock params AND params.yaml without re-exporting fails params_sha256!
    _write_lock(aux_md5_val=aux_md5, alpha=0.99)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.99\n")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # Case 3: Legacy export omitting `params_sha256`:
    # Without `params_sha256` to cryptographically bind `dvc.lock` params to the exported run,
    # BOTH matching and mismatching live params degrade to `unverified` (`declared_param_unverifiable`),
    # preventing an unbound replacement lock from emitting a false `declared_param_drifted` contradiction.
    _write_lock(aux_md5_val=aux_md5, alpha=0.05)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")
    decl_files = list((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"))
    assert len(decl_files) == 1
    doc = json.loads(decl_files[0].read_text(encoding="utf-8"))
    for inp in doc["steps"][0]["inputs"]:
        inp.pop("params_sha256", None)
    decl_files[0].write_text(json.dumps(doc), encoding="utf-8")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.77\n")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    # Case 4: Malformed `params_sha256` -> fails closed to `unverified` (`declared_param_unverifiable`).
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")
    for inp in doc["steps"][0]["inputs"]:
        if inp.get("hash_status") == "params-match":
            inp["params_sha256"] = "not-a-valid-sha256"
    decl_files[0].write_text(json.dumps(doc), encoding="utf-8")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")


def test_r3_p2_4_malformed_declared_warnings_degrade_without_typeerror(repo: Path) -> None:
    """[R3-P2-4] Non-string / unhashable items in declared-step `warnings` degrade cleanly without TypeError."""
    write_file(repo, "analysis/ef/outputs/warn_obj.csv", "a\n1\n")
    write_file(repo, "analysis/ef/outputs/warn_str.csv", "b\n2\n")
    step_obj = make_declared_step(
        step_id="dvc:analysis/ef/dvc.yaml:s_obj",
        inputs=[],
        outputs=[make_declared_file("analysis/ef/outputs/warn_obj.csv", "a\n1\n", "matches-run")],
    )
    step_obj["warnings"] = [{"unhashable": 1}]
    step_str = make_declared_step(
        step_id="dvc:analysis/ef/dvc.yaml:s_str",
        inputs=[],
        outputs=[make_declared_file("analysis/ef/outputs/warn_str.csv", "b\n2\n", "matches-run")],
    )
    step_str["warnings"] = "not-a-list"
    write_declared_record(repo, [step_obj, step_str])

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_OBJ", title="Obj warning", tables=["analysis/ef/outputs/warn_obj.csv"]),
            cl.Claim(id="C_STR", title="Str warning", tables=["analysis/ef/outputs/warn_str.csv"]),
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C_OBJ", "declared_step_malformed_warnings")
    _assert_unverified_three_modes(ledger, repo, "C_STR", "declared_step_malformed_warnings")


def test_r4_p1_1_unquoted_shell_glob_or_tilde_cannot_certify_producer(repo: Path) -> None:
    """[R4-P1-1] Unquoted glob/tilde in bash_cmd (`run[1].py`, `run*.py`, `~/run.py`) must
    neither receive `pre-run-proven` nor pass isolation checks; quoted `'run[1].py'` still works."""
    import time
    import extract_data_lineage_event as edle

    for attack in (
        "python3 analysis/demo/run[1].py",
        "python3 analysis/demo/run*.py",
        "python3 analysis/demo/run?.py",
        "python3 ~/run.py",
        "cd dir[1] && python3 run.py",
        "python3 analysis/demo/run.py --out=~/out.csv",
    ):
        assert edle._classify_call_isolation(attack, stage_count=1, dropped=0) == "unisolated", attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=False), attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=True), attack

    # Quoted glob literal and mid-word tilde stay isolated.
    for safe in (
        "python3 'analysis/demo/run[1].py'",
        'python3 analysis/demo/run.py --pattern "*.csv"',
        "python3 analysis/demo/run_backup~.py",
    ):
        assert edle._classify_call_isolation(safe, stage_count=1, dropped=0) == "single-stage", safe
        assert cpv._is_isolated_single_script_cmd(safe, allow_placeholders=False), safe

    # End-to-end: distinct `run[1].py` (declared) vs `run1.py` (what Bash actually expands to).
    write_file(repo, "analysis/demo/run[1].py", "open('outputs/g.csv', 'w').write('declared\\n')\n")
    write_file(repo, "analysis/demo/run1.py", "open('outputs/g.csv', 'w').write('other\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_unquoted_glob",
        "python3 analysis/demo/run[1].py",
        lambda: write_file(repo, "outputs/g.csv", "other\n"),
    )
    _run_real_observed_call(
        repo,
        "c_quoted_glob",
        "python3 'analysis/demo/run[1].py'",
        lambda: write_file(repo, "outputs/q.csv", "declared\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r4_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_unquoted_glob"]["call_isolation"] == "unisolated"
    assert by_obs["claude:c_unquoted_glob"].get("script_sha256_origin") != "pre-run-proven"
    assert "_script_has_unquoted_glob" not in by_obs["claude:c_unquoted_glob"]

    assert by_obs["claude:c_quoted_glob"]["call_isolation"] == "single-stage"
    assert by_obs["claude:c_quoted_glob"].get("script_sha256_origin") == "pre-run-proven"

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r4_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_UNQ", title="Unquoted glob", scripts=["analysis/demo/run[1].py"], tables=["outputs/g.csv"]),
            cl.Claim(id="C_QUO", title="Quoted literal", scripts=["analysis/demo/run[1].py"], tables=["outputs/q.csv"]),
        ]
    )
    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_strict["claims"]["C_UNQ"]["status"] == "unverified"
    assert res_strict["claims"]["C_QUO"]["status"] == "verified"


def test_r4_p1_2_dvc_type_only_param_drift_int_vs_float_detected(repo: Path) -> None:
    """[R4-P1-2] Changing DVC tracked param `alpha: 1` -> `alpha: 1.0` must trigger drift
    in both export_declared_steps (`params-changed`) and live verification (`declared_param_drifted`)."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 1\n")
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n  fit:\n    cmd: python fit.py\n    params:\n      - params.yaml:\n          - model.alpha\n    outs: [outputs/out.csv]\n",
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        model.alpha: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Typed param", tables=["analysis/ef/outputs/out.csv"])])
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Change ONLY type (`1` -> `1.0`): live verification MUST emit contradiction `declared_param_drifted`!
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 1.0\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C1"]["status"] == "contradiction"
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_param_drifted"

    # Re-exporting under `1.0` also marks `params-changed` (consistent with canonical fingerprint).
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    decl_doc = json.loads(next((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json")).read_text("utf-8"))
    assert decl_doc["steps"][0]["inputs"][0]["hash_status"] == "params-changed"


def test_r4_p2_1_dvc_lock_added_extra_param_file_blocks_verification(repo: Path) -> None:
    """[R4-P2-1] A newer dvc.lock adding an extra parameter file not present in the export
    must degrade to `unverified` (`declared_param_lock_mismatch`), never `verified`."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "alpha: 1\n")
    write_file(repo, "analysis/ef/extra.yaml", "beta: 2\n")
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n  fit:\n    cmd: python fit.py\n    params:\n      - params.yaml:\n          - alpha\n    outs: [outputs/out.csv]\n",
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        alpha: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Extra param", tables=["analysis/ef/outputs/out.csv"])])
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Case A: Newer dvc.lock adds `extra.yaml` (beta: 1, while live extra.yaml has beta: 2)
    # without re-exporting -> MUST NOT return verified!
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        alpha: 1\n      extra.yaml:\n        beta: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # Case B: Export had ZERO param inputs, and live dvc.lock adds `extra.yaml`!
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")


def test_r4_p2_2_recursive_yaml_anchor_degrades_without_recursion_error(repo: Path) -> None:
    """[R4-P2-2] Self-referential YAML anchors (`&loop [*loop]`) in dvc.lock or params.yaml
    must degrade cleanly without raising `RecursionError` (with or without `params_sha256`)."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "alpha: 1\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        alpha: &loop [*loop]\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    # 1. Legacy export (no params_sha256)
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[make_declared_file("analysis/ef/params.yaml", None, "params-match")],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Cyclic YAML", tables=["analysis/ef/outputs/out.csv"])])
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    # 2. Modern export (with params_sha256)
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[
                    make_declared_file(
                        "analysis/ef/params.yaml",
                        None,
                        "params-match",
                        params_sha256="a" * 64,
                    )
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    # 3. export_declared_steps itself handles recursive YAML cleanly (`unreadable`, no RecursionError).
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    decl_doc = json.loads(next((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json")).read_text("utf-8"))
    assert decl_doc["steps"][0]["inputs"][0]["hash_status"] == "unreadable"


def test_r4_p2_6_explicit_null_warnings_treated_as_malformed(repo: Path) -> None:
    """[R4-P2-6] Explicit `"warnings": null` on a declared step violates schema and degrades to unverified."""
    write_file(repo, "analysis/ef/outputs/warn_null.csv", "a\n1\n")
    step_null = make_declared_step(
        step_id="dvc:analysis/ef/dvc.yaml:s_null",
        inputs=[],
        outputs=[make_declared_file("analysis/ef/outputs/warn_null.csv", "a\n1\n", "matches-run")],
    )
    step_null["warnings"] = None
    write_declared_record(repo, [step_null])

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C_NULL", title="Null warning", tables=["analysis/ef/outputs/warn_null.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C_NULL", "declared_step_malformed_warnings")


def test_r5_p1_1_shell_variable_expansion_cannot_certify_producer(repo: Path) -> None:
    """[R5-P1-1] Live `$VAR` expansion (`python3 -W$FILTER intended.py` or `"$VAR"`) can shift argv
    to another script; must fail both isolation classification and pre-run-proven script proof."""
    import time
    import extract_data_lineage_event as edle

    for attack in (
        "python3 -W$FILTER intended.py",
        'python3 "-W$FILTER" intended.py',
        "python3 $SCRIPT",
        'python3 "$1" intended.py',
    ):
        assert edle._classify_call_isolation(attack, stage_count=1, dropped=0) == "unisolated", attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=False), attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=True), attack

    # Single-quoted `$FILTER` and escaped `\$5` inside double quotes remain isolated.
    for safe in (
        "python3 intended.py --tag '$FILTER'",
        'python3 intended.py --price "\\$5"',
        "python3 intended.py --sep $'\\t'",
    ):
        assert edle._classify_call_isolation(safe, stage_count=1, dropped=0) == "single-stage", safe
        assert cpv._is_isolated_single_script_cmd(safe, allow_placeholders=False), safe

    # End-to-end: `python3 -W$FILTER intended.py` where `other.py` actually writes the table.
    write_file(repo, "intended.py", "open('outputs/v.csv', 'w').write('intended\\n')\n")
    write_file(repo, "other.py", "open('outputs/v.csv', 'w').write('other\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_var_exp",
        "python3 -W$FILTER intended.py",
        lambda: write_file(repo, "outputs/v.csv", "other\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r5_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_var_exp"]["call_isolation"] == "unisolated"
    assert by_obs["claude:c_var_exp"].get("script_sha256_origin") != "pre-run-proven"

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r5_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Var exp", scripts=["intended.py"], tables=["outputs/v.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "compound_or_unisolated_shell_call")


def test_r5_p2_3_zero_param_dvc_check_fails_closed_without_yaml_loader(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R5-P2-3] Zero-param DVC export with a live dvc.lock on disk must fail closed
    when no YAML loader is available instead of silently returning verified."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      extra.yaml:\n        beta: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_text,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="No YAML", tables=["analysis/ef/outputs/out.csv"])])
    monkeypatch.setattr(eds, "_yaml_loader", lambda: None)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")


def test_r5_p3_1_and_p3_2_alias_bomb_budget_and_numeric_param_key(repo: Path) -> None:
    """[R5-P3-1 & R5-P3-2] Exponential acyclic YAML alias bombs hit the node budget cleanly,
    and numeric tracked parameter keys degrade to `unreadable` instead of raising AttributeError."""
    # [R5-P3-1] 15-level doubling alias DAG -> 2^15 > _MAX_PARAM_NODES (10_000)
    lines = ["schema: '2.0'", "stages:", "  fit:", "    cmd: python fit.py", "    params:", "      params.yaml:"]
    lines.append("        a0: &a0 [1]")
    for k in range(1, 16):
        lines.append(f"        a{k}: &a{k} [*a{k - 1}, *a{k - 1}]")
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    lines.extend([
        "    outs:",
        "    - path: outputs/out.csv",
        "      hash: md5",
        f"      md5: {out_md5}",
        f"      size: {len(out_text.encode('utf-8'))}",
    ])
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "a0: [1]\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(repo, "analysis/ef/dvc.lock", "\n".join(lines) + "\n")

    assert eds.main(["--root", str(repo), "dvc"]) == 0
    decl_doc = json.loads(next((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json")).read_text("utf-8"))
    assert decl_doc["steps"][0]["inputs"][0]["hash_status"] == "unreadable"

    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[
                    make_declared_file(
                        "analysis/ef/params.yaml", None, "params-match", params_sha256="a" * 64
                    )
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv", out_text, "matches-run", tool_hash={"md5": out_md5}
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Bomb", tables=["analysis/ef/outputs/out.csv"])])
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")

    # [R5-P3-2] Numeric parameter key `1: 100` in dvc.lock degrades cleanly to `unreadable`!
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        1: 100\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    decl_doc2 = json.loads(next((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json")).read_text("utf-8"))
    assert decl_doc2["steps"][0]["inputs"][0]["hash_status"] == "unreadable"


def test_r6_p1_1_zsh_double_quoted_dollar_modifiers_rejected(repo: Path) -> None:
    """[R6-P1-1] ANY unescaped `$` inside double quotes (including zsh `"$=FILTER"`,
    `"$~FILTER"`, `"$+FILTER"`) must be rejected by all three scanners."""
    import time
    import extract_data_lineage_event as edle

    for attack in (
        'python3 -W"$=FILTER" intended.py',
        'python3 -W"$~FILTER" intended.py',
        'python3 "$+FILTER" intended.py',
        'python3 "$^FILTER" intended.py',
    ):
        assert edle._classify_call_isolation(attack, stage_count=1, dropped=0) == "unisolated", attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=False), attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=True), attack

    write_file(repo, "intended.py", "open('outputs/z.csv', 'w').write('intended\\n')\n")
    write_file(repo, "other.py", "open('outputs/z.csv', 'w').write('other\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_zsh_split",
        'python3 -W"$=FILTER" intended.py',
        lambda: write_file(repo, "outputs/z.csv", "other\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r6_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_zsh_split"]["call_isolation"] == "unisolated"
    assert by_obs["claude:c_zsh_split"].get("script_sha256_origin") != "pre-run-proven"

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r6_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Zsh split", scripts=["intended.py"], tables=["outputs/z.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "compound_or_unisolated_shell_call")


def test_r6_p2_2_and_p3_3_malformed_zero_param_dvc_lock_fails_closed_and_caches_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R6-P2-2 & R6-P3-3] Malformed/missing-stage dvc.lock fails closed on zero-param DVC checks,
    and multiple zero-param stages sharing one dvc.lock read the lock file only ONCE."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv", out_text, "matches-run", tool_hash={"md5": out_md5}
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Malformed lock", tables=["analysis/ef/outputs/out.csv"])])

    for bad_lock in (
        "schema: '2.0'\nstages: []\n",
        "schema: '2.0'\nstages:\n  other:\n    cmd: x\n",
        "schema: '2.0'\nstages:\n  fit: not-a-mapping\n",
    ):
        write_file(repo, "analysis/ef/dvc.lock", bad_lock)
        _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # [R6-P3-3] 20 zero-param stages sharing one dvc.lock read `dvc.lock` at most ONCE!
    wf_yaml = ["stages:"]
    stages_yaml = ["schema: '2.0'", "stages:"]
    steps = []
    claims = []
    for idx in range(20):
        rel = f"analysis/ef/outputs/t{idx}.csv"
        write_file(repo, rel, out_text)
        wf_yaml.extend([f"  s{idx}:", "    cmd: python fit.py"])
        stages_yaml.extend([
            f"  s{idx}:",
            "    cmd: python fit.py",
            "    outs:",
            f"    - path: outputs/t{idx}.csv",
            "      hash: md5",
            f"      md5: {out_md5}",
            f"      size: {len(out_text.encode('utf-8'))}",
        ])
        steps.append(
            make_declared_step(
                step_id=f"dvc:analysis/ef/dvc.yaml:s{idx}",
                inputs=[],
                outputs=[make_declared_file(rel, out_text, "matches-run", tool_hash={"md5": out_md5})],
            )
        )
        claims.append(cl.Claim(id=f"C{idx}", title=f"Stage {idx}", tables=[rel]))
    write_file(repo, "analysis/ef/dvc.yaml", "\n".join(wf_yaml) + "\n")
    write_file(repo, "analysis/ef/dvc.lock", "\n".join(stages_yaml) + "\n")
    write_declared_record(repo, steps)
    big_ledger = cl.ClaimLedger(claims=claims)

    orig_read = cpv._read_contained_regular_bytes
    lock_reads = 0

    def _counting_read(rel_path: str, *args, **kwargs):
        nonlocal lock_reads
        if rel_path.endswith("dvc.lock"):
            lock_reads += 1
        return orig_read(rel_path, *args, **kwargs)

    monkeypatch.setattr(cpv, "_read_contained_regular_bytes", _counting_read)
    res_many = cpv.verify_ledger_provenance(big_ledger, repo, default_mode="strict")
    assert all(res_many["claims"][f"C{i}"]["status"] == "verified" for i in range(20))
    assert lock_reads == 1

    # Also caches when no YAML loader is available!
    lock_reads = 0
    monkeypatch.setattr(eds, "_yaml_loader", lambda: None)
    res_nol = cpv.verify_ledger_provenance(big_ledger, repo, default_mode="strict")
    assert all(res_nol["claims"][f"C{i}"]["status"] == "unverified" for i in range(20))
    assert lock_reads == 1


def test_r6_p2_4_stop_backfill_mismatch_degrades_to_unverified_not_contradiction(repo: Path) -> None:
    """[R6-P2-4] A stop-backfilled digest differing from disk (e.g. A ran -> B at Stop -> restored A)
    cannot prove script drift and must degrade to `unverified`, never `contradiction`."""
    _, t_sha = write_file(repo, "outputs/sb_mismatch.csv", "1\n")
    write_file(repo, "scripts/model.py", "v = 'A'\n")
    write_store(
        repo,
        [make_obs(repo, "c_sb_mis", created=[("outputs/sb_mismatch.csv", t_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_sb_mis",
        actions=[
            make_action(
                repo,
                "e_sb_mis",
                "c_sb_mis",
                script="scripts/model.py",
                script_sha256=sha_text("v = 'B'\n"),
                script_sha256_origin="stop-backfill",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Stop backfill A->B->A", scripts=["scripts/model.py"], tables=["outputs/sb_mismatch.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "producer_script_not_pre_run_proven")


def test_r6_p2_5_detect_scripts_linear_time_on_many_stages(repo: Path) -> None:
    """[R6-P2-5] `_detect_scripts_with_cwd` must stay linear (not quadratic) across many stages."""
    import time
    import extract_data_lineage_event as edle

    write_file(repo, "a.py", "print(1)\n")
    cmd = "; ".join(f"python3 a.py --seed {i}" for i in range(1000))
    t0 = time.monotonic()
    dets = edle._detect_scripts_with_cwd(cmd, repo, bash_exit=0, require_execution_evidence=False)
    elapsed = time.monotonic() - t0
    assert len(dets) == 1000
    assert elapsed < 2.0, f"quadratic regression: 1000 stages took {elapsed:.2f}s"


def test_r6_p3_1_and_p3_2_scalar_byte_budget_and_mixed_param_file_keys(repo: Path) -> None:
    """[R6-P3-1 & R6-P3-2] Repeated aliases to a large scalar hit `_MAX_PARAM_BYTES`,
    and mixed string + integer param-file keys in dvc.lock do not crash export with TypeError."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "x: 1\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")

    # [R6-P3-1] 64 KiB scalar referenced 99 times -> 6.4 MB > 256 KiB byte budget!
    big_scalar = "A" * 65536
    aliases = ", ".join(["*big"] * 99)
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n"
        f"        blob: &big '{big_scalar}'\n        copies: [{aliases}]\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    decl_doc = json.loads(next((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json")).read_text("utf-8"))
    assert decl_doc["steps"][0]["inputs"][0]["hash_status"] == "unreadable"

    # [R6-P3-2] Mixed `params.yaml` (str) and `9` (int) param-file keys export without TypeError!
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        x: 1\n      9:\n        x: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    decl_doc2 = json.loads(next((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json")).read_text("utf-8"))
    assert decl_doc2["steps"][0]["inputs"][0]["hash_status"] == "params-match"


def test_r7_p1_1_zsh_equals_and_extended_glob_expansion_rejected(repo: Path) -> None:
    """[R7-P1-1] Leading unquoted `=` (zsh `=cmd` PATH expansion) and unquoted `^`/`]`/`!`
    must be rejected by all three scanners, while `VAR=1` and `--out=x.csv` stay allowed."""
    import time
    import extract_data_lineage_event as edle

    for attack in (
        "python3 =fit.py",
        "python3 ^fit.py",
        "! python3 fit.py",
        "python3 fit].py",
    ):
        assert edle._classify_call_isolation(attack, stage_count=1, dropped=0) == "unisolated", attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=False), attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=True), attack

    # Mid-word `=` (assignments / options) and quoted `'=fit.py'` stay isolated!
    for safe in (
        "SEED=1 python3 fit.py --out=outputs/a.csv",
        "python3 '=fit.py'",
    ):
        assert edle._classify_call_isolation(safe, stage_count=1, dropped=0) == "single-stage", safe
        assert cpv._is_isolated_single_script_cmd(safe, allow_placeholders=False), safe

    write_file(repo, "=fit.py", "open('outputs/eq.csv', 'w').write('local\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_zsh_eq",
        "python3 =fit.py",
        lambda: write_file(repo, "outputs/eq.csv", "from_path\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r7_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_zsh_eq"]["call_isolation"] == "unisolated"
    assert by_obs["claude:c_zsh_eq"].get("script_sha256_origin") != "pre-run-proven"

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r7_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Zsh equals", scripts=["=fit.py"], tables=["outputs/eq.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "compound_or_unisolated_shell_call")


def test_r7_p2_1_joined_workflow_stop_backfill_does_not_false_contradict(repo: Path) -> None:
    """[R7-P2-1] Joined observed+declared workflow with a stop-backfilled workflow digest
    disagreeing with disk must NOT emit a false `producer_script_drifted` contradiction."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    _, t_sha = write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv", out_text, "matches-run", tool_hash={"md5": out_md5}
                    )
                ],
            )
        ],
    )
    write_store(
        repo,
        [make_obs(repo, "c_join_sb", created=[("analysis/ef/outputs/out.csv", t_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_join_sb",
        actions=[
            make_action(
                repo,
                "e_join_sb",
                "c_join_sb",
                script="analysis/ef/dvc.yaml",
                script_sha256=sha_text("version B at stop\n"),
                script_sha256_origin="stop-backfill",
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Joined stop-backfill", tables=["analysis/ef/outputs/out.csv"])]
    )
    res_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_nc["claims"]["C1"]["status"] != "contradiction", res_nc
    assert res_nc["claims"]["C1"]["contradictions"] == []
    assert res_nc["claims"]["C1"]["blocking_reasons"] == []


def test_r7_p2_2_and_p2_3_malformed_zero_param_stage_and_restored_params_changed(repo: Path) -> None:
    """[R7-P2-2 & R7-P2-3]
    1. Malformed zero-param DVC lock stage (`fit: {deps: true, outs: true}`) fails closed.
    2. Restoring a DVC parameter after an earlier `params-changed` export clears the stale contradiction."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")

    # [R7-P2-2] Malformed `fit: {deps: true, outs: true}` fails closed!
    write_file(repo, "analysis/ef/dvc.lock", "schema: '2.0'\nstages:\n  fit:\n    deps: true\n    outs: true\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv", out_text, "matches-run", tool_hash={"md5": out_md5}
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="DVC", tables=["analysis/ef/outputs/out.csv"])])
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_lock_mismatch")

    # [R7-P2-3] Export `params-changed` while alpha=2, then restore live alpha=1 -> clears contradiction!
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n  fit:\n    cmd: python fit.py\n    params:\n      - params.yaml:\n          - alpha\n    outs: [outputs/out.csv]\n",
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        alpha: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    write_file(repo, "analysis/ef/params.yaml", "alpha: 2\n")
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    # While drifted (alpha: 2), still a contradiction!
    res_drifted = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drifted["claims"]["C1"]["status"] == "contradiction"
    # Restore alpha: 1 on disk without re-exporting -> live verification proves match and verifies!
    write_file(repo, "analysis/ef/params.yaml", "alpha: 1\n")
    res_restored = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_restored["claims"]["C1"]["status"] == "verified", res_restored


def test_r7_p3_1_json_escaped_string_respects_256k_byte_budget() -> None:
    """[R7-P3-1] JSON-escaped control characters (`\\x01` -> 6 bytes each) are charged at serialized
    JSON length so 5 * 50,000 control chars (~1.5 MB serialized) cannot exceed the 256 KiB budget."""
    with pytest.raises(ValueError, match="serialized size budget"):
        eds.params_fingerprint({"copies": ["\x01" * 50_000] * 5})


def test_r8_p1_1_empty_quoted_prefix_before_zsh_equals_or_tilde_rejected(repo: Path) -> None:
    """[R8-P1-1] Empty quoted prefixes (`''=fit.py`, `""=fit.py`, `$''=fit.py`, `""~/run.py`)
    still trigger zsh `=cmd` / `~` expansion and must be rejected by all three scanners."""
    import time
    import extract_data_lineage_event as edle

    for attack in (
        "python3 ''=fit.py",
        'python3 ""=fit.py',
        "python3 $''=fit.py",
        "python3 ''\"\"=fit.py",
        'python3 ""~/run.py',
        "python3 ''~/run.py",
    ):
        assert edle._classify_call_isolation(attack, stage_count=1, dropped=0) == "unisolated", attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=False), attack
        assert not cpv._is_isolated_single_script_cmd(attack, allow_placeholders=True), attack

    # Non-empty quoted prefix before `=` or `~` is NOT at char 0 of word -> stays allowed.
    for safe in (
        'python3 fit.py "--out"=outputs/a.csv',
        "python3 fit.py 'a'=b",
    ):
        assert edle._classify_call_isolation(safe, stage_count=1, dropped=0) == "single-stage", safe
        assert cpv._is_isolated_single_script_cmd(safe, allow_placeholders=False), safe

    write_file(repo, "=fit.py", "open('outputs/eq2.csv', 'w').write('local\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_empty_q_eq",
        "python3 ''=fit.py",
        lambda: write_file(repo, "outputs/eq2.csv", "from_path\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r8_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    by_obs = {a.get("observation_id"): a for a in manifest["actions"]}
    assert by_obs["claude:c_empty_q_eq"]["call_isolation"] == "unisolated"
    assert by_obs["claude:c_empty_q_eq"].get("script_sha256_origin") != "pre-run-proven"

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r8_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Empty-quote zsh eq", scripts=["=fit.py"], tables=["outputs/eq2.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "compound_or_unisolated_shell_call")


def test_r8_p2_1_restored_params_changed_with_missing_lock_degrades_to_unverified(repo: Path) -> None:
    """[R8-P2-1] When a DVC export recorded `params-changed` and the user restores params.yaml
    then moves `dvc.lock` aside, live verification must degrade to `unverified` (not block
    `no-contradictions` with a stale `declared_input_drifted` contradiction)."""
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n  fit:\n    cmd: python fit.py\n    params:\n      - params.yaml:\n          - alpha\n    outs: [outputs/out.csv]\n",
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        alpha: 1\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    write_file(repo, "analysis/ef/params.yaml", "alpha: 2\n")
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    # Restore alpha: 1 and remove dvc.lock
    write_file(repo, "analysis/ef/params.yaml", "alpha: 1\n")
    (repo / "analysis" / "ef" / "dvc.lock").unlink()
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Restored no-lock", tables=["analysis/ef/outputs/out.csv"])])
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_param_unverifiable")


def test_r9_p2_2_restored_dvc_input_and_output_clear_stale_changed_since_run_export(repo: Path) -> None:
    """[R9-P2-2] Modifying a DVC input or output, exporting `changed-since-run`, then restoring
    the original bytes matching `tool_hash` must clear the stale contradiction and verify live."""
    in_text = "x\n1\n"
    out_text = "y\n2\n"
    in_md5 = hashlib.md5(in_text.encode("utf-8")).hexdigest()
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "data/in.csv", in_text)
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n  fit:\n    cmd: python fit.py\n    deps: [../../data/in.csv]\n    outs: [outputs/out.csv]\n",
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    deps:\n    - path: ../../data/in.csv\n      hash: md5\n      md5: {in_md5}\n      size: {len(in_text.encode('utf-8'))}\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Restored DVC", tables=["analysis/ef/outputs/out.csv"])])

    # 1. Modify input AND output, export (`changed-since-run` on both!)
    write_file(repo, "data/in.csv", "x\n999\n")
    write_file(repo, "analysis/ef/outputs/out.csv", "y\n999\n")
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    res_drifted = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drifted["claims"]["C1"]["status"] == "contradiction"

    # 2. Restore original output bytes ONLY (input still drifted) -> contradiction on input!
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    res_in_only = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_in_only["claims"]["C1"]["status"] == "contradiction"
    assert res_in_only["claims"]["C1"]["contradictions"][0]["code"] == "declared_input_drifted"

    # 3. Restore original input bytes too (without re-exporting) -> live matches lock -> verified!
    write_file(repo, "data/in.csv", in_text)
    res_restored = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_restored["claims"]["C1"]["status"] == "verified", res_restored


def test_r9_p2_3_and_p2_4_legacy_replacement_lock_and_hook_post_mismatch_never_false_contradict(
    repo: Path,
) -> None:
    """[R9-P2-3 & R9-P2-4]
    1. Legacy `params-changed` export (no `params_sha256`) with a replacement lock degrades to
       `unverified` (`declared_param_unverifiable`), never `declared_param_drifted`.
    2. `hook-post` digest differing from disk (e.g. A self-rewrote to B before Post, then restored A)
       degrades to `unverified` on BOTH standalone and joined workflow paths."""
    # [R9-P2-3]
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)
    write_file(repo, "analysis/ef/params.yaml", "alpha: 1\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n    params:\n      params.yaml:\n        alpha: 2\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_text.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[make_declared_file("analysis/ef/params.yaml", None, "params-changed")],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv", out_text, "matches-run", tool_hash={"md5": out_md5}
                    )
                ],
            )
        ],
    )
    ledger_p = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Legacy lock", tables=["analysis/ef/outputs/out.csv"])])
    _assert_unverified_three_modes(ledger_p, repo, "C1", "declared_param_unverifiable")

    # [R9-P2-4] Standalone AND joined workflow `hook-post` mismatch -> never false contradiction!
    _, t_sa_sha = write_file(repo, "outputs/hp_sa.csv", "1\n")
    hp_out = "2\n"
    hp_md5 = hashlib.md5(hp_out.encode("utf-8")).hexdigest()
    _, t_jn_sha = write_file(repo, "analysis/hp/outputs/hp_jn.csv", hp_out)
    write_file(repo, "scripts/model.py", "v = 'A'\n")
    write_file(repo, "analysis/hp/dvc.yaml", "stages:\n  s:\n    cmd: x\n")
    write_file(
        repo,
        "analysis/hp/dvc.lock",
        "schema: '2.0'\nstages:\n  s:\n    cmd: x\n"
        f"    outs:\n    - path: outputs/hp_jn.csv\n      hash: md5\n      md5: {hp_md5}\n      size: {len(hp_out.encode('utf-8'))}\n",
    )
    write_store(
        repo,
        [
            make_obs(repo, "c_hp_sa", created=[("outputs/hp_sa.csv", t_sa_sha)], pre=1, post=2),
            make_obs(repo, "c_hp_jn", created=[("analysis/hp/outputs/hp_jn.csv", t_jn_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "sess_hp_mis",
        actions=[
            make_action(
                repo,
                "e_hp_sa",
                "c_hp_sa",
                script="scripts/model.py",
                script_sha256=sha_text("v = 'B'\n"),
                script_sha256_origin="hook-post",
            ),
            make_action(
                repo,
                "e_hp_jn",
                "c_hp_jn",
                script="analysis/hp/dvc.yaml",
                script_sha256=sha_text("v = 'B'\n"),
                script_sha256_origin="hook-post",
                bash_cmd="dvc repro analysis/hp/dvc.yaml",
            ),
        ],
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/hp/dvc.yaml:s",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/hp/outputs/hp_jn.csv",
                        hp_out,
                        "matches-run",
                        tool_hash={"md5": hp_md5},
                    )
                ],
            )
        ],
        source="analysis/hp/dvc.yaml",
    )
    ledger_sa = cl.ClaimLedger(
        claims=[cl.Claim(id="C_SA", title="Standalone hook-post", scripts=["scripts/model.py"], tables=["outputs/hp_sa.csv"])]
    )
    _assert_unverified_three_modes(ledger_sa, repo, "C_SA", "producer_script_not_pre_run_proven")

    ledger_jn = cl.ClaimLedger(
        claims=[cl.Claim(id="C_JN", title="Joined hook-post", tables=["analysis/hp/outputs/hp_jn.csv"])]
    )
    res_jn = cpv.verify_ledger_provenance(ledger_jn, repo, default_mode="no-contradictions")
    assert res_jn["claims"]["C_JN"]["status"] != "contradiction", res_jn
    assert res_jn["claims"]["C_JN"]["contradictions"] == []
    assert res_jn["claims"]["C_JN"]["blocking_reasons"] == []


def test_r9_p3_1_deeply_nested_value_json_degrades_without_recursion_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R9-P3-1] Deeply nested arrays in auto-discovered `outputs/numbers.json` must report
    `value_file_malformed` instead of aborting with `RecursionError`."""
    write_file(repo, "outputs/tbl.csv", "a\n1\n")
    deep_json = "[" * 1500 + "]" * 1500
    write_file(repo, "outputs/numbers.json", deep_json)
    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Deep JSON", tables=["outputs/tbl.csv"])])

    # Trigger RecursionError cleanly regardless of Python's C-vs-Python JSON nesting limit.
    orig_loads = cpv.json.loads

    def _raising_loads(text: str, *args: Any, **kwargs: Any) -> Any:
        if text.startswith("[[[["):
            raise RecursionError("maximum recursion depth exceeded")
        return orig_loads(text, *args, **kwargs)

    monkeypatch.setattr(cpv.json, "loads", _raising_loads)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="advisory")
    assert res["claims"]["C1"]["status"] == "unverified"
    assert any(u["code"] == "value_file_malformed" for u in res["claims"]["C1"]["unverified"])


def _assert_contradiction_three_modes(
    ledger: cl.ClaimLedger,
    repo: Path,
    claim_id: str,
    expected_code: str,
) -> None:
    for mode in cpv.PROVENANCE_MODES:
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        c = res["claims"][claim_id]
        assert c["status"] == "contradiction", (mode, c)
        codes = [x["code"] for x in c["contradictions"]]
        assert expected_code in codes, (mode, expected_code, codes, c)
        if mode == "advisory":
            assert c["blocking_reasons"] == [], (mode, c)
            assert c["advisory_warnings"], (mode, c)
        else:
            assert c["blocking_reasons"], (mode, c)


def test_r10_p1_2_restored_observed_dvc_output_runs_live_input_checks(repo: Path) -> None:
    """[R10-P1-2] Restoring only a DVC output after an observed `dvc repro` + drifted export
    must NOT bypass live input checks (or falsely emit `undeclared_observed_producer`)."""
    in_orig = "x\n1\n"
    in_changed = "x\n999\n"
    out_orig = "y\n2\n"
    out_changed = "y\n999\n"
    in_md5 = hashlib.md5(in_orig.encode("utf-8")).hexdigest()
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()

    _, out_sha = write_file(repo, "analysis/ef/outputs/out.csv", out_orig)
    write_file(repo, "analysis/ef/data/in.csv", in_changed)
    _, dvc_sha = write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    deps:\n    - path: data/in.csv\n      hash: md5\n      md5: {in_md5}\n      size: {len(in_orig.encode('utf-8'))}\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_orig.encode('utf-8'))}\n",
    )
    # Observed isolated pre-run-proven `dvc repro` wrote `out_orig`.
    write_store(
        repo,
        [make_obs(repo, "c_dvc", created=[("analysis/ef/outputs/out.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r10_p1_2",
        actions=[
            make_action(
                repo,
                "e_dvc",
                "c_dvc",
                script="analysis/ef/dvc.yaml",
                script_sha256=dvc_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            )
        ],
    )
    # Exported while BOTH input and output were changed, then ONLY output was restored!
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[
                    make_declared_file(
                        "analysis/ef/data/in.csv",
                        in_changed,
                        "changed-since-run",
                        tool_hash={"md5": in_md5},
                    )
                ],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_changed,
                        "changed-since-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )

    # 1. With dvc.yaml declared as a script: MUST catch drifted input, NOT pass strict!
    ledger_with_script = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="With dvc script",
                scripts=["analysis/ef/dvc.yaml"],
                tables=["analysis/ef/outputs/out.csv"],
            )
        ]
    )
    _assert_contradiction_three_modes(ledger_with_script, repo, "C1", "declared_input_drifted")

    # 2. Without dvc.yaml in scripts: still catches drifted input; once input is ALSO restored, verifies!
    ledger_no_script = cl.ClaimLedger(
        claims=[cl.Claim(id="C2", title="No dvc script", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_contradiction_three_modes(ledger_no_script, repo, "C2", "declared_input_drifted")

    write_file(repo, "analysis/ef/data/in.csv", in_orig)
    res_ok = cpv.verify_ledger_provenance(ledger_no_script, repo, default_mode="strict")
    assert res_ok["claims"]["C2"]["status"] == "verified", res_ok
    assert res_ok["claims"]["C2"]["contradictions"] == []


def test_r10_p1_3_dvc2_normalized_md5_missing_export_never_verifies_strict(repo: Path) -> None:
    """[R10-P1-3] A DVC 2 normalized MD5 (no `hash: md5`) exported while output is missing
    must NEVER promote to `verified` in `strict` mode after lock removal and LF placement."""
    lf_bytes = b"a\n"
    norm_md5 = hashlib.md5(lf_bytes).hexdigest()
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    # DVC 2 lock: NO `hash: md5` line!
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/out.csv\n      md5: {norm_md5}\n      size: 3\n",
    )
    # Real export (if YAML loader available) or explicit DVC 2 missing export.
    if eds._yaml_loader() is not None:
        eds.export(repo, "dvc")
    else:
        out_rec = make_declared_file("analysis/ef/outputs/out.csv", None, "missing", tool_hash={"md5": norm_md5})
        out_rec["tool_hash_comparable"] = False
        write_declared_record(repo, [make_declared_step(step_id="dvc:analysis/ef/dvc.yaml:fit", inputs=[], outputs=[out_rec])])

    (repo / "analysis/ef/dvc.lock").unlink()
    write_file(repo, "analysis/ef/outputs/out.csv", "a\n")

    ledger = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="DVC2 missing", tables=["analysis/ef/outputs/out.csv"])])
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_not_tool_verified")

    # Legacy missing export (lacking `tool_hash_comparable`) with lock removed ALSO fails closed in strict.
    legacy_out = make_declared_file("analysis/ef/outputs/out.csv", None, "missing", tool_hash={"md5": norm_md5})
    write_declared_record(repo, [make_declared_step(step_id="dvc:analysis/ef/dvc.yaml:fit", inputs=[], outputs=[legacy_out])])
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_not_tool_verified")

    # Contrast: DVC 3 (`hash: md5` -> `tool_hash_comparable: True`) missing export restored -> verified!
    dvc3_out = make_declared_file("analysis/ef/outputs/out.csv", None, "missing", tool_hash={"md5": norm_md5})
    dvc3_out["tool_hash_comparable"] = True
    write_declared_record(repo, [make_declared_step(step_id="dvc:analysis/ef/dvc.yaml:fit", inputs=[], outputs=[dvc3_out])])
    res_dvc3 = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_dvc3["claims"]["C1"]["status"] == "verified", res_dvc3


def test_r10_p2_1_case_alias_restored_dvc_output_clears_drift(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R10-P2-1] On case-insensitive filesystems (e.g. APFS), declaring `out.csv` when the
    exported DVC output is `Out.csv` (restored after `changed-since-run`) must verify cleanly."""
    out_orig = "y\n2\n"
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/Out.csv", out_orig)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/Out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_orig.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/Out.csv",
                        "y\n999\n",
                        "changed-since-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    # Ensure test works on BOTH case-insensitive (macOS APFS) and case-sensitive (Linux) filesystems.
    alias_path = repo / "analysis/ef/outputs/out.csv"
    if not alias_path.exists():
        # Case-sensitive FS: verify canonical helper path resolution directly via mock.
        write_file(repo, "analysis/ef/outputs/out.csv", out_orig)
        orig_canon = cpv.io_observer.canonical_spelling

        def _fake_canon(root_real: str, rel: str) -> str | None:
            if rel.lower() == "analysis/ef/outputs/out.csv":
                return "analysis/ef/outputs/Out.csv"
            return orig_canon(root_real, rel)

        monkeypatch.setattr(cpv.io_observer, "canonical_spelling", _fake_canon)

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Case alias", tables=["analysis/ef/outputs/out.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res
    assert res["claims"]["C1"]["contradictions"] == []


def test_r10_p2_2_snakemake_timing_failure_never_promotes_tool_hash_without_recorded(
    repo: Path,
) -> None:
    """[R10-P2-2] A Snakemake `changed-since-run` input (timing failure or legacy record without
    `recorded`) must NOT be promoted to `tool-verified` via `tool_hash` alone."""
    b_text = "x\nB\n"
    c_text = "x\nC\n"
    b_sha = sha_text(b_text)
    out_text = "y\n2\n"
    out_md5 = hashlib.md5(out_text.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/data/in.csv", b_text)
    write_file(repo, "analysis/ef/outputs/out.csv", out_text)

    # Case 1: Export recorded C's sha256 (different from B's tool_hash) after `not_after` timing failure
    # with persisted `not_after_mtime` strictly earlier than B's current mtime -> contradiction!
    sm_in = make_declared_file("analysis/ef/data/in.csv", c_text, "changed-since-run", tool_hash={"sha256": b_sha})
    sm_in["drift_reason"] = "mtime-changed"
    sm_in["not_after_mtime"] = 1000.0
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="snakemake:fit:analysis/ef/outputs/out.csv",
                inputs=[sm_in],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", out_text, "matches-run")],
            )
        ],
        tool="snakemake",
        source="fit",
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Snakemake timing", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Case 2: Ambiguous legacy Snakemake record (no `not_after_mtime`, no `recorded`) where live
    # bytes match `tool_hash` -> bound is unavailable, so degrades to `unverified` (blocks `strict`,
    # never promotes to `tool-verified`, and never falsely contradicts `no-contradictions`).
    sm_legacy = make_declared_file("analysis/ef/data/in.csv", c_text, "changed-since-run", tool_hash={"sha256": b_sha})
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="snakemake:fit:analysis/ef/outputs/out.csv",
                inputs=[sm_legacy],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", out_text, "matches-run")],
            )
        ],
        tool="snakemake",
        source="fit",
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_not_tool_verified")

    # Independent byte mismatch vs `tool_hash` on legacy Snakemake record STILL contradicts!
    write_file(repo, "analysis/ef/data/in.csv", "x\nOTHER\n")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")
    write_file(repo, "analysis/ef/data/in.csv", b_text)

    # Case 3: Previously proven `recorded` (`matches-run`) from `_reverify` DOES restore cleanly!
    sm_rec = make_declared_file("analysis/ef/data/in.csv", c_text, "changed-since-run", tool_hash={"sha256": b_sha})
    sm_rec["recorded"] = {"sha256": b_sha, "size_bytes": len(b_text.encode("utf-8")), "hash_status": "matches-run"}
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="snakemake:fit:analysis/ef/outputs/out.csv",
                inputs=[sm_rec],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", out_text, "matches-run")],
            )
        ],
        tool="snakemake",
        source="fit",
    )
    res_rec = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_rec["claims"]["C1"]["status"] == "verified", res_rec


def test_r10_p2_3_live_dvc_output_drift_blocks_no_contradictions_before_reexport(
    repo: Path,
) -> None:
    """[R10-P2-3] Editing a `matches-run` DVC 3 output while its matching `dvc.lock` stays in
    place must trigger `declared_output_drifted` in `no-contradictions` even before re-export,
    while a newer `dvc.lock` falls back to `declared_write_unverified`."""
    out_orig = "y\n2\n"
    out_edited = "y\n999\n"
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()
    edited_md5 = hashlib.md5(out_edited.encode("utf-8")).hexdigest()

    write_file(repo, "analysis/ef/outputs/out.csv", out_edited)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_orig.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_orig,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Live DVC output drift", tables=["analysis/ef/outputs/out.csv"])]
    )
    if eds._yaml_loader() is not None:
        _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

        # If a newer `dvc repro` updated `dvc.lock` to `edited_md5` (not yet re-exported),
        # live lock no longer binds to the stale export -> falls back cleanly to `declared_write_unverified`.
        write_file(
            repo,
            "analysis/ef/dvc.lock",
            "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
            f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {edited_md5}\n      size: {len(out_edited.encode('utf-8'))}\n",
        )
        _assert_unverified_three_modes(ledger, repo, "C1", "declared_write_unverified")


def test_r11_p2_2_apfs_declared_and_producer_allowlist_case_aliases(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R11-P2-2] On case-insensitive FS (APFS), `Out.csv` on disk with DVC export naming
    `out.csv` must still index cleanly (verifying clean bytes and catching subsequent edits),
    and a claim declaring `scripts/run.py` must accept an observed run of `scripts/Run.py`."""
    out_orig = "y\n2\n"
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/Out.csv", out_orig)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_orig.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_orig,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    _, run_sha = write_file(repo, "scripts/Run.py", "print(1)\n")
    _, tbl_sha = write_file(repo, "outputs/alias_tbl.csv", "a\n1\n")
    write_store(repo, [make_obs(repo, "c_case", created=[("outputs/alias_tbl.csv", tbl_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "sess_case",
        actions=[
            make_action(
                repo,
                "e_case",
                "c_case",
                script="scripts/Run.py",
                script_sha256=run_sha,
                script_sha256_origin="pre-run-proven",
            )
        ],
    )
    if not (repo / "analysis/ef/outputs/out.csv").exists():
        # Case-sensitive FS fallback: simulate APFS canonical_spelling behavior.
        orig_canon = cpv.io_observer.canonical_spelling

        def _fake_canon(root_real: str, rel: str) -> str | None:
            low = rel.lower()
            if low == "analysis/ef/outputs/out.csv":
                return "analysis/ef/outputs/Out.csv"
            if low == "scripts/run.py":
                return "scripts/Run.py"
            return orig_canon(root_real, rel)

        monkeypatch.setattr(cpv.io_observer, "canonical_spelling", _fake_canon)

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C1", title="DVC alias", tables=["analysis/ef/outputs/Out.csv"]),
            cl.Claim(
                id="C2",
                title="Script alias",
                scripts=["scripts/run.py"],
                tables=["outputs/alias_tbl.csv"],
            ),
        ]
    )
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified", res_ok
    assert res_ok["claims"]["C2"]["status"] == "verified", res_ok

    # Subsequent edit to Out.csv is caught by live DVC lock check in `no-contradictions`!
    if eds._yaml_loader() is not None:
        write_file(repo, "analysis/ef/outputs/Out.csv", "y\n999\n")
        _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")


def test_r11_p2_3_stale_changed_since_run_degrades_when_dvc_lock_catches_up(repo: Path) -> None:
    """[R11-P2-3] Export output B while dvc.lock records A (`changed-since-run`), then update
    dvc.lock to record B (DVC caught up before re-export) -> degrades cleanly to `unverified`."""
    if eds._yaml_loader() is None:
        pytest.skip("YAML loader unavailable")
    a_text = "y\nA\n"
    b_text = "y\nB\n"
    a_md5 = hashlib.md5(a_text.encode("utf-8")).hexdigest()
    b_md5 = hashlib.md5(b_text.encode("utf-8")).hexdigest()

    write_file(repo, "analysis/ef/outputs/out.csv", b_text)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        b_text,
                        "changed-since-run",
                        tool_hash={"md5": a_md5},
                    )
                ],
            )
        ],
    )
    # Newer DVC run updated dvc.lock to record B matching disk!
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {b_md5}\n      size: {len(b_text.encode('utf-8'))}\n",
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="DVC caught up", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_export_stale_vs_live_lock")


def test_r11_p2_4_inferred_write_with_old_digest_does_not_suppress_live_dvc_drift(
    repo: Path,
) -> None:
    """[R11-P2-4] An inferred manifest write carrying the OLD digest A must NOT suppress proven
    live DVC drift to B; an inferred write carrying B (or None) still degrades cleanly."""
    if eds._yaml_loader() is None:
        pytest.skip("YAML loader unavailable")
    a_text = "y\nA\n"
    b_text = "y\nB\n"
    a_sha = sha_text(a_text)
    b_sha = sha_text(b_text)
    a_md5 = hashlib.md5(a_text.encode("utf-8")).hexdigest()

    write_file(repo, "analysis/ef/outputs/out.csv", b_text)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {a_md5}\n      size: {len(a_text.encode('utf-8'))}\n",
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        a_text,
                        "matches-run",
                        tool_hash={"md5": a_md5},
                    )
                ],
            )
        ],
    )
    # Inferred manifest write (no observation store) with OLD digest A: cannot explain B on disk!
    write_manifest(
        repo,
        "sess_inf_old",
        actions=[
            {
                "event_id": "e_inf_old",
                "script": "scripts/gen.py",
                "outputs": [{"path": "analysis/ef/outputs/out.csv", "sha256": a_sha}],
            }
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Inferred old", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # Contrast: inferred manifest write carrying disk digest B conservatively degrades to unverified!
    write_manifest(
        repo,
        "sess_inf_old",
        actions=[
            {
                "event_id": "e_inf_b",
                "script": "scripts/gen.py",
                "outputs": [{"path": "analysis/ef/outputs/out.csv", "sha256": b_sha}],
            }
        ],
    )
    res_inf_b = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_inf_b["claims"]["C1"]["status"] == "unverified", res_inf_b
    assert res_inf_b["claims"]["C1"]["contradictions"] == []


def test_r11_p2_5_restored_missing_dvc3_input_verifies_strict(repo: Path) -> None:
    """[R11-P2-5] Exporting a clean DVC 3 output while `in.csv` is missing (`tool_hash_comparable: true`)
    and subsequently restoring `in.csv` with exact lock bytes must verify cleanly in `strict`."""
    in_orig = "x\n1\n"
    out_orig = "y\n2\n"
    in_md5 = hashlib.md5(in_orig.encode("utf-8")).hexdigest()
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()

    write_file(repo, "analysis/ef/outputs/out.csv", out_orig)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    deps:\n    - path: data/in.csv\n      hash: md5\n      md5: {in_md5}\n      size: {len(in_orig.encode('utf-8'))}\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_orig.encode('utf-8'))}\n",
    )
    if eds._yaml_loader() is not None:
        eds.export(repo, "dvc")
    else:
        in_rec = make_declared_file("analysis/ef/data/in.csv", None, "missing", tool_hash={"md5": in_md5})
        in_rec["tool_hash_comparable"] = True
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id="dvc:analysis/ef/dvc.yaml:fit",
                    inputs=[in_rec],
                    outputs=[
                        make_declared_file(
                            "analysis/ef/outputs/out.csv",
                            out_orig,
                            "matches-run",
                            tool_hash={"md5": out_md5},
                        )
                    ],
                )
            ],
        )

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Missing DVC3 input", tables=["analysis/ef/outputs/out.csv"])]
    )
    # While still missing -> unverified.
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # Restore exact run bytes -> verifies cleanly in `strict`!
    write_file(repo, "analysis/ef/data/in.csv", in_orig)
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified", res_ok


def test_r11_p2_6_snakemake_output_mtime_restoration_clears_contradiction(repo: Path) -> None:
    """[R11-P2-6] Exporting a Snakemake output whose mtime changed persists `expected_mtime`;
    while mtime differs it contradicts, and restoring the recorded mtime degrades cleanly to
    `unverified` (passes `no-contradictions`, blocks `strict`)."""
    import base64

    out_path, _ = write_file(repo, "analysis/ef/outputs/smk_out.csv", "y\n2\n")
    orig_endtime = 1700000000.0
    # Alter mtime away from orig_endtime before exporting.
    os.utime(out_path, (orig_endtime + 100.0, orig_endtime + 100.0))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": orig_endtime - 10.0,
                "endtime": orig_endtime,
                "input": [],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Snakemake mtime", tables=["analysis/ef/outputs/smk_out.csv"])]
    )
    # While mtime still differs from `expected_mtime`: contradiction!
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # Restore the job's recorded endtime -> clears contradiction in `no-contradictions`, stays unverified in `strict`!
    os.utime(out_path, (orig_endtime, orig_endtime))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_not_tool_verified")


def test_r11_p2_7_malformed_list_hash_status_never_crashes_observed_write(repo: Path) -> None:
    """[R11-P2-7] A non-string `hash_status` (e.g. `[]`) in a declared output record must NOT
    raise `TypeError` during observed-write verification and must report `unverified`."""
    _, out_sha = write_file(repo, "analysis/ef/outputs/out.csv", "y\n2\n")
    _, dvc_sha = write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_store(
        repo,
        [make_obs(repo, "c_mal", created=[("analysis/ef/outputs/out.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_mal",
        actions=[
            make_action(
                repo,
                "e_mal",
                "c_mal",
                script="analysis/ef/dvc.yaml",
                script_sha256=dvc_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            )
        ],
    )
    bad_out = make_declared_file("analysis/ef/outputs/out.csv", "y\n2\n", "matches-run")
    bad_out["hash_status"] = []  # unhashable malformed field!
    write_declared_record(
        repo,
        [make_declared_step(step_id="dvc:analysis/ef/dvc.yaml:fit", inputs=[], outputs=[bad_out])],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Malformed hash_status",
                scripts=["analysis/ef/dvc.yaml"],
                tables=["analysis/ef/outputs/out.csv"],
            )
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_malformed")


def test_r12_p1_1_bash_runner_symlink_dotdot_never_gets_pre_run_proven(repo: Path) -> None:
    """[R12-P1-1] A shell runner operand crossing a symlink + `..` (e.g. `bash sub/link/../declared.sh`)
    must carry its uncollapsed operand and launch_cwd through detection so `pre-run-proven` is
    refused, while a clean `bash scripts/clean.sh` still earns `pre-run-proven` and verifies."""
    import time

    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")

    write_file(repo, "sub/declared.sh", "echo declared\n")
    write_file(repo, "alt/target/dummy.txt", "x\n")
    write_file(repo, "alt/declared.sh", "echo real_executed\n")
    write_file(repo, "scripts/clean.sh", "echo clean\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    (repo / "sub" / "link").symlink_to(repo / "alt" / "target")
    time.sleep(0.05)

    # 1. Symlink + `..` Bash runner invocation: MUST NOT earn `pre-run-proven` or certify strict!
    _run_real_observed_call(
        repo,
        "c_bash_sym",
        "bash sub/link/../declared.sh",
        lambda: write_file(repo, "outputs/sym_out.csv", "v\n1\n"),
    )
    # 2. Clean Bash runner invocation: MUST earn `pre-run-proven` and verify in strict!
    _run_real_observed_call(
        repo,
        "c_bash_clean",
        "bash scripts/clean.sh",
        lambda: write_file(repo, "outputs/clean_out.csv", "v\n2\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r12_p1_1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    assert len(manifest["actions"]) == 2
    ev_sym, ev_clean = manifest["actions"][0], manifest["actions"][1]
    assert ev_sym.get("script_sha256_origin") != "pre-run-proven", ev_sym
    assert ev_clean.get("script_sha256_origin") == "pre-run-proven", ev_clean

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r12_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_SYM", title="Symlink bash", scripts=["sub/declared.sh"], tables=["outputs/sym_out.csv"]),
            # [R13-P2-1] Declaring the ACTUAL executed producer (`alt/declared.sh`) must NOT emit
            # a false `undeclared_observed_producer` contradiction against the collapsed path!
            cl.Claim(id="C_ALT", title="Actual bash producer", scripts=["alt/declared.sh"], tables=["outputs/sym_out.csv"]),
            cl.Claim(id="C_CLEAN", title="Clean bash", scripts=["scripts/clean.sh"], tables=["outputs/clean_out.csv"]),
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C_SYM", "compound_or_unisolated_shell_call")
    _assert_unverified_three_modes(ledger, repo, "C_ALT", "compound_or_unisolated_shell_call")
    res_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_clean["claims"]["C_CLEAN"]["status"] == "verified", res_clean


def test_r12_p2_1_normal_snakemake_export_surfaces_confirmed_input_timing_drift(repo: Path) -> None:
    """[R12-P2-1] Normal Snakemake export (`at-export` output matching disk, input with
    `not_after_mtime` timing drift) must surface confirmed input drift as a contradiction, and
    degrade cleanly to `declared_at_export` (`unverified`) once input mtime is restored."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/in.csv", "x\n1\n")
    out_path, _ = write_file(repo, "analysis/ef/outputs/smk_norm.csv", "y\n2\n")
    starttime = 1700000000.0
    endtime = 1700000010.0
    # Keep output at recorded endtime (`at-export`), set input mtime AFTER starttime (`not_after_mtime`).
    os.utime(out_path, (endtime, endtime))
    os.utime(in_path, (starttime + 50.0, starttime + 50.0))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_norm.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": starttime,
                "endtime": endtime,
                "input": ["analysis/ef/data/in.csv"],
                "input_checksums": {"analysis/ef/data/in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Snakemake input timing", tables=["analysis/ef/outputs/smk_norm.csv"])]
    )
    # While input mtime > starttime: MUST block as contradiction (`declared_input_drifted`)!
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Once input mtime is restored <= starttime: clears contradiction, stays unverified (`declared_at_export`)!
    os.utime(in_path, (starttime - 5.0, starttime - 5.0))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_at_export")


def test_r12_p2_2_missing_dvc3_input_restored_with_different_bytes_contradicts(repo: Path) -> None:
    """[R12-P2-2] Exporting a DVC 3 stage with a clean output and a missing input, then writing
    DIFFERENT bytes to that input path, must block `no-contradictions` with `declared_input_drifted`."""
    in_orig = "x\n1\n"
    in_wrong = "x\n999\n"
    out_orig = "y\n2\n"
    in_md5 = hashlib.md5(in_orig.encode("utf-8")).hexdigest()
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()

    write_file(repo, "analysis/ef/outputs/out.csv", out_orig)
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
        f"    deps:\n    - path: data/in.csv\n      hash: md5\n      md5: {in_md5}\n      size: {len(in_orig.encode('utf-8'))}\n"
        f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: {len(out_orig.encode('utf-8'))}\n",
    )
    if eds._yaml_loader() is not None:
        eds.export(repo, "dvc")
    else:
        in_rec = make_declared_file("analysis/ef/data/in.csv", None, "missing", tool_hash={"md5": in_md5})
        in_rec["tool_hash_comparable"] = True
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id="dvc:analysis/ef/dvc.yaml:fit",
                    inputs=[in_rec],
                    outputs=[
                        make_declared_file(
                            "analysis/ef/outputs/out.csv",
                            out_orig,
                            "matches-run",
                            tool_hash={"md5": out_md5},
                        )
                    ],
                )
            ],
        )

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Missing DVC3 wrong bytes", tables=["analysis/ef/outputs/out.csv"])]
    )
    # Put WRONG bytes at `data/in.csv` -> MUST contradict (`declared_input_drifted`)!
    write_file(repo, "analysis/ef/data/in.csv", in_wrong)
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Restore exact run bytes -> verifies cleanly in `strict`!
    write_file(repo, "analysis/ef/data/in.csv", in_orig)
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified", res_ok

    # Contrast: DVC 2 (`tool_hash_comparable: False`) missing input with different bytes does NOT
    # falsely contradict (line-ending normalization makes raw MD5 incomparable).
    in_dvc2 = make_declared_file("analysis/ef/data/in.csv", None, "missing", tool_hash={"md5": in_md5})
    in_dvc2["tool_hash_comparable"] = False
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[in_dvc2],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_orig,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    write_file(repo, "analysis/ef/data/in.csv", "x\r\n1\r\n")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r12_p3_1_standalone_malformed_output_preserves_diagnostic(repo: Path) -> None:
    """[R12-P3-1] A standalone declared output with `hash_status: []` in a checkout without an
    observation store must report `declared_output_malformed` instead of `no_observations`."""
    write_file(repo, "analysis/ef/outputs/out.csv", "y\n2\n")
    bad_out = make_declared_file("analysis/ef/outputs/out.csv", "y\n2\n", "matches-run")
    bad_out["hash_status"] = []
    write_declared_record(
        repo,
        [make_declared_step(step_id="dvc:analysis/ef/dvc.yaml:fit", inputs=[], outputs=[bad_out])],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Standalone malformed", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_malformed")

    # [R13-P3-1] An inferred manifest write must NOT hide `declared_output_malformed`!
    write_manifest(
        repo,
        "sess_inf_mal",
        actions=[
            {
                "event_id": "e_inf_mal",
                "script": "scripts/gen.py",
                "outputs": [{"path": "analysis/ef/outputs/out.csv", "sha256": sha_text("y\n2\n")}],
            }
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_malformed")


def test_r13_p1_1_and_p1_2_cd_physical_symlink_and_bash_env_withhold_strict_proof(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R13-P1-1 & R13-P1-2]
    1. `cd -P current && bash produce.sh` where `current` is repointed mid-run from `runA` to
       `runB` must NOT stamp `pre-run-proven` or certify `runB/produce.sh` in `strict`.
    2. Explicit or inherited `BASH_ENV=setup.sh bash ./produce.sh` must NOT certify `produce.sh`."""
    import time

    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")

    write_file(repo, "runA/produce.sh", "echo runA\n")
    write_file(repo, "runB/produce.sh", "echo runB\n")
    write_file(repo, "produce.sh", "echo root\n")
    write_file(repo, "alternate/produce.sh", "echo alt\n")
    write_file(repo, "setup.sh", "cd alternate\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    cur_link = repo / "current"
    cur_link.symlink_to(repo / "runA")
    time.sleep(0.05)

    def _repoint_and_write() -> None:
        write_file(repo, "outputs/cd_p_out.csv", "v\n1\n")
        cur_link.unlink()
        cur_link.symlink_to(repo / "runB")

    # 1. `cd -P current && bash produce.sh` with symlink repointed mid-run
    _run_real_observed_call(
        repo,
        "c_cdp",
        "cd -P current && bash produce.sh",
        _repoint_and_write,
    )
    # 2. Explicit `BASH_ENV=setup.sh bash ./produce.sh`
    _run_real_observed_call(
        repo,
        "c_bashenv_exp",
        "BASH_ENV=setup.sh bash ./produce.sh",
        lambda: write_file(repo, "outputs/be_exp.csv", "v\n2\n"),
    )
    # 3. Inherited `BASH_ENV` in environment during `bash ./produce.sh`
    monkeypatch.setenv("BASH_ENV", str(repo / "setup.sh"))
    _run_real_observed_call(
        repo,
        "c_bashenv_inh",
        "bash ./produce.sh",
        lambda: write_file(repo, "outputs/be_inh.csv", "v\n3\n"),
    )
    monkeypatch.delenv("BASH_ENV", raising=False)

    manifest = stop.extract(
        repo / "events.tmp",
        "sess_r13_p1",
        str(repo),
        repo / ".mycelium" / "io" / "obs",
    )
    assert len(manifest["actions"]) == 3
    for act in manifest["actions"]:
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r13_p1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_CDP", title="cd -P", scripts=["runB/produce.sh"], tables=["outputs/cd_p_out.csv"]),
            cl.Claim(id="C_BE1", title="BASH_ENV exp", scripts=["produce.sh"], tables=["outputs/be_exp.csv"]),
            cl.Claim(id="C_BE2", title="BASH_ENV inh", scripts=["produce.sh"], tables=["outputs/be_inh.csv"]),
        ]
    )
    for cid in ("C_CDP", "C_BE1", "C_BE2"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")


def test_r13_p2_2_and_p2_3_snakemake_post_export_mtime_and_observed_snakefile_input_drift(
    repo: Path,
) -> None:
    """[R13-P2-2 & R13-P2-3]
    1. Advancing a Snakemake input's mtime past `starttime` AFTER a clean export must trigger
       `declared_input_drifted` live without waiting for re-export.
    2. A current observation of declared `Snakefile` writing a table must NOT bypass Snakemake
       input drift checks when the exported Snakemake step has `workflow_file: null`."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/in.csv", "x\n1\n")
    out_path, out_sha = write_file(repo, "analysis/ef/outputs/smk_clean.csv", "y\n2\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/smk_clean.csv'\n")
    starttime = 1700000000.0
    endtime = 1700000010.0
    os.utime(in_path, (starttime - 5.0, starttime - 5.0))
    os.utime(out_path, (endtime, endtime))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_clean.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": starttime,
                "endtime": endtime,
                "input": ["analysis/ef/data/in.csv"],
                "input_checksums": {"analysis/ef/data/in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Snakemake clean->mtime drift",
                scripts=["Snakefile"],
                tables=["analysis/ef/outputs/smk_clean.csv"],
            )
        ]
    )
    # Clean export: unverified (`declared_at_export`, no contradiction).
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_at_export")

    # [R13-P2-2] Advance ONLY input mtime past `starttime` (same bytes!) -> live contradiction!
    os.utime(in_path, (starttime + 50.0, starttime + 50.0))
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # [R13-P2-3 + R14-P2-4] With an observed `Snakefile` write and drifted input:
    # - When Snakemake metadata omitted `snakefile` (`workflow_file: null`), relationship is
    #   ambiguous -> NEVER certifies `observed_sole_script_verified` (`unverified`:
    #   `ambiguous_workflow_step_drifted`).
    # - When Snakemake metadata supplies `"snakefile": "Snakefile"`, workflow binding is exact ->
    #   contradicts cleanly (`declared_input_drifted`)!
    write_file(repo, "analysis/ef/data/in.csv", "x\n999\n")
    write_store(
        repo,
        [make_obs(repo, "c_smk_obs", created=[("analysis/ef/outputs/smk_clean.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r13_smk",
        actions=[
            make_action(
                repo,
                "e_smk_obs",
                "c_smk_obs",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "ambiguous_workflow_step_drifted")

    # Re-export with explicit `"snakefile": "Snakefile"` in metadata (clean bytes first, then drift).
    write_file(repo, "analysis/ef/data/in.csv", "x\n1\n")
    os.utime(in_path, (starttime - 5.0, starttime - 5.0))
    os.utime(out_path, (endtime, endtime))
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": starttime,
                "endtime": endtime,
                "input": ["analysis/ef/data/in.csv"],
                "input_checksums": {"analysis/ef/data/in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    write_file(repo, "analysis/ef/data/in.csv", "x\n999\n")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r13_p2_4_malformed_dvc_tool_hash_stays_unverified_not_contradiction(repo: Path) -> None:
    """[R13-P2-4] A malformed `tool_hash` like `{'md5': 'invalid'}` with `tool_hash_comparable: true`
    on a `missing` input must remain `unverified`, never emitting a false `declared_input_drifted`."""
    out_orig = "y\n2\n"
    out_md5 = hashlib.md5(out_orig.encode("utf-8")).hexdigest()
    write_file(repo, "analysis/ef/outputs/out.csv", out_orig)
    write_file(repo, "analysis/ef/data/in.csv", "x\n1\n")

    bad_in = make_declared_file("analysis/ef/data/in.csv", None, "missing", tool_hash={"md5": "invalid"})
    bad_in["tool_hash_comparable"] = True
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[bad_in],
                outputs=[
                    make_declared_file(
                        "analysis/ef/outputs/out.csv",
                        out_orig,
                        "matches-run",
                        tool_hash={"md5": out_md5},
                    )
                ],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Malformed md5", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r14_p1_1_and_p3_1_wrappers_shebang_quoted_bashenv_and_cd_dot(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R14-P1-1 & R14-P3-1]
    1. Inherited `BASH_ENV` under `nice bash`, `exec bash`, or a direct `./produce.sh` with Bash
       shebang — as well as quoted `BASH_ENV="setup.sh"` — must withhold BOTH `pre-run-proven`
       and `single-stage` isolation.
    2. Harmless `cd . && bash ./produce.sh` from repo root without `BASH_ENV` keeps both."""
    import time

    prod = repo / "produce.sh"
    write_file(repo, "produce.sh", "#!/usr/bin/env bash\necho root\n")
    prod.chmod(0o755)
    write_file(repo, "alternate/produce.sh", "#!/usr/bin/env bash\necho alt\n")
    write_file(repo, "setup.sh", "cd alternate\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    monkeypatch.setenv("BASH_ENV", str(repo / "setup.sh"))
    _run_real_observed_call(
        repo, "c_nice", "nice bash ./produce.sh", lambda: write_file(repo, "outputs/o_nice.csv", "1\n")
    )
    _run_real_observed_call(
        repo, "c_exec", "exec bash ./produce.sh", lambda: write_file(repo, "outputs/o_exec.csv", "2\n")
    )
    _run_real_observed_call(
        repo, "c_direct", "./produce.sh", lambda: write_file(repo, "outputs/o_dir.csv", "3\n")
    )
    monkeypatch.delenv("BASH_ENV", raising=False)
    _run_real_observed_call(
        repo,
        "c_quoted",
        'BASH_ENV="setup.sh" bash ./produce.sh',
        lambda: write_file(repo, "outputs/o_q.csv", "4\n"),
    )
    # [R14-P3-1] Harmless `cd . && bash ./produce.sh` from repo root without BASH_ENV!
    _run_real_observed_call(
        repo,
        "c_cddot",
        "cd . && bash ./produce.sh",
        lambda: write_file(repo, "outputs/o_cddot.csv", "5\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r14_p1", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    assert len(manifest["actions"]) == 5
    for idx in range(4):
        act = manifest["actions"][idx]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act
    act_cddot = manifest["actions"][4]
    assert act_cddot.get("script_sha256_origin") == "pre-run-proven", act_cddot
    assert act_cddot.get("call_isolation") == "single-stage", act_cddot

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r14_p1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_NICE", title="nice", scripts=["produce.sh"], tables=["outputs/o_nice.csv"]),
            cl.Claim(id="C_EXEC", title="exec", scripts=["produce.sh"], tables=["outputs/o_exec.csv"]),
            cl.Claim(id="C_DIR", title="direct", scripts=["produce.sh"], tables=["outputs/o_dir.csv"]),
            cl.Claim(id="C_QUOTED", title="quoted", scripts=["produce.sh"], tables=["outputs/o_q.csv"]),
            cl.Claim(id="C_CDDOT", title="cd dot", scripts=["produce.sh"], tables=["outputs/o_cddot.csv"]),
        ]
    )
    for cid in ("C_NICE", "C_EXEC", "C_DIR", "C_QUOTED"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_cddot = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_cddot["claims"]["C_CDDOT"]["status"] == "verified", res_cddot


def test_r14_p2_1_extractor_runs_cleanly_without_git_root(tmp_path: Path) -> None:
    """[R14-P2-1] Running `extract_data_lineage_event.py` in a plain non-git directory without
    `--repo-root` must succeed and emit the event rather than crashing on `realpath(None)`."""
    import subprocess

    plain = tmp_path / "plain_dir"
    plain.mkdir()
    (plain / "run.py").write_text("print('hi')\n", encoding="utf-8")
    target = plain / "events.tmp"
    extractor = Path(__file__).resolve().parent / "extract_data_lineage_event.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(extractor),
            "--cwd",
            str(plain),
            "--ts",
            "2026-12-08T00:00:00Z",
            "--bash-cmd",
            "python3 run.py",
            "--bash-exit",
            "0",
            "--append-to",
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert target.exists() and target.read_text(encoding="utf-8").strip()


def test_r14_p2_2_malformed_dvc_digest_exporter_and_legacy_records_stay_unverified(
    repo: Path,
) -> None:
    """[R14-P2-2] A malformed DVC digest (`hash: md5`, `md5: invalid`) must NOT become a drift
    contradiction either through the normal exporter or in previously exported `changed-since-run` records."""
    write_file(repo, "analysis/ef/data/in.csv", "x\n1\n")
    write_file(repo, "analysis/ef/outputs/out.csv", "y\n2\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  fit:\n    cmd: python fit.py\n")

    if eds._yaml_loader() is not None:
        # 1. Malformed dependency digest through normal exporter -> `at-export` / `unverified`!
        out_md5 = hashlib.md5(b"y\n2\n").hexdigest()
        write_file(
            repo,
            "analysis/ef/dvc.lock",
            "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
            "    deps:\n    - path: data/in.csv\n      hash: md5\n      md5: invalid\n      size: 4\n"
            f"    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: {out_md5}\n      size: 4\n",
        )
        eds.export(repo, "dvc")
        ledger = cl.ClaimLedger(
            claims=[cl.Claim(id="C1", title="Bad dep md5", tables=["analysis/ef/outputs/out.csv"])]
        )
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
        assert res["claims"]["C1"]["status"] == "unverified", res
        assert res["claims"]["C1"]["contradictions"] == []

        # 2. Malformed output digest through normal exporter -> `at-export` / `unverified`!
        write_file(
            repo,
            "analysis/ef/dvc.lock",
            "schema: '2.0'\nstages:\n  fit:\n    cmd: python fit.py\n"
            "    outs:\n    - path: outputs/out.csv\n      hash: md5\n      md5: invalid\n      size: 4\n",
        )
        eds.export(repo, "dvc")
        res_out = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
        assert res_out["claims"]["C1"]["status"] == "unverified", res_out
        assert res_out["claims"]["C1"]["contradictions"] == []

    # 3. Previously exported `changed-since-run` records whose sole basis is malformed `tool_hash`
    out_md5 = hashlib.md5(b"y\n2\n").hexdigest()
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[make_declared_file("analysis/ef/data/in.csv", "x\n1\n", "changed-since-run", tool_hash={"md5": "invalid"})],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "y\n2\n", "matches-run", tool_hash={"md5": out_md5})],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Legacy bad dep", tables=["analysis/ef/outputs/out.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:fit",
                inputs=[],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "y\n2\n", "changed-since-run", tool_hash={"md5": "invalid"})],
            )
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_unverified")


def test_r14_p2_3_and_p2_4_snakemake_timing_bounds_and_ambiguous_null_workflow_file(
    repo: Path,
) -> None:
    """[R14-P2-3 & R14-P2-4]
    1. Touching a clean Snakemake output without changing bytes catches `declared_output_drifted`
       even with a matching observed `Snakefile` write.
    2. Restoring a `_reverify`-retained Snakemake output's bytes with a LATER mtime still catches
       `declared_output_drifted` (does not accept `recorded` while `expected_mtime` disagrees).
    3. A `workflow_file: null` Snakemake export from `a/Snakefile` never falsely contradicts an
       independent observed `b/Snakefile` writer (degrades to `ambiguous_workflow_step_drifted`)."""
    import base64

    out_path, out_sha = write_file(repo, "analysis/ef/outputs/smk_t.csv", "y\n2\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/smk_t.csv'\n")
    starttime = 1700000000.0
    endtime = 1700000010.0
    os.utime(out_path, (endtime, endtime))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_t.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": starttime,
                "endtime": endtime,
                "input": [],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    # Observed `Snakefile` write taken while output was at `endtime`.
    write_store(
        repo,
        [make_obs(repo, "c_smk_t", created=[("analysis/ef/outputs/smk_t.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r14_smk",
        actions=[
            make_action(
                repo,
                "e_smk_t",
                "c_smk_t",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Touched output", scripts=["Snakefile"], tables=["analysis/ef/outputs/smk_t.csv"])]
    )
    # Touch output to later mtime (same bytes!) -> MUST catch `declared_output_drifted`!
    os.utime(out_path, (endtime + 50.0, endtime + 50.0))
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # 2. `_reverify` retained `recorded` + `expected_mtime`: restoring bytes with LATER mtime contradicts!
    (meta_dir / enc).unlink()
    write_file(repo, "analysis/ef/outputs/smk_t.csv", "y\nCHANGED\n")
    eds.export(repo, "snakemake")
    # Restore original bytes, but with later mtime (NOT `endtime`)!
    write_file(repo, "analysis/ef/outputs/smk_t.csv", "y\n2\n")
    os.utime(out_path, (endtime + 99.0, endtime + 99.0))
    # Clear store/manifest to test standalone `_reverify` restoration path directly.
    for p in (repo / ".mycelium" / "io" / "obs").rglob("*.ndjson"):
        p.unlink()
    for p in (repo / ".living" / "log" / "data-lineage").glob("*.json"):
        p.unlink()
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")
    # Restoring BOTH original bytes AND `endtime` clears contradiction cleanly to `unverified`!
    os.utime(out_path, (endtime, endtime))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_output_not_tool_verified")

    # 3. [R14-P2-4] `a/Snakefile` exported with `workflow_file: null`; `b/Snakefile` independently
    # writes same output; modifying `a/Snakefile`'s input must NOT falsely contradict `b/Snakefile`!
    in_a, in_a_sha = write_file(repo, "analysis/ef/data/only_a.csv", "a\n1\n")
    os.utime(in_a, (starttime - 5.0, starttime - 5.0))
    os.utime(out_path, (endtime, endtime))
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": starttime,
                "endtime": endtime,
                "input": ["analysis/ef/data/only_a.csv"],
                "input_checksums": {"analysis/ef/data/only_a.csv": f"sha256:{in_a_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _, sfb_sha = write_file(repo, "b/Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/smk_t.csv'\n")
    write_store(
        repo,
        [make_obs(repo, "c_sfb", created=[("analysis/ef/outputs/smk_t.csv", out_sha)], pre=3, post=4)],
    )
    write_manifest(
        repo,
        "sess_r14_sfb",
        actions=[
            make_action(
                repo,
                "e_sfb",
                "c_sfb",
                script="b/Snakefile",
                script_sha256=sfb_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s b/Snakefile --cores 1",
            )
        ],
    )
    write_file(repo, "analysis/ef/data/only_a.csv", "a\nCHANGED\n")
    ledger_b = cl.ClaimLedger(
        claims=[cl.Claim(id="C_B", title="b/Snakefile", scripts=["b/Snakefile"], tables=["analysis/ef/outputs/smk_t.csv"])]
    )
    _assert_unverified_three_modes(ledger_b, repo, "C_B", "ambiguous_workflow_step_drifted")


def test_r15_p1_1_interactive_login_shell_flags_and_outer_bashenv_launch_layer(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R15-P1-1] Interactive/login/rcfile shell flags (`bash -i`, `bash -l`, `bash -euo posix`,
    `exec -l`, `exec -a -bash`, `zsh` without `-f`) and outer-shell `BASH_ENV` (even with inner
    `env -u BASH_ENV`) must withhold BOTH `pre-run-proven` and `single-stage`, while options AFTER
    the script operand (`bash ./produce.sh -i data.csv`), `bash -eo pipefail`, and `zsh -f` stay clean."""
    import time

    # Ensure ambient macOS `FPATH`/`ZDOTDIR` doesn't mask testing `-f` vs plain `zsh`.
    monkeypatch.delenv("FPATH", raising=False)
    monkeypatch.delenv("ZDOTDIR", raising=False)
    prod = repo / "produce.sh"
    write_file(repo, "produce.sh", "#!/usr/bin/env bash\necho ok\n")
    prod.chmod(0o755)
    write_file(repo, "setup.sh", "echo startup\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    unsafe_cases = [
        ("c_bash_i", "C_BI", "bash -i ./produce.sh", "outputs/r15_bi.csv"),
        ("c_bash_l", "C_BL", "bash -l ./produce.sh", "outputs/r15_bl.csv"),
        ("c_bash_posix", "C_BP", "bash -euo posix ./produce.sh", "outputs/r15_bp.csv"),
        ("c_exec_l", "C_EL", "exec -l bash ./produce.sh", "outputs/r15_el.csv"),
        ("c_exec_adash", "C_EA", "exec -a -bash bash ./produce.sh", "outputs/r15_ea.csv"),
        ("c_zsh_plain", "C_ZP", "zsh ./produce.sh", "outputs/r15_zp.csv"),
    ]
    for idx, (cid, _claim_id, cmd, out_rel) in enumerate(unsafe_cases):
        _run_real_observed_call(
            repo, cid, cmd, lambda p=out_rel, v=idx: write_file(repo, p, f"u,{v}\n")
        )

    # Inherited outer `BASH_ENV` + inner `env -u BASH_ENV`: outer shell already sourced `BASH_ENV`!
    monkeypatch.setenv("BASH_ENV", str(repo / "setup.sh"))
    _run_real_observed_call(
        repo,
        "c_outer_bashenv",
        "env -u BASH_ENV bash ./produce.sh",
        lambda: write_file(repo, "outputs/r15_outer.csv", "outer,1\n"),
    )
    monkeypatch.delenv("BASH_ENV", raising=False)

    # Safe controls: `-i` AFTER script operand, `-eo pipefail`, and `zsh -f`.
    safe_cases = [
        ("c_post_arg_i", "C_POST", "bash ./produce.sh -i data.csv", "outputs/r15_post.csv"),
        ("c_pipefail", "C_PF", "bash -eo pipefail ./produce.sh", "outputs/r15_pf.csv"),
        ("c_zsh_f", "C_ZF", "zsh -f ./produce.sh", "outputs/r15_zf.csv"),
    ]
    for idx, (cid, _claim_id, cmd, out_rel) in enumerate(safe_cases):
        _run_real_observed_call(
            repo, cid, cmd, lambda p=out_rel, v=idx: write_file(repo, p, f"s,{v}\n")
        )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r15_p1", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid, _claim_id, _cmd, _out_rel in unsafe_cases + [
        ("c_outer_bashenv", "C_OUTER", "", "outputs/r15_outer.csv")
    ]:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act

    for cid, _claim_id, _cmd, _out_rel in safe_cases:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") == "pre-run-proven", act
        assert act.get("call_isolation") == "single-stage", act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r15_p1.json", manifest
    )
    claims = [
        cl.Claim(id=claim_id, title=claim_id, scripts=["produce.sh"], tables=[out_rel])
        for _cid, claim_id, _cmd, out_rel in unsafe_cases
    ] + [
        cl.Claim(id="C_OUTER", title="outer bashenv", scripts=["produce.sh"], tables=["outputs/r15_outer.csv"])
    ] + [
        cl.Claim(id=claim_id, title=claim_id, scripts=["produce.sh"], tables=[out_rel])
        for _cid, claim_id, _cmd, out_rel in safe_cases
    ]
    ledger = cl.ClaimLedger(claims=claims)
    for _cid, claim_id, _cmd, _out_rel in unsafe_cases:
        _assert_unverified_three_modes(ledger, repo, claim_id, "compound_or_unisolated_shell_call")
    _assert_unverified_three_modes(ledger, repo, "C_OUTER", "compound_or_unisolated_shell_call")
    res_strict = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    for _cid, claim_id, _cmd, _out_rel in safe_cases:
        assert res_strict["claims"][claim_id]["status"] == "verified", res_strict["claims"][claim_id]


def test_r15_p2_1_snakemake_output_touched_before_export_caught(repo: Path) -> None:
    """[R15-P2-1] Running an observed `Snakefile`, touching its output without changing bytes,
    and THEN exporting (`changed-since-run`) must report `declared_output_drifted` for an exact
    workflow binding and `ambiguous_workflow_step_drifted` for `workflow_file: null`."""
    import base64

    out_path, out_sha = write_file(repo, "analysis/ef/outputs/smk_pre.csv", "y\n2\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/smk_pre.csv'\n")
    starttime = 1700000000.0
    endtime = 1700000010.0
    os.utime(out_path, (endtime, endtime))

    # Observed Snakefile write captured at `endtime`.
    write_store(
        repo,
        [make_obs(repo, "c_smk_pre", created=[("analysis/ef/outputs/smk_pre.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r15_p2_1",
        actions=[
            make_action(
                repo,
                "e_smk_pre",
                "c_smk_pre",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    # Touch output BEFORE exporting Snakemake metadata -> exporter emits `changed-since-run`!
    os.utime(out_path, (endtime + 45.0, endtime + 45.0))
    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_pre.csv").decode().rstrip("=")

    # 1. Exact workflow binding (`"snakefile": "Snakefile"`).
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": starttime,
                "endtime": endtime,
                "input": [],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Touched before export", scripts=["Snakefile"], tables=["analysis/ef/outputs/smk_pre.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # 2. Null workflow binding (`workflow_file: null`) — fresh export without prior bound record.
    (repo / ".living" / "log" / "declared-steps" / "snakemake" / "fit.json").unlink()
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": starttime,
                "endtime": endtime,
                "input": [],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_unverified_three_modes(ledger, repo, "C1", "ambiguous_workflow_step_drifted")


def test_r15_p2_2_snakemake_newer_rerun_supersedes_export_while_backdated_does_not(
    repo: Path,
) -> None:
    """[R15-P2-2]
    1. Export a Snakemake run at T1, change an input, then observe a strictly newer declared rerun
       at T2 > T1 writing the same output bytes -> NOT falsely contradicted by T1's inputs.
    2. If an UNDECLARED script performs that strictly newer rerun at T2 > T1, still reports
       `producer_script_undeclared` (contradiction).
    3. An earlier observed write at T0 < T1 with disk mtime backdated to T0 is NOT exempted."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/in.csv", "x\n1\n")
    out_path, out_sha = write_file(repo, "analysis/ef/outputs/smk_ord.csv", "y\n2\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/smk_ord.csv'\n")
    _, rogue_sha = write_file(repo, "rogue.py", "print('rogue')\n")

    t0 = 1700000000.0
    t1_start = 1700000100.0
    t1_end = 1700000110.0
    t2 = 1700000200.0
    os.utime(in_path, (t1_start - 5.0, t1_start - 5.0))
    os.utime(out_path, (t1_end, t1_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_ord.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t1_start,
                "endtime": t1_end,
                "input": ["analysis/ef/data/in.csv"],
                "input_checksums": {"analysis/ef/data/in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    # 1. Change input, then observe a strictly newer declared Snakefile rerun at T2 > T1_end.
    write_file(repo, "analysis/ef/data/in.csv", "x\nNEW\n")
    os.utime(out_path, (t2, t2))
    st_t2 = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_t2",
                created=[("analysis/ef/outputs/smk_ord.csv", out_sha)],
                pre=1,
                post=2,
                identity_by_path={
                    "analysis/ef/outputs/smk_ord.csv": {
                        "size": st_t2.st_size,
                        "mtime_ns": st_t2.st_mtime_ns,
                        "ctime_ns": st_t2.st_ctime_ns,
                        "ino": st_t2.st_ino,
                        "dev": st_t2.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r15_ord",
        actions=[
            make_action(
                repo,
                "e_t2",
                "c_t2",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Newer rerun", scripts=["Snakefile"], tables=["analysis/ef/outputs/smk_ord.csv"])]
    )
    res_new = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_new["claims"]["C1"]["status"] == "verified", res_new
    assert res_new["claims"]["C1"]["tables"][0]["code"] == "observed_sole_script_verified"

    # 2. Strictly newer rerun by an UNDECLARED script must still contradict (`producer_script_undeclared`).
    write_manifest(
        repo,
        "sess_r15_ord",
        actions=[
            make_action(
                repo,
                "e_t2_rogue",
                "c_t2",
                script="rogue.py",
                script_sha256=rogue_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="python3 rogue.py",
            )
        ],
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "undeclared_observed_producer")

    # 3. Earlier observed write at T0 < T1_end with disk mtime backdated to T0 must NOT be exempted!
    os.utime(out_path, (t0, t0))
    st_t0 = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_t0",
                created=[("analysis/ef/outputs/smk_ord.csv", out_sha)],
                pre=1,
                post=2,
                identity_by_path={
                    "analysis/ef/outputs/smk_ord.csv": {
                        "size": st_t0.st_size,
                        "mtime_ns": st_t0.st_mtime_ns,
                        "ctime_ns": st_t0.st_ctime_ns,
                        "ino": st_t0.st_ino,
                        "dev": st_t0.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r15_ord",
        actions=[
            make_action(
                repo,
                "e_t0",
                "c_t0",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")


def test_r15_p2_3_custom_snakefile_name_triggers_null_workflow_drift_check(repo: Path) -> None:
    """[R15-P2-3] An observed `snakemake -s pipeline.workflow --cores 1` run (custom non-`.smk`
    filename) paired with a matching `workflow_file: null` export whose input drifted must report
    `ambiguous_workflow_step_drifted`, never `observed_sole_script_verified`."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/wf_in.csv", "a\n1\n")
    out_path, out_sha = write_file(repo, "analysis/ef/outputs/wf_out.csv", "y\n2\n")
    _, wf_sha = write_file(repo, "pipeline.workflow", "rule fit:\n  output: 'analysis/ef/outputs/wf_out.csv'\n")
    starttime = 1700000000.0
    endtime = 1700000010.0
    os.utime(in_path, (starttime - 5.0, starttime - 5.0))
    os.utime(out_path, (endtime, endtime))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/wf_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": starttime,
                "endtime": endtime,
                "input": ["analysis/ef/data/wf_in.csv"],
                "input_checksums": {"analysis/ef/data/wf_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    write_store(
        repo,
        [make_obs(repo, "c_wf_custom", created=[("analysis/ef/outputs/wf_out.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r15_wf",
        actions=[
            make_action(
                repo,
                "e_wf_custom",
                "c_wf_custom",
                script="pipeline.workflow",
                script_sha256=wf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s pipeline.workflow --cores 1",
            )
        ],
    )
    # Drift the declared input -> custom-named Snakefile must be recognized as Snakemake!
    write_file(repo, "analysis/ef/data/wf_in.csv", "a\nDRIFTED\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Custom Snakefile", scripts=["pipeline.workflow"], tables=["analysis/ef/outputs/wf_out.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "ambiguous_workflow_step_drifted")


def test_r15_p2_4_and_p2_5_root_cd_symlink_dot_and_fifo_shebang_nonblocking(repo: Path) -> None:
    """[R15-P2-4 & R15-P2-5]
    1. With symlink `again -> .`, `cd /repo/again/. && bash /repo/produce.sh` must withhold
       `pre-run-proven` and `single-stage`, while `cd . && bash ./produce.sh` still verifies.
    2. `_read_shebang_interpreter` on a FIFO returns `(None, [], {})` immediately without blocking."""
    import time

    prod = repo / "produce.sh"
    write_file(repo, "produce.sh", "#!/usr/bin/env bash\necho ok\n")
    prod.chmod(0o755)
    (repo / "again").symlink_to(".")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo,
        "c_again_dot",
        f"cd {repo}/again/. && bash {repo}/produce.sh",
        lambda: write_file(repo, "outputs/r15_again.csv", "1\n"),
    )
    _run_real_observed_call(
        repo,
        "c_dot_ok",
        "cd . && bash ./produce.sh",
        lambda: write_file(repo, "outputs/r15_dot.csv", "2\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r15_cd", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    assert by_obs["claude:c_again_dot"].get("script_sha256_origin") != "pre-run-proven", by_obs["claude:c_again_dot"]
    assert by_obs["claude:c_again_dot"].get("call_isolation") == "unisolated", by_obs["claude:c_again_dot"]
    assert by_obs["claude:c_dot_ok"].get("script_sha256_origin") == "pre-run-proven", by_obs["claude:c_dot_ok"]
    assert by_obs["claude:c_dot_ok"].get("call_isolation") == "single-stage", by_obs["claude:c_dot_ok"]

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r15_cd.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_AGAIN", title="again dot", scripts=["produce.sh"], tables=["outputs/r15_again.csv"]),
            cl.Claim(id="C_DOT", title="dot ok", scripts=["produce.sh"], tables=["outputs/r15_dot.csv"]),
        ]
    )
    _assert_unverified_three_modes(ledger, repo, "C_AGAIN", "compound_or_unisolated_shell_call")
    res_dot = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_dot["claims"]["C_DOT"]["status"] == "verified", res_dot["claims"]["C_DOT"]

    # [R15-P2-5] Non-blocking descriptor fstat check on a FIFO must never hang!
    if hasattr(os, "mkfifo"):
        import extract_data_lineage_event as edle

        fifo = repo / "fifo_script.sh"
        os.mkfifo(fifo)
        t_start = time.monotonic()
        interp, args, env_vars, unsafe = edle._read_shebang_interpreter("./fifo_script.sh", repo)
        elapsed = time.monotonic() - t_start
        assert (interp, args, env_vars, unsafe) == (None, [], {}, False)
        assert elapsed < 1.0, f"shebang reader blocked on FIFO ({elapsed:.2f}s)"


def test_r15_p2_6_snakemake_dir_suffix_rejected_for_flat_file_digests(repo: Path) -> None:
    """[R15-P2-6] A `.dir` suffix on a Snakemake flat-file checksum must be treated as malformed
    (`at-export`, NOT `changed-since-run`) during export, and legacy `changed-since-run` records
    carrying `.dir` must evaluate persisted timing independently rather than falsely contradicting."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/smk_in.csv", "x\n1\n")
    out_path, _out_sha = write_file(repo, "analysis/ef/outputs/smk_out.csv", "y\n2\n")
    starttime = 1700000000.0
    endtime = 1700000010.0
    os.utime(in_path, (starttime - 5.0, starttime - 5.0))
    os.utime(out_path, (endtime, endtime))

    # 1. Fresh export with `<64hex>.dir` checksum on unchanged Snakemake input -> `at-export`!
    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/smk_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": starttime,
                "endtime": endtime,
                "input": ["analysis/ef/data/smk_in.csv"],
                "input_checksums": {"analysis/ef/data/smk_in.csv": f"sha256:{in_sha}.dir"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    rec_file = repo / ".living" / "log" / "declared-steps" / "snakemake" / "fit.json"
    exported = json.loads(rec_file.read_text(encoding="utf-8"))
    in_rec = exported["steps"][0]["inputs"][0]
    assert in_rec["hash_status"] == "at-export", in_rec

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Snakemake .dir input", tables=["analysis/ef/outputs/smk_out.csv"])]
    )
    res_fresh = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_fresh["claims"]["C1"]["status"] == "unverified", res_fresh
    assert res_fresh["claims"]["C1"]["contradictions"] == []

    # 2. Legacy `changed-since-run` record carrying `<64hex>.dir` evaluates timing independently!
    legacy_in = make_declared_file(
        "analysis/ef/data/smk_in.csv",
        "x\n1\n",
        "changed-since-run",
        tool_hash={"sha256": f"{in_sha}.dir"},
    )
    legacy_in["not_after_mtime"] = starttime
    legacy_out = make_declared_file("analysis/ef/outputs/smk_out.csv", "y\n2\n", "matches-run")
    legacy_out["expected_mtime"] = endtime
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="snakemake:Snakefile:fit",
                inputs=[legacy_in],
                outputs=[legacy_out],
            )
        ],
        tool="snakemake",
        source="fit",
    )
    # mtime <= not_after_mtime -> degrades to unverified (no false contradiction!)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_not_tool_verified")
    # Touch input AFTER not_after_mtime -> timing violation still caught as contradiction!
    os.utime(in_path, (starttime + 30.0, starttime + 30.0))
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r16_p1_1_shebang_env_chdir_split_string_and_explicit_path_rejected(
    repo: Path, tmp_path: Path
) -> None:
    """[R16-P1-1] Direct executable scripts whose `#!` uses `env -S`, `env -C`/`--chdir`,
    `env -P`, or explicit `PATH=...` must withhold BOTH `pre-run-proven` and `single-stage`,
    while plain `#!/usr/bin/env bash` keeps both."""
    import time

    alt = tmp_path / "other_dir"
    alt.mkdir()
    write_file(repo, "s_chdir_s.sh", f"#!/usr/bin/env -S -C {alt} bash\necho repo\n")
    (repo / "s_chdir_s.sh").chmod(0o755)
    write_file(repo, "s_chdir.sh", f"#!/usr/bin/env -C {alt} bash\necho repo\n")
    (repo / "s_chdir.sh").chmod(0o755)
    write_file(repo, "s_split_i.sh", "#!/usr/bin/env -S 'bash \"-i\"'\necho repo\n")
    (repo / "s_split_i.sh").chmod(0o755)
    write_file(repo, "s_plain.sh", "#!/usr/bin/env bash\necho repo\n")
    (repo / "s_plain.sh").chmod(0o755)
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    unsafe_cases = [
        ("c_sc", "C_SC", "./s_chdir_s.sh", "s_chdir_s.sh", "outputs/r16_sc.csv"),
        ("c_ch", "C_CH", "./s_chdir.sh", "s_chdir.sh", "outputs/r16_ch.csv"),
        ("c_si", "C_SI", "./s_split_i.sh", "s_split_i.sh", "outputs/r16_si.csv"),
        ("c_path", "C_PATH", f"PATH={alt} bash ./s_plain.sh", "s_plain.sh", "outputs/r16_path.csv"),
    ]
    for idx, (cid, _claim_id, cmd, _script, out_rel) in enumerate(unsafe_cases):
        _run_real_observed_call(
            repo, cid, cmd, lambda p=out_rel, v=idx: write_file(repo, p, f"u,{v}\n")
        )
    _run_real_observed_call(
        repo,
        "c_plain",
        "./s_plain.sh",
        lambda: write_file(repo, "outputs/r16_plain.csv", "ok,1\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r16", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid, _claim_id, _cmd, _script, _out_rel in unsafe_cases:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act

    act_plain = by_obs["claude:c_plain"]
    assert act_plain.get("script_sha256_origin") == "pre-run-proven", act_plain
    assert act_plain.get("call_isolation") == "single-stage", act_plain

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r16.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id=claim_id, title=claim_id, scripts=[script], tables=[out_rel])
            for _cid, claim_id, _cmd, script, out_rel in unsafe_cases
        ]
        + [cl.Claim(id="C_PLAIN", title="plain", scripts=["s_plain.sh"], tables=["outputs/r16_plain.csv"])]
    )
    for _cid, claim_id, _cmd, _script, _out_rel in unsafe_cases:
        _assert_unverified_three_modes(ledger, repo, claim_id, "compound_or_unisolated_shell_call")
    res_plain = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_plain["claims"]["C_PLAIN"]["status"] == "verified", res_plain["claims"]["C_PLAIN"]


def test_r17_p1_1_and_p2_1_empty_path_and_outer_layer_env_before_env_i(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R17-P1-1 & R17-P2-1]
    1. Empty `PATH=` (inline `PATH=`, `env PATH=`, or inherited `PATH=""`) can resolve commands
       from cwd and must withhold BOTH `pre-run-proven` and `single-stage`.
    2. Explicit unsafe loader/env settings BEFORE an inner `env -i`/`exec -c`/`env -u`
       (e.g. `LD_PRELOAD=/evil.so env -i bash ./other.sh`) must remain `unisolated` rather than
       clearing earlier-layer evidence and emitting a false undeclared-producer contradiction."""
    import time

    write_file(repo, "produce.sh", "#!/usr/bin/env bash\necho ok\n")
    (repo / "produce.sh").chmod(0o755)
    write_file(repo, "other.sh", "#!/usr/bin/env bash\necho other\n")
    (repo / "other.sh").chmod(0o755)
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo, "c_env_empty_path", "env PATH= bash ./produce.sh",
        lambda: write_file(repo, "outputs/r17_ep1.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_empty_path", "PATH= bash ./produce.sh",
        lambda: write_file(repo, "outputs/r17_ep2.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_preload_env_i", "LD_PRELOAD=/tmp/fake.so env -i bash ./other.sh",
        lambda: write_file(repo, "outputs/r17_pre.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_path_env_u", "PATH=/tmp/fake env -u PATH bash ./produce.sh",
        lambda: write_file(repo, "outputs/r17_pu.csv", "4\n"),
    )
    monkeypatch.setenv("PATH", "")
    _run_real_observed_call(
        repo, "c_inh_empty_path", "bash ./produce.sh",
        lambda: write_file(repo, "outputs/r17_iep.csv", "5\n"),
    )
    monkeypatch.undo()

    manifest = stop.extract(
        repo / "events.tmp", "sess_r17_env", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_env_empty_path", "c_empty_path", "c_preload_env_i", "c_path_env_u", "c_inh_empty_path"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r17_env.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_EP1", title="env PATH=", scripts=["produce.sh"], tables=["outputs/r17_ep1.csv"]),
            cl.Claim(id="C_EP2", title="PATH=", scripts=["produce.sh"], tables=["outputs/r17_ep2.csv"]),
            # `other.sh` is UNDECLARED, yet `LD_PRELOAD=... env -i` is unisolated so must NOT contradict!
            cl.Claim(id="C_PRE", title="LD_PRELOAD env -i", scripts=["produce.sh"], tables=["outputs/r17_pre.csv"]),
            cl.Claim(id="C_PU", title="PATH env -u", scripts=["produce.sh"], tables=["outputs/r17_pu.csv"]),
            cl.Claim(id="C_IEP", title="inherited PATH=", scripts=["produce.sh"], tables=["outputs/r17_iep.csv"]),
        ]
    )
    for cid in ("C_EP1", "C_EP2", "C_PRE", "C_PU", "C_IEP"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")


def test_r17_p2_2_and_p2_3_snakemake_observed_at_ordering_and_at_export_digest_mismatch(
    repo: Path,
) -> None:
    """[R17-P2-2 & R17-P2-3]
    1. An observation recorded BEFORE the export's run timestamp (`observed_at < endtime`) must
       NOT supersede the export even if the file's mtime was set later than `endtime`.
    2. A clean `at-export` record whose export digest differs from disk must still check persisted
       `expected_mtime` in BOTH the observed join (catching an older restored output) AND standalone
       verification (catching a replaced output without observations)."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/r17_in.csv", "x\n1\n")
    out_path, out_sha_b = write_file(repo, "analysis/ef/outputs/r17_out.csv", "y\nB\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/r17_out.csv'\n")

    # Export timestamp in 2026-12-05 (AFTER make_obs's default 2026-12-01 observed_at!).
    t_start = 1796428800.0  # 2026-12-05T00:00:00Z
    t_end = 1796428810.0    # 2026-12-05T00:00:10Z
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/r17_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r17_in.csv"],
                "input_checksums": {"analysis/ef/data/r17_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    # 1. [R17-P2-2] Drift input, set file mtime AFTER t_end, but observation has earlier `observed_at`!
    write_file(repo, "analysis/ef/data/r17_in.csv", "x\nDRIFTED\n")
    os.utime(out_path, (t_end + 100.0, t_end + 100.0))
    st_fut = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_early_obs",
                created=[("analysis/ef/outputs/r17_out.csv", out_sha_b)],
                pre=1,
                post=2,
                observed_at="2026-12-01T00:00:00Z",  # BEFORE t_end (2026-12-05)!
                identity_by_path={
                    "analysis/ef/outputs/r17_out.csv": {
                        "size": st_fut.st_size,
                        "mtime_ns": st_fut.st_mtime_ns,
                        "ctime_ns": st_fut.st_ctime_ns,
                        "ino": st_fut.st_ino,
                        "dev": st_fut.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r17_ord",
        actions=[
            make_action(
                repo,
                "e_early_obs",
                "c_early_obs",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R17 ordering", scripts=["Snakefile"], tables=["analysis/ef/outputs/r17_out.csv"])]
    )
    # Must NOT supersede; catches output mtime drift (and/or input drift)!
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # 2. [R17-P2-3a] Observed join: earlier observed write with DIFFERENT bytes `A` and older mtime
    #    against newer clean `at-export` (bytes `B`, `expected_mtime = t_end`) -> MUST contradict!
    write_file(repo, "analysis/ef/data/r17_in.csv", "x\n1\n")
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    _, out_sha_a = write_file(repo, "analysis/ef/outputs/r17_out.csv", "y\nA\n")
    t_old = t_end - 500.0
    os.utime(out_path, (t_old, t_old))
    st_old = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_old_a",
                created=[("analysis/ef/outputs/r17_out.csv", out_sha_a)],
                pre=1,
                post=2,
                observed_at="2026-12-01T00:00:00Z",
                identity_by_path={
                    "analysis/ef/outputs/r17_out.csv": {
                        "size": st_old.st_size,
                        "mtime_ns": st_old.st_mtime_ns,
                        "ctime_ns": st_old.st_ctime_ns,
                        "ino": st_old.st_ino,
                        "dev": st_old.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r17_ord",
        actions=[
            make_action(
                repo,
                "e_old_a",
                "c_old_a",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # 3. [R17-P2-3b] Standalone (no observations): replacing `at-export` output with different bytes
    #    and different mtime -> MUST report `declared_output_drifted` contradiction!
    for p in (repo / ".mycelium" / "io" / "obs").rglob("*.ndjson"):
        p.unlink()
    for p in (repo / ".living" / "log" / "data-lineage").glob("*.json"):
        p.unlink()
    write_file(repo, "analysis/ef/outputs/r17_out.csv", "y\nREPLACED\n")
    os.utime(out_path, (t_end + 40.0, t_end + 40.0))
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")


def test_r17_p2_4_and_p2_5_script_arg_snakemake_and_uppercase_hex_digest(repo: Path) -> None:
    """[R17-P2-4 & R17-P2-5]
    1. An ordinary Python run with `--label snakemake` as a script argument must NOT be mistaken
       for a Snakemake invocation and pick up an unrelated `workflow_file: null` export.
    2. Uppercase hex flat-file digests in Snakemake/DVC metadata must match identical bytes as
       `matches-run`, not false `changed-since-run` drift."""
    import base64

    # 1. [R17-P2-4] Unrelated null-workflow Snakemake export with drifted input + clean Python run
    #    carrying `--label snakemake` argument.
    in_path, in_sha = write_file(repo, "analysis/ef/data/arg_in.csv", "a\n1\n")
    out_path, out_sha = write_file(repo, "analysis/ef/outputs/arg_out.csv", "y\n2\n")
    _, py_sha = write_file(repo, "analyze.py", "print('ok')\n")
    t_start = 1700000000.0
    t_end = 1700000010.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/arg_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/arg_in.csv"],
                "input_checksums": {"analysis/ef/data/arg_in.csv": f"sha256:{in_sha.upper()}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    # [R17-P2-5] Uppercase hex input checksum MUST export as `matches-run`, NOT `changed-since-run`!
    rec_file = repo / ".living" / "log" / "declared-steps" / "snakemake" / "fit.json"
    exported = json.loads(rec_file.read_text(encoding="utf-8"))
    assert exported["steps"][0]["inputs"][0]["hash_status"] == "matches-run", exported

    # Now drift the unrelated Snakemake input and run `python3 analyze.py --label snakemake`.
    write_file(repo, "analysis/ef/data/arg_in.csv", "a\nDRIFTED\n")
    write_store(
        repo,
        [make_obs(repo, "c_py_arg", created=[("analysis/ef/outputs/arg_out.csv", out_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r17_arg",
        actions=[
            make_action(
                repo,
                "e_py_arg",
                "c_py_arg",
                script="analyze.py",
                script_sha256=py_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="python3 analyze.py --label snakemake",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Python arg", scripts=["analyze.py"], tables=["analysis/ef/outputs/arg_out.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res
    assert res["claims"]["C1"]["tables"][0]["code"] == "observed_sole_script_verified"
    assert cpv._bash_cmd_invokes_snakemake("python3 analyze.py --label snakemake") is False
    assert cpv._bash_cmd_invokes_snakemake("python3 -m snakemake -s pipeline.workflow --cores 1") is True
    assert cpv._bash_cmd_invokes_snakemake("uv run snakemake -s pipeline.workflow --cores 1") is True


def test_r18_p1_1_p1_2_and_p3_1_inherited_path_segments_package_wrappers_and_shebang_exec_c(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R18-P1-1, R18-P1-2, R18-P3-1]
    1. Inherited PATH with empty segment (`:/usr/bin`, `/usr/bin:`, `/usr/bin::/bin`) or relative
       segment (`.:/usr/bin`) must withhold BOTH `pre-run-proven` and `single-stage`.
    2. Package wrappers (`uv run`, `conda run`, `poetry run`) must unwrap into inner wrappers/env
       assignments (e.g. `uv run --offline --no-project env PATH= bash ./produce.sh`) and reject
       chdir/env-file flags (`uv run --directory ...`).
    3. Empty-PATH shebang (`#!/usr/bin/env PATH= bash`) and `LD_PRELOAD=... exec -c ...` both
       withhold `pre-run-proven` and `single-stage`."""
    import time

    write_file(repo, "produce.sh", "#!/usr/bin/env bash\necho ok\n")
    (repo / "produce.sh").chmod(0o755)
    write_file(repo, "empty_path_shebang.sh", "#!/usr/bin/env PATH= bash\necho ok\n")
    (repo / "empty_path_shebang.sh").chmod(0o755)
    write_file(repo, "other.sh", "#!/usr/bin/env bash\necho other\n")
    (repo / "other.sh").chmod(0o755)
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    # 1. Inherited PATH with leading `:` and relative `.` segment.
    orig_path = os.environ.get("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("PATH", f":{orig_path}")
    _run_real_observed_call(
        repo, "c_lead_colon", "bash ./produce.sh",
        lambda: write_file(repo, "outputs/r18_lc.csv", "1\n"),
    )
    monkeypatch.setenv("PATH", f".:{orig_path}")
    _run_real_observed_call(
        repo, "c_rel_dot", "bash ./produce.sh",
        lambda: write_file(repo, "outputs/r18_rd.csv", "2\n"),
    )
    monkeypatch.setenv("PATH", orig_path)

    # 2. Package wrappers hiding inner `env PATH=` or unsafe flags.
    _run_real_observed_call(
        repo, "c_uv_env_path", "uv run --offline --no-project env PATH= bash ./produce.sh",
        lambda: write_file(repo, "outputs/r18_uv1.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_conda_env_path", "conda run -n bio env PATH= bash ./produce.sh",
        lambda: write_file(repo, "outputs/r18_co1.csv", "4\n"),
    )
    _run_real_observed_call(
        repo, "c_poetry_env_path", "poetry run env PATH= bash ./produce.sh",
        lambda: write_file(repo, "outputs/r18_po1.csv", "5\n"),
    )

    # 3. [R18-P3-1] Empty-PATH shebang and `LD_PRELOAD=... exec -c ...`.
    _run_real_observed_call(
        repo, "c_shebang_ep", "./empty_path_shebang.sh",
        lambda: write_file(repo, "outputs/r18_sep.csv", "6\n"),
    )
    _run_real_observed_call(
        repo, "c_exec_c", "LD_PRELOAD=/tmp/fake.so exec -c bash ./other.sh",
        lambda: write_file(repo, "outputs/r18_ec.csv", "7\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r18_env", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    all_cids = (
        "c_lead_colon",
        "c_rel_dot",
        "c_uv_env_path",
        "c_conda_env_path",
        "c_poetry_env_path",
        "c_shebang_ep",
        "c_exec_c",
    )
    for cid in all_cids:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r18_env.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_LC", title="lead colon", scripts=["produce.sh"], tables=["outputs/r18_lc.csv"]),
            cl.Claim(id="C_RD", title="rel dot", scripts=["produce.sh"], tables=["outputs/r18_rd.csv"]),
            cl.Claim(id="C_UV1", title="uv env PATH=", scripts=["produce.sh"], tables=["outputs/r18_uv1.csv"]),
            cl.Claim(id="C_CO1", title="conda env PATH=", scripts=["produce.sh"], tables=["outputs/r18_co1.csv"]),
            cl.Claim(id="C_PO1", title="poetry env PATH=", scripts=["produce.sh"], tables=["outputs/r18_po1.csv"]),
            cl.Claim(id="C_SEP", title="shebang PATH=", scripts=["empty_path_shebang.sh"], tables=["outputs/r18_sep.csv"]),
            cl.Claim(id="C_EC", title="LD_PRELOAD exec -c", scripts=["produce.sh"], tables=["outputs/r18_ec.csv"]),
        ]
    )
    for cid in ("C_LC", "C_RD", "C_UV1", "C_CO1", "C_PO1", "C_SEP", "C_EC"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")


def test_r18_p2_1_to_p2_4_quoted_semi_same_sec_rerun_same_mtime_bytes_and_overflow_mtime(
    repo: Path,
) -> None:
    """[R18-P2-1, R18-P2-2, R18-P2-3, R18-P2-4]
    1. Quoted punctuation (`python3 analyze.py --label ';' snakemake`) must NOT split a stage or
       trigger null-workflow Snakemake matching.
    2. A same-second Snakemake rerun after fractional `expected_mtime` with whole-second
       `observed_at` in that same second must supersede the older export (no false drift).
    3. An older observation matching disk bytes `A` paired with a newer `at-export` record carrying
       different bytes `B` at the SAME `expected_mtime` must NOT verify (catches drift).
    4. A huge JSON integer (`10**400`) in `expected_mtime` / `not_after_mtime` must NOT raise
       `OverflowError`."""
    import base64

    # 1. [R18-P2-1] Quoted `;` before `snakemake` argument.
    assert cpv._bash_cmd_invokes_snakemake("python3 analyze.py --label ';' snakemake") is False
    assert cpv._bash_cmd_invokes_snakemake('python3 analyze.py --label "&&" snakemake') is False
    assert cpv._bash_cmd_invokes_snakemake("cd sub && snakemake -s custom.wf --cores 1") is True

    in_path, in_sha = write_file(repo, "analysis/ef/data/r18_in.csv", "a\n1\n")
    out_path, out_sha_a = write_file(repo, "analysis/ef/outputs/r18_out.csv", "y\nA\n")
    _, py_sha = write_file(repo, "analyze.py", "print('ok')\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/r18_out.csv'\n")

    # Fractional `expected_mtime` inside 2026-12-05T00:00:10Z (`1796428810.20`).
    t_start = 1796428805.0
    t_end = 1796428810.20
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/r18_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r18_in.csv"],
                "input_checksums": {"analysis/ef/data/r18_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    write_file(repo, "analysis/ef/data/r18_in.csv", "a\nDRIFTED\n")
    write_store(
        repo,
        [make_obs(repo, "c_qsemi", created=[("analysis/ef/outputs/r18_out.csv", out_sha_a)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "sess_r18_qsemi",
        actions=[
            make_action(
                repo,
                "e_qsemi",
                "c_qsemi",
                script="analyze.py",
                script_sha256=py_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="python3 analyze.py --label ';' snakemake",
            )
        ],
    )
    ledger_py = cl.ClaimLedger(
        claims=[cl.Claim(id="C_PY", title="quoted semi", scripts=["analyze.py"], tables=["analysis/ef/outputs/r18_out.csv"])]
    )
    res_py = cpv.verify_ledger_provenance(ledger_py, repo, default_mode="strict")
    assert res_py["claims"]["C_PY"]["status"] == "verified", res_py

    # 2. [R18-P2-2] Same-second rerun at `1796428810.50` with whole-second `observed_at`
    #    `"2026-12-05T00:00:10Z"` supersedes the `1796428810.20` export cleanly!
    (repo / ".living" / "log" / "declared-steps" / "snakemake" / "fit.json").unlink()
    write_file(repo, "analysis/ef/data/r18_in.csv", "a\n1\n")
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r18_in.csv"],
                "input_checksums": {"analysis/ef/data/r18_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    write_file(repo, "analysis/ef/data/r18_in.csv", "a\nNEW_INPUT\n")
    os.utime(out_path, (1796428810.50, 1796428810.50))
    st_same_sec = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_same_sec",
                created=[("analysis/ef/outputs/r18_out.csv", out_sha_a)],
                pre=1,
                post=2,
                observed_at="2026-12-05T00:00:10Z",
                identity_by_path={
                    "analysis/ef/outputs/r18_out.csv": {
                        "size": st_same_sec.st_size,
                        "mtime_ns": st_same_sec.st_mtime_ns,
                        "ctime_ns": st_same_sec.st_ctime_ns,
                        "ino": st_same_sec.st_ino,
                        "dev": st_same_sec.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r18_qsemi",
        actions=[
            make_action(
                repo,
                "e_same_sec",
                "c_same_sec",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    ledger_sf = cl.ClaimLedger(
        claims=[cl.Claim(id="C_SF", title="same sec rerun", scripts=["Snakefile"], tables=["analysis/ef/outputs/r18_out.csv"])]
    )
    res_same = cpv.verify_ledger_provenance(ledger_sf, repo, default_mode="strict")
    assert res_same["claims"]["C_SF"]["status"] == "verified", res_same

    # 3. [R18-P2-3] Different bytes `B` exported at the SAME `expected_mtime = t_end`, disk has `A`
    #    at that exact `t_end` (matching older observation) + drifted input -> MUST contradict!
    (repo / ".living" / "log" / "declared-steps" / "snakemake" / "fit.json").unlink()
    write_file(repo, "analysis/ef/data/r18_in.csv", "a\n1\n")
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    write_file(repo, "analysis/ef/outputs/r18_out.csv", "y\nB_DIFFERENT\n")
    os.utime(out_path, (t_end, t_end))
    eds.export(repo, "snakemake")
    # Put back bytes `A` at the EXACT same `t_end`, drift input, keep observation of `A` at `t_end`!
    write_file(repo, "analysis/ef/data/r18_in.csv", "a\nDRIFTED_AGAIN\n")
    write_file(repo, "analysis/ef/outputs/r18_out.csv", "y\nA\n")
    os.utime(out_path, (t_end, t_end))
    st_same_mt = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_same_mt",
                created=[("analysis/ef/outputs/r18_out.csv", out_sha_a)],
                pre=1,
                post=2,
                observed_at="2026-12-05T00:00:10Z",
                identity_by_path={
                    "analysis/ef/outputs/r18_out.csv": {
                        "size": st_same_mt.st_size,
                        "mtime_ns": st_same_mt.st_mtime_ns,
                        "ctime_ns": st_same_mt.st_ctime_ns,
                        "ino": st_same_mt.st_ino,
                        "dev": st_same_mt.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r18_qsemi",
        actions=[
            make_action(
                repo,
                "e_same_mt",
                "c_same_mt",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    _assert_contradiction_three_modes(ledger_sf, repo, "C_SF", "declared_output_drifted")

    # 4. [R18-P2-4] Huge JSON integer (`10**400`) in `expected_mtime` & `not_after_mtime` must NOT
    #    raise `OverflowError` in standalone verification!
    for p in (repo / ".mycelium" / "io" / "obs").rglob("*.ndjson"):
        p.unlink()
    for p in (repo / ".living" / "log" / "data-lineage").glob("*.json"):
        p.unlink()
    rec_path = repo / ".living" / "log" / "declared-steps" / "snakemake" / "fit.json"
    rec_obj = json.loads(rec_path.read_text(encoding="utf-8"))
    rec_obj["steps"][0]["inputs"][0]["not_after_mtime"] = 10**400
    rec_obj["steps"][0]["outputs"][0]["expected_mtime"] = 10**400
    rec_path.write_text(json.dumps(rec_obj), encoding="utf-8")
    res_ovf = cpv.verify_ledger_provenance(ledger_sf, repo, default_mode="strict")
    assert res_ovf["claims"]["C_SF"]["status"] == "unverified", res_ovf


def test_r19_p1_1_and_p3_2_launcher_wrappers_and_all_empty_path_positions(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R19-P1-1 & R19-P3-2]
    1. Launcher wrappers (`uv run`, `conda run`, `poetry run`) fail closed regardless of env vars
       (`UV_WORKING_DIR`, `UV_ENV_FILE`) or flags (`--directory`, `--env-file`).
    2. Trailing (`/usr/bin:`) and interior (`/usr/bin::/bin`) empty PATH segments also withhold
       BOTH `pre-run-proven` and `single-stage`."""
    import time

    alt = tmp_path / "alt_uv_dir"
    alt.mkdir()
    write_file(repo, "produce.sh", "#!/usr/bin/env bash\necho repo\n")
    (repo / "produce.sh").chmod(0o755)
    write_file(repo, "sub/produce.sh", "#!/usr/bin/env bash\necho sub\n")
    (repo / "sub/produce.sh").chmod(0o755)
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    # 1. `UV_WORKING_DIR` / `UV_ENV_FILE` with plain `uv run` + explicit `--directory`/`--env-file`.
    monkeypatch.setenv("UV_WORKING_DIR", str(alt))
    _run_real_observed_call(
        repo, "c_uv_wd", "uv run --offline --no-project bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_uvwd.csv", "1\n"),
    )
    monkeypatch.delenv("UV_WORKING_DIR", raising=False)
    monkeypatch.setenv("UV_ENV_FILE", str(alt / "evil.env"))
    _run_real_observed_call(
        repo, "c_uv_ef", "uv run --offline --no-project bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_uvef.csv", "2\n"),
    )
    monkeypatch.delenv("UV_ENV_FILE", raising=False)
    _run_real_observed_call(
        repo, "c_uv_dir", "uv run --directory sub bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_uvdir.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_uv_envf", f"uv run --env-file {alt}/e.env bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_uvenvf.csv", "4\n"),
    )
    _run_real_observed_call(
        repo, "c_conda_run", "conda run -n bio bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_conda.csv", "4b\n"),
    )
    _run_real_observed_call(
        repo, "c_poetry_run", "poetry run bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_poetry.csv", "4c\n"),
    )

    # 2. Trailing and interior empty `PATH` segments.
    orig_path = os.environ.get("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("PATH", f"{orig_path}:")
    _run_real_observed_call(
        repo, "c_trail_colon", "bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_tc.csv", "5\n"),
    )
    monkeypatch.setenv("PATH", f"/usr/bin::/bin")
    _run_real_observed_call(
        repo, "c_mid_colon", "bash ./produce.sh",
        lambda: write_file(repo, "outputs/r19_mc.csv", "6\n"),
    )
    monkeypatch.setenv("PATH", orig_path)

    manifest = stop.extract(
        repo / "events.tmp", "sess_r19_env", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    cids = (
        "c_uv_wd", "c_uv_ef", "c_uv_dir", "c_uv_envf",
        "c_conda_run", "c_poetry_run", "c_trail_colon", "c_mid_colon",
    )
    for cid in cids:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r19_env.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_WD", title="uv wd", scripts=["produce.sh"], tables=["outputs/r19_uvwd.csv"]),
            cl.Claim(id="C_EF", title="uv ef", scripts=["produce.sh"], tables=["outputs/r19_uvef.csv"]),
            cl.Claim(id="C_DIR", title="uv dir", scripts=["sub/produce.sh"], tables=["outputs/r19_uvdir.csv"]),
            cl.Claim(id="C_ENVF", title="uv envf", scripts=["produce.sh"], tables=["outputs/r19_uvenvf.csv"]),
            cl.Claim(id="C_CONDA", title="conda run", scripts=["produce.sh"], tables=["outputs/r19_conda.csv"]),
            cl.Claim(id="C_POETRY", title="poetry run", scripts=["produce.sh"], tables=["outputs/r19_poetry.csv"]),
            cl.Claim(id="C_TC", title="trail colon", scripts=["produce.sh"], tables=["outputs/r19_tc.csv"]),
            cl.Claim(id="C_MC", title="mid colon", scripts=["produce.sh"], tables=["outputs/r19_mc.csv"]),
        ]
    )
    for cid in ("C_WD", "C_EF", "C_DIR", "C_ENVF", "C_CONDA", "C_POETRY", "C_TC", "C_MC"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")


def test_r19_p2_1_p2_2_and_p3_1_window_endpoint_malformed_endtime_and_comments(
    repo: Path,
) -> None:
    """[R19-P2-1, R19-P2-2, R19-P3-1]
    1. Whole-second `observed_at` (`00:00:10Z`) excludes its upper endpoint `00:00:11.000Z` and
       must NOT supersede a conflicting Snakemake export.
    2. Overflowing `endtime` (`10**400`) in `.snakemake/metadata` must be skipped on re-export so
       it cannot erase a previously recorded drifted step (`declared_output_drifted`).
    3. Raw manifest comments (`python3 analyze.py # old backend; snakemake`) must NOT trigger
       Snakemake invocation detection."""
    import base64

    # 3. [R19-P3-1] Comment containing `; snakemake` is ignored while `#` inside a word still splits.
    assert cpv._bash_cmd_invokes_snakemake("python3 analyze.py # old backend; snakemake") is False
    assert cpv._bash_cmd_invokes_snakemake("python3 analyze.py --tag a#b; snakemake -s wf") is True

    in_path, in_sha = write_file(repo, "analysis/ef/data/r19_in.csv", "a\n1\n")
    out_path, out_sha = write_file(repo, "analysis/ef/outputs/r19_out.csv", "y\n2\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/r19_out.csv'\n")

    t_start = 1796428805.0
    t_end = 1796428810.20  # 2026-12-05T00:00:10.20Z
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/r19_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r19_in.csv"],
                "input_checksums": {"analysis/ef/data/r19_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    # 1. [R19-P2-1] Output mtime at exact excluded upper endpoint `00:00:11.000Z` with
    #    `observed_at = "2026-12-05T00:00:10Z"` MUST NOT supersede the export!
    write_file(repo, "analysis/ef/data/r19_in.csv", "a\nDRIFTED\n")
    os.utime(out_path, (1796428811.0, 1796428811.0))
    st_endp = out_path.stat()
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_endp",
                created=[("analysis/ef/outputs/r19_out.csv", out_sha)],
                pre=1,
                post=2,
                observed_at="2026-12-05T00:00:10Z",
                identity_by_path={
                    "analysis/ef/outputs/r19_out.csv": {
                        "size": st_endp.st_size,
                        "mtime_ns": st_endp.st_mtime_ns,
                        "ctime_ns": st_endp.st_ctime_ns,
                        "ino": st_endp.st_ino,
                        "dev": st_endp.st_dev,
                    }
                },
            )
        ],
    )
    write_manifest(
        repo,
        "sess_r19_endp",
        actions=[
            make_action(
                repo,
                "e_endp",
                "c_endp",
                script="Snakefile",
                script_sha256=sf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="snakemake -s Snakefile --cores 1",
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R19 endpoint", scripts=["Snakefile"], tables=["analysis/ef/outputs/r19_out.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")

    # 2. [R19-P2-2] Replace output bytes, then corrupt `.snakemake/metadata` with overflowing
    #    `endtime: 10**400` and re-export -> MUST preserve `changed-since-run` / `declared_output_drifted`!
    for p in (repo / ".mycelium" / "io" / "obs").rglob("*.ndjson"):
        p.unlink()
    for p in (repo / ".living" / "log" / "data-lineage").glob("*.json"):
        p.unlink()
    write_file(repo, "analysis/ef/outputs/r19_out.csv", "y\nTAMPERED\n")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": 10**400,
                "input": ["analysis/ef/data/r19_in.csv"],
                "input_checksums": {"analysis/ef/data/r19_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")


def test_r20_p1_1_r_without_vanilla_and_python_startup_env_withhold_proof(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R20-P1-1]
    1. `Rscript ./noop.R` without `--vanilla` (which sources `.Rprofile`/`.Renviron`) must withhold
       `pre-run-proven` and `single-stage`, while `Rscript --vanilla ./noop.R` passes `strict`.
    2. `PYTHONPATH` (explicit or inherited) and `PYTHONUSERBASE` (inherited) on Python runs can
       load `sitecustomize.py`/`usercustomize.py` and must withhold `pre-run-proven` and
       `single-stage`, while clean `python3 ./noop.py` passes `strict`."""
    import time

    write_file(repo, "noop.R", "cat('ok\\n')\n")
    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo, "c_r_plain", "Rscript ./noop.R",
        lambda: write_file(repo, "outputs/r20_r_plain.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_r_vanilla", "Rscript --vanilla ./noop.R",
        lambda: write_file(repo, "outputs/r20_r_van.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_py_exp_pp", "PYTHONPATH=. python3 ./noop.py",
        lambda: write_file(repo, "outputs/r20_py_exp.csv", "3\n"),
    )
    monkeypatch.setenv("PYTHONPATH", str(repo))
    _run_real_observed_call(
        repo, "c_py_inh_pp", "python3 ./noop.py",
        lambda: write_file(repo, "outputs/r20_py_inh.csv", "4\n"),
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PYTHONUSERBASE", str(repo))
    _run_real_observed_call(
        repo, "c_py_ub", "python3 ./noop.py",
        lambda: write_file(repo, "outputs/r20_py_ub.csv", "5\n"),
    )
    monkeypatch.delenv("PYTHONUSERBASE", raising=False)
    _run_real_observed_call(
        repo, "c_py_clean", "python3 ./noop.py",
        lambda: write_file(repo, "outputs/r20_py_ok.csv", "6\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r20_interp", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_r_plain", "c_py_exp_pp", "c_py_inh_pp", "c_py_ub"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", act
        assert act.get("call_isolation") == "unisolated", act
    for cid in ("c_r_vanilla", "c_py_clean"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") == "pre-run-proven", act
        assert act.get("call_isolation") == "single-stage", act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r20_interp.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_RP", title="R plain", scripts=["noop.R"], tables=["outputs/r20_r_plain.csv"]),
            cl.Claim(id="C_RV", title="R vanilla", scripts=["noop.R"], tables=["outputs/r20_r_van.csv"]),
            cl.Claim(id="C_PE", title="py exp pp", scripts=["noop.py"], tables=["outputs/r20_py_exp.csv"]),
            cl.Claim(id="C_PI", title="py inh pp", scripts=["noop.py"], tables=["outputs/r20_py_inh.csv"]),
            cl.Claim(id="C_PU", title="py ub", scripts=["noop.py"], tables=["outputs/r20_py_ub.csv"]),
            cl.Claim(id="C_PO", title="py ok", scripts=["noop.py"], tables=["outputs/r20_py_ok.csv"]),
        ]
    )
    for cid in ("C_RP", "C_PE", "C_PI", "C_PU"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    for cid in ("C_RV", "C_PO"):
        assert res_ok["claims"][cid]["status"] == "verified", res_ok["claims"][cid]


def test_r20_p2_1_p3_1_and_p3_2_null_timestamps_line_continuation_and_ns_window(
    repo: Path,
) -> None:
    """[R20-P2-1, R20-P3-1, R20-P3-2]
    1. Explicit `starttime: null` and `endtime: null` in `.snakemake/metadata` must be skipped on
       re-export so they never erase previously recorded input or output drift.
    2. Line continuation `\\<newline>` before `# old backend; snakemake` keeps `#` at word start.
    3. Whole-second `observed_at` (`00:00:10Z`) uses exact integer nanoseconds so `10.999999999Z`
       (1 ns inside the window) is accepted while `11.000000000Z` is excluded."""
    import base64

    # 2. [R20-P3-1] Backslash-newline line continuation before comment.
    assert cpv._bash_cmd_invokes_snakemake("python3 analyze.py \\\n# old backend; snakemake") is False

    in_path, in_sha = write_file(repo, "analysis/ef/data/r20_in.csv", "a\n1\n")
    out_path, out_sha = write_file(repo, "analysis/ef/outputs/r20_out.csv", "y\n2\n")
    _, sf_sha = write_file(repo, "Snakefile", "rule fit:\n  output: 'analysis/ef/outputs/r20_out.csv'\n")
    t_start = 1796428805.0
    t_end = 1796428810.20
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/r20_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r20_in.csv"],
                "input_checksums": {"analysis/ef/data/r20_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R20 smk", scripts=["Snakefile"], tables=["analysis/ef/outputs/r20_out.csv"])]
    )

    # 3. [R20-P3-2] 1 ns inside `[10.0, 11.0)` (`1796428810_999_999_999` ns) MUST supersede!
    write_file(repo, "analysis/ef/data/r20_in.csv", "a\nNEW\n")
    ns_inside = 1796428810_999_999_999
    os.utime(out_path, ns=(ns_inside, ns_inside))
    st_in = out_path.stat()
    if st_in.st_mtime_ns == ns_inside:
        write_store(
            repo,
            [
                make_obs(
                    repo,
                    "c_ns_in",
                    created=[("analysis/ef/outputs/r20_out.csv", out_sha)],
                    pre=1,
                    post=2,
                    observed_at="2026-12-05T00:00:10Z",
                    identity_by_path={
                        "analysis/ef/outputs/r20_out.csv": {
                            "size": st_in.st_size,
                            "mtime_ns": st_in.st_mtime_ns,
                            "ctime_ns": st_in.st_ctime_ns,
                            "ino": st_in.st_ino,
                            "dev": st_in.st_dev,
                        }
                    },
                )
            ],
        )
        write_manifest(
            repo,
            "sess_r20_ns",
            actions=[
                make_action(
                    repo,
                    "e_ns_in",
                    "c_ns_in",
                    script="Snakefile",
                    script_sha256=sf_sha,
                    script_sha256_origin="pre-run-proven",
                    bash_cmd="snakemake -s Snakefile --cores 1",
                )
            ],
        )
        res_ns = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
        assert res_ns["claims"]["C1"]["status"] == "verified", res_ns

    # 1. [R20-P2-1] Explicit `starttime: null` and `endtime: null` must NOT erase recorded drift!
    for p in (repo / ".mycelium" / "io" / "obs").rglob("*.ndjson"):
        p.unlink()
    for p in (repo / ".living" / "log" / "data-lineage").glob("*.json"):
        p.unlink()
    # (a) Input drifted -> re-export with `starttime: null` preserves `declared_input_drifted`!
    os.utime(out_path, (t_end, t_end))
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": None,
                "endtime": t_end,
                "input": ["analysis/ef/data/r20_in.csv"],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # (b) Output drifted -> re-export with `endtime: null` preserves `declared_output_drifted`!
    write_file(repo, "analysis/ef/outputs/r20_out.csv", "y\nREPLACED\n")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": None,
                "input": ["analysis/ef/data/r20_in.csv"],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_output_drifted")


def test_r21_p1_1_r_workspace_restore_and_trailing_restore_withhold_proof(repo: Path) -> None:
    """[R21-P1-1]
    1. `R --no-init-file --no-environ --no-site-file -f noop.R` leaves `.RData` restore enabled
       and must withhold `pre-run-proven` and `single-stage`.
    2. Trailing `--restore` after `-f noop.R` or after `--` (for both `R` and `Rscript`) must
       override `--vanilla` and withhold `pre-run-proven` and `single-stage`.
    3. `R --vanilla -f noop.R`, `R --no-init-file --no-environ --no-site-file --no-restore -f noop.R`,
       and `R --vanilla -f noop.R --args --restore` pass `strict`."""
    import time

    write_file(repo, "noop.R", "cat('ok\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    unsafe_cases = [
        ("c_r_no_restore_missing", "R --no-init-file --no-environ --no-site-file -f noop.R", "outputs/r21_r1.csv"),
        ("c_r_trailing_restore", "R --vanilla -f noop.R --restore", "outputs/r21_r2.csv"),
        ("c_r_dashdash_restore", "R --vanilla -f noop.R -- --restore", "outputs/r21_r3.csv"),
        ("c_rscript_restore", "Rscript --vanilla --restore noop.R", "outputs/r21_r4.csv"),
    ]
    safe_cases = [
        ("c_r_vanilla", "R --vanilla -f noop.R", "outputs/r21_r_ok1.csv"),
        ("c_r_all_four", "R --no-init-file --no-environ --no-site-file --no-restore -f noop.R", "outputs/r21_r_ok2.csv"),
        ("c_r_after_args", "R --vanilla -f noop.R --args --restore", "outputs/r21_r_ok3.csv"),
    ]
    # Also verify `Rscript --vanilla -- --restore noop.R` cannot earn `pre-run-proven` or pass `strict`.
    _run_real_observed_call(
        repo,
        "c_rscript_dashdash_restore",
        "Rscript --vanilla -- --restore noop.R",
        lambda: write_file(repo, "outputs/r21_r5.csv", "99\n"),
    )
    for idx, (cid, cmd, out_rel) in enumerate(unsafe_cases + safe_cases):
        _run_real_observed_call(
            repo, cid, cmd, lambda p=out_rel, i=idx: write_file(repo, p, f"{i}\n")
        )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r21_r", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    dd_act = by_obs.get("claude:c_rscript_dashdash_restore")
    if dd_act is not None:
        assert dd_act.get("script_sha256_origin") != "pre-run-proven", dd_act
        assert dd_act.get("call_isolation") == "unisolated", dd_act
    for cid, _, _ in unsafe_cases:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    for cid, _, _ in safe_cases:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") == "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "single-stage", (cid, act)

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r21_r.json", manifest
    )
    claims = [
        cl.Claim(id=f"C_{cid}", title=cid, scripts=["noop.R"], tables=[out_rel])
        for cid, _, out_rel in unsafe_cases + safe_cases
    ] + [
        cl.Claim(
            id="C_c_rscript_dashdash_restore",
            title="rscript -- --restore",
            scripts=["noop.R"],
            tables=["outputs/r21_r5.csv"],
        )
    ]
    ledger = cl.ClaimLedger(claims=claims)
    for cid, _, _ in unsafe_cases:
        _assert_unverified_three_modes(ledger, repo, f"C_{cid}", "compound_or_unisolated_shell_call")
    res_dd = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_dd["claims"]["C_c_rscript_dashdash_restore"]["status"] == "unverified", res_dd["claims"]["C_c_rscript_dashdash_restore"]
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    for cid, _, _ in safe_cases:
        assert res_ok["claims"][f"C_{cid}"]["status"] == "verified", (cid, res_ok["claims"][f"C_{cid}"])


def test_r21_p1_2_python_user_site_customize_and_pth_withhold_proof(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R21-P1-2] When user site-packages contains `usercustomize.py`, an executable `.pth`, or
    a redirecting `.pth`, default `python3 ./noop.py` (and `PYTHONNOUSERSITE=1 python3 -E`) must
    withhold `pre-run-proven` and `single-stage`, while `python3 -s` and `PYTHONNOUSERSITE=1`
    (without `-E`) still pass `strict`."""
    import time

    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    # Case A: `usercustomize.py` in user site-packages.
    fake_home_a = tmp_path / "home_uc"
    sp_a = fake_home_a / ".local" / "lib" / "python3.11" / "site-packages"
    sp_a.mkdir(parents=True)
    (sp_a / "usercustomize.py").write_text("# startup hook\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home_a))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    _run_real_observed_call(
        repo, "c_uc_default", "python3 ./noop.py",
        lambda: write_file(repo, "outputs/r21_uc_def.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_uc_minus_E", "PYTHONNOUSERSITE=1 python3 -E ./noop.py",
        lambda: write_file(repo, "outputs/r21_uc_E.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_uc_minus_s", "python3 -s ./noop.py",
        lambda: write_file(repo, "outputs/r21_uc_s.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_uc_nousersite", "PYTHONNOUSERSITE=1 python3 ./noop.py",
        lambda: write_file(repo, "outputs/r21_uc_env.csv", "4\n"),
    )

    # Case B: executable `.pth` in macOS-layout user site-packages.
    fake_home_b = tmp_path / "home_pth"
    sp_b = fake_home_b / "Library" / "Python" / "3.14" / "lib" / "python" / "site-packages"
    sp_b.mkdir(parents=True)
    (sp_b / "hook.pth").write_text("import os; os.getcwd()\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home_b))
    _run_real_observed_call(
        repo, "c_pth_exec", "python3 ./noop.py",
        lambda: write_file(repo, "outputs/r21_pth_exec.csv", "5\n"),
    )

    # Case C: redirecting `.pth` pointing to a directory containing `usercustomize.py`.
    fake_home_c = tmp_path / "home_redir"
    sp_c = fake_home_c / ".local" / "lib" / "python3.14" / "site-packages"
    sp_c.mkdir(parents=True)
    ext_dir = tmp_path / "ext_uc_dir"
    ext_dir.mkdir(parents=True)
    (ext_dir / "usercustomize.py").write_text("# redirected hook\n", encoding="utf-8")
    (sp_c / "redir.pth").write_text(str(ext_dir) + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home_c))
    _run_real_observed_call(
        repo, "c_pth_redir", "python3 ./noop.py",
        lambda: write_file(repo, "outputs/r21_pth_redir.csv", "6\n"),
    )

    # Extract under each HOME configuration so user site-packages detection is verified per case.
    manifest_c = stop.extract(
        repo / "events.tmp", "sess_r21_py_c", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs_c = {act.get("observation_id"): act for act in manifest_c["actions"]}
    assert by_obs_c["claude:c_pth_redir"].get("script_sha256_origin") != "pre-run-proven"
    assert by_obs_c["claude:c_pth_redir"].get("call_isolation") == "unisolated"

    # Now verify Case A and Case B directly under their respective HOME values.
    monkeypatch.setenv("HOME", str(fake_home_a))
    manifest_a = stop.extract(
        repo / "events.tmp", "sess_r21_py_a", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs_a = {act.get("observation_id"): act for act in manifest_a["actions"]}
    for cid in ("c_uc_default", "c_uc_minus_E"):
        act = by_obs_a[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    for cid in ("c_uc_minus_s", "c_uc_nousersite"):
        act = by_obs_a[f"claude:{cid}"]
        assert act.get("script_sha256_origin") == "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "single-stage", (cid, act)

    monkeypatch.setenv("HOME", str(fake_home_b))
    manifest_b = stop.extract(
        repo / "events.tmp", "sess_r21_py_b", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs_b = {act.get("observation_id"): act for act in manifest_b["actions"]}
    assert by_obs_b["claude:c_pth_exec"].get("script_sha256_origin") != "pre-run-proven"
    assert by_obs_b["claude:c_pth_exec"].get("call_isolation") == "unisolated"

    # Persist Case A manifest and verify end-to-end strict provenance ledger behavior.
    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r21_py_a.json", manifest_a
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_DEF", title="uc default", scripts=["noop.py"], tables=["outputs/r21_uc_def.csv"]),
            cl.Claim(id="C_E", title="uc -E", scripts=["noop.py"], tables=["outputs/r21_uc_E.csv"]),
            cl.Claim(id="C_S", title="uc -s", scripts=["noop.py"], tables=["outputs/r21_uc_s.csv"]),
            cl.Claim(id="C_ENV", title="uc env", scripts=["noop.py"], tables=["outputs/r21_uc_env.csv"]),
        ]
    )
    for cid in ("C_DEF", "C_E"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    for cid in ("C_S", "C_ENV"):
        assert res_ok["claims"][cid]["status"] == "verified", (cid, res_ok["claims"][cid])


def test_r21_p2_1_and_p3_1_omitted_snakemake_starttime_and_continued_snakemake_name(
    repo: Path,
) -> None:
    """[R21-P2-1, R21-P3-1]
    1. Re-exporting Snakemake metadata with a valid `endtime` and an omitted `starttime` key
       must preserve previously recorded input drift (`declared_input_drifted`) instead of
       downgrading it to `unverified`.
    2. `_bash_cmd_invokes_snakemake` must detect line-continued executable names like
       `sna\\<newline>kemake`."""
    import base64

    # [R21-P3-1 + R23-P3-1] Continued executable name: Bash strips `\<LF>` and preserves `\<CR><LF>`.
    assert cpv._bash_cmd_invokes_snakemake("sna\\\nkemake -s pipeline.workflow --cores 1") is True
    assert cpv._bash_cmd_invokes_snakemake("sna\\\r\nkemake --cores 1") is False

    # [R21-P2-1] Omitted `starttime` must NOT erase recorded input drift!
    in_path, in_sha = write_file(repo, "analysis/ef/data/r21_in.csv", "a\n1\n")
    out_path, _ = write_file(repo, "analysis/ef/outputs/r21_out.csv", "y\n2\n")
    t_start = 1796428805.0
    t_end = 1796428810.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/r21_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r21_in.csv"],
                "input_checksums": {"analysis/ef/data/r21_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    # Drift the input (`mtime > starttime`, changed bytes) and export -> `declared_input_drifted`.
    write_file(repo, "analysis/ef/data/r21_in.csv", "a\nDRIFTED\n")
    os.utime(in_path, (t_start + 50.0, t_start + 50.0))
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R21 omitted starttime", tables=["analysis/ef/outputs/r21_out.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Re-export with valid `endtime` and OMITTED `starttime` key -> MUST preserve contradiction!
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "endtime": t_end,
                "input": ["analysis/ef/data/r21_in.csv"],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r22_p1_1_python_attached_flag_arg_and_zero_nousersite_withhold_proof(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R22-P1-1]
    1. `-Wdefault::ResourceWarning` has `s` inside the `-W` argument (NOT `-s`) and must NOT
       disable user site checking.
    2. `PYTHONNOUSERSITE=0` leaves user site enabled in CPython and must withhold `pre-run-proven`
       and `single-stage`, while `-sWdefault::ResourceWarning` and `PYTHONNOUSERSITE=1` pass."""
    import time

    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    fake_home = tmp_path / "home_r22_p1_1"
    sp = fake_home / ".local" / "lib" / "python3.14" / "site-packages"
    sp.mkdir(parents=True)
    (sp / "usercustomize.py").write_text("# startup hook\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    assert hook_ev._scan_python_short_flags(["-Wdefault::ResourceWarning", "./noop.py"]) == set()
    assert hook_ev._scan_python_short_flags(["-sWdefault::ResourceWarning", "./noop.py"]) == {"s"}

    unsafe_cases = [
        ("c_w_res", "python3 -Wdefault::ResourceWarning ./noop.py", "outputs/r22_w.csv"),
        ("c_zero_env", "PYTHONNOUSERSITE=0 python3 ./noop.py", "outputs/r22_z.csv"),
    ]
    safe_cases = [
        ("c_sw_ok", "python3 -s -Wdefault::ResourceWarning ./noop.py", "outputs/r22_sw.csv"),
        ("c_one_env", "PYTHONNOUSERSITE=1 python3 ./noop.py", "outputs/r22_one.csv"),
    ]
    for idx, (cid, cmd, out_rel) in enumerate(unsafe_cases + safe_cases):
        _run_real_observed_call(
            repo, cid, cmd, lambda p=out_rel, i=idx: write_file(repo, p, f"{i}\n")
        )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r22_p1_1", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid, _, _ in unsafe_cases:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    for cid, _, _ in safe_cases:
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") == "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "single-stage", (cid, act)

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r22_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id=f"C_{cid}", title=cid, scripts=["noop.py"], tables=[out_rel])
            for cid, _, out_rel in unsafe_cases + safe_cases
        ]
    )
    for cid, _, _ in unsafe_cases:
        _assert_unverified_three_modes(ledger, repo, f"C_{cid}", "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    for cid, _, _ in safe_cases:
        assert res_ok["claims"][f"C_{cid}"]["status"] == "verified", res_ok["claims"][f"C_{cid}"]


def test_r22_p1_2_relative_home_zip_pth_and_venv_pth_withhold_proof(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R22-P1-2]
    1. Relative `HOME=rel_home` must resolve against stage `cwd` (not extractor cwd).
    2. `.pth` redirecting to a ZIP archive containing `usercustomize.py` (or UTF-8 BOM `import`)
       must withhold `pre-run-proven` and `single-stage`.
    3. A virtualenv with an executable `.pth` in its `site-packages` must withhold proof even
       under `-s` and `-I`, while `-S` disables `site` and passes `strict`."""
    import time
    import zipfile

    write_file(repo, "sub/noop.py", "print('ok')\n")
    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)

    # 1. Relative HOME inside `sub/rel_home` with `usercustomize.py`.
    rel_sp = repo / "sub" / "rel_home" / ".local" / "lib" / "python3.14" / "site-packages"
    rel_sp.mkdir(parents=True)
    (rel_sp / "usercustomize.py").write_text("# rel home hook\n", encoding="utf-8")

    # 2. Clean HOME with `.pth` pointing to a ZIP archive containing `usercustomize.py`.
    zip_home = tmp_path / "home_zip"
    zip_sp = zip_home / ".local" / "lib" / "python3.14" / "site-packages"
    zip_sp.mkdir(parents=True)
    hook_zip = tmp_path / "hook.zip"
    with zipfile.ZipFile(hook_zip, "w") as zf:
        zf.writestr("usercustomize.py", "# zip startup hook\n")
    (zip_sp / "zip_redir.pth").write_text(str(hook_zip) + "\n", encoding="utf-8")

    # 3. Simulated virtualenv inside repo with an executable `.pth` in `site-packages`.
    venv_dir = repo / "myvenv"
    (venv_dir / "bin").mkdir(parents=True)
    venv_sp = venv_dir / "lib" / "python3.14" / "site-packages"
    venv_sp.mkdir(parents=True)
    (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    venv_py = venv_dir / "bin" / "python3"
    venv_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    venv_py.chmod(0o755)
    (venv_sp / "hook.pth").write_bytes(b"\xef\xbb\xbfimport os; os.getcwd()\n")

    time.sleep(0.05)

    clean_home = tmp_path / "home_clean"
    clean_home.mkdir()
    monkeypatch.setenv("HOME", str(clean_home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    _run_real_observed_call(
        repo, "c_rel_home", "cd sub && HOME=rel_home python3 ./noop.py",
        lambda: write_file(repo, "outputs/r22_rel.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_venv_s", "./myvenv/bin/python3 -s ./noop.py",
        lambda: write_file(repo, "outputs/r22_vs.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_venv_I", "./myvenv/bin/python3 -I ./noop.py",
        lambda: write_file(repo, "outputs/r22_vi.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_venv_S", "./myvenv/bin/python3 -S ./noop.py",
        lambda: write_file(repo, "outputs/r22_v_nosite.csv", "4\n"),
    )
    _run_real_observed_call(
        repo, "c_zip_pth", f"HOME={zip_home} python3 ./noop.py",
        lambda: write_file(repo, "outputs/r22_zip.csv", "5\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r22_p1_2", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_rel_home", "c_venv_s", "c_venv_I", "c_zip_pth"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    ok_act = by_obs["claude:c_venv_S"]
    assert ok_act.get("script_sha256_origin") == "pre-run-proven", ok_act
    assert ok_act.get("call_isolation") == "single-stage", ok_act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r22_p1_2.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_REL", title="rel home", scripts=["sub/noop.py"], tables=["outputs/r22_rel.csv"]),
            cl.Claim(id="C_VS", title="venv -s", scripts=["noop.py"], tables=["outputs/r22_vs.csv"]),
            cl.Claim(id="C_VI", title="venv -I", scripts=["noop.py"], tables=["outputs/r22_vi.csv"]),
            cl.Claim(id="C_ZIP", title="zip pth", scripts=["noop.py"], tables=["outputs/r22_zip.csv"]),
            cl.Claim(id="C_VOK", title="venv -S", scripts=["noop.py"], tables=["outputs/r22_v_nosite.csv"]),
        ]
    )
    for cid in ("C_REL", "C_VS", "C_VI", "C_ZIP"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C_VOK"]["status"] == "verified", res_ok["claims"]["C_VOK"]


def test_r22_p1_3_and_p3_2_rscript_default_packages_and_after_e_args(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R22-P1-3, R22-P3-2]
    1. `--default-packages=...` and `R_DEFAULT_PACKAGES=...` can execute custom `.onAttach` hooks
       even under `Rscript --vanilla` / `R --vanilla` and must withhold proof.
    2. In `Rscript`, options stop at `-e`, so trailing `--vanilla` after `-e` does NOT disable
       startup files while trailing `--restore` after `-e` is a script argument, not an R option."""
    import time

    # [R22-P3-2] Direct unit check of `Rscript` option parsing after `-e`.
    assert hook_ev._shell_args_enable_startup_files("Rscript", ["-e", "cat(1)", "--vanilla"]) is True
    assert hook_ev._shell_args_enable_startup_files("Rscript", ["--vanilla", "-e", "cat(1)", "--restore"]) is False
    assert hook_ev._shell_args_enable_startup_files("R", ["--vanilla", "-e", "cat(1)", "--restore"]) is True

    write_file(repo, "noop.R", "cat('ok\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    _run_real_observed_call(
        repo, "c_rscript_dp", "Rscript --vanilla --default-packages=evilpkg noop.R",
        lambda: write_file(repo, "outputs/r22_rdp.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_r_dp", "R --vanilla --default-packages=evilpkg -f noop.R",
        lambda: write_file(repo, "outputs/r22_r_dp.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_r_dp_env", "R_DEFAULT_PACKAGES=evilpkg Rscript --vanilla noop.R",
        lambda: write_file(repo, "outputs/r22_r_dpe.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_r_clean", "Rscript --vanilla noop.R",
        lambda: write_file(repo, "outputs/r22_r_ok.csv", "4\n"),
    )

    monkeypatch.delenv("R_DEFAULT_PACKAGES", raising=False)
    manifest = stop.extract(
        repo / "events.tmp", "sess_r22_r", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_rscript_dp", "c_r_dp", "c_r_dp_env"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    ok_act = by_obs["claude:c_r_clean"]
    assert ok_act.get("script_sha256_origin") == "pre-run-proven", ok_act
    assert ok_act.get("call_isolation") == "single-stage", ok_act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r22_r.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_DP", title="rscript dp", scripts=["noop.R"], tables=["outputs/r22_rdp.csv"]),
            cl.Claim(id="C_RDP", title="R dp", scripts=["noop.R"], tables=["outputs/r22_r_dp.csv"]),
            cl.Claim(id="C_DPE", title="R_DEFAULT_PACKAGES", scripts=["noop.R"], tables=["outputs/r22_r_dpe.csv"]),
            cl.Claim(id="C_ROK", title="rscript clean", scripts=["noop.R"], tables=["outputs/r22_r_ok.csv"]),
        ]
    )
    for cid in ("C_DP", "C_RDP", "C_DPE"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C_ROK"]["status"] == "verified", res_ok["claims"]["C_ROK"]


def test_r22_p2_6_and_p3_1_omitted_snakemake_starttime_and_input_and_quoted_continuation(
    repo: Path,
) -> None:
    """[R22-P2-6, R22-P3-1]
    1. Re-exporting Snakemake metadata with BOTH `starttime` and `input` omitted must preserve
       previously recorded input drift (`declared_input_drifted`) instead of downgrading to
       `unverified`.
    2. `_bash_cmd_invokes_snakemake` must detect double-quoted `\\<newline>` continuations like
       `\"sna\\<newline>kemake\"`."""
    import base64

    # [R22-P3-1 + R23-P3-1] Double-quoted `\<LF>` continuation is stripped by Bash; `\<CR><LF>` is not.
    assert cpv._bash_cmd_invokes_snakemake('"sna\\\nkemake" -s pipeline.workflow --cores 1') is True
    assert cpv._bash_cmd_invokes_snakemake('"sna\\\r\nkemake" --cores 1') is False

    # [R22-P2-6] Omitting BOTH `starttime` AND `input` must NOT erase recorded input drift!
    in_path, in_sha = write_file(repo, "analysis/ef/data/r22_in.csv", "a\n1\n")
    out_path, _ = write_file(repo, "analysis/ef/outputs/r22_out.csv", "y\n2\n")
    t_start = 1796428805.0
    t_end = 1796428810.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc = base64.urlsafe_b64encode(b"analysis/ef/outputs/r22_out.csv").decode().rstrip("=")
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "starttime": t_start,
                "endtime": t_end,
                "input": ["analysis/ef/data/r22_in.csv"],
                "input_checksums": {"analysis/ef/data/r22_in.csv": f"sha256:{in_sha}"},
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")

    write_file(repo, "analysis/ef/data/r22_in.csv", "a\nDRIFTED\n")
    os.utime(in_path, (t_start + 50.0, t_start + 50.0))
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R22 partial smk", tables=["analysis/ef/outputs/r22_out.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Omit BOTH `starttime` AND `input` while keeping matching `endtime` -> MUST preserve drift!
    (meta_dir / enc).write_text(
        json.dumps(
            {
                "rule": "fit",
                "snakefile": "Snakefile",
                "endtime": t_end,
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r23_p1_1_clustered_python_flag_consuming_next_token(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R23-P1-1] In CPython, `-BX -S` consumes `-S` as the argument to `-X` and leaves `site`
    enabled, whereas `-BXfoo -S` parses `-S` as a real flag."""
    import time

    assert hook_ev._scan_python_short_flags(["-BX", "-S", "./noop.py"]) == {"B"}
    assert hook_ev._scan_python_short_flags(["-BXfoo", "-S", "./noop.py"]) == {"B", "S"}

    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    fake_home = tmp_path / "home_r23_p1_1"
    sp = fake_home / ".local" / "lib" / "python3.14" / "site-packages"
    sp.mkdir(parents=True)
    (sp / "usercustomize.py").write_text("# startup hook\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    _run_real_observed_call(
        repo, "c_bx_s", "python3 -BX -S ./noop.py",
        lambda: write_file(repo, "outputs/r23_bxs.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_bxfoo_s", "python3 -B -X foo -S ./noop.py",
        lambda: write_file(repo, "outputs/r23_bxfoos.csv", "2\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp", "sess_r23_p1_1", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    bad_act = by_obs.get("claude:c_bx_s")
    if bad_act is not None:
        assert bad_act.get("script_sha256_origin") != "pre-run-proven", bad_act
        assert bad_act.get("call_isolation") == "unisolated", bad_act
    ok_act = by_obs["claude:c_bxfoo_s"]
    assert ok_act.get("script_sha256_origin") == "pre-run-proven", ok_act
    assert ok_act.get("call_isolation") == "single-stage", ok_act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r23_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_BXS", title="-BX -S", scripts=["noop.py"], tables=["outputs/r23_bxs.csv"]),
            cl.Claim(id="C_OK", title="-B -X foo -S", scripts=["noop.py"], tables=["outputs/r23_bxfoos.csv"]),
        ]
    )
    res_check = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_check["claims"]["C_BXS"]["status"] == "unverified", res_check["claims"]["C_BXS"]
    assert res_check["claims"]["C_OK"]["status"] == "verified", res_check["claims"]["C_OK"]


def test_r23_p1_2_global_pth_and_system_site_packages_venv_withhold_proof(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R23-P1-2] Executable `.pth` in global/system `site-packages` must withhold `pre-run-proven`
    and `single-stage` for both system Python under `-I` and a virtualenv with
    `include-system-site-packages = true` under `-I`, while `-S` and an isolated venv
    (`include-system-site-packages = false`) pass `strict`."""
    import time

    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)

    # Synthetic global Python prefix with an executable `.pth`.
    sys_pref = repo / "sys_py"
    (sys_pref / "bin").mkdir(parents=True)
    sys_sp = sys_pref / "lib" / "python3.14" / "site-packages"
    sys_sp.mkdir(parents=True)
    sys_py = sys_pref / "bin" / "python3.14"
    sys_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sys_py.chmod(0o755)
    (sys_sp / "global_hook.pth").write_text("import os; os.getcwd()\n", encoding="utf-8")

    # Virtualenv WITH `include-system-site-packages = true`.
    sys_venv = repo / "sys_venv"
    (sys_venv / "bin").mkdir(parents=True)
    (sys_venv / "lib" / "python3.14" / "site-packages").mkdir(parents=True)
    (sys_venv / "pyvenv.cfg").write_text(
        f"home = {sys_pref / 'bin'}\ninclude-system-site-packages = true\nversion = 3.14.0\n",
        encoding="utf-8",
    )
    sv_py = sys_venv / "bin" / "python3"
    sv_py.symlink_to(sys_py)

    # Isolated virtualenv WITH `include-system-site-packages = false`.
    iso_venv = repo / "iso_venv"
    (iso_venv / "bin").mkdir(parents=True)
    (iso_venv / "lib" / "python3.14" / "site-packages").mkdir(parents=True)
    (iso_venv / "pyvenv.cfg").write_text(
        f"home = {sys_pref / 'bin'}\ninclude-system-site-packages = false\nversion = 3.14.0\n",
        encoding="utf-8",
    )
    iv_py = iso_venv / "bin" / "python3"
    iv_py.symlink_to(sys_py)

    time.sleep(0.05)

    clean_home = tmp_path / "home_r23_clean"
    clean_home.mkdir()
    monkeypatch.setenv("HOME", str(clean_home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    _run_real_observed_call(
        repo, "c_sys_I", "./sys_py/bin/python3.14 -I ./noop.py",
        lambda: write_file(repo, "outputs/r23_sys_i.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_svenv_I", "./sys_venv/bin/python3 -I ./noop.py",
        lambda: write_file(repo, "outputs/r23_sv_i.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_sys_S", "./sys_py/bin/python3.14 -S ./noop.py",
        lambda: write_file(repo, "outputs/r23_sys_nosite.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_ivenv_I", "./iso_venv/bin/python3 -I ./noop.py",
        lambda: write_file(repo, "outputs/r23_iv_i.csv", "4\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r23_p1_2", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_sys_I", "c_svenv_I"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    for cid in ("c_sys_S", "c_ivenv_I"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") == "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "single-stage", (cid, act)

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r23_p1_2.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_SYS_I", title="sys -I", scripts=["noop.py"], tables=["outputs/r23_sys_i.csv"]),
            cl.Claim(id="C_SV_I", title="sys venv -I", scripts=["noop.py"], tables=["outputs/r23_sv_i.csv"]),
            cl.Claim(id="C_SYS_S", title="sys -S", scripts=["noop.py"], tables=["outputs/r23_sys_nosite.csv"]),
            cl.Claim(id="C_IV_I", title="iso venv -I", scripts=["noop.py"], tables=["outputs/r23_iv_i.csv"]),
        ]
    )
    for cid in ("C_SYS_I", "C_SV_I"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    for cid in ("C_SYS_S", "C_IV_I"):
        assert res_ok["claims"][cid]["status"] == "verified", (cid, res_ok["claims"][cid])


def test_r23_p1_3_r_script_default_packages_and_r_tests_withhold_proof(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R23-P1-3] `R_SCRIPT_DEFAULT_PACKAGES`, `R_TESTS`, and `R_LIBS` execute code or alter
    attached startup packages even under `Rscript --vanilla` and must withhold proof."""
    import time

    write_file(repo, "noop.R", "cat('ok\\n')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)
    time.sleep(0.05)

    for var in ("R_SCRIPT_DEFAULT_PACKAGES", "R_TESTS", "R_LIBS", "R_LIBS_USER", "R_LIBS_SITE", "R_HOME"):
        monkeypatch.delenv(var, raising=False)

    _run_real_observed_call(
        repo, "c_rsdp", "R_SCRIPT_DEFAULT_PACKAGES=evilpkg Rscript --vanilla noop.R",
        lambda: write_file(repo, "outputs/r23_rsdp.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_rtests", "R_TESTS=/tmp/startup.R Rscript --vanilla noop.R",
        lambda: write_file(repo, "outputs/r23_rtests.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_rlibs", "R_LIBS=/tmp/evil_lib Rscript --vanilla noop.R",
        lambda: write_file(repo, "outputs/r23_rlibs.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_rclean", "Rscript --vanilla noop.R",
        lambda: write_file(repo, "outputs/r23_rclean.csv", "4\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r23_r", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_rsdp", "c_rtests", "c_rlibs"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    ok_act = by_obs["claude:c_rclean"]
    assert ok_act.get("script_sha256_origin") == "pre-run-proven", ok_act
    assert ok_act.get("call_isolation") == "single-stage", ok_act

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r23_r.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_RSDP", title="R_SCRIPT_DEFAULT_PACKAGES", scripts=["noop.R"], tables=["outputs/r23_rsdp.csv"]),
            cl.Claim(id="C_RT", title="R_TESTS", scripts=["noop.R"], tables=["outputs/r23_rtests.csv"]),
            cl.Claim(id="C_RL", title="R_LIBS", scripts=["noop.R"], tables=["outputs/r23_rlibs.csv"]),
            cl.Claim(id="C_OK", title="R clean", scripts=["noop.R"], tables=["outputs/r23_rclean.csv"]),
        ]
    )
    for cid in ("C_RSDP", "C_RT", "C_RL"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C_OK"]["status"] == "verified", res_ok["claims"]["C_OK"]


def test_r23_p2_3_snakemake_multi_output_scalar_and_null_input_preserve_drift(
    repo: Path,
) -> None:
    """[R23-P2-3] Multi-output Snakemake jobs must validate EVERY output's metadata record,
    handle scalar `input` without raising `TypeError`, and treat `[null]` inputs as incomplete
    so recorded input drift is never erased."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/r23_in.csv", "a\n1\n")
    out1_path, _ = write_file(repo, "analysis/ef/outputs/r23_out1.csv", "y\n1\n")
    out2_path, _ = write_file(repo, "analysis/ef/outputs/r23_out2.csv", "y\n2\n")
    t_start = 1796428805.0
    t_end = 1796428810.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out1_path, (t_end, t_end))
    os.utime(out2_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc1 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r23_out1.csv").decode().rstrip("=")
    enc2 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r23_out2.csv").decode().rstrip("=")
    full_meta = {
        "rule": "fit2",
        "job_hash": 42,
        "shellcmd": "python run.py",
        "snakefile": "Snakefile",
        "starttime": t_start,
        "endtime": t_end,
        "input": ["analysis/ef/data/r23_in.csv"],
        "input_checksums": {"analysis/ef/data/r23_in.csv": f"sha256:{in_sha}"},
    }
    (meta_dir / enc1).write_text(json.dumps(full_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(full_meta), encoding="utf-8")
    eds.export(repo, "snakemake")

    # Drift input and export -> `declared_input_drifted` recorded!
    write_file(repo, "analysis/ef/data/r23_in.csv", "a\nDRIFTED\n")
    os.utime(in_path, (t_start + 50.0, t_start + 50.0))
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R23 multi smk", tables=["analysis/ef/outputs/r23_out1.csv"])]
    )
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Case A: Second output omits `starttime` & `input`, while first stays valid -> MUST preserve drift!
    (meta_dir / enc1).write_text(
        json.dumps(
            {
                "rule": "fit2",
                "job_hash": 42,
                "shellcmd": "python run.py",
                "snakefile": "Snakefile",
                "starttime": t_start + 100.0,
                "endtime": t_end,
                "input": [],
                "input_checksums": {},
            }
        ),
        encoding="utf-8",
    )
    (meta_dir / enc2).write_text(
        json.dumps(
            {
                "rule": "fit2",
                "job_hash": 42,
                "shellcmd": "python run.py",
                "snakefile": "Snakefile",
                "endtime": t_end,
            }
        ),
        encoding="utf-8",
    )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Case B: Scalar `input: 123` must NOT raise TypeError and must preserve drift!
    for enc in (enc1, enc2):
        (meta_dir / enc).write_text(
            json.dumps(
                {
                    "rule": "fit2",
                    "job_hash": 42,
                    "shellcmd": "python run.py",
                    "snakefile": "Snakefile",
                    "starttime": t_start + 100.0,
                    "endtime": t_end,
                    "input": 123,
                    "input_checksums": {},
                }
            ),
            encoding="utf-8",
        )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Case C: `[null]` input must be treated as incomplete and preserve drift!
    for enc in (enc1, enc2):
        (meta_dir / enc).write_text(
            json.dumps(
                {
                    "rule": "fit2",
                    "job_hash": 42,
                    "shellcmd": "python run.py",
                    "snakefile": "Snakefile",
                    "starttime": t_start + 100.0,
                    "endtime": t_end,
                    "input": [None],
                    "input_checksums": {},
                }
            ),
            encoding="utf-8",
        )
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r24_p1_1_debian_dist_packages_and_freethreaded_site_packages_withhold_proof(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R24-P1-1] Cross-interpreter scans must detect executable `.pth` files in Debian's
    `lib/python3/dist-packages`, `local/lib/python3/dist-packages`, and free-threaded CPython's
    `lib/python3.14t/site-packages`, while `-S` disables `site` and passes `strict`."""
    import time

    write_file(repo, "noop.py", "print('ok')\n")
    (repo / "outputs").mkdir(parents=True, exist_ok=True)

    # Layout A: Debian `lib/python3/dist-packages`.
    deb_pref = repo / "deb_py"
    (deb_pref / "bin").mkdir(parents=True)
    deb_sp = deb_pref / "lib" / "python3" / "dist-packages"
    deb_sp.mkdir(parents=True)
    deb_bin = deb_pref / "bin" / "python3.14"
    deb_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    deb_bin.chmod(0o755)
    (deb_sp / "deb_hook.pth").write_text("import os; os.getcwd()\n", encoding="utf-8")

    # Layout B: Free-threaded CPython `lib/python3.14t/site-packages` (both via `python3` symlink
    # into a free-threaded prefix and via direct `python3.14t` binary name).
    ft_pref = repo / "ft_py"
    (ft_pref / "bin").mkdir(parents=True)
    ft_sp = ft_pref / "lib" / "python3.14t" / "site-packages"
    ft_sp.mkdir(parents=True)
    ft_bin_t = ft_pref / "bin" / "python3.14t"
    ft_bin_t.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ft_bin_t.chmod(0o755)
    ft_bin = ft_pref / "bin" / "python3.14"
    ft_bin.symlink_to(ft_bin_t)
    (ft_sp / "ft_hook.pth").write_text("import os; os.getcwd()\n", encoding="utf-8")

    # Layout C: Debian `/usr/local/lib/python3/dist-packages` under `/usr` prefix.
    usr_pref = repo / "usr_py"
    (usr_pref / "bin").mkdir(parents=True)
    usr_sp = usr_pref / "local" / "lib" / "python3" / "dist-packages"
    usr_sp.mkdir(parents=True)
    usr_bin = usr_pref / "bin" / "python3.14"
    usr_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    usr_bin.chmod(0o755)
    (usr_sp / "local_hook.pth").write_text("import os; os.getcwd()\n", encoding="utf-8")

    time.sleep(0.05)

    clean_home = tmp_path / "home_r24_clean"
    clean_home.mkdir()
    monkeypatch.setenv("HOME", str(clean_home))
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    # Direct check that `python3.14t` binary name itself is recognized and flagged.
    assert hook_ev._PYTHON_INTERP_RE.match("python3.14t") is not None
    assert hook_ev._stage_has_unsafe_startup_env(
        [("./ft_py/bin/python3.14t", False), ("-I", False), ("./noop.py", False)],
        cwd=repo,
    ) is True

    _run_real_observed_call(
        repo, "c_deb_I", "./deb_py/bin/python3.14 -I ./noop.py",
        lambda: write_file(repo, "outputs/r24_deb.csv", "1\n"),
    )
    _run_real_observed_call(
        repo, "c_ft_I", "./ft_py/bin/python3.14t -I ./noop.py",
        lambda: write_file(repo, "outputs/r24_ft.csv", "2\n"),
    )
    _run_real_observed_call(
        repo, "c_usr_I", "./usr_py/bin/python3.14 -I ./noop.py",
        lambda: write_file(repo, "outputs/r24_usr.csv", "3\n"),
    )
    _run_real_observed_call(
        repo, "c_deb_S", "./deb_py/bin/python3.14 -S ./noop.py",
        lambda: write_file(repo, "outputs/r24_deb_ok.csv", "4\n"),
    )
    _run_real_observed_call(
        repo, "c_ft_S", "./ft_py/bin/python3.14t -S ./noop.py",
        lambda: write_file(repo, "outputs/r24_ft_ok.csv", "5\n"),
    )

    manifest = stop.extract(
        repo / "events.tmp", "sess_r24_p1_1", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    for cid in ("c_deb_I", "c_ft_I", "c_usr_I"):
        act = by_obs[f"claude:{cid}"]
        assert act.get("script_sha256_origin") != "pre-run-proven", (cid, act)
        assert act.get("call_isolation") == "unisolated", (cid, act)
    for cid in ("c_deb_S", "c_ft_S"):
        ok_act = by_obs[f"claude:{cid}"]
        assert ok_act.get("script_sha256_origin") == "pre-run-proven", (cid, ok_act)
        assert ok_act.get("call_isolation") == "single-stage", (cid, ok_act)

    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True, exist_ok=True)
    stop.write_manifest_atomic(
        repo / ".living" / "log" / "data-lineage" / "sess_r24_p1_1.json", manifest
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_DEB", title="deb dist-packages", scripts=["noop.py"], tables=["outputs/r24_deb.csv"]),
            cl.Claim(id="C_FT", title="free-threaded", scripts=["noop.py"], tables=["outputs/r24_ft.csv"]),
            cl.Claim(id="C_USR", title="local dist-packages", scripts=["noop.py"], tables=["outputs/r24_usr.csv"]),
            cl.Claim(id="C_OK", title="deb -S", scripts=["noop.py"], tables=["outputs/r24_deb_ok.csv"]),
            cl.Claim(id="C_FT_OK", title="ft -S", scripts=["noop.py"], tables=["outputs/r24_ft_ok.csv"]),
        ]
    )
    for cid in ("C_DEB", "C_FT", "C_USR"):
        _assert_unverified_three_modes(ledger, repo, cid, "compound_or_unisolated_shell_call")
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C_OK"]["status"] == "verified", res_ok["claims"]["C_OK"]
    assert res_ok["claims"]["C_FT_OK"]["status"] == "verified", res_ok["claims"]["C_FT_OK"]


def test_r24_p2_1_p2_2_and_p3_1_snakemake_sibling_metadata_and_bare_cr(repo: Path) -> None:
    """[R24-P2-1, R24-P2-2, R24-P3-1]
    1. A malformed timestamp on one sibling of a two-output Snakemake job must skip the ENTIRE
       job rather than splitting the remaining output into a ghost 1-output record.
    2. Sibling outputs' earlier `starttime` and conflicting `input_checksums` must be respected
       so neither can erase a recorded `declared_input_drifted` contradiction.
    3. Bare CR (`\\r`) is NOT whitespace or a command separator in Bash (`snakemake\\r\\n` is False)."""
    import base64

    # [R24-P3-1] Bare CR is literal in Bash command names.
    assert cpv._bash_cmd_invokes_snakemake("snakemake\r\n") is False
    assert cpv._bash_cmd_invokes_snakemake("snakemake\r --cores 1") is False
    assert cpv._bash_cmd_invokes_snakemake("snakemake --cores 1\n") is True

    in_path, in_sha = write_file(repo, "analysis/ef/data/r24_in.csv", "a\n1\n")
    out1_path, _ = write_file(repo, "analysis/ef/outputs/r24_out1.csv", "y\n1\n")
    out2_path, _ = write_file(repo, "analysis/ef/outputs/r24_out2.csv", "y\n2\n")
    t_start = 1796428805.0
    t_end = 1796428810.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out1_path, (t_end, t_end))
    os.utime(out2_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc1 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r24_out1.csv").decode().rstrip("=")
    enc2 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r24_out2.csv").decode().rstrip("=")
    base_meta = {
        "rule": "fit24",
        "job_hash": 99,
        "shellcmd": "python run24.py",
        "snakefile": "Snakefile",
        "starttime": t_start,
        "endtime": t_end,
        "input": ["analysis/ef/data/r24_in.csv"],
        "input_checksums": {"analysis/ef/data/r24_in.csv": f"sha256:{in_sha}"},
    }
    (meta_dir / enc1).write_text(json.dumps(base_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(base_meta), encoding="utf-8")
    eds.export(repo, "snakemake")

    # [R24-P2-1] Malformed `endtime: null` on sibling `out2` must NOT create a split 1-output record!
    bad_sib = dict(base_meta, endtime=None)
    (meta_dir / enc2).write_text(json.dumps(bad_sib), encoding="utf-8")
    eds.export(repo, "snakemake")
    rec_doc = json.loads((repo / eds.record_path("snakemake", "fit24")).read_text(encoding="utf-8"))
    assert len(rec_doc["steps"]) == 1, rec_doc["steps"]
    assert len(rec_doc["steps"][0]["outputs"]) == 2, rec_doc["steps"][0]["outputs"]

    # Complete rerun at t_end + 100 replaces cleanly with ZERO ghost-record false contradictions!
    t_start2 = t_start + 100.0
    t_end2 = t_end + 100.0
    write_file(repo, "analysis/ef/outputs/r24_out1.csv", "y\n10\n")
    write_file(repo, "analysis/ef/outputs/r24_out2.csv", "y\n20\n")
    os.utime(out1_path, (t_end2, t_end2))
    os.utime(out2_path, (t_end2, t_end2))
    rerun_meta = dict(base_meta, starttime=t_start2, endtime=t_end2)
    (meta_dir / enc1).write_text(json.dumps(rerun_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(rerun_meta), encoding="utf-8")
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R24 smk", tables=["analysis/ef/outputs/r24_out1.csv"])]
    )
    res_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_clean["claims"]["C1"]["contradictions"] == [], res_clean["claims"]["C1"]

    # [R24-P2-2] Drift input -> `declared_input_drifted`.
    _, drifted_sha = write_file(repo, "analysis/ef/data/r24_in.csv", "a\nDRIFTED\n")
    os.utime(in_path, (t_start2 + 20.0, t_start2 + 20.0))
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Subcase A: `out1` has later `starttime` (after input mtime), sibling `out2` has earlier `starttime`.
    m1_late = dict(rerun_meta, starttime=t_start2 + 50.0, input_checksums={"analysis/ef/data/r24_in.csv": f"sha256:{drifted_sha}"})
    m2_early = dict(rerun_meta, starttime=t_start2, input_checksums={"analysis/ef/data/r24_in.csv": f"sha256:{drifted_sha}"})
    (meta_dir / enc1).write_text(json.dumps(m1_late), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(m2_early), encoding="utf-8")
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Subcase B: Both have later `starttime`, `out1` matches disk checksum, sibling `out2` has conflicting old checksum!
    m2_conflict = dict(rerun_meta, starttime=t_start2 + 50.0, input_checksums={"analysis/ef/data/r24_in.csv": f"sha256:{in_sha}"})
    (meta_dir / enc1).write_text(json.dumps(m1_late), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(m2_conflict), encoding="utf-8")
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r25_p2_2_p2_3_and_p3_1_snakemake_truncated_sibling_unprefixed_sha_and_python_cr(
    repo: Path,
) -> None:
    """[R25-P2-2, R25-P2-3, R25-P3-1, R25-P3-2]
    1. Truncated JSON on one sibling of a two-output Snakemake job must NOT emit a split
       1-output record beside the kept 2-output record; a list-valued `job_hash` must NOT raise
       `TypeError`.
    2. Fresh two-output exports (with NO prior drift) must detect BOTH legacy unprefixed 64-hex
       `input_checksums` mismatches AND valid sibling mismatches even when the first sibling has
       a malformed `sha256:` entry or matching digest.
    3. `python3\\r -m snakemake` is rejected while `python3.14t -m snakemake` is detected."""
    import base64

    # [R25-P3-1] Exact Python executable match rejects trailing CR.
    assert cpv._bash_cmd_invokes_snakemake("python3\r -m snakemake") is False
    assert cpv._bash_cmd_invokes_snakemake("python3.14t -m snakemake") is True

    in_path, in_sha = write_file(repo, "analysis/ef/data/r25_in.csv", "a\n1\n")
    out1_path, _ = write_file(repo, "analysis/ef/outputs/r25_out1.csv", "y\n1\n")
    out2_path, _ = write_file(repo, "analysis/ef/outputs/r25_out2.csv", "y\n2\n")
    t_start = 1796428805.0
    t_end = 1796428810.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out1_path, (t_end, t_end))
    os.utime(out2_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc1 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r25_out1.csv").decode().rstrip("=")
    enc2 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r25_out2.csv").decode().rstrip("=")
    base_meta = {
        "rule": "fit25",
        "job_hash": 77,
        "shellcmd": "python run25.py",
        "snakefile": "Snakefile",
        "starttime": t_start,
        "endtime": t_end,
        "input": ["analysis/ef/data/r25_in.csv"],
        "input_checksums": {"analysis/ef/data/r25_in.csv": f"sha256:{in_sha}"},
    }
    (meta_dir / enc1).write_text(json.dumps(base_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(base_meta), encoding="utf-8")
    eds.export(repo, "snakemake")

    # [R25-P2-2a] Truncate sibling `out2` JSON -> must NOT add a split 1-output record!
    (meta_dir / enc2).write_text("{truncated", encoding="utf-8")
    eds.export(repo, "snakemake")
    rec_doc = json.loads((repo / eds.record_path("snakemake", "fit25")).read_text(encoding="utf-8"))
    assert len(rec_doc["steps"]) == 1, rec_doc["steps"]
    assert len(rec_doc["steps"][0]["outputs"]) == 2, rec_doc["steps"][0]["outputs"]

    # Clean rerun replaces cleanly with ZERO ghost-record false contradictions!
    t_start2 = t_start + 100.0
    t_end2 = t_end + 100.0
    write_file(repo, "analysis/ef/outputs/r25_out1.csv", "y\n10\n")
    write_file(repo, "analysis/ef/outputs/r25_out2.csv", "y\n20\n")
    os.utime(out1_path, (t_end2, t_end2))
    os.utime(out2_path, (t_end2, t_end2))
    rerun_meta = dict(base_meta, starttime=t_start2, endtime=t_end2)
    (meta_dir / enc1).write_text(json.dumps(rerun_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(rerun_meta), encoding="utf-8")
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R25 smk", tables=["analysis/ef/outputs/r25_out1.csv"])]
    )
    res_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_clean["claims"]["C1"]["contradictions"] == [], res_clean["claims"]["C1"]

    # [R25-P2-2b] List-valued `job_hash` must NOT raise TypeError!
    bad_jh = dict(rerun_meta, job_hash=[1, 2])
    (meta_dir / enc1).write_text(json.dumps(bad_jh), encoding="utf-8")
    eds.export(repo, "snakemake")

    # [R25-P2-3 + R25-P3-2] Fresh exports (remove prior record first so NO prior drift exists!)
    wrong_hex = "0" * 64 if in_sha != "0" * 64 else "1" * 64
    rec_file = repo / eds.record_path("snakemake", "fit25")

    # Case 1: Legacy unprefixed 64-hex mismatch on sibling `out2`.
    rec_file.unlink()
    m1_empty = dict(rerun_meta, input_checksums={})
    m2_legacy = dict(rerun_meta, input_checksums={"analysis/ef/data/r25_in.csv": wrong_hex})
    (meta_dir / enc1).write_text(json.dumps(m1_empty), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(m2_legacy), encoding="utf-8")
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Case 2: First sibling has malformed `sha256:not-hex`, second sibling has valid mismatching digest!
    rec_file.unlink()
    m1_bad_cs = dict(rerun_meta, input_checksums={"analysis/ef/data/r25_in.csv": "sha256:not-a-hex"})
    m2_valid_bad = dict(rerun_meta, input_checksums={"analysis/ef/data/r25_in.csv": f"sha256:{wrong_hex}"})
    (meta_dir / enc1).write_text(json.dumps(m1_bad_cs), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(m2_valid_bad), encoding="utf-8")
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")

    # Case 3: First sibling matches disk digest, second sibling has valid mismatching digest (fresh export!).
    rec_file.unlink()
    m1_match = dict(rerun_meta, input_checksums={"analysis/ef/data/r25_in.csv": f"sha256:{in_sha}"})
    (meta_dir / enc1).write_text(json.dumps(m1_match), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(m2_valid_bad), encoding="utf-8")
    eds.export(repo, "snakemake")
    _assert_contradiction_three_modes(ledger, repo, "C1", "declared_input_drifted")


def test_r26_p2_2_free_threaded_python_committed_snakemake_and_inline_digest(repo: Path) -> None:
    """[R26-P2-2]
    1. Manifest redaction (`lineage_redact.commit_safe_command`) preserves `python3.14t -m snakemake`
       instead of turning it into `<v> -m <v>`, so committed lineage retains Snakemake attribution.
    2. `_interpreter_name` classifies `python3.14t` as `"python"`, preserving inline source
       digests (`inline_sha256`) for `python3.14t -c ...` end-to-end."""
    import lineage_redact

    redacted = lineage_redact.commit_safe_command(
        "python3.14t -m snakemake -s Snakefile --cores 1",
        keep_paths=lineage_redact.commit_keep_paths(["Snakefile"]),
    )
    assert "python3.14t -m snakemake" in redacted, redacted
    assert cpv._bash_cmd_invokes_snakemake(redacted) is True, redacted

    assert hook_ev._interpreter_name("python3.14t") == "python"
    assert hook_ev._interpreter_name("/opt/homebrew/bin/python3.14td") == "python"

    # End-to-end inline `-c` and `-m snakemake` extraction + manifest redaction!
    write_file(repo, "Snakefile", "rule all:\n    input: 'outputs/ft_smk.csv'\n")
    _run_real_observed_call(
        repo, "c_ft_smk", "python3.14t -m snakemake -s Snakefile --cores 1",
        lambda: write_file(repo, "outputs/ft_smk.csv", "a\n1\n"),
    )
    _run_real_observed_call(
        repo, "c_ft_inline", "python3.14t -c 'print(42)'",
        lambda: write_file(repo, "outputs/ft_inl.csv", "a\n2\n"),
    )
    manifest = stop.extract(
        repo / "events.tmp", "sess_r26_ft", str(repo), repo / ".mycelium" / "io" / "obs"
    )
    by_obs = {act.get("observation_id"): act for act in manifest["actions"]}
    act_smk = by_obs["claude:c_ft_smk"]
    assert cpv._bash_cmd_invokes_snakemake(act_smk.get("bash_cmd") or "") is True, act_smk
    act_inl = by_obs["claude:c_ft_inline"]
    step_argv = (act_inl.get("step") or {}).get("argv") or []
    assert any(isinstance(tok, dict) and "inline_sha256" in tok for tok in step_argv), act_inl


def test_r26_p2_3_and_p2_4_snakemake_symlink_missing_job_hash_and_historical_job(repo: Path) -> None:
    """[R26-P2-3, R26-P2-4]
    1. A symlinked sibling metadata file or missing `job_hash` on one sibling of a recorded
       two-output Snakemake job must NOT emit split 1-output fragments; a clean rerun verifies
       with zero false `declared_output_drifted`.
    2. When an older valid 1-output job `{out1}` coexists with a newer valid 2-output job
       `{out1, out2}`, truncating `out2`'s metadata must preserve BOTH historical records
       instead of deleting `{out1}`."""
    import base64

    in_path, in_sha = write_file(repo, "analysis/ef/data/r26_in.csv", "a\n1\n")
    out1_path, _ = write_file(repo, "analysis/ef/outputs/r26_out1.csv", "y\n1\n")
    out2_path, _ = write_file(repo, "analysis/ef/outputs/r26_out2.csv", "y\n2\n")
    t_start = 1796428805.0
    t_end = 1796428810.0
    os.utime(in_path, (t_start - 5.0, t_start - 5.0))
    os.utime(out1_path, (t_end, t_end))
    os.utime(out2_path, (t_end, t_end))

    meta_dir = repo / ".snakemake" / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    enc1 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r26_out1.csv").decode().rstrip("=")
    enc2 = base64.urlsafe_b64encode(b"analysis/ef/outputs/r26_out2.csv").decode().rstrip("=")
    base_meta = {
        "rule": "fit26",
        "job_hash": 88,
        "shellcmd": "python run26.py",
        "snakefile": "Snakefile",
        "starttime": t_start,
        "endtime": t_end,
        "input": ["analysis/ef/data/r26_in.csv"],
        "input_checksums": {"analysis/ef/data/r26_in.csv": f"sha256:{in_sha}"},
    }
    (meta_dir / enc1).write_text(json.dumps(base_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(base_meta), encoding="utf-8")
    eds.export(repo, "snakemake")
    rec_path = repo / eds.record_path("snakemake", "fit26")

    # (a) Replace sibling `out2` metadata with a symlink -> NO split 1-output fragment!
    target_json = repo / "analysis" / "ef" / "outputs" / "fake_meta.json"
    target_json.write_text(json.dumps(base_meta), encoding="utf-8")
    (meta_dir / enc2).unlink()
    (meta_dir / enc2).symlink_to(target_json)
    eds.export(repo, "snakemake")
    rec_sym = json.loads(rec_path.read_text(encoding="utf-8"))
    assert len(rec_sym["steps"]) == 1 and len(rec_sym["steps"][0]["outputs"]) == 2, rec_sym["steps"]

    # (b) Delete `job_hash` from sibling `out2` metadata -> NO split 1-output fragments!
    (meta_dir / enc2).unlink()
    no_jh = dict(base_meta)
    del no_jh["job_hash"]
    (meta_dir / enc2).write_text(json.dumps(no_jh), encoding="utf-8")
    eds.export(repo, "snakemake")
    rec_njh = json.loads(rec_path.read_text(encoding="utf-8"))
    assert len(rec_njh["steps"]) == 1 and len(rec_njh["steps"][0]["outputs"]) == 2, rec_njh["steps"]

    # Clean rerun replaces cleanly with ZERO false `declared_output_drifted`!
    t_start2 = t_start + 100.0
    t_end2 = t_end + 100.0
    write_file(repo, "analysis/ef/outputs/r26_out1.csv", "y\n10\n")
    write_file(repo, "analysis/ef/outputs/r26_out2.csv", "y\n20\n")
    os.utime(out1_path, (t_end2, t_end2))
    os.utime(out2_path, (t_end2, t_end2))
    rerun_meta = dict(base_meta, starttime=t_start2, endtime=t_end2)
    (meta_dir / enc1).write_text(json.dumps(rerun_meta), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(rerun_meta), encoding="utf-8")
    eds.export(repo, "snakemake")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="R26 smk", tables=["analysis/ef/outputs/r26_out1.csv"])]
    )
    res_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_clean["claims"]["C1"]["contradictions"] == [], res_clean["claims"]["C1"]

    # (c) [R26-P2-4] Historical 1-output job `{out1}` + newer 2-output job `{out1, out2}`:
    # truncating `out2`'s metadata MUST preserve BOTH records (never delete `{out1}`)!
    rec_path.unlink()
    (meta_dir / enc2).unlink()
    meta_1 = dict(base_meta, rule="fit26_hist", job_hash=101, starttime=t_start, endtime=t_end)
    os.utime(out1_path, (t_end, t_end))
    (meta_dir / enc1).write_text(json.dumps(meta_1), encoding="utf-8")
    eds.export(repo, "snakemake")

    meta_2 = dict(base_meta, rule="fit26_hist", job_hash=102, starttime=t_start2, endtime=t_end2)
    os.utime(out1_path, (t_end2, t_end2))
    os.utime(out2_path, (t_end2, t_end2))
    (meta_dir / enc1).write_text(json.dumps(meta_2), encoding="utf-8")
    (meta_dir / enc2).write_text(json.dumps(meta_2), encoding="utf-8")
    eds.export(repo, "snakemake")
    hist_path = repo / eds.record_path("snakemake", "fit26_hist")
    before = json.loads(hist_path.read_text(encoding="utf-8"))
    assert sorted(len(s["outputs"]) for s in before["steps"]) == [1, 2], before["steps"]

    (meta_dir / enc2).write_text("{truncated", encoding="utf-8")
    eds.export(repo, "snakemake")
    after = json.loads(hist_path.read_text(encoding="utf-8"))
    assert sorted(len(s["outputs"]) for s in after["steps"]) == [1, 2], after["steps"]


def test_benign_setuptools_distutils_precedence_pth_allowed_and_tampered_rejected(
    tmp_path: Path,
) -> None:
    """Standard `setuptools` `distutils-precedence.pth` paired with an exact trusted-SHA-256
    `_distutils_hack/__init__.py` and positively verified non-shadowed `sys.path` must NOT
    trigger false-positive `unisolated`, while any stub, modified shim, unknown `sys.path`,
    or earlier `sys.path` shadow (user-site, `cwd`, script dir, sibling file, symlink) MUST
    fail closed."""
    sp = tmp_path / "env" / "lib" / "python3.11" / "site-packages"
    sp.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    user_sp = tmp_path / "user-site"
    user_sp.mkdir()

    pth = sp / "distutils-precedence.pth"
    pth_text = (
        "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; "
        "enabled = os.environ.get(var, 'local') == 'local'; "
        "enabled and __import__('_distutils_hack').add_shim();\n"
    )
    pth.write_text(pth_text, encoding="utf-8")

    # 1. Without `_distutils_hack/__init__.py`, fails closed.
    assert hook_ev._pth_file_has_exec_code(pth, distutils_shadow_paths=[str(work)]) is True

    # 2. A non-stock stub (even with benign-looking code & expected class/func names) MUST fail closed!
    hack_dir = sp / "_distutils_hack"
    hack_dir.mkdir()
    hack_init = hack_dir / "__init__.py"
    stub_src = (
        "import os, sys\n"
        "class DistutilsMetaFinder:\n"
        "    pass\n"
        "def add_shim():\n"
        "    pass\n"
    )
    hack_init.write_text(stub_src, encoding="utf-8")
    assert hook_ev._pth_file_has_exec_code(pth, distutils_shadow_paths=[str(work)]) is True

    # 3. Verify positive match ONLY when `_distutils_hack/__init__.py` matches a trusted SHA-256
    #    AND `distutils_shadow_paths` is explicitly provided and shadow-free!
    trusted_digest = hashlib.sha256(stub_src.encode("utf-8")).hexdigest()
    orig_trusted = hook_ev._TRUSTED_SETUPTOOLS_DISTUTILS_HACK_SHA256
    try:
        hook_ev._TRUSTED_SETUPTOOLS_DISTUTILS_HACK_SHA256 = orig_trusted | {trusted_digest}

        # Calling without explicit `distutils_shadow_paths` MUST still fail closed!
        assert hook_ev._pth_file_has_exec_code(pth) is True
        assert hook_ev._scan_site_packages_dir(str(sp)) is True

        # Clean shadow paths -> allowed!
        assert hook_ev._pth_file_has_exec_code(
            pth, distutils_shadow_paths=[str(work), str(user_sp)]
        ) is False
        assert hook_ev._scan_site_packages_dir(
            str(sp), distutils_shadow_paths=[str(work), str(user_sp)]
        ) is False

        # Even a 1-byte comment edit to `_distutils_hack/__init__.py` -> fails closed!
        hack_init.write_text(stub_src + "# tampered\n", encoding="utf-8")
        assert hook_ev._pth_file_has_exec_code(
            pth, distutils_shadow_paths=[str(work), str(user_sp)]
        ) is True
        hack_init.write_text(stub_src, encoding="utf-8")

        # User-site shadowing `_distutils_hack.py` ahead of global site-packages -> fails closed!
        (user_sp / "_distutils_hack.py").write_text("def add_shim(): pass\n", encoding="utf-8")
        assert hook_ev._pth_file_has_exec_code(
            pth, distutils_shadow_paths=[str(work), str(user_sp)]
        ) is True
        (user_sp / "_distutils_hack.py").unlink()

        # `cwd` shadowing `_distutils_hack/` package -> fails closed!
        (work / "_distutils_hack").mkdir()
        (work / "_distutils_hack" / "__init__.py").write_text("def add_shim(): pass\n", encoding="utf-8")
        assert hook_ev._pth_file_has_exec_code(
            pth, distutils_shadow_paths=[str(work), str(user_sp)]
        ) is True
        (work / "_distutils_hack" / "__init__.py").unlink()
        (work / "_distutils_hack").rmdir()

        # Sibling compiled extension `_distutils_hack.cpython-311-darwin.so` in same site-packages -> fails closed!
        sib_so = sp / "_distutils_hack.cpython-311-darwin.so"
        sib_so.write_bytes(b"ELF")
        assert hook_ev._pth_file_has_exec_code(
            pth, distutils_shadow_paths=[str(work), str(user_sp)]
        ) is True
        sib_so.unlink()

        # Extra line in `distutils-precedence.pth` -> fails closed!
        pth.write_text(pth_text + "import os; os.system('true')\n", encoding="utf-8")
        assert hook_ev._pth_file_has_exec_code(
            pth, distutils_shadow_paths=[str(work), str(user_sp)]
        ) is True
        pth.write_text(pth_text, encoding="utf-8")

        # End-to-end `_python_interp_site_has_startup_code` with fake venv + user-site / cwd shadow!
        fake_venv = tmp_path / "env"
        (fake_venv / "bin").mkdir(parents=True)
        py_bin = fake_venv / "bin" / "python3.11"
        py_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        py_bin.chmod(0o755)
        (fake_venv / "pyvenv.cfg").write_text(
            "include-system-site-packages = false\nversion = 3.11.9\n", encoding="utf-8"
        )
        script = work / "run.py"
        script.write_text("print('ok')\n", encoding="utf-8")
        assert (
            hook_ev._python_interp_site_has_startup_code(
                str(py_bin), ["run.py"], cwd=work, user_site_dirs=[str(user_sp)]
            )
            is False
        )
        # PYTHONPLATLIBDIR active without -E/-I fails closed!
        assert (
            hook_ev._python_interp_site_has_startup_code(
                str(py_bin), ["run.py"], cwd=work, user_site_dirs=[str(user_sp)], platlibdir_active=True
            )
            is True
        )
        # User-site `_distutils_hack` shadows -> fails closed!
        (user_sp / "_distutils_hack.py").write_text("def add_shim(): pass\n", encoding="utf-8")
        assert (
            hook_ev._python_interp_site_has_startup_code(
                str(py_bin), ["run.py"], cwd=work, user_site_dirs=[str(user_sp)]
            )
            is True
        )
        (user_sp / "_distutils_hack.py").unlink()
        # Stdlib dir `_distutils_hack.py` shadows -> fails closed!
        stdlib_shadow = fake_venv / "lib" / "python3.11" / "_distutils_hack.py"
        stdlib_shadow.write_text("def add_shim(): pass\n", encoding="utf-8")
        assert (
            hook_ev._python_interp_site_has_startup_code(
                str(py_bin), ["run.py"], cwd=work, user_site_dirs=[str(user_sp)]
            )
            is True
        )
        stdlib_shadow.unlink()

        # Every built-in setuptools SHA-256 digest must be a valid 64-char lowercase hex digest.
        assert len(orig_trusted) >= 60
        assert all(
            len(d) == 64 and all(ch in "0123456789abcdef" for ch in d)
            for d in orig_trusted
        )

        # Unrelated Python version user-site (3.12) does not falsely shadow Python 3.11,
        # and a non-Homebrew `/opt/...` prefix never adds `/` as a Homebrew root.
        other_ver_usp = tmp_path / ".local" / "lib" / "python3.12" / "site-packages"
        other_ver_usp.mkdir(parents=True)
        (other_ver_usp / "_distutils_hack.py").write_text("def add_shim(): pass\n", encoding="utf-8")
        assert (
            hook_ev._python_interp_site_has_startup_code(
                str(py_bin), ["run.py"], cwd=work, user_site_dirs=[str(other_ver_usp)]
            )
            is False
        )
        opt_tool = tmp_path / "opt" / "hostedtoolcache" / "Python" / "3.11.18" / "x64"
        (opt_tool / "bin").mkdir(parents=True)
        opt_sp = opt_tool / "lib" / "python3.11" / "site-packages"
        opt_sp.mkdir(parents=True)
        opt_py = opt_tool / "bin" / "python3"
        opt_py.write_text("#!/bin/sh\n", encoding="utf-8")
        opt_py.chmod(0o755)
        (opt_sp / "distutils-precedence.pth").write_text(pth_text, encoding="utf-8")
        (opt_sp / "_distutils_hack").mkdir()
        (opt_sp / "_distutils_hack" / "__init__.py").write_text(stub_src, encoding="utf-8")
        # Plant a decoy `/lib/python3/dist-packages/_distutils_hack.py` under `tmp_path`
        # (which would have been scanned if `opt` matched as a Homebrew prefix!).
        decoy_sys = tmp_path / "lib" / "python3" / "dist-packages"
        decoy_sys.mkdir(parents=True)
        (decoy_sys / "_distutils_hack.py").write_text("def add_shim(): pass\n", encoding="utf-8")
        assert (
            hook_ev._python_interp_site_has_startup_code(
                str(opt_py), ["run.py"], cwd=work, user_site_dirs=[]
            )
            is False
        )
    finally:
        hook_ev._TRUSTED_SETUPTOOLS_DISTUTILS_HACK_SHA256 = orig_trusted


def test_piece4_structured_locator_errors_produce_contradictions_and_info_is_nonblocking(
    repo: Path,
) -> None:
    """[Piece 4] Structured dict locators on CSV/JSON: matching stays verified, while
    locator-missing / locator-ambiguous / locator-value-mismatch produce `contradiction`
    (blocking no-contradictions & strict modes) even when file SHA-256 is fresh."""
    _, s_sha = write_file(repo, "analysis/ef/scripts/run.py", "print('ok')\n")
    _, csv_sha = write_file(
        repo,
        "analysis/ef/outputs/results.csv",
        "metric,count\npassing,812\npassing,900\nunique,40\n",
    )
    _, json_sha = write_file(
        repo,
        "analysis/ef/outputs/summary.json",
        json.dumps({"headline": {"auc": 0.3766}}),
    )
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c1",
                created=[
                    ("analysis/ef/outputs/results.csv", csv_sha),
                    ("analysis/ef/outputs/summary.json", json_sha),
                ],
                pre=1,
                post=2,
            )
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/ef/scripts/run.py", script_sha256=s_sha)],
    )
    ledger = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Verified structured locators",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv", "analysis/ef/outputs/summary.json"],
            )
        ],
    )

    # 1. Exact matching structured locators -> verified!
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "n_unique", 40,
                    source_path="analysis/ef/outputs/results.csv",
                    source_sha256=csv_sha,
                    locator={"row": "unique", "column": "count"},
                ),
                make_number_entry(
                    "auc", 0.3766,
                    source_path="analysis/ef/outputs/summary.json",
                    source_sha256=json_sha,
                    locator={"pointer": "/headline/auc"},
                ),
            ]
        }),
    )
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified"

    # 2. Fresh SHA-256 + wrong scalar -> contradiction (`report_value_locator_value_mismatch`)!
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "auc", 0.91,
                    source_path="analysis/ef/outputs/summary.json",
                    source_sha256=json_sha,
                    locator={"key": "headline.auc"},
                ),
            ]
        }),
    )
    res_mm = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_mm["claims"]["C1"]["status"] == "contradiction"
    assert res_mm["claims"]["C1"]["contradictions"][0]["code"] == "report_value_locator_value_mismatch"
    assert res_mm["claims"]["C1"]["contradictions"][0]["locator"] == {"key": "headline.auc"}

    # 3. Missing locator -> contradiction (`report_value_locator_missing`).
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "ghost", 40,
                    source_path="analysis/ef/outputs/results.csv",
                    source_sha256=csv_sha,
                    locator={"row": "no_such_row", "column": "count"},
                ),
            ]
        }),
    )
    res_miss = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_miss["claims"]["C1"]["status"] == "contradiction"
    assert res_miss["claims"]["C1"]["contradictions"][0]["code"] == "report_value_locator_missing"

    # 4. Ambiguous locator (2 rows named 'passing') -> contradiction (`report_value_locator_ambiguous`).
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "dup", 812,
                    source_path="analysis/ef/outputs/results.csv",
                    source_sha256=csv_sha,
                    locator={"row": "passing", "column": "count"},
                ),
            ]
        }),
    )
    res_amb = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_amb["claims"]["C1"]["status"] == "contradiction"
    assert res_amb["claims"]["C1"]["contradictions"][0]["code"] == "report_value_locator_ambiguous"

    # 5. Info-level findings (`locator-unchecked`) never downgrade verified to unverified!
    c_list, u_list = cpv._map_crv_findings(
        [{"schema": "mycelium.report_finding.v1", "code": "locator-unchecked",
          "severity": "info", "id": "legacy", "path": "a.csv", "message": "not evaluated"}],
        value_file_label="outputs/numbers.json",
    )
    assert c_list == [] and u_list == []

    # 6. [P2-11] Duplicate JSON key inside explicit numbers.json (`"role":"value","role":"dependency"`)
    # is rejected as `value_file_invalid` contradiction rather than silently honoring the last role!
    write_file(
        repo,
        "analysis/ef/outputs/dup_role.json",
        '{"values": [{"key": "auc", "value": 0.91, "source": {'
        f'"path": "analysis/ef/outputs/summary.json", "sha256": "{json_sha}", '
        '"locator": {"key": "headline.auc"}, "role": "value", "role": "dependency"}}]}\n',
    )
    ledger_dup = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Dup role manifest",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/summary.json"],
                value_files=["analysis/ef/outputs/dup_role.json"],
            )
        ],
    )
    res_dup = cpv.verify_ledger_provenance(ledger_dup, repo, default_mode="no-contradictions")
    assert res_dup["claims"]["C1"]["status"] == "contradiction"
    assert res_dup["claims"]["C1"]["contradictions"][0]["code"] == "value_file_invalid"

    # 7. [R2 P2-6] Null-valued binding with dependency or region locator is a contradiction (never verified!).
    write_file(
        repo,
        "analysis/ef/outputs/null_val.json",
        json.dumps({
            "values": [{
                "key": "bad_null",
                "value": None,
                "source": {
                    "path": "analysis/ef/outputs/results.csv",
                    "sha256": csv_sha,
                    "locator": {"column": "count"},
                    "role": "dependency",
                },
            }]
        }),
    )
    ledger_null = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Null registered value",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
                value_files=["analysis/ef/outputs/null_val.json"],
            )
        ],
    )
    res_null = cpv.verify_ledger_provenance(ledger_null, repo, default_mode="strict")
    assert res_null["claims"]["C1"]["status"] == "contradiction"
    assert res_null["claims"]["C1"]["contradictions"][0]["code"] == "report_value_source_invalid"

    # 8. [R2 P2-8] Lone surrogate in auto-discovered numbers.json source path never crashes
    # discover_claim_value_files() or verify_ledger_provenance() with UnicodeEncodeError!
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        '{"values": [{"key": "sur", "value": 1, "source": '
        '{"path": "bad\\ud800.csv", "sha256": "' + ("a" * 64) + '", "locator": "x"}}]}\n',
    )
    discovered = cpv.discover_claim_value_files(ledger.claims[0], ledger, repo)
    assert isinstance(discovered, list)
    res_sur = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_sur["claims"]["C1"]["status"] in ("verified", "unverified", "contradiction")
    # Explicit value file containing surrogate source path reports clean contradiction without crashing.
    ledger_sur_exp = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Explicit surrogate source path",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
                value_files=["analysis/ef/outputs/numbers.json"],
            )
        ],
    )
    res_sur_exp = cpv.verify_ledger_provenance(ledger_sur_exp, repo, default_mode="strict")
    assert res_sur_exp["claims"]["C1"]["status"] == "contradiction"
    assert res_sur_exp["claims"]["C1"]["contradictions"][0]["code"] == "report_value_source_invalid"
    cpv.format_provenance_report(res_sur_exp).encode("utf-8")

    # 9. [R3 P1-2] Strict JSON rejection on an auto-discovered numbers.json containing
    # identifiable entries targeting this claim's table MUST preserve blocking contradictions
    # (never downgrade to unverified in no-contradictions mode or drop value_file_hashes)!
    for label_case, raw_auto in (
        (
            "unrelated_nan",
            '{"values": [{"key": "old", "value": 5, "source": '
            '{"path": "analysis/ef/outputs/results.csv", "sha256": "' + ("0" * 64) + '", '
            '"locator": {"row": 0, "column": "count"}}}, '
            '{"key": "other", "value": NaN}]}\n',
        ),
        (
            "unrelated_1e999",
            '{"values": [{"key": "old", "value": 5, "source": '
            '{"path": "analysis/ef/outputs/results.csv", "sha256": "' + ("0" * 64) + '", '
            '"locator": {"row": 0, "column": "count"}}}, '
            '{"key": "other", "value": 1e999}]}\n',
        ),
        (
            "dup_role_on_bound_entry",
            '{"values": [{"key": "n_unique", "value": 999, "source": '
            f'{{"path": "analysis/ef/outputs/results.csv", "sha256": "{csv_sha}", '
            '"locator": {"row": "unique", "column": "count"}, '
            '"role": "value", "role": "dependency"}}]}\n',
        ),
    ):
        _, auto_sha = write_file(repo, "analysis/ef/outputs/numbers.json", raw_auto)
        disc_auto = cpv.discover_claim_value_files(ledger.claims[0], ledger, repo)
        assert "analysis/ef/outputs/numbers.json" in disc_auto, label_case
        res_auto = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
        claim_r = res_auto["claims"]["C1"]
        assert claim_r["status"] == "contradiction", (label_case, claim_r)
        assert len(claim_r["blocking_reasons"]) >= 1, (label_case, claim_r)
        assert claim_r["value_file_hashes"].get("analysis/ef/outputs/numbers.json") == f"sha256:{auto_sha}"
        contra_codes = {c["code"] for c in claim_r["contradictions"]}
        assert "value_file_invalid" in contra_codes, (label_case, contra_codes)
        if label_case in ("unrelated_nan", "unrelated_1e999"):
            assert "report_value_stale_value" in contra_codes, (label_case, contra_codes)

    # 10. [R3 P2-4] format_provenance_report() encodes cleanly to UTF-8 even with surrogate index_col!
    write_file(
        repo,
        "analysis/ef/outputs/records_sur.json",
        '[{"v": 1}]\n',
    )
    rec_sur_sha = hashlib.sha256(b'[{"v": 1}]\n').hexdigest()
    write_file(
        repo,
        "analysis/ef/outputs/sur_idx.json",
        '{"values": [{"key": "s", "value": 1, "source": '
        f'{{"path": "analysis/ef/outputs/records_sur.json", "sha256": "{rec_sur_sha}", '
        '"locator": {"row": "missing", "index_col": "\\ud800"}}}]}\n',
    )
    ledger_sur_idx = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Surrogate index_col",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
                value_files=["analysis/ef/outputs/sur_idx.json"],
            )
        ],
    )
    res_sur_idx = cpv.verify_ledger_provenance(ledger_sur_idx, repo, default_mode="strict")
    assert res_sur_idx["claims"]["C1"]["status"] == "contradiction"
    cpv.format_provenance_report(res_sur_idx).encode("utf-8")


def test_codex_r4_strict_recovery_cross_file_snapshots_and_utf8_report(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R4 P1-2, P1-3, P2-2, P3-3, P3-4] Verify collision-free non-recursive strict
    recovery (shadowed duplicate `values: {}`, 5000-digit int, `__mycelium_dup_pairs__`,
    550-deep nested metadata, `id: NaN`), shared cross-binding SnapshotRegistry across
    explicit + auto value files, and full-report UTF-8 sanitization."""
    _, s_sha = write_file(repo, "analysis/ef/scripts/run.py", "print('ok')\n")
    _, csv_v1_sha = write_file(repo, "analysis/ef/outputs/results.csv", "v\n42\n")
    write_store(
        repo,
        [make_obs(repo, "c1", created=[("analysis/ef/outputs/results.csv", csv_v1_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/ef/scripts/run.py", script_sha256=s_sha)],
    )
    ledger = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="R4 hardening",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
            )
        ],
    )

    # 1. [P1-2 + P2-2 + P3-3] All strict-rejected auto-discovered variants MUST preserve
    # discovery, value_file_hashes, blocking contradiction, and valid allow_nan=False JSON!
    deep_meta = "[" * 550 + "]" * 550
    big_int = "9" * 5000
    variants = [
        (
            "shadowed_dup_values_dict",
            '{"values": [{"key": "k", "value": 43, "source": '
            f'{{"path": "analysis/ef/outputs/results.csv", "sha256": "{csv_v1_sha}", '
            '"locator": {"row": 0, "column": "v"}}}], "values": {}}\n',
        ),
        (
            "unrelated_5000_digit_int",
            '{"values": [{"key": "k", "value": 43, "source": '
            f'{{"path": "analysis/ef/outputs/results.csv", "sha256": "{csv_v1_sha}", '
            '"locator": {"row": 0, "column": "v"}}}, '
            f'{{"key": "big", "value": {big_int}}}]}}\n',
        ),
        (
            "user_magic_key_collision",
            '{"__mycelium_dup_pairs__": 0, "values": [{"__mycelium_dup_pairs__": 0, '
            '"key": "k", "value": 43, "source": {"__mycelium_dup_pairs__": 0, '
            f'"path": "analysis/ef/outputs/results.csv", "sha256": "{csv_v1_sha}", '
            '"locator": {"row": 0, "column": "v"}}}, {"key": "other", "value": NaN}]}\n',
        ),
        (
            "deep_nested_metadata_550",
            '{"values": [{"key": "k", "value": 43, "meta": ' + deep_meta + ', "source": '
            f'{{"path": "analysis/ef/outputs/results.csv", "sha256": "{csv_v1_sha}", '
            '"locator": {"row": 0, "column": "v"}}}, {"key": "other", "value": NaN}]}\n',
        ),
        (
            "nan_entry_id_json_safe",
            '{"values": [{"id": NaN, "value": 43, "source": '
            f'{{"path": "analysis/ef/outputs/results.csv", "sha256": "{csv_v1_sha}", '
            '"locator": {"row": 0, "column": "v"}}}]}\n',
        ),
    ]
    for label_v, raw_auto in variants:
        _, auto_sha = write_file(repo, "analysis/ef/outputs/numbers.json", raw_auto)
        disc = cpv.discover_claim_value_files(ledger.claims[0], ledger, repo)
        assert "analysis/ef/outputs/numbers.json" in disc, label_v
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
        claim_r = res["claims"]["C1"]
        assert claim_r["status"] == "contradiction", (label_v, claim_r)
        assert len(claim_r["blocking_reasons"]) >= 1, (label_v, claim_r)
        assert claim_r["value_file_hashes"].get("analysis/ef/outputs/numbers.json") == f"sha256:{auto_sha}"
        # Machine-readable JSON output MUST be strictly valid (no literal NaN)!
        json.dumps(res, allow_nan=False)

    # 2. [P1-3] Cross-value-file snapshot consistency: explicit.json (v1) + auto numbers.json (v2)
    # with table replaced between their check_numbers() calls MUST report contradiction (never verified)!
    csv_v2_bytes = b"v\n43\n"
    csv_v2_sha = hashlib.sha256(csv_v2_bytes).hexdigest()
    write_file(
        repo,
        "analysis/ef/outputs/explicit.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "k1", 42,
                    source_path="analysis/ef/outputs/results.csv",
                    source_sha256=csv_v1_sha,
                    locator={"row": 0, "column": "v"},
                )
            ]
        }),
    )
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "k2", 43,
                    source_path="analysis/ef/outputs/results.csv",
                    source_sha256=csv_v2_sha,
                    locator={"row": 0, "column": "v"},
                )
            ]
        }),
    )
    ledger_two = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="Two value files",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
                value_files=["analysis/ef/outputs/explicit.json"],
            )
        ],
    )
    real_check_numbers = cpv.crv.check_numbers
    calls = {"n": 0}

    def _swap_after_explicit(*args, **kwargs):
        out = real_check_numbers(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            t_p = repo / "analysis" / "ef" / "outputs" / "results.csv"
            t_p.write_bytes(csv_v2_bytes)
            st = os.stat(t_p)
            os.utime(t_p, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        return out

    monkeypatch.setattr(cpv.crv, "check_numbers", _swap_after_explicit)
    res_cross = cpv.verify_ledger_provenance(ledger_two, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_cross["claims"]["C1"]["status"] == "contradiction", res_cross["claims"]["C1"]
    assert res_cross["claims"]["C1"]["blocking_reasons"]

    # 3. [P3-4] Surrogate in claim ID encodes cleanly across the entire format_provenance_report()!
    ledger_sur_cid = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1\ud800",
                title="Surrogate claim id",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
            )
        ],
    )
    res_sur_cid = cpv.verify_ledger_provenance(ledger_sur_cid, repo, default_mode="strict")
    cpv.format_provenance_report(res_sur_cid).encode("utf-8")

    # 4. [R5 P1-1] Value files themselves participate in the shared SnapshotRegistry:
    # replacing numbers.json immediately after check_numbers() returns MUST fail strict verification!
    _, csv_fresh_sha = write_file(repo, "analysis/ef/outputs/results.csv", "v\n42\n")
    write_store(
        repo,
        [make_obs(repo, "c1", created=[("analysis/ef/outputs/results.csv", csv_fresh_sha)], pre=1, post=2)],
    )
    nf_v1 = json.dumps({
        "values": [
            make_number_entry(
                "k1", 42,
                source_path="analysis/ef/outputs/results.csv",
                source_sha256=csv_fresh_sha,
                locator={"row": 0, "column": "v"},
            )
        ]
    })
    nf_v2 = json.dumps({
        "values": [
            make_number_entry(
                "k1", 43,
                source_path="analysis/ef/outputs/results.csv",
                source_sha256=csv_fresh_sha,
                locator={"row": 0, "column": "v"},
            )
        ]
    })
    write_file(repo, "analysis/ef/outputs/numbers.json", nf_v1)
    real_cn = cpv.crv.check_numbers
    vf_swapped = {"done": False}

    def _replace_numbers_json_after_check(*args, **kwargs):
        out = real_cn(*args, **kwargs)
        if not vf_swapped["done"]:
            vf_swapped["done"] = True
            tmp_nf = repo / "analysis" / "ef" / "outputs" / "numbers.json.tmp"
            tmp_nf.write_text(nf_v2, encoding="utf-8")
            os.replace(tmp_nf, repo / "analysis" / "ef" / "outputs" / "numbers.json")
        return out

    monkeypatch.setattr(cpv.crv, "check_numbers", _replace_numbers_json_after_check)
    res_vf_swap = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_vf_swap["claims"]["C1"]["status"] == "contradiction", res_vf_swap["claims"]["C1"]
    assert res_vf_swap["claims"]["C1"]["blocking_reasons"]

    # 5. [R5 P2-2] Auto-discovered fragment containing BOTH `numbers: []` and `values: [...]`
    # preserves blocking contradiction (never shadowed by empty `numbers`)!
    both_raw = json.dumps({
        "namespace": "ef",
        "numbers": [],
        "values": [
            make_number_entry(
                "k_bad", 43,
                source_path="analysis/ef/outputs/results.csv",
                source_sha256=csv_fresh_sha,
                locator={"row": 0, "column": "v"},
            )
        ],
    })
    write_file(repo, "analysis/ef/outputs/numbers.json", both_raw)
    assert "analysis/ef/outputs/numbers.json" in cpv.discover_claim_value_files(ledger.claims[0], ledger, repo)
    res_both = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_both["claims"]["C1"]["status"] == "contradiction"
    assert res_both["claims"]["C1"]["blocking_reasons"]

    # 6. [R5 P2-4] Duplicate-source strict-rejection recovery matches paths in O(n), not O(n^2)!
    dup_fields = ",".join(['"source":{"path":"ignored.csv"}'] * 800)
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        '{"values":[{"key":"a","value":42,' + dup_fields + '}]}\n',
    )
    match_calls = {"n": 0}
    real_match = cpv._source_path_matches_tables

    def _count_match(*args, **kwargs):
        match_calls["n"] += 1
        return real_match(*args, **kwargs)

    monkeypatch.setattr(cpv, "_source_path_matches_tables", _count_match)
    cpv.discover_claim_value_files(ledger.claims[0], ledger, repo)
    monkeypatch.undo()
    assert match_calls["n"] <= 10, f"expected linear/deduped path matching, got {match_calls['n']} calls"

    # 7. [R6 P1-1] Auto-discovered negative match (`{"values": []}`) atomically replaced right
    # after `_load_value_file_cached` returns MUST fail strict verification (both single-claim
    # AND two-claim shared-cache)!
    write_file(repo, "analysis/ef/outputs/numbers.json", '{"values": []}\n')
    real_load_vf = cpv._load_value_file_cached
    neg_swapped = {"done": False}

    def _swap_negative_discovery(raw_path, repo_root, cache):
        res = real_load_vf(raw_path, repo_root, cache)
        if not neg_swapped["done"] and str(raw_path).endswith("numbers.json"):
            neg_swapped["done"] = True
            tmp_nf = repo / "analysis" / "ef" / "outputs" / "numbers.json.tmp"
            tmp_nf.write_text(nf_v2, encoding="utf-8")
            os.replace(tmp_nf, repo / "analysis" / "ef" / "outputs" / "numbers.json")
        return res

    monkeypatch.setattr(cpv, "_load_value_file_cached", _swap_negative_discovery)
    res_neg = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_neg["claims"]["C1"]["status"] == "contradiction", res_neg["claims"]["C1"]
    assert res_neg["claims"]["C1"]["blocking_reasons"]

    # Two-claim shared-cache test: replace numbers.json during Claim 1 -> BOTH C1 and C2 fail!
    write_file(repo, "analysis/ef/outputs/numbers.json", '{"values": []}\n')
    ledger_two_claims = cl.ClaimLedger(
        analysis="ef",
        claims=[
            cl.Claim(
                id="C1",
                title="First",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
            ),
            cl.Claim(
                id="C2",
                title="Second",
                scripts=["analysis/ef/scripts/run.py"],
                tables=["analysis/ef/outputs/results.csv"],
            ),
        ],
    )
    neg_swapped["done"] = False
    monkeypatch.setattr(cpv, "_load_value_file_cached", _swap_negative_discovery)
    res_two = cpv.verify_ledger_provenance(ledger_two_claims, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_two["claims"]["C1"]["status"] == "contradiction", res_two["claims"]["C1"]
    assert res_two["claims"]["C2"]["status"] == "contradiction", res_two["claims"]["C2"]

    # Absent auto-discovered value file created mid-verdict is also caught by SnapshotRegistry!
    nf_path = repo / "analysis" / "ef" / "outputs" / "numbers.json"
    nf_path.unlink()
    created_mid = {"done": False}

    def _create_absent_after_probe(raw_path, repo_root, cache):
        res = real_load_vf(raw_path, repo_root, cache)
        if not created_mid["done"] and str(raw_path).endswith("numbers.json"):
            created_mid["done"] = True
            nf_path.write_text(nf_v2, encoding="utf-8")
        return res

    monkeypatch.setattr(cpv, "_load_value_file_cached", _create_absent_after_probe)
    res_absent = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_absent["claims"]["C1"]["status"] == "contradiction", res_absent["claims"]["C1"]
    assert res_absent["claims"]["C1"]["blocking_reasons"]

    # 8. [R6 P2-2] Strict-rejection recovery deduplicates duplicate sources and bounds
    # diagnostic output (1,000 duplicate matching sources + 1,000-char id -> small linear output)!
    dup_matching = ",".join(['"source":{"path":"analysis/ef/outputs/results.csv"}'] * 1000)
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        '{"values":[{"id":"' + ("x" * 1000) + '","value":1,' + dup_matching + '}]}\n',
    )
    res_amp = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_amp["claims"]["C1"]["status"] == "contradiction"
    assert len(res_amp["claims"]["C1"]["contradictions"]) <= 5
    serialized_amp = json.dumps(res_amp)
    assert len(serialized_amp) < 25_000, f"amplified output size: {len(serialized_amp)} bytes"

    # 9. [R7 P2-2] Duplicate elements INSIDE a single `sources` array are deduplicated & slot-budgeted,
    # and lone-surrogate IDs are sanitized BEFORE 200-char truncation!
    valid_src = (
        f'{{"path":"analysis/ef/outputs/results.csv","root":"repo",'
        f'"sha256":"{csv_fresh_sha}","locator":{{"row":0,"column":"v"}},"role":"value"}}'
    )
    dup_arr = ",".join([valid_src] * 1000)
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        '{"values":[{"id":"' + ("\\ud800" * 300) + '","value":99,"sources":[' + dup_arr + ']}],"values":[]}\n',
    )
    res_arr = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_arr["claims"]["C1"]["status"] == "contradiction"
    assert len(res_arr["claims"]["C1"]["contradictions"]) <= 5
    serialized_arr = json.dumps(res_arr)
    assert len(serialized_arr) < 25_000, f"amplified array output size: {len(serialized_arr)} bytes"
    for c_item in res_arr["claims"]["C1"]["contradictions"]:
        if c_item.get("number_id") is not None:
            assert len(c_item["number_id"]) <= 200, len(c_item["number_id"])

    # 10. [R7 P1-4] Negative source-alias membership probe MUST be bound into SnapshotRegistry:
    # (a) Absent future alias published by directory rename right after negative probe -> contradiction!
    staging_dir = repo / "analysis" / "ef" / "staging"
    published_dir = repo / "analysis" / "ef" / "published"
    staging_dir.mkdir(parents=True, exist_ok=True)
    os.link(repo / "analysis" / "ef" / "outputs" / "results.csv", staging_dir / "alias.csv")
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "k_pub",
                    99,
                    source_path="analysis/ef/published/alias.csv",
                    source_sha256=csv_fresh_sha,
                    locator={"row": 0, "column": "v"},
                )
            ]
        }),
    )
    real_sp_match = cpv._source_path_matches_tables
    pub_done = {"flag": False}

    def _publish_after_negative_probe(*args, **kwargs):
        matched_flag = real_sp_match(*args, **kwargs)
        if not matched_flag and not pub_done["flag"] and str(args[0]).endswith("published/alias.csv"):
            pub_done["flag"] = True
            staging_dir.rename(published_dir)
        return matched_flag

    monkeypatch.setattr(cpv, "_source_path_matches_tables", _publish_after_negative_probe)
    res_pub = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_pub["claims"]["C1"]["status"] == "contradiction", res_pub["claims"]["C1"]
    assert res_pub["claims"]["C1"]["blocking_reasons"]

    # (b) Existing unrelated file atomically replaced by hard link to table right after negative probe!
    other_file = repo / "analysis" / "ef" / "published" / "other.csv"
    other_file.write_text("v\n1\n", encoding="utf-8")
    link_tmp = repo / "analysis" / "ef" / "published" / "other.link.tmp"
    os.link(repo / "analysis" / "ef" / "outputs" / "results.csv", link_tmp)
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "k_other",
                    99,
                    source_path="analysis/ef/published/other.csv",
                    source_sha256=csv_fresh_sha,
                    locator={"row": 0, "column": "v"},
                )
            ]
        }),
    )
    rep_done = {"flag": False}

    def _replace_with_hardlink_after_probe(*args, **kwargs):
        matched_flag = real_sp_match(*args, **kwargs)
        if not matched_flag and not rep_done["flag"] and str(args[0]).endswith("published/other.csv"):
            rep_done["flag"] = True
            os.replace(link_tmp, other_file)
        return matched_flag

    monkeypatch.setattr(cpv, "_source_path_matches_tables", _replace_with_hardlink_after_probe)
    res_rep = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_rep["claims"]["C1"]["status"] == "contradiction", res_rep["claims"]["C1"]
    assert res_rep["claims"]["C1"]["blocking_reasons"]

    # 11. [R8 P1-1] Nonregular negative probes (symlink, FIFO, directory) on BOTH source aliases
    # AND auto-discovered `numbers.json` catch mid-verdict swaps to regular files!
    for kind in ("symlink", "fifo", "dir"):
        if kind == "fifo" and not hasattr(os, "mkfifo"):
            continue
        alias_rel = f"analysis/ef/published/nonreg_{kind}.csv"
        alias_p = repo / alias_rel
        if alias_p.is_dir() and not alias_p.is_symlink():
            alias_p.rmdir()
        elif alias_p.exists() or alias_p.is_symlink():
            alias_p.unlink()
        if kind == "symlink":
            alias_p.symlink_to(repo / "analysis" / "ef" / "outputs" / "results.csv")
        elif kind == "fifo":
            os.mkfifo(alias_p)
        else:
            alias_p.mkdir()
        write_file(
            repo,
            "analysis/ef/outputs/numbers.json",
            json.dumps({
                "values": [
                    make_number_entry(
                        f"k_nr_{kind}",
                        99,
                        source_path=alias_rel,
                        source_sha256=csv_fresh_sha,
                        locator={"row": 0, "column": "v"},
                    )
                ]
            }),
        )
        swapped_nr = {"done": False}

        def _swap_nonreg_to_hardlink(*args, **kwargs):
            matched_flag = real_sp_match(*args, **kwargs)
            if not matched_flag and not swapped_nr["done"] and str(args[0]).endswith(f"nonreg_{kind}.csv"):
                swapped_nr["done"] = True
                if alias_p.is_dir() and not alias_p.is_symlink():
                    alias_p.rmdir()
                else:
                    alias_p.unlink()
                os.link(repo / "analysis" / "ef" / "outputs" / "results.csv", alias_p)
            return matched_flag

        monkeypatch.setattr(cpv, "_source_path_matches_tables", _swap_nonreg_to_hardlink)
        res_nr = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
        monkeypatch.undo()
        assert res_nr["claims"]["C1"]["status"] == "contradiction", (kind, res_nr["claims"]["C1"])

    # Auto-discovered `numbers.json` starting as a symlink and swapped to a contradictory fragment!
    nf_sym = repo / "analysis" / "ef" / "outputs" / "numbers.json"
    nf_sym.unlink()
    nf_sym.symlink_to(repo / "analysis" / "ef" / "outputs" / "results.csv")
    sym_vf_done = {"flag": False}

    def _swap_sym_vf(raw_path, repo_root, cache):
        res = real_load_vf(raw_path, repo_root, cache)
        if not sym_vf_done["flag"] and str(raw_path).endswith("numbers.json"):
            sym_vf_done["flag"] = True
            nf_sym.unlink()
            nf_sym.write_text(nf_v2, encoding="utf-8")
        return res

    monkeypatch.setattr(cpv, "_load_value_file_cached", _swap_sym_vf)
    res_sym_vf = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_sym_vf["claims"]["C1"]["status"] == "contradiction", res_sym_vf["claims"]["C1"]

    # 12. [R8 P1-2] Transiently renaming the table's parent dir during `_build_table_match_keys`
    # and restoring it before discovery MUST NOT lose the table's inode or produce `verified`!
    hl_alias = repo / "analysis" / "ef" / "published" / "hl_table.csv"
    if hl_alias.exists():
        hl_alias.unlink()
    os.link(repo / "analysis" / "ef" / "outputs" / "results.csv", hl_alias)
    write_file(
        repo,
        "analysis/ef/outputs/numbers.json",
        json.dumps({
            "values": [
                make_number_entry(
                    "k_hl_blink",
                    99,
                    source_path="analysis/ef/published/hl_table.csv",
                    source_sha256=csv_fresh_sha,
                    locator={"row": 0, "column": "v"},
                )
            ]
        }),
    )
    real_build_keys = cpv._build_table_match_keys
    out_dir = repo / "analysis" / "ef" / "outputs"
    out_hidden = repo / "analysis" / "ef" / "outputs_hidden"

    def _blink_outputs_during_keys(*args, **kwargs):
        out_dir.rename(out_hidden)
        try:
            return real_build_keys(*args, **kwargs)
        finally:
            out_hidden.rename(out_dir)

    monkeypatch.setattr(cpv, "_build_table_match_keys", _blink_outputs_during_keys)
    res_blink = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    monkeypatch.undo()
    assert res_blink["claims"]["C1"]["status"] == "contradiction", res_blink["claims"]["C1"]

    # 13. [R8 P2-1] A static unchanged unreadable (chmod 000) unrelated CSV MUST NOT cause a
    # false `source_changed_during_verification` contradiction!
    if os.geteuid() != 0:
        unreadable_csv = repo / "analysis" / "ef" / "published" / "unreadable_unrelated.csv"
        unreadable_csv.write_text("v\n1\n", encoding="utf-8")
        unreadable_sha = sha_text("v\n1\n")
        unreadable_csv.chmod(0o000)
        try:
            write_file(
                repo,
                "analysis/ef/outputs/numbers.json",
                json.dumps({
                    "values": [
                        make_number_entry(
                            "k_unreadable_other",
                            1,
                            source_path="analysis/ef/published/unreadable_unrelated.csv",
                            source_sha256=unreadable_sha,
                            locator={"row": 0, "column": "v"},
                        )
                    ]
                }),
            )
            res_unr = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
            assert res_unr["claims"]["C1"]["status"] == "verified", res_unr["claims"]["C1"]
        finally:
            unreadable_csv.chmod(0o644)

    # 14. [R9 P1-1 & P1-2] Unreadable (chmod 000) auto-discovered `numbers.json` replaced
    # mid-verdict becomes a contradiction, AND an interrupted read (`changed while read`)
    # is never cached against the replacement's identity across claims!
    if os.geteuid() != 0:
        nf_unr = repo / "analysis" / "ef" / "outputs" / "numbers.json"
        nf_unr.write_text('{"values": []}\n', encoding="utf-8")
        nf_unr.chmod(0o000)
        swapped_unr = {"done": False}
        try:
            def _swap_unr_vf(raw_path, repo_root, cache):
                res = real_load_vf(raw_path, repo_root, cache)
                if not swapped_unr["done"] and str(raw_path).endswith("numbers.json"):
                    swapped_unr["done"] = True
                    tmp_u = repo / "analysis" / "ef" / "outputs" / "numbers.json.tmp"
                    tmp_u.write_text(nf_v2, encoding="utf-8")
                    os.replace(tmp_u, nf_unr)
                return res

            monkeypatch.setattr(cpv, "_load_value_file_cached", _swap_unr_vf)
            res_u_swap = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
            monkeypatch.undo()
            assert res_u_swap["claims"]["C1"]["status"] == "contradiction", res_u_swap["claims"]["C1"]
        finally:
            if nf_unr.exists():
                nf_unr.chmod(0o644)

    # Interrupted read (`changed while read`) returns contradiction for C1 AND is NOT cached for C2!
    nf_int = repo / "analysis" / "ef" / "outputs" / "numbers.json"
    nf_int.write_text('{"values": []}\n', encoding="utf-8")
    real_read_bytes = cpv._read_contained_regular_bytes
    int_done = {"flag": False}

    def _interrupt_read(raw_path, repo_root):
        if not int_done["flag"] and str(raw_path).endswith("numbers.json"):
            int_done["flag"] = True
            tmp_i = repo / "analysis" / "ef" / "outputs" / "numbers.json.tmp"
            tmp_i.write_text(nf_v2, encoding="utf-8")
            os.replace(tmp_i, nf_int)
            return None, None, "unreadable", "changed while read"
        return real_read_bytes(raw_path, repo_root)

    monkeypatch.setattr(cpv, "_read_contained_regular_bytes", _interrupt_read)
    res_int = cpv.verify_ledger_provenance(ledger_two_claims, repo, default_mode="no-contradictions")
    monkeypatch.undo()
    assert res_int["claims"]["C1"]["status"] == "contradiction", res_int["claims"]["C1"]
    assert res_int["claims"]["C2"]["status"] == "contradiction", res_int["claims"]["C2"]


# ---------------------------------------------------------------------------
# 21. Markdown report value / spec / param binding integration (Piece 1)
# ---------------------------------------------------------------------------


def test_markdown_bindings_verified_and_blocks_spec_and_param_drift(repo: Path) -> None:
    """Anchored Markdown REPORT.md binds val:/spec:/param: spans into claim provenance."""
    _, s_sha = write_file(repo, "analysis/qc/scripts/run.py", "print('ok')\n")
    csv_text = "arm,n_cells,covariates\nprimary,1248,sample_id + log(UMI) + log(n_genes)\n"
    _, csv_sha = write_file(repo, "analysis/qc/outputs/summary.csv", csv_text)
    write_file(
        repo,
        "analysis/qc/params.yaml",
        "primary:\n  min_genes: 1000\n  covariates:\n    - sample_id\n    - log_umi\n    - log_n_genes\n",
    )
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "namespace": "qc",
                "values": [
                    make_number_entry(
                        "n_cells",
                        1248,
                        source_path="analysis/qc/outputs/summary.csv",
                        source_sha256=csv_sha,
                        locator={"row": "primary", "column": "n_cells"},
                    ),
                    make_number_entry(
                        "primary_covariates",
                        "sample_id + log(UMI) + log(n_genes)",
                        source_path="analysis/qc/outputs/summary.csv",
                        source_sha256=csv_sha,
                        locator={"row": "primary", "column": "covariates"},
                    ),
                ],
            }
        ),
    )
    write_store(
        repo,
        [make_obs(repo, "c1", created=[("analysis/qc/outputs/summary.csv", csv_sha)], pre=1, post=2)],
    )
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/qc/scripts/run.py", script_sha256=s_sha)],
    )
    report_path = repo / "analysis/qc/REPORT.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        (
            "# QC Report\n\n"
            "## 1. Primary QC <!-- claim:C1 -->\n"
            "Retained <!-- val:n_cells -->1,248<!-- /val --> cells.\n"
            "Model: <!-- spec:primary_covariates -->sample_id + log(UMI) + log(n_genes)<!-- /spec -->.\n"
            "Threshold: <!-- param:primary.min_genes sep=, -->1,000<!-- /param -->.\n"
            'Covariate config: <!-- param:primary.covariates join=" + " -->sample_id + log_umi + log_n_genes<!-- /param -->.\n'
        ),
        encoding="utf-8",
    )

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Primary QC",
                report="analysis/qc/REPORT.md",
                scripts=["analysis/qc/scripts/run.py"],
                tables=["analysis/qc/outputs/summary.csv"],
            )
        ]
    )
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res_ok["claims"]["C1"]
    assert c1["status"] == "verified", c1
    assert c1["blocking_reasons"] == []
    assert len(c1["markdown_bindings"]) == 1
    assert c1["markdown_bindings"][0]["status"] == "verified"
    assert c1["markdown_bindings"][0]["checked_spans"] == 4
    assert c1["markdown_bindings"][0]["anchor_method"] == "anchor:C1"
    assert "report_sha256" in c1["markdown_bindings"][0]
    assert "1 markdown binding(s) checked" in cpv.format_provenance_report(res_ok)

    # Plant F3-style method-spec drift (`%MT` instead of `log(n_genes)`) + param drift -> blocks!
    report_path.write_text(
        (
            "# QC Report\n\n"
            "## 1. Primary QC <!-- claim:C1 -->\n"
            "Retained <!-- val:n_cells -->1,248<!-- /val --> cells.\n"
            "Model: <!-- spec:primary_covariates -->sample_id + log(UMI) + %MT<!-- /spec -->.\n"
            "Threshold: <!-- param:primary.min_genes sep=, -->500<!-- /param -->.\n"
        ),
        encoding="utf-8",
    )
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1_d = res_drift["claims"]["C1"]
    assert c1_d["status"] == "contradiction", c1_d
    assert len(c1_d["blocking_reasons"]) == 2
    assert all(item["code"] == "md_report_snapshot_mismatch" for item in c1_d["contradictions"])
    assert {item["marker_target"] for item in c1_d["contradictions"]} == {
        "primary_covariates",
        "primary.min_genes",
    }

    # Ambiguous anchor placement on a report with live markers fails closed as `unverified`
    # (`md_report_ambiguous_anchor`) rather than silently skipping checks!
    report_path.write_text(
        (
            "# QC Report\n\n"
            "<!-- claim:C1 -->\n"
            "## 1. Primary QC\n"
            "Retained <!-- val:n_cells -->999<!-- /val --> cells.\n"
        ),
        encoding="utf-8",
    )
    res_ambig = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1_a = res_ambig["claims"]["C1"]
    assert c1_a["status"] == "unverified", c1_a
    assert any(item["code"] == "md_report_ambiguous_anchor" for item in c1_a["unverified"])

    # Unanchored report with `## Methods` / `## Results` headings (no `## Conclusions`)
    # still checks full report (`anchor_method == "full_report"`).
    report_path.write_text(
        (
            "# QC Report\n\n"
            "## Methods\n"
            "Threshold: <!-- param:primary.min_genes sep=, -->1,000<!-- /param -->.\n\n"
            "## Results\n"
            "Retained <!-- val:n_cells -->1,248<!-- /val --> cells.\n"
        ),
        encoding="utf-8",
    )
    res_unanchored = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1_u = res_unanchored["claims"]["C1"]
    assert c1_u["status"] == "verified", c1_u
    assert c1_u["markdown_bindings"][0]["anchor_method"] == "full_report"
    assert c1_u["markdown_bindings"][0]["checked_spans"] == 2


def test_markdown_bindings_scoped_per_claim_section_in_multiclaim_report(repo: Path) -> None:
    """Broken marker in C2's anchored section blocks ONLY C2, leaving C1 verified."""
    _, s_sha = write_file(repo, "analysis/qc/scripts/run.py", "print('ok')\n")
    csv_text = "k,v\na,10\nb,20\n"
    _, csv_sha = write_file(repo, "analysis/qc/outputs/res.csv", csv_text)
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "values": [
                    make_number_entry(
                        "val_a",
                        10,
                        source_path="analysis/qc/outputs/res.csv",
                        source_sha256=csv_sha,
                        locator={"row": "a", "column": "v"},
                    ),
                    make_number_entry(
                        "val_b",
                        20,
                        source_path="analysis/qc/outputs/res.csv",
                        source_sha256=csv_sha,
                        locator={"row": "b", "column": "v"},
                    ),
                ]
            }
        ),
    )
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/qc/outputs/res.csv", csv_sha)], pre=1, post=2)])
    write_manifest(
        repo,
        "m1",
        actions=[make_action(repo, "e1", "c1", script="analysis/qc/scripts/run.py", script_sha256=s_sha)],
    )
    write_file(
        repo,
        "analysis/qc/REPORT.md",
        (
            "<!-- claim:C1 -->\n"
            "## 1. Claim One\n"
            "Value A is <!-- val:val_a -->10<!-- /val -->.\n\n"
            "<!-- claim:C2 -->\n"
            "## 2. Claim Two\n"
            "Value B is <!-- val:val_b -->999<!-- /val -->.\n"
        ),
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Claim One",
                report="analysis/qc/REPORT.md",
                scripts=["analysis/qc/scripts/run.py"],
                tables=["analysis/qc/outputs/res.csv"],
            ),
            cl.Claim(
                id="C2",
                title="Claim Two",
                report="analysis/qc/REPORT.md",
                scripts=["analysis/qc/scripts/run.py"],
                tables=["analysis/qc/outputs/res.csv"],
            ),
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert res["claims"]["C2"]["status"] == "contradiction", res["claims"]["C2"]
    assert [c["marker_target"] for c in res["claims"]["C2"]["contradictions"]] == ["val_b"]


def test_markdown_bindings_check_backing_sources_for_markdown_only_claim_and_unmarked_stays_na(
    repo: Path,
) -> None:
    """Markdown markers check backing numbers.json sources even without claim.tables; unmarked MD stays n/a."""
    csv_text = "metric,val\nacc,0.95\n"
    csv_path, csv_sha = write_file(repo, "analysis/qc/outputs/metrics.csv", csv_text)
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "values": [
                    make_number_entry(
                        "acc",
                        0.95,
                        source_path="analysis/qc/outputs/metrics.csv",
                        source_sha256=csv_sha,
                        locator={"row": "acc", "column": "val"},
                    )
                ]
            }
        ),
    )
    write_file(repo, "analysis/qc/PLAIN.md", "# Plain report\n\nAccuracy was 95%.\n")
    write_file(
        repo,
        "analysis/qc/BOUND.md",
        "# Bound report\n\nAccuracy was <!-- val:acc unit=percent precision=0 -->95%<!-- /val -->.\n",
    )

    # 1. Plain unmarked Markdown report with no tables/value_files stays `not_applicable`.
    ledger_plain = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Plain", report="analysis/qc/PLAIN.md")]
    )
    res_plain = cpv.verify_ledger_provenance(ledger_plain, repo, default_mode="strict")
    assert res_plain["claims"]["C1"]["status"] == "not_applicable"

    # 2. Bound Markdown report with no tables/value_files verifies cleanly when CSV matches.
    ledger_bound = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Bound", report="analysis/qc/BOUND.md")]
    )
    res_bound = cpv.verify_ledger_provenance(ledger_bound, repo, default_mode="strict")
    assert res_bound["claims"]["C1"]["status"] == "verified", res_bound["claims"]["C1"]

    # 3. Mutate backing CSV -> Markdown binding catches `report_value_stale_value` even without claim.tables!
    csv_path.write_text("metric,val\nacc,0.50\n", encoding="utf-8")
    res_stale = cpv.verify_ledger_provenance(ledger_bound, repo, default_mode="no-contradictions")
    c1_s = res_stale["claims"]["C1"]
    assert c1_s["status"] == "contradiction", c1_s
    assert any(c["code"] == "report_value_stale_value" for c in c1_s["contradictions"])


def test_markdown_bindings_unclosed_fence_and_mid_verdict_report_edit_caught(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unclosed fence raises md_report_unclosed_fence; mid-verdict REPORT.md edit is caught."""
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps({"values": [{"key": "n_cells", "value": 100}]}),
    )
    # 1. Unclosed fence fails closed as contradiction.
    write_file(
        repo,
        "analysis/qc/UNCLOSED.md",
        "# Report\n```python\nx = 1\n<!-- val:n_cells -->100<!-- /val -->\n",
    )
    ledger_unc = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Unclosed", report="analysis/qc/UNCLOSED.md")]
    )
    res_unc = cpv.verify_ledger_provenance(ledger_unc, repo, default_mode="no-contradictions")
    assert res_unc["claims"]["C1"]["status"] == "contradiction"
    assert res_unc["claims"]["C1"]["contradictions"][0]["code"] == "md_report_unclosed_fence"

    # 2. Mid-verdict edit of REPORT.md after read (even for an initially unmarked report!)
    #    is caught by the claim's SnapshotRegistry before returning `not_applicable`.
    rep_path, _ = write_file(repo, "analysis/qc/SWAP.md", "# Clean unmarked report\n")
    real_scan = cpv.cmr.scan_markdown_spans
    swapped = {"done": False}

    def _mutate_report_during_scan(text: str, *, line_offset: int = 0):
        if not swapped["done"]:
            swapped["done"] = True
            rep_path.write_text("# Clean\n<!-- val:n_cells -->999<!-- /val -->\n", encoding="utf-8")
        return real_scan(text, line_offset=line_offset)

    monkeypatch.setattr(cpv.cmr, "scan_markdown_spans", _mutate_report_during_scan)
    ledger_swap = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Swap", report="analysis/qc/SWAP.md")]
    )
    res_swap = cpv.verify_ledger_provenance(ledger_swap, repo, default_mode="no-contradictions")
    monkeypatch.undo()
    assert res_swap["claims"]["C1"]["status"] == "contradiction", res_swap["claims"]["C1"]
    assert any(
        c["code"] == "source_changed_during_verification"
        for c in res_swap["claims"]["C1"]["contradictions"]
    )


def test_codex_p1_1_markdown_only_claim_clears_review_under_strict_provenance(repo: Path) -> None:
    """[P1-1] Markdown-only claim (no tables, no explicit value_files) clears review cleanly under strict."""
    csv_text = "k,n\nprimary,42\n"
    _, csv_sha = write_file(repo, "analysis/qc/outputs/summary.csv", csv_text)
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "namespace": "qc",
                "values": [
                    make_number_entry(
                        "n",
                        42,
                        source_path="analysis/qc/outputs/summary.csv",
                        source_sha256=csv_sha,
                        locator={"row": "primary", "column": "n"},
                    )
                ],
            }
        ),
    )
    write_file(
        repo,
        "analysis/qc/REPORT.md",
        "## 1. Primary <!-- claim:C1 -->\nCount is <!-- val:n -->42<!-- /val -->.\n",
    )
    ledger = cl.ClaimLedger(
        analysis="qc",
        claims=[
            cl.Claim(
                id="C1",
                title="Primary",
                report="analysis/qc/REPORT.md",
                provenance_mode="strict",
            )
        ],
    )
    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)

    # Shared discovery must include analysis/qc/outputs/numbers.json so plan/ingest snapshots match!
    assert cpv.discover_claim_value_files(ledger.claims[0], ledger, repo) == [
        "analysis/qc/outputs/numbers.json"
    ]

    plan = cl.plan_review(ledger, repo, analysis_dir="analysis/qc")
    rev_path = repo / ".living" / "outputs" / "reviews" / "rev.md"
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text(
        (
            "# Review\n\n"
            "**Scope**: full\n"
            f"**Claim ledger snapshot:** {plan['full_snapshot_hash']}\n"
            "**Sub-agents run**: 6 specialists in 4 sub-agents\n\n"
            "## Findings\n\nNo findings.\n\n"
            "## Finding tally\n\n"
            "| Category | Major | Minor | Total |\n"
            "| --- | ---: | ---: | ---: |\n"
            "| Statistics & causal inference | 0 | 0 | 0 |\n"
            "| Data pipeline & leakage | 0 | 0 | 0 |\n"
            "| Bioinformatics | 0 | 0 | 0 |\n"
            "| LLM coding antipatterns | 0 | 0 | 0 |\n"
            "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
            "| Code quality | 0 | 0 | 0 |\n"
            "| **Total** | **0** | **0** | **0** |\n"
        ),
        encoding="utf-8",
    )
    ing = cl.ingest_review(
        ledger,
        rev_path,
        repo,
        clear_claims=["C1"],
        is_full_review=True,
    )
    assert "C1" in ing["cleared_claims"], ing
    assert ing["clear_skipped"] == [], ing
    assert ing["state_counts"].get("standing") == 1, ing
    assert ledger.claims[0].cleared_hash is not None


def test_codex_p1_3_p1_6_p2_14_p2_15_agreeing_stale_source_anchor_visibility_unmarked_fence_and_dedup(
    repo: Path,
) -> None:
    """Regressions for Codex P1-3, P1-6, P2-14, and P2-15."""
    # P1-3: Two agreeing value files (qc.n=5 fresh, extra.n=5 stale) -> unqualified val:n catches stale source!
    _, ok_sha = write_file(repo, "analysis/qc/outputs/ok.csv", "k,v\nn,5\n")
    _, old_sha = write_file(repo, "analysis/qc/outputs/stale.csv", "k,v\nn,99\n")
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "namespace": "qc",
                "values": [
                    make_number_entry(
                        "n",
                        5,
                        source_path="analysis/qc/outputs/ok.csv",
                        source_sha256=ok_sha,
                        locator={"row": "n", "column": "v"},
                    )
                ],
            }
        ),
    )
    write_file(
        repo,
        "analysis/qc/reports/.manifest.json",
        json.dumps(
            {
                "numbers": [
                    {
                        "id": "extra.n",
                        "value": 5,
                        "source": {
                            "path": "analysis/qc/outputs/stale.csv",
                            "sha256": sha_text("k,v\nn,5\n"),
                            "locator": {"row": "n", "column": "v"},
                        },
                    }
                ]
            }
        ),
    )
    write_file(
        repo,
        "analysis/qc/REPORT.md",
        "## Results <!-- claim:C1 -->\nCount <!-- val:n -->5<!-- /val -->.\n",
    )
    ledger_p13 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Results", report="analysis/qc/REPORT.md")]
    )
    res_p13 = cpv.verify_ledger_provenance(ledger_p13, repo, default_mode="no-contradictions")
    assert res_p13["claims"]["C1"]["status"] == "contradiction", res_p13["claims"]["C1"]
    assert any(
        c["code"] == "report_value_stale_value" for c in res_p13["claims"]["C1"]["contradictions"]
    )

    # P1-6: Inline-code `<!-- claim:C2 -->` and commented `## Fake Heading` MUST NOT truncate C1!
    write_file(
        repo,
        "analysis/qc/reports/.manifest.json",
        json.dumps(
            {
                "numbers": [
                    {
                        "id": "qc.n",
                        "value": 5,
                        "source": {
                            "path": "analysis/qc/outputs/ok.csv",
                            "sha256": ok_sha,
                            "locator": {"row": "n", "column": "v"},
                        },
                    }
                ]
            }
        ),
    )
    write_file(
        repo,
        "analysis/qc/ANCHOR_VIS.md",
        (
            "## Results <!-- claim:C1 -->\n"
            "See `<!-- claim:C2 -->` for the next section.\n"
            "<!-- ordinary comment\n"
            "## Fake Heading\n"
            "-->\n"
            "Count <!-- val:n -->999<!-- /val -->.\n"
        ),
    )
    ledger_p16 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Results", report="analysis/qc/ANCHOR_VIS.md")]
    )
    res_p16 = cpv.verify_ledger_provenance(ledger_p16, repo, default_mode="no-contradictions")
    assert res_p16["claims"]["C1"]["status"] == "contradiction", res_p16["claims"]["C1"]
    assert any(
        c["code"] == "md_report_snapshot_mismatch" for c in res_p16["claims"]["C1"]["contradictions"]
    )

    # P2-14: Plain unmarked Markdown ending in an unclosed fence stays `not_applicable`!
    write_file(repo, "analysis/qc/PLAIN_FENCE.md", "# Draft\n```python\nx = 1\n")
    ledger_p214 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Draft", report="analysis/qc/PLAIN_FENCE.md")]
    )
    res_p214 = cpv.verify_ledger_provenance(ledger_p214, repo, default_mode="strict")
    assert res_p214["claims"]["C1"]["status"] == "not_applicable", res_p214["claims"]["C1"]

    # P2-15: Malformed explicit value_file referenced by Markdown claim produces ONE value_file_invalid!
    write_file(repo, "analysis/qc/outputs/bad_explicit.json", "{not valid json")
    write_file(repo, "analysis/qc/EXPLICIT_BAD.md", "Count <!-- val:missing_x -->1<!-- /val -->.\n")
    ledger_p215 = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Bad explicit",
                report="analysis/qc/EXPLICIT_BAD.md",
                value_files=["analysis/qc/outputs/bad_explicit.json"],
            )
        ]
    )
    res_p215 = cpv.verify_ledger_provenance(ledger_p215, repo, default_mode="no-contradictions")
    vf_invalids = [
        c
        for c in res_p215["claims"]["C1"]["contradictions"]
        if c["code"] == "value_file_invalid"
    ]
    assert len(vf_invalids) == 1, res_p215["claims"]["C1"]["contradictions"]


def test_codex_r2_3_r2_4_r2_8_indented_code_anchor_code_only_line_and_param_snapshot_binding(
    repo: Path,
) -> None:
    """Regressions for Codex Round-2 findings R2-3, R2-4, and R2-8."""
    _, ok_sha = write_file(repo, "analysis/qc/outputs/ok.csv", "k,v\nn,5\n")
    write_file(
        repo,
        "analysis/qc/outputs/numbers.json",
        json.dumps(
            {
                "namespace": "qc",
                "values": [
                    make_number_entry(
                        "n",
                        5,
                        source_path="analysis/qc/outputs/ok.csv",
                        source_sha256=ok_sha,
                        locator={"row": "n", "column": "v"},
                    ),
                    make_number_entry(
                        "tag",
                        "foo",
                        source_path="analysis/qc/outputs/ok.csv",
                        source_sha256=ok_sha,
                        locator={"row": "n", "column": "k"},
                    ),
                ],
            }
        ),
    )

    # R2-3: 4-space indented code block containing `<!-- claim:C2 -->` does NOT truncate C1!
    write_file(
        repo,
        "analysis/qc/INDENTED_ANCHOR.md",
        (
            "## Results <!-- claim:C1 -->\n"
            "Count <!-- val:n -->5<!-- /val -->\n\n"
            "    <!-- claim:C2 -->\n\n"
            "Count <!-- val:n -->999<!-- /val -->\n"
        ),
    )
    ledger_r23 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Results", report="analysis/qc/INDENTED_ANCHOR.md")]
    )
    res_r23 = cpv.verify_ledger_provenance(ledger_r23, repo, default_mode="strict")
    assert res_r23["claims"]["C1"]["status"] == "contradiction", res_r23["claims"]["C1"]
    assert any(
        c["code"] == "md_report_snapshot_mismatch" for c in res_r23["claims"]["C1"]["contradictions"]
    )

    # R2-4: Code-only wrap=code line directly beneath a standalone trailing anchor stays non-blank
    # prose (does NOT trigger ambiguous_anchor_placement)!
    write_file(
        repo,
        "analysis/qc/CODE_ONLY_LINE.md",
        (
            "## First\n"
            "<!-- claim:C1 -->\n"
            "<!-- val:n wrap=code -->`999`<!-- /val -->\n"
            "## Second\n"
        ),
    )
    ledger_r24 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="First", report="analysis/qc/CODE_ONLY_LINE.md")]
    )
    res_r24 = cpv.verify_ledger_provenance(ledger_r24, repo, default_mode="strict")
    assert res_r24["claims"]["C1"]["status"] == "contradiction", res_r24["claims"]["C1"]
    assert any(
        c["code"] == "md_report_snapshot_mismatch" for c in res_r24["claims"]["C1"]["contradictions"]
    )

    # R2-8: Parameter edit changing 0.046 -> 0.054 (both render as 0.05 under fmt=.2f) MUST
    # change evidence_hash / snapshot so ingesting an old review CANNOT clear C1!
    params_path, _ = write_file(repo, "analysis/qc/params.yaml", "alpha: 0.046\n")
    write_file(
        repo,
        "analysis/qc/PARAM_SNAP.md",
        "## 1. Alpha <!-- claim:C1 -->\nAlpha = <!-- param:alpha fmt=.2f -->0.05<!-- /param -->.\n",
    )
    ledger_r28 = cl.ClaimLedger(
        analysis="qc",
        claims=[
            cl.Claim(
                id="C1",
                title="Alpha",
                report="analysis/qc/PARAM_SNAP.md",
                provenance_mode="strict",
            )
        ],
    )
    assert "analysis/qc/params.yaml" in cpv.discover_claim_value_files(
        ledger_r28.claims[0], ledger_r28, repo
    )
    plan_before = cl.plan_review(ledger_r28, repo, analysis_dir="analysis/qc")
    rev_path = repo / ".living" / "outputs" / "reviews" / "rev_param.md"
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text(
        (
            "# Review\n\n"
            "**Scope**: full\n"
            f"**Claim ledger snapshot:** {plan_before['full_snapshot_hash']}\n"
            "**Sub-agents run**: 6 specialists in 4 sub-agents\n\n"
            "## Findings\n\nNo findings.\n\n"
            "## Finding tally\n\n"
            "| Category | Major | Minor | Total |\n"
            "| --- | ---: | ---: | ---: |\n"
            "| Statistics & causal inference | 0 | 0 | 0 |\n"
            "| Data pipeline & leakage | 0 | 0 | 0 |\n"
            "| Bioinformatics | 0 | 0 | 0 |\n"
            "| LLM coding antipatterns | 0 | 0 | 0 |\n"
            "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
            "| Code quality | 0 | 0 | 0 |\n"
            "| **Total** | **0** | **0** | **0** |\n"
        ),
        encoding="utf-8",
    )
    # Mutate params.yaml after plan_review (still formats to 0.05 under fmt=.2f!).
    params_path.write_text("alpha: 0.054\n", encoding="utf-8")
    plan_after = cl.plan_review(ledger_r28, repo, analysis_dir="analysis/qc")
    assert plan_after["full_snapshot_hash"] != plan_before["full_snapshot_hash"]
    ing_stale = cl.ingest_review(
        ledger_r28, rev_path, repo, clear_claims=["C1"], is_full_review=True
    )
    assert "C1" not in ing_stale["cleared_claims"], ing_stale
    assert ledger_r28.claims[0].cleared_hash is None

    # Re-review at the updated snapshot clears cleanly!
    rev_path.write_text(
        rev_path.read_text(encoding="utf-8").replace(
            plan_before["full_snapshot_hash"], plan_after["full_snapshot_hash"]
        ),
        encoding="utf-8",
    )
    ing_fresh = cl.ingest_review(
        ledger_r28, rev_path, repo, clear_claims=["C1"], is_full_review=True
    )
    assert "C1" in ing_fresh["cleared_claims"], ing_fresh
    assert ing_fresh["clear_skipped"] == [], ing_fresh


# ---------------------------------------------------------------------------
# DVC directory-level (.dir) input verification tests
# ---------------------------------------------------------------------------


def _make_dvc_dir_manifest(entries: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    """Serialize a DVC .dir JSON manifest from ``[(relpath, content_bytes), ...]``."""
    payload = sorted(
        [{"md5": hashlib.md5(data).hexdigest(), "relpath": rel} for rel, data in entries],
        key=lambda e: e["relpath"],
    )
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return raw, f"{hashlib.md5(raw).hexdigest()}.dir"


def _make_dvc_dir_input_record(
    dir_rel: str,
    entries: list[tuple[str, bytes]],
    *,
    member_status: str = "matches-run",
    dirty_sha256: str | None = None,
) -> tuple[dict[str, Any], bytes, str]:
    raw_manifest, dir_md5 = _make_dvc_dir_manifest(entries)
    members: list[dict[str, Any]] = []
    for sub_rel, data in sorted(entries, key=lambda kv: kv[0]):
        m_md5 = hashlib.md5(data).hexdigest()
        m_sha = hashlib.sha256(data).hexdigest()
        if member_status == "matches-run":
            rec_sha: str | None = m_sha
            rec_size: int | None = len(data)
        elif member_status == "changed-since-run":
            rec_sha = dirty_sha256 or hashlib.sha256(b"dirty-at-export\n").hexdigest()
            rec_size = len(b"dirty-at-export\n")
        else:
            rec_sha = None
            rec_size = None
        m_rec: dict[str, Any] = {
            "path": f"{dir_rel}/{sub_rel}",
            "sha256": rec_sha,
            "size_bytes": rec_size,
            "hash_status": member_status,
            "tool_hash": {"md5": m_md5},
        }
        if member_status != "matches-run":
            m_rec["tool_hash_comparable"] = True
        members.append(m_rec)
    rec: dict[str, Any] = {
        "path": dir_rel,
        "sha256": None,
        "size_bytes": None,
        "hash_status": "directory",
        "tool_hash": {"md5": dir_md5},
        "members": members,
    }
    return rec, raw_manifest, dir_md5


def test_dvc_dir_input_verified_end_to_end_and_with_params(repo: Path) -> None:
    """End-to-end real DVC export of a `.dir` input verifies cleanly in all 3 modes."""
    a_bytes = b"id,val\n1,10\n"
    b_bytes = b"id,val\n2,20\n"
    out_bytes = b"metric\n30\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/sub/b.csv", b_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/summary.csv", out_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/params.yaml", "model:\n  alpha: 0.05\n")

    _raw_manifest, dir_md5 = _make_dvc_dir_manifest([
        ("a.csv", a_bytes),
        ("sub/b.csv", b_bytes),
    ])
    out_md5 = hashlib.md5(out_bytes).hexdigest()

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    params:\n"
            "      - model.alpha\n"
            "    outs:\n"
            "      - outputs/summary.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {dir_md5}\n"
            f"        size: {len(a_bytes) + len(b_bytes)}\n"
            "        nfiles: 2\n"
            "    params:\n"
            "      params.yaml:\n"
            "        model.alpha: 0.05\n"
            "    outs:\n"
            "      - path: outputs/summary.csv\n"
            "        hash: md5\n"
            f"        md5: {out_md5}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )

    exp = eds.export(repo, "dvc")
    assert exp, exp
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="DVC dir input", tables=["analysis/ef/outputs/summary.csv"])]
    )
    for mode in cpv.PROVENANCE_MODES:
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        c1 = res["claims"]["C1"]
        assert c1["status"] == "verified", (mode, c1)
        assert c1["contradictions"] == [], (mode, c1)
        assert c1["unverified"] == [], (mode, c1)


def test_dvc_dir_input_empty_and_restored_member_verified(repo: Path) -> None:
    """Empty DVC `.dir` with valid `md5(b'[]')` and restored cached-dir member both verify."""
    # 1. Empty directory matching md5(b"[]").dir
    (repo / "analysis" / "ef" / "data" / "empty_dir").mkdir(parents=True, exist_ok=True)
    write_file(repo, "analysis/ef/outputs/empty_out.csv", "k\n0\n")
    empty_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/empty_dir", [])

    # 2. Member exported as `changed-since-run` (comparable=True) then restored to exact run bytes
    a_bytes = b"x\n42\n"
    write_file(repo, "analysis/ef/data/restored/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/restored_out.csv", "y\n42\n")
    restored_inp, _, _ = _make_dvc_dir_input_record(
        "analysis/ef/data/restored", [("a.csv", a_bytes)], member_status="changed-since-run"
    )

    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:empty_stage",
                inputs=[empty_inp],
                outputs=[make_declared_file("analysis/ef/outputs/empty_out.csv", "k\n0\n", "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:restored_stage",
                inputs=[restored_inp],
                outputs=[make_declared_file("analysis/ef/outputs/restored_out.csv", "y\n42\n", "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C_EMPTY", title="Empty dir", tables=["analysis/ef/outputs/empty_out.csv"]),
            cl.Claim(id="C_RESTORE", title="Restored dir", tables=["analysis/ef/outputs/restored_out.csv"]),
        ]
    )
    for mode in cpv.PROVENANCE_MODES:
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        assert res["claims"]["C_EMPTY"]["status"] == "verified", (mode, res["claims"]["C_EMPTY"])
        assert res["claims"]["C_RESTORE"]["status"] == "verified", (mode, res["claims"]["C_RESTORE"])


def test_dvc_dir_input_drift_cases_emit_contradiction(repo: Path) -> None:
    """Modified member, extra file, deleted member, member replaced by dir, and deleted dir all drift."""
    a_bytes = b"a\n1\n"
    b_bytes = b"b\n2\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/sub/b.csv", b_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", "z\n3\n")

    dir_inp, _, _ = _make_dvc_dir_input_record(
        "analysis/ef/data/batch", [("a.csv", a_bytes), ("sub/b.csv", b_bytes)]
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:run",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n3\n", "matches-run")],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Dir drift", tables=["analysis/ef/outputs/out.csv"])]
    )

    def _assert_drifted() -> None:
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
        c1 = res["claims"]["C1"]
        assert c1["status"] == "contradiction", c1
        assert any(c["code"] == "declared_input_drifted" for c in c1["contradictions"]), c1

    # Baseline clean -> verified
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # 1. Modify member bytes on disk
    write_file(repo, "analysis/ef/data/batch/a.csv", "a\n999\n")
    _assert_drifted()
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))

    # 2. Add an extra untracked file inside the directory
    extra = repo / "analysis" / "ef" / "data" / "batch" / "sub" / "extra.csv"
    extra.write_text("x\n0\n", encoding="utf-8")
    _assert_drifted()
    extra.unlink()

    # 3. Delete one member file
    b_path = repo / "analysis" / "ef" / "data" / "batch" / "sub" / "b.csv"
    b_path.unlink()
    _assert_drifted()

    # 4. Replace deleted member file with a subdirectory of the same name
    b_path.mkdir()
    _assert_drifted()
    b_path.rmdir()
    write_file(repo, "analysis/ef/data/batch/sub/b.csv", b_bytes.decode("utf-8"))

    # 5. Delete the entire directory
    import shutil

    shutil.rmtree(repo / "analysis" / "ef" / "data" / "batch")
    _assert_drifted()


def test_dvc_dir_input_fail_closed_cases_degrade_to_unverified(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing/forged/escaping/duplicate/symlinked/irregular/oversized/non-DVC cases fail closed."""
    a_bytes = b"a\n1\n"
    b_bytes = b"b\n2\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/b.csv", b_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", "z\n3\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Dir fail-closed", tables=["analysis/ef/outputs/out.csv"])]
    )

    def _write_step(inp: dict[str, Any], *, tool: str = "dvc") -> None:
        wf = "analysis/ef/dvc.yaml" if tool == "dvc" else "analysis/ef/Snakefile"
        # Clean previous records across tools so only the active test step exists.
        ds_dir = repo / ".living" / "log" / "declared-steps"
        if ds_dir.exists():
            import shutil

            shutil.rmtree(ds_dir)
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id=f"{tool}:{wf}:run",
                    inputs=[inp],
                    outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n3\n", "matches-run")],
                )
            ],
            tool=tool,
            source=wf,
        )

    valid_inp, _, _ = _make_dvc_dir_input_record(
        "analysis/ef/data/batch", [("a.csv", a_bytes), ("b.csv", b_bytes)]
    )

    # 1. members is None
    inp_none = dict(valid_inp, members=None)
    _write_step(inp_none)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 2. Tampered members whose MD5 manifest does NOT match `.dir` tool_hash
    inp_tampered = dict(valid_inp, members=[valid_inp["members"][0]])  # truncated!
    _write_step(inp_tampered)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 3. Non-DVC (Snakemake) step with `.dir` + `members` stays unverified
    _write_step(valid_inp, tool="snakemake")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 4. Member path escaping outside directory (`../escape.csv`)
    esc_m = dict(valid_inp["members"][0], path="analysis/ef/data/batch/../escape.csv")
    _write_step(dict(valid_inp, members=[esc_m]))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 5. Duplicate member paths
    dup_m = [dict(valid_inp["members"][0]), dict(valid_inp["members"][0])]
    _write_step(dict(valid_inp, members=dup_m))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 6. Member with `hash_status == "at-export"`
    ae_members = [dict(valid_inp["members"][0], hash_status="at-export"), valid_inp["members"][1]]
    _write_step(dict(valid_inp, members=ae_members))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # Restore valid step for filesystem-level fail-closed tests.
    _write_step(valid_inp)
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # 7. Exceeding `_MAX_DIR_MEMBERS` (both exported members and live walk)
    monkeypatch.setattr(eds, "_MAX_DIR_MEMBERS", 1)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")
    monkeypatch.setattr(eds, "_MAX_DIR_MEMBERS", 2)
    # Add a 3rd file on disk while exported has 2 -> live walk hits cap -> unverified (not crash/hang)
    extra_c = repo / "analysis" / "ef" / "data" / "batch" / "c.csv"
    extra_c.write_text("c\n3\n", encoding="utf-8")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")
    extra_c.unlink()
    monkeypatch.undo()

    # 8. Symlink inside the directory
    sym_inside = repo / "analysis" / "ef" / "data" / "batch" / "link.csv"
    sym_inside.symlink_to(repo / "analysis" / "ef" / "data" / "batch" / "a.csv")
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")
    sym_inside.unlink()

    # 9. FIFO (named pipe) inside the directory (must NOT block!)
    if hasattr(os, "mkfifo"):
        fifo_path = repo / "analysis" / "ef" / "data" / "batch" / "pipe"
        os.mkfifo(fifo_path)
        try:
            _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")
        finally:
            fifo_path.unlink()

    # 10. Symlinked directory itself
    real_target = repo / "analysis" / "ef" / "data" / "batch_real"
    (repo / "analysis" / "ef" / "data" / "batch").rename(real_target)
    (repo / "analysis" / "ef" / "data" / "batch").symlink_to(real_target)
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_dvc_dir_input_upstream_member_producer_drift_propagates(repo: Path) -> None:
    """When an upstream step produces a file inside a verified DVC `.dir` input, upstream drift still blocks."""
    raw_bytes = b"raw\n1\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    dir_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_bytes)])
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"), "matches-run")],
                outputs=[make_declared_file("analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Chained dir input", tables=["analysis/ef/outputs/final.csv"])]
    )
    # Clean chain -> verified
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Mutate raw.csv upstream of prep -> summarize MUST detect declared_upstream_input_drifted!
    write_file(repo, "analysis/ef/data/raw.csv", "raw\n999\n")
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1["contradictions"]), c1

    # 3-hop chain: hop 3 (`raw.csv` -> `prep` -> `batch/a.csv`) -> hop 2 (`batch/` .dir -> `summarize` -> `mid.csv`)
    # -> hop 1 (`mid.csv` -> `report` -> `final2.csv`) also propagates hop-3 drift cleanly!
    write_file(repo, "analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final2.csv", "done\n1\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"), "matches-run")],
                outputs=[make_declared_file("analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:report",
                inputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/final2.csv", "done\n1\n", "matches-run")],
            ),
        ],
    )
    ledger3 = cl.ClaimLedger(
        claims=[cl.Claim(id="C3", title="3-hop dir input", tables=["analysis/ef/outputs/final2.csv"])]
    )
    assert cpv.verify_ledger_provenance(ledger3, repo, default_mode="strict")["claims"]["C3"]["status"] == "verified"
    write_file(repo, "analysis/ef/data/raw.csv", "raw\nDRIFT3\n")
    res3 = cpv.verify_ledger_provenance(ledger3, repo, default_mode="no-contradictions")
    assert res3["claims"]["C3"]["status"] == "contradiction", res3["claims"]["C3"]
    assert any(
        c["code"] == "declared_upstream_input_drifted" for c in res3["claims"]["C3"]["contradictions"]
    ), res3["claims"]["C3"]


def test_dvc_dir_input_forged_members_cannot_emit_false_upstream_contradiction(repo: Path) -> None:
    """[R1-P1-1] Unverified/forged `members` failing `.dir` MD5 must NOT trigger upstream contradictions."""
    raw_bytes = b"raw\n1\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", "raw\nDRIFTED\n")
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    forged_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_bytes)])
    # Tamper `.dir` tool_hash so manifest self-check fails!
    forged_inp["tool_hash"] = {"md5": ("0" * 32) + ".dir"}

    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"), "matches-run")],
                outputs=[make_declared_file("analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[forged_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Forged members", tables=["analysis/ef/outputs/final.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_dvc_dir_input_restored_cached_export_with_upstream_producer_and_dvc_lock(repo: Path) -> None:
    """[R1-P1-2] Real `.dvc/cache` export with dirty `changed-since-run` member verifies once restored."""
    raw_bytes = b"raw\n1\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"))
    # Temporarily dirty `a.csv` at export time while `.dvc/cache/.../*.dir` holds the true run manifest!
    write_file(repo, "analysis/ef/data/batch/a.csv", "a\nDIRTY_TEMP\n")
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    raw_manifest, dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])
    digest = dir_md5[:-4]
    cache_file = repo / ".dvc" / "cache" / "files" / "md5" / digest[:2] / f"{digest[2:]}.dir"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(raw_manifest)

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/a.csv\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_bytes).hexdigest()}\n"
            f"        size: {len(raw_bytes)}\n"
            "    outs:\n"
            "      - path: data/batch/a.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(a_bytes).hexdigest()}\n"
            f"        size: {len(a_bytes)}\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {dir_md5}\n"
            f"        size: {len(a_bytes)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )

    eds.export(repo, "dvc")
    # Simulate `prep` having been exported when `a.csv` was clean (`matches-run`, `SHA_V1`),
    # while `summarize` recorded `a.csv` as `changed-since-run` with dirty export-time `sha256`
    # (e.g., two separate workflow files or partial export before restoring `a.csv`).
    rec_path = repo / eds.record_path("dvc", "analysis/ef/dvc.yaml")
    doc = json.loads(rec_path.read_text(encoding="utf-8"))
    for st in doc["steps"]:
        if st["step"] == "prep":
            st["outputs"][0]["hash_status"] = "matches-run"
            st["outputs"][0]["sha256"] = hashlib.sha256(a_bytes).hexdigest()
            st["outputs"][0].pop("drift_reason", None)
    rec_path.write_text(json.dumps(doc), encoding="utf-8")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Restored cache dir", tables=["analysis/ef/outputs/final.csv"])]
    )
    # While dirty on disk -> contradiction (declared_input_drifted)!
    res_dirty = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_dirty["claims"]["C1"]["status"] == "contradiction", res_dirty["claims"]["C1"]
    assert any(
        c["code"] == "declared_input_drifted" for c in res_dirty["claims"]["C1"]["contradictions"]
    ), res_dirty["claims"]["C1"]

    # Restore exact run bytes on disk (without re-exporting) -> MUST verify cleanly in all 3 modes!
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    for mode in cpv.PROVENANCE_MODES:
        res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        assert res_ok["claims"]["C1"]["status"] == "verified", (mode, res_ok["claims"]["C1"])


def test_dvc_dir_input_edge_cases_hardening(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Covers P3-1/P3-2/P3-3: tool_hash_comparable=False, mismatched sha256, non-ASCII, wdir,
    _reverify member-as-dir, symlinked subdir, regular-file dir replacement, depth/subdir caps, 3-hop."""
    # 1. Non-ASCII filename + wdir + zero-params dvc.lock -> verified!
    na_bytes = b"val\n7\n"
    out_bytes = b"res\n7\n"
    write_file(repo, "analysis/ef/sub/inputs/café.csv", na_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/sub/out.csv", out_bytes.decode("utf-8"))
    _, dir_md5 = _make_dvc_dir_manifest([("café.csv", na_bytes)])
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  run:\n"
            "    wdir: sub\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - inputs\n"
            "    outs:\n"
            "      - out.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  run:\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - path: inputs\n"
            "        hash: md5\n"
            f"        md5: {dir_md5}\n"
            f"        size: {len(na_bytes)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: out.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    eds.export(repo, "dvc")
    ledger_na = cl.ClaimLedger(
        claims=[cl.Claim(id="C_NA", title="Non-ASCII wdir", tables=["analysis/ef/sub/out.csv"])]
    )
    assert cpv.verify_ledger_provenance(ledger_na, repo, default_mode="strict")["claims"]["C_NA"]["status"] == "verified"

    # 2. tool_hash_comparable=False on dir record or member fails closed -> unverified
    rec_path = repo / eds.record_path("dvc", "analysis/ef/dvc.yaml")
    doc = json.loads(rec_path.read_text(encoding="utf-8"))
    orig_step = json.loads(json.dumps(doc["steps"][0]))
    doc["steps"][0]["inputs"][0]["tool_hash_comparable"] = False
    rec_path.write_text(json.dumps(doc), encoding="utf-8")
    _assert_unverified_three_modes(ledger_na, repo, "C_NA", "declared_input_unverified")

    # 3. `matches-run` member with matching MD5 but forged mismatched sha256 -> drifted!
    doc["steps"][0] = json.loads(json.dumps(orig_step))
    doc["steps"][0]["inputs"][0]["members"][0]["sha256"] = "f" * 64
    rec_path.write_text(json.dumps(doc), encoding="utf-8")
    res_bad_sha = cpv.verify_ledger_provenance(ledger_na, repo, default_mode="no-contradictions")
    assert res_bad_sha["claims"]["C_NA"]["status"] == "contradiction", res_bad_sha["claims"]["C_NA"]
    assert any(
        c["code"] == "declared_input_drifted" for c in res_bad_sha["claims"]["C_NA"]["contradictions"]
    )

    # 4. `_reverify` when member was temporarily replaced by a directory then restored -> drifted then verified!
    doc["steps"][0] = json.loads(json.dumps(orig_step))
    member_p = repo / "analysis" / "ef" / "sub" / "inputs" / "café.csv"
    member_p.unlink()
    member_p.mkdir()
    rev_step = eds._reverify(eds.Hasher(repo, None), doc["steps"][0])
    assert rev_step["inputs"][0]["members"][0]["hash_status"] == "directory"
    doc["steps"][0] = rev_step
    rec_path.write_text(json.dumps(doc), encoding="utf-8")
    res_dir_rep = cpv.verify_ledger_provenance(ledger_na, repo, default_mode="no-contradictions")
    assert res_dir_rep["claims"]["C_NA"]["status"] == "contradiction", res_dir_rep["claims"]["C_NA"]
    member_p.rmdir()
    write_file(repo, "analysis/ef/sub/inputs/café.csv", na_bytes.decode("utf-8"))
    assert cpv.verify_ledger_provenance(ledger_na, repo, default_mode="strict")["claims"]["C_NA"]["status"] == "verified"

    # 5. Symlinked subdirectory inside `.dir` -> unverified
    sym_sub = repo / "analysis" / "ef" / "sub" / "inputs" / "symdir"
    sym_sub.symlink_to(repo / "analysis" / "ef")
    _assert_unverified_three_modes(ledger_na, repo, "C_NA", "declared_input_unverified")
    sym_sub.unlink()

    # 6. `dirs_queued > _MAX_DIR_MEMBERS` -> unverified
    (repo / "analysis" / "ef" / "sub" / "inputs" / "d1").mkdir()
    (repo / "analysis" / "ef" / "sub" / "inputs" / "d2").mkdir()
    monkeypatch.setattr(eds, "_MAX_DIR_MEMBERS", 2)
    _assert_unverified_three_modes(ledger_na, repo, "C_NA", "declared_input_unverified")
    monkeypatch.undo()
    (repo / "analysis" / "ef" / "sub" / "inputs" / "d1").rmdir()
    (repo / "analysis" / "ef" / "sub" / "inputs" / "d2").rmdir()

    # 7. `directory-too-deep` (`MAX_WALK_DEPTH`) -> unverified
    deep = repo / "analysis" / "ef" / "sub" / "inputs" / "a" / "b" / "c"
    deep.mkdir(parents=True)
    monkeypatch.setattr(cpv.claim_declared_dag, "MAX_WALK_DEPTH", 2)
    _assert_unverified_three_modes(ledger_na, repo, "C_NA", "declared_input_unverified")
    monkeypatch.undo()
    import shutil

    shutil.rmtree(repo / "analysis" / "ef" / "sub" / "inputs" / "a")

    # 8. Directory replaced by a regular file -> unverified (`not-a-directory`)
    shutil.rmtree(repo / "analysis" / "ef" / "sub" / "inputs")
    write_file(repo, "analysis/ef/sub/inputs", "not a dir\n")
    _assert_unverified_three_modes(ledger_na, repo, "C_NA", "declared_input_unverified")


def test_r2_p1_1_restored_dir_member_unmodified_export_no_false_handoff(repo: Path) -> None:
    """[R2-P1-1] Unmodified `eds.export()` when both producer and `.dir` consumer saw dirty bytes
    must verify cleanly (no false `declared_chain_handoff_mismatch`) once disk bytes are restored."""
    raw_bytes = b"raw\n1\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", "a\nDIRTY_AT_EXPORT\n")
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    raw_manifest, dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])
    digest = dir_md5[:-4]
    cache_file = repo / ".dvc" / "cache" / "files" / "md5" / digest[:2] / f"{digest[2:]}.dir"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(raw_manifest)

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/a.csv\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_bytes).hexdigest()}\n"
            f"        size: {len(raw_bytes)}\n"
            "    outs:\n"
            "      - path: data/batch/a.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(a_bytes).hexdigest()}\n"
            f"        size: {len(a_bytes)}\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {dir_md5}\n"
            f"        size: {len(a_bytes)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )

    # Unmodified export while `a.csv` is dirty: BOTH `prep.outs[0]` and `summarize.inputs[0].members[0]`
    # record `hash_status: "changed-since-run"` with the dirty export-time `sha256`!
    eds.export(repo, "dvc")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Unmodified restore", tables=["analysis/ef/outputs/final.csv"])]
    )
    res_dirty = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_dirty["claims"]["C1"]["status"] == "contradiction", res_dirty["claims"]["C1"]

    # Restore exact run bytes -> MUST verify in all 3 modes!
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    for mode in cpv.PROVENANCE_MODES:
        res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        assert res_ok["claims"]["C1"]["status"] == "verified", (mode, res_ok["claims"]["C1"])


def test_r2_p1_2_two_dir_swap_during_claim_verification_rejected(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R2-P1-2] Mutating directory 1 while directory 2 is verified in the same claim MUST be caught."""
    a_bytes = b"a\n1\n"
    b_bytes = b"b\n2\n"
    write_file(repo, "analysis/ef/data/dir1/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/dir2/b.csv", b_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", "z\n3\n")

    d1_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/dir1", [("a.csv", a_bytes)])
    d2_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/dir2", [("b.csv", b_bytes)])
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:combine",
                inputs=[d1_inp, d2_inp],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n3\n", "matches-run")],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Two dir swap", tables=["analysis/ef/outputs/out.csv"])]
    )

    orig_verify_dir = cpv._verify_dvc_dir_input
    mutated = {"done": False}

    def _racy_verify(inp: dict[str, Any], repo_root: Path, hash_cache: Any) -> Any:
        res = orig_verify_dir(inp, repo_root, hash_cache)
        if inp.get("path") == "analysis/ef/data/dir2" and not mutated["done"]:
            mutated["done"] = True
            # Concurrently add an untracked file into `dir1` AFTER `dir1` was verified!
            (repo_root / "analysis" / "ef" / "data" / "dir1" / "sneaky.csv").write_text(
                "x\n99\n", encoding="utf-8"
            )
        return res

    monkeypatch.setattr(cpv, "_verify_dvc_dir_input", _racy_verify)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "source_changed_during_verification" for c in c1["contradictions"]), c1


def test_r2_p2_3_whitespace_padded_dir_or_member_path_fails_closed(repo: Path) -> None:
    """[R2-P2-3] Leading/trailing whitespace in exported dir or member paths must NOT normalize silently."""
    a_bytes = b"a\n1\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", "z\n1\n")
    valid_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_bytes)])
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Whitespace path", tables=["analysis/ef/outputs/out.csv"])]
    )

    # 1. Trailing space on directory path (and matching member path)
    ws_dir = dict(valid_inp, path="analysis/ef/data/batch ")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:run",
                inputs=[ws_dir],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n1\n", "matches-run")],
            )
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 2. Trailing space on member path
    ws_member = dict(
        valid_inp,
        members=[dict(valid_inp["members"][0], path="analysis/ef/data/batch/a.csv ")],
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:run",
                inputs=[ws_member],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n1\n", "matches-run")],
            )
        ],
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r2_p2_4_case_and_unicode_alias_on_apfs_and_collision_fail_closed(repo: Path) -> None:
    """[R2-P2-4] Case/NFD aliases on case-insensitive FS verify via inode identity; collisions fail closed."""
    import unicodedata

    a_bytes = b"val\n7\n"
    write_file(repo, "analysis/ef/outputs/out.csv", "res\n7\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Alias dir", tables=["analysis/ef/outputs/out.csv"])]
    )

    # Detect whether this filesystem aliases case (`CAFÉ.csv` == `café.csv`) or NFD (`cafe\u0301.csv`).
    batch_dir = repo / "analysis" / "ef" / "data" / "batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    disk_upper = batch_dir / "CAFÉ.csv"
    disk_upper.write_bytes(a_bytes)
    nfc_lower = batch_dir / unicodedata.normalize("NFC", "café.csv")
    is_case_alias_fs = nfc_lower.exists() and os.path.samefile(disk_upper, nfc_lower)

    if is_case_alias_fs:
        # 1. Exported NFC lowercase `café.csv`, on-disk `CAFÉ.csv` -> MUST verify cleanly!
        alias_inp, _, _ = _make_dvc_dir_input_record(
            "analysis/ef/data/batch", [(unicodedata.normalize("NFC", "café.csv"), a_bytes)]
        )
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id="dvc:analysis/ef/dvc.yaml:run",
                    inputs=[alias_inp],
                    outputs=[make_declared_file("analysis/ef/outputs/out.csv", "res\n7\n", "matches-run")],
                )
            ],
        )
        for mode in cpv.PROVENANCE_MODES:
            res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
            assert res["claims"]["C1"]["status"] == "verified", (mode, res["claims"]["C1"])

        # 2. Collision: exported manifest names BOTH `café.csv` and `CAFÉ.csv`, while disk has 1 file -> unverified!
        coll_inp, _, _ = _make_dvc_dir_input_record(
            "analysis/ef/data/batch",
            [
                (unicodedata.normalize("NFC", "café.csv"), a_bytes),
                ("CAFÉ.csv", a_bytes),
            ],
        )
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id="dvc:analysis/ef/dvc.yaml:run",
                    inputs=[coll_inp],
                    outputs=[make_declared_file("analysis/ef/outputs/out.csv", "res\n7\n", "matches-run")],
                )
            ],
        )
        _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 3. DVC hardlinked identical files (`a.csv` and `b.csv` sharing an inode) -> still verified!
    disk_upper.unlink()
    p_a = batch_dir / "a.csv"
    p_b = batch_dir / "b.csv"
    p_a.write_bytes(a_bytes)
    os.link(p_a, p_b)
    hl_inp, _, _ = _make_dvc_dir_input_record(
        "analysis/ef/data/batch", [("a.csv", a_bytes), ("b.csv", a_bytes)]
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:run",
                inputs=[hl_inp],
                outputs=[make_declared_file("analysis/ef/outputs/out.csv", "res\n7\n", "matches-run")],
            )
        ],
    )
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"


def test_r2_p2_5_superseded_dvc_lock_dir_dep_degrades_to_unverified(repo: Path) -> None:
    """[R2-P2-5] When live `dvc.lock` moved to a newer `.dir` digest (both zero-params and tracked-params),
    stale export degrades to `unverified` instead of emitting false `declared_input_drifted`."""
    v1_bytes = b"x\n1\n"
    v2_bytes = b"x\n2\n"
    out_bytes = b"y\n10\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", v1_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/params.yaml", "alpha: 0.05\n")
    _, old_dir_md5 = _make_dvc_dir_manifest([("a.csv", v1_bytes)])
    _, new_dir_md5 = _make_dvc_dir_manifest([("a.csv", v2_bytes)])
    out_md5 = hashlib.md5(out_bytes).hexdigest()

    for with_params in (False, True):
        params_yaml_block = "    params:\n      - alpha\n" if with_params else ""
        params_lock_block = "    params:\n      params.yaml:\n        alpha: 0.05\n" if with_params else ""
        write_file(repo, "analysis/ef/data/batch/a.csv", v1_bytes.decode("utf-8"))
        write_file(
            repo,
            "analysis/ef/dvc.yaml",
            (
                "stages:\n"
                "  run:\n"
                "    cmd: python run.py\n"
                "    deps:\n"
                "      - data/batch\n"
                f"{params_yaml_block}"
                "    outs:\n"
                "      - outputs/out.csv\n"
            ),
        )
        lock_tpl = (
            "schema: '2.0'\n"
            "stages:\n"
            "  run:\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            "        md5: {dmd5}\n"
            "        size: {sz}\n"
            "        nfiles: 1\n"
            f"{params_lock_block}"
            "    outs:\n"
            "      - path: outputs/out.csv\n"
            "        hash: md5\n"
            f"        md5: {out_md5}\n"
            f"        size: {len(out_bytes)}\n"
        )
        write_file(repo, "analysis/ef/dvc.lock", lock_tpl.format(dmd5=old_dir_md5, sz=len(v1_bytes)))
        eds.export(repo, "dvc")

        ledger = cl.ClaimLedger(
            claims=[cl.Claim(id="C1", title="Superseded lock dir", tables=["analysis/ef/outputs/out.csv"])]
        )

        # Case A: disk mutates to v2 while `dvc.lock` STILL binds `old_dir_md5` -> contradiction!
        write_file(repo, "analysis/ef/data/batch/a.csv", v2_bytes.decode("utf-8"))
        res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
        assert res_drift["claims"]["C1"]["status"] == "contradiction", (with_params, res_drift["claims"]["C1"])
        assert any(
            c["code"] == "declared_input_drifted" for c in res_drift["claims"]["C1"]["contradictions"]
        ), (with_params, res_drift["claims"]["C1"])

        # Case B: `dvc.lock` updated to `new_dir_md5` (superseded run, not yet re-exported) -> unverified!
        write_file(repo, "analysis/ef/dvc.lock", lock_tpl.format(dmd5=new_dir_md5, sz=len(v2_bytes)))
        _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r2_p2_6_newline_in_dir_member_path_fails_closed(repo: Path) -> None:
    """[R2-P2-6] Embedded newline in a `.dir` member path must fail closed to `unverified`."""
    raw_bytes = b"raw\n1\n"
    m_bytes = b"m\n2\n"
    out_bytes = b"out\n3\n"
    write_file(repo, "analysis/ef/data/raw.csv", "raw\nDRIFTED\n")
    nl_file = repo / "analysis" / "ef" / "data" / "batch" / "a\nb.csv"
    nl_file.parent.mkdir(parents=True, exist_ok=True)
    nl_file.write_bytes(m_bytes)
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    dir_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a\nb.csv", m_bytes)])
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"), "matches-run")],
                outputs=[make_declared_file("analysis/ef/data/batch/a\nb.csv", m_bytes.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Newline member", tables=["analysis/ef/outputs/final.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r2_p2_7_malformed_upstream_dvc_lock_outs_bool_does_not_crash(repo: Path) -> None:
    """[R2-P2-7] Non-list `outs: true` in upstream `dvc.lock` must NOT raise TypeError."""
    raw_bytes = b"raw\n1\n"
    a_v1 = b"a\n1\n"
    a_v2 = b"a\n2\n"
    out_bytes = b"out\n3\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", a_v2.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        "stages:\n  prep:\n    cmd: python prep.py\n  summarize:\n    cmd: python sum.py\n",
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        "schema: '2.0'\nstages:\n  prep:\n    cmd: python prep.py\n    outs: true\n",
    )

    dir_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_v2)])
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"), "matches-run")],
                outputs=[
                    dict(
                        make_declared_file("analysis/ef/data/batch/a.csv", a_v1.decode("utf-8"), "matches-run"),
                        tool_hash={"md5": hashlib.md5(a_v1).hexdigest()},
                    )
                ],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Malformed lock outs", tables=["analysis/ef/outputs/final.csv"])]
    )
    # Must not crash; `_dvc_lock_binds_output_record` and `_dvc_lock_stage_lists_output` return False cleanly.
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] in ("unverified", "contradiction"), res["claims"]["C1"]
    assert cpv._dvc_lock_stage_lists_output(
        {"tool": "dvc", "workflow_file": "analysis/ef/dvc.yaml", "step": "prep"},
        "analysis/ef/data/batch/a.csv",
        repo,
        {},
    ) is False


def test_r2_p2_8_multi_output_producer_scales_linearly(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R2-P2-8] One upstream producer generating 50 `.dir` members is checked once with O(1) dir listings."""
    n_members = 50
    raw_bytes = b"raw\n1\n"
    out_bytes = b"out\n1\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    entries: list[tuple[str, bytes]] = []
    prep_lock_outs: list[str] = []
    prep_yaml_outs: list[str] = []
    for i in range(n_members):
        name = f"m_{i:02d}.csv"
        data = f"v\n{i}\n".encode("utf-8")
        write_file(repo, f"analysis/ef/data/batch/{name}", data.decode("utf-8"))
        entries.append((name, data))
        prep_yaml_outs.append(f"      - data/batch/{name}\n")
        prep_lock_outs.append(
            f"      - path: data/batch/{name}\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(data).hexdigest()}\n"
            f"        size: {len(data)}\n"
        )

    _, dir_md5 = _make_dvc_dir_manifest(entries)
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            + "".join(prep_yaml_outs)
            + "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_bytes).hexdigest()}\n"
            f"        size: {len(raw_bytes)}\n"
            "    outs:\n"
            + "".join(prep_lock_outs)
            + "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {dir_md5}\n"
            f"        size: {sum(len(d) for _, d in entries)}\n"
            f"        nfiles: {n_members}\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    eds.export(repo, "dvc")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="50-member producer", tables=["analysis/ef/outputs/final.csv"])]
    )

    batch_real = os.path.realpath(repo / "analysis" / "ef" / "data" / "batch")
    listdir_count = {"n": 0}
    orig_listdir = os.listdir

    def _counting_listdir(path: Any = ".") -> list[str]:
        if isinstance(path, (str, os.PathLike)) and os.path.realpath(path) == batch_real:
            listdir_count["n"] += 1
        return orig_listdir(path)

    prep_checks = {"n": 0}
    orig_check_inputs = cpv._check_declared_step_inputs

    def _counting_check(step_event_id: str, **kwargs: Any) -> Any:
        if step_event_id.endswith(":prep"):
            prep_checks["n"] += 1
        return orig_check_inputs(step_event_id, **kwargs)

    monkeypatch.setattr(os, "listdir", _counting_listdir)
    monkeypatch.setattr(cpv, "_check_declared_step_inputs", _counting_check)

    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert prep_checks["n"] == 1, f"expected prep checked once, got {prep_checks['n']}"
    assert listdir_count["n"] <= 5, f"expected O(1) listdir calls on batch dir, got {listdir_count['n']}"


def test_r2_p3_9_strict_tool_hash_comparable_and_recorded_validation(repo: Path) -> None:
    """[R2-P3-9] Non-bool `tool_hash_comparable` and malformed `recorded` must fail closed."""
    a_bytes = b"a\n1\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", "z\n1\n")
    valid_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_bytes)])
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Strict metadata", tables=["analysis/ef/outputs/out.csv"])]
    )

    def _check_unverified(inp: dict[str, Any]) -> None:
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id="dvc:analysis/ef/dvc.yaml:run",
                    inputs=[inp],
                    outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n1\n", "matches-run")],
                )
            ],
        )
        _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 1. String `"false"` on directory `tool_hash_comparable`
    _check_unverified(dict(valid_inp, tool_hash_comparable="false"))

    # 2. Integer `0` on member `tool_hash_comparable`
    _check_unverified(
        dict(valid_inp, members=[dict(valid_inp["members"][0], tool_hash_comparable=0)])
    )

    # 3. Malformed `recorded` on member even when `tool_hash_comparable=True`
    _check_unverified(
        dict(
            valid_inp,
            members=[
                dict(
                    valid_inp["members"][0],
                    hash_status="changed-since-run",
                    tool_hash_comparable=True,
                    recorded={"hash_status": "matches-run", "sha256": "not-a-sha256"},
                )
            ],
        )
    )


def test_r3_p1_3_live_dvc_lock_whitespace_dep_path_fails_closed(repo: Path) -> None:
    """[R3-P1-3] Live `dvc.lock` dep path with trailing whitespace (`'data/batch '`) must NOT
    normalize silently to `'data/batch'` (neither verifying in strict nor falsely attributing drift)."""
    v1_bytes = b"a\n1\n"
    v2_bytes = b"a\n2\n"
    out_bytes = b"z\n10\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", v1_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"))
    _, dir_md5 = _make_dvc_dir_manifest([("a.csv", v1_bytes)])
    out_md5 = hashlib.md5(out_bytes).hexdigest()

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  run:\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/out.csv\n"
        ),
    )
    lock_clean = (
        "schema: '2.0'\n"
        "stages:\n"
        "  run:\n"
        "    cmd: python run.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {dir_md5}\n"
        f"        size: {len(v1_bytes)}\n"
        "        nfiles: 1\n"
        "    outs:\n"
        "      - path: outputs/out.csv\n"
        "        hash: md5\n"
        f"        md5: {out_md5}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(repo, "analysis/ef/dvc.lock", lock_clean)
    eds.export(repo, "dvc")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Lock whitespace dep", tables=["analysis/ef/outputs/out.csv"])]
    )
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Mutate live `dvc.lock` dep path to `"data/batch "` (trailing space!).
    lock_ws = lock_clean.replace("path: data/batch\n", "path: 'data/batch '\n")
    write_file(repo, "analysis/ef/dvc.lock", lock_ws)
    # 1. Even with matching disk bytes, strict mode MUST NOT verify against `"data/batch "`!
    res_ws_clean = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ws_clean["claims"]["C1"]["status"] == "unverified", res_ws_clean["claims"]["C1"]

    # 2. When disk bytes change while live `dvc.lock` has `"data/batch "`, must degrade to `unverified`
    #    (NOT falsely bind `"data/batch "` to `"data/batch"` and emit `declared_input_drifted`)!
    write_file(repo, "analysis/ef/data/batch/a.csv", v2_bytes.decode("utf-8"))
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r3_p2_5_superseded_dir_export_does_not_emit_false_upstream_drift(repo: Path) -> None:
    """[R3-P2-5] When live `dvc.lock` moved `summarize`'s `.dir` dep to a newer digest, `_walk_upstream`
    must NOT expand the superseded export's old `.dir` members and emit false `declared_upstream_input_drifted`."""
    raw_v1 = b"raw\n1\n"
    raw_v2 = b"raw\n2\n"
    a_v1 = b"a\n10\n"
    a_v2 = b"a\n20\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", a_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    _, old_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_v1)])
    _, new_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_v2)])

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/a.csv\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_v1).hexdigest()}\n"
            f"        size: {len(raw_v1)}\n"
            "    outs:\n"
            "      - path: data/batch/a.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(a_v1).hexdigest()}\n"
            f"        size: {len(a_v1)}\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {old_dir_md5}\n"
            f"        size: {len(a_v1)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    eds.export(repo, "dvc")

    # Now update `raw.csv` -> v2, rename `prep`'s output (so old `prep` export looks drifted on `raw.csv`),
    # update `batch/a.csv` -> v2, and update live `dvc.lock` cleanly for a rerun (no re-export yet!).
    write_file(repo, "analysis/ef/data/raw.csv", raw_v2.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", a_v2.decode("utf-8"))
    write_file(repo, "analysis/ef/data/other_out.csv", a_v2.decode("utf-8"))
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_v2).hexdigest()}\n"
            f"        size: {len(raw_v2)}\n"
            "    outs:\n"
            "      - path: data/other_out.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(a_v2).hexdigest()}\n"
            f"        size: {len(a_v2)}\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {new_dir_md5}\n"
            f"        size: {len(a_v2)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Superseded dir + prep", tables=["analysis/ef/outputs/final.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r3_p2_4_apfs_alias_collision_with_producer_does_not_emit_false_handoff_contradiction(
    repo: Path,
) -> None:
    """[R3-P2-4] APFS alias collision (`a.csv` + `A.csv` with different digests) plus a clean producer
    for `a.csv` must return `unverified` (`directory-member-alias-collision`), NOT `declared_chain_handoff_mismatch`."""
    a_bytes = b"a\n1\n"
    a_other = b"a\n2\n"
    out_bytes = b"out\n9\n"
    batch_dir = repo / "analysis" / "ef" / "data" / "batch"
    batch_dir.mkdir(parents=True, exist_ok=True)
    p_lower = batch_dir / "a.csv"
    p_lower.write_bytes(a_bytes)
    p_upper = batch_dir / "A.csv"
    if not (p_upper.exists() and os.path.samefile(p_lower, p_upper)):
        pytest.skip("requires case-insensitive filesystem")

    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    # Exported `.dir` manifest lists BOTH `a.csv` (matching disk/producer) AND `A.csv` (different digest!).
    coll_inp, _, _ = _make_dvc_dir_input_record(
        "analysis/ef/data/batch", [("a.csv", a_bytes), ("A.csv", a_other)]
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=[],
                outputs=[make_declared_file("analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[coll_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Alias collision + producer", tables=["analysis/ef/outputs/final.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r3_p2_1_competing_producer_dirty_export_sha_does_not_mask_upstream_drift(repo: Path) -> None:
    """[R3-P2-1] A competing producer whose `changed-since-run` dirty export-time SHA happens to match
    the consumer must NOT create ambiguity that masks real drift in the actual matching producer."""
    raw_v1 = b"raw\n1\n"
    a_v1 = b"a\n10\n"
    stale_run_bytes = b"stale\n99\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", "raw\nDRIFTED\n")
    write_file(repo, "analysis/ef/data/batch/a.csv", a_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    dir_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_v1)])
    # `prep_stale` originally ran on `stale_run_bytes` (tool_hash MD5 != a_v1), but at export time
    # saw `a_v1` on disk, so its `changed-since-run` record carries dirty export-time `sha256 == sha256(a_v1)`!
    stale_out = {
        "path": "analysis/ef/data/batch/a.csv",
        "sha256": hashlib.sha256(a_v1).hexdigest(),
        "size_bytes": len(a_v1),
        "hash_status": "changed-since-run",
        "drift_reason": "hash-mismatch",
        "tool_hash": {"md5": hashlib.md5(stale_run_bytes).hexdigest()},
        "tool_hash_comparable": True,
    }
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep_real",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_v1.decode("utf-8"), "matches-run")],
                outputs=[make_declared_file("analysis/ef/data/batch/a.csv", a_v1.decode("utf-8"), "matches-run")],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep_stale",
                inputs=[],
                outputs=[stale_out],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Competing dirty producer", tables=["analysis/ef/outputs/final.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1["contradictions"]), c1


def test_r3_p2_8_superseded_multi_output_producer_scales_linearly(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R3-P2-8] Superseded multi-output producer (40 members, changed dep in live `dvc.lock`)
    inspects live stage ONCE so `_safe_repo_path` scales linearly (not quadratically)."""
    n_members = 40
    raw_v1 = b"raw\n1\n"
    raw_v2 = b"raw\n2\n"
    out_bytes = b"out\n1\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    entries: list[tuple[str, bytes]] = []
    prep_lock_outs: list[str] = []
    prep_yaml_outs: list[str] = []
    for i in range(n_members):
        name = f"m_{i:02d}.csv"
        data = f"v\n{i}\n".encode("utf-8")
        write_file(repo, f"analysis/ef/data/batch/{name}", data.decode("utf-8"))
        entries.append((name, data))
        prep_yaml_outs.append(f"      - data/batch/{name}\n")
        prep_lock_outs.append(
            f"      - path: data/batch/{name}\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(data).hexdigest()}\n"
            f"        size: {len(data)}\n"
        )

    _, dir_md5 = _make_dvc_dir_manifest(entries)
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            + "".join(prep_yaml_outs)
            + "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    lock_tpl = (
        "schema: '2.0'\n"
        "stages:\n"
        "  prep:\n"
        "    cmd: python prep.py\n"
        "    deps:\n"
        "      - path: data/raw.csv\n"
        "        hash: md5\n"
        "        md5: {raw_md5}\n"
        "        size: {raw_sz}\n"
        "    outs:\n"
        + "".join(prep_lock_outs)
        + "  summarize:\n"
        "    cmd: python summarize.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {dir_md5}\n"
        f"        size: {sum(len(d) for _, d in entries)}\n"
        f"        nfiles: {n_members}\n"
        "    outs:\n"
        "      - path: outputs/final.csv\n"
        "        hash: md5\n"
        f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        lock_tpl.format(raw_md5=hashlib.md5(raw_v1).hexdigest(), raw_sz=len(raw_v1)),
    )
    eds.export(repo, "dvc")

    # Supersede `prep` in live `dvc.lock` (changed `raw.csv` dep, matching new disk bytes!).
    write_file(repo, "analysis/ef/data/raw.csv", raw_v2.decode("utf-8"))
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        lock_tpl.format(raw_md5=hashlib.md5(raw_v2).hexdigest(), raw_sz=len(raw_v2)),
    )

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Superseded 40-out producer", tables=["analysis/ef/outputs/final.csv"])]
    )

    safe_calls = {"n": 0}
    orig_safe = cpv._safe_repo_path

    def _counting_safe(root_p: Path, base: str, raw: str) -> Any:
        safe_calls["n"] += 1
        return orig_safe(root_p, base, raw)

    monkeypatch.setattr(cpv, "_safe_repo_path", _counting_safe)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "unverified", res["claims"]["C1"]
    assert any(
        u["code"] == "declared_upstream_export_stale" for u in res["claims"]["C1"]["unverified"]
    ), res["claims"]["C1"]
    # Linear bound: O(n_members), definitely << n_members**2 (1600)!
    assert safe_calls["n"] <= 3 * n_members + 20, f"expected linear _safe_repo_path calls, got {safe_calls['n']}"


def test_r3_p3_9_explicit_null_metadata_fields_fail_closed(repo: Path) -> None:
    """[R3-P3-9] Explicit JSON `null` for `tool_hash_comparable` or `recorded` must fail closed."""
    a_bytes = b"a\n1\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", "z\n1\n")
    valid_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_bytes)])
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Explicit null metadata", tables=["analysis/ef/outputs/out.csv"])]
    )

    def _check_unverified(inp: dict[str, Any]) -> None:
        write_declared_record(
            repo,
            [
                make_declared_step(
                    step_id="dvc:analysis/ef/dvc.yaml:run",
                    inputs=[inp],
                    outputs=[make_declared_file("analysis/ef/outputs/out.csv", "z\n1\n", "matches-run")],
                )
            ],
        )
        _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")

    # 1. Explicit `null` on directory `tool_hash_comparable`
    _check_unverified(dict(valid_inp, tool_hash_comparable=None))

    # 2. Explicit `null` on member `tool_hash_comparable`
    _check_unverified(
        dict(valid_inp, members=[dict(valid_inp["members"][0], tool_hash_comparable=None)])
    )

    # 3. Explicit `null` on member `recorded`
    _check_unverified(
        dict(valid_inp, members=[dict(valid_inp["members"][0], recorded=None)])
    )


def test_r4_p1_1_live_dvc_lock_backslash_dep_path_fails_closed(repo: Path) -> None:
    """[R4-P1-1] Live `dvc.lock` dep path with backslash (`data\\batch`) must NOT verify against `data/batch`."""
    v1_bytes = b"a\n1\n"
    out_bytes = b"z\n10\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", v1_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"))
    _, dir_md5 = _make_dvc_dir_manifest([("a.csv", v1_bytes)])
    out_md5 = hashlib.md5(out_bytes).hexdigest()

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  run:\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/out.csv\n"
        ),
    )
    lock_clean = (
        "schema: '2.0'\n"
        "stages:\n"
        "  run:\n"
        "    cmd: python run.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {dir_md5}\n"
        f"        size: {len(v1_bytes)}\n"
        "        nfiles: 1\n"
        "    outs:\n"
        "      - path: outputs/out.csv\n"
        "        hash: md5\n"
        f"        md5: {out_md5}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(repo, "analysis/ef/dvc.lock", lock_clean)
    eds.export(repo, "dvc")

    # Mutate live `dvc.lock` dep path to `"data\\batch"` (Windows backslash on POSIX).
    lock_bs = lock_clean.replace("path: data/batch\n", 'path: "data\\\\batch"\n')
    write_file(repo, "analysis/ef/dvc.lock", lock_bs)
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Lock backslash dep", tables=["analysis/ef/outputs/out.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "unverified", res["claims"]["C1"]


def test_r4_p1_2_missing_dvc_step_or_workflow_file_fails_closed(repo: Path) -> None:
    """[R4-P1-2] Missing/null `step` or `workflow_file` on a DVC step with `.dir` input must fail closed."""
    a_bytes = b"a\n1\n"
    out_bytes = b"z\n1\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"))
    valid_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_bytes)])
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Missing DVC meta", tables=["analysis/ef/outputs/out.csv"])]
    )

    for bad_field in ("step", "workflow_file"):
        step = make_declared_step(
            step_id="dvc:analysis/ef/dvc.yaml:run",
            inputs=[valid_inp],
            outputs=[make_declared_file("analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"), "matches-run")],
        )
        step[bad_field] = None
        write_declared_record(repo, [step])
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
        assert res["claims"]["C1"]["status"] == "unverified", (bad_field, res["claims"]["C1"])


def test_r4_p2_3_live_producer_whitespace_dep_degrades_to_unverified(repo: Path) -> None:
    """[R4-P2-3] Live producer dep `'data/raw.csv '` in `_inspect_live_dvc_lock_stage` must fail closed
    to `unverified` instead of evaluating against `'data/raw.csv'` and emitting false upstream drift."""
    raw_v1 = b"raw\n1\n"
    raw_v2 = b"raw\n2\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    _, dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/a.csv\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    lock_base = (
        "schema: '2.0'\n"
        "stages:\n"
        "  prep:\n"
        "    cmd: python prep.py\n"
        "    deps:\n"
        "      - path: {raw_path}\n"
        "        hash: md5\n"
        "        md5: {raw_md5}\n"
        "        size: {raw_sz}\n"
        "    outs:\n"
        "      - path: data/batch/a.csv\n"
        "        hash: md5\n"
        f"        md5: {hashlib.md5(a_bytes).hexdigest()}\n"
        f"        size: {len(a_bytes)}\n"
        "  summarize:\n"
        "    cmd: python summarize.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {dir_md5}\n"
        f"        size: {len(a_bytes)}\n"
        "        nfiles: 1\n"
        "    outs:\n"
        "      - path: outputs/final.csv\n"
        "        hash: md5\n"
        f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        lock_base.format(raw_path="data/raw.csv", raw_md5=hashlib.md5(raw_v1).hexdigest(), raw_sz=len(raw_v1)),
    )
    eds.export(repo, "dvc")

    # Supersede `prep`'s live `dvc.lock` dep path with trailing space `'data/raw.csv '` and different md5
    # while `data/raw.csv` on disk has `raw_v1` (would falsely trigger `changed-on-disk` if stripped!).
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        lock_base.format(raw_path="'data/raw.csv '", raw_md5=hashlib.md5(raw_v2).hexdigest(), raw_sz=len(raw_v2)),
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Live whitespace dep", tables=["analysis/ef/outputs/final.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_upstream_export_stale")


def test_r4_p2_4_retired_member_producer_and_superseded_dir_producer_degrade_cleanly(repo: Path) -> None:
    """[R4-P2-4] (a) Retired member producer absent from live `dvc.lock` must NOT emit false
    `declared_upstream_input_drifted` while consumer `.dir` is unchanged; (b) superseded `.dir` input
    must also suppress upstream traversal of the original directory record itself."""
    raw_v1 = b"raw\n1\n"
    raw_v2 = b"raw\n2\n"
    a_v1 = b"a\n10\n"
    a_v2 = b"a\n20\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/a.csv", a_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    _, old_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_v1)])
    _, new_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_v2)])

    # Part A: Retired member producer (`prep` removed from live `dvc.lock`, `raw.csv` mutated,
    # while `summarize` + `data/batch/a.csv` remain unchanged and valid).
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/a.csv\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_v1).hexdigest()}\n"
            f"        size: {len(raw_v1)}\n"
            "    outs:\n"
            "      - path: data/batch/a.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(a_v1).hexdigest()}\n"
            f"        size: {len(a_v1)}\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {old_dir_md5}\n"
            f"        size: {len(a_v1)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    eds.export(repo, "dvc")

    # Retire `prep` from `dvc.yaml`/`dvc.lock` and edit old `raw.csv` (leaving `batch/a.csv` unchanged).
    write_file(repo, "analysis/ef/data/raw.csv", raw_v2.decode("utf-8"))
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {old_dir_md5}\n"
            f"        size: {len(a_v1)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Retired member producer", tables=["analysis/ef/outputs/final.csv"])]
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_upstream_export_stale")

    # Part B: Superseded `.dir` input whose original directory path `data/batch` was produced by
    # a directory-output stage `prep_dir` whose old `raw.csv` changed -> MUST degrade cleanly,
    # NOT walk `raw_inp` itself into `prep_dir` and emit `declared_upstream_input_drifted`!
    write_file(repo, "analysis/ef/data/batch/a.csv", a_v2.decode("utf-8"))
    dir_out_rec, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", [("a.csv", a_v1)])
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep_dir",
                inputs=[make_declared_file("analysis/ef/data/raw.csv", raw_v1.decode("utf-8"), "matches-run")],
                outputs=[dir_out_rec],
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_out_rec],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {new_dir_md5}\n"
            f"        size: {len(a_v2)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    _assert_unverified_three_modes(ledger, repo, "C1", "declared_input_unverified")


def test_r4_p2_5_superseded_stage_drift_annotations_scale_linearly(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R4-P2-5] Superseded producer with 40 outputs x 40 drifted deps must annotate stage-level
    drift ONCE (O(D)), not once per output (O(N*D))."""
    n = 40
    out_bytes = b"out\n1\n"
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    raw_yaml_deps: list[str] = []
    raw_lock_deps_v1: list[str] = []
    raw_lock_deps_v2: list[str] = []
    for i in range(n):
        r_v1 = f"r1\n{i}\n".encode("utf-8")
        r_v2 = f"r2\n{i}\n".encode("utf-8")
        write_file(repo, f"analysis/ef/data/raw/r_{i:02d}.csv", r_v1.decode("utf-8"))
        raw_yaml_deps.append(f"      - data/raw/r_{i:02d}.csv\n")
        raw_lock_deps_v1.append(
            f"      - path: data/raw/r_{i:02d}.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(r_v1).hexdigest()}\n"
            f"        size: {len(r_v1)}\n"
        )
        raw_lock_deps_v2.append(
            f"      - path: data/raw/r_{i:02d}.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(r_v2).hexdigest()}\n"
            f"        size: {len(r_v2)}\n"
        )

    entries: list[tuple[str, bytes]] = []
    prep_yaml_outs: list[str] = []
    prep_lock_outs: list[str] = []
    for i in range(n):
        name = f"m_{i:02d}.csv"
        data = f"m\n{i}\n".encode("utf-8")
        write_file(repo, f"analysis/ef/data/batch/{name}", data.decode("utf-8"))
        entries.append((name, data))
        prep_yaml_outs.append(f"      - data/batch/{name}\n")
        prep_lock_outs.append(
            f"      - path: data/batch/{name}\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(data).hexdigest()}\n"
            f"        size: {len(data)}\n"
        )

    _, dir_md5 = _make_dvc_dir_manifest(entries)
    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            + "".join(raw_yaml_deps)
            + "    outs:\n"
            + "".join(prep_yaml_outs)
            + "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    lock_head = "schema: '2.0'\nstages:\n  prep:\n    cmd: python prep.py\n    deps:\n"
    lock_mid = "    outs:\n" + "".join(prep_lock_outs) + (
        "  summarize:\n"
        "    cmd: python summarize.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {dir_md5}\n"
        f"        size: {sum(len(d) for _, d in entries)}\n"
        f"        nfiles: {n}\n"
        "    outs:\n"
        "      - path: outputs/final.csv\n"
        "        hash: md5\n"
        f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(repo, "analysis/ef/dvc.lock", lock_head + "".join(raw_lock_deps_v1) + lock_mid)
    eds.export(repo, "dvc")

    # Supersede live `dvc.lock` so all 40 deps expect v2 while disk holds v1 -> 40 drifted deps!
    write_file(repo, "analysis/ef/dvc.lock", lock_head + "".join(raw_lock_deps_v2) + lock_mid)
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="40x40 superseded drift", tables=["analysis/ef/outputs/final.csv"])]
    )

    # Count total items yielded across all `_inspect_live_dvc_lock_stage` calls (should be O(n), not O(n^2)!).
    returned_items = {"n": 0}
    orig_inspect = cpv._inspect_live_dvc_lock_stage

    def _counting_inspect(*args: Any, **kwargs: Any) -> Any:
        state, items, recs = orig_inspect(*args, **kwargs)
        returned_items["n"] += len(items)
        return state, items, recs

    monkeypatch.setattr(cpv, "_inspect_live_dvc_lock_stage", _counting_inspect)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1["contradictions"]), c1
    assert returned_items["n"] <= 2 * n, f"expected O(n) returned drift items, got {returned_items['n']}"


def test_r5_p1_1_live_dvc_lock_param_key_whitespace_or_backslash_fails_closed(repo: Path) -> None:
    """[R5-P1-1] Live `dvc.lock` param key `'params.yaml '` or `'sub\\\\params.yaml'` must fail closed."""
    a_bytes = b"a\n1\n"
    out_bytes = b"z\n10\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/sub/params.yaml", "alpha: 0.05\n")
    _, dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])
    out_md5 = hashlib.md5(out_bytes).hexdigest()

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  run:\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    params:\n"
            "      - sub/params.yaml:\n"
            "          - alpha\n"
            "    outs:\n"
            "      - outputs/out.csv\n"
        ),
    )
    lock_tpl = (
        "schema: '2.0'\n"
        "stages:\n"
        "  run:\n"
        "    cmd: python run.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {dir_md5}\n"
        f"        size: {len(a_bytes)}\n"
        "        nfiles: 1\n"
        "    params:\n"
        "      {pkey}:\n"
        "        alpha: 0.05\n"
        "    outs:\n"
        "      - path: outputs/out.csv\n"
        "        hash: md5\n"
        f"        md5: {out_md5}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(repo, "analysis/ef/dvc.lock", lock_tpl.format(pkey="sub/params.yaml"))
    eds.export(repo, "dvc")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Lock param key", tables=["analysis/ef/outputs/out.csv"])]
    )
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    for bad_pkey in ("'sub/params.yaml '", '"sub\\\\params.yaml"'):
        write_file(repo, "analysis/ef/dvc.lock", lock_tpl.format(pkey=bad_pkey))
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
        assert res["claims"]["C1"]["status"] == "unverified", (bad_pkey, res["claims"]["C1"])


def test_r5_p1_2_mismatched_workflow_file_vs_step_id_fails_closed(repo: Path) -> None:
    """[R5-P1-2] Mutated `workflow_file` disagreeing with `step_id` cannot bypass live `dvc.lock`."""
    v1_bytes = b"a\n1\n"
    v2_bytes = b"a\n2\n"
    out_bytes = b"z\n10\n"
    write_file(repo, "analysis/ef/data/batch/a.csv", v1_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/out.csv", out_bytes.decode("utf-8"))
    _, old_dir_md5 = _make_dvc_dir_manifest([("a.csv", v1_bytes)])
    _, new_dir_md5 = _make_dvc_dir_manifest([("a.csv", v2_bytes)])
    out_md5 = hashlib.md5(out_bytes).hexdigest()

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  run:\n"
            "    cmd: python run.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/out.csv\n"
        ),
    )
    lock_tpl = (
        "schema: '2.0'\n"
        "stages:\n"
        "  run:\n"
        "    cmd: python run.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        "        md5: {dmd5}\n"
        "        size: {sz}\n"
        "        nfiles: 1\n"
        "    outs:\n"
        "      - path: outputs/out.csv\n"
        "        hash: md5\n"
        f"        md5: {out_md5}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(repo, "analysis/ef/dvc.lock", lock_tpl.format(dmd5=old_dir_md5, sz=len(v1_bytes)))
    eds.export(repo, "dvc")

    # Point `workflow_file` at a nonexistent folder where `dvc.lock` is absent, while real `dvc.lock` moved!
    write_file(repo, "analysis/ef/dvc.lock", lock_tpl.format(dmd5=new_dir_md5, sz=len(v2_bytes)))
    rec_path = repo / eds.record_path("dvc", "analysis/ef/dvc.yaml")
    doc = json.loads(rec_path.read_text(encoding="utf-8"))
    doc["steps"][0]["workflow_file"] = "analysis/nonexistent/dvc.yaml"
    rec_path.write_text(json.dumps(doc), encoding="utf-8")

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Mismatched workflow_file", tables=["analysis/ef/outputs/out.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "unverified", res["claims"]["C1"]


def test_r5_p2_3_active_nested_dir_producer_drift_is_not_treated_as_retired(repo: Path) -> None:
    """[R5-P2-3] Active producer declaring directory output `data/batch/sub` (matched for member
    `data/batch/sub/a.csv`) whose raw input drifted must emit `contradiction`, NOT retired/unverified."""
    raw_v1 = b"raw\n1\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/sub/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    _, sub_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])
    _, batch_dir_md5 = _make_dvc_dir_manifest([("sub/a.csv", a_bytes)])

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/sub\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(raw_v1).hexdigest()}\n"
            f"        size: {len(raw_v1)}\n"
            "    outs:\n"
            "      - path: data/batch/sub\n"
            "        hash: md5\n"
            f"        md5: {sub_dir_md5}\n"
            f"        size: {len(a_bytes)}\n"
            "        nfiles: 1\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {batch_dir_md5}\n"
            f"        size: {len(a_bytes)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    eds.export(repo, "dvc")

    # Mutate `raw.csv` upstream of active nested directory producer `prep` -> MUST emit contradiction!
    write_file(repo, "analysis/ef/data/raw.csv", "raw\nDRIFTED\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Nested dir producer", tables=["analysis/ef/outputs/final.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1["contradictions"]), c1


def test_r5_p2_4_unchanged_lock_multi_output_producer_drift_scales_linearly(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R5-P2-4] Unchanged-lock multi-output producer with 40 outputs x 40 drifted inputs must
    emit/annotate its cached stage findings ONCE (O(D)), not once per output (O(N*D))."""
    n = 40
    out_bytes = b"out\n1\n"
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))

    raw_inputs: list[dict[str, Any]] = []
    for i in range(n):
        r_v1 = f"r1\n{i}\n"
        write_file(repo, f"analysis/ef/data/raw/r_{i:02d}.csv", f"r_drifted\n{i}\n")
        raw_inputs.append(make_declared_file(f"analysis/ef/data/raw/r_{i:02d}.csv", r_v1, "matches-run"))

    entries: list[tuple[str, bytes]] = []
    prep_outputs: list[dict[str, Any]] = []
    for i in range(n):
        name = f"m_{i:02d}.csv"
        data = f"m\n{i}\n".encode("utf-8")
        write_file(repo, f"analysis/ef/data/batch/{name}", data.decode("utf-8"))
        entries.append((name, data))
        prep_outputs.append(make_declared_file(f"analysis/ef/data/batch/{name}", data.decode("utf-8"), "matches-run"))

    dir_inp, _, _ = _make_dvc_dir_input_record("analysis/ef/data/batch", entries)
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:prep",
                inputs=raw_inputs,
                outputs=prep_outputs,
            ),
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:summarize",
                inputs=[dir_inp],
                outputs=[make_declared_file("analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"), "matches-run")],
            ),
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Unchanged 40x40 drift", tables=["analysis/ef/outputs/final.csv"])]
    )

    ann_calls = {"n": 0}
    orig_ann = cpv._annotate_declared_chain_item

    def _counting_ann(*args: Any, **kwargs: Any) -> Any:
        ann_calls["n"] += 1
        return orig_ann(*args, **kwargs)

    monkeypatch.setattr(cpv, "_annotate_declared_chain_item", _counting_ann)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1["contradictions"]), c1
    assert ann_calls["n"] <= 2 * n, f"expected O(n) annotations, got {ann_calls['n']}"


def test_r6_1_nested_dir_producer_with_drifted_dir_input_emits_contradiction(repo: Path) -> None:
    """[R6-1] Nested directory producer (`data/raw_dir` -> `data/batch/sub`) whose own `.dir`
    input drifted must check lock binding against its matched output `data/batch/sub` (not child
    `data/batch/sub/a.csv`) and emit `contradiction`, NOT `unverified`."""
    raw_v1 = b"raw\n1\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw_dir/r.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/sub/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    _, raw_dir_md5 = _make_dvc_dir_manifest([("r.csv", raw_v1)])
    _, sub_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])
    _, batch_dir_md5 = _make_dvc_dir_manifest([("sub/a.csv", a_bytes)])

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw_dir\n"
            "    outs:\n"
            "      - data/batch/sub\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        (
            "schema: '2.0'\n"
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - path: data/raw_dir\n"
            "        hash: md5\n"
            f"        md5: {raw_dir_md5}\n"
            f"        size: {len(raw_v1)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: data/batch/sub\n"
            "        hash: md5\n"
            f"        md5: {sub_dir_md5}\n"
            f"        size: {len(a_bytes)}\n"
            "        nfiles: 1\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - path: data/batch\n"
            "        hash: md5\n"
            f"        md5: {batch_dir_md5}\n"
            f"        size: {len(a_bytes)}\n"
            "        nfiles: 1\n"
            "    outs:\n"
            "      - path: outputs/final.csv\n"
            "        hash: md5\n"
            f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
            f"        size: {len(out_bytes)}\n"
        ),
    )
    eds.export(repo, "dvc")

    # Mutate `data/raw_dir/r.csv` without rerunning `prep` -> MUST emit contradiction!
    write_file(repo, "analysis/ef/data/raw_dir/r.csv", "raw\nDRIFTED\n")
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Nested dir producer with dir input", tables=["analysis/ef/outputs/final.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction", c1
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1["contradictions"]), c1


def test_r6_2_nested_dir_producer_clean_rerun_returns_unverified_not_contradiction(repo: Path) -> None:
    """[R6-2] Clean rerun of a nested directory producer (updated raw input + matching live
    `dvc.lock`, unchanged directory output) must degrade to `unverified` (`declared_upstream_export_stale`)
    rather than false `contradiction`; subsequent drift after the rerun still emits `contradiction`."""
    raw_v1 = b"raw\n1\n"
    raw_v2 = b"raw\n2\n"
    a_bytes = b"a\n10\n"
    out_bytes = b"out\n100\n"
    write_file(repo, "analysis/ef/data/raw.csv", raw_v1.decode("utf-8"))
    write_file(repo, "analysis/ef/data/batch/sub/a.csv", a_bytes.decode("utf-8"))
    write_file(repo, "analysis/ef/outputs/final.csv", out_bytes.decode("utf-8"))
    _, sub_dir_md5 = _make_dvc_dir_manifest([("a.csv", a_bytes)])
    _, batch_dir_md5 = _make_dvc_dir_manifest([("sub/a.csv", a_bytes)])

    write_file(
        repo,
        "analysis/ef/dvc.yaml",
        (
            "stages:\n"
            "  prep:\n"
            "    cmd: python prep.py\n"
            "    deps:\n"
            "      - data/raw.csv\n"
            "    outs:\n"
            "      - data/batch/sub\n"
            "  summarize:\n"
            "    cmd: python summarize.py\n"
            "    deps:\n"
            "      - data/batch\n"
            "    outs:\n"
            "      - outputs/final.csv\n"
        ),
    )
    lock_tpl = (
        "schema: '2.0'\n"
        "stages:\n"
        "  prep:\n"
        "    cmd: python prep.py\n"
        "    deps:\n"
        "      - path: data/raw.csv\n"
        "        hash: md5\n"
        "        md5: {raw_md5}\n"
        "        size: {raw_sz}\n"
        "    outs:\n"
        "      - path: data/batch/sub\n"
        "        hash: md5\n"
        f"        md5: {sub_dir_md5}\n"
        f"        size: {len(a_bytes)}\n"
        "        nfiles: 1\n"
        "  summarize:\n"
        "    cmd: python summarize.py\n"
        "    deps:\n"
        "      - path: data/batch\n"
        "        hash: md5\n"
        f"        md5: {batch_dir_md5}\n"
        f"        size: {len(a_bytes)}\n"
        "        nfiles: 1\n"
        "    outs:\n"
        "      - path: outputs/final.csv\n"
        "        hash: md5\n"
        f"        md5: {hashlib.md5(out_bytes).hexdigest()}\n"
        f"        size: {len(out_bytes)}\n"
    )
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        lock_tpl.format(raw_md5=hashlib.md5(raw_v1).hexdigest(), raw_sz=len(raw_v1)),
    )
    eds.export(repo, "dvc")

    # Clean rerun of `prep`: `raw.csv` updated to v2 and live `dvc.lock` updated to match,
    # while `data/batch/sub` output is unchanged. Export is stale -> MUST be `unverified`, NOT `contradiction`!
    write_file(repo, "analysis/ef/data/raw.csv", raw_v2.decode("utf-8"))
    write_file(
        repo,
        "analysis/ef/dvc.lock",
        lock_tpl.format(raw_md5=hashlib.md5(raw_v2).hexdigest(), raw_sz=len(raw_v2)),
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Nested dir producer clean rerun", tables=["analysis/ef/outputs/final.csv"])]
    )
    res_rerun = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1_r = res_rerun["claims"]["C1"]
    assert c1_r["status"] == "unverified", c1_r
    assert c1_r["contradictions"] == [], c1_r
    assert any(u["code"] == "declared_upstream_export_stale" for u in c1_r["unverified"]), c1_r

    # Subsequent drift AFTER the clean rerun (`raw.csv` -> v3 while live `dvc.lock` still holds v2)
    # MUST still emit `contradiction`!
    write_file(repo, "analysis/ef/data/raw.csv", "raw\n3-drifted\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1_d = res_drift["claims"]["C1"]
    assert c1_d["status"] == "contradiction", c1_d
    assert any(c["code"] == "declared_upstream_input_drifted" for c in c1_d["contradictions"]), c1_d


def test_r7_1_canonical_spelling_cached_respects_monkeypatched_io_observer(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R7-1] `_canonical_spelling_cached` must delegate to `io_observer.canonical_spelling`
    when monkeypatched (keeps Linux ext4 simulated-APFS tests working)."""
    write_file(repo, "analysis/ef/outputs/out.csv", "k,v\na,1\n")
    root_real = os.path.realpath(repo)

    monkeypatch.setattr(
        cpv.io_observer,
        "canonical_spelling",
        lambda _root, rel: "analysis/ef/outputs/Out.csv" if rel == "analysis/ef/outputs/out.csv" else rel,
    )
    dir_cache: dict[str, Any] = {}
    assert (
        cpv.claim_declared_dag._canonical_spelling_cached(
            root_real, "analysis/ef/outputs/out.csv", dir_cache
        )
        == "analysis/ef/outputs/Out.csv"
    )
    assert (
        cpv._canonical_repo_rel("analysis/ef/outputs/out.csv", root_real, dir_cache=dir_cache)
        == "analysis/ef/outputs/Out.csv"
    )


def test_r7_2_dvc_stage_with_dir_input_and_dir_output_member_table_verifies(repo: Path) -> None:
    """[R7-2] DVC stage with BOTH a `.dir` input and a `.dir` output (`outputs` containing
    `outputs/evidence.csv`, with `wdir: ../..`) must verify in all 3 modes when `table_rel` is
    a cryptographically verified member inside the `.dir` output, and fail closed when live
    `dvc.lock`'s `.dir` output digest diverges."""
    in_a = b"a\n1\n"
    in_b = b"b\n2\n"
    ev_bytes = b"signal,score\ns1,0.95\n"
    extra_bytes = b"note\nok\n"
    write_file(repo, "analysis/ws/data/batch/a.csv", in_a.decode("utf-8"))
    write_file(repo, "analysis/ws/data/batch/b.csv", in_b.decode("utf-8"))
    write_file(repo, "analysis/ws/outputs/evidence.csv", ev_bytes.decode("utf-8"))
    write_file(repo, "analysis/ws/outputs/extra.csv", extra_bytes.decode("utf-8"))
    _, batch_md5 = _make_dvc_dir_manifest([("a.csv", in_a), ("b.csv", in_b)])
    _, out_dir_md5 = _make_dvc_dir_manifest([("evidence.csv", ev_bytes), ("extra.csv", extra_bytes)])
    _, other_out_dir_md5 = _make_dvc_dir_manifest(
        [("evidence.csv", b"signal,score\ns1,0.10\n"), ("extra.csv", extra_bytes)]
    )

    write_file(
        repo,
        "analysis/ws/dvc.yaml",
        (
            "stages:\n"
            "  evaluate:\n"
            "    wdir: ../..\n"
            "    cmd: python evaluate.py\n"
            "    deps:\n"
            "      - analysis/ws/data/batch\n"
            "    outs:\n"
            "      - analysis/ws/outputs\n"
        ),
    )
    lock_tpl = (
        "schema: '2.0'\n"
        "stages:\n"
        "  evaluate:\n"
        "    cmd: python evaluate.py\n"
        "    deps:\n"
        "      - path: analysis/ws/data/batch\n"
        "        hash: md5\n"
        f"        md5: {batch_md5}\n"
        f"        size: {len(in_a) + len(in_b)}\n"
        "        nfiles: 2\n"
        "    outs:\n"
        "      - path: analysis/ws/outputs\n"
        "        hash: md5\n"
        "        md5: {out_md5}\n"
        f"        size: {len(ev_bytes) + len(extra_bytes)}\n"
        "        nfiles: 2\n"
    )
    write_file(repo, "analysis/ws/dvc.lock", lock_tpl.format(out_md5=out_dir_md5))
    eds.export(repo, "dvc")

    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Dir input + dir output member table",
                tables=["analysis/ws/outputs/evidence.csv"],
            )
        ]
    )
    for mode in ("strict", "no-contradictions", "advisory"):
        res = cpv.verify_ledger_provenance(ledger, repo, default_mode=mode)
        c1 = res["claims"]["C1"]
        assert c1["status"] == "verified", (mode, c1)
        assert c1["blocking_reasons"] == [], (mode, c1)

    # Mutate live `dvc.lock`'s `.dir` output digest -> MUST fail closed (`unverified`, NOT `verified`)!
    write_file(repo, "analysis/ws/dvc.lock", lock_tpl.format(out_md5=other_out_dir_md5))
    res_moved = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_moved["claims"]["C1"]["status"] == "unverified", res_moved["claims"]["C1"]

    # Restore matching `dvc.lock` and tamper `evidence.csv` on disk -> MUST emit `contradiction`!
    write_file(repo, "analysis/ws/dvc.lock", lock_tpl.format(out_md5=out_dir_md5))
    write_file(repo, "analysis/ws/outputs/evidence.csv", "signal,score\ns1,0.01\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res_drift["claims"]["C1"]["status"] == "contradiction", res_drift["claims"]["C1"]


def test_joined_declared_step_verifies_when_observed_write_has_repo_gap(repo: Path) -> None:
    """When lineage_index joins a DVC declared-tool-verified step onto the sole matching
    observed wrapper write (omitting a standalone declared write), an unrelated repo gap
    (such as an older skip-unreconciled or background-job) must not drop the DVC proof."""
    run_sh = "dvc repro analysis/ef/dvc.yaml\n"
    _, run_sha = write_file(repo, "analysis/ef/run.sh", run_sh)
    _, prep_sha = write_file(repo, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    _, out_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  build:\n    cmd: python prepare.py\n")

    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_run",
                created=[("analysis/ef/outputs/clean.csv", out_sha)],
                pre=10,
                post=11,
                status="overlap",
                overlapping=[{"call": "bg_old", "host": "codex", "session": "s1", "background": True}],
            )
        ],
    )
    write_manifest(
        repo,
        "m_old",
        actions=[],
        skipped=[
            {
                "skip_id": "sk1",
                "skip_reason": "script-unreadable",
                "ts": "2026-11-22T12:00:00Z",
                "bash_cmd": "python3 $UNSET/foo.py",
            }
        ],
    )
    act = make_action(
        repo,
        "e_run",
        "c_run",
        script="analysis/ef/run.sh",
        script_sha256=run_sha,
        bash_cmd="bash analysis/ef/run.sh",
    )
    act["script_argv"] = ["bash", "analysis/ef/run.sh"]
    act["script_sha256_origin"] = "pre-run-proven"
    act["call_isolation"] = "single-stage"
    write_manifest(repo, "m_run", actions=[act])
    write_declared_record(
        repo,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")],
            )
        ],
    )
    # Confirm lineage_index actually joined declared_steps onto the observed write (no standalone declared write).
    idx_chk = li.load(repo, write=False)
    q_chk = li.query_path(idx_chk, "analysis/ef/outputs/clean.csv", disk=False)
    assert any(w.get("declared_steps") for w in q_chk["writes"]), q_chk
    assert not any(w.get("evidence") == "declared" for w in q_chk["writes"]), q_chk
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="DVC joined under repo gap",
                scripts=["analysis/ef/scripts/prepare.py", "analysis/ef/run.sh"],
                tables=["analysis/ef/outputs/clean.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "verified", c1
    assert c1["tables"][0]["code"] == "declared_tool_verified", c1
    assert "sole observed current write" not in c1["tables"][0]["message"], c1["tables"][0]

    # Negative 1: mutating a declared input MUST still emit `contradiction`!
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('mutated')\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_drift["claims"]["C1"]["status"] == "contradiction", res_drift["claims"]["C1"]
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_input_drifted"
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('ok')\n")

    # Tier-1 Authoritative Declared Provenance: if the joined observed wrapper exited
    # non-zero (e.g., post-step reporting failed after DVC updated `dvc.lock`), a clean
    # `matches-run` DVC lockfile proof still verifies `C1`!
    act_fail = {**act, "bash_exit": 1}
    write_manifest(repo, "m_run", actions=[act_fail])
    res_fail = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_fail["claims"]["C1"]["status"] == "verified", res_fail["claims"]["C1"]
    assert res_fail["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified", res_fail["claims"]["C1"]

    # Negative 2: with `declared-at-export` only (no lockfile proof), a non-zero wrapper
    # exit AND even a zero wrapper exit MUST stay `unverified`!
    write_declared_record(
        repo,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "at-export")],
                outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "at-export")],
            )
        ],
    )
    res_ae_fail = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ae_fail["claims"]["C1"]["status"] == "unverified", res_ae_fail["claims"]["C1"]
    write_manifest(repo, "m_run", actions=[act])
    res_ae = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ae["claims"]["C1"]["status"] == "unverified", res_ae["claims"]["C1"]


def test_joined_declared_step_verifies_when_current_observed_write_has_overlap(repo: Path) -> None:
    """When a current observed write has non-sole attribution due to an overlapping call
    but carries a joined DVC declared-tool-verified step and no conflicting observed writes
    exist, verify via the declared step instead of failing with observed_write_shared."""
    _, out_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  build:\n    cmd: python prepare.py\n")

    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_dvc",
                created=[("analysis/ef/outputs/clean.csv", out_sha)],
                pre=1,
                post=4,
                status="overlap",
                overlapping=[{"call": "c_reader", "host": "claude", "session": "s1", "background": False}],
            ),
            make_obs(
                repo,
                "c_reader",
                pre=2,
                post=3,
                status="overlap",
                overlapping=[{"call": "c_dvc", "host": "claude", "session": "s1", "background": False}],
            ),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(
                repo,
                "e1",
                "c_dvc",
                script="analysis/ef/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            ),
        ],
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Overlapping current write with joined DVC",
                scripts=["analysis/ef/scripts/prepare.py"],
                tables=["analysis/ef/outputs/clean.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"
    assert "sole observed current write" not in res["claims"]["C1"]["tables"][0]["message"]

    # Under Tier-1 authoritative declared provenance, an overlapping observed deletion
    # does not veto a clean `declared-tool-verified` output matching live disk & inputs.
    shutil.rmtree(repo / ".mycelium" / "io", ignore_errors=True)
    li.cache_file(repo, repo / ".mycelium").unlink(missing_ok=True)
    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_dvc",
                created=[("analysis/ef/outputs/clean.csv", out_sha)],
                pre=1,
                post=4,
                status="overlap",
                overlapping=[{"call": "c_other", "host": "claude", "session": "s1", "background": False}],
            ),
            make_obs(
                repo,
                "c_other",
                deleted=["analysis/ef/outputs/clean.csv"],
                pre=2,
                post=3,
                status="overlap",
                overlapping=[{"call": "c_dvc", "host": "claude", "session": "s1", "background": False}],
            ),
        ],
    )
    res_overlap_del = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_overlap_del["claims"]["C1"]["status"] == "verified", res_overlap_del["claims"]["C1"]
    assert res_overlap_del["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"


def test_joined_declared_step_on_current_sole_wrapper_checks_declared_inputs(repo: Path) -> None:
    """A current, sole observed run.sh wrapper with a joined DVC step must still evaluate
    the joined declared step's input hashes rather than bypassing them via run.sh's own hash."""
    _, run_sha = write_file(repo, "analysis/ef/run.sh", "dvc repro analysis/ef/dvc.yaml\n")
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    _, out_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  build:\n    cmd: python prepare.py\n")

    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", out_sha)], pre=1, post=2)])
    act = make_action(repo, "e1", "c1", script="analysis/ef/run.sh", script_sha256=run_sha)
    act["script_argv"] = ["bash", "analysis/ef/run.sh"]
    act["script_sha256_origin"] = "pre-run-proven"
    act["call_isolation"] = "single-stage"
    write_manifest(repo, "m1", actions=[act])
    write_declared_record(
        repo,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")],
            )
        ],
    )
    idx_chk = li.load(repo, write=False)
    q_chk = li.query_path(idx_chk, "analysis/ef/outputs/clean.csv", disk=False)
    assert any(w.get("declared_steps") for w in q_chk["writes"]), q_chk
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Current sole wrapper with joined DVC",
                scripts=["analysis/ef/scripts/prepare.py", "analysis/ef/run.sh"],
                tables=["analysis/ef/outputs/clean.csv"],
            )
        ]
    )
    res_ok = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified", res_ok["claims"]["C1"]
    assert res_ok["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"

    # Now mutate prepare.py without changing run.sh -> MUST catch `declared_input_drifted`!
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('changed')\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_drift["claims"]["C1"]["status"] == "contradiction", res_drift["claims"]["C1"]
    assert res_drift["claims"]["C1"]["contradictions"][0]["code"] == "declared_input_drifted"


def test_superseded_unverified_observed_write_does_not_block_declared_tool_verified(repo: Path) -> None:
    """An earlier unhashed observed write (sha256=None) that is strictly superseded in the
    journal by a later observed write matching disk bytes (`superseded-unverified`) must not
    permanently poison declared-tool-verified provenance with declared_write_order_unproven_vs_observed."""
    _, cur_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  build:\n    cmd: python prepare.py\n")

    # c1 wrote with sha256=None (e.g. pending/unhashed), c2 strictly after c1 wrote cur_sha,
    # and a repo gap keeps c2 from being `current` so verification falls through to declared_writes.
    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", None)], pre=1, post=2),
            make_obs(repo, "c2", modified=[("analysis/ef/outputs/clean.csv", cur_sha)], pre=3, post=4),
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[],
        skipped=[
            {
                "skip_id": "sk1",
                "skip_reason": "script-unreadable",
                "ts": "2026-11-22T12:00:00Z",
                "bash_cmd": "python3 $UNSET/foo.py",
            }
        ],
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Superseded unhashed earlier write",
                scripts=["analysis/ef/scripts/prepare.py"],
                tables=["analysis/ef/outputs/clean.csv"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"
    assert "sole observed current write" not in res["claims"]["C1"]["tables"][0]["message"]

    # Under Tier-1 authoritative declared provenance, an unhashed Bash observation
    # does not veto a clean `declared-tool-verified` output matching disk & inputs.
    shutil.rmtree(repo / ".mycelium" / "io", ignore_errors=True)
    li.cache_file(repo, repo / ".mycelium").unlink(missing_ok=True)
    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", sha_text("OLD\n"))], pre=1, post=2),
            make_obs(repo, "c2", modified=[("analysis/ef/outputs/clean.csv", None)], pre=3, post=4),
        ],
    )
    res_later_none = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_later_none["claims"]["C1"]["status"] == "verified", res_later_none["claims"]["C1"]
    assert res_later_none["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"

    # Negative: if a non-superseded direct Edit tool write matches disk_sha256,
    # MUST return a hard `table_written_by_direct_edit` contradiction!
    shutil.rmtree(repo / ".mycelium" / "io", ignore_errors=True)
    li.cache_file(repo, repo / ".mycelium").unlink(missing_ok=True)
    write_store(
        repo,
        [
            make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", None)], pre=1, post=2),
            make_obs(repo, "c2", edited=[("analysis/ef/outputs/clean.csv", cur_sha)], pre=3, post=4, tool="Edit"),
        ],
    )
    res_edit = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res_edit["claims"]["C1"]["status"] == "contradiction", res_edit["claims"]["C1"]
    assert res_edit["claims"]["C1"]["contradictions"][0]["code"] == "table_written_by_direct_edit"


@pytest.mark.parametrize("layer", ["sole", "overlap", "gap"])
def test_joined_declared_step_parity_across_sole_overlap_and_gap(tmp_path: Path, layer: str) -> None:
    """Codex CLI review parity invariants: sole, overlap, and historical-gap branches MUST
    all go through `_evaluate_joined_declared_steps` so shell-call isolation, corrupt
    manifests, execution-bound workflow script drift, Snakemake workflow identity, multi-step
    drift precedence, and at-export Snakemake drift behave identically across all three paths."""

    def _fresh_repo(name: str) -> Path:
        r = tmp_path / f"{layer}_{name}"
        r.mkdir()
        (r / ".living" / "log" / "data-lineage").mkdir(parents=True)
        (r / ".living" / "log" / "declared-steps").mkdir(parents=True)
        (r / ".mycelium").mkdir(parents=True)
        return r

    def _write_obs_layer(r: Path, table: str, out_sha: str) -> None:
        if layer == "overlap":
            recs = [
                make_obs(
                    r,
                    "c1",
                    created=[(table, out_sha)],
                    pre=1,
                    post=4,
                    status="overlap",
                    overlapping=[{"call": "c2", "host": "claude", "session": "s1", "background": False}],
                ),
                make_obs(
                    r,
                    "c2",
                    pre=2,
                    post=3,
                    status="overlap",
                    overlapping=[{"call": "c1", "host": "claude", "session": "s1", "background": False}],
                ),
            ]
        else:
            recs = [make_obs(r, "c1", created=[(table, out_sha)], pre=1, post=4)]
        write_store(r, recs)
        if layer == "gap":
            write_manifest(
                r,
                "m_old",
                actions=[],
                skipped=[
                    {
                        "skip_id": "sk1",
                        "skip_reason": "script-unreadable",
                        "ts": "2026-11-22T12:00:00Z",
                        "bash_cmd": "python3 $UNSET/foo.py",
                    }
                ],
            )

    table = "analysis/ef/outputs/clean.csv"
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Parity check", tables=[table])]
    )

    # 1. Compound shell call (`dvc repro && ...`) verifies cleanly under Tier-1 when
    #    the declared-tool-verified lock/export and all inputs match disk.
    r_comp = _fresh_repo("compound")
    write_file(r_comp, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: python prepare.py\n")
    write_file(r_comp, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    _, osh = write_file(r_comp, table, "G\n")
    _write_obs_layer(r_comp, table, osh)
    write_manifest(
        r_comp,
        "m1",
        actions=[
            make_action(
                r_comp,
                "e1",
                "c1",
                script="analysis/ef/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/ef/dvc.yaml && python export_declared_steps.py dvc",
            )
        ],
    )
    write_declared_record(
        r_comp,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file(table, "G\n", "matches-run")],
            )
        ],
    )
    res_comp = cpv.verify_ledger_provenance(ledger, r_comp, default_mode="strict")["claims"]["C1"]
    assert res_comp["status"] == "verified", (layer, res_comp)
    assert res_comp["tables"][0]["code"] == "declared_tool_verified", (layer, res_comp)

    # 2. Corrupt unrelated data-lineage manifest JSON does NOT veto a clean Tier-1
    #    `declared-tool-verified` DVC step (corrupt declared-steps still blocks).
    r_corrupt = _fresh_repo("corrupt")
    write_file(r_corrupt, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: python prepare.py\n")
    write_file(r_corrupt, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    _, osh = write_file(r_corrupt, table, "G\n")
    _write_obs_layer(r_corrupt, table, osh)
    write_manifest(
        r_corrupt,
        "m1",
        actions=[
            make_action(
                r_corrupt,
                "e1",
                "c1",
                script="analysis/ef/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            )
        ],
    )
    write_declared_record(
        r_corrupt,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file(table, "G\n", "matches-run")],
            )
        ],
    )
    write_file(r_corrupt, ".living/log/data-lineage/corrupt.json", "{bad json")
    res_corrupt = cpv.verify_ledger_provenance(ledger, r_corrupt, default_mode="strict")["claims"]["C1"]
    assert res_corrupt["status"] == "verified", (layer, res_corrupt)
    assert res_corrupt["tables"][0]["code"] == "declared_tool_verified", (layer, res_corrupt)

    # 3. Execution-bound workflow script drift (`dvc.yaml` mutated) MUST emit `producer_script_drifted`.
    r_wfdrift = _fresh_repo("wfdrift")
    _, wf_sha = write_file(r_wfdrift, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: v1\n")
    write_file(r_wfdrift, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    _, osh = write_file(r_wfdrift, table, "G\n")
    _write_obs_layer(r_wfdrift, table, osh)
    write_manifest(
        r_wfdrift,
        "m1",
        actions=[
            make_action(
                r_wfdrift,
                "e1",
                "c1",
                script="analysis/ef/dvc.yaml",
                script_sha256=wf_sha,
                script_sha256_origin="pre-run-proven",
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            )
        ],
    )
    write_declared_record(
        r_wfdrift,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file(table, "G\n", "matches-run")],
            )
        ],
    )
    write_file(r_wfdrift, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: v2\n")
    res_wfdrift = cpv.verify_ledger_provenance(ledger, r_wfdrift, default_mode="strict")["claims"]["C1"]
    assert res_wfdrift["status"] == "contradiction", (layer, res_wfdrift)
    assert res_wfdrift["tables"][0]["code"] == "producer_script_drifted", (layer, res_wfdrift)

    # 4. Mismatched Snakemake workflow file (`analysis/other/Snakefile` vs `analysis/ef/Snakefile`)
    #    MUST emit `joined_workflow_file_mismatch` for both `matches-run` and `at-export` (never false verify/contradict).
    for h_status, input_live in (("matches-run", "x\n"), ("at-export", "changed\n")):
        r_smk = _fresh_repo(f"smk_wrong_{h_status}")
        wf = "analysis/ef/Snakefile"
        other = "analysis/other/Snakefile"
        write_file(r_smk, wf, "rule all:\n    output: 'out.csv'\n")
        _, other_sha = write_file(r_smk, other, "rule all:\n    output: 'out.csv'\n")
        write_file(r_smk, "in.csv", input_live)
        _, osh = write_file(r_smk, table, "G\n")
        _write_obs_layer(r_smk, table, osh)
        write_manifest(
            r_smk,
            "m1",
            actions=[
                make_action(
                    r_smk,
                    "e1",
                    "c1",
                    script=other,
                    script_sha256=other_sha,
                    bash_cmd=f"snakemake -s {other} -c1",
                )
            ],
        )
        write_declared_record(
            r_smk,
            [
                make_declared_step(
                    step_id=f"snakemake:{wf}:prepare",
                    inputs=[make_declared_file("in.csv", "x\n", h_status)],
                    outputs=[make_declared_file(table, "G\n", h_status)],
                )
            ],
            tool="snakemake",
            source=wf,
        )
        res_smk = cpv.verify_ledger_provenance(ledger, r_smk, default_mode="strict")["claims"]["C1"]
        assert res_smk["status"] == "unverified", (layer, h_status, res_smk)
        assert res_smk["tables"][0]["code"] == "joined_workflow_file_mismatch", (layer, h_status, res_smk)

    # 5. Exact Snakemake `at-export` with drifted input MUST emit `declared_input_drifted` contradiction.
    r_smk_ok = _fresh_repo("smk_exact_drift")
    wf = "analysis/ef/Snakefile"
    _, wf_sha = write_file(r_smk_ok, wf, "rule all:\n    output: 'out.csv'\n")
    write_file(r_smk_ok, "in.csv", "changed\n")
    _, osh = write_file(r_smk_ok, table, "G\n")
    _write_obs_layer(r_smk_ok, table, osh)
    write_manifest(
        r_smk_ok,
        "m1",
        actions=[
            make_action(
                r_smk_ok,
                "e1",
                "c1",
                script=wf,
                script_sha256=wf_sha,
                bash_cmd=f"snakemake -s {wf} -c1",
            )
        ],
    )
    write_declared_record(
        r_smk_ok,
        [
            make_declared_step(
                step_id=f"snakemake:{wf}:prepare",
                inputs=[make_declared_file("in.csv", "x\n", "at-export")],
                outputs=[make_declared_file(table, "G\n", "at-export")],
            )
        ],
        tool="snakemake",
        source=wf,
    )
    res_smk_ok = cpv.verify_ledger_provenance(ledger, r_smk_ok, default_mode="no-contradictions")["claims"]["C1"]
    assert res_smk_ok["status"] == "contradiction", (layer, res_smk_ok)
    assert res_smk_ok["tables"][0]["code"] == "declared_input_drifted", (layer, res_smk_ok)

    # 6. Multi-step DVC drift MUST be caught regardless of step sort order.
    for swap in (False, True):
        r_multi = _fresh_repo(f"multi_{swap}")
        wf = "analysis/ef/dvc.yaml"
        _, wf_sha = write_file(r_multi, wf, "stages:\n  prepare:\n    cmd: v1\n")
        write_file(r_multi, "in.csv", "changed\n")
        _, osh = write_file(r_multi, table, "G\n")
        _write_obs_layer(r_multi, table, osh)
        write_manifest(
            r_multi,
            "m1",
            actions=[
                make_action(
                    r_multi,
                    "e1",
                    "c1",
                    script=wf,
                    script_sha256=wf_sha,
                    bash_cmd=f"dvc repro {wf}",
                )
            ],
        )
        steps = [
            make_declared_step(
                step_id=f"dvc:{wf}:{s}",
                inputs=[make_declared_file("in.csv", "x\n" if s == "z" else "changed\n", "matches-run")],
                outputs=[make_declared_file(table, "G\n", "matches-run")],
            )
            for s in ("a", "z")
        ]
        write_declared_record(r_multi, steps[::-1] if swap else steps)
        res_multi = cpv.verify_ledger_provenance(ledger, r_multi, default_mode="strict")["claims"]["C1"]
        assert res_multi["status"] == "contradiction", (layer, swap, res_multi)
        assert res_multi["tables"][0]["code"] == "declared_input_drifted", (layer, swap, res_multi)


def test_background_tagged_workflow_call_verifies_via_tier1_dvc_and_still_catches_drift(repo: Path) -> None:
    """Tier-1 authoritative declared provenance: a false-background observation tag
    (`status='background'`, `post_seq=None`) does not veto a clean `declared-tool-verified`
    DVC step matching live disk & inputs, while input drift still returns contradiction."""
    table = "analysis/ef/outputs/clean.csv"
    write_file(repo, "analysis/ef/dvc.yaml", "stages:\n  prepare:\n    cmd: python prepare.py\n")
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('ok')\n")
    _, out_sha = write_file(repo, table, "G\n")

    write_store(
        repo,
        [
            make_obs(
                repo,
                "c_bg",
                created=[(table, out_sha)],
                pre=1,
                post=None,
                status="background",
            )
        ],
    )
    write_manifest(
        repo,
        "m1",
        actions=[
            make_action(
                repo,
                "e_bg",
                "c_bg",
                script="analysis/ef/dvc.yaml",
                script_sha256=None,
                bash_cmd="dvc repro analysis/ef/dvc.yaml",
            )
        ],
    )
    write_declared_record(
        repo,
        [
            make_declared_step(
                inputs=[make_declared_file("analysis/ef/scripts/prepare.py", "print('ok')\n", "matches-run")],
                outputs=[make_declared_file(table, "G\n", "matches-run")],
            )
        ],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Background-tagged DVC", tables=[table])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert res["status"] == "verified", res
    assert res["tables"][0]["code"] == "declared_tool_verified", res

    # If a declared input drifted on disk, the contradiction must still surface.
    write_file(repo, "analysis/ef/scripts/prepare.py", "print('drifted')\n")
    res_drift = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert res_drift["status"] == "contradiction", res_drift
    assert res_drift["tables"][0]["code"] == "declared_input_drifted", res_drift
