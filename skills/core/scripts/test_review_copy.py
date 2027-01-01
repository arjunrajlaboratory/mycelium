"""Tests for review_copy — SpotCheck copies of HTML reports.

SpotCheck is a separate project, so CI uses a stand-in package with the same three files
and command line. Set ``MYCELIUM_SPOTCHECK`` to the real package to also run
the tests marked ``real``, including the browser ones.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import shutil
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
def no_ambient_package(monkeypatch, tmp_path_factory):
    """Hide a SpotCheck this computer has configured or installed."""
    monkeypatch.delenv("MYCELIUM_SPOTCHECK", raising=False)
    monkeypatch.delenv("NPM_CONFIG_PREFIX", raising=False)
    monkeypatch.setenv("npm_config_prefix", str(tmp_path_factory.getbasetemp() / "no-global-packages"))


def package(folder: Path, *, version="0.1.0", name=rc.PACKAGE_NAME, body=GOOD, shows=rc.POINT_FIELDS["title"]) -> Path:
    (folder / "bin").mkdir(parents=True)
    (folder / "dist").mkdir()
    (folder / "package.json").write_text(json.dumps({"name": name, "version": version, "type": "module"}))
    (folder / "bin/spotcheck-embed.mjs").write_text(EMBED.replace("BODY", body))
    (folder / "dist/embed.js").write_text(f"export const shows = '{shows}';")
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
        args = [command, str(self.report), "--manifest", str(self.manifest), "--guides", str(self.guides)]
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
    assert log["spotcheck"]["version"] == "0.1.0"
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
    "CD8 and MCF-7 cells and/or T02 wells grew.", "Speed in km/h and/or doublings per day.",
])
def test_answers_that_stand_alone_are_accepted(project, answer):
    project.one(answer=answer)
    assert project.problems() == ""


def test_length_limit_counts_what_the_reviewer_counts(project):
    project.one(answer="🧪" * 1200)
    assert project.problems() == ""


def test_numbers_come_from_the_manifest_or_say_why(project):
    project.one(answer="At {{ number:drug-x.viability_high }} alive, imagine 3 of CD8 or MCF-7 cells.",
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
    ("CD8, MCF-7, T02, and H2O are names.", set()),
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
    {"id": "n", "value": 1, "display_html": "12<br>34"},
    {"id": "n", "value": 1, "display_html": "<s>7</s> 5"},
    {"id": "n", "value": 1, "display_html": "<span hidden>9</span>6"},
    {"id": "n", "value": 1, "display_html": "<img src='x' alt='5'>6"},
    {"id": "n", "value": 1, "display_html": ""},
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
    ('<p id="t"><div class="caveat">Words.</div></p>', "a browser ends the paragraph"),
    ('<p id="t">Words <div>and <b>more</b>.</div></p>', "a browser ends the paragraph"),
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
    ("<b><i>x</b> y dose</i> level.", {"term": "dose level"}, "other markup"),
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


def test_markup_nested_too_deeply_is_refused(project, capsys):
    project.edit('<section id="next-steps">', '<section id="next-steps">' + "<div>" * 3000 + '<p id="t">A.</p>' + "</div>" * 3000)
    project.one(target_id="t")
    assert project.run("stamp") == 2 and "nested too deeply" in capsys.readouterr().err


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
    ("<table><tr><td><s>Low</s> dose kept</td></tr></table>", "<table><tr><td><s>Low dose kept</s></td></tr></table>"),
    ("<table><tr><td>10<sup>1</sup>2</td></tr></table>", "<table><tr><td>10<sup>12</sup></td></tr></table>"),
    ("<table><caption>Cells <del>did not</del> grow.</caption></table>", "<table><caption>Cells <del>did not grow.</del></caption></table>"),
])
def test_markup_that_changes_the_meaning_makes_a_guide_stale(project, before, after):
    if before.startswith("<table>"):
        before, after = (x.replace("<table>", '<table id="t">') for x in (before, after))
        project.edit('<section id="next-steps">', f'<section id="next-steps">{before}')
        project.one(target_id="t")
    else:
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


def test_hiding_evidence_makes_a_guide_stale(project, capsys):
    project.edit('<section id="next-steps">', '<section id="next-steps"><p id="t">Dose.</p><div><p id="ev">One line.</p></div>')
    project.one(target_id="t", evidence_ids=["#ev"])
    assert project.run("stamp") == 0 and stale(project) == {}
    project.edit('<div><p id="ev"', '<div hidden><p id="ev"')
    assert stale(project)
    capsys.readouterr()
    project.run("stamp", "--only", "t")
    assert "[hidden: One line.]" in capsys.readouterr().out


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
    row = rc.structure._parse("<table><tr><td>5</td><td></td><td>7</td></tr></table>").root
    assert rc.spelled_out(row) == "5 [empty] 7"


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
    said = capsys.readouterr().err
    assert f"npm install -g {rc.PACKAGE_NAME}" in said and rc.ENV_VAR in said
    assert {p: sha(p) for p in project.dir.iterdir()} == before


def test_missing_node_is_reported(project, monkeypatch, capsys):
    monkeypatch.setattr(rc.shutil, "which", lambda name: None)
    assert project.run("check") == 0
    assert project.run("build") == 3
    assert "Node" in capsys.readouterr().err
    assert not project.output.exists()


@pytest.mark.parametrize("change", [
    {"shows": rc.ATTRIBUTE}, {"version": "latest"}, {"version": None}, {"name": "spotcheck"},
])
def test_wrong_packages_are_refused(project, tmp_path, change):
    bad = package(tmp_path / "bad", **change)
    assert project.run("build", "--spotcheck", str(bad)) == 3
    assert not project.output.exists()


@needs_node
@pytest.mark.parametrize("version", ["0.1.0", "1.7.0"])
def test_a_package_is_judged_by_what_it_shows_not_by_its_number(project, tmp_path, capsys, version):
    # The public releases restarted at 0.1.0, after private builds numbered up to 1.7.0.
    project.one()
    assert project.run("stamp") == 0
    old = package(tmp_path / "old", version=version, shows=rc.ATTRIBUTE)
    assert project.run("build", "--spotcheck", str(old)) == 3
    assert "too old" in capsys.readouterr().err and not project.output.exists()
    assert project.run("build", "--spotcheck", str(package(tmp_path / "new", version=version))) == 0


def test_unbuilt_checkout_says_how_to_build_it(project, tmp_path, capsys):
    web = package(tmp_path / "checkout/packages/web")
    (web / "dist/embed.js").unlink()
    assert project.run("build", "--spotcheck", str(tmp_path / "checkout")) == 3
    assert "npm run build" in capsys.readouterr().err


def fake_npm(folder: Path, monkeypatch, script: str) -> None:
    """Put an ``npm`` that runs ``script`` ahead of the real one."""
    folder.mkdir()
    (folder / "npm").write_text(f"#!/bin/sh\n{script}\n")
    (folder / "npm").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


def unconfigured(p: Project) -> list[str]:
    return ["build", str(p.report), "--manifest", str(p.manifest), "--guides", str(p.guides)]


@needs_node
def test_a_global_npm_install_is_found(project, tmp_path, monkeypatch, capsys):
    root = tmp_path / "global modules"
    package(root / rc.PACKAGE_NAME, version="0.3.0")
    fake_npm(tmp_path / "bin", monkeypatch, f'echo "$@" > "{tmp_path}/asked"; pwd -P >> "{tmp_path}/asked"; echo "{root}"')
    assert rc.main(unconfigured(project)) == 0, capsys.readouterr()
    assert json.loads(rc.log_path(project.output).read_text(encoding="utf-8"))["spotcheck"]["version"] == "0.3.0"
    asked, where = (tmp_path / "asked").read_text().splitlines()
    assert asked.split()[:2] == ["root", "--global"]  # a question about this computer, not about the registry
    assert not (Path(where) / ".npmrc").exists() and Path(where) != Path.cwd().resolve()  # a project cannot redirect it


@needs_node
@pytest.mark.skipif(shutil.which("npm") is None, reason="npm not installed")
def test_the_real_npm_says_where_global_packages_are(project, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("npm_config_prefix", str(tmp_path / "prefix"))
    modules = "node_modules" if os.name == "nt" else "lib/node_modules"
    package(tmp_path / "prefix" / modules / rc.PACKAGE_NAME)
    assert rc.main(unconfigured(project)) == 0, capsys.readouterr()


@needs_node
def test_a_named_package_comes_before_the_global_one(project, tmp_path, monkeypatch, capsys):
    package(tmp_path / "global" / rc.PACKAGE_NAME, version="0.3.0")
    fake_npm(tmp_path / "bin", monkeypatch, f'echo "{tmp_path}/global"')
    monkeypatch.setenv("MYCELIUM_SPOTCHECK", str(project.package))
    assert rc.main(unconfigured(project)) == 0, capsys.readouterr()
    assert json.loads(rc.log_path(project.output).read_text(encoding="utf-8"))["spotcheck"]["version"] == "0.1.0"
    # A wrong path is a mistake to report, not a reason to use something else.
    monkeypatch.setenv("MYCELIUM_SPOTCHECK", str(tmp_path / "moved"))
    assert rc.main([*unconfigured(project), "--replace"]) == 3
    assert "moved" in capsys.readouterr().err


@pytest.mark.parametrize("script", [
    "exit 0", "echo relative/modules", 'echo "/nowhere/at/all"', 'echo "$GLOBAL"; exit 1', "printf '\\377\\376'", "sleep 30",
])
def test_an_npm_that_cannot_answer_means_not_installed(project, tmp_path, monkeypatch, capsys, script):
    package(tmp_path / "global" / rc.PACKAGE_NAME)
    monkeypatch.setenv("GLOBAL", str(tmp_path / "global"))
    monkeypatch.setattr(rc, "NPM_TIMEOUT_S", 1, raising=False)
    fake_npm(tmp_path / "bin", monkeypatch, script)
    started = time.monotonic()
    assert rc.main(unconfigured(project)) == 3
    assert time.monotonic() - started < 15
    assert f"npm install -g {rc.PACKAGE_NAME}" in capsys.readouterr().err and not project.output.exists()


@pytest.mark.parametrize("change, expected", [({"shows": rc.ATTRIBUTE}, "@latest"), ({"name": "spotcheck"}, "expected")])
def test_an_unusable_global_package_is_refused(project, tmp_path, monkeypatch, capsys, change, expected):
    package(tmp_path / "global" / rc.PACKAGE_NAME, **change)
    fake_npm(tmp_path / "bin", monkeypatch, f'echo "{tmp_path}/global"')
    assert rc.main(unconfigured(project)) == 3
    assert expected in capsys.readouterr().err and not project.output.exists()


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
    project.output.write_bytes(project.output.read_bytes() + b"\xff")
    damaged = sha(project.output)
    assert project.run("build", "--replace") == 2 and sha(project.output) == damaged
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
    assert len({rc.log_path(Path(name)) for name in ("r.html", "r.htm", "r.HTML")}) == 3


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
def test_real_reader_gets_the_explanation_and_the_flag(page, real_copy, tmp_path):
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
    text = saved.read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^## \d+\. ", text)) == 1  # E left no note
    # The parts that the reference document tells the agent to read.
    parts = [r"^## 1\. Paragraph \d+.* · Treated cells stay alive, so Drug X is cytostatic", r"^Location: #result-viability > p",
             r"^> If the drug killed cells", r"^Reaction: Feels off$", r"^My comment: "]
    places = [re.search(x, text, re.M) for x in parts]
    assert all(places), text
    assert [m.start() for m in places] == sorted(m.start() for m in places)


@real
def test_real_term_shows_its_definition_and_flags_the_sentence(page, real_copy, tmp_path):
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
    text = (tmp_path / "notes.md").read_text(encoding="utf-8")
    assert guides["sigmoid curve"] not in text
    assert "\n> Across the dose series" in text and text.count("\nReaction: Feels off\n") == 1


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
def test_real_key_points_step_through_each_reader_view(page, real_copy, tmp_path):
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
    assert f"\n> {wanted[seen[0]]['words']}\n" in text and text.count("\nReaction: Feels off\n") == 1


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
