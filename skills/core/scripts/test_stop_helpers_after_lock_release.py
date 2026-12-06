"""Stop's best-effort helpers run only after the lifecycle and session locks are released.

Codex active-recall attribution and the hardening-queue refresh can be slow
(an index rebuild, a busy queue lock). Run while Stop still held the
repository lifecycle lock and the session lock, they made another root's
SessionStart or Stop time out after this transaction had already finished.
A stand-in python3 records which Mycelium locks exist whenever either helper
starts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from test_codex_compatibility import _repo, _run_plugin_hook  # noqa: E402

pytestmark = pytest.mark.platform

LEARNINGS = (
    "# Learnings\n\n"
    "### [2026-11-20] Guard codex_exec_batch against stdin hang\n"
    "- **Rule:** Always pass `stdin=subprocess.DEVNULL` when calling `codex exec` in batch mode.\n"
    "- **Tags:** codex, subprocess, stdin\n"
)

PROBE = """#!/bin/sh
case "$*" in
  *hardening_queue.py*) helper=hardening_queue ;;
  *active_recall.py*) [ -n "${MYCELIUM_STOP_ACCEPTED+x}" ] && helper=active_recall_stop ;;
esac
if [ -n "${helper:-}" ]; then
  held=$(find "$PROBE_REPO/.mycelium" -type d \\( -name mycelium-stop.lock -o -name mycelium-session.lock \\) 2>/dev/null | tr '\\n' ' ')
  printf '%s|%s\\n' "$helper" "$held" >> "$PROBE_LOG"
fi
exec "$REAL_PYTHON3" "$@"
"""


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")  # off by default: opt in for these runs
    monkeypatch.delenv("MYCELIUM_HARDENING_QUEUE", raising=False)
    r = _repo(tmp_path)
    (r / ".living" / "learnings.md").write_text(LEARNINGS, encoding="utf-8")
    git = ["git", "-C", str(r), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return r


def _env(repo: Path, tmp_path: Path) -> dict[str, str]:
    fake = tmp_path / "probe-bin"
    fake.mkdir(exist_ok=True)
    python3 = fake / "python3"
    python3.write_text(PROBE, encoding="utf-8")
    python3.chmod(python3.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    real = shutil.which("python3")
    assert real
    return {
        "MYCELIUM_GLOBAL_RECALL": "0",
        "MYCELIUM_FEDERATED_RECALL": "0",
        "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}",
        "REAL_PYTHON3": real,
        "PROBE_REPO": str(repo),
        "PROBE_LOG": str(tmp_path / "probe.log"),
    }


def _hook(repo: Path, env: dict[str, str], name: str, payload: dict) -> subprocess.CompletedProcess:
    res = _run_plugin_hook(name, repo, {"cwd": str(repo), **payload}, extra_env=env)
    assert res.returncode == 0, res.stderr
    return res


def _probes(tmp_path: Path) -> list[tuple[str, str]]:
    log = tmp_path / "probe.log"
    if not log.exists():
        return []
    return [tuple(line.split("|", 1)) for line in log.read_text().splitlines()]  # type: ignore[misc]


@pytest.mark.parametrize("exit_kind", ["accepted_read_only", "accepted_living_updated", "blocked"])
def test_stop_helpers_run_without_lifecycle_or_session_locks(
    repo: Path, tmp_path: Path, exit_kind: str
) -> None:
    env = _env(repo, tmp_path)
    sid = f"codex-{exit_kind}"
    _hook(repo, env, "mycelium-health.sh", {"session_id": sid, "source": "startup"})
    _hook(repo, env, "mycelium-active-recall.sh",
          {"hook_event_name": "UserPromptSubmit", "session_id": sid,
           "prompt": "Write codex_exec_batch wrapper using subprocess to run codex exec"})
    if exit_kind != "accepted_read_only":
        (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
        _hook(repo, env, "mycelium-post-action.sh",
              {"session_id": sid, "tool_name": "Bash",
               "tool_input": {"command": "python analysis.py"}, "turn_id": "t1"})
    if exit_kind == "accepted_living_updated":
        learnings = repo / ".living" / "learnings.md"
        learnings.write_text(learnings.read_text(encoding="utf-8") + "\nVerified.\n", encoding="utf-8")

    res = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    assert ('"decision": "block"' in res.stdout) == (exit_kind == "blocked")

    probes = _probes(tmp_path)
    helpers = {helper for helper, _ in probes}
    assert "active_recall_stop" in helpers
    if exit_kind != "blocked":
        assert "hardening_queue" in helpers
    assert [(helper, held) for helper, held in probes if held.strip()] == []
    # Nothing is left behind: every lock was released exactly once.
    leftover = [p for p in (repo / ".mycelium").rglob("*.lock") if p.is_dir()]
    assert leftover == []


ADVISORY = (
    "Mycelium recall advisory — Consider structural hardening "
    "(failed across multiple sessions): L-1"
)
ADVISORY_PROBE = """#!/bin/sh
case "$*" in
  *active_recall.py*)
    if [ -n "${MYCELIUM_STOP_ACCEPTED+x}" ]; then
      cat >/dev/null
      printf '%s\\n' "$PROBE_ADVISORY"
      exit 0
    fi ;;
esac
exec "$REAL_PYTHON3" "$@"
"""


@pytest.mark.parametrize("exit_kind", ["accepted_living_updated", "blocked"])
def test_codex_recall_advisory_reaches_accepted_stop_output_only(
    repo: Path, tmp_path: Path, exit_kind: str
) -> None:
    """The recall Stop's advisory went to /dev/null; an accepted Stop now shows it."""
    env = _env(repo, tmp_path)
    env["PROBE_ADVISORY"] = json.dumps({"systemMessage": ADVISORY})
    (tmp_path / "probe-bin" / "python3").write_text(ADVISORY_PROBE, encoding="utf-8")
    sid = f"codex-advisory-{exit_kind}"
    _hook(repo, env, "mycelium-health.sh", {"session_id": sid, "source": "startup"})
    _hook(repo, env, "mycelium-active-recall.sh",
          {"hook_event_name": "UserPromptSubmit", "session_id": sid,
           "prompt": "Write codex_exec_batch wrapper using subprocess to run codex exec"})
    (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    _hook(repo, env, "mycelium-post-action.sh",
          {"session_id": sid, "tool_name": "Bash",
           "tool_input": {"command": "python analysis.py"}, "turn_id": "t1"})
    if exit_kind == "accepted_living_updated":
        learnings = repo / ".living" / "learnings.md"
        learnings.write_text(learnings.read_text(encoding="utf-8") + "\nVerified.\n", encoding="utf-8")

    res = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    output = json.loads(res.stdout)  # still exactly one JSON document
    if exit_kind == "blocked":
        assert output["decision"] == "block"
        assert "recall advisory" not in res.stdout
    else:
        assert "decision" not in output
        lines = output["systemMessage"].splitlines()
        assert lines[0].startswith(".living/ updated.")
        assert lines[-1] == ADVISORY


BLOCKED_ONLY_ADVISORY_PROBE = """#!/bin/sh
case "$*" in
  *active_recall.py*)
    if [ "${MYCELIUM_STOP_ACCEPTED:-}" = 0 ]; then
      cat >/dev/null
      printf '%s\\n' "$PROBE_ADVISORY"
      exit 0
    fi ;;
esac
exec "$REAL_PYTHON3" "$@"
"""


def _pending_advisories(repo: Path) -> list[Path]:
    return [p for p in (repo / ".mycelium").rglob("*")
            if "recall-advisory" in str(p) and p.is_file()]


@pytest.mark.parametrize("oversized", [False, True])
def test_codex_recall_advisory_from_a_blocked_stop_reaches_the_next_accepted_stop(
    repo: Path, tmp_path: Path, oversized: bool
) -> None:
    """The router speaks on the first Stop of a turn; on Codex that Stop is often
    blocked, and its retry (stop_hook_active) gets no advisory. The advisory is
    kept for the session's next accepted Stop, shown once, then deleted. One
    that is too long is never kept."""
    env = _env(repo, tmp_path)
    advisory = ADVISORY + (" x" * 3000 if oversized else "")
    env["PROBE_ADVISORY"] = json.dumps({"systemMessage": advisory})
    (tmp_path / "probe-bin" / "python3").write_text(BLOCKED_ONLY_ADVISORY_PROBE, encoding="utf-8")
    sid = "codex-advisory-carried"
    _hook(repo, env, "mycelium-health.sh", {"session_id": sid, "source": "startup"})
    _hook(repo, env, "mycelium-active-recall.sh",
          {"hook_event_name": "UserPromptSubmit", "session_id": sid,
           "prompt": "Write codex_exec_batch wrapper using subprocess to run codex exec"})
    (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    _hook(repo, env, "mycelium-post-action.sh",
          {"session_id": sid, "tool_name": "Bash",
           "tool_input": {"command": "python analysis.py"}, "turn_id": "t1"})

    blocked = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    assert json.loads(blocked.stdout)["decision"] == "block"
    assert "recall advisory" not in blocked.stdout
    assert bool(_pending_advisories(repo)) != oversized
    for pending in _pending_advisories(repo):
        assert len(pending.read_bytes()) <= 4800

    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text(encoding="utf-8") + "\nVerified.\n", encoding="utf-8")
    accepted = _hook(repo, env, "mycelium-stop-check.sh",
                     {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": True})
    output = json.loads(accepted.stdout)
    assert "decision" not in output
    lines = output["systemMessage"].splitlines()
    assert lines[0].startswith(".living/ updated.")
    if oversized:
        assert "recall advisory" not in accepted.stdout
    else:
        assert lines[-1] == ADVISORY
        assert lines.count(ADVISORY) == 1
    assert _pending_advisories(repo) == []

    # A later accepted Stop of the same session does not repeat it.
    later = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    assert "recall advisory" not in later.stdout


def _blocked_turn_with_advisory(repo: Path, tmp_path: Path, sid: str) -> dict[str, str]:
    env = _env(repo, tmp_path)
    env["PROBE_ADVISORY"] = json.dumps({"systemMessage": ADVISORY})
    (tmp_path / "probe-bin" / "python3").write_text(BLOCKED_ONLY_ADVISORY_PROBE, encoding="utf-8")
    _hook(repo, env, "mycelium-health.sh", {"session_id": sid, "source": "startup"})
    _hook(repo, env, "mycelium-active-recall.sh",
          {"hook_event_name": "UserPromptSubmit", "session_id": sid,
           "prompt": "Write codex_exec_batch wrapper using subprocess to run codex exec"})
    (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    _hook(repo, env, "mycelium-post-action.sh",
          {"session_id": sid, "tool_name": "Bash",
           "tool_input": {"command": "python analysis.py"}, "turn_id": "t1"})
    blocked = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    assert json.loads(blocked.stdout)["decision"] == "block"
    return env


def _accept_retry(repo: Path, env: dict[str, str], sid: str) -> dict:
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text(encoding="utf-8") + "\nVerified.\n", encoding="utf-8")
    accepted = _hook(repo, env, "mycelium-stop-check.sh",
                     {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": True})
    output = json.loads(accepted.stdout)
    assert "decision" not in output
    return output


HOOK = _SCRIPT_DIR.parent / "hooks" / "mycelium-stop-check.sh"


def _advisory_helpers(tmp_path: Path) -> Path:
    """The hook's own pending-advisory helpers, to call one at a time. An
    accepted Stop never runs while `.mycelium/` holds a link today (an
    earlier check ends it first), so the helpers must hold on their own."""
    text = HOOK.read_text(encoding="utf-8")
    funcs = re.findall(r"^_mycelium_ar_(?!stop)\w+\(\) \{\n.*?^\}\n", text, re.M | re.S)
    assert len(funcs) >= 5
    lib = tmp_path / "ar-helpers.sh"
    lib.write_text("".join(funcs), encoding="utf-8")
    return lib


def _call_helpers(lib: Path, sid: str, body: str) -> subprocess.CompletedProcess:
    script = f"set -euo pipefail\nHOST_SESSION_ID={sid}\nsource {lib}\n{body}\n"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("linked", ["dir", "file"])
def test_pending_advisory_helpers_never_reach_outside_the_project(
    tmp_path: Path, linked: str
) -> None:
    """A linked recall-advisory-pending/ (or <sid>.txt) must not let Stop
    read, replace, prune or delete a file outside the project."""
    sid = "codex-advisory-linked"
    shared = tmp_path / "repo" / ".mycelium"
    pending_dir = shared / "recall-advisory-pending"
    outside = tmp_path / "outside"
    outside.mkdir()
    planted = outside / f"{sid}.txt"
    planted.write_text("Mycelium recall advisory — planted\n", encoding="utf-8")
    old = outside / "old.txt"
    old.write_text("keep\n", encoding="utf-8")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    if linked == "dir":
        shared.mkdir(parents=True)
        pending_dir.symlink_to(outside, target_is_directory=True)
    else:
        pending_dir.mkdir(parents=True)
        (pending_dir / f"{sid}.txt").symlink_to(planted)
    lib = _advisory_helpers(tmp_path)

    taken = _call_helpers(lib, sid, f'f=$(_mycelium_ar_pending_file "{shared}") || exit 0\n'
                                    '_mycelium_ar_take_pending "$f"')
    saved = _call_helpers(lib, sid, f'f=$(_mycelium_ar_pending_file "{shared}") || exit 0\n'
                                    '_mycelium_ar_save_pending "$f" "Mycelium recall advisory — new"')

    assert taken.returncode == 0 and saved.returncode == 0, taken.stderr + saved.stderr
    assert "planted" not in taken.stdout
    assert planted.read_text(encoding="utf-8") == "Mycelium recall advisory — planted\n"
    assert sorted(p.name for p in outside.iterdir()) == [f"{sid}.txt", "old.txt"]


def test_pending_advisory_helpers_need_the_project_state_dir(tmp_path: Path) -> None:
    """Only a real `.mycelium/` holds kept advisories."""
    sid = "codex-advisory-elsewhere"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    lib = _advisory_helpers(tmp_path)
    res = _call_helpers(lib, sid, f'_mycelium_ar_pending_file "{elsewhere}" || echo refused')
    assert res.stdout.strip() == "refused"
    linked = tmp_path / "repo" / ".mycelium"
    linked.parent.mkdir()
    linked.symlink_to(elsewhere, target_is_directory=True)
    res = _call_helpers(lib, sid, f'_mycelium_ar_pending_file "{linked}" || echo refused')
    assert res.stdout.strip() == "refused"


@pytest.mark.parametrize("setting", [
    '{"active_recall": false}\n',
    # Spaces inside a key are not spacing: the router reads no
    # "active_recall" here, which is an opt-out.
    '{"active _recall": true}\n',
])
def test_opted_out_repo_neither_shows_nor_deletes_a_kept_advisory(
    repo: Path, tmp_path: Path, setting: str
) -> None:
    sid = "codex-advisory-opted-out"
    env = _blocked_turn_with_advisory(repo, tmp_path, sid)
    kept = _pending_advisories(repo)
    assert len(kept) == 1
    (repo / ".living" / "active-recall.json").write_text(setting, encoding="utf-8")

    output = _accept_retry(repo, env, sid)

    assert "recall advisory" not in output.get("systemMessage", "")
    assert _pending_advisories(repo) == kept
    assert ADVISORY in kept[0].read_text(encoding="utf-8")


COUNTING_ADVISORY_PROBE = """#!/bin/sh
case "$*" in
  *repo_opted_out*) printf 'opt-out check\\n' >> "$PROBE_LOG" ;;
  *active_recall.py*)
    if [ "${MYCELIUM_STOP_ACCEPTED:-}" = 0 ]; then
      cat >/dev/null
      printf '%s\\n' "$PROBE_ADVISORY"
      exit 0
    fi ;;
esac
exec "$REAL_PYTHON3" "$@"
"""


def test_kept_advisory_follows_the_routers_own_opt_out_rule(repo: Path, tmp_path: Path) -> None:
    """Valid JSON the router reads as enabled (another key beside
    active_recall) keeps and delivers the advisory. The router's rule is asked
    only when a kept advisory is there to handle, so a Stop without one stays
    free of the extra Python start."""
    (repo / ".living" / "active-recall.json").write_text(
        '{"active_recall": true, "note": "x"}\n', encoding="utf-8")
    sid = "codex-advisory-router-rule"
    env = _env(repo, tmp_path)
    env["PROBE_ADVISORY"] = json.dumps({"systemMessage": ADVISORY})
    (tmp_path / "probe-bin" / "python3").write_text(COUNTING_ADVISORY_PROBE, encoding="utf-8")
    log = tmp_path / "probe.log"

    def checks() -> int:
        return log.read_text().count("opt-out check") if log.exists() else 0

    _hook(repo, env, "mycelium-health.sh", {"session_id": sid, "source": "startup"})
    _hook(repo, env, "mycelium-active-recall.sh",
          {"hook_event_name": "UserPromptSubmit", "session_id": sid,
           "prompt": "Write codex_exec_batch wrapper using subprocess to run codex exec"})
    (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    _hook(repo, env, "mycelium-post-action.sh",
          {"session_id": sid, "tool_name": "Bash",
           "tool_input": {"command": "python analysis.py"}, "turn_id": "t1"})
    blocked = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    assert json.loads(blocked.stdout)["decision"] == "block"
    # The router produced it, so it was enabled: kept without asking again.
    assert len(_pending_advisories(repo)) == 1
    assert checks() == 0

    output = _accept_retry(repo, env, sid)
    assert output["systemMessage"].splitlines()[-1] == ADVISORY
    assert _pending_advisories(repo) == []
    assert checks() == 1

    later = _hook(repo, env, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})
    assert "recall advisory" not in later.stdout
    assert checks() == 1
