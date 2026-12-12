"""One classifier decides what a changed path is, for every component.

``path_class.classify`` maps a repository-relative path to runtime, notes or
project. ``session_file_changes.py collect --classes`` reports a session's
changes already split by it: project work (subject to the session's scope),
notes that count for this session, and notes elsewhere (seen only so the next
turn's baseline moves past them). The hooks read that output and keep no
pattern of their own; the last tests here hold them to it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import shutil
import sys
import time
from typing import Any
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import path_class  # noqa: E402
import session_file_changes as sfc  # noqa: E402

pytestmark = pytest.mark.platform

SCRIPTS = Path(__file__).parent
HOOKS = SCRIPTS.parent / "hooks"
HELPER = SCRIPTS / "session_file_changes.py"
CORPUS = SCRIPTS / "testdata" / "corpora" / "path_class.classify.jsonl"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _notes(folder: Path) -> None:
    (folder / ".living").mkdir(parents=True, exist_ok=True)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (folder / ".living" / name).write_text(f"# {name}\n")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    for folder in (repo, repo / "sub", repo / "other"):
        _notes(folder)
    (repo / "analysis-plan.md").write_text("plan\n")
    (repo / "sub" / "work.py").write_text("x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture(autouse=True)
def _no_host_project_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


def _append(path: Path) -> None:
    with path.open("a") as handle:
        handle.write("\n### [2026-12-11] note\n- noted\n")


def _cli(repo: Path, baseline: dict, tmp_path: Path, *extra: str,
         scope: tuple[str, ...] = ()) -> list[str]:
    baseline_file = tmp_path / "baseline.json"
    baseline_file.write_text(json.dumps(baseline))
    args = [sys.executable, str(HELPER), "collect", "--repo-root", str(repo),
            "--baseline", str(baseline_file), *extra]
    if scope:
        scope_file = tmp_path / "scope.txt"
        scope_file.write_text("".join(f"{root}\n" for root in scope))
        args += ["--scope-file", str(scope_file)]
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    result = subprocess.run(args, capture_output=True, text=True, cwd=repo, env=env)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def _classes(repo: Path, baseline: dict, tmp_path: Path,
             scope: tuple[str, ...] = (), *extra: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"work": [], "notes": [], "other-notes": []}
    for line in _cli(repo, baseline, tmp_path, "--classes", *extra, scope=scope):
        label, _, path = line.partition("\t")
        if label != "baseline":
            found[label].append(path)
    return found


_classes_only = _classes


# --- the classifier itself -------------------------------------------------


def _corpus() -> list[tuple[str, str]]:
    rows = [json.loads(line) for line in CORPUS.read_text().splitlines() if line]
    return [(row["args"][0], row["expect"]) for row in rows]


@pytest.mark.parametrize("path,expected", _corpus())
def test_classify_matches_the_reviewed_table(path: str, expected: str) -> None:
    assert path_class.classify(path) == expected


@pytest.mark.parametrize("path,expected", _corpus())
def test_notes_location_agrees_with_classify(path: str, expected: str) -> None:
    location = path_class.notes_location(path)
    assert (location is not None) == (expected == "notes")
    if location is not None:
        owner, notes_dir, inner = location
        assert "/".join(part for part in (notes_dir, inner) if part or notes_dir) \
            .rstrip("/") == path.rstrip("/")
        assert notes_dir == (f"{owner}/" if owner else "") + notes_dir.rsplit("/", 1)[-1]
        assert notes_dir.rsplit("/", 1)[-1].casefold() == ".living"
        assert path_class.classify(f"{owner}/x" if owner else "x") != "notes"


def test_the_command_line_labels_each_path() -> None:
    paths = [path for path, _ in _corpus() if path and "\n" not in path]
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "path_class.py")],
        input="".join(f"{path}\n" for path in paths).encode(),
        capture_output=True, check=True,
    )
    assert result.stdout.decode().splitlines() == [
        f"{path_class.classify(path)}\t{path}" for path in paths
    ]


@pytest.mark.parametrize("path,expected", _corpus())
def test_the_byte_filters_of_the_untracked_listing_agree(path: str, expected: str) -> None:
    # The untracked listing filters git's raw bytes before decoding them. It
    # drops runtime paths first, then asks whether the rest are notes.
    raw = os.fsencode(path)
    runtime = sfc._raw_inside(raw, sfc._RUNTIME_RAW)
    assert runtime == (expected == "runtime")
    if not runtime:
        assert sfc._raw_is_notes(raw) == (expected == "notes")


# --- collect reports classes, by both ends of a move ------------------------


@pytest.mark.parametrize("notes_dir", [".living", ".Living"])
@pytest.mark.parametrize("scope", [(), ("sub",)])
def test_a_staged_move_into_notes_is_a_project_deletion(
    tmp_path: Path, notes_dir: str, scope: tuple[str, ...]
) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")] if scope else [])
    (repo / "sub" / notes_dir).mkdir(exist_ok=True)
    _git(repo, "mv", "analysis-plan.md", f"sub/{notes_dir}/analysis-plan.md")

    found = _classes(repo, baseline, tmp_path, scope)

    assert found["work"] == ["analysis-plan.md"]
    assert [path.casefold() for path in found["notes"]] == [
        "sub/.living/analysis-plan.md"]
    # Existing callers of the plain output see the deletion too.
    assert "analysis-plan.md" in _cli(repo, baseline, tmp_path, scope=scope)


def test_a_move_out_of_a_siblings_notes_is_not_in_scope_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    _git(repo, "mv", "other/.living/decisions.md", "other/decisions.md")

    found = _classes(repo, baseline, tmp_path, ("sub",))

    assert found == {"work": [], "notes": [],
                     "other-notes": ["other/.living/decisions.md"]}
    assert _cli(repo, baseline, tmp_path, scope=("sub",)) == [
        "other/.living/decisions.md"]
    # With the whole repository in scope the destination is project work.
    assert _classes(repo, baseline, tmp_path)["work"] == ["other/decisions.md"]


def test_a_move_out_of_the_sessions_own_notes_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    _git(repo, "mv", "sub/.living/decisions.md", "other/decisions.md")

    found = _classes(repo, baseline, tmp_path, ("sub",))

    assert found["work"] == ["other/decisions.md"]
    assert found["notes"] == ["sub/.living/decisions.md"]


def test_a_project_rename_still_reports_one_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", "sub/work.py", "sub/renamed.py")

    assert _classes(repo, baseline, tmp_path) == {
        "work": ["sub/renamed.py"], "notes": [], "other-notes": []}


def test_a_move_staged_before_the_session_is_not_its_deletion(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "analysis-plan.md", "sub/.living/analysis-plan.md")
    baseline = sfc.build_snapshot(repo)
    _append(repo / "sub" / ".living" / "analysis-plan.md")

    found = _classes(repo, baseline, tmp_path)

    assert found["work"] == []
    assert found["notes"] == ["sub/.living/analysis-plan.md"]


def test_a_move_onto_identical_untracked_notes_is_still_a_deletion(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / ".living" / "work.py").write_text("x = 0\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", "-f", "sub/work.py", "sub/.living/work.py")

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/work.py"]


def test_a_move_onto_an_identical_untracked_file_is_still_a_deletion(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "copy.py").write_text("x = 0\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", "-f", "sub/work.py", "sub/copy.py")

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/work.py"]


def test_reversing_a_move_staged_before_the_session_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", "sub/moved.py", "sub/work.py")

    # One project file at another project path: one entry, as for any rename.
    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/moved.py"]


def test_reversing_a_move_into_notes_staged_before_the_session_is_work(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "analysis-plan.md", ".living/plan.md")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", ".living/plan.md", "analysis-plan.md")

    found = _classes(repo, baseline, tmp_path)

    # The file is back in the project; nothing else says so.
    assert found["work"] == ["analysis-plan.md"]
    assert found["notes"] == [".living/plan.md"]


def test_moving_on_from_a_move_staged_before_the_session_is_no_new_deletion(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "analysis-plan.md", ".living/draft.md")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", ".living/draft.md", ".living/plan.md")

    found = _classes(repo, baseline, tmp_path)

    assert found["work"] == []
    assert found["notes"] == [".living/draft.md", ".living/plan.md"]


def test_deleting_the_new_path_of_an_earlier_move_charges_only_that_path(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "rm", "-q", "-f", "sub/moved.py")

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/moved.py"]


def test_staged_work_at_a_moved_files_old_path_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/.living/plan.md")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "reset", "-q", "HEAD", "--", "sub/work.py")
    (repo / "sub" / "work.py").write_text("x = 'new work'\n")
    _git(repo, "add", "sub/work.py")
    (repo / "sub" / "work.py").unlink()

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/work.py"]


def test_a_staged_rewrite_of_a_moved_file_with_its_file_restored_is_work(
    tmp_path: Path,
) -> None:
    # The index holds new code; the file on disk is put back as it was.
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    original = (repo / "sub" / "moved.py").read_bytes()
    (repo / "sub" / "moved.py").write_text("x = 'staged rewrite'\n")
    _git(repo, "add", "sub/moved.py")
    (repo / "sub" / "moved.py").write_bytes(original)

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/moved.py"]


def test_new_code_committed_at_a_moved_files_old_path_is_work(tmp_path: Path) -> None:
    # Committed, then its file removed: absent on disk, as at the baseline.
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    (repo / "sub" / "work.py").write_text("x = 'committed replacement'\n")
    _git(repo, "add", "sub/work.py")
    _git(repo, "commit", "-q", "-m", "replacement")
    (repo / "sub" / "work.py").unlink()

    assert "sub/work.py" in _classes(repo, baseline, tmp_path)["work"]


def test_staging_or_committing_the_baselines_own_edit_is_no_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'edited before the session'\n")
    _git(repo, "add", "sub/work.py")
    (repo / "sub" / "work.py").write_text("x = 'edited again, unstaged'\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/work.py")
    assert _classes(repo, baseline, tmp_path)["work"] == []
    _git(repo, "commit", "-q", "-m", "the baseline's edit")
    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_committing_what_was_staged_before_the_session_is_no_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'staged before'\n")
    _git(repo, "add", "sub/work.py")
    (repo / "sub" / "work.py").write_text("x = 'unstaged on top'\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "what was staged")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_committing_other_content_with_the_file_restored_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'dirty at the baseline'\n")
    baseline = sfc.build_snapshot(repo)
    kept = (repo / "sub" / "work.py").read_bytes()
    (repo / "sub" / "work.py").write_text("x = 'committed instead'\n")
    _git(repo, "commit", "-q", "-am", "other content")
    (repo / "sub" / "work.py").write_bytes(kept)

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/work.py"]


def test_a_commit_with_no_baseline_is_work(tmp_path: Path) -> None:
    # Stop falls back to collecting with no baseline; commits still count.
    repo = _repo(tmp_path)
    start = int(time.time()) - 5
    (repo / "sub" / "work.py").write_text("x = 'committed'\n")
    _git(repo, "commit", "-q", "-am", "work")

    changes = sfc.collect_session_changes(repo, None, start_ts=start)
    assert "sub/work.py" in changes.work


def test_code_committed_then_deleted_at_a_moved_files_old_path_is_work(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "the staged move")
    (repo / "sub" / "work.py").write_text("x = 'new code'\n")
    _git(repo, "add", "sub/work.py")
    _git(repo, "commit", "-q", "-m", "new code")
    _git(repo, "rm", "-q", "sub/work.py")
    _git(repo, "commit", "-q", "-m", "gone again")

    assert "sub/work.py" in _classes(repo, baseline, tmp_path)["work"]


def test_committing_an_executable_bit_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'dirty'\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "--chmod=+x", "sub/work.py")
    _git(repo, "commit", "-q", "-m", "executable")

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/work.py"]


def test_unstaging_a_staged_edit_is_no_work_but_moves_the_baseline(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'staged'\n")
    _git(repo, "add", "sub/work.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "restore", "--staged", "sub/work.py")

    assert _cli(repo, baseline, tmp_path, "--classes") == ["baseline\tstale"]


def test_staging_the_baselines_file_moves_the_baseline(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'A'\n")
    _git(repo, "add", "sub/work.py")
    (repo / "sub" / "work.py").write_text("x = 'B'\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/work.py")

    assert _cli(repo, baseline, tmp_path, "--classes") == ["baseline\tstale"]


def test_staging_unchanged_bytes_under_a_line_ending_rule_is_no_work(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / ".gitattributes").write_text("*.txt text eol=crlf\n")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-q", "-m", "attributes")
    (repo / "sub" / "notes.txt").write_bytes(b"one\r\ntwo\r\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/notes.txt")
    assert _classes(repo, baseline, tmp_path)["work"] == []
    _git(repo, "commit", "-q", "-m", "notes")
    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_a_copy_into_a_runtime_folder_keeps_the_sources_own_record(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "config", "status.renames", "copies")
    (repo / "z" / ".codex").mkdir(parents=True)
    (repo / "z" / ".codex" / "copy.py").write_text("x = 0\n")
    (repo / "sub" / "work.py").write_text("x = 'modified'\n")
    _git(repo, "add", "-A")
    baseline = sfc.build_snapshot(repo)
    assert baseline["files"]["sub/work.py"]["index"] is not None


def test_many_staged_files_cost_a_fixed_number_of_git_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two git processes per file took seconds for a hundred files.
    repo = _repo(tmp_path)
    for idx in range(100):
        (repo / "sub" / f"f{idx:03d}.py").write_text(f"x = {idx}\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "-A")
    real_run = subprocess.run
    git_calls: list[list[str]] = []

    def counting_run(args: Any, *a: Any, **k: Any) -> Any:
        if isinstance(args, list) and args and args[0] == "git":
            git_calls.append(args)
        return real_run(args, *a, **k)

    monkeypatch.setattr(sfc.subprocess, "run", counting_run)
    assert sfc.collect_session_changes(repo, baseline).work == []
    _git(repo, "commit", "-q", "-m", "all of them")
    assert sfc.collect_session_changes(repo, baseline).work == []
    assert len(git_calls) < 30, [c[3:5] for c in git_calls]


def test_code_committed_on_a_temporary_branch_after_a_staged_move_is_work(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/lib.py")
    start = int(time.time()) - 5
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "--amend", "--no-edit")
    _git(repo, "checkout", "-q", "-b", "scratch")
    (repo / "sub" / "work.py").write_text("x = 'temporary'\n")
    _git(repo, "add", "sub/work.py")
    _git(repo, "commit", "-q", "-m", "temporary work")
    _git(repo, "checkout", "-q", "-")

    changes = sfc.collect_session_changes(repo, baseline, start_ts=start)
    assert "sub/work.py" in changes.work


@pytest.mark.parametrize("name", ['"work.py"', '"unmatched', "line\nbreak"])
def test_names_git_would_unquote_are_hashed_as_written(tmp_path: Path, name: str) -> None:
    # At the root, so the name is the line's first character.
    repo = _repo(tmp_path)
    (repo / "work.py").write_text("x = 'a different file'\n")
    _git(repo, "add", "work.py")
    _git(repo, "commit", "-q", "-m", "a file the unquoted name would mean")
    (repo / name).write_text("x = 'untracked'\n")
    (repo / "plain.py").write_text("x = 'untracked too'\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "-A")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_staging_an_unchanged_symlink_is_no_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    os.symlink("work.py", repo / "sub" / "link.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/link.py")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_staging_an_executable_bit_set_before_the_session_is_no_work(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "config", "core.fileMode", "true")
    os.chmod(repo / "sub" / "work.py", 0o755)
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/work.py")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_staging_within_a_tight_budget_reads_each_file_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "six.py").write_text("x = 1\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/six.py")
    monkeypatch.setenv("MYCELIUM_COLLECT_CONTENT_BUDGET_BYTES", "10")

    assert sfc.collect_session_changes(repo, baseline).work == []


def test_committing_what_was_staged_hashes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The staged entry already proves it; hashing would run clean filters.
    repo = _repo(tmp_path)
    for idx in range(5):
        (repo / "sub" / f"f{idx}.py").write_text(f"x = {idx}\n")
    _git(repo, "add", "-A")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "staged ones")
    real_run = subprocess.run
    hashed: list[Any] = []

    def counting_run(args: Any, *a: Any, **k: Any) -> Any:
        if isinstance(args, list) and "hash-object" in args:
            hashed.append(args)
        return real_run(args, *a, **k)

    monkeypatch.setattr(sfc.subprocess, "run", counting_run)
    assert sfc.collect_session_changes(repo, baseline).work == []
    assert hashed == []


def test_code_committed_on_a_branch_at_a_pre_staged_moves_new_path_is_work(
    tmp_path: Path,
) -> None:
    # HEAD ends where it began; the feature branch holds the new code.
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/new.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "the staged move")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "sub" / "new.py").write_text("x = 'feature work'\n")
    _git(repo, "commit", "-q", "-am", "feature work")
    _git(repo, "checkout", "-q", "-")

    assert _classes(repo, baseline, tmp_path)["work"] != []


def test_content_committed_and_then_reverted_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'dirty'\n")
    baseline = sfc.build_snapshot(repo)
    kept = (repo / "sub" / "work.py").read_bytes()
    (repo / "sub" / "work.py").write_text("x = 'different'\n")
    _git(repo, "commit", "-q", "-am", "different")
    (repo / "sub" / "work.py").write_bytes(kept)
    _git(repo, "commit", "-q", "-am", "back again")

    assert _classes(repo, baseline, tmp_path)["work"] == ["sub/work.py"]


def test_committing_a_deletion_staged_before_the_session_is_no_work(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "rm", "-q", "--cached", "sub/work.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "the staged deletion")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_staging_an_executable_without_file_modes_is_no_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "config", "core.fileMode", "false")
    (repo / "sub" / "run.sh").write_text("echo hi\n")
    os.chmod(repo / "sub" / "run.sh", 0o755)
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "sub/run.sh")
    assert _classes(repo, baseline, tmp_path)["work"] == []
    _git(repo, "commit", "-q", "-m", "script")
    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_a_slow_clean_filter_is_stopped_with_git(tmp_path: Path) -> None:
    # git hash-object runs the filter; the time limit stops both.
    repo = _repo(tmp_path)
    marker = tmp_path / "filter-finished"
    _git(repo, "config", "filter.slow.clean", f"sleep 2; touch '{marker}'; cat")
    (repo / ".gitattributes").write_text("*.dat filter=slow\n")
    (repo / "sub" / "a.dat").write_text("data\n")
    baseline = sfc.build_snapshot(repo)
    comparator = sfc._ContentComparator(repo, baseline, None, None)
    assert comparator.keeps_baseline_bytes("sub/a.dat", baseline["files"]["sub/a.dat"])
    original = sfc._HASH_TIMEOUT_S
    sfc._HASH_TIMEOUT_S = 0.5
    try:
        started = time.monotonic()
        assert comparator.staged_forms(["sub/a.dat"]) == {}
        assert time.monotonic() - started < 1.5
    finally:
        sfc._HASH_TIMEOUT_S = original
    time.sleep(2.5)
    assert not marker.exists()


def test_an_amend_that_restores_an_older_version_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 'second version'\n")
    _git(repo, "commit", "-q", "-am", "second version")
    _git(repo, "mv", "sub/work.py", "sub/.living/work.md")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "restore", "--source=HEAD^", "--staged", "sub/work.py")
    _git(repo, "commit", "-q", "--amend", "--no-edit")

    assert "sub/work.py" in _classes(repo, baseline, tmp_path)["work"]


def test_a_new_file_left_on_a_temporary_branch_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    _git(repo, "checkout", "-q", "-b", "scratch")
    (repo / "sub" / "scratch.py").write_text("x = 'temporary'\n")
    _git(repo, "add", "sub/scratch.py")
    _git(repo, "commit", "-q", "-m", "temporary")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty")

    assert "sub/scratch.py" in _classes(repo, baseline, tmp_path)["work"]


def test_visiting_an_existing_branch_is_no_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "older")
    (repo / "sub" / "work.py").write_text("x = 'older branch'\n")
    _git(repo, "commit", "-q", "-am", "older")
    _git(repo, "checkout", "-q", "-")
    (repo / "sub" / "work.py").write_text("x = 'dirty'\n")
    _git(repo, "add", "sub/work.py")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "what was staged")
    _git(repo, "checkout", "-q", "older")
    _git(repo, "checkout", "-q", "-")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_the_first_commit_of_the_baselines_files_is_no_work(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "work.py").write_text("x = 0\n")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")

    assert _classes(repo, baseline, tmp_path)["work"] == []


def test_antigravity_credit_follows_the_classifier_for_runtime_spellings(
    tmp_path: Path,
) -> None:
    import antigravity_hooks as ag

    (tmp_path / ".mycelium").mkdir()
    for path in (".MYCELIUM/config", ".mycelium/config", ".agents/x.md"):
        expected = path_class.is_edit_work(path) and not path.startswith(".agents/")
        assert ag.earns_activity(tmp_path, Path(path)) == expected, path


def test_a_work_tree_rename_does_not_lend_the_source_entry_to_its_destination(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    lines = "".join(f"line {idx}\n" for idx in range(20))
    (repo / "sub" / "work.py").write_text(lines)
    _git(repo, "commit", "-q", "-am", "twenty lines")
    (repo / "sub" / "work.py").rename(repo / "sub" / "moved.py")
    with (repo / "sub" / "moved.py").open("a") as handle:
        handle.write("appended\n")
    _git(repo, "add", "-N", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    assert "index" not in baseline["files"].get("sub/moved.py", {})
    appended = (repo / "sub" / "moved.py").read_bytes()
    (repo / "sub" / "moved.py").write_text(lines)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "the rename, without the new line")
    (repo / "sub" / "moved.py").write_bytes(appended)

    assert _classes(repo, baseline, tmp_path)["work"] != []


def test_code_applied_with_git_am_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    source = tmp_path / "source"
    _git(tmp_path, "clone", "-q", str(repo), str(source))
    _git(source, "config", "user.email", "test@example.com")
    _git(source, "config", "user.name", "Test")
    _git(source, "rm", "-q", "sub/work.py")
    _git(source, "commit", "-q", "-m", "gone")
    (source / "sub" / "work.py").write_text("x = 'from a patch'\n")
    _git(source, "add", "sub/work.py")
    _git(source, "commit", "-q", "-m", "patch")
    patch = tmp_path / "change.patch"
    patch.write_bytes(subprocess.run(
        ["git", "-C", str(source), "format-patch", "-1", "--stdout"],
        check=True, capture_output=True).stdout)
    _git(repo, "mv", "sub/work.py", "sub/.living/work.md")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "the staged move")
    _git(repo, "am", "-q", str(patch))
    (repo / "sub" / "work.py").unlink()

    assert "sub/work.py" in _classes(repo, baseline, tmp_path)["work"]


def test_a_first_commit_of_other_content_is_work(tmp_path: Path) -> None:
    repo = tmp_path / "fresh"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "work.py").write_text("old\n")
    baseline = sfc.build_snapshot(repo)
    (repo / "work.py").write_text("new\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")
    (repo / "work.py").write_text("old\n")

    assert _classes(repo, baseline, tmp_path)["work"] == ["work.py"]


def test_committed_work_counts_without_a_reflog(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "config", "core.logAllRefUpdates", "false")
    shutil.rmtree(repo / ".git" / "logs")
    (repo / "plan.md").write_text("plan\n")
    _git(repo, "add", "plan.md")
    _git(repo, "commit", "-q", "-m", "plan")
    _git(repo, "mv", "plan.md", ".living/plan.md")
    baseline = sfc.build_snapshot(repo)
    _git(repo, "commit", "-q", "-m", "the staged move")
    (repo / "plan.md").write_text("new content\n")
    _git(repo, "add", "plan.md")
    _git(repo, "commit", "-q", "-m", "new plan")
    (repo / "plan.md").unlink()

    assert "plan.md" in _classes(repo, baseline, tmp_path)["work"]


def test_a_move_staged_before_the_session_brings_nothing_into_scope(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "other" / "work.py").write_text("x = 1\n")
    _git(repo, "add", "other/work.py")
    _git(repo, "commit", "-q", "-m", "other work")
    _git(repo, "rm", "-q", "sub/work.py")
    _git(repo, "mv", "other/work.py", "sub/work.py")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    (repo / "other" / "work.py").write_text("x = 'a sibling recreated it'\n")

    assert _cli(repo, baseline, tmp_path, "--classes", scope=("sub",)) == [
        "baseline\tstale"]


def test_a_siblings_edit_of_a_pre_staged_move_makes_the_baseline_stale(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "other/.living/decisions.md", "other/decisions.md")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    (repo / "other" / "decisions.md").write_text("# decisions\nedited by a sibling\n")

    lines = _cli(repo, baseline, tmp_path, "--classes", scope=("sub",))

    assert lines == ["baseline\tstale"]


def test_a_siblings_second_move_makes_the_baseline_stale(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "other/.living/decisions.md", "other/decisions.md")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    _git(repo, "mv", "other/decisions.md", "other/draft.md")

    assert _cli(repo, baseline, tmp_path, "--classes", scope=("sub",)) == [
        "baseline\tstale"]


def test_committing_a_pre_staged_move_restores_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "mv", "analysis-plan.md", "sub/plan.md")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    _git(repo, "commit", "-q", "-m", "the move, as staged")

    assert _classes(repo, baseline, tmp_path, ("sub",)) == {
        "work": [], "notes": [], "other-notes": []}


def test_git_pairing_a_move_differently_is_no_change(tmp_path: Path) -> None:
    # The same tree and index, shown by git once as a rename and once as a
    # deletion beside an addition, compare equal path by path.
    repo = _repo(tmp_path)
    _git(repo, "mv", "sub/work.py", "sub/moved.py")
    baseline = sfc.build_snapshot(repo)
    raw = baseline["files"].pop("sub/moved.py")
    baseline["files"]["sub/moved.py"] = dict(raw, status="A ", previous_path=None)
    baseline["files"]["sub/work.py"] = {"status": "D ", "previous_path": None, "stat": None}

    assert _cli(repo, baseline, tmp_path, "--classes") == []


def test_an_old_baselines_runtime_reflection_entry_is_no_update(tmp_path: Path) -> None:
    # A baseline from before runtime folders under findings/ were left out.
    repo = _repo(tmp_path)
    scratch = repo / ".living" / "findings" / ".codex"
    scratch.mkdir(parents=True)
    (scratch / "local.json").write_text("{}\n")
    baseline = sfc.build_snapshot(repo)
    baseline["living_files"][".living/findings/.codex/local.json"] = {
        "kind": "file", "size": 3, "sha256": "0" * 64}

    assert sfc.living_changed(repo, baseline) is False


def test_the_activity_file_is_read_as_it_is_written(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    activity = tmp_path / "activity.tmp"
    activity.write_text(path_class.encode_line("\nfile.py") + "\nsub/work.py\n")

    found = sfc.collect_session_changes(repo, baseline, activity_file=activity)

    assert found.work == ["\nfile.py", "sub/work.py"]


def test_a_capped_folder_inside_notes_is_reported_by_its_own_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    repo = _repo(tmp_path)
    log = repo / ".living" / "log"
    log.mkdir()
    for index in range(8):
        (log / f"old-{index}.md").write_text("old\n")
    baseline = sfc.build_snapshot(repo)
    assert ".living/log/" in baseline["overflow_dirs"]
    (log / "another.md").write_text("another session\n")

    seen = sfc.collect_session_changes(repo, baseline)
    hidden = sfc.collect_session_changes(
        repo, baseline, exclude_prefixes=(".mycelium/", ".living/log/"))

    assert seen.notes == [".living/log/"]
    assert (hidden.notes, hidden.baseline_stale) == ([], False)


# --- labelled output survives any file name ---------------------------------


@pytest.mark.parametrize("name", ["\nhello.py", "tab\tname.py", "back\\slash.py",
                                  "a\\nb.py", "cr\rname.py", "plain.py"])
def test_labelled_output_is_one_reversible_line_per_path(tmp_path: Path, name: str) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    (repo / name).write_text("x\n")

    lines = _cli(repo, baseline, tmp_path, "--classes")

    assert [line.partition("\t")[0] for line in lines] == ["work", "baseline"]
    assert path_class.decode_line(lines[0].partition("\t")[2]) == name
    assert path_class.decode_line(path_class.encode_line(name)) == name
    assert "\n" not in path_class.encode_line(name)


# --- the baseline signal ----------------------------------------------------


def _stale(repo: Path, baseline: dict, tmp_path: Path, scope: tuple[str, ...] = ()) -> bool:
    lines = _cli(repo, baseline, tmp_path, "--classes", scope=scope)
    return "baseline\tstale" in lines


def test_nothing_changed_leaves_the_baseline_exact(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    assert _cli(repo, baseline, tmp_path, "--classes", scope=("sub",)) == []


@pytest.mark.parametrize("change", ["work", "notes", "other-notes", "sibling-work",
                                    "sibling-commit"])
def test_any_observed_change_asks_for_a_fresh_baseline(tmp_path: Path, change: str) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    if change == "work":
        (repo / "sub" / "work.py").write_text("x = 1\n")
    elif change == "notes":
        _append(repo / "sub" / ".living" / "learnings.md")
    elif change == "other-notes":
        _append(repo / "other" / ".living" / "learnings.md")
    else:
        (repo / "other" / "analysis.py").write_text("a = 1\n")
        if change == "sibling-commit":
            _git(repo, "add", "other/analysis.py")
            _git(repo, "commit", "-q", "-m", "sibling")

    assert _stale(repo, baseline, tmp_path, ("sub",))
    if change.startswith("sibling"):
        # Seen, but no part of this session.
        assert _classes_only(repo, baseline, tmp_path, ("sub",)) == {
            "work": [], "notes": [], "other-notes": []}


def test_a_runtime_file_under_findings_is_not_a_reflection_file(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    scratch = repo / ".living" / "findings" / ".codex"
    scratch.mkdir(parents=True)
    (scratch / "local.json").write_text("{}\n")
    assert sfc.living_changed(repo, baseline) is False
    (repo / ".living" / "findings" / "result.md").write_text("# finding\n")
    assert sfc.living_changed(repo, baseline) is True


# --- only notes this session's Stop reads are attributed to it --------------


def test_a_siblings_notes_are_not_this_sessions(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    for folder in (repo, repo / "sub", repo / "other"):
        _append(folder / ".living" / "learnings.md")

    found = _classes(repo, baseline, tmp_path, ("sub",))

    assert found == {
        "work": [],
        "notes": [".living/learnings.md", "sub/.living/learnings.md"],
        "other-notes": ["other/.living/learnings.md"],
    }


def test_without_a_scope_every_notes_folder_is_the_sessions(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    for folder in (repo, repo / "sub", repo / "other"):
        _append(folder / ".living" / "learnings.md")
    (repo / "sub" / "work.py").write_text("x = 1\n")

    assert _classes(repo, baseline, tmp_path) == {
        "work": ["sub/work.py"],
        "notes": [".living/learnings.md", "other/.living/learnings.md",
                  "sub/.living/learnings.md"],
        "other-notes": [],
    }


def test_a_file_named_like_the_notes_folder_is_work(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    (repo / "sub" / "x").mkdir()
    (repo / "sub" / "x" / ".living").write_text("a file, not notes\n")
    (repo / "sub" / ".claude").mkdir()
    (repo / "sub" / ".claude" / "scratch.json").write_text("{}\n")

    assert _classes(repo, baseline, tmp_path, ("sub",)) == {
        "work": ["sub/x/.living"], "notes": [], "other-notes": []}


def test_the_log_exclusions_hold_for_notes_in_any_spelling(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    activity = tmp_path / "activity.tmp"
    activity.write_text(".Living/log/2026-12-11.md\n.Living/INDEX.md\n"
                        ".Living/learnings.md\nsub/work.py\n")

    found = _classes(repo, baseline, tmp_path, (), "--activity-file", str(activity),
                     "--exclude-prefix", ".living/log/", "--exclude", ".living/INDEX.md")

    assert found["work"] == ["sub/work.py"]
    assert [path.casefold() for path in found["notes"]] == [".living/learnings.md"]


# --- the hooks keep no pattern of their own ---------------------------------

# Spellings of the notes or runtime folders as a shell pattern or a Python
# substring test, in the hooks that account for a session's changes.
_OWN_RULES = re.compile(
    r"\[Ll\]\[Ii\]"                               # a hand-written any-case .living
    r"|[\"']?\*?/?\.(living|mycelium|claude|codex)/[\"']?\*"   # a shell glob on the folder
    r"|[\"']/\.(living|mycelium|claude|codex)/[\"']"           # a substring test
    r"|\\\.living/"                               # a regular expression on the folder
)
_ACCOUNTING_HOOKS = ("mycelium-stop-check.sh", "mycelium-activity-tracker.sh",
                     "mycelium-hook-lib.sh", "mycelium-read-tracker.sh")
# A cheap test that only skips paths which cannot be notes, before the
# classifier is asked, carries this word on its line.
_PREFILTER = "path_class decides"


@pytest.mark.parametrize("hook", _ACCOUNTING_HOOKS)
def test_accounting_hooks_do_not_classify_paths_themselves(hook: str) -> None:
    offenders = []
    for number, line in enumerate((HOOKS / hook).read_text().splitlines(), 1):
        code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
        if _OWN_RULES.search(code) and _PREFILTER not in line:
            offenders.append(f"{hook}:{number}: {line.strip()}")
    assert not offenders, (
        "these lines decide notes/runtime/project with their own pattern; "
        "use path_class.py (collect --classes, mycelium_classify_paths):\n"
        + "\n".join(offenders)
    )


def test_the_hooks_do_not_list_the_reflection_files_themselves() -> None:
    listing = re.compile(r"learnings\.md[\"',) ]+\s*[\"']decisions\.md")
    for hook in _ACCOUNTING_HOOKS:
        assert not listing.search((HOOKS / hook).read_text()), hook
    source = (SCRIPTS / "session_file_changes.py").read_text()
    assert not listing.search(source)


def test_antigravity_credit_always_asks_the_classifier(tmp_path: Path) -> None:
    import antigravity_hooks as ag

    for relative in ("sub/.living/notes.md", "sub/.Living/notes.md", ".claude/x.json",
                     "sub/.codex/x.json", ".agents/x.json", ".living/learnings.md",
                     "pkg/node_modules/x.js"):
        assert not ag.earns_activity(tmp_path, Path(relative)), relative
    assert ag.earns_activity(tmp_path, Path("sub/work.py"))
    # Every credit decision goes through earns_activity; protected_part is
    # called only there and by the command observer's own rule.
    source = (SCRIPTS / "antigravity_hooks.py").read_text()
    callers = re.findall(r"^def (\w+)\(.*?(?=^def |\Z)", source, flags=re.M | re.S)
    using = []
    for match in re.finditer(r"^def (\w+)\(.*?(?=^def |\Z)", source, flags=re.M | re.S):
        if "protected_part(" in match.group(0) and match.group(1) != "protected_part":
            using.append(match.group(1))
    assert callers and sorted(using) == ["earns_activity", "edit_unobserved"], using


def test_antigravity_credit_agrees_with_the_classifier_outside_agent_folders(
    tmp_path: Path,
) -> None:
    import antigravity_hooks as ag

    for path, _ in _corpus():
        if not path.strip("/") or path.endswith("/"):
            continue
        assert ag.earns_activity(tmp_path, Path(path)) == path_class.is_edit_work(path), path
    # A regular file named like a protected folder is project work.
    for name in (".living", ".mycelium", ".agents"):
        (tmp_path / name).write_text("a file\n")
        assert ag.earns_activity(tmp_path, Path(name)), name
        (tmp_path / name).unlink()
    # Antigravity's own configuration folders are its one addition.
    assert not ag.earns_activity(tmp_path, Path(".agents/rules.md"))


def test_active_recall_asks_the_classifier_what_is_internal(tmp_path: Path) -> None:
    import active_recall

    for path, expected in _corpus():
        if not path.strip("/") or path.endswith("/"):
            continue
        if expected != "project":
            assert active_recall._is_internal_path(path, tmp_path), path
    # Recall adds its own: version control, agent configuration, build debris.
    for path in (".git/config", ".agents/x.md", "node_modules/x.js", "a/b.pyc"):
        assert active_recall._is_internal_path(path, tmp_path), path
    assert not active_recall._is_internal_path("sub/work.py", tmp_path)
    # A regular file named like the notes folder is project work; the folder
    # itself is not.
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / ".living").write_text("a file\n")
    assert not active_recall._is_internal_path("x/.living", tmp_path)
    (tmp_path / ".mycelium").write_text("a file\n")
    assert not active_recall._is_internal_path(".mycelium", tmp_path)
    (tmp_path / ".living").mkdir()
    assert active_recall._is_internal_path(".living", tmp_path)
    assert active_recall._is_internal_path(".living")
