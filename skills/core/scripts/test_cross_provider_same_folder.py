"""Cross-provider same-folder isolation end-to-end hook tests.

Verifies that concurrent Claude Code, Codex, and Antigravity sessions running
in the exact same directory do not blame each other for each other's file edits,
commits, runtime files (.claude/.codex/.mycelium), `.living/` updates, or
non-overlapping Bash writes, while each session's own work and reflection remain
strictly enforced.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

SCRIPTS_DIR = Path(__file__).resolve().parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
IO_OBSERVER = SCRIPTS_DIR / "io_observer.py"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    living = repo / ".living"
    living.mkdir(parents=True)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n")
    (repo / "model.py").write_text("x = 0\n")
    (repo / "claude_work.py").write_text("c = 0\n")
    (repo / "codex_work.py").write_text("k = 0\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "initial"],
        check=True,
    )
    return repo


def _run_hook(
    repo: Path,
    host: str,
    session_id: str,
    hook_name: str,
    payload: dict,
):
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    env.pop("CLAUDE_PROJECT_DIR", None)
    return subprocess.run(
        [str(HOOKS_DIR / hook_name)],
        cwd=repo,
        input=json.dumps({"cwd": str(repo), "session_id": session_id, **payload}),
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=120,
    )


def _start(repo: Path, host: str, session_id: str) -> None:
    res = _run_hook(
        repo,
        host,
        session_id,
        "mycelium-health.sh",
        {"source": "startup", "hook_event_name": "SessionStart"},
    )
    assert res.returncode == 0, res.stderr


def _edit(repo: Path, host: str, session_id: str, path: Path) -> None:
    if host == "codex":
        payload = {
            "tool_name": "apply_patch",
            "hook_event_name": "PostToolUse",
            "tool_input": {
                "command": f"*** Begin Patch\n*** Update File: {path}\n@@\n*** End Patch\n"
            },
            "tool_response": {"exit_code": 0},
        }
    else:
        payload = {
            "tool_name": "Edit",
            "hook_event_name": "PostToolUse",
            "tool_input": {"file_path": str(path)},
            "tool_response": {"exit_code": 0},
        }
    res = _run_hook(repo, host, session_id, "mycelium-activity-tracker.sh", payload)
    assert res.returncode == 0, res.stderr


def _stop(repo: Path, host: str, session_id: str, active: bool = False):
    res = _run_hook(
        repo,
        host,
        session_id,
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": active},
    )
    assert res.returncode == 0, res.stderr
    return res


def _blocked(stop) -> bool:
    return bool(stop.stdout.strip()) and json.loads(stop.stdout).get("decision") == "block"


def _note(repo: Path, text: str) -> None:
    path = repo / ".living" / "learnings.md"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n### [2026-12-04] {text}\n- noted\n")


def _write_handoff(repo: Path, host: str, session_id: str) -> None:
    handoff = repo / ".mycelium" / "run" / host / session_id / "last-session.md"
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        "## What was worked on\n- Work item.\n\n"
        "## Key decisions made\n- None.\n\n"
        "## Blockers & surprises\n- None.\n\n"
        "## Current state\n- Clean.\n\n"
        "## Next steps\n- Continue.\n",
        encoding="utf-8",
    )


def test_claude_edit_in_same_folder_does_not_block_readonly_codex_session(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")

    # Claude edits model.py and writes .claude/.codex runtime files; Codex stays read-only.
    (repo / "model.py").write_text("x = 1\n")
    _edit(repo, "claude", "claude-1", repo / "model.py")
    (repo / ".claude").mkdir(exist_ok=True)
    (repo / ".claude" / "session-state.tmp").write_text("claude runtime\n")
    (repo / ".codex").mkdir(exist_ok=True)
    (repo / ".codex" / "state.tmp").write_text("codex runtime\n")

    codex_stop_1 = _stop(repo, "codex", "codex-1")
    assert not _blocked(codex_stop_1), codex_stop_1.stdout
    assert codex_stop_1.stdout == "", codex_stop_1.stdout

    # Claude finishes reflection and Stop; Claude's log keeps model.py.
    _note(repo, "claude model update")
    _edit(repo, "claude", "claude-1", repo / ".living" / "learnings.md")
    _write_handoff(repo, "claude", "claude-1")
    claude_stop_1 = _stop(repo, "claude", "claude-1")
    assert not _blocked(claude_stop_1), claude_stop_1.stdout
    logs = sorted(p for p in (repo / ".living" / "log").glob("*.md") if p.name != "LOG_REGISTRY.md")
    assert len(logs) == 1
    assert "model.py" in logs[0].read_text(encoding="utf-8")

    # Turn 2: Codex has only a carried baseline. Claude edits second.py via pure shell
    # (no Edit hook; attributed at solo accepted Stop), updates .living/learnings.md,
    # and completes Stop. Read-only Codex must stay quiet.
    (repo / "second.py").write_text("y = 1\n")
    _note(repo, "claude second update")
    _edit(repo, "claude", "claude-1", repo / ".living" / "learnings.md")
    _write_handoff(repo, "claude", "claude-1")
    claude_stop_2 = _stop(repo, "claude", "claude-1")
    assert not _blocked(claude_stop_2), claude_stop_2.stdout

    codex_stop_2 = _stop(repo, "codex", "codex-1")
    assert not _blocked(codex_stop_2), codex_stop_2.stdout
    assert codex_stop_2.stdout == "", codex_stop_2.stdout
    assert not (repo / ".mycelium" / "run" / "codex" / "codex-1" / "active-session-log.tmp").exists()


def test_codex_own_work_still_enforced_while_claude_edits_other_file_in_same_folder(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")

    # Claude edits claude_work.py via Edit hook; Codex edits codex_work.py via shell.
    (repo / "claude_work.py").write_text("c = 1\n")
    _edit(repo, "claude", "claude-1", repo / "claude_work.py")
    (repo / "codex_work.py").write_text("k = 1\n")

    codex_stop_blocked = _stop(repo, "codex", "codex-1")
    assert _blocked(codex_stop_blocked), codex_stop_blocked.stdout
    reason = json.loads(codex_stop_blocked.stdout)["reason"]
    assert "codex_work.py" in reason
    assert "claude_work.py" not in reason

    _note(repo, "codex work recorded")
    _write_handoff(repo, "codex", "codex-1")
    codex_stop_ok = _stop(repo, "codex", "codex-1", active=True)
    assert not _blocked(codex_stop_ok), codex_stop_ok.stdout

    codex_logs = [
        p for p in (repo / ".living" / "log").glob("*.md")
        if p.name != "LOG_REGISTRY.md" and "codex_work.py" in p.read_text(encoding="utf-8")
    ]
    assert len(codex_logs) == 1
    assert "claude_work.py" not in codex_logs[0].read_text(encoding="utf-8")


def test_io_observer_non_overlapping_bash_write_attributed_mid_turn(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")

    state_dir = repo / ".mycelium"
    pre = subprocess.run(
        [
            sys.executable,
            str(IO_OBSERVER),
            "pre",
            "--state-dir",
            str(state_dir),
            "--host",
            "claude",
            "--session",
            "claude-1",
            "--call-id",
            "call-1",
            "--tool",
            "Bash",
            "--snapshot",
            "--repo-root",
            str(repo),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    assert pre.returncode == 0

    (repo / "generated.csv").write_text("a,b\n1,2\n")

    post = subprocess.run(
        [
            sys.executable,
            str(IO_OBSERVER),
            "post",
            "--state-dir",
            str(state_dir),
            "--host",
            "claude",
            "--session",
            "claude-1",
            "--call-id",
            "call-1",
            "--tool",
            "Bash",
            "--repo-root",
            str(repo),
            "--outcome",
            "success",
            "--bash-exit",
            "0",
            "--bash-cmd",
            "python3 gen.py",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    assert post.returncode == 0

    # Before Claude runs Stop, read-only Codex Stop must not blame Codex for generated.csv.
    codex_stop = _stop(repo, "codex", "codex-1")
    assert not _blocked(codex_stop), codex_stop.stdout
    assert codex_stop.stdout == "", codex_stop.stdout


def test_concurrent_active_stop_does_not_steal_peer_unattributed_writes_or_commits(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")

    # Claude does attributed work; Codex has an active transaction and writes/commits via shell.
    (repo / "claude_work.py").write_text("c = 1\n")
    _edit(repo, "claude", "claude-1", repo / "claude_work.py")
    (repo / "codex_work.py").write_text("k = 1\n")
    (repo / "codex_committed.py").write_text("z = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "codex_committed.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "codex shell commit"], check=True)

    # Claude accepts Stop while codex-1 is still active: must not steal Codex's unattributed edits/commit.
    _note(repo, "claude only work")
    _edit(repo, "claude", "claude-1", repo / ".living" / "learnings.md")
    _write_handoff(repo, "claude", "claude-1")
    claude_stop = _stop(repo, "claude", "claude-1")
    assert not _blocked(claude_stop), claude_stop.stdout

    # Codex hits Stop without reflecting -> must block naming both codex_work.py and codex_committed.py.
    codex_stop = _stop(repo, "codex", "codex-1")
    assert _blocked(codex_stop), codex_stop.stdout
    reason = json.loads(codex_stop.stdout)["reason"]
    assert "codex_work.py" in reason
    assert "codex_committed.py" in reason
    assert "claude_work.py" not in reason


def test_foreign_living_update_does_not_satisfy_other_provider_stop(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")

    (repo / "claude_work.py").write_text("c = 1\n")
    _edit(repo, "claude", "claude-1", repo / "claude_work.py")
    (repo / "codex_work.py").write_text("k = 1\n")
    _edit(repo, "codex", "codex-1", repo / "codex_work.py")

    # Only Claude reflects in .living/learnings.md and completes Stop.
    _note(repo, "claude reflection only")
    _edit(repo, "claude", "claude-1", repo / ".living" / "learnings.md")
    _write_handoff(repo, "claude", "claude-1")
    claude_stop = _stop(repo, "claude", "claude-1")
    assert not _blocked(claude_stop), claude_stop.stdout

    # Codex never updated .living/ -> Claude's .living/ entry must NOT let Codex pass Stop.
    codex_stop_blocked = _stop(repo, "codex", "codex-1")
    assert _blocked(codex_stop_blocked), codex_stop_blocked.stdout
    assert ".living/ not updated" in json.loads(codex_stop_blocked.stdout)["reason"]

    # Once Codex records its own note in .living/learnings.md, Codex Stop accepts.
    _note(repo, "codex reflection")
    _write_handoff(repo, "codex", "codex-1")
    codex_stop_ok = _stop(repo, "codex", "codex-1", active=True)
    assert not _blocked(codex_stop_ok), codex_stop_ok.stdout


def test_io_observer_multiedit_rewritten_and_overlap_guard(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    rerun = repo / "rerun.txt"
    rerun.write_text("same\n")
    old_t = time.time() - 10
    os.utime(rerun, (old_t, old_t))

    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")
    state_dir = repo / ".mycelium"

    # 1) MultiEdit hook through io_observer._publish_edit attributes model.py mid-turn.
    pre_me = subprocess.run(
        [sys.executable, str(IO_OBSERVER), "hook", "--state-dir", str(state_dir),
         "--repo-root", str(repo), "--host", "claude"],
        cwd=repo,
        input=json.dumps({
            "cwd": str(repo), "session_id": "claude-1", "tool_use_id": "me-1",
            "hook_event_name": "PreToolUse", "tool_name": "MultiEdit",
            "tool_input": {"file_path": str(repo / "model.py"), "edits": []},
        }),
        text=True, capture_output=True, check=True,
    )
    assert pre_me.returncode == 0
    (repo / "model.py").write_text("x = 2\n")
    post_me = subprocess.run(
        [sys.executable, str(IO_OBSERVER), "hook", "--state-dir", str(state_dir),
         "--repo-root", str(repo), "--host", "claude"],
        cwd=repo,
        input=json.dumps({
            "cwd": str(repo), "session_id": "claude-1", "tool_use_id": "me-1",
            "hook_event_name": "PostToolUse", "tool_name": "MultiEdit",
            "tool_input": {"file_path": str(repo / "model.py"), "edits": []},
            "tool_response": {"success": True},
        }),
        text=True, capture_output=True, check=True,
    )
    assert post_me.returncode == 0

    # 2) Deterministic Bash "rewritten" (same bytes, new inode/ctime) gets attributed.
    # Prime io_observer's hash cache first so io_observer classifies the replace as "rewritten".
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "pre", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "bash-seed",
         "--tool", "Bash", "--snapshot", "--repo-root", str(repo)],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    rerun.write_text("same\n")
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "post", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "bash-seed",
         "--tool", "Bash", "--repo-root", str(repo), "--outcome", "success",
         "--bash-exit", "0", "--bash-cmd", "seed rerun"],
        cwd=repo, capture_output=True, text=True, check=True,
    )

    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "pre", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "bash-rw",
         "--tool", "Bash", "--snapshot", "--repo-root", str(repo)],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    tmp_rw = repo / ".mycelium" / "rw-tmp.txt"
    tmp_rw.write_text("same\n")
    tmp_rw.replace(rerun)
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "post", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "bash-rw",
         "--tool", "Bash", "--repo-root", str(repo), "--outcome", "success",
         "--bash-exit", "0", "--bash-cmd", "rerun"],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    obs_lines = [
        json.loads(line)
        for line in (state_dir / "io" / "obs" / "claude" / "claude-1.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    rw_obs = next(o for o in obs_lines if o.get("observation_id") == "claude:bash-rw")
    assert [e["path"] for e in rw_obs["changes"]["rewritten"]] == ["rerun.txt"]
    assert rw_obs["changes"]["modified"] == []

    # Read-only Codex must not blame itself for model.py or rerun.txt.
    codex_stop = _stop(repo, "codex", "codex-1")
    assert not _blocked(codex_stop), codex_stop.stdout

    # 3) Negative probe: overlapping Bash calls must NOT write overlap.py to attribution ledger.
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "pre", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "ov-a",
         "--tool", "Bash", "--snapshot", "--repo-root", str(repo)],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "pre", "--state-dir", str(state_dir),
         "--host", "codex", "--session", "codex-1", "--call-id", "ov-b",
         "--tool", "Bash", "--snapshot", "--repo-root", str(repo)],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    (repo / "overlap.py").write_text("ov = 1\n")
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "post", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "ov-a",
         "--tool", "Bash", "--repo-root", str(repo), "--outcome", "success",
         "--bash-exit", "0", "--bash-cmd", "overlap"],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    ledger_text = (state_dir / "write-attribution.ndjson").read_text(encoding="utf-8")
    assert "overlap.py" not in ledger_text


def test_antigravity_ide_edit_and_living_attribution_isolated_from_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "codex", "codex-1")
    codex_log_name = Path(
        (repo / ".mycelium" / "run" / "codex" / "codex-1" / "active-session-log.tmp")
        .read_text(encoding="utf-8")
        .splitlines()[0]
    ).name
    _start(repo, "claude", "claude-1")

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cid = "a0000000-0000-4000-8000-000000000099"
    logs = tmp_path / "home" / ".gemini" / "antigravity-ide" / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    steps = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"},
    ]
    transcript.write_text(json.dumps(steps[0]) + "\n", encoding="utf-8")

    spec = importlib.util.spec_from_file_location("antigravity_hooks", SCRIPTS_DIR / "antigravity_hooks.py")
    assert spec and spec.loader
    ag = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ag)

    base_payload = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(logs.parent.parent),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
        "modelName": "gemini-test",
    }
    ag.dispatch("PreInvocation", base_payload)

    # Antigravity edits model.py and .living/learnings.md.
    (repo / "model.py").write_text("x = 9\n")
    step1 = {"step_index": 1, "type": "WRITE_TO_FILE", "status": "DONE",
             "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(repo / "model.py")}}}
    _note(repo, "antigravity reflection")
    step2 = {"step_index": 2, "type": "WRITE_TO_FILE", "status": "DONE",
             "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(repo / ".living" / "learnings.md")}}}
    transcript.write_text("\n".join(json.dumps(s) for s in [*steps, step1, step2]) + "\n", encoding="utf-8")

    ag.dispatch("PostToolUse", {
        **base_payload,
        "stepIdx": 1,
        "toolCall": step1["toolCall"],
    })
    ag.dispatch("PostToolUse", {
        **base_payload,
        "stepIdx": 2,
        "toolCall": step2["toolCall"],
    })

    # Verify .living/learnings.md is attributed to antigravity-ide in write-attribution.ndjson.
    ledger_records = [
        json.loads(line)
        for line in (repo / ".mycelium" / "write-attribution.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        r.get("path") == ".living/learnings.md" and r.get("host") == "antigravity-ide"
        for r in ledger_records
    )

    # Read-only Codex must stay quiet AND remove its own empty log cleanly.
    codex_stop = _stop(repo, "codex", "codex-1")
    assert not _blocked(codex_stop), codex_stop.stdout
    assert codex_stop.stdout == ""
    assert not (repo / ".living" / "log" / codex_log_name).exists()
    assert codex_log_name not in (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")

    # Active Claude session with its own project edit cannot piggyback on Antigravity's .living/ edit.
    (repo / "claude_work.py").write_text("c = 9\n")
    _edit(repo, "claude", "claude-1", repo / "claude_work.py")
    claude_stop = _stop(repo, "claude", "claude-1")
    assert _blocked(claude_stop), claude_stop.stdout
    assert ".living/ not updated" in json.loads(claude_stop.stdout)["reason"]


def test_stop_does_not_overwrite_peer_later_write_and_bash_living_is_attributed(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "claude", "claude-1")
    _start(repo, "codex", "codex-1")

    # Case 1 (F1): Claude edits model.py first; Codex later edits model.py via shell;
    # Claude reflects via observed Bash call (F2) and completes Stop while Codex is live.
    (repo / "model.py").write_text("x = 1\n")
    _edit(repo, "claude", "claude-1", repo / "model.py")

    (repo / "model.py").write_text("x = 2\n")
    (repo / "codex_work.py").write_text("k = 1\n")

    state_dir = repo / ".mycelium"
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "pre", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "bash-living",
         "--tool", "Bash", "--snapshot", "--repo-root", str(repo)],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    _note(repo, "claude bash reflection")
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "post", "--state-dir", str(state_dir),
         "--host", "claude", "--session", "claude-1", "--call-id", "bash-living",
         "--tool", "Bash", "--repo-root", str(repo), "--outcome", "success",
         "--bash-exit", "0", "--bash-cmd", "cat >> .living/learnings.md"],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    _write_handoff(repo, "claude", "claude-1")
    claude_stop = _stop(repo, "claude", "claude-1")
    assert not _blocked(claude_stop), claude_stop.stdout

    # Codex must STILL block naming model.py and demanding Codex's own .living/ update.
    codex_stop = _stop(repo, "codex", "codex-1")
    assert _blocked(codex_stop), codex_stop.stdout
    reason = json.loads(codex_stop.stdout)["reason"]
    assert "model.py" in reason
    assert "codex_work.py" in reason
    assert ".living/ not updated" in reason


def test_io_observer_bytes_unknown_and_app_living_retry_do_not_steal_peer_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "codex", "codex-1")
    state_dir = repo / ".mycelium"

    # Codex already owns model.py on disk.
    (repo / "model.py").write_text("x = 10\n")
    _edit(repo, "codex", "codex-1", repo / "model.py")

    # Case 1 (F3): Delayed bytes_unknown observation from Antigravity App must not overwrite Codex's model.py.
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "hook", "--state-dir", str(state_dir),
         "--repo-root", str(repo), "--host", "antigravity-app"],
        cwd=repo,
        input=json.dumps({
            "cwd": str(repo), "session_id": "ag-late-1", "tool_use_id": "late-1",
            "hook_event_name": "PreToolUse", "tool_name": "Write",
            "tool_input": {"file_path": str(repo / "model.py")},
        }),
        text=True, capture_output=True, check=True,
    )
    subprocess.run(
        [sys.executable, str(IO_OBSERVER), "hook", "--state-dir", str(state_dir),
         "--repo-root", str(repo), "--host", "antigravity-app"],
        cwd=repo,
        input=json.dumps({
            "cwd": str(repo), "session_id": "ag-late-1", "tool_use_id": "late-1",
            "hook_event_name": "PostToolUse", "tool_name": "Write",
            "tool_input": {"file_path": str(repo / "model.py")},
            "tool_response": {"success": True, "mycelium_bytes_unknown": True},
        }),
        text=True, capture_output=True, check=True,
    )
    records = [
        json.loads(line)
        for line in (state_dir / "write-attribution.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    model_rec = [r for r in records if r.get("path") == "model.py"][-1]
    assert (model_rec["host"], model_rec["session"]) == ("codex", "codex-1")

    # Case 2 (F4): Antigravity App credit_app_edit & recover_app_edits attribute .living/ without
    # stealing peer's newer .living/ edit on Stop retry.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cid = "a0000000-0000-4000-8000-000000000123"
    logs = tmp_path / "home" / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    steps = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"},
    ]
    transcript.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")

    import antigravity_app_store as app_store
    spec = importlib.util.spec_from_file_location("antigravity_hooks", SCRIPTS_DIR / "antigravity_hooks.py")
    assert spec and spec.loader
    ag = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ag)

    _note(repo, "app callback note")
    import hashlib
    living_path = str((repo / ".living" / "learnings.md").resolve())
    cb_sha = hashlib.sha256((repo / ".living" / "learnings.md").read_bytes()).hexdigest()
    call_rec = {
        "step": 1, "source_step": 1, "call_id": "app-living-1",
        "tool": "write_file", "path": living_path, "kind": app_store.EDIT_OVERWRITE,
        "content_sha256": cb_sha,
    }
    rec_rec = {
        "step": 2, "source_step": 2, "call_id": "app-living-2",
        "tool": "write_file", "path": living_path, "kind": app_store.EDIT_OVERWRITE,
        "content_sha256": "0" * 64,  # peer changed file after step 2 -> hash mismatch!
    }
    monkeypatch.setattr(app_store, "edit", lambda *_a, **_k: call_rec)
    monkeypatch.setattr(
        app_store,
        "recover_edits",
        lambda *_a, **_k: {"status": "complete", "reason": "", "edits": [call_rec, rec_rec], "rejected": {}},
    )
    app_payload = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(logs.parent.parent),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
        "modelName": "gemini-app",
    }
    ag.dispatch("PreInvocation", app_payload, host="antigravity-app")
    ag.dispatch(
        "PostToolUse",
        {**app_payload, "stepIdx": 1, "toolCall": {"name": "write_file", "args": {"TargetFile": living_path}}},
        host="antigravity-app",
    )

    # Codex updates .living/learnings.md afterwards -> Codex now owns .living/learnings.md.
    _note(repo, "codex later living update")
    _edit(repo, "codex", "codex-1", repo / ".living" / "learnings.md")

    # App Stop runs recover_app_edits: step 1 is already marked living-attr done,
    # step 2 hash mismatches -> Codex's ownership must remain intact!
    ag.dispatch(
        "Stop",
        {**app_payload, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL"},
        host="antigravity-app",
    )
    after_records = [
        json.loads(line)
        for line in (state_dir / "write-attribution.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    living_rec = [r for r in after_records if r.get("path") == ".living/learnings.md"][-1]
    assert (living_rec["host"], living_rec["session"]) == ("codex", "codex-1")


def test_activity_tracker_batch_failure_leaves_no_attribution_ledger(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _start(repo, "codex", "codex-1")
    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    assert not ledger.exists()

    # Valid BATCH=1 paths for a session whose run state is corrupt (exit 70):
    # activity tracker must fail BEFORE creating or writing write-attribution.ndjson.
    corrupt_run = repo / ".mycelium" / "run" / "antigravity-app" / "ag-batch-corrupt"
    corrupt_run.mkdir(parents=True)
    (corrupt_run / "active-session-log.tmp").write_text("CORRUPT\n", encoding="utf-8")
    paths = [str((repo / "model.py").resolve()), str((repo / "claude_work.py").resolve())]
    import hashlib
    digest = hashlib.sha256("\n".join(paths).encode("utf-8")).hexdigest()
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = "antigravity-app"
    env["MYCELIUM_ANTIGRAVITY_ACTIVITY_BATCH"] = "1"
    env.pop("CLAUDE_PROJECT_DIR", None)
    res = subprocess.run(
        [str(HOOKS_DIR / "mycelium-activity-tracker.sh")],
        cwd=repo,
        input=json.dumps({
            "cwd": str(repo),
            "session_id": "ag-batch-corrupt",
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_paths": paths},
            "tool_response": {"success": True},
            "mycelium_activity_batch": {"id": "batch-1", "count": 2, "sha256": digest},
        }),
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=120,
    )
    assert res.returncode == 70, res.stderr
    assert not ledger.exists()


def test_moved_session_excludes_foreign_attributed_write_in_old_checkout(
    tmp_path: Path,
) -> None:
    main = tmp_path / "main"
    main.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(["git", "-C", str(main), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(main), "config", "user.name", "T"], check=True)
    for folder in (main, main / "sub"):
        (folder / ".living").mkdir(parents=True)
        for name in ("learnings.md", "decisions.md", "conventions.md"):
            (folder / ".living" / name).write_text(f"# {name}\n")
    (main / "sub" / "mine.py").write_text("m = 0\n")
    (main / "sub" / "theirs.py").write_text("t = 0\n")
    (main / ".gitignore").write_text(".mycelium/\n.claude/\n")
    subprocess.run(["git", "-C", str(main), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(main), "commit", "-q", "-m", "init"], check=True)
    worktree = main / ".claude" / "worktrees" / "w"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "w", str(worktree)], check=True)

    _start(main / "sub", "claude", "claude-old")
    _start(main / "sub", "codex", "codex-move")

    # Claude edits theirs.py in old checkout; Codex edits mine.py via shell in old checkout.
    (main / "sub" / "theirs.py").write_text("t = 1\n")
    _edit(main / "sub", "claude", "claude-old", main / "sub" / "theirs.py")
    (main / "sub" / "mine.py").write_text("m = 1\n")

    # Codex moves to worktree/sub and runs Stop -> adopts mine.py, ignores theirs.py.
    sub_wt = worktree / "sub"
    codex_stop = _run_hook(
        sub_wt,
        "codex",
        "codex-move",
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": False},
    )
    assert codex_stop.returncode == 0
    assert _blocked(codex_stop), codex_stop.stdout
    reason = json.loads(codex_stop.stdout)["reason"]
    assert "mine.py" in reason
    assert "theirs.py" not in reason
