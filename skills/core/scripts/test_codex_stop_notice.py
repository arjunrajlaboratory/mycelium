#!/usr/bin/env python3
"""The auto-lint Stop summary reaches the next turn on Codex.

Codex keeps an accepted Stop's `systemMessage` out of the model's context, and
`codex exec` shows it nowhere, so the `MYCELIUM AUTO-LINT SUMMARY` line Claude
Code shows the user was lost there. Stop now also queues it (Codex only), and
the Codex dispatcher adds it to the context of the session's next
UserPromptSubmit, or of the project's next SessionStart, then dequeues it.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

# Runs the shell hooks, so the macOS CI job must run it too.
pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = _SCRIPT_DIR.parents[2]
HOOKS_DIR = _SCRIPT_DIR.parent / "hooks"
DISPATCH = PLUGIN_ROOT / "hooks" / "mycelium-codex-dispatch.sh"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint as al  # noqa: E402
import stop_notices as sn  # noqa: E402

SID = "01a26a0d-615a-7981-bfe5-c8b3bad7d547"
OTHER = "01a26a0d-615d-7e81-9bf8-37f42a1251a5"
FLAGGED = "import pandas as pd\ndf = pd.merge(a, b)\n"
FIXED = "import pandas as pd\ndf = pd.merge(a, b, validate='one_to_one')\n"
SUMMARY = "MYCELIUM AUTO-LINT SUMMARY:"

_FAKE_SCILINTR = """#!/bin/sh
grep -n 'pd.merge(a, b)$' "$1" | while IFS=: read n rest; do
  echo "$1:$n:5: [unchecked-merge] merge without validate"
done
grep -q 'pd.merge(a, b)$' "$1" && exit 1
exit 0
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".living").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}) + "\n", encoding="utf-8"
    )
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    (repo / "analysis.py").write_text("import pandas as pd\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    linter = tmp_path / "fake_scilintr"
    linter.write_text(_FAKE_SCILINTR, encoding="utf-8")
    linter.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "CLAUDE_PROJECT_DIR",
            "MYCELIUM_STATE_DIR",
            "MYCELIUM_SHARED_STATE_DIR",
            "STATE_DIR",
            "MYCELIUM_HOOK_HOST",
            "MYCELIUM_ACTIVE_RECALL",
        }
    }
    home = tmp_path / "_home"
    home.mkdir()
    env.update(
        HOME=str(home),
        PLUGIN_ROOT=str(PLUGIN_ROOT),
        MYCELIUM_KNOWLEDGE_DIR=str(tmp_path / "_know"),
        MYCELIUM_GLOBAL_KNOWLEDGE_DIR=str(tmp_path / "_gknow"),
        MYCELIUM_AUTO_LINT="1",
        MYCELIUM_HARDENING_QUEUE="0",
        MYCELIUM_SCILINTR_BIN=str(linter),
    )
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(linter))
    return repo, env


def _dispatch(hook: str, repo: Path, env: dict, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(DISPATCH), hook],
        cwd=repo,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
        timeout=120,
    )


def _start(repo: Path, env: dict, sid: str = SID, source: str = "startup"):
    proc = _dispatch(
        "mycelium-health.sh",
        repo,
        env,
        {"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(repo), "source": source},
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def _edit(repo: Path, text: str, sid: str = SID) -> None:
    script = repo / "analysis.py"
    script.write_text(text, encoding="utf-8")
    al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        }
    )


def _learn(repo: Path, note: str) -> None:
    """The turn records what it learned, so Stop accepts it."""
    with (repo / ".living" / "learnings.md").open("a", encoding="utf-8") as handle:
        handle.write(f"\n## {note}\n\nA test turn recorded this.\n")


def _stop(repo: Path, env: dict, sid: str = SID):
    proc = _dispatch(
        "mycelium-stop-check.sh",
        repo,
        env,
        {"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo), "stop_hook_active": False},
    )
    assert proc.returncode == 0, proc.stderr
    assert '"block"' not in proc.stdout, proc.stdout
    return proc


def _prompt(repo: Path, env: dict, sid: str = SID, prompt: str = "carry on"):
    proc = _dispatch(
        "mycelium-active-recall.sh",
        repo,
        env,
        {"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(repo), "prompt": prompt},
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def _context(proc: subprocess.CompletedProcess, event: str) -> str:
    if not proc.stdout.strip():
        return ""
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == event
    return out["hookSpecificOutput"].get("additionalContext", "")


def _queued(repo: Path, sid: str = SID) -> Path:
    return repo / ".mycelium" / "stop-notices" / f"{sid}.txt"


def _flagged_turn(repo: Path, env: dict, sid: str = SID) -> subprocess.CompletedProcess:
    _start(repo, env, sid)
    _edit(repo, FLAGGED, sid)
    _learn(repo, f"Flagged merge ({sid})")
    return _stop(repo, env, sid)


# --- end to end through the Codex dispatcher ---------------------------------


@pytest.mark.parametrize("recall", ["unset", "0"])
def test_codex_summary_reaches_the_next_prompt_once(project, recall) -> None:
    repo, env = project
    if recall == "0":
        env["MYCELIUM_ACTIVE_RECALL"] = "0"
    stop = _flagged_turn(repo, env)
    # The Stop's own message is unchanged: Claude Code's path, and whatever the TUI shows.
    assert SUMMARY in json.loads(stop.stdout)["systemMessage"]
    assert SUMMARY in _queued(repo).read_text(encoding="utf-8")

    first = _prompt(repo, env)
    context = _context(first, "UserPromptSubmit")
    assert context.startswith(sn.HEADING), first.stdout
    assert SUMMARY in context and "analysis.py:2" in context
    assert "Tell the user" in context
    assert not _queued(repo).exists()

    again = _prompt(repo, env)
    assert SUMMARY not in again.stdout


def test_codex_summary_is_delivered_at_a_resumed_session_start(project) -> None:
    repo, env = project
    _flagged_turn(repo, env)
    resumed = _start(repo, env, source="resume")
    assert SUMMARY in _context(resumed, "SessionStart")
    assert _context(resumed, "SessionStart").startswith(sn.HEADING)
    assert not _queued(repo).exists()
    # The prompt of that same turn does not repeat it.
    assert SUMMARY not in _prompt(repo, env).stdout


def test_a_new_session_start_carries_another_sessions_notice_and_keeps_its_own_context(project) -> None:
    repo, env = project
    _flagged_turn(repo, env)
    fresh = _start(repo, env, sid=OTHER)
    context = _context(fresh, "SessionStart")
    assert context.startswith(sn.HEADING)
    assert SUMMARY in context
    # The health hook's own context still follows.
    assert len(context) > len(sn.HEADING) + 200
    assert not _queued(repo).exists()


def test_another_sessions_prompt_does_not_take_the_notice(project) -> None:
    repo, env = project
    _flagged_turn(repo, env)
    other = _prompt(repo, env, sid=OTHER)
    assert SUMMARY not in other.stdout
    assert _queued(repo).exists()


def test_a_clean_stop_drops_the_sessions_stale_notice(project) -> None:
    repo, env = project
    _flagged_turn(repo, env)
    assert _queued(repo).exists()
    # The notice was never delivered (no prompt came), and the next Stop of the
    # session finds the finding fixed.
    _edit(repo, FIXED)
    _learn(repo, "Validated the merge")
    stop = _stop(repo, env)
    assert SUMMARY not in stop.stdout
    assert not _queued(repo).exists()


def test_claude_stop_queues_nothing(project) -> None:
    repo, env = project
    claude_env = dict(env)
    subprocess.run(
        [str(HOOKS_DIR / "mycelium-health.sh")],
        input=json.dumps({"session_id": SID, "cwd": str(repo), "source": "startup"}),
        text=True, capture_output=True, env=claude_env, cwd=repo, check=True,
    )
    _edit(repo, FLAGGED)
    _learn(repo, "Flagged merge (Claude)")
    stop = subprocess.run(
        [str(HOOKS_DIR / "mycelium-stop-check.sh")],
        input=json.dumps({"session_id": SID, "cwd": str(repo), "stop_hook_active": False}),
        text=True, capture_output=True, env=claude_env, cwd=repo, check=False,
    )
    assert stop.returncode == 0, stop.stderr
    assert SUMMARY in json.loads(stop.stdout)["systemMessage"]
    assert not (repo / ".mycelium" / "stop-notices").exists()


def test_recall_off_prompt_without_a_notice_starts_no_python(project, tmp_path: Path) -> None:
    repo, env = project
    env["MYCELIUM_ACTIVE_RECALL"] = "0"
    shim = tmp_path / "shim"
    shim.mkdir()
    marker = tmp_path / "python-started"
    for name in ("python3", "git"):
        (shim / name).write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n", encoding="utf-8")
        (shim / name).chmod(0o755)
    env["PATH"] = f"{shim}:{env['PATH']}"
    proc = _prompt(repo, env)
    assert proc.stdout == ""
    assert not marker.exists()


def test_a_linked_notice_directory_is_neither_read_nor_cleared(project, tmp_path: Path) -> None:
    repo, env = project
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / f"{SID}.txt").write_text("planted\n", encoding="utf-8")
    (repo / ".mycelium").mkdir(exist_ok=True)
    (repo / ".mycelium" / "stop-notices").symlink_to(elsewhere)
    proc = _prompt(repo, env)
    assert "planted" not in proc.stdout
    assert (elsewhere / f"{SID}.txt").exists()


# --- the queue and the merge --------------------------------------------------


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / ".mycelium").mkdir(parents=True)
    return root


def test_queue_replaces_clears_and_refuses_bad_ids(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert sn.queue_notice(root, SID, "first")
    assert sn.queue_notice(root, SID, "second")
    assert _queued(root).read_text(encoding="utf-8") == "second\n"
    assert oct(_queued(root).stat().st_mode & 0o777) == "0o600"
    assert sn.queue_notice(root, SID, "")
    assert not _queued(root).exists()
    for bad in ("", ".", "..", "../x", "a/b", "x" * 129):
        assert not sn.queue_notice(root, bad, "text")
    assert list((root / ".mycelium" / "stop-notices").iterdir()) == []


def test_queue_needs_a_real_state_directory(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    assert not sn.queue_notice(root, SID, "text")  # no .mycelium/: nothing created
    assert not (root / ".mycelium").exists()
    target = tmp_path / "target"
    target.mkdir()
    (root / ".mycelium").symlink_to(target)
    assert not sn.queue_notice(root, SID, "text")
    assert list(target.iterdir()) == []


def test_queue_caps_long_text_and_prunes_old_notices(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert sn.queue_notice(root, OTHER, "old")
    old = _queued(root, OTHER)
    past = time.time() - sn.PRUNE_SECONDS - 60
    os.utime(old, (past, past))
    assert sn.queue_notice(root, SID, "x" * (sn.MAX_NOTICE_CHARS + 50))
    assert len(_queued(root).read_text(encoding="utf-8").strip()) == sn.MAX_NOTICE_CHARS
    assert not old.exists()


def test_pending_skips_links_large_and_foreign_names(tmp_path: Path) -> None:
    root = _root(tmp_path)
    directory = root / ".mycelium" / "stop-notices"
    directory.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("secret\n", encoding="utf-8")
    (directory / f"{SID}.txt").symlink_to(secret)
    (directory / f"{OTHER}.txt").write_text("y" * (sn.MAX_NOTICE_BYTES + 1), encoding="utf-8")
    (directory / "bad name.txt").write_text("odd\n", encoding="utf-8")
    assert sn.pending(root, SID, "SessionStart") == []


def test_session_start_takes_the_newest_few(tmp_path: Path) -> None:
    root = _root(tmp_path)
    now = time.time()
    for i in range(5):
        sid = f"s{i}"
        assert sn.queue_notice(root, sid, f"notice {i}")
        os.utime(_queued(root, sid), (now - 100 + i, now - 100 + i))
    texts = [text for _, text in sn.pending(root, "s0", "SessionStart")]
    assert texts == ["notice 0", "notice 4", "notice 3"]
    assert [text for _, text in sn.pending(root, "s1", "UserPromptSubmit")] == ["notice 1"]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "plain context",
        json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "recall"}}),
        json.dumps({"systemMessage": "hi"}),
    ],
)
def test_merge_puts_the_notice_first(output: str) -> None:
    merged = json.loads(sn.merge(output, "UserPromptSubmit", ["line one", "line two"]))
    context = merged["hookSpecificOutput"]["additionalContext"]
    assert context.startswith(sn.HEADING + "\nline one\nline two")
    for kept in ("plain context", "recall"):
        if kept in output:
            assert context.endswith("\n\n" + kept)
    if "systemMessage" in output:
        assert merged["systemMessage"] == "hi"


@pytest.mark.parametrize(
    "output, event",
    [
        ('{"decision": "block", "reason": "no"}', "UserPromptSubmit"),
        ('{"continue": false}', "SessionStart"),
        ("{not json", "UserPromptSubmit"),
        ("[1, 2]", "UserPromptSubmit"),
        (json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart"}}), "UserPromptSubmit"),
        (json.dumps({"hookSpecificOutput": {"additionalContext": 3}}), "UserPromptSubmit"),
        ("", "Stop"),
    ],
)
def test_merge_refuses_output_it_cannot_extend(output: str, event: str) -> None:
    assert sn.merge(output, event, ["notice"]) is None


def test_deliver_passes_unextendable_output_through_and_keeps_the_notice(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sn.queue_notice(root, SID, "keep me")
    out = io.StringIO()
    sn.deliver(root, SID, "UserPromptSubmit", '{"decision": "block", "reason": "no"}', out)
    assert out.getvalue() == '{"decision": "block", "reason": "no"}'
    assert _queued(root).exists()


def test_deliver_keeps_the_notice_when_the_output_cannot_be_written(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sn.queue_notice(root, SID, "keep me")

    class Closed(io.StringIO):
        def write(self, text):  # noqa: D401 - a broken host pipe
            raise BrokenPipeError

    with pytest.raises(BrokenPipeError):
        sn.deliver(root, SID, "UserPromptSubmit", "", Closed())
    assert _queued(root).exists()


def test_deliver_keeps_a_notice_replaced_after_it_was_read(tmp_path: Path, monkeypatch) -> None:
    root = _root(tmp_path)
    sn.queue_notice(root, SID, "first")
    real_merge = sn.merge

    def merge_then_replace(*args):
        result = real_merge(*args)
        sn.queue_notice(root, SID, "newer")
        return result

    monkeypatch.setattr(sn, "merge", merge_then_replace)
    out = io.StringIO()
    sn.deliver(root, SID, "UserPromptSubmit", "", out)
    assert "first" in out.getvalue()
    assert _queued(root).read_text(encoding="utf-8") == "newer\n"


# --- review round 1 -----------------------------------------------------------


def test_a_fifo_at_the_notice_path_never_blocks(tmp_path: Path) -> None:
    root = _root(tmp_path)
    directory = root / ".mycelium" / "stop-notices"
    directory.mkdir()
    os.mkfifo(directory / f"{SID}.txt")
    started = time.monotonic()
    assert sn.queue_notice(root, SID, "")  # Stop with nothing to say
    assert sn.pending(root, SID, "SessionStart") == []
    assert time.monotonic() - started < 2
    assert (directory / f"{SID}.txt").exists()


def test_session_start_delivers_in_a_bracketed_project_path(tmp_path: Path, monkeypatch) -> None:
    holder = tmp_path / "Project [2024]"
    holder.mkdir()
    repo, env = _bracket_project(holder, monkeypatch)
    sn.queue_notice(repo, OTHER, "MYCELIUM AUTO-LINT SUMMARY: from before")
    started = _start(repo, env)
    assert "from before" in _context(started, "SessionStart")
    assert not _queued(repo, OTHER).exists()


def _bracket_project(holder: Path, monkeypatch) -> tuple[Path, dict]:
    repo = holder / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".living").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / ".mycelium").mkdir()
    env = {k: v for k, v in os.environ.items() if k not in {"CLAUDE_PROJECT_DIR", "MYCELIUM_HOOK_HOST"}}
    home = holder / "_home"
    home.mkdir()
    env.update(
        HOME=str(home),
        PLUGIN_ROOT=str(PLUGIN_ROOT),
        MYCELIUM_KNOWLEDGE_DIR=str(holder / "_know"),
        MYCELIUM_GLOBAL_KNOWLEDGE_DIR=str(holder / "_gknow"),
    )
    return repo, env


def test_a_helper_killed_after_it_answered_adds_no_second_document(tmp_path: Path, monkeypatch) -> None:
    repo, env = _bracket_project(tmp_path, monkeypatch)
    sn.queue_notice(repo, SID, "MYCELIUM AUTO-LINT SUMMARY: queued")
    real = subprocess.run(["sh", "-c", "command -v python3"], capture_output=True, text=True,
                          env=env, check=True).stdout.strip()
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python3").write_text(
        "#!/bin/sh\n"
        'case "$*" in *stop_notices.py*) '
        "printf '%s\\n' '{\"hookSpecificOutput\": {\"hookEventName\": \"SessionStart\", "
        "\"additionalContext\": \"merged\"}}'; exit 137;; esac\n"
        f'exec "{real}" "$@"\n',
        encoding="utf-8",
    )
    (shim / "python3").chmod(0o755)
    env["PATH"] = f"{shim}:{env['PATH']}"
    started = _start(repo, env)
    lines = [line for line in started.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, started.stdout
    json.loads(lines[0])


def test_session_start_prunes_notices_it_never_delivers(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sn.queue_notice(root, OTHER, "stale")
    past = time.time() - sn.PRUNE_SECONDS - 60
    os.utime(_queued(root, OTHER), (past, past))
    out = io.StringIO()
    sn.deliver(root, SID, "SessionStart", "", out)
    assert out.getvalue() == ""
    assert not _queued(root, OTHER).exists()


def test_merge_bounds_the_notices_it_adds() -> None:
    merged = json.loads(sn.merge("", "SessionStart", ["x" * sn.MAX_NOTICE_CHARS] * 3))
    context = merged["hookSpecificOutput"]["additionalContext"]
    assert len(context) <= len(sn.HEADING) + 1 + sn.MAX_NOTICE_CHARS
