""".living/ not updated: Stop gives the reflection block at most three times.

By design `stop_hook_active` never bypasses the ".living/ not updated" block;
only a .living/ update satisfies it. When the user had told the agent not to
write .living/ (or a permission prompt or sandbox refused the write), Stop
blocked forever (a live Codex run: 28 blocks in two minutes). Now the plain
reflection block is counted per transaction: after three, the fourth Stop
accepts whatever changed in between. It warns the user (why, what it costs,
what to do), marks the session log footer, and queues a note the next
SessionStart shows once. A .living/ update or an accepted Stop resets the
count; other block reasons are never released; a counter that cannot be kept
keeps blocking except on the host's own retry.
"""

from __future__ import annotations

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
PY = shlex.quote(sys.executable)
CAP = 3
SKIP_FILE = "living-update-skipped.txt"
COUNTER = "living-block-repeat.tmp"
HINT = "asked you not to update .living/"
HOSTS = ["claude", "codex", "antigravity-cli"]
AG_SID = "a0000000-0000-4000-8000-000000000001-turn-0"
WHY = "usually because you asked it not to"
CONSEQUENCE = "not in the project's memory"
ACTION = "ask the agent to record what it learned this turn in .living/"

sys.path.insert(0, str(HERE))
import living_skip_notice as notice  # noqa: E402


def _sid(host: str, name: str) -> str:
    return AG_SID if host.startswith("antigravity") else name


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n")
    (repo / "analysis").mkdir()
    (repo / "analysis" / "model.py").write_text("print('ok')\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(host: str, name: str, repo: Path, payload: dict, env_extra=None):
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    env.pop("MYCELIUM_STOP_NO_CONTINUATION", None)
    env.update(env_extra or {})
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return res


def _out(res) -> dict:
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _start(host, repo, sid, env_extra=None):
    return _out(_hook(host, "mycelium-health.sh", repo,
                      {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"},
                      env_extra))


def _write(repo: Path, step: int, host: str, sid: str, name="out.csv"):
    """A shell command that writes a project file, and its post-action hook."""
    command = f"{PY} -c \"open('analysis/{name}','w').write('v{step}\\n')\""
    ran = subprocess.run(command, shell=True, cwd=repo, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    _hook(host, "mycelium-post-action.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
           "tool_use_id": f"call-{step}", "tool_input": {"command": command},
           "tool_response": {"exit_code": 0, "stdout": ""}})


def _stop(host, repo, sid, *, retry=True, env_extra=None):
    return _out(_hook(host, "mycelium-stop-check.sh", repo,
                      {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": retry},
                      env_extra))


def _run_dir(repo, host, sid) -> Path:
    return repo / ".mycelium" / "run" / host / sid


def _living_untouched(repo: Path) -> bool:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--", ".living/learnings.md",
         ".living/decisions.md", ".living/conventions.md"],
        capture_output=True, text=True, check=True).stdout == ""


def _context(out: dict) -> str:
    return (out.get("hookSpecificOutput") or {}).get("additionalContext", "")


def _logs(repo: Path) -> list[Path]:
    return [p for p in (repo / ".living" / "log").glob("*.md") if p.name != "LOG_REGISTRY.md"]


def _blocks_then_release(host, repo, sid, name="out.csv", between=None):
    for attempt in range(CAP):
        res = _stop(host, repo, sid, retry=attempt > 0)
        assert res.get("decision") == "block", (attempt, res)
        assert name in res["reason"]
        assert HINT in res["reason"], res["reason"]
        if between:
            between(attempt)
    released = _stop(host, repo, sid)
    assert released.get("decision") is None, released
    return released


@pytest.mark.parametrize("host", HOSTS)
def test_three_blocks_then_the_fourth_stop_accepts_and_warns(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "stuck-loop")
    _start(host, repo, sid)
    _write(repo, 1, host, sid)

    released = _blocks_then_release(host, repo, sid)
    assert set(released) == {"systemMessage"}
    message = released["systemMessage"]
    assert message.startswith("LIVING UPDATE SKIPPED: This turn changed 1 project file (analysis/out.csv)")
    assert "after 3 reminders" in message
    for part in (WHY, CONSEQUENCE, ACTION):
        assert part in message, message
    assert _living_untouched(repo)
    # Accepted and finalized, with the skip in the session log footer only.
    assert not (_run_dir(repo, host, sid) / "active-session-log.tmp").exists()
    logs = _logs(repo)
    assert len(logs) == 1
    footer = [line for line in logs[0].read_text().splitlines()
              if line.startswith("- Reflection skipped: ")]
    assert len(footer) == 1
    assert "analysis/out.csv" in footer[0] and "after 3 reminders" in footer[0]
    assert footer[0].endswith("<!-- mycelium:stop -->")
    note = repo / ".mycelium" / SKIP_FILE
    assert "analysis/out.csv" in note.read_text()

    # The next session is told once, with the same three parts.
    first = _context(_start(host, repo, _sid(host, "next-session")))
    assert first.startswith("LIVING UPDATE SKIPPED"), first
    for part in ("analysis/out.csv", WHY, CONSEQUENCE, ACTION):
        assert part in first
    assert not note.exists()
    again = _context(_start(host, repo, _sid(host, "third-session")))
    assert "LIVING UPDATE SKIPPED" not in again


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_edits_between_stops_still_count(tmp_path, host):
    """Progress is not judged: a turn that keeps editing without recording
    is still let through on the fourth Stop."""
    repo = _repo(tmp_path)
    sid = "keeps-working"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    released = _blocks_then_release(
        host, repo, sid,
        between=lambda attempt: _write(repo, attempt + 2, host, sid, name=f"extra{attempt}.csv"))
    assert "4 project files" in released["systemMessage"]
    assert "extra2.csv" in released["systemMessage"]


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_living_update_and_an_accepted_stop_reset_the_count(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "resets"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    for attempt in range(CAP):
        assert _stop(host, repo, sid, retry=attempt > 0).get("decision") == "block"
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + "\n- recorded after all\n")
    accepted = _stop(host, repo, sid)
    assert accepted.get("decision") is None
    assert "LIVING UPDATE SKIPPED" not in accepted.get("systemMessage", "")
    assert not (repo / ".mycelium" / SKIP_FILE).exists()

    # The next turn's work owes its own reflection: three blocks again.
    _write(repo, 2, host, sid, name="second.csv")
    _blocks_then_release(host, repo, sid, name="second.csv")
    # And a released turn does not carry its count into the next one.
    _write(repo, 3, host, sid, name="third.csv")
    _blocks_then_release(host, repo, sid, name="third.csv")


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_stop_hook_active_alone_never_bypasses(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "first-retry"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    for _ in range(CAP):
        assert _stop(host, repo, sid, retry=True).get("decision") == "block"


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_unrecorded_work_is_never_released(tmp_path, host):
    from test_post_tool_lock_failure import FAST_TIMEOUT, _hold_session_lock, _payloads

    repo = _repo(tmp_path)
    sid = "unrecorded-never"
    _start(host, repo, sid)
    run_dir = _run_dir(repo, host, sid)
    lock = _hold_session_lock(run_dir)
    edit = dict(_payloads(repo, sid)["mycelium-activity-tracker.sh"], cwd=str(repo))
    _hook(host, "mycelium-activity-tracker.sh", repo, edit, FAST_TIMEOUT)
    (lock / "owner").unlink()
    lock.rmdir()
    for attempt in range(2 * CAP + 2):
        res = _stop(host, repo, sid, retry=attempt > 0)
        assert res.get("decision") == "block", (attempt, res)
        assert HINT not in res["reason"]
    assert not (repo / ".mycelium" / SKIP_FILE).exists()


FAILING_COLLECT = """import runpy, sys
if len(sys.argv) > 1 and sys.argv[1] == "collect":
    sys.exit(1)
sys.argv[0] = {real!r}
runpy.run_path({real!r}, run_name="__main__")
"""


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_failed_comparison_is_never_released(tmp_path, host):
    repo = _repo(tmp_path)
    helper = tmp_path / "failing_collect.py"
    helper.write_text(FAILING_COLLECT.format(real=str(HERE / "session_file_changes.py")))
    env = {"MYCELIUM_SESSION_CHANGES_HELPER": str(helper)}
    sid = "collect-fails"
    _start(host, repo, sid, env)
    _write(repo, 1, host, sid)
    for attempt in range(2 * CAP + 2):
        res = _stop(host, repo, sid, retry=attempt > 0, env_extra=env)
        assert res.get("decision") == "block", (attempt, res)
        assert HINT not in res["reason"]
    assert not (repo / ".mycelium" / SKIP_FILE).exists()


def test_a_busy_session_lock_is_never_released(tmp_path):
    from test_post_tool_lock_failure import FAST_TIMEOUT, _hold_session_lock

    host = "codex"
    repo = _repo(tmp_path)
    sid = "lock-busy"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    for attempt in range(CAP):
        assert _stop(host, repo, sid, retry=attempt > 0).get("decision") == "block"
    lock = _hold_session_lock(_run_dir(repo, host, sid))
    for _ in range(CAP):
        res = _stop(host, repo, sid, env_extra=FAST_TIMEOUT)
        assert res.get("decision") == "block", res
        assert ".living/ not updated" not in res["reason"]
    (lock / "owner").unlink()
    lock.rmdir()
    assert not (repo / ".mycelium" / SKIP_FILE).exists()


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_malformed_counter_is_reset_not_trusted(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "garbage-counter"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    (_run_dir(repo, host, sid) / COUNTER).write_text("99 or so\n")
    _blocks_then_release(host, repo, sid)


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_counter_that_cannot_be_kept_fails_closed(tmp_path, host):
    """Without a count Stop keeps blocking, as before the cap; only the
    host's own retry flag then lets a Stop through, on the record."""
    repo = _repo(tmp_path)
    sid = "counter-is-a-directory"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    counter = _run_dir(repo, host, sid) / COUNTER
    counter.mkdir()
    (counter / "keep").write_text("x")
    for _ in range(2 * CAP):
        assert _stop(host, repo, sid, retry=False).get("decision") == "block"
    released = _stop(host, repo, sid, retry=True)
    assert released.get("decision") is None, released
    assert "LIVING UPDATE SKIPPED" in released["systemMessage"]
    assert (counter / "keep").read_text() == "x"
    assert "out.csv" in (repo / ".mycelium" / SKIP_FILE).read_text()


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_linked_counter_is_never_followed(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "linked-counter"
    _start(host, repo, sid)
    _write(repo, 1, host, sid)
    outside = tmp_path / "outside.txt"
    outside.write_text("99\n")
    counter = _run_dir(repo, host, sid) / COUNTER
    counter.symlink_to(outside)
    for attempt in range(CAP + 2):
        _stop(host, repo, sid, retry=attempt > 0)
    assert outside.read_text() == "99\n"
    assert counter.is_symlink()
    assert not (repo / ".mycelium" / SKIP_FILE).exists()


@pytest.mark.parametrize("sid", ["../escape", "a/b", "x" * 300])
def test_an_invalid_session_id_keeps_no_state(tmp_path, sid):
    repo = _repo(tmp_path)
    _start("codex", repo, "valid-one")
    for _ in range(CAP + 2):
        _hook("codex", "mycelium-stop-check.sh", repo,
              {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": True})
    assert not list(repo.rglob(COUNTER))
    assert not (repo / ".mycelium" / SKIP_FILE).exists()
    assert not (tmp_path / "escape").exists()


def test_antigravity_last_allowed_stop_is_released_with_the_warning(tmp_path):
    """The adapter's last allowed Stop (no continuation left) cannot deliver a
    block, so it is released with the same record, before the cap."""
    host = "antigravity-cli"
    repo = _repo(tmp_path)
    _start(host, repo, AG_SID)
    _write(repo, 1, host, AG_SID)
    assert _stop(host, repo, AG_SID, retry=False).get("decision") == "block"
    released = _stop(host, repo, AG_SID, env_extra={"MYCELIUM_STOP_NO_CONTINUATION": "1"})
    assert released.get("decision") is None, released
    assert "after 1 reminder." in released["systemMessage"]
    for part in (WHY, CONSEQUENCE, ACTION):
        assert part in released["systemMessage"]
    receipt = json.loads((_run_dir(repo, host, AG_SID) / "accepted-stop.json").read_text())
    assert receipt["status"] == "accepted"
    assert "out.csv" in (repo / ".mycelium" / SKIP_FILE).read_text()


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_non_ascii_names_reach_the_warning_whole(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "unicode-names"
    _start(host, repo, sid)
    name = "résumé-数据-" + "ü" * 30 + ".csv"
    _write(repo, 1, host, sid, name=name)
    released = _blocks_then_release(host, repo, sid, name=name)
    assert f"analysis/{name}" in released["systemMessage"]
    footer = _logs(repo)[0].read_text()
    assert f"analysis/{name}" in footer
    shown = _context(_start(host, repo, "next"))
    assert f"analysis/{name}" in shown


def test_the_summary_cuts_names_by_characters_and_counts_the_rest():
    names = [f"dir/file-{i}.py" for i in range(7)] + ["x/" + "é" * 100 + ".csv"]
    line = notice.summary(names, 3)
    assert line.startswith("This turn changed 8 project files (dir/file-0.py, ")
    assert ", +3 more), but nothing was recorded in .living/ after 3 reminders." in line
    long_line = notice.summary(["x/" + "é" * 100 + ".csv"], 1)
    assert "...éé" in long_line and "after 1 reminder." in long_line
    assert notice.summary([], 2) == (
        "This turn did work, but nothing was recorded in .living/ after 2 reminders.")
    assert notice.summary(["/r/a.py", "b\x1b.py"], 3, "/r").startswith(
        "This turn changed 2 project files (a.py, b .py)")


def test_a_tight_start_budget_keeps_the_notice_and_queues_the_rest(tmp_path):
    host = "codex"
    repo = _repo(tmp_path)
    note = repo / ".mycelium" / SKIP_FILE
    _start(host, repo, "first")
    lines = [notice.summary([f"held-{i}-" + "x" * 40 + ".csv"], 3) for i in range(3)]
    note.write_text("".join(f"2026-01-0{i} 10:00 session s{i}: {line}\n"
                            for i, line in enumerate(lines)))
    env = {"MYCELIUM_SESSION_START_MAX_CHARS": "950"}
    seen = []
    for turn in range(4):
        shown = _context(_start(host, repo, f"next-{turn}", env))
        assert len(shown) <= 950
        if not any(f"held-{i}-" in shown for i in range(3)):
            break
        assert shown.startswith("LIVING UPDATE SKIPPED"), shown
        seen.extend(i for i in range(3) if f"held-{i}-" in shown)
    assert sorted(seen) == [0, 1, 2] and turn >= 2
    assert not note.exists()
