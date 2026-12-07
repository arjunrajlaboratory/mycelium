#!/usr/bin/env python3
"""Compiled sidecar memory index and active retriever for .living/ entries.

Compiles `.living/learnings.md` and `.living/decisions.md` into a fast local
SQLite FTS5 + deterministic-anchor sidecar index (default:
`<repo>/.mycelium/memory-index.sqlite`) so hooks and tools can push relevant,
scope-bounded, non-superseded rules in <50 ms without loading multi-megabyte
markdown monoliths into context.

Stdlib-only and Python 3.9+ compatible.
"""

from __future__ import annotations

import argparse
import builtins as _builtins
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import generate_index as gi  # noqa: E402
import markdown_fences as fences  # noqa: E402

# Also the parser version: bump it whenever parsing changes what an index holds,
# so an index built by an older parser is rebuilt even when no source changed.
# m5: Supersedes picks the best title match; findings keep their authored F-NNN.
# m6: conventions are `##` entries, HTML comments and a leading BOM are dropped,
#     status comes only from Status or a heading marker.
# m7: an error anchor taken from prose ends with the exception message, not the line.
# m8: ... and keeps the details that are part of the message (from 'alpha', quoted paths).
# m9: ... and ends at a quoted value that the lesson's prose follows ('batch' means ...).
# m10: ... only when clear explanation follows it, and an error in a code span stays whole.
# m11: ... or a comma and advice; a conjunction before another quoted value is the message's.
SCHEMA_VERSION = "m11"


def _norm_title_id(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _sanitize_store_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    return slug or "local"


def compute_stable_id(
    source_file: str,
    title: str,
    date: str,
    explicit_id: str = "",
) -> str:
    """Compute content-stable entry ID from normalized heading + date (or explicit ID)."""
    clean_explicit = re.sub(r"[^a-z0-9._-]+", "-", (explicit_id or "").strip().lower()).strip("-")
    if clean_explicit:
        return clean_explicit
    payload = f"{source_file}\0{_norm_title_id(title)}\0{date or ''}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def make_canonical_key(tier: str, store_slug: str, stable_id: str) -> str:
    """Build a collision-free `(tier, store, stable_id)` key."""
    return f"{tier.strip().lower()}:{_sanitize_store_slug(store_slug)}:{stable_id}"

# bm25() weights for entries_fts, one per column in schema order: entry_id
# (UNINDEXED, so 0.0), title, rule_summary, body, tags_expanded, anchors_text.
FTS_BM25_WEIGHTS = (0.0, 3.0, 2.0, 1.0, 2.0, 2.5)

# Boilerplate ## headings that are document structure, not legacy entries.
_BOILERPLATE_H2_RE = re.compile(
    r"^(?:"
    r"learnings?|decisions?|conventions?|template|how to log|format|"
    r"overview|index|agent log|recent(?: entries)?|table of contents|"
    r"knowledge summary|stand-?alone entries|quick reference|"
    r"notes?|summary|references?|metadata|"
    r"what shipped|files touched|files changed|code references|"
    r"implementation anchors(?:\s+.*)?|observation|verification|next steps|"
    r"background|context|motivation|results|conclusion|testing|changelog|"
    r"evidence|architecture|design|usage|examples?"
    r")$",
    re.IGNORECASE,
)

_LEADING_DATE_RE = re.compile(r"^\[?(\d{4}-\d{2}-\d{2})\]?")
_TRAILING_DATE_RE = re.compile(r"\s*\((\d{4}-\d{2}-\d{2})\)\s*$")
_ENTRY_ID_HEAD_RE = re.compile(r"^(?:L|D)-[A-Za-z0-9_-]+\b")
_FINDING_F_H2_RE = re.compile(r"^(F-\d+)\b(?:\s*[:—–-]\s*(.*))?$", re.IGNORECASE)
_BULLET_DATED_RE = re.compile(
    r"^\s*[-*]\s+(?:"
    r"\*\*\[(\d{4}-\d{2}-\d{2})\]\s*(.+?)\*\*(?:\s*[—–:-]\s*(.*))?|"
    r"\[?(\d{4}-\d{2}-\d{2})\]?\s*[—–:]\s*(.+)"
    r")$"
)
_LEGACY_ENTRY_SIGNAL_RE = re.compile(
    r"(?m)^(?:[-*]\s*)?\*\*(?:Date|Context|Learning|Category|What happened|"
    r"Decision|Observation|Rule|Applies to|When useful|Tags|source|Source)\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset(
    {
        "a", "about", "above", "after", "again", "against", "all", "also",
        "am", "an", "and", "any", "are", "aren", "as", "at", "be", "because",
        "been", "before", "being", "below", "between", "both", "but", "by",
        "can", "cannot", "could", "couldn", "did", "didn", "do", "does",
        "doesn", "doing", "don", "down", "during", "each", "either", "else",
        "etc", "even", "every", "few", "for", "from", "further", "get", "gets",
        "got", "had", "has", "have", "having", "he", "her", "here", "hers",
        "herself", "him", "himself", "his", "how", "however", "if", "in",
        "into", "is", "isn", "it", "its", "itself", "just", "keep", "know",
        "let", "like", "make", "many", "may", "me", "might", "more", "most",
        "must", "my", "myself", "need", "new", "no", "nor", "not", "now",
        "of", "off", "on", "once", "only", "or", "other", "our", "ours",
        "ourselves", "out", "over", "own", "please", "put", "quite", "rather",
        "really", "run", "same", "see", "set", "several", "shall", "she",
        "should", "shouldn", "show", "since", "so", "some", "still", "such",
        "take", "than", "that", "the", "their", "theirs", "them", "themselves",
        "then", "there", "these", "they", "this", "those", "though", "through",
        "to", "too", "try", "under", "until", "up", "use", "used", "using",
        "very", "want", "was", "wasn", "way", "we", "well", "were", "weren",
        "what", "when", "where", "which", "while", "who", "whom", "why",
        "will", "with", "won", "would", "wouldn", "yet", "you", "your",
        "yours", "yourself", "yourselves",
        # Generic software / CLI chatter that causes false-positive FTS hits
        "add", "already", "always", "another", "based", "build", "change",
        "changed", "check", "checked", "clean", "code", "command", "create",
        "current", "data", "default", "different", "done", "edit", "enable",
        "ensure", "entry", "error", "example", "existing", "fail", "failed",
        "file", "files", "find", "first", "fix", "fixed", "follow", "found",
        "full", "function", "good", "help", "instead", "issue", "line", "lines",
        "list", "load", "look", "main", "match", "method", "mode", "model",
        "move", "name", "need", "needs", "next", "note", "notes", "number",
        "one", "only", "open", "output", "part", "pass", "path", "print",
        "project", "quick", "read", "real", "record", "remove", "report",
        "repo", "request", "result", "results", "return", "review", "right",
        "root", "rule", "running", "runs", "save", "script", "scripts",
        "section", "see", "session", "should", "simple", "single", "small",
        "start", "state", "status", "step", "steps", "stop", "summary",
        "system", "table", "task", "test", "tests", "text", "thing", "time",
        "tool", "true", "false", "none", "null", "two", "update", "updated",
        "value", "values", "verify", "version", "work", "working", "write",
        "writing", "written", "wrong",
        # Generic type annotations / code filler words that dilute BM25 & matched_core
        "str", "int", "float", "bool", "dict", "tuple", "bytes", "any",
        "via", "non", "src", "def", "cls", "arg", "args", "kwargs",
        "returns", "returning", "invokes", "invoke", "call", "calls",
        "calling", "created", "safely", "writes",
    }
)

# Minimal universal Mycelium/repo meta filenames that should never trigger bare
# `file:` matches; language/package boilerplate like `__init__.py`, `config.py`,
# `mod.rs`, `index.ts` is handled empirically per repo by `_scan_repo_tree()`.
_GENERIC_FILENAMES = frozenset(
    {
        "readme.md",
        "learnings.md",
        "decisions.md",
        "conventions.md",
        "index.md",
        "claude.md",
        "agents.md",
        "mycelium.md",
        "skill.md",
        "changelog.md",
        "contributing.md",
        "license",
        "last-session.md",
        "log_registry.md",
        "findings_registry.md",
        "data_manifest.md",
        "analysis_manifest.md",
        "algorithm_manifest.md",
        "answers.json",
        "results.json",
        "result.json",
        "summary.json",
        "metrics.json",
        "output.json",
        "output.csv",
        "data.csv",
        "samples.csv",
        "metadata.csv",
        "plan.md",
        "notes.md",
        "results.md",
        "report.md",
        "design.md",
        "spec.md",
        "todo.md",
        "audit.md",
        "brief.md",
        "protocol.md",
        "config.json",
        "settings.json",
        "settings.local.json",
        "package.json",
        "pyproject.toml",
        "run.py",
        "run.sh",
        "main.py",
        "test.py",
        "utils.py",
        "helpers.py",
    }
)

_GENERIC_SYMBOLS = frozenset(
    {
        "true", "false", "none", "null", "nan", "na", "inf", "self", "cls",
        "args", "kwargs", "stdin", "stdout", "stderr", "utf-8", "utf8",
        "python", "python3", "bash", "zsh", "rscript", "git", "status",
        "diff", "commit", "push", "pull", "main", "head", "master", "json",
        "yaml", "csv", "tsv", "markdown", "path", "pathlib", "items",
        "estimate", "conclusion", "n_units_analysed", "notes", "summary",
        "structural", "convention", "ambient-awareness", "unknown",
        "active", "superseded", "gotcha", "pattern", "failure",
        "mitigation_type", "structural_mitigation_candidate",
        "when_useful", "applies_to", "applies_when", "not_applies_when",
        "what_happened", "why_it_matters",
        # Bare exception class names are never specific symbol anchors
        "typeerror", "valueerror", "keyerror", "filenotfounderror",
        "permissionerror", "runtimeerror", "oserror", "operationalerror",
        "importerror", "modulenotfounderror", "attributeerror", "indexerror",
        "zerodivisionerror", "assertionerror", "notimplementederror",
        "timeouterror", "memoryerror", "syntaxerror", "nameerror", "ioerror",
        "subprocesserror", "calledprocesserror", "unicodeencodeerror",
        "unicodedecodeerror", "jsondecodeerror", "connectionerror", "httperror",
        "nonetype", "traceback", "posixpath", "pureposixpath", "windowspath",
        "dataframe", "ndarray", "typehint", "staticmethod", "classmethod",
    }
)

_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])"
    r"((?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\.[A-Za-z0-9]{1,12}"
    r"|(?:[A-Za-z0-9._-]+/){1,6}[A-Za-z0-9._-]+)"
)
_FILE_EXT_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"([A-Za-z0-9][A-Za-z0-9._-]{1,80}\."
    r"(?:py|r|rs|ts|tsx|js|jsx|go|sh|csv|tsv|json|jsonl|parquet|h5ad|tiff?|"
    r"yaml|yml|bed|gff3?|vcf|rds|sqlite3?|db|npz|pt|safetensors|toml|ini|"
    r"tex|pdf|png|svg|md))"
    r"(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)
_BACKTICK_RE = re.compile(r"`([^`\n]{3,80})`")
_CODE_IDENT_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+){1,5}|[a-z]+[A-Z][A-Za-z0-9]{2,})\b"
)
_ERROR_LINE_RE = re.compile(
    r"(?:(?:ERROR|FATAL):\s*[^\n`'\"]{8,90}|"
    r"\b(?:[A-Z][A-Za-z0-9_]{2,60}(?:Error|Exception)|"
    r"TypeError|ValueError|KeyError|FileNotFoundError|PermissionError|"
    r"RuntimeError|OSError|OperationalError|ImportError|ModuleNotFoundError|"
    r"AttributeError|IndexError|ZeroDivisionError|AssertionError|"
    r"CalledProcessError|JSONDecodeError)\b:\s*(?=[^\n]{0,80}[A-Za-z]{4})[^\n`]{6,90})"
)
# Where an error quoted in lesson prose ends and the sentence goes on.
_ERROR_PROSE_BOUNDARY_RE = re.compile(
    r"\s+(?:from|in|when|because|while)\s|[.;](?:\s|$)|\s[\u2013\u2014]\s"
)


# Words after a quoted value that are clearly the lesson explaining the error, not more of its
# message (see _error_anchor). Message words ("is", "was", "has", "must", "object", "not",
# "to", "before", "after", "prior") are not here: "name 'label' is assigned to before global
# declaration" and "name 'label' is used prior to global declaration" are different errors.
# A comma and advice ("'batch', so regenerate it") or explanation ("'batch' means ...") always
# ends the message; a conjunction ("when", "if") does only when no quoted value follows it, since
# "invalid 'batch' when 'mode' is strict" and "... when 'schema' is strict" are different errors.
_PROSE_AFTER_VALUE_RE = re.compile(
    r",\s*(?:so|which|because|then)\b"
    r"|,?\s+(?:means?|meant|meaning|which|happens|indicates|implies|signals|suggests|tells|shows|"
    r"appears|occurs|arises|comes|usually|typically|often|"
    r"(?:is|was|gets|got)\s+(?:raised|thrown|caused|reported|printed))\b",
    re.IGNORECASE,
)
_CONJUNCTION_AFTER_VALUE_RE = re.compile(r",?\s+(?:whenever|when|because|if|unless)\b", re.IGNORECASE)
# Up to four words, then another quoted or bracketed value: still the message.
_QUOTED_CONTINUATION_RE = re.compile(r",?\s*(?:->\s*)?(?:[^\s'\"\[(]+\s+){0,4}['\"\[(]")


def _quoted_spans(text: str) -> list[tuple[int, int]] | None:
    """The quoted spans of an error message ('name', "path"), or None if a quote is left open.

    A quote opens after a non-word character and closes before one, so an apostrophe inside
    a word (can't) is neither."""
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        quote = text[i]
        if quote in "'\"" and (i == 0 or not text[i - 1].isalnum()):
            j = i + 1
            while j < len(text) and not (text[j] == quote and (j + 1 == len(text) or not text[j + 1].isalnum())):
                j += 1
            if j >= len(text):
                return None
            spans.append((i, j))
            i = j + 1
            continue
        i += 1
    return spans


def _error_anchor(text: str, literal: bool = False) -> str:
    """An error quoted in lesson prose, cut to the error itself, or "" if nothing specific is left.

    The anchor must be a substring of the real error to match it, so the sentence around the
    error is cut away at a prose boundary (" from ", " in ", " when ", " because ", " while ",
    ". ", "; "). Nothing that can be part of the message is cut, so the details that tell one
    error from another stay:
    - a boundary inside a quoted span, or followed by a quoted or bracketed token, belongs to the
      message ("cannot import name 'Widget' from 'alpha'", "... in ['x']") and is kept;
    - a closing quote is kept, so 'umi_count' never matches 'umi_count_raw';
    - a quoted value ends the message only when clear explanation follows it, so
      "KeyError: 'batch' means the manifest skipped it" is "KeyError: 'batch'" but "name 'label'
      is assigned to before global declaration" stays whole;
    - with a quote left open, nothing is cut (a longer anchor only matches less).
    A LITERAL error (one the lesson wrote in a code span) is the lesson's own copy of the
    message and is kept whole.
    A bare exception name with no message left would match every error of that type, so it
    is dropped.
    """
    err = re.sub(r"\s+", " ", text).strip(" `")
    head, sep, message = err.partition(":")
    if not sep:
        return ""
    message = message.strip()
    spans = None if literal else _quoted_spans(message)
    if spans is not None:
        for _, end in spans:
            # Cut after a quoted value only where the lesson clearly starts explaining it
            # ("'batch' means ..."); anything else may be more of the message, and a longer
            # anchor only matches less. A value that closes a list or call
            # ("['sample_column']") keeps its brackets.
            stop = end + 1
            while stop < len(message) and message[stop] in ")]}":
                stop += 1
            if _PROSE_AFTER_VALUE_RE.match(message, stop) or (
                    _CONJUNCTION_AFTER_VALUE_RE.match(message, stop)
                    and not _QUOTED_CONTINUATION_RE.match(message, stop)):
                message = message[:stop]
                break
        for cut in _ERROR_PROSE_BOUNDARY_RE.finditer(message):
            inside = any(start < cut.start() < end for start, end in spans)
            if not inside and message[cut.end():cut.end() + 1] not in ("'", '"', "[", "("):
                message = message[: cut.start()]
                break
    message = message.rstrip(" .,;:")
    if len(message) < 3 or not re.search(r"[A-Za-z0-9]", message):
        return ""
    return f"{head.strip()}: {message}"


# A match that runs on into the same word or path (umi_count -> umi_count_raw, a.csv -> a.csv.gz)
# is another error; so is one that starts inside a word (error: -> valueerror:).
_ERROR_RUN_ON_RE = re.compile(r"[A-Za-z0-9_]|[./\\-][A-Za-z0-9_]")


def error_text_contains(text: str, needle: str) -> bool:
    """Does TEXT (lowercased) contain the error NEEDLE as a whole error, not a prefix of a longer one?"""
    start = 0
    while needle:
        i = text.find(needle, start)
        if i < 0:
            return False
        before = text[i - 1] if i else ""
        if not (before.isalnum() or before == "_") and not _ERROR_RUN_ON_RE.match(text, i + len(needle)):
            return True
        start = i + 1
    return False


_CAMEL_ERROR_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]{2,60}(?:Error|Exception))\b")
_DOTTED_API_RE = re.compile(r"\b([a-z][a-z0-9_]{1,23}\.[a-z_][a-z0-9_]{1,35})\b")
_NON_API_DOT_SUFFIXES = frozenset(
    {
        "py", "md", "json", "jsonl", "csv", "tsv", "txt", "sh", "yaml", "yml",
        "toml", "ini", "cfg", "lock", "tmp", "log", "sqlite", "db", "png",
        "pdf", "svg", "html", "js", "ts", "rs", "go", "r", "h5ad", "parquet",
        "pt", "npz", "zip", "gz", "tar", "rds", "vcf", "bed",
    }
)
_NON_API_DOT_PREFIXES = frozenset({"self", "cls", "this", "e", "i", "v1", "v2", "etc"})

_SUPERSEDES_LINE_RE = re.compile(
    r"^[\s>*-]*\*\*Supersedes(?::\*\*|\*\*\s*:)\s*(.+?)\s*$", re.IGNORECASE
)
_SUPERSEDES_HEADING_RE = re.compile(
    r"(?:\b(?:CORRECTION\s*[—–-]+\s*)?supersede[sd]?\s+(?:the\s+)?(.+)|"
    r"\bPrevious\s+[\"'`]([^\"'`]{6,100})[\"'`].*\bretracted\b)",
    re.IGNORECASE,
)
_NEGATION_PREFIX_RE = re.compile(r"^(?:none|n/?a|no|nothing|null|nil|-+)\b", re.IGNORECASE)
_NON_REPLACING_PREFIX_RE = re.compile(
    r"^(?:none|n/?a|no|nothing|null|supplements?|extends?|completes?|amends?|"
    r"adds?\s+to|refines?|clarifies?|builds?\s+on|related(?:\s+to)?|see\s+also)\b",
    re.IGNORECASE,
)
_INACTIVE_STATUS_RE = re.compile(
    r"^(?:(superseded|retracted|obsolete|deprecated|retired)|(rejected|contradicted|invalidated))\b",
    re.IGNORECASE,
)
# A status that STARTS with a held word (after brackets/emphasis and qualifiers such as
# "currently on hold", "[held]", "provisional (held pending data)"). The compounds
# "held-out" / "hold-out" / "hold-outs" (a held-out validation set), also joined by "_"
# or a Unicode hyphen/dash, are not a hold. "held - pending" (spaced dash) still is.
_HELD_STATUS_RE = re.compile(
    r"[\s\[\(*_`\"']*(?:(?:currently|temporarily|provisionally|provisional|tentatively|tentative|now|still)"
    r"[\s\(\[*_`]+)*(?:held|hold|on[\s-]hold|shelved|parked|deferred|paused)(?![a-z0-9])"
    r"(?![-_\u2010-\u2015\u2212]outs?(?![a-z0-9]))",
    re.IGNORECASE,
)


def _parse_authored_status(body_lines: list[str], raw_heading: str = "") -> str:
    """Normalize authored `**Status**` / bracket status while keeping active states active."""
    raw = _extract_field_value(body_lines, ("Status",)).strip().strip("`*\"'")
    if raw:
        m = _INACTIVE_STATUS_RE.match(raw)
        if m:
            if m.group(2):
                return m.group(2).lower()
            return "superseded"
        low = raw.lower()
        if any(tok in low for tok in ("rejected", "contradicted", "invalidated")):
            return "rejected" if "rejected" in low else ("contradicted" if "contradicted" in low else "invalidated")
        if any(tok in low for tok in ("superseded", "retracted", "obsolete", "deprecated", "retired")):
            return "superseded"
        # A decision on hold is not binding; keep it out of recall like other non-active states.
        # Held when the status STARTS with a held word, allowing brackets/emphasis and
        # qualifiers ("currently on hold", "[held]", "provisional (held pending data)"),
        # but not when another status comes first ("active (replaces the deferred plan)").
        if _HELD_STATUS_RE.match(low):
            return "held"
        return "active"
    if raw_heading and re.search(r"\[(?:SUPERSEDED|RETRACTED|OBSOLETE)\]", raw_heading, re.IGNORECASE):
        return "superseded"
    if raw_heading and re.search(r"\[(?:REJECTED|CONTRADICTED)\]", raw_heading, re.IGNORECASE):
        return "rejected" if re.search(r"\[REJECTED\]", raw_heading, re.IGNORECASE) else "contradicted"
    # Body prose and code fences never decide status: a rule that mentions an
    # "[obsolete]" tag, or shows `**Status**: superseded` in an example, is live.
    return "active"

# Metadata keys skipped when collecting candidate bold fields for rule_summary
_METADATA_ONLY_KEYS = frozenset(
    {
        "date", "tags", "category", "status", "supersedes", "source",
        "mitigation_type", "structural_mitigation_candidate",
        "applies when", "applies to", "does not apply when", "out of scope",
        "not applicable when", "exceptions", "when useful", "scope",
        "context", "revisit when", "resolved-by", "related",
        "alternatives considered", "trigger", "evidence",
    }
)
_TIER1_HINTS = (
    "actual root cause", "root cause", "correction", "operational rule",
    "general principle", "bottom line", "key rule", "rule", "resolution",
    "fix", "invariant", "mandate", "policy",
)
_TIER2_HINTS = (
    "decision", "learning", "takeaway", "implication", "implications",
    "recommendation", "guidance", "action",
)
_TIER3_HINTS = ("what happened", "observation", "finding", "claim", "what")

_SKIP_WALK_DIRS = frozenset(
    {
        ".git", ".living", ".mycelium", "node_modules", "__pycache__",
        ".venv", "venv", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        "target", "dist", "build", ".tox", ".eggs",
    }
)


def _strip_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)


def _validate_living_dir(living_dir: Path) -> Path:
    """Validate `.living/` without following symlinks on `.living` itself."""
    if living_dir.is_symlink():
        raise ValueError(f"Refusing symlinked .living directory: {living_dir}")
    resolved = living_dir.resolve()
    if not resolved.is_dir():
        raise ValueError(f".living path is not a directory: {living_dir}")
    return resolved


def _validate_living_source(living_dir: Path, filename: str) -> Path | None:
    """Return validated source file path inside `.living/`, or None if absent."""
    candidate = living_dir / filename
    if candidate.is_symlink():
        raise ValueError(f"Refusing symlinked memory source: {candidate}")
    if not candidate.exists():
        return None
    if not candidate.is_file():
        raise ValueError(f"Refusing non-regular memory source: {candidate}")
    living_resolved = living_dir.resolve()
    cand_resolved = candidate.resolve()
    try:
        cand_resolved.relative_to(living_resolved)
    except ValueError as exc:
        raise ValueError(f"Memory source escapes .living directory: {candidate}") from exc
    return candidate


def _validate_db_path(target_db: Path, repo_root: Path | None = None) -> None:
    if target_db.is_symlink():
        raise ValueError(f"Refusing symlinked index DB path: {target_db}")
    if target_db.parent.name in {".mycelium", ".living"} and target_db.parent.is_symlink():
        raise ValueError(f"Refusing symlinked index DB directory: {target_db.parent}")
    if repo_root is not None:
        abs_db = Path(os.path.abspath(target_db))
        for root_cand in (repo_root, repo_root.resolve()):
            abs_root = Path(os.path.abspath(root_cand))
            try:
                rel = abs_db.relative_to(abs_root)
            except ValueError:
                continue
            cur = abs_root
            for part in rel.parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    raise ValueError(f"Refusing symlinked index DB directory: {cur}")


def _normalize_path_anchor(raw: str) -> str:
    val = raw.strip().strip("`'\".,;:()[]{}<>")
    val = val.replace("\\", "/")
    while val.startswith("./"):
        val = val[2:]
    while "//" in val:
        val = val.replace("//", "/")
    return val.lower()


def _path_suffixes(norm_path: str, min_segments: int = 2) -> list[str]:
    parts = [p for p in norm_path.split("/") if p]
    if len(parts) < min_segments:
        return []
    out: list[str] = []
    for start in range(1, len(parts) - min_segments + 1):
        out.append("/".join(parts[start:]))
    return out


_KNOWN_PATH_PREFIXES = frozenset(
    {
        "src", "lib", "bin", "scripts", "tools", "tests", "test", "docs", "doc",
        "skills", "hooks", "templates", "data", "config", "configs", "packages",
        "apps", "services", "api", "cmd", "pkg", "internal", "include", "etc",
        "usr", "var", "tmp", "opt", "home", "users", "volumes",
    }
)

_QUERY_FILE_EXTS = frozenset(
    {
        "py", "sh", "md", "js", "ts", "tsx", "jsx", "rs", "go", "gz", "bz2",
        "xz", "zst", "txt", "log", "json", "yaml", "yml", "toml", "ini", "cfg",
    }
)


def _is_valid_path_anchor(norm: str) -> bool:
    if not norm or "/" not in norm:
        return False
    if norm.startswith(("http://", "https://", "file://", "mailto:", "dev/null")):
        return False
    if norm.startswith((".living/", ".mycelium/", ".git/")):
        return False
    if "/.living/" in norm or "/.mycelium/" in norm or "/.git/" in norm:
        return False
    parts = [p for p in norm.split("/") if p]
    if len(parts) < 2:
        return False
    if all(p.isdigit() for p in parts):
        return False
    if all(len(p) <= 2 for p in parts):
        return False
    if not any(len(p) >= 3 and re.search(r"[a-z]", p) for p in parts):
        return False
    if norm in {
        "true/false", "read/write", "before/after", "input/output",
        "yes/no", "on/off", "and/or", "pass/fail", "old/new",
        "scripts/data", "files/dirs", "learnings/decisions",
    }:
        return False
    leaf = parts[-1]
    has_ext = bool(re.search(r"\.[a-z0-9]{1,8}$", leaf))
    has_dot_or_underscore = any(p.startswith(".") or "_" in p for p in parts)
    if (
        len(parts) == 2
        and not has_ext
        and not has_dot_or_underscore
        and parts[0] not in _KNOWN_PATH_PREFIXES
    ):
        return False
    return True


_GENERIC_EXCEPTION_NAMES = frozenset(
    {k.lower() for k, v in vars(_builtins).items() if isinstance(v, type) and issubclass(v, BaseException)}
    | {"error", "exception", "warning", "fault", "failure", "timeout", "httperror", "urlerror"}
)


def _is_valid_symbol_anchor(raw: str) -> bool:
    s = raw.strip()
    if len(s) < 5 or len(s) > 70:
        return False
    if " " in s or "\t" in s:
        return False
    low = s.lower()
    if low in _GENERIC_SYMBOLS or low in _STOPWORDS or low in _GENERIC_EXCEPTION_NAMES:
        return False
    if low.startswith(("http://", "https://", "--")):
        return False
    if re.fullmatch(r"[\d._:/-]+", s):
        return False
    has_sep = any(ch in s for ch in ("_", ".", "::", "="))
    has_camel = bool(re.search(r"[a-z][A-Z]", s)) or bool(_CAMEL_ERROR_RE.fullmatch(s))
    has_hyphen_ident = "-" in s and bool(re.search(r"[a-z]", low)) and len(s) >= 8
    return has_sep or has_camel or has_hyphen_ident


def _scan_repo_tree(repo_root: Path, max_files: int = 25000) -> dict[str, Any]:
    """Measure per-basename and 2-segment suffix multiplicity in the repo."""
    rel_paths: list[str] = []
    used_git = False
    if (repo_root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "ls-files", "-z"],
                capture_output=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                used_git = True
                for raw_item in proc.stdout.split(b"\x00"):
                    if not raw_item:
                        continue
                    rel = raw_item.decode("utf-8", errors="replace").replace("\\", "/").lower()
                    if rel.startswith((".living/", ".mycelium/", ".git/")):
                        continue
                    rel_paths.append(rel)
                    if len(rel_paths) >= max_files:
                        break
        except (OSError, subprocess.TimeoutExpired):
            used_git = False

    if not used_git:
        try:
            for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames if d not in _SKIP_WALK_DIRS and not d.startswith(".")
                )
                rel_dir = Path(dirpath).relative_to(repo_root).as_posix()
                prefix = "" if rel_dir == "." else rel_dir.lower() + "/"
                for fn in filenames:
                    rel_paths.append(f"{prefix}{fn.lower()}")
                    if len(rel_paths) >= max_files:
                        break
                if len(rel_paths) >= max_files:
                    break
        except OSError:
            pass

    base_paths: dict[str, set[str]] = {}
    suf2_paths: dict[str, set[str]] = {}
    suf3_paths: dict[str, set[str]] = {}
    for rp in rel_paths:
        parts = [p for p in rp.split("/") if p]
        if not parts:
            continue
        base_paths.setdefault(parts[-1], set()).add(rp)
        if len(parts) >= 2:
            suf2_paths.setdefault("/".join(parts[-2:]), set()).add(rp)
        if len(parts) >= 3:
            suf3_paths.setdefault("/".join(parts[-3:]), set()).add(rp)

    ambiguous_basenames = sorted(k for k, ps in base_paths.items() if len(ps) > 1)
    ambiguous_suffix2 = sorted(k for k, ps in suf2_paths.items() if len(ps) > 1)

    suffix_to_unique_path: dict[str, str] = {}
    for suf, ps in suf2_paths.items():
        if len(ps) == 1:
            canon = next(iter(ps))
            if suf != canon:
                suffix_to_unique_path[suf] = canon
    for suf, ps in suf3_paths.items():
        if len(ps) == 1:
            canon = next(iter(ps))
            if suf != canon:
                suffix_to_unique_path[suf] = canon

    return {
        "scanned_files": len(rel_paths),
        "rel_paths_set": frozenset(rel_paths),
        "ambiguous_basenames": frozenset(ambiguous_basenames),
        "ambiguous_suffix2": frozenset(ambiguous_suffix2),
        "suffix_to_unique_path": suffix_to_unique_path,
    }


def extract_anchors(
    text: str,
    *,
    include_bare_idents: bool = True,
    ambiguous_basenames: frozenset[str] = frozenset(),
    ambiguous_suffix2: frozenset[str] = frozenset(),
    suffix_to_unique_path: dict[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    """Extract deterministic (kind, value_norm, value_raw) anchors from text."""
    cleaned = _strip_comments(text)
    cleaned = re.sub(r"(?m)^\s*(?:[-*]\s*)?\*\*[^*\n]{1,50}?\*\*\s*:", " ", cleaned)
    cleaned = re.sub(r"(?m)^\s*(?:[-*]\s*)?\*\*[^*\n]{1,50}?:\*\*", " ", cleaned)
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str, str]] = []
    suffix_map = suffix_to_unique_path or {}

    def add(kind: str, raw: str, norm: str) -> None:
        if not norm or (kind, norm) in seen:
            return
        seen.add((kind, norm))
        out.append((kind, norm, raw))

    def add_path_with_suffixes(raw_path: str, norm_path: str) -> None:
        add("path", raw_path, norm_path)
        all_paths = [norm_path]
        canon = suffix_map.get(norm_path)
        if canon and canon != norm_path:
            add("path", canon, canon)
            all_paths.append(canon)
        for p_item in all_paths:
            for suf in _path_suffixes(p_item, min_segments=2):
                seg_cnt = suf.count("/") + 1
                if seg_cnt == 2 and suf in ambiguous_suffix2:
                    continue
                add("path_suffix", suf, suf)

    no_urls = re.sub(r"https?://\S+", " ", cleaned)

    for m in _PATH_RE.finditer(no_urls):
        raw = m.group(1)
        norm = _normalize_path_anchor(raw)
        if _is_valid_path_anchor(norm) and ".." not in norm:
            add_path_with_suffixes(raw, norm)
            leaf = norm.rsplit("/", 1)[-1]
            if (
                "." in leaf
                and ".." not in leaf
                and leaf not in _GENERIC_FILENAMES
                and leaf not in ambiguous_basenames
            ):
                add("file", raw.rsplit("/", 1)[-1], leaf)

    for m in _FILE_EXT_RE.finditer(no_urls):
        raw = m.group(1)
        norm = raw.strip().lower()
        if ".." in norm:
            continue
        if (
            norm not in _GENERIC_FILENAMES
            and norm not in ambiguous_basenames
            and len(norm) >= 5
        ):
            add("file", raw, norm)

    for m in _BACKTICK_RE.finditer(no_urls):
        tok = m.group(1).strip()
        if "/" in tok:
            pnorm = _normalize_path_anchor(tok)
            if _is_valid_path_anchor(pnorm) and ".." not in pnorm:
                add_path_with_suffixes(tok, pnorm)
                continue
        if (
            _FILE_EXT_RE.fullmatch(tok)
            and ".." not in tok
            and tok.lower() not in _GENERIC_FILENAMES
            and tok.lower() not in ambiguous_basenames
        ):
            add("file", tok, tok.lower())
            continue
        sym = tok.rstrip("()")
        if "=" in sym and not sym.startswith("="):
            lhs = sym.split("=", 1)[0].strip()
            if _is_valid_symbol_anchor(lhs):
                add("symbol", lhs, lhs.lower())
        if _is_valid_symbol_anchor(sym):
            add("symbol", sym, sym.lower())

    if include_bare_idents:
        file_norms = {n for k, n, _ in out if k == "file"}
        for m in _CODE_IDENT_RE.finditer(no_urls):
            tok = m.group(1)
            low = tok.lower()
            if low in file_norms or any(fn.startswith(low + ".") for fn in file_norms):
                continue
            if _is_valid_symbol_anchor(tok):
                add("symbol", tok, low)
        for m in _CAMEL_ERROR_RE.finditer(no_urls):
            tok = m.group(1)
            low = tok.lower()
            if low in _GENERIC_EXCEPTION_NAMES or not _is_valid_symbol_anchor(tok):
                continue
            add("symbol", tok, low)
        for m in _DOTTED_API_RE.finditer(no_urls):
            tok = m.group(1)
            lhs, rhs = tok.split(".", 1)
            if (
                lhs in _NON_API_DOT_PREFIXES
                or rhs in _NON_API_DOT_SUFFIXES
                or tok.lower() in file_norms
            ):
                continue
            if _is_valid_symbol_anchor(tok):
                add("symbol", tok, tok.lower())

    for m in _ERROR_LINE_RE.finditer(no_urls):
        # Inside a code span (an odd number of backticks earlier on its line, and the match
        # ends at the closing one) the error is the lesson's literal copy: keep it whole.
        line_start = no_urls.rfind("\n", 0, m.start()) + 1
        literal = (no_urls[m.end():m.end() + 1] == "`"
                   and no_urls.count("`", line_start, m.start()) % 2 == 1)
        err = _error_anchor(m.group(0), literal)
        if len(err) >= 8:
            add("error", err, err.lower())

    return out


def _expand_tags(tags: list[str]) -> str:
    tokens: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        clean = tag.strip().strip("#`[]").lower()
        if not clean:
            continue
        if clean not in seen:
            seen.add(clean)
            tokens.append(clean)
        for part in re.split(r"[-_/:.]+", clean):
            if len(part) >= 2 and part not in seen:
                seen.add(part)
                tokens.append(part)
    return " ".join(tokens)


def _locate_field_line(body_lines: list[str], field_names: tuple[str, ...]) -> tuple[int, str] | None:
    """(index into body_lines, value) of the one line the field parser reads, else None.

    This is the single locator for a bold field: `_extract_field_value` reads through
    it, and writers that change a field (global triage) use it to find the same line.
    """
    names_rx = "|".join(re.escape(n) for n in field_names)
    rx = re.compile(
        rf"^\s*(?:[-*]\s*)?\*\*(?:{names_rx})\*\*\s*:\s*(.+?)\s*$",
        re.IGNORECASE,
    )
    rx_colon_inside = re.compile(
        rf"^\s*(?:[-*]\s*)?\*\*(?:{names_rx}):\*\*\s*(.+?)\s*$",
        re.IGNORECASE,
    )
    rx_all_bold = re.compile(
        rf"^\s*(?:[-*]\s*)?\*\*(?:{names_rx})\s*:\s*(.+?)\*\*\s*$",
        re.IGNORECASE,
    )
    for lineno, line, indent in fences.visible_lines(body_lines):
        if indent >= 4:
            continue
        m = rx.match(line) or rx_colon_inside.match(line) or rx_all_bold.match(line)
        if m:
            val = m.group(1).strip()
            if val:
                return lineno - 1, val
    return None


def _extract_field_value(body_lines: list[str], field_names: tuple[str, ...]) -> str:
    """Extract value of first matching markdown bold field (e.g. **Rule**: ... or **Rule: ...**)."""
    hit = _locate_field_line(body_lines, field_names)
    return hit[1] if hit else ""


def _collect_bold_fields(body_lines: list[str]) -> list[tuple[str, str]]:
    """Collect both line-start and inline `**Key**: value` / `**Key: value**` fields cleanly."""
    line_rx = re.compile(r"^\s*(?:[-*]\s*)?\*\*([^*\n]{2,60}?)(?::\*\*|\*\*\s*:)\s*(.+?)\s*$")
    line_all_bold_rx = re.compile(r"^\s*(?:[-*]\s*)?\*\*([^*\n:]{2,50}?)\s*:\s*(.+?)\*\*\s*$")
    inline_rx = re.compile(r"\*\*([A-Za-z][^*\n]{1,45}?)(?::\*\*|\*\*\s*:)\s*([^\n]+)")
    fields: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for _, line, indent in fences.visible_lines(body_lines):
        if indent >= 4:
            continue
        m = line_rx.match(line) or line_all_bold_rx.match(line)
        if m:
            key = re.sub(r"\s+", " ", m.group(1)).strip().rstrip(":").lower()
            val = m.group(2).strip()
            if key and val and (key, val) not in seen:
                seen.add((key, val))
                fields.append((key, val))
            continue
        for im in inline_rx.finditer(line):
            key = re.sub(r"\s+", " ", im.group(1)).strip().rstrip(":").lower()
            val = im.group(2).strip()
            if key and val and (key, val) not in seen:
                seen.add((key, val))
                fields.append((key, val))
    return fields


def _field_intent_rank(key: str) -> tuple[int, int]:
    """Return (tier_score, specificity_bonus) for generic bold field ranking."""
    if key in _METADATA_ONLY_KEYS:
        return (0, 0)
    for idx, hint in enumerate(_TIER1_HINTS):
        if hint in key:
            return (30, len(_TIER1_HINTS) - idx)
    for idx, hint in enumerate(_TIER2_HINTS):
        if hint in key:
            return (20, len(_TIER2_HINTS) - idx)
    for idx, hint in enumerate(_TIER3_HINTS):
        if hint in key:
            return (10, len(_TIER3_HINTS) - idx)
    return (0, 0)


def _clip_word(text: str, limit: int = 360) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (cut or s[:limit].rstrip()) + "..."


_LEADING_BOLD_LABEL_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*\*[A-Za-z0-9 _/-]{2,40}?(?::\*\*|\*\*\s*:)\s*"
)


def _clean_rule_text(text: str) -> str:
    """Strip leading markdown label wrappers and collapse whitespace."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    while True:
        stripped = _LEADING_BOLD_LABEL_RE.sub("", s, count=1).strip()
        if stripped == s:
            break
        s = stripped
    return s


def _summarize_rule(title: str, body: str) -> str:
    lines = body.splitlines()
    fields = _collect_bold_fields(lines)
    ranked: list[tuple[int, int, int, str, str]] = []
    for pos, (key, val) in enumerate(fields):
        tier, bonus = _field_intent_rank(key)
        if tier > 0:
            clean_val = _clean_rule_text(val)
            if clean_val and not clean_val.endswith(":"):
                ranked.append((tier, bonus, -pos, key, clean_val))

    if ranked:
        ranked.sort(reverse=True)
        top_tier = ranked[0][0]
        top_val = ranked[0][4]
        # If multiple prescriptive Tier-1 fields exist (e.g. Actual root cause +
        # Correction), combine top two when concise so the fix isn't separated from cause.
        if top_tier == 30 and len(ranked) > 1 and ranked[1][0] == 30:
            second_key, second_val = ranked[1][3], ranked[1][4]
            if second_val not in top_val and len(top_val) + len(second_val) <= 340:
                return _clip_word(f"{top_val} ({second_key}: {second_val})", 360)
        return _clip_word(top_val, 360)

    # Fallback: first non-header, non-metadata prose line(s)
    collected: list[str] = []
    for _, line, indent in fences.visible_lines(lines):
        if indent >= 4:
            continue
        s = line.strip()
        if not s or s.startswith("#") or s == "---":
            continue
        if re.match(
            r"^(?:[-*]\s*)?\*\*(?:Category|Tags|Source|Date|Context|mitigation_type|"
            r"structural_mitigation_candidate|Supersedes|Status)\b",
            s,
            re.IGNORECASE,
        ):
            continue
        if re.match(r"^(?:source|tags)\s*:", s, re.IGNORECASE):
            continue
        cleaned_line = _clean_rule_text(re.sub(r"^[-*]\s+", "", s))
        if not cleaned_line:
            continue
        collected.append(cleaned_line)
        total_len = sum(len(c) for c in collected)
        if total_len >= 240 and not cleaned_line.endswith(":"):
            break
        if total_len >= 340:
            break
    # Drop trailing dangling-colon header if other content was collected
    if len(collected) > 1 and collected[0].endswith(":"):
        collected = collected[1:]
    elif len(collected) == 1 and collected[0].endswith(":"):
        collected = [title]
    joined = " ".join(collected).strip() or title
    return _clip_word(joined, 360)


def _read_living_text(path: Path) -> str:
    """Read a `.living/` source, dropping a leading UTF-8 byte-order mark.

    Editors on Windows add one; left in place it glues to the first line, so a
    first `### ` heading would not start with `#` and its entry would vanish.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    return text[1:] if text.startswith("﻿") else text


def _blank_html_comments(lines: list[str], fenced_flags: list[bool]) -> list[str]:
    """Return `lines` with HTML comment text (`<!-- ... -->`) blanked out.

    A comment may span several lines; a retired entry kept inside one for
    history is not an entry. Line count and fenced lines are unchanged, so
    `<!--` inside a code fence opens nothing.
    """
    out: list[str] = []
    in_comment = False
    for line, fenced in zip(lines, fenced_flags):
        if fenced and not in_comment:
            out.append(line)
            continue
        kept: list[str] = []
        pos = 0
        while pos <= len(line):
            if in_comment:
                end = line.find("-->", pos)
                if end < 0:
                    break
                in_comment, pos = False, end + 3
            else:
                start = line.find("<!--", pos)
                if start < 0:
                    kept.append(line[pos:])
                    break
                kept.append(line[pos:start])
                in_comment, pos = True, start + 4
        out.append("".join(kept))
    return out


def _parse_single_file(
    path: Path | None,
    source_file: str,
    prefix: str,
    *,
    repo_tree: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    stats = {
        "canonical_entries": 0,
        "legacy_entries": 0,
        "bullet_entries": 0,
        "skipped_sections": 0,
    }
    if path is None or not path.is_file():
        return [], stats

    tree = repo_tree or {}
    amb_base: frozenset[str] = tree.get("ambiguous_basenames", frozenset())
    amb_suf2: frozenset[str] = tree.get("ambiguous_suffix2", frozenset())
    suf_map: dict[str, str] = tree.get("suffix_to_unique_path", {})

    raw_lines = _read_living_text(path).splitlines()
    fenced_flags = [fenced for _, fenced in fences.mark_fenced(raw_lines)]
    raw_lines = _blank_html_comments(raw_lines, fenced_flags)

    # Pass 1: find all candidate entry header line indices (0-based)
    headers: list[tuple[int, int, str, str]] = []  # (idx, level, raw_heading, id_kind)
    for idx, line in enumerate(raw_lines):
        if fenced_flags[idx]:
            continue
        s = line.rstrip()
        if source_file == "conventions":
            # Conventions are `## Title` entries, as generate_index and the
            # SessionStart count read them; a `###` is a subsection of one.
            if s.startswith("## "):
                headers.append((idx, 2, s[3:].strip(), "canonical"))
        elif s.startswith("### "):
            headers.append((idx, 3, s[4:].strip(), "canonical"))
        elif s.startswith("## "):
            heading = s[3:].strip()
            headers.append((idx, 2, heading, "legacy"))

    # Track line ranges claimed by accepted ### / ## entries so bullet-dated
    # extraction only scans unclaimed regions (zero double-counting).
    claimed = [False] * len(raw_lines)
    entries: list[dict[str, Any]] = []
    canonical_count = 0

    for pos, (idx, level, heading, kind) in enumerate(headers):
        end_idx = headers[pos + 1][0] if pos + 1 < len(headers) else len(raw_lines)
        block_lines = raw_lines[idx:end_idx]
        while block_lines and not block_lines[-1].strip():
            block_lines.pop()
        body_text = "\n".join(block_lines)
        body_lines_only = block_lines[1:]
        body_only = "\n".join(body_lines_only)

        if kind == "legacy":
            if _BOILERPLATE_H2_RE.match(heading):
                continue
            has_date = bool(
                _LEADING_DATE_RE.match(heading) or _TRAILING_DATE_RE.search(heading)
            )
            has_id = bool(_ENTRY_ID_HEAD_RE.match(heading))
            has_corr = bool(_SUPERSEDES_HEADING_RE.search(heading))
            has_meta = bool(_LEGACY_ENTRY_SIGNAL_RE.search(body_text))
            next_is_h3 = pos + 1 < len(headers) and headers[pos + 1][1] == 3

            # Compute non-whitespace non-fenced prose chars
            non_fenced_chars = sum(
                len(re.sub(r"\s+", "", ln))
                for _, ln, _ in fences.visible_lines(body_lines_only)
            )
            has_prose = non_fenced_chars >= 60

            if next_is_h3 and not (has_date or has_id or has_corr or has_meta or non_fenced_chars >= 60):
                # Pure section container header above ### children: neither an entry nor data loss.
                continue

            # If this is a bullet-list section header without its own entry signals
            # whose body consists mainly of dated bullets, let bullet parser handle items.
            bullet_dated_lines = sum(
                1 for _, ln, _ in fences.visible_lines(body_lines_only)
                if _BULLET_DATED_RE.match(ln)
            )
            if bullet_dated_lines >= 2 and not (has_date or has_id or has_corr or has_meta):
                continue

            if not (has_date or has_id or has_corr or has_meta or has_prose):
                if non_fenced_chars > 0:
                    stats["skipped_sections"] += 1
                continue

        for k in range(idx, end_idx):
            claimed[k] = True

        date, clean_title = gi.split_entry_date_and_title(heading)
        if not date:
            dm_head = _TRAILING_DATE_RE.search(heading)
            if dm_head:
                date = dm_head.group(1)
                clean_title = _TRAILING_DATE_RE.sub("", clean_title or heading).strip()
            else:
                date_field = _extract_field_value(body_lines_only, ("Date",))
                dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", date_field)
                if dm:
                    date = dm.group(1)

        if kind == "canonical":
            canonical_count += 1
            entry_id = f"{prefix}-{canonical_count}"
            stats["canonical_entries"] += 1
        else:
            entry_id = f"{prefix}-legacy-{idx + 1}"
            stats["legacy_entries"] += 1

        tags: list[str] = []
        for l_idx in range(idx + 1, end_idx):
            if fenced_flags[l_idx]:
                continue
            parsed_tags = gi.parse_tag_line(raw_lines[l_idx].rstrip())
            if parsed_tags:
                tags = parsed_tags
                break
        if not tags:
            tag_val = _extract_field_value(body_lines_only, ("Tags",))
            if tag_val:
                raw_t = tag_val.strip()
                if raw_t.startswith("[") and raw_t.endswith("]"):
                    raw_t = raw_t[1:-1].strip()
                tags = [t.strip() for t in raw_t.split(",") if t.strip()]

        mitigation = ""
        m_val = _extract_field_value(body_lines_only, ("mitigation_type",))
        if m_val:
            mitigation = m_val.strip().strip("`*\"'").lower()

        applies_when = _extract_field_value(
            body_lines_only,
            ("Applies when", "Applies to", "When useful", "Scope", "Trigger"),
        )
        not_applies_when = _extract_field_value(
            body_lines_only,
            ("Does NOT apply when", "Out of scope", "Exceptions", "Not applicable when"),
        )
        rule_summary = _summarize_rule(clean_title or heading, body_only)
        explicit_id = _extract_field_value(body_lines_only, ("ID", "Entry ID"))
        authored_status = _parse_authored_status(body_lines_only, heading)
        stable_id = compute_stable_id(source_file, clean_title or heading, date, explicit_id)
        anchors = extract_anchors(
            f"{clean_title or heading}\n{body_only}",
            ambiguous_basenames=amb_base,
            ambiguous_suffix2=amb_suf2,
            suffix_to_unique_path=suf_map,
        )

        entries.append(
            {
                "entry_id": entry_id,
                "stable_id": stable_id,
                "canonical_key": "",
                "source_file": source_file,
                "source_relpath": path.name,
                "date": date,
                "title": clean_title or heading,
                "raw_heading": heading,
                "rule_summary": rule_summary,
                "applies_when": applies_when[:280],
                "not_applies_when": not_applies_when[:280],
                "mitigation_type": mitigation,
                "status": authored_status,
                "liveness": "live",
                "superseded_by": "",
                "tags_raw": ", ".join(tags),
                "tags_expanded": _expand_tags(tags),
                "anchors": anchors,
                "body": body_text,
                "line_no": idx + 1,
                "file_order": 0,  # filled after sorting in file order
            }
        )

    # Pass 3: recover top-level bullet-dated learnings in unclaimed regions
    i = 0
    n_lines = len(raw_lines)
    while i < n_lines:
        if claimed[i] or fenced_flags[i]:
            i += 1
            continue
        line = raw_lines[i]
        bm = _BULLET_DATED_RE.match(line)
        if not bm:
            i += 1
            continue
        b_date = bm.group(1) or bm.group(4) or ""
        b_title_head = (bm.group(2) or bm.group(5) or "").strip()
        b_extra = (bm.group(3) or "").strip()
        block = [line]
        j = i + 1
        while j < n_lines and not claimed[j] and not fenced_flags[j]:
            nxt = raw_lines[j]
            if not nxt.strip():
                break
            if nxt.startswith(("#", "- ", "* ")):
                break
            block.append(nxt.strip())
            j += 1
        full_bullet = " ".join(
            [re.sub(r"^\s*[-*]\s+", "", block[0])] + block[1:]
        ).strip()
        if len(full_bullet) >= 40:
            title_src = b_title_head or full_bullet
            title_clean = _clip_word(title_src.rstrip(":."), 110)
            summary_src = f"{b_title_head}: {b_extra}".strip(": ") if b_extra else full_bullet
            if len(block) > 1:
                summary_src = full_bullet
            inline_tags = re.findall(r"(?<!\S)#([A-Za-z0-9][A-Za-z0-9_-]{1,30})", full_bullet)
            anchors = extract_anchors(
                full_bullet,
                ambiguous_basenames=amb_base,
                ambiguous_suffix2=amb_suf2,
                suffix_to_unique_path=suf_map,
            )
            stats["bullet_entries"] += 1
            entries.append(
                {
                    "entry_id": f"{prefix}-bullet-{i + 1}",
                    "stable_id": compute_stable_id(source_file, title_clean, b_date),
                    "canonical_key": "",
                    "source_file": source_file,
                    "source_relpath": path.name,
                    "date": b_date,
                    "title": title_clean,
                    "raw_heading": b_title_head or title_clean,
                    "rule_summary": _clip_word(summary_src, 360),
                    "applies_when": "",
                    "not_applies_when": "",
                    "mitigation_type": "",
                    "status": "active",
                    "liveness": "live",
                    "superseded_by": "",
                    "tags_raw": ", ".join(inline_tags),
                    "tags_expanded": _expand_tags(inline_tags),
                    "anchors": anchors,
                    "body": "\n".join(block),
                    "line_no": i + 1,
                    "file_order": 0,
                }
            )
        i = j

    entries.sort(key=lambda e: e["line_no"])
    for order, entry in enumerate(entries, start=1):
        entry["file_order"] = order

    return entries, stats


def _norm_title_words(text: str) -> set[str]:
    return {
        w
        for w in re.findall(r"[a-z0-9]{3,}", text.lower())
        if w not in _STOPWORDS
    }


def resolve_supersessions(entries: list[dict[str, Any]]) -> None:
    """Mark superseded entries using relation-aware grammar across all files."""
    global_id_map = {e["entry_id"].upper(): e for e in entries}
    by_source: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_source.setdefault(entry["source_file"], []).append(entry)

    for entry in entries:
        raw_targets: list[str] = []
        hm = _SUPERSEDES_HEADING_RE.search(entry["raw_heading"])
        if hm:
            htarget = hm.group(1) or hm.group(2) or ""
            if htarget.strip():
                raw_targets.append(htarget.strip().strip("\"'`"))
        for _, line, indent in fences.visible_lines(entry["body"].splitlines()):
            if indent >= 4:
                continue
            lm = _SUPERSEDES_LINE_RE.match(line)
            if lm:
                raw_targets.append(lm.group(1).strip().strip("\"'`"))

        same_group = by_source.get(entry["source_file"], [])

        for raw_target in raw_targets:
            if not raw_target or _NEGATION_PREFIX_RE.match(raw_target):
                continue

            # `;` separates references, but a title may contain one (the writer
            # accepts it): the whole value is one reference when it is exactly
            # the title of an earlier entry in the same file.
            clauses = raw_target.split(";")
            if len(clauses) > 1:
                whole = re.sub(r"^\[?\d{4}-\d{2}-\d{2}\]?\s*[-:—]*\s*", "", raw_target).strip().casefold()
                if any(
                    p["file_order"] < entry["file_order"] and p["title"].casefold() == whole
                    for p in same_group
                ):
                    clauses = [raw_target]
            for clause in clauses:
                target = clause.strip().strip("\"'`")
                if not target or _NON_REPLACING_PREFIX_RE.match(target):
                    continue

                # 1. Explicit ID reference across unified graph (e.g. L-42, D-12, L-legacy-99)
                for id_match in re.findall(r"\b([LD]-(?:legacy-|bullet-)?\d+)\b", target, re.I):
                    prior = global_id_map.get(id_match.upper())
                    if prior is None or prior is entry:
                        continue
                    same_file_ok = (
                        prior["source_file"] == entry["source_file"]
                        and prior["file_order"] < entry["file_order"]
                    )
                    cross_file_ok = (
                        prior["source_file"] != entry["source_file"]
                        and (not prior["date"] or not entry["date"] or prior["date"] <= entry["date"])
                    )
                    if same_file_ok or cross_file_ok:
                        prior["status"] = "superseded"
                        prior["superseded_by"] = entry["entry_id"]

                # 2. Title match against earlier entries in the same source file.
                # Rank every qualifying earlier entry rather than taking the
                # first hit: a cited date that agrees beats one that does not,
                # an exact title beats a substring beats word overlap, a closer
                # length beats a looser one, and a later entry breaks ties.
                date_m = re.match(r"^\[?(\d{4}-\d{2}-\d{2})\]?", target)
                cited_date = date_m.group(1) if date_m else ""
                clean_target = re.sub(r"^\[?\d{4}-\d{2}-\d{2}\]?\s*[-:—]*\s*", "", target).strip()
                t_cf = clean_target.casefold()
                t_words = _norm_title_words(clean_target)
                if len(t_cf) < 10 and not t_words:
                    continue

                best_prior: dict[str, Any] | None = None
                best_rank: tuple[Any, ...] | None = None
                for prior in same_group:
                    if prior["file_order"] >= entry["file_order"]:
                        continue
                    p_cf = prior["title"].casefold()
                    if p_cf == t_cf:
                        kind, closeness = 3, 1.0
                    elif len(t_cf) >= 14 and (t_cf in p_cf or p_cf in t_cf):
                        shorter, longer = sorted((len(t_cf), len(p_cf)))
                        kind, closeness = 2, shorter / longer if longer else 0.0
                    else:
                        p_words = _norm_title_words(prior["title"])
                        if not (len(t_words) >= 3 and len(p_words) >= 3):
                            continue
                        inter = len(t_words & p_words)
                        union = len(t_words | p_words)
                        jaccard = inter / union if union else 0.0
                        recall = inter / min(len(t_words), len(p_words))
                        if not (jaccard >= 0.55 and recall >= 0.70):
                            continue
                        kind, closeness = 1, jaccard
                    date_agrees = 1 if cited_date and prior.get("date") == cited_date else 0
                    rank = (date_agrees, kind, closeness, prior["file_order"])
                    if best_rank is None or rank > best_rank:
                        best_rank = rank
                        best_prior = prior

                if best_prior is not None:
                    best_prior["status"] = "superseded"
                    best_prior["superseded_by"] = entry["entry_id"]


def finding_number(fid: str) -> int | None:
    """The number in a finding ID (`F-002` and `F-2` are both 2), else None."""
    m = re.fullmatch(r"F-0*(\d+)", fid.strip(), re.IGNORECASE)
    return int(m.group(1)) if m else None


def _iter_finding_files(living_dir: Path) -> list[Path]:
    """Return validated non-index finding markdown files inside `.living/findings/`."""
    fdir = living_dir / "findings"
    if fdir.is_symlink():
        raise ValueError(f"Refusing symlinked findings dir: {fdir}")
    if not fdir.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(fdir.iterdir()):
        if p.name.startswith(".") or p.suffix.lower() != ".md":
            continue
        if p.name in {"INDEX.md", "FINDINGS_REGISTRY.md"}:
            continue
        if p.is_symlink():
            raise ValueError(f"Refusing symlinked finding source: {p}")
        if p.is_file():
            out.append(p)
    return out


def _parse_finding_file(
    path: Path,
    fidx: int,
    *,
    repo_tree: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Parse a `.living/findings/*.md` writeup cleanly.

    Priority order:
      1. Canonical ``## F-NNN: ...`` blocks (written by ``record_living_entry.py``)
      2. Explicitly dated ``### [YYYY-MM-DD] ...`` (or ``### ID: ...``) blocks
      3. Single document-level entry titled by the first ``#`` H1 (or filename stem).
    """
    stats = {"canonical_entries": 0, "legacy_entries": 0, "bullet_entries": 0, "skipped_sections": 0}
    if not path.is_file():
        return [], stats

    tree = repo_tree or {}
    amb_base: frozenset[str] = tree.get("ambiguous_basenames", frozenset())
    amb_suf2: frozenset[str] = tree.get("ambiguous_suffix2", frozenset())
    suf_map: dict[str, str] = tree.get("suffix_to_unique_path", {})
    prefix = f"F{fidx}"
    relpath = f"findings/{path.name}"

    raw_text = _read_living_text(path)
    raw_lines = raw_text.splitlines()
    fenced_flags = [fenced for _, fenced in fences.mark_fenced(raw_lines)]

    canonical_f_h2: list[tuple[int, str, str, str]] = []  # (idx, fid, clean_title, raw_heading)
    all_h2_indices: list[int] = []
    dated_h3: list[tuple[int, str]] = []
    h1_line_no = 1
    h1_heading = ""
    for idx, line in enumerate(raw_lines):
        if fenced_flags[idx]:
            continue
        s = line.rstrip()
        if s.startswith("# ") and not h1_heading:
            h1_heading = s[2:].strip()
            h1_line_no = idx + 1
        elif s.startswith("## "):
            all_h2_indices.append(idx)
            h2_text = s[3:].strip()
            fm = _FINDING_F_H2_RE.match(h2_text)
            if fm:
                fid_tok = fm.group(1).upper()
                title_part = (fm.group(2) or "").strip() or h2_text
                canonical_f_h2.append((idx, fid_tok, title_part, h2_text))
        elif s.startswith("### "):
            h_text = s[4:].strip()
            if (
                _LEADING_DATE_RE.match(h_text)
                or _TRAILING_DATE_RE.search(h_text)
                or _ENTRY_ID_HEAD_RE.match(h_text)
            ):
                dated_h3.append((idx, h_text))

    def _build_entry(
        entry_id: str,
        raw_heading: str,
        date_val: str,
        title_val: str,
        body_lines_only: list[str],
        body_full: str,
        line_no: int,
        *,
        fallback_explicit_id: str = "",
    ) -> dict[str, Any]:
        tags: list[str] = []
        for ln in body_lines_only:
            parsed_tags = gi.parse_tag_line(ln.rstrip())
            if parsed_tags:
                tags = parsed_tags
                break
        if not tags:
            tag_val = _extract_field_value(body_lines_only, ("Tags",))
            if tag_val:
                raw_t = tag_val.strip().strip("[]")
                tags = [t.strip() for t in raw_t.split(",") if t.strip()]
        mitigation = ""
        m_val = _extract_field_value(body_lines_only, ("mitigation_type",))
        if m_val:
            mitigation = m_val.strip().strip("`*\"'").lower()
        applies_when = _extract_field_value(
            body_lines_only,
            ("Applies when", "Applies to", "When useful", "Scope", "Trigger"),
        )
        not_applies_when = _extract_field_value(
            body_lines_only,
            ("Does NOT apply when", "Out of scope", "Exceptions", "Not applicable when"),
        )
        summary = _clip_word(_summarize_rule(title_val, "\n".join(body_lines_only)), 240)
        explicit_id = _extract_field_value(body_lines_only, ("ID", "Entry ID")) or fallback_explicit_id
        authored_status = _parse_authored_status(body_lines_only, raw_heading)
        stable_id = compute_stable_id("findings", title_val, date_val, explicit_id)
        anchors = extract_anchors(
            f"{title_val}\n{summary}\n" + "\n".join(body_lines_only),
            ambiguous_basenames=amb_base,
            ambiguous_suffix2=amb_suf2,
            suffix_to_unique_path=suf_map,
        )
        return {
            "entry_id": entry_id,
            "stable_id": stable_id,
            "canonical_key": "",
            "source_file": "findings",
            "source_relpath": relpath,
            "date": date_val,
            "title": title_val,
            "raw_heading": raw_heading,
            "rule_summary": summary,
            "applies_when": applies_when[:280],
            "not_applies_when": not_applies_when[:280],
            "mitigation_type": mitigation or "unknown",
            "status": authored_status,
            "liveness": "live",
            "superseded_by": "",
            "tags_raw": ", ".join(tags),
            "tags_expanded": _expand_tags(tags),
            "anchors": anchors,
            "body": body_full,
            "line_no": line_no,
            "file_order": 0,
        }

    if canonical_f_h2:
        out: list[dict[str, Any]] = []
        for pos, (idx, fid_tok, title_part, heading) in enumerate(canonical_f_h2):
            next_h2 = [h for h in all_h2_indices if h > idx]
            end_idx = next_h2[0] if next_h2 else len(raw_lines)
            block = raw_lines[idx:end_idx]
            while block and not block[-1].strip():
                block.pop()
            date_val, clean_title = gi.split_entry_date_and_title(title_part)
            if not date_val:
                dm = _TRAILING_DATE_RE.search(clean_title)
                if dm:
                    date_val = dm.group(1)
                    clean_title = _TRAILING_DATE_RE.sub("", clean_title).strip()
            if not date_val:
                df = _extract_field_value(block[1:], ("Date",))
                dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", df)
                if dm:
                    date_val = dm.group(1)
            if not date_val:
                for bline in block[1:]:
                    tm = re.match(r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|", bline)
                    if tm:
                        date_val = tm.group(1)
                        break
            stats["canonical_entries"] += 1
            out.append(
                _build_entry(
                    f"{prefix}-{pos + 1}",
                    heading,
                    date_val,
                    clean_title or title_part,
                    block[1:],
                    "\n".join(block),
                    idx + 1,
                    fallback_explicit_id=f"{path.stem}:{fid_tok}",
                )
            )
            out[-1]["authored_fid"] = fid_tok
        return out, stats

    if dated_h3:
        out: list[dict[str, Any]] = []
        for pos, (idx, heading) in enumerate(dated_h3):
            end_idx = dated_h3[pos + 1][0] if pos + 1 < len(dated_h3) else len(raw_lines)
            block = raw_lines[idx:end_idx]
            while block and not block[-1].strip():
                block.pop()
            date_val, clean_title = gi.split_entry_date_and_title(heading)
            if not date_val:
                dm = _TRAILING_DATE_RE.search(heading)
                if dm:
                    date_val = dm.group(1)
                    clean_title = _TRAILING_DATE_RE.sub("", clean_title or heading).strip()
            stats["canonical_entries"] += 1
            out.append(
                _build_entry(
                    f"{prefix}-{pos + 1}",
                    heading,
                    date_val,
                    clean_title or heading,
                    block[1:],
                    "\n".join(block),
                    idx + 1,
                )
            )
        return out, stats

    # Document-level finding writeup (no dated ### entries)
    fallback_title = path.stem.replace("_", " ").replace("-", " ").strip()
    raw_title = h1_heading or fallback_title
    doc_date, doc_title = gi.split_entry_date_and_title(raw_title)
    if not doc_date:
        fm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", path.name)
        if fm:
            doc_date = fm.group(1)
        else:
            df = _extract_field_value(raw_lines[:30], ("Date",))
            dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", df)
            if dm:
                doc_date = dm.group(1)
    title_clean = (doc_title or raw_title).strip()
    bounded_body = raw_text[:1600].strip()
    bounded_lines = bounded_body.splitlines()
    stats["canonical_entries"] += 1
    return (
        [
            _build_entry(
                f"{prefix}-1",
                raw_title,
                doc_date,
                title_clean,
                bounded_lines[1:] if len(bounded_lines) > 1 else bounded_lines,
                bounded_body,
                h1_line_no,
            )
        ],
        stats,
    )


def _parse_living_with_stats(
    living_dir: Path,
    *,
    repo_tree: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    resolved_living = _validate_living_dir(living_dir)
    l_path = _validate_living_source(living_dir, "learnings.md")
    d_path = _validate_living_source(living_dir, "decisions.md")
    c_path = _validate_living_source(living_dir, "conventions.md")
    f_paths = _iter_finding_files(living_dir)
    tree = repo_tree if repo_tree is not None else _scan_repo_tree(resolved_living.parent)

    l_entries, l_stats = _parse_single_file(l_path, "learnings", "L", repo_tree=tree)
    d_entries, d_stats = _parse_single_file(d_path, "decisions", "D", repo_tree=tree)
    c_entries, c_stats = _parse_single_file(c_path, "conventions", "C", repo_tree=tree)
    for ce in c_entries:
        if not ce.get("mitigation_type") or ce.get("mitigation_type") == "unknown":
            ce["mitigation_type"] = "convention"

    f_entries: list[dict[str, Any]] = []
    f_stats = {"canonical_entries": 0, "legacy_entries": 0, "bullet_entries": 0, "skipped_sections": 0}
    parsed_findings: list[tuple[int, Path, list[dict[str, Any]]]] = []
    for fidx, fp in enumerate(f_paths, start=1):
        ents, st = _parse_finding_file(fp, fidx, repo_tree=tree)
        for k in f_stats:
            f_stats[k] += st.get(k, 0)
        parsed_findings.append((fidx, fp, ents))
    # An authored `## F-NNN` keeps its ID, so `--expand F-002` finds it. IDs are
    # project-wide; an authored number already taken by an earlier topic file
    # (older projects numbered per file) is qualified by its topic stem, and a
    # qualified ID already taken gets `#2`, `#3`, ... in file order.
    used_f_nums: set[int] = set()
    used_qualified: set[str] = set()
    for _fidx, fp, ents in parsed_findings:
        for fe in ents:
            fid = str(fe.pop("authored_fid", "") or "").upper()
            num = finding_number(fid)
            if num is None:
                continue
            if num in used_f_nums:
                base = f"{fp.stem}:{fid}"
                qualified, n = base, 1
                while qualified.casefold() in used_qualified:
                    n += 1
                    qualified = f"{base}#{n}"
                used_qualified.add(qualified.casefold())
                fe["entry_id"] = qualified
            else:
                used_f_nums.add(num)
                fe["entry_id"] = fid
    f_canon_seq = 0
    for fidx, _fp, ents in parsed_findings:
        for fe in ents:
            eid = str(fe["entry_id"])
            if re.fullmatch(rf"F{fidx}-\d+", eid):
                f_canon_seq += 1
                while f_canon_seq in used_f_nums:
                    f_canon_seq += 1
                fe["entry_id"] = f"F-{f_canon_seq}"
            fe["file_order"] = len(f_entries) + 1
            f_entries.append(fe)

    entries = l_entries + d_entries + c_entries + f_entries
    resolve_supersessions(entries)

    repo_root = resolved_living.parent
    store_slug = _sanitize_store_slug(repo_root.name)
    seen_stable: dict[str, int] = {}
    rel_paths_set: frozenset[str] = tree.get("rel_paths_set", frozenset())
    scanned_files = int(tree.get("scanned_files", 0) or 0)
    suf_map: dict[str, str] = tree.get("suffix_to_unique_path", {})

    for e in entries:
        base_sid = str(e.get("stable_id") or compute_stable_id(e["source_file"], e["title"], e["date"]))
        cnt = seen_stable.get(base_sid, 0) + 1
        seen_stable[base_sid] = cnt
        sid = base_sid if cnt == 1 else f"{base_sid}-{cnt}"
        e["stable_id"] = sid
        e["canonical_key"] = make_canonical_key("local", store_slug, sid)

        liveness = "live"
        if scanned_files > 0:
            concrete_paths = [
                n
                for k, n, _ in e.get("anchors", [])
                if k == "path" and "/" in n and bool(re.search(r"\.[a-z0-9]{1,8}$", n))
            ]
            if concrete_paths:
                any_exists = any(
                    (p in rel_paths_set)
                    or (p in suf_map and suf_map[p] in rel_paths_set)
                    or (repo_root / p).is_file()
                    for p in concrete_paths
                )
                if not any_exists:
                    liveness = "missing_target"
        e["liveness"] = liveness

    all_stats = (l_stats, d_stats, c_stats, f_stats)
    agg_stats = {
        k: sum(s.get(k, 0) for s in all_stats)
        for k in ("canonical_entries", "legacy_entries", "bullet_entries", "skipped_sections")
    }
    return entries, tree, agg_stats


def parse_living_entries(living_dir: Path) -> list[dict[str, Any]]:
    """Parse learnings.md, decisions.md, conventions.md, and findings/*.md safely."""
    entries, _, _ = _parse_living_with_stats(living_dir)
    return entries


sanitize_store_slug = _sanitize_store_slug
parse_authored_status = _parse_authored_status
extract_field_value = _extract_field_value


def parse_learnings_entries(
    learnings_path: Path, repo_root: Path | None = None
) -> list[dict[str, Any]]:
    """Parse ``.living/learnings.md`` with canonical keys and supersession resolution."""
    if not learnings_path.is_file() or learnings_path.is_symlink():
        return []
    entries, _ = _parse_single_file(learnings_path, "learnings", "L", repo_tree=None)
    if not entries:
        return []
    resolve_supersessions(entries)

    resolved_root = (
        repo_root if repo_root is not None else learnings_path.resolve().parents[1]
    )
    store_slug = _sanitize_store_slug(resolved_root.name)
    seen_stable: dict[str, int] = {}
    for entry in entries:
        base_sid = str(
            entry.get("stable_id")
            or compute_stable_id("learnings", entry["title"], entry["date"])
        )
        cnt = seen_stable.get(base_sid, 0) + 1
        seen_stable[base_sid] = cnt
        sid = base_sid if cnt == 1 else f"{base_sid}-{cnt}"
        entry["stable_id"] = sid
        entry["canonical_key"] = make_canonical_key("local", store_slug, sid)
    return entries


def default_db_path(living_dir: Path) -> Path:
    return living_dir.resolve().parent / ".mycelium" / "memory-index.sqlite"


def _source_fingerprints(living_dir: Path) -> dict[str, str]:
    fp: dict[str, str] = {}
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        p = living_dir / name
        if p.is_symlink():
            raise ValueError(f"Refusing symlinked memory source: {p}")
        if p.is_file():
            st = p.stat()
            fp[name] = f"{st.st_mtime_ns}:{st.st_size}"
        else:
            fp[name] = "absent"
    f_parts: list[str] = []
    for fpath in _iter_finding_files(living_dir):
        st = fpath.stat()
        f_parts.append(f"{fpath.name}:{st.st_mtime_ns}:{st.st_size}")
    fp["findings"] = "|".join(f_parts) if f_parts else "absent"
    return fp


def _is_index_fresh(living_dir: Path, db_path: Path) -> bool:
    if not db_path.is_file() or db_path.is_symlink():
        return False
    if db_path.parent.name in {".mycelium", ".living"} and db_path.parent.is_symlink():
        return False
    fp = _source_fingerprints(living_dir)
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return (
        rows.get("schema_version") == SCHEMA_VERSION
        and rows.get("learnings_fp") == fp["learnings.md"]
        and rows.get("decisions_fp") == fp["decisions.md"]
        and rows.get("conventions_fp") == fp["conventions.md"]
        and rows.get("findings_fp") == fp["findings"]
    )


def _populate_connection(
    conn: sqlite3.Connection,
    entries: list[dict[str, Any]],
    fp: dict[str, str],
    repo_tree: dict[str, Any],
    parse_stats: dict[str, int],
) -> dict[str, int]:
    conn.executescript(
        """
        PRAGMA journal_mode = DELETE;
        PRAGMA synchronous = NORMAL;

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE entries (
            entry_id TEXT PRIMARY KEY,
            stable_id TEXT NOT NULL,
            canonical_key TEXT NOT NULL,
            source_file TEXT NOT NULL,
            source_relpath TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL,
            title TEXT NOT NULL,
            rule_summary TEXT NOT NULL,
            applies_when TEXT NOT NULL,
            not_applies_when TEXT NOT NULL,
            mitigation_type TEXT NOT NULL,
            status TEXT NOT NULL,
            liveness TEXT NOT NULL DEFAULT 'live',
            superseded_by TEXT NOT NULL,
            tags_raw TEXT NOT NULL,
            tags_expanded TEXT NOT NULL,
            anchors_json TEXT NOT NULL,
            file_order INTEGER NOT NULL,
            line_no INTEGER NOT NULL,
            body_chars INTEGER NOT NULL
        );
        CREATE INDEX idx_entries_canonical ON entries(canonical_key);

        CREATE TABLE anchors (
            entry_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            value_norm TEXT NOT NULL,
            value_raw TEXT NOT NULL
        );
        CREATE INDEX idx_anchors_lookup ON anchors(kind, value_norm);
        CREATE INDEX idx_anchors_val ON anchors(value_norm);

        CREATE VIRTUAL TABLE entries_fts USING fts5(
            entry_id UNINDEXED,
            title,
            rule_summary,
            body,
            tags_expanded,
            anchors_text,
            tokenize='porter unicode61'
        );
        """
    )

    entry_rows = []
    anchor_rows = []
    fts_rows = []
    superseded_count = 0

    for e in entries:
        if e["status"] != "active":
            superseded_count += 1
        anchors_compact = [[k, n] for k, n, _ in e["anchors"]]
        anchors_text = " ".join(n for _, n, _ in e["anchors"])
        entry_rows.append(
            (
                e["entry_id"],
                e["stable_id"],
                e["canonical_key"],
                e["source_file"],
                e.get("source_relpath") or f"{e['source_file']}.md",
                e["date"],
                e["title"],
                e["rule_summary"],
                e["applies_when"],
                e["not_applies_when"],
                e["mitigation_type"],
                e["status"],
                e.get("liveness", "live"),
                e["superseded_by"],
                e["tags_raw"],
                e["tags_expanded"],
                json.dumps(anchors_compact),
                e["file_order"],
                e["line_no"],
                len(e["body"]),
            )
        )
        for kind, norm, raw in e["anchors"]:
            anchor_rows.append((e["entry_id"], kind, norm, raw))
        fts_rows.append(
            (
                e["entry_id"],
                e["title"],
                e["rule_summary"],
                e["body"],
                e["tags_expanded"],
                anchors_text,
            )
        )

    conn.executemany(
        """
        INSERT INTO entries (
            entry_id, stable_id, canonical_key, source_file, source_relpath, date, title, rule_summary,
            applies_when, not_applies_when, mitigation_type, status, liveness,
            superseded_by, tags_raw, tags_expanded, anchors_json,
            file_order, line_no, body_chars
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        entry_rows,
    )
    conn.executemany(
        "INSERT INTO anchors (entry_id, kind, value_norm, value_raw) VALUES (?, ?, ?, ?)",
        anchor_rows,
    )
    conn.executemany(
        """
        INSERT INTO entries_fts (
            entry_id, title, rule_summary, body, tags_expanded, anchors_text
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        fts_rows,
    )
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        [
            ("schema_version", SCHEMA_VERSION),
            ("learnings_fp", fp["learnings.md"]),
            ("decisions_fp", fp["decisions.md"]),
            ("conventions_fp", fp.get("conventions.md", "absent")),
            ("findings_fp", fp.get("findings", "absent")),
            ("ambiguous_basenames", json.dumps(sorted(repo_tree.get("ambiguous_basenames", ())))),
            ("ambiguous_suffix2", json.dumps(sorted(repo_tree.get("ambiguous_suffix2", ())))),
            ("canonical_entries", str(parse_stats.get("canonical_entries", 0))),
            ("legacy_entries", str(parse_stats.get("legacy_entries", 0))),
            ("bullet_entries", str(parse_stats.get("bullet_entries", 0))),
            ("skipped_sections", str(parse_stats.get("skipped_sections", 0))),
            ("built_at", datetime.now(timezone.utc).isoformat()),
        ],
    )
    conn.commit()
    return {
        "total_entries": len(entries),
        "superseded_entries": superseded_count,
        "anchors_count": len(anchor_rows),
    }


def build_index(
    living_dir: Path,
    db_path: Path | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Compile `.living/` into SQLite FTS5 + anchor sidecar index."""
    resolved_living = _validate_living_dir(living_dir)
    target_db = db_path if db_path is not None else default_db_path(resolved_living)
    _validate_db_path(target_db, repo_root=resolved_living.parent)

    t0 = time.perf_counter()
    if not force and _is_index_fresh(living_dir, target_db):
        conn = sqlite3.connect(f"{Path(target_db).resolve().as_uri()}?mode=ro", uri=True)
        try:
            total = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            superseded = conn.execute(
                "SELECT COUNT(*) FROM entries WHERE status = 'superseded'"
            ).fetchone()[0]
            anchors_cnt = conn.execute("SELECT COUNT(*) FROM anchors").fetchone()[0]
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
        return {
            "rebuilt": False,
            "db_path": str(target_db),
            "db_mode": "disk",
            "total_entries": total,
            "active_entries": total - superseded,
            "superseded_entries": superseded,
            "anchors_count": anchors_cnt,
            "canonical_entries": int(meta.get("canonical_entries", 0)),
            "legacy_entries": int(meta.get("legacy_entries", 0)),
            "bullet_entries": int(meta.get("bullet_entries", 0)),
            "skipped_sections": int(meta.get("skipped_sections", 0)),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    # Fingerprint before parsing: an edit that lands mid-build then leaves the
    # stored fingerprint behind the file, so the next query rebuilds.
    fp = _source_fingerprints(living_dir)
    entries, repo_tree, parse_stats = _parse_living_with_stats(living_dir)

    target_db.parent.mkdir(parents=True, exist_ok=True)
    _validate_db_path(target_db, repo_root=resolved_living.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".memory-index-", suffix=".sqlite.tmp", dir=str(target_db.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            counts = _populate_connection(conn, entries, fp, repo_tree, parse_stats)
        finally:
            conn.close()
        os.replace(str(tmp_path), str(target_db))
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return {
        "rebuilt": True,
        "db_path": str(target_db),
        "db_mode": "disk",
        "total_entries": counts["total_entries"],
        "active_entries": counts["total_entries"] - counts["superseded_entries"],
        "superseded_entries": counts["superseded_entries"],
        "anchors_count": counts["anchors_count"],
        "canonical_entries": parse_stats["canonical_entries"],
        "legacy_entries": parse_stats["legacy_entries"],
        "bullet_entries": parse_stats["bullet_entries"],
        "skipped_sections": parse_stats["skipped_sections"],
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def _tokenize_query(text: str, max_tokens: int = 20) -> list[str]:
    raw_tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,}", text)
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if any(c in tok for c in (".", "-", "_", "/")):
            parts = [p for p in re.split(r"[._/-]+", tok) if p]
            if "." in tok and parts and parts[-1].lower() in _QUERY_FILE_EXTS:
                parts = parts[:-1]
        else:
            parts = [tok]
        for part in parts:
            low = part.lower().strip("._-")
            if len(low) < 3 or low.isdigit() or low in _STOPWORDS:
                continue
            if not re.search(r"[a-z]", low):
                continue
            if low not in seen:
                seen.add(low)
                out.append(low)
                if len(out) >= max_tokens:
                    return out
    return out


def _term_stem_key(term: str) -> str:
    """Canonical stem key to merge morphological variants of one query concept."""
    if len(term) >= 5:
        for suf in ("ing", "ed", "es", "s"):
            if term.endswith(suf) and not (suf == "s" and term.endswith("ss")):
                root = term[: -len(suf)]
                if len(root) >= 4:
                    return root
                break
        if term.endswith("e") and len(term[:-1]) >= 4:
            return term[:-1]
    return term


def _compile_term_patterns(terms: list[str]) -> list[re.Pattern[str]]:
    """Pre-compile word-boundary regexes once per query, merging same-stem variants."""
    grouped_alts: dict[str, list[str]] = {}
    for term in terms:
        if not term:
            continue
        alts = [re.escape(term)]
        if len(term) >= 7:
            alts.append(re.escape(term[:6]) + r"[a-z0-9]*")
        if len(term) >= 5:
            for suf in ("ing", "ed", "es", "s"):
                if term.endswith(suf) and not (suf == "s" and term.endswith("ss")):
                    root = term[: -len(suf)]
                    if len(root) >= 4:
                        alts.append(re.escape(root) + r"[a-z0-9]*")
                    break
            if term.endswith("e") and len(term[:-1]) >= 4:
                alts.append(re.escape(term[:-1]) + r"(?:e|ed|es|ing)")
        key = _term_stem_key(term)
        bucket = grouped_alts.setdefault(key, [])
        for alt in alts:
            if alt not in bucket:
                bucket.append(alt)
    return [
        re.compile(rf"(?<![a-z0-9])(?:{'|'.join(alts)})(?![a-z0-9])")
        for alts in grouped_alts.values()
    ]


def _term_matches_text(term: str, haystack_lower: str) -> bool:
    """Word-boundary lexical match (with safe 6-char stem / suffix folding)."""
    if not term or not haystack_lower:
        return False
    return bool(_compile_term_patterns([term])[0].search(haystack_lower))


def _extract_query_anchors(
    repo_root: Path,
    prompt: str = "",
    files: list[str] | None = None,
    command: str = "",
    error: str = "",
    *,
    ambiguous_basenames: frozenset[str] = frozenset(),
    ambiguous_suffix2: frozenset[str] = frozenset(),
) -> list[tuple[str, str]]:
    """Extract normalized (kind, value_norm) anchors from runtime inputs."""
    anchors: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, norm: str) -> None:
        if norm and (kind, norm) not in seen:
            seen.add((kind, norm))
            anchors.append((kind, norm))

    def add_path_variants(pnorm: str) -> None:
        if not _is_valid_path_anchor(pnorm) or ".." in pnorm:
            return
        add("path", pnorm)
        for suf in _path_suffixes(pnorm, min_segments=2):
            seg_cnt = suf.count("/") + 1
            if seg_cnt == 2 and suf in ambiguous_suffix2:
                continue
            add("path_suffix", suf)

    for f in files or []:
        f_clean = f.strip()
        if not f_clean:
            continue
        p = Path(f_clean)
        candidates = [f_clean]
        if p.is_absolute():
            try:
                candidates.append(str(p.resolve().relative_to(repo_root)))
            except ValueError:
                pass
        for cand in candidates:
            pnorm = _normalize_path_anchor(cand)
            add_path_variants(pnorm)
        bname = p.name.lower()
        if (
            bname
            and "." in bname
            and bname not in _GENERIC_FILENAMES
            and bname not in ambiguous_basenames
        ):
            add("file", bname)

    combined = "\n".join(part for part in (prompt, command, error) if part)
    if combined:
        for kind, norm, _ in extract_anchors(
            combined,
            include_bare_idents=True,
            ambiguous_basenames=ambiguous_basenames,
            ambiguous_suffix2=ambiguous_suffix2,
        ):
            add(kind, norm)
        file_norms = {n for k, n in anchors if k == "file"}
        for tok in re.findall(r"[A-Za-z0-9_.-]{4,70}", combined):
            low = tok.lower().strip(".,:;()'\"")
            if low in _GENERIC_SYMBOLS or low in _STOPWORDS:
                continue
            if (
                "." in low
                and _FILE_EXT_RE.fullmatch(low)
                and low not in _GENERIC_FILENAMES
                and low not in ambiguous_basenames
            ):
                add("file", low)
                file_norms.add(low)
                continue
            if low in file_norms or any(fn.startswith(low + ".") for fn in file_norms):
                continue
            if "_" in low or re.search(r"[a-z][A-Z]", tok):
                add("symbol", low)

    if error:
        for fm in re.findall(r'File\s+"([^"\n]+)"', error):
            fp = Path(fm.strip())
            cands = [fm.strip()]
            if fp.is_absolute():
                try:
                    cands.append(str(fp.resolve().relative_to(repo_root)))
                except (ValueError, OSError):
                    pass
            for cand in cands:
                add_path_variants(_normalize_path_anchor(cand))
            ebn = fp.name.lower()
            if (
                ebn
                and "." in ebn
                and ebn not in _GENERIC_FILENAMES
                and ebn not in ambiguous_basenames
            ):
                add("file", ebn)
        for qtok in re.findall(r"['\"]([A-Za-z_][A-Za-z0-9_.-]{4,60})['\"]", error):
            if _is_valid_symbol_anchor(qtok):
                add("symbol", qtok.lower())

    return anchors


def _anchor_weight(kind: str, mode: str) -> float:
    if mode == "anchor":
        return {"path": 5.5, "error": 5.5, "path_suffix": 4.5, "file": 3.5, "symbol": 2.5}.get(
            kind, 2.0
        )
    return {"path": 5.0, "error": 5.0, "path_suffix": 4.0, "file": 3.2, "symbol": 2.4}.get(
        kind, 1.8
    )


# With ``exact`` set, a clipped lesson keeps at least this much of its title text.
_EXACT_MIN_TITLE_CHARS = 12


def _exact_clip(heading: str, block: str, title: str, avail: int) -> str | None:
    """``block`` cut to ``avail``, or None when that loses the heading or all title text."""
    need = len(heading) + max(1, min(len(title.strip()), _EXACT_MIN_TITLE_CHARS))
    if avail < need:
        return None
    return block[:avail].rstrip()


def _format_context_with_items(
    matches: list[dict[str, Any]],
    max_chars: int,
    *,
    detail_level: str = "full",
    exact: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Recall text and the lessons it carries.

    By default the first lesson is always kept, clipped to a minimum block (72 or 80
    characters) even past ``max_chars``. With ``exact`` the text never exceeds
    ``max_chars``: a lesson is clipped only to the room left, and is left out (and not
    returned) unless its whole heading, id and tag included, and some title text fit.
    The returned lessons are then exactly the ones whose text was emitted.
    """
    if not matches or max_chars <= 0:
        return "", []
    if detail_level == "pill":
        header = "MYCELIUM RECALL PILLS — Verify scope before applying:"
        blocks: list[str] = [header]
        delivered: list[dict[str, Any]] = []
        used = len(header)
        for m in matches:
            tier_tag = str(m.get("tier_label") or m.get("date") or m.get("source_file") or "")
            reasons_raw = [
                r for r in m.get("matched_by", []) if not str(r).startswith("terms:")
            ][:2]
            reasons = ", ".join(reasons_raw)
            title = _clean_rule_text(str(m.get("title") or ""))
            summary = _clean_rule_text(str(m.get("rule_summary") or ""))
            t_words = {
                w
                for w in re.findall(r"[a-z0-9_]{3,}", title.lower().replace("`", ""))
                if w not in _STOPWORDS
            }
            s_words = set(re.findall(r"[a-z0-9_]{3,}", summary[:150].lower().replace("`", "")))
            needs_title = bool(title) and (
                not summary
                or (
                    t_words
                    and len(t_words & s_words) / len(t_words) < 0.65
                    and title.lower() not in summary.lower()
                )
            )
            if needs_title:
                t_part = _clip_word(title, 95)
                if summary and summary.lower() != title.lower():
                    rem = max(80, 195 - len(t_part) - 3)
                    pill_body = f"{t_part} — {_clip_word(summary, rem)}"
                else:
                    pill_body = t_part
            else:
                pill_body = _clip_word(summary or title, 180)
            pill_heading = f"- [{m['entry_id']} | {tier_tag}] "
            pill_line = f"{pill_heading}{pill_body}"
            if reasons:
                pill_line = f"{pill_line} ({reasons})"
            add_len = 1 + len(pill_line)
            if len(blocks) > 1 and used + add_len > max_chars:
                break
            if len(blocks) == 1 and used + add_len > max_chars:
                if exact:
                    clipped = _exact_clip(pill_heading, pill_line, pill_body, max_chars - used - 1)
                    if clipped is None:
                        break
                    pill_line = clipped
                else:
                    avail = max(72, max_chars - used - 1)
                    pill_line = pill_line[:avail].rstrip()
            blocks.append(pill_line)
            delivered.append(m)
            used += 1 + len(pill_line)
        if exact and not delivered:
            return "", []
        return "\n".join(blocks), delivered

    header = "MYCELIUM ACTIVE RECALL — Verify scope before applying (ignore if out of scope):"
    blocks = [header]
    delivered = []
    used = len(header)

    for m in matches:
        date_str = m["date"] or "undated"
        reasons = ", ".join(m["matched_by"][:3])
        tier_label = str(m.get("tier_label") or "")
        tier_part = f"{tier_label} | " if (tier_label and tier_label != "local") else ""
        heading = f"- [{m['entry_id']} | {tier_part}{date_str} | {reasons}] "
        lines = [f"{heading}{m['title']}"]
        lines.append(f"  Rule: {m['rule_summary']}")
        res_text = str(m.get("resolution") or "").strip()
        if res_text and res_text != str(m.get("rule_summary") or "").strip():
            lines.append(f"  Resolution: {_clip_word(res_text, 220)}")
        if m.get("applies_when"):
            lines.append(f"  Applies when: {m['applies_when']}")
        if m.get("not_applies_when"):
            lines.append(f"  Does NOT apply when: {m['not_applies_when']}")
        entry_block = "\n".join(lines)
        add_len = 1 + len(entry_block)
        if len(blocks) > 1 and used + add_len > max_chars:
            break
        if len(blocks) == 1 and used + add_len > max_chars:
            if exact:
                clipped = _exact_clip(heading, entry_block, str(m["title"] or ""), max_chars - used - 1)
                if clipped is None:
                    break
                entry_block = clipped
            else:
                avail = max(80, max_chars - used - 1)
                entry_block = entry_block[:avail].rstrip()
        blocks.append(entry_block)
        delivered.append(m)
        used += 1 + len(entry_block)

    if exact and not delivered:
        return "", []
    return "\n".join(blocks), delivered


def _format_context(
    matches: list[dict[str, Any]],
    max_chars: int,
    *,
    detail_level: str = "full",
) -> str:
    formatted, _ = _format_context_with_items(matches, max_chars, detail_level=detail_level)
    return formatted


def _open_query_connection(
    living_dir: Path, target_db: Path
) -> tuple[sqlite3.Connection, dict[str, Any]]:
    """Open read-only disk index if writable, or fail-open `:memory:` fallback."""
    try:
        build_info = build_index(living_dir, target_db, force=False)
        conn = sqlite3.connect(f"{target_db.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn, build_info
    except (PermissionError, OSError, sqlite3.OperationalError):
        t0 = time.perf_counter()
        fp = _source_fingerprints(living_dir)
        entries, repo_tree, parse_stats = _parse_living_with_stats(living_dir)
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        counts = _populate_connection(conn, entries, fp, repo_tree, parse_stats)
        build_info = {
            "rebuilt": True,
            "db_path": ":memory:",
            "db_mode": "memory_fallback",
            "total_entries": counts["total_entries"],
            "active_entries": counts["total_entries"] - counts["superseded_entries"],
            "superseded_entries": counts["superseded_entries"],
            "anchors_count": counts["anchors_count"],
            **parse_stats,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
        return conn, build_info


def _load_quarantined_keys(repo_root: Path) -> set[str]:
    """Load quarantined canonical/display entry keys from recall-ledger.json."""
    mycelium_dir = repo_root / ".mycelium"
    ledger_path = mycelium_dir / "recall-ledger.json"
    try:
        if mycelium_dir.is_symlink() or ledger_path.is_symlink() or not ledger_path.is_file():
            return set()
        raw = json.loads(ledger_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, dict):
        return set()
    if str(raw.get("schema_version") or "") != "3":
        # Pre-schema-3 ledgers were scored by a looser oracle. When an older build has
        # relabelled a schema-3 ledger, its mirror (which older builds never touch)
        # still holds this build's pauses until the next write restores them.
        mirror = mycelium_dir / "recall-ledger.v3.json"
        try:
            if mirror.is_symlink() or not mirror.is_file():
                return set()
            raw = json.loads(mirror.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return set()
        if not isinstance(raw, dict) or str(raw.get("schema_version") or "") != "3":
            return set()
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return set()
    out: set[str] = set()
    for key, rec in entries.items():
        if not isinstance(key, str) or not isinstance(rec, dict):
            continue
        if rec.get("quarantined") is True:
            out.add(key.lower())
            ckey = rec.get("canonical_key")
            if isinstance(ckey, str) and ckey:
                out.add(ckey.lower())
    return out


def excluded_match(
    eid: str, sid: str, ckey: str, row: Any, cand: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    """An already-shown lesson that matched this query, with its reasons.

    Kept apart from the display results and never cut by ``max_results``, so a caller
    can still tell which already-shown lessons matched (and why) however many new
    lessons outrank them.
    """
    matched_by = list(cand["matched_anchors"])
    if cand.get("matched_terms", 0) > 0:
        matched_by.append(f"terms:{cand['matched_terms']}")
    return {
        "entry_id": eid,
        "stable_id": sid,
        "canonical_key": ckey,
        "title": row["title"],
        "rule_summary": row["rule_summary"],
        "matched_by": matched_by,
        **extra,
    }


def query_index(
    living_dir: Path,
    *,
    mode: str = "turn",
    prompt: str = "",
    files: list[str] | None = None,
    command: str = "",
    error: str = "",
    db_path: Path | None = None,
    exclude_ids: list[str] | None = None,
    max_results: int = 3,
    max_chars: int = 2000,
    min_score: float = 6.2,
    anchor_min_score: float = 3.2,
    include_superseded: bool = False,
    include_quarantined: bool = False,
    detail_level: str = "full",
) -> dict[str, Any]:
    """Query the sidecar memory index in 'turn' or 'anchor' mode."""
    t0 = time.perf_counter()
    resolved_living = _validate_living_dir(living_dir)
    repo_root = resolved_living.parent
    target_db = db_path if db_path is not None else default_db_path(resolved_living)
    _validate_db_path(target_db, repo_root=repo_root)

    conn, build_info = _open_query_connection(living_dir, target_db)
    try:
        cnt_row = conn.execute("SELECT COUNT(*) FROM entries").fetchone()
        total_entries = max(1, int(cnt_row[0]) if cnt_row else int(build_info.get("total_entries", 1)))
        idf_denom = max(0.7, math.log(max(2, total_entries)))
        small_corpus_boost = (
            min(2.8, math.log(20.0) / max(0.45, math.log(max(2, total_entries) + 0.5)))
            if total_entries < 20
            else 1.0
        )
        ubiquity_cap = max(8, min(15, int(0.04 * total_entries)))

        meta_rows = dict(
            conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('ambiguous_basenames', 'ambiguous_suffix2')"
            ).fetchall()
        )
        amb_base = frozenset(json.loads(meta_rows.get("ambiguous_basenames", "[]")))
        amb_suf2 = frozenset(json.loads(meta_rows.get("ambiguous_suffix2", "[]")))

        q_anchors = _extract_query_anchors(
            repo_root,
            prompt=prompt,
            files=files,
            command=command,
            error=error,
            ambiguous_basenames=amb_base,
            ambiguous_suffix2=amb_suf2,
        )
        q_terms = _tokenize_query(prompt) if mode == "turn" and prompt else []
        excluded_upper = {eid.upper() for eid in (exclude_ids or [])}
        excluded_lower = {eid.lower() for eid in (exclude_ids or [])}

        candidates: dict[str, dict[str, Any]] = {}

        def ensure_candidate(row: sqlite3.Row) -> dict[str, Any]:
            eid = row["entry_id"]
            if eid not in candidates:
                candidates[eid] = {
                    "row": row,
                    "anchor_score": 0.0,
                    "bm25_score": 0.0,
                    "matched_anchors": [],
                    "anchor_kinds": set(),
                    "has_core_strong_anchor": False,
                    "path_norms_seen": set(),
                    "matched_terms": 0,
                    "matched_core_terms": 0,
                    "matched_title_terms": 0,
                }
            return candidates[eid]

        def _anchor_in_core(a_kind: str, a_norm: str, row: sqlite3.Row) -> bool:
            core_text = f"{row['title']} {row['rule_summary']}".lower()
            if a_norm in core_text:
                return True
            if a_kind in ("path", "path_suffix") and "/" in a_norm:
                return a_norm.rsplit("/", 1)[-1] in core_text
            return False

        # 1. Exact deterministic anchor lookup with corpus DF + repo multiplicity
        if q_anchors:
            by_kind: dict[str, list[str]] = {}
            for kind, norm in q_anchors:
                by_kind.setdefault(kind, []).append(norm)

            df_map: dict[tuple[str, str], int] = {}
            kind_order = [
                k for k in ("path", "path_suffix", "file", "symbol", "error") if k in by_kind
            ] + [
                k for k in by_kind if k not in {"path", "path_suffix", "file", "symbol", "error"}
            ]
            for kind in kind_order:
                norms = by_kind[kind]
                placeholders = ",".join("?" for _ in norms)
                if kind in ("path", "path_suffix"):
                    df_sql = f"""
                        SELECT a.value_norm, COUNT(DISTINCT a.entry_id) AS df
                        FROM anchors a
                        JOIN entries e ON e.entry_id = a.entry_id
                        WHERE e.status = 'active'
                          AND a.kind IN ('path', 'path_suffix')
                          AND a.value_norm IN ({placeholders})
                        GROUP BY a.value_norm
                    """
                    for drow in conn.execute(df_sql, norms):
                        df_map[(kind, drow["value_norm"])] = int(drow["df"])

                    sql = f"""
                        SELECT e.*, a.kind AS a_kind, a.value_norm AS a_norm
                        FROM anchors a
                        JOIN entries e ON e.entry_id = a.entry_id
                        WHERE a.kind IN ('path', 'path_suffix')
                          AND a.value_norm IN ({placeholders})
                    """
                    for row in conn.execute(sql, norms):
                        a_norm = row["a_norm"]
                        eff_kind = "path" if (kind == "path" and row["a_kind"] == "path") else "path_suffix"
                        cand = ensure_candidate(row)
                        if a_norm in cand["path_norms_seen"]:
                            continue
                        cand["path_norms_seen"].add(a_norm)
                        df = df_map.get((kind, a_norm), 1)
                        tag = f"{eff_kind}:{a_norm}"
                        cand["matched_anchors"].append(tag)
                        cand["anchor_kinds"].add(eff_kind)
                        eff_w = _anchor_weight(eff_kind, mode) / (1.0 + 0.5 * math.log2(max(1, df)))
                        in_core = _anchor_in_core(eff_kind, a_norm, row)
                        is_long_body_only = (not in_core) and (int(row["body_chars"] or 0) >= 600)
                        if not is_long_body_only:
                            cand["has_core_strong_anchor"] = True
                        if mode == "turn":
                            eff_w *= 1.15 if in_core else (0.45 if is_long_body_only else 1.0)
                        elif is_long_body_only:
                            eff_w *= 0.70
                        cand["anchor_score"] += eff_w
                    continue

                df_sql = f"""
                    SELECT a.kind, a.value_norm, COUNT(DISTINCT a.entry_id) AS df
                    FROM anchors a
                    JOIN entries e ON e.entry_id = a.entry_id
                    WHERE e.status = 'active' AND a.kind = ? AND a.value_norm IN ({placeholders})
                    GROUP BY a.kind, a.value_norm
                """
                for drow in conn.execute(df_sql, [kind, *norms]):
                    df_map[(drow["kind"], drow["value_norm"])] = int(drow["df"])

                sql = f"""
                    SELECT e.*, a.kind AS a_kind, a.value_norm AS a_norm
                    FROM anchors a
                    JOIN entries e ON e.entry_id = a.entry_id
                    WHERE a.kind = ? AND a.value_norm IN ({placeholders})
                """
                for row in conn.execute(sql, [kind, *norms]):
                    a_kind = row["a_kind"]
                    a_norm = row["a_norm"]
                    df = df_map.get((a_kind, a_norm), 1)
                    if a_kind in ("file", "symbol") and df > ubiquity_cap:
                        continue
                    cand = ensure_candidate(row)
                    tag = f"{a_kind}:{a_norm}"
                    if tag not in cand["matched_anchors"]:
                        cand["matched_anchors"].append(tag)
                        cand["anchor_kinds"].add(a_kind)
                        eff_w = _anchor_weight(a_kind, mode) / (1.0 + 0.5 * math.log2(max(1, df)))
                        in_core = _anchor_in_core(a_kind, a_norm, row)
                        is_long_body_only = (not in_core) and (int(row["body_chars"] or 0) >= 600)
                        if a_kind in ("path", "path_suffix", "file"):
                            if not is_long_body_only:
                                cand["has_core_strong_anchor"] = True
                            if mode == "turn":
                                eff_w *= 1.15 if in_core else (0.45 if is_long_body_only else 1.0)
                            elif is_long_body_only:
                                eff_w *= 0.70
                        elif a_kind == "symbol":
                            if is_long_body_only:
                                eff_w *= 0.55 if mode == "turn" else 0.75
                            if (
                                mode == "anchor"
                                and error.strip()
                                and a_norm.endswith(("error", "exception"))
                                and a_norm not in _GENERIC_EXCEPTION_NAMES
                            ):
                                eff_w += 1.0
                        elif a_kind == "error":
                            cand["has_core_strong_anchor"] = True
                        cand["anchor_score"] += eff_w

        if mode == "anchor" and error.strip():
            err_low = error.strip().lower()
            err_df_rows = conn.execute(
                """
                SELECT a.value_norm, COUNT(DISTINCT a.entry_id) AS df
                FROM anchors a
                JOIN entries e ON e.entry_id = a.entry_id
                WHERE e.status = 'active' AND a.kind = 'error'
                GROUP BY a.value_norm
                """
            ).fetchall()
            err_df = {r["value_norm"]: int(r["df"]) for r in err_df_rows}
            for row in conn.execute(
                """
                SELECT e.*, a.kind AS a_kind, a.value_norm AS a_norm
                FROM anchors a
                JOIN entries e ON e.entry_id = a.entry_id
                WHERE a.kind = 'error'
                """
            ):
                a_norm = row["a_norm"]
                if len(a_norm) >= 8 and error_text_contains(err_low, a_norm):
                    cand = ensure_candidate(row)
                    tag = f"error:{a_norm}"
                    if tag not in cand["matched_anchors"]:
                        df = err_df.get(a_norm, 1)
                        spec_bonus = min(1.5, len(a_norm) / 30.0)
                        eff_w = (_anchor_weight("error", mode) + spec_bonus) / (
                            1.0 + 0.5 * math.log2(max(1, df))
                        )
                        cand["matched_anchors"].append(tag)
                        cand["anchor_kinds"].add("error")
                        cand["has_core_strong_anchor"] = True
                        cand["anchor_score"] += eff_w

        # 2. Hybrid BM25 lexical lookup (turn mode only)
        if mode == "turn" and q_terms:
            fts_query = " OR ".join(f'"{t}"' for t in q_terms)
            fts_sql = """
                SELECT e.*,
                       -bm25(entries_fts, {weights}) AS raw_bm25,
                       entries_fts.title AS f_title,
                       entries_fts.rule_summary AS f_rule,
                       entries_fts.body AS f_body,
                       entries_fts.tags_expanded AS f_tags,
                       entries_fts.anchors_text AS f_anchors
                FROM entries_fts
                JOIN entries e ON e.entry_id = entries_fts.entry_id
                WHERE entries_fts MATCH ?
                ORDER BY raw_bm25 DESC
                LIMIT 60
            """.format(weights=", ".join(str(w) for w in FTS_BM25_WEIGHTS))
            try:
                rows = conn.execute(fts_sql, (fts_query,)).fetchall()
            except sqlite3.OperationalError:
                rows = []

            term_rxs = _compile_term_patterns(q_terms)
            for row in rows:
                cand = ensure_candidate(row)
                bm25_val = max(0.0, float(row["raw_bm25"]))
                cand["bm25_score"] = max(cand["bm25_score"], bm25_val)
                title_hay = (row["f_title"] or "").lower()
                core_haystack = " ".join(
                    (
                        row["f_title"] or "",
                        row["f_rule"] or "",
                        row["f_tags"] or "",
                        row["f_anchors"] or "",
                    )
                ).lower()
                body_low = (row["f_body"] or "").lower()
                matched_core = 0
                matched_all = 0
                matched_title = 0
                for rx in term_rxs:
                    in_core = bool(rx.search(core_haystack))
                    if in_core:
                        matched_core += 1
                        matched_all += 1
                        if rx.search(title_hay):
                            matched_title += 1
                    elif body_low and rx.search(body_low):
                        matched_all += 1
                cand["matched_terms"] = max(cand["matched_terms"], matched_all)
                cand["matched_core_terms"] = max(cand["matched_core_terms"], matched_core)
                cand["matched_title_terms"] = max(cand["matched_title_terms"], matched_title)

        # 3. Score, filter superseded, quarantined & low-confidence candidates
        quarantined_keys = _load_quarantined_keys(repo_root)
        suppressed_superseded = 0
        suppressed_quarantined = 0
        suppressed_excluded = 0
        excluded_matched_ids: list[str] = []
        excluded_matched_keys: list[str] = []
        excluded_matches: list[dict[str, Any]] = []
        scored: list[dict[str, Any]] = []
        for eid, cand in candidates.items():
            row = cand["row"]
            if mode == "anchor" and row["source_file"] == "findings":
                continue
            ckey = str(row["canonical_key"] or "")
            sid = str(row["stable_id"] or "")
            liveness = str(row["liveness"] or "live")
            if liveness == "missing_target":
                try:
                    anchors_list = json.loads(row["anchors_json"] or "[]")
                except (ValueError, TypeError):
                    anchors_list = []
                for pair in anchors_list:
                    if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                        continue
                    ak, av = str(pair[0]), str(pair[1])
                    if ak == "path" and "/" in av:
                        try:
                            if (repo_root / av).exists():
                                liveness = "live"
                                break
                        except OSError:
                            continue
            if not include_superseded and row["status"] != "active":
                suppressed_superseded += 1
                continue
            if not include_quarantined and (
                (ckey and ckey.lower() in quarantined_keys) or eid.lower() in quarantined_keys
            ):
                suppressed_quarantined += 1
                continue
            is_excluded = (
                eid.upper() in excluded_upper
                or (ckey and ckey.lower() in excluded_lower)
                or (sid and sid.lower() in excluded_lower)
            )
            anchor_score = cand["anchor_score"]
            bm25_score = cand["bm25_score"]
            bm25_norm = (bm25_score / idf_denom) * small_corpus_boost
            matched_terms = cand["matched_terms"]
            matched_core = cand["matched_core_terms"]
            if total_entries <= 5 and matched_core >= 2:
                bm25_norm = max(bm25_norm, min(2.6, 1.1 * matched_core))
            matched_title = cand["matched_title_terms"]
            has_strong_anchor = bool(cand["has_core_strong_anchor"])
            has_any_anchor = bool(cand["matched_anchors"])

            if mode == "anchor":
                if not has_any_anchor:
                    continue
                if liveness == "missing_target" and not has_strong_anchor:
                    continue
                src_bonus = (
                    0.35 if row["source_file"] == "conventions"
                    else (0.3 if row["source_file"] == "decisions" else 0.0)
                )
                total_score = anchor_score + src_bonus
                if not has_strong_anchor and total_score < anchor_min_score:
                    continue
            else:
                if not has_strong_anchor:
                    if has_any_anchor:
                        if len(cand["matched_anchors"]) < 2 and matched_core < 1:
                            continue
                    elif matched_core < 2:
                        continue

                core_cov_bonus = (
                    0.7 * max(0, matched_core - 2)
                    if q_terms and matched_core >= len(q_terms) * 0.5
                    else 0.0
                )
                title_bonus = (
                    0.85 * min(3, matched_title)
                    if (matched_core >= 2 or matched_title >= 2)
                    else 0.0
                )
                src_bonus = (
                    0.35 if row["source_file"] == "conventions"
                    else (0.25 if row["source_file"] == "decisions" else 0.0)
                )
                live_pen = 1.5 if liveness == "missing_target" else 0.0
                total_score = (
                    anchor_score
                    + bm25_norm * 1.4
                    + (0.35 * max(0, matched_core - 1))
                    + core_cov_bonus
                    + title_bonus
                    + src_bonus
                    - live_pen
                )
                eff_min = (
                    max(min_score, 6.8)
                    if (anchor_score == 0.0 and matched_core == 2 and matched_title <= 1)
                    else min_score
                )
                if (not has_strong_anchor or liveness == "missing_target") and total_score < eff_min:
                    continue

            if is_excluded:
                # Already shown: counted and reported apart, but only past the same
                # relevance gate a fresh lesson must pass.
                suppressed_excluded += 1
                excluded_matched_ids.append(eid)
                excluded_matches.append(excluded_match(eid, sid, ckey, row, cand))
                if ckey:
                    excluded_matched_keys.append(ckey)
                continue

            matched_by = list(cand["matched_anchors"])
            if matched_terms > 0:
                matched_by.append(f"terms:{matched_terms}")

            scored.append(
                {
                    "entry_id": eid,
                    "stable_id": sid,
                    "canonical_key": ckey,
                    "source_file": row["source_file"],
                    "source_relpath": row["source_relpath"] if "source_relpath" in row.keys() else f"{row['source_file']}.md",
                    "date": row["date"],
                    "title": row["title"],
                    "rule_summary": row["rule_summary"],
                    "applies_when": row["applies_when"],
                    "not_applies_when": row["not_applies_when"],
                    "mitigation_type": row["mitigation_type"],
                    "status": row["status"],
                    "liveness": liveness,
                    "superseded_by": row["superseded_by"],
                    "score": round(total_score, 3),
                    "anchor_score": round(anchor_score, 3),
                    "bm25_score": round(bm25_score, 3),
                    "feedback_delta": 0.0,
                    "matched_terms": matched_terms,
                    "matched_by": matched_by,
                    "file_order": row["file_order"],
                }
            )

        scored.sort(key=lambda r: (r["score"], r["date"] or "0000-00-00", r["file_order"]), reverse=True)
        top = scored[:max_results] if max_results > 0 else scored
        if top:
            top_ids = [m["entry_id"] for m in top]
            placeholders = ",".join("?" for _ in top_ids)
            body_rows = conn.execute(
                f"SELECT entry_id, body FROM entries_fts WHERE entry_id IN ({placeholders})",
                top_ids,
            ).fetchall()
            body_by_id = {r["entry_id"]: str(r["body"] or "") for r in body_rows}
            for m in top:
                raw_b = body_by_id.get(m["entry_id"], "")
                if raw_b:
                    res_val = _extract_field_value(raw_b.splitlines(), ("Resolution", "What", "Decision"))
                    if res_val:
                        m["resolution"] = _clip_word(res_val, 260)
        formatted, delivered_top = _format_context_with_items(top, max_chars, detail_level=detail_level)

        return {
            "mode": mode,
            "db_path": build_info["db_path"],
            "db_mode": build_info.get("db_mode", "disk"),
            "rebuilt_index": build_info["rebuilt"],
            "query_anchors": [f"{k}:{v}" for k, v in q_anchors],
            "query_terms": q_terms,
            "total_candidates": len(scored),
            "suppressed_superseded": suppressed_superseded,
            "suppressed_quarantined": suppressed_quarantined,
            "suppressed_excluded": suppressed_excluded,
            "excluded_matched_ids": excluded_matched_ids,
            "excluded_matched_keys": excluded_matched_keys,
            "excluded_matches": excluded_matches,
            "matches": delivered_top,
            "formatted_context": formatted,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }
    finally:
        conn.close()


def index_stats(living_dir: Path, db_path: Path | None = None) -> dict[str, Any]:
    resolved_living = _validate_living_dir(living_dir)
    target_db = db_path if db_path is not None else default_db_path(resolved_living)
    _validate_db_path(target_db, repo_root=resolved_living.parent)
    conn, build_info = _open_query_connection(living_dir, target_db)
    try:
        by_kind = dict(
            conn.execute("SELECT kind, COUNT(*) FROM anchors GROUP BY kind").fetchall()
        )
        anchored_entries = conn.execute(
            "SELECT COUNT(DISTINCT entry_id) FROM anchors"
        ).fetchone()[0]
        by_source = dict(
            conn.execute("SELECT source_file, COUNT(*) FROM entries GROUP BY source_file").fetchall()
        )
    finally:
        conn.close()
    total = build_info["total_entries"]
    db_file = Path(build_info["db_path"]) if build_info.get("db_mode") == "disk" else None
    return {
        **build_info,
        "by_source": by_source,
        "anchors_by_kind": by_kind,
        "entries_with_anchors": anchored_entries,
        "anchor_coverage_pct": round((100.0 * anchored_entries / total), 1) if total else 0.0,
        "db_size_kb": round(db_file.stat().st_size / 1024.0, 1) if db_file and db_file.is_file() else 0.0,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compiled sidecar memory index and active retriever for .living/."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Build or refresh the SQLite sidecar index.")
    p_build.add_argument("--living-dir", required=True, type=Path)
    p_build.add_argument("--db", type=Path, default=None)
    p_build.add_argument("--force", action="store_true")
    p_build.add_argument("--json", action="store_true")

    p_stats = sub.add_parser("stats", help="Show index statistics (builds if stale).")
    p_stats.add_argument("--living-dir", required=True, type=Path)
    p_stats.add_argument("--db", type=Path, default=None)
    p_stats.add_argument("--json", action="store_true")

    p_query = sub.add_parser("query", help="Query active learnings/decisions.")
    p_query.add_argument("--living-dir", required=True, type=Path)
    p_query.add_argument("--db", type=Path, default=None)
    p_query.add_argument("--mode", choices=["turn", "anchor"], default="turn")
    p_query.add_argument("--prompt", default="")
    p_query.add_argument("--file", dest="files", action="append", default=[])
    p_query.add_argument("--command", default="")
    p_query.add_argument("--error", default="")
    p_query.add_argument("--exclude-id", dest="exclude_ids", action="append", default=[])
    p_query.add_argument("--max", dest="max_results", type=int, default=3)
    p_query.add_argument("--max-chars", type=int, default=2000)
    p_query.add_argument("--min-score", type=float, default=6.2)
    p_query.add_argument("--include-superseded", action="store_true")
    p_query.add_argument("--format", choices=["text", "json"], default="text")

    args = parser.parse_args()
    if not args.living_dir.exists() and not args.living_dir.is_symlink():
        parser.error(f"--living-dir '{args.living_dir}' is not a directory.")

    if args.cmd == "build":
        res = build_index(args.living_dir, args.db, force=args.force)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            state = "rebuilt" if res["rebuilt"] else "fresh"
            print(
                f"memory_index: {state} ({res['total_entries']} entries: "
                f"{res['active_entries']} active, {res['superseded_entries']} superseded; "
                f"{res['anchors_count']} anchors; {res['elapsed_ms']} ms) -> {res['db_path']}"
            )
    elif args.cmd == "stats":
        res = index_stats(args.living_dir, args.db)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"memory_index stats: {res['total_entries']} entries "
                f"({res['active_entries']} active, {res['superseded_entries']} superseded), "
                f"{res['entries_with_anchors']}/{res['total_entries']} anchored "
                f"({res['anchor_coverage_pct']}%), {res['db_size_kb']} KB -> {res['db_path']}"
            )
            print(f"  by_source: {res['by_source']}")
            print(f"  anchors_by_kind: {res['anchors_by_kind']}")
    elif args.cmd == "query":
        res = query_index(
            args.living_dir,
            mode=args.mode,
            prompt=args.prompt,
            files=args.files,
            command=args.command,
            error=args.error,
            db_path=args.db,
            exclude_ids=args.exclude_ids,
            max_results=args.max_results,
            max_chars=args.max_chars,
            min_score=args.min_score,
            include_superseded=args.include_superseded,
        )
        if args.format == "json":
            print(json.dumps(res, indent=2))
        elif res["formatted_context"]:
            print(res["formatted_context"])


if __name__ == "__main__":
    main()
