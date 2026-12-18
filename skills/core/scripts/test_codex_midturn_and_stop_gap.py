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
        # 9. Detached command
        _item_completed("c-detached", turn_id="turn-1", completed_at_s=old_comp_s),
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
        call_id="c-detached",
        tool="Bash",
        repo_root=repo,
        snapshot=True,
        background=True,
        detached=True,
        command_checked=True,
        turn_id="turn-1",
    )
    _backdate_pre_wall_ns(state, "c-detached", old_pre_ns)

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
