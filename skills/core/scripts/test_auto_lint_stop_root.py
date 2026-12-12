#!/usr/bin/env python3
"""Stop finds the auto-lint records the edit hook wrote for the session's directory.

The edit hook keeps its state under `<root>/.mycelium/`, where `<root>` is the nearest
`.living/` above the payload `cwd`, whatever `MYCELIUM_STATE_DIR` says. Stop used to look
in the lifecycle state directory (`MYCELIUM_STATE_DIR` when set) of the Git root, so it
missed both a state override and a subproject with its own `.living/`, and those findings
never got a Stop outcome.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
_HOOKS_DIR = _SCRIPT_DIR.parent / "hooks"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint as al  # noqa: E402

SID = "sess-stop-root"
FLAGGED = "import pandas as pd\ndf = pd.merge(a, b)\n"

_FAKE_SCILINTR = """#!/bin/sh
grep -n 'pd.merge(a, b)$' "$1" | while IFS=: read n rest; do
  echo "$1:$n:5: [unchecked-merge] merge without validate"
done
grep -q 'pd.merge(a, b)$' "$1" && exit 1
exit 0
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _living(root: Path, *, lint: bool) -> None:
    (root / ".living").mkdir(parents=True)
    (root / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    if lint:
        (root / ".living" / "linters.json").write_text(
            json.dumps({"linters": {"scilintr": True}}) + "\n", encoding="utf-8"
        )


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    return repo


def _hook_env(tmp_path: Path, linter: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for var in (
        "MYCELIUM_STATE_DIR",
        "MYCELIUM_SHARED_STATE_DIR",
        "STATE_DIR",
        "MYCELIUM_HOOK_HOST",
        "MYCELIUM_KNOWLEDGE_DIR",
    ):
        env.pop(var, None)
    env["HOME"] = str(tmp_path / "_home")
    Path(env["HOME"]).mkdir(exist_ok=True)
    env["MYCELIUM_AUTO_LINT"] = "1"
    env["MYCELIUM_HARDENING_QUEUE"] = "0"
    env["MYCELIUM_ACTIVE_RECALL"] = "0"
    env["MYCELIUM_SCILINTR_BIN"] = str(linter)
    env.update(extra or {})
    return env


def _linter(tmp_path: Path) -> Path:
    fake = tmp_path / "fake_scilintr"
    fake.write_text(_FAKE_SCILINTR, encoding="utf-8")
    fake.chmod(0o755)
    return fake


def _edit_then_stop(
    cwd: Path, script: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> subprocess.CompletedProcess[str]:
    """An edit the hook flags, then a session start and a Stop from the same `cwd`."""
    for k in ("MYCELIUM_AUTO_LINT", "MYCELIUM_SCILINTR_BIN"):
        monkeypatch.setenv(k, env[k])
    script.write_text(FLAGGED, encoding="utf-8")
    res = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "cwd": str(cwd),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        }
    )
    assert res["status"] == "flagged", res
    subprocess.run(
        [str(_HOOKS_DIR / "mycelium-health.sh")],
        input=json.dumps({"session_id": SID, "cwd": str(cwd), "source": "startup"}),
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd),
        check=True,
    )
    return subprocess.run(
        [str(_HOOKS_DIR / "mycelium-stop-check.sh")],
        input=json.dumps({"session_id": SID, "cwd": str(cwd), "stop_hook_active": False}),
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd),
        check=False,
    )


def _stop_rows(root: Path) -> list[dict]:
    p = root / ".mycelium" / "sessions" / SID / "auto-lint-events.jsonl"
    rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    return [r for r in rows if r["event"] == "unresolved_at_stop"]


def test_stop_finds_the_edit_records_under_a_state_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _living(repo, lint=True)
    script = repo / "analysis.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    # The lifecycle's state moves to another directory inside the repository.
    override = repo / ".lifecycle-state"
    override.mkdir()
    (repo / ".gitignore").write_text(".mycelium/\n.lifecycle-state/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    env = _hook_env(tmp_path, _linter(tmp_path), {"MYCELIUM_STATE_DIR": str(override)})

    proc = _edit_then_stop(repo, script, env, monkeypatch)
    assert proc.returncode == 0, proc.stderr
    assert '"block"' not in proc.stdout, proc.stdout
    assert "MYCELIUM AUTO-LINT SUMMARY:" in proc.stdout, (proc.stdout, proc.stderr)
    assert [r["line"] for r in _stop_rows(repo)] == [2]


def test_stop_finds_the_edit_records_of_a_subproject_with_its_own_living(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _living(repo, lint=False)
    sub = repo / "sub"
    sub.mkdir()
    _living(sub, lint=True)
    script = sub / "analysis.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    env = _hook_env(tmp_path, _linter(tmp_path))

    proc = _edit_then_stop(sub, script, env, monkeypatch)
    assert proc.returncode == 0, proc.stderr
    assert '"block"' not in proc.stdout, proc.stdout
    assert "MYCELIUM AUTO-LINT SUMMARY:" in proc.stdout, (proc.stdout, proc.stderr)
    assert [r["line"] for r in _stop_rows(sub)] == [2]
    assert not (repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json").exists()


def test_stop_summary_cli_resolves_the_root_from_cwd_as_the_edit_hook_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI is given the Git root and the session `cwd`, and reads the subproject's state."""
    repo = _repo(tmp_path)
    _living(repo, lint=False)
    sub = repo / "sub"
    (sub / "deep").mkdir(parents=True)
    _living(sub, lint=True)
    script = sub / "analysis.py"
    script.write_text("import pandas as pd\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    env = _hook_env(tmp_path, _linter(tmp_path))
    for k in ("MYCELIUM_AUTO_LINT", "MYCELIUM_SCILINTR_BIN"):
        monkeypatch.setenv(k, env[k])
    script.write_text(FLAGGED, encoding="utf-8")
    al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "cwd": str(sub / "deep"),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        }
    )
    proc = subprocess.run(
        [
            sys.executable, "-I", str(_SCRIPT_DIR / "auto_lint.py"), "stop-summary",
            "--repo", str(repo), "--cwd", str(sub / "deep"), "--session-id", SID, "--json",
        ],
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    assert json.loads(proc.stdout)["unresolved_count"] == 1
    assert [r["line"] for r in _stop_rows(sub)] == [2]
