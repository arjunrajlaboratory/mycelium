"""TDD tests for PR 3:
1. Codex mid-turn reconciliation of same-turn yielded calls that already emitted
   `item_completed` with an explicit matching `turn_id` and aged completion
   timestamp (`>= CODEX_SAME_TURN_GRACE_SECONDS`).
2. Stop `LINEAGE GAP:` suppression in `extract_data_lineage.py` when a
   `script-unreadable` skip has `status == "overlap"` (with `reason is None` and
   a clean, complete, uncapped, non-racy snapshot diff) AND wrote at least one
   non-bookkeeping file where EVERY non-bookkeeping changed file is
   cryptographically covered by `matches-run` declared outputs.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import export_declared_steps as eds  # noqa: E402
import extract_data_lineage as edl  # noqa: E402
import io_observer as io  # noqa: E402

SID = "019c1111-2222-3333-4444-555555555555"


@pytest.fixture()
def codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "codex_home"
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".living" / "log" / "declared-steps").mkdir(parents=True)
    (root / ".living" / "workflow.json").write_text(
        json.dumps({"workflow": {"tool": "dvc"}}), encoding="utf-8"
    )
    (root / ".mycelium").mkdir()
    (root / "out").mkdir()
    return root


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_file(repo: Path, rel: str, content: str) -> tuple[Path, str]:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p, _sha(content)


def _iso_utc(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _item_completed(
    call: str,
    *,
    thread_id: str = SID,
    turn_id: str | None = "turn-1",
    status: object = "completed",
    exit_code: object = 0,
    completed_at_s: float | None = None,
    timestamp: str | None = None,
    completed_at_ms: int | None = None,
) -> dict:
    payload: dict = {
        "type": "item_completed",
        "thread_id": thread_id,
        "item": {
            "type": "CommandExecution",
            "id": call,
            "status": status,
            "exit_code": exit_code,
        },
    }
    if turn_id is not None:
        payload["turn_id"] = turn_id
    record: dict = {"type": "event_msg", "payload": payload}
    if completed_at_s is not None:
        record["timestamp"] = _iso_utc(completed_at_s)
        payload["completed_at_ms"] = int(round(completed_at_s * 1000))
    if timestamp is not None:
        record["timestamp"] = timestamp
    if completed_at_ms is not None:
        payload["completed_at_ms"] = completed_at_ms
    return record


def _write_transcript(codex_home: Path, *lines: dict, name: str = "2026/rollout.jsonl") -> Path:
    path = codex_home / "sessions" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return path


def _backdate_pre_wall_ns(state: Path, call: str, wall_ns: int) -> None:
    jpath = io.journal_path(state)
    lines = []
    for raw in jpath.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        rec = json.loads(raw)
        if rec.get("ev") == "pre" and rec.get("call") == call:
            rec["wall_ns"] = wall_ns
        lines.append(json.dumps(rec, sort_keys=True))
    jpath.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Piece A: Codex same-turn completed call reconciliation
# ---------------------------------------------------------------------------


def test_same_turn_aged_completed_call_closes_before_next_pretooluse_without_overlap(
    repo: Path, codex_home: Path
) -> None:
    state = repo / ".mycelium"
    now_s = time.time()
    pre_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 30.0)
    comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 10.0)
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-yielded", turn_id="turn-1", completed_at_s=comp_s),
    )

    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-yielded",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "python long_step.py"},
    })) == 0
    _backdate_pre_wall_ns(state, "exec-yielded", int(pre_s * 1e9))
    assert io._open_marker_path(state, "codex", SID, "exec-yielded").exists()

    # Next PreToolUse in the SAME turn reconciles the aged completed call first.
    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-next",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "python next_step.py"},
    })) == 0

    assert not io._open_marker_path(state, "codex", SID, "exec-yielded").exists()
    (repo / "out" / "next.csv").write_text("x\n", encoding="utf-8")
    obs_next = io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-next",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        bash_cmd="python next_step.py",
        transcript=str(tr),
        turn_id="turn-1",
    )
    assert obs_next is not None
    assert obs_next["status"] == "no-known-overlap"
    assert obs_next["overlapping"] == []

    ivs = io._intervals(io._journal_records(io.journal_path(state)))
    iv_y = ivs[io.interval_key("codex", SID, "exec-yielded")]
    iv_n = ivs[io.interval_key("codex", SID, "exec-next")]
    assert iv_y.expired is True
    assert iv_y.end_reason == "host-completed"
    assert isinstance(iv_y.post_seq, int) and iv_y.post_seq < iv_n.pre_seq

    # Late PostToolUse for the already-expired yielded call must never diff its deleted snap.
    late = io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-yielded",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    assert late is not None
    assert late["status"] == "unavailable"
    assert late["reason"] == "own-interval-expired"


def test_same_turn_recent_completed_call_within_grace_window_stays_open(
    repo: Path, codex_home: Path
) -> None:
    state = repo / ".mycelium"
    now_s = time.time()
    pre_s = now_s - 60.0
    comp_s = now_s - 2.0  # within CODEX_SAME_TURN_GRACE_SECONDS!
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-recent", turn_id="turn-1", completed_at_s=comp_s),
    )

    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-recent",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "python fast.py"},
    })) == 0
    _backdate_pre_wall_ns(state, "exec-recent", int(pre_s * 1e9))

    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-peer",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "echo hi"},
    })) == 0

    # Must STILL be open so its in-flight PostToolUse lands normally.
    ivs = io._intervals(io._journal_records(io.journal_path(state)))
    assert ivs[io.interval_key("codex", SID, "exec-recent")].post_seq is None

    obs = io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-recent",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    assert obs is not None
    assert obs["reason"] != "own-interval-expired"
    assert obs["status"] != "unavailable"


def test_same_turn_fail_closed_guards(repo: Path, codex_home: Path) -> None:
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)
    future_comp_s = now_s + 60.0

    tr = _write_transcript(
        codex_home,
        # 1. Missing both timestamp and completed_at_ms
        _item_completed("c-no-ts", turn_id="turn-1"),
        # 2. Missing payload.turn_id (even with aged timestamp)
        _item_completed("c-no-turn", turn_id=None, completed_at_s=old_comp_s),
        # 3. Mismatched payload.turn_id
        _item_completed("c-wrong-turn", turn_id="turn-OTHER", completed_at_s=old_comp_s),
        # 4. Future completion timestamp
        _item_completed("c-future", turn_id="turn-1", completed_at_s=future_comp_s),
        # 5. Disagreement between timestamp and completed_at_ms (> 5s apart)
        _item_completed(
            "c-ts-disagree",
            turn_id="turn-1",
            timestamp=_iso_utc(old_comp_s),
            completed_at_ms=int((old_comp_s - 30.0) * 1000),
        ),
        # 6. Naive ISO timestamp without timezone
        _item_completed("c-naive-ts", turn_id="turn-1", timestamp="2020-01-01T00:00:00"),
        # 7. Contradictory duplicate item_completed timestamps
        _item_completed("c-dup-ts", turn_id="turn-1", completed_at_s=old_comp_s),
        _item_completed("c-dup-ts", turn_id="turn-1", completed_at_s=old_comp_s - 10.0),
        # 8. Backdated transcript timestamp on a call whose Pre just happened (< grace)
        _item_completed("c-fresh-pre", turn_id="turn-1", completed_at_s=old_comp_s),
        # 9. Host-managed background task (`task_id` present via `"launch"`)
        _item_completed("c-host-task", turn_id="turn-1", completed_at_s=old_comp_s),
        # 10. Non-int bool exit_code
        _item_completed("c-bool-exit", turn_id="turn-1", exit_code=True, completed_at_s=old_comp_s),
    )

    for cid in (
        "c-no-ts",
        "c-no-turn",
        "c-wrong-turn",
        "c-future",
        "c-ts-disagree",
        "c-naive-ts",
        "c-dup-ts",
        "c-fresh-pre",
        "c-bool-exit",
    ):
        io.pre(
            state,
            host="codex",
            session=SID,
            call_id=cid,
            tool="Bash",
            repo_root=repo,
            snapshot=True,
            command_checked=True,
            turn_id="turn-1",
        )
        if cid != "c-fresh-pre":
            _backdate_pre_wall_ns(state, cid, old_pre_ns)

    io.pre(
        state,
        host="codex",
        session=SID,
        call_id="c-host-task",
        tool="Bash",
        repo_root=repo,
        snapshot=True,
        background=True,
        detached=True,
        command_checked=True,
        turn_id="turn-1",
    )
    io.post(
        state,
        host="codex",
        session=SID,
        call_id="c-host-task",
        tool="Bash",
        repo_root=repo,
        background=True,
        task_id="t-host-1",
        bash_cmd="python worker.py &",
    )
    _backdate_pre_wall_ns(state, "c-host-task", old_pre_ns)

    closed = io.close_codex_completed(
        state,
        host="codex",
        session=SID,
        transcript=str(tr),
        only_prior_turn="turn-1",
        allow_same_turn_grace_seconds=io.CODEX_SAME_TURN_GRACE_SECONDS,
    )
    assert closed == []


def test_same_turn_delayed_post_and_replayed_pre_cannot_close_newer_same_turn_call(
    repo: Path, codex_home: Path
) -> None:
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-b", turn_id="turn-1", completed_at_s=old_comp_s),
    )

    io.pre(state, host="codex", session=SID, call_id="exec-a", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    io.pre(state, host="codex", session=SID, call_id="exec-b", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-a", old_pre_ns)
    _backdate_pre_wall_ns(state, "exec-b", old_pre_ns + 1_000_000)

    # 1. Replayed PreToolUse for older `exec-a` must NOT close newer `exec-b`.
    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-a",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "python a.py"},
    })) == 0
    ivs = io._intervals(io._journal_records(io.journal_path(state)))
    assert ivs[io.interval_key("codex", SID, "exec-b")].post_seq is None

    # 2. Delayed PostToolUse for older `exec-a` must NOT close newer `exec-b`.
    io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-a",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    ivs = io._intervals(io._journal_records(io.journal_path(state)))
    assert ivs[io.interval_key("codex", SID, "exec-b")].post_seq is None


def test_same_turn_reconciliation_after_compaction_keeps_prior_turn_guard_intact(
    repo: Path, codex_home: Path
) -> None:
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)
    # No task_complete for turn-1 -> under compaction (floor > 0), turn-1 must NOT close,
    # whereas aged same-turn call in turn-2 MUST close!
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-t1", turn_id="turn-1", completed_at_s=old_comp_s),
        _item_completed("exec-t2-old", turn_id="turn-2", completed_at_s=old_comp_s),
    )

    io.pre(state, host="codex", session=SID, call_id="exec-t1", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    io.pre(state, host="codex", session=SID, call_id="exec-t2-old", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-2")
    _backdate_pre_wall_ns(state, "exec-t1", old_pre_ns)
    _backdate_pre_wall_ns(state, "exec-t2-old", old_pre_ns + 1_000_000)

    # Inject a compaction floor record (`floor > 0`).
    with io.journal_path(state).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ev": "floor", "floor": 1, "seq": 0}) + "\n")

    closed = io.close_codex_completed(
        state,
        host="codex",
        session=SID,
        transcript=str(tr),
        exclude="exec-t2-new",
        only_prior_turn="turn-2",
        allow_same_turn_grace_seconds=io.CODEX_SAME_TURN_GRACE_SECONDS,
    )
    assert closed == ["exec-t2-old"]
    ivs = io._intervals(io._journal_records(io.journal_path(state)))
    assert ivs[io.interval_key("codex", SID, "exec-t1")].post_seq is None
    assert ivs[io.interval_key("codex", SID, "exec-t2-old")].end_reason == "host-completed"


def test_same_turn_posttooluse_closes_older_aged_call_for_subsequent_calls(
    repo: Path, codex_home: Path
) -> None:
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-a", turn_id="turn-1", completed_at_s=old_comp_s),
    )

    io.pre(state, host="codex", session=SID, call_id="exec-a", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    io.pre(state, host="codex", session=SID, call_id="exec-b", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-a", old_pre_ns)
    _backdate_pre_wall_ns(state, "exec-b", old_pre_ns + 1_000_000)

    # exec-b's PostToolUse expires older exec-a (with expire_seq > exec-b.pre_seq),
    # so exec-b still honestly sees overlap while exec-c after it is clean.
    obs_b = io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-b",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    assert obs_b is not None
    assert obs_b["status"] == "overlap"
    assert not io._open_marker_path(state, "codex", SID, "exec-a").exists()

    io.pre(state, host="codex", session=SID, call_id="exec-c", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    (repo / "out" / "c.csv").write_text("ok\n", encoding="utf-8")
    obs_c = io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-c",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    assert obs_c is not None
    assert obs_c["status"] == "no-known-overlap"
    assert obs_c["overlapping"] == []


# ---------------------------------------------------------------------------
# Piece B: Stop LINEAGE GAP suppression for overlap obs fully covered by
# `matches-run` declared outputs
# ---------------------------------------------------------------------------


def _write_declared(repo: Path, outputs: list[dict], *, step_id: str = "dvc:dvc.yaml:fit") -> None:
    steps = [
        {
            "step_id": step_id,
            "tool": "dvc",
            "workflow_file": "dvc.yaml",
            "step": "fit",
            "inputs": [],
            "outputs": outputs,
            "params": {},
        }
    ]
    p = repo / eds.record_path("dvc", "dvc.yaml")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(eds._render("dvc", "dvc.yaml", steps), encoding="utf-8")


def _make_obs(
    repo: Path,
    call: str,
    *,
    status: str = "overlap",
    reason: str | None = None,
    overlapping: list | None = None,
    created: list[tuple[str, str]] | None = None,
    modified: list[tuple[str, str]] | None = None,
    modified_raw: list[dict] | None = None,
    deleted: list[str] | None = None,
    capped: bool = False,
    racy_unknown: list[str] | None = None,
    outcome: str = "success",
    bash_exit: int = 0,
    expired: bool = False,
) -> dict:
    if overlapping is None:
        overlapping = (
            [{"host": "codex", "session": "s1", "call": "other", "tool": "Bash", "open": True}]
            if status == "overlap"
            else []
        )
    cr = [{"path": p, "after": {"sha256": sha, "bytes": 10}} for p, sha in (created or [])]
    if modified_raw is not None:
        md = modified_raw
    else:
        md = [
            {"path": p, "before": {"sha256": "0" * 64, "bytes": 5}, "after": {"sha256": sha, "bytes": 10}}
            for p, sha in (modified or [])
        ]
    dl = [{"path": p} for p in (deleted or [])]
    ru = list(racy_unknown or [])
    return {
        "kind": "observation",
        "version": 2,
        "observation_id": f"codex:{call}",
        "host": "codex",
        "host_session_id": "s1",
        "tool": "Bash",
        "repo_root": str(repo),
        "status": status,
        "reason": reason,
        "outcome": outcome,
        "bash_exit": bash_exit,
        "overlapping": overlapping,
        "journal": {"id": "j1", "pre_seq": 1, "post_seq": 2, "expired": expired},
        "changes": {
            "created": cr,
            "modified": md,
            "deleted": dl,
            "racy_unknown": ru,
            "capped": capped,
            "coverage_changed": [],
            "counts": {
                "created": len(cr),
                "modified": len(md),
                "deleted": len(dl),
                "racy_unknown": len(ru),
            },
        },
        "scope": {"entries": 5, "truncated": False, "timed_out": False, "unwatched": []},
    }


def _write_obs_store(repo: Path, observations: list[dict]) -> None:
    p = io.observations_path(repo / ".mycelium", "codex", "s1")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(o) for o in observations) + "\n", encoding="utf-8")


def _write_events(path: Path, records: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_format_lineage_gap_suppresses_overlap_script_unreadable_when_all_writes_covered_by_matches_run(
    repo: Path,
) -> None:
    out_path, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    dir_path, dir_sha = _write_file(repo, "out/dir/part.csv", "x\n3\n")
    _, lock_sha = _write_file(repo, "dvc.lock", "schema: '2.0'\n")
    out_md5 = hashlib.md5(out_path.read_bytes()).hexdigest()
    dir_mem_md5 = hashlib.md5(dir_path.read_bytes()).hexdigest()
    valid_dir_md5 = (
        hashlib.md5(
            json.dumps([{"md5": dir_mem_md5, "relpath": "part.csv"}], sort_keys=True).encode()
        ).hexdigest()
        + ".dir"
    )
    _write_declared(
        repo,
        [
            {
                "path": "out/result.csv",
                "sha256": out_sha,
                "hash_status": "matches-run",
                "tool_hash": {"md5": out_md5},
            },
            {
                "path": "out/dir",
                "hash_status": "directory",
                "tool_hash": {"md5": valid_dir_md5},
                "members": [
                    {
                        "path": "out/dir/part.csv",
                        "sha256": dir_sha,
                        "tool_hash": {"md5": dir_mem_md5},
                        "hash_status": "matches-run",
                    }
                ],
            },
        ],
    )
    _write_obs_store(
        repo,
        [
            _make_obs(
                repo,
                "call_ov_covered",
                status="overlap",
                created=[("out/result.csv", out_sha), ("out/dir/part.csv", dir_sha)],
                modified=[("dvc.lock", lock_sha)],
            )
        ],
    )
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    _write_events(
        events,
        [
            {
                "kind": "skip",
                "skip_id": "sk_ov_cov",
                "skip_reason": "script-unreadable",
                "observation_id": "codex:call_ov_covered",
                "host_session_id": "s1",
                "bash_cmd": "bash $RUNNER",
            }
        ],
    )

    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ) == ""
    # Audit trail in manifest summary still preserves the skip record.
    assert edl.summarize_skip_stream(events)["record_count"] == 1


def test_format_lineage_gap_overlap_still_fails_closed_on_all_negative_controls(
    repo: Path,
) -> None:
    out_path, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    _, ae_sha = _write_file(repo, "out/at_export.csv", "e\n1\n")
    _, uncov_sha = _write_file(repo, "out/untracked.csv", "u\n1\n")
    _, lock_sha = _write_file(repo, "dvc.lock", "schema: '2.0'\n")
    out_md5 = hashlib.md5(out_path.read_bytes()).hexdigest()
    _write_declared(
        repo,
        [
            {
                "path": "out/result.csv",
                "sha256": out_sha,
                "hash_status": "matches-run",
                "tool_hash": {"md5": out_md5},
            },
            {
                "path": "out/at_export.csv",
                "sha256": ae_sha,
                "hash_status": "at-export",
            },
        ],
    )
    _write_obs_store(
        repo,
        [
            # 1. Zero-write overlap -> MUST stay reported!
            _make_obs(repo, "ov_zero", status="overlap"),
            # 2. Bookkeeping-only write under overlap -> MUST stay reported!
            _make_obs(repo, "ov_bk_only", status="overlap", modified=[("dvc.lock", lock_sha)]),
            # 3. Unchanged-only write under overlap -> MUST stay reported!
            _make_obs(
                repo,
                "ov_unchanged",
                status="overlap",
                modified_raw=[
                    {
                        "path": "out/result.csv",
                        "before": {"sha256": out_sha, "bytes": 10},
                        "after": {"sha256": out_sha, "bytes": 10},
                    }
                ],
            ),
            # 4. Mixed covered + uncovered write under overlap -> MUST stay reported!
            _make_obs(
                repo,
                "ov_mixed",
                status="overlap",
                created=[("out/result.csv", out_sha), ("out/untracked.csv", uncov_sha)],
            ),
            # 5. at-export output under overlap -> MUST stay reported!
            _make_obs(repo, "ov_ae", status="overlap", created=[("out/at_export.csv", ae_sha)]),
            # 6. Malformed overlap with empty overlapping=[] -> MUST stay reported!
            _make_obs(
                repo, "ov_empty_list", status="overlap", overlapping=[], created=[("out/result.csv", out_sha)]
            ),
            # 7. Malformed overlap with non-dict entry in overlapping -> MUST stay reported!
            _make_obs(
                repo, "ov_bad_item", status="overlap", overlapping=["not-a-dict"], created=[("out/result.csv", out_sha)]
            ),
            # 8. Background status even with covered writes -> MUST stay reported!
            _make_obs(
                repo, "bg_cov", status="background", overlapping=[], created=[("out/result.csv", out_sha)]
            ),
            # 9. Overlap with reason != None -> MUST stay reported!
            _make_obs(
                repo, "ov_reason", status="overlap", reason="some-reason", created=[("out/result.csv", out_sha)]
            ),
            # 10. Overlap with deletion -> MUST stay reported!
            _make_obs(
                repo,
                "ov_del",
                status="overlap",
                created=[("out/result.csv", out_sha)],
                deleted=["out/old.csv"],
            ),
            # 11. Overlap with capped=True -> MUST stay reported!
            _make_obs(
                repo, "ov_cap", status="overlap", capped=True, created=[("out/result.csv", out_sha)]
            ),
            # 12. Overlap with racy_unknown -> MUST stay reported!
            _make_obs(
                repo,
                "ov_racy",
                status="overlap",
                racy_unknown=["out/racy.csv"],
                created=[("out/result.csv", out_sha)],
            ),
            # 13. Overlap with expired journal -> MUST stay reported!
            _make_obs(
                repo, "ov_exp", status="overlap", expired=True, created=[("out/result.csv", out_sha)]
            ),
            # 14. Overlap with non-zero bash_exit -> MUST stay reported!
            _make_obs(
                repo, "ov_exit", status="overlap", bash_exit=1, created=[("out/result.csv", out_sha)]
            ),
            # 15. Covered overlap but skip_reason is extractor-failed -> MUST stay reported!
            _make_obs(repo, "ov_ext", status="overlap", created=[("out/result.csv", out_sha)]),
        ],
    )
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    cases = [
        ("script-unreadable", "codex:ov_zero"),
        ("script-unreadable", "codex:ov_bk_only"),
        ("script-unreadable", "codex:ov_unchanged"),
        ("script-unreadable", "codex:ov_mixed"),
        ("script-unreadable", "codex:ov_ae"),
        ("script-unreadable", "codex:ov_empty_list"),
        ("script-unreadable", "codex:ov_bad_item"),
        ("script-unreadable", "codex:bg_cov"),
        ("script-unreadable", "codex:ov_reason"),
        ("script-unreadable", "codex:ov_del"),
        ("script-unreadable", "codex:ov_cap"),
        ("script-unreadable", "codex:ov_racy"),
        ("script-unreadable", "codex:ov_exp"),
        ("script-unreadable", "codex:ov_exit"),
        ("extractor-failed", "codex:ov_ext"),
    ]
    for reason, obs_id in cases:
        _write_events(
            events,
            [
                {
                    "kind": "skip",
                    "skip_id": f"sk-{obs_id}",
                    "skip_reason": reason,
                    "observation_id": obs_id,
                    "host_session_id": "s1",
                }
            ],
        )
        msg = edl.format_lineage_gap_from_stream(
            events, repo_root=repo, state_dir=repo / ".mycelium"
        )
        assert msg.startswith("LINEAGE GAP:"), f"expected LINEAGE GAP for {(reason, obs_id)}, got {msg!r}"
        assert f"{reason} x1" in msg


# ---------------------------------------------------------------------------
# Codex CLI Review Round 1 Regressions (3 P1 + 5 P2)
# ---------------------------------------------------------------------------


def test_p1_1_stand_in_persisted_under_journal_lock_before_compaction_can_run(
    repo: Path, codex_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #1: `.unresolved` must be written and `.snap` unlinked BEFORE the
    journal lock is released, so an intervening compaction cannot drop the
    `expire` record and let a late Post diff the stale snapshot."""
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-race", turn_id="turn-1", completed_at_s=old_comp_s),
    )

    io.pre(
        state,
        host="codex",
        session=SID,
        call_id="exec-race",
        tool="Bash",
        repo_root=repo,
        snapshot=True,
        command_checked=True,
        turn_id="turn-1",
    )
    _backdate_pre_wall_ns(state, "exec-race", old_pre_ns)

    snap = io.snapshot_path(state, "codex", SID, "exec-race")
    stand_in = snap.with_name(snap.name[: -len(".snap")] + ".unresolved")
    assert snap.exists()

    # Probe the exact moment `_locked(journal_path)` exits!
    real_locked = io._locked
    observed_at_unlock: dict[str, bool] = {}

    import contextlib

    @contextlib.contextmanager
    def _spy_locked(path: Path):
        with real_locked(path):
            yield
        if path == io.journal_path(state):
            observed_at_unlock["stand_in_exists"] = stand_in.exists()
            observed_at_unlock["snap_removed"] = not snap.exists()

    monkeypatch.setattr(io, "_locked", _spy_locked)
    closed = io.close_codex_completed(
        state,
        host="codex",
        session=SID,
        transcript=str(tr),
        exclude="exec-new",
        only_prior_turn="turn-1",
        allow_same_turn_grace_seconds=io.CODEX_SAME_TURN_GRACE_SECONDS,
    )
    assert closed == ["exec-race"]
    assert observed_at_unlock.get("stand_in_exists") is True
    assert observed_at_unlock.get("snap_removed") is True


def test_p1_2_and_p2_7_overlap_metadata_touch_and_incomplete_evidence_never_suppress(
    repo: Path,
) -> None:
    """P1 #2 + P2 #7:
    - Metadata-only touch (`modified` with `before.sha256=None`) MUST NOT satisfy
      `covered_declared > 0` under `status="overlap"`.
    - `rewritten`-only entry missing `before` MUST NOT satisfy `covered_declared > 0`.
    - `overlapping=[{}]`, missing `journal.id`, `pre_seq == post_seq`, and
      `after.hash_status == "unstable"` (even with a digest) MUST ALL fail closed."""
    out_path, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    out_md5 = hashlib.md5(out_path.read_bytes()).hexdigest()
    _write_declared(
        repo,
        [
            {
                "path": "out/result.csv",
                "sha256": out_sha,
                "hash_status": "matches-run",
                "tool_hash": {"md5": out_md5},
            }
        ],
    )

    obs_touch = _make_obs(
        repo,
        "ov_touch",
        status="overlap",
        modified_raw=[
            {
                "path": "out/result.csv",
                "before": {"sha256": None, "bytes": 10},
                "after": {"sha256": out_sha, "bytes": 10, "hash_status": "hashed"},
            }
        ],
    )
    obs_rewritten_no_before = _make_obs(repo, "ov_rew", status="overlap")
    obs_rewritten_no_before["changes"]["rewritten"] = [
        {"path": "out/result.csv", "after": {"sha256": out_sha, "hash_status": "hashed"}}
    ]
    obs_empty_ov_dict = _make_obs(
        repo, "ov_empty_dict", status="overlap", overlapping=[{}], created=[("out/result.csv", out_sha)]
    )
    obs_no_jid = _make_obs(
        repo, "ov_no_jid", status="overlap", created=[("out/result.csv", out_sha)]
    )
    obs_no_jid["journal"].pop("id")
    obs_eq_seq = _make_obs(
        repo, "ov_eq_seq", status="overlap", created=[("out/result.csv", out_sha)]
    )
    obs_eq_seq["journal"]["post_seq"] = obs_eq_seq["journal"]["pre_seq"]
    obs_unstable = _make_obs(
        repo, "ov_unstable", status="overlap", created=[("out/result.csv", out_sha)]
    )
    obs_unstable["changes"]["created"][0]["after"]["hash_status"] = "unstable"

    _write_obs_store(
        repo,
        [
            obs_touch,
            obs_rewritten_no_before,
            obs_empty_ov_dict,
            obs_no_jid,
            obs_eq_seq,
            obs_unstable,
        ],
    )
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    for cid in (
        "ov_touch",
        "ov_rew",
        "ov_empty_dict",
        "ov_no_jid",
        "ov_eq_seq",
        "ov_unstable",
    ):
        _write_events(
            events,
            [
                {
                    "kind": "skip",
                    "skip_id": f"sk-{cid}",
                    "skip_reason": "script-unreadable",
                    "observation_id": f"codex:{cid}",
                    "host_session_id": "s1",
                }
            ],
        )
        msg = edl.format_lineage_gap_from_stream(
            events, repo_root=repo, state_dir=repo / ".mycelium"
        )
        assert msg.startswith("LINEAGE GAP:"), f"{cid} unexpectedly suppressed LINEAGE GAP!"


def test_p1_3_duplicate_completions_validate_full_range_and_apply_grace_to_max(
    codex_home: Path,
) -> None:
    """P1 #3:
    - Completions at 84.9s and 85.1s (now=100.0s, grace=15.0s) must NOT qualify
      in either order because max_ts=85.1s is only 14.9s old.
    - Stepwise 0.8s increments (70.0, 70.8, 71.6 -> span 1.6s > 1.0s) MUST be
      rejected as contradictory."""
    tr1 = _write_transcript(
        codex_home,
        _item_completed("c-asc", turn_id="t1", completed_at_s=84.9),
        _item_completed("c-asc", turn_id="t1", completed_at_s=85.1),
        _item_completed("c-desc", turn_id="t1", completed_at_s=85.1),
        _item_completed("c-desc", turn_id="t1", completed_at_s=84.9),
        _item_completed("c-drift", turn_id="t1", completed_at_s=70.0),
        _item_completed("c-drift", turn_id="t1", completed_at_s=70.8),
        _item_completed("c-drift", turn_id="t1", completed_at_s=71.6),
        _item_completed("c-ok", turn_id="t1", completed_at_s=84.0),
        _item_completed("c-ok", turn_id="t1", completed_at_s=84.5),
        name="2026/rollout-dup-ts.jsonl",
    )
    cands = {"c-asc", "c-desc", "c-drift", "c-ok"}
    got = io.codex_transcript_completed(
        str(tr1),
        SID,
        cands,
        expected_turns={c: "t1" for c in cands},
        same_turn_calls=cands,
        same_turn_min_age_seconds=15.0,
        now_s=100.0,
    )
    assert got == {"c-ok"}


def test_p2_4_compaction_replay_and_stale_pre_predating_completion_fail_closed(
    repo: Path, codex_home: Path
) -> None:
    """P2 #4:
    - Replaying `Pre(a)` after `Pre(a), Post(a), Pre(b)` + compaction drops `a`
      from `calls.ndjson` MUST NOT expire newer aged `b`.
    - A stale `item_completed` predating candidate `c`'s own `Pre` wall time
      MUST NOT close `c`."""
    state = repo / ".mycelium"
    now_s = time.time()
    t_a_pre = now_s - 120.0
    t_b_pre = now_s - 90.0
    t_b_comp = now_s - 60.0
    t_c_comp = now_s - 100.0
    t_c_pre = now_s - 40.0  # c started AFTER t_c_comp (stale completion!)
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-b", turn_id="turn-1", completed_at_s=t_b_comp),
        _item_completed("exec-c", turn_id="turn-1", completed_at_s=t_c_comp),
    )

    io.pre(state, host="codex", session=SID, call_id="exec-a", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-a", int(t_a_pre * 1e9))
    io.post(state, host="codex", session=SID, call_id="exec-a", tool="Bash",
            repo_root=repo, outcome="success", bash_exit=0, transcript=str(tr), turn_id="turn-1")

    io.pre(state, host="codex", session=SID, call_id="exec-b", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-b", int(t_b_pre * 1e9))
    io.pre(state, host="codex", session=SID, call_id="exec-c", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-c", int(t_c_pre * 1e9))

    # Simulate compaction dropping exec-a's pre/post records while leaving floor > 0.
    jpath = io.journal_path(state)
    kept = [
        json.dumps({"ev": "floor", "floor": 2, "seq": 0}),
        *[
            raw
            for raw in jpath.read_text(encoding="utf-8").splitlines()
            if raw.strip() and json.loads(raw).get("call") != "exec-a"
        ],
    ]
    jpath.write_text("\n".join(kept) + "\n", encoding="utf-8")

    # 1. Replaying Pre(exec-a) after compaction must NOT close newer exec-b.
    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-a",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "echo a"},
    })) == 0
    ivs = io._intervals(io._journal_records(jpath))
    assert ivs[io.interval_key("codex", SID, "exec-b")].post_seq is None

    # 2. Fresh Pre(exec-d) closes exec-b (comp > pre), NEVER exec-c (comp < pre)!
    closed = io.close_codex_completed(
        state,
        host="codex",
        session=SID,
        transcript=str(tr),
        exclude="exec-d",
        only_prior_turn="turn-1",
        allow_same_turn_grace_seconds=io.CODEX_SAME_TURN_GRACE_SECONDS,
    )
    assert closed == ["exec-b"]
    ivs2 = io._intervals(io._journal_records(jpath))
    assert ivs2[io.interval_key("codex", SID, "exec-c")].post_seq is None


def test_p2_5_6_8_malformed_timestamps_identities_booleans_and_torn_or_escaped_lines(
    repo: Path, codex_home: Path
) -> None:
    """P2 #5, #6, #8:
    - 401-digit `completed_at_ms` must NOT raise OverflowError and must NOT block
      unrelated valid prior-turn calls.
    - Malformed offset `+00:99` must fail closed.
    - `agent_id=[]` in `hook()` must NOT fall back to main agent.
    - Boolean `wall_ns=True` / `seq=True` in journal must NOT pass positive checks.
    - Torn `item_sta` prefix and JSON-escaped `item_started`/`CommandExecution`
      after completion must fail closed."""
    now_s = time.time()
    old_comp_s = now_s - 60.0

    # P2 #5: huge int + malformed offset alongside a valid prior-turn call
    huge_rec = _item_completed("c-huge", turn_id="t2", completed_at_ms=10**400)
    bad_off = _item_completed("c-badoff", turn_id="t2", timestamp="2026-01-01T00:00:00+00:99")
    valid_prior = _item_completed("c-prior", turn_id="t1")
    tr5 = _write_transcript(codex_home, huge_rec, bad_off, valid_prior, name="2026/r5.jsonl")
    got5 = io.codex_transcript_completed(
        str(tr5),
        SID,
        {"c-huge", "c-badoff", "c-prior"},
        expected_turns={"c-huge": "t2", "c-badoff": "t2", "c-prior": "t1"},
        same_turn_calls={"c-huge", "c-badoff"},
        same_turn_min_age_seconds=15.0,
        now_s=now_s,
    )
    assert got5 == {"c-prior"}

    # P2 #8a: torn `item_sta` prefix after completion
    tr8a = codex_home / "sessions" / "2026" / "r8a.jsonl"
    tr8a.write_text(
        json.dumps(_item_completed("c-torn", turn_id="t1", completed_at_s=old_comp_s))
        + '\n{"type":"event_msg","payload":{"type":"item_sta\n',
        encoding="utf-8",
    )
    assert io.codex_transcript_completed(
        str(tr8a),
        SID,
        {"c-torn"},
        expected_turns={"c-torn": "t1"},
        same_turn_calls={"c-torn"},
        same_turn_min_age_seconds=15.0,
        now_s=now_s,
    ) == set()

    # P2 #8b: subsequent `item_started` with BOTH lifecycle strings JSON-escaped
    tr8b = codex_home / "sessions" / "2026" / "r8b.jsonl"
    tr8b.write_text(
        json.dumps(_item_completed("c-esc", turn_id="t1", completed_at_s=old_comp_s))
        + '\n{"type":"event_msg","payload":{"type":"\\u0069tem_started","thread_id":"'
        + SID
        + '","item":{"type":"\\u0043ommandExecution","id":"c-esc"}}}\n',
        encoding="utf-8",
    )
    assert io.codex_transcript_completed(
        str(tr8b),
        SID,
        {"c-esc"},
        expected_turns={"c-esc": "t1"},
        same_turn_calls={"c-esc"},
        same_turn_min_age_seconds=15.0,
        now_s=now_s,
    ) == set()

    # P2 #6a: `agent_id=[]` in hook() must NOT fall back to main agent and expire main calls
    state = repo / ".mycelium"
    tr6 = _write_transcript(
        codex_home,
        _item_completed("exec-main", turn_id="turn-1", completed_at_s=old_comp_s),
        name="2026/r6.jsonl",
    )
    io.pre(state, host="codex", session=SID, call_id="exec-main", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-main", int((now_s - 120.0) * 1e9))
    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "agent_id": [],
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-bad-agent",
        "cwd": str(repo),
        "transcript_path": str(tr6),
        "tool_input": {"command": "echo bad"},
    })) == 0
    ivs6 = io._intervals(io._journal_records(io.journal_path(state)))
    assert ivs6[io.interval_key("codex", SID, "exec-main")].post_seq is None

    # P2 #6b: boolean wall_ns=True and seq=True must fail closed (never produce valid intervals)
    with pytest.raises(ValueError):
        io._intervals([
            {
                "seq": True, "ev": "pre", "call": "c-bool-seq", "host": "codex",
                "session": SID, "tool": "Bash", "wall_ns": 1000,
                "command_checked": True, "turn_id": "t1",
            },
        ])
    with pytest.raises(ValueError):
        io._intervals([
            {
                "seq": 5, "ev": "pre", "call": "c-bool-wall", "host": "codex",
                "session": SID, "tool": "Bash", "wall_ns": True,
                "command_checked": True, "turn_id": "t1",
            },
        ])


# ---------------------------------------------------------------------------
# Codex CLI Review Round 2 Regressions (2 P1 + 6 P2)
# ---------------------------------------------------------------------------


def test_r2_p1_1_stand_in_write_failure_still_unlinks_snap_and_blocks_late_post_after_compaction(
    repo: Path, codex_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1 #1: Even if `_write_unresolved_stand_in` raises OSError (and even
    if compaction later drops the `expire` line and `.snap` somehow survived),
    `close_codex_completed` MUST still unlink `.snap` under lock AND a late
    Bash Post MUST still detect the published `host-completed` observation and
    never diff `.snap`."""
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-fail-si", turn_id="turn-1", completed_at_s=old_comp_s),
    )

    io.pre(
        state,
        host="codex",
        session=SID,
        call_id="exec-fail-si",
        tool="Bash",
        repo_root=repo,
        snapshot=True,
        command_checked=True,
        turn_id="turn-1",
    )
    _backdate_pre_wall_ns(state, "exec-fail-si", old_pre_ns)
    snap = io.snapshot_path(state, "codex", SID, "exec-fail-si")
    assert snap.exists()
    saved_snap_bytes = snap.read_bytes()

    def _boom(*_a, **_kw):
        raise OSError("simulated disk full")

    monkeypatch.setattr(io, "_write_unresolved_stand_in", _boom)
    closed = io.close_codex_completed(
        state,
        host="codex",
        session=SID,
        transcript=str(tr),
        exclude="exec-new",
        only_prior_turn="turn-1",
        allow_same_turn_grace_seconds=io.CODEX_SAME_TURN_GRACE_SECONDS,
    )
    assert closed == ["exec-fail-si"]
    # 1. `.snap` MUST have been unlinked even though stand-in write raised OSError.
    assert not snap.exists()

    # 2. Defense-in-depth: even if `.snap` could not be unlinked (e.g. read-only dir)
    #    AND compaction discarded the `expire` record, a late Bash Post STILL sees the
    #    published `host-completed` observation and refuses to diff `.snap`.
    snap.write_bytes(saved_snap_bytes)
    io.journal_path(state).write_text(
        json.dumps({"ev": "floor", "floor": 10, "seq": 0}) + "\n", encoding="utf-8"
    )
    (repo / "out" / "unrelated.csv").write_text("other\n", encoding="utf-8")
    late = io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-fail-si",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    assert late is not None
    assert late["status"] == "unavailable"
    assert late["reason"] == "own-interval-expired"
    assert late["changes"] is None


def test_r2_p1_2_boolean_seq_marks_journal_not_intact_and_lineage_index_unknown(
    repo: Path,
) -> None:
    """R2 P1 #2: A corrupt record with `"seq": true` MUST NOT be silently
    discarded by `_journal_records` while `journal_intact()` accepts it —
    `journal_intact()` MUST return False and `lineage_index` MUST treat the
    corrupt journal as unknown."""
    import lineage_index as li

    state = repo / ".mycelium"
    io.pre(state, host="claude", session="s1", call_id="c1", tool="Bash", repo_root=repo, snapshot=True)
    target = repo / "out" / "data.csv"
    target.write_text("v1\n", encoding="utf-8")
    obs = io.post(
        state, host="claude", session="s1", call_id="c1", tool="Bash",
        repo_root=repo, outcome="success", bash_exit=0,
    )
    assert obs is not None and obs["status"] == "no-known-overlap"

    # Append a corrupt record with boolean `seq: true`.
    jpath = io.journal_path(state)
    with jpath.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "seq": True, "ev": "pre", "call": "c-corrupt",
                "host": "claude", "session": "s1", "tool": "Bash", "wall_ns": 1000,
            }) + "\n"
        )
    assert io.journal_intact(jpath) is False
    result = li.query_hash(li.load(repo, write=False), _sha("v1\n"), disk=False)
    rec = result["paths"][0]["writes"][0]["record"]
    assert rec["status"] == "unknown"


def test_r2_p2_3_4_5_6_replay_post_after_compaction_earlier_ts_torn_nested_brace_and_wall_ns_overflow(
    repo: Path, codex_home: Path
) -> None:
    """R2 P2 #3, #4, #5, #6:
    - #3: Replaying `Pre(a)` AND THEN `Post(a)` after compaction dropped `a`
      MUST NOT expire newer aged `b`.
    - #4: When `completed_at_ms` predates `Pre` by 3s while `timestamp` is 1s
      after `Pre` (within 5s skew), the earlier `completed_at_ms` MUST fail the
      `Pre` boundary check.
    - #5: A torn JSON line ending in a nested `}` (`{"type":"event_msg","payload":{"item":{"id":"B"}`)
      MUST fail closed for candidate calls.
    - #6: A huge `wall_ns = 10**400` on one corrupt call MUST NOT raise
      `OverflowError` or block reconciling unrelated valid prior-turn calls."""
    state = repo / ".mycelium"
    now_s = time.time()
    t_a_pre = now_s - 120.0
    t_b_pre = now_s - 90.0
    t_b_comp = now_s - 60.0
    tr = _write_transcript(
        codex_home,
        _item_completed("exec-b", turn_id="turn-1", completed_at_s=t_b_comp),
        name="2026/r2_p2_3.jsonl",
    )

    io.pre(state, host="codex", session=SID, call_id="exec-a", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-a", int(t_a_pre * 1e9))
    io.post(state, host="codex", session=SID, call_id="exec-a", tool="Bash",
            repo_root=repo, outcome="success", bash_exit=0, transcript=str(tr), turn_id="turn-1")

    io.pre(state, host="codex", session=SID, call_id="exec-b", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="turn-1")
    _backdate_pre_wall_ns(state, "exec-b", int(t_b_pre * 1e9))

    # Compact away exec-a's journal records (`floor > 0`).
    jpath = io.journal_path(state)
    kept = [
        json.dumps({"ev": "floor", "floor": 2, "seq": 0}),
        *[
            raw
            for raw in jpath.read_text(encoding="utf-8").splitlines()
            if raw.strip() and json.loads(raw).get("call") != "exec-a"
        ],
    ]
    jpath.write_text("\n".join(kept) + "\n", encoding="utf-8")

    # Replay Pre(a) (creates fresh seq > exec-b.pre_seq) AND THEN Post(a)!
    assert io.hook(state, repo, "codex", json.dumps({
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "exec-a",
        "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "echo a"},
    })) == 0
    io.post(
        state,
        host="codex",
        session=SID,
        call_id="exec-a",
        tool="Bash",
        repo_root=repo,
        outcome="success",
        bash_exit=0,
        transcript=str(tr),
        turn_id="turn-1",
    )
    ivs = io._intervals(io._journal_records(jpath))
    assert ivs[io.interval_key("codex", SID, "exec-b")].post_seq is None

    # #4: `completed_at_ms` 3s BEFORE Pre, `timestamp` 1s AFTER Pre -> must NOT qualify!
    pre_s = 50.0
    tr4 = _write_transcript(
        codex_home,
        _item_completed(
            "c-split-ts",
            turn_id="t1",
            completed_at_ms=int((pre_s - 3.0) * 1000),
            timestamp=_iso_utc(pre_s + 1.0),
        ),
        name="2026/r2_p2_4.jsonl",
    )
    assert io.codex_transcript_completed(
        str(tr4),
        SID,
        {"c-split-ts"},
        expected_turns={"c-split-ts": "t1"},
        same_turn_calls={"c-split-ts"},
        same_turn_min_age_seconds=15.0,
        same_turn_pre_times={"c-split-ts": pre_s},
        now_s=100.0,
    ) == set()

    # #5: Torn JSON ending in a nested closing brace `}` must fail closed!
    tr5 = codex_home / "sessions" / "2026" / "r2_p2_5.jsonl"
    tr5.write_text(
        json.dumps(_item_completed("c-nested", turn_id="t1", completed_at_s=50.0))
        + '\n{"type":"event_msg","payload":{"item":{"id":"c-nested"}\n',
        encoding="utf-8",
    )
    assert io.codex_transcript_completed(
        str(tr5),
        SID,
        {"c-nested"},
        expected_turns={"c-nested": "t1"},
        same_turn_calls={"c-nested"},
        same_turn_min_age_seconds=15.0,
        now_s=100.0,
    ) == set()

    # #6: Corrupt `wall_ns = 10**400` on one same-turn call must NOT block valid prior-turn call!
    state6 = repo / ".mycelium-overflow"
    state6.mkdir()
    tr6 = _write_transcript(
        codex_home,
        _item_completed("c-prior-ok", turn_id="t1"),
        _item_completed("c-huge-wall", turn_id="t2", completed_at_s=now_s - 60.0),
        name="2026/r2_p2_6.jsonl",
    )
    io.pre(state6, host="codex", session=SID, call_id="c-prior-ok", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="t1")
    io.pre(state6, host="codex", session=SID, call_id="c-huge-wall", tool="Bash",
           repo_root=repo, snapshot=True, command_checked=True, turn_id="t2")
    _backdate_pre_wall_ns(state6, "c-huge-wall", 10**400)
    closed6 = io.close_codex_completed(
        state6,
        host="codex",
        session=SID,
        transcript=str(tr6),
        exclude="c-new-t2",
        only_prior_turn="t2",
        allow_same_turn_grace_seconds=io.CODEX_SAME_TURN_GRACE_SECONDS,
    )
    assert closed6 == ["c-prior-ok"]


def test_r2_p2_7_8_cached_hash_status_accepted_and_before_unstable_rejected(
    repo: Path,
) -> None:
    """R2 P2 #7 + #8:
    - #8: Valid `"cached"` `hash_status` (emitted by `io_observer` for cached/hard-linked
      outputs) MUST still suppress `LINEAGE GAP:` for both `no-known-overlap` and `overlap`.
    - #7: A modified entry with `before.hash_status == "unstable"` (carrying a differing
      digest) MUST NOT count as affirmative content change under `overlap`."""
    out_path, out_sha = _write_file(repo, "out/result.csv", "a,b\n1,2\n")
    out_md5 = hashlib.md5(out_path.read_bytes()).hexdigest()
    _write_declared(
        repo,
        [
            {
                "path": "out/result.csv",
                "sha256": out_sha,
                "hash_status": "matches-run",
                "tool_hash": {"md5": out_md5},
            }
        ],
    )

    # 1. Valid `cached` after.hash_status under both no-known-overlap and overlap -> suppressed!
    obs_cached_clean = _make_obs(
        repo, "clean_cached", status="no-known-overlap", created=[("out/result.csv", out_sha)]
    )
    obs_cached_clean["changes"]["created"][0]["after"]["hash_status"] = "cached"

    obs_cached_ov = _make_obs(
        repo, "ov_cached", status="overlap", created=[("out/result.csv", out_sha)]
    )
    obs_cached_ov["changes"]["created"][0]["after"]["hash_status"] = "cached"

    # 2. Modified entry with `before.hash_status == "unstable"` + differing sha -> NOT suppressed!
    obs_before_unstable = _make_obs(
        repo,
        "ov_before_unstable",
        status="overlap",
        modified_raw=[
            {
                "path": "out/result.csv",
                "before": {"sha256": "f" * 64, "bytes": 10, "hash_status": "unstable"},
                "after": {"sha256": out_sha, "bytes": 10, "hash_status": "hashed"},
            }
        ],
    )

    _write_obs_store(repo, [obs_cached_clean, obs_cached_ov, obs_before_unstable])
    events = repo / ".mycelium" / "mycelium-data-events.tmp"

    for cid in ("clean_cached", "ov_cached"):
        _write_events(events, [
            {
                "kind": "skip", "skip_id": f"sk-{cid}", "skip_reason": "script-unreadable",
                "observation_id": f"codex:{cid}", "host_session_id": "s1",
            }
        ])
        assert edl.format_lineage_gap_from_stream(
            events, repo_root=repo, state_dir=repo / ".mycelium"
        ) == "", f"{cid} should be suppressed!"

    _write_events(events, [
        {
            "kind": "skip", "skip_id": "sk-before-unstable", "skip_reason": "script-unreadable",
            "observation_id": "codex:ov_before_unstable", "host_session_id": "s1",
        }
    ])
    msg = edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    )
    assert msg.startswith("LINEAGE GAP:")
