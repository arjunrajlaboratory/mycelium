"""review_copy — a reader-friendly SpotCheck copy of a finished HTML report.

The finished report is never edited. This script checks short prepared
explanations ("reading guides") against the report and its manifest, puts them
in a *copy* as plain-text attributes, and has the external SpotCheck package
embed its reviewer in that copy. Later it reads the notes a reviewer exports
and finds the passage each one refers to.

Subcommands::

    review_copy.py check REPORT --manifest M --guides G
    review_copy.py stamp REPORT --manifest M --guides G [--only TARGET ...]
    review_copy.py build REPORT --manifest M --guides G [--output OUT]
    review_copy.py notes REPORT --notes NOTES.md [--log LOG]

``check`` validates the guides and writes nothing. ``stamp`` records that a
guide was read against the current passage and evidence; it prints both, and
re-stamps an out-of-date guide only when ``--only`` names it. ``build`` refuses
unstamped or out-of-date guides (``--omit-stale`` leaves them out, with a
warning), runs the report gates on the original and on the copy, and writes
``<report>-spotcheck.html`` plus its log, ``.<report>-spotcheck.log.json``.
``notes`` locates exported comments; it never edits anything.

SpotCheck is private and is not bundled. Name a local copy with
``--spotcheck PATH`` or ``MYCELIUM_SPOTCHECK``: the packed ``.tgz``, the
installed package folder, or a built SpotCheck checkout. Nothing is looked up
in a registry. Only ``build`` needs SpotCheck and Node.

The same file may list ``key_points``: passages where a reader's judgment could
change what happens next. They are checked, stamped, and built like guides.

Design contract
  Adversary: none. Guides come from a cooperative author who makes mistakes.
  Supported targets: ``p li blockquote dt dd h1-h6 figure table pre`` inside
  ``<main id="main">``, where SpotCheck would show the guide, or a ``term``: words
  inside one, counted and located in the text a reader sees. Anything else is
  refused rather than guessed at.
  A guide passes only with positive proof: a stamp that matches the current
  passage, evidence, and answer. Missing, partial, or changed stamps fail.
  A returned note is placed by its words. The export does not say which build it
  came from, so a location in it is reported but never settles a doubt.

Exit status: 0 done, 1 a check failed, 2 bad usage or input, 3 SpotCheck or
Node is unavailable (the report itself is unaffected).
"""

from __future__ import annotations

import argparse
import collections
import functools
import hashlib
import html
import itertools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_html_report as structure  # noqa: E402
import sync_html_report as sync  # noqa: E402
from check_html_report import Node  # noqa: E402
from check_report_values import load_json_strict_keys, resolve_repo_root  # noqa: E402
from mycelium_guards import same_file  # noqa: E402
from mycelium_locks import LockError, atomic_write_text  # noqa: E402
from render_report_values_tex import format_value  # noqa: E402

ATTRIBUTE = "data-spotcheck-explanation"
# What a key point publishes: field, attribute, and SpotCheck's limit (it silently skips a longer point).
POINT_FIELDS = {"title": "data-spotcheck-key-point", "summary": "data-spotcheck-summary", "why": "data-spotcheck-why",
                "question": "data-spotcheck-question", "audience": "data-spotcheck-for"}
POINT_UNITS = {"title": 100, "summary": 500, "why": 350, "question": 240, "audience": 60}
LISTED_POINTS = 50  # SpotCheck ignores any after these
MAX_POINTS = 5  # for one reader; more is a warning
_OURS = frozenset({ATTRIBUTE, *POINT_FIELDS.values()})
EMBED_MARKER = "data-spotcheck-embed"
PACKAGE_NAME = "@arjunrajlaboratory/spotcheck"
MIN_VERSION = (1, 5, 0)  # the first release that shows prepared explanations
TERM_VERSION = (1, 6, 0)  # the first that shows them for single terms
POINT_VERSION = (1, 7, 0)  # the first that steps through key points
PACKAGE_FILES = ("package.json", "bin/spotcheck-embed.mjs", "dist/embed.js")
ENV_VAR = "MYCELIUM_SPOTCHECK"
MIN_NODE = 20
EMBED_TIMEOUT_S = 60

MAX_UNITS = 2400  # SpotCheck cuts a guide here, in UTF-16 code units
LONG_WORDS = 110
SECTION_UNITS, QUOTE_UNITS = 115, 480  # SpotCheck shortens a note's section and quote to these

HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
TEXT_TARGETS = frozenset({"p", "li", "blockquote", "dt", "dd", *HEADINGS})
WHOLE_TARGETS = frozenset({"figure", "table", "pre"})
_BLOCKS = TEXT_TARGETS | WHOLE_TARGETS
# How a defined term looks in the copy; nothing else would tell a reader it is there.
TERM_STYLE = "text-decoration: underline dotted; text-underline-offset: 0.2em"
_INLINE = frozenset({"span", "dfn", "abbr", "em", "strong", "i", "b", "u", "s", "mark", "code", "kbd", "samp", "cite", "q",
                     "small", "var", "sub", "sup", "time", "a", "br", "wbr"})
_HOLDS_WORDS = _INLINE | {"p", "li", "blockquote", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "div", "figure",
                          "figcaption", "caption", "td", "th"}
_HOLDS_BLOCKS = frozenset({"table", "thead", "tbody", "tfoot", "tr", "ul", "ol", "dl"})
_SYNCED = {"data-sci-val", "data-sci-text"}
_DRAWN = WHOLE_TARGETS | {"svg", "img", "canvas", "video", "math"}

_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
# A typed number, without its unit ("25" in 25mg). Digits in a name that starts
# with a letter (CD8, BTC-7, miR-21-5p) are not quantities.
_NAME = re.compile(r"(?<!\w)[^\W\d_]\w*(?:[-‐–]\w+)*")
_NUMBER = re.compile(r"(?<![\w.])[-−+]?(?:\d+(?:,\d{3}(?!\d))*(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?%?")
_NOT_PLAIN = (
    (re.compile(r"<[A-Za-z/!?]"), "HTML markup"),
    (re.compile(r"`|\*\*|\]\("), "Markdown"),
    (re.compile(r"\b(?:data|javascript|file):\S", re.I), "a data:, javascript:, or file: URL"),
    (re.compile(r"\b(?:https?|ftp)://|\bwww\.", re.I), "a link"),
    (re.compile(r"\.(?:living|mycelium)/"), "a private project path"),
    (re.compile(r"(?<![\w/.])(?:/[\w.-]+/|~/|[A-Za-z]:\\)|\b[\w.-]+/[\w./-]*\."
                r"(?:json|[ct]sv|xlsx?|parquet|h5(?:ad)?|rds|pkl|py|r|rmd|ipynb|sh|smk|ya?ml|toml|md|txt|log|html?|pdf|"
                r"tex|svg|png|jpe?g|tiff?|gz|zip)\b", re.I), "a file path"),
    (re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"), "a control character"),
    (re.compile("[\u200b\u2060\ufeff]"), "an invisible character"),
)

# The reviewer shows the passage and the answer, never the question. An answer that opens by
# replying to the question ("They do not. ...") leaves its reader asking "who does not what?".
_REPLIES = re.compile(
    r"(?:yes|no(?!\. of\b)|both|neither|not (?:quite|really|exactly|necessarily|always)"
    r"|(?:it|they|this|that|these|those) (?:is|are|was|were|do|does|did|can|could|will|would|has|have)"
    r"(?: not|n['’]t)?|(?:it|they|this|that) can(?:not|['’]t))(?:\s*[.,;:!—–]|\s+-\s)", re.I)


class ReviewCopyError(Exception):
    """The input cannot be used as given; nothing was written."""

    status = 2


class Unavailable(ReviewCopyError):
    """SpotCheck or Node is missing. The normal report is unaffected."""

    status = 3


class Refused(ReviewCopyError):
    """A check failed."""

    status = 1


def _sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _encodable(value) -> bool:
    try:
        _canonical(value).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _squash(text: str) -> str:
    return " ".join(text.split())


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


@dataclass
class Report:
    path: Path
    source: str
    sha256: str
    builder: object
    nodes: list[Node]
    main: Node
    ids: dict[str, list[Node]]

    def offset(self, node: Node) -> int:
        return self.builder.line_starts[node.line - 1] + node.col - 1

    @functools.cached_property
    def ends(self) -> dict[int, int]:
        """Where each element with a closing tag of its own ends, by where it starts."""
        scan = _Scan(self.source)
        scan.feed(self.source)
        scan.close()
        return {scan.opened[id(n)]: scan.closed[id(n)] for n in scan.root.iter() if id(n) in scan.closed and id(n) in scan.opened}

    @functools.cached_property
    def opened(self) -> _Opened:
        return _Opened(self)


def parse_report(source: str, path: Path) -> Report:
    builder = structure._parse(source)
    nodes = list(builder.root.iter())
    ids: dict[str, list[Node]] = collections.defaultdict(list)
    for node in nodes:
        if node.attrs.get("id"):
            ids[node.attrs["id"]].append(node)
    mains = [n for n in ids.get("main", []) if n.tag == "main"]
    if len(mains) != 1:
        raise ReviewCopyError(f'{path}: expected exactly one <main id="main">; is this a Mycelium HTML report?')
    return Report(path, source, _sha(source), builder, nodes, mains[0], dict(ids))


def load_report(path: Path) -> Report:
    try:
        source = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReviewCopyError(f"{path}: cannot read as UTF-8: {exc}") from exc
    return parse_report(source, path)


def _ancestors(node: Node):
    while node.parent is not None:
        node = node.parent
        yield node


def _section(node: Node) -> str:
    """The id of the nearest enclosing section; part of a passage's identity."""
    return next((a.attrs["id"] for a in _ancestors(node) if a.tag in ("section", "main") and a.attrs.get("id")), "")


# What SpotCheck treats as invisible, where the block's own style says so.
_INVISIBLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none\b|(?:content-)?visibility\s*:\s*hidden\b"
    r"|opacity\s*:\s*(?:-[\d.]+|\+?(?:0+(?:\.0*)?|\.0+))%?\s*(?:!|;|$))", re.I)
_STRUCK = re.compile(r"(?:^|;)\s*text-decoration(?:-line)?\s*:[^;]*\bline-through\b", re.I)


def _hidden(node: Node) -> bool:
    a = node.attrs
    return ("hidden" in a or "inert" in a or a.get("aria-hidden") == "true" or "data-spotcheck-ignore" in a
            or a.get("contenteditable", "false") != "false"
            or _INVISIBLE.search(a.get("style", "")) is not None
            or node.tag in ("template", "noscript", "button", "script", "style"))


def target_problem(node: Node, report: Report) -> str | None:
    """Why SpotCheck would never show a guide placed on ``node``."""
    above = list(_ancestors(node))
    if report.main not in above:
        return "is outside <main>, which is all the reviewer covers"
    if node.tag not in _BLOCKS:
        hint = (" (use its <figure> or <table>)" if node.tag in ("figcaption", "caption", "td", "th") else
                ' (name a block inside it with "target")' if any(n.tag in _BLOCKS for n in node.iter()) else "")
        return f"is a <{node.tag}>, which cannot carry a guide{hint}"
    if any(_hidden(n) for n in [node, *above]):
        return "is hidden from the reviewer"
    if any("data-spotcheck-block" in n.attrs for n in [node, *above]):
        return "is inside a data-spotcheck-block, which takes over targeting"
    if node.tag in TEXT_TARGETS:
        outer = next((n for n in above if n.tag in WHOLE_TARGETS), None)
        if outer is not None:
            return f"sits inside a <{outer.tag}>, which takes the pointer; put the guide on the <{outer.tag}>"
        inner = next((n for n in node.iter() if n is not node and n.tag in _BLOCKS), None)
        if inner is not None:
            return (f"contains its own <{inner.tag}> (line {inner.line}); put the guide on the inner block "
                    "(or close the tag, if it was left open)")
    else:
        inner = next((n for n in node.iter() if n is not node and n.tag in WHOLE_TARGETS), None)
        if inner is not None:
            return f"contains a <{inner.tag}>, which takes the pointer; put the guide on the <{inner.tag}>"
    if node.tag in TEXT_TARGETS and not node.text(skip=_hidden).strip() and not any(
            n.tag == "img" and n.attrs.get("alt", "").strip() for n in node.iter()):
        return "has nothing to quote, so the reviewer passes over it"
    if _OURS & set(node.attrs):
        return "already has an explanation or key point in the report; prepared copies start from the plain report"
    return None


def passage_text(node: Node) -> str:
    return _squash(node.text())


def _is_struck(node: Node) -> bool:
    return node.tag in ("del", "s", "strike") or _STRUCK.search(node.attrs.get("style", "")) is not None


def passage_sha(node: Node) -> str:
    """What the reader sees at the target: its text and section, and how its
    figures and tables are drawn. The markup of prose does not count, unless it
    changes what the words say: 10<sup>5</sup>, struck-out or hidden words, or
    where a link goes."""
    drawn: list = []
    at = 0  # characters so far, so that marks on repeated words stay apart

    def marks(n: Node) -> list[str]:
        found = [n.tag] if n.tag in ("sup", "sub", "ins") else []
        return found + ["struck"] * _is_struck(n) + ["hidden"] * _hidden(n)

    def walk(n: Node, inside: bool) -> None:
        nonlocal at
        inside = inside or n.tag in _DRAWN
        if inside:
            style = [c for c in n.children if isinstance(c, str)] if n.tag == "style" else []
            drawn.append([n.tag, at, sorted((k, v) for k, v in n.attrs.items() if k != ATTRIBUTE), *style])
        if n.tag in ("script", "style", "template"):
            return  # not text
        if not inside:
            drawn.extend([mark, at, _squash(n.text())] for mark in marks(n))
            if n.tag == "a":
                drawn.append([n.tag, at, n.attrs.get("href", "")])
        for child in n.children:
            if isinstance(child, Node):
                walk(child, inside)
            else:
                at += len("".join(child.split()))

    walk(node, any(a.tag in _DRAWN for a in _ancestors(node)))
    struck = any(_is_struck(a) for a in _ancestors(node))
    return _sha(_canonical([node.tag, _section(node), passage_text(node), struck, drawn]))


def spelled_out(node: Node) -> str:
    """A passage for whoever checks a guide: its text, with what plain text would hide."""
    def walk(n: Node) -> str:
        if n.tag in ("script", "style", "template"):
            return ""
        text = "".join(c if isinstance(c, str) else walk(c) for c in n.children)
        if n.tag == "img" and n.attrs.get("alt", "").strip():
            text = f"[image: {n.attrs['alt']}]"
        if not text.strip():
            pass
        elif n.tag in ("sup", "sub"):
            text = "^_"[n.tag == "sub"] + (text if re.fullmatch(r"[-−]?\w+", text) else f"({text})")
        elif n.tag in ("ins", "math"):
            text = f"[{'inserted' if n.tag == 'ins' else 'formula'}: {text}]"
        text += f" [link: {n.attrs['href'][:200]}]" if n.tag == "a" and n.attrs.get("href") else ""
        for is_so, how in ((_is_struck(n), "struck out"), (_hidden(n), "hidden")):
            text = f"[{how}: {text.strip()}]" if is_so and text.strip() else text
        return text if n.tag in _INLINE and n.tag != "br" or n.tag in ("del", "ins", "strike", "img", "math") else f" {text} "

    text = _squash(walk(node))
    return f"[struck out: {text}]" if any(_is_struck(a) for a in _ancestors(node)) else text


# ---------------------------------------------------------------------------
# The manifest
# ---------------------------------------------------------------------------

# Only what a reader-facing statement could depend on: a rerun that merely
# moves a script line or a timestamp must not invalidate a guide.
_EVIDENCE = {
    "number": ("numbers", ("value", "unit", "precision", "display", "display_html", "label_canonical")),
    "figure": ("figures", ("sha256",)),
    "data": ("data", ("sha256",)),
    "term": ("terms", ("expansion", "plain_english", "overloaded_warning")),
    "worked": ("worked_examples", ("rows", "aggregate")),
}


class Evidence:
    def __init__(self, manifest: dict, report: Report, base: Path):
        self.report, self.base = report, base
        self.entries: dict[str, dict[str, dict]] = {}
        for kind, (section, _) in _EVIDENCE.items():
            found: dict[str, dict] = {}
            items = manifest.get(section)
            if items is not None and not isinstance(items, list):
                raise ReviewCopyError(f"manifest {section!r} is not a list")
            for entry in items or []:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                    if entry["id"] in found:
                        raise ReviewCopyError(f"manifest {section!r} has two entries named {entry['id']!r}")
                    found[entry["id"]] = entry
            self.entries[kind] = found

    def find(self, ref: str) -> tuple[str, str, object]:
        """``(kind, id, entry-or-node)`` for ``id``, ``kind:id``, or ``#element``."""
        if ref.startswith("#"):
            nodes = self.report.ids.get(ref[1:], [])
            if len(nodes) != 1:
                raise ReviewCopyError(f"evidence {ref!r} names {len(nodes)} elements of the report")
            return "passage", ref[1:], nodes[0]
        kind, sep, name = ref.partition(":")
        if sep and kind in self.entries:
            if name not in self.entries[kind]:
                raise ReviewCopyError(f"evidence {ref!r} is not in the manifest")
            return kind, name, self.entries[kind][name]
        hits = [k for k in self.entries if ref in self.entries[k]]
        if not hits:
            raise ReviewCopyError(f"evidence {ref!r} is not in the manifest")
        if len(hits) > 1:
            raise ReviewCopyError(f"evidence {ref!r} is ambiguous; write " + " or ".join(f"{k}:{ref}" for k in hits))
        return hits[0], ref, self.entries[hits[0]][ref]

    def sha(self, ref: str) -> str:
        kind, _, entry = self.find(ref)
        if kind == "passage":
            return passage_sha(entry)
        if kind in ("figure", "data"):  # the file itself, not only what the manifest says of it
            try:
                sync._checked_source(kind, entry["id"], entry, self.base)
            except (sync.SyncError, TypeError) as exc:
                raise ReviewCopyError(f"evidence {exc}") from exc
        keys = _EVIDENCE[kind][1]
        kept = {k: entry[k] for k in keys if entry.get(k) is not None}
        if not kept:
            raise ReviewCopyError(f"evidence {ref!r} has none of: {', '.join(keys)}")
        return _sha(_canonical(kept))

    def describe(self, ref: str) -> str:
        """All that the stamp covers and text can show, for whoever checks the guide against it."""
        kind, _, entry = self.find(ref)
        if kind == "passage":
            return spelled_out(entry)
        if kind == "number":
            shown, stored = display_value(entry), str(entry.get("value"))
            return f"{entry.get('label_canonical') or ref} = {shown}" + f" (stored value {stored})" * (shown != stored)
        if kind == "term":
            parts = [str(entry[k]) for k in ("expansion", "plain_english") if entry.get(k)]
            if entry.get("overloaded_warning"):
                parts.append(f"EASILY CONFUSED: {entry['overloaded_warning']}")
            return " | ".join(parts)
        if kind == "worked":
            return _canonical({k: entry[k] for k in ("label", "rows", "aggregate") if entry.get(k) is not None})
        return f"{kind} {entry.get('path') or entry.get('label') or entry['id']}"


_RAISED = str.maketrans("0123456789+-−=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻⁼⁽⁾ⁿⁱ")
_LOWERED = str.maketrans("0123456789+-−=()aehklmnopstx", "₀₁₂₃₄₅₆₇₈₉₊₋₋₌₍₎ₐₑₕₖₗₘₙₒₚₛₜₓ")


def _plain(node: Node, number: str) -> str:
    """Text with raised and lowered characters kept: 10<sup>5</sup> is not 105."""
    parts = [c if isinstance(c, str) else _plain(c, number) for c in node.children]
    text = "".join(parts)
    if node.tag == "math":
        raise ReviewCopyError(f"number {number!r} is a formula, which plain text cannot show")
    table = {"sup": _RAISED, "sub": _LOWERED}.get(node.tag)
    if table is None:
        return text
    if any(ord(c) not in table for c in text.strip()):
        raise ReviewCopyError(f"number {number!r} has <{node.tag}>{text}</{node.tag}>, which plain text cannot show")
    return text.strip().translate(table)


def display_value(entry: dict) -> str:
    """The number as the HTML report shows it, with its unit and precision."""
    if entry.get("unit") is None:
        if isinstance(entry.get("display_html"), str):
            return _squash(_plain(structure._parse(entry["display_html"]).root, entry["id"]))
        if re.search(r"[\\${}^~%]|--|``|''", str(entry.get("display") or "")):
            raise ReviewCopyError(f"number {entry['id']!r} has a TeX display but no display_html")
    try:
        text = format_value(entry.get("value"), unit=entry.get("unit"),
                            precision=1 if entry.get("precision") is None else entry["precision"],
                            display=entry.get("display"))
    except ValueError as exc:
        raise ReviewCopyError(f"number {entry['id']!r}: {exc}") from exc
    # A plain string without a display is the text itself; only the percent sign is TeX here.
    return entry["value"] if isinstance(entry.get("value"), str) and entry.get("display") is None else text.replace(r"\%", "%")


# ---------------------------------------------------------------------------
# Guides
# ---------------------------------------------------------------------------


@dataclass
class Guide:
    record: dict
    name: str
    node: Node | None = None
    place: "Place | None" = None  # the term, when the guide is about one
    answer: str = ""
    point: dict[str, str] = field(default_factory=dict)  # a key point's published fields, instead of an answer
    stamp: dict = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)  # wrong as written
    stale: list[str] = field(default_factory=list)     # fine, but not (re)checked
    warnings: list[str] = field(default_factory=list)


_RECORD_KEYS = {"target_id", "target", "term", "occurrence", "question", "answer", "evidence_ids", "term_ids", "literals", "checked"}
_POINT_KEYS = {"target_id", "target", "words", "occurrence", *POINT_FIELDS, "would_change", "evidence_ids", "term_ids",
               "literals", "checked"}


def load_guides(path: Path) -> dict:
    try:
        doc = load_json_strict_keys(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReviewCopyError(f"{path}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("guides"), list):
        raise ReviewCopyError(f'{path}: expected {{"version": 1, "guides": [...]}}')
    if not isinstance(doc.get("key_points", []), list):
        raise ReviewCopyError(f"{path}: key_points must be a list")
    if not all(isinstance(r, dict) for r in doc["guides"] + doc.get("key_points", [])):
        raise ReviewCopyError(f"{path}: every guide and key point must be an object")
    return doc


def _name(record: dict, index: int) -> str:
    target, name = record.get("target"), f"guide {index + 1}"
    if isinstance(record.get("target_id"), str):
        name = record["target_id"]
    elif isinstance(target, dict) and isinstance(target.get("starts_with"), str):
        name = f"{target.get('within')}: {target['starts_with']}"
    if "words" in record:
        name += f" [{record['words']}" + (f" #{record['occurrence']}]" if "occurrence" in record else "]")
    if "term" in record:
        name += f" [{record['term']}" + (f" #{record['occurrence']}]" if "occurrence" in record else "]")
    return name.encode("utf-8", "replace").decode("utf-8")


def find_target(record: dict, report: Report) -> Node:
    """The one block a record names, by element id or by section and opening words."""
    target_id, target = record.get("target_id"), record.get("target")
    if (target_id is None) == (target is None):
        raise ReviewCopyError("needs exactly one of target_id or target")
    if target_id is not None:
        nodes = report.ids.get(target_id, []) if isinstance(target_id, str) else []
        if len(nodes) != 1:
            raise ReviewCopyError(f"{len(nodes)} elements have the id {target_id!r}; a target must be unique")
        return nodes[0]
    if not (isinstance(target, dict) and set(target) == {"within", "starts_with"}
            and all(isinstance(v, str) and v.strip() for v in target.values())):
        raise ReviewCopyError('target must be {"within": "<section id>", "starts_with": "<opening words>"}')
    scopes = report.ids.get(target["within"], [])
    if len(scopes) != 1:
        raise ReviewCopyError(f"{len(scopes)} elements have the id {target['within']!r}")
    opening = _squash(target["starts_with"])
    def opens(n: Node) -> bool:  # a figure or table is also known by its caption
        captions = [c for c in n.iter() if c.tag in ("figcaption", "caption")] if n.tag in WHOLE_TARGETS else []
        return any(passage_text(x).startswith(opening) for x in (n, *captions))

    hits = [n for n in scopes[0].iter() if n.tag in _BLOCKS and opens(n)]
    hits = [n for n in hits if not target_problem(n, report)] or hits  # <li><p>: the one the reviewer uses
    if len(hits) != 1:
        raise ReviewCopyError(f"{len(hits)} blocks in #{target['within']} start with {opening!r}; it must match one")
    return hits[0]


@dataclass
class Place:
    """The words a definition goes on: ``source[start:end]``, always wrapped in a span."""
    start: int
    end: int
    at: int  # where the mention is in the passage's text
    mention: str


def _is_mark(node: Node) -> bool:
    """A span this script added; it carries nothing but the published fields and, for a term, the underline."""
    kept = {k: v for k, v in node.attrs.items() if k not in _OURS}
    return node.tag == "span" and len(kept) < len(node.attrs) and kept == ({"style": TERM_STYLE} if ATTRIBUTE in node.attrs else {})


def _tree(node: Node) -> list:
    """``node`` as a flat list of tags and text, without what this script adds."""
    out: list = []
    todo: list = [node]
    while todo:
        item = todo.pop()
        if isinstance(item, str):
            if out and isinstance(out[-1], str):
                out[-1] += item
            elif item:
                out.append(str(item))
        elif isinstance(item, tuple):
            out.append(item)
        else:
            if item is node or not _is_mark(item):
                out.append((item.tag, sorted((k, v) for k, v in item.attrs.items() if k not in _OURS)))
                todo.append(("/",))
            todo.extend(reversed(item.children))
    return out


class _Run(str):
    """Text as the page shows it, which knows where each character is in the source."""
    start: int
    reference: int  # the length of the character reference it came from, or 0

    def span(self, i: int) -> tuple[int, int]:
        return (self.start, self.start + self.reference) if self.reference else (self.start + i, self.start + i + 1)


class _Scan(structure._Builder):
    """The structure checker's parser, keeping source positions of text and elements."""

    def __init__(self, source: str):
        super().__init__(source)
        self.convert_charrefs = False
        self.opened: dict[int, int] = {}
        self.closed: dict[int, int] = {}

    def _run(self, text: str, reference: int = 0) -> None:
        run = _Run(text)
        run.start, run.reference = self._offset(), reference
        super().handle_data(run)

    def handle_data(self, data):
        self._run(data)

    def _reference(self, raw: str) -> None:
        raw += ";" * self.source.startswith(";", self._offset() + len(raw))
        text = html.unescape(raw)
        self._run(text, 0 if text == raw else len(raw))  # "R&D." is not a reference

    def handle_entityref(self, name):
        self._reference(f"&{name}")

    def handle_charref(self, name):
        self._reference(f"&#{name}")

    def handle_starttag(self, tag, attrs):
        parent = self.stack[-1]
        super().handle_starttag(tag, attrs)
        self.opened[id(parent.children[-1])] = self._offset()

    def handle_startendtag(self, tag, attrs):
        parent = self.stack[-1]
        super().handle_startendtag(tag, attrs)
        self.opened[id(parent.children[-1])] = self._offset()

    def handle_endtag(self, tag):
        node = next((n for n in reversed(self.stack[1:]) if n.tag == tag), None)
        if node is not None:
            self.closed[id(node)] = self.source.find(">", self._offset()) + 1
        super().handle_endtag(tag)


def _extent(node: Node, report: Report) -> str:
    """The block's own source, checked by parsing it again on its own."""
    start = report.offset(node)
    source = report.source[start:report.ends.get(start, start)]
    piece = structure._parse(source).root.children
    if len(piece) != 1 or not isinstance(piece[0], Node) or _tree(piece[0]) != _tree(node):
        raise ReviewCopyError(f"the block (line {node.line}) has no closing tag of its own")
    return source


def _off_limits(node: Node) -> bool:
    """Text the page draws or hides cannot be marked."""
    return _hidden(node) or node.tag in ("svg", "math", "canvas")


def _off_limits_to_terms(node: Node) -> bool:
    """Nor can a link the page fills in be a term, though a longer passage may include one."""
    return _off_limits(node) or "xref" in node.classes()


_GAP = "\ufffc"  # stands for an element that is off limits, so no term matches across it


def _visible(block: Node, skip) -> list[tuple]:
    """Each character a reader sees in ``block``: (character, start, end, the element it is in)."""
    out: list[tuple] = []

    def walk(node: Node) -> None:
        for child in node.children:
            if isinstance(child, _Run):
                out.extend((char, *child.span(i), node) for i, char in enumerate(child))
            elif child.tag in ("script", "style", "template"):
                continue
            elif skip(child):
                out.append((_GAP, None, None, node))
            else:
                space = [(" ", None, None, node)] if child.tag in structure._BLOCK else []
                out.extend(space)
                walk(child)
                out.extend(space)

    walk(block)
    return out


def _joined(left: str, right: str) -> bool:
    """Whether two neighboring characters belong to one word."""
    # Chinese, Japanese and Thai do not put spaces between words.
    return all(c and (c == "_" or c.isalnum() or unicodedata.combining(c)) and not re.match("[\u0e00-\u0eff\u3040-\u9fff\uf900-\ufaff]", c)
               for c in (left, right))


def _mentions(term: str, visible: list[tuple]) -> tuple[str, list[int], list[int]]:
    """The passage's text, the character each position came from, and where the term is a whole word."""
    text, index = [], []

    def cited(at: int) -> bool:
        """Whether the character is a citation number: raised, and a link."""
        above = [n.tag for n in (lambda n: [n, *_ancestors(n)])(visible[index[at]][3])] if 0 <= at < len(index) else []
        return "sup" in above and "a" in above

    for i, (char, *_) in enumerate(visible):
        if not char.isspace():
            text.append(char)
        elif text and text[-1] != " ":
            text.append(" ")
        else:
            continue
        index.append(i)
    seen, found = "".join(text), []
    for m in re.finditer(f"(?={re.escape(term)})", seen):
        at, end = m.start(), m.start() + len(term)
        if (_joined(seen[max(at - 1, 0):at], term[0]) and cited(at - 1) == cited(at)) or (
                _joined(term[-1], seen[end:end + 1]) and cited(end - 1) == cited(end)):
            continue
        if (term[0].isdigit() and re.search(r"\d[.,]$", seen[max(at - 2, 0):at])) or (
                term[-1].isdigit() and re.match(r"[.,]\d", seen[end:end + 2])):
            continue  # part of a longer number
        if not found or at >= found[-1] + len(term):
            found.append(at)
    return seen, index, found


def _range(first: int, last: int, visible: list[tuple], block: Node, scan: _Scan, skip) -> tuple[int, int] | None:
    """The source holding exactly ``visible[first:last + 1]``, if a span can go around it."""
    def chain(node: Node) -> list[Node]:
        return list(itertools.takewhile(lambda n: n is not block, [node, *_ancestors(node)])) + [block]

    holders = [node for _, start, _, node in visible[first:last + 1] if start is not None]
    shared = [n for n in chain(holders[0]) if all(n in chain(h) for h in {id(h): h for h in holders}.values())]
    # The page rewrites a cross-reference, and a synced value has to stay as the manifest wrote it: go around all of it.
    synced = [i for i, n in enumerate(shared) if _SYNCED & set(n.attrs) or "xref" in n.classes()]
    if synced and shared[synced[-1]] is block:
        return None
    shared = shared[synced[-1] + 1 if synced else 0:]
    holder = shared[0]

    def under(node: Node) -> Node | None:
        """The child of ``holder`` that contains ``node``; None when the text is directly in ``holder``."""
        return next((n for n in chain(node) if n.parent is holder and n is not block), None)

    _, start, _, head = visible[first]
    _, _, end, tail = visible[last]
    if under(head) is not None:
        start = scan.opened[id(under(head))]
    if under(tail) is not None:
        end = scan.closed.get(id(under(tail)))
    if start is None or end is None or holder.tag not in _HOLDS_WORDS or any(
            n.tag not in _HOLDS_WORDS | _HOLDS_BLOCKS for n in shared):
        return None
    for i, (char, s, e, _) in enumerate(visible):
        if s is not None and s < end and e > start and (not first <= i <= last and not char.isspace() or s < start or e > end):
            return None
    if any(n.tag == "a" and id(n) not in scan.closed for n in block.iter()):
        return None  # an open link runs on in a browser, past where this parser ends it
    for node in holder.iter():
        if node is not holder and start <= scan.opened[id(node)] < end and (
                node.tag not in _INLINE or _OURS & set(node.attrs) or skip(node)
                or (node.tag == "a" and any(n.tag == "a" for n in _ancestors(node)))  # browsers pull nested links apart
                or (node.tag not in structure.VOID and scan.closed.get(id(node), end + 1) > end)):
            return None
    return start, end


def find_term(record: dict, node: Node, report: Report, key: str = "term") -> Place | None:
    """The one mention in the block of the words that a definition or a key point goes on.

    Mentions are counted and located in the same text, the characters a reader
    sees, each of which knows its place in the source.
    """
    if key not in record:
        if "occurrence" in record:
            raise ReviewCopyError(f"occurrence needs {'a term' if key == 'term' else key}")
        return None
    term, nth = record[key], record.get("occurrence", 1)
    skip = _off_limits_to_terms if key == "term" else _off_limits
    if not isinstance(term, str) or not term.strip() or not _encodable(term):
        raise ReviewCopyError(f"{key} must be the words to {'define' if key == 'term' else 'mark'}, as the passage writes them")
    if type(nth) is not int or nth < 1:
        raise ReviewCopyError("occurrence must be 1 for the first mention, 2 for the second, and so on")
    term = _squash(term)
    offset, source = report.offset(node), _extent(node, report)
    scan = _Scan(source)
    scan.feed(source)
    scan.close()
    block = scan.root.children[0]
    if _tree(block) != _tree(node):
        raise ReviewCopyError(f"the block (line {node.line}) is written in a way that cannot be marked safely")
    visible = _visible(block, skip)
    seen, index, found = _mentions(term, visible)
    if not found:
        if term in seen:
            raise ReviewCopyError(f"the block has 0 mentions of {term!r} by itself, only inside a longer word or number "
                                  "(a raised or lowered character counts as part of the word, so include it)")
        if _mentions(term, _visible(block, lambda n: False))[2]:
            raise ReviewCopyError(f"{term!r} is there only as other markup (a link the page fills in, a button, a formula, or a drawing)")
    if nth > len(found) or ("occurrence" not in record and len(found) != 1):
        raise ReviewCopyError(f"the block has {len(found)} mention{'' if len(found) == 1 else 's'} of {term!r}; "
                              "copy its words exactly, and use occurrence to choose among several")
    at = found[nth - 1]
    first, last = index[at], index[at + len(term) - 1]
    if any(_OURS & set(n.attrs) for n in [visible[first][3], *_ancestors(visible[first][3])] if n is not block):
        raise ReviewCopyError(f"{term!r} already has an explanation in the report")
    place = _range(first, last, visible, block, scan, skip)
    if place is None:
        raise ReviewCopyError(f"this mention of {term!r} is only part of a synced value or link, or is broken up by other markup; "
                              "choose a mention that is not")
    start, end = place
    trial = structure._parse(source[:start] + _wrap({ATTRIBUTE: "x"}, source[start:end]) + source[end:]).root.children
    marks = [n for n in trial[0].iter() if n.attrs.get(ATTRIBUTE) == "x"] if len(trial) == 1 else []
    if len(marks) != 1 or passage_text(marks[0]) != term or _tree(trial[0]) != _tree(node):
        raise ReviewCopyError(f"{term!r} is broken up by other markup")
    start, end = start + offset, end + offset
    if any({"data-sci-table", "data-sci-worked"} & set(n.attrs) for n in node.iter()):
        for r in sync.regions(report.source):
            if r.content_start is not None and r.content_start <= start < r.content_end:
                raise ReviewCopyError(f"{term!r} is in rows generated from the data; use the caption or the prose")
    return Place(start, end, at, f"{term} (mention {nth} of {len(found)})")


def _attributes(published: dict[str, str]) -> str:
    return "".join(f' {name}="{html.escape(text, quote=True)}"' for name, text in published.items())


def _wrap(published: dict[str, str], words: str) -> str:
    style = f' style="{TERM_STYLE}"' if ATTRIBUTE in published else ""
    return f"<span{_attributes(published)}{style}>{words}</span>"


def _strings(record: dict, key: str) -> list[str]:
    value = record.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ReviewCopyError(f"{key} must be a list of ids")
    return value


def render(record: dict, fields: dict[str, int], evidence: Evidence, refs: list[str]) -> dict[str, str]:
    """The plain text a reader gets for each field, with each {{number id}} filled in.

    ``fields`` maps each field to the longest text SpotCheck shows.
    """
    literals = record.get("literals", {})
    if not isinstance(literals, dict) or not all(isinstance(v, str) and v.strip() for v in literals.values()):
        raise ReviewCopyError('literals must map each typed number to a reason, e.g. {"3": "invented example"}')
    cited = {evidence.find(r)[:2] for r in refs}

    def fill(match: re.Match) -> str:
        kind, name, entry = evidence.find(match.group(1))
        if kind != "number":
            raise ReviewCopyError(f"{match.group(0)} is a {kind}, not a number")
        if (kind, name) not in cited:
            raise ReviewCopyError(f"{match.group(0)} is used but not listed in evidence_ids")
        return display_value(entry)

    typed: set[str] = set()
    out = {}
    for key, limit in fields.items():
        raw = record.get(key)
        if not isinstance(raw, str) or not raw.strip():
            raise ReviewCopyError(f"{key} is empty")
        if not _encodable(raw):
            raise ReviewCopyError(f"{key} is not valid text (half of an emoji?)")
        typed.update(_NUMBER.findall(_NAME.sub(" ", _PLACEHOLDER.sub(" ", raw))))
        # One paragraph: the reviewer shows line breaks literally.
        text = _squash(_PLACEHOLDER.sub(fill, raw))
        if "{{" in text or "}}" in text:
            raise ReviewCopyError(f"{key} has an unfinished {{{{placeholder}}}}")
        for rule, what in _NOT_PLAIN:
            if rule.search(raw) or rule.search(text):
                raise ReviewCopyError(f"{key} contains {what}; guides are published as plain text")
        units = len(text.encode("utf-16-le")) // 2
        if units > limit:
            raise ReviewCopyError(f"{key} is {units} characters; the reviewer allows {limit}")
        out[key] = text
    loose = sorted(typed - set(literals))
    if loose:
        raise ReviewCopyError(
            f"typed number(s) {'; '.join(loose)}: write {{{{number id}}}} for a result, or list an invented or "
            "derived number in literals with the reason")
    unused = sorted(set(literals) - typed)
    if unused:
        raise ReviewCopyError(f"literals lists {'; '.join(unused)}, which the text does not use")
    return out


def render_answer(record: dict, evidence: Evidence, refs: list[str]) -> str:
    text = render(record, {"answer": MAX_UNITS}, evidence, refs)["answer"]
    reply = _REPLIES.match(text)
    if reply:
        raise ReviewCopyError(f'answer opens with "{reply.group(0)}", a reply to the question, which the reviewer '
                              "does not show; say what it is about")
    return text


def render_point(record: dict, evidence: Evidence, refs: list[str]) -> dict[str, str]:
    if not isinstance(record.get("would_change"), str) or not record["would_change"].strip():
        raise ReviewCopyError("would_change is empty: say what two reasonable answers would each lead to (it is not published)")
    shown = [k for k in POINT_FIELDS if k in record or k in ("title", "summary")]
    text = render(record, {k: POINT_UNITS[k] for k in shown}, evidence, refs)
    if text.get("audience", "").casefold() == "general":
        raise ReviewCopyError("General is the reviewer's name for points without an audience; leave audience out")
    return text


def _check_apart(node: Node, place: Place | None, is_point: bool, other: Guide) -> None:
    """Refuse two marks that cannot both be shown, or cannot both be written."""
    if is_point and other.point:
        related = node is other.node or node in _ancestors(other.node) or other.node in _ancestors(node)
        if node is other.node and place and other.place:
            related = place.start < other.place.end and other.place.start < place.end
        if related:
            raise ReviewCopyError(f"a key point inside, or on the same passage as, {other.name!r} is never shown; choose "
                                  "another passage, or make a separate copy for the other reader")
    elif place is None and other.place is None:
        if node is other.node and is_point == bool(other.point):
            raise ReviewCopyError(f"same block as {other.name!r}; merge the two answers")
    elif place and other.place:
        a, b = (place.start, place.end), (other.place.start, other.place.end)
        nested = a[0] <= b[0] and b[1] <= a[1] or b[0] <= a[0] and a[1] <= b[1]
        if (a == b and is_point == bool(other.point)) or (a[0] < b[1] and b[0] < a[1] and not nested):
            raise ReviewCopyError(f"overlaps the words of {other.name!r}")


def review_guides(doc: dict, report: Report, manifest: dict, base: Path | None = None) -> list[Guide]:
    """Every record, with what is wrong with it and whether its stamp is current.

    ``base`` resolves the manifest's figure and data paths, as in the sync tool.
    """
    evidence = Evidence(manifest, report, base or report.path.parent)
    guides: list[Guide] = []
    records = [(r, i, False) for i, r in enumerate(doc["guides"])]
    records += [(r, i, True) for i, r in enumerate(doc.get("key_points", []))]
    marked = next((n for n in report.nodes if _OURS & set(n.attrs)), None)
    for record, index, is_point in records:
        guide = Guide(record, "key point " * is_point + _name(record, index))
        guides.append(guide)
        try:
            if not _encodable(record):
                raise ReviewCopyError("is not valid text (half of an emoji?)")
            if is_point and index >= LISTED_POINTS:
                raise ReviewCopyError(f"the reviewer lists {LISTED_POINTS} key points at most")
            unknown = set(record) - (_POINT_KEYS if is_point else _RECORD_KEYS)
            if unknown:
                raise ReviewCopyError(f"unknown field(s): {', '.join(sorted(unknown))}")
            if not is_point and (not isinstance(record.get("question"), str) or not record["question"].strip()):
                raise ReviewCopyError("question is empty: name what a reader would stop to ask")
            node = find_target(record, report)
            problem = target_problem(node, report)
            if problem:
                raise ReviewCopyError(f"the target (line {node.line}) {problem}")
            if marked:
                raise ReviewCopyError(f"the report already has an explanation or key point (line {marked.line}); prepared "
                                      "copies start from the plain report")
            place = find_term(record, node, report, "words" if is_point else "term")
            terms = [f"term:{t}" for t in _strings(record, "term_ids")]
            refs = _strings(record, "evidence_ids") + terms
            if is_point:
                guide.point = render_point(record, evidence, refs)
            else:
                guide.answer = render_answer(record, evidence, refs)
            for other in guides:
                if other.node is not None:
                    _check_apart(node, place, bool(guide.point), other)
            guide.node, guide.place = node, place
            guide.stamp = {
                "passage": passage_sha(node) if place is None else _sha(_canonical([passage_sha(node), place.mention, place.at])),
                "answer": _sha(_canonical(guide.point) if is_point else guide.answer),
                "evidence": {r: evidence.sha(r) for r in refs},
            }
        except ReviewCopyError as exc:
            guide.problems.append(str(exc))
            continue
        if not refs:
            guide.warnings.append("cites no evidence beyond the passage itself")
        if "audience" in guide.point:
            same = next((g.point["audience"] for g in guides if g is not guide and "audience" in g.point
                         and g.point["audience"].casefold() == guide.point["audience"].casefold()
                         and g.point["audience"] != guide.point["audience"]), None)
            if same:
                guide.problems.append(f"write the audience exactly as the other point does: {same!r}")
                continue
        if len(guide.answer.split()) > LONG_WORDS:
            guide.warnings.append(f"{len(guide.answer.split())} words; 35–80 is usual")
        if (guide.answer or guide.point["summary"]).casefold() in passage_text(node).casefold():
            guide.warnings.append("only repeats the passage")
        checked = record.get("checked")
        if not isinstance(checked, dict):
            guide.stale.append("not checked yet")
            continue
        if checked.get("passage") != guide.stamp["passage"]:
            guide.stale.append("the passage changed since the guide was checked")
        if checked.get("answer") != guide.stamp["answer"]:
            guide.stale.append("the answer changed since it was checked")
        old = checked.get("evidence")
        old = old if isinstance(old, dict) else {}
        changed = sorted(r for r in set(old) | set(guide.stamp["evidence"])
                         if old.get(r) != guide.stamp["evidence"].get(r))
        if changed:
            guide.stale.append(f"evidence changed since the guide was checked: {', '.join(changed)}")
    return guides


def views(guides: list[Guide]) -> dict[str, int]:
    """How many key points each reader steps through: the shared ones plus their own."""
    points = [g.point.get("audience", "") for g in guides if g.point]
    shared = points.count("")
    return {**({"General": shared} if shared else {}), **{a: shared + points.count(a) for a in dict.fromkeys(points) if a}}


def coverage(report: Report, guides: list[Guide]) -> dict[str, dict[str, int]]:
    """Explained and explainable blocks in each top-level section."""
    placed = {id(g.node) for g in guides if g.node is not None and g.place is None and not g.point}
    defined = collections.Counter(id(g.node) for g in guides if g.place is not None and not g.point)
    sections: dict[str, dict[str, int]] = {}
    for node in report.main.iter():
        if node.tag not in _BLOCKS or node.tag in HEADINGS or target_problem(node, report):
            continue
        chain = [node, *_ancestors(node)]
        below_main = chain[: chain.index(report.main)]
        top = next((n.attrs["id"] for n in reversed(below_main) if n.tag == "section" and n.attrs.get("id")), None)
        if top is None:  # the footer
            continue
        row = sections.setdefault(top, {"guides": 0, "blocks": 0, "terms": 0})
        row["blocks"] += 1
        row["guides"] += id(node) in placed
        row["terms"] += defined[id(node)]
    return sections


def print_guides(guides: list[Guide]) -> None:
    for g in guides:
        for kind, items in (("error", g.problems), ("stale", g.stale), ("warning", g.warnings)):
            for item in items:
                print(f"{g.name}: {kind}: {item}")
    print_crowded(guides)


def print_crowded(guides: list[Guide]) -> None:
    for reader, count in views(guides).items():
        if count > MAX_POINTS:
            print(f"warning: {count} key points for {reader}; keep the {MAX_POINTS} or fewer whose answers change the most")


# ---------------------------------------------------------------------------
# SpotCheck
# ---------------------------------------------------------------------------


@dataclass
class Package:
    folder: Path
    version: str
    numbers: tuple[int, ...]
    embed_sha256: str


def _from_tarball(path: Path, scratch: Path) -> Path:
    """Copy out only the three files the embedder needs; nothing is installed."""
    folder = scratch / "spotcheck"
    try:
        with tarfile.open(path, "r:gz") as tar:
            for name in PACKAGE_FILES:
                member = tar.getmember(f"package/{name}")
                if not member.isfile():
                    raise KeyError(f"{name} is not a regular file")
                target = folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
    except (tarfile.TarError, OSError, EOFError, KeyError) as exc:
        raise Unavailable(f"{path}: not a usable SpotCheck package: {exc}") from exc
    return folder


def find_package(explicit: str | None, scratch: Path) -> Package:
    configured = explicit or os.environ.get(ENV_VAR)
    if not configured:
        raise Unavailable(
            f"the review copy was requested, but no SpotCheck package is configured. Pass --spotcheck PATH or set "
            f"{ENV_VAR} to the private package (.tgz, installed folder, or built checkout)")
    path = Path(configured).expanduser().absolute()  # node runs in another folder
    if path.is_file():
        folder = _from_tarball(path, scratch)
    elif (path / "packages/web/package.json").is_file():
        folder = path / "packages/web"
    else:
        folder = path
    missing = [n for n in PACKAGE_FILES if not (folder / n).is_file()]
    if missing:
        hint = " (build the checkout first: npm ci && npm run build)" if "package.json" not in missing else ""
        raise Unavailable(f"{path}: not a usable SpotCheck package; missing {', '.join(missing)}{hint}")
    try:
        meta = json.loads((folder / "package.json").read_text(encoding="utf-8"))
        name, version = meta["name"], meta["version"]
        numbers = tuple(int(p) for p in re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version).groups())
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Unavailable(f"{path}: package.json has no usable name and version") from exc
    if name != PACKAGE_NAME:
        raise Unavailable(f"{path}: expected {PACKAGE_NAME}, found {name!r}")
    if numbers < MIN_VERSION:
        raise Unavailable(f"{path}: SpotCheck {version} is too old; prepared explanations need "
                          + ".".join(map(str, MIN_VERSION)))
    return Package(folder, version, numbers, _sha((folder / "dist/embed.js").read_bytes()))


def embed(staged: str, package: Package, scratch: Path) -> str:
    """Run SpotCheck's own embedder, then prove that it only added its script."""
    node = shutil.which("node")
    if node is None:
        raise Unavailable(f"the review copy needs Node {MIN_NODE} or later, and node is not on PATH")
    try:
        said = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=EMBED_TIMEOUT_S).stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unavailable(f"{node} does not run: {exc}") from exc
    version = re.match(r"v(\d+)\.", said)
    if not version or int(version[1]) < MIN_NODE:
        raise Unavailable(f"the review copy needs Node {MIN_NODE} or later; {node} says {said.strip()!r}")
    source, output = scratch / "staged.html", scratch / "embedded.html"
    source.write_bytes(staged.encode("utf-8"))
    try:
        run = subprocess.run([node, str(package.folder / "bin/spotcheck-embed.mjs"), str(source), str(output)],
                             cwd=scratch, capture_output=True, text=True, timeout=EMBED_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"SpotCheck did not finish: {exc}") from exc
    if run.returncode != 0 or not output.is_file():
        raise Refused(f"SpotCheck refused the report: {(run.stderr or run.stdout).strip() or run.returncode}")
    result = output.read_bytes().decode("utf-8")
    start = result.find(f"\n<script {EMBED_MARKER}=")
    close = "</script>\n"
    end = result.find(close, start) + len(close)
    if start < 0 or end < len(close) or result[:start] + result[end:] != staged:
        raise Refused("SpotCheck changed more than its own script; the copy was not written")
    return result


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def _published(g: Guide) -> dict[str, str]:
    return {POINT_FIELDS[k]: v for k, v in g.point.items()} if g.point else {ATTRIBUTE: g.answer}


def insert_guides(report: Report, guides: list[Guide]) -> str:
    """The report with each guide's attributes added, on a block or some words, and nothing else changed."""
    edits, expected = [], []
    blocks: dict[int, tuple[Node, dict[str, str]]] = {}
    for g in guides:
        if g.place is None:
            blocks.setdefault(id(g.node), (g.node, {}))[1].update(_published(g))
    for node, published in blocks.values():
        at = report.offset(node) + 1 + len(node.tag)
        if report.source[at - len(node.tag) - 1:at].lower() != f"<{node.tag}":
            raise ReviewCopyError(f"line {node.line}: could not locate the start tag")
        edits.append(sync.Edit(at, at, _attributes(published)))
        expected.append((report.offset(node), 0, 0, passage_text(node), published))
    # Spans can touch or nest. At each point, close the inner ones first, then open the outer ones first;
    # on the same words, a key point goes around a definition.
    spans = sorted((g.place.start, -g.place.end, not g.point, i) for i, g in enumerate(guides) if g.place)
    for start, end, inner, i in spans:
        words = structure._parse(report.source[start:-end]).root
        expected.append((start, end, inner, passage_text(words), _published(guides[i])))
    for at in sorted({x for start, end, *_ in spans for x in (start, -end)}):
        closing = sum(-end == at for _, end, *_ in spans)
        opening = [_wrap(_published(guides[i]), "").removesuffix("</span>") for start, *_, i in spans if start == at]
        edits.append(sync.Edit(at, at, "</span>" * closing + "".join(opening)))
    staged = sync.apply(report.source, edits)
    # Read it back rather than trusting the splice.
    again = parse_report(staged, report.path)
    found = [(passage_text(n), {k: v for k, v in n.attrs.items() if k in _OURS}) for n in again.nodes if _OURS & set(n.attrs)]
    if found != [(text, published) for *_, text, published in sorted(expected, key=lambda e: e[:3])] or (
            _tree(again.builder.root) != _tree(report.builder.root)):
        raise ReviewCopyError("the prepared copy does not read back as written")
    return staged


def gate(source: str, report: Report, manifest: dict, base: Path, repo_root: Path, numbers: list[dict]) -> dict:
    """The structure and sync gates, on text that stands where the report stands."""
    source = source.replace("\r\n", "\n").replace("\r", "\n")  # as the sync tool reads the file
    findings = structure.check_source(source, str(report.path), template=structure.find_template(report.path))
    listed = [(f.code, f.severity, f.message) for f in findings]
    listed += [(n["code"], n["severity"], f"number {n.get('id')!r}: {n['message']}") for n in numbers]
    try:
        edits = sync.plan(source, manifest, base, repo_root, numbers=numbers)
        if sync.apply(source, edits) != source:
            listed.append(("sync", "error", "figures, data, or tables are out of date"))
    except sync.SyncError as exc:
        listed.append(("sync", "error", str(exc)))
    return {
        "errors": [f"[{c}] {m}" for c, s, m in listed if s == "error"],
        "warnings": [f"[{c}] {m}" for c, s, m in listed if s != "error"],
    }


def lint(path: Path, manifest: Path) -> dict | None:
    """scitexlintr's findings by rule, or None when it is not installed."""
    tool = shutil.which("scitexlintr")
    if tool is None:
        return None
    try:
        run = subprocess.run([tool, str(path), f"--manifest={manifest.resolve()}", "--fail-on=error"],
                             capture_output=True, text=True, timeout=EMBED_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"passed": False, "rules": {f"did not finish: {exc}": 1}}
    rules = collections.Counter(re.findall(r":\d+:\d+: \[([\w-]+)\]", run.stdout + run.stderr))
    return {"passed": run.returncode == 0, "rules": dict(sorted(rules.items()))}


def default_output(report: Path) -> Path:
    return report.with_name(f"{report.stem}-spotcheck{report.suffix}")


def log_path(output: Path) -> Path:
    return output.with_name(f".{output.stem}.log.json")


def read_log(path: Path) -> dict:
    """``{"file", "sha256"}`` of the report a build log is about."""
    try:
        about = load_json_strict_keys(path.read_text(encoding="utf-8"))["report"]
        return {"file": str(about["file"]), "sha256": str(about["sha256"])}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReviewCopyError(f"{path}: not a review copy log: {exc}") from exc


def check_log(log: Path, inputs: list[Path]) -> None:
    if not os.path.lexists(log):
        return
    if log.is_symlink() or not log.is_file() or any(same_file(log, p) is not False for p in inputs):
        raise ReviewCopyError(f"{log}: the build log goes here; refusing to write over this path")
    read_log(log)


def check_output(output: Path, report: Path, replace: bool) -> None:
    if output.suffix.lower() not in (".html", ".htm"):
        raise ReviewCopyError(f"{output}: the review copy must be an .html file")
    if not output.parent.is_dir():
        raise ReviewCopyError(f"{output.parent}: no such folder")
    if not os.path.lexists(output):
        return
    if output.is_symlink() or not output.is_file() or same_file(output, report) is not False:
        raise ReviewCopyError(f"{output}: refusing to write over this path")
    if not replace:
        raise ReviewCopyError(f"{output} exists; pass --replace to rebuild it, or choose another --output")
    if f"<script {EMBED_MARKER}=" not in output.read_text(encoding="utf-8", errors="replace"):
        raise ReviewCopyError(f"{output} is not a SpotCheck review copy; refusing to replace it")


def _new_items(after: list[str], before: list[str]) -> list[str]:
    return list((collections.Counter(after) - collections.Counter(before)).elements())


def build(args) -> int:
    report, manifest, doc = load_inputs(args)
    output = Path(args.output) if args.output else default_output(report.path)
    check_output(output, report.path, args.replace)
    replacing = os.path.lexists(output)
    check_log(log_path(output), [report.path, args.manifest_path, Path(args.guides)])
    if any(n.tag == "meta" and (n.attrs.get("http-equiv") or "").strip().lower() == "content-security-policy"
           for n in report.nodes):
        raise Refused("the report sets a content security policy, so no reviewer can be embedded. Keep the policy "
                      "and review the original with the SpotCheck Chrome extension")
    guides = review_guides(doc, report, manifest, args.base)
    print_guides(guides)
    if any(g.problems for g in guides):
        raise Refused("fix the guides above; nothing was written")
    omitted = [g for g in guides if g.stale]
    if omitted and not args.omit_stale:
        raise Refused(f"{len(omitted)} guide(s) are not checked against this report: review and stamp them, or pass "
                      "--omit-stale to leave them out; nothing was written")
    used = [g for g in guides if not g.stale]
    points = [g for g in used if g.point]
    if not used:
        raise Refused("no usable guides; nothing was written")

    repo_root = resolve_repo_root(args.manifest_path.parent, Path(args.repo_root) if args.repo_root else None)
    numbers = sync.number_findings(manifest, repo_root)
    before = gate(report.source, report, manifest, args.base, repo_root, numbers)
    if before["errors"]:
        raise Refused("finish the normal report first; it does not pass its own gates:\n  "
                      + "\n  ".join(before["errors"]))
    with tempfile.TemporaryDirectory(prefix="mycelium-review-copy-") as tmp:
        scratch = Path(tmp)
        package = find_package(args.spotcheck, scratch)
        for needed, what, is_used in ((POINT_VERSION, "key points", any(g.point for g in used)),
                                      (TERM_VERSION, "definitions of single terms", any(g.place for g in used))):
            if is_used and package.numbers < needed:
                raise Unavailable(f"SpotCheck {package.version} does not show {what}; they need {'.'.join(map(str, needed))}")
        result = embed(insert_guides(report, used), package, scratch)
        after = gate(result, report, manifest, args.base, repo_root, numbers)
        new = _new_items(after["errors"], before["errors"])
        if new:
            raise Refused("the review copy fails gates the report passes:\n  " + "\n  ".join(new))
        lint_before = lint(report.path, args.manifest_path)
        if lint_before and not lint_before["passed"]:
            raise Refused(f"finish the normal report first; it does not pass scitexlintr: {lint_before['rules']}")
        lint_after = lint(scratch / "embedded.html", args.manifest_path) if lint_before else None
    if lint_after and not lint_after["passed"]:
        raise Refused(f"the review copy fails scitexlintr, which the report passes: {lint_after['rules']}")
    if _sha(report.path.read_bytes()) != report.sha256:
        raise Refused("the report changed while its copy was being built; nothing was written")

    log = {
        "version": 1,
        "report": {"file": report.path.name, "sha256": report.sha256},
        "review_copy": {"file": output.name, "sha256": _sha(result)},
        "spotcheck": {"version": package.version, "embed_sha256": package.embed_sha256},
        "guides": {"used": len(used) - len(points), "terms": sum(1 for g in used if g.place and not g.point),
                   "sections": coverage(report, used), "omitted": [{"target": g.name, "why": g.stale} for g in omitted]},
        "key_points": {"used": len(points), "views": views(used)},
        "gates": {"report": before, "review_copy": after,
                  "new_warnings": _new_items(after["warnings"], before["warnings"]),
                  "scitexlintr": {"report": lint_before, "review_copy": lint_after} if lint_before else "not installed"},
    }
    earlier = output.read_bytes().decode("utf-8") if replacing else None
    if earlier is not None:
        atomic_write_text(output, result, root=output.parent)
    else:
        try:
            with open(output, "xb") as handle:
                handle.write(result.encode("utf-8"))
        except FileExistsError:
            raise ReviewCopyError(f"{output} appeared while the copy was being built; it was left alone") from None
        except OSError:
            output.unlink(missing_ok=True)
            raise
    try:
        atomic_write_text(log_path(output), json.dumps(log, indent=2, ensure_ascii=False) + "\n", root=output.parent)
    except (LockError, OSError):  # a copy without its log would look finished
        if earlier is None:
            output.unlink(missing_ok=True)
        else:
            atomic_write_text(output, earlier, root=output.parent)
        raise
    terms = log["guides"]["terms"]
    print(f"wrote {output} ({log['guides']['used'] - terms} explanation(s), {terms} definition(s), {len(points)} key "
          f"point(s), SpotCheck {package.version})")
    print(f"the report is unchanged: sha256 {report.sha256}")
    for g in omitted:
        print(f"WARNING: left out the guide for {g.name}: {'; '.join(g.stale)}")
    for item in log["gates"]["new_warnings"]:
        print(f"WARNING: new in the copy: {item}")
    if lint_before is None:
        print("WARNING: scitexlintr is not installed, so the copy was not linted")
    print("To use it: open the file, choose Review, point at a passage, and press E for an explanation or F to flag "
          "it. On an underlined term, E gives its definition. " + "Choose Key points to step through the "
          "passages that need a decision. " * bool(points) + "Before closing, choose Save notes (or Copy review) and send "
          "that text back; the file does not keep comments.")
    return 0


# ---------------------------------------------------------------------------
# check and stamp
# ---------------------------------------------------------------------------


def load_inputs(args) -> tuple[Report, dict, dict]:
    report = load_report(Path(args.report))
    args.manifest_path = Path(args.manifest)
    try:
        manifest = load_json_strict_keys(args.manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReviewCopyError(f"{args.manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ReviewCopyError(f"{args.manifest_path}: expected a JSON object")
    if not _encodable(manifest):
        raise ReviewCopyError(f"{args.manifest_path}: contains text that is not valid Unicode")
    root = getattr(args, "root", None)
    args.base = Path(root) if root else report.path.parent
    return report, manifest, load_guides(Path(args.guides))


def check(args) -> int:
    report, manifest, doc = load_inputs(args)
    guides = review_guides(doc, report, manifest, args.base)
    print_guides(guides)
    ready = [g for g in guides if not g.problems and not g.stale]
    print(f"{len(ready)} of {len(guides)} guide(s) ready")
    for name, row in coverage(report, ready).items():
        print(f"  #{name}: {row['guides']} of {row['blocks']} blocks explained"
              + (f", {row['terms']} term(s) defined" if row["terms"] else ""))
    for reader, count in views(ready).items():
        print(f"  {count} key point(s) for {reader}")
    return 0 if guides and len(ready) == len(guides) else 1


def stamp(args) -> int:
    report, manifest, doc = load_inputs(args)
    guides = review_guides(doc, report, manifest, args.base)
    evidence = Evidence(manifest, report, args.base)
    only = set(args.only or [])
    unknown = only - {g.name for g in guides}
    if unknown:
        raise ReviewCopyError(f"no guide for {', '.join(sorted(unknown))}; names are: "
                              + "; ".join(g.name for g in guides))
    left, done = 0, 0
    for g in guides:
        wanted = g.name in only if only else True
        if g.problems:
            print(f"{g.name}: error: {'; '.join(g.problems)}")
            left += 1
        elif g.stale and wanted and ("checked" not in g.record or g.name in only):
            print(f"== {g.name}\nPassage: {spelled_out(g.node)}")
            if g.place:
                print(f"{'Words' if g.point else 'Term'}: {g.place.mention}")
            if g.point:
                print(*(f"{key.capitalize()}: {text}" for key, text in g.point.items()), sep="\n")
                print(f"Would change (not published): {g.record['would_change']}")
            else:
                print(f"Question: {g.record['question']}\nAnswer: {g.answer}")
            for ref in g.stamp["evidence"]:
                print(f"Evidence {ref}: {evidence.describe(ref)}")
            for item in g.warnings:
                print(f"Warning: {item}")
            g.record["checked"] = g.stamp
            done += 1
        elif g.stale:
            print(f"{g.name}: still stale: {'; '.join(g.stale)}; reread it, then stamp it with --only")
            left += 1
    if done:
        path = Path(args.guides)
        atomic_write_text(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n", root=path.parent)
    print_crowded(guides)
    print(f"stamped {done} guide(s); {left} need attention")
    return 1 if left else 0


# ---------------------------------------------------------------------------
# Returned notes
# ---------------------------------------------------------------------------

_NOTE = re.compile(r"## (\d{1,6})\. (.*)")
_COMMENT = re.compile(r"My comment:(?: |$)")
_STEP = re.compile(r"(?:#(?P<id>(?:[\w-]|\\.)+)|(?P<tag>[a-z][a-z0-9-]*):nth-of-type\((?P<n>\d+)\))")


def parse_notes(text: str) -> tuple[list[dict], list[dict], int | None]:
    """The numbered notes of a SpotCheck Markdown export, any lines SpotCheck did not write outside the
    comments, and the line where the page's own text begins.

    Quoted lines are page content and are only ever read as data. A heading
    counts when the lines SpotCheck writes follow it. A reviewer can paste such
    a heading into a comment, and nothing in the file tells the two apart, so
    anything but notes 1, 2, 3 ... with a comment each is refused.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    # The page's source text may follow the last note, every line of it quoted. SpotCheck puts a blank line on each side.
    tail = max((i for i, line in enumerate(lines) if line == "## Source text"), default=None)
    if tail is not None and not "".join(lines[tail - 1:tail] + lines[tail + 1:tail + 2]).strip() and (
            any(lines[tail + 1:]) and all(not x.strip() or x.startswith(">") for x in lines[tail + 1:])):
        lines = lines[:tail]
    else:
        tail = None
    starts = []
    for i, line in enumerate(lines):
        if _NOTE.fullmatch(line):
            rest = next((lines[j] for j in range(i + 1, len(lines)) if lines[j].strip()), "")
            if rest.startswith(("Location: ", "Selection: ", "> ")):
                starts.append(i)
    whole = [any(map(_COMMENT.match, lines[i:end])) for i, end in zip(starts, [*starts[1:], None])]
    numbers = [int(_NOTE.fullmatch(lines[i])[1]) for i in starts]
    if numbers != list(range(1, len(starts) + 1)) or not all(whole):
        doubled = [i for i, n in zip(starts, numbers) if numbers.count(n) > 1] or starts
        raise ReviewCopyError(
            "cannot tell where each note begins. These lines could start one: "
            + "; ".join(f"line {i + 1} ({lines[i][:60]!r})" for i in doubled[:10])
            + ". The notes must be numbered 1, 2, 3 and each must have a \"My comment:\" line. If the reviewer pasted one of "
            "these headings into a comment, put a space in front of it and run this again; otherwise ask for a new export")
    notes, outside = [], []

    def stray(i: int) -> None:
        if lines[i].strip():
            outside.append({"line": i + 1, "text": lines[i].strip()})

    for i in range(starts[0] if starts else 0):
        if not lines[i].startswith(("# Review of ", "Apply my comments ")) and not (i and lines[i - 1].startswith("# Review of ")):
            stray(i)
    for k, i in enumerate(starts):
        body = lines[i + 1: starts[k + 1] if k + 1 < len(starts) else len(lines)]
        head = _PRESENT_CUT.sub("", _PRESENT.sub("", _NOTE.fullmatch(lines[i]).group(2)))
        # "Paragraph 3 · Sentence 1 · <section heading>"
        parts = head.split(" · ")
        chosen = any(x.startswith("Selection: ") for x in itertools.takewhile(str.strip, body))
        cut = 2 if chosen and len(parts) > 1 and re.fullmatch(r"Sentence \d+|Selection", parts[1]) else 1
        note = {"n": k + 1, "label": " · ".join(parts[:cut]), "section": " · ".join(parts[cut:]),
                "path": "", "quote": "", "context": "", "reaction": "", "comment": ""}
        into = "quote"
        for j, line in enumerate(body):
            if _COMMENT.match(line):
                note["comment"] = "\n".join([line[len("My comment:"):], *body[j + 1:]]).strip()
                break
            if line.startswith("Location: "):
                note["path"] = line[len("Location: "):]
            elif line.startswith("Reaction: "):
                note["reaction"] = line[len("Reaction: "):]
            elif line == "Paragraph context":
                into = "context"
            elif line.startswith(">"):
                note[into] = (note[into] + " " + line[1:].strip()).strip()
            elif not line.startswith("Selection: ") and not (
                    j and body[j - 1] in ("Reaction: Feels off", "Reaction: Disagree")):  # these two carry an instruction
                stray(i + 1 + j)
        if not note["quote"]:
            raise ReviewCopyError(f"note {k + 1} has no quoted passage")
        notes.append(note)
    if not notes:
        raise ReviewCopyError("no SpotCheck notes found; expected the Markdown from Copy review or Save notes")
    return notes, outside, None if tail is None else tail + 1


# What the report's runtime changes when the page opens: it numbers figures and tables, puts
# "Figure 2." before a caption, and adds a slides link to headings.
_PRESENT = re.compile(r"\s*▶\s*present\b", re.I)
_PRESENT_CUT = re.compile(r"\s*▶\s*p?r?e?s?e?n?…$", re.I)
_LABEL = re.compile(r"\b(Figure|Table)\s+(S?\d+)(\.(?=\s))?|▶\s*present\b", re.I)


def _compact(text: str) -> str:
    """Text for matching: browsers and stylesheets change its spacing and case."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text)).casefold()


def _fill_links(report: Report) -> None:
    """Give each cross-reference the words the page writes into it when it opens; numbers stay open."""
    def one(name: str) -> str | None:
        node = (report.ids.get(name) or [None])[0]
        if node is None:
            return None
        if node.tag == "figure" and "sci-figure" in node.classes():
            return "Figure"
        if any(n.tag == "table" and "sci-table" in n.classes() for n in (node.iter() if "table-wrap" in node.classes() else [node])):
            return "Table"
        return ""

    for link in report.nodes:
        if link.tag == "a" and "xref" in link.classes():
            name = link.attrs.get("href", "")[1:]
            kind = one(name)
            if kind:
                link.children = [kind]
            elif kind == "" and not link.text().strip():
                link.children = [next((n.text() for n in report.ids[name][0].iter() if n.tag in ("h2", "h3", "h4")), "")]


def _runs(node: Node, above: frozenset = frozenset()):
    """``(text, element)`` for each run of text, in order, with a space wherever the page separates words
    without one: between blocks and cells, at a line break, and around a citation number or a caveat's label."""
    for child in node.children:
        if isinstance(child, str):
            yield child, node
        elif child.tag not in ("script", "style", "template"):
            tags = above | {child.tag}
            cites = {"sup", "a"} <= tags and not {"sup", "a"} <= above
            gap = " " * (cites or child.tag == "br" or child.tag not in _INLINE or "caveat-label" in child.classes())
            yield gap, node
            yield from _runs(child, tags)
            yield gap, node


def _flow(text: str) -> tuple[str, set[int]]:
    """``_compact(text)``, and the places in it where a space was."""
    words = [w.casefold() for w in unicodedata.normalize("NFC", text).split()]
    return "".join(words), {0, *itertools.accumulate(map(len, words))}


def _splits(flow: tuple[str, set[int]], at: int) -> bool:
    """Whether ``at`` is inside a word or a number, such as 10.5 or 1,000."""
    text, gaps = flow
    if at in gaps:
        return False
    before, after = text[at - 1 - (at - 1 not in gaps):at], text[at:at + 1 + (at + 1 not in gaps)]
    return (_joined(before[-1], after[0]) or bool(re.search(r"\d[.,]$", before) and after[0].isdigit())
            or bool(before[-1].isdigit() and re.match(r"[.,]\d", after)))


def _shortened(shown: str, limit: int) -> bool:
    """Whether SpotCheck cut this text itself; a shorter one that ends in an ellipsis is the author's."""
    return shown.endswith("…") and len(shown.encode("utf-16-le")) // 2 >= limit - 2


def _hits(quote: re.Pattern, shown: str, flow: tuple[str, set[int]]) -> list[tuple[int, bool]]:
    """Where a quote is in the text, and whether it is there as whole words."""
    cut = _shortened(shown, QUOTE_UNITS)
    return [(m.start(), not _splits(flow, m.start()) and (cut or not _splits(flow, m.end())))
            for m in quote.finditer(flow[0])]


def _pattern(shown: str) -> re.Pattern:
    """Finds, in compacted source text, words copied from the open page."""
    shown, out, at = shown.strip().strip("…"), [], 0
    for m in _LABEL.finditer(shown):
        out.append(re.escape(_compact(shown[at:m.start()])))
        at = m.end()
        if not m[1]:
            out.append("(?:▶present)?")
            continue
        kind, number = _compact(m[1]), _compact(m[2])
        last = r"(?!\d)" * (at == len(shown))  # the source's own number, if it has one, must agree
        out.append(rf"(?:{kind}(?:{number})?\.?)?" if m[3] else rf"{kind}(?:{number})?{last}")
    return re.compile("".join(out) + re.escape(_compact(shown[at:])))


@dataclass(eq=False)
class _Passage:
    node: Node
    flow: tuple[str, set[int]]
    section: str


class _Opened:
    """The report's text as the open page has it, prepared once for all the notes."""

    def __init__(self, report: Report):
        _fill_links(report)
        self.main = report.main
        self.passages: list[_Passage] = []
        self.sections: dict[int, str] = {}
        heading = ""

        def walk(node: Node, listed: bool) -> None:
            """``listed``: whether SpotCheck lists blocks here; it skips what is hidden or inside a figure."""
            nonlocal heading
            if node.tag in HEADINGS and listed and not _hidden(node):
                heading = _squash(node.text(skip=_hidden))  # a heading is its own section
            self.sections[id(node)] = heading
            if node.tag in _BLOCKS and (node.tag in WHOLE_TARGETS or not any(a.tag in WHOLE_TARGETS for a in _ancestors(node))):
                self.passages.append(_Passage(node, _flow("".join(text for text, _ in _runs(node))), heading))
            for child in node.children:
                if isinstance(child, Node):
                    walk(child, listed and not _hidden(node) and node.tag not in WHOLE_TARGETS)

        walk(report.main, True)

    @functools.cached_property
    def whole(self) -> tuple[tuple[str, set[int]], list[Node]]:
        """The text of all the passages together, and the element each character is in."""
        runs = list(_runs(self.main))
        return _flow("".join(text for text, _ in runs)), [node for text, node in runs for _ in _compact(text)]

    def across_blocks(self, quote: re.Pattern, shown: str) -> tuple[Node, bool] | None:
        """The block where a quote that spans several of them starts, if it occurs once, and whether it is whole words."""
        flow, owners = self.whole
        hits = _hits(quote, shown, flow)
        if len(hits) != 1 or len(owners) != len(flow[0]):
            return None
        node = owners[hits[0][0]]
        return next((n for n in [node, *_ancestors(node)] if n.tag in _BLOCKS), node), hits[0][1]


def _by_path(path: str, report: Report) -> Node | None:
    node = report.builder.root
    for step in path.split(" > "):
        m = _STEP.fullmatch(step)
        if not m:
            return None
        if m["id"]:
            hits = report.ids.get(re.sub(r"\\(.)", r"\1", m["id"]), [])
            node = hits[0] if len(hits) == 1 else None
        else:
            same = [c for c in node.children if isinstance(c, Node) and c.tag == m["tag"]]
            node = same[int(m["n"]) - 1] if 0 < int(m["n"]) <= len(same) else None
        if node is None:
            return None
    return node


def locate(note: dict, report: Report) -> dict:
    """Where a note's quote is in this report: found, ambiguous, or missing."""
    opened = report.opened
    quote, section = _pattern(note["quote"]), _pattern(note["section"]) if note["section"] else None
    context = _pattern(note["context"]) if note["context"] else None
    named = _by_path(note["path"], report) if note["path"] else None
    recorded = {"recorded_location": named.line} if named is not None else {}
    if quote.fullmatch(""):
        return {"status": "missing", **recorded}

    def in_context(p: _Passage) -> bool:
        return bool(context.search(p.flow[0]))

    def is_whole(p: _Passage) -> bool:
        return bool(quote.fullmatch(p.flow[0]))

    def is_in(heading: str) -> bool:
        if _shortened(note["section"], SECTION_UNITS):
            return bool(section.match(_compact(heading)))
        return bool(section.fullmatch(_compact(heading).strip("…"))) and heading.endswith("…") == note["section"].endswith("…")

    def in_section(p: _Passage) -> bool:
        return is_in(p.section)

    def has_whole_words(p: _Passage) -> bool:
        return any(whole for _, whole in _hits(quote, note["quote"], p.flow))

    # What else the note says about its passage. A sentence comes with its paragraph unless it is the
    # whole of it; selected words come with nothing, so matching a whole block means nothing there.
    clues = [in_context] if context else [] if "Selection" in note["label"] else [is_whole]
    clues += [in_section] if section else []

    hits = [p for p in opened.passages if quote.search(p.flow[0])]
    # Innermost only: a list item's paragraph, not the item as well.
    outer = {id(a) for p in hits for a in _ancestors(p.node)}
    hits = [p for p in hits if id(p.node) not in outer]
    if len(hits) > 1:  # a word is often in a heading and in the text below it
        hits = [p for p in hits if (p.node.tag in HEADINGS) == note["label"].startswith("Heading ")] or hits
    if len(hits) > 1:  # "dose" is in "doses" too, but where the reviewer selected it, that would be a change
        exact = [p for p in hits if has_whole_words(p)]
        if exact and not any(p.node is named and not has_whole_words(p) for p in hits):
            hits = exact
    for agrees in clues:
        if len(hits) > 1:
            hits = [p for p in hits if agrees(p)] or hits
    if not hits:
        start, whole = opened.across_blocks(quote, note["quote"]) or (None, False)
        if start is None:
            return {"status": "missing", **recorded}
        if not whole or (section and not is_in(opened.sections[id(start)])):
            return {"status": "ambiguous", "lines": [start.line], **({} if whole else {"partial": True}), **recorded}
        return {"status": "found", "how": "spans blocks", "line": start.line,
                "moved": named is not None and named is not start}
    # The same words elsewhere may be all that is left of a passage that was rewritten.
    contradicted = (context or section) and not any(agrees(hits[0]) for agrees in clues)
    if len(hits) > 1 or contradicted:
        return {"status": "ambiguous", "lines": [p.node.line for p in hits], **recorded}
    # So may words inside longer ones: "was 10" is in "was 105".
    if not has_whole_words(hits[0]):
        return {"status": "ambiguous", "lines": [hits[0].node.line], "partial": True, **recorded}
    node = hits[0].node
    return {"status": "found", "how": "text", "line": node.line, "moved": named is not None and named is not node}


def notes(args) -> int:
    report = load_report(Path(args.report))
    try:
        found, outside, source_line = parse_notes(Path(args.notes).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ReviewCopyError(f"{args.notes}: {exc}") from exc
    latest: bool | None = None
    log = Path(args.log) if args.log else log_path(default_output(report.path))
    if args.log or log.is_file():
        about = read_log(log)
        if about["file"] == report.path.name:
            latest = about["sha256"] == report.sha256
    for note in found:
        note["match"] = locate(note, report)
    if args.json:
        print(json.dumps({"matches_latest_copy": latest, "source_text_line": source_line, "outside_comments": outside,
                          "notes": found}, indent=2, ensure_ascii=False))
    else:
        print({True: "The report has not changed since its latest review copy was built. If these notes came from an "
                     "older copy, check each match.",
               False: "WARNING: the report changed after its latest review copy was built; check each match.",
               None: "WARNING: no build log for this report, so it may have changed since the review; check each "
                     "match."}[latest])
        for note in found:
            m = note["match"]
            where = {"found": lambda: f"{report.path}:{m['line']}" + (" (moved)" if m["moved"] else ""),
                     "ambiguous": lambda: "AMBIGUOUS, ask the reviewer: possibly line "
                                          + ", ".join(map(str, m["lines"]))
                                          + " (the quote starts or ends inside a longer word or number there: the selection "
                                            "was not exact, or the text changed)" * ("partial" in m),
                     "missing": lambda: "NOT FOUND in this revision"}[m["status"]]()
            if "recorded_location" in m:
                where += f" (its recorded location is now line {m['recorded_location']}, which may have shifted)"
            print(f"{note['n']}. [{note['reaction'] or 'Comment'}] {where}\n   Quote: {note['quote'][:200]}\n"
                  f"   Comment: {note['comment']}")
        for item in outside:
            print(f"Outside the comments, line {item['line']}: {item['text']}")
        if source_line:
            print(f"The file ends with the page's own text (from line {source_line}), which is left out here.")
    return 0 if all(n["match"]["status"] == "found" for n in found) else 1


# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="review_copy", description="Prepare and read back a SpotCheck review copy")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run, text in (("check", check, "validate the reading guides"),
                            ("stamp", stamp, "record that guides were checked against the report"),
                            ("build", build, "write the review copy"),
                            ("notes", notes, "locate a reviewer's exported notes")):
        sub = commands.add_parser(name, help=text)
        sub.set_defaults(run=run)
        sub.add_argument("report", help="the finished report .html (never modified)")
        if name == "notes":
            sub.add_argument("--notes", required=True, help="Markdown from Save notes or Copy review")
            sub.add_argument("--log", default=None, help="the build's log (default: .<report>-spotcheck.log.json beside it)")
            sub.add_argument("--json", action="store_true")
            continue
        sub.add_argument("--manifest", required=True, help="the report's .manifest.json")
        sub.add_argument("--guides", required=True, help="the report's .reading-guides.json")
        sub.add_argument("--root", default=None, help="base directory for manifest paths (default: the report's folder)")
        if name == "stamp":
            sub.add_argument("--only", action="append", metavar="TARGET",
                             help="stamp just this guide, even if it was stamped before (repeatable)")
        if name == "build":
            sub.add_argument("--output", default=None, help="default: <report>-spotcheck.html beside the report")
            sub.add_argument("--replace", action="store_true", help="rebuild an existing review copy")
            sub.add_argument("--omit-stale", action="store_true", help="leave out unchecked guides, with a warning")
            sub.add_argument("--spotcheck", default=None, help=f"the private SpotCheck package (default: ${ENV_VAR})")
            sub.add_argument("--repo-root", default=None, help="project root for number sources")
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except ReviewCopyError as exc:
        print(f"review_copy: {exc}", file=sys.stderr)
        return exc.status
    except (LockError, OSError) as exc:
        print(f"review_copy: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
