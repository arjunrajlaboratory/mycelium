"""Hook context reaches the agent with real line breaks.

SessionStart and post-action build their directives in shell with
backslash-n joins, which once became newlines because the text was pasted
into a JSON string unescaped. Since the context is JSON-encoded properly,
those joins arrived as literal backslash-n text: a live Codex session saw 9
of them in one SessionStart context, and the post-action protocol was full
of them. The decoded context must hold newlines, not the two characters.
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
HOSTS = ["claude", "codex", "antigravity-cli"]
LITERAL = "\\n"


def _sid(host: str) -> str:
    if host.startswith("antigravity"):
        return "baf6d6f0-a6dc-4e26-adbc-3af2db710eb5-turn-0"
    return "newlines"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    (living / "log").mkdir(parents=True)
    (living / "learnings.md").write_text("# Learnings\n\n### [2026-11-30] Read n_umi\n- **Rule:** x\n")
    (living / "decisions.md").write_text("# Decisions\n")
    (living / "conventions.md").write_text("# Conventions\n")
    (living / "log" / "LOG_REGISTRY.md").write_text(
        "# Log Registry\n\n| Date | Session ID | Project |\n|---|---|---|\n"
        "| 2026-11-30 | s-1 | repo |\n| 2026-12-01 | s-2 | repo |\n")
    qc = repo / "analysis" / "qc"
    qc.mkdir(parents=True)
    (qc / "mito_qc.py").write_text("print('mito ok')\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(host: str, name: str, repo: Path, payload: dict, home: Path) -> dict:
    env = os.environ.copy()
    env.update({"MYCELIUM_HOOK_HOST": host, "HOME": str(home),
                "MYCELIUM_GLOBAL_KNOWLEDGE_DIR": str(home / "knowledge")})
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _texts(out: dict) -> list[str]:
    spec = out.get("hookSpecificOutput", {})
    return [t for t in (spec.get("additionalContext"), out.get("systemMessage")) if t]


@pytest.mark.parametrize("host", HOSTS)
def test_session_start_and_post_action_context_has_real_newlines(tmp_path, host):
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    sid = _sid(host)
    start = _hook(host, "mycelium-health.sh", repo,
                  {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"},
                  home)
    texts = _texts(start)
    assert texts, start
    for text in texts:
        assert LITERAL not in text, text
        assert "\n\n" in text

    command = f"{shlex.quote(sys.executable)} analysis/qc/mito_qc.py"
    subprocess.run(command, shell=True, cwd=repo, check=True, capture_output=True)
    post = _hook(host, "mycelium-post-action.sh", repo,
                 {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                  "tool_use_id": "call-1", "tool_input": {"command": command},
                  "tool_response": {"exit_code": 0}}, home)
    (context,) = _texts(post)
    assert "MYCELIUM POST-ACTION PROTOCOL" in context
    assert LITERAL not in context, context
    assert "\n\nWhere entries go:\n- " in context


def test_data_with_a_backslash_n_is_kept_verbatim(tmp_path):
    """Only the hook's own joins become newlines: a handoff that mentions
    `\\n` (a printf format, a Windows path) is shown as written."""
    repo = _repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    sid = "verbatim"
    _hook("claude", "mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"}, home)
    handoff = repo / ".mycelium" / "last-session.md"
    handoff.write_text(
        "## What was worked on\n- Wrote C:\\new\\data with printf '%s\\n'.\n\n"
        "## Key decisions made\n- None.\n### Locked decisions\n- None.\n\n"
        "## Blockers & surprises\n- None.\n### Dead ends — do not redo\n- None.\n\n"
        "## Current state\n- QC runs.\n\n## Next steps\n- None.\n")
    out = _hook("claude", "mycelium-health.sh", repo,
                {"source": "startup", "session_id": f"{sid}-2", "hook_event_name": "SessionStart"},
                home)
    joined = "\n".join(_texts(out))
    assert "Wrote C:\\new\\data with printf '%s\\n'." in joined, joined
