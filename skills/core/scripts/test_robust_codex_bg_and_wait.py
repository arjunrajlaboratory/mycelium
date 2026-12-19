"""Tests for robust untracked Codex background reconciliation and simplified wait check."""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import io_observer as io  # noqa: E402

SID = "sess-robust-bg-1"


def _iso_utc(ts_s: float) -> str:
    return (
        datetime.fromtimestamp(ts_s, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _item_completed(
    call_id: str,
    *,
    thread_id: str = SID,
    turn_id: str | None = "turn-1",
    completed_at_s: float | None = None,
) -> dict:
    item: dict = {
        "type": "CommandExecution",
        "id": call_id,
        "command": "bash run.sh",
        "exit_code": 0,
        "status": "completed",
    }
    payload: dict = {"type": "item_completed", "thread_id": thread_id, "item": item}
    if turn_id is not None:
        payload["turn_id"] = turn_id
    rec: dict = {"type": "event_msg", "payload": payload}
    if completed_at_s is not None:
        rec["timestamp"] = _iso_utc(completed_at_s)
        payload["completed_at_ms"] = int(round(completed_at_s * 1000))
    return rec


def _write_rollout(
    codex_home: Path,
    *events: dict,
    thread_id: str = SID,
    name: str = "rollout.jsonl",
) -> Path:
    sessions = codex_home / "sessions"
    path = sessions / name
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"type": "session_meta", "payload": {"id": thread_id}}
    lines = [json.dumps(meta), *(json.dumps(e) for e in events)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _backdate_pre_wall_ns(state: Path, call_id: str, wall_ns: int) -> None:
    jp = io.journal_path(state)
    updated = []
    for line in jp.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("ev") == "pre" and rec.get("call") == call_id:
            rec["wall_ns"] = wall_ns
        updated.append(json.dumps(rec, sort_keys=True))
    jp.write_text("\n".join(updated) + "\n", encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / ".living").mkdir(parents=True)
    (repo / ".mycelium").mkdir(parents=True)
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    return repo, codex_home


# ---------------------------------------------------------------------------
# Part 1: Untracked Codex background/detached calls close on `item_completed`
# ---------------------------------------------------------------------------


def test_close_codex_completed_closes_untracked_bg_and_detached_and_keeps_host_tasks_open(
    project: Path,
) -> None:
    repo, codex_home = project
    state = repo / ".mycelium"

    # 1. Untracked background-only call (task=None)
    io.pre(
        state, host="codex", session=SID, call_id="call_bg_untracked",
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=False, command_checked=True, turn_id="turn-1",
    )
    # 2. Untracked detached call (task=None — e.g. `nohup ... &` or parallel `&` yielding in Codex)
    io.pre(
        state, host="codex", session=SID, call_id="call_detached_untracked",
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=True, command_checked=True, turn_id="turn-1",
    )
    # 3. Host-managed background task (`task_id` recorded via `"launch"`): MUST stay open!
    io.pre(
        state, host="codex", session=SID, call_id="call_host_task",
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=True, command_checked=True, turn_id="turn-1",
    )
    io.post(
        state, host="codex", session=SID, call_id="call_host_task",
        tool="Bash", repo_root=repo, background=True, task_id="task-host-1",
        bash_cmd="python train.py &",
    )

    tr = _write_rollout(
        codex_home,
        _item_completed("call_bg_untracked"),
        _item_completed("call_detached_untracked"),
        _item_completed("call_host_task"),
    )

    closed = io.close_codex_completed(
        state, host="codex", session=SID, transcript=str(tr),
    )
    assert sorted(closed) == ["call_bg_untracked", "call_detached_untracked"]

    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    for cid in ("call_bg_untracked", "call_detached_untracked"):
        iv = intervals[io.interval_key("codex", SID, cid)]
        assert iv.post_seq is not None and iv.expired and iv.end_reason == "host-completed"
        assert not io._open_marker_path(state, "codex", SID, cid).exists()
    host_iv = intervals[io.interval_key("codex", SID, "call_host_task")]
    assert host_iv.post_seq is None and host_iv.task == "task-host-1"


def test_codex_untracked_detached_never_poisons_later_calls_into_24h_overlap(
    project: Path,
) -> None:
    """Mid-turn reconciliation (both prior-turn and aged same-turn) MUST close
    untracked `detached=True` Codex calls once `item_completed` is recorded so
    subsequent calls observe `no-known-overlap` instead of 24h global `overlap`."""
    repo, codex_home = project
    state = repo / ".mycelium"
    now_s = time.time()
    old_pre_ns = int((now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 60.0)) * 1e9)
    old_comp_s = now_s - (io.CODEX_SAME_TURN_GRACE_SECONDS + 20.0)

    tr = _write_rollout(
        codex_home,
        _item_completed("call_t1_det", turn_id="turn-1", completed_at_s=old_comp_s),
        _item_completed("call_t2_same_det", turn_id="turn-2", completed_at_s=old_comp_s),
    )

    # Prior-turn untracked detached command (`nohup ... &`)
    io.hook(state, repo, "codex", json.dumps({
        "session_id": SID, "turn_id": "turn-1", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_t1_det", "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "nohup python daemon.py >/dev/null 2>&1 &"},
    }))
    # Same-turn aged untracked detached command
    io.hook(state, repo, "codex", json.dumps({
        "session_id": SID, "turn_id": "turn-2", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_t2_same_det", "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "python worker.py &"},
    }))
    _backdate_pre_wall_ns(state, "call_t2_same_det", old_pre_ns)

    # Next call in turn-2 runs Pre + Post: both earlier completed calls reconcile BEFORE Pre!
    io.hook(state, repo, "codex", json.dumps({
        "session_id": SID, "turn_id": "turn-2", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_t2_after", "cwd": str(repo),
        "transcript_path": str(tr),
        "tool_input": {"command": "echo clean"},
    }))
    obs = io.post(
        state, host="codex", session=SID, call_id="call_t2_after",
        tool="Bash", repo_root=repo, bash_cmd="echo clean",
        turn_id="turn-2", transcript=str(tr),
    )
    assert obs is not None
    assert obs["status"] == "no-known-overlap"
    assert obs["overlapping"] == []


def test_close_codex_subagents_completed_closes_untracked_detached_subagent_calls(
    project: Path,
) -> None:
    repo, codex_home = project
    state = repo / ".mycelium"
    sub_id = "sub-thread-99"

    today = datetime.now(timezone.utc).strftime("%Y/%m/%d")
    main_tr = _write_rollout(
        codex_home,
        thread_id=SID,
        name=f"{today}/rollout-main-{SID}.jsonl",
    )
    sub_meta = {
        "type": "session_meta",
        "payload": {
            "id": sub_id,
            "session_id": SID,
            "parent_thread_id": SID,
            "thread_source": "subagent",
        },
    }
    sub_path = codex_home / "sessions" / today / f"rollout-sub-{sub_id}.jsonl"
    sub_path.parent.mkdir(parents=True, exist_ok=True)
    sub_path.write_text(
        "\n".join(
            json.dumps(rec)
            for rec in (
                sub_meta,
                _item_completed("sub_det", thread_id=sub_id, turn_id="sub-t1"),
                _item_completed("sub_task", thread_id=sub_id, turn_id="sub-t1"),
                {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "sub-t1"}},
            )
        )
        + "\n",
        encoding="utf-8",
    )
    assert sub_path.exists()

    io.pre(
        state, host="codex", session=SID, call_id="sub_det", agent=sub_id,
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=True, command_checked=True, turn_id="sub-t1",
    )
    io.pre(
        state, host="codex", session=SID, call_id="sub_task", agent=sub_id,
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=True, command_checked=True, turn_id="sub-t1",
    )
    io.post(
        state, host="codex", session=SID, call_id="sub_task", agent=sub_id,
        tool="Bash", repo_root=repo, background=True, task_id="sub-bg-1",
        bash_cmd="python sub_train.py &",
    )

    closed = io.close_codex_subagents_completed(
        state, host="codex", session=SID, transcript=str(main_tr),
    )
    assert closed == ["sub_det"]
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "sub_det")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "sub_task")].post_seq is None


# ---------------------------------------------------------------------------
# Part 2: Clean top-level synchronous wait recognition (`_all_ampersands_waited`)
# ---------------------------------------------------------------------------

REAL_OBC_EXEC_CMD = (
    'p=$(cat .mycelium/plugin-root);u="$p/skills/core/scripts";'
    "d=analysis/donor-curve;t=/tmp/curve18;v=analysis/matched-persistence;"
    "export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1\n"
    "bash $d/run.sh controls >$t/fcon 2>&1 & pid1=$!;"
    "bash $d/run.sh extra >$t/fext 2>&1 & pid2=$!;"
    "bash $d/run.sh challenge >$t/fch 2>&1 & pid3=$!;"
    "wait $pid1;wait $pid2;wait $pid3; "
    "tail -n 3 $t/{fcon,fext,fch};"
    "bash $d/run.sh >$t/finished 2>&1;tail -6 $t/finished"
)


@pytest.mark.parametrize(
    "command",
    [
        REAL_OBC_EXEC_CMD,
        "cmd1 & pid1=$!; cmd2 & pid2=$!; wait $pid1; wait $pid2",
        "cmd1 & pid1=$!; cmd2 & pid2=$!; wait $pid1 $pid2",
        'cmd1 & pid1=$!; cmd2 & pid2=$!; wait "$pid1" "${pid2}"',
        'cmd1 & pid1="$!"; cmd2 & pid2="${!}"; wait $pid1 $pid2',
        "cmd1 &\npid1=$!\ncmd2 &\npid2=$!\nwait $pid1 $pid2",
        "cmd1 & # job 1\npid1=$!\nwait $pid1",
        "cmd1 & p1=$!; wait $p1; cmd2 & p1=$!; wait $p1",
        "cmd1 & p1=$!; cmd2 & wait",
        "export OMP_NUM_THREADS=1; bash a.sh & bash b.sh & wait",
        "sleep 1 & echo out/*.csv; wait",
        "python a.py \\\n  --flag 1 &\npython b.py \\\n  --flag 2 &\nwait",
        "cat > cfg.txt <<'EOF'\na & b\nEOF\ncmd1 & cmd2 & wait",
        "cmd1 & pid1=$!; wait $pid1; exit 0",
        "if true; then echo setup; fi; cmd1 & cmd2 & wait",
        "grep -F [[ /dev/null & wait",
        'sleep 1 & pid=$!; export JOB_PID="$pid"; wait "$pid"',
    ],
)
def test_starts_background_job_allows_synchronous_bare_and_pid_wait(command: str) -> None:
    assert not io.starts_background_job(command), f"should be synchronous: {command!r}"


@pytest.mark.parametrize(
    "command",
    [
        "cmd1 &",
        "cmd1 & pid1=$!; echo done",
        "cmd1 & pid1=$!; cmd2 & wait $pid1",
        "cmd1 & pid1=$!; cmd2 & pid2=$!; wait $pid1",
        "cmd1 & p=$!; cmd2 & p=$!; wait $p",
        "cmd1 & p=$!; p=999; wait $p",
        "cmd1 & p=$!; unset p; wait $p",
        'for x in a b; do cmd "$x" & p=$!; done; wait $p',
        "if cond; then cmd1 & p=$!; fi; wait $p",
        "cmd1 & wait $p",
        "cmd1 & wait -n",
        "cmd1 & p=$!; wait -n $p",
        "cmd1 & p=$!; wait $p > /dev/null",
        "cmd1 & p=$!; wait $p | cat",
        "cmd1 & p=$!; false && wait $p",
        "cmd1 & p=$!; true || wait $p",
        "cmd1 & p=$!; false &&\nwait $p",
        "cmd1 & p=$!; echo hi |\nwait $p",
        "cmd1 & p=$!; wait $p &",
        "cmd1 & p=$!; (wait $p)",
        "cmd1 & p=$!; wa'it' $p",
        "cmd1 & p=$!; exit 0; wait $p",
        "cmd1 & p=$!; exec true; wait $p",
        "cmd1 & p=$!; logout; wait $p",
        "cmd1 &!\nwait",
        "cmd1 &|; wait",
        "(cmd1 &); wait",
        "$(cmd1 &); wait",
        "`cmd1 &`; wait",
        "cmd <(a &); wait",
        "cmd1 & echo foo \\\nwait",
        "cmd1 & [[\nwait\n]]",
        "cmd1 & [[ -n\nwait\n]]",
        "if true; then cmd1 & wait; fi",
        "cmd1 & disown; wait",
        "cmd1 & nohup cmd2 & wait",
        "cmd1 & p=$!; wait $p; cmd2 &",
        "cmd1 &\r\nwait",
        "sleep 1 & cat <<'; wait;'\nxyz\n; wait;",
    ],
)
def test_starts_background_job_rejects_unwaited_and_incomplete_pid_wait(command: str) -> None:
    assert io.starts_background_job(command), f"should be background: {command!r}"


def test_simplified_wait_check_is_strictly_linear() -> None:
    start = time.process_time()
    assert not io.starts_background_job("a & " * 10_000 + "wait")
    assert not io.starts_background_job("a & p=$!; wait $p; " * 5_000)
    assert io.starts_background_job("a & p=$!; " * 5_000 + "wait $p")
    # R2 P2 #6: long `printf x &&` and nested setup blocks must stay strictly O(N).
    assert not io.starts_background_job("printf x && " * 12_000 + "true; a & wait")
    assert time.process_time() - start < 4.0


def test_r1_p2_replayed_pre_preserves_active_host_task_id_across_reconciliation(
    project: Path,
) -> None:
    """Codex R1 P2 (Part 1): A replayed Pre after `Post(task_id=...)` MUST NOT
    erase the host-managed `task` id or let `close_codex_completed` close it."""
    repo, codex_home = project
    state = repo / ".mycelium"
    tr = _write_rollout(codex_home, _item_completed("call_replayed", turn_id="turn-1"))

    # 1. Pre -> Post(task_id="host-task-1") opens a host-managed background interval.
    io.pre(
        state, host="codex", session=SID, call_id="call_replayed",
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=True, command_checked=True, turn_id="turn-1",
    )
    io.post(
        state, host="codex", session=SID, call_id="call_replayed",
        tool="Bash", repo_root=repo, background=True, task_id="host-task-1",
        bash_cmd="python worker.py &",
    )
    # 2. Duplicate Pre arrives for the same call_id.
    io.pre(
        state, host="codex", session=SID, call_id="call_replayed",
        tool="Bash", repo_root=repo, snapshot=True,
        background=True, detached=True, command_checked=True, turn_id="turn-1",
    )
    # 3. Stop / reconciliation sees item_completed: MUST keep the host task open!
    assert io.close_codex_completed(state, host="codex", session=SID, transcript=str(tr)) == []
    iv = io._intervals(io._journal_records(io.journal_path(state)))[
        io.interval_key("codex", SID, "call_replayed")
    ]
    assert iv.post_seq is None and iv.task == "host-task-1"
    assert io._open_marker_path(state, "codex", SID, "call_replayed").exists()


@pytest.mark.parametrize(
    ("command", "expected_background"),
    [
        # R1 P2 #1: comments cannot clear pending PIDs; `#comment` without space is not a comment
        ('a & p=$!; b & q=$!; wait "$p" # TODO wait "$q"', True),
        ("a & p=$!; wait $p#comment", True),
        # R1 P2 #2: ordinary PID overwrites (`for`, quoted `unset`, `read`, `((...))`, `case`)
        ('a & pid=$!; for pid in 1 2; do :; done; wait "$pid"', True),
        ('a & pid=$!; unset "pid"; wait "$pid"', True),
        ('a & pid=$!; read pid <file; wait "$pid"', True),
        ('a & pid=$!; ((pid++)); wait "$pid"', True),
        ('a & pid=$!; case x in x) pid=1;; esac; wait "$pid"', True),
        # R1 P2 #3: piped or backgrounded compound loops run in subshells (parent cannot wait)
        ("for x in a; do sleep 0.25 >/dev/null 2>&1 & done | cat; wait", True),
        ("for x in a; do sleep 0.25 >/dev/null 2>&1 & done & wait", True),
        ("echo hi | while read x; do sleep 0.25 & done; wait", True),
        ("if true; then sleep 0.25 & fi | cat; wait", True),
        # R1 P2 #4: early exits after leading redirections or case pattern terminators
        ("a & 2>/dev/null exec true; wait", True),
        ('a & mode=stop; case "$mode" in stop) exit 0 ;; esac; wait', True),
        # R1 P2 #5: backslash-continued waits ARE synchronous
        ("a & \\\nwait", False),
        ('a & p=$!; wait \\\n  "$p"', False),
        # Design-gate narrowed contract + R2 P2 #1-#6: compound blocks, `&&`/`||`/`|`,
        # multiline `((...))`, `>|`, `<<<`, and unprefixed pending PID refs fail closed.
        ('false & p=$!; sleep 1 & q=$!; wait "$p" &&\nwait "$q"', True),
        ('sleep 1 & pid=$!; ((\n pid++\n)); wait "$pid"', True),
        ('sleep 1 & pid=$!; export JOB_PID="$pid"; wait "$pid"', False),
        ("for x in a; do sleep 1 >/dev/null 2>&1 & done &&\necho ok & wait", True),
        ("for x in a b; do python run.py \"$x\" & done; wait", True),
        ("sleep 1 & >| /dev/null exec true; wait", True),
        ('sleep 1 & pid=$!; <<< "2" read pid; wait "$pid"', True),
        ("grep -F [[ /dev/null & wait", False),
        ('a & pid=$!; wait "$pid" || rc=$?', True),
        ("a & wait && echo done", True),
        ('a & pid1=$!; b & pid2=$!; wait "$pid1" && wait "$pid2"', True),
        ('a & pid1=$!; b & pid2=$!; wait "$pid1" || exit 1; wait "$pid2"', True),
        ("a & wait | cat && echo done", True),
    ],
)
def test_r1_p2_wait_recognizer_regressions(command: str, expected_background: bool) -> None:
    assert io.starts_background_job(command) is expected_background, command
