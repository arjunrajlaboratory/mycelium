"""SessionStart does the knowledge store's deterministic maintenance itself.

It used to tell the agent to "Dispatch a background capable subagent
(max_turns: 15)" for the daily knowledge audit and for the cross-project
transfer, "silently alongside your current task", and to create a missing
store "silently as a background task". The deterministic parts (creating the
store, finding promotion candidates by exact title, staleness, INDEX counts,
the stamp) now run in code; the agent gets a short notice of what is due and
the command that does it, and decides whether and when it fits.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HEALTH = HERE.parent / "hooks" / "mycelium-health.sh"
AUDIT = HERE / "knowledge_audit.py"
DELEGATION = ("Dispatch", "subagent", "silently", "max_turns", "background", "Do not block")
TODAY = date.today()


def _days_ago(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".mycelium" / "knowledge").mkdir(parents=True)
    return home


def _store(home: Path) -> Path:
    return home / ".mycelium" / "knowledge"


def _stamp(home: Path, age_hours: int) -> Path:
    stamp = _store(home) / ".last-audit"
    stamp.write_text(f"{int(time.time()) - age_hours * 3600} daily-audit\n")
    return stamp


def _repo(root: Path, learnings: str = "# Learnings\n") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    living = root / ".living"
    living.mkdir(exist_ok=True)
    (living / "learnings.md").write_text(learnings)
    for name in ("decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n")
    return root


def _learning(day: str, title: str) -> str:
    return f"\n### [{day}] {title}\n\n**Category**: gotcha\n\n**Rule**: something\n"


def _health(repo: Path, home: Path, host: str = "claude", **env_extra: str) -> tuple[str, dict]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env.update(HOME=str(home), MYCELIUM_HOOK_HOST=host, **env_extra)
    res = subprocess.run(
        ["bash", str(HEALTH)], cwd=repo, env=env, text=True, capture_output=True, timeout=60,
        input=json.dumps({"cwd": str(repo), "source": "startup", "session_id": f"s-{time.time_ns()}",
                          "hook_event_name": "SessionStart"}),
    )
    assert res.returncode == 0, res.stderr
    emitted = json.loads(res.stdout) if res.stdout.strip() else {}
    out = emitted.get("hookSpecificOutput", emitted)
    return out.get("additionalContext", ""), emitted


def _stamp_is_fresh(stamp: Path) -> bool:
    first = stamp.read_text().split("\n")[0].split()
    return len(first) == 2 and first[1] == "daily-audit" and abs(int(first[0]) - time.time()) < 120


def test_due_audit_runs_in_code_and_lists_unpromoted_recent_titles(tmp_path, home):
    stamp = _stamp(home, 48)
    (_store(home) / "python-patterns.md").write_text(
        "# Python Patterns\n\n### [2026-01-02] Already promoted lesson\n\n**What:** x\n"
        f"**Last validated:** {_days_ago(3)}\n"
    )
    repo = _repo(tmp_path / "repo", "# Learnings\n"
                 + _learning(_days_ago(2), "Pandas merge drops NaN keys")
                 + _learning(_days_ago(1), "Already promoted lesson")
                 + _learning(_days_ago(40), "An old lesson outside the window")
                 + "\n```markdown\n### [" + _days_ago(1) + "] Fenced example heading\n```\n")
    _repo(repo / "sub", "# Learnings\n" + _learning(_days_ago(0), "Subproject lesson"))

    context, _ = _health(repo, home)

    assert _stamp_is_fresh(stamp)
    audit = context[context.index("KNOWLEDGE AUDIT:"):].split("\n\n")[0]
    assert "2 learnings" in audit
    assert '"Pandas merge drops NaN keys" (.living/learnings.md)' in audit
    assert '"Subproject lesson" (sub/.living/learnings.md)' in audit
    for absent in ("Already promoted lesson", "An old lesson", "Fenced example heading"):
        assert absent not in audit
    assert "/mycelium:core" in audit and "crystallize" in audit
    assert "optional" in audit
    for word in DELEGATION:
        assert word not in audit, word

    # Not due again the same day.
    context, _ = _health(repo, home)
    assert "KNOWLEDGE AUDIT" not in context


def test_due_audit_with_nothing_to_review_says_nothing_but_stamps(tmp_path, home):
    stamp = _stamp(home, 30)
    repo = _repo(tmp_path / "repo")
    context, _ = _health(repo, home)
    assert "KNOWLEDGE AUDIT" not in context
    assert _stamp_is_fresh(stamp)


@pytest.mark.parametrize("content", ["garbage\n", "", None])
def test_unreadable_or_future_stamp_is_repaired_by_the_audit(tmp_path, home, content):
    stamp = _store(home) / ".last-audit"
    if content is None:
        stamp.write_text(f"{int(time.time()) + 30 * 86400} daily-audit\n")
    else:
        stamp.write_text(content)
    _health(_repo(tmp_path / "repo"), home)
    assert _stamp_is_fresh(stamp)


def test_recent_stamp_leaves_the_store_alone(tmp_path, home):
    stamp = _stamp(home, 1)
    before = stamp.read_text()
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "Fresh lesson"))
    context, _ = _health(repo, home)
    assert "KNOWLEDGE AUDIT" not in context
    assert stamp.read_text() == before


def test_stale_global_entries_are_counted(tmp_path, home):
    _stamp(home, 48)
    (_store(home) / "debugging-patterns.md").write_text(
        "# Debugging\n\n"
        f"### [2025-01-01] Old check\n\n**What:** x\n**Status:** active\n**Last validated:** {_days_ago(200)}\n\n"
        f"### [2025-01-02] Closed check\n\n**What:** y\n**Status:** rejected\n**Last validated:** {_days_ago(200)}\n\n"
        f"### [2025-01-03] Fresh check\n\n**What:** z\n**Last validated:** {_days_ago(5)}\n"
    )
    context, _ = _health(_repo(tmp_path / "repo"), home)
    assert "KNOWLEDGE AUDIT: 1 global knowledge entry was last validated over 90 days ago" in context


def test_store_index_counts_are_rewritten_in_place(tmp_path, home):
    _stamp(home, 48)
    (_store(home) / "python-patterns.md").write_text(
        "# P\n\n### [2026-01-01] One\n\n**What:** a\n\n### [2026-01-02] Two\n\n**What:** b\n")
    index = _store(home) / "INDEX.md"
    index.write_text("# My knowledge index\n\nkeep this note\n")
    _health(_repo(tmp_path / "repo"), home)
    text = index.read_text()
    assert "keep this note" in text
    assert "| python-patterns | 2 |" in text
    # Rerun rewrites the block, not a second copy.
    _stamp(home, 48)
    _health(_repo(tmp_path / "repo"), home)
    assert index.read_text().count("BEGIN DOMAIN COUNTS") == 1


def test_store_without_index_gets_none(tmp_path, home):
    _stamp(home, 48)
    _health(_repo(tmp_path / "repo"), home)
    assert not (_store(home) / "INDEX.md").exists()


def test_missing_store_is_created_without_touching_memory_files(tmp_path):
    home = tmp_path / "home"
    memory = home / ".claude" / "projects" / "p" / "memory" / "MEMORY.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("# Memory\n")
    context, _ = _health(_repo(tmp_path / "repo"), home)
    store = home / ".mycelium" / "knowledge"
    assert (store / "python-patterns.md").is_file()
    assert (store / ".last-audit").is_file()
    assert memory.read_text() == "# Memory\n"
    assert "KNOWLEDGE STORE CREATED" in context
    for word in DELEGATION:
        assert word not in context.split("KNOWLEDGE STORE CREATED")[1].split("\n\n")[0], word


def test_store_override_is_respected(tmp_path, home):
    custom = tmp_path / "custom-store"
    context, _ = _health(_repo(tmp_path / "repo"), home, MYCELIUM_KNOWLEDGE_DIR=str(custom))
    assert (custom / "python-patterns.md").is_file()
    assert str(custom) in context


@pytest.mark.parametrize(("host", "command"), [("claude", "/mycelium:transfer"),
                                                ("codex", "$mycelium:transfer")])
def test_due_transfer_is_a_notice_with_its_command(tmp_path, home, host, command):
    _stamp(home, 1)
    meta = _repo(tmp_path / "meta")
    _repo(meta / "a")
    _repo(meta / "b")
    context, _ = _health(meta, home, host)
    line = context[context.index("KNOWLEDGE TRANSFER DUE (never run)"):].split("\n\n")[0]
    assert command in line
    assert "optional" in line
    for word in DELEGATION:
        assert word not in line, word


def test_audit_script_failure_keeps_the_audit_due(tmp_path, home):
    stamp = _stamp(home, 48)
    before = stamp.read_text()
    # A domain file the parser cannot open as a directory listing entry is
    # skipped, but an unreadable store directory fails the audit.
    store = _store(home)
    store.chmod(0o300)
    try:
        if os.access(store, os.R_OK):
            pytest.skip("running as a user that can read a mode-300 directory")
        context, _ = _health(_repo(tmp_path / "repo"), home)
    finally:
        store.chmod(0o755)
    assert "KNOWLEDGE AUDIT FAILED (48h since last)" in context
    assert stamp.read_text() == before


def test_audit_scan_stays_fast_on_a_large_tree(tmp_path, home):
    _stamp(home, 48)
    big = "# Learnings\n" + "".join(_learning(_days_ago(400), f"Old lesson {i}") for i in range(20000))
    repo = _repo(tmp_path / "repo", big + _learning(_days_ago(0), "The newest lesson"))
    for i in range(150):
        _repo(repo / f"sub{i:03d}", "# Learnings\n" + _learning(_days_ago(400), f"Sub lesson {i}"))
    data = repo / "data" / "raw"
    data.mkdir(parents=True)
    for i in range(3000):
        (data / f"f{i:05d}.csv").write_text("x\n")
    started = time.monotonic()
    context, _ = _health(repo, home)
    elapsed = time.monotonic() - started
    assert '"The newest lesson"' in context
    assert elapsed < 10.0, elapsed


def test_audit_script_cli_prints_nothing_when_store_has_every_title(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    (store / "data-formats.md").write_text(
        f"# D\n\n### [2026-01-01] Same title\n\n**What:** a\n**Last validated:** {_days_ago(1)}\n")
    repo = _repo(tmp_path / "repo", "# Learnings\n" + _learning(_days_ago(0), "Same title"))
    res = subprocess.run([sys.executable, str(AUDIT), "--knowledge-dir", str(store),
                          "--scan-root", str(repo)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout == ""
    assert _stamp_is_fresh(store / ".last-audit")
