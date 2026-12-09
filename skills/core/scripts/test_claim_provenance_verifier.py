"""Tests for claim_provenance_verifier.py — read-only mechanical provenance & report-value verifier."""

from __future__ import annotations

import hashlib
import json
import os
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
import io_observer as io  # noqa: E402
import lineage_index as li  # noqa: E402

JID = "j" * 32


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


def make_declared_file(path: str, content: str | None, status: str = "matches-run") -> dict[str, Any]:
    return {
        "path": path,
        "sha256": sha_text(content) if content is not None else None,
        "size_bytes": len(content.encode("utf-8")) if content is not None else None,
        "hash_status": status,
    }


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
            "locator": locator if locator is not None else {"row": "r1", "column": "val"},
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
    assert res["claims"]["C_OK"]["status"] == "verified"
    assert res["claims"]["C_BAD"]["status"] == "contradiction"
    assert res["claims"]["C_BAD"]["contradictions"][0]["code"] == "undeclared_observed_producer"
    assert res["claims"]["C_MIX"]["status"] == "unverified"
    assert res["claims"]["C_MIX"]["unverified"][0]["code"] == "multi_event_bash_write"
    assert res["claims"]["C_MIX"]["blocking_reasons"] == []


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
    write_file(repo, "analysis/ef/outputs/pdrift.csv", "p\n")
    write_file(repo, "analysis/ef/outputs/sparse.csv", "s\n")
    write_declared_record(
        repo,
        [
            make_declared_step(
                step_id="dvc:analysis/ef/dvc.yaml:s_params",
                inputs=[make_declared_file("params.yaml", None, "params-changed")],
                outputs=[make_declared_file("analysis/ef/outputs/pdrift.csv", "p\n", "matches-run")],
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
    assert res["claims"]["C_PDRIFT"]["contradictions"][0]["code"] == "declared_input_drifted"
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


def test_standalone_declared_write_not_verified_if_unordered_observed_write_differs(repo: Path) -> None:
    _, cur_sha = write_file(repo, "analysis/ef/outputs/clean.csv", "G\n")
    other_sha = sha_text("DIFFERENT\n")
    # Observed write produced DIFFERENT bytes; declared write says G -> order is unproven.
    write_store(repo, [make_obs(repo, "c1", created=[("analysis/ef/outputs/clean.csv", other_sha)], pre=1, post=2)])
    write_declared_record(
        repo,
        [make_declared_step(outputs=[make_declared_file("analysis/ef/outputs/clean.csv", "G\n", "matches-run")])],
    )
    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Unordered vs observed", tables=["analysis/ef/outputs/clean.csv"])]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "unverified"
    assert res["claims"]["C1"]["unverified"][0]["code"] == "declared_write_order_unproven_vs_observed"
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
                        {"path": "outputs/t1.csv", "sha256": t1_sha, "locator": {"row": "1"}},
                        {"path": "outputs/t2.csv", "sha256": sha_text("b,OLD\n"), "locator": {"row": "1"}},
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

    monkeypatch.setattr(li, "load", _boom)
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

