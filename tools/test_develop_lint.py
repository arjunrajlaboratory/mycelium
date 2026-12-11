"""Tests for the branch-scoped development lint. Synthetic repositories only."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("develop_lint.py")
SPEC = importlib.util.spec_from_file_location("develop_lint", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
develop_lint = importlib.util.module_from_spec(SPEC)
sys.modules["develop_lint"] = develop_lint
SPEC.loader.exec_module(develop_lint)

RULE = (
    "Run the adversarial reviewer on the whole branch before asking Codex "
    "for its first external review of the change."
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "lint@example.invalid")
    _git(root, "config", "user.name", "Lint Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "skills" / "core").mkdir(parents=True)
    (root / "skills" / "core" / "SKILL.md").write_text(f"# Core\n\n{RULE}\n")
    (root / "skills" / "core" / "scripts").mkdir()
    (root / "skills" / "core" / "scripts" / "old.py").write_text(
        "import os\nsame = os.path.realpath('a') == os.path.realpath('b')\n"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "feature")
    return root


def _rules(repo: Path) -> list[tuple[str, str]]:
    return [(f.path, f.rule) for f in develop_lint.lint(repo, "main")]


def test_clean_branch_has_no_findings_and_ignores_existing_code(repo: Path) -> None:
    # old.py already compares paths as text; only added lines are linted.
    (repo / "skills" / "core" / "scripts" / "new.py").write_text("x = 1\n")
    assert _rules(repo) == []
    assert develop_lint.main(["--repo", str(repo), "--base", "main"]) == 0


@pytest.mark.parametrize("line", [
    "if Path(a).resolve() == Path(b).resolve():",
    "inside = os.path.realpath(p) == root_real",
    "if root_real != os.path.realpath(cur):",
    "same = os.path.abspath(x) == os.path.abspath(y)",
    "if str(a.resolve()) == b:",
    "if a.resolve().as_posix() == b:",
    "inside = str(p.resolve()).startswith(str(root.resolve()))",
    "inside = os.path.realpath(p).startswith(root)",
])
def test_path_text_comparison_is_flagged(repo: Path, line: str) -> None:
    (repo / "skills" / "core" / "scripts" / "new.py").write_text(f"{line}\n    pass\n")
    assert _rules(repo) == [("skills/core/scripts/new.py", "path-text-compare")]


@pytest.mark.parametrize("line", [
    "target = Path(a).resolve()",
    "if same_file(a, b):",
    "# realpath(a) == realpath(b) in a comment is not code",
    "same = os.path.realpath(a) == root  # develop-lint: allow path-text-compare",
])
def test_path_text_comparison_negatives(repo: Path, line: str) -> None:
    (repo / "skills" / "core" / "scripts" / "new.py").write_text(f"{line}\n")
    assert _rules(repo) == []


def test_tests_may_compare_resolved_paths(repo: Path) -> None:
    (repo / "skills" / "core" / "scripts" / "test_new.py").write_text(
        "assert Path(a).resolve() == Path(b).resolve()\n"
    )
    assert _rules(repo) == []


def test_modified_tracked_file_reports_the_added_line_number(repo: Path) -> None:
    old = repo / "skills" / "core" / "scripts" / "old.py"
    old.write_text(old.read_text() + "x = 1\nok = Path(a).resolve() == b\n")
    findings = develop_lint.lint(repo, "main")
    assert [(f.rule, f.line) for f in findings] == [("path-text-compare", 4)]


def test_committed_changes_on_the_branch_are_linted(repo: Path) -> None:
    (repo / "skills" / "core" / "scripts" / "new.py").write_text(
        "def _atomic_write(path, text):\n    pass\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feature")
    assert _rules(repo) == [("skills/core/scripts/new.py", "local-atomic-writer")]


def test_atomic_writer_in_its_home_module_is_allowed(repo: Path) -> None:
    home = repo / "skills" / "core" / "scripts" / "mycelium_locks.py"
    home.write_text("def atomic_write_text(path, text):\n    pass\n")
    assert _rules(repo) == []


def test_copied_rule_sentence_is_flagged(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    # Re-wrapped and bulleted, but the same sentence.
    wrapped = RULE.replace(" before ", "\n  before ")
    (other / "SKILL.md").write_text(f"# Develop\n\n- **Note.** {wrapped}\n")
    findings = develop_lint.lint(repo, "main")
    assert [(f.path, f.rule) for f in findings] == [("skills/develop/SKILL.md", "copied-rule")]
    assert "skills/core/SKILL.md" in findings[0].message


def test_short_or_new_sentences_and_other_docs_are_not_flagged(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    (other / "SKILL.md").write_text(
        "Run the adversarial reviewer.\n\n"
        "This sentence is new and has more than twelve words in it for the check.\n"
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "notes.md").write_text(f"{RULE}\n")
    (repo / "CHANGELOG.md").write_text(f"{RULE}\n")
    assert _rules(repo) == []


def test_copied_rule_can_be_allowed(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    (other / "SKILL.md").write_text(f"{RULE} <!-- develop-lint: allow copied-rule -->\n")
    assert _rules(repo) == []


def test_main_exits_one_with_findings_and_two_without_git(repo: Path, tmp_path: Path) -> None:
    (repo / "skills" / "core" / "scripts" / "new.py").write_text("a.resolve() == b\n")
    assert develop_lint.main(["--repo", str(repo), "--base", "main"]) == 1
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    assert develop_lint.main(["--repo", str(not_a_repo), "--base", "main"]) == 2
    assert develop_lint.main(["--repo", str(repo), "--base", "no-such-ref"]) == 2


def test_async_atomic_writer_is_flagged(repo: Path) -> None:
    (repo / "skills" / "core" / "scripts" / "new.py").write_text(
        "async def _atomic_write(path, text):\n    pass\n"
    )
    assert _rules(repo) == [("skills/core/scripts/new.py", "local-atomic-writer")]


def test_copied_rule_directly_under_a_heading_or_list_item_is_flagged(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    (other / "SKILL.md").write_text(f"## Paths\n{RULE}\n- An unpunctuated item\n- {RULE}\n")
    findings = develop_lint.lint(repo, "main")
    assert [(f.line, f.rule) for f in findings] == [(2, "copied-rule"), (4, "copied-rule")]


def test_non_ascii_tracked_path_is_linted(repo: Path) -> None:
    folder = repo / "skills" / "caf\u00e9"
    folder.mkdir()
    doc = folder / "old.md"
    doc.write_text("# Old\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "non-ascii")
    doc.write_text(f"# Old\n\n{RULE}\n")
    assert _rules(repo) == [("skills/caf\u00e9/old.md", "copied-rule")]


def test_added_line_starting_with_plus_plus_is_not_a_header(repo: Path) -> None:
    code = repo / "skills" / "core" / "scripts" / "new.py"
    code.write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "new")
    code.write_text("x = 1\n++ y\nok = a.resolve() == b\n")
    assert _rules(repo) == [("skills/core/scripts/new.py", "path-text-compare")]


def test_user_diff_display_settings_do_not_hide_changes(repo: Path) -> None:
    _git(repo, "config", "diff.noprefix", "true")
    _git(repo, "config", "diff.mnemonicPrefix", "true")
    old = repo / "skills" / "core" / "scripts" / "old.py"
    old.write_text(old.read_text() + "ok = a.resolve() == b\n")
    assert _rules(repo) == [("skills/core/scripts/old.py", "path-text-compare")]


def test_tracked_path_with_a_space_is_linted(repo: Path) -> None:
    spaced = repo / "skills" / "core" / "scripts" / "my module.py"
    spaced.write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "spaced")
    spaced.write_text("x = 1\nok = a.resolve() == b\n")
    assert _rules(repo) == [("skills/core/scripts/my module.py", "path-text-compare")]


def test_editing_one_line_of_a_wrapped_sentence_into_a_copy_is_flagged(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    doc = other / "SKILL.md"
    first, second = RULE.split(" before ")
    doc.write_text(f"# Develop\n\n{first}\nbefore something else entirely.\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "near copy")
    doc.write_text(f"# Develop\n\n{first}\nbefore {second}\n")
    # Compare with the commit holding the near copy, so only line 4 changed.
    findings = develop_lint.lint(repo, "HEAD")
    assert [(f.path, f.line, f.rule) for f in findings] == [
        ("skills/develop/SKILL.md", 4, "copied-rule")]


def test_unchanged_copied_sentence_next_to_an_edit_is_not_flagged(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    doc = other / "SKILL.md"
    doc.write_text(f"# Develop\n\n{RULE}\nA short line.\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "existing copy")
    doc.write_text(f"# Develop\n\n{RULE}\nA short line, edited.\n")
    assert develop_lint.lint(repo, "HEAD") == []


def test_inter_hunk_context_does_not_shift_line_numbers(repo: Path) -> None:
    _git(repo, "config", "diff.interHunkContext", "10")
    code = repo / "skills" / "core" / "scripts" / "new.py"
    code.write_text("".join(f"x{i} = {i}\n" for i in range(10)))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ten lines")
    lines = code.read_text().splitlines()
    lines[1] = "y = 1"
    lines[5] = "ok = a.resolve() == b"
    code.write_text("\n".join(lines) + "\n")
    findings = develop_lint.lint(repo, "HEAD")
    assert [(f.rule, f.line) for f in findings] == [("path-text-compare", 6)]


def test_a_copied_rule_waiver_covers_only_its_own_sentence(repo: Path) -> None:
    other = repo / "skills" / "develop"
    other.mkdir()
    second = ("Keep the corpus of every reviewer input so that later changes are "
              "checked against all of the earlier answers.")
    (repo / "skills" / "core" / "SKILL.md").write_text(f"# Core\n\n{RULE}\n\n{second}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "two rules")
    (other / "SKILL.md").write_text(
        f"{RULE} <!-- develop-lint: allow copied-rule -->\n{second}\n")
    findings = develop_lint.lint(repo, "HEAD")
    assert [(f.line, f.rule) for f in findings] == [(2, "copied-rule")]


def test_quoted_path_keeps_its_utf8_characters(repo: Path) -> None:
    folder = repo / "skills" / 'qu"ote café'
    folder.mkdir()
    doc = folder / "old.md"
    doc.write_text("# Old\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "quoted")
    doc.write_text(f"# Old\n\n{RULE}\n")
    assert develop_lint.lint(repo, "HEAD")[0].path == 'skills/qu"ote café/old.md'
