"""The develop skill's risk families stay consistent with what they point at.

The design gate only works if the family index covers every regression
pattern, every family the skill names has a playbook, and every shared helper
the playbooks tell agents to reuse actually exists.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
DEVELOP = PLUGIN_ROOT / "skills" / "develop"
PATTERNS = DEVELOP / "references" / "regression-patterns.md"
FAMILIES = DEVELOP / "references" / "risk-families.md"
FAMILY_LETTERS = "ABCDEFG"


def _index_rows() -> dict[str, list[str]]:
    text = PATTERNS.read_text(encoding="utf-8")
    section = text.split("## Index by risk family", 1)[1].split("\n## ", 1)[0]
    rows = {}
    for line in section.splitlines():
        match = re.match(r"- \*\*([A-G])\. [^*]+\*\*: ([\w, ]+)\.$", line)
        if match:
            rows[match.group(1)] = [p.strip() for p in match.group(2).split(",")]
    return rows


def test_every_pattern_has_exactly_one_family() -> None:
    headings = re.findall(r"^## (\d+[a-z]?)\. ", PATTERNS.read_text(encoding="utf-8"), re.M)
    rows = _index_rows()
    assert sorted(rows) == list(FAMILY_LETTERS)
    indexed = [pattern for patterns in rows.values() for pattern in patterns]
    duplicates = sorted({p for p in indexed if indexed.count(p) > 1})
    assert duplicates == [], f"patterns in more than one family: {duplicates}"
    assert sorted(indexed) == sorted(headings), (
        f"unindexed: {sorted(set(headings) - set(indexed))}; "
        f"unknown: {sorted(set(indexed) - set(headings))}"
    )


def test_every_family_has_a_playbook_with_its_required_parts() -> None:
    text = FAMILIES.read_text(encoding="utf-8")
    for letter in FAMILY_LETTERS:
        match = re.search(rf"^## {letter}\. .*?(?=^## |\Z)", text, re.M | re.S)
        assert match, f"family {letter} has no section"
        body = match.group(0)
        assert "**Signals:**" in body, letter
        assert "**Design decisions to write down:**" in body, letter
        assert "**Attack list:**" in body, letter


def test_named_shared_helpers_exist() -> None:
    text = FAMILIES.read_text(encoding="utf-8") + (DEVELOP / "SKILL.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`(mycelium_guards|mycelium_locks|io_observer)\.(?!py`)(\w+)`", text))
    assert named, "no shared helpers named"
    for module, attribute in sorted(named):
        assert hasattr(importlib.import_module(module), attribute), f"{module}.{attribute}"
    for rel in re.findall(r"`(tools/[\w./]+\.py)", text):
        assert (PLUGIN_ROOT / rel).is_file(), rel


def test_skill_contains_the_gates() -> None:
    skill = " ".join((DEVELOP / "SKILL.md").read_text(encoding="utf-8").split())
    for required in (
        "Pass the design gate",
        "references/risk-families.md",
        "Review adversarially before asking for external review",
        "Count review rounds and stop when they do not converge",
        'What "ready" means',
        "tools/corpus_flip_check.py",
        "tools/develop_lint.py",
    ):
        assert required in skill, required
    review = " ".join((PLUGIN_ROOT / "skills" / "codex-review" / "SKILL.md")
                      .read_text(encoding="utf-8").split())
    assert "Check that the review is converging" in review
    assert "input class" in review
