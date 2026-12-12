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


def _move(session: Session, folder: Path) -> None:
    """The session now runs from ``folder`` (Claude's hook follows the cd)."""
    session.folder = folder
    if session.host == "claude":
        session.hook_cwd = folder


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("target", ["other", ""])
def test_an_idle_move_widens_scope_before_later_work(tmp_path, host, in_folder, target):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "idle-move")
    session.start()
    assert not _blocked(session.stop())

    # An idle turn after moving to another subproject (or the root).
    _move(session, repo / target if target else repo)
    assert not _blocked(session.stop())

    # A later shell-only write there is this session's work.
    made = (repo / target / "made.py") if target else (repo / "made.py")
    made.write_text("y = 1\n")
    stop = session.stop()
    assert _blocked(stop), stop.stdout
    assert "made.py" in stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_root_notes_only_turn_cannot_excuse_later_subproject_work(
    tmp_path, host, in_folder
):
    session = Session(_repo(tmp_path), host, in_folder, "root-notes-sub")
    session.start()
    assert not _blocked(_working_turn(session, "turn one"))

    # Turn 2 writes only a note in the repository root's .living/.
    _note(session.repo / ".living", "turn two")
    assert not _blocked(session.stop())
    time.sleep(1.1)

    # Turn 3: a shell-only edit in sub/ owes its own reflection.
    (session.folder / "work.py").write_text("x = 99\n")
    stop = session.stop()
    assert _blocked(stop), stop.stdout
    assert "work.py" in stop.stdout


def test_codex_session_folder_spelled_differently_still_scopes_its_work(tmp_path):
    repo = _repo(tmp_path)
    if not (repo / "SUB").exists():
        pytest.skip("needs a case-insensitive volume")
    session = Session(repo, "codex", False, "case-alias")
    session.folder = repo / "SUB"  # as the host reported it
    session.start()
    (repo / "sub" / "work.py").write_text("x = 5\n")
    stop = session.stop()
    assert _blocked(stop), stop.stdout
    assert "work.py" in stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_an_idle_visit_outside_the_subproject_drops_the_scope_for_good(
    tmp_path, host, in_folder
):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "idle-visit")
    session.start()
    assert not _blocked(session.stop())
    _move(session, repo)
    assert not _blocked(session.stop())  # an idle turn at the root
    _move(session, repo / "sub")
    assert not _blocked(session.stop())

    (repo / "other" / "later.py").write_text("y = 1\n")
    stop = session.stop()
    assert _blocked(stop), stop.stdout
    assert "later.py" in stop.stdout
    assert not (session.run_dir / "session-scope.txt").exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_notes_only_turn_in_a_capped_subproject_cannot_excuse_later_work(
    tmp_path, host, in_folder
):
    repo = _repo(tmp_path)
    lab = repo / "lab"
    (lab / ".living").mkdir(parents=True)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (lab / ".living" / name).write_text(f"# {name}\n")
    for idx in range(8):
        (lab / f"part-{idx:03d}.txt").write_text("row\n")
    env = {"MYCELIUM_UNTRACKED_DIR_FILE_CAP": "5"}
    session = Session(repo, host, in_folder, "capped-notes")
    _move(session, lab)
    session.run("mycelium-health.sh",
                {"source": "startup", "hook_event_name": "SessionStart"}, env)
    stop = lambda: session.run(  # noqa: E731
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": False}, env)
    assert not _blocked(stop())

    _note(lab / ".living", "notes only")
    first = stop()
    if _blocked(first):  # the folder is reported as a whole: one block
        assert not _blocked(stop())
    time.sleep(1.1)

    (lab / "part-000.txt").write_text("changed\n")
    later = stop()
    assert _blocked(later), later.stdout


def test_a_cleared_session_cannot_reuse_a_note_from_its_old_folder(tmp_path):
    # After /clear Claude Code keeps CLAUDE_PROJECT_DIR at the old folder, so
    # its notes satisfy Stop; a notes-only turn there must still be seen.
    repo = _repo(tmp_path)
    env = {"CLAUDE_PROJECT_DIR": str(repo / "other")}
    session = Session(repo, "claude", True, "cleared")
    assert session.run("mycelium-health.sh",
                       {"source": "clear", "hook_event_name": "SessionStart"},
                       env).returncode == 0
    stop = lambda: session.run(  # noqa: E731
        "mycelium-stop-check.sh",
        {"hook_event_name": "Stop", "stop_hook_active": False}, env)
    assert not _blocked(stop())
    _note(repo / "other" / ".living", "notes only")
    assert not _blocked(stop())
    time.sleep(1.1)
    (repo / "sub" / "work.py").write_text("x = 7\n")
    later = stop()
    assert _blocked(later), later.stdout
    assert "work.py" in later.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_compact_outside_the_subproject_drops_the_scope(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "compact-out")
    session.start()
    session.edit()  # opens this turn's transaction
    _move(session, repo)
    assert session.run("mycelium-health.sh",
                       {"source": "compact", "hook_event_name": "SessionStart"}
                       ).returncode == 0
    _move(session, repo / "sub")
    assert not (session.run_dir / "session-scope.txt").exists()
    (repo / "other" / "sibling.py").write_text("s = 1\n")
    stop = session.stop()
    assert _blocked(stop), stop.stdout
    assert "sibling.py" in stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("hook", ["start", "stop"])
def test_a_refused_hook_outside_the_subproject_still_drops_the_scope(
    tmp_path, host, in_folder, hook
):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "refused-here")
    session.start()
    assert (session.run_dir / "session-scope.txt").exists()
    # A link in the root's notes folder makes the hooks refuse to run.
    learnings = repo / ".living" / "learnings.md"
    saved = learnings.read_text()
    learnings.unlink()
    learnings.symlink_to(tmp_path / "elsewhere.md")
    _move(session, repo)
    if hook == "start":
        session.run("mycelium-health.sh",
                    {"source": "compact", "hook_event_name": "SessionStart"})
    else:
        session.run("mycelium-stop-check.sh",
                    {"hook_event_name": "Stop", "stop_hook_active": False})
    learnings.unlink()
    learnings.write_text(saved)
    assert not (session.run_dir / "session-scope.txt").exists()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_notes_tracked_as_dot_living_capitalised_are_never_work(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    probe = tmp_path / "Probe"
    probe.mkdir()
    if not (tmp_path / "probe").exists():
        pytest.skip("needs a case-insensitive volume")
    subprocess.run(["git", "-C", str(repo), "mv", ".living", ".Living-tmp"], check=True)
    subprocess.run(["git", "-C", str(repo), "mv", ".Living-tmp", ".Living"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "capitalise notes"],
        check=True,
    )
    session = Session(repo, host, in_folder, "capital-notes")
    session.start()
    assert not _blocked(session.stop())
    assert not _blocked(session.stop())
    # A sibling's notes edit is notes, not this session's work.
    _note(repo / "other" / ".living", "sibling note")
    assert not _blocked(session.stop())


# --- one classifier for notes, runtime and project paths --------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True,
    )


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("scope", ["sub", "root"])
@pytest.mark.parametrize("idle_stop_first", [False, True])
def test_a_staged_move_into_notes_still_owes_a_reflection(
    tmp_path, host, in_folder, scope, idle_stop_first
):
    # The file left the project; only its new path is notes.
    repo, session = _scoped_session(tmp_path, host, in_folder, scope)
    (repo / "analysis-plan.md").write_text("plan\n")
    _git(repo, "add", "analysis-plan.md")
    _git(repo, "commit", "-q", "-m", "plan")
    session.start()
    if idle_stop_first:
        assert not _blocked(session.stop())

    _git(repo, "mv", "analysis-plan.md", "sub/.living/analysis-plan.md")
    stop = session.stop()

    assert _blocked(stop), stop.stdout
    assert "analysis-plan.md" in json.loads(stop.stdout)["reason"]


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("idle_stop_first", [False, True])
def test_a_move_out_of_a_siblings_notes_is_not_this_sessions_work(
    tmp_path, host, in_folder, idle_stop_first
):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "sub-session")
    session.start()
    if idle_stop_first:
        assert not _blocked(session.stop())

    _git(repo, "mv", "other/.living/decisions.md", "other/decisions.md")
    stop = session.stop()

    assert not _blocked(stop), stop.stdout


def _carried_files(session: Session) -> dict:
    """The changed files in the baseline the last Stop left for the next turn."""
    carried = session.run_dir / "next-turn-baseline.json"
    return json.loads(carried.read_text())["files"]


def _log_names(repo: Path) -> list[str]:
    return sorted(p.name for p in (repo / ".living" / "log").iterdir())


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_an_idle_session_is_not_credited_with_a_siblings_notes(
    tmp_path, host, in_folder
):
    # Compared with the same idle session and no sibling: Stop must leave the
    # same files, with no registry row or handoff for work it did not do.
    for name in ("quiet", "busy"):
        (tmp_path / name).mkdir()
    quiet = Session(_repo(tmp_path / "quiet"), host, in_folder, "idle-session")
    quiet.start()
    assert quiet.stop().stdout == ""
    repo = _repo(tmp_path / "busy")
    session = Session(repo, host, in_folder, "idle-session")
    session.start()

    _note(repo / "other" / ".living", "a sibling session's lesson")
    stop = session.stop()

    assert stop.stdout == "", stop.stdout
    assert _log_names(repo) == _log_names(quiet.repo)
    registry = repo / ".living" / "log" / "LOG_REGISTRY.md"
    if registry.exists():
        assert "idle-session" not in registry.read_text()
        assert "other/.living" not in registry.read_text()
    assert not (session.run_dir / "active-session-log.tmp").exists()
    # The baseline this Stop carries is already past the sibling's note: a
    # later Stop must not be what moves it there.
    assert "other/.living/learnings.md" in _carried_files(session)
    assert not _blocked(session.stop())
    _shell_edit_blocks(session, repo)


def _tracker_edit(session: Session, *paths: Path):
    if len(paths) == 1 and session.host == "claude":
        tool_input = {"file_path": str(paths[0])}
        tool = "Edit"
    else:
        patch = "*** Begin Patch\n" + "".join(
            f"*** Update File: {path}\n@@\n+x\n" for path in paths
        ) + "*** End Patch\n"
        tool_input = {"command": patch}
        tool = "apply_patch"
    result = session.run(
        "mycelium-activity-tracker.sh",
        {"tool_name": tool, "hook_event_name": "PostToolUse",
         "tool_input": tool_input, "tool_response": {"exit_code": 0}},
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_an_edit_inside_a_notes_folder_in_any_spelling_is_not_tracked_as_work(
    tmp_path, host, in_folder
):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "sub-session")
    session.start()
    capital = repo / "sub" / ".Living"
    capital.mkdir(exist_ok=True)
    (capital / "learnings.md").write_text("# learnings\n\n### a lesson\n- noted\n")
    (repo / "sub" / ".mycelium").mkdir(exist_ok=True)
    (repo / "sub" / ".mycelium" / "state.json").write_text("{}\n")

    _tracker_edit(session, capital / "learnings.md")
    _tracker_edit(session, repo / "sub" / ".mycelium" / "state.json")

    activity = session.run_dir / "mycelium-session-activity.tmp"
    assert not activity.exists() or activity.read_text() == "", activity.read_text()
    assert not (session.run_dir / "mycelium-reminded.tmp").exists()


def _capital_notes_repo(tmp_path: Path) -> Path:
    """A repository whose root notes folder is tracked as ``.Living``."""
    probe = tmp_path / "Probe"
    probe.mkdir()
    if not (tmp_path / "probe").exists():
        pytest.skip("needs a case-insensitive volume")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".Living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n")
    (repo / "work.py").write_text("x = 0\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "project")
    return repo


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_note_edited_under_capitalised_root_notes_satisfies_stop(tmp_path, host):
    # The edit tool reports the path as the volume spells it (.Living). Read
    # as project work, each note restarted the work cycle, took the note into
    # the cycle's fingerprint and reset Stop's count of repeated blocks, so
    # Stop blocked without end.
    repo = _capital_notes_repo(tmp_path)
    session = Session(repo, host, True, "capital-root")
    session.folder = repo
    session.hook_cwd = repo
    session.start()
    session.edit()
    assert _blocked(session.stop())

    blocked = []
    for attempt in range(5):
        _note(repo / ".Living", f"lesson, attempt {attempt}")
        _tracker_edit(session, repo / ".Living" / "learnings.md")
        blocked.append(_blocked(session.stop()))
        if not blocked[-1]:
            break

    assert blocked == [False], blocked


def test_a_patch_with_work_and_capitalised_root_notes_satisfies_stop(tmp_path):
    repo = _capital_notes_repo(tmp_path)
    session = Session(repo, "codex", False, "capital-patch")
    session.folder = repo
    session.hook_cwd = repo
    session.start()
    work = repo / "work.py"
    work.write_text(work.read_text() + "x += 1\n")
    _note(repo / ".Living", "what the edit taught")

    _tracker_edit(session, work, repo / ".Living" / "learnings.md")

    assert not _blocked(session.stop())


# --- the next baseline follows what was observed, not what was attributed ----


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_an_idle_stop_carries_a_baseline_past_a_siblings_move(tmp_path, host, in_folder):
    # Nothing here is this session's, so its file count is zero; the tree
    # still differs from the baseline, and the next turn must start from now.
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "sub-session")
    session.start()
    _git(repo, "mv", "other/.living/decisions.md", "other/decisions.md")
    assert session.stop().stdout == ""

    _move(session, repo)
    stop = session.stop()

    assert not _blocked(stop), stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("with_note", [True, False])
def test_an_idle_stop_carries_a_baseline_past_a_siblings_work(
    tmp_path, host, in_folder, with_note
):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "sub-session")
    session.start()
    if with_note:
        _note(repo / "other" / ".living", "a sibling session's lesson")
    (repo / "other" / "analysis.py").write_text("a = 1\n")
    assert session.stop().stdout == ""
    assert "other/analysis.py" in _carried_files(session)

    # The scope drops; deleting the sibling's file is now this session's work.
    _move(session, repo / "other")
    (repo / "other" / "analysis.py").unlink()
    stop = session.stop()

    assert _blocked(stop), stop.stdout
    assert "analysis.py" in json.loads(stop.stdout)["reason"]


@pytest.mark.parametrize("name", ["\nhello.py", "tab\tname.py", "back\\slash.py"])
def test_a_shell_made_file_with_an_awkward_name_still_owes_a_reflection(tmp_path, name):
    repo, session = _scoped_session(tmp_path, "claude", True, "root")
    session.start()
    assert not _blocked(session.stop())

    (repo / name).write_text("print('hello')\n")
    stop = session.stop()

    assert _blocked(stop), stop.stdout
    reason = json.loads(stop.stdout)["reason"]
    assert "1 files changed" in reason, reason
    assert name.strip().split("\t")[-1].split("\\")[-1] in reason


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_runtime_file_under_findings_is_no_reflection(tmp_path, host, in_folder):
    repo, session = _scoped_session(tmp_path, host, in_folder, "root")
    (repo / "work.py").write_text("x = 0\n")
    session.start()
    session.edit()
    scratch = repo / ".living" / "findings" / ".codex"
    scratch.mkdir(parents=True)
    (scratch / "local.json").write_text("{}\n")

    assert _blocked(session.stop())


def test_the_mtime_fallback_reads_the_same_reflection_files(tmp_path):
    # A baseline from before content fingerprints falls back to file times.
    repo = _repo(tmp_path)
    old = tmp_path / "old-baseline.json"
    old.write_text("{}")
    script = (
        f'source "{HOOKS_DIR}/mycelium-hook-lib.sh"; '
        f'mycelium_living_changed "{repo}" "{old}" '
        f'"{HOOKS_DIR}/../scripts/session_file_changes.py" 0'
    )

    def changed() -> bool:
        return subprocess.run(["/bin/bash", "-c", script], cwd=repo).returncode == 0

    assert changed()  # the three knowledge files are newer than time zero
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        os.utime(repo / ".living" / name, (0, 0))
    assert not changed()
    scratch = repo / ".living" / "findings" / ".codex"
    scratch.mkdir(parents=True)
    (scratch / "local.json").write_text("{}\n")
    assert not changed()
    (repo / ".living" / "findings" / "result.md").write_text("# finding\n")
    assert changed()


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_read_of_notes_in_any_spelling_is_logged(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "sub-session")
    session.start()
    capital = repo / "sub" / ".Living"
    capital.mkdir(exist_ok=True)
    (capital / "decisions.md").write_text("# decisions\n")
    (repo / "sub" / ".living-notes.md").write_text("not notes\n")

    for path in (capital / "decisions.md", repo / "sub" / ".living-notes.md",
                 repo / "sub" / "work.py"):
        result = session.run(
            "mycelium-read-tracker.sh",
            {"tool_name": "Read", "hook_event_name": "PostToolUse",
             "tool_input": {"file_path": str(path)}},
        )
        assert result.returncode == 0, result.stderr

    log = session.run_dir / "mycelium-read-access.log"
    assert [line.split(" ", 1)[1] for line in log.read_text().splitlines()] == [
        ".living/decisions.md"]


# --- the comparison is a per-path delta before anything is attributed -------


def _commit_file(repo: Path, relative: str, text: str = "v = 0\n") -> None:
    (repo / relative).write_text(text)
    _git(repo, "add", relative)
    _git(repo, "commit", "-q", "-m", f"add {relative}")


@pytest.mark.parametrize("host,in_folder", HOSTS)
@pytest.mark.parametrize("scope", ["sub", "root"])
def test_staged_work_at_the_old_path_of_an_earlier_move_owes_a_reflection(
    tmp_path, host, in_folder, scope
):
    # Before the session the file moved into notes. The session puts new
    # content at the old path in the index and removes the working copy:
    # "MD". The deleted working copy must not hide the staged work.
    repo, session = _scoped_session(tmp_path, host, in_folder, scope)
    _git(repo, "mv", "sub/work.py", "sub/.living/plan.md")
    session.start()

    _git(repo, "reset", "-q", "HEAD", "--", "sub/work.py")
    (repo / "sub" / "work.py").write_text("x = 'new work'\n")
    _git(repo, "add", "sub/work.py")
    (repo / "sub" / "work.py").unlink()
    stop = session.stop()

    assert _blocked(stop), stop.stdout
    assert "work.py" in json.loads(stop.stdout)["reason"]


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_siblings_second_move_is_behind_the_carried_baseline(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    _git(repo, "mv", "other/.living/decisions.md", "other/decisions.md")
    session = Session(repo, host, in_folder, "sub-session")
    session.start()

    _git(repo, "mv", "other/decisions.md", "other/draft.md")
    assert session.stop().stdout == ""
    assert "other/draft.md" in _carried_files(session)

    # At the root, undoing the sibling's move is this session's own work.
    _move(session, repo)
    _git(repo, "mv", "other/draft.md", "other/decisions.md")
    stop = session.stop()

    assert _blocked(stop), stop.stdout


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_committing_a_move_staged_before_the_session_is_not_work(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    _commit_file(repo, "old.py")
    _git(repo, "mv", "old.py", "sub/new.py")
    session = Session(repo, host, in_folder, "sub-session")
    session.start()

    _git(repo, "commit", "-q", "-m", "the move, as staged")
    stop = session.stop()

    assert not _blocked(stop), stop.stdout


def test_an_edit_tool_file_with_a_line_break_in_its_name_is_recorded(tmp_path):
    repo, session = _scoped_session(tmp_path, "claude", True, "root")
    session.start()
    made = repo / "\nfile.py"
    made.write_text("x = 1\n")

    _tracker_edit(session, made)
    made.unlink()
    stop = session.stop()

    assert _blocked(stop), stop.stdout
    activity = session.run_dir / "mycelium-session-activity.tmp"
    assert activity.read_text() == "\\nfile.py\n"


CAP = {"MYCELIUM_UNTRACKED_DIR_FILE_CAP": "5"}


def _capped_log_session(root: Path, host: str, in_folder: bool) -> Session:
    root.mkdir()
    repo = _repo(root)
    log = repo / ".living" / "log"
    log.mkdir()
    for index in range(8):
        (log / f"2026-01-0{index + 1}-001-old.md").write_text("old log\n")
    session = Session(repo, host, in_folder, "idle-session")
    start = session.run("mycelium-health.sh",
                        {"source": "startup", "hook_event_name": "SessionStart"},
                        extra_env=CAP)
    assert start.returncode == 0, start.stderr
    return session


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_another_sessions_log_in_a_capped_log_folder_is_not_this_sessions(
    tmp_path, host, in_folder
):
    quiet = _capped_log_session(tmp_path / "quiet", host, in_folder)
    stop = {"hook_event_name": "Stop", "stop_hook_active": False}
    assert quiet.run("mycelium-stop-check.sh", stop, extra_env=CAP).stdout == ""
    session = _capped_log_session(tmp_path / "busy", host, in_folder)
    log = session.repo / ".living" / "log"

    (log / "2026-12-11-009-other.md").write_text("another session's log\n")
    result = session.run("mycelium-stop-check.sh", stop, extra_env=CAP)

    assert result.stdout == "", result.stdout
    assert _log_names(session.repo) == sorted(
        [*_log_names(quiet.repo), "2026-12-11-009-other.md"])


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_stale_idle_stop_takes_one_successor_snapshot(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "idle-session")
    session.start()
    calls = tmp_path / "helper-calls.txt"
    wrapper = tmp_path / "helper.py"
    wrapper.write_text(
        "import runpy, sys\n"
        f"open({str(calls)!r}, 'a').write(sys.argv[1] + '\\n')\n"
        f"sys.argv[0] = {str(HOOKS_DIR.parent / 'scripts' / 'session_file_changes.py')!r}\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    _note(repo / "other" / ".living", "a sibling session's lesson")

    result = session.run("mycelium-stop-check.sh",
                         {"hook_event_name": "Stop", "stop_hook_active": False},
                         extra_env={"MYCELIUM_SESSION_CHANGES_HELPER": str(wrapper)})

    assert result.stdout == "", result.stdout
    assert calls.read_text().split().count("snapshot") == 1, calls.read_text()
    assert not (session.run_dir / "next-turn-baseline.json.next").exists()
    assert "other/.living/learnings.md" in _carried_files(session)


@pytest.mark.parametrize("host,in_folder", HOSTS)
def test_a_relative_read_inside_a_notes_folder_is_logged(tmp_path, host, in_folder):
    repo = _repo(tmp_path)
    session = Session(repo, host, in_folder, "sub-session")
    session.start()

    result = session.run(
        "mycelium-read-tracker.sh",
        {"tool_name": "Read", "hook_event_name": "PostToolUse",
         "cwd": str(repo / "sub" / ".living"),
         "tool_input": {"file_path": "decisions.md"}},
    )

    assert result.returncode == 0, result.stderr
    log = session.run_dir / "mycelium-read-access.log"
    assert [line.split(" ", 1)[1] for line in log.read_text().splitlines()] == [
        ".living/decisions.md"]
