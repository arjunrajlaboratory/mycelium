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
    snap_after_seq: int | None = None,
    status: str = "overlap",
    changes: dict[str, Any],
    overlapping: list[dict[str, Any]] | None = None,
    expired: bool = False,
    end_reason: str | None = None,
    tool: str = "Bash",
    repo_root: Path,
) -> dict[str, Any]:
    journal: dict[str, Any] = {"id": journal_id, "pre_seq": pre_seq, "post_seq": post_seq}
    if snap_after_seq is not None:
        journal["snap_after_seq"] = snap_after_seq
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
    # while `dvc repro` runs across [4269, 4318], begins its post-call walk after seq
    # 4307 (`snap_after_seq=4307`), and observes `table_bytes` on disk.
    obs_del = _obs_record(
        obs_id="exec-del",
        pre_seq=4306,
        post_seq=4307,
        snap_after_seq=4306,
        changes={"deleted": [{"path": "outputs/table.csv"}]},
        overlapping=[{"host": "codex", "session": "sess-1", "call": "exec-repro"}],
        repo_root=repo,
    )
    obs_repro = _obs_record(
        obs_id="exec-repro",
        pre_seq=4269,
        post_seq=4318,
        snap_after_seq=4307,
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
        "missing_snap_after_seq",
        "snap_after_before_delete_close",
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
    write_snap_after: int | None = 4307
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
    elif case == "missing_snap_after_seq":
        write_snap_after = None
    elif case == "snap_after_before_delete_close":
        write_snap_after = 4306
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
        snap_after_seq=4306,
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
        snap_after_seq=write_snap_after,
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

    # Under Tier-1 Authoritative Declared Provenance, a clean `matches-run` DVC proof
    # matching live disk bytes + inputs verifies cleanly over ambient hook overlap,
    # background, expiry, and draft-write noise.
    res = _verify(repo, _claim_doc("outputs/table.csv"))
    assert res["claims"]["C1"]["status"] == "verified", (case, res["claims"]["C1"])
    assert res["claims"]["C1"]["tables"][0]["code"] == "declared_tool_verified"

    # Without Tier-1 declared proof (pure Tier-2 observed path), the exact same
    # overlapping/background/expired observation cases MUST still stay `unverified`!
    import shutil

    shutil.rmtree(repo / ".living" / "log" / "declared-steps")
    res_obs_only = _verify(repo, _claim_doc("outputs/table.csv"))
    assert res_obs_only["claims"]["C1"]["status"] == "unverified", (case, res_obs_only["claims"]["C1"])


def test_real_io_observer_snap_after_seq_distinguishes_dvc_unlink_from_late_delete_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P2 #8: Real `io_observer.pre()`/`post()` calls must supersede a concurrent
    read-only deletion that closed BEFORE the writer started snapshotting, while
    failing closed (`unknown`/`order-unproven`) if a concurrent deleter removes the
    file and closes BETWEEN the writer's snapshot and the writer's journal close."""
    # Case 1: Positive — DVC unlinks, concurrent reader observes deletion and closes,
    # DVC writes new bytes and then runs post() (snap_after_seq >= del.post_seq).
    repo1 = _init_min_repo(tmp_path / "pos")
    sd1 = repo1 / ".mycelium"
    target1 = repo1 / "outputs/table.csv"
    target1.write_bytes(b"old\n")
    io.pre(sd1, host="codex", session="s1", call_id="c-dvc", tool="Bash", repo_root=repo1, snapshot=True)
    io.pre(sd1, host="codex", session="s1", call_id="c-ro", tool="Bash", repo_root=repo1, snapshot=True)
    target1.unlink()
    obs_del = io.post(
        sd1, host="codex", session="s1", call_id="c-ro", tool="Bash",
        repo_root=repo1, bash_cmd="ls outputs", bash_exit=0,
    )
    assert obs_del is not None
    target1.write_bytes(b"new\n")
    obs_dvc = io.post(
        sd1, host="codex", session="s1", call_id="c-dvc", tool="Bash",
        repo_root=repo1, bash_cmd="dvc repro", bash_exit=0,
    )
    assert obs_dvc is not None
    assert obs_dvc["journal"]["snap_after_seq"] >= obs_del["journal"]["post_seq"]
    idx1 = li.load(repo1, sd1)
    by_call1 = {w["call"]: w for w in idx1.writes_at("outputs/table.csv")}
    del_k1 = next(k for k in by_call1 if k.endswith("c-ro"))
    assert idx1.record_status(by_call1[del_k1])["status"] == "superseded"

    # Case 2: Negative (Codex R2 #8 exact repro) — writer hashes file FIRST, then
    # concurrent deleter deletes file & closes BEFORE writer closes its journal.
    repo2 = _init_min_repo(tmp_path / "neg")
    sd2 = repo2 / ".mycelium"
    target2 = repo2 / "outputs/table.csv"
    target2.write_bytes(b"old\n")
    io.pre(sd2, host="codex", session="s1", call_id="c-writer", tool="Bash", repo_root=repo2, snapshot=True)
    io.pre(sd2, host="codex", session="s1", call_id="c-del", tool="Bash", repo_root=repo2, snapshot=True)
    target2.write_bytes(b"updated\n")

    real_walk = io.walk
    interleaved = False

    def _interleaving_walk(root: Path, *args: Any, **kwargs: Any):
        nonlocal interleaved
        snap = real_walk(root, *args, **kwargs)
        if not interleaved and root == repo2:
            interleaved = True
            target2.unlink()
            io.post(
                sd2, host="codex", session="s1", call_id="c-del", tool="Bash",
                repo_root=repo2, bash_cmd="rm outputs/table.csv", bash_exit=0,
            )
        return snap

    monkeypatch.setattr(io, "walk", _interleaving_walk)
    obs_w2 = io.post(
        sd2, host="codex", session="s1", call_id="c-writer", tool="Bash",
        repo_root=repo2, bash_cmd="python3 write.py", bash_exit=0,
    )
    assert interleaved and obs_w2 is not None
    assert not target2.exists()
    idx2 = li.load(repo2, sd2)
    by_call2 = {w["call"]: w for w in idx2.writes_at("outputs/table.csv")}
    del_k2 = next(k for k in by_call2 if k.endswith("c-del"))
    st_del2 = idx2.record_status(by_call2[del_k2])
    assert st_del2["status"] == "unknown", st_del2
    assert "order-unproven" in st_del2["reasons"], st_del2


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

    # Without `set -e`, `bash run.sh > ... || { tail ...; exit 1; }` proves `run.sh`
    # on `bash_exit=0` (proving neither redirection nor `run.sh` failed) and fails
    # closed on nonzero/unknown exit (since redirection failure before launch exits 1).
    cmd3 = "bash analysis/pilot/run.sh > /tmp/out.log 2>&1 || { tail -12 /tmp/out.log; exit 1; }"
    assert _proven_scripts(cmd3, repo, bash_exit=0) == [run_sh]
    assert _proven_scripts(cmd3, repo, bash_exit=1) == []
    assert _proven_scripts(cmd3, repo, bash_exit=None) == []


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

    # Script INSIDE `|| { ...; exit 1; }` fails the strict positive diagnostic allowlist -> fail closed.
    assert _proven_scripts("bash a.sh || { bash b.sh; exit 1; }", repo, bash_exit=0) == []

    # Missing `;` before `}` is a bash syntax error -> must fail closed completely.
    assert _proven_scripts("bash a.sh || { tail -12 /tmp/out.log }", repo, bash_exit=0) == []

    # `exit 0` inside `|| { ... }` can short-circuit later commands with exit 0 -> fail closed.
    assert (
        _proven_scripts("bash a.sh || { tail -12 /tmp/out.log; exit 0; }; bash b.sh", repo, bash_exit=0)
        == []
    )

    # On nonzero exit, a blanked `|| { ...; exit 1; }` command fails closed completely
    # (cannot distinguish redirection failure before `a.sh` from post-launch failure).
    assert (
        _proven_scripts("bash a.sh || { tail -12 /tmp/out.log; exit 1; }; bash b.sh", repo, bash_exit=1)
        == []
    )
    # On exit 0, ONLY commands directly guarded by `|| { ...; exit <1..255>; }` are credited
    # (unguarded sibling commands whose redirection could have failed without triggering `exit 1`
    # are withheld).
    assert (
        _proven_scripts("bash a.sh || { tail -12 /tmp/out.log; exit 1; }; bash b.sh", repo, bash_exit=0)
        == [a_sh]
    )
    # Safe diagnostic pipelines & stderr redirections inside `|| { ...; exit 1; }` stay supported.
    assert (
        _proven_scripts(
            'bash a.sh || { echo "failed" >&2; cat /tmp/out.log | head -n 5; exit 1; }; tail -5 /tmp/out.log',
            repo,
            bash_exit=0,
        )
        == [a_sh]
    )
    # Whitespace-separated comment after `}` is valid POSIX; adjacent `}#comment` is a syntax error!
    assert (
        _proven_scripts("bash a.sh || { echo failed; exit 1; } # comment", repo, bash_exit=0)
        == [a_sh]
    )
    # R2 P1 #6: `}#comment` without intervening whitespace is a single shell word -> fail closed.
    assert _proven_scripts("bash a.sh || { echo failed; exit 1; }#comment", repo, bash_exit=2) == []
    assert _proven_scripts("bash a.sh || { echo failed; exit 1; }#comment", repo, bash_exit=0) == []

    # R2 P1 #5: Non-heredoc commands with blanked fallback must undergo full builtin/control audit.
    assert _proven_scripts("exit 0; bash a.sh || { echo failed; exit 1; }", repo, bash_exit=0) == []
    assert _proven_scripts("set -n\nbash a.sh || { echo failed; exit 1; }", repo, bash_exit=0) == []
    assert (
        _proven_scripts("set -e; false; bash a.sh || { echo failed; exit 1; }", repo, bash_exit=1)
        == []
    )
    assert (
        _proven_scripts('tr""ap "exit 0" ERR; false || { false; exit 1; }; bash a.sh', repo, bash_exit=0)
        == []
    )

    # R2 P1 #7: Fallback without trailing `exit <1..255>` can mask failed redirection to exit 0 -> fail closed.
    assert (
        _proven_scripts(
            "set -e\ncat <<'EOF'\nok\nEOF\nbash a.sh > logs/out.log || { echo failed; }",
            repo,
            bash_exit=0,
        )
        == []
    )
    assert _proven_scripts("bash a.sh > logs/out.log || { echo failed; }", repo, bash_exit=0) == []

    # R3/R4/R5/R6 P1 #1: Pipelines, chained `||`, and unguarded `;`/`&&` lists never get false credit.
    assert _proven_scripts("bash a.sh < missing.csv | tail -12 || { exit 1; }", repo, bash_exit=0) == []
    assert _proven_scripts("bash a.sh < missing.csv |& tail -12 || { exit 1; }", repo, bash_exit=0) == []
    assert (
        _proven_scripts("bash a.sh < missing.csv | cat && true || { exit 1; }", repo, bash_exit=0)
        == []
    )
    assert (
        _proven_scripts("bash a.sh < missing.csv || bash b.sh || { exit 1; }", repo, bash_exit=0)
        == []
    )
    assert (
        _proven_scripts("bash a.sh < missing.csv & bash b.sh || { exit 1; }", repo, bash_exit=0)
        == []
    )
    # Earlier unguarded commands (whether `||`, `|`, `&&`, or bare `;`) are NEVER credited when
    # a later command has `|| { exit 1; }`; ONLY the guarded `b.sh` (which provably succeeded) is.
    assert (
        _proven_scripts(
            "set -e; bash a.sh < missing.csv || echo skipped; bash b.sh || { exit 1; }",
            repo,
            bash_exit=0,
        )
        == [b_sh]
    )
    assert (
        _proven_scripts(
            "set -e; bash a.sh < missing.csv | tail -12; bash b.sh || { exit 1; }",
            repo,
            bash_exit=0,
        )
        == [b_sh]
    )
    assert (
        _proven_scripts(
            "set -e; bash a.sh < missing.csv && echo OK; bash b.sh || { exit 1; }",
            repo,
            bash_exit=0,
        )
        == [b_sh]
    )
    assert (
        _proven_scripts(
            "bash a.sh < missing.csv; bash b.sh || { exit 1; }",
            repo,
            bash_exit=0,
        )
        == [b_sh]
    )
    assert (
        _proven_scripts(
            "bash a.sh > /tmp/o1.log 2>&1 || { tail -5 /tmp/o1.log; exit 1; }; "
            "bash b.sh > /tmp/o2.log 2>&1 || { tail -5 /tmp/o2.log; exit 1; }",
            repo,
            bash_exit=0,
        )
        == [a_sh, b_sh]
    )

    # `cd` inside `|| { ... }` or `&& { ... }` or leading `{ ... }` must fail closed.
    assert _proven_scripts("bash a.sh || { cd sub; exit 1; }; bash b.sh", repo, bash_exit=0) == []
    assert _proven_scripts("false && { bash a.sh; }", repo, bash_exit=0) == []
    assert _proven_scripts("{ bash a.sh; }", repo, bash_exit=0) == []

    # R1 P1 #5: xtrace-only `set -x` / `set -o xtrace` with heredoc must require bash_exit == 0.
    for xtrace_cmd in (
        "set -x\ncat <<'EOF'\nhi\nEOF\nbash a.sh",
        "set -o xtrace\ncat <<'EOF'\nhi\nEOF\nbash a.sh",
    ):
        assert _proven_scripts(xtrace_cmd, repo, bash_exit=0) == [a_sh]
        assert _proven_scripts(xtrace_cmd, repo, bash_exit=1) == []
        assert _proven_scripts(xtrace_cmd, repo, bash_exit=None) == []

    # R1 P1 #6: launcher prefixes (`time`, `env`) inside fallback must not bypass command validation.
    assert _proven_scripts("false || { time exit 0; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts("false || { time cd sub; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts("false || { env exit 0; }; bash a.sh", repo, bash_exit=0) == []

    # R1 P1 #7: malformed fallback syntax (`;;`, `| ;`, escaped `\;`, quoted `;`) must fail closed.
    assert _proven_scripts("bash a.sh || { echo fail;; }; bash b.sh", repo, bash_exit=2) == []
    assert _proven_scripts("bash a.sh || { echo fail;; }; bash b.sh", repo, bash_exit=0) == []
    assert _proven_scripts("bash a.sh || { echo fail | ; }; bash b.sh", repo, bash_exit=0) == []
    assert _proven_scripts("bash a.sh || { echo fail\\; }; bash b.sh", repo, bash_exit=0) == []
    assert _proven_scripts('bash a.sh || { echo fail ";" }; bash b.sh', repo, bash_exit=0) == []
    assert _proven_scripts("bash a.sh || { ; echo fail; }; bash b.sh", repo, bash_exit=0) == []

    # R1 P1 #8: Unicode digits & oversized exit codes must fail closed without raising ValueError.
    assert _proven_scripts("false || { exit \u00b2; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts(f"false || {{ exit {'9' * 5000}; }}; bash a.sh", repo, bash_exit=0) == []

    # R1 P2 #9: `trap` must reject fallback blanking even without an explicit `exit` inside `{ ... }`.
    assert (
        _proven_scripts("trap 'exit 0' ERR; false || { false; }; bash a.sh", repo, bash_exit=0)
        == []
    )

    # Extra shell-state hardening inside `|| { ...; }`: no variable mutation, file writes, or piped exit.
    assert _proven_scripts("false || { printf -v PATH /bad; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts("false || { PATH=/bad; echo x; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts("false || { echo evil > a.sh; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts('false || { echo "${X:=bad}"; }; bash a.sh', repo, bash_exit=0) == []
    assert _proven_scripts("false || { exit 1 | true; }; bash a.sh", repo, bash_exit=0) == []
    assert _proven_scripts("set -e; false || { false; }; bash a.sh", repo, bash_exit=1) == []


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


# ---------------------------------------------------------------------------
# Round-1 Codex review regression tests (P1 #1-#4, P2 #10-#11)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reverse_order", [False, True])
def test_producer_with_two_dir_outputs_catches_drift_and_nested_dvcignore_in_both_orders(
    tmp_path: Path, reverse_order: bool
) -> None:
    """R1 P1 #1: Producer P outputs A/ and B/; consumer depends on A/x.csv and B/y.csv.
    Adding B/extra.txt or nested B/.dvcignore must be caught identically in BOTH input orders."""
    repo = _init_min_repo(tmp_path)
    s1_bytes = b"# produce A and B\n"
    s2_bytes = b"# consume A/x.csv and B/y.csv\n"
    ax_bytes = b"a\n1\n"
    by_bytes = b"b\n2\n"
    final_bytes = b"r\n3\n"
    (repo / "scripts/s1.py").write_bytes(s1_bytes)
    (repo / "scripts/s2.py").write_bytes(s2_bytes)
    (repo / "outputs/A").mkdir(parents=True)
    (repo / "outputs/B").mkdir(parents=True)
    (repo / "outputs/A/x.csv").write_bytes(ax_bytes)
    (repo / "outputs/B/y.csv").write_bytes(by_bytes)
    (repo / "outputs/final.csv").write_bytes(final_bytes)
    (repo / "params.yaml").write_text("alpha: 1\n", encoding="utf-8")

    c_deps = ["scripts/s2.py", "outputs/A/x.csv", "outputs/B/y.csv"]
    c_lock_deps = [
        _dvc_lock_file_entry("scripts/s2.py", s2_bytes),
        _dvc_lock_file_entry("outputs/A/x.csv", ax_bytes),
        _dvc_lock_file_entry("outputs/B/y.csv", by_bytes),
    ]
    if reverse_order:
        c_deps = ["scripts/s2.py", "outputs/B/y.csv", "outputs/A/x.csv"]
        c_lock_deps = [
            _dvc_lock_file_entry("scripts/s2.py", s2_bytes),
            _dvc_lock_file_entry("outputs/B/y.csv", by_bytes),
            _dvc_lock_file_entry("outputs/A/x.csv", ax_bytes),
        ]

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "produce": {
                "cmd": "python3 scripts/s1.py",
                "deps": ["scripts/s1.py"],
                "params": ["alpha"],
                "outs": ["outputs/A", "outputs/B"],
            },
            "consume": {
                "cmd": "python3 scripts/s2.py",
                "deps": c_deps,
                "outs": ["outputs/final.csv"],
            },
        },
        stages_lock={
            "produce": {
                "cmd": "python3 scripts/s1.py",
                "deps": [_dvc_lock_file_entry("scripts/s1.py", s1_bytes)],
                "params": {"params.yaml": {"alpha": 1}},
                "outs": [
                    _dvc_lock_dir_entry("outputs/A", [("x.csv", ax_bytes)]),
                    _dvc_lock_dir_entry("outputs/B", [("y.csv", by_bytes)]),
                ],
            },
            "consume": {
                "cmd": "python3 scripts/s2.py",
                "deps": c_lock_deps,
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            },
        },
    )
    _export_dvc(repo)

    res_clean = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
    assert res_clean["claims"]["C1"]["status"] == "verified", res_clean["claims"]["C1"]

    # Adding B/extra.txt after export must produce contradiction regardless of input order.
    extra = repo / "outputs/B/extra.txt"
    extra.write_bytes(b"stray\n")
    res_extra = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
    assert res_extra["claims"]["C1"]["status"] == "contradiction", res_extra["claims"]["C1"]
    extra.unlink()

    # Adding a nested `.dvcignore` inside B/ must fail closed (`unverified`) in BOTH orders.
    nested_ign = repo / "outputs/B/.dvcignore"
    nested_ign.write_text("*.tmp\n", encoding="utf-8")
    res_ign = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
    assert res_ign["claims"]["C1"]["status"] == "unverified", res_ign["claims"]["C1"]


def test_malformed_upstream_directory_records_fail_closed(tmp_path: Path) -> None:
    """R1 P1 #2: Mutating upstream directory record's `hash_status` to `unverified`/`invalid`
    or replacing `members` with `[]` while keeping a nonempty `.dir` MD5 must never verify."""
    repo = _init_min_repo(tmp_path)
    s1_bytes = b"# s1\n"
    s2_bytes = b"# s2\n"
    ev_bytes = b"k,v\n1,2\n"
    final_bytes = b"r\n9\n"
    (repo / "scripts/s1.py").write_bytes(s1_bytes)
    (repo / "scripts/s2.py").write_bytes(s2_bytes)
    (repo / "outputs/atlas").mkdir(parents=True)
    (repo / "outputs/atlas/ev.csv").write_bytes(ev_bytes)
    (repo / "outputs/final.csv").write_bytes(final_bytes)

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
                "deps": ["scripts/s2.py", "outputs/atlas/ev.csv"],
                "outs": ["outputs/final.csv"],
            },
        },
        stages_lock={
            "rebuild": {
                "cmd": "python3 scripts/s1.py",
                "deps": [_dvc_lock_file_entry("scripts/s1.py", s1_bytes)],
                "outs": [_dvc_lock_dir_entry("outputs/atlas", [("ev.csv", ev_bytes)])],
            },
            "assess": {
                "cmd": "python3 scripts/s2.py",
                "deps": [
                    _dvc_lock_file_entry("scripts/s2.py", s2_bytes),
                    _dvc_lock_file_entry("outputs/atlas/ev.csv", ev_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            },
        },
    )
    _export_dvc(repo)
    assert _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))["claims"]["C1"][
        "status"
    ] == "verified"

    exp_path = repo / ".living/log/declared-steps/dvc/dvc.yaml.json"
    orig_doc = json.loads(exp_path.read_text(encoding="utf-8"))

    for bad_status in ("unverified", "invalid"):
        mutated = json.loads(json.dumps(orig_doc))
        for st in mutated["steps"]:
            if st["step"] == "rebuild":
                st["outputs"][0]["hash_status"] = bad_status
        _write_json(exp_path, mutated)
        res = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
        assert res["claims"]["C1"]["status"] == "unverified", (bad_status, res["claims"]["C1"])

    # Empty `members: []` with nonempty `.dir` MD5 must keep the prefix edge and fail closed.
    mutated_empty = json.loads(json.dumps(orig_doc))
    for st in mutated_empty["steps"]:
        if st["step"] == "rebuild":
            st["outputs"][0]["members"] = []
    _write_json(exp_path, mutated_empty)
    res_empty = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
    assert res_empty["claims"]["C1"]["status"] == "unverified", res_empty["claims"]["C1"]

    # R2 P1 #1: Mutating output or member `hash_status` to None/"external"/"unresolved" must
    # NOT silently drop the upstream producer edge even after modifying upstream script!
    (repo / "scripts/s1.py").write_bytes(b"# tampered upstream script\n")
    for bad_status in (None, "external", "unresolved"):
        mut_out = json.loads(json.dumps(orig_doc))
        for st in mut_out["steps"]:
            if st["step"] == "rebuild":
                st["outputs"][0]["hash_status"] = bad_status
        _write_json(exp_path, mut_out)
        res_out = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
        assert res_out["claims"]["C1"]["status"] != "verified", ("out", bad_status, res_out["claims"]["C1"])

        mut_mem = json.loads(json.dumps(orig_doc))
        for st in mut_mem["steps"]:
            if st["step"] == "rebuild":
                st["outputs"][0]["members"][0]["hash_status"] = bad_status
        _write_json(exp_path, mut_mem)
        res_mem = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
        assert res_mem["claims"]["C1"]["status"] != "verified", ("member", bad_status, res_mem["claims"]["C1"])

    # R2 P1 #4 & R3 P2 #5: Lone Unicode surrogate in directory member OR directory output's
    # own path must NOT crash with UnicodeEncodeError (across directory/null/external statuses).
    for surrogate_name in ("outputs/atlas/\udcff.csv", "outputs/atlas/\ud800.csv"):
        mut_surr = json.loads(json.dumps(orig_doc))
        for st in mut_surr["steps"]:
            if st["step"] == "rebuild":
                st["outputs"][0]["members"][0]["path"] = surrogate_name
        # Write raw escaped JSON (since UTF-8 encoding lone surrogates would fail on write).
        exp_path.write_text(json.dumps(mut_surr, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        res_surr = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
        assert res_surr["claims"]["C1"]["status"] != "verified", (surrogate_name, res_surr["claims"]["C1"])

    for bad_status in ("directory", None, "external"):
        mut_out_surr = json.loads(json.dumps(orig_doc))
        for st in mut_out_surr["steps"]:
            if st["step"] == "rebuild":
                st["outputs"][0]["path"] = "outputs/\ud800"
                st["outputs"][0]["hash_status"] = bad_status
        exp_path.write_text(json.dumps(mut_out_surr, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        res_out_surr = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
        # R4 P1 #2: Must NEVER verify when an upstream output path is malformed/non-UTF-8!
        assert res_out_surr["claims"]["C1"]["status"] == "unverified", (
            bad_status,
            res_out_surr["claims"]["C1"],
        )

    # R5 P1 #2: Same non-UTF-8 surrogate check must also catch non-directory file outputs
    # even when `hash_status` is mutated to "external", None, or "unresolved".
    for bad_status in ("external", None, "unresolved"):
        mut_file_surr = json.loads(json.dumps(orig_doc))
        for st in mut_file_surr["steps"]:
            if st["step"] == "rebuild":
                st["outputs"] = [
                    {
                        "path": "outputs/\ud800",
                        "hash_status": bad_status,
                        "sha256": None,
                        "size_bytes": None,
                    }
                ]
        exp_path.write_text(json.dumps(mut_file_surr, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        res_file_surr = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
        assert res_file_surr["claims"]["C1"]["status"] == "unverified", (
            "file-surr",
            bad_status,
            res_file_surr["claims"]["C1"],
        )


def test_ancestor_dvcignore_mutation_mid_claim_fails_snapshot_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 P1 #3: Editing (or creating) an ancestor `.dvcignore` right after it is loaded and
    before directory hashing completes must be caught by snapshot consistency."""
    repo = _init_min_repo(tmp_path)
    dvcign = repo / ".dvcignore"
    dvcign.write_text("*.tmp\n", encoding="utf-8")
    (repo / "pkg").mkdir(parents=True)
    mod_bytes = b"x = 1\n"
    (repo / "pkg/mod.py").write_bytes(mod_bytes)
    (repo / "pkg/foo.tmp").write_bytes(b"ignored\n")
    s_bytes = b"# run\n"
    t_bytes = b"v\n1\n"
    (repo / "scripts/run.py").write_bytes(s_bytes)
    (repo / "outputs/out.csv").write_bytes(t_bytes)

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
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/out.csv", t_bytes)],
            }
        },
    )
    _export_dvc(repo)
    assert _verify(repo, _claim_doc("outputs/out.csv"))["claims"]["C1"]["status"] == "verified"

    real_loader = eds.load_dvcignore_for_dir_with_probes
    fired = False

    def _mutating_loader(root: Path, dir_rel: str):
        nonlocal fired
        res = real_loader(root, dir_rel)
        if not fired:
            fired = True
            # Remove the `*.tmp` rule immediately after load, before directory hashing finishes.
            dvcign.write_text("# cleared\n", encoding="utf-8")
        return res

    monkeypatch.setattr(eds, "load_dvcignore_for_dir_with_probes", _mutating_loader)
    res_race = _verify(repo, _claim_doc("outputs/out.csv"))
    assert fired
    assert res_race["claims"]["C1"]["status"] != "verified", res_race["claims"]["C1"]

    # Also test creating a brand-new `.dvcignore` mid-claim when none existed at load time.
    dvcign.unlink()
    (repo / "pkg/foo.tmp").unlink()
    fired_create = False

    def _creating_loader(root: Path, dir_rel: str):
        nonlocal fired_create
        res = real_loader(root, dir_rel)
        if not fired_create:
            fired_create = True
            dvcign.write_text("*.tmp\n", encoding="utf-8")
        return res

    monkeypatch.setattr(eds, "load_dvcignore_for_dir_with_probes", _creating_loader)
    res_create = _verify(repo, _claim_doc("outputs/out.csv"))
    assert fired_create
    assert res_create["claims"]["C1"]["status"] != "verified", res_create["claims"]["C1"]


def test_dvcignore_trailing_doublestar_does_not_exclude_regular_file(tmp_path: Path) -> None:
    """R1 P1 #4: `outputs/A/extra.txt/**` must NOT match regular file `outputs/A/extra.txt`,
    while `outputs/A/ignored_dir/**` DOES exclude children inside `outputs/A/ignored_dir/`."""
    repo = _init_min_repo(tmp_path)
    (repo / ".dvcignore").write_text(
        "outputs/A/extra.txt/**\noutputs/A/ignored_dir/**\n", encoding="utf-8"
    )
    (repo / "outputs/A/ignored_dir").mkdir(parents=True)
    x_bytes = b"a\n1\n"
    (repo / "outputs/A/x.csv").write_bytes(x_bytes)
    (repo / "outputs/A/ignored_dir/child.txt").write_bytes(b"ignored child\n")
    s_bytes = b"# run\n"
    t_bytes = b"r\n1\n"
    (repo / "scripts/run.py").write_bytes(s_bytes)
    (repo / "outputs/out.csv").write_bytes(t_bytes)

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "run": {
                "cmd": "python3 scripts/run.py",
                "deps": ["outputs/A", "scripts/run.py"],
                "outs": ["outputs/out.csv"],
            }
        },
        stages_lock={
            "run": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_dir_entry("outputs/A", [("x.csv", x_bytes)]),
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/out.csv", t_bytes)],
            }
        },
    )
    _export_dvc(repo)

    # Positive: `outputs/A/ignored_dir/child.txt` is inside `ignored_dir/**` -> verified.
    res_ok = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_ok["claims"]["C1"]["status"] == "verified", res_ok["claims"]["C1"]

    # Negative: regular file `outputs/A/extra.txt` must NOT be excluded by `outputs/A/extra.txt/**`.
    (repo / "outputs/A/extra.txt").write_bytes(b"sneaky\n")
    res_bad = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_bad["claims"]["C1"]["status"] == "contradiction", res_bad["claims"]["C1"]


def test_cached_chain_findings_preserve_per_table_hop_and_via(tmp_path: Path) -> None:
    """R1 P2 #10: With T1 -> P (hop 2) and T2 -> Q -> P (hop 3) in one claim, cached
    sub-findings of P must materialize with hop 2 for T1 and hop 3 (with Q's via) for T2."""
    repo = _init_min_repo(tmp_path)
    (repo / "data").mkdir(parents=True)
    raw_bytes = b"raw\n1\n"
    sp_bytes = b"# P\n"
    sq_bytes = b"# Q\n"
    st1_bytes = b"# T1\n"
    st2_bytes = b"# T2\n"
    p_out = b"p\n1\n"
    q_out = b"q\n1\n"
    t1_out = b"t1\n1\n"
    t2_out = b"t2\n1\n"
    for rel, content in [
        ("data/raw.csv", raw_bytes),
        ("scripts/p.py", sp_bytes),
        ("scripts/q.py", sq_bytes),
        ("scripts/t1.py", st1_bytes),
        ("scripts/t2.py", st2_bytes),
        ("outputs/p.csv", p_out),
        ("outputs/q.csv", q_out),
        ("outputs/t1.csv", t1_out),
        ("outputs/t2.csv", t2_out),
    ]:
        (repo / rel).write_bytes(content)

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "P": {"cmd": "python3 scripts/p.py", "deps": ["scripts/p.py", "data/raw.csv"], "outs": ["outputs/p.csv"]},
            "Q": {"cmd": "python3 scripts/q.py", "deps": ["scripts/q.py", "outputs/p.csv"], "outs": ["outputs/q.csv"]},
            "T1": {"cmd": "python3 scripts/t1.py", "deps": ["scripts/t1.py", "outputs/p.csv"], "outs": ["outputs/t1.csv"]},
            "T2": {"cmd": "python3 scripts/t2.py", "deps": ["scripts/t2.py", "outputs/q.csv"], "outs": ["outputs/t2.csv"]},
        },
        stages_lock={
            "P": {
                "cmd": "python3 scripts/p.py",
                "deps": [_dvc_lock_file_entry("scripts/p.py", sp_bytes), _dvc_lock_file_entry("data/raw.csv", raw_bytes)],
                "outs": [_dvc_lock_file_entry("outputs/p.csv", p_out)],
            },
            "Q": {
                "cmd": "python3 scripts/q.py",
                "deps": [_dvc_lock_file_entry("scripts/q.py", sq_bytes), _dvc_lock_file_entry("outputs/p.csv", p_out)],
                "outs": [_dvc_lock_file_entry("outputs/q.csv", q_out)],
            },
            "T1": {
                "cmd": "python3 scripts/t1.py",
                "deps": [_dvc_lock_file_entry("scripts/t1.py", st1_bytes), _dvc_lock_file_entry("outputs/p.csv", p_out)],
                "outs": [_dvc_lock_file_entry("outputs/t1.csv", t1_out)],
            },
            "T2": {
                "cmd": "python3 scripts/t2.py",
                "deps": [_dvc_lock_file_entry("scripts/t2.py", st2_bytes), _dvc_lock_file_entry("outputs/q.csv", q_out)],
                "outs": [_dvc_lock_file_entry("outputs/t2.csv", t2_out)],
            },
        },
    )
    _export_dvc(repo)
    # Drift P's raw input after export.
    (repo / "data/raw.csv").write_bytes(b"raw\n999\n")

    res_both = _verify(repo, _claim_doc(["outputs/t1.csv", "outputs/t2.csv"], script="scripts/t1.py"))
    res_t2_only = _verify(repo, _claim_doc(["outputs/t2.csv"], script="scripts/t2.py"))
    assert res_both["claims"]["C1"]["status"] == "contradiction"
    assert res_t2_only["claims"]["C1"]["status"] == "contradiction"

    t1_contras = [c for c in res_both["claims"]["C1"]["contradictions"] if c.get("target") == "outputs/t1.csv"]
    t2_contras = [c for c in res_both["claims"]["C1"]["contradictions"] if c.get("target") == "outputs/t2.csv"]
    t2_solo = [c for c in res_t2_only["claims"]["C1"]["contradictions"] if c.get("target") == "outputs/t2.csv"]
    assert t1_contras and t2_contras and t2_solo
    assert "[hop 2 via" in t1_contras[0]["message"], t1_contras
    assert "[hop 3 via" in t2_contras[0]["message"], t2_contras
    assert t2_contras[0]["message"] == t2_solo[0]["message"]


def test_many_single_member_handoffs_from_dir_parse_manifest_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 P2 #11: Consuming 200 individual member files from one upstream `.dir` output
    must parse/verify the manifest O(1) times rather than O(N^2)."""
    repo = _init_min_repo(tmp_path)
    (repo / "outputs/bigdir").mkdir(parents=True)
    s1_bytes = b"# produce bigdir\n"
    s2_bytes = b"# consume 200 members\n"
    final_bytes = b"done\n1\n"
    (repo / "scripts/s1.py").write_bytes(s1_bytes)
    (repo / "scripts/s2.py").write_bytes(s2_bytes)
    (repo / "outputs/final.csv").write_bytes(final_bytes)

    n_members = 200
    dir_entries: list[tuple[str, bytes]] = []
    c_deps = ["scripts/s2.py"]
    c_lock_deps = [_dvc_lock_file_entry("scripts/s2.py", s2_bytes)]
    for idx in range(n_members):
        rel = f"m_{idx:03d}.csv"
        data = f"v\n{idx}\n".encode("utf-8")
        (repo / "outputs/bigdir" / rel).write_bytes(data)
        dir_entries.append((rel, data))
        full = f"outputs/bigdir/{rel}"
        c_deps.append(full)
        c_lock_deps.append(_dvc_lock_file_entry(full, data))

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "produce": {"cmd": "python3 scripts/s1.py", "deps": ["scripts/s1.py"], "outs": ["outputs/bigdir"]},
            "consume": {"cmd": "python3 scripts/s2.py", "deps": c_deps, "outs": ["outputs/final.csv"]},
        },
        stages_lock={
            "produce": {
                "cmd": "python3 scripts/s1.py",
                "deps": [_dvc_lock_file_entry("scripts/s1.py", s1_bytes)],
                "outs": [_dvc_lock_dir_entry("outputs/bigdir", dir_entries)],
            },
            "consume": {
                "cmd": "python3 scripts/s2.py",
                "deps": c_lock_deps,
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            },
        },
    )
    _export_dvc(repo)

    real_parse = cpv._parse_verified_dvc_dir_manifest
    parse_calls = 0

    def _counting_parse(inp: dict[str, Any]):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(inp)

    monkeypatch.setattr(cpv, "_parse_verified_dvc_dir_manifest", _counting_parse)
    res = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/s2.py"))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert parse_calls <= 3, f"expected O(1) manifest parses, got {parse_calls}"


# ---------------------------------------------------------------------------
# Round-2 Codex review regression tests (P1 #2, #3; P2 #9, #10)
# ---------------------------------------------------------------------------


def test_indented_dvcignore_negation_fails_closed(tmp_path: Path) -> None:
    """R2 P1 #3: Indented `.dvcignore` rules like `  !outputs/pkg/important.tmp`
    (which DVC strips and honors as negation) must fail closed, never verify."""
    repo = _init_min_repo(tmp_path)
    (repo / ".dvcignore").write_text("*.tmp\n  !outputs/pkg/important.tmp\n", encoding="utf-8")
    (repo / "outputs/pkg").mkdir(parents=True)
    mod_bytes = b"x = 1\n"
    s_bytes = b"# run\n"
    t_bytes = b"r\n1\n"
    (repo / "outputs/pkg/mod.py").write_bytes(mod_bytes)
    (repo / "scripts/run.py").write_bytes(s_bytes)
    (repo / "outputs/out.csv").write_bytes(t_bytes)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "run": {"cmd": "python3 scripts/run.py", "deps": ["outputs/pkg", "scripts/run.py"], "outs": ["outputs/out.csv"]}
        },
        stages_lock={
            "run": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_dir_entry("outputs/pkg", [("mod.py", mod_bytes)]),
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/out.csv", t_bytes)],
            }
        },
    )
    # Export with clean .dvcignore first, then add indented negation + extra file.
    (repo / ".dvcignore").write_text("*.tmp\n", encoding="utf-8")
    _export_dvc(repo)
    (repo / ".dvcignore").write_text("*.tmp\n  !outputs/pkg/important.tmp\n", encoding="utf-8")
    (repo / "outputs/pkg/important.tmp").write_bytes(b"important\n")
    res = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res["claims"]["C1"]["status"] == "unverified", res["claims"]["C1"]


def test_shared_dag_memo_does_not_hide_live_lock_drift_from_second_table(tmp_path: Path) -> None:
    """R2 P1 #2: With T1 -> A -> P, T1 -> B -> P, T2 -> B -> P and live dvc.lock
    drift on P, BOTH T1 and T2 must report contradiction regardless of table order."""
    import yaml

    repo = _init_min_repo(tmp_path)
    files = {
        "scripts/p.py": b"# p\n",
        "scripts/a.py": b"# a\n",
        "scripts/b.py": b"# b\n",
        "scripts/t1.py": b"# t1\n",
        "scripts/t2.py": b"# t2\n",
        "outputs/p.csv": b"p\n1\n",
        "outputs/a.csv": b"a\n1\n",
        "outputs/b.csv": b"b\n1\n",
        "outputs/t1.csv": b"t1\n1\n",
        "outputs/t2.csv": b"t2\n1\n",
    }
    for rel, raw in files.items():
        (repo / rel).write_bytes(raw)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "P": {"cmd": "python3 scripts/p.py", "deps": ["scripts/p.py"], "outs": ["outputs/p.csv"]},
            "A": {"cmd": "python3 scripts/a.py", "deps": ["scripts/a.py", "outputs/p.csv"], "outs": ["outputs/a.csv"]},
            "B": {"cmd": "python3 scripts/b.py", "deps": ["scripts/b.py", "outputs/p.csv"], "outs": ["outputs/b.csv"]},
            "T1": {"cmd": "python3 scripts/t1.py", "deps": ["scripts/t1.py", "outputs/a.csv", "outputs/b.csv"], "outs": ["outputs/t1.csv"]},
            "T2": {"cmd": "python3 scripts/t2.py", "deps": ["scripts/t2.py", "outputs/b.csv"], "outs": ["outputs/t2.csv"]},
        },
        stages_lock={
            "P": {"cmd": "python3 scripts/p.py", "deps": [_dvc_lock_file_entry("scripts/p.py", files["scripts/p.py"])], "outs": [_dvc_lock_file_entry("outputs/p.csv", files["outputs/p.csv"])]},
            "A": {"cmd": "python3 scripts/a.py", "deps": [_dvc_lock_file_entry("scripts/a.py", files["scripts/a.py"]), _dvc_lock_file_entry("outputs/p.csv", files["outputs/p.csv"])], "outs": [_dvc_lock_file_entry("outputs/a.csv", files["outputs/a.csv"])]},
            "B": {"cmd": "python3 scripts/b.py", "deps": [_dvc_lock_file_entry("scripts/b.py", files["scripts/b.py"]), _dvc_lock_file_entry("outputs/p.csv", files["outputs/p.csv"])], "outs": [_dvc_lock_file_entry("outputs/b.csv", files["outputs/b.csv"])]},
            "T1": {"cmd": "python3 scripts/t1.py", "deps": [_dvc_lock_file_entry("scripts/t1.py", files["scripts/t1.py"]), _dvc_lock_file_entry("outputs/a.csv", files["outputs/a.csv"]), _dvc_lock_file_entry("outputs/b.csv", files["outputs/b.csv"])], "outs": [_dvc_lock_file_entry("outputs/t1.csv", files["outputs/t1.csv"])]},
            "T2": {"cmd": "python3 scripts/t2.py", "deps": [_dvc_lock_file_entry("scripts/t2.py", files["scripts/t2.py"]), _dvc_lock_file_entry("outputs/b.csv", files["outputs/b.csv"])], "outs": [_dvc_lock_file_entry("outputs/t2.csv", files["outputs/t2.csv"])]},
        },
    )
    _export_dvc(repo)
    # Change ONLY P's script MD5 in live dvc.lock (leaving disk + export unchanged).
    lock_path = repo / "dvc.lock"
    lock_doc = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    lock_doc["stages"]["P"]["deps"][0]["md5"] = _md5_bytes(b"# different bytes\n")
    lock_path.write_text(yaml.safe_dump(lock_doc, sort_keys=False), encoding="utf-8")

    for tables in (["outputs/t1.csv", "outputs/t2.csv"], ["outputs/t2.csv", "outputs/t1.csv"]):
        res = _verify(repo, _claim_doc(tables, script="scripts/t1.py"))
        by_table = {t["table"]: t["status"] for t in res["claims"]["C1"]["tables"]}
        assert by_table["outputs/t1.csv"] == "contradiction", (tables, by_table)
        assert by_table["outputs/t2.csv"] == "contradiction", (tables, by_table)


def test_many_dir_outputs_on_one_producer_verify_producer_inputs_linearly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P2 #9: Producer with N ordinary inputs and N directory outputs consumed by one
    stage must verify the producer's N ordinary inputs O(N) times, not O(N^2)."""
    repo = _init_min_repo(tmp_path)
    (repo / "inputs").mkdir(parents=True)
    n = 25
    p_deps = ["scripts/p.py"]
    s_p = b"# p\n"
    (repo / "scripts/p.py").write_bytes(s_p)
    p_lock_deps = [_dvc_lock_file_entry("scripts/p.py", s_p)]
    p_outs: list[str] = []
    p_lock_outs: list[dict[str, Any]] = []
    s_c = b"# c\n"
    (repo / "scripts/c.py").write_bytes(s_c)
    c_deps = ["scripts/c.py"]
    c_lock_deps = [_dvc_lock_file_entry("scripts/c.py", s_c)]
    for i in range(n):
        in_rel = f"inputs/in_{i:02d}.txt"
        in_bytes = f"in-{i}\n".encode("utf-8")
        (repo / in_rel).write_bytes(in_bytes)
        p_deps.append(in_rel)
        p_lock_deps.append(_dvc_lock_file_entry(in_rel, in_bytes))

        dir_rel = f"outputs/d_{i:02d}"
        (repo / dir_rel).mkdir(parents=True)
        m_bytes = f"d-{i}\n".encode("utf-8")
        (repo / dir_rel / "a.csv").write_bytes(m_bytes)
        p_outs.append(dir_rel)
        p_lock_outs.append(_dvc_lock_dir_entry(dir_rel, [("a.csv", m_bytes)]))
        c_deps.append(f"{dir_rel}/a.csv")
        c_lock_deps.append(_dvc_lock_file_entry(f"{dir_rel}/a.csv", m_bytes))

    final_bytes = b"ok\n1\n"
    (repo / "outputs/final.csv").write_bytes(final_bytes)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "P": {"cmd": "python3 scripts/p.py", "deps": p_deps, "outs": p_outs},
            "C": {"cmd": "python3 scripts/c.py", "deps": c_deps, "outs": ["outputs/final.csv"]},
        },
        stages_lock={
            "P": {"cmd": "python3 scripts/p.py", "deps": p_lock_deps, "outs": p_lock_outs},
            "C": {
                "cmd": "python3 scripts/c.py",
                "deps": c_lock_deps,
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            },
        },
    )
    _export_dvc(repo)

    orig_sha = cpv._FileHashCache.sha256_contained
    input_checks = 0

    def _counting_sha(self, raw_path: Any, repo_root: Path):
        nonlocal input_checks
        if isinstance(raw_path, str) and raw_path.startswith("inputs/in_"):
            input_checks += 1
        return orig_sha(self, raw_path, repo_root)

    monkeypatch.setattr(cpv._FileHashCache, "sha256_contained", _counting_sha)
    res = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/c.py"))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert input_checks == n, f"expected linear O(N)={n} input checks, got {input_checks}"


def test_multitable_dir_output_verification_parses_manifest_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P2 #10: Claiming N CSVs from one DVC stage's output directory (with a dir dep
    and tracked param) must parse the output directory manifest O(1) times, not O(N)."""
    repo = _init_min_repo(tmp_path)
    (repo / "pkg").mkdir(parents=True)
    (repo / "outputs/many").mkdir(parents=True)
    pkg_bytes = b"x = 1\n"
    s_bytes = b"# run\n"
    (repo / "pkg/mod.py").write_bytes(pkg_bytes)
    (repo / "scripts/run.py").write_bytes(s_bytes)
    (repo / "params.yaml").write_text("alpha: 1\n", encoding="utf-8")

    n = 120
    entries: list[tuple[str, bytes]] = []
    tables: list[str] = []
    for i in range(n):
        rel = f"t_{i:03d}.csv"
        raw = f"v\n{i}\n".encode("utf-8")
        (repo / "outputs/many" / rel).write_bytes(raw)
        entries.append((rel, raw))
        tables.append(f"outputs/many/{rel}")

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": ["pkg", "scripts/run.py"],
                "params": ["alpha"],
                "outs": ["outputs/many"],
            }
        },
        stages_lock={
            "build": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_dir_entry("pkg", [("mod.py", pkg_bytes)]),
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                ],
                "params": {"params.yaml": {"alpha": 1}},
                "outs": [_dvc_lock_dir_entry("outputs/many", entries)],
            }
        },
    )
    _export_dvc(repo)

    real_parse = cpv._parse_verified_dvc_dir_manifest
    out_parse_calls = 0

    def _counting_parse(inp: dict[str, Any]):
        nonlocal out_parse_calls
        if inp.get("path") == "outputs/many":
            out_parse_calls += 1
        return real_parse(inp)

    monkeypatch.setattr(cpv, "_parse_verified_dvc_dir_manifest", _counting_parse)
    res = _verify(repo, _claim_doc(tables))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert out_parse_calls <= 2, f"expected O(1) output manifest parses, got {out_parse_calls}"


# ---------------------------------------------------------------------------
# Round-3 Codex review regression tests (P1 #2, #3; P2 #4, #6)
# ---------------------------------------------------------------------------


def test_unicode_indented_and_shadowed_dvcignore_fail_closed(tmp_path: Path) -> None:
    """R3 P1 #2 & #3: Unicode-indented negation (U+00A0) AND nested `.dvcignore`
    shadowed by a higher `.dvcignore` (e.g. root `.*`) must fail closed, never verify."""
    repo = _init_min_repo(tmp_path)
    (repo / "outputs/pkg").mkdir(parents=True)
    mod_bytes = b"x = 1\n"
    s_bytes = b"# run\n"
    t_bytes = b"r\n1\n"
    (repo / "outputs/pkg/mod.py").write_bytes(mod_bytes)
    (repo / "scripts/run.py").write_bytes(s_bytes)
    (repo / "outputs/out.csv").write_bytes(t_bytes)
    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "run": {"cmd": "python3 scripts/run.py", "deps": ["outputs/pkg", "scripts/run.py"], "outs": ["outputs/out.csv"]}
        },
        stages_lock={
            "run": {
                "cmd": "python3 scripts/run.py",
                "deps": [
                    _dvc_lock_dir_entry("outputs/pkg", [("mod.py", mod_bytes)]),
                    _dvc_lock_file_entry("scripts/run.py", s_bytes),
                ],
                "outs": [_dvc_lock_file_entry("outputs/out.csv", t_bytes)],
            }
        },
    )
    _export_dvc(repo)
    (repo / "outputs/pkg/important.tmp").write_bytes(b"important\n")

    # R3 P1 #2: U+00A0 NBSP before `!negation`.
    (repo / ".dvcignore").write_text("*.tmp\n\u00a0!outputs/pkg/important.tmp\n", encoding="utf-8")
    res_nbsp = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_nbsp["claims"]["C1"]["status"] == "unverified", res_nbsp["claims"]["C1"]

    # R3 P1 #3: Root `.*` shadows `outputs/.dvcignore` (`*.tmp`).
    (repo / ".dvcignore").write_text(".*\n", encoding="utf-8")
    (repo / "outputs/.dvcignore").write_text("*.tmp\n", encoding="utf-8")
    res_shadow = _verify(repo, _claim_doc("outputs/out.csv"))
    assert res_shadow["claims"]["C1"]["status"] == "unverified", res_shadow["claims"]["C1"]


def test_absent_edit_target_never_supersedes_concurrent_deletion(tmp_path: Path) -> None:
    """R3 P2 #4: An Edit whose target was deleted by a concurrent Bash call before
    Edit's post() records `hash_status='unavailable'` (`sha256=None`); it must NOT
    supersede the concurrent deletion even when `snap_after_seq >= del.post_seq`."""
    repo = _init_min_repo(tmp_path)
    sd = repo / ".mycelium"
    target = repo / "outputs/table.csv"
    target.write_bytes(b"v0\n")

    io.pre(sd, host="codex", session="s1", call_id="c-edit", tool="Edit", repo_root=repo)
    io.pre(sd, host="codex", session="s1", call_id="c-del", tool="Bash", repo_root=repo, snapshot=True)
    target.write_bytes(b"v1\n")
    target.unlink()
    obs_del = io.post(
        sd, host="codex", session="s1", call_id="c-del", tool="Bash",
        repo_root=repo, bash_cmd="rm outputs/table.csv", bash_exit=0,
    )
    assert obs_del is not None
    obs_edit = io.post(
        sd, host="codex", session="s1", call_id="c-edit", tool="Edit",
        repo_root=repo, edited=[(str(target), "modified")],
    )
    assert obs_edit is not None
    assert obs_edit["changes"]["edited"][0]["after"]["hash_status"] == "unavailable"
    assert obs_edit["journal"]["snap_after_seq"] >= obs_del["journal"]["post_seq"]
    idx = li.load(repo, sd)
    by_call = {w["call"]: w for w in idx.writes_at("outputs/table.csv")}
    del_key = next(k for k in by_call if k.endswith("c-del"))
    st_del = idx.record_status(by_call[del_key])
    assert st_del["status"] == "unknown", st_del
    assert any(r in ("order-unproven", "coverage-unproven") for r in st_del["reasons"]), st_del

    # Direct case-independent check (no macOS `written-spelling-unknown` refusal):
    # even with `edited` having `sha256=None` + `snap_after_seq >= del.post_seq`,
    # `record_status` MUST report `unknown / order-unproven`, NEVER `superseded`.
    repo_syn = _init_min_repo(tmp_path / "syn")
    obs_del_s = _obs_record(
        obs_id="del-s", pre_seq=2, post_seq=3, snap_after_seq=2,
        changes={"deleted": [{"path": "outputs/table.csv"}]},
        overlapping=[{"host": "codex", "session": "sess-1", "call": "edit-s"}],
        repo_root=repo_syn,
    )
    obs_edit_s = _obs_record(
        obs_id="edit-s", pre_seq=1, post_seq=4, snap_after_seq=3,
        status="edit", tool="Edit",
        changes={"edited": [{"path": "outputs/table.csv", "after": {"sha256": None, "hash_status": "unavailable"}}], "deleted": [], "refused": []},
        overlapping=[{"host": "codex", "session": "sess-1", "call": "del-s"}],
        repo_root=repo_syn,
    )
    _seed_journal_and_obs(repo_syn, observations=[obs_del_s, obs_edit_s])
    idx_s = li.load(repo_syn, repo_syn / ".mycelium")
    by_call_s = {w["call"]: w for w in idx_s.writes_at("outputs/table.csv")}
    del_key_s = next(k for k in by_call_s if k.endswith("del-s"))
    st_del_s = idx_s.record_status(by_call_s[del_key_s])
    assert st_del_s["status"] == "unknown", st_del_s
    assert "order-unproven" in st_del_s["reasons"], st_del_s


def test_dir_lock_binding_scales_linearly_for_many_dir_deps_and_drifted_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 P2 #6: Verifying a stage with N directory deps AND N drifted directory outputs
    must index dvc.lock outs/deps once (O(N) lock-hash lookups, not O(N^2))."""
    repo = _init_min_repo(tmp_path)
    n = 60
    s_p = b"# p\n"
    s_c = b"# c\n"
    final_bytes = b"ok\n1\n"
    (repo / "scripts/p.py").write_bytes(s_p)
    (repo / "scripts/c.py").write_bytes(s_c)
    (repo / "outputs/final.csv").write_bytes(final_bytes)

    p_outs: list[str] = []
    p_lock_outs: list[dict[str, Any]] = []
    c_deps = ["scripts/c.py"]
    c_lock_deps = [_dvc_lock_file_entry("scripts/c.py", s_c)]
    for i in range(n):
        drel = f"outputs/d_{i:03d}"
        (repo / drel).mkdir(parents=True)
        raw = f"v\n{i}\n".encode("utf-8")
        (repo / drel / "a.csv").write_bytes(raw)
        p_outs.append(drel)
        p_lock_outs.append(_dvc_lock_dir_entry(drel, [("a.csv", raw)]))
        c_deps.append(drel)
        c_lock_deps.append(_dvc_lock_dir_entry(drel, [("a.csv", raw)]))

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={
            "P": {"cmd": "python3 scripts/p.py", "deps": ["scripts/p.py"], "outs": p_outs},
            "C": {"cmd": "python3 scripts/c.py", "deps": c_deps, "outs": ["outputs/final.csv"]},
        },
        stages_lock={
            "P": {"cmd": "python3 scripts/p.py", "deps": [_dvc_lock_file_entry("scripts/p.py", s_p)], "outs": p_lock_outs},
            "C": {
                "cmd": "python3 scripts/c.py",
                "deps": c_lock_deps,
                "outs": [_dvc_lock_file_entry("outputs/final.csv", final_bytes)],
            },
        },
    )
    _export_dvc(repo)

    # Drift EVERY output directory so `_dvc_lock_binds_output_record` is called N times
    # alongside `_dvc_lock_binds_dir_dep` being called N times!
    for i in range(n):
        (repo / f"outputs/d_{i:03d}/extra.txt").write_bytes(b"drift\n")

    real_lock_item_hash = cpv._dvc_lock_item_hash
    real_eds_lock_hash = eds._lock_hash
    dep_lookups = 0
    out_lookups = 0

    def _count_dep_hash(item: dict[str, Any]):
        nonlocal dep_lookups
        dep_lookups += 1
        return real_lock_item_hash(item)

    def _count_out_hash(item: dict[str, Any]):
        nonlocal out_lookups
        out_lookups += 1
        return real_eds_lock_hash(item)

    monkeypatch.setattr(cpv, "_dvc_lock_item_hash", _count_dep_hash)
    monkeypatch.setattr(eds, "_lock_hash", _count_out_hash)
    res = _verify(repo, _claim_doc("outputs/final.csv", script="scripts/c.py"))
    assert res["claims"]["C1"]["status"] == "contradiction", res["claims"]["C1"]
    assert dep_lookups <= n * 5, f"expected linear O(N) dep lock lookups, got {dep_lookups}"
    assert out_lookups <= n * 6, f"expected linear O(N) out lock lookups, got {out_lookups}"


def test_many_dir_deps_and_dir_outputs_resolve_member_output_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4 P2 #3: One DVC stage with N directory deps, N directory outputs, and a claimed
    table inside the first output must resolve `_resolve_verified_dvc_dir_output_member`
    O(1) times (not O(N^2) output canonicalizations)."""
    repo = _init_min_repo(tmp_path)
    n = 80
    s_bytes = b"# build\n"
    (repo / "scripts/run.py").write_bytes(s_bytes)
    deps = ["scripts/run.py"]
    lock_deps = [_dvc_lock_file_entry("scripts/run.py", s_bytes)]
    outs: list[str] = []
    lock_outs: list[dict[str, Any]] = []
    for i in range(n):
        in_dir = f"inputs/in_{i:03d}"
        (repo / in_dir).mkdir(parents=True)
        in_raw = f"in-{i}\n".encode("utf-8")
        (repo / in_dir / "x.csv").write_bytes(in_raw)
        deps.append(in_dir)
        lock_deps.append(_dvc_lock_dir_entry(in_dir, [("x.csv", in_raw)]))

        out_dir = f"outputs/out_{i:03d}"
        (repo / out_dir).mkdir(parents=True)
        out_raw = f"out-{i}\n".encode("utf-8")
        (repo / out_dir / "t.csv").write_bytes(out_raw)
        outs.append(out_dir)
        lock_outs.append(_dvc_lock_dir_entry(out_dir, [("t.csv", out_raw)]))

    _seed_dvc_stage(
        repo,
        dvc_yaml_rel="dvc.yaml",
        stages_yaml={"build": {"cmd": "python3 scripts/run.py", "deps": deps, "outs": outs}},
        stages_lock={"build": {"cmd": "python3 scripts/run.py", "deps": lock_deps, "outs": lock_outs}},
    )
    _export_dvc(repo)

    real_resolve = cpv._resolve_verified_dvc_dir_output_member
    resolve_calls = 0

    def _count_resolve(*args: Any, **kwargs: Any):
        nonlocal resolve_calls
        resolve_calls += 1
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(cpv, "_resolve_verified_dvc_dir_output_member", _count_resolve)
    res = _verify(repo, _claim_doc("outputs/out_000/t.csv"))
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]
    assert resolve_calls <= 3, f"expected O(1) dir output member resolutions, got {resolve_calls}"
