from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from session_file_changes import SCHEMA_VERSION, build_snapshot, collect_changes
import pytest

pytestmark = pytest.mark.platform


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "README.md").write_text("initial\n")
    _git(tmp_path, "add", "README.md")
    _git(tmp_path, "commit", "-q", "-m", "initial")
    return tmp_path


def test_preexisting_dirty_and_untracked_files_are_not_session_changes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("dirty before session\n")
    (repo / "preexisting.txt").write_text("old untracked work\n")
    baseline = build_snapshot(repo)

    (repo / "new.txt").write_text("created during session\n")

    assert collect_changes(repo, baseline) == ["new.txt"]


def test_worktree_content_fingerprint_uses_current_snapshot_schema(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "preexisting.txt").write_text("content\n")

    baseline = build_snapshot(repo)

    # Schema 3 bounds content reads; a small tree is still fully fingerprinted.
    assert baseline["schema_version"] == SCHEMA_VERSION == 3
    assert isinstance(baseline["snapshot_started_ns"], int)
    stat = baseline["files"]["preexisting.txt"]["stat"]
    assert stat["content"]["sha256"]
    assert isinstance(stat["ctime_ns"], int) and isinstance(stat["ino"], int)


def test_changes_to_preexisting_dirty_files_are_detected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    dirty = repo / "README.md"
    dirty.write_text("dirty before session\n")
    baseline = build_snapshot(repo)

    dirty.write_text("changed again during session with a different size\n")

    assert collect_changes(repo, baseline) == ["README.md"]


def test_same_size_dirty_change_is_detected_when_mtime_is_restored(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    dirty = repo / "README.md"
    dirty.write_text("dirty-before\n")
    baseline = build_snapshot(repo)
    original_times = dirty.stat().st_atime_ns, dirty.stat().st_mtime_ns

    dirty.write_text("dirty-after!\n")
    os.utime(dirty, ns=original_times)

    assert collect_changes(repo, baseline) == ["README.md"]


def test_same_size_untracked_change_is_detected_when_mtime_is_restored(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    untracked = repo / "preexisting.txt"
    untracked.write_text("before\n")
    baseline = build_snapshot(repo)
    original_times = untracked.stat().st_atime_ns, untracked.stat().st_mtime_ns

    untracked.write_text("after!\n")
    os.utime(untracked, ns=original_times)

    assert collect_changes(repo, baseline) == ["preexisting.txt"]


def test_deleting_a_preexisting_untracked_file_is_detected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    old = repo / "preexisting.txt"
    old.write_text("old untracked work\n")
    baseline = build_snapshot(repo)

    old.unlink()

    assert collect_changes(repo, baseline) == ["preexisting.txt"]


def test_committed_files_since_snapshot_are_detected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    session_start = int(time.time()) - 1

    (repo / "README.md").write_text("committed during session\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "session change")

    assert collect_changes(repo, baseline, start_ts=session_start) == ["README.md"]


def test_switching_to_preexisting_branch_does_not_report_history(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    original_branch = subprocess.check_output(
        ["git", "-C", str(repo), "branch", "--show-current"], text=True
    ).strip()
    _git(repo, "switch", "-q", "-c", "existing-feature")
    (repo / "feature.txt").write_text("pre-existing branch work\n")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-q", "-m", "pre-existing feature")
    _git(repo, "switch", "-q", original_branch)
    baseline = build_snapshot(repo)

    session_start = int(time.time()) + 1
    _git(repo, "switch", "-q", "existing-feature")

    assert collect_changes(repo, baseline, start_ts=session_start) == []


def test_amending_old_commit_reports_only_tree_delta(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "old.txt").write_text("pre-session content\n")
    _git(repo, "add", "old.txt")
    _git(repo, "commit", "-q", "-m", "pre-session commit")
    baseline = build_snapshot(repo)
    session_start = int(time.time()) - 1

    (repo / "new.txt").write_text("added during session\n")
    _git(repo, "add", "new.txt")
    _git(repo, "commit", "-q", "--amend", "--no-edit")

    assert collect_changes(repo, baseline, start_ts=session_start) == ["new.txt"]


def test_session_commit_restoring_baseline_content_is_detected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    config = repo / "config.txt"
    original_branch = subprocess.check_output(
        ["git", "-C", str(repo), "branch", "--show-current"], text=True
    ).strip()
    _git(repo, "switch", "-q", "-c", "existing-feature")
    config.write_text("feature value\n")
    _git(repo, "add", "config.txt")
    _git(repo, "commit", "-q", "-m", "pre-existing feature config")
    _git(repo, "switch", "-q", original_branch)
    config.write_text("baseline\n")
    _git(repo, "add", "config.txt")
    _git(repo, "commit", "-q", "-m", "baseline config")
    baseline = build_snapshot(repo)

    # Reflog position, not timestamp separation, defines the session boundary.
    session_start = int(time.time())
    _git(repo, "switch", "-q", "existing-feature")
    config.write_text("baseline\n")
    _git(repo, "add", "config.txt")
    _git(repo, "commit", "-q", "-m", "align config with baseline")

    assert collect_changes(repo, baseline, start_ts=session_start) == ["config.txt"]


def test_temporary_branch_commit_is_retained_after_returning_to_baseline(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    original_branch = subprocess.check_output(
        ["git", "-C", str(repo), "branch", "--show-current"], text=True
    ).strip()
    baseline = build_snapshot(repo)
    session_start = int(time.time()) - 1

    _git(repo, "switch", "-q", "-c", "temporary-work")
    (repo / "temporary.txt").write_text("committed during session\n")
    _git(repo, "add", "temporary.txt")
    _git(repo, "commit", "-q", "-m", "temporary session work")
    _git(repo, "switch", "-q", original_branch)

    assert collect_changes(repo, baseline, start_ts=session_start) == [
        "temporary.txt"
    ]


def test_rebase_pick_is_recorded_as_session_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    original_branch = subprocess.check_output(
        ["git", "-C", str(repo), "branch", "--show-current"], text=True
    ).strip()
    _git(repo, "switch", "-q", "-c", "feature")
    (repo / "feature.txt").write_text("feature work\n")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-q", "-m", "feature commit")
    _git(repo, "switch", "-q", original_branch)
    (repo / "main.txt").write_text("new base\n")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-q", "-m", "advance base")
    _git(repo, "switch", "-q", "feature")
    baseline = build_snapshot(repo)
    session_start = int(time.time()) - 1

    _git(repo, "rebase", original_branch)

    assert collect_changes(repo, baseline, start_ts=session_start) == ["feature.txt"]


def test_rewritten_history_falls_back_when_head_reflog_is_disabled(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "core.logAllRefUpdates", "false")
    (tmp_path / "old.txt").write_text("pre-session content\n")
    _git(tmp_path, "add", "old.txt")
    _git(tmp_path, "commit", "-q", "-m", "pre-session commit")
    baseline = build_snapshot(tmp_path)
    session_start = int(time.time()) - 1

    assert baseline["head_reflog_entries"] is None
    (tmp_path / "new.txt").write_text("added during session\n")
    _git(tmp_path, "add", "new.txt")
    _git(tmp_path, "commit", "-q", "--amend", "--no-edit")

    assert collect_changes(tmp_path, baseline, start_ts=session_start) == ["new.txt"]


def test_activity_file_retains_deleted_paths_and_ignores_external_paths(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    activity = repo / ".mycelium" / "mycelium-session-activity.tmp"
    activity.parent.mkdir()
    activity.write_text(f"{repo / 'disposable.tmp'}\n/tmp/outside.txt\n")

    assert collect_changes(repo, baseline, activity_file=activity) == ["disposable.tmp"]


def test_excluded_hook_owned_paths_are_omitted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    hook_log = repo / ".living" / "log" / "session.md"
    hook_log.parent.mkdir(parents=True)
    hook_log.write_text("hook owned\n")

    assert collect_changes(
        repo,
        baseline,
        excludes={".living/log/session.md"},
        exclude_prefixes=(".mycelium/", ".living/log/"),
    ) == []


def test_mycelium_runtime_state_is_always_omitted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = build_snapshot(repo)
    state = repo / ".mycelium" / "active-session-log.tmp"
    state.parent.mkdir()
    state.write_text("runtime state\n")

    assert collect_changes(repo, baseline) == []


def test_schema_2_legacy_baseline_remains_compatible(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    dirty = repo / "README.md"
    dirty.write_text("dirty-before\n")
    untracked = repo / "preexisting.txt"
    untracked.write_text("before\n")

    current = build_snapshot(repo)
    legacy = {
        "schema_version": 2,
        "head": current["head"],
        "head_reflog_entries": current["head_reflog_entries"],
        "files": {
            path: {
                "status": entry["status"],
                "previous_path": entry["previous_path"],
                "stat": {
                    "mode": entry["stat"]["mode"],
                    "size": entry["stat"]["size"],
                    "mtime_ns": entry["stat"]["mtime_ns"],
                    "content": entry["stat"]["content"],
                },
            }
            for path, entry in current["files"].items()
        },
        "living_files": current["living_files"],
    }
    assert collect_changes(repo, legacy) == []

    original_times = untracked.stat().st_atime_ns, untracked.stat().st_mtime_ns
    untracked.write_text("after!\n")
    os.utime(untracked, ns=original_times)
    assert collect_changes(repo, legacy) == ["preexisting.txt"]


def test_giant_untracked_dir_is_bounded_and_handles_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "25")
    repo = _repo(tmp_path)

    huge = repo / "huge_outputs"
    huge.mkdir()
    for idx in range(25):
        (huge / f"out_{idx:02d}.txt").write_text(f"row {idx}\n")

    small = repo / "small_notes"
    small.mkdir()
    for idx in range(3):
        (small / f"note_{idx}.txt").write_text(f"note {idx}\n")

    baseline = build_snapshot(repo)
    assert "huge_outputs/" in baseline["overflow_dirs"]
    assert not any(p.startswith("huge_outputs/") for p in baseline["files"])
    assert "small_notes/note_0.txt" in baseline["files"]

    # Untouched repo reports zero changes
    assert collect_changes(repo, baseline) == []

    # Activity-tracked edit inside an overflow dir is still reported
    activity = repo / ".mycelium" / "mycelium-session-activity.tmp"
    activity.parent.mkdir()
    activity.write_text(f"{huge / 'out_00.txt'}\n")
    assert collect_changes(repo, baseline, activity_file=activity) == ["huge_outputs/out_00.txt"]

    # Staging/adding a file inside an overflow dir is detected
    _git(repo, "add", "huge_outputs/out_01.txt")
    assert collect_changes(repo, baseline) == ["huge_outputs/out_01.txt"]
    _git(repo, "reset", "-q", "HEAD", "huge_outputs/out_01.txt")

    # New giant untracked dir at Stop does not push untouched small_notes into overflow
    new_huge = repo / "aaa_new_huge"
    new_huge.mkdir()
    for idx in range(15):
        (new_huge / f"gen_{idx}.txt").write_text("x\n")
    assert collect_changes(repo, baseline) == ["aaa_new_huge/"]
    for idx in range(15):
        (new_huge / f"gen_{idx}.txt").unlink()
    new_huge.rmdir()

    # Shrinking an overflow dir below cap reports the directory itself, not all surviving files
    for idx in range(20):
        (huge / f"out_{idx:02d}.txt").unlink()
    assert collect_changes(repo, baseline) == ["huge_outputs/"]

    # Deleting remaining files / dir still reports the directory
    for idx in range(20, 25):
        (huge / f"out_{idx:02d}.txt").unlink()
    huge.rmdir()
    assert collect_changes(repo, baseline) == ["huge_outputs/"]


def test_small_untracked_dir_respects_gitignore_nested_git_and_symlinks(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("*.ignored\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "add gitignore")

    tree = repo / "untracked_tree"
    sub = tree / "sub"
    sub.mkdir(parents=True)
    (sub / "kept.txt").write_text("keep\n")
    (sub / "skip.ignored").write_text("ignore\n")
    (tree / "link_to_sub").symlink_to(sub)

    nested = repo / "nested_repo"
    nested.mkdir()
    _git(nested, "init", "-q")
    (nested / "inside.txt").write_text("inside\n")

    baseline = build_snapshot(repo)
    assert "untracked_tree/sub/kept.txt" in baseline["files"]
    assert "untracked_tree/link_to_sub" in baseline["files"]
    assert baseline["files"]["untracked_tree/link_to_sub"]["stat"]["content"]["kind"] == "symlink"
    assert "untracked_tree/sub/skip.ignored" not in baseline["files"]
    assert "nested_repo/" in baseline["files"]
    assert "nested_repo/inside.txt" not in baseline["files"]
    assert collect_changes(repo, baseline) == []


def test_snapshot_content_byte_budget_skips_oversized_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_SNAPSHOT_CONTENT_BUDGET_BYTES", "10")
    # A file written just before the snapshot is racy, and an unhashed racy file
    # counts as changed; treat it as settled so the byte budget is what is tested.
    import session_file_changes as sfc

    monkeypatch.setattr(sfc, "RACY_MARGIN_NS", 0)
    repo = _repo(tmp_path)
    big = repo / "big.bin"
    big.write_bytes(b"0123456789abcdef")

    baseline = build_snapshot(repo)
    assert baseline["files"]["big.bin"]["stat"]["content"] is None
    assert collect_changes(repo, baseline) == []

    big.write_bytes(b"0123456789abcdeg")
    assert collect_changes(repo, baseline) == ["big.bin"]


def test_total_cap_boundary_stability_prevents_false_positives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Growth eviction: growing d1/ must never push untouched d2/ into overflow.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "15")
    growth_dir = tmp_path / "growth"
    growth_dir.mkdir()
    repo = _repo(growth_dir)
    for name in ("d1", "d2"):
        d = repo / name
        d.mkdir()
        for idx in range(6):
            (d / f"f_{idx}.txt").write_text("x\n")
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"] == {}

    for idx in range(6, 9):
        (repo / "d1" / f"f_{idx}.txt").write_text("x\n")
    assert collect_changes(repo, baseline) == ["d1/f_6.txt", "d1/f_7.txt", "d1/f_8.txt"]

    # Growing d1/ past dir_cap reports only ["d1/"], not untouched d2/ or phantom deletes.
    for idx in range(9, 12):
        (repo / "d1" / f"f_{idx}.txt").write_text("x\n")
    assert collect_changes(repo, baseline) == ["d1/"]

    # 2. Deletion un-overflow: deleting a/ must never un-overflow untouched c/ (reason == total_cap).
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "12")
    repo2_dir = tmp_path / "deletion"
    repo2_dir.mkdir()
    repo2 = _repo(repo2_dir)
    for name in ("a", "b", "c"):
        d = repo2 / name
        d.mkdir()
        for idx in range(6):
            (d / f"f_{idx}.txt").write_text("x\n")
    baseline2 = build_snapshot(repo2)
    assert baseline2["overflow_dirs"]["c/"]["reason"] == "total_cap"
    assert collect_changes(repo2, baseline2) == []

    for idx in range(6):
        (repo2 / "a" / f"f_{idx}.txt").unlink()
    (repo2 / "a").rmdir()
    assert collect_changes(repo2, baseline2) == [f"a/f_{idx}.txt" for idx in range(6)]

    # Deleting c/ itself IS detected.
    for idx in range(6):
        (repo2 / "c" / f"f_{idx}.txt").unlink()
    (repo2 / "c").rmdir()
    assert collect_changes(repo2, baseline2) == [f"a/f_{idx}.txt" for idx in range(6)] + ["c/"]


def test_loose_untracked_files_in_tracked_dir_are_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "25")
    repo = _repo(tmp_path)

    outputs = repo / "outputs"
    outputs.mkdir()
    (outputs / "README.md").write_text("tracked readme\n")
    _git(repo, "add", "outputs/README.md")
    _git(repo, "commit", "-q", "-m", "track outputs readme")

    for idx in range(25):
        (outputs / f"row_{idx:02d}.csv").write_text(f"{idx}\n")
    sub = outputs / "scripts"
    sub.mkdir()
    (sub / "helper.py").write_text("x = 1\n")

    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"]["outputs/"]["kind"] == "loose_dir"
    assert baseline["overflow_dirs"]["outputs/"]["reason"] == "dir_cap"
    assert "outputs/scripts/helper.py" in baseline["files"]
    assert not any(p.startswith("outputs/row_") for p in baseline["files"])
    assert collect_changes(repo, baseline) == []

    # Tracked edits, subdir edits, and staging inside outputs/ are still detected.
    (outputs / "scripts" / "helper.py").write_text("x = 2\n")
    assert collect_changes(repo, baseline) == ["outputs/scripts/helper.py"]
    (outputs / "scripts" / "helper.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)

    (outputs / "README.md").write_text("updated readme\n")
    assert collect_changes(repo, baseline) == ["outputs/README.md"]
    _git(repo, "checkout", "--", "outputs/README.md")

    _git(repo, "add", "outputs/row_00.csv")
    assert collect_changes(repo, baseline) == ["outputs/row_00.csv"]
    _git(repo, "reset", "-q", "HEAD", "outputs/row_00.csv")

    # Root-level loose untracked files > dir_cap cap under "./" without hiding README.md.
    for idx in range(12):
        (repo / f"root_{idx:02d}.tmp").write_text("r\n")
    assert collect_changes(repo, baseline) == ["./"]
    baseline_with_root = build_snapshot(repo)
    assert baseline_with_root["overflow_dirs"]["./"]["kind"] == "loose_dir"
    (repo / "README.md").write_text("edited root readme\n")
    assert collect_changes(repo, baseline_with_root) == ["README.md"]
    _git(repo, "checkout", "--", "README.md")

    # Shrinking outputs/ loose files below dir_cap reports only ["outputs/"].
    for idx in range(20):
        (outputs / f"row_{idx:02d}.csv").unlink()
    assert collect_changes(repo, baseline_with_root) == ["outputs/"]


def test_nested_mycelium_runtime_state_is_omitted_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "25")
    repo = _repo(tmp_path)

    tracked_sub = repo / "tracked_sub"
    tracked_sub.mkdir()
    (tracked_sub / "work.py").write_text("x = 1\n")
    _git(repo, "add", "tracked_sub/work.py")
    _git(repo, "commit", "-q", "-m", "add tracked sub")
    (tracked_sub / ".mycelium" / "locks").mkdir(parents=True)
    (tracked_sub / ".mycelium" / "locks" / "a.lock").write_text("1\n")
    (tracked_sub / ".mycelium" / "memory-index.sqlite").write_text("db1\n")

    small_sub = repo / "small_sub"
    (small_sub / ".mycelium").mkdir(parents=True)
    (small_sub / "a.py").write_text("a = 1\n")
    (small_sub / ".mycelium" / "recall-ledger.json").write_text("{}\n")

    big_sub = repo / "big_sub"
    (big_sub / ".mycelium" / "locks").mkdir(parents=True)
    (big_sub / ".mycelium" / "sessions" / "s1").mkdir(parents=True)
    (big_sub / ".mycelium" / "locks" / "l.lock").write_text("1\n")
    (big_sub / ".mycelium" / "sessions" / "s1" / "state.json").write_text("{}\n")
    for idx in range(8):
        (big_sub / f"file-{idx:03d}.txt").write_text(f"row {idx}\n")

    # Paired positive/negative: substring-similar folder names must still be tracked.
    (repo / "sub" / ".mycelium-backup").mkdir(parents=True)
    (repo / "sub" / "mycelium").mkdir(parents=True)

    baseline = build_snapshot(repo)
    assert "big_sub/" in baseline["overflow_dirs"]
    assert not any(".mycelium/" in p or p.endswith("/.mycelium") for p in baseline["files"])

    # Mutate files inside nested .mycelium/ in all three layouts.
    (tracked_sub / ".mycelium" / "locks" / "new.lock").write_text("2\n")
    (tracked_sub / ".mycelium" / "memory-index.sqlite").write_text("db2\n")
    (small_sub / ".mycelium" / "recall-ledger.json").write_text('{"n": 1}\n')
    (small_sub / ".mycelium" / "extra.tmp").write_text("tmp\n")
    (big_sub / ".mycelium" / "locks" / "new.lock").write_text("2\n")
    (big_sub / ".mycelium" / "sessions" / "s1" / "state.json").write_text('{"x": 1}\n')

    assert collect_changes(repo, baseline) == []

    # Real file mutation inside big_sub still reports big_sub/, and non-.mycelium
    # lookalike folders are still detected.
    (big_sub / "file-000.txt").write_text("changed\n")
    (repo / "sub" / ".mycelium-backup" / "x.txt").write_text("keep\n")
    (repo / "sub" / "mycelium" / "x.txt").write_text("keep\n")
    assert collect_changes(repo, baseline) == [
        "big_sub/",
        "sub/.mycelium-backup/x.txt",
        "sub/mycelium/x.txt",
    ]


def test_provider_runtime_dirs_are_omitted_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "25")
    repo = _repo(tmp_path)

    (repo / ".claude").mkdir()
    (repo / ".claude" / "session-state.tmp").write_text("s1\n")
    (repo / ".codex").mkdir()
    (repo / ".codex" / "tmp.json").write_text("{}\n")
    (repo / "sub" / ".claude").mkdir(parents=True)
    (repo / "sub" / ".claude" / "settings.local.json").write_text("{}\n")
    (repo / "sub" / ".codex").mkdir(parents=True)
    (repo / "sub" / ".codex" / "state.json").write_text("{}\n")

    overflow = repo / "overflow_proj"
    (overflow / ".claude").mkdir(parents=True)
    (overflow / ".codex").mkdir(parents=True)
    (overflow / ".living").mkdir(parents=True)
    (overflow / ".claude" / "session-state.tmp").write_text("1\n")
    (overflow / ".codex" / "state.json").write_text("1\n")
    (overflow / ".living" / "learnings.md").write_text("# L\n")
    for idx in range(7):
        (overflow / f"f_{idx:02d}.txt").write_text("row\n")

    (repo / ".claude-notes").mkdir()

    baseline = build_snapshot(repo)
    assert "overflow_proj/" in baseline["overflow_dirs"]

    (repo / ".claude" / "session-state.tmp").write_text("s2\n")
    (repo / ".claude" / "new.tmp").write_text("new\n")
    (repo / ".codex" / "tmp.json").write_text('{"n": 1}\n')
    (repo / "sub" / ".claude" / "settings.local.json").write_text('{"n": 1}\n')
    (repo / "sub" / ".codex" / "state.json").write_text('{"n": 1}\n')
    (overflow / ".claude" / "session-state.tmp").write_text("2\n")
    (overflow / ".codex" / "state.json").write_text("2\n")
    (overflow / ".living" / "learnings.md").write_text("# L\n### note\n")

    assert collect_changes(repo, baseline) == []

    (repo / ".claude-notes" / "x.txt").write_text("real note\n")
    assert collect_changes(repo, baseline) == [".claude-notes/x.txt"]


def test_write_attribution_excludes_exact_foreign_writes_and_keeps_own_or_modified(
    tmp_path: Path,
) -> None:
    import session_file_changes as sfc

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _repo(repo_root)
    (repo / "removed.py").write_text("bye = 1\n")
    _git(repo, "add", "removed.py")
    _git(repo, "commit", "-q", "-m", "add removed.py")

    baseline_b = build_snapshot(repo)
    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)

    # Provider A (claude) creates/updates shared.py and deletes removed.py.
    (repo / "shared.py").write_text("a = 1\n")
    (repo / "removed.py").unlink()
    written = sfc.record_writes(
        repo,
        ledger,
        host="claude",
        session_id="sid-a",
        paths=["shared.py", "removed.py"],
    )
    assert written == 2

    # Session B (codex) ignores A's exact writes, while A still sees its own writes.
    assert (
        collect_changes(
            repo,
            baseline_b,
            host="codex",
            session_id="sid-b",
            attribution_ledger=ledger,
        )
        == []
    )
    assert collect_changes(
        repo,
        baseline_b,
        host="claude",
        session_id="sid-a",
        attribution_ledger=ledger,
    ) == ["removed.py", "shared.py"]

    # If Session B modifies shared.py via shell (stat changes), B sees it again.
    (repo / "shared.py").write_text("a = 1\nb = 2\n")
    assert collect_changes(
        repo,
        baseline_b,
        host="codex",
        session_id="sid-b",
        attribution_ledger=ledger,
    ) == ["shared.py"]

    # Explicit activity for B is never excluded even if ledger matches disk stat.
    (repo / "foreign_explicit.py").write_text("x = 1\n")
    sfc.record_writes(
        repo,
        ledger,
        host="claude",
        session_id="sid-a",
        paths=["foreign_explicit.py"],
    )
    act = repo / ".mycelium" / "activity-b.tmp"
    act.write_text(f"{repo / 'foreign_explicit.py'}\n", encoding="utf-8")
    assert collect_changes(
        repo,
        baseline_b,
        activity_file=act,
        host="codex",
        session_id="sid-b",
        attribution_ledger=ledger,
    ) == ["foreign_explicit.py", "shared.py"]

    # Symlinked ledger path must fail closed (never read or write outside).
    probe_ledger = tmp_path / "probe.ndjson"
    assert (
        sfc.record_writes(
            repo,
            probe_ledger,
            host="claude",
            session_id="sid-other",
            paths=["shared.py"],
        )
        == 1
    )
    outside = tmp_path / "outside.ndjson"
    outside_text = probe_ledger.read_text(encoding="utf-8")
    outside.write_text(outside_text, encoding="utf-8")
    bad_ledger = repo / ".mycelium" / "bad-attribution.ndjson"
    bad_ledger.symlink_to(outside)
    assert (
        sfc.record_writes(
            repo,
            bad_ledger,
            host="claude",
            session_id="sid-a",
            paths=["shared.py"],
        )
        == 0
    )
    assert outside.read_text(encoding="utf-8") == outside_text
    assert collect_changes(
        repo,
        baseline_b,
        host="codex",
        session_id="sid-b",
        attribution_ledger=bad_ledger,
    ) == ["foreign_explicit.py", "removed.py", "shared.py"]


def test_write_attribution_excludes_foreign_commits_only(tmp_path: Path) -> None:
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    (repo / "claude_only.py").write_text("c = 0\n")
    (repo / "codex_only.py").write_text("x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")

    start_ts = int(time.time())
    baseline_a = build_snapshot(repo)
    baseline_b = build_snapshot(repo)
    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)

    # Provider A modifies and commits claude_only.py, then records its writes/commit.
    (repo / "claude_only.py").write_text("c = 1\n")
    _git(repo, "add", "claude_only.py")
    _git(repo, "commit", "-q", "-m", "claude commit")
    sfc.record_writes(
        repo,
        ledger,
        host="claude",
        session_id="sid-a",
        paths=["claude_only.py"],
        baseline=baseline_a,
        start_ts=start_ts,
    )

    assert (
        collect_changes(
            repo,
            baseline_b,
            start_ts=start_ts,
            host="codex",
            session_id="sid-b",
            attribution_ledger=ledger,
        )
        == []
    )

    # Now Provider B modifies and commits codex_only.py.
    (repo / "codex_only.py").write_text("x = 1\n")
    _git(repo, "add", "codex_only.py")
    _git(repo, "commit", "-q", "-m", "codex commit")
    assert collect_changes(
        repo,
        baseline_b,
        start_ts=start_ts,
        host="codex",
        session_id="sid-b",
        attribution_ledger=ledger,
    ) == ["codex_only.py"]


def test_write_attribution_rejects_hardlink_and_symlink_ancestor_ledger(
    tmp_path: Path,
) -> None:
    import session_file_changes as sfc

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _repo(repo_root)
    baseline = build_snapshot(repo)
    (repo / "shared.py").write_text("x = 1\n")

    # Hardlink ledger must fail closed on both read and write.
    probe_ledger = tmp_path / "probe.ndjson"
    assert (
        sfc.record_writes(
            repo,
            probe_ledger,
            host="claude",
            session_id="sid-other",
            paths=["shared.py"],
        )
        == 1
    )
    outside = tmp_path / "outside.ndjson"
    outside_text = probe_ledger.read_text(encoding="utf-8")
    outside.write_text(outside_text, encoding="utf-8")
    hardlink_ledger = repo / ".mycelium" / "hardlink-attribution.ndjson"
    hardlink_ledger.parent.mkdir(parents=True, exist_ok=True)
    os.link(outside, hardlink_ledger)
    assert (
        sfc.record_writes(
            repo,
            hardlink_ledger,
            host="claude",
            session_id="sid-a",
            paths=["shared.py"],
        )
        == 0
    )
    assert outside.read_text(encoding="utf-8") == outside_text
    assert collect_changes(
        repo,
        baseline,
        host="codex",
        session_id="sid-b",
        attribution_ledger=hardlink_ledger,
    ) == ["shared.py"]

    # Multi-segment state dir whose ancestor is a symlink outside repo must fail closed.
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    state_dir = outside_dir / "state"
    state_dir.mkdir()
    (repo / "sub").symlink_to(outside_dir)
    nested_ledger = repo / "sub" / "state" / "write-attribution.ndjson"
    assert (
        sfc.record_writes(
            repo,
            nested_ledger,
            host="claude",
            session_id="sid-a",
            paths=["shared.py"],
        )
        == 0
    )
    assert not nested_ledger.exists()


def test_write_attribution_compacts_duplicates_expires_ttl_and_keeps_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import session_file_changes as sfc

    monkeypatch.setattr(sfc, "WRITE_ATTRIBUTION_MAX_FILES", 2)
    monkeypatch.setattr(sfc, "WRITE_ATTRIBUTION_MAX_COMMITS", 2)

    repo = _repo(tmp_path)
    (repo / "a.py").write_text("a = 1\n")
    (repo / "b.py").write_text("b = 1\n")
    (repo / "c.py").write_text("c = 1\n")
    baseline = build_snapshot(repo)
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "commit a")

    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    base_ns = 10 * sfc.WRITE_ATTRIBUTION_TTL_NS

    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-a",
            paths=["a.py"],
            baseline=baseline,
            now_ns=base_ns,
        )
        == 2  # a.py + commit
    )
    # Repeated writes to a.py collapse into one entry instead of evicting commits.
    for step in range(4):
        assert (
            sfc.record_writes(
                repo,
                ledger,
                host="claude",
                session_id="sid-a",
                paths=["a.py"],
                now_ns=base_ns + step + 1,
            )
            == 1
        )
    # Two newer paths exceed MAX_FILES=2, evicting old a.py file entry,
    # while keeping commit entries in their separate MAX_COMMITS budget.
    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-a",
            paths=["b.py", "c.py"],
            now_ns=base_ns + 100,
        )
        == 2
    )
    latest_files, commit_owners = sfc._load_attribution_state(ledger, repo_root=repo)
    assert set(latest_files) == {"b.py", "c.py"}
    assert len(commit_owners) == 1

    # Advancing past TTL prunes expired entries on the next write.
    future_ns = base_ns + sfc.WRITE_ATTRIBUTION_TTL_NS + 1_000_000
    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-a",
            paths=["b.py"],
            now_ns=future_ns,
        )
        == 1
    )
    latest_after_ttl, commits_after_ttl = sfc._load_attribution_state(ledger, repo_root=repo)
    assert set(latest_after_ttl) == {"b.py"}
    assert commits_after_ttl == {}


def test_write_attribution_preserves_leaf_symlink_identity(tmp_path: Path) -> None:
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    (repo / "real.txt").write_text("target\n")
    (repo / "real_dir").mkdir()
    (repo / "real_dir" / "f.txt").write_text("nested\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "real targets")

    baseline_b = build_snapshot(repo)
    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)

    (repo / "link.txt").symlink_to("real.txt")
    (repo / "link_dir").symlink_to("real_dir")
    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-a",
            paths=[str(repo / "link.txt"), str(repo / "link_dir")],
        )
        == 2
    )
    latest_files, _ = sfc._load_attribution_state(ledger, repo_root=repo)
    assert set(latest_files) == {"link.txt", "link_dir"}
    assert (
        collect_changes(
            repo,
            baseline_b,
            host="codex",
            session_id="sid-b",
            attribution_ledger=ledger,
        )
        == []
    )


def test_session_commit_shas_does_not_claim_historical_checkout_commit(
    tmp_path: Path,
) -> None:
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    old_env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
    }
    (repo / "old.txt").write_text("old branch\n")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "old-branch"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "old.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "old commit"],
        check=True,
        env=old_env,
    )
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-"], check=True)
    (repo / "main.txt").write_text("main\n")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-q", "-m", "main commit")

    start_ts = int(time.time())
    baseline_head = sfc._head(repo)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "old-branch"], check=True)

    assert sfc._session_commit_shas(repo, baseline_head, None, start_ts) == []


def test_living_changed_ignores_foreign_living_write_and_tracks_own(
    tmp_path: Path,
) -> None:
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    (repo / ".living").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n")
    baseline_b = build_snapshot(repo)

    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n- from A\n")
    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-a",
            paths=[".living/learnings.md"],
        )
        == 1
    )

    assert sfc.living_changed(repo, baseline_b) is True
    assert (
        sfc.living_changed(
            repo,
            baseline_b,
            host="codex",
            session_id="sid-b",
            attribution_ledger=ledger,
        )
        is False
    )
    assert (
        sfc.living_changed(
            repo,
            baseline_b,
            host="claude",
            session_id="sid-a",
            attribution_ledger=ledger,
        )
        is True
    )

    # Once B also writes to learnings.md, stat changes and B sees its own update.
    (repo / ".living" / "learnings.md").write_text("# Learnings\n- from A\n- from B\n")
    assert (
        sfc.living_changed(
            repo,
            baseline_b,
            host="codex",
            session_id="sid-b",
            attribution_ledger=ledger,
        )
        is True
    )


def test_committed_paths_uses_first_parent_when_foreign_commits_present(
    tmp_path: Path,
) -> None:
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    (repo / "base.txt").write_text("0\n")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-q", "-m", "base")

    # Side branch commit created strictly before Session A's start_ts / baseline.
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "side_only.txt").write_text("side\n")
    _git(repo, "add", "side_only.txt")
    _git(repo, "commit", "-q", "-m", "side branch work")
    _git(repo, "checkout", "-q", "-")

    baseline_a = build_snapshot(repo)
    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)

    # Foreign actor merges the side branch (recorded as a foreign commit).
    _git(repo, "merge", "--no-ff", "-q", "-m", "merge side", "side")
    merge_sha = sfc._head(repo)
    assert merge_sha is not None
    ledger.write_text(
        f'{{"commit":"{merge_sha}","host":"claude","kind":"commit","session":"sid-a","ts_ns":{int(baseline_a["snapshot_started_ns"])},"v":1}}\n',
        encoding="utf-8",
    )

    # Even without start_ts, --first-parent skips side_only.txt after excluding the merge commit.
    assert (
        collect_changes(
            repo,
            baseline_a,
            host="codex",
            session_id="sid-b",
            attribution_ledger=ledger,
        )
        == []
    )


def test_pre_baseline_foreign_live_write_kept_when_staged_while_stale_deletion_pruned(
    tmp_path: Path,
) -> None:
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    (repo / "b.py").write_text("b = 0\n")
    (repo / "recreated.py").write_text("r = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")

    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)

    # Well before baseline A (> RACY_MARGIN_NS earlier):
    # - Session B edits b.py (stays dirty with exact stat S_B)
    # - Session B deleted recreated.py earlier, then someone recreated it before A started.
    old_ns = 1_000_000_000
    (repo / "b.py").write_text("b = 1\n")
    assert (
        sfc.record_writes(
            repo, ledger, host="claude", session_id="sid-b", paths=["b.py"], now_ns=old_ns
        )
        == 1
    )
    (repo / "recreated.py").unlink()
    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-b",
            paths=["recreated.py"],
            now_ns=old_ns + 1,
        )
        == 1
    )
    (repo / "recreated.py").write_text("r = 1\n")

    baseline_a = build_snapshot(repo)
    baseline_a["snapshot_started_ns"] = old_ns + 60 * 1_000_000_000

    # After A starts: Session B stages b.py (stat unchanged), and Session A deletes recreated.py.
    _git(repo, "add", "b.py")
    (repo / "recreated.py").unlink()

    assert collect_changes(
        repo,
        baseline_a,
        host="codex",
        session_id="sid-a",
        attribution_ledger=ledger,
    ) == ["recreated.py"]


def test_record_writes_preserve_foreign_owned_and_unborn_head_and_loose_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import session_file_changes as sfc

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    repo = _repo(repo_root)
    (repo / "shared.py").write_text("x = 1\n")
    ledger = repo / ".mycelium" / "write-attribution.ndjson"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    assert (
        sfc.record_writes(
            repo, ledger, host="codex", session_id="sid-b", paths=["shared.py"], now_ns=100
        )
        == 1
    )
    # preserve_foreign_owned=True must not overwrite sid-b's matching live state.
    assert (
        sfc.record_writes(
            repo,
            ledger,
            host="claude",
            session_id="sid-a",
            paths=["shared.py"],
            now_ns=200,
            preserve_foreign_owned=True,
        )
        == 0
    )
    latest, _ = sfc._load_attribution_state(ledger, repo_root=repo)
    assert (latest["shared.py"]["host"], latest["shared.py"]["session"]) == ("codex", "sid-b")

    # Unresolved symlink alias over an intermediate symlink component inside repo fails closed.
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (repo / "sym_inside").symlink_to(outside)
    alias_repo = tmp_path / "repo_alias"
    alias_repo.symlink_to(repo)
    assert (
        sfc.record_writes(
            repo,
            alias_repo / "sym_inside" / "state" / "write-attribution.ndjson",
            host="claude",
            session_id="sid-a",
            paths=["shared.py"],
        )
        == 0
    )

    # Unborn-HEAD repo parity for _session_commit_shas.
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _git(unborn, "init", "-q")
    _git(unborn, "config", "user.email", "test@example.com")
    _git(unborn, "config", "user.name", "Test")
    start_ts = int(time.time()) - 5
    (unborn / "first.txt").write_text("hi\n")
    _git(unborn, "add", "first.txt")
    _git(unborn, "commit", "-q", "-m", "initial")
    assert sfc._session_commit_shas(unborn, None, None, start_ts) == [sfc._head(unborn)]

    # Root loose_dir overflow ("./") must not leak into nested subproject scope_roots.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    sub = repo / "sub"
    (sub / ".living").mkdir(parents=True)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (sub / ".living" / name).write_text(f"# {name}\n")
    for idx in range(5):
        (repo / f"root-loose-{idx}.txt").write_text(f"{idx}\n")
    sub_baseline = sfc.build_snapshot(repo, session_dirs=[str(sub)])
    assert "./" in sub_baseline["overflow_dirs"]
    (repo / "root-loose-0.txt").write_text("changed root loose\n")
    assert sfc.collect_changes(repo, sub_baseline) == []
