"""Regression tests for live provenance verifier, DVC DAG, and shell proof fixes.

Covers five defect patterns observed in real multi-stage DVC Codex sessions:
1. Concurrent `deleted` observation overlapping a later-finishing `written`
   observation in the same monotonic journal (`lineage_index` +
   `claim_provenance_verifier`).
2. Multi-stage DVC directory outputs (`upstream-directory-output` and
   `dvc-lock-output-missing`) and `.dvcignore` directory dependencies
   (`export_declared_steps` + `claim_provenance_verifier`).
3. Execution proof for `set -e`/`-euo pipefail` with closed heredocs and
   error-logging `|| { ...; exit <1..255>; }` brace groups
   (`extract_data_lineage_event`).
4. Polynomial scaling of `_check_declared_step_chain` on deep diamond DVC DAGs
   without breaking `MAX_WALK_DEPTH` detection (`claim_provenance_verifier`).
5. `io_observer.starts_background_job` false positives on read-only `scilintr`,
   safe plugin-root substitutions, and double-quoted non-shell variable
   redirections (`>"$D/run.log"`) beside `.sh` runners.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import claim_declared_dag  # noqa: E402
import claim_ledger as cl  # noqa: E402
import claim_provenance_verifier as cpv  # noqa: E402
import export_declared_steps as eds  # noqa: E402
import extract_data_lineage_event as edle  # noqa: E402
import io_observer as io  # noqa: E402
import lineage_index as li  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _dir_md5(entries: list[tuple[str, bytes]]) -> str:
    manifest = sorted(
        ({"md5": _md5_bytes(raw), "relpath": rel} for rel, raw in entries),
        key=lambda item: item["relpath"],
    )
    payload = json.dumps(manifest, sort_keys=True).encode("utf-8")
    return hashlib.md5(payload).hexdigest() + ".dir"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _init_min_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for rel in (
        ".living/log/data-lineage",
        ".living/log/declared-steps/dvc",
        ".mycelium/io",
        "scripts",
        "outputs",
    ):
        (repo / rel).mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium/plugin-root").write_text(f"{HERE.parents[2]}\n", encoding="utf-8")
    return repo


def _verify(repo: Path, ledger: cl.ClaimLedger) -> dict[str, Any]:
    return cpv.verify_ledger_provenance(ledger, repo, override_mode="strict")


def _claim_doc(table: str | list[str], script: str = "scripts/run.py") -> cl.ClaimLedger:
    tables = [table] if isinstance(table, str) else list(table)
    return cl.ClaimLedger(
        analysis="test",
        claims=[
            cl.Claim(
                id="C1",
                title="test claim",
                scripts=[script],
                tables=tables,
            )
        ],
    )


def _dvc_lock_file_entry(path: str, raw: bytes) -> dict[str, Any]:
    return {"path": path, "hash": "md5", "md5": _md5_bytes(raw), "size": len(raw)}


def _dvc_lock_dir_entry(path: str, entries: list[tuple[str, bytes]]) -> dict[str, Any]:
    return {
        "path": path,
        "hash": "md5",
        "md5": _dir_md5(entries),
        "size": sum(len(raw) for _, raw in entries),
        "nfiles": len(entries),
    }


def _seed_dvc_stage(
    repo: Path,
    *,
    dvc_yaml_rel: str,
    stages_yaml: dict[str, Any],
    stages_lock: dict[str, Any],
) -> None:
    import yaml

    wf_path = repo / dvc_yaml_rel
    wf_path.parent.mkdir(parents=True, exist_ok=True)
    wf_path.write_text(yaml.safe_dump({"stages": stages_yaml}, sort_keys=False), encoding="utf-8")
    lock_path = wf_path.parent / "dvc.lock"
    lock_path.write_text(
        yaml.safe_dump({"schema": "2.0", "stages": stages_lock}, sort_keys=False),
        encoding="utf-8",
    )


def _export_dvc(repo: Path) -> None:
    rc = eds.main(["--root", str(repo), "dvc"])
    assert rc == 0


def _obs_record(
    *,
    obs_id: str,
    session: str = "sess-1",
    host: str = "codex",
    journal_id: str = "j-1",
    pre_seq: int,
    post_seq: int,
    status: str = "overlap",
    changes: dict[str, Any],
    overlapping: list[dict[str, Any]] | None = None,
    expired: bool = False,
    end_reason: str | None = None,
    tool: str = "Bash",
    repo_root: Path,
) -> dict[str, Any]:
    journal: dict[str, Any] = {"id": journal_id, "pre_seq": pre_seq, "post_seq": post_seq}
    if expired:
        journal["expired"] = True
    if end_reason is not None:
        journal["end_reason"] = end_reason
    return {
        "kind": "observation",
        "version": 1,
        "observation_id": f"{host}:{obs_id}",
        "host": host,
        "host_session_id": session,
        "tool": tool,
        "status": status,
        "outcome": "success",
        "observed_at": "2026-12-15T10:00:00Z",
        "repo_root": str(repo_root),
        "journal": journal,
        "overlapping": overlapping or [],
        "changes": changes,
    }


def _seed_journal_and_obs(
    repo: Path,
    *,
    journal_id: str = "j-1",
    observations: list[dict[str, Any]],
) -> None:
    state_dir = repo / ".mycelium"
    by_store: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in observations:
        by_store.setdefault((rec["host"], rec["host_session_id"]), []).append(rec)
    for (host, session), recs in by_store.items():
        obs_path = io.observations_path(state_dir, host, session)
        obs_path.parent.mkdir(parents=True, exist_ok=True)
        obs_path.write_text(
            "".join(json.dumps(r) + "\n" for r in recs),
            encoding="utf-8",
        )
    journal_lines: list[dict[str, Any]] = []
    for rec in observations:
        j = rec["journal"]
        host, _, call = rec["observation_id"].partition(":")
        session = rec["host_session_id"]
        is_bg = rec.get("status") == "background"
        journal_lines.append({
            "kind": "open",
            "id": j["id"],
            "seq": j["pre_seq"],
            "host": host,
            "session": session,
            "call": call,
        })
        end_ev: dict[str, Any] = {
            "kind": "close",
            "id": j["id"],
            "seq": j["post_seq"],
            "host": host,
            "session": session,
            "call": call,
        }
        if j.get("expired"):
            end_ev["expired"] = True
        if j.get("end_reason") is not None:
            end_ev["end_reason"] = j["end_reason"]
        if is_bg:
            end_ev["background"] = True
        journal_lines.append(end_ev)
    journal_lines.sort(key=lambda ev: ev["seq"])
    jpath = io.journal_path(state_dir)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text(
        "".join(json.dumps(ev) + "\n" for ev in journal_lines),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Issue 1: Overlapping deleted observation superseded by later post_seq write
# ---------------------------------------------------------------------------


def test_overlapping_deleted_observation_superseded_by_later_post_seq_dvc_write(
    tmp_path: Path,
) -> None:
    repo = _init_min_repo(tmp_path)
    script_bytes = b"print('ok')\n"
    table_bytes = b"a,b\n1,2\n"
    (repo / "scripts/run.py").write_bytes(script_bytes)
    (repo / "outputs/table.csv").write_bytes(table_bytes)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": ["scripts/run.py"],
                "outs": ["outputs/table.csv"],
            }
        },
        stages_lock={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": [_dvc_lock_file_entry("scripts/run.py", script_bytes)],
                "outs": [_dvc_lock_file_entry("outputs/table.csv", table_bytes)],
            }
        },
    )
    _export_dvc(repo)

    # Concurrent read-only call sees DVC's pre-run unlink (`deleted`) at [4306, 4307],
    # while `dvc repro` runs across [4269, 4318] and leaves `table_bytes` on disk.
    obs_del = _obs_record(
        obs_id="exec-del",
        pre_seq=4306,
        post_seq=4307,
        changes={"deleted": [{"path": "outputs/table.csv"}]},
        overlapping=[{"host": "codex", "session": "sess-1", "call": "exec-repro"}],
        repo_root=repo,
    )
    obs_repro = _obs_record(
        obs_id="exec-repro",
        pre_seq=4269,
        post_seq=4318,
        changes={
            "modified": [
                {
                    "path": "outputs/table.csv",
                    "after": {"sha256": _sha256_bytes(table_bytes), "hash_status": "hashed"},
                }
            ]
        },
        overlapping=[{"host": "codex", "session": "sess-1", "call": "exec-del"}],
        repo_root=repo,
    )
    _seed_journal_and_obs(repo, observations=[obs_del, obs_repro])

    idx = li.load(repo, repo / ".mycelium")
    obs_writes = [w for w in idx.writes_at("outputs/table.csv") if w.get("evidence") == "observed"]
    by_call = {w["call"]: w for w in obs_writes}
    del_key = next(k for k in by_call if k.endswith("exec-del"))
    repro_key = next(k for k in by_call if k.endswith("exec-repro"))
    assert idx.record_status(by_call[del_key])["status"] == "superseded"
    # The overlapping non-deleted write itself MUST keep `unknown`/`order-unproven`
    # so an undeclared script cannot clear as sole producer.
    repro_status = idx.record_status(by_call[repro_key])
    assert repro_status["status"] == "unknown"
    assert "order-unproven" in repro_status["reasons"]

    res = _verify(repo, _claim_doc("outputs/table.csv"))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]


@pytest.mark.parametrize(
    "case",
    [
        "deleted_ends_after_write",
        "deleted_equal_post_seq",
        "different_journal",
        "deleted_expired",
        "deleted_background",
        "write_expired",
        "write_background",
        "overlapping_different_bytes_write",
    ],
)
def test_overlapping_observation_adversarial_cases_stay_unverified(
    tmp_path: Path, case: str
) -> None:
    repo = _init_min_repo(tmp_path)
    script_bytes = b"print('ok')\n"
    table_bytes = b"a,b\n1,2\n"
    wrong_bytes = b"a,b\n9,9\n"
    (repo / "scripts/run.py").write_bytes(script_bytes)
    (repo / "outputs/table.csv").write_bytes(table_bytes)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": ["scripts/run.py"],
                "outs": ["outputs/table.csv"],
            }
        },
        stages_lock={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": [_dvc_lock_file_entry("scripts/run.py", script_bytes)],
                "outs": [_dvc_lock_file_entry("outputs/table.csv", table_bytes)],
            }
        },
    )
    _export_dvc(repo)

    del_post = 4307
    write_post = 4318
    del_jid = "j-1"
    del_exp = False
    del_status = "overlap"
    write_exp = False
    write_status = "overlap"
    first_changes: dict[str, Any] = {"deleted": [{"path": "outputs/table.csv"}]}

    if case == "deleted_ends_after_write":
        del_post = 4320
    elif case == "deleted_equal_post_seq":
        del_post = 4318
    elif case == "different_journal":
        del_jid = "j-old"
    elif case == "deleted_expired":
        del_exp = True
    elif case == "deleted_background":
        del_status = "background"
    elif case == "write_expired":
        write_exp = True
    elif case == "write_background":
        write_status = "background"
    elif case == "overlapping_different_bytes_write":
        first_changes = {
            "modified": [
                {
                    "path": "outputs/table.csv",
                    "after": {"sha256": _sha256_bytes(wrong_bytes), "hash_status": "hashed"},
                }
            ]
        }

    obs_a = _obs_record(
        obs_id="exec-a",
        journal_id=del_jid,
        pre_seq=4306,
        post_seq=del_post,
        status=del_status,
        expired=del_exp,
        changes=first_changes,
        overlapping=[{"host": "codex", "session": "sess-1", "call": "exec-b"}],
        repo_root=repo,
    )
    obs_b = _obs_record(
        obs_id="exec-b",
        journal_id="j-1",
        pre_seq=4269,
        post_seq=write_post,
        status=write_status,
        expired=write_exp,
        changes={
            "modified": [
                {
                    "path": "outputs/table.csv",
                    "after": {"sha256": _sha256_bytes(table_bytes), "hash_status": "hashed"},
                }
            ]
        },
        overlapping=[{"host": "codex", "session": "sess-1", "call": "exec-a"}],
        repo_root=repo,
    )
    _seed_journal_and_obs(repo, observations=[obs_a, obs_b])

    res = _verify(repo, _claim_doc("outputs/table.csv"))
    assert res["claims"]["C1"]["status"] == "unverified", (case, res["claims"]["C1"])


# ---------------------------------------------------------------------------
# Issue 2: Multi-stage DVC directory outputs & .dvcignore directory deps
# ---------------------------------------------------------------------------


def test_dvcignore_excludes_pycache_in_export_and_strict_verify(tmp_path: Path) -> None:
    repo = _init_min_repo(tmp_path)
    (repo / ".dvcignore").write_text("# comment\n\n**/__pycache__/\n", encoding="utf-8")
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg/__pycache__").mkdir(parents=True)
    mod_bytes = b"def helper():\n    return 1\n"
    (repo / "pkg/mod.py").write_bytes(mod_bytes)
    (repo / "pkg/__pycache__/mod.cpython-312.pyc").write_bytes(b"\x00\x01bytecode")
    script_bytes = b"import pkg.mod\n"
    table_bytes = b"x\n1\n"
    (repo / "scripts/run.py").write_bytes(script_bytes)
    (repo / "outputs/out.csv").write_bytes(table_bytes)

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "run": {
                "cmd": "python3 scripts/run.py",
                "deps": ["pkg", "scripts/run.py"],
                "outs": ["outputs/out.csv"],
            }
        },
        stages_lock={
            "run": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_dir_entry("pkg", [("mod.py", mod_bytes)]),
                    _dvc_lock_file_entry("scripts/run.py", script_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/out.csv", table_bytes)],
            }
        },
    )
    _export_dvc(repo)

    # Exported declared-step record must populate `members` for `pkg` excluding __pycache__.
    exported = json.loads((repo / ".living/log/declared-steps/dvc/dvc.yaml.json").read_text())
    pkg_inp = next(i for i in exported["steps"][0]["inputs"] if i["path"] == "pkg")
    assert isinstance(pkg_inp.get("members"), list)
    assert [m["path"] for m in pkg_inp["members"]] == ["pkg/mod.py"]

    # Strict provenance verification passes with __pycache__ still on disk.
    res = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]

    # Adding an unignored file inside `pkg` must trigger drift contradiction.
    (repo / "pkg/extra.py").write_bytes(b"x = 2\n")
    res_extra = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_extra["claims"]["C1"]["status"] == "contradiction", res_extra["claims"]["C1"]
    (repo / "pkg/extra.py").unlink()

    # Editing `.dvcignore` to hide the tracked member `mod.py` must NOT pass.
    (repo / ".dvcignore").write_text("**/__pycache__/\nmod.py\n", encoding="utf-8")
    res_hidden = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_hidden["claims"]["C1"]["status"] != "verified", res_hidden["claims"]["C1"]

    # Unsupported negation pattern `!foo` in `.dvcignore` must fail closed (`unverified`).
    (repo / ".dvcignore").write_text("**/__pycache__/\n!pkg/mod.py\n", encoding="utf-8")
    res_neg = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_neg["claims"]["C1"]["status"] == "unverified", res_neg["claims"]["C1"]


def test_multistage_dvc_whole_directory_output_handoff_verifies_and_catches_drift(
    tmp_path: Path,
) -> None:
    repo = _init_min_repo(tmp_path)
    s1_bytes = b"# stage 1\n"
    s2_bytes = b"# stage 2\n"
    d1_a = b"k,v\n1,10\n"
    d1_b = b"k,v\n2,20\n"
    d2_out = b"res\n42\n"
    (repo / "scripts/s1.py").write_bytes(s1_bytes)
    (repo / "scripts/s2.py").write_bytes(s2_bytes)
    (repo / "outputs/stage1").mkdir(parents=True)
    (repo / "outputs/stage1/a.csv").write_bytes(d1_a)
    (repo / "outputs/stage1/b.csv").write_bytes(d1_b)
    (repo / "outputs/stage2").mkdir(parents=True)
    (repo / "outputs/stage2/final.csv").write_bytes(d2_out)

    stage1_entries = [("a.csv", d1_a), ("b.csv", d1_b)]
    stage2_entries = [("final.csv", d2_out)]
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "discovery": {
                "cmd": "python3 scripts/s1.py",
                "deps": ["scripts/s1.py"],
                "outs": ["outputs/stage1"],
            },
            "validation": {
                "cmd": "python3 scripts/s2.py",
                "deps": ["scripts/s2.py", "outputs/stage1"],
                "outs": ["outputs/stage2"],
            },
        },
        stages_lock={
            "discovery": {
                "cmd": "python3 scripts/s1.py",
                "deps": [_dvc_lock_file_entry("scripts/s1.py", s1_bytes)],
                "outs": [_dvc_lock_dir_entry("outputs/stage1", stage1_entries)],
            },
            "validation": {
                "cmd": "python3 scripts/s2.py",
                "deps": [
                    _dvc_lock_file_entry("scripts/s2.py", s2_bytes),
                    _dvc_lock_dir_entry("outputs/stage1", stage1_entries),
                ],
                "outs": [_dvc_lock_dir_entry("outputs/stage2", stage2_entries)],
            },
        },
    )
    _export_dvc(repo)

    res = _verify(
        repo, _claim_doc("outputs/stage2/final.csv", script="scripts/s2.py")
    )
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]

    # Tampering with an upstream stage1 directory member must be caught as contradiction.
    (repo / "outputs/stage1/b.csv").write_bytes(b"k,v\n2,999\n")
    res_drift = _verify(
        repo, _claim_doc("outputs/stage2/final.csv", script="scripts/s2.py")
    )
    assert res_drift["claims"]["C1"]["status"] == "contradiction", res_drift["claims"]["C1"]


def test_multistage_dvc_member_of_upstream_directory_output_verifies_and_catches_drift(
    tmp_path: Path,
) -> None:
    repo = _init_min_repo(tmp_path)
    s1_bytes = b"# atlas\n"
    s2_bytes = b"# assess\n"
    ev_bytes = b"gene,score\nA,0.9\n"
    other_bytes = b"meta\n1\n"
    final_bytes = b"metric\n0.88\n"
    (repo / "scripts/s1.py").write_bytes(s1_bytes)
    (repo / "scripts/s2.py").write_bytes(s2_bytes)
    (repo / "outputs/atlas").mkdir(parents=True)
    (repo / "outputs/atlas/evidence.csv").write_bytes(ev_bytes)
    (repo / "outputs/atlas/other.csv").write_bytes(other_bytes)
    (repo / "outputs/final.csv").write_bytes(final_bytes)

    atlas_entries = [("evidence.csv", ev_bytes), ("other.csv", other_bytes)]
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "rebuild": {
                "cmd": "python3 scripts/s1.py",
                "deps": ["scripts/s1.py"],
                "outs": ["outputs/atlas"],
            },
            "assess": {
                "cmd": "python3 scripts/s2.py",
                "deps": ["scripts/s2.py", "outputs/atlas/evidence.csv"],
                "outs": ["outputs/final.csv"],
            },
        },
        stages_lock={
            "rebuild": {
                "cmd": "python3 scripts/s1.py",
                "deps": [_dvc_lock_file_entry("scripts/s1.py", s1_bytes)],
                "outs": [_dvc_lock_dir_entry("outputs/atlas", atlas_entries)],
            },
            "assess": {
                "cmd": "python3 scripts/s2.py",
                "deps": [
                    _dvc_lock_file_entry("scripts/s2.py", s2_bytes),
                    _dvc_lock_file_entry("outputs/atlas/evidence.csv", ev_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            },
        },
    )
    _export_dvc(repo)

    res = _verify(
        repo, _claim_doc("outputs/final.csv", script="scripts/s2.py")
    )
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]

    # Modifying `scripts/s1.py` (hop-2 upstream input) must still propagate contradiction.
    (repo / "scripts/s1.py").write_bytes(b"# modified atlas\n")
    res_up = _verify(
        repo, _claim_doc("outputs/final.csv", script="scripts/s2.py")
    )
    assert res_up["claims"]["C1"]["status"] == "contradiction", res_up["claims"]["C1"]


# ---------------------------------------------------------------------------
# Issue 3: extract_data_lineage_event set -e + heredoc & || { ...; exit 1; }
# ---------------------------------------------------------------------------


def _proven_scripts(cmd: str, cwd: Path, bash_exit: int | None = 0) -> list[Path]:
    dets = edle._detect_scripts_with_cwd(
        cmd, cwd, bash_exit=bash_exit, require_execution_evidence=True
    )
    return [d[0] for d in dets if isinstance(d[0], Path)]


def test_heredoc_with_set_e_and_or_error_brace_group_proves_execution(tmp_path: Path) -> None:
    repo = _init_min_repo(tmp_path)
    (repo / "analysis/pilot/scripts").mkdir(parents=True)
    run_sh = repo / "analysis/pilot/run.sh"
    run_sh.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    fit_py = repo / "analysis/pilot/scripts/fit.py"
    fit_py.write_text("print(1)\n", encoding="utf-8")

    # Real Codex idiom #1: set -e + cat heredoc + bash run.sh
    cmd1 = (
        "set -e\n"
        "cat > analysis/pilot/scripts/fit.py <<'END_OF_SOURCE'\n"
        "print(2)\n"
        "END_OF_SOURCE\n"
        "bash analysis/pilot/run.sh"
    )
    assert _proven_scripts(cmd1, repo, bash_exit=0) == [run_sh]
    # Nonzero or unknown exit under `set -e` must fail closed.
    assert _proven_scripts(cmd1, repo, bash_exit=1) == []
    assert _proven_scripts(cmd1, repo, bash_exit=None) == []

    # Real Codex idiom #2: set -euo pipefail + python heredoc + || { tail ...; exit 1; }; tail ...
    cmd2 = (
        "set -euo pipefail\n"
        "python3 - <<'PY'\n"
        "print('prep')\n"
        "PY\n"
        "bash analysis/pilot/run.sh > /tmp/out.log 2>&1 || { tail -12 /tmp/out.log; exit 1; }; tail -17 /tmp/out.log"
    )
    assert _proven_scripts(cmd2, repo, bash_exit=0) == [run_sh]
    assert _proven_scripts(cmd2, repo, bash_exit=1) == []

    # Without `set -e`, `bash run.sh || { tail -12 /tmp/out.log; exit 1; }` proves `run.sh`
    # even when `run.sh` failed (`bash_exit=1`), because `run.sh` is before `||`.
    cmd3 = "bash analysis/pilot/run.sh > /tmp/out.log 2>&1 || { tail -12 /tmp/out.log; exit 1; }"
    assert _proven_scripts(cmd3, repo, bash_exit=0) == [run_sh]
    assert _proven_scripts(cmd3, repo, bash_exit=1) == [run_sh]


def test_set_e_and_or_brace_group_adversarial_cases_fail_closed(tmp_path: Path) -> None:
    repo = _init_min_repo(tmp_path)
    a_sh = repo / "a.sh"
    b_sh = repo / "b.sh"
    a_sh.write_text("#!/usr/bin/env bash\necho a\n", encoding="utf-8")
    b_sh.write_text("#!/usr/bin/env bash\necho b\n", encoding="utf-8")

    # `set -n` / `set -o noexec` / `trap` with heredoc must fail closed even on exit 0.
    assert _proven_scripts("set -n\ncat <<'EOF'\nhi\nEOF\nbash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts("set -o noexec\ncat <<'EOF'\nhi\nEOF\nbash a.sh", repo, bash_exit=0) == []
    assert (
        _proven_scripts("set -e\ntrap 'exit 0' EXIT\ncat <<'EOF'\nhi\nEOF\nbash a.sh", repo, bash_exit=0)
        == []
    )

    # Script INSIDE `|| { ...; exit 1; }` must NEVER be credited as proven,
    # while `a.sh` before `||` IS proven.
    assert _proven_scripts("bash a.sh || { bash b.sh; exit 1; }", repo, bash_exit=0) == [a_sh]

    # Missing `;` before `}` is a bash syntax error -> must fail closed completely.
    assert _proven_scripts("bash a.sh || { tail -12 /tmp/out.log }", repo, bash_exit=0) == []

    # `exit 0` inside `|| { ... }` can short-circuit later commands with exit 0 -> fail closed.
    assert (
        _proven_scripts("bash a.sh || { tail -12 /tmp/out.log; exit 0; }; bash b.sh", repo, bash_exit=0)
        == []
    )

    # On nonzero exit, a command AFTER `|| { ...; exit 1; };` was NOT reached -> only `a.sh` proven.
    assert (
        _proven_scripts("bash a.sh || { tail -12 /tmp/out.log; exit 1; }; bash b.sh", repo, bash_exit=1)
        == [a_sh]
    )
    # On exit 0, `|| { ...; exit 1; }` did not exit -> both `a.sh` and `b.sh` proven.
    assert (
        _proven_scripts("bash a.sh || { tail -12 /tmp/out.log; exit 1; }; bash b.sh", repo, bash_exit=0)
        == [a_sh, b_sh]
    )

    # `cd` inside `|| { ... }` or `&& { ... }` or leading `{ ... }` must fail closed.
    assert _proven_scripts("bash a.sh || { cd sub; exit 1; }; bash b.sh", repo, bash_exit=0) == []
    assert _proven_scripts("false && { bash a.sh; }", repo, bash_exit=0) == []
    assert _proven_scripts("{ bash a.sh; }", repo, bash_exit=0) == []


# ---------------------------------------------------------------------------
# Issue 4: Diamond DVC DAG polynomial scaling & depth-limit preservation
# ---------------------------------------------------------------------------


def test_deep_diamond_dvc_dag_verifies_quickly_without_exponential_blowup(
    tmp_path: Path,
) -> None:
    repo = _init_min_repo(tmp_path)
    # 14-level diamond DAG where every stage i depends on BOTH stage i-1 AND stage i-2,
    # creating Fibonacci(14) * multiple tables distinct hop paths!
    stages_yaml: dict[str, Any] = {}
    stages_lock: dict[str, Any] = {}
    depth = 14
    for i in range(depth):
        script_rel = f"scripts/s{i}.py"
        out_rel = f"outputs/s{i}.csv"
        s_bytes = f"# s{i}\n".encode("utf-8")
        o_bytes = f"v\n{i}\n".encode("utf-8")
        (repo / script_rel).write_bytes(s_bytes)
        (repo / out_rel).write_bytes(o_bytes)
        deps = [script_rel]
        lock_deps = [_dvc_lock_file_entry(script_rel, s_bytes)]
        if i >= 1:
            p1 = f"outputs/s{i - 1}.csv"
            deps.append(p1)
            lock_deps.append(_dvc_lock_file_entry(p1, (repo / p1).read_bytes()))
        if i >= 2:
            p2 = f"outputs/s{i - 2}.csv"
            deps.append(p2)
            lock_deps.append(_dvc_lock_file_entry(p2, (repo / p2).read_bytes()))
        stages_yaml[f"s{i}"] = {"cmd": f"python3 {script_rel}", "deps": deps, "outs": [out_rel]}
        stages_lock[f"s{i}"] = {
            "cmd": f"python3 {script_rel}",
            "deps": lock_deps,
            "outs": [_dvc_lock_file_entry(out_rel, o_bytes)],
        }
    _seed_dvc_stage(repo, dvc_yaml_rel="dvc.yaml", stages_yaml=stages_yaml, stages_lock=stages_lock)
    _export_dvc(repo)

    claims = _claim_doc(
        [f"outputs/s{depth - 1}.csv", f"outputs/s{depth - 2}.csv"],
        script=f"scripts/s{depth - 1}.py",
    )
    t0 = time.perf_counter()
    res = _verify(repo, claims)
    elapsed = time.perf_counter() - t0
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert elapsed < 3.0, f"diamond DAG verification took {elapsed:.2f}s (expected < 3.0s)"


def test_diamond_dag_memoization_preserves_max_walk_depth_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_min_repo(tmp_path)
    # Shrink MAX_WALK_DEPTH to 4 for a fast deterministic test where node `base` is reached
    # at hop 2 (within depth) AND via a longer branch at hop 5 (exceeding depth 4!).
    monkeypatch.setattr(claim_declared_dag, "MAX_WALK_DEPTH", 4)
    stages_yaml: dict[str, Any] = {}
    stages_lock: dict[str, Any] = {}
    for name, prevs in [
        ("s0", []),
        ("s1", ["s0"]),
        ("s2", ["s1"]),
        ("s3", ["s2"]),
        ("s4", ["s3"]),
        ("top", ["s1", "s4"]),  # reaches s1 at hop 2, and s0 via s4->s3->s2->s1->s0 at hop 6!
    ]:
        script_rel = f"scripts/{name}.py"
        out_rel = f"outputs/{name}.csv"
        s_bytes = f"# {name}\n".encode("utf-8")
        o_bytes = f"v\n{name}\n".encode("utf-8")
        (repo / script_rel).write_bytes(s_bytes)
        (repo / out_rel).write_bytes(o_bytes)
        deps = [script_rel] + [f"outputs/{p}.csv" for p in prevs]
        lock_deps = [_dvc_lock_file_entry(script_rel, s_bytes)] + [
            _dvc_lock_file_entry(f"outputs/{p}.csv", (repo / f"outputs/{p}.csv").read_bytes())
            for p in prevs
        ]
        stages_yaml[name] = {"cmd": f"python3 {script_rel}", "deps": deps, "outs": [out_rel]}
        stages_lock[name] = {
            "cmd": f"python3 {script_rel}",
            "deps": lock_deps,
            "outs": [_dvc_lock_file_entry(out_rel, o_bytes)],
        }
    _seed_dvc_stage(repo, dvc_yaml_rel="dvc.yaml", stages_yaml=stages_yaml, stages_lock=stages_lock)
    _export_dvc(repo)

    res = _verify(repo, _claim_doc("outputs/top.csv", script="scripts/top.py"))
    assert res["claims"]["C1"]["status"] == "unverified", res["claims"]["C1"]
    assert any(
        "max-depth-exceeded" in str(u.get("message", ""))
        for u in res["claims"]["C1"].get("unverified", [])
    ), res["claims"]["C1"]


def test_single_pass_hashing_reads_dvc_dir_members_once_per_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_min_repo(tmp_path)
    (repo / "data_dir").mkdir(parents=True)
    blob = b"x" * 4096
    (repo / "data_dir/a.bin").write_bytes(blob)
    s_bytes = b"# run\n"
    t1_bytes = b"k\n1\n"
    t2_bytes = b"k\n2\n"
    (repo / "scripts/run.py").write_bytes(s_bytes)
    (repo / "outputs/t1.csv").write_bytes(t1_bytes)
    (repo / "outputs/t2.csv").write_bytes(t2_bytes)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": ["scripts/run.py", "data_dir"],
                "outs": ["outputs/t1.csv", "outputs/t2.csv"],
            }
        },
        stages_lock={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                    _dvc_lock_dir_entry("data_dir", [("a.bin", blob)]),
                ],
                "outs": [
                    _dvc_lock_file_entry("outputs/t1.csv", t1_bytes),
                    _dvc_lock_file_entry("outputs/t2.csv", t2_bytes),
                ],
            }
        },
    )
    _export_dvc(repo)

    real_read = os.read
    big_reads = 0

    def _counting_read(fd: int, n: int) -> bytes:
        nonlocal big_reads
        data = real_read(fd, n)
        if data == blob:
            big_reads += 1
        return data

    monkeypatch.setattr(os, "read", _counting_read)
    res = _verify(repo, _claim_doc(["outputs/t1.csv", "outputs/t2.csv"]))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert big_reads == 1, f"expected single-pass cached read (1), saw {big_reads}"


def test_snakemake_upstream_directory_output_still_fails_closed(tmp_path: Path) -> None:
    repo = _init_min_repo(tmp_path)
    (repo / ".living/log/declared-steps/snakemake").mkdir(parents=True)
    (repo / "outputs/smk_dir").mkdir(parents=True)
    (repo / "outputs/smk_dir/a.csv").write_bytes(b"a\n1\n")
    final_bytes = b"r\n2\n"
    (repo / "outputs/final.csv").write_bytes(final_bytes)
    s_bytes = b"# s\n"
    (repo / "scripts/run.py").write_bytes(s_bytes)
    _write_json(
        repo / ".living/log/declared-steps/snakemake/stage1.json",
        {
            "schema": eds.SCHEMA,
            "tool": "snakemake",
            "steps": [
                {
                    "step_id": "snakemake:stage1",
                    "tool": "snakemake",
                    "step": "stage1",
                    "workflow_file": "Snakefile",
                    "inputs": [],
                    "outputs": [
                        {
                            "path": "outputs/smk_dir",
                            "sha256": None,
                            "size_bytes": None,
                            "hash_status": "directory",
                        }
                    ],
                }
            ],
        },
    )
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": ["scripts/run.py", "outputs/smk_dir/a.csv"],
                "outs": ["outputs/final.csv"],
            }
        },
        stages_lock={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                    _dvc_lock_file_entry("outputs/smk_dir/a.csv", b"a\n1\n"),
                ],
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            }
        },
    )
    _export_dvc(repo)
    res = _verify(repo, _claim_doc("outputs/final.csv"))
    assert res["claims"]["C1"]["status"] == "unverified", res["claims"]["C1"]
    assert any(
        "upstream-directory-output" in str(u.get("message", ""))
        for u in res["claims"]["C1"].get("unverified", [])
    ), res["claims"]["C1"]


# ---------------------------------------------------------------------------
# Issue 5: io_observer.starts_background_job false positives
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        (
            "set -e\n"
            "cat > analysis/pilot/dvc.yaml <<'END_OF_SOURCE'\n"
            "stages:\n"
            "  fit:\n"
            "    cmd: python3 fit.py\n"
            "END_OF_SOURCE\n"
            "cat > analysis/pilot/scripts/fit.py <<'END_OF_SOURCE'\n"
            "mask = a & b\n"
            "END_OF_SOURCE\n"
            ".venv/bin/scilintr analysis/pilot; "
            "bash analysis/pilot/run.sh > /tmp/out.log 2>&1 || { tail -12 /tmp/out.log; exit 1; }"
        ),
        (
            "P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; D=analysis/x; "
            "cat >\"$D/README.md\" <<'MD'\n"
            "Notes & summary\n"
            "MD\n"
            "bash \"$D/run.sh\" >\"$D/run.log\" 2>&1"
        ),
    ],
)
def test_background_detector_allows_scilintr_and_quoted_var_log_redir_beside_dot_sh(
    command: str,
) -> None:
    assert not io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nscilintr evil.py > run.sh && bash run.sh",
        (
            "D=analysis/x; cat >\"$D/README.md\" <<'MD'\n"
            "sleep 10 &\n"
            "MD\n"
            "echo 'bash x' >\"$D/run.sh\" && bash \"$D/run.sh\""
        ),
        (
            "P=$(cat .mycelium/plugin-root; echo evil); D=analysis/x; "
            "cat >\"$D/README.md\" <<'MD'\n"
            "sleep 10 &\n"
            "MD\n"
            "bash \"$D/run.sh\" >\"$D/run.log\" 2>&1"
        ),
    ],
)
def test_background_detector_still_blocks_unsafe_scilintr_and_var_redir_attacks(
    command: str,
) -> None:
    assert io.starts_background_job(command)
