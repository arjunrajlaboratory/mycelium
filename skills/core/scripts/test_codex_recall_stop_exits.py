"""Codex runs active-recall Stop attribution from mycelium-stop-check.sh.

It used to run only when Stop accepted a transaction, so on Codex a read-only
turn (no transaction for the session), a child session, or a blocked Stop never
updated the recall ledger and never cleared `.mycelium/.pending-recovery`.
These drive the plugin dispatcher the way Codex does and check that attribution
runs on those exits while what the exits print stays the same.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from test_codex_compatibility import _repo, _run_plugin_hook  # noqa: E402

pytestmark = pytest.mark.platform

RECALL_ENV = {"MYCELIUM_GLOBAL_RECALL": "0", "MYCELIUM_FEDERATED_RECALL": "0"}
LEARNINGS = (
    "# Learnings\n\n"
    "### [2026-11-20] Guard codex_exec_batch against stdin hang\n"
    "- **Rule:** Always pass `stdin=subprocess.DEVNULL` when calling `codex exec` in batch mode.\n"
    "- **Tags:** codex, subprocess, stdin\n\n"
    "### [2026-11-21] Parquet exports drop float64 precision\n"
    "- **Rule:** Write parquet tables with `float64` columns in `export_shards.py`.\n"
    "- **Tags:** parquet, float64, export\n"
)


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")  # off by default: opt in for these runs
    r = _repo(tmp_path)
    (r / ".living" / "learnings.md").write_text(LEARNINGS, encoding="utf-8")
    git = ["git", "-C", str(r), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return r


def _hook(repo: Path, name: str, payload: dict) -> subprocess.CompletedProcess:
    res = _run_plugin_hook(name, repo, {"cwd": str(repo), **payload}, extra_env=RECALL_ENV)
    assert res.returncode == 0, res.stderr
    return res


def _prompt(repo: Path, sid: str, text: str, expect: str) -> None:
    res = _hook(repo, "mycelium-active-recall.sh",
                {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": text})
    assert expect in json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]


def _stop(repo: Path, sid: str) -> subprocess.CompletedProcess:
    return _hook(repo, "mycelium-stop-check.sh", {"hook_event_name": "Stop", "session_id": sid})


def _ledger(repo: Path) -> dict:
    p = repo / ".mycelium" / "recall-ledger.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _injected(repo: Path, eid: str) -> int:
    return sum(
        int(e.get("times_injected", 0))
        for e in _ledger(repo).get("entries", {}).values()
        if e.get("entry_id") == eid
    )


def _sentinel(repo: Path) -> Path:
    return repo / ".mycelium" / ".pending-recovery"


def _arm_stale_sentinel(repo: Path, sid: str) -> None:
    """A sentinel entry for this session with no pending record behind it."""
    _sentinel(repo).write_text(json.dumps({sid: int(time.time())}) + "\n", encoding="utf-8")


def test_read_only_turn_without_a_transaction_updates_the_ledger(repo: Path) -> None:
    sid = "codex-ro-1"
    assert _hook(repo, "mycelium-health.sh", {"session_id": sid, "source": "startup"}).returncode == 0
    # Turn 1: work and a .living update; Stop accepts the transaction.
    _prompt(repo, sid, "Write codex_exec_batch wrapper using subprocess to run codex exec", "L-1")
    (repo / "runner.py").write_text("import subprocess\n", encoding="utf-8")
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text(encoding="utf-8") + "\nVerified.\n", encoding="utf-8")
    first = _stop(repo, sid)
    assert '"decision": "block"' not in first.stdout
    assert _injected(repo, "L-1") == 1
    # Turn 2: read-only, a lesson shown; the session has no transaction now.
    _prompt(repo, sid, "Why do parquet exports in export_shards.py lose float64 precision?", "L-2")
    _arm_stale_sentinel(repo, sid)
    second = _stop(repo, sid)
    assert '"decision": "block"' not in second.stdout
    assert _injected(repo, "L-2") == 1
    assert not _sentinel(repo).exists()


def test_blocked_stop_still_updates_the_ledger(repo: Path) -> None:
    sid = "codex-blocked-1"
    assert _hook(repo, "mycelium-health.sh", {"session_id": sid, "source": "startup"}).returncode == 0
    _prompt(repo, sid, "Write codex_exec_batch wrapper using subprocess to run codex exec", "L-1")
    # Analysis work, and no .living update: Stop blocks.
    (repo / "analysis.py").write_text("print(1)\n", encoding="utf-8")
    _hook(repo, "mycelium-post-action.sh", {"session_id": sid, "tool_name": "Bash",
                                            "tool_input": {"command": "python analysis.py"},
                                            "turn_id": "t1"})
    _arm_stale_sentinel(repo, sid)
    res = _stop(repo, sid)
    assert '"decision": "block"' in res.stdout
    assert _injected(repo, "L-1") == 1
    assert sid in _ledger(repo).get("sessions_seen", [])
    assert not _sentinel(repo).exists()


def test_second_session_stop_updates_its_own_ledger_entry(repo: Path) -> None:
    owner, child = "codex-owner-1", "codex-child-1"
    assert _hook(repo, "mycelium-health.sh", {"session_id": owner, "source": "startup"}).returncode == 0
    _prompt(repo, child, "Why do parquet exports in export_shards.py lose float64 precision?", "L-2")
    res = _stop(repo, child)
    assert '"decision": "block"' not in res.stdout
    assert child in _ledger(repo).get("sessions_seen", [])
    assert _injected(repo, "L-2") == 1


def test_claude_stop_check_never_runs_recall(repo: Path) -> None:
    """On Claude, active recall has its own Stop registration; stop-check must not run it."""
    sid = "claude-1"
    _prompt(repo, sid, "Why do parquet exports in export_shards.py lose float64 precision?", "L-2")
    env = {**RECALL_ENV, "MYCELIUM_HOOK_HOST": "claude"}
    hook = _SCRIPT_DIR.parent / "hooks" / "mycelium-stop-check.sh"
    res = subprocess.run([str(hook)], cwd=repo, input=json.dumps({"session_id": sid, "cwd": str(repo)}),
                         text=True, capture_output=True,
                         env={**__import__("os").environ, **env}, check=False)
    assert res.returncode == 0, res.stderr
    assert _injected(repo, "L-2") == 0
