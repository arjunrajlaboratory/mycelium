"""Tests for SessionStart additionalContext size capping in mycelium-health.sh."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
HEALTH_HOOK = PLUGIN_ROOT / "skills" / "core" / "hooks" / "mycelium-health.sh"


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".living" / "log").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "findings").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def _run_health(repo: Path, env_extra: dict[str, str] | None = None) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    payload = json.dumps({"cwd": str(repo), "source": "startup", "session_id": "test-cap-1"})
    proc = subprocess.run(
        ["bash", str(HEALTH_HOOK)],
        input=payload,
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    return json.loads(proc.stdout)


def test_small_repo_session_start_is_uncut(tmp_path: Path) -> None:
    repo = tmp_path / "small-repo"
    _init_git_repo(repo)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-01] Small entry\n- **Tags:** alpha\nBody text.\n",
        encoding="utf-8",
    )
    out = _run_health(repo)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM SUMMARY" in ctx
    assert "KNOWLEDGE MAP" in ctx
    assert "[trimmed" not in ctx
    assert len(ctx) <= 6000


def test_oversized_repo_session_start_is_capped_and_keeps_map(tmp_path: Path) -> None:
    meta = tmp_path / "meta"
    (meta / ".living" / "findings").mkdir(parents=True)
    # Create a ~30 KB parent findings INDEX.md like parent/.living/findings/INDEX.md
    big_findings = "# Cross-Project Findings Index\n\n" + "\n".join(
        f"- [Finding {i}](topic-{i}.md): Detailed summary of finding {i} across experiments."
        for i in range(400)
    )
    (meta / ".living" / "findings" / "INDEX.md").write_text(big_findings, encoding="utf-8")

    repo = meta / "subproject"
    _init_git_repo(repo)

    # Create 180 learnings with varied tags so generate_index produces a huge KNOWLEDGE SUMMARY
    entries = ["# Learnings\n"]
    for i in range(180):
        entries.append(
            f"### [2026-11-{(i % 28) + 1:02d}] Learning number {i} about pipeline stage {i}\n"
            f"- **Tags:** topic-{i % 40}, stage-{i % 25}\n"
            f"Details for entry {i}.\n"
        )
    (repo / ".living" / "learnings.md").write_text("\n".join(entries), encoding="utf-8")

    out = _run_health(repo)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= 6000
    assert "MYCELIUM SUMMARY" in ctx
    assert "KNOWLEDGE MAP" in ctx
    assert "[trimmed" in ctx


def test_custom_budget_env_var_respected(tmp_path: Path) -> None:
    repo = tmp_path / "budget-repo"
    _init_git_repo(repo)
    entries = ["# Learnings\n"] + [
        f"### [2026-11-01] Entry {i}\n- **Tags:** tag-{i % 20}\nBody {i}.\n"
        for i in range(60)
    ]
    (repo / ".living" / "learnings.md").write_text("\n".join(entries), encoding="utf-8")

    out = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "2500"})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= 2500
    assert "MYCELIUM SUMMARY" in ctx


def test_over_cap_session_log_keeps_only_the_newest_two_rows(tmp_path: Path) -> None:
    repo = tmp_path / "log-repo"
    _init_git_repo(repo)
    slug = "log-repo"
    header = (
        "# Session Log Registry\n\n"
        "| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |\n"
        "|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|\n"
    )
    rows = [
        f"| 2026-11-0{i} | 2026-11-0{i}-001 | {slug} | main | 1h | 3 | "
        f"ROW-{i} " + "summary text " * 40 + f"| out-{i} | done | tag | log-{i}.md |"
        for i in range(1, 6)
    ]
    (repo / ".living" / "log" / "LOG_REGISTRY.md").write_text(
        header + "\n".join(rows) + "\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "registry"], cwd=repo, check=True)

    full = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": "0"})
    full_ctx = full["hookSpecificOutput"]["additionalContext"]
    assert all(f"ROW-{i} " in full_ctx for i in range(1, 6))
    # The hook shows the newest five registry rows; cut just under the full size
    # so the older rows must go and the remaining text still fits.
    cap = len(full_ctx) - 50

    out = _run_health(repo, {"MYCELIUM_SESSION_START_MAX_CHARS": str(cap)})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert len(ctx) <= cap
    assert "older rows omitted; full logs: .living/log/" in ctx
    assert "ROW-4 " in ctx and "ROW-5 " in ctx
    assert not any(f"ROW-{i} " in ctx for i in range(1, 4))
