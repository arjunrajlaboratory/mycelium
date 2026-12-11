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

    assert sfc.collect_changes(repo, baseline) == []

    # Unattributed shell edit inside sub/ IS detected.
    (repo / "sub" / "shell_edit.py").write_text("print(1)\n")
    assert sfc.collect_changes(repo, baseline) == ["sub/shell_edit.py"]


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

    assert sfc.collect_changes(repo, baseline, activity_file=activity_file) == [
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
    assert sfc.collect_changes(repo, baseline) == ["sub/deep/inner.py"]


def test_collect_detects_rename_out_of_subproject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    (repo / "sub" / "move_me.py").write_text("z = 1\n")
    _git(repo, "add", "sub/move_me.py")
    _git(repo, "commit", "-q", "-m", "track move_me")

    baseline = _baseline_from(repo, repo / "sub", monkeypatch)
    _git(repo, "mv", "sub/move_me.py", "other/moved.py")

    assert sfc.collect_changes(repo, baseline) == ["other/moved.py"]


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
    assert sfc.collect_changes(repo, baseline) == []

    (untracked_sub / "file-000.txt").write_text("changed\n")
    assert sfc.collect_changes(repo, baseline) == ["untracked_sub/"]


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
    assert sfc.collect_changes(repo, baseline) == ["sub/move_me.py"]


    # Ancestor overflow directory covering subproject alpha must remain visible.
    monkeypatch.setenv("MYCELIUM_UNTRACKED_DIR_FILE_CAP", "4")
    alpha = repo / "projects" / "alpha"
    _notes(alpha)
    for idx in range(6):
        (alpha / f"out-{idx}.txt").write_text(f"d{idx}\n")

    alpha_baseline = sfc.build_snapshot(repo, session_dirs=[str(alpha)])
    assert "projects/" in alpha_baseline["overflow_dirs"]
    (alpha / "out-0.txt").write_text("modified\n")
    assert sfc.collect_changes(repo, alpha_baseline) == ["projects/"]


def _cli_snapshot(repo: Path, session_dir: Path, output: Path, previous: Path | None = None):
    args = [sys.executable, str(Path(sfc.__file__)), "snapshot", "--repo-root", str(repo),
            "--session-dir", str(session_dir), "--output", str(output)]
    if previous is not None:
        args += ["--previous-baseline", str(previous)]
    subprocess.run(args, check=True, capture_output=True, cwd=session_dir,
                   env={k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"})
    return json.loads(output.read_text())


def test_carried_scope_never_narrows(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _notes(repo / "other")
    state = tmp_path / "state"
    state.mkdir()

    # A root session that later runs from sub/ stays unscoped.
    root = _cli_snapshot(repo, repo, state / "root.json")
    assert root["scope_roots"] == []
    after_cd = _cli_snapshot(repo, repo / "sub", state / "cd.json", state / "root.json")
    assert after_cd["nested_living_roots"] == ["sub"]
    assert after_cd["scope_roots"] == []
    (repo / "other" / "unrelated.py").write_text("u = 2\n")
    assert "other/unrelated.py" in sfc.collect_changes(repo, after_cd)

    # A sub/ session keeps its scope, widens to a second subproject it moves
    # into, and becomes unscoped once it runs from outside every subproject.
    sub = _cli_snapshot(repo, repo / "sub", state / "sub.json")
    assert sub["scope_roots"] == ["sub"]
    assert _cli_snapshot(repo, repo / "sub", state / "s2.json", state / "sub.json")["scope_roots"] == ["sub"]
    both = _cli_snapshot(repo, repo / "other", state / "both.json", state / "sub.json")
    assert both["scope_roots"] == ["other", "sub"]
    assert _cli_snapshot(repo, repo, state / "out.json", state / "both.json")["scope_roots"] == []

    # A previous baseline that cannot be read, or one from an earlier runtime
    # without a recorded scope, never narrows to a guess.
    (state / "bad.json").write_text("{not json")
    assert _cli_snapshot(repo, repo / "sub", state / "b.json", state / "bad.json")["scope_roots"] == []
    old = json.loads((state / "sub.json").read_text())
    del old["scope_roots"]
    (state / "old.json").write_text(json.dumps(old))
    assert _cli_snapshot(repo, repo / "sub", state / "o.json", state / "old.json")["scope_roots"] == ["sub"]
    del old["nested_living_roots"]
    (state / "older.json").write_text(json.dumps(old))
    assert _cli_snapshot(repo, repo / "sub", state / "o2.json", state / "older.json")["scope_roots"] == []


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


def test_unreadable_bytes_in_a_previous_baseline_mean_unscoped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    _cli_snapshot(repo, repo / "sub", state / "sub.json")
    data = (state / "sub.json").read_bytes()
    (state / "sub.json").write_bytes(data[:20] + b"\xff" + data[20:])
    assert sfc.load_snapshot(state / "sub.json") is None
    after = _cli_snapshot(repo, repo / "sub", state / "next.json", state / "sub.json")
    assert after["scope_roots"] == []


def test_scope_follows_the_reported_folder_not_the_start_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude Code keeps CLAUDE_PROJECT_DIR at the folder the session started
    # in; a session now running from the root covers the whole repository.
    repo = _repo(tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo / "sub"))
    monkeypatch.chdir(repo / "sub")
    previous = sfc.build_snapshot(repo, [str(repo / "sub")])
    assert previous["scope_roots"] == ["sub"]
    after = sfc.build_snapshot(repo, [str(repo)], previous)
    assert after["scope_roots"] == []
    assert sfc._session_scope_from_anchors(repo, [str(repo)]) == []


def test_collect_widens_scope_to_the_folder_the_session_runs_in_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo / "sub")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    assert baseline["scope_roots"] == ["sub"]
    (repo / "other" / "made.py").write_text("y = 1\n")
    assert sfc.collect_changes(repo, baseline) == []
    assert sfc.collect_changes(
        repo, baseline, session_dirs=[str(repo / "other")]
    ) == ["other/made.py"]
    (repo / "top.py").write_text("t = 1\n")
    assert sfc.collect_changes(repo, baseline, session_dirs=[str(repo)]) == [
        "other/made.py", "top.py"
    ]


def test_root_notes_count_for_a_subproject_session_but_sibling_notes_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo / "sub")
    baseline = sfc.build_snapshot(repo, [str(repo / "sub")])
    _append(repo / ".living" / "learnings.md")
    _append(repo / "other" / ".living" / "learnings.md")
    assert sfc.collect_changes(repo, baseline) == [".living/learnings.md"]


def test_scope_uses_the_folder_spelling_git_reports(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    if not (repo / "SUB").exists():
        pytest.skip("needs a case-insensitive volume")
    assert sfc._session_scope_from_anchors(repo, [str(repo / "SUB")]) == ["sub"]
    assert sfc.discover_nested_living_roots(repo, anchors=[str(repo / "SUB")]) == ["sub"]
