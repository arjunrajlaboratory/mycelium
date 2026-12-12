from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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


def test_gitignored_files_do_not_cap_an_untracked_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The per-directory cap counts what git would list as untracked. An
    # ignored virtualenv inside an uncommitted project must not cap it, or a
    # plain edit of the project's own code goes unreported.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text(".venv/\n*.pyc\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore venv")

    proj = repo / "proj"
    venv = proj / ".venv" / "lib"
    venv.mkdir(parents=True)
    for idx in range(30):
        (venv / f"mod_{idx:02d}.py").write_text("x\n")
    for idx in range(30):
        (proj / f"cache_{idx:02d}.pyc").write_bytes(b"\0")
    main = proj / "main.py"
    main.write_text("print('v1')\n")
    time.sleep(0.02)

    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"] == {}
    assert "proj/main.py" in baseline["files"]

    time.sleep(0.02)
    main.write_text("print('v2, longer')\n")
    assert collect_changes(repo, baseline) == ["proj/main.py"]

    # A directory with more untracked (not ignored) files than the cap is
    # still capped.
    big = repo / "big"
    big.mkdir()
    for idx in range(11):
        (big / f"f_{idx:02d}.txt").write_text("x\n")
    assert "big/" in build_snapshot(repo)["overflow_dirs"]


def test_git_recount_past_its_time_budget_caps_the_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A directory whose plain walk passes the cap is recounted with git, which
    # walks all its unignored files first. That recount has a time budget; a
    # directory still uncounted when it runs out is capped, not walked on.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text(".venv/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore venv")
    venv = repo / "proj" / ".venv"
    venv.mkdir(parents=True)
    for idx in range(30):
        (venv / f"mod_{idx:02d}.py").write_text("x\n")
    (repo / "proj" / "main.py").write_text("print(1)\n")

    assert build_snapshot(repo)["overflow_dirs"] == {}
    monkeypatch.setenv("MYCELIUM_UNTRACKED_COUNT_BUDGET_MS", "0")
    capped = build_snapshot(repo)["overflow_dirs"]
    assert list(capped) == ["proj/"] and capped["proj/"]["reason"] == "count_budget"


def _ignored_venv_project(repo: Path) -> None:
    (repo / ".gitignore").write_text(".venv/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore venv")
    venv = repo / "proj" / ".venv"
    venv.mkdir(parents=True)
    for idx in range(30):
        (venv / f"mod_{idx:02d}.py").write_text("x\n")
    (repo / "proj" / "main.py").write_text("print(1)\n")
    time.sleep(0.02)


def test_slow_status_or_spent_recount_budget_never_invents_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whether git's recount of a directory fits its time budget must not
    # decide what Stop reports: an untouched directory keeps its snapshot form.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_COUNT_BUDGET_MS", "200")
    repo = _repo(tmp_path)
    _ignored_venv_project(repo)
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"] == {}

    # 1. The budget starts after git status, however long status takes.
    real_run_git = sfc._run_git

    def slow_status(root: Path, *args: str, **kwargs) -> bytes:
        if args and args[0] == "status":
            time.sleep(0.3)
        return real_run_git(root, *args, **kwargs)

    monkeypatch.setattr(sfc, "_run_git", slow_status)
    assert collect_changes(repo, baseline) == []
    monkeypatch.setattr(sfc, "_run_git", real_run_git)

    # 2. A directory the snapshot expanded stays expanded when the budget is spent.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_COUNT_BUDGET_MS", "0")
    assert collect_changes(repo, baseline) == []
    (repo / "proj" / "main.py").write_text("print('edited, longer')\n")
    assert collect_changes(repo, baseline) == ["proj/main.py"]

    # 3. A directory capped only because the budget was spent stays capped
    #    at Stop, even when the recount then succeeds.
    capped = build_snapshot(repo)
    assert capped["overflow_dirs"]["proj/"]["reason"] == "count_budget"
    monkeypatch.setenv("MYCELIUM_UNTRACKED_COUNT_BUDGET_MS", "200")
    assert collect_changes(repo, capped) == []


@pytest.mark.skipif(sys.platform == "win32", reason="uses sh and process groups")
def test_stop_recount_of_an_expanded_dir_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A directory the snapshot expanded is recounted at Stop past the shared
    # budget, but under its own timeout: a recount that stalls (a tree that
    # grew huge) is killed with any children and the directory is reported.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    _ignored_venv_project(repo)
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"] == {}

    monkeypatch.setenv("MYCELIUM_UNTRACKED_COUNT_BUDGET_MS", "0")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", "300")
    real_popen = subprocess.Popen

    def stalling_popen(args, *rest, **kwargs):
        if isinstance(args, list) and "ls-files" in args and args[-2:] == ["--", "proj"]:
            # sh's child keeps git's output open: only a group kill ends it.
            args = ["sh", "-c", 'sleep 10 & wait; exec "$@"', "sh", *args]
        return real_popen(args, *rest, **kwargs)

    monkeypatch.setattr(sfc.subprocess, "Popen", stalling_popen)
    started = time.monotonic()
    changes = collect_changes(repo, baseline)
    elapsed = time.monotonic() - started
    assert changes == ["proj/"]
    assert elapsed < 5, elapsed


def test_untracked_counting_never_enters_an_ignored_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An ignored directory can be a stalled network mount: git skips it, but
    # any directory read inside the hook process could block for good, where
    # no timer can interrupt it. Counting untracked files must leave it alone.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    _ignored_venv_project(repo)
    stalled = str(repo / "proj" / ".venv")
    entered: list[str] = []
    real_scandir = os.scandir

    def stalling_scandir(path: Any = ".") -> Any:
        if os.fspath(path).startswith(stalled):
            entered.append(os.fspath(path))
            time.sleep(5)
        return real_scandir(path)

    monkeypatch.setattr(sfc.os, "scandir", stalling_scandir)
    started = time.monotonic()
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"] == {}
    (repo / "proj" / "main.py").write_text("print('edited, longer')\n")
    assert collect_changes(repo, baseline) == ["proj/main.py"]
    assert entered == []
    assert time.monotonic() - started < 4


def test_capped_dir_summary_covers_only_what_git_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A capped directory's fingerprint is built from git's untracked listing,
    # so ignored logs and caches changing inside it are not session work, and
    # the directory is never read in the hook process.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("*.log\ntmp/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore logs")
    big = repo / "big"
    (big / "tmp").mkdir(parents=True)
    for idx in range(11):
        (big / f"f_{idx:02d}.txt").write_text("x\n")
    (big / "cache.log").write_text("start\n")
    (big / "tmp" / "scratch.bin").write_bytes(b"\0")
    time.sleep(0.02)

    entered: list[str] = []
    real_scandir = os.scandir

    def watching_scandir(path: Any = ".") -> Any:
        if os.fspath(path).startswith(str(big)):
            entered.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(sfc.os, "scandir", watching_scandir)
    baseline = build_snapshot(repo)
    assert list(baseline["overflow_dirs"]) == ["big/"]

    time.sleep(0.02)
    (big / "cache.log").write_text("start\nmore output, appended\n")
    (big / "tmp" / "scratch.bin").write_bytes(b"\0\1")
    (big / "tmp" / "new.bin").write_bytes(b"\0")
    (big / "rotated.log").write_text("new log\n")
    assert collect_changes(repo, baseline) == []

    # Untracked files git does list are still covered.
    (big / "f_00.txt").write_text("edited, longer\n")
    assert collect_changes(repo, baseline) == ["big/"]
    (big / "f_00.txt").unlink()
    assert collect_changes(repo, baseline) == ["big/"]
    assert entered == []


def test_capped_dir_summary_past_its_timeout_never_invents_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A listing that runs out of time leaves the fingerprint unknown; Stop
    # then compares the directory's own metadata instead of reporting it.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", "0")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(11):
        (big / f"f_{idx:02d}.txt").write_text("x\n")
    time.sleep(0.02)
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"]["big/"]["summary"] == {"unknown": True}
    assert collect_changes(repo, baseline) == []
    (big / "f_99.txt").write_text("new\n")
    assert collect_changes(repo, baseline) == ["big/"]


def test_rename_past_the_capped_dir_sample_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every listed name is in the fingerprint: a rename between two names
    # past the per-directory cap is session work though the count is the same.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(30):
        (big / f"f_{idx:02d}.txt").write_text("x\n")
    time.sleep(0.02)
    baseline = build_snapshot(repo)
    assert list(baseline["overflow_dirs"]) == ["big/"]
    assert collect_changes(repo, baseline) == []
    (big / "f_25.txt").rename(big / "f_27b.txt")
    assert collect_changes(repo, baseline) == ["big/"]


def test_capped_dir_summary_from_an_older_runtime_counts_as_changed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A session resumed after an upgrade holds the old summary. It cannot be
    # compared with the new one, and the directory's own metadata misses an
    # edit made in place, so the folder counts as changed until the next
    # baseline, which holds a current summary.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(11):
        (big / f"f_{idx:02d}.txt").write_text("x\n")
    time.sleep(0.02)
    baseline = build_snapshot(repo)
    baseline["overflow_dirs"]["big/"]["summary"] = {
        "visited": 10, "truncated": True, "digest": "0" * 64,
    }
    assert collect_changes(repo, baseline) == ["big/"]
    assert collect_changes(repo, build_snapshot(repo)) == []


@pytest.mark.parametrize("format_", [3, 2])
def test_an_in_place_edit_across_a_summary_format_change_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, format_: int
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(11):
        (big / f"f_{idx:02d}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    baseline["overflow_dirs"]["big/"]["summary"]["format"] = format_
    (big / "f_00.py").write_text("x = 2\n")
    assert collect_changes(repo, baseline) == ["big/"]


def test_a_capped_folder_with_no_metadata_counts_as_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    repo = _repo(tmp_path)
    lab = repo / "lab"
    (lab / ".living").mkdir(parents=True)
    for idx in range(6):
        (lab / f"f{idx}.txt").write_text("x\n")
    baseline = build_snapshot(repo)
    entry = baseline["overflow_dirs"]["lab/"]
    assert sfc._overflow_change({**entry, "stat": None}, entry) == "work"
    assert sfc._overflow_change(entry, {**entry, "stat": None}) == "work"


@pytest.mark.parametrize("vanishes", ["new", "kept"])
def test_untracked_dir_vanishing_after_status_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vanishes: str
) -> None:
    import shutil

    import session_file_changes as sfc

    repo = _repo(tmp_path)
    gone = repo / "gone"
    gone.mkdir()
    (gone / "f.txt").write_text("x\n")
    (repo / "stays").mkdir()
    (repo / "stays" / "s.txt").write_text("s\n")
    baseline = build_snapshot(repo) if vanishes == "kept" else None

    real_untracked_under = sfc._untracked_under

    def vanish_first(root: Path, rel_dirs: list[str], **kwargs):
        if gone.exists() and "gone" in rel_dirs:
            shutil.rmtree(gone)
        return real_untracked_under(root, rel_dirs, **kwargs)

    monkeypatch.setattr(sfc, "_untracked_under", vanish_first)
    if baseline is None:
        files = build_snapshot(repo)["files"]
        assert "stays/s.txt" in files and not any(p.startswith("gone") for p in files)
    else:
        assert collect_changes(repo, baseline) == ["gone/f.txt"]


def test_total_cap_never_swallows_small_dirs_or_root_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Directories that sort first by name must not use up the total cap and
    # leave later small directories and the root's loose files capped.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", "18")
    repo = _repo(tmp_path)
    for name in ("a", "b"):
        d = repo / name
        d.mkdir()
        for idx in range(9):
            (d / f"f_{idx}.txt").write_text("x\n")
    (repo / "notes.py").write_text("notes = 1\n")
    (repo / "zz").mkdir()
    (repo / "zz" / "s.py").write_text("s = 1\n")
    time.sleep(0.02)

    baseline = build_snapshot(repo)
    # The total cap still bounds the expansion: one of the two big dirs is capped.
    assert list(baseline["overflow_dirs"]) == ["b/"]
    assert baseline["overflow_dirs"]["b/"]["reason"] == "total_cap"
    assert {"notes.py", "zz/s.py"} <= set(baseline["files"])
    assert collect_changes(repo, baseline) == []

    time.sleep(0.02)
    (repo / "new_analysis.py").write_text("y = 2\n")
    (repo / "notes.py").write_text("notes = 2, edited\n")
    (repo / "zz" / "s.py").write_text("s = 2, edited\n")
    assert collect_changes(repo, baseline) == ["new_analysis.py", "notes.py", "zz/s.py"]


@pytest.mark.skipif(sys.platform == "win32", reason="names are not valid on Windows")
def test_directory_names_are_never_read_as_pathspec_magic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Untracked directory names are passed to git as literal paths: pathspec
    # magic must not hide their files or empty the rest of the batch, and a
    # glob must not pull in a capped directory's files.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    names = (":(top)odd", ":(foo)x", "br[ack", "[ab]", "st*r", "sp ace", "plain")
    for name in names:
        d = repo / name
        d.mkdir()
        (d / "f.txt").write_text("x\n")
    big = repo / "a"
    big.mkdir()
    for idx in range(11):
        (big / f"f_{idx:02d}.txt").write_text("x\n")
    time.sleep(0.02)

    baseline = build_snapshot(repo)
    assert list(baseline["overflow_dirs"]) == ["a/"]
    for name in names:
        assert f"{name}/f.txt" in baseline["files"], name
    assert not any(p.startswith("a/") for p in baseline["files"])
    assert collect_changes(repo, baseline) == []

    time.sleep(0.02)
    for name in names:
        (repo / name / "f.txt").write_text("edited, longer\n")
    assert collect_changes(repo, baseline) == sorted(f"{name}/f.txt" for name in names)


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

    assert collect_changes(repo, baseline) == []

    # A note inside a capped folder is still seen, as notes (never work), so
    # a notes-only turn there refreshes the next turn's baseline and that
    # note cannot excuse later work.
    (overflow / ".living" / "learnings.md").write_text("# L\n### note\n")
    assert collect_changes(repo, baseline) == ["overflow_proj/.living/"]

    (repo / ".claude-notes" / "x.txt").write_text("real note\n")
    assert collect_changes(repo, baseline) == [
        ".claude-notes/x.txt", "overflow_proj/.living/"]


def test_tracked_and_edited_runtime_files_are_not_project_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _repo(repo)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("{}\n")
    (repo / "sub" / ".codex").mkdir(parents=True)
    (repo / "sub" / ".codex" / "config.toml").write_text("a = 1\n")
    _git(repo, "add", ".claude/settings.json", "sub/.codex/config.toml")
    _git(repo, "commit", "-q", "-m", "track host config")
    baseline = build_snapshot(repo)

    (repo / ".claude" / "settings.json").write_text('{"hooks": {}}\n')
    (repo / "sub" / ".codex" / "config.toml").write_text("a = 2\n")
    activity = tmp_path / "activity.txt"
    activity.write_text(".claude/settings.json\nsub/.codex/config.toml\n")
    assert collect_changes(repo, baseline, activity_file=activity) == []

    _git(repo, "commit", "-qam", "edit host config")
    assert collect_changes(repo, baseline, activity_file=activity) == []

    # A folder merely named like one is project work.
    (repo / "sub" / "claude").mkdir()
    (repo / "sub" / "claude" / "notes.txt").write_text("x\n")
    assert collect_changes(repo, baseline, activity_file=activity) == ["sub/claude/notes.txt"]

    # So is a regular file whose own name matches one, tracked or not.
    (repo / "src").mkdir()
    (repo / "src" / ".codex").write_text("profile\n")
    assert collect_changes(repo, baseline, activity_file=activity) == [
        "src/.codex", "sub/claude/notes.txt"
    ]


def _overwrite_later(path: Path, text: str) -> None:
    """Rewrite ``path`` in place with text of another size, so the edit is
    visible in its metadata whatever the filesystem's timestamp resolution."""
    assert len(text.encode()) != path.lstat().st_size
    path.write_text(text)


@pytest.mark.parametrize("edited", ["000.py", "005.py", "009.py", "010.py"])
def test_an_in_place_edit_anywhere_in_a_capped_dir_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: str
) -> None:
    # The fingerprint once covered only the dir_cap smallest listed paths, so
    # an overwrite of the last file (501 numbered files under the default
    # cap of 500; here 11 under a cap of 10) was accepted silently.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(11):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    assert list(baseline["overflow_dirs"]) == ["big/"]
    assert collect_changes(repo, baseline) == []
    _overwrite_later(big / edited, "x = 20\n")
    assert collect_changes(repo, baseline) == ["big/"]
    # The next baseline holds the edit, so a stable folder stops reporting.
    assert collect_changes(repo, build_snapshot(repo)) == []


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_link_that_caps_a_dir_hides_no_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A ``.claude`` link is a listed file (only folders are runtime), sorts
    # first, and pushed the last numbered file out of the old sample.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(10):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    (tmp_path / "elsewhere").mkdir()
    (big / ".claude").symlink_to(tmp_path / "elsewhere")
    baseline = build_snapshot(repo)
    assert list(baseline["overflow_dirs"]) == ["big/"]
    assert collect_changes(repo, baseline) == []
    _overwrite_later(big / "009.py", "x = 20\n")
    assert collect_changes(repo, baseline) == ["big/"]


def test_an_in_place_edit_anywhere_in_capped_loose_files_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same sample rule covered loose untracked files of a tracked folder.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    src = repo / "src"
    src.mkdir()
    (src / "tracked.py").write_text("t = 1\n")
    _git(repo, "add", "src/tracked.py")
    _git(repo, "commit", "-q", "-m", "track src")
    for idx in range(11):
        (src / f"{idx:03d}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"]["src/"]["kind"] == "loose_dir"
    assert collect_changes(repo, baseline) == []
    _overwrite_later(src / "010.py", "x = 20\n")
    assert collect_changes(repo, baseline) == ["src/"]
    assert collect_changes(repo, build_snapshot(repo)) == []


def test_a_listed_path_missing_from_disk_is_a_stable_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every listed path is fingerprinted, index paths included. One staged
    # and then deleted has no metadata: it is folded in as absent (the same
    # fingerprint on every read, not an error that reports the folder on
    # every turn), and its removal and return both change the fingerprint.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(12):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"]["big/"]["kind"] == "untracked_dir"
    present = sfc._untracked_summaries(repo, ["big"], 30.0)["big"]
    _git(repo, "add", "big/011.py")
    assert sfc._untracked_summaries(repo, ["big"], 30.0)["big"] == present
    (big / "011.py").unlink()
    absent = sfc._untracked_summaries(repo, ["big"], 30.0)["big"]
    assert absent["listed"] == 12 and absent != present
    assert sfc._untracked_summaries(repo, ["big"], 30.0)["big"] == absent
    assert "big/" in collect_changes(repo, baseline)


def test_capped_dir_fingerprint_holds_no_path_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every listed path is folded into the digest as it streams: the summary
    # stays a few fixed fields however many files the folder holds.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    (big / ".living").mkdir(parents=True)
    for idx in range(40):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    (big / ".living" / "learnings.md").write_text("# L\n")
    summary = build_snapshot(repo)["overflow_dirs"]["big/"]["summary"]
    assert summary["listed"] == 40 and len(summary["digest"]) == 32
    assert set(summary) == {"format", "listed", "digest", "notes", "notes_more"}
    assert summary["notes_more"] == {"big/*/.living": [0, "0" * 32]}
    # Notes are kept per notes folder: a count and a digest for each.
    assert list(summary["notes"]) == ["big/.living"]
    count, digest = summary["notes"]["big/.living"]
    assert count == 1 and len(digest) == 32


def test_capped_dir_fingerprint_reads_stop_at_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The time limit covers reading each listed path, not only git's
    # listing: slow reads leave the fingerprint unknown (never an invented
    # change), and no further path is read once the limit has passed.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(40):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"]["big/"]["summary"]["listed"] == 40

    real_entry_hash = sfc._entry_hash
    reads: list[bytes] = []

    def slow_entry_hash(raw: bytes, *args: Any) -> Any:
        reads.append(raw)
        time.sleep(0.1)
        return real_entry_hash(raw, *args)

    monkeypatch.setattr(sfc, "_entry_hash", slow_entry_hash)
    monkeypatch.setenv("MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", "1000")
    slow = build_snapshot(repo)
    assert slow["overflow_dirs"]["big/"]["summary"] == {"unknown": True}
    assert len(reads) < 40
    assert collect_changes(repo, baseline) == []


def _slow_reads(monkeypatch: pytest.MonkeyPatch, delay: Any) -> list[bytes]:
    """Make each metadata read of a listed path take ``delay(raw)`` seconds."""
    import session_file_changes as sfc

    real_entry_hash = sfc._entry_hash
    reads: list[bytes] = []

    def slow_entry_hash(raw: bytes, *args: Any) -> Any:
        reads.append(raw)
        time.sleep(delay(raw))
        return real_entry_hash(raw, *args)

    monkeypatch.setattr(sfc, "_entry_hash", slow_entry_hash)
    return reads


def test_a_time_limit_leaves_only_the_unfinished_capped_dirs_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Capped folders are fingerprinted in one batch. When the batch runs out
    # of time, a folder whose every path was already read keeps its
    # fingerprint; only the ones not finished are unknown. Marking the whole
    # batch unknown hid an edit in a folder that had been read in full.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    repo = _repo(tmp_path)
    for name in ("aa", "bb", "cc"):
        (repo / name).mkdir()
        for idx in range(30):
            (repo / name / f"{idx:03d}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    assert sorted(baseline["overflow_dirs"]) == ["aa/", "bb/", "cc/"]

    _slow_reads(monkeypatch, lambda raw: 0.2 if raw.startswith(b"bb/") else 0.0)
    summaries = sfc._untracked_summaries(repo, ["aa", "bb", "cc"], 2.0)
    assert summaries["aa"] == baseline["overflow_dirs"]["aa/"]["summary"]
    assert summaries["bb"] == {"unknown": True}
    assert summaries["cc"] == {"unknown": True}

    monkeypatch.setenv("MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", "2000")
    assert collect_changes(repo, baseline) == []
    (repo / "aa" / "029.py").write_text("x = 20\n")
    assert collect_changes(repo, baseline) == ["aa/"]


def test_loose_file_reads_stop_at_their_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The limit is checked before every read and before the digest is
    # published, not once per few hundred paths.
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    paths = []
    for idx in range(12):
        (repo / f"{idx:03d}.py").write_text("x = 1\n")
        paths.append(f"{idx:03d}.py")
    assert "digest" in sfc._bounded_paths_summary(repo, paths, 30.0)
    reads = _slow_reads(monkeypatch, lambda raw: 0.05)
    assert sfc._bounded_paths_summary(repo, paths, 0.02) == {"unknown": True}
    assert len(reads) <= 1
    # The last read ending past the limit publishes nothing either.
    reads.clear()
    assert sfc._bounded_paths_summary(repo, paths[:1], 0.02) == {"unknown": True}


def test_stalled_loose_groups_share_one_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each group's own limit added up: six stalled groups waited six times.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "1")
    monkeypatch.setenv("MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", "300")
    repo = _repo(tmp_path)
    for group in range(6):
        folder = repo / f"g{group}"
        folder.mkdir()
        (folder / "tracked.py").write_text("x = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "groups")
    for group in range(6):
        for idx in range(2):
            (repo / f"g{group}" / f"loose{idx}.py").write_text("x = 2\n")
    _slow_reads(monkeypatch, lambda raw: 3.0)
    started = time.monotonic()
    _, overflow = sfc.read_worktree_state_bounded(repo)
    elapsed = time.monotonic() - started

    assert sorted(overflow) == [f"g{group}/" for group in range(6)]
    assert all(entry["summary"] == {"unknown": True} for entry in overflow.values())
    assert elapsed < 1.5


def test_a_stalled_first_read_keeps_the_folder_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reaching zz/ proves aa/ finished, even if zz/'s first read stalls.
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    for folder in ("aa", "zz"):
        (repo / folder).mkdir()
        for idx in range(3):
            (repo / folder / f"{idx}.py").write_text("x = 1\n")
    _slow_reads(monkeypatch, lambda raw: 0.8 if raw.endswith(b"zz/0.py") else 0.0)
    summaries = sfc._untracked_summaries(repo, ["aa", "zz"], 0.35)

    assert "digest" in summaries["aa"]
    assert summaries["zz"] == {"unknown": True}


def test_a_listing_that_starts_late_publishes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The limit counts from before git starts: a slow start left reads
    # past it that were published as evidence.
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(12):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    real_popen = sfc.subprocess.Popen

    starts: list[int] = []

    def slow_popen(*args: Any, **kwargs: Any) -> Any:
        starts.append(1)
        if len(starts) == 2:  # the untracked listing, after the index one
            time.sleep(0.19)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(sfc.subprocess, "Popen", slow_popen)
    monkeypatch.setattr(sfc, "_entry_hash", lambda raw, *args: None)  # unreadable
    assert sfc._untracked_summaries(repo, ["big"], 0.17)["big"] == {"unknown": True}


def test_a_read_error_after_the_time_limit_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reported as an error it counted the folder as changed every time.
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    (repo / "a.py").write_text("x = 1\n")

    def late_error(raw: bytes, *args: Any) -> None:
        time.sleep(0.16)
        return None

    monkeypatch.setattr(sfc, "_entry_hash", late_error)
    assert sfc._bounded_paths_summary(repo, ["a.py"], 0.1) == {"unknown": True}


@pytest.mark.parametrize("kind", ["loose", "listing"])
def test_one_stalled_read_cannot_outlive_the_time_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # A read that stalls (a dead network mount) cannot be interrupted, so the
    # reads run apart from the caller, which stops waiting at the limit.
    import session_file_changes as sfc

    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(12):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    _slow_reads(monkeypatch, lambda raw: 8.0 if raw.endswith(b"005.py") else 0.0)
    started = time.monotonic()
    if kind == "loose":
        paths = [f"big/{idx:03d}.py" for idx in range(12)]
        summary = sfc._bounded_paths_summary(repo, paths, 0.3)
    else:
        summary = sfc._untracked_summaries(repo, ["big"], 0.3)["big"]
    assert summary == {"unknown": True}
    assert time.monotonic() - started < 4.0


def _deep_file(folder: Path, parts: int) -> tuple[bytes, Path]:
    """Create ``folder/<200 x>/.../deep.py`` without ever spelling it in full."""
    name = "x" * 200
    fd = os.open(folder, os.O_RDONLY)
    try:
        for _ in range(parts):
            os.mkdir(name, dir_fd=fd)
            inner = os.open(name, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = inner
        handle = os.open("deep.py", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
        os.write(handle, b"x = 1\n")
        os.close(handle)
    finally:
        os.close(fd)
    return ("/".join([name] * parts) + "/deep.py").encode(), folder


def _rewrite_deep(folder: Path, rel: bytes, data: bytes) -> None:
    parts = rel.split(b"/")
    fd = os.open(folder, os.O_RDONLY)
    try:
        for part in parts[:-1]:
            inner = os.open(part, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = inner
        handle = os.open(parts[-1], os.O_WRONLY | os.O_TRUNC, dir_fd=fd)
        os.write(handle, data)
        os.close(handle)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="needs directory file descriptors")
@pytest.mark.parametrize("parts", [5, 8])
def test_a_listed_path_longer_than_the_path_limit_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parts: int
) -> None:
    # macOS refuses a path spelled in more than 1,024 bytes. A file git lists
    # can be deeper than that from the filesystem root (five 200-byte
    # folders) or from the repository root (eight). Reading it by its full
    # spelling failed, and the untouched folder then counted as changed on
    # every comparison.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    big = repo / "big"
    big.mkdir()
    for idx in range(11):
        (big / f"{idx:03d}.py").write_text("x = 1\n")
    rel, _ = _deep_file(big, parts)
    raw = b"big/" + rel
    assert len(os.fsencode(repo)) + len(raw) > 1024

    with_deep = sfc._bounded_paths_summary(repo, [os.fsdecode(raw)], 30.0)
    assert "digest" in with_deep
    _rewrite_deep(big, rel, b"x = 20\n")
    assert sfc._bounded_paths_summary(repo, [os.fsdecode(raw)], 30.0) != with_deep

    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--others", "-z", "--", "big"],
        capture_output=True,
    )
    if listed.returncode != 0 or raw not in listed.stdout.split(b"\0"):
        pytest.skip("git does not list a path this long here")
    baseline = build_snapshot(repo)
    summary = baseline["overflow_dirs"]["big/"]["summary"]
    assert summary.get("listed") == 12, summary
    assert collect_changes(repo, baseline) == []
    _rewrite_deep(big, rel, b"x = 300\n")
    assert collect_changes(repo, baseline) == ["big/"]


def test_a_recount_time_limit_keeps_the_directories_already_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stop recounts the directories the snapshot listed file by file, in one
    # batch. When the batch runs out of time inside ``bb/``, the count of
    # ``aa/`` was already complete: it stays listed and untouched, instead of
    # the whole batch counting as grown past the cap.
    import session_file_changes as sfc

    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    repo = _repo(tmp_path)
    for name, count in (("aa", 1), ("bb", 4), ("cc", 1)):
        (repo / name).mkdir()
        for idx in range(count):
            (repo / name / f"{idx}.py").write_text("x = 1\n")
    baseline = build_snapshot(repo)
    assert baseline["overflow_dirs"] == {}

    real_stream = sfc._stream_untracked
    stalled: list[bytes] = []

    def stalling_stream(root: Path, chunk: Any, timeout: Any, owners: Any, visit: Any, **kw: Any):
        def slow_visit(owner: str, raw: bytes) -> None:
            if owner == "bb" and not stalled:
                stalled.append(raw)
                time.sleep(4.0)
            visit(owner, raw)

        return real_stream(root, chunk, timeout, owners, slow_visit, **kw)

    monkeypatch.setattr(sfc, "_stream_untracked", stalling_stream)
    monkeypatch.setenv("MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", "2000")
    counts, kept = sfc._untracked_under(
        repo, ["aa", "bb", "cc"], keep_budget=None, limit=5, call_timeout=2.0)
    assert counts["aa"] == 1 and kept["aa"] == ["aa/0.py"]
    assert counts["bb"] is sfc._OUT_OF_TIME and counts["cc"] is sfc._OUT_OF_TIME
    assert "bb" not in kept and "cc" not in kept

    stalled.clear()
    changes = collect_changes(repo, baseline)
    assert stalled and "aa/" not in changes and "aa/0.py" not in changes
