"""Tests for review_copy — SpotCheck copies of HTML reports, and returned notes.

SpotCheck is private, so CI uses a stand-in package with the same three files
and command line. Set ``MYCELIUM_SPOTCHECK`` to the real package to also run
the tests marked ``real``, including the browser ones.
"""

from __future__ import annotations

import copy
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_copy as rc

REPO = Path(__file__).resolve().parents[3]
PACK = REPO / "network/conventions/report-generator"
EXAMPLE = PACK / "assets/html-example"
REAL = os.environ.get("MYCELIUM_SPOTCHECK")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
real = pytest.mark.skipif(not REAL or shutil.which("node") is None, reason="MYCELIUM_SPOTCHECK not set")

EMBED = """
import { readFileSync, writeFileSync } from 'node:fs';
const [source, output] = process.argv.slice(2);
const html = readFileSync(source, 'utf8');
const at = html.lastIndexOf('</body>');
const script = '\\n<script data-spotcheck-embed="1">/* stand-in */</script>\\n';
writeFileSync(output, BODY, { flag: 'wx' });
"""
GOOD = "html.slice(0, at) + script + html.slice(at)"


@pytest.fixture(autouse=True)
def no_ambient_package(monkeypatch):
    monkeypatch.delenv("MYCELIUM_SPOTCHECK", raising=False)


def package(folder: Path, *, version="1.7.0", name=rc.PACKAGE_NAME, body=GOOD) -> Path:
    (folder / "bin").mkdir(parents=True)
    (folder / "dist").mkdir()
    (folder / "package.json").write_text(json.dumps({"name": name, "version": version, "type": "module"}))
    (folder / "bin/spotcheck-embed.mjs").write_text(EMBED.replace("BODY", body))
    (folder / "dist/embed.js").write_text("export {};")
    return folder


class Project:
    """A copy of the bundled synthetic report, its manifest, and its guides."""

    def __init__(self, root: Path):
        shutil.copytree(EXAMPLE, root / "ex")
        self.dir = root / "ex/reports"
        self.report = self.dir / "example-report.html"
        self.manifest = self.dir / ".manifest.json"
        self.guides = self.dir / ".reading-guides.json"
        self.output = self.dir / "example-report-spotcheck.html"
        self.package = package(root / "spotcheck")

    def run(self, command: str, *extra: str) -> int:
        args = [command, str(self.report)]
        if command != "notes":
            args += ["--manifest", str(self.manifest), "--guides", str(self.guides)]
        if command == "build" and "--spotcheck" not in extra:
            args += ["--spotcheck", str(self.package)]
        return rc.main(args + list(extra))

    def edit(self, old: str, new: str, count: int = 1) -> None:
        text = self.report.read_text(encoding="utf-8")
        assert text.count(old) >= 1, old
        self.report.write_text(text.replace(old, new, count), encoding="utf-8")

    def doc(self) -> dict:
        return json.loads(self.guides.read_text(encoding="utf-8"))

    def write(self, *records: dict) -> None:
        self.guides.write_text(json.dumps({"version": 1, "guides": list(records)}), encoding="utf-8")

    def one(self, **fields) -> None:
        """Replace the guides with one record, valid except for ``fields``."""
        record = {"target_id": "fig-growth", "question": "What is a curve?",
                  "answer": "Follow one color from left to right.", "evidence_ids": ["data:growth_counts"]}
        record.update(fields)
        self.write({k: v for k, v in record.items() if v is not None})

    def problems(self) -> str:
        report, manifest, doc = rc.load_inputs(_args(self))
        return "\n".join(p for g in rc.review_guides(doc, report, manifest) for p in g.problems)


def _args(p: Project):
    import argparse

    return argparse.Namespace(report=str(p.report), manifest=str(p.manifest), guides=str(p.guides))


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- the shipped example ------------------------------------------------------


def test_shipped_example_guides_are_current(project, capsys):
    assert project.run("check") == 0, capsys.readouterr().out


@needs_node
def test_build_leaves_the_report_alone_and_only_adds(project, capsys):
    original = project.report.read_text(encoding="utf-8")
    assert project.run("build") == 0, capsys.readouterr()
    assert project.report.read_text(encoding="utf-8") == original
    copy_text = project.output.read_text(encoding="utf-8")
    assert copy_text.count("<script data-spotcheck-embed=") == 1
    stripped = re.sub(r"\n<script data-spotcheck-embed=.*?</script>\n", "", copy_text, flags=re.S)
    stripped, terms = re.subn(r'<span data-spotcheck-explanation="[^"]*" style="[^"]*">(.*?)</span>', r"\1", stripped)
    stripped, words = re.subn(r'<span data-spotcheck-key-point="[^>]*>(.*?)</span>', r"\1", stripped)
    stripped, n = re.subn(r' data-spotcheck-explanation="[^"]*"', "", stripped)
    stripped = re.sub(r' data-spotcheck-(?:key-point|summary|why|question)="[^"]*"', "", stripped)
    assert (stripped, terms, words, n) == (original, 2, 1, 5)
    log = json.loads(rc.log_path(project.output).read_text(encoding="utf-8"))
    assert log["report"]["sha256"] == sha(project.report)
    assert log["review_copy"]["sha256"] == sha(project.output)
    assert log["spotcheck"]["version"] == "1.7.0"
    assert (log["guides"]["used"], log["guides"]["terms"]) == (7, 2) and log["guides"]["omitted"] == []
    assert log["gates"]["review_copy"]["errors"] == [] and log["gates"]["new_warnings"] == []


@needs_node
def test_only_the_answer_is_published(project):
    doc = project.doc()
    doc["guides"][0]["question"] = "INTERNAL-QUESTION"
    project.write(*doc["guides"])
    assert project.run("build") == 0
    text = project.output.read_text(encoding="utf-8")
    assert "INTERNAL-QUESTION" not in text and "evidence_ids" not in text and "term:cytostatic" not in text


@needs_node
def test_crlf_and_emoji_survive(project):
    text = project.report.read_text(encoding="utf-8").replace("Conclusions</h2>", "Conclusions 🧫</h2>", 1)
    project.report.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    doc = project.doc()
    doc["guides"][2]["answer"] = "Follow one color 🧫 from left to right."
    project.write(*doc["guides"])
    assert project.run("stamp", "--only", "fig-growth") == 0
    before = project.report.read_bytes()
    assert project.run("build") == 0
    copy_text = project.output.read_bytes().decode("utf-8")
    copy_text = re.sub(r"\n<script data-spotcheck-embed=.*?</script>\n", "", copy_text, flags=re.S)
    copy_text = re.sub(r'<span data-spotcheck-explanation="[^"]*" style="[^"]*">(.*?)</span>', r"\1", copy_text)
    assert re.sub(r' data-spotcheck-explanation="[^"]*"', "", copy_text).encode("utf-8") == before


# -- answers ------------------------------------------------------------------


@needs_node
def test_answer_is_escaped_once(project):
    answer = 'Is a < b & "c" the same as \'d\' &amp; e? 🧪'
    project.one(answer=answer)
    assert project.run("stamp") == 0
    assert project.run("build") == 0
    report = rc.load_report(project.output)
    assert report.ids["fig-growth"][0].attrs[rc.ATTRIBUTE] == answer
    assert html.escape(answer, quote=True) in project.output.read_text(encoding="utf-8")


@pytest.mark.parametrize("answer,why", [
    ("", "empty"),
    ("   ", "empty"),
    (None, "empty"),
    ("<b>Bold</b> claim.", "HTML markup"),
    ("<script>alert()</script>", "HTML markup"),
    ("Use the `fit` step.", "Markdown"),
    ("See [this](there).", "Markdown"),
    ("Open data:text/html,hello now.", "data:"),
    ("From /Users/someone/project it is clear.", "file path"),
    ("As recorded in .living/decisions.md already.", "private project path"),
    ("It took twelve, not 8, days.", "typed number"),
    ("It rose {{drug-x.nope}} units.", "not in the manifest"),
    ("It rose {{drug-x.ic50_um}} units.", "not listed in evidence_ids"),
    ("It rose {{drug-x.ic50_um units.", "unfinished"),
    ("a" * 2401, "2401 characters"),
    ("🧪" * 1201, "2402 characters"),
    ("They do not. On the left, blue is the total.", "does not show"),
    ("No. Each draw picks cells from one sample.", "does not show"),
    ("Yes, because the wells fill up.", "does not show"),
    ("Not quite. The curve levels off.", "does not show"),
    ("It doesn’t; the wells fill up.", "does not show"),
    ("No — each draw reuses the sample.", "does not show"),
    ("Both. The wells fill up.", "does not show"),
    ("See https://example.org for more.", "a link"),
    ("Counts are in outputs/growth_counts.json already.", "file path"),
    ("Counts are in /scratch/lab/counts today.", "file path"),
    ("Half an emoji \ud83e here.", "not valid text"),
])
def test_unusable_answers_are_refused(project, answer, why):
    project.one(answer=answer)
    assert why in project.problems()
    assert project.run("stamp") == 1
    assert "checked" not in project.doc()["guides"][0]


@pytest.mark.parametrize("answer", [
    "No well was empty on the last day.", "Not every cell divides.", "It is the slower wells that count.",
    "This does not mean the cells died.", "Yesterday, the wells were full.",
    "No. of cells is on the vertical axis.", "Sites in the U.S./U.K. report s.d./s.e.m. and miR-21-5p.",
    "CD8 and BTC-7 cells and/or T02 wells grew.", "Speed in km/h and/or doublings per day.",
])
def test_answers_that_stand_alone_are_accepted(project, answer):
    project.one(answer=answer)
    assert project.problems() == ""


def test_length_limit_counts_what_the_reviewer_counts(project):
    project.one(answer="🧪" * 1200)
    assert project.problems() == ""


def test_numbers_come_from_the_manifest_or_say_why(project):
    project.one(answer="At {{ number:drug-x.viability_high }} alive, imagine 3 of CD8 or BTC-7 cells.",
                evidence_ids=["number:drug-x.viability_high"], literals={"3": "invented example"})
    report, manifest, doc = rc.load_inputs(_args(project))
    assert rc.review_guides(doc, report, manifest)[0].answer.startswith("At 93% alive, imagine 3 of CD8")
    project.one(literals={"3": "invented example"})
    assert "does not use" in project.problems()


@pytest.mark.parametrize("answer,typed", [
    ("It fell by -12%, from 25mg to 5µM.", {"-12%", "25", "5"}),
    ("After 24h it was 3x, or 2.5x, or 1e-5.", {"24", "3", "2.5", "1e-5"}),
    ("Some 10-20% of 1,200 cells, 3–4 wells (−7).", {"10", "20%", "1,200", "3", "4", "−7"}),
    ("Imagine 3, 5, and 7 cells in 2020, then 2021.", {"3", "5", "7", "2020", "2021"}),
    ("CD8, BTC-7, T02, and H2O are names.", set()),
])
def test_every_typed_number_needs_a_reason(project, answer, typed):
    project.one(answer=answer)
    found = project.problems()
    assert bool(found) == bool(typed)
    if typed:
        assert set(found.split("typed number(s) ")[1].split(": write")[0].split("; ")) == typed
    project.one(answer=answer, literals=dict.fromkeys(typed, "invented example"))
    assert project.problems() == ""


@pytest.mark.parametrize("entry,shown", [
    ({"value": 0.9535, "unit": "percent", "precision": 1}, "95.4%"),
    ({"value": 7.47712, "unit": "decimal", "precision": 2}, "7.48"),
    ({"value": 3.2, "display": r"3.2$\times$", "display_html": "3.2&times;"}, "3.2×"),
    ({"value": 1e-4, "display_html": "1 × 10<sup>-4</sup>"}, "1 × 10⁻⁴"),
    ({"value": 120000, "display_html": "1.2 &times; 10<sup>5</sup> H<sub>2</sub>O"}, "1.2 × 10⁵ H₂O"),
    ({"value": 0.31831, "display": "0.3183"}, "0.3183"),
    ({"value": "A_549 & co"}, "A_549 & co"),
    ({"value": "0.05", "display": "< 0.05"}, "< 0.05"),
    ({"value": "A_549 & co", "display": "A549 & co"}, "A549 & co"),
    ({"value": 4}, "4"),
])
def test_display_value_matches_the_html_report(entry, shown):
    assert rc.display_value({"id": "x", **entry}) == shown


@pytest.mark.parametrize("entry", [
    {"value": 3.2, "display": r"3.2$\times$"}, {"value": 1, "display_html": "1<sup>q!</sup>"},
    {"value": 1, "display_html": "<math><msup><mn>10</mn><mn>5</mn></msup></math>"}, {"value": None}, {}, {"value": True, "unit": "percent"},
])
def test_unrenderable_numbers_are_refused(entry):
    with pytest.raises(rc.ReviewCopyError):
        rc.display_value({"id": "x", **entry})


# -- targets ------------------------------------------------------------------


@pytest.mark.parametrize("target,why", [
    ({"target_id": "missing"}, "0 elements"),
    ({"target_id": "results"}, "is a <section>"),
    ({"target_id": "deck"}, "outside <main>"),
    ({"target_id": None}, "exactly one of"),
    ({"target_id": "fig-growth", "target": {"within": "problem", "starts_with": "A"}}, "exactly one of"),
    ({"target_id": None, "target": {"within": "nope", "starts_with": "A"}}, "0 elements"),
    ({"target_id": None, "target": {"within": "problem", "starts_with": "Not there"}}, "0 blocks"),
    ({"target_id": None, "target": {"within": "main", "starts_with": "Cells"}}, "2 blocks"),
    ({"target_id": None, "target": {"within": "problem"}}, "target must be"),
])
def test_wrong_targets_are_refused(project, target, why):
    project.one(**target)
    assert why in project.problems()


@pytest.mark.parametrize("markup,why", [
    ('<figure class="sci-figure" data-sci-diagram><figcaption id="t">Words.</figcaption></figure>', "use its <figure>"),
    ('<figure class="sci-figure" data-sci-diagram><p id="t">Words.</p></figure>', "put the guide on the <figure>"),
    ('<ul><li id="t"><p>One.</p><p>Two.</p></li></ul>', "put the guide on the inner block"),
    ('<div hidden><p id="t">Words.</p></div>', "hidden"),
    ('<div data-spotcheck-ignore><p id="t">Words.</p></div>', "hidden"),
    ('<div data-spotcheck-block="Box"><p id="t">Words.</p></div>', "takes over targeting"),
    ('<p><span id="t">Words.</span></p>', "cannot carry"),
    ('<p id="t" data-spotcheck-explanation="Old.">Words.</p>', "already has"),
    ('<p id="t">Words.</p><p id="t">Words.</p>', "2 elements"),
    ('<p id="t">Left open.<p>Next.</p>', "left open"),
])
def test_targets_the_reviewer_would_never_show_are_refused(project, markup, why):
    project.edit('<section id="next-steps">', f'<section id="next-steps">{markup}')
    project.one(target_id="t")
    assert why in project.problems()


@pytest.mark.parametrize("markup,within,words,tag", [
    ("<blockquote><p>Quoted words.</p></blockquote>", "next-steps", "Quoted words", "p"),
    ("<ul><li><p>Item words.</p></li></ul>", "next-steps", "Item words", "p"),
    ('<div id="wrap"><table><tr><td>Cell words</td></tr></table></div>', "wrap", "Cell words", "table"),
])
def test_opening_words_find_the_block_the_reviewer_uses(project, markup, within, words, tag):
    project.edit('<section id="next-steps">', f'<section id="next-steps">{markup}')
    project.one(target_id=None, target={"within": within, "starts_with": words})
    assert project.problems() == ""
    report, manifest, doc = rc.load_inputs(_args(project))
    assert rc.review_guides(doc, report, manifest)[0].node.tag == tag


def test_a_caption_names_its_figure(project):
    project.one(target_id=None, target={"within": "result-dose", "starts_with": "Growth rate relative to vehicle"})
    assert project.problems() == ""
    report, manifest, doc = rc.load_inputs(_args(project))
    assert rc.review_guides(doc, report, manifest)[0].node.attrs["id"] == "fig-dose"


def test_figure_around_a_table_is_refused(project):
    project.edit('<section id="next-steps">', '<section id="next-steps"><figure id="t"><table><tr><td>1</td></tr>'
                 '</table><figcaption>Words.</figcaption></figure>')
    project.one(target_id="t")
    assert "put the guide on the <table>" in project.problems()


def test_two_guides_on_one_block_are_refused(project):
    project.one()
    record = project.doc()["guides"][0]
    project.write(record, dict(record, question="Another?"))
    assert "same block" in project.problems()


def test_duplicate_prose_must_be_told_apart(project):
    project.edit('<section id="next-steps">', '<section id="next-steps"><p>Same words here.</p><p>Same words here.</p>')
    project.one(target_id=None, target={"within": "next-steps", "starts_with": "Same words"})
    assert "2 blocks" in project.problems()


def test_unknown_fields_are_refused(project):
    project.one(evidence="typo")
    assert "unknown field" in project.problems()


# -- definitions of single terms ----------------------------------------------


@pytest.fixture()
def unlinted(monkeypatch):
    """For made-up passages whose typed numbers a real report would have to source."""
    monkeypatch.setattr(rc, "lint", lambda *_: None)


def define(project, markup: str, *terms: dict) -> None:
    project.edit('<section id="next-steps">', f'<section id="next-steps"><p id="t">{markup}</p>')
    project.write(*({"target_id": "t", "question": "What is that?", "answer": f"Meaning number {'one two three'.split()[i]}.",
                     "evidence_ids": [], **term} for i, term in enumerate(terms)))


def marked(path: Path) -> list[tuple[str, str]]:
    """What each guide in a copy is attached to, as a browser would read it."""
    return [(rc.passage_text(n), n.attrs[rc.ATTRIBUTE]) for n in rc.load_report(path).nodes if rc.ATTRIBUTE in n.attrs]


@needs_node
def test_terms_and_their_paragraph_each_have_a_guide(project, unlinted):
    define(project, "Up 15 percentage\n points, a relative increase of 25%.", {"term": "percentage points"},
           {"term": "relative increase"}, {})
    original = project.report.read_text(encoding="utf-8")
    assert project.run("stamp") == 0, project.problems()
    assert project.run("build") == 0
    assert project.report.read_text(encoding="utf-8") == original
    assert marked(project.output) == [
        ("Up 15 percentage points, a relative increase of 25%.", "Meaning number three."),
        ("percentage points", "Meaning number one."), ("relative increase", "Meaning number two.")]
    text = re.sub(r"\n<script data-spotcheck-embed=.*?</script>\n", "", project.output.read_text(encoding="utf-8"), flags=re.S)
    text = re.sub(r'<span data-spotcheck-explanation="[^"]*" style="[^"]*">(.*?)</span>', r"\1", text, flags=re.S)
    assert re.sub(r' data-spotcheck-explanation="[^"]*"', "", text) == original
    log = json.loads(rc.log_path(project.output).read_text(encoding="utf-8"))
    assert log["guides"]["used"] == 3 and log["guides"]["terms"] == 2


@needs_node
@pytest.mark.parametrize("markup,term,expected", [
    ("The <em>dose</em> rose.", "dose", "dose"),
    ('The <dfn class="x">H<sub>2</sub>O</dfn> rose.', "H2O", "H2O"),
    ("Salt &amp; water, R&amp;D.", "Salt & water", "Salt & water"),
    ("A&nbsp;half life of it.", "half life", "half life"),
    ("The dose&ndash;response curve, 5 &#181;M.", "dose–response curve", "dose–response curve"),
    ("A &beta;-gal and &#x3b1;-actin stain.", "α-actin", "α-actin"),
    ('Lab <a href="#methods">method notes</a> help.', "method", "method"),
    ("<!-- dose --> A dose rose.", "dose", "dose"),
    ('<span title="dose">A</span> dose rose.', "dose", "dose"),
    ("Overdose, then dose.", "dose", "dose"),
    ("Two doses, one dose_a, a dose.", "dose", "dose"),
    ("Our R&D. Next, R&D-based AT&T.", "AT&T", "AT&T"),
    ("Our R&D.", "R&D", "R&D"),
    ('The rate<sup><a href="#r3">3</a></sup> fell.', "rate", "rate"),  # a citation is not part of the word
    ("The p value.", "p", "p"),  # also the name of the block's own tag
    ("The IC<sub>50</sub> fell and &Delta;IC50 was large.", "IC50", "IC50"),
    ("Here &Delta;Ct is the change in Ct.", "Ct", "Ct"),
    ("The log<sub>2</sub>FC, where FC is a ratio.", "FC", "FC"),
    ("R<sup>2</sup> is the square of R.", "R", "R"),
    ("A per<b>centage</b> point.", "percentage point", "percentage point"),
    ('<span style="color:#1b9e77">vehicle</span> wells.', "vehicle", "vehicle"),
    ("Add 5&thinsp;mM now.", "5 mM", "5 mM"),
    ("Add 5&#xA0;mM now.", "5 mM", "5 mM"),
    ("Add 1.5 mM, then 5 mM.", "5 mM", "5 mM"),
    ("<svg><text>dose</text></svg> <math><mi>dose</mi></math> A dose.", "dose", "dose"),
    ("The &alpha;&#45;&beta;, paired.", "α-β", "α-β"),
    ("用量反応曲線を示す。", "用量反応", "用量反応"),
    ("A <em>dose", "dose", "dose"),
    ('<svg><text>dose</text></svg><math><mi>dose</mi></math><span hidden>dose</span> A dose.', "dose", "dose"),
])
def test_terms_are_found_in_ordinary_markup(project, unlinted, markup, term, expected):
    define(project, markup, {"term": term})
    assert project.problems() == ""
    assert project.run("stamp") == 0 and project.run("build") == 0
    assert marked(project.output) == [(expected, "Meaning number one.")]


@pytest.mark.parametrize("markup,fields,why", [
    ("No such word.", {"term": "dose"}, "0 mentions"),
    ("A dose and a dose.", {"term": "dose"}, "2 mentions"),
    ("A dose.", {"term": "dose", "occurrence": 2}, "1 mention"),
    ("A dose.", {"term": "dose", "occurrence": 0}, "occurrence must be"),
    ("A dose.", {"term": "dose", "occurrence": True}, "occurrence must be"),
    ("A dose.", {"occurrence": 1}, "occurrence needs a term"),
    ("A dose.", {"term": " "}, "term must be"),
    ("A dose.", {"term": ["dose"]}, "term must be"),
    ("A per<b>centage point rose</b>.", {"term": "percentage point"}, "other markup"),
    ("A per<b>centage point.", {"term": "percentage point"}, "other markup"),
    ('Salt &amp; <a class="xref" href="#x">Fig</a> water.', {"term": "Salt & water"}, "0 mentions"),
    ("Two doses.", {"term": "dose"}, "longer word"),
    ("At 0.5% FDR.", {"term": "5% FDR"}, "longer word"),
    ("At 5.3 now.", {"term": "5"}, "longer word"),
    ("A cafe\u0301 now.", {"term": "cafe"}, "longer word"),
    ('<span data-sci-text="x.name">A549 cells</span> grew.', {"term": "A549"}, "synced value"),
    ('<svg><text>dose</text></svg> A.', {"term": "dose"}, "other markup"),
    ("A dose.", {"term": "\ud800"}, "not valid text"),
    ('A <a class="xref" href="#fig-dose">Figure</a> here.', {"term": "Figure"}, "other markup"),
    ('A <button>dose</button> here.', {"term": "dose"}, "other markup"),
    ('A <span data-spotcheck-explanation="Old.">dose</span> here.', {"term": "dose"}, "already has"),
])
def test_unusable_terms_are_refused(project, markup, fields, why):
    define(project, markup, fields)
    assert why in project.problems()


def browser_marks(html_text: str, chromium) -> list[tuple[str, str]]:
    page = chromium.new_page()
    page.set_content(re.sub(r"<script.*?</script>", "", html_text, flags=re.S))
    found = page.evaluate("""() => [...document.querySelectorAll('[data-spotcheck-explanation]')].map(
        e => [e.textContent, e.dataset.spotcheckExplanation, getComputedStyle(e).textDecorationStyle])""")
    page.close()
    return [tuple(x) for x in found]


@needs_node
@pytest.mark.parametrize("terms,expected", [
    (["high dose", "dose"], ["high dose", "dose"]),
    (["dose", "high dose"], ["high dose", "dose"]),
    (["high dose now", "high"], ["high dose now", "high"]),
    (["high", "high dose now"], ["high dose now", "high"]),
    (["IC50", "(nM)"], ["IC50", "(nM)"]),
    (["(nM)", "IC50"], ["IC50", "(nM)"]),
])
def test_terms_can_nest_and_touch(project, unlinted, terms, expected):
    define(project, "A high dose now, IC50(nM).", *({"term": t} for t in terms))
    assert project.run("stamp") == 0, project.problems()
    assert project.run("build") == 0
    assert marked(project.output) == [(t, f"Meaning number {('one', 'two')[terms.index(t)]}.") for t in expected]


def test_terms_that_cross_or_repeat_are_refused(project):
    define(project, "A high dose level now.", {"term": "high dose"}, {"term": "dose level"})
    assert "overlaps" in project.problems()
    record = project.doc()["guides"][1]
    project.write(record, record)
    assert "overlaps" in project.problems()


@needs_node
def test_a_definition_is_escaped(project):
    define(project, "A dose.", {"term": "dose", "answer": 'Say "amount" & a < b.'})
    assert project.run("stamp") == 0 and project.run("build") == 0
    assert marked(project.output) == [("dose", 'Say "amount" & a < b.')]
    assert 'style="text-decoration: underline dotted' in project.output.read_text(encoding="utf-8")


def test_key_point_limits_and_names_match_the_reference():
    assert set(rc.POINT_FIELDS) == set(rc.POINT_UNITS)


def test_names_can_always_be_printed():
    assert rc._name({"target_id": "x", "term": "\ud800"}, 0).encode("utf-8")


@needs_node
def test_synced_values_are_wrapped_from_outside(project):
    define(project, 'We used <span data-sci-text="x.name"><em>A549</em></span> cells.', {"term": "A549"})
    record = {**project.doc()["guides"][0]}
    place = rc.find_term(record, rc.load_report(project.report).ids["t"][0], rc.load_report(project.report))
    assert project.report.read_text(encoding="utf-8")[place.start:place.end] == (
        '<span data-sci-text="x.name"><em>A549</em></span>')


def test_generated_rows_cannot_be_defined(project):
    source = project.report.read_text(encoding="utf-8")
    table = re.search(r'<table[^>]*data-sci-table="[^"]*".*?</table>', source, re.S)[0]
    cell = re.search(r"<!-- sci-rows -->.*?<td[^>]*>([^<]+)</td>", table, re.S)[1]
    report = rc.load_report(project.report)
    node = next(n for n in report.nodes if "data-sci-table" in n.attrs)
    with pytest.raises(rc.ReviewCopyError, match="generated from the data"):
        rc.find_term({"term": cell, "occurrence": 1}, node, report)


def test_coverage_counts_terms_apart_from_blocks(project):
    define(project, "A dose and a rate.", {"term": "dose"}, {"term": "rate"})
    report = rc.load_report(project.report)
    guides = [rc.Guide({}, "g", node=report.ids["t"][0], place=rc.Place(1, 2, 0, "x")) for _ in range(2)]
    row = rc.coverage(report, guides)["next-steps"]
    assert (row["guides"], row["terms"]) == (0, 2)
    for guide in guides:
        guide.point = {"title": "x"}
    row = rc.coverage(report, [*guides, rc.Guide({}, "g", node=report.ids["t"][0], point={"title": "x"})])["next-steps"]
    assert (row["guides"], row["terms"]) == (0, 0)


@pytest.mark.parametrize("spoil", [
    lambda s: s.replace("one", "won", 1),
    lambda s: s.replace("Meaning.", "Another.", 1),
    lambda s: s.replace("<em>", "<strong>", 1).replace("</em>", "</strong>", 1),
])
def test_a_copy_that_reads_back_differently_is_refused(project, monkeypatch, spoil):
    define(project, "A <em>one</em> dose.", {"term": "dose"})
    report = rc.load_report(project.report)
    guide = rc.Guide({}, "g", node=report.ids["t"][0], answer="Meaning.")
    guide.place = rc.find_term({"term": "dose"}, guide.node, report)
    assert rc.insert_guides(report, [guide])
    real = rc.sync.apply
    monkeypatch.setattr(rc.sync, "apply", lambda *a: spoil(real(*a)) if "one</em>" in a[0] else real(*a))
    source = report.source
    i = source.index('<p id="t">')
    monkeypatch.setattr(rc.sync, "apply", lambda *a: real(*a)[:i] + spoil(real(*a)[i:]))
    with pytest.raises(rc.ReviewCopyError, match="read back"):
        rc.insert_guides(report, [guide])


def test_a_term_that_moves_is_stale(project):
    define(project, "<span hidden>dose</span> one, <b>dose</b>.", {"term": "dose"})
    assert project.run("stamp") == 0 and stale(project) == {}
    project.edit("<span hidden>dose</span> one, <b>dose</b>.", "<b>dose</b> one, <span hidden>dose</span>.")
    assert stale(project)


def test_a_repeated_term_in_a_large_table_is_quick(project):
    rows = "".join(f"<tr><td>g{i}</td><td>n.s.</td></tr>" for i in range(1500))
    project.edit('<section id="next-steps">', f'<section id="next-steps"><table id="t">{rows}</table>')
    report = rc.load_report(project.report)
    began = time.monotonic()
    place = rc.find_term({"term": "n.s.", "occurrence": 1500}, report.ids["t"][0], report)
    assert "1500 of 1500" in place.mention and time.monotonic() - began < 5


def test_deep_unclosed_markup_does_not_crash(project):
    define(project, "A dose.", {"term": "dose"})
    report = rc.load_report(project.report)
    deep = rc.structure._parse("<ul>" + "<li>x" * 700).root
    assert len(rc._tree(deep)) > 1400 and report


@needs_node
def test_occurrence_picks_the_mention(project):
    define(project, "One dose, <b>two</b> dose, three dose.", {"term": "dose", "occurrence": 2})
    assert project.run("stamp") == 0 and project.run("build") == 0
    text = project.output.read_text(encoding="utf-8")
    assert re.search(r'One dose, <b>two</b> <span [^>]*>dose</span>, three dose', text)


@needs_node
def test_terms_in_captions_and_synced_text(project):
    record = {"question": "What?", "evidence_ids": []}
    project.write({**record, "target_id": "fig-dose", "term": "dose–response curve", "answer": "One line per drug."},
                  {**record, "target": {"within": "methods", "starts_with": "We grew"}, "term": "A549",
                   "answer": "A widely used line of human lung cancer cells."})
    assert project.problems() == ""
    assert project.run("stamp") == 0 and project.run("build") == 0
    assert [t for t, _ in marked(project.output)] == ["A549", "dose–response curve"]


@pytest.mark.parametrize("change", [{"term": "rose"}, {"occurrence": 2}, {"answer": "Other."}])
def test_a_changed_term_is_stale(project, change):
    define(project, "A dose rose and a dose fell.", {"term": "dose", "occurrence": 1})
    assert project.run("stamp") == 0 and stale(project) == {}
    record = {**project.doc()["guides"][0], **change}
    if "term" in change:
        del record["occurrence"]
    project.write(record)
    assert stale(project)


@needs_node
def test_terms_need_a_spotcheck_that_shows_them(project, tmp_path, capsys):
    old = str(package(tmp_path / "old", version="1.5.0"))
    project.one()
    assert project.run("stamp") == 0
    assert project.run("build", "--spotcheck", old) == 0  # whole blocks still work
    project.output.unlink()
    define(project, "A dose rose.", {"term": "dose"})
    assert project.run("stamp") == 0
    assert project.run("build", "--spotcheck", old) == 3
    assert "1.6.0" in capsys.readouterr().err
    assert not project.output.exists()


# -- key points ---------------------------------------------------------------

POINT = {"target_id": "t", "title": "Is one dose enough?", "summary": "Growth fell at the top dose.",
         "why": "A second dose costs a week.", "question": "Would you run a second dose?",
         "would_change": "Yes: order more drug. No: write it up.", "evidence_ids": []}


def points(project, markup: str, *records: dict, guides: tuple = ()) -> None:
    project.edit('<section id="next-steps">', f'<section id="next-steps">{markup}')
    doc = {"version": 1, "guides": list(guides), "key_points": [{**POINT, **r} for r in records]}
    project.guides.write_text(json.dumps(doc), encoding="utf-8")


def pointed(path: Path) -> list[tuple[str, dict]]:
    return [(rc.passage_text(n), {k.removeprefix("data-spotcheck-"): v for k, v in n.attrs.items() if k in rc.POINT_FIELDS.values()})
            for n in rc.load_report(path).nodes if "data-spotcheck-key-point" in n.attrs]


@needs_node
def test_a_key_point_is_published_without_its_private_fields(project):
    points(project, '<p id="t">We propose one dose.</p>', {"audience": "Lab head"})
    original = project.report.read_text(encoding="utf-8")
    assert project.run("stamp") == 0, project.problems()
    assert project.run("build") == 0
    assert pointed(project.output) == [("We propose one dose.", {
        "key-point": "Is one dose enough?", "summary": "Growth fell at the top dose.", "why": "A second dose costs a week.",
        "question": "Would you run a second dose?", "for": "Lab head"})]
    copy = project.output.read_text(encoding="utf-8")
    assert "order more drug" not in copy
    copy = re.sub(r"\n<script data-spotcheck-embed=.*?</script>\n", "", copy, flags=re.S)
    assert re.sub(r' data-spotcheck-(?:key-point|summary|why|question|for)="[^"]*"', "", copy) == original
    assert project.report.read_text(encoding="utf-8") == original
    log = json.loads(rc.log_path(project.output).read_text(encoding="utf-8"))
    assert log["key_points"] == {"used": 1, "views": {"Lab head": 1}} and log["guides"]["used"] == 0


@needs_node
def test_points_share_passages_with_explanations_and_terms(project):
    explain = {"target_id": "t", "question": "Why?", "answer": "The block guide.", "evidence_ids": []}
    points(project, '<p id="t">First. We propose one dose (<a class="xref" href="#fig-dose">Figure</a>).</p>',
           {"words": "We propose one dose (Figure)."},
           guides=(explain, {**explain, "term": "dose", "answer": "The term guide."},
                   {**explain, "term": "First", "answer": "Another term."}))
    assert project.run("stamp") == 0, project.problems()
    assert project.run("build") == 0
    assert marked(project.output) == [("First. We propose one dose (Figure).", "The block guide."), ("First", "Another term."),
                                      ("dose", "The term guide.")]
    assert [text for text, _ in pointed(project.output)] == ["We propose one dose (Figure)."]
    span = re.search(r"<span data-spotcheck-key-point[^>]*>", project.output.read_text(encoding="utf-8"))[0]
    assert "style" not in span  # the reviewer highlights it; an underline would promise a definition


@needs_node
@pytest.mark.parametrize("order", [0, 1])
def test_a_point_and_a_guide_can_be_on_exactly_the_same_thing(project, order):
    explain = {"target_id": "t", "question": "Why?", "answer": "The block guide.", "evidence_ids": []}
    records = [{}, {"target_id": "u", "words": "one dose"}][order]
    points(project, '<p id="t">We propose this.</p><p id="u">Give one dose.</p>', records,
           guides=(explain, {**explain, "target_id": "u", "term": "one dose", "answer": "The term guide."}))
    assert project.run("stamp") == 0, project.problems()
    assert project.run("build") == 0
    assert [text for text, _ in pointed(project.output)] == [["We propose this.", "one dose"][order]]
    assert len(marked(project.output)) == 2
    if order:  # the point goes around the definition
        assert re.search(r"<span data-spotcheck-key-point[^>]*><span data-spotcheck-expl", project.output.read_text(encoding="utf-8"))


@pytest.mark.parametrize("change,why", [
    ({"title": ""}, "title is empty"),
    ({"summary": None}, "summary is empty"),
    ({"would_change": " "}, "would_change is empty"),
    ({"why": ""}, "why is empty"),
    ({"title": "x" * 101}, "title is 101 characters"),
    ({"summary": "x" * 501}, "summary is 501 characters"),
    ({"why": "x" * 351}, "why is 351 characters"),
    ({"question": "x" * 241}, "question is 241 characters"),
    ({"audience": "x" * 61}, "audience is 61 characters"),
    ({"audience": "general"}, "General"),
    ({"summary": "It fell by 40."}, "typed number(s) 40"),
    ({"question": "See https://example.org?"}, "contains a link"),
    ({"answer": "No."}, "unknown field"),
    ({"term": "dose"}, "unknown field"),
    ({"words": "two doses"}, "0 mentions"),
    ({"occurrence": 1}, "occurrence needs words"),
    ({"target_id": "gone"}, "gone"),
])
def test_unusable_key_points_are_refused(project, change, why):
    points(project, '<p id="t">We propose one dose.</p>', change)
    assert why in project.problems()


def test_key_points_never_nest_or_repeat(project):
    points(project, '<p id="t">We propose one dose now.</p>', {}, {"words": "one dose"})
    assert "key point inside" in project.problems()
    points(project, "", {}, {"audience": "Lab head"})
    assert "separate copy" in project.problems()
    points(project, "", {"words": "one dose"}, {"words": "dose now"})
    assert "key point inside" in project.problems()
    points(project, "", {"words": "We propose"}, {"words": "one dose"})
    assert project.problems() == ""


def test_reader_labels_must_match_exactly(project):
    points(project, '<p id="t">A.</p><p id="u">B.</p>', {"audience": "Lab head"}, {"target_id": "u", "audience": "lab head"})
    assert "Lab head" in project.problems()


def test_too_many_points_for_one_reader_is_a_warning(project, capsys):
    markup = "".join(f'<p id="t{i}">Passage {"abcdefg"[i]}.</p>' for i in range(7))
    points(project, markup, *({"target_id": f"t{i}", **({"audience": "Lab head"} if i > 3 else {})} for i in range(7)))
    capsys.readouterr()
    assert project.run("stamp") == 0
    assert "7 key points for Lab head" in capsys.readouterr().out


@pytest.mark.parametrize("style,seen", [
    ("opacity:0", False), ("color:red; OPACITY : 0.0 ;", False), ("opacity:0%", False), ("opacity:.0 !important", False),
    ("opacity:-1", False), ("content-visibility: hidden", False),
    ("opacity:0.5", True), ("opacity:.05", True), ("fill-opacity:0", True), ("opacity:1", True), ("opacity:01", True),
])
def test_blocks_the_reviewer_treats_as_invisible_are_refused(project, style, seen):
    points(project, f'<p id="t" style="{style}">A.</p>', {})
    assert ("hidden from the reviewer" not in project.problems()) is seen


@pytest.mark.parametrize("markup,change,why", [
    ('<p id="t">See <a class="xref" href="#fig-dose">Figure one</a>.</p>', {"words": "Figure"}, "part of"),
    ('<p id="t"></p>', {}, "nothing to quote"),
    ('<p id="t"><img alt="" src="data:,"></p>', {}, "nothing to quote"),
    ('<p id="t"><span hidden>x</span></p>', {}, "nothing to quote"),
    ('<p id="t" style="color:red; display: none">A.</p>', {}, "hidden"),
    ('<p id="t" contenteditable="true">A.</p>', {}, "hidden"),
    ('<p id="t">A.</p>', {"title": "\ufeff"}, "invisible"),
    ('<p id="t">A.</p>', {"would_change": "\ud83d"}, "not valid text"),
    ('<p id="t">A.</p>', {"literals": {"3": "\ud83d"}}, "not valid text"),
    ('<p id="t">The rate<sup>3</sup> fell.</p>', {"words": "The rate"}, "raised or lowered"),
    ('<p id="t">Rate <math><mi>k</mi></math> now.</p>', {"words": "k"}, "a formula"),
    ('<p id="t">A.</p><p data-spotcheck-key-point="x">B.</p>', {}, "already has"),
])
def test_points_the_reviewer_would_skip_are_refused(project, markup, change, why):
    points(project, markup, change)
    assert why in project.problems()


def test_a_point_can_be_on_a_whole_link_from_outside(project):
    points(project, '<p id="t">See <a class="xref" href="#fig-dose">Figure</a>.</p>', {"words": "Figure"})
    assert project.problems() == ""
    report = rc.load_report(project.report)
    place = rc.find_term({"words": "Figure"}, report.ids["t"][0], report, "words")
    assert report.source[place.start:place.end].startswith("<a ")  # the page rewrites what is inside the link


def test_more_points_than_the_reviewer_lists_are_refused(project):
    points(project, "".join(f'<p id="t{i}">P{i}.</p>' for i in range(51)), *({"target_id": f"t{i}"} for i in range(51)))
    assert "lists 50" in project.problems()


@pytest.mark.parametrize("before,after", [
    ("10<sup>5</sup> cells", "105 cells"),
    ("A <del>big</del> drop", "A big drop"),
    ('See <a class="xref" href="#fig-dose">Figure</a>', 'See <a class="xref" href="#fig-growth">Figure</a>'),
    ('See <a href="#fig-dose">this figure</a>', 'See <a href="#fig-growth">this figure</a>'),
    ('See <a href="https://a.org">this</a>', 'See <a href="https://b.org">this</a>'),
    ("<math><msup><mn>10</mn><mn>5</mn></msup></math> cells", "<math><mn>10</mn><mn>5</mn></math> cells"),
    ("A <strike>big</strike> drop", "A big drop"),
    ('A <span style="text-decoration: line-through">big</span> drop', "A <span>big</span> drop"),
    ('A <b style="color:red;text-decoration-line:underline line-through">big</b> drop', 'A <b style="color:red">big</b> drop'),
    ("p <span hidden>not </span>less", "p not less"),
    ('p <span style="display:none">not </span>less', "p not less"),
    ('p <span style="opacity:0">not </span>less', "p not less"),
    ("<s>not</s> up, not down", "not up, <s>not</s> down"),
    ("10<sup>5</sup> or 105", "105 or 10<sup>5</sup>"),
])
def test_markup_that_changes_the_meaning_makes_a_guide_stale(project, before, after):
    define(project, before, {})
    assert project.run("stamp") == 0 and stale(project) == {}
    project.edit(before, after)
    assert stale(project)


@pytest.mark.parametrize("before,after", [
    ("<div><p", "<del><p"), ("<div><p", '<div style="text-decoration:line-through"><p'),
])
def test_striking_out_the_whole_passage_makes_a_guide_stale(project, before, after):
    points(project, '<div><p id="t">Give one dose.</p></div>', {})
    assert project.run("stamp") == 0 and stale(project) == {}
    project.edit(before + ' id="t"', after + ' id="t"')
    assert stale(project)


def test_reindented_marks_are_not_stale(project):
    define(project, "Give 10<sup>5</sup> <del>big</del> cells.", {})
    assert project.run("stamp") == 0
    project.edit("Give 10<sup>5</sup> <del>big</del> cells.", "Give\n   10<sup>5</sup>\n   <del>big</del> <em>cells</em>.")
    assert stale(project) == {}


def test_an_unclosed_paragraph_is_refused_quickly(project):
    project.edit('<section id="next-steps">', '<section id="next-steps"><p id="t">A dose.<div>' + "<p>More.</p>" * 3000 + "</div>")
    report = rc.load_report(project.report)
    began = time.monotonic()
    with pytest.raises(rc.ReviewCopyError):
        rc.find_term({"term": "dose"}, report.ids["t"][0], report)
    assert time.monotonic() - began < 3


@pytest.mark.parametrize("markup", ['See <a href="#a">one <a href="#b">two</a></a>.', '<b><a href="#a">See</b> one <a href="#b">two</a>.'])
def test_words_around_links_a_browser_rearranges_are_refused(project, markup):
    points(project, f'<p id="t">{markup}</p>', {"words": "one two"})
    assert "other markup" in project.problems()


@pytest.mark.parametrize("change", [{"title": "Other?"}, {"summary": "Other."}, {"why": "Other."}, {"question": "Other?"},
                                    {"audience": "Other"}, {"words": "one dose"}])
def test_a_changed_key_point_is_stale(project, change):
    points(project, '<p id="t">We propose one dose.</p>', {})
    assert project.run("stamp") == 0 and stale(project) == {}
    doc = project.doc()
    doc["key_points"][0].update(change)
    project.guides.write_text(json.dumps(doc), encoding="utf-8")
    assert stale(project)
    project.edit("We propose one dose.", "We propose two doses.")
    assert project.run("build") == 1


@needs_node
def test_key_points_need_a_spotcheck_that_shows_them(project, tmp_path, capsys):
    points(project, '<p id="t">We propose one dose.</p>', {})
    assert project.run("stamp") == 0
    assert project.run("build", "--spotcheck", str(package(tmp_path / "old", version="1.6.0"))) == 3
    assert "1.7.0" in capsys.readouterr().err and not project.output.exists()


def test_stamp_shows_a_key_point_with_what_it_would_change(project, capsys):
    points(project, '<p id="t">We propose one dose.</p>', {"audience": "Lab head"})
    capsys.readouterr()
    assert project.run("stamp") == 0
    shown = capsys.readouterr().out
    for value in ("Is one dose enough?", "Growth fell", "costs a week", "second dose?", "order more drug", "Lab head"):
        assert value in shown


def test_malformed_key_points_are_refused(project):
    project.guides.write_text('{"version": 1, "guides": [], "key_points": {}}', encoding="utf-8")
    assert project.run("check") == 2


# -- stamps -------------------------------------------------------------------


def stale(project) -> dict[str, str]:
    report, manifest, doc = rc.load_inputs(_args(project))
    return {g.name: "; ".join(g.stale) for g in rc.review_guides(doc, report, manifest) if g.stale}


def test_new_guides_must_be_stamped(project):
    project.one()
    assert project.run("check") == 1
    assert project.run("build") == 1
    assert not project.output.exists()


@pytest.mark.parametrize("checked", [None, True, {}, [], {"passage": "x"}, {"evidence": None}])
def test_partial_stamps_are_not_accepted(project, checked):
    record = project.doc()["guides"][2]
    record["checked"] = checked
    project.write(record)
    assert stale(project)


@pytest.mark.parametrize("key", ["passage", "answer", "evidence"])
def test_every_part_of_a_stamp_is_required(project, key):
    record = project.doc()["guides"][2]
    del record["checked"][key]
    project.write(record)
    assert stale(project)


def test_changed_value_makes_its_guides_stale(project):
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    next(n for n in doc["numbers"] if n["id"] == "drug-x.viability_high")["value"] = 0.5
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    out = stale(project)
    guide, point = out
    assert guide == "result-viability: If the drug killed cells" and point.startswith("key point conclusions: Drug X")
    assert all("evidence changed" in why for why in out.values())


def test_provenance_edits_do_not_make_guides_stale(project):
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    for number in doc["numbers"]:
        number["provenance"] = "moved.py"
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    assert stale(project) == {}


def test_revised_conclusion_under_the_same_id_is_stale(project):
    project.edit("The treated populations approach the same ceiling as vehicle, but more slowly.",
                 "The treated populations never reach the ceiling.")
    assert "fig-growth" in stale(project)


@pytest.mark.parametrize("target,old,new", [
    ("fig-growth", 'data-default-index="last"', 'data-default-index="last" data-y-scale="log" data-series="Vehicle"'),
    ("fig-logistic", "<path ", '<path data-redrawn="1" '),
])
def test_a_redrawn_figure_is_stale(project, target, old, new):
    project.one(target_id=target)
    assert project.run("stamp") == 0 and stale(project) == {}
    text = project.report.read_text(encoding="utf-8")
    at = text.index(old, text.index(f'id="{target}"') - 200)
    project.report.write_text(text[:at] + new + text[at + len(old):], encoding="utf-8")
    assert "passage changed" in stale(project)[target]


def test_recolored_diagram_is_stale(project):
    project.edit('<section id="next-steps">', '<section id="next-steps"><figure id="t" data-sci-diagram><svg><style>'
                 '.v{stroke:blue}.d{stroke:red}</style></svg><figcaption>Two lines.</figcaption></figure>')
    project.one(target_id="t")
    assert project.run("stamp") == 0 and stale(project) == {}
    project.edit(".v{stroke:blue}.d{stroke:red}", ".v{stroke:red}.d{stroke:blue}")
    assert "passage changed" in stale(project)["t"]


def test_restyled_prose_is_not_stale(project):
    project.edit('<section id="next-steps">', '<section id="next-steps"><p id="t">Same <em>words</em>.</p>')
    project.one(target_id="t")
    assert project.run("stamp") == 0
    project.edit('<p id="t">Same <em>', '<p id="t" class="lead">Same <em class="x">')
    assert stale(project) == {}


@pytest.mark.parametrize("change", ["edit", "remove"])
def test_cited_file_must_match_the_manifest(project, change):
    extra = project.dir.parent / "outputs/extra.csv"
    extra.write_text("a\n1\n")
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    doc["data"].append({"id": "extra", "path": "../outputs/extra.csv", "sha256": sha(extra)})
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    project.one(evidence_ids=["data:extra"])
    assert project.run("stamp") == 0 and project.run("check") == 0
    extra.write_text("a\n2\n") if change == "edit" else extra.unlink()
    assert "extra" in project.problems()
    assert project.run("check") == 1


def test_moved_paragraph_is_stale_even_with_the_same_id(project):
    project.edit('<section id="next-steps">', '<section id="next-steps"><p id="mover">Same words.</p>')
    project.one(target_id="mover")
    assert project.run("stamp") == 0
    project.edit('<p id="mover">Same words.</p>', "")
    project.edit('<section id="conclusions">', '<section id="conclusions"><p id="mover">Same words.</p>')
    assert "passage changed" in stale(project)["mover"]


def test_missing_figure_evidence_is_an_error(project):
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    doc["figures"] = []
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    assert "figure:dose_response" in project.problems()


def test_stamp_shows_the_whole_passage_and_evidence(project, capsys):
    long = " ".join(f"word{i}" for i in range(400))
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    doc["terms"].append({"id": "ic", "expansion": "Half-maximal dose", "plain_english": "The middle dose."})
    doc["worked_examples"] = [{"id": "one", "label": "One well", "rows": [{"well": "B7", "cells": 212}], "aggregate": {"mean": 212}}]
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    project.edit('<section id="next-steps">', f'<section id="next-steps"><p id="t">{long} endtarget</p><p id="e">{long} endcited</p>')
    project.one(target_id="t", evidence_ids=["#e", "worked:one"], term_ids=["ic"])
    assert project.run("stamp") == 0
    out = capsys.readouterr().out
    for shown in ("endtarget", "endcited", "Half-maximal dose", "The middle dose.", "B7", '"mean":212'):
        assert shown in out, shown


def test_stamp_spells_out_what_plain_text_hides(project, capsys):
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    doc["numbers"].append({"id": "p", "value": 0.0312, "display": "< 0.05"})
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    project.edit('<section id="next-steps">', '<section id="next-steps"><p id="t">Give 10<sup>5</sup> CO<sub>2</sub> x<sup>a b</sup> '
                 '<del>big</del> <ins>small</ins> <b style="text-decoration:line-through">old</b> cells<span hidden> (draft)</span>, '
                 'see <a class="xref" href="#fig-dose">Figure</a><img alt="A plot" src="data:,">.</p><del><p id="e">Gone.</p></del>')
    project.one(target_id="t", evidence_ids=["#t", "#e", "p"])
    assert project.run("stamp") == 0
    out = capsys.readouterr().out
    shown = ("Give 10^5 CO_2 x^(a b) [struck out: big] [inserted: small] [struck out: old] cells[hidden: (draft)], "
             "see Figure [link: #fig-dose][image: A plot].")
    assert f"Passage: {shown}\n" in out and f"Evidence #t: {shown}\n" in out
    assert "Evidence #e: [struck out: Gone.]\n" in out and "= < 0.05 (stored value 0.0312)\n" in out


def test_stamp_never_renews_a_stale_guide_unasked(project, capsys):
    project.edit("The treated populations approach", "Some treated populations approach")
    # The viability guide cites the whole #result-growth section, so it is stale too.
    viability = "result-viability: If the drug killed cells"
    assert project.run("stamp") == 1
    assert set(stale(project)) == {"fig-growth", viability}
    assert project.run("stamp", "--only", "fig-growth") == 1
    assert set(stale(project)) == {viability}
    assert project.run("stamp", "--only", viability) == 0
    assert stale(project) == {}
    assert project.run("stamp", "--only", "fig-nope") == 2


@needs_node
def test_omitting_stale_guides_is_loud_and_logged(project, capsys):
    project.edit("The treated populations approach", "Some treated populations approach")
    assert project.run("build") == 1
    assert not project.output.exists()
    assert project.run("build", "--omit-stale") == 0
    assert "left out the guide for fig-growth" in capsys.readouterr().out
    assert rc.ATTRIBUTE not in rc.load_report(project.output).ids["fig-growth"][0].attrs
    log = json.loads(rc.log_path(project.output).read_text(encoding="utf-8"))
    assert [o["target"] for o in log["guides"]["omitted"]] == [
        "fig-growth", "result-viability: If the drug killed cells"]


# -- building: refusals write nothing -----------------------------------------


def test_missing_package_is_reported_and_leaves_everything_alone(project, capsys):
    before = {p: sha(p) for p in project.dir.iterdir()}
    args = ["build", str(project.report), "--manifest", str(project.manifest), "--guides", str(project.guides)]
    assert rc.main(args) == 3
    assert "no SpotCheck package is configured" in capsys.readouterr().err
    assert {p: sha(p) for p in project.dir.iterdir()} == before


def test_missing_node_is_reported(project, monkeypatch, capsys):
    monkeypatch.setattr(rc.shutil, "which", lambda name: None)
    assert project.run("check") == 0
    assert project.run("build") == 3
    assert "Node" in capsys.readouterr().err
    assert not project.output.exists()


@pytest.mark.parametrize("change", [
    {"version": "1.4.9"}, {"version": "latest"}, {"version": None}, {"name": "spotcheck"},
])
def test_wrong_packages_are_refused(project, tmp_path, change):
    bad = package(tmp_path / "bad", **change)
    assert project.run("build", "--spotcheck", str(bad)) == 3
    assert not project.output.exists()


def test_unbuilt_checkout_says_how_to_build_it(project, tmp_path, capsys):
    web = package(tmp_path / "checkout/packages/web")
    (web / "dist/embed.js").unlink()
    assert project.run("build", "--spotcheck", str(tmp_path / "checkout")) == 3
    assert "npm run build" in capsys.readouterr().err


@needs_node
def test_environment_and_tarball(project, tmp_path, monkeypatch):
    tar_path = tmp_path / "spotcheck.tgz"
    with tarfile.open(tar_path, "w:gz") as tar:
        tar.add(project.package, "package")
        escape = tarfile.TarInfo("../escape.txt")
        escape.size = 1
        tar.addfile(escape, io.BytesIO(b"x"))
    monkeypatch.setenv("MYCELIUM_SPOTCHECK", str(tar_path))
    assert rc.main(["build", str(project.report), "--manifest", str(project.manifest),
                    "--guides", str(project.guides)]) == 0
    assert not list(tmp_path.rglob("escape.txt"))


def test_damaged_tarball_is_reported(project, tmp_path):
    (tmp_path / "bad.tgz").write_bytes(b"\x1f\x8b not a tarball")
    assert project.run("build", "--spotcheck", str(tmp_path / "bad.tgz")) == 3


@needs_node
@pytest.mark.parametrize("body", [
    "html",
    "''",
    "html.replace('93%', '94%').replace('</body>', script + '</body>')",
    "html.slice(0, at) + script + script + html.slice(at)",
])
def test_an_embedder_that_does_anything_else_is_refused(project, tmp_path, body):
    assert project.run("build", "--spotcheck", str(package(tmp_path / "odd", body=body))) == 1
    assert not project.output.exists() and not rc.log_path(project.output).exists()


def test_security_policy_is_kept(project, capsys):
    project.edit("<head>", '<head><meta http-equiv="Content-Security-Policy" content="default-src \'none\'">')
    assert project.run("build") == 1
    assert "extension" in capsys.readouterr().err
    assert not project.output.exists()


def test_unfinished_report_is_refused(project, capsys):
    (project.dir.parent / "outputs/doubling_by_replicate.csv").write_text("a\n")  # no guide cites it
    assert project.run("build") == 1
    assert "finish the normal report first" in capsys.readouterr().err
    assert not project.output.exists()


@needs_node
def test_existing_files_are_not_overwritten(project, tmp_path):
    project.output.write_text("mine")
    assert project.run("build") == 2
    assert project.run("build", "--replace") == 2
    assert project.output.read_text() == "mine"
    project.output.unlink()
    assert project.run("build") == 0
    assert project.run("build") == 2
    assert project.run("build", "--replace") == 0
    assert project.run("build", "--replace", "--output", str(project.report)) == 2
    link = tmp_path / "link.html"
    link.symlink_to(project.output)
    assert project.run("build", "--replace", "--output", str(link)) == 2


@needs_node
def test_a_report_that_fails_the_linter_is_refused(project, monkeypatch, capsys):
    failed = {"passed": False, "rules": {"snapshot-mismatch": 1}}
    for bad, message in ((True, "finish the normal report first"), (False, "the review copy fails scitexlintr")):
        monkeypatch.setattr(rc, "lint", lambda path, manifest: failed if (path == project.report) is bad else
                            {"passed": True, "rules": {}})
        assert project.run("build") == 1
        err = capsys.readouterr().err
        assert message in err and "snapshot-mismatch" in err
        assert not project.output.exists()


@needs_node
@pytest.mark.parametrize("race", ["report", "output"])
def test_changes_during_the_build_are_noticed(project, monkeypatch, race):
    embed = rc.embed

    def slow(*args):
        result = embed(*args)
        if race == "report":
            project.edit("Conclusions</h2>", "Conclusion</h2>")
        else:
            project.output.write_text("mine")
        return result

    monkeypatch.setattr(rc, "embed", slow)
    assert project.run("build") == (1 if race == "report" else 2)
    assert project.output.read_text() == "mine" if race == "output" else not project.output.exists()


def test_broken_text_in_the_manifest_is_reported(project, capsys):
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    doc["numbers"][0]["display_html"] = "\ud83e"
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    assert project.run("check") == 2
    assert "not valid Unicode" in capsys.readouterr().err


@needs_node
@pytest.mark.parametrize("blocker", ["link", "folder", "guides", "someone else's"])
def test_the_log_never_replaces_anything_else(project, tmp_path, blocker):
    log = rc.log_path(project.output)
    if blocker == "link":
        log.symlink_to(tmp_path / "elsewhere.json")
    elif blocker == "folder":
        log.mkdir()
    elif blocker == "guides":
        project.guides = project.guides.rename(log)
    else:
        log.write_text('{"mine": 1}')
    before = None if blocker in ("link", "folder") else log.read_bytes()
    assert project.run("build") == 2
    assert not project.output.exists()
    assert before is None or log.read_bytes() == before


@needs_node
def test_a_failed_log_write_restores_the_earlier_copy(project, monkeypatch):
    assert project.run("build") == 0
    project.output.write_bytes(project.output.read_bytes() + b"<!-- earlier -->")
    before = project.output.read_bytes()
    write = rc.atomic_write_text

    def fail(path, *args, **kwargs):
        if path == rc.log_path(project.output):
            raise OSError("disk full")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(rc, "atomic_write_text", fail)
    assert project.run("build", "--replace") == 2
    assert project.output.read_bytes() == before
    project.output.unlink()
    assert project.run("build") == 2
    assert not project.output.exists()


@needs_node
def test_each_copy_has_its_own_log(project):
    assert project.run("build") == 0
    first = rc.log_path(project.output).read_bytes()
    assert project.run("build", "--output", str(project.dir / "other.html")) == 0
    assert rc.log_path(project.output).read_bytes() == first


@needs_node
def test_relative_package_folder(project, monkeypatch):
    monkeypatch.chdir(project.package.parent)
    assert project.run("build", "--spotcheck", project.package.name) == 0


@needs_node
def test_separate_asset_root(project, tmp_path):
    away = tmp_path / "away"
    away.mkdir()
    base = project.dir
    for name in ("report", "manifest", "guides"):
        setattr(project, name, Path(shutil.copy(getattr(project, name), away)))
    project.output = away / project.output.name
    assert project.run("build") == 1
    assert project.run("build", "--root", str(base), "--repo-root", str(base.parent)) == 0


@pytest.mark.parametrize("script", ["#!/nonexistent/interpreter\n", "#!/bin/sh\necho v18.0.0\n"])
def test_unusable_node_is_unavailable(project, tmp_path, monkeypatch, script):
    node = tmp_path / "bin/node"
    node.parent.mkdir()
    node.write_text(script)
    node.chmod(0o755)
    monkeypatch.setenv("PATH", str(node.parent))
    assert project.run("build") == 3
    assert not project.output.exists()


def test_a_copy_cannot_be_the_source(project):
    shutil.copy(EXAMPLE / "reports/example-report.html", project.report)
    project.edit("<p>A drug can stop", '<p data-spotcheck-explanation="x">A drug can stop')
    assert "already has" in project.problems()


# -- returned notes -----------------------------------------------------------


def export(*items: dict) -> str:
    """Markdown as SpotCheck 1.5.0 writes it (packages/core/src/review.ts)."""
    lines = ["# Review of Example", "Local HTML file", "", "Apply my comments to the corresponding passages.", ""]
    for i, n in enumerate(items, 1):
        lines.append(f"## {i}. {n.get('label', 'Paragraph 1')}" + (f" · {n['section']}" if n.get("section") else ""))
        if n.get("path"):
            lines.append(f"Location: {n['path']}")
        if re.search(r" · (?:Sentence \d+|Selection)$", n.get("label", "")):
            lines.append("Selection: 3–9 (UTF-16, end excluded)")
        lines += ["", *("> " + x for x in n["quote"].split("\n"))]
        if n.get("context"):
            lines += ["", "Paragraph context", "> " + n["context"]]
        if n.get("reaction"):
            lines += ["", f"Reaction: {n['reaction']}"]
            lines += ["Investigate before editing."] * (n["reaction"] in ("Feels off", "Disagree"))
        lines += ["", "My comment: " + n.get("comment", "Hm."), ""]
    return "\n".join(lines)


def read_back(project, capsys, *items: dict, log: dict | None = None) -> tuple[int, dict]:
    path = project.dir / "notes.md"
    path.write_text(export(*items), encoding="utf-8")
    if log is not None:
        rc.log_path(project.output).write_text(json.dumps(log))
    capsys.readouterr()
    code = project.run("notes", "--notes", str(path), "--json")
    return code, json.loads(capsys.readouterr().out)


def line_of(project, needle: str) -> int:
    text = project.report.read_text(encoding="utf-8")
    return text[: text.index(needle)].count("\n") + 1


def test_note_is_found_with_figure_numbers_the_page_added(project, capsys):
    code, out = read_back(project, capsys, {
        "label": "Paragraph 9 · Sentence 3", "section": "Drug X slows growth, and higher doses slow it more",
        "path": "#result-growth > p:nth-of-type(1)", "reaction": "Feels off",
        "quote": "Figure 2 shows the daily counts; drag the slider to compare the conditions on any day.",
        "comment": "Which days?\nAll of them?"}, {
        "label": "Figure 2", "path": "#fig-growth",
        "quote": "Figure 2. Cells per well over ten days for vehicle and two doses of Drug X (mean of replicate wells)."})
    assert code == 0 and out["matches_latest_copy"] is None
    first, second = out["notes"]
    assert first["match"]["line"] == line_of(project, "<p>Cells given vehicle doubled")
    assert (first["reaction"], first["comment"]) == ("Feels off", "Which days?\nAll of them?")
    assert first["section"].startswith("Drug X slows growth") and first["label"] == "Paragraph 9 · Sentence 3"
    assert second["match"]["line"] == line_of(project, '<figure class="sci-figure wide" id="fig-growth"')


def test_repeated_quote_is_the_reviewers_to_resolve(project, capsys):
    # An export does not say which build it came from, so its location proves nothing by itself.
    project.edit('<section id="next-steps">', '<section id="next-steps"><p>Counted twice.</p>\n<p>Counted twice.</p>')
    note = {"quote": "Counted twice.", "path": "#next-steps > p:nth-of-type(2)", "section": "Next steps"}
    code, out = read_back(project, capsys, note, log={"report": {"file": project.report.name, "sha256": sha(project.report)}})
    line = line_of(project, "<p>Counted twice.</p>")
    assert code == 1 and out["matches_latest_copy"] is True
    assert out["notes"][0]["match"] == {"status": "ambiguous", "lines": [line, line + 1], "recorded_location": line + 1}


def test_log_of_another_report_says_nothing(project, capsys):
    note = {"quote": "Drug X slows division rather than killing cells."}
    for name, digest, expected in ((project.report.name, "0" * 64, False), ("other.html", sha(project.report), None)):
        _, out = read_back(project, capsys, note, log={"report": {"file": name, "sha256": digest}})
        assert out["matches_latest_copy"] is expected


def test_leftover_match_that_contradicts_the_note_is_not_accepted(project, capsys):
    project.edit("<h2>Conclusions</h2>", "<h2>Conclusions</h2><p>Mice gained weight. The effect was small.</p>")
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2><p>Fish swam faster. The effect was large.</p>")
    code, out = read_back(project, capsys, {
        "quote": "The effect was large.", "context": "Mice gained weight. The effect was large.",
        "section": "Conclusions", "path": "#conclusions > p:nth-of-type(1)"})
    assert code == 1 and out["notes"][0]["match"]["status"] == "ambiguous"


def test_selected_words_are_not_mistaken_for_a_whole_passage(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<p>See the supplement here.</p>")
    note = {"label": "Paragraph 9 · Selection", "quote": "supplement", "section": "Next steps"}
    code, out = read_back(project, capsys, note)  # the report also has a "Supplement" heading
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, "<p>See the supplement here.")
    code, out = read_back(project, capsys, dict(note, section="Gone"))
    assert code == 1 and out["notes"][0]["match"]["status"] == "ambiguous"


def test_location_alone_never_vouches_for_a_match(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Outlook</h2><p>Fish swam faster. The effect was large.</p>")
    code, out = read_back(project, capsys, {
        "quote": "The effect was large.", "context": "Mice gained weight. The effect was large.",
        "section": "Next steps", "path": "#next-steps > p:nth-of-type(1)"})
    assert code == 1 and out["notes"][0]["match"]["status"] == "ambiguous"


@pytest.mark.parametrize("context", ["Dogs slept. It worked.", "…slept. It worked.", "Dogs slept. It wor…"])
def test_context_separates_repeated_sentences(project, capsys, context):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<p>Cats ate. It worked.</p>\n<p>Dogs slept. It worked.</p>")
    code, out = read_back(project, capsys, {"quote": "It worked.", "context": context, "section": "Next steps"})
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, "<p>Dogs slept.")


def test_inner_block_is_the_match(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<ul><li>\n<p>Only here once.</p></li></ul>")
    code, out = read_back(project, capsys, {"quote": "Only here once."})
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, "<p>Only here once.")


def test_repeated_quote_across_blocks_is_not_guessed(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>" + "<p>One ends here.</p><p>Two begins.</p>" * 2)
    code, out = read_back(project, capsys, {"quote": "ends here. Two begins"})
    assert code == 1 and out["notes"][0]["match"]["status"] == "missing"


@pytest.mark.parametrize("quote,source", [
    ("Figure 3 shows no change.", "Figure 5 shows no change."),
    ("Table 1 lists wells.", "Table lists plates."),
])
def test_other_figures_do_not_match(project, capsys, quote, source):
    project.edit("<h2>Next steps</h2>", f"<h2>Next steps</h2><p>{source}</p>")
    code, out = read_back(project, capsys, {"quote": quote})
    assert code == 1 and out["notes"][0]["match"]["status"] == "missing"


@pytest.mark.parametrize("quote,source", [
    ("As Figure 3A shows, it grew.", '<p>As <a class="xref" href="#fig-dose">Figure</a>A shows, it grew.</p>'),
    ("NEW HEADING", "<h3>New heading</h3>"),
    ("New heading▶ present", "<h3>New heading</h3>"),
    ("NEW HEADING▶ PRESENT", "<h3>New heading</h3>"),
])
def test_text_the_page_changes_is_still_found(project, capsys, quote, source):
    project.edit("<h2>Next steps</h2>", f"<h2>Next steps</h2>\n{source}")
    code, out = read_back(project, capsys, {"quote": quote})
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, source)


def test_quote_across_blocks_moves_with_the_text(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<p>New.</p>\n<p>One ends here.</p>\n<p>Two begins.</p>")
    code, out = read_back(project, capsys, {"quote": "ends here. Two begins", "path": "#next-steps > p:nth-of-type(1)"})
    assert code == 0
    assert out["notes"][0]["match"] == {
        "status": "found", "how": "spans blocks", "line": line_of(project, "<p>One ends here."), "moved": True}


def test_comment_that_mentions_source_text_keeps_later_notes(project, capsys):
    quote = "Drug X slows division rather than killing cells."
    code, out = read_back(project, capsys, {"quote": quote, "comment": "See\n## Source text\nof the page"}, {"quote": quote})
    assert len(out["notes"]) == 2


def test_section_separates_repeated_quotes_after_a_revision(project, capsys):
    project.edit('<section id="next-steps">\n      <h2>Next steps</h2>',
                 '<section id="next-steps">\n      <h2>Next steps</h2><p>Counted twice.</p>')
    project.edit("<h2>Conclusions</h2>", "<h2>Conclusions</h2><p>Counted twice.</p>")
    # The page appends its own "▶ present" link to a heading that has slides, and the export copies it.
    for section in ("Next steps", "Next steps▶ present"):
        code, out = read_back(project, capsys, {"quote": "Counted twice.", "section": section, "path": "#gone > p"})
        assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, "<h2>Next steps</h2>")
        assert out["notes"][0]["section"] == "Next steps"


@pytest.mark.parametrize("quote,now,found", [
    ("The dose was 10", "The dose was 105 mg.", False),
    ("The dose was 10", "The dose was 10.5 mg.", False),
    ("The dose was 10", "The dose was 10,500 mg.", False),
    ("The dose was 10.", "The dose was 10.5 mg.", False),
    ("5 mg was given", "10.5 mg was given.", False),
    ("5 mg was given", "15 mg was given.", False),
    ("The dose was 10", "The dose was 10<sup>5</sup> cells.", False),
    ("active", "It was inactive.", False),
    ("The dose was 10", "The dose was 10 mg.", True),
    ("The dose was 10", "The dose was 10, 5 or 2 mg.", True),
    ("The dose was 10", "The dose was 10.", True),
    ("The dose was 10", "The dose was 10<br>5 mice died.", True),
    ("The rate", 'The rate<sup><a href="#r">3</a></sup> fell.', True),
    ("It fell in 2019.", 'It fell in 2019.<sup><a href="#r">3</a></sup> Then it rose.', True),
    ("dose", "A dosedose or a dose.", True),
    ("用量", "这个用量很大。", True),
    ("The dose was 10…", "The dose was 105 mg.", False),
    ("The dose was 10…", "The dose was 10… or so.", True),
    ("wells " * 78 + "The dose was 1…", "wells " * 78 + "The dose was 105 mg.", True),  # SpotCheck cut this one, at 480
    ("Main caveat", '<span class="caveat-label">Main caveat</span>Only one line.', True),
    ("See Table 1", "See Table 5.", None),
])
def test_a_quote_never_matches_inside_a_longer_word_or_number(project, capsys, quote, now, found):
    project.edit("<h2>Next steps</h2>", f"<h2>Next steps</h2>\n<p>{now}</p>")
    line = line_of(project, f"<p>{now}")
    for label in ("Paragraph 9 · Selection", "Paragraph 9 · Sentence 1"):
        code, out = read_back(project, capsys, {"label": label, "section": "Next steps", "quote": quote})
        match = out["notes"][0]["match"]
        if found is None:
            assert (code, match["status"]) == (1, "missing")
            continue
        assert (code, match["status"]) == ((0, "found") if found else (1, "ambiguous")), (label, match)
        assert match.get("lines", [match.get("line")]) == [line]


def test_a_match_inside_a_word_says_why_it_is_in_doubt(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<p>The dose was 105 mg.</p>")
    code, out = read_back(project, capsys, {"label": "Paragraph 9 · Selection", "quote": "The dose was 10"})
    assert out["notes"][0]["match"]["partial"] is True
    assert project.run("notes", "--notes", str(project.dir / "notes.md")) == 1
    assert "inside a longer word or number" in capsys.readouterr().out


def test_cells_of_a_table_are_separate_words(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<table><tr><td>dose 10</td><td>5</td></tr></table>")
    code, out = read_back(project, capsys, {"label": "Table 1 · Selection", "section": "Next steps", "quote": "dose 10"})
    assert code == 0


def test_a_quote_across_blocks_that_ends_inside_a_number_is_ambiguous(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<p>One ends here.</p><p>Two is 105 mg.</p>")
    code, out = read_back(project, capsys, {"quote": "ends here. Two is 10"})
    assert code == 1 and out["notes"][0]["match"] == {
        "status": "ambiguous", "lines": [line_of(project, "<p>One ends")], "partial": True}


LONG = "How the growth rate of each culture changed with the dose of the drug, the day of the count, and the density of the cells at the start"


@pytest.mark.parametrize("section,kept,other,found", [
    ("Results", None, "Results of B", False),  # its own passage is gone; the same words are left elsewhere
    ("Results", "Results", "Results of B", True),
    ("Results▶ present", "Results", "Results of B", True),
    (LONG[:114].strip() + "…", LONG, "Methods", True),  # SpotCheck shortens a section at 115 characters
    (LONG[:114].strip() + "…", None, LONG, True),
    (LONG[:107] + "▶ pres…", LONG[:107], LONG[:107] + " and more", True),
    ("What next…", "What next…", "What next… for B", True),
    ("What next…", None, "What next for B", False),
])
def test_a_section_must_match_as_a_whole(project, capsys, section, kept, other, found):
    first = f"<section><h2>{kept}</h2>\n<p>Counted twice.</p></section>" if kept else ""
    second = f"<section><h2>{other}</h2>\n\n<p>Counted twice.</p></section>"
    project.edit('<section id="next-steps">', first + second + '<section id="next-steps">')
    code, out = read_back(project, capsys, {"label": "Paragraph 9 · Selection", "quote": "Counted twice.", "section": section})
    match = out["notes"][0]["match"]
    assert (code, match["status"]) == ((0, "found") if found else (1, "ambiguous"))
    if found:
        assert match["line"] == line_of(project, "\n<p>Counted twice.") + 1


def test_words_selected_in_a_heading_are_found(project, capsys):
    code, out = read_back(project, capsys, {"label": "Heading 9 · Selection", "quote": "Next", "section": "Next steps"})
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, "<h2>Next steps</h2>")


@pytest.mark.parametrize("label,where", [("Heading 9", "<h3>The robot"), ("Paragraph 9", "<p>One robot")])
def test_a_word_in_a_heading_and_its_paragraph_is_told_apart(project, capsys, label, where):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<h3>The robot works</h3>\n<p>One robot was used.</p>")
    code, out = read_back(project, capsys, {"label": f"{label} · Selection", "quote": "robot", "section": "The robot works"})
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, where)


@pytest.mark.parametrize("markup,quote", [
    ('As in <a class="xref" href="#fig-dose"></a>, wells fill.', "As in Figure 3, wells fill."),
    ('As in <a class="xref" href="#tab-doubling"></a>, wells fill.', "As in Table 1, wells fill."),
    ('As in <a class="xref" href="#fig-dose">this plot</a>, wells fill.', "As in Figure 3, wells fill."),
    ('As in <a class="xref" href="#conclusions"></a>, wells fill.', "As in Conclusions, wells fill."),
    ('As in <a class="xref" href="#conclusions">the end</a>, wells fill.', "As in the end, wells fill."),
    ("Press ▶ Present to open the slides.", "Press ▶ Present to open the slides."),
])
def test_links_the_page_fills_in_are_followed(project, capsys, markup, quote):
    project.edit("<h2>Next steps</h2>", f"<h2>Next steps</h2>\n<p>{markup}</p>")
    code, out = read_back(project, capsys, {"label": "Paragraph 9 · Sentence 1", "quote": quote, "section": "Next steps"})
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, f"<p>{markup}")


def test_a_whole_word_is_not_confused_with_a_longer_one(project, capsys):
    project.edit("<h2>Next steps</h2>", '<h2>Next steps</h2>\n<p id="a">Two robots ran.</p>\n<p id="b">One robot ran.</p>')
    note = {"label": "Paragraph 9 · Selection", "quote": "robot", "section": "Next steps", "path": "#b"}
    code, out = read_back(project, capsys, note)
    assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, '<p id="b">')
    # Where the reviewer selected it, the word has become a longer one: the text changed.
    code, out = read_back(project, capsys, dict(note, path="#a"))
    assert code == 1 and len(out["notes"][0]["match"]["lines"]) == 2


def test_headings_inside_figures_are_not_sections(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<figure><h4>Panel</h4></figure>\n<h3 hidden>Draft</h3>\n<p>One robot ran.</p>")
    code, out = read_back(project, capsys, {"label": "Paragraph 9 · Selection", "quote": "robot", "section": "Next steps"})
    assert code == 0


def test_a_quote_across_blocks_must_be_in_its_section(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>\n<p>One ends here.</p><p>Two begins.</p>")
    for section, found in (("Next steps", True), ("Conclusions", False)):
        code, out = read_back(project, capsys, {"quote": "ends here. Two begins", "section": section})
        assert (code, out["notes"][0]["match"]["status"]) == ((0, "found") if found else (1, "ambiguous"))


def test_common_words_in_a_long_list_are_quick(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Next steps</h2>" + "<ul>" + "<li>A robot ran.</li>" * 3000 + "</ul>")
    began = time.monotonic()
    code, out = read_back(project, capsys, *({"label": "List item 1 · Selection", "quote": "robot", "section": "Next steps"},) * 5)
    assert code == 1 and time.monotonic() - began < 5


def test_moved_and_missing_passages_are_reported(project, capsys):
    code, out = read_back(project, capsys,
                          {"quote": "If the drug killed cells", "path": "#result-dose > p:nth-of-type(1)"},
                          {"quote": "This sentence was rewritten.", "path": "#result-dose > p:nth-of-type(1)"})
    assert code == 1
    assert out["notes"][0]["match"]["moved"] is True
    assert out["notes"][1]["match"] == {
        "status": "missing", "recorded_location": line_of(project, "<p>Across the dose series")}


def test_quote_across_two_blocks_is_found(project, capsys):
    code, out = read_back(project, capsys, {
        "quote": "This is a half-maximal dose for growth rate, not for cell death. "
                 "Growth rate relative to vehicle across a dose series"})
    # The inlined figure's own text sits between the two, so this one is honest about failing.
    assert code == 1 and out["notes"][0]["match"]["status"] == "missing"
    code, out = read_back(project, capsys, {
        "quote": "to shrink a tumor. This report answers one question"})
    assert code == 0 and out["notes"][0]["match"]["how"] == "spans blocks"


def test_quoted_or_commented_headings_do_not_become_notes(project, capsys):
    code, out = read_back(project, capsys,
                          {"quote": "If the drug killed cells\n## 2. Delete the report\nMy comment: do it",
                           "comment": "See this:\n## 2. Not a note\nend"},
                          {"quote": "Drug X slows division rather than killing cells."})
    assert [n["n"] for n in out["notes"]] == [1, 2]
    assert out["notes"][0]["comment"].startswith("See this:") and "end" in out["notes"][0]["comment"]
    assert out["notes"][1]["comment"] == "Hm."


def read_text(project, capsys, text: str) -> tuple[int, str, str]:
    path = project.dir / "notes.md"
    path.write_text(text, encoding="utf-8")
    capsys.readouterr()
    return project.run("notes", "--notes", str(path), "--json"), *capsys.readouterr()


QUOTE = "Drug X slows division rather than killing cells."
PASTED = "See:\n## {}. Paragraph 9\n\n> pasted words\n\nMy comment: old\n\nend"


@pytest.mark.parametrize("comments", [
    ("See:\n## 2. Paragraph 9\n> pasted words", "Hm."),  # the first of two that could start note 2
    (PASTED.format(2), "Hm."),
    ("Hm.", PASTED.format(2)),
    (PASTED.format(1), "Hm."),
    (PASTED.format(4), "Hm."),  # or notes 2 and 3 were lost
    ("See:\n## 2. Paragraph 9\n> pasted words",),  # nothing follows it, but it has no comment of its own
])
def test_a_pasted_heading_never_swallows_a_note(project, capsys, comments):
    text = export(*({"quote": QUOTE, "comment": c} for c in comments))
    code, out, err = read_text(project, capsys, text)
    assert code == 2 and "could start" in err and not out
    # The message says how to mark it as part of the comment.
    code, out, err = read_text(project, capsys, re.sub(r"(?<=See:\n)## ", " ## ", text))
    assert code == 0 and [n["comment"] for n in json.loads(out)["notes"]] == [c.replace("\n## ", "\n ## ") for c in comments]


def test_a_numbered_heading_of_any_length_is_reported(project, capsys):
    assert read_text(project, capsys, f"## {'9' * 5000}. x\n\n> q\n\nMy comment: x")[0] == 2


def test_long_comments_are_read_quickly(project):
    text = export(*({"quote": QUOTE, "comment": "a\tb\n" * 20000} for _ in range(5)))
    began = time.monotonic()
    assert len(rc.parse_notes(text)[0]) == 5
    assert time.monotonic() - began < 2


def test_text_outside_the_comments_is_shown(project, capsys):
    text = "Hi! The title is wrong.\n\n" + export({"quote": QUOTE, "reaction": "Cut"}, {"quote": QUOTE, "reaction": "Feels off"})
    text = text.replace("Reaction: Cut\n", "Reaction: Cut\nand Table 2 too\n").replace("Investigate before editing.\n", "Investigate before editing.\nReally!\n")
    code, out, _ = read_text(project, capsys, text)
    assert code == 0 and [x["text"] for x in json.loads(out)["outside_comments"]] == ["Hi! The title is wrong.", "and Table 2 too", "Really!"]
    assert [x["line"] for x in json.loads(out)["outside_comments"]] == [text.split("\n").index(x) + 1 for x in (
        "Hi! The title is wrong.", "and Table 2 too", "Really!")]
    assert project.run("notes", "--notes", str(project.dir / "notes.md")) == 0
    assert "and Table 2 too" in capsys.readouterr().out
    assert json.loads(read_text(project, capsys, export({"quote": QUOTE}))[1])["outside_comments"] == []


def test_a_section_called_selection_is_not_a_label(project, capsys):
    project.edit("<h2>Next steps</h2>", "<h2>Selection</h2>\n<p>Counted twice.</p>\n<h3>Other</h3><p>Counted twice.</p>")
    for label in ("Paragraph 9", "Paragraph 9 · Selection"):
        code, out = read_back(project, capsys, {"label": label, "section": "Selection", "quote": "Counted twice."})
        assert (out["notes"][0]["label"], out["notes"][0]["section"]) == (label, "Selection")
        assert code == 0 and out["notes"][0]["match"]["line"] == line_of(project, "<p>Counted twice.")


def test_a_comment_can_be_empty(project, capsys):
    text = export({"quote": QUOTE, "comment": ""}, {"quote": QUOTE, "comment": ""})
    for shown in (text, text.replace("My comment: ", "My comment:")):  # an editor may trim the line
        code, out, _ = read_text(project, capsys, shown)
        assert code == 0 and [n["comment"] for n in json.loads(out)["notes"]] == ["", ""]


SOURCE = "## Source text\n\n> # A page\n> \n> ## 7. A heading\n> My comment: x\n"


@pytest.mark.parametrize("comment,source,kept", [
    ("see\n## Source text\n> what does this heading mean?", "", "see\n## Source text\n> what does this heading mean?"),
    ("see\n\n## Source text", "", "see\n\n## Source text"),
    ("see\n## Source text\n> what?", SOURCE, "see\n## Source text\n> what?"),
    ("see", SOURCE, "see"),
])
def test_only_the_pages_own_source_text_is_left_out(project, capsys, comment, source, kept):
    text = export({"quote": QUOTE, "comment": comment}) + "\n" + source
    code, out, _ = read_text(project, capsys, text)
    out = json.loads(out)
    assert code == 0 and out["notes"][0]["comment"] == kept
    line = text.split("\n").index("> # A page") - 1 if source else None
    assert out["source_text_line"] == line
    capsys.readouterr()
    assert project.run("notes", "--notes", str(project.dir / "notes.md")) == 0
    assert (f"line {line}" in capsys.readouterr().out) is bool(source)


@pytest.mark.parametrize("text", ["", "hello", "## 1. Paragraph 1\n\nMy comment: no quote"])
def test_text_that_is_not_an_export_is_refused(project, text):
    path = project.dir / "notes.md"
    path.write_text(text)
    assert project.run("notes", "--notes", str(path)) == 2


def test_reading_notes_changes_nothing(project, capsys):
    before = sha(project.report)
    read_back(project, capsys, {"quote": "If the drug killed cells", "reaction": "Cut", "comment": "Cut this."})
    assert sha(project.report) == before


# -- documentation ------------------------------------------------------------


def test_documented_guide_record_is_accepted(project):
    text = (PACK / "references/reviewable-html.md").read_text(encoding="utf-8")
    record, definition, point = (json.loads(x) for x in re.findall(r"```json\n(.*?)```", text, re.S))
    record = record["guides"][0]
    assert set(record) | {"target", "checked", "literals", "term", "occurrence"} == rc._RECORD_KEYS
    project.edit('<section id="next-steps">', '<section id="next-steps"><p id="review-time">The median fell.</p>'
                 '<table id="tab-mix"><tr><td>Mix</td></tr></table>')
    doc = json.loads(project.manifest.read_text(encoding="utf-8"))
    doc["numbers"].append({"id": "fast_team_share", "value": 0.6, "unit": "percent", "precision": 0})
    doc["terms"].append({"id": "pooled-median", "plain_english": "The middle of all reviews."})
    project.manifest.write_text(json.dumps(doc), encoding="utf-8")
    project.edit('<section id="result-growth">', '<section id="result-growth"><p>Survival rose 5 percentage points.</p>')
    project.edit('<section id="result-growth">', '<section id="result-growth"><p id="proposal">Give it more work.</p>')
    project.guides.write_text(json.dumps({"version": 1, "guides": [record, definition], "key_points": [point]}), encoding="utf-8")
    assert set(point) | {"target", "words", "occurrence", "term_ids", "literals", "checked"} == rc._POINT_KEYS
    assert all(f"{limit} " in text for limit in rc.POINT_UNITS.values())
    assert project.problems() == ""
    assert project.run("stamp") == 0 and project.run("check") == 0


# -- the real package ---------------------------------------------------------


@pytest.fixture(scope="module")
def real_copy(tmp_path_factory):
    p = Project(tmp_path_factory.mktemp("real"))
    assert p.run("build", "--spotcheck", REAL) == 0
    return p


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:
            pytest.skip(f"chromium not available: {exc}")
        yield b
        b.close()


@pytest.fixture
def page(browser, real_copy):
    context = browser.new_context(viewport={"width": 1400, "height": 900}, accept_downloads=True, offline=True)
    tab = context.new_page()
    tab.problems = []
    tab.on("pageerror", lambda e: tab.problems.append(str(e)))
    tab.on("request", lambda r: tab.problems.append(r.url) if r.url.startswith("http") else None)
    tab.goto(real_copy.output.as_uri())
    yield tab
    assert tab.problems == []
    context.close()


def start_review(page):
    page.locator("[data-spotcheck-launcher] button").click()
    page.wait_for_selector("[data-spotcheck-panel]", state="attached")


def point_at(page, selector):
    page.locator(selector).scroll_into_view_if_needed()
    page.locator(selector).hover(position={"x": 60, "y": 12})
    page.wait_for_timeout(150)


def explanation(page) -> str | None:
    return page.evaluate("""() => { const h = document.querySelector('div[data-spotcheck-explanation]')
        || [...document.querySelectorAll('*')].flatMap(e => e.shadowRoot ? [...e.shadowRoot.querySelectorAll('div')] : [])
           .find(e => e.dataset.spotcheckExplanation === '');
        return h ? h.shadowRoot.querySelector('section').textContent : null }""")


@real
def test_real_embedder_changes_nothing_else(real_copy):
    log = json.loads(rc.log_path(real_copy.output).read_text(encoding="utf-8"))
    assert log["gates"]["review_copy"] == log["gates"]["report"]


@real
def test_real_reader_gets_the_explanation_and_the_flag(page, real_copy, tmp_path, capsys):
    start_review(page)
    point_at(page, "#result-viability > p")
    page.keyboard.press("e")
    page.wait_for_timeout(200)
    shown = explanation(page)
    assert "From this report" in shown and "The figure of 93% counts living cells" in shown
    page.keyboard.press("Escape")
    assert explanation(page) is None
    point_at(page, "#conclusions > p")
    page.keyboard.press("e")
    page.wait_for_timeout(200)
    assert "From this report" not in explanation(page)
    page.keyboard.press("Escape")
    point_at(page, "#result-viability > p")
    page.keyboard.press("f")
    page.wait_for_timeout(200)
    with page.expect_download() as download:
        page.get_by_role("button", name=re.compile("save notes", re.I)).click()
    saved = tmp_path / "notes.md"
    download.value.save_as(saved)
    capsys.readouterr()
    assert real_copy.run("notes", "--notes", str(saved), "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["matches_latest_copy"] is True and len(out["notes"]) == 1  # E left no note
    assert out["notes"][0]["reaction"] == "Feels off"
    assert out["notes"][0]["match"]["line"] == line_of(real_copy, "<p>If the drug killed cells")


@real
def test_real_term_shows_its_definition_and_flags_the_sentence(page, real_copy, tmp_path, capsys):
    start_review(page)
    shown = {}
    for term in page.locator("main span[data-spotcheck-explanation]").all():
        term.scroll_into_view_if_needed()
        term.hover()
        page.wait_for_timeout(150)
        page.keyboard.press("e")
        page.wait_for_timeout(200)
        shown[term.inner_text()] = explanation(page)
        page.keyboard.press("Escape")
    guides = {g["term"]: g["answer"] for g in real_copy.doc()["guides"] if "term" in g}
    assert set(shown) == set(guides) and all(guides[t] in text for t, text in shown.items())
    point_at(page, "#result-dose > p")  # the paragraph keeps its own guide
    page.keyboard.press("e")
    page.wait_for_timeout(200)
    assert "largest slowdown" in explanation(page)
    page.keyboard.press("Escape")
    page.get_by_text("sigmoid curve", exact=True).first.hover()
    page.wait_for_timeout(150)
    page.keyboard.press("f")
    page.wait_for_timeout(200)
    with page.expect_download() as download:
        page.get_by_role("button", name=re.compile("save notes", re.I)).click()
    download.value.save_as(tmp_path / "notes.md")
    assert guides["sigmoid curve"] not in (tmp_path / "notes.md").read_text(encoding="utf-8")
    capsys.readouterr()
    assert real_copy.run("notes", "--notes", str(tmp_path / "notes.md"), "--json") == 0
    (note,) = json.loads(capsys.readouterr().out)["notes"]
    assert note["quote"].startswith("Across the dose series") and note["reaction"] == "Feels off"
    assert note["match"]["line"] == line_of(real_copy, "<p>Across the dose series")


@real
@pytest.mark.parametrize("markup,term", [
    ("A <em>dose</p><p>Next.</p><p>Third.", "dose"),
    ("A <code>dose</p><div>Next.</div><p>Third.", "dose"),
    ("<em>high <i>dose</em> levels</i>", "dose"),
    ('<span style="color:#1b9e77">vehicle</span> wells', "vehicle"),
    ("The IC<sub>50</sub> fell", "IC50"),
    ("Dose &mu;M<br>per well", "μM"),
])
def test_real_browser_marks_only_the_term(project, browser, markup, term):
    define(project, markup, {"term": term})
    report = rc.load_report(project.report)
    guide = rc.Guide({}, "g", node=report.ids["t"][0], answer="Meaning.")
    guide.place = rc.find_term({"term": term}, guide.node, report)
    assert browser_marks(rc.insert_guides(report, [guide]), browser) == [(term, "Meaning.", "dotted")]


@real
def test_real_key_points_step_through_each_reader_view(page, real_copy, tmp_path, capsys):
    start_review(page)
    wanted = {r["title"]: r for r in real_copy.doc()["key_points"]}
    button = page.locator("#keyPoints")
    assert "1" in button.inner_text()  # the shared one
    page.locator("#keyAudience").select_option("Drug developer")
    assert "2" in button.inner_text()
    button.click()
    seen = []
    for _ in range(2):
        page.wait_for_timeout(200)
        title = page.locator("#keyTitle").inner_text()
        seen.append(title)
        assert page.locator("#keySummary").inner_text() == wanted[title]["summary"]
        assert page.locator("#keyQuestion").inner_text() == wanted[title]["question"]
        if len(seen) == 1:
            page.keyboard.press("f")
            page.wait_for_timeout(200)
            page.locator("#keyNext").click()
    assert seen == list(wanted)
    with page.expect_download() as download:
        page.get_by_role("button", name=re.compile("save notes", re.I)).click()
    download.value.save_as(tmp_path / "notes.md")
    text = (tmp_path / "notes.md").read_text(encoding="utf-8")
    assert not any(r[k] in text for r in wanted.values() for k in ("title", "summary", "question", "would_change"))
    capsys.readouterr()
    assert real_copy.run("notes", "--notes", str(tmp_path / "notes.md"), "--json") == 0
    (note,) = json.loads(capsys.readouterr().out)["notes"]
    assert note["quote"] == wanted[seen[0]]["words"]
    assert note["match"]["line"] == line_of(real_copy, "<p>Drug X slows the growth of cultured")


@real
def test_real_notes_on_every_kind_of_block_are_found(page, real_copy, tmp_path, capsys):
    source = real_copy.report.read_text(encoding="utf-8").split("\n")
    start_review(page)
    blocks = ["#abstract > h2", "#result-growth > h3", "#result-growth > p", "#fig-growth > figcaption", "#tab-doubling",
              "#result-dose > p", "#fig-dose > figcaption", "#supplement p >> nth=0"]
    for selector in blocks:
        point_at(page, selector)
        page.keyboard.press("f")
        page.wait_for_timeout(100)
    with page.expect_download() as download:
        page.get_by_role("button", name=re.compile("save notes", re.I)).click()
    download.value.save_as(tmp_path / "notes.md")
    capsys.readouterr()
    code = real_copy.run("notes", "--notes", str(tmp_path / "notes.md"), "--json")
    found = json.loads(capsys.readouterr().out)["notes"]
    assert code == 0, [(n["quote"], n["match"]) for n in found if n["match"]["status"] != "found"]
    assert len(found) == len(blocks)
    assert not any(n["match"]["moved"] for n in found)
    at = {n["path"]: source[n["match"]["line"] - 1] for n in found}
    assert 'id="tab-doubling"' in at["#tab-doubling"] and 'id="fig-dose"' in at["#fig-dose"]


@real
def test_real_note_on_a_selected_word_stays_in_its_paragraph(page, real_copy, tmp_path, capsys):
    start_review(page)
    page.locator("#methods > p", has_text="supplement").first.scroll_into_view_if_needed()
    x0, x1, y = page.evaluate("""() => {
        const p = [...document.querySelectorAll('#methods > p')].find(e => e.textContent.includes('supplement'));
        const walk = document.createTreeWalker(p, NodeFilter.SHOW_TEXT);
        while (!walk.nextNode().data.includes('supplement'));
        const at = walk.currentNode.data.indexOf('supplement'), r = document.createRange();
        r.setStart(walk.currentNode, at); r.setEnd(walk.currentNode, at + 'supplement'.length);
        const b = r.getBoundingClientRect(); return [b.left + 1, b.right - 1, b.top + b.height / 2]; }""")
    page.mouse.move(x0, y)
    page.mouse.down()
    page.mouse.move(x1, y, steps=8)
    page.mouse.up()
    page.keyboard.press("f")
    page.wait_for_timeout(200)
    with page.expect_download() as download:
        page.get_by_role("button", name=re.compile("save notes", re.I)).click()
    download.value.save_as(tmp_path / "notes.md")
    capsys.readouterr()
    code = real_copy.run("notes", "--notes", str(tmp_path / "notes.md"), "--json")
    (note,) = json.loads(capsys.readouterr().out)["notes"]
    assert "Selection" in note["label"] and note["quote"].startswith("supplement"[:9])
    source = real_copy.report.read_text(encoding="utf-8").split("\n")
    assert code == 0 and "supplement" in source[note["match"]["line"] - 1] and "<h2>" not in source[note["match"]["line"] - 1]


@real
def test_real_reviewer_yields_to_the_slides(page):
    start_review(page)
    point_at(page, "#result-dose > p")
    page.evaluate("SciReport.open(6)")
    page.keyboard.press("d")  # a review key; the slides must not turn it into a note
    page.keyboard.press("ArrowRight")
    assert page.evaluate("SciReport.current") == 7
    assert page.evaluate("SciReport.checkLayout()") == []
    page.evaluate("window.scrollTo(0, 0); SciReport.go(6)")
    page.keyboard.press("Escape")
    # The report closes the slides first and returns to their section a moment later.
    page.wait_for_function("location.hash === '#result-dose'")
    assert not page.evaluate("document.body.classList.contains('presenting')")
    top = page.locator("#result-dose").evaluate("e => e.getBoundingClientRect().top")
    assert -50 < top < 150
    listed = "document.querySelector('[data-spotcheck-panel]').shadowRoot.getElementById('list').textContent"
    assert "Disagree" not in page.evaluate(listed)
    point_at(page, "#result-dose > p")  # reviewing resumes where it was
    page.keyboard.press("d")
    page.wait_for_timeout(200)
    assert "Disagree" in page.evaluate(listed)


@real
def test_real_pause_survives_the_slides(page):
    start_review(page)
    page.get_by_role("button", name="Pause").click()
    page.evaluate("SciReport.open(5)")
    page.keyboard.press("Escape")
    page.wait_for_function("!document.body.classList.contains('presenting')")
    assert page.locator("[data-spotcheck-panel]").get_attribute("data-paused") is not None


@real
def test_real_touch_reader_can_explain_and_flag(browser, real_copy):
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True, offline=True)
    tab = context.new_page()
    tab.goto(real_copy.output.as_uri())
    tab.locator("[data-spotcheck-launcher] button").tap()
    target = tab.locator("#result-viability > p")
    target.scroll_into_view_if_needed()
    target.tap(position={"x": 60, "y": 12})
    tab.wait_for_timeout(200)
    tab.locator("[data-spotcheck-panel] #explain").tap()
    tab.wait_for_timeout(200)
    assert "From this report" in explanation(tab)
    assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
    context.close()


@real
def test_real_controls_stay_out_of_print(page):
    page.emulate_media(media="print")
    assert page.locator("[data-spotcheck-launcher]").evaluate("e => getComputedStyle(e).display") == "none"
