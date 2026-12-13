"""End-to-end hook tests for Codex yielded-call reconciliation at Stop."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
HOOKS = HERE.parent / "hooks"
sys.path.insert(0, str(HERE))

import io_observer as io  # noqa: E402

pytestmark = pytest.mark.platform

SID = "019b9999-2222-3333-4444-555555555555"


def _item_completed(call: str, *, thread_id: str = SID, status: str = "completed", exit_code: int = 0) -> dict:
    return {
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "thread_id": thread_id,
            "item": {
                "type": "CommandExecution",
                "id": call,
                "status": status,
                "exit_code": exit_code,
            },
        },
    }


def _append_transcript(path: Path, *lines: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(json.dumps(line) + "\n")


def _setup_repo(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (repo / ".living" / name).write_text(f"# {name}\n")
    (repo / "out").mkdir()
    codex_home = tmp_path / "codex_home"
    transcript = codex_home / "sessions" / "2026" / "rollout.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("")
    env = {**os.environ, "MYCELIUM_HOOK_HOST": "codex", "CODEX_HOME": str(codex_home)}
    return repo, transcript, env


def _run_hook(repo: Path, transcript: Path, env: dict[str, str], name: str, payload: dict) -> None:
    full = {"cwd": str(repo), "session_id": SID, "transcript_path": str(transcript), **payload}
    done = subprocess.run(
        ["/bin/bash", str(HOOKS / name)],
        cwd=repo,
        input=json.dumps(full),
        text=True,
        capture_output=True,
        env=env,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr


def _bash(
    repo: Path,
    transcript: Path,
    env: dict[str, str],
    event: str,
    call: str,
    command: str,
    **extra,
) -> None:
    hook = "mycelium-io-observer.sh" if event == "PreToolUse" else "mycelium-data-tracker.sh"
    _run_hook(
        repo,
        transcript,
        env,
        hook,
        {
            "hook_event_name": event,
            "tool_name": "Bash",
            "tool_use_id": call,
            "tool_input": {"command": command},
            **extra,
        },
    )


def test_stop_hook_closes_completed_yielded_call_and_next_turn_has_no_overlap(
    tmp_path: Path,
) -> None:
    repo, transcript, env = _setup_repo(tmp_path)
    _run_hook(repo, transcript, env, "mycelium-health.sh",
              {"hook_event_name": "SessionStart", "source": "startup"})

    # Turn 1: yielded call gets PreToolUse, completes in transcript, never gets PostToolUse.
    _bash(repo, transcript, env, "PreToolUse", "call_yielded", "python3 slow.py")
    _append_transcript(transcript, _item_completed("call_yielded", exit_code=0))
    _run_hook(repo, transcript, env, "mycelium-stop-check.sh",
              {"hook_event_name": "Stop", "stop_hook_active": False})

    state = repo / ".mycelium"
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_yielded")].end_reason == "host-completed"
    snap = io.snapshot_path(state, "codex", SID, "call_yielded")
    assert not snap.exists()
    assert snap.with_name("call_yielded.unresolved").exists()

    # Turn 2: next Bash call must have no-known-overlap.
    _bash(repo, transcript, env, "PreToolUse", "call_next", "echo hi > out/next.txt")
    (repo / "out" / "next.txt").write_text("hi\n")
    _bash(repo, transcript, env, "PostToolUse", "call_next", "echo hi > out/next.txt",
          tool_response={"exit_code": 0})

    obs_records = io._read_lines(io.observations_path(state, "codex", SID))
    (next_obs,) = [r for r in obs_records if r.get("observation_id") == "codex:call_next"]
    assert next_obs["status"] == "no-known-overlap"
    assert next_obs["overlapping"] == []


def test_stop_hook_keeps_still_running_yielded_call_open_across_stop(tmp_path: Path) -> None:
    repo, transcript, env = _setup_repo(tmp_path)
    _run_hook(repo, transcript, env, "mycelium-health.sh",
              {"hook_event_name": "SessionStart", "source": "startup"})

    _bash(repo, transcript, env, "PreToolUse", "call_running", "python3 train.py")
    # No item_completed in transcript!
    _run_hook(repo, transcript, env, "mycelium-stop-check.sh",
              {"hook_event_name": "Stop", "stop_hook_active": False})

    state = repo / ".mycelium"
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_running")].post_seq is None
    assert io.snapshot_path(state, "codex", SID, "call_running").exists()

    # Turn 2: next call must still see call_running as overlapping.
    _bash(repo, transcript, env, "PreToolUse", "call_next", "echo hi > out/next.txt")
    (repo / "out" / "next.txt").write_text("hi\n")
    _bash(repo, transcript, env, "PostToolUse", "call_next", "echo hi > out/next.txt",
          tool_response={"exit_code": 0})
    obs_records = io._read_lines(io.observations_path(state, "codex", SID))
    (next_obs,) = [r for r in obs_records if r.get("observation_id") == "codex:call_next"]
    assert next_obs["status"] == "overlap"
    assert [o["call"] for o in next_obs["overlapping"]] == ["call_running"]


def test_mid_turn_item_completed_before_post_is_not_closed_prematurely(tmp_path: Path) -> None:
    repo, transcript, env = _setup_repo(tmp_path)
    _run_hook(repo, transcript, env, "mycelium-health.sh",
              {"hook_event_name": "SessionStart", "source": "startup"})

    # Yielded call starts, finishes in transcript BEFORE agent polls it.
    _bash(repo, transcript, env, "PreToolUse", "call_polled", "python3 work.py > out/res.csv")
    (repo / "out" / "res.csv").write_text("val\n42\n")
    _append_transcript(transcript, _item_completed("call_polled", exit_code=0))

    # Another PreToolUse fires mid-turn before call_polled gets its PostToolUse.
    _bash(repo, transcript, env, "PreToolUse", "call_mid", "echo checking")
    _bash(repo, transcript, env, "PostToolUse", "call_mid", "echo checking",
          tool_response={"exit_code": 0})

    # call_polled must STILL be open until its real PostToolUse arrives!
    state = repo / ".mycelium"
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_polled")].post_seq is None

    # Now agent polls and Codex fires the real PostToolUse for call_polled.
    _bash(repo, transcript, env, "PostToolUse", "call_polled", "python3 work.py > out/res.csv",
          tool_response={"exit_code": 0})
    obs_records = io._read_lines(io.observations_path(state, "codex", SID))
    (polled_obs,) = [r for r in obs_records if r.get("observation_id") == "codex:call_polled"]
    assert polled_obs["changes"] is not None
    assert [c["path"] for c in polled_obs["changes"]["created"]] == ["out/res.csv"]
    assert polled_obs["reason"] != "own-interval-expired"
