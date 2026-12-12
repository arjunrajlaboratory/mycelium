"""Stop accepts reflection recorded in a subfolder's own ``.living/``.

One repository can hold several projects, each with its own notes folder
(``<repo>/<project>/.living/``). A session started in such a project records
its reflection there, and Stop used to block it because only the root
``.living/`` counted. These tests pin the repaired contract: notes folders on
the path from the session's folder up to the repository root count, nothing
else does, and baselines written by earlier runtimes keep their meaning.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import session_file_changes as sfc  # noqa: E402

HELPER = Path(__file__).parent / "session_file_changes.py"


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
    _notes(repo)
    _notes(repo / "sub")
    _notes(repo / "other")
    (repo / "sub" / "deep" / "deeper").mkdir(parents=True)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture(autouse=True)
def _no_host_project_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite itself may run under a host that exports its own folder.
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


def _baseline_from(repo: Path, folder: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.chdir(folder)
    return sfc.build_snapshot(repo.resolve())


def _append(path: Path) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n### a lesson\n")


# --- discovery ---------------------------------------------------------------


def test_session_folder_and_its_ancestors_are_discovered(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _notes(repo / "sub" / "deep")
    anchor = repo / "sub" / "deep" / "deeper"
    assert sfc.discover_nested_living_roots(repo, [str(anchor)]) == ["sub", "sub/deep"]


def test_root_session_discovers_no_subfolder(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert sfc.discover_nested_living_roots(repo, [str(repo)]) == []


def test_anchor_outside_the_repository_contributes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    outside = tmp_path / "elsewhere"
    _notes(outside)
    assert sfc.discover_nested_living_roots(repo, [str(outside)]) == []


def test_anchor_inside_a_nested_repository_contributes_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / ".git").write_text("gitdir: /nowhere\n")
    assert sfc.discover_nested_living_roots(repo, [str(repo / "sub" / "deep")]) == []


def test_symlinked_notes_folder_is_not_discovered(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    linked = repo / "linked"
    linked.mkdir()
    (linked / ".living").symlink_to(repo / "other" / ".living")
    assert sfc.discover_nested_living_roots(repo, [str(linked)]) == []


def test_symlinked_paths_resolve_on_both_sides(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    # Repository named through the link, anchor named directly, and vice versa.
    assert sfc.discover_nested_living_roots(alias, [str(repo / "sub")]) == ["sub"]
    assert sfc.discover_nested_living_roots(repo, [str(alias / "sub")]) == ["sub"]


def test_missing_anchor_is_ignored(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert sfc.discover_nested_living_roots(repo, [str(repo / "gone"), ""]) == []


def test_default_anchors_are_cwd_and_host_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    assert sfc.discover_nested_living_roots(repo) == []
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo / "sub"))
    assert sfc.discover_nested_living_roots(repo) == ["sub"]
    monkeypatch.chdir(repo / "other")
    assert sfc.discover_nested_living_roots(repo) == ["other", "sub"]


# --- baseline shape ----------------------------------------------------------


def test_root_mapping_stays_root_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path)
    for baseline in (
        _baseline_from(repo, repo / "sub", monkeypatch),
        _living_snapshot(repo, repo / "sub", tmp_path, monkeypatch),
    ):
        # Earlier runtimes compare ``living_files`` exactly; subfolder entries
        # there would read as a change on every check after a rollback.
        assert baseline["living_files"]
        assert all(key.startswith(".living/") for key in baseline["living_files"])
        assert baseline["nested_living_roots"] == ["sub"]
        assert set(baseline["nested_living_files"]) == {
            "sub/.living/learnings.md",
            "sub/.living/decisions.md",
            "sub/.living/conventions.md",
        }


def _living_snapshot(
    repo: Path, folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict:
    monkeypatch.chdir(folder)
    output = tmp_path / "living-reminder-baseline.json"
    sfc.write_living_snapshot(repo.resolve(), output)
    return json.loads(output.read_text())


# --- comparison --------------------------------------------------------------


@pytest.mark.parametrize("taker", ["snapshot", "living-snapshot"])
def test_subfolder_notes_update_counts(
    taker: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    if taker == "snapshot":
        baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    else:
        baseline = _living_snapshot(repo, repo / "sub", tmp_path, monkeypatch)
    assert sfc.living_changed(repo.resolve(), baseline) is False
    (repo / "sub" / "work.py").write_text("print(1)\n")
    assert sfc.living_changed(repo.resolve(), baseline) is False
    _append(repo / "sub" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is True


def test_subfolder_findings_directory_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    target = repo / "sub" / ".living" / "findings" / "result.md"
    target.parent.mkdir(parents=True)
    target.write_text("new\n")
    assert sfc.living_changed(repo.resolve(), baseline) is True


def test_notes_folder_off_the_session_path_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    _append(repo / "other" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is False


def test_root_notes_still_count_for_a_subfolder_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    _append(repo / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is True


def test_check_uses_the_recorded_folders_not_the_current_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    # The session moved to another folder before Stop: the recorded folder is
    # still compared, and the new folder's absence is not read as a change.
    monkeypatch.chdir(repo / "other")
    assert sfc.living_changed(repo.resolve(), baseline) is False
    _append(repo / "other" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is False
    _append(repo / "sub" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is True


def test_baseline_from_an_earlier_runtime_keeps_root_only_meaning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    del baseline["nested_living_roots"]
    del baseline["nested_living_files"]
    _append(repo / "sub" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is False
    _append(repo / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is True


@pytest.mark.parametrize(
    "roots",
    [
        "sub",
        ["../outside"],
        ["/abs"],
        ["sub/"],
        ["sub//x"],
        ["./sub"],
        ["sub/../other"],
        [""],
        [None],
        [7],
        ["sub", "../x"],
    ],
)
def test_malformed_folder_list_falls_back_to_root_only(
    roots: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    baseline["nested_living_roots"] = roots
    _append(repo / "sub" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is False


@pytest.mark.parametrize("files", [None, [], "x", 3])
def test_malformed_folder_state_falls_back_to_root_only(
    files: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    baseline["nested_living_files"] = files
    _append(repo / "sub" / ".living" / "learnings.md")
    assert sfc.living_changed(repo.resolve(), baseline) is False


def test_cli_records_the_hook_folder(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline_path = tmp_path / "baseline.json"
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    subprocess.run(
        [sys.executable, str(HELPER), "snapshot", "--repo-root", str(repo),
         "--output", str(baseline_path)],
        cwd=repo / "sub", env=env, check=True,
    )
    assert json.loads(baseline_path.read_text())["nested_living_roots"] == ["sub"]

    def living_changed_exit() -> int:
        return subprocess.run(
            [sys.executable, str(HELPER), "living-changed", "--repo-root", str(repo),
             "--baseline", str(baseline_path)],
            cwd=repo, env=env, check=False,
        ).returncode

    assert living_changed_exit() == 1
    _append(repo / "sub" / ".living" / "learnings.md")
    assert living_changed_exit() == 0


# --- explicit session folder (hosts whose dispatcher runs hooks from the root) ---


def test_reported_session_folder_is_an_anchor_from_the_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    assert sfc.discover_nested_living_roots(repo) == []
    assert sfc.discover_nested_living_roots(repo, session_dirs=[str(repo / "sub")]) == ["sub"]


@pytest.mark.parametrize("command", ["snapshot", "living-snapshot"])
def test_cli_session_dir_records_the_reported_folder(command: str, tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline_path = tmp_path / "baseline.json"
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    subprocess.run(
        [sys.executable, str(HELPER), command, "--repo-root", str(repo),
         "--session-dir", str(repo / "sub"), "--output", str(baseline_path)],
        cwd=repo, env=env, check=True,
    )
    assert json.loads(baseline_path.read_text())["nested_living_roots"] == ["sub"]


def test_unresolved_repository_path_still_reads_subfolder_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    monkeypatch.chdir(repo / "sub")
    baseline = sfc.build_snapshot(alias)
    assert baseline["nested_living_roots"] == ["sub"]
    assert "sub/.living/learnings.md" in baseline["nested_living_files"]
    _append(repo / "sub" / ".living" / "learnings.md")
    assert sfc.living_changed(alias, baseline) is True


def _collect(repo: Path, baseline: dict, **kwargs) -> list[str]:
    """Collect as Stop does for a session that started where ``baseline`` was taken."""
    scope = sfc._deepest(baseline.get("nested_living_roots") or [])
    return sfc.collect_changes(repo, baseline, scope_roots=scope, **kwargs)


def test_collect_scopes_unattributed_changes_to_session_subproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    repo = _repo(tmp_path)
    (repo / "root_only.txt").write_text("v1\n")
    (repo / "other" / "work.py").write_text("x = 1\n")
    (repo / "sub-extra").mkdir()
    (repo / "sub-extra" / "work.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "track siblings")

    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    assert baseline["nested_living_roots"] == ["sub"]

    # Unattributed mutations outside sub/: tracked edits, sibling .living/,
    # prefix-neighbor sub-extra/, root file, overflow dir, and a commit in other/.
    (repo / "other" / "work.py").write_text("x = 2\n")
    _git(repo, "add", "other/work.py")
    _git(repo, "commit", "-q", "-m", "sibling commit")
    (repo / "other" / "work.py").write_text("x = 3\n")
    _append(repo / "other" / ".living" / "decisions.md")
    (repo / "root_only.txt").write_text("v2\n")
    (repo / "sub-extra" / "work.py").write_text("x = 2\n")
    other_overflow = repo / "other_overflow"
    other_overflow.mkdir()
    for idx in range(5):
        (other_overflow / f"f_{idx}.txt").write_text("x\n")

    # Only the sibling's notes are listed (Stop never counts notes as work).
    assert _collect(repo, baseline) == ["other/.living/decisions.md"]

    # Unattributed shell edit inside sub/ IS detected.
    (repo / "sub" / "shell_edit.py").write_text("print(1)\n")
    assert _collect(repo, baseline) == ["other/.living/decisions.md", "sub/shell_edit.py"]


def test_collect_keeps_explicit_activity_outside_subproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    (repo / "other" / "shared.py").write_text("x = 1\n")
    (repo / "other" / "unrelated.py").write_text("y = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "track other files")

    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    (repo / "other" / "shared.py").write_text("x = 2\n")
    (repo / "other" / "unrelated.py").write_text("y = 2\n")

    activity_file = tmp_path / "activity.tmp"
    activity_file.write_text(f"{repo / 'other' / 'shared.py'}\n", encoding="utf-8")

    assert _collect(repo, baseline, activity_file=activity_file) == [
        "other/shared.py"
    ]


def test_collect_uses_deepest_nested_root_in_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _notes(repo / "sub" / "deep")
    (repo / "sub" / "sibling.py").write_text("a = 1\n")
    (repo / "sub" / "deep" / "inner.py").write_text("b = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "nested deep project")

    baseline = _baseline_from(repo, repo / "sub" / "deep" / "deeper", monkeypatch)
    assert baseline["nested_living_roots"] == ["sub", "sub/deep"]

    (repo / "sub" / "sibling.py").write_text("a = 2\n")
    (repo / "sub" / "deep" / "inner.py").write_text("b = 2\n")
    assert _collect(repo, baseline) == ["sub/deep/inner.py"]


def test_collect_detects_rename_out_of_subproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "move_me.py").write_text("z = 1\n")
    _git(repo, "add", "sub/move_me.py")
    _git(repo, "commit", "-q", "-m", "track move_me")

    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    _git(repo, "mv", "sub/move_me.py", "other/moved.py")

    assert _collect(repo, baseline) == ["other/moved.py"]


def test_collect_own_untracked_overflow_subproject_still_detects_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "6")
    repo = _repo(tmp_path)
    untracked_sub = repo / "untracked_sub"
    _notes(untracked_sub)
    (untracked_sub / ".mycelium").mkdir()
    (untracked_sub / ".mycelium" / "lock").write_text("1\n")
    for idx in range(8):
        (untracked_sub / f"file-{idx:03d}.txt").write_text(f"v{idx}\n")

    baseline = sfc.build_snapshot(repo, session_dirs=[str(untracked_sub)])
    assert baseline["nested_living_roots"] == ["untracked_sub"]
    assert "untracked_sub/" in baseline["overflow_dirs"]

    (untracked_sub / ".mycelium" / "lock").write_text("2\n")
    assert _collect(repo, baseline) == []

    (untracked_sub / "file-000.txt").write_text("changed\n")
    assert _collect(repo, baseline) == ["untracked_sub/"]


def test_collect_detects_committed_rename_out_of_subproject_and_ancestor_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "move_me.py").write_text("z = 1\n")
    _git(repo, "add", "sub/move_me.py")
    _git(repo, "commit", "-q", "-m", "track move_me")

    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    _git(repo, "mv", "sub/move_me.py", "other/moved.py")
    _git(repo, "commit", "-q", "-m", "move out of sub")

    # Normal git log path must report source path sub/move_me.py even when destination is in other/.
    assert _collect(repo, baseline) == ["sub/move_me.py"]


    # Ancestor overflow directory covering subproject alpha must remain visible.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "4")
    alpha = repo / "projects" / "alpha"
    _notes(alpha)
    for idx in range(6):
        (alpha / f"out-{idx}.txt").write_text(f"d{idx}\n")

    alpha_baseline = sfc.build_snapshot(repo, session_dirs=[str(alpha)])
    assert "projects/" in alpha_baseline["overflow_dirs"]
    (alpha / "out-0.txt").write_text("modified\n")
    assert _collect(repo, alpha_baseline) == ["projects/"]


def _cli_snapshot(repo: Path, session_dir: Path, output: Path, scope: Path | None = None):
    args = [sys.executable, str(Path(sfc.__file__)), "snapshot", "--repo-root", str(repo),
            "--session-dir", str(session_dir), "--output", str(output)]
    if scope is not None:
        args += ["--scope-output", str(scope)]
    subprocess.run(args, check=True, capture_output=True, cwd=repo,
                   env={k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"})
    return json.loads(output.read_text())


def test_staged_move_into_a_runtime_folder_still_counts(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "docs").mkdir()
    (repo / "docs" / "x.md").write_text("doc\n")
    _git(repo, "add", "docs/x.md")
    _git(repo, "commit", "-q", "-m", "doc")
    (repo / ".claude").mkdir()
    baseline = sfc.build_snapshot(repo)
    _git(repo, "mv", "docs/x.md", ".claude/x.md")
    assert sfc.collect_changes(repo, baseline) == ["docs/x.md"]


def test_scope_file_records_where_the_session_starts(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    _cli_snapshot(repo, repo / "sub" / "deep", state / "b.json", state / "scope.txt")
    assert (state / "scope.txt").read_text() == "sub\n"
    assert sfc.read_scope_file(state / "scope.txt") == ("sub",)
    _cli_snapshot(repo, repo, state / "b.json", state / "scope.txt")
    assert not (state / "scope.txt").exists()
    (state / "empty.txt").write_text("")
    assert sfc.read_scope_file(state / "empty.txt") == ()

    # Missing, emptied, malformed, undecodable or linked: the whole repository.
    assert sfc.read_scope_file(state / "missing.txt") == ()
    (state / "sep.txt").write_text("a\u2028b\n")
    assert sfc.read_scope_file(state / "sep.txt") == ("a\u2028b",)
    (state / "cr.txt").write_bytes(b"sub\r\n")
    assert sfc.read_scope_file(state / "cr.txt") == ("sub\r",)
    for bad in (b"../up\n", b"/abs\n", b"sub/../other\n", b"s\xffb\n"):
        (state / "bad.txt").write_bytes(bad)
        assert sfc.read_scope_file(state / "bad.txt") == ()
    (state / "real.txt").write_text("sub\n")
    (state / "link.txt").symlink_to(state / "real.txt")
    assert sfc.read_scope_file(state / "link.txt") == ()


def test_scope_comes_from_the_reported_folder_not_the_start_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code keeps CLAUDE_PROJECT_DIR at the folder the session started in.
    repo = _repo(tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo / "sub"))
    monkeypatch.chdir(repo / "sub")
    assert sfc._session_scope_from_anchors(repo, [str(repo)]) == []
    assert sfc._session_scope_from_anchors(repo, [str(repo / "sub")]) == ["sub"]


def test_every_notes_folder_counts_so_a_notes_only_turn_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo / "sub")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    _append(repo / ".living" / "learnings.md")
    _append(repo / "other" / ".living" / "learnings.md")
    assert _collect(repo, baseline) == [
        ".living/learnings.md", "other/.living/learnings.md"
    ]


def test_scope_uses_the_folder_spelling_git_reports(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    # The host reports SUB/; git lists sub/. Matching is case-insensitive, so
    # the session's own work still counts and a sibling's still does not.
    baseline = sfc.build_snapshot(repo)
    (repo / "sub" / "work.py").write_text("w\n")
    (repo / "other" / "work.py").write_text("w\n")
    assert sfc.collect_changes(repo, baseline, scope_roots=("SUB",)) == ["sub/work.py"]
    composed, decomposed = "caf\u00e9", "cafe\u0301"
    assert sfc._in_scope(f"{composed}/x.py", (decomposed,))


def _collect_scoped(repo: Path, baseline: dict, scope: tuple[str, ...]) -> list[str]:
    return sfc.collect_changes(repo, baseline, scope_roots=scope)


def test_notes_folders_in_any_spelling_pass_the_scope(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    baseline = sfc.build_snapshot(repo)
    (repo / "other" / "x").mkdir()
    (repo / "other" / "x" / ".living").write_text("a file, not notes\n")
    (repo / "other" / "y" / ".Living").mkdir(parents=True)
    (repo / "other" / "y" / ".Living" / "n.md").write_text("n\n")
    _append(repo / "other" / ".living" / "learnings.md")
    # A notes folder in another spelling counts (it may be the notes folder
    # on a case-insensitive volume); a file named ``.living`` does not.
    assert _collect_scoped(repo, baseline, ("sub",)) == [
        "other/.living/learnings.md", "other/y/.Living/n.md"]


def test_a_capped_folder_holding_an_accepted_notes_folder_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # After /clear, Claude Code's project folder can be an untracked, capped
    # old project; Stop accepts its notes, so a note there must be seen.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    repo = _repo(tmp_path)
    old = repo / "oldproj"
    _notes(old)
    for idx in range(6):
        (old / f"f{idx}.txt").write_text("x\n")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub"), str(old)])
    assert "oldproj/" in baseline["overflow_dirs"]
    assert "oldproj" in baseline["nested_living_roots"]
    _append(old / ".living" / "learnings.md")
    # Seen as notes: Stop never counts them as work.
    assert _collect_scoped(repo, baseline, ("sub",)) == ["oldproj/.living/"]


def test_a_notes_folder_in_another_spelling_is_seen_outside_the_scope():
    # On a case-insensitive volume Git may track the notes folder as
    # ``.Living``; a notes-only turn there must still move the baseline.
    assert sfc._seen(".Living/learnings.md", ("sub",))
    assert sfc._seen("other/.LIVING/decisions.md", ("sub",))
    assert not sfc._seen("other/.Living", ("sub",))
    assert not sfc._seen("other/x.py", ("sub",))
    # Being notes does not put a path in the scope: the other end of a move
    # is judged by where it lies.
    assert not sfc._in_scope("other/.living/decisions.md", ("sub",))


def _touch_later(path: Path, text: str) -> None:
    # A new size, so the change is seen whatever the clock's resolution.
    assert len(text) != path.stat().st_size
    path.write_text(text)


def test_notes_never_crowd_project_files_out_of_a_capped_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``.living/`` sorts first, so when the fingerprint sampled a capped
    # folder's smallest paths, notes alone could fill the sample and hide
    # every project file. Notes and project files are fingerprinted apart.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    repo = _repo(tmp_path)
    lab = repo / "lab"
    _notes(lab)
    (lab / ".living" / "log").mkdir()
    for idx in range(6):
        (lab / ".living" / "log" / f"{idx}.md").write_text("n\n")
    (lab / "analysis.py").write_text("x = 1\n")
    baseline = sfc.build_snapshot(repo, [str(repo)])
    assert "lab/" in baseline["overflow_dirs"]
    _touch_later(lab / "analysis.py", "x = 20\n")
    assert _collect(repo, baseline) == ["lab/"]


def test_a_notes_only_change_in_a_capped_folder_is_reported_as_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A root session writing notes in an untracked, capped subproject: seen
    # (the baseline moves on) but never project work.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    repo = _repo(tmp_path)
    lab = repo / "lab"
    _notes(lab)
    for idx in range(6):
        (lab / f"f{idx}.txt").write_text("x\n")
    baseline = sfc.build_snapshot(repo, [str(repo)])
    assert "lab/" in baseline["overflow_dirs"]
    _append(lab / ".living" / "learnings.md")
    assert _collect(repo, baseline) == ["lab/.living/"]
    _touch_later(lab / "f0.txt", "yy\n")
    assert _collect(repo, baseline) == ["lab/"]


def test_a_note_edited_anywhere_in_a_capped_notes_folder_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The last of many untracked findings was outside the old sample: its
    # edit was unseen, the carried baseline kept the older note fingerprint,
    # and a later tracked edit was accepted on the strength of that note.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    (repo / "sub" / "work.py").write_text("x = 1\n")
    _git(repo, "add", "sub/work.py")
    _git(repo, "commit", "-q", "-m", "work")
    findings = repo / "sub" / ".living" / "findings"
    findings.mkdir()
    for idx in range(11):
        (findings / f"{idx:03d}.md").write_text("# finding\n")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    assert "sub/.living/findings/" in baseline["overflow_dirs"]
    assert _collect(repo, baseline) == []
    (findings / "010.md").write_text("# finding, revised\n")
    seen = _collect(repo, baseline)
    # Seen, and as notes: every reported path lies inside the notes folder.
    assert seen and all(path.startswith("sub/.living/") for path in seen)
    # The turn's next baseline holds the note edit, so it cannot stand in for
    # notes on a later turn's tracked edit.
    carried = sfc.build_snapshot(repo, [str(repo / "sub")])
    (repo / "sub" / "work.py").write_text("x = 20\n")
    assert _collect(repo, carried) == ["sub/work.py"]


def test_a_project_file_past_the_cap_beside_notes_is_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Notes and project files keep separate fingerprints, each over every
    # listed path: a notes edit past the cap is notes, a project one is work.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "3")
    repo = _repo(tmp_path)
    lab = repo / "lab"
    _notes(lab)
    (lab / ".living" / "log").mkdir()
    for idx in range(8):
        (lab / ".living" / "log" / f"{idx}.md").write_text("n\n")
        (lab / f"f{idx}.txt").write_text("x\n")
    baseline = sfc.build_snapshot(repo, [str(repo)])
    assert "lab/" in baseline["overflow_dirs"]
    assert _collect(repo, baseline) == []
    (lab / ".living" / "log" / "7.md").write_text("n, revised\n")
    assert _collect(repo, baseline) == ["lab/.living/"]
    (lab / "f7.txt").write_text("yy\n")
    assert _collect(repo, baseline) == ["lab/"]


def _capped_projects(repo: Path) -> tuple[Path, Path]:
    """An untracked, capped ``projects/`` holding two subprojects with notes."""
    lab, other = repo / "projects" / "lab", repo / "projects" / "other"
    _notes(lab)
    _notes(other)
    for idx in range(11):
        (lab / f"{idx}.py").write_text("x = 1\n")
    return lab, other


def test_notes_in_a_capped_ancestor_are_reported_under_their_own_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A session in untracked ``projects/lab`` changed only its own notes.
    # The capped folder is ``projects/``, and the change was reported as
    # ``projects/.living/``: a folder that does not exist and is not the
    # session's, so the turn counted as someone else's notes and a later
    # project edit was accepted on the stale baseline.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    lab, other = _capped_projects(repo)
    baseline = sfc.build_snapshot(repo, [str(lab)])
    assert list(baseline["overflow_dirs"]) == ["projects/"]
    scope = sfc._deepest(baseline["nested_living_roots"])
    assert scope == ("projects/lab",)

    _append(lab / ".living" / "learnings.md")
    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert (changes.work, changes.notes, changes.other_notes) == (
        [], ["projects/lab/.living/"], [])

    # The reverse: a sibling's notes never earn this session's credit.
    baseline = sfc.build_snapshot(repo, [str(lab)])
    _append(other / ".living" / "learnings.md")
    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert (changes.work, changes.notes, changes.other_notes) == (
        [], [], ["projects/other/.living/"])

    # Both at once, and a notes folder that appears, are each named.
    _append(lab / ".living" / "decisions.md")
    _notes(repo / "projects" / "third")
    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert changes.work == [] and changes.notes == ["projects/lab/.living/"]
    assert changes.other_notes == ["projects/other/.living/", "projects/third/.living/"]

    # A project file beside them is work, whatever the notes did.
    (lab / "0.py").write_text("x = 20\n")
    assert sfc.collect_session_changes(repo, baseline, scope_roots=scope).work == ["projects/"]


def test_an_accepted_capped_root_gets_no_credit_for_a_notes_folder_below_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``projects`` keeps notes of its own and the session started there. A
    # note written in ``projects/lab/.living`` is not its reflection.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    lab, _ = _capped_projects(repo)
    _notes(repo / "projects")
    baseline = sfc.build_snapshot(repo, [str(repo / "projects")])
    assert list(baseline["overflow_dirs"]) == ["projects/"]
    _append(lab / ".living" / "learnings.md")
    assert _collect(repo, baseline) == ["projects/lab/.living/"]
    _append(repo / "projects" / ".living" / "learnings.md")
    assert _collect(repo, baseline) == ["projects/.living/", "projects/lab/.living/"]


def test_notes_folders_past_the_per_folder_limit_stay_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only so many notes folders are fingerprinted one by one. The further
    # ones share one notes digest, apart from project files: a change there
    # is notes of some folder under the capped one (owner unknown, so never
    # credited to a subproject session), and never work.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    monkeypatch.setattr(sfc, "_NOTES_FOLDERS_PER_DIR", 1)
    repo = _repo(tmp_path)
    lab, other = _capped_projects(repo)
    baseline = sfc.build_snapshot(repo, [str(lab)])
    summary = baseline["overflow_dirs"]["projects/"]["summary"]
    assert list(summary["notes"]) == ["projects/lab/.living"]
    assert summary["notes_more"]["projects/*/.living"][0] == 3
    scope = sfc._deepest(baseline["nested_living_roots"])
    _append(other / ".living" / "learnings.md")
    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert (changes.work, changes.notes, changes.other_notes) == (
        [], [], ["projects/*/.living/"])
    # Project work beside it is still work.
    (lab / "0.py").write_text("x = 20\n")
    assert sfc.collect_session_changes(repo, baseline, scope_roots=scope).work == ["projects/"]


def _labs(repo: Path, names: list[str]) -> None:
    for name in names:
        notes = repo / "projects" / name / ".living"
        notes.mkdir(parents=True)
        (notes / "learnings.md").write_text("# L\n")
        (repo / "projects" / name / "run.py").write_text("x = 1\n")


def test_a_notes_folder_pushed_past_the_per_folder_limit_gets_no_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another folder's arrival reorders which notes folders are tracked one
    # by one; the displaced folder changed nothing.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    monkeypatch.setattr(sfc, "_NOTES_FOLDERS_PER_DIR", 2)
    repo = _repo(tmp_path)
    _labs(repo, ["lab1", "lab2", "lab3"])
    baseline = sfc.build_snapshot(repo, [str(repo / "projects" / "lab2")])
    assert list(baseline["overflow_dirs"]["projects/"]["summary"]["notes"]) == [
        "projects/lab1/.living", "projects/lab2/.living"]
    scope = sfc._deepest(baseline["nested_living_roots"])
    notes = repo / "projects" / "lab0" / ".living"
    notes.mkdir(parents=True)
    (notes / "learnings.md").write_text("# L\n")

    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert (changes.work, changes.notes, changes.other_notes) == (
        [], [], ["projects/*/.living/"])


def test_a_real_folder_named_like_the_overflow_label_gets_no_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "5")
    monkeypatch.setattr(sfc, "_NOTES_FOLDERS_PER_DIR", 1)
    repo = _repo(tmp_path)
    _labs(repo, ["*", "lab1", "lab2"])
    baseline = sfc.build_snapshot(repo, [str(repo / "projects" / "*")])
    scope = sfc._deepest(baseline["nested_living_roots"])
    assert scope == ("projects/*",)
    _append(repo / "projects" / "lab2" / ".living" / "learnings.md")

    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert (changes.work, changes.notes, changes.other_notes) == (
        [], [], ["projects/*/.living/"])
    # Its own notes, tracked by name, are still its own.
    baseline = sfc.build_snapshot(repo, [str(repo / "projects" / "*")])
    _append(repo / "projects" / "*" / ".living" / "learnings.md")
    changes = sfc.collect_session_changes(repo, baseline, scope_roots=scope)
    assert changes.notes == ["projects/*/.living/"]


def test_a_note_in_the_last_of_257_subprojects_is_never_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "10")
    repo = _repo(tmp_path)
    for idx in range(257):
        notes = repo / "projects" / f"p{idx:03d}" / ".living"
        notes.mkdir(parents=True)
        (notes / "learnings.md").write_text("# L\n")
    baseline = sfc.build_snapshot(repo, [str(repo)])
    assert list(baseline["overflow_dirs"]) == ["projects/"]
    assert _collect(repo, baseline) == []
    _append(repo / "projects" / "p256" / ".living" / "learnings.md")
    changes = sfc.collect_session_changes(repo, baseline)
    assert changes.work == [] and changes.all_paths() == ["projects/*/.living/"]
    _append(repo / "projects" / "p000" / ".living" / "learnings.md")
    assert sfc.collect_session_changes(repo, baseline).all_paths() == [
        "projects/*/.living/", "projects/p000/.living/"]
