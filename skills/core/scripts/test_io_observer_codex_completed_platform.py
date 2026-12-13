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


def test_stop_hook_reconciles_subagent_yielded_call_without_touching_parent_or_sibling(
    tmp_path: Path,
) -> None:
    repo, main_transcript, env = _setup_repo(tmp_path)
    sub1 = "019b9999-aaaa-3333-4444-555555555555"
    sub2 = "019b9999-bbbb-3333-4444-555555555555"
    sub1_transcript = main_transcript.with_name("rollout-sub1.jsonl")
    sub1_transcript.write_text("")

    _run_hook(repo, main_transcript, env, "mycelium-health.sh",
              {"hook_event_name": "SessionStart", "source": "startup"})

    # Parent has an open yielded call, sibling SUB2 has an open call, and SUB1
    # has a yielded call that finishes in SUB1's rollout transcript without Post.
    _bash(repo, main_transcript, env, "PreToolUse", "call_parent_open", "python3 parent.py")
    _bash(repo, sub1_transcript, env, "PreToolUse", "call_sub1_yielded", "python3 sub1.py",
          agent_id=sub1)
    _bash(repo, main_transcript, env, "PreToolUse", "call_sub2_open", "python3 sub2.py",
          agent_id=sub2)

    _append_transcript(sub1_transcript, _item_completed("call_sub1_yielded", thread_id=sub1, exit_code=0))

    # Subagent SUB1 fires Stop with parent's session_id, agent_id=sub1, and sub1's transcript.
    _run_hook(repo, sub1_transcript, env, "mycelium-stop-check.sh",
              {"hook_event_name": "Stop", "stop_hook_active": False, "agent_id": sub1})

    state = repo / ".mycelium"
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_sub1_yielded")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "call_parent_open")].post_seq is None
    assert intervals[io.interval_key("codex", SID, "call_sub2_open")].post_seq is None

    obs_records = io._read_lines(io.observations_path(state, "codex", SID))
    (sub1_obs,) = [r for r in obs_records if r.get("observation_id") == "codex:call_sub1_yielded"]
    assert sub1_obs["agent_id"] == sub1
    assert sub1_obs["status"] == "unavailable"
    assert sub1_obs["reason"] == "call-unresolved"

    # Close parent and sub2 normally so next turn has zero open calls.
    _bash(repo, main_transcript, env, "PostToolUse", "call_parent_open", "python3 parent.py",
          tool_response={"exit_code": 0})
    _bash(repo, main_transcript, env, "PostToolUse", "call_sub2_open", "python3 sub2.py",
          agent_id=sub2, tool_response={"exit_code": 0})

    # Next turn's Bash call must NOT overlap with SUB1's reconciled yielded call.
    _bash(repo, main_transcript, env, "PreToolUse", "call_next", "echo ok > out/after_sub1.txt")
    (repo / "out" / "after_sub1.txt").write_text("ok\n")
    _bash(repo, main_transcript, env, "PostToolUse", "call_next", "echo ok > out/after_sub1.txt",
          tool_response={"exit_code": 0})
    obs_after = io._read_lines(io.observations_path(state, "codex", SID))
    (next_obs,) = [r for r in obs_after if r.get("observation_id") == "codex:call_next"]
    assert next_obs["status"] == "no-known-overlap"
    assert next_obs["overlapping"] == []


def test_concurrent_parent_and_subagent_stop_processes_do_not_duplicate_observation(
    tmp_path: Path,
) -> None:
    repo, main_transcript, env = _setup_repo(tmp_path)
    sub1 = "019b9999-cccc-3333-4444-555555555555"
    sub1_transcript = main_transcript.with_name("rollout-sub1-race.jsonl")
    sub1_transcript.write_text("")

    _run_hook(repo, main_transcript, env, "mycelium-health.sh",
              {"hook_event_name": "SessionStart", "source": "startup"})
    _bash(repo, sub1_transcript, env, "PreToolUse", "call_race_proc", "python3 sub1.py",
          agent_id=sub1)
    _append_transcript(
        sub1_transcript,
        _item_completed("call_race_proc", thread_id=sub1, exit_code=0),
    )

    state = repo / ".mycelium"
    snap = io.snapshot_path(state, "codex", SID, "call_race_proc")
    stand_in = snap.with_name("call_race_proc.unresolved")
    # Seed the Step 2 state (`published: False`) as if subagent Stop failed mid-Step-3
    # and now both subagent Stop and parent Stop race as separate OS processes.
    stand_in.write_text(
        json.dumps(
            {
                "call": "call_race_proc",
                "reason": "host-completed",
                "agent": sub1,
                "journal": {
                    "id": "j1",
                    "pre_seq": 1,
                    "post_seq": 2,
                    "expired": True,
                    "end_reason": "host-completed",
                },
                "repo_root": os.path.realpath(repo),
                "published": False,
            }
        )
    )
    snap.unlink()

    cmd = [
        sys.executable,
        str(HERE / "io_observer.py"),
        "turn-end",
        "--state-dir",
        str(state),
        "--host",
        "codex",
        "--session",
        SID,
        "--stop-payload-stdin",
    ]
    sub_payload = json.dumps(
        {"session_id": SID, "agent_id": sub1, "transcript_path": str(sub1_transcript)}
    )
    parent_payload = json.dumps(
        {"session_id": SID, "transcript_path": str(main_transcript)}
    )

    # Launch both Stop processes simultaneously to exercise real cross-process flock.
    p_sub = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    p_parent = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    _, err_sub = p_sub.communicate(sub_payload, timeout=30)
    _, err_parent = p_parent.communicate(parent_payload, timeout=30)
    assert p_sub.returncode == 0, err_sub
    assert p_parent.returncode == 0, err_parent

    obs_records = io._read_lines(io.observations_path(state, "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["observation_id"] == "codex:call_race_proc"
    assert obs_records[0]["agent_id"] == sub1
    assert json.loads(stand_in.read_text())["published"] is True
    assert not io._open_marker_path(state, "codex", SID, "call_race_proc").exists()
