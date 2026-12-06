"""A lasting per-repository opt-out for active recall, and bounded hook time.

- `active_recall.py uninstall-hooks` records the opt-out in
  `.living/active-recall.json`; the installer and migrate leave the hooks out
  while it is there, and the hook itself does nothing (Codex and Antigravity run
  plugin-bundled hooks that a repository cannot unregister).
- Recall is off by default; `install-hooks` records the repository as opted
  in (or back in after `uninstall-hooks`).
- Every active-recall registration carries a `timeout`, and the hook's own lock
  waits are short and fail open.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import init_repo as ir  # noqa: E402
import migrate_existing_repos as mig  # noqa: E402
from mycelium_locks import durable_path_lock  # noqa: E402
from test_active_recall import _make_sample_repo, _run_hook  # noqa: E402

pytestmark = pytest.mark.platform

AR = "mycelium-active-recall.sh"
PROMPT = "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MYCELIUM_ACTIVE_RECALL", raising=False)
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    return _make_sample_repo(tmp_path)


def _settings(repo: Path) -> dict:
    return json.loads((repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))


def _recall_handlers(repo: Path) -> list[tuple[str, dict]]:
    return [
        (event, handler)
        for event, groups in _settings(repo).get("hooks", {}).items()
        for group in groups
        for handler in group.get("hooks", [])
        if ir._hook_basename(handler.get("command", "")) == AR
    ]


def _prompt(repo: Path, sid: str, *, enable_recall: bool | None = True):
    """``enable_recall=True`` sets MYCELIUM_ACTIVE_RECALL=1 for the hook; ``None``
    leaves it unset, so only the repository's choice file decides."""
    proc = _run_hook({"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(repo),
                      "prompt": PROMPT}, repo, enable_recall=enable_recall)
    assert proc.returncode == 0, proc.stderr
    return proc


# --- the opt-out persists ------------------------------------------------------------


def test_default_install_registers_the_hook_but_recall_is_off(repo: Path) -> None:
    """Init registers the hook (so turning recall on later needs no re-init) and
    records no choice; recall is then off until the repository or environment opts in."""
    ir.install_claude_hooks(repo)
    assert len(_recall_handlers(repo)) == 5
    assert not (repo / ".living" / "active-recall.json").exists()
    assert _prompt(repo, "s-default", enable_recall=None).stdout == ""
    assert not (repo / ".mycelium" / "sessions").exists()
    assert "L-1" in _prompt(repo, "s-env-on").stdout


def test_uninstall_records_an_opt_out_that_migrate_respects(repo: Path) -> None:
    ir.install_claude_hooks(repo)
    res = ar.uninstall_hooks(repo)
    assert res["removed"] == 5
    assert json.loads((repo / ".living" / "active-recall.json").read_text())["active_recall"] is False
    assert _recall_handlers(repo) == []
    # The next migrate (or a re-run of init) must not register them again.
    assert mig.topup_hooks(repo, dry_run=True) is False
    mig.topup_hooks(repo)
    ir.install_claude_hooks(repo)
    assert _recall_handlers(repo) == []
    # Every other Mycelium hook is still in place.
    others = {
        ir._hook_basename(h.get("command", ""))
        for groups in _settings(repo)["hooks"].values()
        for g in groups
        for h in g.get("hooks", [])
    }
    assert "mycelium-stop-check.sh" in others and "mycelium-health.sh" in others


def test_installer_removes_registrations_of_an_opted_out_repo(repo: Path) -> None:
    ir.install_claude_hooks(repo)
    (repo / ".living" / "active-recall.json").write_text('{"active_recall": false}\n', encoding="utf-8")
    assert mig.topup_hooks(repo, dry_run=True) is True
    assert mig.topup_hooks(repo) is True
    assert _recall_handlers(repo) == []


def test_hook_does_nothing_in_an_opted_out_repo(repo: Path) -> None:
    """Codex and Antigravity hooks ship with the plugin, so the hook itself must honour it."""
    (repo / ".living" / "active-recall.json").write_text('{"active_recall": false}\n', encoding="utf-8")
    (repo / ".mycelium").mkdir(exist_ok=True)
    sentinel = repo / ".mycelium" / ".pending-recovery"
    sentinel.write_text(json.dumps({"s-off": int(time.time())}) + "\n", encoding="utf-8")
    proc = _prompt(repo, "s-off")
    assert proc.stdout == ""
    for payload in (
        {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
         "tool_input": {"command": "python3 scripts/run.py"}, "error": "Exit code 1\nValueError: Input contains NaN weights"},
        {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "python3 scripts/run.py"},
         "tool_response": {"stdout": "ok\n", "stderr": "", "interrupted": False}},
        {"hook_event_name": "Stop", "stop_hook_active": False},
    ):
        p = _run_hook({"session_id": "s-off", "cwd": str(repo), **payload}, repo)
        assert p.returncode == 0 and p.stdout == ""
    assert not (repo / ".mycelium" / "sessions").exists()
    assert not (repo / ".mycelium" / "recall-ledger.json").exists()


def test_router_honours_the_opt_out_and_writes_nothing(repo: Path) -> None:
    """The Python router checks too (the shell check only saves starting it)."""
    (repo / ".living" / "active-recall.json").write_text('{"active_recall": false}\n', encoding="utf-8")
    (repo / ".mycelium").mkdir(exist_ok=True)
    sentinel = repo / ".mycelium" / ".pending-recovery"
    sentinel.write_text("{}\n", encoding="utf-8")
    res = ar.run_active_recall({"hook_event_name": "UserPromptSubmit", "session_id": "s-r",
                                "cwd": str(repo), "prompt": PROMPT})
    assert res["status"] == "disabled_by_repo" and res["hook_output"] is None
    assert sentinel.read_text(encoding="utf-8") == "{}\n"  # left to uninstall-hooks
    assert not (repo / ".mycelium" / "sessions").exists()


@pytest.mark.parametrize(
    ("content", "on"),
    [
        ('{"active_recall": true}\n', True),
        ('{"active_recall": false}\n', False),
        ("{broken", False),
        ('{"active_recall": "no"}\n', False),
    ],
)
def test_opt_out_file_contents(repo: Path, content: str, on: bool) -> None:
    (repo / ".living" / "active-recall.json").write_text(content, encoding="utf-8")
    assert ar.repo_opted_out(repo) is (not on)
    assert ir.active_recall_opted_out(repo) is (not on)
    assert ("L-1" in _prompt(repo, "s-c", enable_recall=None).stdout) is on


def test_install_hooks_opts_back_in(repo: Path) -> None:
    ir.install_claude_hooks(repo)
    ar.uninstall_hooks(repo)
    assert _prompt(repo, "s-a").stdout == ""
    res = ar.install_hooks(repo)
    assert len(res["registered"]) == 5
    assert json.loads((repo / ".living" / "active-recall.json").read_text())["active_recall"] is True
    assert "L-1" in _prompt(repo, "s-b", enable_recall=None).stdout
    ir.install_claude_hooks(repo)
    assert len(_recall_handlers(repo)) == 5


# --- bounded time --------------------------------------------------------------------


def test_every_active_recall_registration_has_a_timeout(repo: Path) -> None:
    ir.install_claude_hooks(repo)
    handlers = _recall_handlers(repo)
    assert len(handlers) == 5
    assert all(h.get("timeout") == ir.ACTIVE_RECALL_HOOK_TIMEOUT_SECONDS for _, h in handlers)
    assert 0 < ir.ACTIVE_RECALL_HOOK_TIMEOUT_SECONDS <= 30
    # Other hooks are unchanged.
    assert all(
        "timeout" not in h
        for groups in _settings(repo)["hooks"].values()
        for g in groups
        for h in g.get("hooks", [])
        if ir._hook_basename(h.get("command", "")) != AR
    )


def test_migrate_adds_the_timeout_to_existing_registrations_and_keeps_a_user_value(repo: Path) -> None:
    ir.install_claude_hooks(repo)
    data = _settings(repo)
    for groups in data["hooks"].values():
        for g in groups:
            for h in g.get("hooks", []):
                if ir._hook_basename(h.get("command", "")) == AR:
                    h.pop("timeout", None)  # as an older install wrote them
    (repo / ".claude" / "settings.local.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    assert mig.topup_hooks(repo, dry_run=True) is True
    assert mig.topup_hooks(repo) is True
    assert all(h.get("timeout") == ir.ACTIVE_RECALL_HOOK_TIMEOUT_SECONDS for _, h in _recall_handlers(repo))
    # A value the user set is kept.
    data = _settings(repo)
    for event, groups in data["hooks"].items():
        for g in groups:
            for h in g.get("hooks", []):
                if ir._hook_basename(h.get("command", "")) == AR and event == "Stop":
                    h["timeout"] = 45
    (repo / ".claude" / "settings.local.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    ir.install_claude_hooks(repo)
    assert [h["timeout"] for e, h in _recall_handlers(repo) if e == "Stop"] == [45]


def test_cli_install_hooks_sets_the_timeout(repo: Path) -> None:
    ar.install_hooks(repo)
    handlers = _recall_handlers(repo)
    assert len(handlers) == 5
    assert all(h.get("timeout") == ar.ACTIVE_RECALL_HOOK_TIMEOUT_SECONDS for _, h in handlers)
    assert ar.ACTIVE_RECALL_HOOK_TIMEOUT_SECONDS == ir.ACTIVE_RECALL_HOOK_TIMEOUT_SECONDS


def test_held_state_lock_fails_open_quickly(repo: Path) -> None:
    """With the session's state lock held by a stuck writer, the hook gives up in
    about two seconds (not the 30 s default) and still exits 0."""
    sid = "s-locked"
    assert "L-1" in _prompt(repo, sid).stdout  # creates the session state dir
    state_dir = repo / ".mycelium" / "sessions" / sid
    with durable_path_lock(state_dir / "active-recall.lock", root=repo):
        t0 = time.monotonic()
        proc = _run_hook({"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": str(repo),
                          "tool_name": "Bash", "tool_input": {"command": "python3 scripts/run.py"},
                          "error": "Exit code 1\nValueError: Input contains NaN weights"}, repo,
                         env_extra={"MYCELIUM_DURABLE_LOCK_TIMEOUT": "30"})
        elapsed = time.monotonic() - t0
    assert proc.returncode == 0
    assert elapsed < 10, elapsed
    assert not (repo / ".mycelium" / "last-recall-error.log").exists()
