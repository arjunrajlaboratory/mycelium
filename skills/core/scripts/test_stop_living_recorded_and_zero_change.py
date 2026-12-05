"""Two Stop false blocks seen in live runs.

1. Antigravity credits a native edit only when Stop recovers it, after every
   command of the turn. An edit made *before* the agent recorded a decision
   with `record_living_entry.py` was credited after it, and that late credit
   started a fresh work cycle whose baseline already held the decision. Stop
   then said ".living/ not updated" while listing `decisions.md` among the
   changed files.
2. An analysis run that changed no files leaves only the run reminder. Stop
   blocked with "0 files changed ()" on every retry, so an agent with nothing
   worth recording could not end its turn (Claude Code overrode the hook after
   9 blocks) or wrote filler into `.living/`. Such a run is now asked once per
   work cycle; ending the turn again is accepted. A run that changed project
   files is still blocked every time.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
RECORD = HERE / "record_living_entry.py"
# Commands below run through a shell: quote the interpreter path.
PY = shlex.quote(sys.executable)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n")
    qc = repo / "analysis" / "qc"
    qc.mkdir(parents=True)
    (qc / "mito_qc.py").write_text("print('mito ok')\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(host: str, name: str, repo: Path, payload: dict, env_extra=None):
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    env.update(env_extra or {})
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return res


def _out(res) -> dict:
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _start(host, repo, sid):
    _hook(host, "mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"})


def _command(host, repo, sid, command, step):
    """A shell command the host ran, and its post-action hook."""
    ran = subprocess.run(command, shell=True, cwd=repo, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    _hook(host, "mycelium-post-action.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
           "tool_use_id": f"call-{step}", "tool_input": {"command": command},
           "tool_response": {"exit_code": 0, "stdout": ran.stdout}})


def _stop(host, repo, sid, *, retry=False):
    return _hook(host, "mycelium-stop-check.sh", repo,
                 {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": retry})


def _recovered_edit(repo, sid, path: Path):
    """The Antigravity Stop recovery's batch credit for a verified native edit."""
    paths = [str(path)]
    digest = hashlib.sha256("\n".join(paths).encode()).hexdigest()
    res = _hook("antigravity-cli", "mycelium-activity-tracker.sh", repo,
                {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Write",
                 "tool_input": {"file_paths": paths}, "tool_response": {"success": True},
                 "mycelium_activity_batch": {"id": f"{sid}-recovery-1", "count": 1, "sha256": digest}},
                {"MYCELIUM_ANTIGRAVITY_ACTIVITY_BATCH": "1"})
    assert '"recorded"' in res.stdout, res.stdout + res.stderr


def _record_decision(host, repo, sid, step):
    _command(host, repo, sid,
             f"{PY} {shlex.quote(str(RECORD))} decision --living-dir .living "
             "--title 'Read n_umi in every QC script' "
             "--context 'mito_qc.py read the old column.' "
             "--decision 'Read n_umi directly.' "
             "--rationale 'The 2026 export renamed the column.'", step)


def test_decision_recorded_before_a_late_credited_edit_satisfies_stop(tmp_path):
    host = "antigravity-cli"
    repo = _repo(tmp_path)
    script = repo / "analysis" / "qc" / "mito_qc.py"
    # Turn 1: an edit, a learning, an accepted Stop.
    sid1 = "baf6d6f0-a6dc-4e26-adbc-3af2db710eb5-turn-0"
    _start(host, repo, sid1)
    script.write_text("print('mito ok v1')\n")
    _recovered_edit(repo, sid1, script)
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + "\n- turn 1 learning\n")
    assert _out(_stop(host, repo, sid1)).get("decision") is None

    # Turn 2: run, edit, rerun, record a decision. The edit reaches Mycelium
    # only when Stop recovers it, after the decision was recorded.
    sid2 = "baf6d6f0-a6dc-4e26-adbc-3af2db710eb5-turn-50"
    _start(host, repo, sid2)
    _command(host, repo, sid2, f"{PY} analysis/qc/mito_qc.py", 61)
    script.write_text("print('mito ok v2')\n")
    _command(host, repo, sid2, f"{PY} analysis/qc/mito_qc.py", 67)
    _record_decision(host, repo, sid2, 70)
    _recovered_edit(repo, sid2, script)

    stop = _stop(host, repo, sid2)
    assert _out(stop).get("decision") is None, stop.stdout


@pytest.mark.parametrize("with_run", [True, False])
def test_late_credited_edit_without_a_living_update_is_still_blocked(tmp_path, with_run):
    host = "antigravity-cli"
    repo = _repo(tmp_path)
    script = repo / "analysis" / "qc" / "mito_qc.py"
    sid = "baf6d6f0-a6dc-4e26-adbc-3af2db710eb5-turn-0"
    _start(host, repo, sid)
    script.write_text("print('mito ok v2')\n")
    if with_run:
        _command(host, repo, sid, f"{PY} analysis/qc/mito_qc.py", 3)
    _recovered_edit(repo, sid, script)
    for retry in (False, True):
        res = _out(_stop(host, repo, sid, retry=retry))
        assert res.get("decision") == "block"
        assert "mito_qc.py" in res["reason"]


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_analysis_run_that_changed_nothing_is_asked_once(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "zero-change"
    _start(host, repo, sid)
    _command(host, repo, sid, f"{PY} analysis/qc/mito_qc.py", 1)

    first = _out(_stop(host, repo, sid))
    assert first.get("decision") == "block"
    assert "0 files changed ()" not in first["reason"]
    assert "changed no project files" in first["reason"]
    assert "end your turn again" in first["reason"]

    second = _out(_stop(host, repo, sid, retry=True))
    assert second.get("decision") is None
    # Nothing was invented in .living/.
    assert subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--", ".living/decisions.md",
                           ".living/learnings.md", ".living/conventions.md"],
                          capture_output=True, text=True, check=True).stdout == ""

    # The next work cycle asks again.
    _command(host, repo, sid, f"{PY} analysis/qc/mito_qc.py", 2)
    assert _out(_stop(host, repo, sid)).get("decision") == "block"


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_run_that_changed_project_files_is_still_blocked_on_every_retry(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "real-change"
    _start(host, repo, sid)
    _command(host, repo, sid,
             f"{PY} -c \"open('analysis/qc/out.csv','w').write('a\\n')\"", 1)
    for retry in (False, True, True):
        res = _out(_stop(host, repo, sid, retry=retry))
        assert res.get("decision") == "block"
        assert "out.csv" in res["reason"]


# The waiver above must not exceed its evidence: it needs a successful change
# comparison that found nothing, and no work of unknown extent.


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_unrecorded_work_is_never_waived(tmp_path, host):
    """An edit hook that timed out on the session lock leaves work of unknown
    extent. The first Stop takes that evidence; later Stops must still require
    a .living/ update, however many times the turn is ended."""
    from test_post_tool_lock_failure import FAST_TIMEOUT, _hold_session_lock, _payloads, _run_dir

    repo = _repo(tmp_path)
    sid = "unrecorded-zero"
    _start(host, repo, sid)
    run_dir = _run_dir(repo, host, sid)
    lock = _hold_session_lock(run_dir)
    edit = dict(_payloads(repo, sid)["mycelium-activity-tracker.sh"], cwd=str(repo))
    _hook(host, "mycelium-activity-tracker.sh", repo, edit, FAST_TIMEOUT)
    (lock / "owner").unlink()
    lock.rmdir()
    assert (run_dir / "mycelium-unrecorded-events.tmp").exists()

    for retry in (False, True, True, True):
        res = _out(_stop(host, repo, sid, retry=retry))
        assert res.get("decision") == "block", res
        assert "end your turn again" not in res["reason"]
        # Every retry says why, not just "0 files changed".
        assert "UNRECORDED WORK" in res["reason"], res["reason"]

    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + "\n- triaged the unrecorded edit\n")
    assert _out(_stop(host, repo, sid, retry=True)).get("decision") is None


FAILING_COLLECT = """import runpy, sys
if len(sys.argv) > 1 and sys.argv[1] == "collect":
    sys.exit(1)
sys.argv[0] = {real!r}
runpy.run_path({real!r}, run_name="__main__")
"""


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_failed_change_comparison_is_never_waived(tmp_path, host):
    """A comparison that failed proves nothing: no zero-change waiver."""
    repo = _repo(tmp_path)
    helper = tmp_path / "failing_collect.py"
    helper.write_text(FAILING_COLLECT.format(real=str(HERE / "session_file_changes.py")))
    env = {"MYCELIUM_SESSION_CHANGES_HELPER": str(helper)}
    sid = "collect-fails"
    _hook(host, "mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"}, env)
    command = f"{PY} analysis/qc/mito_qc.py"
    subprocess.run(command, shell=True, cwd=repo, check=True, capture_output=True)
    _hook(host, "mycelium-post-action.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
           "tool_use_id": "call-1", "tool_input": {"command": command},
           "tool_response": {"exit_code": 0}}, env)
    for retry in (False, True, True):
        res = _out(_hook(host, "mycelium-stop-check.sh", repo,
                         {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": retry},
                         env))
        assert res.get("decision") == "block", res
        assert "end your turn again" not in res["reason"]


def _failing_git_status(tmp_path: Path) -> dict:
    fake = tmp_path / "git-bin"
    fake.mkdir()
    real = subprocess.run(["/usr/bin/env", "which", "git"], capture_output=True, text=True,
                          check=True).stdout.strip()
    git = fake / "git"
    git.write_text("#!/bin/sh\n"
                   "for a in \"$@\"; do [ \"$a\" = status ] && { echo 'fatal: index locked' >&2; exit 128; }; done\n"
                   f"exec {real} \"$@\"\n")
    git.chmod(0o755)
    return {"PATH": f"{fake}{os.pathsep}{os.environ['PATH']}"}


def test_collect_reports_a_failed_git_status_instead_of_no_changes(tmp_path):
    repo = _repo(tmp_path)
    baseline = tmp_path / "baseline.json"
    subprocess.run([sys.executable, str(HERE / "session_file_changes.py"), "snapshot",
                    "--repo-root", str(repo), "--output", str(baseline)], check=True)
    (repo / "analysis" / "qc" / "new.csv").write_text("a\n")
    env = dict(os.environ, **_failing_git_status(tmp_path))
    res = subprocess.run([sys.executable, str(HERE / "session_file_changes.py"), "collect",
                          "--repo-root", str(repo), "--baseline", str(baseline)],
                         capture_output=True, text=True, env=env)
    assert res.returncode != 0
    assert res.stdout == ""
    # Unaffected, it finds the new file.
    ok = subprocess.run([sys.executable, str(HERE / "session_file_changes.py"), "collect",
                         "--repo-root", str(repo), "--baseline", str(baseline)],
                        capture_output=True, text=True, check=True)
    assert "analysis/qc/new.csv" in ok.stdout.split()


def _git_commit(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", rel], check=True)
    subprocess.run([*git, "commit", "-q", "-m", f"update {rel}"], check=True)


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_failed_status_never_turns_a_shell_only_turn_into_an_idle_one(tmp_path, host):
    """A turn whose only work was a shell commit has no reminder and no editor
    activity: the change comparison is its only evidence. A failed `git
    status` must neither hide the commit nor let Stop discard the transaction
    as idle."""
    repo = _repo(tmp_path)
    sid = "shell-only"
    _start(host, repo, sid)
    _git_commit(repo, "analysis/qc/mito_qc.py", "print('committed from a shell')\n")
    run_dir = repo / ".mycelium" / "run" / host / sid
    assert (run_dir / "active-session-log.tmp").is_file()

    res = _out(_hook(host, "mycelium-stop-check.sh", repo,
                     {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": False},
                     _failing_git_status(tmp_path)))
    assert res.get("decision") == "block", res
    assert "mito_qc.py" in res["reason"]
    assert "end your turn again" not in res["reason"]
    assert (run_dir / "active-session-log.tmp").is_file()


def test_collect_reports_a_failed_reflog_replay(tmp_path):
    """A commit replay diff that fails (a missing object, say) is unknown,
    not an empty session delta."""
    repo = _repo(tmp_path)
    baseline = tmp_path / "baseline.json"
    subprocess.run([sys.executable, str(HERE / "session_file_changes.py"), "snapshot",
                    "--repo-root", str(repo), "--output", str(baseline)], check=True)
    _git_commit(repo, "analysis/qc/mito_qc.py", "print('v2')\n")
    # Back to the baseline HEAD with a clean worktree: only the reflog replay
    # (a diff per commit) can see the session's commit now.
    subprocess.run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=repo, check=True)
    clean = subprocess.run([sys.executable, str(HERE / "session_file_changes.py"), "collect",
                            "--repo-root", str(repo), "--baseline", str(baseline)],
                           capture_output=True, text=True, check=True)
    assert clean.stdout.split() == ["analysis/qc/mito_qc.py"]
    fake = tmp_path / "diff-bin"
    fake.mkdir()
    real = subprocess.run(["/usr/bin/env", "which", "git"], capture_output=True, text=True,
                          check=True).stdout.strip()
    (fake / "git").write_text(
        "#!/bin/sh\n"
        "for a in \"$@\"; do [ \"$a\" = diff ] && { echo 'fatal: bad object' >&2; exit 128; }; done\n"
        f"exec {real} \"$@\"\n")
    (fake / "git").chmod(0o755)
    env = dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ['PATH']}")
    res = subprocess.run([sys.executable, str(HERE / "session_file_changes.py"), "collect",
                          "--repo-root", str(repo), "--baseline", str(baseline)],
                         capture_output=True, text=True, env=env)
    assert res.returncode != 0, res.stdout


def test_state_marker_slot_refuses_links_and_non_files(tmp_path):
    """Stop's markers (unrecorded work pending, zero-change asked) are written
    by moving a temp file onto their name. `mv -f` onto a link to a directory
    moves the file into the linked directory, so only a regular file or
    nothing may sit there, inside a real state directory. (A link already in
    the state tree when Stop starts is refused earlier, by its prepare step;
    this guards the write itself.)"""
    state = tmp_path / "state"
    state.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (state / "regular.tmp").write_text("1\n")
    (state / "dir.tmp").mkdir()
    (state / "dir-link.tmp").symlink_to(elsewhere, target_is_directory=True)
    (state / "file-link.tmp").symlink_to(state / "regular.tmp")
    (state / "dangling-link.tmp").symlink_to(tmp_path / "missing")
    linked_state = tmp_path / "linked-state"
    linked_state.symlink_to(state, target_is_directory=True)

    def slot(directory: Path, name: str) -> bool:
        res = subprocess.run(
            ["bash", "-c",
             f'source "{HOOKS_DIR / "mycelium-hook-lib.sh"}"\n'
             'mycelium_is_plain_state_file_slot "$1" "$2"',
             "slot", str(directory), str(directory / name)],
            capture_output=True, text=True)
        return res.returncode == 0

    assert slot(state, "absent.tmp")
    assert slot(state, "regular.tmp")
    for name in ("dir.tmp", "dir-link.tmp", "file-link.tmp", "dangling-link.tmp"):
        assert not slot(state, name), name
    assert not slot(linked_state, "absent.tmp")
    assert not slot(tmp_path / "missing-state", "absent.tmp")
    assert list(elsewhere.iterdir()) == []
