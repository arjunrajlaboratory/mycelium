"""A session that moves into a linked worktree and keeps notes in its
subproject's own .living/.

The session starts in the main checkout (which holds sub/.living), then moves
to <main>/.claude/worktrees/w/sub. A shell edit left behind in the main
checkout is carried to the worktree's Stop (a MOVED SESSION triage), and Stop
starts a work cycle for it. That cycle must fingerprint the session folder's
.living/ as well as the root's, or notes recorded in sub/.living afterwards
would never satisfy Stop.

Claude Code runs hooks in the session folder; the Codex dispatcher runs them at
the worktree root with the payload cwd pointing at the subfolder.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
# (host, hook process runs in the session folder?)
HOSTS = [("claude", True), ("codex", False)]
SID = "moved-sub-session"


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def _checkouts(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    main.mkdir()
    _git("init", "-q", "-b", "main", str(main))
    _git("-C", str(main), "config", "user.email", "t@t")
    _git("-C", str(main), "config", "user.name", "T")
    for folder in (main, main / "sub"):
        (folder / ".living").mkdir(parents=True)
        for name in ("learnings.md", "decisions.md", "conventions.md"):
            (folder / ".living" / name).write_text(f"# {name}\n")
    (main / "sub" / "work.py").write_text("x = 0\n")
    (main / "sub" / "other.py").write_text("y = 0\n")
    (main / ".gitignore").write_text(".mycelium/\n.claude/\n")
    _git("-C", str(main), "add", "-A")
    _git("-C", str(main), "commit", "-q", "-m", "init")
    worktree = main / ".claude" / "worktrees" / "w"
    _git("-C", str(main), "worktree", "add", "-q", "-b", "w", str(worktree))
    return main, worktree


def _run(host: str, name: str, proc_cwd: Path, payload: dict):
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    env.pop("CLAUDE_PROJECT_DIR", None)
    return subprocess.run(
        [str(HOOKS_DIR / name)], cwd=proc_cwd, input=json.dumps(payload),
        text=True, capture_output=True, env=env, check=False, timeout=120,
    )


def _blocked(result) -> bool:
    return (bool(result.stdout.strip())
            and json.loads(result.stdout).get("decision") == "block")


def _note(living: Path) -> None:
    with (living / "learnings.md").open("a") as handle:
        handle.write("\n### [2026-11-23] moved subproject note\n- noted\n")


def _moved_session(tmp_path: Path, host: str, in_folder: bool):
    main, worktree = _checkouts(tmp_path)
    sub = worktree / "sub"
    start_cwd = main / "sub" if in_folder else main
    proc_cwd = sub if in_folder else worktree
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {"cwd": str(main / "sub"), "session_id": SID,
                  "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    # A shell edit inside the session's subproject in the old checkout: no
    # hook sees it. (One outside sub/ is not this subproject session's work.)
    (main / "sub" / "other.py").write_text("y = 1\n")
    base = {"cwd": str(sub), "session_id": SID}
    (sub / "work.py").write_text("x = 1\n")
    edit = _run(host, "mycelium-activity-tracker.sh", proc_cwd,
                {**base, "tool_name": "Edit", "hook_event_name": "PostToolUse",
                 "tool_input": {"file_path": str(sub / "work.py")},
                 "tool_response": {"exit_code": 0}})
    assert edit.returncode == 0, edit.stderr
    return sub, base, proc_cwd


def _stop(host: str, proc_cwd: Path, base: dict, active: bool):
    stop = _run(host, "mycelium-stop-check.sh", proc_cwd,
                {**base, "hook_event_name": "Stop", "stop_hook_active": active})
    assert stop.returncode == 0, stop.stderr
    return stop


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_moved_session_subproject_notes_satisfy_stop(tmp_path, host, in_folder):
    sub, base, proc_cwd = _moved_session(tmp_path, host, in_folder)
    first = _stop(host, proc_cwd, base, active=False)
    assert _blocked(first), first.stdout
    assert "MOVED SESSION" in json.loads(first.stdout)["reason"]
    _note(sub / ".living")
    second = _stop(host, proc_cwd, base, active=True)
    assert not _blocked(second), second.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_moved_session_root_notes_still_satisfy_stop(tmp_path, host, in_folder):
    sub, base, proc_cwd = _moved_session(tmp_path, host, in_folder)
    first = _stop(host, proc_cwd, base, active=False)
    assert _blocked(first), first.stdout
    _note(sub.parent / ".living")
    second = _stop(host, proc_cwd, base, active=True)
    assert not _blocked(second), second.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_notes_only_after_an_idle_move_are_accepted(tmp_path, host, in_folder):
    main, worktree = _checkouts(tmp_path)
    start_cwd = main / "sub" if in_folder else main
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {"cwd": str(main / "sub"), "session_id": SID,
                  "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr

    sub = worktree / "sub"
    proc_cwd = sub if in_folder else worktree
    payload = {"cwd": str(sub), "session_id": SID}
    idle = _stop(host, proc_cwd, payload, active=False)
    assert not _blocked(idle), idle.stdout

    _note(sub / ".living")
    stop = _stop(host, proc_cwd, payload, active=False)
    assert not _blocked(stop), stop.stdout
    assert not (worktree / ".mycelium" / "run" / host / SID
                / "active-session-log.tmp").exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_move_into_a_worktree_subproject_keeps_a_root_session_unscoped(
    tmp_path, host, in_folder
):
    main, worktree = _checkouts(tmp_path)
    start = _run(host, "mycelium-health.sh", main,
                 {"cwd": str(main), "session_id": SID,
                  "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr

    # The session moves into the linked worktree's sub/ and ends an idle turn.
    sub = worktree / "sub"
    proc_cwd = sub if in_folder else worktree
    payload = {"cwd": str(sub), "session_id": SID}
    idle = _stop(host, proc_cwd, payload, active=False)
    assert not _blocked(idle), idle.stdout

    # A shell-only write outside sub/ is still this root session's work.
    (worktree / "new_work.py").write_text("z = 1\n")
    stop = _stop(host, proc_cwd, payload, active=False)
    assert _blocked(stop), stop.stdout
    assert "new_work.py" in stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_root_session_moving_between_turns_stays_unscoped(tmp_path, host, in_folder):
    main, worktree = _checkouts(tmp_path)
    start = _run(host, "mycelium-health.sh", main,
                 {"cwd": str(main), "session_id": SID,
                  "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    root = {"cwd": str(main), "session_id": SID}
    assert not _blocked(_stop(host, main, root, active=False))

    # Next turn: edit and reflect in the linked worktree's sub/.
    sub = worktree / "sub"
    proc_cwd = sub if in_folder else worktree
    payload = {"cwd": str(sub), "session_id": SID}
    (sub / "work.py").write_text("x = 2\n")
    edit = _run(host, "mycelium-activity-tracker.sh", proc_cwd,
                {**payload, "tool_name": "Edit", "hook_event_name": "PostToolUse",
                 "tool_input": {"file_path": str(sub / "work.py")},
                 "tool_response": {"exit_code": 0}})
    assert edit.returncode == 0, edit.stderr
    _note(sub / ".living")
    first = _stop(host, proc_cwd, payload, active=False)
    if _blocked(first):
        _note(sub.parent / ".living")
        assert not _blocked(_stop(host, proc_cwd, payload, active=True))

    # Later: a shell-only write at the worktree root is still its work.
    (worktree / "later.py").write_text("z = 1\n")
    stop = _stop(host, proc_cwd, payload, active=False)
    assert _blocked(stop), stop.stdout
    assert "later.py" in stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_round_trip_through_a_worktree_drops_the_scope(tmp_path, host, in_folder):
    main, worktree = _checkouts(tmp_path)
    start_cwd = main / "sub" if in_folder else main
    home = {"cwd": str(main / "sub"), "session_id": SID}
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    assert not _blocked(_stop(host, start_cwd, home, active=False))

    # An idle turn in the linked worktree's sub/, then back home.
    sub = worktree / "sub"
    away = {"cwd": str(sub), "session_id": SID}
    assert not _blocked(_stop(host, sub if in_folder else worktree, away, active=False))
    (main / "other.py").write_text("y = 5\n")
    stop = _stop(host, start_cwd, home, active=False)
    assert _blocked(stop), stop.stdout
    assert "other.py" in stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_refused_start_elsewhere_still_drops_the_scope(tmp_path, host, in_folder):
    main, worktree = _checkouts(tmp_path)
    start_cwd = main / "sub" if in_folder else main
    home = {"cwd": str(main / "sub"), "session_id": SID}
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    # The worktree's notes folder holds a link, so SessionStart refuses there.
    learnings = worktree / ".living" / "learnings.md"
    learnings.unlink()
    learnings.symlink_to(tmp_path / "elsewhere.md")
    away = {"cwd": str(worktree / "sub"), "session_id": SID}
    _run(host, "mycelium-health.sh", worktree / "sub" if in_folder else worktree,
         {**away, "source": "compact", "hook_event_name": "SessionStart"})
    assert not (main / ".mycelium" / "run" / host / SID / "session-scope.txt").exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_read_only_sibling_run_does_not_fail_stop(tmp_path, host, in_folder):
    main, worktree = _checkouts(tmp_path)
    start_cwd = main / "sub" if in_folder else main
    home = {"cwd": str(main / "sub"), "session_id": SID}
    _run(host, "mycelium-health.sh", start_cwd,
         {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert not _blocked(_stop(host, start_cwd, home, active=False))
    run = main / ".mycelium" / "run" / host / SID
    run.chmod(0o555)
    try:
        away = {"cwd": str(worktree / "sub"), "session_id": SID}
        _stop(host, worktree / "sub" if in_folder else worktree, away, active=False)
    finally:
        run.chmod(0o755)


DISPATCH = Path(__file__).resolve().parents[3] / "hooks" / "mycelium-codex-dispatch.sh"


@pytest.mark.parametrize("replacement", ["missing", "symlink"])
@pytest.mark.parametrize("hook", ["mycelium-health.sh", "mycelium-stop-check.sh"])
def test_a_codex_visit_the_dispatcher_refuses_still_drops_the_scope(
    tmp_path, replacement, hook
):
    main, worktree = _checkouts(tmp_path)
    home = {"cwd": str(main / "sub"), "session_id": SID}
    start = _run("codex", "mycelium-health.sh", main,
                 {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    scope = main / ".mycelium" / "run" / "codex" / SID / "session-scope.txt"
    assert scope.exists()
    # The linked worktree has no usable root notes folder, so the Codex
    # dispatcher declines to run the hook there at all.
    living = worktree / ".living"
    for child in living.iterdir():
        child.unlink()
    living.rmdir()
    if replacement == "symlink":
        (tmp_path / "notes").mkdir()
        living.symlink_to(tmp_path / "notes")
    env = os.environ.copy()
    env.pop("CLAUDE_PROJECT_DIR", None)
    env["PLUGIN_ROOT"] = str(DISPATCH.parent.parent)
    payload = {"cwd": str(worktree / "sub"), "session_id": SID,
               "hook_event_name": "Stop", "stop_hook_active": False,
               "source": "compact"}
    result = subprocess.run(
        ["bash", str(DISPATCH), hook], cwd=worktree, input=json.dumps(payload),
        text=True, capture_output=True, env=env, check=False, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert not (worktree / ".mycelium").exists()
    assert not scope.exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_compact_in_a_submodule_drops_the_enclosing_scope(tmp_path, host, in_folder):
    main, _ = _checkouts(tmp_path)
    lib = tmp_path / "lib"
    _git("init", "-q", "-b", "main", str(lib))
    (lib / ".living").mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (lib / ".living" / name).write_text(f"# {name}\n")
    _git("-C", str(lib), "add", "-A")
    _git("-C", str(lib), "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-q", "-m", "lib")
    _git("-C", str(main), "-c", "protocol.file.allow=always",
         "submodule", "add", "-q", str(lib), "vendor")
    _git("-C", str(main), "commit", "-q", "-m", "vendor")
    start_cwd = main / "sub" if in_folder else main
    home = {"cwd": str(main / "sub"), "session_id": SID}
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    scope = main / ".mycelium" / "run" / host / SID / "session-scope.txt"
    assert scope.exists()
    vendor = main / "vendor"
    _run(host, "mycelium-health.sh", vendor,
         {"cwd": str(vendor), "session_id": SID,
          "source": "compact", "hook_event_name": "SessionStart"})
    assert not scope.exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("override", ["unused/../.custom-state", "./.custom-state",
                                      "ABSOLUTE"])
def test_a_state_folder_other_checkouts_cannot_find_records_no_scope(
    tmp_path, host, in_folder, override
):
    main, _ = _checkouts(tmp_path)
    if override == "ABSOLUTE":
        override = str(tmp_path / "state")
    start_cwd = main / "sub" if in_folder else main
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    env["MYCELIUM_STATE_DIR"] = override
    env.pop("CLAUDE_PROJECT_DIR", None)
    start = subprocess.run(
        [str(HOOKS_DIR / "mycelium-health.sh")], cwd=start_cwd,
        input=json.dumps({"cwd": str(main / "sub"), "session_id": SID,
                          "source": "startup", "hook_event_name": "SessionStart"}),
        text=True, capture_output=True, env=env, check=False, timeout=120,
    )
    assert start.returncode == 0, start.stderr
    assert not list(tmp_path.rglob("session-scope.txt"))


def test_the_dispatcher_leaves_a_plain_repository_alone(tmp_path):
    # A repository with no linked worktree and no superproject can hold no
    # other checkout's scope: the dispatcher must not even start Python.
    repo = tmp_path / "plain"
    _git("init", "-q", str(repo))
    stub = tmp_path / "bin"
    stub.mkdir()
    marker = tmp_path / "python-ran"
    (stub / "python3").write_text(f"#!/bin/sh\necho run >> '{marker}'\nexit 0\n")
    (stub / "python3").chmod(0o755)
    env = os.environ.copy()
    env.pop("CLAUDE_PROJECT_DIR", None)
    env["PLUGIN_ROOT"] = str(DISPATCH.parent.parent)
    env["PATH"] = f"{stub}:{env['PATH']}"
    for hook in ("mycelium-health.sh", "mycelium-stop-check.sh"):
        result = subprocess.run(
            ["bash", str(DISPATCH), hook], cwd=repo,
            input=json.dumps({"cwd": str(repo), "session_id": SID}),
            text=True, capture_output=True, env=env, check=False, timeout=120,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
    # The dispatcher's own cwd parsing starts Python once per call; nothing
    # more, and nothing is written in the repository.
    assert marker.read_text().count("run") == 2
    assert sorted(p.name for p in repo.iterdir()) == [".git"]


def _scoped_codex_start(main: Path) -> Path:
    home = {"cwd": str(main / "sub"), "session_id": SID}
    start = _run("codex", "mycelium-health.sh", main,
                 {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    scope = main / ".mycelium" / "run" / "codex" / SID / "session-scope.txt"
    assert scope.exists()
    return scope


def _dispatch(hook: str, repo_cwd: Path, folder: Path):
    env = os.environ.copy()
    env.pop("CLAUDE_PROJECT_DIR", None)
    env["PLUGIN_ROOT"] = str(DISPATCH.parent.parent)
    payload = {"cwd": str(folder), "session_id": SID, "hook_event_name": "Stop",
               "stop_hook_active": False, "source": "compact"}
    result = subprocess.run(
        ["bash", str(DISPATCH), hook], cwd=repo_cwd, input=json.dumps(payload),
        text=True, capture_output=True, env=env, check=False, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result


@pytest.mark.parametrize("hook", ["mycelium-health.sh", "mycelium-stop-check.sh"])
def test_a_refused_codex_hook_in_the_same_checkout_drops_the_scope(tmp_path, hook):
    # No linked worktree: the scope file in this checkout is enough reason
    # for the dispatcher to look.
    main = tmp_path / "solo"
    main.mkdir()
    _git("init", "-q", "-b", "main", str(main))
    for folder in (main, main / "sub"):
        (folder / ".living").mkdir(parents=True)
        for name in ("learnings.md", "decisions.md", "conventions.md"):
            (folder / ".living" / name).write_text(f"# {name}\n")
    (main / ".gitignore").write_text(".mycelium/\n")
    _git("-C", str(main), "add", "-A")
    _git("-C", str(main), "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-q", "-m", "init")
    scope = _scoped_codex_start(main)
    (main / ".living").rename(main / ".living-away")
    _dispatch(hook, main, main)
    (main / ".living-away").rename(main / ".living")
    assert not scope.exists()


def test_a_submodule_cloned_in_place_still_drops_the_scope(tmp_path):
    # A submodule made by adding an existing clone keeps a real .git folder.
    main, _ = _checkouts(tmp_path)
    scope = _scoped_codex_start(main)
    vendor = main / "vendor"
    _git("init", "-q", "-b", "main", str(vendor))
    (vendor / "a.txt").write_text("a\n")
    _git("-C", str(vendor), "add", "-A")
    _git("-C", str(vendor), "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-q", "-m", "a")
    _git("-C", str(main), "submodule", "add", "-q", "./vendor", "vendor")
    assert (vendor / ".git").is_dir()
    # The refused hook's superproject lookup must not run the enclosing
    # checkout's filesystem monitor (it has no time limit).
    marker = tmp_path / "fsmonitor-ran"
    monitor = tmp_path / "monitor.sh"
    monitor.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    monitor.chmod(0o755)
    _git("-C", str(main), "config", "core.fsmonitor", str(monitor))
    _dispatch("mycelium-stop-check.sh", vendor, vendor)
    assert not scope.exists()
    assert not marker.exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_submodule_inside_the_subproject_drops_the_scope(tmp_path, host, in_folder):
    main, _ = _checkouts(tmp_path)
    lib = tmp_path / "lib"
    _git("init", "-q", "-b", "main", str(lib))
    (lib / "a.txt").write_text("a\n")
    _git("-C", str(lib), "add", "-A")
    _git("-C", str(lib), "-c", "user.email=t@t", "-c", "user.name=T",
         "commit", "-q", "-m", "lib")
    _git("-C", str(main), "-c", "protocol.file.allow=always",
         "submodule", "add", "-q", str(lib), "sub/vendor")
    _git("-C", str(main), "commit", "-q", "-m", "vendor")
    start_cwd = main / "sub" if in_folder else main
    home = {"cwd": str(main / "sub"), "session_id": SID}
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {**home, "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    scope = main / ".mycelium" / "run" / host / SID / "session-scope.txt"
    assert scope.exists()
    vendor = main / "sub" / "vendor"
    _run(host, "mycelium-stop-check.sh", vendor,
         {"cwd": str(vendor), "session_id": SID,
          "hook_event_name": "Stop", "stop_hook_active": False})
    assert not scope.exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_notes_left_in_the_old_checkout_are_not_carried_as_work(tmp_path, host, in_folder):
    main, worktree = _checkouts(tmp_path)
    start_cwd = main / "sub" if in_folder else main
    start = _run(host, "mycelium-health.sh", start_cwd,
                 {"cwd": str(main / "sub"), "session_id": SID,
                  "source": "startup", "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    # Only notes change in the old checkout, then the session moves.
    _note(main / "sub" / ".living")
    sub = worktree / "sub"
    stop = _stop(host, sub if in_folder else worktree,
                 {"cwd": str(sub), "session_id": SID}, active=False)
    assert not _blocked(stop), stop.stdout
