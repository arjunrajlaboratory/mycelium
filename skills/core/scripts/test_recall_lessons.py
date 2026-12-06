#!/usr/bin/env python3
"""Tests for recall_lessons.py."""

import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(_SCRIPT_DIR))

import recall_lessons as rl  # noqa: E402


@pytest.fixture()
def living_dir(tmp_path: Path) -> Path:
    d = tmp_path / ".living"
    d.mkdir()
    return d


def _seed(living_dir: Path) -> None:
    """Common fixture: 4 learnings, 2 decisions across a few tags/dates."""
    (living_dir / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-01-15] Old debugging insight\n"
        "**Tags**: [debugging, pytest]\n\n"
        "Body of L-1.\n\n"
        "### [2026-03-01] Pydantic strict mode trap\n"
        "**Tags**: [pydantic, gotcha]\n\n"
        "Body of L-2.\n\n"
        "### [2026-04-01] Recent debugging tip\n"
        "**Tags**: [debugging, asyncio]\n\n"
        "Body of L-3.\n\n"
        "### Untagged untitled\n\n"
        "Body of L-4.\n",
        encoding="utf-8",
    )
    (living_dir / "decisions.md").write_text(
        "# Decisions\n\n"
        "### [2026-02-10] Adopt structlog\n"
        "**Tags**: [logging, infrastructure]\n\n"
        "Rationale of D-1.\n\n"
        "### [2026-04-10] Use pytest-asyncio\n"
        "**Tags**: [testing, asyncio]\n\n"
        "Rationale of D-2.\n",
        encoding="utf-8",
    )


class TestRecall:
    def test_filter_by_single_tag(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["debugging"])
        ids = {r["id"] for r in results}
        assert ids == {"L-1", "L-3"}

    def test_filter_by_multiple_tags_any_match(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["pydantic", "logging"])
        ids = {r["id"] for r in results}
        assert ids == {"L-2", "D-1"}

    def test_filter_by_id(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, ids=["L-3"])
        assert len(results) == 1
        assert results[0]["id"] == "L-3"
        assert "Recent debugging tip" in results[0]["title"]

    def test_filter_by_id_combined_with_tag(self, living_dir: Path) -> None:
        """Tag and ID filters both must match (AND across filter types)."""
        _seed(living_dir)
        # L-3 has debugging, L-2 doesn't
        results = rl.recall(living_dir, tags=["debugging"], ids=["L-2", "L-3"])
        assert {r["id"] for r in results} == {"L-3"}

    def test_filter_since(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, since="2026-03-15")
        ids = {r["id"] for r in results}
        assert ids == {"L-3", "D-2"}

    def test_since_excludes_undated_entries(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, since="2020-01-01")
        ids = {r["id"] for r in results}
        # L-4 has no date, must be excluded
        assert "L-4" not in ids

    def test_file_filter_learnings_only(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["asyncio"], file_filter="learnings")
        assert {r["id"] for r in results} == {"L-3"}

    def test_file_filter_decisions_only(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["asyncio"], file_filter="decisions")
        assert {r["id"] for r in results} == {"D-2"}

    def test_max_results_limit(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["debugging"], max_results=1)
        assert len(results) == 1
        # Most recent first — L-3 wins
        assert results[0]["id"] == "L-3"

    def test_no_filters_returns_everything_capped(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir)
        # 4 learnings + 2 decisions = 6 total
        assert len(results) == 6

    def test_no_match_returns_empty(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["nonexistent-tag"])
        assert results == []

    def test_entry_text_includes_body(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, ids=["L-2"])
        text = results[0]["text"]
        assert "Pydantic strict mode trap" in text
        assert "**Tags**: [pydantic, gotcha]" in text
        assert "Body of L-2." in text


class TestCli:
    def test_subprocess_returns_zero_on_match(self, living_dir: Path) -> None:
        _seed(living_dir)
        result = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "recall_lessons.py"),
                "--living-dir",
                str(living_dir),
                "--tag",
                "debugging",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "Recent debugging tip" in result.stdout
        assert "Old debugging insight" in result.stdout

    def test_subprocess_returns_one_on_no_match(self, living_dir: Path) -> None:
        _seed(living_dir)
        result = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "recall_lessons.py"),
                "--living-dir",
                str(living_dir),
                "--tag",
                "nonexistent",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1

    def test_count_only_prints_count_not_text(self, living_dir: Path) -> None:
        _seed(living_dir)
        result = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "recall_lessons.py"),
                "--living-dir",
                str(living_dir),
                "--tag",
                "debugging",
                "--count-only",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "2 matches" in result.stdout
        assert "Recent debugging tip" not in result.stdout

    def test_repeatable_tag_flag(self, living_dir: Path) -> None:
        _seed(living_dir)
        result = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "recall_lessons.py"),
                "--living-dir",
                str(living_dir),
                "--tag",
                "pydantic",
                "--tag",
                "logging",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        assert "L-2" in result.stdout
        assert "D-1" in result.stdout

    def test_bad_living_dir_exits_two(self, tmp_path: Path) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "recall_lessons.py"),
                "--living-dir",
                str(tmp_path / "nonexistent"),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2


def _run(living_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_DIR / "recall_lessons.py"),
            "--living-dir",
            str(living_dir),
            *args,
        ],
        capture_output=True,
        text=True,
    )


def _seed_many_decisions(living_dir: Path, n: int) -> None:
    """n decisions on one tag, oldest first, one per day of 2026-01."""
    blocks = [
        f"### [2026-01-{i:02d}] Batch choice {i}\n**Tags**: [batch]\n\nBody {i}.\n"
        for i in range(1, n + 1)
    ]
    (living_dir / "decisions.md").write_text(
        "# Decisions\n\n" + "\n".join(blocks), encoding="utf-8"
    )


class TestTerm:
    """--term finds entries by their text, so untagged entries are reachable."""

    def _seed_untagged(self, living_dir: Path) -> None:
        (living_dir / "decisions.md").write_text(
            "# Decisions\n\n"
            "### [2026-05-01] Model choice\n\n"
            "**Decision**: Use LIMMA-voom for DE.\n\n"
            "### [2026-05-02] Plot palette\n\n"
            "**Decision**: Okabe-Ito.\n\n"
            "### [2026-05-03] Switch to DESeq2\n\n"
            "**Supersedes**: [2026-05-01] Model choice\n",
            encoding="utf-8",
        )

    def test_term_matches_untagged_entry_body(self, living_dir: Path) -> None:
        self._seed_untagged(living_dir)
        results = rl.recall(living_dir, terms=["limma"])
        assert [r["title"] for r in results] == ["Model choice"]

    def test_terms_are_any_match_and_case_insensitive(self, living_dir: Path) -> None:
        self._seed_untagged(living_dir)
        results = rl.recall(living_dir, terms=["limma", "deseq2"])
        assert {r["title"] for r in results} == {"Model choice", "Switch to DESeq2"}

    def test_term_is_literal_not_a_regex(self, living_dir: Path) -> None:
        self._seed_untagged(living_dir)
        assert rl.recall(living_dir, terms=["limma.voom"]) == []
        assert [r["title"] for r in rl.recall(living_dir, terms=["limma-voom"])] == [
            "Model choice"
        ]

    def test_term_composes_with_tag(self, living_dir: Path) -> None:
        _seed(living_dir)
        results = rl.recall(living_dir, tags=["debugging"], terms=["Body of L-3"])
        assert [r["id"] for r in results] == ["L-3"]

    def test_cli_term_flag_is_repeatable(self, living_dir: Path) -> None:
        self._seed_untagged(living_dir)
        result = _run(living_dir, "--file", "decisions", "--term", "limma", "--term", "okabe")
        assert result.returncode == 0
        assert "Model choice" in result.stdout
        assert "Plot palette" in result.stdout
        assert "Switch to DESeq2" not in result.stdout


class TestNoSilentCap:
    """A capped result says so; --max 0 and --count-only see every match."""

    def test_max_zero_returns_every_match(self, living_dir: Path) -> None:
        _seed_many_decisions(living_dir, 25)
        assert len(rl.recall(living_dir, tags=["batch"], max_results=0)) == 25

    def test_cli_max_zero_includes_the_oldest_entry(self, living_dir: Path) -> None:
        _seed_many_decisions(living_dir, 25)
        result = _run(living_dir, "--tag", "batch", "--max", "0")
        assert result.returncode == 0
        assert "Batch choice 1\n" in result.stdout
        assert result.stdout.count("[decisions] D-") == 25
        assert "showing" not in result.stderr

    def test_count_only_reports_the_uncapped_total(self, living_dir: Path) -> None:
        _seed_many_decisions(living_dir, 25)
        result = _run(living_dir, "--tag", "batch", "--count-only")
        assert result.returncode == 0
        assert result.stdout.strip() == "25 matches"

    def test_truncation_is_announced(self, living_dir: Path) -> None:
        _seed_many_decisions(living_dir, 25)
        result = _run(living_dir, "--tag", "batch")
        assert result.returncode == 0
        assert result.stdout.count("[decisions] D-") == 20
        assert "showing 20 of 25 matches" in result.stderr
        assert "--max 0" in result.stderr

    def test_no_note_when_nothing_is_cut(self, living_dir: Path) -> None:
        _seed(living_dir)
        result = _run(living_dir, "--tag", "debugging")
        assert result.returncode == 0
        assert result.stderr == ""

    def test_negative_max_is_a_usage_error(self, living_dir: Path) -> None:
        _seed(living_dir)
        assert _run(living_dir, "--max", "-1").returncode == 2


class TestFollow:
    """--follow adds later entries that cite a matched entry by heading title."""

    def _seed_chain(self, living_dir: Path) -> None:
        (living_dir / "decisions.md").write_text(
            "# Decisions\n\n"
            "### [2026-04-20] Earlier note on Model choice\n\n"
            "**Decision**: Mentions Model choice but predates it.\n\n"
            "### [2026-05-01] Model choice\n\n"
            "**Decision**: Use limma-voom.\n\n"
            "### [2026-05-02] Plot palette\n\n"
            "**Decision**: Okabe-Ito.\n\n"
            "### [2026-06-01] Switch differential-expression model\n\n"
            "**Decision**: DESeq2.\n\n"
            "**Supersedes**: [2026-05-01] Model choice\n\n"
            "### [2026-07-01] Revert to edgeR\n\n"
            "**Decision**: edgeR.\n\n"
            "**Supersedes**: [2026-06-01] Switch differential-expression model\n",
            encoding="utf-8",
        )
        (living_dir / "learnings.md").write_text(
            "# Learnings\n\n"
            "### [2026-08-01] Gotcha about Model choice\n\nBody.\n",
            encoding="utf-8",
        )

    def test_follow_walks_the_whole_supersession_chain(self, living_dir: Path) -> None:
        self._seed_chain(living_dir)
        results = rl.recall(
            living_dir, terms=["limma"], file_filter="decisions", follow=True
        )
        assert [r["title"] for r in results] == [
            "Revert to edgeR",
            "Switch differential-expression model",
            "Model choice",
        ]

    def test_without_follow_the_successor_is_missed(self, living_dir: Path) -> None:
        self._seed_chain(living_dir)
        results = rl.recall(living_dir, terms=["limma"], file_filter="decisions")
        assert [r["title"] for r in results] == ["Model choice"]

    def test_follow_ignores_earlier_mentions_and_other_files(
        self, living_dir: Path
    ) -> None:
        self._seed_chain(living_dir)
        titles = {
            r["title"]
            for r in rl.recall(living_dir, terms=["limma"], file_filter="all", follow=True)
        }
        assert "Earlier note on Model choice" not in titles
        assert "Gotcha about Model choice" not in titles
        assert "Plot palette" not in titles

    def test_cli_follow_flag(self, living_dir: Path) -> None:
        self._seed_chain(living_dir)
        result = _run(
            living_dir, "--file", "decisions", "--max", "0", "--term", "limma", "--follow"
        )
        assert result.returncode == 0
        assert "Revert to edgeR" in result.stdout
        assert "Switch differential-expression model" in result.stdout

    def test_cli_expand_defaults_living_dir_and_accepts_multiple_ids(self, tmp_path: Path) -> None:
        ld = tmp_path / ".living"
        ld.mkdir()
        _seed(ld)
        res = subprocess.run(
            [
                sys.executable,
                str(_SCRIPT_DIR / "recall_lessons.py"),
                "--expand",
                "L-1",
                "D-1",
            ],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        assert "Body of L-1." in res.stdout
        assert "Rationale of D-1." in res.stdout

    def test_system_python39_import_and_expand_optin_boundaries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if Path("/usr/bin/python3").exists():
            py_res = subprocess.run(
                ["/usr/bin/python3", str(_SCRIPT_DIR / "recall_lessons.py"), "--help"],
                capture_output=True,
                text=True,
            )
            assert py_res.returncode == 0, py_res.stderr

        parent = tmp_path / "ParentOrg"
        p_living = parent / ".living"
        p_living.mkdir(parents=True)
        (p_living / "learnings.md").write_text(
            "# Learnings\n\n### [2026-10-01] Parent-only rule\n**Rule**: Never leak parent.\n",
            encoding="utf-8",
        )
        (p_living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

        gdir = tmp_path / "global_k"
        gdir.mkdir()
        (gdir / "python.md").write_text(
            "# Python\n\n### [2026-10-02] Global rule\n**What:** Global tip.\n**Scope:** general\n",
            encoding="utf-8",
        )

        child = parent / "ChildRepo"
        c_living = child / ".living"
        (c_living / "findings").mkdir(parents=True)
        (c_living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
        (c_living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
        (c_living / "findings" / "cohort_alpha.md").write_text(
            "# Cohort Alpha\n\n## F-001: Alpha holds\n**Status:** active\n**Claim:** Holds.\n",
            encoding="utf-8",
        )

        monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
        monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
        monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))

        # With opt-ins OFF, parent L-1 and global G-python-1 MUST NOT leak
        assert rl.expand_entries(c_living, ["L-1", "G-python-1"]) == []

        # Finding source_path uses exact topic filename, not findings.md
        f_exp = rl.expand_entries(c_living, ["F-1"])
        assert len(f_exp) == 1
        assert f_exp[0]["source_path"].endswith(".living/findings/cohort_alpha.md")

        # Parent expansion uses parent: canonical_key when opted in
        p_exp = rl.expand_entries(c_living, ["L-1"], include_parent=True)
        assert len(p_exp) == 1
        assert p_exp[0]["canonical_key"].startswith("parent:")

        # Symlinked --living-dir rejected before .resolve()
        sym_living = tmp_path / "sym_living"
        sym_living.symlink_to(c_living)
        sym_cli = subprocess.run(
            [sys.executable, str(_SCRIPT_DIR / "recall_lessons.py"), "--living-dir", str(sym_living), "--expand", "F-1"],
            capture_output=True,
            text=True,
        )
        assert sym_cli.returncode == 2


# --- Finding IDs are project-wide, and the index keeps the authored F-NNN ---------------


@pytest.fixture()
def findings_living(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(tmp_path / "home" / ".mycelium" / "knowledge"))
    monkeypatch.delenv("MYCELIUM_FEDERATED_RECALL", raising=False)
    monkeypatch.delenv("MYCELIUM_GLOBAL_RECALL", raising=False)
    living = tmp_path / "repo" / ".living"
    living.mkdir(parents=True)
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    return living


def _finding_ids(living: Path) -> dict:
    import memory_index as mi

    return {e["title"]: e["entry_id"] for e in mi.parse_living_entries(living) if e["source_file"] == "findings"}


def test_second_topic_does_not_restart_at_f001(findings_living: Path) -> None:
    import record_living_entry as rle

    a = rle.record_finding(findings_living, topic="calibration", claim="Alpha holds.", implications="i.")
    b = rle.record_finding(findings_living, topic="batch-effects", claim="Batch two drifts.", implications="i.")
    c = rle.record_finding(findings_living, topic="calibration", claim="Beta holds.", implications="i.")
    assert [a["finding_id"], b["finding_id"], c["finding_id"]] == ["F-001", "F-002", "F-003"]


def test_finding_numbering_continues_after_the_highest_id_in_any_topic(findings_living: Path) -> None:
    import record_living_entry as rle

    fdir = findings_living / "findings"
    fdir.mkdir()
    (fdir / "old-topic.md").write_text(
        "# old-topic\n\n## F-007: Earlier finding\n**Status:** supported\n"
        "```markdown\n## F-099: example inside a fence\n```\n",
        encoding="utf-8",
    )
    res = rle.record_finding(findings_living, topic="new-topic", claim="Fresh claim.", implications="i.")
    assert res["finding_id"] == "F-008"


def test_index_keeps_authored_finding_ids_and_expand_accepts_both_spellings(findings_living: Path) -> None:
    import record_living_entry as rle

    rle.record_finding(findings_living, topic="calibration", claim="Alpha calibration holds.", implications="i.")
    rle.record_finding(findings_living, topic="batch-effects", claim="Batch two drifts upward.", implications="i.")
    assert _finding_ids(findings_living) == {"Alpha calibration holds.": "F-001", "Batch two drifts upward.": "F-002"}

    for spelling in ("F-002", "F-2", "f-002"):
        out = rl.expand_entries(findings_living, [spelling])
        assert [r["title"] for r in out] == ["Batch two drifts upward."], spelling
    assert [r["title"] for r in rl.expand_entries(findings_living, ["F-1"])] == ["Alpha calibration holds."]


def test_legacy_duplicate_finding_ids_across_topics_stay_indexable(findings_living: Path, tmp_path: Path) -> None:
    """Older projects numbered per file; two F-001 must not collide in the index."""
    import memory_index as mi

    fdir = findings_living / "findings"
    fdir.mkdir()
    (fdir / "alpha.md").write_text("# alpha\n\n## F-001: Alpha holds\n**Status:** supported\n", encoding="utf-8")
    (fdir / "beta.md").write_text("# beta\n\n## F-001: Beta holds\n**Status:** supported\n", encoding="utf-8")
    (fdir / "notes.md").write_text("# Narrative notes\n\nSome prose.\n", encoding="utf-8")

    ids = _finding_ids(findings_living)
    assert ids["Alpha holds"] == "F-001"
    assert ids["Beta holds"] == "beta:F-001"
    assert ids["Narrative notes"] == "F-2"  # positional ids skip authored numbers
    stats = mi.build_index(findings_living, tmp_path / "idx.sqlite", force=True)
    assert stats["total_entries"] == 3
    assert [r["title"] for r in rl.expand_entries(findings_living, ["beta:F-001"])] == ["Beta holds"]


def test_repeated_qualified_finding_ids_get_a_file_order_suffix(findings_living: Path, tmp_path: Path) -> None:
    """An earlier topic claims F-001 and a later one holds two F-001s: each still gets its own ID."""
    import memory_index as mi

    fdir = findings_living / "findings"
    fdir.mkdir()
    (fdir / "alpha.md").write_text("# alpha\n\n## F-001: Alpha holds\n**Status:** supported\n", encoding="utf-8")
    (fdir / "beta.md").write_text(
        "# beta\n\n## F-001: Beta first\n**Status:** supported\n\n"
        "## F-001: Beta second\n**Status:** supported\n\n"
        "## F-001: Beta third\n**Status:** supported\n",
        encoding="utf-8",
    )
    ids = _finding_ids(findings_living)
    assert ids == {
        "Alpha holds": "F-001",
        "Beta first": "beta:F-001",
        "Beta second": "beta:F-001#2",
        "Beta third": "beta:F-001#3",
    }
    stats = mi.build_index(findings_living, tmp_path / "idx.sqlite", force=True)
    assert stats["total_entries"] == 4
    assert [r["title"] for r in rl.expand_entries(findings_living, ["beta:F-001"])] == ["Beta first"]
    assert [r["title"] for r in rl.expand_entries(findings_living, ["beta:F-001#2"])] == ["Beta second"]
    assert [r["title"] for r in rl.expand_entries(findings_living, ["F-001"])] == ["Alpha holds"]
