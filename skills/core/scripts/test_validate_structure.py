"""Tests for mycelium repository structure validation.

Focused on ``check_entry_heading_levels``, which turns a previously silent
failure into a reported one: an append-only knowledge log whose entries use a
heading level no ``generate_index.py`` parser recognises is indexed as zero
entries with no error anywhere (issue #76).
"""

from pathlib import Path

import pytest

import generate_index as gi
from validate_structure import (
    ENTRY_HEADING_PREFIX,
    ValidationResult,
    check_entry_heading_levels,
)


def _living(tmp_path: Path, **files: str) -> Path:
    """Create ``.living/`` under tmp_path containing the given files."""
    living = tmp_path / ".living"
    living.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (living / name.replace("_", ".")).write_text(content, encoding="utf-8")
    return tmp_path


def _errors(target_dir: Path) -> list[str]:
    """Run the check and return its errors, asserting it emits no warnings.

    The check reports at error severity: a repo whose knowledge is missing from
    INDEX.md must fail validation, not merely mention it.
    """
    result = ValidationResult()
    check_entry_heading_levels(target_dir, result)
    assert result.warnings == [], f"unexpected warnings: {result.warnings}"
    return result.errors


# ---------------------------------------------------------------------------
# Positive cases — mislevelled entries must be reported
# ---------------------------------------------------------------------------


def test_dated_h2_entry_in_decisions_is_flagged(tmp_path: Path) -> None:
    """The exact reproduction from issue #76 is no longer silent."""
    target = _living(
        tmp_path,
        decisions_md=(
            "# Decisions\n\n"
            "## [2026-08-25] Example decision\n\n"
            "**Context**: copied verbatim from the template\n"
            "**Decision**: use the template's heading level\n"
        ),
    )
    errors = _errors(target)
    assert len(errors) == 1
    assert "decisions.md" in errors[0]


def test_dated_h2_entry_in_learnings_is_flagged(tmp_path: Path) -> None:
    """learnings.md is subject to the same parser contract as decisions.md."""
    target = _living(
        tmp_path,
        learnings_md="# Learnings\n\n## [2026-08-25] A learning\n\n**Category**: gotcha\n",
    )
    errors = _errors(target)
    assert len(errors) == 1
    assert "learnings.md" in errors[0]


def test_error_states_the_required_heading_level_and_line_numbers(
    tmp_path: Path,
) -> None:
    """The message has to be actionable without reading generate_index.py."""
    target = _living(
        tmp_path,
        decisions_md="# Decisions\n\n## [2026-08-25] Example decision\n\nbody\n",
    )
    (error,) = _errors(target)
    assert ENTRY_HEADING_PREFIX.strip() in error
    assert "line 3" in error


def test_mixed_levels_are_flagged_even_though_some_entries_parse(
    tmp_path: Path,
) -> None:
    """A partially-correct file is the sneakiest case: the count looks healthy."""
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-08-01] Parsed fine\n\nbody\n\n"
            "## [2026-08-25] Silently dropped\n\nbody\n"
        ),
    )
    (error,) = _errors(target)
    assert "learnings.md" in error
    assert "line 7" in error


def test_dated_h4_entry_is_flagged(tmp_path: Path) -> None:
    """Any level other than the parser's is dropped, not just ``##``."""
    target = _living(
        tmp_path,
        decisions_md="# Decisions\n\n#### [2026-08-25] Too deep\n\nbody\n",
    )
    assert len(_errors(target)) == 1


def test_bare_date_entry_without_brackets_is_flagged(tmp_path: Path) -> None:
    """Entries are also written without surrounding brackets."""
    target = _living(
        tmp_path,
        learnings_md="# Learnings\n\n## 2026-08-25 Bare date entry\n\nbody\n",
    )
    assert len(_errors(target)) == 1


def test_tab_separated_h3_is_flagged_because_parsers_need_a_literal_space(
    tmp_path: Path,
) -> None:
    """The check mirrors the parsers, which match the literal prefix '### '."""
    target = _living(
        tmp_path,
        learnings_md="# Learnings\n\n###\t[2026-08-25] Tab separated\n",
    )
    path = tmp_path / ".living" / "learnings.md"
    count, _ = gi.count_headers_and_topics(path, "learnings")
    assert count == 0, "precondition: the parser does not read this heading"
    assert len(_errors(target)) == 1


def test_both_logs_are_reported_independently(tmp_path: Path) -> None:
    target = _living(
        tmp_path,
        learnings_md="## [2026-08-25] One\n",
        decisions_md="## [2026-08-25] Two\n",
    )
    errors = _errors(target)
    assert len(errors) == 2
    assert {"learnings.md" in e for e in errors} == {True, False}


# ---------------------------------------------------------------------------
# Negative cases — correct or unrelated markdown must stay silent
# ---------------------------------------------------------------------------


def test_correctly_levelled_entries_are_not_flagged(tmp_path: Path) -> None:
    target = _living(
        tmp_path,
        learnings_md="# Learnings\n\n### [2026-08-25] Fine\n\n**Tags**: [a]\n",
        decisions_md="# Decisions\n\n### [2026-08-25] Fine\n\n**Tags**: [a]\n",
    )
    assert _errors(target) == []


def test_undated_h2_context_headings_are_not_flagged(tmp_path: Path) -> None:
    """``## Learnings`` and similar structural headings are legitimate."""
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "## Older entries\n\n"
            "### [2026-08-25] Fine\n\n"
            "#### Sub-detail\n\nbody\n"
        ),
    )
    assert _errors(target) == []


@pytest.mark.parametrize(
    "heading",
    [
        "   ## [2026-08-01] Three spaces, h2",
        "  ### [2026-08-01] Two spaces, canonical level",
        " #### [2026-08-01] One space, h4",
    ],
)
def test_indented_entry_headings_are_flagged(tmp_path: Path, heading: str) -> None:
    """CommonMark allows up to three spaces before an ATX heading.

    The parsers match a column-1 prefix, so an indented entry — even at the
    canonical ``###`` level — is absent from INDEX.md. That is precisely the
    silent failure this check exists to surface, so it must be reported.
    """
    target = _living(
        tmp_path, learnings_md=f"# Learnings\n\n{heading}\n**Tags**: [t]\n"
    )
    path = tmp_path / ".living" / "learnings.md"
    count, _ = gi.count_headers_and_topics(path, "learnings")
    assert count == 0, "precondition: the parser cannot read this heading"
    assert len(_errors(target)) == 1


def test_four_space_indent_is_a_code_block_not_a_heading(tmp_path: Path) -> None:
    """Four spaces is an indented code block in CommonMark, so it is content."""
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-08-01] Real\n\n"
            "    ## [2026-01-01] Indented code, not an entry\n"
        ),
    )
    assert _errors(target) == []


@pytest.mark.parametrize(
    "heading",
    [
        "## Archive (entries before 2025-01-01)",
        "## Sprint 2026-04-01 retro",
        "## Migrated from old repo on 2026-01-15",
        "## Entries 2025-01-01 through 2025-12-31",
    ],
)
def test_structural_headings_merely_mentioning_a_date_are_not_flagged(
    tmp_path: Path, heading: str
) -> None:
    """An entry heading leads with its date; a prose heading merely contains one.

    Treating any date-bearing heading as an entry made real section headings a
    hard validation failure, and the migration then rewrote them into fake
    entries that shifted every real entry's ID.
    """
    target = _living(
        tmp_path,
        learnings_md=f"# Learnings\n\n{heading}\n\n### [2026-04-01] Real\n",
    )
    assert _errors(target) == []


def test_dated_headings_inside_fenced_code_blocks_are_ignored(
    tmp_path: Path,
) -> None:
    """A learning that documents the entry format must not flag itself."""
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-08-25] How to write an entry\n\n"
            "**Resolution**: use this shape:\n\n"
            "```markdown\n"
            "## [YYYY-MM-DD] Wrong level, shown as an example\n"
            "```\n"
        ),
    )
    assert _errors(target) == []


def test_tilde_fenced_code_blocks_are_ignored(tmp_path: Path) -> None:
    target = _living(
        tmp_path,
        decisions_md=(
            "### [2026-08-25] Real entry\n\n"
            "~~~\n## [2026-01-01] Example inside a tilde fence\n~~~\n"
        ),
    )
    assert _errors(target) == []


def test_longer_fence_is_not_closed_by_a_shorter_inner_run(
    tmp_path: Path,
) -> None:
    """CommonMark 4.5: a closing fence must be at least as long as the opener.

    A four-backtick fence is the normal way to document a triple-backtick block.
    Treating the inner ``` as a close made the example heading inside it a hard
    validation failure, and the migrator then rewrote it.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Documenting a fenced example\n\n"
            "````markdown\n"
            "```\n"
            "## [2026-01-01] Example heading, not an entry\n"
            "```\n"
            "````\n"
        ),
    )
    assert _errors(target) == []


def test_shorter_opener_is_closed_by_a_longer_run(tmp_path: Path) -> None:
    """A longer run does close a shorter opener, so the file keeps being checked."""
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real\n\n"
            "```\n## [2026-01-01] Example\n````\n\n"
            "## [2026-08-26] Genuinely mislevelled\n"
        ),
    )
    (error,) = _errors(target)
    assert "line 7" in error


def test_fence_line_carrying_an_info_string_does_not_close(
    tmp_path: Path,
) -> None:
    """Only a bare run closes a fence; ```` ```python ```` inside one is content."""
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real\n\n"
            "````\n"
            "```python\n"
            "## [2026-01-01] Example\n"
            "```\n"
            "````\n"
        ),
    )
    assert _errors(target) == []


def test_unclosed_fence_is_reported_rather_than_swallowing_entries(
    tmp_path: Path,
) -> None:
    """A missed opener must never silently skip the rest of the file.

    Container nesting this code does not model can still leave a fence open. If
    that happens the remainder went unchecked, which is exactly the silent
    failure this validator exists to surface — so say so.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real\n\n"
            "```markdown\n"
            "## [2026-01-01] Example\n"
            "\n"
            "## [2026-08-26] Never checked, fence never closed\n"
        ),
    )
    (error,) = _errors(target)
    assert "unclosed" in error.lower()
    assert "line 3" in error


@pytest.mark.parametrize(
    "opener,closer",
    [
        ("- ```markdown", "  ```"),
        ("* ```", "  ```"),
        ("+ ```markdown", "  ```"),
        ("1. ```markdown", "   ```"),
        # A blockquoted fence closes inside the quote; see the depth tests.
        ("> ```markdown", "> ```"),
    ],
)
def test_fence_opened_after_a_container_marker_is_recognized(
    tmp_path: Path, opener: str, closer: str
) -> None:
    """A fence can open on the same line as a list or blockquote marker.

    Missing that opener does double damage: the illustrative heading inside is
    reported and rewritten, and the fence's own closer is then mistaken for a
    new opener, silently swallowing every genuine entry after it.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real entry\n\n"
            f"{opener}\n"
            "  ## [2026-01-01] Example, not an entry\n"
            f"{closer}\n\n"
            "## [2026-08-26] Genuine legacy entry\n"
            "**Tags**: [t]\n\n"
            "## [2026-08-27] Another genuine legacy entry\n"
        ),
    )
    (error,) = _errors(target)
    # The two real entries are found; the example inside the fence is not.
    assert "line 7" in error and "line 10" in error
    assert "line 4" not in error


@pytest.mark.parametrize("closer_indent", [0, 2, 3, 5])
def test_closer_within_three_spaces_of_its_opener_closes(
    tmp_path: Path, closer_indent: int
) -> None:
    """CommonMark 4.5: a closer may be indented up to three spaces past its
    container, which for a ``- `` list item's fence means columns 2 through 5."""
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real\n\n"
            "- ```markdown\n"
            "  ## [2026-01-01] Example\n"
            f"{' ' * closer_indent}```\n\n"
            "### [2026-08-26] Fine\n"
        ),
    )
    assert _errors(target) == []


def test_closer_indented_past_its_container_is_content_not_a_close(
    tmp_path: Path,
) -> None:
    """Four spaces past the opener is indented content, so the fence stays open.

    Accepting arbitrary whitespace let a documented indented fence marker end
    the block early, which then reported the illustrative headings after it as
    real entries. Staying open is reported instead — visibly, and without ever
    mistaking documentation for an entry.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real\n\n"
            "- ```markdown\n"
            "  ## [2026-01-01] Example\n"
            "      ```\n"
        ),
    )
    (error,) = _errors(target)
    assert "unclosed" in error.lower() and "line 3" in error


def test_indented_fence_marker_inside_a_top_level_block_is_content(
    tmp_path: Path,
) -> None:
    """Documenting an indented fence must not end the block that documents it."""
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] How to write an indented fence\n\n"
            "```markdown\n"
            "    ```\n"
            "    ## [2026-01-01] Example inside the documented block\n"
            "    ```\n"
            "```\n\n"
            "### [2026-08-26] Fine\n"
        ),
    )
    assert _errors(target) == []


@pytest.mark.parametrize(
    "opener,closer",
    [
        ("> ```markdown", "> ```"),
        ("> ```", ">```"),
        ("> - ```markdown", "  > ```"),
    ],
)
def test_blockquoted_fence_is_closed_by_a_blockquoted_closer(
    tmp_path: Path, opener: str, closer: str
) -> None:
    """Openers accept a blockquote marker, so closers must too.

    Otherwise every blockquoted example block reads as unclosed: genuine entries
    after it go unchecked and the migrator refuses the whole log.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Real\n\n"
            f"{opener}\n"
            "> ## [2026-01-01] Example\n"
            f"{closer}\n\n"
            "### [2026-08-26] Fine\n"
        ),
    )
    assert _errors(target) == []


def test_blockquoted_marker_does_not_close_a_top_level_fence(
    tmp_path: Path,
) -> None:
    """A closer must sit at the opener's blockquote depth.

    Accepting any number of ``>`` independently of the opener let a top-level
    block containing ``> ``` `` as an example be closed by that example line.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Anchor\n\n"
            "```markdown\n"
            "> ```\n"
            "## [2026-01-01] Example\n"
            "```\n\n"
            "## [2026-08-26] Genuine legacy\n"
        ),
    )
    (error,) = _errors(target)
    assert "line 8" in error
    assert "line 5" not in error


def test_blockquoted_opener_is_not_closed_at_a_different_depth(
    tmp_path: Path,
) -> None:
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Anchor\n\n"
            "> ```markdown\n"
            "> ## [2026-01-01] Example\n"
            "```\n"
        ),
    )
    (error,) = _errors(target)
    assert "unclosed" in error.lower()


def test_tab_prefixed_marker_does_not_close_a_top_level_fence(
    tmp_path: Path,
) -> None:
    """Markdown expands a tab to the next four-column stop.

    Measuring Python character offsets treated ``\t``` `` as column 1, so it
    closed a top-level fence although Markdown puts the marker at column 4 and
    treats it as fenced content.
    """
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Anchor\n\n"
            "```markdown\n"
            "\t```\n"
            "## [2026-01-01] Example\n"
            "```\n\n"
            "## [2026-08-26] Genuine legacy\n"
        ),
    )
    (error,) = _errors(target)
    assert "line 8" in error
    assert "line 5" not in error


def test_a_different_fence_marker_does_not_close_an_open_fence(
    tmp_path: Path,
) -> None:
    """Only the marker that opened a fence closes it, so nesting stays inert."""
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-25] Documenting the format\n\n"
            "```markdown\n"
            "~~~\n"
            "## [2026-01-01] Still inside the outer fence\n"
            "~~~\n"
            "```\n"
        ),
    )
    assert _errors(target) == []


def test_entries_after_a_closed_fence_are_still_checked(tmp_path: Path) -> None:
    """Fence skipping must not swallow the rest of the file."""
    target = _living(
        tmp_path,
        learnings_md=(
            "### [2026-08-01] Documented\n\n"
            "```markdown\n## [2026-01-01] Example\n```\n\n"
            "## [2026-08-25] Real mislevelled entry\n"
        ),
    )
    (error,) = _errors(target)
    assert "line 7" in error


def test_empty_and_missing_logs_are_not_flagged(tmp_path: Path) -> None:
    target = _living(tmp_path, learnings_md="")
    assert _errors(target) == []


def test_absent_living_directory_is_not_flagged(tmp_path: Path) -> None:
    """This check owns heading levels only; a missing .living/ is another check."""
    assert _errors(tmp_path) == []


def test_other_living_files_are_not_subject_to_the_check(tmp_path: Path) -> None:
    """conventions.md is parsed at ``##`` on purpose, so it must stay silent."""
    target = _living(
        tmp_path,
        conventions_md="# Conventions\n\n## [2026-08-25] A convention\n\nbody\n",
    )
    assert _errors(target) == []


# ---------------------------------------------------------------------------
# Learnings without a valid mitigation_type
# ---------------------------------------------------------------------------
#
# Whatever instruction led to a learning (the post-action directive, a
# convention pack's checklist, a hand-written note), an entry with no valid
# mitigation_type is skipped by harden and miscounted by detect_recurrence.
# Validation checks the output, so no wording of an instruction can bypass it.


def _mitigation_warnings(target_dir: Path) -> list[str]:
    from validate_structure import check_learning_mitigation_types

    result = ValidationResult()
    check_learning_mitigation_types(target_dir, result)
    assert result.errors == [], result.errors  # legacy repos must not fail
    return result.warnings


def test_untyped_and_invalid_learnings_are_reported(tmp_path: Path) -> None:
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] Typed\n\n**mitigation_type**: convention\n\n"
            "### [2026-10-02] Untyped\n\n**Category**: gotcha\n\n"
            "### [2026-10-03] Invalid\n\n**mitigation_type**: maybe-later\n\n"
            "## [2025-01-01] Legacy untyped\n\n**Category**: tip\n"
        ),
    )
    warnings = _mitigation_warnings(target)
    assert len(warnings) == 1
    assert "3 learnings" in warnings[0]
    assert "Untyped" in warnings[0] and "Invalid" in warnings[0] and "Legacy untyped" in warnings[0]
    assert "Typed" not in warnings[0].replace("Untyped", "")
    # The warning carries the template's rule, so the fix needs no lookup.
    assert "otherwise convention if a .living/conventions.md entry covers it" in warnings[0]


def test_fully_typed_learnings_pass_quietly(tmp_path: Path) -> None:
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] A\n\n**mitigation_type**: structural\n\n"
            "### [2026-10-02] B\n\n**mitigation_type**: ambient-awareness\n"
            "\n```markdown\n### [2026-10-03] Example inside a fence\n```\n"
        ),
    )
    assert _mitigation_warnings(target) == []


def test_aliases_the_recurrence_parser_tolerates_are_not_valid(tmp_path: Path) -> None:
    # detect_recurrence normalizes typos on purpose; validation must not, since
    # harden filters on the literal value (Codex on #96).
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] Typo\n\n**mitigation_type**: structual\n\n"
            "### [2026-10-02] Prefix\n\n**mitigation_type**: ambient-garbage\n\n"
            "### [2026-10-03] Checklist\n\n**mitigation_type**: checklist\n"
        ),
    )
    warnings = _mitigation_warnings(target)
    assert len(warnings) == 1 and "3 learnings" in warnings[0]


def test_fenced_example_inside_an_entry_does_not_hide_its_field(tmp_path: Path) -> None:
    # A real entry whose body shows an example heading before its own field.
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] Headings in fences\n\n"
            "**What happened**: an example like this broke parsing:\n\n"
            "```markdown\n### [2026-01-01] Example\n```\n\n"
            "**mitigation_type**: structural\n"
        ),
    )
    assert _mitigation_warnings(target) == []


def test_fenced_or_commented_field_does_not_count(tmp_path: Path) -> None:
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] Fenced field\n\n"
            "```\n**mitigation_type**: structural\n```\n\n"
            "### [2026-10-02] Commented field\n\n"
            "<!--\n**mitigation_type**: convention\n-->\n"
        ),
    )
    warnings = _mitigation_warnings(target)
    assert len(warnings) == 1 and "2 learnings" in warnings[0]


def test_field_spellings_match_the_recurrence_reader(tmp_path: Path) -> None:
    # Validation and detect_recurrence must agree on what a field line is
    # (one shared matcher); only the value check is stricter here.
    import detect_recurrence

    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] Plain\n\nmitigation_type: convention\n\n"
            "### [2026-10-02] Bold colon inside\n\n**mitigation_type:** structural\n\n"
            "### [2026-10-03] Quoted\n\n> **mitigation_type**: `ambient-awareness`\n"
        ),
    )
    assert _mitigation_warnings(target) == []
    for line in ("mitigation_type: convention", "**mitigation_type:** structural"):
        assert detect_recurrence._MITIGATION_LINE_RE.match(line)


def test_indented_code_field_does_not_count(tmp_path: Path) -> None:
    # Four spaces or a tab make an indented code block in Markdown; an example
    # field there is not the entry's type (Codex on #96). Fail toward a warning.
    target = _living(
        tmp_path,
        learnings_md=(
            "# Learnings\n\n"
            "### [2026-10-01] Spaces\n\nExample:\n\n    **mitigation_type**: structural\n\n"
            "### [2026-10-02] Tab\n\nExample:\n\n\t**mitigation_type**: structural\n\n"
            "### [2026-10-03] Slightly indented\n\n  **mitigation_type**: convention\n"
        ),
    )
    warnings = _mitigation_warnings(target)
    assert len(warnings) == 1 and "2 learnings" in warnings[0]
    assert "Slightly indented" not in warnings[0]


_TRICKY_BODIES = {
    "fenced example first": "```\nmitigation_type: structural\n```\n\n**mitigation_type**: ambient-awareness\n",
    "indented example first": "Example:\n\n    mitigation_type: structural\n\n**mitigation_type**: ambient-awareness\n",
    "commented example first": "<!-- mitigation_type: structural -->\n**mitigation_type**: ambient-awareness\n",
    "multi-line comment first": "<!--\nmitigation_type: convention\n-->\n**mitigation_type**: ambient-awareness\n",
}


@pytest.mark.parametrize("name", sorted(_TRICKY_BODIES))
def test_validator_and_recurrence_select_the_same_field(name: str) -> None:
    # Two readers of one field must agree on which line is the field (Codex on
    # #96); they may differ only in how strictly they judge its value.
    import detect_recurrence
    from validate_structure import learning_mitigation_types

    body = _TRICKY_BODIES[name]
    [(_, _, validated)] = learning_mitigation_types("### [2026-10-01] Entry\n\n" + body)
    assert validated == "ambient-awareness"
    assert detect_recurrence._extract_mitigation_type(body) == "ambient-awareness"


# ---------------------------------------------------------------------------
# Optional Claim Ledger (`.living/claims.json`)
# ---------------------------------------------------------------------------


def _claim_ledger_result(target_dir: Path) -> ValidationResult:
    from validate_structure import check_claim_ledger

    result = ValidationResult()
    check_claim_ledger(target_dir, result)
    return result


def test_absent_claim_ledger_is_a_quiet_noop(tmp_path: Path) -> None:
    target = _living(tmp_path)
    res = _claim_ledger_result(target)
    assert res.errors == []
    assert res.warnings == []


def test_valid_standing_claim_ledger_passes_quietly(tmp_path: Path) -> None:
    import claim_ledger

    target = _living(tmp_path)
    rep = target / "analysis" / "demo" / "REPORT.md"
    rep.parent.mkdir(parents=True)
    rep.write_text("## Conclusions\n\n<!-- claim:C1 -->\n### 1. First\nValue = 42.\n", encoding="utf-8")
    script = target / "analysis" / "demo" / "run.py"
    script.write_text("print(42)\n", encoding="utf-8")

    ledger = claim_ledger.ClaimLedger(
        analysis="demo",
        claims=[
            claim_ledger.Claim(
                id="C1",
                title="First",
                report="analysis/demo/REPORT.md",
                scripts=["analysis/demo/run.py"],
            )
        ],
    )
    ev = claim_ledger.evaluate_ledger(ledger, target)
    ledger.claims[0].cleared_hash = ev.claims["C1"].current_hash
    claim_ledger.save_ledger(ledger, target / ".living" / "claims.json", target)

    res = _claim_ledger_result(target)
    assert res.errors == []
    assert res.warnings == []


def test_open_claim_and_coverage_gap_emit_warnings_not_errors(tmp_path: Path) -> None:
    import claim_ledger

    target = _living(tmp_path)
    rep = target / "analysis" / "demo" / "REPORT.md"
    rep.parent.mkdir(parents=True)
    rep.write_text(
        "## Conclusions\n\n"
        "### 1. Tracked\nBody 1.\n\n"
        "### 2. Untracked\nBody 2.\n",
        encoding="utf-8",
    )
    ledger = claim_ledger.ClaimLedger(
        analysis="demo",
        claims=[
            claim_ledger.Claim(
                id="C1",
                title="Tracked",
                report="analysis/demo/REPORT.md",
                section="1",
            )
        ],
    )
    claim_ledger.save_ledger(ledger, target / ".living" / "claims.json", target)

    res = _claim_ledger_result(target)
    assert res.errors == []
    assert any("1 open asserted claim" in w for w in res.warnings)
    assert any("does not cover conclusion(s) [2]" in w for w in res.warnings)


def test_cyclic_symlinked_and_agent_signed_claim_ledgers_are_errors(tmp_path: Path) -> None:
    import json

    # Cyclic DAG -> error
    t_cyc = _living(
        tmp_path / "cyc",
        claims_json=json.dumps({
            "schema_version": "mycelium-claims/0.1",
            "claims": [
                {"id": "C1", "title": "A", "depends_on": {"claims": ["C2"]}},
                {"id": "C2", "title": "B", "depends_on": {"claims": ["C1"]}},
            ],
        }),
    )
    res_cyc = _claim_ledger_result(t_cyc)
    assert len(res_cyc.errors) == 1
    assert "cycle" in res_cyc.errors[0].lower()

    # Agent-signed contingent assumption -> error
    t_agent = _living(
        tmp_path / "agent",
        claims_json=json.dumps({
            "schema_version": "mycelium-claims/0.1",
            "claims": [{
                "id": "C1",
                "title": "A",
                "assumptions": [{"id": "a1", "text": "proxy", "accepted_by": "claude-opus"}],
            }],
        }),
    )
    res_agent = _claim_ledger_result(t_agent)
    assert len(res_agent.errors) == 1
    assert "automated/agent" in res_agent.errors[0].lower()

    # Symlinked .living/claims.json -> error
    t_sym = _living(tmp_path / "sym")
    outside = tmp_path / "outside.json"
    outside.write_text('{"schema_version": "mycelium-claims/0.1", "claims": []}\n', encoding="utf-8")
    (t_sym / ".living" / "claims.json").symlink_to(outside)
    res_sym = _claim_ledger_result(t_sym)
    assert len(res_sym.errors) == 1
    assert "non-regular" in res_sym.errors[0].lower() or "symlink" in res_sym.errors[0].lower()

    # Invalid UTF-8 in .living/claims.json -> error (not unhandled UnicodeDecodeError)
    t_utf8 = _living(tmp_path / "utf8")
    (t_utf8 / ".living" / "claims.json").write_bytes(b"\xff\xfe\x00invalid")
    res_utf8 = _claim_ledger_result(t_utf8)
    assert len(res_utf8.errors) == 1
    assert "utf-8" in res_utf8.errors[0].lower()

    # Agent-waived epistemic hygiene Major -> error
    t_waive = _living(
        tmp_path / "waive",
        claims_json=json.dumps({
            "schema_version": "mycelium-claims/0.1",
            "claims": [],
            "hygiene_todos": [{
                "id": "F1",
                "severity": "major",
                "category": "Statistics & causal inference",
                "summary": "Smuggled major",
                "review_report": ".living/outputs/reviews/r1.md",
                "status": "open",
                "waived_by": "claude-opus",
            }],
        }),
    )
    res_waive = _claim_ledger_result(t_waive)
    assert len(res_waive.errors) == 1
    assert "automated/agent" in res_waive.errors[0].lower()


def test_claim_ledger_check_receipt_and_provenance_warnings_in_validate_structure(
    tmp_path: Path,
) -> None:
    import json
    import claim_ledger

    target = _living(tmp_path)
    rep = target / "analysis" / "demo" / "REPORT.md"
    rep.parent.mkdir(parents=True)
    rep.write_text("## Conclusions\n\n<!-- claim:C1 -->\n### 1. First\nValue = 42.\n", encoding="utf-8")
    (target / "analysis" / "demo" / "run.py").write_text("print(42)\n", encoding="utf-8")
    (target / "analysis" / "demo" / "out.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (target / "tests").mkdir()
    (target / "tests" / "test_ok.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    (target / "analysis" / "demo" / "outputs").mkdir()
    (target / "analysis" / "demo" / "outputs" / "numbers.json").write_text(
        json.dumps({
            "schema": "mycelium.numbers.v1",
            "values": [{
                "key": "k1",
                "value": 42,
                "source": {
                    "path": "analysis/demo/out.csv",
                    "sha256": "0" * 64,
                    "locator": {"row": 1, "column": "b"},
                },
            }],
        }),
        encoding="utf-8",
    )

    ledger = claim_ledger.ClaimLedger(
        analysis="demo",
        claims=[
            claim_ledger.Claim(
                id="C1",
                title="First",
                report="analysis/demo/REPORT.md",
                scripts=["analysis/demo/run.py"],
                tables=["analysis/demo/out.csv"],
                checks=["tests/test_ok.py"],
            )
        ],
    )
    ev = claim_ledger.evaluate_ledger(ledger, target)
    ledger.claims[0].cleared_hash = ev.claims["C1"].current_hash
    claim_ledger.save_ledger(ledger, target / ".living" / "claims.json", target)

    res = _claim_ledger_result(target)
    assert res.errors == []
    assert any("check-receipt warning" in w for w in res.warnings)
    assert any("provenance contradiction" in w for w in res.warnings)
