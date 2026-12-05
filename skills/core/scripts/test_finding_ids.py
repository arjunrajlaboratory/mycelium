"""Finding IDs are project-wide, and the index keeps the authored F-NNN."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import memory_index as mi  # noqa: E402
import recall_lessons as rl  # noqa: E402
import record_living_entry as rle  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(tmp_path / "home" / ".mycelium" / "knowledge"))
    monkeypatch.delenv("MYCELIUM_FEDERATED_RECALL", raising=False)
    monkeypatch.delenv("MYCELIUM_GLOBAL_RECALL", raising=False)


def _living(tmp_path: Path) -> Path:
    living = tmp_path / "repo" / ".living"
    living.mkdir(parents=True)
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    return living


def test_second_topic_does_not_restart_at_f001(tmp_path: Path) -> None:
    living = _living(tmp_path)
    a = rle.record_finding(living, topic="calibration", claim="Alpha holds.", implications="i.")
    b = rle.record_finding(living, topic="batch-effects", claim="Batch two drifts.", implications="i.")
    c = rle.record_finding(living, topic="calibration", claim="Beta holds.", implications="i.")
    assert [a["finding_id"], b["finding_id"], c["finding_id"]] == ["F-001", "F-002", "F-003"]


def test_numbering_continues_after_the_highest_id_in_any_topic(tmp_path: Path) -> None:
    living = _living(tmp_path)
    fdir = living / "findings"
    fdir.mkdir()
    (fdir / "old-topic.md").write_text(
        "# old-topic\n\n## F-007: Earlier finding\n**Status:** supported\n"
        "```markdown\n## F-099: example inside a fence\n```\n",
        encoding="utf-8",
    )
    res = rle.record_finding(living, topic="new-topic", claim="Fresh claim.", implications="i.")
    assert res["finding_id"] == "F-008"


def test_index_keeps_authored_ids_and_expand_accepts_both_spellings(tmp_path: Path) -> None:
    living = _living(tmp_path)
    rle.record_finding(living, topic="calibration", claim="Alpha calibration holds.", implications="i.")
    rle.record_finding(living, topic="batch-effects", claim="Batch two drifts upward.", implications="i.")

    ids = {e["title"]: e["entry_id"] for e in mi.parse_living_entries(living) if e["source_file"] == "findings"}
    assert ids == {"Alpha calibration holds.": "F-001", "Batch two drifts upward.": "F-002"}

    for spelling in ("F-002", "F-2", "f-002"):
        out = rl.expand_entries(living, [spelling])
        assert [r["title"] for r in out] == ["Batch two drifts upward."], spelling
    assert [r["title"] for r in rl.expand_entries(living, ["F-1"])] == ["Alpha calibration holds."]


def test_legacy_duplicate_ids_across_topics_stay_indexable(tmp_path: Path) -> None:
    """Older projects numbered per file; two F-001 must not collide in the index."""
    living = _living(tmp_path)
    fdir = living / "findings"
    fdir.mkdir()
    (fdir / "alpha.md").write_text("# alpha\n\n## F-001: Alpha holds\n**Status:** supported\n", encoding="utf-8")
    (fdir / "beta.md").write_text("# beta\n\n## F-001: Beta holds\n**Status:** supported\n", encoding="utf-8")
    (fdir / "notes.md").write_text("# Narrative notes\n\nSome prose.\n", encoding="utf-8")

    ids = {e["title"]: e["entry_id"] for e in mi.parse_living_entries(living) if e["source_file"] == "findings"}
    assert ids["Alpha holds"] == "F-001"
    assert ids["Beta holds"] == "beta:F-001"
    assert ids["Narrative notes"] == "F-2"  # positional ids skip authored numbers
    stats = mi.build_index(living, tmp_path / "idx.sqlite", force=True)
    assert stats["total_entries"] == 3
    assert [r["title"] for r in rl.expand_entries(living, ["beta:F-001"])] == ["Beta holds"]
