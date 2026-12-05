from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HEALTH_HOOK = Path(__file__).resolve().parents[1] / "hooks" / "mycelium-health.sh"


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "README.md").write_text("init\n")
    (repo / ".gitignore").write_text(".mycelium/\n")
    living = repo / ".living"
    (living / "log").mkdir(parents=True)
    (living / "findings").mkdir(parents=True)
    for name in ("learnings", "decisions", "conventions"):
        (living / f"{name}.md").write_text(f"# {name.title()}\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "initial"], check=True)


def test_health_hook_stays_fast_with_many_logs_and_giant_untracked_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "large-project"
    repo.mkdir()
    _init_repo(repo)

    today = time.strftime("%Y-%m-%d")
    log_dir = repo / ".living" / "log"
    for idx in range(1, 250):
        log = log_dir / f"2026-11-01-{idx:03d}-large-project.md"
        log.write_text(f"---\nsession_id: 2026-11-01-{idx:03d}\n---\n\n### 10:00 — Work\n- Item {idx}\n")
    latest = log_dir / f"{today}-004-large-project.md"
    latest.write_text(
        f"---\nsession_id: {today}-004\nended: 2026-12-01T09:00:00-0500\n---\n\n"
        "### 09:00 — Earlier session\n- Verified fast startup\n"
    )

    dump_dir = repo / "bulk_outputs"
    dump_dir.mkdir()
    for idx in range(100):
        (dump_dir / f"artifact_{idx:03d}.dat").write_text(f"payload {idx}\n")

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "20")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "40")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()

    payload = json.dumps({"cwd": str(repo), "session_id": "scale-test-1", "source": "startup"})
    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(HEALTH_HOOK)],
        input=payload,
        text=True,
        capture_output=True,
        cwd=repo,
        timeout=15,
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 0, result.stderr
    assert elapsed < 10.0, f"mycelium-health.sh took {elapsed:.2f}s"

    emitted = json.loads(result.stdout)
    context = emitted["hookSpecificOutput"]["additionalContext"]
    assert "251 session logs" in context
    assert f"Last session ({today}):" in context
    assert f"Resuming from: {today}-004-large-project.md" in context

    # Next session log number must advance past today's 004 -> 005
    assert (log_dir / f"{today}-005-large-project.md").is_file()

    # Locks must be released cleanly before exit
    assert not (repo / ".mycelium" / "mycelium-stop.lock").exists()
    run_dirs = list((repo / ".mycelium" / "run").glob("*/scale-test-1"))
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    assert not (run_dir / "mycelium-session.lock").exists()

    baseline = json.loads((run_dir / "session-file-baseline.json").read_text())
    assert baseline["schema_version"] == 3
    assert "bulk_outputs/" in baseline["overflow_dirs"]
    assert not any(p.startswith("bulk_outputs/") for p in baseline["files"])
