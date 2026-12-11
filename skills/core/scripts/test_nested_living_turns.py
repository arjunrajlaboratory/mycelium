"""A subproject's own .living/ keeps satisfying Stop after the first turn.

Hosts run Stop after every turn, and an accepted Stop leaves the next turn a
carried baseline. Stop takes that baseline, refreshes it after a notes-only
turn, and starts a work cycle for unrecorded work, so each of those snapshots
must record the notes folders on the session's path. The Codex dispatcher runs
hooks from the repository root, so the folder comes from the payload's cwd.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
# (host, hook process runs in the session folder?)
HOSTS = [("claude", True), ("codex", False)]
FAST_TIMEOUT = {"MYCELIUM_SESSION_LOCK_MAX_ATTEMPTS": "2"}


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for folder in (repo, repo / "sub", repo / "other"):
        living = folder / ".living"
        living.mkdir(parents=True)
        for name in ("learnings.md", "decisions.md", "conventions.md"):
            (living / name).write_text(f"# {name}\n")
    (repo / "sub" / "work.py").write_text("x = 0\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "projects"],
        check=True,
    )
    return repo


class Session:
    def __init__(self, repo: Path, host: str, in_folder: bool, sid: str):
        self.repo = repo
        self.host = host
        self.folder = repo / "sub"
        self.hook_cwd = self.folder if in_folder else repo
        self.sid = sid

    def run(self, name: str, payload: dict, extra_env=None):
        env = os.environ.copy()
        env["MYCELIUM_HOOK_HOST"] = self.host
        env.pop("CLAUDE_PROJECT_DIR", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(HOOKS_DIR / name)],
            cwd=self.hook_cwd,
            input=json.dumps({"cwd": str(self.folder), "session_id": self.sid,
                              **payload}),
            text=True,
            capture_output=True,
            env=env,
            check=False,
            timeout=120,
        )

    def start(self):
        result = self.run("mycelium-health.sh",
                          {"source": "startup", "hook_event_name": "SessionStart"})
        assert result.returncode == 0, result.stderr

    def stop(self):
        result = self.run("mycelium-stop-check.sh",
                          {"hook_event_name": "Stop", "stop_hook_active": False})
        assert result.returncode == 0, result.stderr
        return result

    def edit(self, extra_env=None):
        path = self.folder / "work.py"
        path.write_text(path.read_text() + "x += 1\n")
        result = self.run("mycelium-activity-tracker.sh",
                          {"tool_name": "Edit", "hook_event_name": "PostToolUse",
                           "tool_input": {"file_path": str(path)},
                           "tool_response": {"exit_code": 0}},
                          extra_env=extra_env)
        assert result.returncode == 0, result.stderr

    @property
    def run_dir(self) -> Path:
        return self.repo / ".mycelium" / "run" / self.host / self.sid


def _note(living: Path, text: str) -> None:
    with (living / "learnings.md").open("a") as handle:
        handle.write(f"\n### [2026-11-21] {text}\n- noted\n")


def _blocked(stop) -> bool:
    return bool(stop.stdout.strip()) and json.loads(stop.stdout).get(
        "decision"
    ) == "block"


def _working_turn(session: Session, text: str):
    session.edit()
    _note(session.folder / ".living", text)
    return session.stop()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_subproject_notes_satisfy_stop_on_later_turns(tmp_path, host, in_folder):
    session = Session(_repo(tmp_path), host, in_folder, "sub-session")
    session.start()

    results = [_working_turn(session, f"turn {n}") for n in (1, 2, 3)]

    assert [_blocked(r) for r in results] == [False, False, False], [
        r.stdout for r in results
    ]


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_later_turn_without_notes_still_blocks(tmp_path, host, in_folder):
    session = Session(_repo(tmp_path), host, in_folder, "sub-session")
    session.start()
    assert not _blocked(_working_turn(session, "first"))

    session.edit()

    assert _blocked(session.stop())


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_later_turn_with_notes_off_the_session_path_still_blocks(
    tmp_path, host, in_folder
):
    session = Session(_repo(tmp_path), host, in_folder, "sub-session")
    session.start()
    assert not _blocked(_working_turn(session, "first"))

    session.edit()
    _note(session.repo / "other" / ".living", "wrong project")

    assert _blocked(session.stop())


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_notes_only_turn_in_the_subproject_opens_nothing(tmp_path, host, in_folder):
    session = Session(_repo(tmp_path), host, in_folder, "sub-session")
    session.start()
    assert not _blocked(session.stop())
    logs_before = sorted(p.name for p in (session.repo / ".living" / "log").iterdir())

    _note(session.folder / ".living", "a lesson recorded on its own")
    stop = session.stop()

    assert stop.stdout == "", stop.stdout
    assert not (session.run_dir / "active-session-log.tmp").exists()
    assert sorted(
        p.name for p in (session.repo / ".living" / "log").iterdir()
    ) == logs_before


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_unrecorded_work_is_satisfied_by_subproject_notes(tmp_path, host, in_folder):
    session = Session(_repo(tmp_path), host, in_folder, "sub-session")
    session.start()
    lock = session.run_dir / "mycelium-session.lock"
    lock.mkdir()
    (lock / "owner").write_text(f"{os.getpid()} {int(time.time())}\n")
    session.edit(extra_env=FAST_TIMEOUT)
    (lock / "owner").unlink()
    lock.rmdir()

    first = session.stop()
    assert _blocked(first) and "UNRECORDED WORK" in json.loads(first.stdout)["reason"]
    _note(session.folder / ".living", "triaged")

    assert not _blocked(session.stop())


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("replacement", ["missing", "symlink"])
def test_unavailable_subproject_notes_do_not_satisfy_stop(
    tmp_path, host, in_folder, replacement
):
    session = Session(_repo(tmp_path), host, in_folder, "sub-session")
    session.start()
    session.edit()
    assert _blocked(session.stop())

    living = session.folder / ".living"
    original = session.folder / "saved-living"
    living.rename(original)
    if replacement == "symlink":
        living.symlink_to(session.repo / "other" / ".living", target_is_directory=True)

    retry = session.stop()
    assert _blocked(retry), retry.stdout
    assert (session.run_dir / "active-session-log.tmp").is_file()

    if replacement == "symlink":
        living.unlink()
    original.rename(living)
    _note(living, "reflection recorded")
    assert not _blocked(session.stop())


def _scoped_session(tmp_path: Path, host: str, in_folder: bool, scope: str):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, f"{scope}-session")
    if scope == "root":
        session.folder = repo
        session.hook_cwd = repo
    return repo, session


def _shell_edit_blocks(session: Session, repo: Path) -> None:
    """A later turn's shell-only edit (no hook) still owes its own note."""
    work = repo / "sub" / "work.py"
    work.write_text(work.read_text() + "x += 1\n")
    stop = session.stop()
    assert _blocked(stop), stop.stdout
    assert "work.py" in json.loads(stop.stdout)["reason"]


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("scope", ["sub", "root"])
def test_a_note_in_a_turn_without_work_never_counts_for_later_work(
    tmp_path, host, in_folder, scope
):
    # The transaction SessionStart opened accepts a turn whose only change
    # is a note; the baseline it carries must already contain that note.
    repo, session = _scoped_session(tmp_path, host, in_folder, scope)
    session.start()
    _note(repo / ".living", "a lesson recorded on its own")
    assert not _blocked(session.stop())

    _shell_edit_blocks(session, repo)


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("scope", ["sub", "root"])
def test_a_note_beside_a_recorded_read_never_counts_for_later_work(
    tmp_path, host, in_folder, scope
):
    # An inline read is lineage, not work: the turn accepts without owing a
    # note, so the note it wrote anyway must not carry into the next turn.
    repo, session = _scoped_session(tmp_path, host, in_folder, scope)
    data = repo / "data.csv"
    data.write_text("a,b\n1,2\n")
    session.start()
    payload = {"tool_name": "Bash", "hook_event_name": "PostToolUse",
               "tool_input": {"command": f"wc -l {data}"},
               "tool_response": {"exit_code": 0}}
    for hook in ("mycelium-post-action.sh", "mycelium-data-tracker.sh"):
        assert session.run(hook, payload).returncode == 0
    _note(repo / ".living", "what the read showed")
    assert not _blocked(session.stop())

    _shell_edit_blocks(session, repo)


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("scope", ["sub", "root"])
def test_a_note_beside_another_process_change_never_counts_for_later_work(
    tmp_path, host, in_folder, scope
):
    # A no-hook turn that wrote a note while another process changed a
    # sibling folder reopens a transaction; the baseline its acceptance
    # carries must contain the note too.
    repo, session = _scoped_session(tmp_path, host, in_folder, scope)
    session.start()
    assert not _blocked(session.stop())
    (repo / "other" / "data.txt").write_text("from another process\n")
    _note(repo / ".living", "a lesson recorded on its own")
    session.stop()

    _shell_edit_blocks(session, repo)


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_readonly_subproject_session_ignores_sibling_subproject_changes(
    tmp_path, host, in_folder
):
    repo = _repo(tmp_path)
    other_big = repo / "other_big"
    (other_big / ".living").mkdir(parents=True)
    (other_big / ".living" / "decisions.md").write_text("# decisions\n")
    (other_big / ".mycelium" / "sessions" / "s1").mkdir(parents=True)
    (other_big / ".mycelium" / "sessions" / "s1" / "state.json").write_text("{}\n")
    for idx in range(5):
        (other_big / f"file_{idx}.txt").write_text(f"{idx}\n")
    (repo / "other" / "sibling.py").write_text("s = 0\n")
    subprocess.run(["git", "-C", str(repo), "add", "other/sibling.py"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "track sibling"],
        check=True,
    )

    cap_env = {"MYCELIUM_UNTRACKED_DIR_FILE_CAP": "3"}
    session = Session(repo, host, in_folder, "sub-readonly")
    start_res = session.run(
        "mycelium-health.sh",
        {"source": "startup", "hook_event_name": "SessionStart"},
        extra_env=cap_env,
    )
    assert start_res.returncode == 0, start_res.stderr

    # Turn 1: sibling subproject changes (both .living, .mycelium, and tracked files);
    # this session stays 100% read-only.
    (other_big / ".living" / "decisions.md").write_text("# decisions\nupdated\n")
    (other_big / ".mycelium" / "sessions" / "s1" / "state.json").write_text('{"n":1}\n')
    (repo / "other" / "sibling.py").write_text("s = 1\n")

    stop1 = session.run(
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": False},
        extra_env=cap_env,
    )
    assert stop1.returncode == 0, stop1.stderr
    assert not _blocked(stop1), stop1.stdout
    assert stop1.stdout == "", stop1.stdout
    assert sorted(p.name for p in (repo / ".living" / "log").iterdir()) == ["LOG_REGISTRY.md"]

    # Turn 2 (carried baseline, no active transaction): more sibling edits -> still quiet.
    (other_big / ".mycelium" / "sessions" / "s1" / "state.json").write_text('{"n":2}\n')
    (other_big / "file_0.txt").write_text("changed\n")
    stop2 = session.run(
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": False},
        extra_env=cap_env,
    )
    assert stop2.returncode == 0, stop2.stderr
    assert not _blocked(stop2), stop2.stdout
    assert stop2.stdout == "", stop2.stdout
    assert not (session.run_dir / "active-session-log.tmp").exists()

    # Turn 3: a shell-only edit inside sub/ is this session's work -> must block.
    (session.folder / "work.py").write_text("x = 99\n")
    stop3 = session.run(
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": False},
        extra_env=cap_env,
    )
    assert stop3.returncode == 0, stop3.stderr
    assert _blocked(stop3), stop3.stdout
    assert "work.py" in stop3.stdout
    assert "sibling.py" not in stop3.stdout and "other_big" not in stop3.stdout


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_cd_into_a_subproject_does_not_narrow_a_root_session(tmp_path, host):
    repo = _repo(tmp_path)
    session = Session(repo, host, False, "root-cd")
    session.folder = repo  # the session starts at the repository root
    session.start()

    # Turn 1: the session moves into sub/ (Claude's hook follows the cd; on
    # Codex only the payload's cwd does), edits there and records a note.
    session.folder = repo / "sub"
    if host == "claude":
        session.hook_cwd = repo / "sub"
    session.edit()
    _note(repo / ".living", "turn one")
    stop1 = session.stop()
    assert not _blocked(stop1), stop1.stdout

    # Turn 2: a shell-only write outside sub/ is still this session's work.
    (repo / "other" / "made.py").write_text("y = 1\n")
    stop2 = session.stop()
    assert _blocked(stop2), stop2.stdout
    assert "made.py" in stop2.stdout


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_notes_only_turn_after_cd_does_not_narrow_a_root_session(tmp_path, host):
    repo = _repo(tmp_path)
    session = Session(repo, host, False, "root-notes")
    session.folder = repo
    session.start()
    (repo / "sub" / "work.py").write_text("x = 1\n")
    _note(repo / ".living", "turn one")
    assert not _blocked(session.stop())

    # Turn 2 runs from sub/ and only writes a note: Stop refreshes the
    # carried baseline without a transaction.
    session.folder = repo / "sub"
    if host == "claude":
        session.hook_cwd = repo / "sub"
    _note(repo / "sub" / ".living", "turn two")
    assert not _blocked(session.stop())

    # Turn 3: a shell-only write outside sub/ is still this session's work.
    (repo / "other" / "made.py").write_text("y = 1\n")
    stop3 = session.stop()
    assert _blocked(stop3), stop3.stdout
    assert "made.py" in stop3.stdout
