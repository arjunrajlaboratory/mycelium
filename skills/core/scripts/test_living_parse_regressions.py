"""Regressions in how `.living/` entries are parsed, ranked and written.

Each test pins one way an entry that was written could go missing, change
status, or rank wrongly once read back.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import generate_index as gi  # noqa: E402
import memory_index as mi  # noqa: E402
import record_living_entry as rle  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(tmp_path / "home" / ".mycelium" / "knowledge"))
    monkeypatch.delenv("MYCELIUM_FEDERATED_RECALL", raising=False)
    monkeypatch.delenv("MYCELIUM_GLOBAL_RECALL", raising=False)


def _living(tmp_path: Path, **files: str | bytes) -> Path:
    living = tmp_path / "repo" / ".living"
    living.mkdir(parents=True)
    for name, content in files.items():
        target = living / f"{name}.md"
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    return living


def _by_title(living: Path) -> dict[str, dict]:
    return {e["title"]: e for e in mi.parse_living_entries(living)}


# 1. conventions.md uses `## Title` entries, as generate_index and SessionStart count them.
CONVENTIONS = (
    "# Conventions\n\n"
    "## Log-transform counts\nUse np.log1p before PCA.\n\n"
    "## Testing\nEvery new analysis script needs a smoke test in tests/ that runs on the toy "
    "dataset and checks output shapes.\n\n"
    "## Figure DPI\nSave all figures at 600 dpi as PDF; never PNG for manuscripts. Source: L-3, L-9.\n\n"
    "## Seeds\nSet numpy and torch random seeds at the top of every script.\n"
)


def test_every_conventions_h2_is_an_entry_like_generate_index(tmp_path: Path) -> None:
    living = _living(tmp_path, conventions=CONVENTIONS)
    conventions = [e for e in mi.parse_living_entries(living) if e["source_file"] == "conventions"]
    expected = [(e["id"], e["title"]) for e in gi.collect_entries(living / "conventions.md", "conventions", "C")]
    assert [(e["entry_id"], e["title"]) for e in conventions] == expected
    assert [t for _, t in expected] == ["Log-transform counts", "Testing", "Figure DPI", "Seeds"]


def test_conventions_h3_stays_inside_its_h2_entry(tmp_path: Path) -> None:
    living = _living(
        tmp_path,
        conventions="# Conventions\n\n## Seeds\nSet seeds.\n\n### Example\nnp.random.seed(0)\n",
    )
    conventions = [e for e in mi.parse_living_entries(living) if e["source_file"] == "conventions"]
    assert [e["title"] for e in conventions] == ["Seeds"]
    assert "np.random.seed(0)" in conventions[0]["body"]


def test_legacy_learnings_still_skip_boilerplate_h2(tmp_path: Path) -> None:
    living = _living(tmp_path, learnings="# Learnings\n\n## Testing\nshort\n\n### [2024-01-01] Real\n**Rule**: x.\n")
    assert list(_by_title(living)) == ["Real"]


# 2. Status comes from the explicit Status field or a heading marker only.
@pytest.mark.parametrize(
    "body",
    [
        "**Rule**: INDEX.md lists retired entries with an [obsolete] tag; keep it out of titles.\n",
        "**Rule**: Never edit an old decision.\n\nExample:\n```\n**Status**: superseded\n```\n",
        "**Rule**: Mark replaced plans [SUPERSEDED] in the wiki.\n**Status**: active\n",
        "**Rule**: Old TPM plans are tagged [RETRACTED] or [REJECTED] in the tracker.\n",
    ],
)
def test_body_prose_and_fences_do_not_decide_status(tmp_path: Path, body: str) -> None:
    living = _living(tmp_path, learnings=f"# Learnings\n\n### [2024-01-01] How to retire an entry\n{body}")
    assert _by_title(living)["How to retire an entry"]["status"] == "active"


def test_explicit_status_and_heading_marker_still_retire(tmp_path: Path) -> None:
    living = _living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2024-01-01] Explicit\n**Rule**: a.\n**Status**: superseded\n\n"
            "### [2024-01-02] [SUPERSEDED] Marked heading\n**Rule**: b.\n"
        ),
    )
    entries = _by_title(living)
    assert entries["Explicit"]["status"] == "superseded"
    assert next(e for t, e in entries.items() if "Marked heading" in t)["status"] == "superseded"


def test_recorded_learning_mentioning_obsolete_stays_active(tmp_path: Path) -> None:
    living = _living(tmp_path, learnings="# Learnings\n")
    rle.record_learning(
        living,
        title="Index retired entries",
        category="tip",
        rule="List retired entries in INDEX.md with an [obsolete] tag.",
        what_happened="Retired entries were mixed with live ones.",
        why_it_matters="Readers trusted stale entries.",
    )
    assert _by_title(living)["Index retired entries"]["status"] == "active"


# 3. HTML comments hide entries, including ones spanning several lines.
COMMENTED = (
    "# Learnings\n\n"
    "<!-- Retired 2024-06: wrong, kept for history\n"
    "### [2024-01-01] Use TPM for bulk RNA normalization across samples\n"
    "**Rule**: Normalize bulk RNA-seq counts with TPM before differential expression.\n"
    "-->\n\n"
    "### [2024-07-01] Use DESeq2 size factors\n"
    "**Rule**: Use DESeq2 median-of-ratios size factors for differential expression.\n"
    "<!-- ### [2024-08-01] One-line commented entry -->\n"
)


def test_entries_inside_html_comments_are_not_indexed(tmp_path: Path) -> None:
    living = _living(tmp_path, learnings=COMMENTED)
    entries = mi.parse_living_entries(living)
    assert [e["title"] for e in entries] == ["Use DESeq2 size factors"]
    assert "TPM" not in entries[0]["body"]


def test_commented_entry_is_not_recalled(tmp_path: Path) -> None:
    living = _living(tmp_path, learnings=COMMENTED)
    res = mi.query_index(living, prompt="normalize bulk RNA counts with TPM before differential expression")
    assert all("TPM" not in m["title"] for m in res["matches"])


def test_comment_markers_inside_a_fence_do_not_hide_entries(tmp_path: Path) -> None:
    living = _living(
        tmp_path,
        learnings="# Learnings\n\n### [2024-01-01] First\n```html\n<!-- open\n```\n\n### [2024-01-02] Second\n**Rule**: b.\n",
    )
    assert list(_by_title(living)) == ["First", "Second"]


# 4. bm25 weights must skip the UNINDEXED entry_id column.
def test_title_weight_applies_to_the_title_column(tmp_path: Path) -> None:
    filler = "".join(
        f"### [2024-02-{i + 1:02d}] Other {i}\n**Rule**: unrelated topic number {i} on reviewers.\n\n" for i in range(10)
    )
    living = _living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2024-01-01] Zorblax layer handling\n**Rule**: Use the lab palette for every figure.\n\n"
            "### [2024-01-02] Plot styling notes\n**Rule**: Use the lab palette for every figure.\n"
            "Aside: zorblax came up once.\n\n" + filler
        ),
    )
    mi.build_index(living)
    conn = sqlite3.connect(mi.default_db_path(living))
    try:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(entries_fts)")]
        weights = mi.FTS_BM25_WEIGHTS
        assert len(weights) == len(columns) and columns[0] == "entry_id" and weights[0] == 0.0
        assert dict(zip(columns, weights))["title"] == max(weights)
        rows = conn.execute(
            f"SELECT e.title, -bm25(entries_fts, {', '.join(map(str, weights))}) "
            "FROM entries_fts JOIN entries e ON e.entry_id = entries_fts.entry_id WHERE entries_fts MATCH ?",
            ('"zorblax"',),
        ).fetchall()
    finally:
        conn.close()
    scores = dict(rows)
    # Title 3.0 plus body 1.0 (the heading is also in the body) against body 1.0
    # alone. Weights shifted one column gave title 2.0 + body 2.0 against 2.0.
    assert scores["Zorblax layer handling"] / scores["Plot styling notes"] > 1.5


def test_query_index_ranks_by_the_intended_column_weights(tmp_path: Path) -> None:
    """The weights decide the order `query_index` returns.

    A title match cannot show the shift: the heading is also in the body, so it
    scores title + body = 3.0 + 1.0 with the right weights and 2.0 + 2.0 with
    the shifted ones, and the title bonus keeps it first either way. An anchor
    match against a tags match does show it. Each term also sits in the body.
    Right weights: anchors 2.5 + body 1.0 beat tags 2.0 + body 1.0. Shifted
    weights gave anchors 1.0 + body 2.0 against tags 2.5 + body 2.0, so the
    tags entry ranked first.
    """
    filler = "".join(
        f"### [2024-02-{i + 1:02d}] Other {i}\n**Rule**: unrelated topic number {i} on reviewers.\n\n" for i in range(10)
    )
    living = _living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2024-01-01] Plot styling notes\n**Rule**: Use the lab palette for every figure.\n"
            "**Tags**: zorblax, quuxify, frobnicate\n\n"
            "### [2024-01-02] Figure export notes\n**Rule**: Export every figure as vector PDF.\n"
            "**Applies when**: `zorblax_quuxify_frobnicate.py` runs.\n\n" + filler
        ),
    )
    res = mi.query_index(living, prompt="zorblax quuxify frobnicate", max_results=10, min_score=0.0)
    assert [m["title"] for m in res["matches"]] == ["Figure export notes", "Plot styling notes"]


# 5. The writer closes a fence left open at the end of the file.
@pytest.mark.parametrize(
    "tail",
    ["```python\nx = 1\n", "~~~~\nraw\n", "> ```\n> quoted", "- item\n  ```\n  code\n"],
)
def test_learning_appended_after_an_unclosed_fence_is_readable(tmp_path: Path, tail: str) -> None:
    living = _living(tmp_path, learnings=f"# Learnings\n\n### [2024-01-01] First\n**Rule**: a.\n{tail}")
    rle.record_learning(
        living,
        title="After the open fence",
        category="tip",
        rule="Close code fences.",
        what_happened="A fence was left open.",
        why_it_matters="Later entries vanished.",
    )
    text = (living / "learnings.md").read_text(encoding="utf-8")
    assert text.startswith(f"# Learnings\n\n### [2024-01-01] First\n**Rule**: a.\n{tail}")
    assert list(_by_title(living)) == ["First", "After the open fence"]


def test_closed_fence_is_left_alone(tmp_path: Path) -> None:
    original = "# Learnings\n\n### [2024-01-01] First\n```\nx\n```\n"
    living = _living(tmp_path, learnings=original)
    rle.record_learning(
        living, title="Second", category="tip", rule="r.", what_happened="w.", why_it_matters="y."
    )
    text = (living / "learnings.md").read_text(encoding="utf-8")
    assert text.count("```") == 2
    assert list(_by_title(living)) == ["First", "Second"]


# 6. A leading UTF-8 byte-order mark does not hide the first entry.
def test_bom_does_not_hide_the_first_entry(tmp_path: Path) -> None:
    living = _living(
        tmp_path,
        learnings="﻿### [2024-01-01] First entry with BOM\n**Rule**: Normalize counts.\n\n"
        "### [2024-01-02] Second\n**Rule**: Check dtypes.\n".encode("utf-8"),
        conventions="﻿## Seeds\nSet seeds.\n".encode("utf-8"),
    )
    titles = list(_by_title(living))
    assert titles[:2] == ["First entry with BOM", "Second"]
    assert "Seeds" in titles


def test_bom_does_not_hide_the_first_finding(tmp_path: Path) -> None:
    living = _living(tmp_path)
    (living / "findings").mkdir()
    (living / "findings" / "topic.md").write_bytes(
        "﻿## F-001: Counts drift with depth\n**Status:** preliminary\n**Claim:** Counts drift.\n".encode("utf-8")
    )
    assert any(e["entry_id"] == "F-001" for e in mi.parse_living_entries(living))


# 7. A decision title with `;` is one Supersedes reference.
def test_supersedes_a_title_containing_a_semicolon(tmp_path: Path) -> None:
    living = _living(tmp_path, decisions="# Decisions\n")
    rle.record_decision(
        living,
        title="Use CPM; not TPM",
        context="c.",
        decision="Use CPM.",
        date="2024-01-01",
    )
    rle.record_decision(
        living,
        title="Normalize with DESeq2 size factors",
        context="c.",
        decision="Use size factors.",
        supersedes="[2024-01-01] Use CPM; not TPM",
        date="2024-02-01",
    )
    entries = _by_title(living)
    assert entries["Use CPM; not TPM"]["status"] == "superseded"
    assert entries["Normalize with DESeq2 size factors"]["status"] == "active"


def test_semicolon_still_separates_two_references(tmp_path: Path) -> None:
    living = _living(
        tmp_path,
        decisions=(
            "# Decisions\n\n"
            "### [2024-01-01] Normalize bulk counts with TPM\n**Decision**: a.\n**Status**: active\n\n"
            "### [2024-01-02] Filter genes below ten counts\n**Decision**: b.\n**Status**: active\n\n"
            "### [2024-02-01] Replace both plans\n**Decision**: c.\n**Status**: active\n"
            "**Supersedes**: [2024-01-01] Normalize bulk counts with TPM; [2024-01-02] Filter genes below ten counts\n"
        ),
    )
    entries = _by_title(living)
    assert entries["Normalize bulk counts with TPM"]["status"] == "superseded"
    assert entries["Filter genes below ten counts"]["status"] == "superseded"


# 8. A `|` in a claim does not break the Evidence Ledger row.
def test_pipe_in_claim_keeps_the_ledger_row_intact(tmp_path: Path) -> None:
    living = _living(tmp_path)
    rle.record_finding(
        living,
        topic="ratios",
        claim="Ratio |x| exceeds 2 in treated samples",
        implications="Check the scaling.",
    )
    rows = [
        line for line in (living / "findings" / "ratios.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("| ") and not line.startswith("| Date")
    ]
    assert len(rows) == 1
    assert rows[0].count("|") == 7


# The parser changes above change what an index holds, so an index built by the
# previous parser version must be rebuilt even when no source file changed.
PREVIOUS_LOCAL_SCHEMA = "m5"
PREVIOUS_GLOBAL_SCHEMA = "g4"


def _mark_as_previous_version(db: Path, version: str) -> None:
    """Make an index look as if the previous parser built it, with a marker row."""
    conn = sqlite3.connect(db)
    try:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (version,))
        conn.execute("INSERT INTO meta (key, value) VALUES ('built_by_previous_parser', '1')")
        conn.commit()
    finally:
        conn.close()


def _meta(db: Path) -> dict[str, str]:
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())
    finally:
        conn.close()


def test_local_index_from_the_previous_parser_is_rebuilt(tmp_path: Path) -> None:
    living = _living(tmp_path, learnings=COMMENTED)
    mi.build_index(living)
    db = mi.default_db_path(living)
    _mark_as_previous_version(db, PREVIOUS_LOCAL_SCHEMA)

    mi.query_index(living, prompt="normalize bulk RNA counts with TPM before differential expression")
    meta = _meta(db)
    assert meta["schema_version"] == mi.SCHEMA_VERSION
    assert "built_by_previous_parser" not in meta


def test_global_index_from_the_previous_parser_is_rebuilt(tmp_path: Path) -> None:
    import federated_recall as fr

    gdir = tmp_path / "global"
    rle.record_global_learning(
        gdir, domain="python-patterns", title="Pass a timeout to every HTTP call",
        what="requests.get without a timeout can hang.", evidence="A job stalled.", when_useful="Calling HTTP.",
    )
    fr.build_global_index(gdir)
    db = fr.default_global_db_path(gdir)
    _mark_as_previous_version(db, PREVIOUS_GLOBAL_SCHEMA)

    fr.build_global_index(gdir)
    meta = _meta(db)
    assert meta["schema_version"] == fr.GLOBAL_SCHEMA_VERSION
    assert "built_by_previous_parser" not in meta
