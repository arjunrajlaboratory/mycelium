#!/usr/bin/env python3
"""Tests for migrate_existing_repos.py."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(_SCRIPT_DIR))

import generate_index as gi  # noqa: E402
import validate_structure as vs  # noqa: E402
import migrate_existing_repos as mig  # noqa: E402

pytestmark = pytest.mark.platform

WORKFLOW_PREFIX = "- **Use the repository's workflow tool for kept results.**"
RUN_SH_PREFIX = "- Every analysis must have a `run.sh` or `run.py`"
CLAUDE_SCIENCE_PREFIX = "- **On Claude Code, check the Claude Science core plugin.**"


@pytest.fixture()
def fake_repo(tmp_path: Path) -> Path:
    """A minimal mycelium repo: .living/, CLAUDE.md, .claude/ with no hooks."""
    repo = tmp_path / "fake-repo"
    repo.mkdir()
    living = repo / ".living"
    living.mkdir()
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-04-01] Tagged entry\n"
        "**Tags**: [test]\n\n"
        "Body.\n"
        "\n"
        "### [2026-04-02] Another tagged entry\n"
        "**Tags**: [test]\n\n"
        "Body.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (living / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / "CLAUDE.md").write_text(
        "# Fake Project\n\n"
        "## Quick Orientation\n\n"
        "1. **Read `.living/` first** — accumulated intelligence.\n"
        "2. **Read `ENVIRONMENTS_INSTALLATIONS.md`**.\n",
        encoding="utf-8",
    )
    (repo / ".claude").mkdir()
    return repo


class TestReanchorClaudeMd:
    def test_inserts_callout_when_missing(self, fake_repo: Path) -> None:
        applied = mig.reanchor_claude_md(fake_repo)
        assert applied is True

        content = (fake_repo / "CLAUDE.md").read_text()
        assert ".living/INDEX.md" in content
        assert "Knowledge index" in content
        assert "python3 .mycelium/helper.py recall_lessons" in content
        assert "python3 skills/core/scripts/recall_lessons.py" not in content
        # Callout sits inside Quick Orientation section, before the numbered list
        assert content.index("Knowledge index") < content.index("Read `.living/` first")

    def test_idempotent(self, fake_repo: Path) -> None:
        mig.reanchor_claude_md(fake_repo)
        applied2 = mig.reanchor_claude_md(fake_repo)
        assert applied2 is False

    def test_skips_when_already_mentioned(self, fake_repo: Path) -> None:
        (fake_repo / "CLAUDE.md").write_text(
            "# Project\n\nSee .living/INDEX.md for the map.\n", encoding="utf-8"
        )
        applied = mig.reanchor_claude_md(fake_repo)
        assert applied is False

    def test_repairs_legacy_recall_command_when_already_anchored(
        self, fake_repo: Path
    ) -> None:
        (fake_repo / "CLAUDE.md").write_text(
            "# Project\n\nSee .living/INDEX.md.\n\n"
            "Run `python3 skills/core/scripts/recall_lessons.py --tag test`.\n",
            encoding="utf-8",
        )

        assert mig.reanchor_claude_md(fake_repo) is True
        content = (fake_repo / "CLAUDE.md").read_text()
        assert mig.LEGACY_RECALL_COMMAND not in content
        assert mig.PLUGIN_RECALL_COMMAND in content

    def test_returns_false_when_claude_md_missing(self, tmp_path: Path) -> None:
        empty_repo = tmp_path / "no-claude"
        empty_repo.mkdir()
        applied = mig.reanchor_claude_md(empty_repo)
        assert applied is False

    def test_dry_run_reports_without_writing(self, fake_repo: Path) -> None:
        original = (fake_repo / "CLAUDE.md").read_text()
        applied = mig.reanchor_claude_md(fake_repo, dry_run=True)
        assert applied is True
        # File untouched
        assert (fake_repo / "CLAUDE.md").read_text() == original


class TestTopupHooks:
    def test_installs_all_hooks_on_empty_settings(self, fake_repo: Path) -> None:
        applied = mig.topup_hooks(fake_repo)
        assert applied is True

        settings_path = fake_repo / ".claude" / "settings.local.json"
        assert settings_path.exists()
        settings = json.loads(settings_path.read_text())
        hook_cmds = {
            Path(h["command"]).name
            for entries in settings["hooks"].values()
            for entry in entries
            for h in entry.get("hooks", [])
        }
        # All 6 registered Claude hooks present. Lineage consolidation is an
        # internal phase of mycelium-stop-check.sh, not a sibling Stop handler.
        assert "mycelium-health.sh" in hook_cmds
        assert "mycelium-post-action.sh" in hook_cmds
        assert "mycelium-stop-check.sh" in hook_cmds
        assert "mycelium-activity-tracker.sh" in hook_cmds
        assert "mycelium-read-tracker.sh" in hook_cmds
        assert "mycelium-data-tracker.sh" in hook_cmds
        assert "mycelium-data-lineage-stop.sh" not in hook_cmds

    def test_idempotent(self, fake_repo: Path) -> None:
        mig.topup_hooks(fake_repo)
        applied2 = mig.topup_hooks(fake_repo)
        # Second run is a no-op (no hook signature change)
        assert applied2 is False

    def test_preserves_existing_unrelated_settings(self, fake_repo: Path) -> None:
        existing = {
            "permissions": {"allow": ["Bash(git status:*)"]},
            "hooks": {},
        }
        (fake_repo / ".claude" / "settings.local.json").write_text(
            json.dumps(existing, indent=2), encoding="utf-8"
        )
        mig.topup_hooks(fake_repo)
        settings = json.loads(
            (fake_repo / ".claude" / "settings.local.json").read_text()
        )
        # Unrelated permissions preserved
        assert settings["permissions"]["allow"] == ["Bash(git status:*)"]

    def test_dry_run_detects_missing_data_lineage_hooks(self, fake_repo: Path) -> None:
        mig.topup_hooks(fake_repo)
        settings_path = fake_repo / ".claude" / "settings.local.json"
        settings = json.loads(settings_path.read_text())
        missing = {"mycelium-data-tracker.sh"}
        for groups in settings["hooks"].values():
            for group in groups:
                group["hooks"] = [
                    hook
                    for hook in group.get("hooks", [])
                    if Path(hook.get("command", "")).name not in missing
                ]
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")

        assert mig.topup_hooks(fake_repo, dry_run=True) is True

    def test_dry_run_and_migration_repair_wrong_matcher(self, fake_repo: Path) -> None:
        mig.topup_hooks(fake_repo)
        settings_path = fake_repo / ".claude" / "settings.local.json"
        settings = json.loads(settings_path.read_text())
        health_group = settings["hooks"]["SessionStart"][0]
        health_group["matcher"] = "startup"
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")

        assert mig.topup_hooks(fake_repo, dry_run=True) is True
        assert mig.topup_hooks(fake_repo) is True

        repaired = json.loads(settings_path.read_text())
        health_groups = [
            group
            for group in repaired["hooks"]["SessionStart"]
            if group.get("matcher", "") == ""
        ]
        assert len(health_groups) == 1
        assert any(
            mig.ir._hook_basename(handler["command"]) == "mycelium-health.sh"
            for handler in health_groups[0]["hooks"]
        )

    def test_dry_run_and_migration_repair_wrong_event(self, fake_repo: Path) -> None:
        mig.topup_hooks(fake_repo)
        settings_path = fake_repo / ".claude" / "settings.local.json"
        settings = json.loads(settings_path.read_text())
        health_group = settings["hooks"]["SessionStart"][0]
        health = next(
            handler
            for handler in health_group["hooks"]
            if mig.ir._hook_basename(handler["command"]) == "mycelium-health.sh"
        )
        health_group["hooks"].remove(health)
        settings["hooks"]["Stop"][0]["hooks"].append(health)
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")

        assert mig.topup_hooks(fake_repo, dry_run=True) is True
        assert mig.topup_hooks(fake_repo) is True

        repaired = json.loads(settings_path.read_text())
        locations = [
            (event, group.get("matcher", ""))
            for event, groups in repaired["hooks"].items()
            for group in groups
            for handler in group.get("hooks", [])
            if mig.ir._hook_basename(handler.get("command", ""))
            == "mycelium-health.sh"
        ]
        assert locations == [("SessionStart", "")]

    def test_dry_run_and_migration_replace_stale_path(self, fake_repo: Path) -> None:
        mig.topup_hooks(fake_repo)
        settings_path = fake_repo / ".claude" / "settings.local.json"
        settings = json.loads(settings_path.read_text())
        health = settings["hooks"]["SessionStart"][0]["hooks"][0]
        health["command"] = "/removed/install/mycelium-health.sh"
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")

        assert mig.topup_hooks(fake_repo, dry_run=True) is True
        assert mig.topup_hooks(fake_repo) is True

        repaired = json.loads(settings_path.read_text())
        commands = [
            handler["command"]
            for group in repaired["hooks"]["SessionStart"]
            for handler in group.get("hooks", [])
            if mig.ir._hook_basename(handler.get("command", ""))
            == "mycelium-health.sh"
        ]
        assert len(commands) == 1
        assert mig.ir._hook_command_path(commands[0]).exists()


class TestRegenIndex:
    def test_writes_index_md_with_summary(self, fake_repo: Path) -> None:
        applied = mig.regen_index(fake_repo)
        assert applied is True

        index = (fake_repo / ".living" / "INDEX.md").read_text()
        assert "<!-- BEGIN KNOWLEDGE SUMMARY -->" in index
        # The two tagged entries should produce a tag cluster
        assert "**test** (2 entries)" in index

    def test_returns_false_without_living_dir(self, tmp_path: Path) -> None:
        no_living = tmp_path / "no-living"
        no_living.mkdir()
        applied = mig.regen_index(no_living)
        assert applied is False


class TestMigrateEntryHeadings:
    """Recovery for entries written at a heading level the parsers ignore.

    Repos that followed the old decision template, the transfer skill, or the
    post-action hook accumulated ``##`` entries that never reached INDEX.md
    (issue #76). This step repairs them in place.
    """

    def _write_logs(self, repo: Path, learnings: str, decisions: str) -> None:
        (repo / ".living" / "learnings.md").write_text(learnings, encoding="utf-8")
        (repo / ".living" / "decisions.md").write_text(decisions, encoding="utf-8")

    def test_rewrites_mislevelled_headings_in_both_logs(
        self, fake_repo: Path
    ) -> None:
        self._write_logs(
            fake_repo,
            "# Learnings\n\n## [2026-04-01] A learning\n**Tags**: [t]\n",
            "# Decisions\n\n## [2026-04-02] A decision\n**Tags**: [t]\n",
        )
        assert mig.migrate_entry_headings(fake_repo) is True

        learnings = (fake_repo / ".living" / "learnings.md").read_text()
        decisions = (fake_repo / ".living" / "decisions.md").read_text()
        assert "### [2026-04-01] A learning" in learnings
        assert "## [2026-04-01]" not in learnings.replace("### [2026-04-01]", "")
        assert "### [2026-04-02] A decision" in decisions

    def test_repaired_entries_become_parseable(self, fake_repo: Path) -> None:
        """The point of the migration: zero entries becomes real entries."""
        self._write_logs(
            fake_repo,
            "# Learnings\n\n## [2026-04-01] A learning\n**Tags**: [t]\n",
            "# Decisions\n",
        )
        path = fake_repo / ".living" / "learnings.md"
        before, _ = gi.count_headers_and_topics(path, "learnings")
        assert before == 0

        mig.migrate_entry_headings(fake_repo)
        after, _ = gi.count_headers_and_topics(path, "learnings")
        assert after == 1

    def test_is_idempotent(self, fake_repo: Path) -> None:
        self._write_logs(
            fake_repo,
            "# Learnings\n\n## [2026-04-01] A learning\n**Tags**: [t]\n",
            "# Decisions\n",
        )
        assert mig.migrate_entry_headings(fake_repo) is True
        repaired = (fake_repo / ".living" / "learnings.md").read_text()

        assert mig.migrate_entry_headings(fake_repo) is False
        assert (fake_repo / ".living" / "learnings.md").read_text() == repaired

    def test_dry_run_reports_without_writing(self, fake_repo: Path) -> None:
        original = "# Learnings\n\n## [2026-04-01] A learning\n**Tags**: [t]\n"
        self._write_logs(fake_repo, original, "# Decisions\n")

        assert mig.migrate_entry_headings(fake_repo, dry_run=True) is True
        assert (fake_repo / ".living" / "learnings.md").read_text() == original

    def test_skips_already_correct_repo(self, fake_repo: Path) -> None:
        """The default fixture is already correctly levelled."""
        assert mig.migrate_entry_headings(fake_repo) is False

    def test_leaves_fenced_examples_and_structural_headings_alone(
        self, fake_repo: Path
    ) -> None:
        original = (
            "# Learnings\n\n"
            "## Older entries\n\n"
            "### [2026-04-01] Real entry\n\n"
            "```markdown\n## [YYYY-MM-DD] Example only\n```\n"
        )
        self._write_logs(fake_repo, original, "# Decisions\n")
        assert mig.migrate_entry_headings(fake_repo) is False
        assert (fake_repo / ".living" / "learnings.md").read_text() == original

    def test_preserves_body_content_and_file_mode(self, fake_repo: Path) -> None:
        self._write_logs(
            fake_repo,
            "# Learnings\n\n"
            "## [2026-04-01] A learning\n\n"
            "**Category**: gotcha\n"
            "**What happened**: something with ## hashes inline\n"
            "**Tags**: [t]\n",
            "# Decisions\n",
        )
        path = fake_repo / ".living" / "learnings.md"
        path.chmod(0o640)

        mig.migrate_entry_headings(fake_repo)
        content = path.read_text()
        assert "**What happened**: something with ## hashes inline" in content
        assert "**Category**: gotcha" in content
        assert path.stat().st_mode & 0o777 == 0o640

    def test_does_not_corrupt_lines_around_exotic_line_boundaries(
        self, fake_repo: Path
    ) -> None:
        """Detection and rewrite must index lines identically.

        ``str.splitlines`` breaks on form feed, U+2028 and friends while file
        iteration only breaks on newline. If the two disagree the repair edits
        the wrong line — mangling body text and leaving the real heading broken.
        """
        self._write_logs(
            fake_repo,
            "# Learnings\nintro\x0cmore\n## [2026-04-01] Entry\n**Tags**: [t]\n",
            "# Decisions\n",
        )
        path = fake_repo / ".living" / "learnings.md"
        assert mig.migrate_entry_headings(fake_repo) is True

        content = path.read_text()
        assert "intro\x0cmore" in content, "body text was rewritten"
        assert "### [2026-04-01] Entry" in content, "real heading was not repaired"

    def test_normalizes_separator_so_repair_converges(
        self, fake_repo: Path
    ) -> None:
        """A tab-separated heading must become parseable, not stay broken.

        The parsers match the literal prefix ``"### "``, so rewriting the hashes
        alone would leave the entry unreadable and the repo permanently failing
        validation while migration reported success.
        """
        self._write_logs(
            fake_repo,
            "# Learnings\n\n###\t[2026-04-01] Tab separated\n**Tags**: [t]\n",
            "# Decisions\n",
        )
        path = fake_repo / ".living" / "learnings.md"
        assert mig.migrate_entry_headings(fake_repo) is True
        assert "### [2026-04-01] Tab separated" in path.read_text()

    @pytest.mark.parametrize(
        "body",
        [
            "# L\n\n## [2026-04-01] Plain\n",
            "# L\n\n####   [2026-04-01] Deep and padded\n",
            "# L\n\n###\t[2026-04-01] Tab\n",
            "# L\n\n## 2026-04-01 Bare date\n",
            "# L\nintro\x0cmore\n## [2026-04-01] After form feed\n",
            "# L\n\n## [2026-04-01] One\n\n#### [2026-04-02] Two\n",
        ],
    )
    def test_migration_always_converges(self, fake_repo: Path, body: str) -> None:
        """Post-condition: after repair the validator has nothing left to say."""
        self._write_logs(fake_repo, body, "# Decisions\n")
        path = fake_repo / ".living" / "learnings.md"

        assert mig.migrate_entry_headings(fake_repo) is True
        assert vs.mislevelled_entry_lines(path) == []
        # And a second pass is a genuine no-op.
        assert mig.migrate_entry_headings(fake_repo) is False

    def test_does_not_rewrite_structural_headings_or_shift_entry_ids(
        self, fake_repo: Path
    ) -> None:
        """A section heading that mentions a date must survive untouched.

        Rewriting it minted a phantom entry, which renumbered every real entry
        and invalidated existing `recall_lessons --id L-N` references.
        """
        original = (
            "# Learnings\n\n"
            "## Archive (entries before 2025-01-01)\n\n"
            "### [2026-04-01] Real entry\n**Tags**: [t]\n"
        )
        self._write_logs(fake_repo, original, "# Decisions\n")
        path = fake_repo / ".living" / "learnings.md"
        ids_before = [e["id"] for e in gi.collect_entries(path, "learnings", "L")]

        assert mig.migrate_entry_headings(fake_repo) is False
        assert path.read_text() == original
        assert [
            e["id"] for e in gi.collect_entries(path, "learnings", "L")
        ] == ids_before == ["L-1"]

    def test_undecodable_log_needing_no_repair_is_left_alone(
        self, fake_repo: Path
    ) -> None:
        """Strictness belongs at the point of rewrite, not during the scan.

        The validator and generate_index both tolerate such a file with
        replacement decoding, so a repo that passes the heading check must not
        make migrate_one abort — especially since earlier migration actions may
        already have written by then.
        """
        path = fake_repo / ".living" / "learnings.md"
        original = b"# Learnings\n\n### [2026-04-01] Caf\xe9 entry\n"
        path.write_bytes(original)
        (fake_repo / ".living" / "decisions.md").write_text(
            "# Decisions\n", encoding="utf-8"
        )

        assert mig.migrate_entry_headings(fake_repo) is False
        assert path.read_bytes() == original

    def test_undecodable_log_needing_no_repair_does_not_block_the_other_log(
        self, fake_repo: Path
    ) -> None:
        learnings = fake_repo / ".living" / "learnings.md"
        decisions = fake_repo / ".living" / "decisions.md"
        untouched = b"### [2026-04-01] Caf\xe9 entry\n"
        learnings.write_bytes(untouched)
        decisions.write_text(
            "# Decisions\n\n## [2026-04-02] Fixable\n", encoding="utf-8"
        )

        assert mig.migrate_entry_headings(fake_repo) is True
        assert learnings.read_bytes() == untouched
        assert "### [2026-04-02] Fixable" in decisions.read_text()

    def test_migrate_one_completes_when_a_log_is_undecodable_but_clean(
        self, fake_repo: Path
    ) -> None:
        """The whole migration must still reach INDEX.md regen."""
        (fake_repo / ".living" / "learnings.md").write_bytes(
            b"### [2026-04-01] Caf\xe9 entry\n**Tags**: [t]\n"
        )
        result = mig.migrate_one(fake_repo)
        assert result["Entry heading levels"] == "skipped (already up-to-date)"
        assert result["INDEX.md regen"] == "applied"

    def test_undecodable_log_fails_with_an_actionable_message(
        self, fake_repo: Path
    ) -> None:
        """The validator flags such a file, so the remedy must not just crash.

        A raw UnicodeDecodeError traceback gives the user nothing to act on, and
        reading with ``errors="replace"`` would persist replacement characters
        over real bytes. Refuse the file by name instead, and touch nothing.
        """
        path = fake_repo / ".living" / "learnings.md"
        original = b"# Learnings\n\n## [2026-04-01] Caf\xe9 entry\n"
        path.write_bytes(original)
        (fake_repo / ".living" / "decisions.md").write_text(
            "# Decisions\n", encoding="utf-8"
        )

        with pytest.raises(ValueError, match="not valid UTF-8"):
            mig.migrate_entry_headings(fake_repo)

        assert path.read_bytes() == original

    def test_undecodable_log_does_not_block_repair_of_the_other_log(
        self, fake_repo: Path
    ) -> None:
        """Preflight refuses before the first write, so nothing is half-done."""
        learnings = fake_repo / ".living" / "learnings.md"
        decisions = fake_repo / ".living" / "decisions.md"
        learnings.write_bytes(b"## [2026-04-01] Caf\xe9\n")
        decisions.write_text(
            "# Decisions\n\n## [2026-04-02] Fixable\n", encoding="utf-8"
        )
        decisions_before = decisions.read_text()

        with pytest.raises(ValueError, match="not valid UTF-8"):
            mig.migrate_entry_headings(fake_repo)

        assert decisions.read_text() == decisions_before

    @pytest.mark.parametrize(
        "heading",
        [
            "   ## [2026-04-01] Three spaces, h2",
            "  ### [2026-04-01] Two spaces, canonical level",
            " #### [2026-04-01] One space, h4",
        ],
    )
    def test_indentation_is_normalized_away(
        self, fake_repo: Path, heading: str
    ) -> None:
        """Repair must move the heading to column 1, not just fix the hashes."""
        self._write_logs(
            fake_repo, f"# Learnings\n\n{heading}\n**Tags**: [t]\n", "# Decisions\n"
        )
        path = fake_repo / ".living" / "learnings.md"

        assert mig.migrate_entry_headings(fake_repo) is True
        assert vs.mislevelled_entry_lines(path) == []
        count, _ = gi.count_headers_and_topics(path, "learnings")
        assert count == 1, "repaired heading must be readable by the parsers"

    def test_four_space_indented_example_is_left_alone(
        self, fake_repo: Path
    ) -> None:
        original = (
            "# Learnings\n\n### [2026-04-01] Real\n\n"
            "    ## [2026-01-01] Indented code block\n"
        )
        self._write_logs(fake_repo, original, "# Decisions\n")
        assert mig.migrate_entry_headings(fake_repo) is False
        assert (fake_repo / ".living" / "learnings.md").read_text() == original

    def test_refuses_a_log_whose_scan_was_truncated_by_an_open_fence(
        self, fake_repo: Path
    ) -> None:
        """An unclosed fence means detection never saw the rest of the file.

        Repairing only the visible part would report success while leaving real
        entries broken, so refuse and name the file. The validator reports the
        same condition, so the two agree on what is un-repairable.
        """
        original = (
            "### [2026-04-01] Real\n\n"
            "```markdown\n"
            "## [2026-01-01] Example\n\n"
            "## [2026-04-02] Never seen by the scan\n"
        )
        self._write_logs(fake_repo, original, "# Decisions\n")
        path = fake_repo / ".living" / "learnings.md"

        with pytest.raises(ValueError, match="unclosed code fence"):
            mig.migrate_entry_headings(fake_repo)
        assert path.read_text() == original

    def test_reports_the_entry_id_shift_recovery_causes(
        self, fake_repo: Path
    ) -> None:
        """Recovering a hidden entry renumbers the ones after it — say so.

        Entry IDs are positional, derived from file order at read time, so an
        entry that becomes visible necessarily takes its slot in the sequence
        and pushes later IDs along. That cannot be prevented without changing
        the ID scheme, but it must not be silent: saved
        `recall_lessons --id` references and index citations move.
        """
        self._write_logs(
            fake_repo,
            "# Learnings\n\n"
            "## [2026-01-01] Was invisible\n**Tags**: [t]\n\n"
            "### [2026-02-01] Established\n**Tags**: [t]\n",
            "# Decisions\n",
        )
        notes: list[str] = []
        assert mig.migrate_entry_headings(fake_repo, notes=notes) is True

        assert notes, "the ID shift must be reported, not silent"
        note = " ".join(notes)
        assert "learnings.md" in note
        assert "L-1" in note
        assert "shift" in note.lower()

    def test_migrate_one_surfaces_the_id_shift_in_its_status(
        self, fake_repo: Path
    ) -> None:
        (fake_repo / ".living" / "learnings.md").write_text(
            "# Learnings\n\n"
            "## [2026-01-01] Was invisible\n**Tags**: [t]\n\n"
            "### [2026-02-01] Established\n**Tags**: [t]\n",
            encoding="utf-8",
        )
        result = mig.migrate_one(fake_repo)
        assert "shift" in result["Entry heading levels"].lower()

    def test_no_id_shift_note_when_nothing_is_recovered(
        self, fake_repo: Path
    ) -> None:
        notes: list[str] = []
        assert mig.migrate_entry_headings(fake_repo, notes=notes) is False
        assert notes == []

    def test_crlf_log_is_repaired_and_normalized_to_lf(
        self, fake_repo: Path
    ) -> None:
        """Documented consequence of matching the validator's read policy.

        Both sides decode with universal newlines so detection and rewrite index
        lines identically; the cost is that a CRLF log comes back as LF. Every
        Mycelium writer (init_repo, the printf-based hooks) emits LF already.
        """
        path = fake_repo / ".living" / "learnings.md"
        path.write_bytes(b"# Learnings\r\n\r\n## [2026-04-01] Entry\r\n")
        (fake_repo / ".living" / "decisions.md").write_text(
            "# Decisions\n", encoding="utf-8"
        )

        assert mig.migrate_entry_headings(fake_repo) is True
        assert path.read_bytes() == b"# Learnings\n\n### [2026-04-01] Entry\n"
        assert vs.mislevelled_entry_lines(path) == []

    def test_returns_false_without_living_dir(self, tmp_path: Path) -> None:
        no_living = tmp_path / "no-living"
        no_living.mkdir()
        assert mig.migrate_entry_headings(no_living) is False

    def test_refuses_symlinked_living_before_writing(self, fake_repo: Path) -> None:
        victim = fake_repo.parent / "outside-living"
        victim.mkdir()
        original = "# Learnings\n\n## [2026-04-01] Host-private\n"
        (victim / "learnings.md").write_text(original, encoding="utf-8")

        import shutil

        shutil.rmtree(fake_repo / ".living")
        (fake_repo / ".living").symlink_to(victim, target_is_directory=True)

        with pytest.raises(ValueError, match="symlink"):
            mig.migrate_entry_headings(fake_repo)

        assert (victim / "learnings.md").read_text() == original


class TestMigrateRuntimeState:
    def test_refuses_symlinked_legacy_parent_before_writing(
        self, fake_repo: Path
    ) -> None:
        outside_claude = fake_repo.parent / "outside-claude"
        outside_claude.mkdir()
        legacy = outside_claude / "last-session.md"
        original = "host-private legacy session\n"
        legacy.write_text(original)
        (fake_repo / ".claude").rmdir()
        (fake_repo / ".claude").symlink_to(
            outside_claude, target_is_directory=True
        )

        with pytest.raises(ValueError, match="symlink"):
            mig.migrate_runtime_state(fake_repo)

        assert legacy.read_text() == original
        assert not (fake_repo / ".mycelium").exists()

    def test_refuses_symlinked_state_before_writing(self, fake_repo: Path) -> None:
        victim = fake_repo.parent / "outside-state"
        victim.mkdir()
        (victim / "plugin-root").write_text("do-not-overwrite\n")
        (fake_repo / ".mycelium").symlink_to(victim, target_is_directory=True)

        with pytest.raises(ValueError, match="symlink"):
            mig.migrate_runtime_state(fake_repo)

        assert (victim / "plugin-root").read_text() == "do-not-overwrite\n"
        assert sorted(path.name for path in victim.iterdir()) == ["plugin-root"]


class TestMigrateOne:
    def test_repaired_entries_reach_the_regenerated_index(
        self, fake_repo: Path
    ) -> None:
        """Heading repair must run before INDEX.md regen, not after.

        If the order were reversed the index would be rebuilt from the still-
        broken file and the recovered entries would stay invisible until the
        next unrelated regeneration.
        """
        (fake_repo / ".living" / "learnings.md").write_text(
            "# Learnings\n\n"
            "## [2026-04-01] Recovered by migration\n"
            "**Tags**: [recovered]\n\n"
            "## [2026-04-02] Also recovered\n"
            "**Tags**: [recovered]\n",
            encoding="utf-8",
        )
        result = mig.migrate_one(fake_repo)
        # The status also carries the entry-ID shift note; see
        # test_migrate_one_surfaces_the_id_shift_in_its_status.
        assert result["Entry heading levels"].startswith("applied")

        index = (fake_repo / ".living" / "INDEX.md").read_text()
        assert "Recovered by migration" in index
        assert "**recovered** (2 entries)" in index

    def test_runs_all_actions_idempotently(self, fake_repo: Path) -> None:
        # First run applies guidance, state, Claude hooks, and INDEX refresh.
        # Codex hooks are plugin-bundled, so a repo with no legacy registrations
        # needs no project-local Codex change.
        result1 = mig.migrate_one(fake_repo)
        applied_count1 = sum(1 for v in result1.values() if v == "applied")
        assert applied_count1 == 6
        canonical = (fake_repo / "MYCELIUM.md").read_text()
        assert "# Fake Project" in canonical
        assert "python3 skills/core/scripts/recall_lessons.py" not in canonical
        assert "$(cat .mycelium/plugin-root)" in canonical
        assert (fake_repo / ".mycelium" / "plugin-root").is_file()

        # Second run: structural changes (CLAUDE.md, hooks) skipped.
        # INDEX.md regen always runs (data refresh), but the structural
        # changes are the ones that signal "still needs migration".
        result2 = mig.migrate_one(fake_repo)
        assert result2["CLAUDE.md re-anchor"] == "skipped (already up-to-date)"
        assert result2["Cross-agent guidance"] == "skipped (already up-to-date)"
        assert result2["Runtime state migration"] == "skipped (already up-to-date)"
        assert result2["Claude hooks top-up"] == "skipped (already up-to-date)"
        assert result2["Legacy Codex hook cleanup"] == (
            "skipped (already up-to-date)"
        )
        assert result2["Todo contract"] == "skipped (already up-to-date)"

    def test_idempotent_run_does_not_rewrite_claude_settings(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        settings = fake_repo / ".claude" / "settings.local.json"
        old_ns = 946_684_800_000_000_000
        os.utime(settings, ns=(old_ns, old_ns))

        result = mig.migrate_one(fake_repo)

        assert result["Claude hooks top-up"] == "skipped (already up-to-date)"
        assert settings.stat().st_mtime_ns == old_ns

    @pytest.mark.parametrize("name", ["MYCELIUM.md", "CLAUDE.md", "AGENTS.md"])
    def test_refuses_symlinked_guidance_before_any_migration_write(
        self, fake_repo: Path, name: str
    ) -> None:
        target = fake_repo / name
        target.unlink(missing_ok=True)
        victim = fake_repo.parent / f"outside-{name}"
        original = "# External file\n\nDo not modify me.\n"
        victim.write_text(original)
        target.symlink_to(victim)
        original_claude = (
            (fake_repo / "CLAUDE.md").read_text()
            if name != "CLAUDE.md"
            else None
        )

        with pytest.raises(ValueError, match="symlink"):
            mig.migrate_one(fake_repo)

        assert victim.read_text() == original
        if original_claude is not None:
            assert (fake_repo / "CLAUDE.md").read_text() == original_claude
        assert not (fake_repo / ".mycelium").exists()

    @pytest.mark.parametrize(
        ("relative_path", "victim_content"),
        [
            (".claude/settings.local.json", "{}\n"),
            (
                ".codex/hooks.json",
                json.dumps(
                    {
                        "hooks": {
                            "PostToolUse": [
                                {
                                    "matcher": "Bash",
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": "/old/mycelium-post-action.sh",
                                        },
                                        {"type": "command", "command": "/user/hook.sh"},
                                    ],
                                }
                            ]
                        }
                    }
                )
                + "\n",
            ),
            (".claude/last-session.md", "host-private-session-content\n"),
            ("todo/TODO_REGISTRY.md", None),
            (".living/INDEX.md", "# External index\n"),
        ],
    )
    def test_refuses_other_symlinked_managed_files_before_any_migration_write(
        self,
        fake_repo: Path,
        relative_path: str,
        victim_content: str | None,
    ) -> None:
        target = fake_repo / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        victim = fake_repo.parent / relative_path.replace("/", "-").lstrip(".")
        if victim_content is not None:
            victim.write_text(victim_content)
        target.symlink_to(victim)
        original_claude = (fake_repo / "CLAUDE.md").read_text()

        with pytest.raises(ValueError, match="symlink"):
            mig.migrate_one(fake_repo)

        if victim_content is None:
            assert not victim.exists()
        else:
            assert victim.read_text() == victim_content
        assert (fake_repo / "CLAUDE.md").read_text() == original_claude
        assert not (fake_repo / ".mycelium").exists()

    def test_refuses_nested_living_symlink_before_any_migration_write(
        self, fake_repo: Path
    ) -> None:
        findings = fake_repo / ".living" / "findings"
        findings.mkdir()
        victim = fake_repo.parent / "outside-living-input.md"
        original = "host-private-living-content\n"
        victim.write_text(original)
        (findings / "linked.md").symlink_to(victim)
        original_claude = (fake_repo / "CLAUDE.md").read_text()

        with pytest.raises(ValueError, match="symlink"):
            mig.migrate_one(fake_repo)

        assert victim.read_text() == original
        assert (fake_repo / "CLAUDE.md").read_text() == original_claude
        assert not (fake_repo / ".mycelium").exists()

    @pytest.mark.parametrize(
        "relative_path",
        [".claude/settings.local.json", ".codex/hooks.json"],
    )
    def test_preflights_malformed_hook_schema_before_any_migration_write(
        self, fake_repo: Path, relative_path: str
    ) -> None:
        config_path = fake_repo / relative_path
        config_path.parent.mkdir(exist_ok=True)
        malformed = {"hooks": {"PostToolUse": ["not-a-hook-group"]}}
        config_path.write_text(json.dumps(malformed) + "\n", encoding="utf-8")
        original_claude = (fake_repo / "CLAUDE.md").read_text(encoding="utf-8")

        with pytest.raises(ValueError, match="hook group must be an object"):
            mig.migrate_one(fake_repo)

        assert config_path.read_text(encoding="utf-8") == (
            json.dumps(malformed) + "\n"
        )
        assert (fake_repo / "CLAUDE.md").read_text(encoding="utf-8") == original_claude
        assert not (fake_repo / "MYCELIUM.md").exists()
        assert not (fake_repo / "AGENTS.md").exists()
        assert not (fake_repo / ".mycelium").exists()

    def test_repairs_guidance_and_removes_legacy_project_codex_hooks(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        for name in ("CLAUDE.md", "MYCELIUM.md"):
            path = fake_repo / name
            path.write_text(
                path.read_text().replace(
                    mig.PLUGIN_RECALL_COMMAND, mig.LEGACY_RECALL_COMMAND
                ),
                encoding="utf-8",
            )
        codex_dir = fake_repo / ".codex"
        codex_dir.mkdir(exist_ok=True)
        hooks_path = codex_dir / "hooks.json"
        hooks = {
            "hooks": {
                "PostToolUse": [
                    {
                        "matcher": "exec_command",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "MYCELIUM_HOOK_HOST=codex "
                                    "/removed/cache/mycelium-post-action.sh"
                                ),
                            }
                        ],
                    }
                ],
                "PreToolUse": [{"matcher": "custom", "hooks": []}],
            }
        }
        hooks_path.write_text(json.dumps(hooks, indent=2), encoding="utf-8")

        assert mig.topup_codex_hooks(fake_repo, dry_run=True) is True
        result = mig.migrate_one(fake_repo)

        assert result["Cross-agent guidance"] == "applied"
        assert result["Legacy Codex hook cleanup"] == "applied"
        for name in ("CLAUDE.md", "MYCELIUM.md"):
            content = (fake_repo / name).read_text()
            assert mig.LEGACY_RECALL_COMMAND not in content
            assert mig.PLUGIN_RECALL_COMMAND in content
        repaired_hooks = json.loads(hooks_path.read_text())
        assert "PostToolUse" not in repaired_hooks["hooks"]
        assert repaired_hooks["hooks"]["PreToolUse"] == [
            {"matcher": "custom", "hooks": []}
        ]

    def test_upgrades_previous_plugin_root_recall_callout_and_preserves_custom_prose(
        self, fake_repo: Path
    ) -> None:
        """A repo migrated on origin/main carries PREVIOUS_KNOWLEDGE_INDEX_CALLOUT;
        dry-run and apply must both recognize and upgrade it while preserving
        unrelated custom prose, and repeat runs must be idempotent."""
        custom_note = (
            'Custom team note: inspect "$(cat .mycelium/plugin-root)/skills/core/references/workflow-guide.md" '
            "for project-specific DVC tips.\n"
        )
        claude_path = fake_repo / "CLAUDE.md"
        claude_path.write_text(
            "# Project\n\n## Quick Orientation\n\n"
            + mig.PREVIOUS_KNOWLEDGE_INDEX_CALLOUT
            + "\n"
            + custom_note,
            encoding="utf-8",
        )

        # Dry-run detects the upgrade without mutating CLAUDE.md.
        assert mig.reanchor_claude_md(fake_repo, dry_run=True) is True
        assert mig.PREVIOUS_PLUGIN_RECALL_COMMAND in claude_path.read_text(encoding="utf-8")

        # Apply upgrades the managed callout, preserves custom prose, and is idempotent.
        assert mig.reanchor_claude_md(fake_repo, dry_run=False) is True
        updated = claude_path.read_text(encoding="utf-8")
        assert mig.PLUGIN_RECALL_COMMAND in updated
        assert mig.PREVIOUS_KNOWLEDGE_INDEX_CALLOUT.strip() not in updated
        assert custom_note in updated
        assert mig.reanchor_claude_md(fake_repo, dry_run=True) is False
        assert mig.reanchor_claude_md(fake_repo, dry_run=False) is False

        # Cross-agent guidance dry-run and apply also detect and upgrade a previous
        # callout in CLAUDE.md / MYCELIUM.md without losing custom prose.
        mig.ensure_cross_agent_guidance(fake_repo, dry_run=False)
        mycelium_md = fake_repo / "MYCELIUM.md"
        mycelium_md.write_text(
            mycelium_md.read_text(encoding="utf-8")
            + "\n"
            + mig.PREVIOUS_KNOWLEDGE_INDEX_CALLOUT
            + "\n"
            + custom_note,
            encoding="utf-8",
        )
        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=False) is True
        m_after = mycelium_md.read_text(encoding="utf-8")
        assert mig.PREVIOUS_KNOWLEDGE_INDEX_CALLOUT.strip() not in m_after
        assert mig.PLUGIN_RECALL_COMMAND in m_after
        assert custom_note in m_after
        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is False
        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=False) is False

    def test_repairs_obsolete_project_local_codex_hook_guidance(
        self, fake_repo: Path
    ) -> None:
        stale_guidance = (
            "# Existing Mycelium guidance\n\n"
            "### Automated Enforcement\n\n"
            "Mycelium hooks are auto-installed for both Claude Code and Codex during `init`.\n\n"
            "Codex requires a one-time approval for each exact project command hook.\n"
            "Until that approval, Codex intentionally skips the commands even though\n"
            "`.codex/hooks.json` contains their registrations.\n\n"
            "### Knowledge Transfer (Cross-Project)\n\nExisting transfer guidance.\n"
        )
        (fake_repo / "MYCELIUM.md").write_text(stale_guidance, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert mig.ensure_cross_agent_guidance(fake_repo) is True

        repaired = (fake_repo / "MYCELIUM.md").read_text()
        assert "plugin-bundled Codex command hooks" in repaired
        assert ".codex/hooks.json` contains their registrations" not in repaired
        assert "Existing transfer guidance." in repaired

    def test_adds_hook_health_check_to_existing_guidance(
        self, fake_repo: Path
    ) -> None:
        # Guidance generated by 0.9.3 and earlier: no in-context check for
        # silently skipped hooks.
        old_guidance = (
            "# Existing Mycelium guidance\n\n"
            "### Automated Enforcement\n\n"
            "Mycelium installs six repository-local Claude Code hooks during `init`.\n\n"
            "Codex requires a one-time approval for each exact plugin command hook.\n\n"
            "### Knowledge Transfer (Cross-Project)\n\nExisting transfer guidance.\n"
        )
        (fake_repo / "MYCELIUM.md").write_text(old_guidance, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert (fake_repo / "MYCELIUM.md").read_text() == old_guidance
        assert mig.ensure_cross_agent_guidance(fake_repo) is True

        repaired = (fake_repo / "MYCELIUM.md").read_text()
        assert "`SESSION HANDOFF PATH:`" in repaired
        assert "Existing transfer guidance." in repaired
        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is False

    def test_repairs_legacy_shared_handoff_guidance(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        canonical_line = next(
            line
            for line in canonical.splitlines()
            if line.startswith("10. **Session summary**:")
        )
        legacy_line = (
            "10. **Session summary**: Write `.mycelium/last-session.md` with a "
            "brief summary of what was done, decisions made, and next steps"
        )
        stale = canonical.replace(canonical_line, legacy_line, 1)
        guidance_path.write_text(stale, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert guidance_path.read_text(encoding="utf-8") == stale
        assert mig.ensure_cross_agent_guidance(fake_repo) is True

        repaired = guidance_path.read_text(encoding="utf-8")
        assert canonical_line in repaired
        assert legacy_line not in repaired
        assert repaired.count("10. **Session summary**:") == 1
        assert mig.ensure_cross_agent_guidance(fake_repo) is False

    def test_adds_workflow_tool_check_to_existing_guidance(
        self, fake_repo: Path
    ) -> None:
        # Guidance generated before the declared-workflow release has no
        # workflow-tool line, so a session that never loads the analyze skill
        # was never asked to choose a tool.
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        workflow_line = next(
            line
            for line in canonical.splitlines()
            if line.startswith(WORKFLOW_PREFIX)
        )
        assert "python3 .mycelium/helper.py setup_workflow status" in workflow_line
        old = canonical.replace(workflow_line + "\n", "", 1)
        assert WORKFLOW_PREFIX not in old
        guidance_path.write_text(old, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert guidance_path.read_text(encoding="utf-8") == old
        assert mig.ensure_cross_agent_guidance(fake_repo) is True

        repaired = guidance_path.read_text(encoding="utf-8")
        assert repaired == canonical
        assert repaired.count(WORKFLOW_PREFIX) == 1
        assert mig.ensure_cross_agent_guidance(fake_repo) is False

    def test_workflow_tool_check_keeps_a_customized_rule(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        line = next(l for l in canonical.splitlines() if l.startswith(WORKFLOW_PREFIX))
        custom = canonical.replace(line, WORKFLOW_PREFIX + " DVC is required here.", 1)
        guidance_path.write_text(custom, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is False
        assert guidance_path.read_text(encoding="utf-8") == custom

    def test_workflow_tool_check_ignores_fenced_example_of_run_sh_rule(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = canonical.splitlines(keepends=True)
        run_sh = next(l for l in lines if l.startswith(RUN_SH_PREFIX))
        without = [l for l in lines if not l.startswith(WORKFLOW_PREFIX)]
        old = "".join(without)
        example = "Example of an old rule:\n\n```markdown\n" + run_sh + "```\n\n"
        old = old.replace("## Workflow\n", example + "## Workflow\n", 1)
        assert old.count(run_sh) == 2
        guidance_path.write_text(old, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is True
        repaired = guidance_path.read_text(encoding="utf-8")
        assert repaired.count(WORKFLOW_PREFIX) == 1
        fence_end = repaired.index("```\n\n## Workflow")
        assert repaired.index(WORKFLOW_PREFIX) > fence_end

    def test_workflow_tool_check_ignores_run_sh_rule_in_four_backtick_example(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = canonical.splitlines(keepends=True)
        run_sh = next(l for l in lines if l.startswith(RUN_SH_PREFIX))
        # Only the example holds the rule: migration must not edit the example.
        body = "".join(
            l for l in lines if not l.startswith(WORKFLOW_PREFIX) and l != run_sh
        )
        example = "````markdown\n```text\n" + run_sh + "```\n````\n\n"
        old = body.replace("## Workflow\n", example + "## Workflow\n", 1)
        guidance_path.write_text(old, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is False
        assert guidance_path.read_text(encoding="utf-8") == old

    def test_workflow_tool_check_skipped_when_anchor_line_customized(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = [
            line
            for line in canonical.splitlines(keepends=True)
            if not line.startswith(WORKFLOW_PREFIX)
            and not line.startswith(RUN_SH_PREFIX)
        ]
        custom = "".join(lines)
        guidance_path.write_text(custom, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is False
        assert guidance_path.read_text(encoding="utf-8") == custom

    def test_adds_claude_science_check_to_existing_guidance(
        self, fake_repo: Path
    ) -> None:
        # Guidance generated before the Claude Science check existed has no
        # line for it; the standing rules in MYCELIUM.md should include it.
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = canonical.splitlines()
        rule = next(line for line in lines if line.startswith(CLAUDE_SCIENCE_PREFIX))
        assert "python3 .mycelium/helper.py setup_claude_science status" in rule
        workflow = next(line for line in lines if line.startswith(WORKFLOW_PREFIX))
        assert lines.index(rule) == lines.index(workflow) + 1
        old = canonical.replace(rule + "\n", "", 1)
        assert CLAUDE_SCIENCE_PREFIX not in old
        guidance_path.write_text(old, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert guidance_path.read_text(encoding="utf-8") == old
        assert mig.ensure_cross_agent_guidance(fake_repo) is True

        repaired = guidance_path.read_text(encoding="utf-8")
        assert repaired == canonical
        assert mig.ensure_cross_agent_guidance(fake_repo) is False

    def test_adds_claude_science_check_after_legacy_workflow_rule_when_run_sh_customized(
        self, fake_repo: Path
    ) -> None:
        """An existing repo with the pre-launcher canonical workflow rule and a
        customized run.sh rule still receives the Claude Science rule without
        rewriting its existing workflow or run.sh guidance."""
        import init_repo

        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = canonical.splitlines(keepends=True)
        science_line = next(l for l in lines if l.startswith(CLAUDE_SCIENCE_PREFIX))
        workflow_line = next(l for l in lines if l.startswith(WORKFLOW_PREFIX))
        run_sh_line = next(l for l in lines if l.startswith(RUN_SH_PREFIX))
        legacy_doc = canonical.replace(science_line, "", 1)
        legacy_doc = legacy_doc.replace(workflow_line, init_repo._LEGACY_WORKFLOW_RULE_LINE, 1)
        custom_run_sh = "- Every analysis has a custom reproduction entry point\n"
        legacy_doc = legacy_doc.replace(run_sh_line, custom_run_sh, 1)
        guidance_path.write_text(legacy_doc, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo, dry_run=True) is True
        assert guidance_path.read_text(encoding="utf-8") == legacy_doc
        assert mig.ensure_cross_agent_guidance(fake_repo) is True

        repaired = guidance_path.read_text(encoding="utf-8")
        repaired_lines = repaired.splitlines(keepends=True)
        assert init_repo._LEGACY_WORKFLOW_RULE_LINE in repaired_lines
        assert custom_run_sh in repaired_lines
        assert science_line in repaired_lines
        assert repaired_lines.index(science_line) == (
            repaired_lines.index(init_repo._LEGACY_WORKFLOW_RULE_LINE) + 1
        )
        assert mig.ensure_cross_agent_guidance(fake_repo) is False

    def test_guidance_older_than_both_rules_gets_both_in_order(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        old = "".join(
            line
            for line in canonical.splitlines(keepends=True)
            if not line.startswith((WORKFLOW_PREFIX, CLAUDE_SCIENCE_PREFIX))
        )
        guidance_path.write_text(old, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is True
        assert guidance_path.read_text(encoding="utf-8") == canonical
        assert mig.ensure_cross_agent_guidance(fake_repo) is False

    def test_claude_science_check_keeps_a_customized_rule(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        line = next(
            l for l in canonical.splitlines() if l.startswith(CLAUDE_SCIENCE_PREFIX)
        )
        custom = canonical.replace(
            line, CLAUDE_SCIENCE_PREFIX + " This lab keeps it on.", 1
        )
        guidance_path.write_text(custom, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is False
        assert guidance_path.read_text(encoding="utf-8") == custom

    def test_claude_science_check_is_added_beside_a_customized_workflow_rule(
        self, fake_repo: Path
    ) -> None:
        # A repository that rewrote its workflow rule still needs this one;
        # the customized rule itself must come through unchanged.
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = canonical.splitlines(keepends=True)
        custom_workflow = WORKFLOW_PREFIX + " DVC is required here.\n"
        old_lines = [
            custom_workflow if line.startswith(WORKFLOW_PREFIX) else line
            for line in lines
            if not line.startswith(CLAUDE_SCIENCE_PREFIX)
        ]
        guidance_path.write_text("".join(old_lines), encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is True
        repaired = guidance_path.read_text(encoding="utf-8").splitlines(keepends=True)
        rule = next(l for l in lines if l.startswith(CLAUDE_SCIENCE_PREFIX))
        assert repaired.count(rule) == 1
        assert repaired.count(custom_workflow) == 1
        run_sh = next(i for i, l in enumerate(repaired) if l.startswith(RUN_SH_PREFIX))
        assert repaired[run_sh + 1] == rule
        assert [l for l in repaired if l != rule] == old_lines
        assert mig.ensure_cross_agent_guidance(fake_repo) is False

    def test_claude_science_check_ignores_fenced_examples(
        self, fake_repo: Path
    ) -> None:
        # A quoted copy of the rule is not the rule, and a quoted copy of the
        # line it goes after is not where it goes.
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        lines = canonical.splitlines(keepends=True)
        rule = next(l for l in lines if l.startswith(CLAUDE_SCIENCE_PREFIX))
        workflow = next(l for l in lines if l.startswith(WORKFLOW_PREFIX))
        old = "".join(l for l in lines if l != rule)
        example = "Example:\n\n```markdown\n" + workflow + rule + "```\n\n"
        old = old.replace("## Workflow\n", example + "## Workflow\n", 1)
        guidance_path.write_text(old, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is True
        repaired = guidance_path.read_text(encoding="utf-8")
        assert repaired.count(rule) == 2
        added = repaired.rindex(rule)
        assert added > repaired.index("```\n\n## Workflow")
        assert repaired[:added].endswith(workflow)
        assert repaired[:added] + repaired[added + len(rule):] == old

    def test_claude_science_check_skipped_when_no_generated_line_to_follow(
        self, fake_repo: Path
    ) -> None:
        mig.migrate_one(fake_repo)
        guidance_path = fake_repo / "MYCELIUM.md"
        canonical = guidance_path.read_text(encoding="utf-8")
        custom = "".join(
            line
            for line in canonical.splitlines(keepends=True)
            if not line.startswith(
                (WORKFLOW_PREFIX, RUN_SH_PREFIX, CLAUDE_SCIENCE_PREFIX)
            )
        )
        guidance_path.write_text(custom, encoding="utf-8")

        assert mig.ensure_cross_agent_guidance(fake_repo) is False
        assert guidance_path.read_text(encoding="utf-8") == custom

    def test_skips_when_no_living_dir(self, tmp_path: Path) -> None:
        no_living = tmp_path / "not-mycelium"
        no_living.mkdir()
        result = mig.migrate_one(no_living)
        assert "_skip" in result


class TestScanForRepos:
    def test_finds_only_dirs_with_living(self, tmp_path: Path) -> None:
        (tmp_path / "good-repo" / ".living").mkdir(parents=True)
        (tmp_path / "another-good" / ".living").mkdir(parents=True)
        (tmp_path / "no-living").mkdir()
        (tmp_path / "file-not-dir").write_text("hi")

        repos = mig.scan_for_repos(tmp_path)
        names = {r.name for r in repos}
        assert names == {"good-repo", "another-good"}


class TestCli:
    def test_dry_run_does_not_write(self, fake_repo: Path) -> None:
        original_claude = (fake_repo / "CLAUDE.md").read_text()
        result = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "migrate_existing_repos.py"),
                "--repo",
                str(fake_repo),
                "--dry-run",
                "--skip-memory",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        # CLAUDE.md untouched
        assert (fake_repo / "CLAUDE.md").read_text() == original_claude
        # No INDEX.md written
        assert not (fake_repo / ".living" / "INDEX.md").exists()
        assert "applied" in result.stdout
