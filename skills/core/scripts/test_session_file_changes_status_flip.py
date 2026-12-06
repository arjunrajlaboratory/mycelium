"""A git status change alone is not a change to a file.

A live Codex session ended a turn with `.living/` notes and README.md modified
but uncommitted, so the carried baseline recorded them as ` M`. The tester
committed them between turns. Their bytes were the same, but the next Stop
listed all three as changed because their status no longer matched. Files
whose status flipped (committed, staged, added) are compared by content.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from session_file_changes import build_snapshot, collect_changes  # noqa: E402

pytestmark = pytest.mark.platform


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "README.md").write_text("initial\n")
    (tmp_path / "old.txt").write_text("tracked\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "initial")
    (tmp_path / "README.md").write_text("edited before the baseline\n")
    return tmp_path


def _collect(repo: Path, baseline: dict) -> list[str]:
    # A start a second back, as Stop passes: commits after it are this session's.
    return collect_changes(repo, baseline, start_ts=int(time.time()) - 1)


def test_committing_a_dirty_file_without_changing_it_is_no_change(tmp_path):
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    _git(repo, "commit", "-q", "-am", "commit between turns")
    assert _collect(repo, baseline) == []


def test_staging_a_dirty_file_is_no_change(tmp_path):
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    _git(repo, "add", "README.md")
    assert _collect(repo, baseline) == []


def test_adding_and_committing_an_untracked_file_is_no_change(tmp_path):
    repo = _repo(tmp_path)
    (repo / "notes.txt").write_text("untracked before the baseline\n")
    baseline = build_snapshot(repo)
    _git(repo, "add", "notes.txt")
    assert _collect(repo, baseline) == []
    _git(repo, "commit", "-q", "-m", "add notes")
    assert _collect(repo, baseline) == []


def test_committing_a_recorded_deletion_is_no_change(tmp_path):
    repo = _repo(tmp_path)
    (repo / "old.txt").unlink()
    baseline = build_snapshot(repo)
    _git(repo, "commit", "-q", "-am", "commit the deletion")
    assert _collect(repo, baseline) == []


def test_a_commit_that_also_changes_the_file_is_a_change(tmp_path):
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    (repo / "README.md").write_text("edited again during the session\n")
    _git(repo, "commit", "-q", "-am", "edit and commit")
    assert _collect(repo, baseline) == ["README.md"]


def test_staging_then_editing_is_a_change(tmp_path):
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    _git(repo, "add", "README.md")
    (repo / "README.md").write_text("edited after staging\n")
    assert _collect(repo, baseline) == ["README.md"]


def test_stashing_a_dirty_file_changes_its_content(tmp_path):
    """A stash puts the committed bytes back: that is a content change."""
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    _git(repo, "stash", "-q")
    assert _collect(repo, baseline) == ["README.md"]


def test_committing_a_file_clean_at_the_baseline_is_still_a_change(tmp_path):
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    (repo / "old.txt").write_text("changed in the session\n")
    _git(repo, "commit", "-q", "-am", "session work")
    assert _collect(repo, baseline) == ["old.txt"]


def test_an_executable_bit_with_the_same_bytes_is_a_change(tmp_path):
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    (repo / "README.md").chmod(0o755)
    _git(repo, "add", "README.md")
    assert _collect(repo, baseline) == ["README.md"]
    _git(repo, "commit", "-q", "-m", "make it executable")
    assert _collect(repo, baseline) == ["README.md"]


def test_status_flip_reads_are_charged_to_the_budget(tmp_path, monkeypatch):
    """Past the Stop content budget a status flip is not proven unchanged, so
    the file counts as changed rather than being read anyway."""
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    _git(repo, "commit", "-q", "-am", "commit between turns")
    monkeypatch.setenv("MYCELIUM_COLLECT_CONTENT_BUDGET_BYTES", "0")
    reads = _count_reads(monkeypatch)
    assert _collect(repo, baseline) == ["README.md"]
    assert reads == []


def test_a_committed_flip_is_read_once(tmp_path, monkeypatch):
    """The worktree comparison and the commit history share one decision."""
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    _git(repo, "commit", "-q", "-am", "commit between turns")
    reads = _count_reads(monkeypatch)
    assert _collect(repo, baseline) == []
    assert reads.count("README.md") == 1


def _count_reads(monkeypatch) -> list[str]:
    import session_file_changes as module

    reads: list[str] = []
    original = module._content_fingerprint

    def counting(path, *args, **kwargs):
        reads.append(Path(path).name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module, "_content_fingerprint", counting)
    return reads
