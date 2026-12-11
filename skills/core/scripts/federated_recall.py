#!/usr/bin/env python3
"""Grounded-automation 3-tier federated recall, scope/portability gating, and promotion.

Connects three distinct knowledge scopes inside one latency-bounded query:
  1. Local project ``.living/``
  2. Parent meta-project ``.living/`` (e.g. ``parent/.living/``)
  3. Global transferable knowledge ``~/.mycelium/knowledge/*.md``

Security & quality invariants:
  - Both federation (`MYCELIUM_FEDERATED_RECALL`) and global recall
    (`MYCELIUM_GLOBAL_RECALL`) default OFF (`"0"`) and require explicit opt-in.
  - Unreviewed/blank global entries are NEVER pushed proactively; they can
    only surface in the reactive crash lane on a confirmed failure whose
    message matches an `error` anchor, labelled as not verified.
  - Global `**Scope**` is parsed and enforced (`project_restricted`,
    `platform_restricted`, `domain_scoped`, `general`). A free-text scope the
    parser cannot interpret (`domain_scoped`) is shown only on matching errors,
    with its Scope text in the label.
  - All exclusions, dedup, and ledger updates key on tier-safe
    `canonical_key` (`tier:store:stable_id`) — local `L-1` never collides
    with parent `L-1`.
  - Automated promotion (`promote --apply`) writes `Status: unreviewed` and
    needs MYCELIUM_GLOBAL_RECALL=1 or `--confirm`. Only `triage-global --apply`
    upgrades an entry to `auto-verified`, and only when the global ledger shows
    exact re-run credits (same command passing after a change) from at least
    two distinct projects with no repeat failures. Text similarity across
    projects never verifies anything on its own.

Stdlib-only and Python 3.9+ compatible.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import markdown_fences as fences  # noqa: E402
import memory_index as mi  # noqa: E402
from mycelium_locks import LockError, durable_path_lock, preflight_target  # noqa: E402

# Also the parser version: bump it whenever parsing changes what an index holds,
# so an index built by an older parser is rebuilt even when no source changed.
# Schema "g4": owner terminal statuses (rejected, contradicted, invalidated, held) get their own labels.
# Schema "g5": rebuild indexes made before the round-6 parser fixes (a leading BOM, status rules).
# Schema "g6": an error anchor taken from prose ends with the exception message (memory_index m7).
# Schema "g7": error anchors keep the details that are part of the message (memory_index m8).
# Schema "g8": a quoted value followed by prose ends the error anchor (memory_index m9).
# Schema "g9": an error in a code span stays whole; prose is cut after a quoted value only
# before clear explanation (memory_index m10).
# Schema "g10": ", so" after a quoted value ends an anchor; "when 'mode'" does not (memory_index m11).
GLOBAL_SCHEMA_VERSION = "g10"
GLOBAL_TIER_DISCOUNT = 0.6
PARENT_TIER_DISCOUNT = 0.4
STALE_PENALTY = 0.35
DEFAULT_GLOBAL_MIN_SCORE = 7.0
DEFAULT_GLOBAL_ANCHOR_MIN_SCORE = 4.5
STALE_AGE_DAYS = 180

_DOMAIN_PREFIX_RE = re.compile(r"^\[([a-z0-9][a-z0-9_-]{1,40})\]\s*(.+)$", re.IGNORECASE)
_DATE_PREFIX_RE = re.compile(r"^\[?(\d{4}-\d{2}-\d{2})\]?\s*(?:[-—–:]\s*)?(.+)$")
_LAST_VALIDATED_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_HYPHEN_LIB_RE = re.compile(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+){1,4}\b", re.IGNORECASE)
_PRIVATE_USER_PATH_RE = re.compile(
    r"(?:(?:/Users/|/home/)[A-Za-z0-9._-]+/|[A-Za-z]:\\+Users\\+[A-Za-z0-9._-]+\\+)"
)
# Path refusal is refuse-by-default at the token level. Text is split into tokens at
# whitespace, quotes, backticks, brackets and parentheses. A token, or the rest of a
# token after a separator such as `=`, `:` or `#!`, is a path when it starts with
# `/`, `~` (not `~5`, an approximation), `C:\` or `C:/`, or `\\`; one segment is
# enough (`/cohort.csv`). A path is refused unless it is exactly in
# _ALLOWED_SYSTEM_PATH_RE. A slash inside a word (`and/or`, `mg/kg`, `5/10`) or after
# `.` (`./x`) does not start a path. A URL is refused unless _is_public_web_url
# accepts it.
_TOKEN_RE = re.compile(r"""[^\s`'"()\[\]{}<>,;|]+""")
_URL_START_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://")
_PATH_START_RE = re.compile(r"(?<![\w.~/\\-])(?:[A-Za-z]:[\\/]|\\\\|/|~(?!\d))")
_TOKEN_TRAILING_PUNCT = ".:!?"
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PUBLIC_TLD_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")
_PRIVATE_TLDS = frozenset(
    {"localhost", "localdomain", "local", "internal", "lan", "corp", "home", "intranet", "test", "invalid",
     "example", "arpa"}
)
_PATH_IN_QUERY_RE = re.compile(r"[/\\]|%2f|%5c", re.IGNORECASE)
# The only paths that may reach the shared store: device files, and one executable
# directly under a bin directory (`#!/usr/bin/env python3`). Nothing else, not
# /proc/self or /sys (`/proc/self/root/...` reaches the whole filesystem).
_ALLOWED_SYSTEM_PATH_RE = re.compile(
    r"/dev/(?:null|stdout|stderr|stdin|tty|zero|random|urandom)"
    r"|(?:/usr/local/bin|/usr/bin|/bin)/[A-Za-z0-9._+-]+"
)
_GENERIC_PROJECT_ONLY_RE = re.compile(
    r"(?:\b(?:only\s+(?:for|in|applies\s+to)\s+(?:this|the\s+current|our)\s+(?:project|repo|repository|codebase)|"
    r"(?:this|current)\s+(?:project|repo|repository|codebase)\s+only|"
    r"(?:specific|local|scoped)\s+to\s+(?:this|the\s+current|our)\s+(?:project|repo|repository|codebase))\b)",
    re.IGNORECASE,
)

_PROJECT_ONLY_RE = re.compile(
    r"(?:\b([A-Za-z0-9][A-Za-z0-9._-]{1,40})\s+only\b|"
    r"\bonly\s+(?:in|for|applies\s+to)\s+([A-Za-z0-9][A-Za-z0-9._-]{1,40})\b|"
    r"\b(?:specific\s+to|local\s+to|scoped\s+to)\s+([A-Za-z0-9][A-Za-z0-9._-]{1,40})\b)",
    re.IGNORECASE,
)
_NON_PROJECT_ONLY_WORDS = frozenset(
    {
        "read", "write", "local", "this", "python", "python3", "code", "test",
        "tests", "macos", "linux", "windows", "slurm", "cli", "api", "json",
        "csv", "tsv", "internal", "external", "manual", "reference",
    }
)
_GENERAL_SCOPE_PREFIX_RE = re.compile(
    r"^(?:transferable|cross-project|general)\b", re.IGNORECASE
)
_PLATFORM_ONLY_RE = re.compile(
    r"^(?:macos|darwin|linux|windows|slurm)(?:\s+only)?$", re.IGNORECASE
)

_TRANSFERABLE_HINTS_RE = re.compile(
    r"\b(?:python|pytest|pydantic|pydantic-settings|fastapi|fastmcp|starlette|"
    r"pandas|numpy|scipy|matplotlib|tarfile|sqlite|sql|sqlite3|asyncio|subprocess|"
    r"shlex|json|yaml|pyyaml|toml|pathlib|requests|httpx|argparse|logging|"
    r"structlog|uv|conda|pip|git|bash|zsh|slurm|sbatch|snakemake|nextflow|"
    r"claude|codex|docker|symlink|encoding|utf-8|timezone|utc|pickle|"
    r"parquet|zstd|arrow|pyarrow|hdf5|anndata|scanpy|torch|cuda|oom)\b|"
    r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*",
    re.IGNORECASE,
)

_PROMO_STOPWORDS = frozenset(
    mi._STOPWORDS
    | {
        "when", "using", "across", "multiple", "always", "never", "instead",
        "without", "before", "after", "cause", "causes", "caused", "breaks",
        "broken", "requires", "required", "require", "shared", "project",
        "projects", "helper", "helpers", "call", "calls",
    }
)


def _safe_is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _has_symlink_ancestor(path: Path, stop_at: Path | None = None) -> bool:
    cur = path
    stop_res = stop_at.resolve() if stop_at is not None else None
    while True:
        if _safe_is_symlink(cur):
            return True
        if stop_res is not None:
            try:
                if cur == stop_at or cur.resolve() == stop_res:
                    break
            except OSError:
                break
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def _norm_title_key(title: str) -> str:
    cleaned = _DOMAIN_PREFIX_RE.sub(r"\2", title or "")
    cleaned = _DATE_PREFIX_RE.sub(r"\2", cleaned)
    return re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()


# Owner-authored states that end an entry's life. They are never unreviewed, never
# shown (not even as a hint), never upgraded by triage and never re-promoted.
OWNER_TERMINAL_STATUSES = frozenset({"superseded", "rejected", "contradicted", "invalidated", "held"})


def _normalize_global_status(status_raw: str) -> str:
    """Map a global `**Status**` value to one label, reading terminal states like local recall.

    Owner terminal states are tested first (as memory_index._parse_authored_status does),
    so "rejected (was unreviewed)" or "on hold pending review" never read as unreviewed.
    """
    s = (status_raw or "").strip().strip("`*\"'").lower()
    if not s:
        return "unreviewed"
    m = mi._INACTIVE_STATUS_RE.match(s)
    if m:
        return m.group(2).lower() if m.group(2) else "superseded"
    if "quarantined" in s:
        return "quarantined"
    for tok in ("rejected", "contradicted", "invalidated"):
        if tok in s:
            return tok
    if any(w in s for w in ("superseded", "deprecated", "retired", "obsolete", "retracted")):
        return "superseded"
    if mi._HELD_STATUS_RE.match(s):
        return "held"
    if "unreviewed" in s:
        return "unreviewed"
    if "owner-confirmed" in s or "owner confirmed" in s:
        return "owner-confirmed"
    if "auto-verified" in s or "auto verified" in s:
        return "auto-verified"
    if s in {"active", "verified", "confirmed"} or s.startswith("active"):
        return "active"
    return "unreviewed"


def _classify_scope(scope_raw: str) -> tuple[str, list[str]]:
    """Classify global `**Scope**` into `(scope_kind, scope_targets)`."""
    s = (scope_raw or "").strip()
    if not s:
        return "unspecified", []
    low = s.lower()

    if _PLATFORM_ONLY_RE.match(low):
        plat = low.split()[0]
        return "platform_restricted", [plat]

    if _GENERAL_SCOPE_PREFIX_RE.match(s):
        return "general", []

    if re.search(r"\b(?:repo-specific|project-specific)\b", low) or _GENERIC_PROJECT_ONLY_RE.search(s):
        return "project_restricted", []

    targets: list[str] = []
    for m in _PROJECT_ONLY_RE.finditer(s):
        cand = (m.group(1) or m.group(2) or m.group(3) or "").strip().lower()
        if cand and cand not in _NON_PROJECT_ONLY_WORDS:
            targets.append(cand)
    if targets:
        return "project_restricted", sorted(set(targets))

    return "domain_scoped", []


def _scope_matches_runtime(
    scope_kind: str,
    scope_targets: list[str],
    repo_name: str,
) -> bool:
    if scope_kind == "project_restricted":
        if not repo_name:
            return False
        r_low = repo_name.strip().lower()
        return bool(scope_targets) and (r_low in scope_targets)
    if scope_kind == "platform_restricted":
        plat = sys.platform.lower()
        for tgt in scope_targets:
            if tgt in {"macos", "darwin"} and plat == "darwin":
                return True
            if tgt == "linux" and plat.startswith("linux"):
                return True
            if tgt == "windows" and plat.startswith("win"):
                return True
        return False
    return True


def _has_private_user_path(text: str) -> bool:
    return bool(text and _PRIVATE_USER_PATH_RE.search(text))


def _is_public_web_url(url: str) -> bool:
    """True only for an http(s) URL to a public-looking dotted host, with no
    userinfo and no path in its query or fragment. Everything else (file:, s3:,
    localhost, an IP literal, a single-label or private-suffix host) is refused."""
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.scheme.lower() not in {"http", "https"} or "@" in parts.netloc:
        return False
    labels = (parts.hostname or "").rstrip(".").split(".")
    if len(labels) < 2 or not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return False
    if not _PUBLIC_TLD_RE.fullmatch(labels[-1]) or labels[-1] in _PRIVATE_TLDS or "localhost" in labels:
        return False
    if url.count("://") > 1:
        return False
    return not _PATH_IN_QUERY_RE.search(f"{parts.query}#{parts.fragment}")


def _names_a_path(piece: str) -> bool:
    """True when a URL-free piece of a token holds a path that is not allowlisted."""
    for m in _PATH_START_RE.finditer(piece):
        candidate = piece[m.start():].rstrip(_TOKEN_TRAILING_PUNCT)
        if not candidate.strip("/"):
            continue  # a bare `/` (`sd / n`) names nothing
        if _ALLOWED_SYSTEM_PATH_RE.fullmatch(candidate):
            continue
        return True
    return False


def _has_absolute_path(text: str) -> bool:
    """True when text names any filesystem path or any non-public URL.

    Checked before anything is written to the shared global store: a path
    from one machine (`/mnt/clinic/cohort/visits.csv`, `/cohort.csv`) can name
    private data and does not help another project, so a promotion carrying
    one is refused. Refusal is the default; see _TOKEN_RE.
    """
    if not text:
        return False
    if _PRIVATE_USER_PATH_RE.search(text):
        return True
    for token in _TOKEN_RE.findall(text):
        url = _URL_START_RE.search(token)
        if _names_a_path(token[: url.start()] if url else token):
            return True
        if url and not _is_public_web_url(token[url.start():].rstrip(_TOKEN_TRAILING_PUNCT)):
            return True
    return False


def assess_global_portability(entry: dict[str, Any]) -> tuple[bool, list[str]]:
    """Deterministic portability & safety audit for a global entry."""
    reasons: list[str] = []
    status = str(entry.get("status") or "unreviewed")
    if status in OWNER_TERMINAL_STATUSES:
        reasons.append(f"status_{status}")
    elif status == "quarantined":
        reasons.append("status_quarantined")

    scope_kind = str(entry.get("scope_kind") or "unspecified")
    if scope_kind == "project_restricted":
        reasons.append("project_restricted")

    rule_summary = str(entry.get("rule_summary") or "").strip()
    if len(rule_summary) < 12:
        reasons.append("missing_rule_summary")

    anchors = entry.get("anchors") or []
    if not anchors:
        reasons.append("no_portable_anchor")

    priv_check_text = "\n".join(
        str(entry.get(k) or "")
        for k in ("title", "rule_summary", "applies_when", "not_applies_when")
    )
    if _has_private_user_path(priv_check_text):
        reasons.append("private_path")

    return len(reasons) == 0, reasons


def global_knowledge_dir_candidate(override: Path | None = None) -> Path:
    """The global store path named by the caller, the environment, or the default."""
    if override is not None:
        return override
    env_dir = (
        os.environ.get("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", "").strip()
        or os.environ.get("MYCELIUM_KNOWLEDGE_DIR", "").strip()
    )
    return Path(env_dir) if env_dir else Path.home() / ".mycelium" / "knowledge"


def global_store_symlink(cand: Path) -> Path | None:
    """The first symlink among the store path, its parent and its grandparent.

    The one eligibility rule for the global store: the reader, promotion, the
    checked writer and the daily audit all refuse a store under a symlink
    (a dotfile manager's `~/.mycelium`, a linked home), so none of them
    writes where another would not read.
    """
    stop = cand.parent.parent if cand.parent.parent != cand.parent else None
    cur = cand
    while True:
        if _safe_is_symlink(cur):
            return cur
        if stop is None or cur == stop or cur.parent == cur:
            return None
        cur = cur.parent


def resolve_global_knowledge_dir(override: Path | None = None) -> Path | None:
    """Resolve `~/.mycelium/knowledge` (or `MYCELIUM_GLOBAL_KNOWLEDGE_DIR` / `MYCELIUM_KNOWLEDGE_DIR`)."""
    cand = global_knowledge_dir_candidate(override)
    try:
        if global_store_symlink(cand) is not None:
            return None
        if not cand.is_dir():
            return None
        return cand.resolve()
    except OSError:
        return None


def _iter_global_domain_files(global_dir: Path) -> list[Path]:
    out: list[Path] = []
    for p in sorted(global_dir.iterdir()):
        if p.name.startswith(".") or p.suffix.lower() != ".md":
            continue
        if p.name in {"INDEX.md", "README.md"}:
            continue
        if _safe_is_symlink(p):
            continue
        if p.is_file():
            out.append(p)
    return out


def _global_fingerprints(global_dir: Path) -> str:
    parts: list[str] = []
    for p in _iter_global_domain_files(global_dir):
        try:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            continue
    return "|".join(parts) if parts else "empty"


def _extract_global_anchors(text: str) -> list[tuple[str, str, str]]:
    """Extract portable symbol/error/library anchors for global entries."""
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str, str]] = []

    def add(kind: str, norm: str, raw: str) -> None:
        if not norm or len(norm) < 3:
            return
        if kind in {"path", "path_suffix"}:
            return
        if kind == "file":
            if norm not in {".env", "pyproject.toml", "setup.cfg", "hooks.json", "settings.json"}:
                return
        key = (kind, norm)
        if key not in seen:
            seen.add(key)
            out.append((kind, norm, raw))

    for k, norm, raw in mi.extract_anchors(text, include_bare_idents=True):
        add(k, norm, raw)

    for m in _HYPHEN_LIB_RE.finditer(text):
        tok = m.group(0).strip("-")
        low = tok.lower()
        if low not in mi._STOPWORDS and len(low) >= 5:
            add("symbol", low, tok)

    for bt in re.findall(r"`([^`\n]{3,60})`", text):
        bt_s = bt.strip()
        for sub in re.findall(r"[A-Za-z_][A-Za-z0-9_.\-]{3,40}", bt_s):
            low = sub.lower()
            if low not in mi._STOPWORDS and low not in mi._GENERIC_SYMBOLS and (
                "_" in sub or "-" in sub or "." in sub or re.search(r"[a-z][A-Z]", sub)
            ):
                add("symbol", low, sub)

    return out


def _split_keep_terminators(text: str) -> tuple[list[str], list[str]]:
    """Split like str.splitlines(), returning each line's text and its own terminator."""
    texts: list[str] = []
    ends: list[str] = []
    for raw in text.splitlines(keepends=True):
        body = raw.splitlines()[0] if raw.splitlines() else ""
        texts.append(body)
        ends.append(raw[len(body):])
    return texts, ends


def _global_reader_lines(data: bytes) -> list[str]:
    """The lines the global parser reads: UTF-8 with replacement, split by str.splitlines().

    A leading UTF-8 byte-order mark is dropped, so it cannot hide the first heading.
    Line count and indices are unchanged, so the writer's byte view stays aligned.
    """
    text = data.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.splitlines()


def _global_id_slug(stem: str, domain_slug: str, claimed: set[str]) -> str:
    """The domain part of ``G-<domain>-<n>`` for one file, unique across the store.

    The first file whose name reduces to a slug keeps it, so the hyphenated files
    the writer creates keep their usual IDs. A later file with the same slug (a
    legacy ``data_formats.md`` next to ``data-formats.md``) uses its own stem; if
    that is taken too, a dotted suffix no ordinary slug or stem can produce.
    """
    stem_slug = re.sub(r"[^a-z0-9_-]+", "-", stem.lower()).strip("-")
    for cand in (domain_slug, stem_slug):
        if cand and cand not in claimed:
            claimed.add(cand)
            return cand
    n = 2
    while f"{domain_slug}.{n}" in claimed:
        n += 1
    claimed.add(f"{domain_slug}.{n}")
    return f"{domain_slug}.{n}"


def _global_h3_indices(lines: list[str]) -> list[tuple[int, str]]:
    """(index, heading text) of every unfenced `### ` heading; one locator for parser and writer."""
    out: list[tuple[int, str]] = []
    for idx, (line, is_fenced) in enumerate(fences.mark_fenced(lines)):
        if is_fenced:
            continue
        s = line.rstrip()
        if s.startswith("### "):
            out.append((idx, s[4:].strip()))
    return out


def _global_block_lines(lines: list[str], start: int, end: int) -> list[str]:
    """One entry's lines (heading first) without trailing blank lines, as the parser reads it."""
    block = lines[start:end]
    while block and not block[-1].strip():
        block.pop()
    return block


def parse_global_knowledge(global_dir: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Parse all domain `.md` files inside `~/.mycelium/knowledge/` safely.

    By default an unusable store or an unreadable domain file reads as empty.
    ``strict`` raises OSError instead, for callers (the daily audit) that must
    not publish counts or a stamp from a partial read.
    """
    resolved = resolve_global_knowledge_dir(global_dir)
    if resolved is None:
        if strict:
            raise OSError(f"global knowledge store unavailable: {global_dir}")
        return []

    today_cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_AGE_DAYS)).strftime("%Y-%m-%d")
    entries: list[dict[str, Any]] = []
    file_order = 0
    seen_stable_per_domain: dict[str, int] = {}
    claimed_id_slugs: set[str] = set()

    for path in _iter_global_domain_files(resolved):
        domain = path.stem
        domain_slug = re.sub(r"[^a-z0-9-]+", "-", domain.lower()).strip("-") or "general"
        try:
            raw_lines = _global_reader_lines(path.read_bytes())
        except OSError:
            if strict:
                raise
            continue
        id_slug = _global_id_slug(domain, domain_slug, claimed_id_slugs)

        h3_indices = _global_h3_indices(raw_lines)

        for ordinal, (idx, heading) in enumerate(h3_indices, start=1):
            end_idx = h3_indices[ordinal][0] if ordinal < len(h3_indices) else len(raw_lines)
            block_lines = _global_block_lines(raw_lines, idx, end_idx)
            body_lines = block_lines[1:]
            body_only = "\n".join(body_lines)

            clean_title = heading
            date_str = ""
            dm = _DATE_PREFIX_RE.match(clean_title)
            if dm:
                date_str = dm.group(1)
                clean_title = dm.group(2).strip()
            dom_m = _DOMAIN_PREFIX_RE.match(clean_title)
            if dom_m:
                clean_title = dom_m.group(2).strip()

            what = mi._extract_field_value(body_lines, ("What", "Rule", "Resolution", "Learning"))
            when_useful = mi._extract_field_value(body_lines, ("When useful", "When_useful", "Applies when"))
            not_applies = mi._extract_field_value(body_lines, ("Does NOT apply when", "Not applies when"))
            evidence = mi._extract_field_value(body_lines, ("Evidence", "Source"))
            scope_raw = mi._extract_field_value(body_lines, ("Scope",))
            status_raw = mi._extract_field_value(body_lines, ("Status",))
            audit_raw = mi._extract_field_value(body_lines, ("Audit flag",)).lower()
            validated_raw = mi._extract_field_value(body_lines, ("Last validated",))
            tags_raw = mi._extract_field_value(body_lines, ("Tags",))
            explicit_id = mi._extract_field_value(body_lines, ("ID", "Entry ID"))

            vm = _LAST_VALIDATED_DATE_RE.search(validated_raw)
            last_validated = vm.group(1) if vm else date_str

            status = _normalize_global_status(status_raw)
            scope_kind, scope_targets = _classify_scope(scope_raw)

            is_stale = ("stale" in audit_raw) or (
                bool(last_validated) and last_validated < today_cutoff
            )

            rule_summary = mi._clip_word(mi._clean_rule_text(what or clean_title), 360)
            if not what:
                for _, ln, _ in fences.visible_lines(body_lines):
                    s_ln = mi._clean_rule_text(ln)
                    if s_ln and not s_ln.startswith("**Audit flag"):
                        rule_summary = mi._clip_word(s_ln, 360)
                        break

            anchor_src = "\n".join([clean_title, rule_summary, when_useful, tags_raw])
            anchors = _extract_global_anchors(anchor_src)
            file_order += 1
            entry_id = f"G-{id_slug}-{ordinal}"

            base_sid = mi.compute_stable_id(
                f"global:{domain_slug}", clean_title, date_str, explicit_id
            )
            d_key = f"{domain_slug}:{base_sid}"
            cnt = seen_stable_per_domain.get(d_key, 0) + 1
            seen_stable_per_domain[d_key] = cnt
            stable_id = base_sid if cnt == 1 else f"{base_sid}-{cnt}"
            canonical_key = mi.make_canonical_key("global", domain_slug, stable_id)

            rec: dict[str, Any] = {
                "entry_id": entry_id,
                "stable_id": stable_id,
                "canonical_key": canonical_key,
                "source_file": "global",
                "domain": domain,
                "date": last_validated or date_str,
                "last_validated": last_validated,
                "title": clean_title,
                "raw_heading": heading,
                "rule_summary": rule_summary,
                "resolution": mi._clip_word(what, 260) if what else "",
                "applies_when": mi._clip_word(when_useful, 220),
                "not_applies_when": mi._clip_word(not_applies, 220),
                "evidence": mi._clip_word(evidence, 220),
                "scope_raw": scope_raw,
                "scope_kind": scope_kind,
                "scope_targets": scope_targets,
                "mitigation_type": "convention" if domain == "conventions" else "global",
                "status": status,
                "is_stale": is_stale,
                "superseded_by": "",
                "tags_raw": tags_raw or domain,
                "tags_expanded": f"{domain} {domain.replace('-', ' ')} {tags_raw}".strip(),
                "anchors": anchors,
                "body": body_only,
                "line_no": idx + 1,
                "file_order": file_order,
                "path": str(path),
            }
            portable_ok, port_reasons = assess_global_portability(rec)
            # Content safety/portability independent of project_restricted scope
            non_scope_reasons = [r for r in port_reasons if r != "project_restricted"]
            rec["portable_content_ok"] = len(non_scope_reasons) == 0
            rec["portability_issues"] = port_reasons
            rec["proactive_eligible"] = (
                status in {"owner-confirmed", "active", "auto-verified"}
                and len(non_scope_reasons) == 0
            )
            entries.append(rec)

    return entries


def default_global_db_path(global_dir: Path) -> Path:
    return global_dir.resolve().parent / "global-memory-index.sqlite"


def global_ledger_path(global_dir: Path) -> Path:
    return global_dir.resolve().parent / "global-recall-ledger.json"


def _is_global_index_fresh(global_dir: Path, db_path: Path) -> bool:
    if not db_path.is_file() or _safe_is_symlink(db_path) or _safe_is_symlink(db_path.parent):
        return False
    fp = _global_fingerprints(global_dir)
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return (
        meta.get("schema_version") == GLOBAL_SCHEMA_VERSION
        and meta.get("sources_fp") == fp
    )


def _populate_global_connection(
    conn: sqlite3.Connection,
    entries: list[dict[str, Any]],
    sources_fp: str,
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
            domain TEXT NOT NULL,
            date TEXT NOT NULL,
            last_validated TEXT NOT NULL,
            is_stale INTEGER NOT NULL,
            title TEXT NOT NULL,
            rule_summary TEXT NOT NULL,
            resolution TEXT NOT NULL,
            applies_when TEXT NOT NULL,
            not_applies_when TEXT NOT NULL,
            scope_raw TEXT NOT NULL,
            scope_kind TEXT NOT NULL,
            scope_targets_json TEXT NOT NULL,
            portable_content_ok INTEGER NOT NULL,
            proactive_eligible INTEGER NOT NULL,
            mitigation_type TEXT NOT NULL,
            status TEXT NOT NULL,
            tags_raw TEXT NOT NULL,
            tags_expanded TEXT NOT NULL,
            anchors_json TEXT NOT NULL,
            file_order INTEGER NOT NULL
        );
        CREATE INDEX idx_g_canonical ON entries(canonical_key);

        CREATE TABLE anchors (
            entry_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            value_norm TEXT NOT NULL,
            value_raw TEXT NOT NULL
        );
        CREATE INDEX idx_g_anchors ON anchors(kind, value_norm);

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
    for e in entries:
        anchors_compact = [[k, n] for k, n, _ in e["anchors"]]
        anchors_text = " ".join(n for _, n, _ in e["anchors"])
        entry_rows.append(
            (
                e["entry_id"],
                e["stable_id"],
                e["canonical_key"],
                e["domain"],
                e["date"],
                e["last_validated"],
                1 if e["is_stale"] else 0,
                e["title"],
                e["rule_summary"],
                e["resolution"],
                e["applies_when"],
                e["not_applies_when"],
                e["scope_raw"],
                e["scope_kind"],
                json.dumps(e["scope_targets"]),
                1 if e["portable_content_ok"] else 0,
                1 if e["proactive_eligible"] else 0,
                e["mitigation_type"],
                e["status"],
                e["tags_raw"],
                e["tags_expanded"],
                json.dumps(anchors_compact),
                e["file_order"],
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
            entry_id, stable_id, canonical_key, domain, date, last_validated, is_stale,
            title, rule_summary, resolution, applies_when, not_applies_when,
            scope_raw, scope_kind, scope_targets_json, portable_content_ok, proactive_eligible,
            mitigation_type, status, tags_raw, tags_expanded, anchors_json, file_order
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            ("schema_version", GLOBAL_SCHEMA_VERSION),
            ("sources_fp", sources_fp),
            ("total_entries", str(len(entries))),
            ("built_at", datetime.now(timezone.utc).isoformat()),
        ],
    )
    conn.commit()
    return {"total_entries": len(entries), "anchors_count": len(anchor_rows)}


# A hook-path query waits this long for another builder, then answers from memory.
GLOBAL_INDEX_HOOK_LOCK_WAIT = 2.0
_GLOBAL_BUILD_ATTEMPTS = 3


def _fresh_global_index_info(target_db: Path, t0: float) -> dict[str, Any]:
    conn = sqlite3.connect(f"{Path(target_db).resolve().as_uri()}?mode=ro", uri=True)
    try:
        total = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    finally:
        conn.close()
    return {
        "ok": True,
        "rebuilt": False,
        "db_path": str(target_db),
        "db_mode": "disk",
        "total_entries": total,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def build_global_index(
    global_dir: Path | None = None,
    db_path: Path | None = None,
    *,
    force: bool = False,
    lock_timeout: float | None = None,
) -> dict[str, Any]:
    """Compile `~/.mycelium/knowledge/*.md` into SQLite FTS5 + anchor sidecar index.

    Builders of one index file hold one durable lock across fingerprint, parse and
    publish. The source fingerprint is taken before parsing and checked again just
    before the rename: if a domain file changed in between, the build starts over
    (and gives up after a few tries), so an index never pairs old rules with a new
    fingerprint. ``lock_timeout`` bounds the wait for another builder (hook paths
    pass a short one); on timeout nothing is published and ``reason`` says so.
    """
    resolved = resolve_global_knowledge_dir(global_dir)
    if resolved is None:
        return {"ok": False, "reason": "global_dir_unavailable", "total_entries": 0}
    target_db = db_path if db_path is not None else default_global_db_path(resolved)
    if _safe_is_symlink(target_db) or _safe_is_symlink(target_db.parent):
        return {"ok": False, "reason": "symlink_refused", "total_entries": 0}

    t0 = time.perf_counter()
    if not force and _is_global_index_fresh(resolved, target_db):
        return _fresh_global_index_info(target_db, t0)

    target_db.parent.mkdir(parents=True, exist_ok=True)
    try:
        with durable_path_lock(target_db, root=target_db.parent, timeout=lock_timeout):
            # Another builder may have published while this one waited.
            if not force and _is_global_index_fresh(resolved, target_db):
                return _fresh_global_index_info(target_db, t0)
            for _attempt in range(_GLOBAL_BUILD_ATTEMPTS):
                sources_fp = _global_fingerprints(resolved)
                entries = parse_global_knowledge(resolved)
                fd, tmp_name = tempfile.mkstemp(
                    prefix=".global-memory-index-", suffix=".sqlite.tmp", dir=str(target_db.parent)
                )
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    conn = sqlite3.connect(str(tmp_path))
                    try:
                        counts = _populate_global_connection(conn, entries, sources_fp)
                    finally:
                        conn.close()
                    if _global_fingerprints(resolved) != sources_fp:
                        tmp_path.unlink(missing_ok=True)
                        continue  # a domain file changed mid-build: rebuild from the new bytes
                    os.replace(str(tmp_path), str(target_db))
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                return {
                    "ok": True,
                    "rebuilt": True,
                    "db_path": str(target_db),
                    "db_mode": "disk",
                    "total_entries": counts["total_entries"],
                    "anchors_count": counts["anchors_count"],
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            return {"ok": False, "reason": "sources_kept_changing", "total_entries": 0}
    except LockError as exc:
        return {"ok": False, "reason": "index_lock_unavailable", "error": str(exc), "total_entries": 0}


def _open_global_connection(
    global_dir: Path, target_db: Path, *, lock_timeout: float | None = GLOBAL_INDEX_HOOK_LOCK_WAIT
) -> tuple[sqlite3.Connection, dict[str, Any]]:
    try:
        build_info = build_global_index(global_dir, db_path=target_db, force=False, lock_timeout=lock_timeout)
        if not build_info.get("ok"):
            raise OSError(build_info.get("reason", "build_failed"))
        conn = sqlite3.connect(f"{Path(target_db).resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn, build_info
    except (PermissionError, OSError, sqlite3.OperationalError):
        # Unwritable, busy or unstable disk index: answer from an in-memory copy
        # of the current files and publish nothing.
        sources_fp = _global_fingerprints(global_dir)
        entries = parse_global_knowledge(global_dir)
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        counts = _populate_global_connection(conn, entries, sources_fp)
        return conn, {
            "ok": True,
            "rebuilt": True,
            "db_path": ":memory:",
            "db_mode": "memory_fallback",
            "total_entries": counts["total_entries"],
        }


def load_global_quarantined_keys(global_dir: Path) -> set[str]:
    """Return lowercased keys marked ``quarantined=True`` in global-recall-ledger.json."""
    lpath = global_ledger_path(global_dir)
    try:
        if _safe_is_symlink(lpath.parent) or _safe_is_symlink(lpath) or not lpath.is_file():
            return set()
        raw = json.loads(lpath.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, dict):
        return set()
    if str(raw.get("schema_version") or "") != "3":
        return set()  # pre-schema-3 ledgers were scored by a looser oracle
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        return set()
    quarantined: set[str] = set()
    for key, rec in entries.items():
        if not isinstance(key, str) or not isinstance(rec, dict):
            continue
        if rec.get("quarantined") is True:
            quarantined.add(key.lower())
            ckey = rec.get("canonical_key")
            if isinstance(ckey, str) and ckey:
                quarantined.add(ckey.lower())
    return quarantined


def load_global_backed_keys(global_dir: Path) -> set[str]:
    """Lowercased canonical keys with exact re-run credits from >= 2 distinct projects."""
    return {k for k, rec in _ledger_by_lower_key(_load_global_ledger_entries(global_dir)).items() if _auto_verified_backed(rec)}


def query_global_index(
    global_dir: Path | None = None,
    *,
    mode: str = "turn",
    prompt: str = "",
    command: str = "",
    error: str = "",
    exclude_ids: list[str] | None = None,
    max_results: int = 3,
    max_chars: int = 1200,
    min_score: float = DEFAULT_GLOBAL_MIN_SCORE,
    anchor_min_score: float = DEFAULT_GLOBAL_ANCHOR_MIN_SCORE,
    db_path: Path | None = None,
    detail_level: str = "pill",
    score_offset: float = 0.0,
    is_error_event: bool = False,
    repo_name: str = "",
    confirmed_failure: bool = False,
    include_quarantined: bool = False,
) -> dict[str, Any]:
    """Query global `~/.mycelium/knowledge/*.md` with two-lane Status + Scope gating."""
    t0 = time.perf_counter()
    resolved = resolve_global_knowledge_dir(global_dir)
    if resolved is None:
        return {
            "mode": mode,
            "matches": [],
            "excluded_matched_ids": [],
            "excluded_matched_keys": [],
            "suppressed_excluded": 0,
            "suppressed_superseded": 0,
            "suppressed_unreviewed": 0,
            "suppressed_scope": 0,
            "formatted_context": "",
            "elapsed_ms": 0.0,
            "db_mode": "none",
        }
    target_db = db_path if db_path is not None else default_global_db_path(resolved)
    if _safe_is_symlink(target_db) or _safe_is_symlink(target_db.parent):
        return {
            "mode": mode,
            "matches": [],
            "excluded_matched_ids": [],
            "excluded_matched_keys": [],
            "suppressed_excluded": 0,
            "suppressed_superseded": 0,
            "suppressed_unreviewed": 0,
            "suppressed_scope": 0,
            "formatted_context": "",
            "elapsed_ms": 0.0,
            "db_mode": "refused_symlink",
        }

    conn, build_info = _open_global_connection(resolved, target_db)
    try:
        total_entries = max(1, int(build_info.get("total_entries", 1)))
        idf_denom = max(0.7, math.log(max(2, total_entries)))
        ubiquity_cap = max(8, min(18, int(0.05 * total_entries)))

        q_anchors_raw = mi._extract_query_anchors(
            resolved,
            prompt=prompt,
            files=None,
            command=command,
            error=error,
        )
        q_anchors: list[tuple[str, str]] = [
            (k, n) for k, n in q_anchors_raw if k in ("error", "symbol")
        ]
        seen_qa = set(q_anchors)
        combined = "\n".join(p for p in (prompt, command, error) if p)
        for hm in _HYPHEN_LIB_RE.finditer(combined):
            low = hm.group(0).strip("-").lower()
            if len(low) >= 5 and low not in mi._STOPWORDS and ("symbol", low) not in seen_qa:
                seen_qa.add(("symbol", low))
                q_anchors.append(("symbol", low))

        q_terms = mi._tokenize_query(prompt) if mode == "turn" and prompt else []
        excluded_upper = {eid.upper() for eid in (exclude_ids or [])}
        excluded_lower = {eid.lower() for eid in (exclude_ids or [])}
        quarantined_keys = load_global_quarantined_keys(resolved)
        backed_keys = load_global_backed_keys(resolved)

        candidates: dict[str, dict[str, Any]] = {}

        def ensure_cand(row: sqlite3.Row) -> dict[str, Any]:
            eid = row["entry_id"]
            if eid not in candidates:
                candidates[eid] = {
                    "row": row,
                    "anchor_score": 0.0,
                    "bm25_score": 0.0,
                    "matched_anchors": [],
                    "anchor_kinds": set(),
                    "matched_terms": 0,
                    "matched_core_terms": 0,
                    "matched_title_terms": 0,
                }
            return candidates[eid]

        by_kind: dict[str, list[str]] = {}
        for k, n in q_anchors:
            by_kind.setdefault(k, []).append(n)
        for kind, norms in by_kind.items():
            placeholders = ",".join("?" for _ in norms)
            df_sql = f"""
                SELECT a.value_norm, COUNT(DISTINCT a.entry_id) AS df
                FROM anchors a
                JOIN entries e ON e.entry_id = a.entry_id
                WHERE e.status NOT IN ('superseded', 'quarantined')
                  AND a.kind = ? AND a.value_norm IN ({placeholders})
                GROUP BY a.value_norm
            """
            df_map = {
                r["value_norm"]: int(r["df"])
                for r in conn.execute(df_sql, [kind, *norms]).fetchall()
            }
            sql = f"""
                SELECT e.*, a.kind AS a_kind, a.value_norm AS a_norm
                FROM anchors a
                JOIN entries e ON e.entry_id = a.entry_id
                WHERE a.kind = ? AND a.value_norm IN ({placeholders})
            """
            for row in conn.execute(sql, [kind, *norms]):
                df = df_map.get(row["a_norm"], 1)
                if kind == "symbol" and df > ubiquity_cap:
                    continue
                cand = ensure_cand(row)
                tag = f"{kind}:{row['a_norm']}"
                if tag not in cand["matched_anchors"]:
                    cand["matched_anchors"].append(tag)
                    cand["anchor_kinds"].add(kind)
                    eff_w = mi._anchor_weight(kind, mode) / (
                        1.0 + 0.5 * math.log2(max(1, df))
                    )
                    if (
                        kind == "symbol"
                        and mode == "anchor"
                        and error.strip()
                        and row["a_norm"].endswith(("error", "exception"))
                        and row["a_norm"] not in mi._GENERIC_EXCEPTION_NAMES
                    ):
                        eff_w += 2.0
                    cand["anchor_score"] += eff_w

        if mode == "anchor" and error.strip():
            err_low = error.strip().lower()
            err_df_rows = conn.execute(
                """
                SELECT a.value_norm, COUNT(DISTINCT a.entry_id) AS df
                FROM anchors a
                JOIN entries e ON e.entry_id = a.entry_id
                WHERE e.status NOT IN ('superseded', 'quarantined') AND a.kind = 'error'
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
                if len(a_norm) >= 8 and mi.error_text_contains(err_low, a_norm):
                    cand = ensure_cand(row)
                    tag = f"error:{a_norm}"
                    if tag not in cand["matched_anchors"]:
                        df = err_df.get(a_norm, 1)
                        spec_bonus = min(1.5, len(a_norm) / 30.0)
                        eff_w = (mi._anchor_weight("error", mode) + spec_bonus) / (
                            1.0 + 0.5 * math.log2(max(1, df))
                        )
                        cand["matched_anchors"].append(tag)
                        cand["anchor_kinds"].add("error")
                        cand["anchor_score"] += eff_w

        if mode == "turn" and q_terms:
            fts_query = " OR ".join(f'"{t}"' for t in q_terms)
            sql_fts = """
                SELECT e.*,
                       bm25(entries_fts, 0.0, 2.2, 1.5, 0.6, 1.2, 2.0) AS bm25_raw
                FROM entries_fts f
                JOIN entries e ON e.entry_id = f.entry_id
                WHERE entries_fts MATCH ?
                ORDER BY bm25_raw ASC
                LIMIT ?
            """
            try:
                fts_rows = conn.execute(sql_fts, (fts_query, max(30, max_results * 15))).fetchall()
            except sqlite3.Error:
                fts_rows = []
            term_rxs = mi._compile_term_patterns(q_terms)
            for row in fts_rows:
                cand = ensure_cand(row)
                cand["bm25_score"] = max(cand["bm25_score"], max(0.0, -float(row["bm25_raw"])))
                title_hay = (row["title"] or "").lower()
                core_hay = f"{row['title']} {row['rule_summary']} {row['tags_expanded']}".lower()
                matched_core = 0
                matched_title = 0
                for rx in term_rxs:
                    if rx.search(core_hay):
                        matched_core += 1
                        if rx.search(title_hay):
                            matched_title += 1
                cand["matched_terms"] = max(cand["matched_terms"], matched_core)
                cand["matched_core_terms"] = max(cand["matched_core_terms"], matched_core)
                cand["matched_title_terms"] = max(cand["matched_title_terms"], matched_title)

        suppressed_superseded = 0
        suppressed_excluded = 0
        suppressed_unreviewed = 0
        suppressed_scope = 0
        excluded_matched_ids: list[str] = []
        excluded_matched_keys: list[str] = []
        excluded_matches: list[dict[str, Any]] = []
        scored: list[dict[str, Any]] = []

        for eid, cand in candidates.items():
            row = cand["row"]
            ckey = str(row["canonical_key"] or "")
            sid = str(row["stable_id"] or "")
            status = str(row["status"] or "unreviewed")
            if status in OWNER_TERMINAL_STATUSES:
                suppressed_superseded += 1
                continue
            # auto-verified means exact re-run credits from >= 2 projects in the global
            # ledger; a Status line without that backing (e.g. stamped by an older
            # similarity rule) is only an unreviewed hint.
            if status == "auto-verified" and not (ckey and ckey.lower() in backed_keys):
                status = "unreviewed"
            if status == "quarantined":
                continue
            if not include_quarantined and (
                (ckey and ckey.lower() in quarantined_keys) or eid.lower() in quarantined_keys
            ):
                continue

            if not int(row["portable_content_ok"] or 0):
                suppressed_scope += 1
                continue

            scope_kind = str(row["scope_kind"] or "unspecified")
            try:
                scope_targets = json.loads(row["scope_targets_json"] or "[]")
            except ValueError:
                scope_targets = []
            if not _scope_matches_runtime(scope_kind, scope_targets, repo_name):
                suppressed_scope += 1
                continue
            # A free-text Scope the parser cannot interpret is never pushed unprompted;
            # on a matching error it is shown with its Scope text so the reader can judge.
            if scope_kind == "domain_scoped" and not is_error_event:
                suppressed_scope += 1
                continue

            has_error = "error" in cand["anchor_kinds"]
            has_any_anchor = bool(cand["matched_anchors"])

            # Two-lane status gate:
            # - Proactive turns/edits: strictly owner-confirmed / active / auto-verified
            # - Reactive crash (`is_error_event=True`): also allow unreviewed entries
            #   strictly on a confirmed failure whose message matches an `error` anchor.
            is_unreviewed_hint = False
            if status in {"owner-confirmed", "active", "auto-verified"}:
                pass
            elif is_error_event and confirmed_failure and status == "unreviewed" and has_error:
                is_unreviewed_hint = True
            else:
                suppressed_unreviewed += 1
                continue

            anchor_score = cand["anchor_score"]
            bm25_norm = cand["bm25_score"] / idf_denom
            matched_core = cand["matched_core_terms"]
            matched_title = cand["matched_title_terms"]

            is_excluded = (
                eid.upper() in excluded_upper
                or (ckey and ckey.lower() in excluded_lower)
                or (sid and sid.lower() in excluded_lower)
            )

            if mode == "anchor":
                if not has_any_anchor:
                    continue
                base_score = anchor_score
                if not has_error and base_score < anchor_min_score:
                    continue
            else:
                if not has_error:
                    if has_any_anchor:
                        if len(cand["matched_anchors"]) < 2 and matched_core < 1:
                            continue
                    elif matched_core < 2:
                        continue
                    if scope_kind == "domain_scoped" and not has_any_anchor and matched_core < 3:
                        continue
                cov_bonus = (
                    0.7 * max(0, matched_core - 2)
                    if q_terms and matched_core >= len(q_terms) * 0.5
                    else 0.0
                )
                title_bonus = (
                    0.85 * min(3, matched_title)
                    if (matched_core >= 2 or matched_title >= 2)
                    else 0.0
                )
                base_score = (
                    anchor_score
                    + bm25_norm * 1.4
                    + 0.35 * max(0, matched_core - 1)
                    + cov_bonus
                    + title_bonus
                )
                eff_min = (
                    max(min_score, 7.4)
                    if (anchor_score == 0.0 and matched_core == 2 and matched_title <= 1)
                    else min_score
                )
                if not has_error and base_score < eff_min:
                    continue

            if is_excluded:
                # Already shown: reported apart, but only past the same relevance gate a
                # fresh lesson must pass, so an unrelated failure never reaches it.
                suppressed_excluded += 1
                excluded_matched_ids.append(eid)
                excluded_matches.append(
                    mi.excluded_match(eid, sid, ckey, row, cand, tier="global", domain=row["domain"])
                )
                if ckey:
                    excluded_matched_keys.append(ckey)
                continue

            stale_pen = STALE_PENALTY if bool(row["is_stale"]) else 0.0
            total_score = base_score - stale_pen + score_offset

            matched_by = list(cand["matched_anchors"])
            if cand["matched_terms"] > 0:
                matched_by.append(f"terms:{cand['matched_terms']}")

            tier_label = f"global:{row['domain']}"
            if is_unreviewed_hint:
                tier_label += " (unreviewed: not verified, check before applying)"
            if scope_kind == "domain_scoped":
                scope_txt = " ".join(scope_raw_val(row).split())[:80]
                if scope_txt:
                    tier_label += f" (scope: {scope_txt})"

            scored.append(
                {
                    "entry_id": eid,
                    "stable_id": sid,
                    "canonical_key": ckey,
                    "source_file": "global",
                    "domain": row["domain"],
                    "tier": "global",
                    "tier_label": tier_label,
                    "date": row["date"],
                    "title": row["title"],
                    "rule_summary": row["rule_summary"],
                    "resolution": row["resolution"],
                    "applies_when": row["applies_when"],
                    "not_applies_when": row["not_applies_when"],
                    "scope_raw": scope_raw_val(row),
                    "scope_kind": scope_kind,
                    "mitigation_type": row["mitigation_type"],
                    "status": status,
                    "is_stale": bool(row["is_stale"]),
                    "superseded_by": "",
                    "score": round(total_score, 3),
                    "anchor_score": round(anchor_score, 3),
                    "bm25_score": round(cand["bm25_score"], 3),
                    "feedback_delta": 0.0,
                    "matched_terms": cand["matched_terms"],
                    "matched_by": matched_by,
                    "file_order": row["file_order"],
                }
            )

        scored.sort(key=lambda r: (r["score"], r["date"] or "0000-00-00", r["file_order"]), reverse=True)
        top = scored[:max_results] if max_results > 0 else scored
        formatted = mi._format_context(top, max_chars, detail_level=detail_level)
        return {
            "mode": mode,
            "db_path": build_info.get("db_path", ""),
            "db_mode": build_info.get("db_mode", "disk"),
            "matches": top,
            "excluded_matched_ids": excluded_matched_ids,
            "excluded_matched_keys": excluded_matched_keys,
            "excluded_matches": excluded_matches,
            "suppressed_excluded": suppressed_excluded,
            "suppressed_superseded": suppressed_superseded,
            "suppressed_unreviewed": suppressed_unreviewed,
            "suppressed_scope": suppressed_scope,
            "formatted_context": formatted,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    finally:
        conn.close()


def scope_raw_val(row: sqlite3.Row) -> str:
    try:
        return str(row["scope_raw"] or "")
    except (IndexError, KeyError):
        return ""


def federation_enabled() -> bool:
    """The parent/sibling tier opt-in: MYCELIUM_FEDERATED_RECALL=1."""
    return os.environ.get("MYCELIUM_FEDERATED_RECALL", "0").strip() == "1"


def _git_common_dir(root: Path) -> Path | None:
    """The shared git directory of the checkout at *root*, without running git.

    A main checkout's `.git` is that directory. A linked worktree's `.git` is a
    file (`gitdir: <main>/.git/worktrees/<name>`) whose admin directory holds a
    `commondir` file pointing back at the shared one.
    """
    dotgit = root / ".git"
    try:
        if _safe_is_symlink(dotgit):
            return None
        if dotgit.is_dir():
            return dotgit.resolve()
        if not dotgit.is_file():
            return None
        m = re.match(r"gitdir:\s*(.+)", dotgit.read_text(encoding="utf-8", errors="replace")[:4096].strip())
        if not m:
            return None
        gitdir = Path(m.group(1).strip())
        if not gitdir.is_absolute():
            gitdir = root / gitdir
        commondir = gitdir / "commondir"
        if commondir.is_file():
            common = Path(commondir.read_text(encoding="utf-8", errors="replace").strip())
            return (common if common.is_absolute() else gitdir / common).resolve()
        return gitdir.resolve()
    except OSError:
        return None


def _claude_worktree_main(repo_root: Path) -> Path | None:
    """The main checkout for a `<main>/.claude/worktrees/<name>` layout, else None."""
    wt_dir = repo_root.parent
    if wt_dir.name == "worktrees" and wt_dir.parent.name == ".claude":
        return wt_dir.parent.parent
    return None


def find_parent_living_dirs(repo_root: Path, max_depth: int = 3) -> list[Path]:
    """Walk up from *repo_root* collecting parent meta-project `.living/` dirs.

    An ancestor that is the same repository is not a parent project: a git
    worktree at `proj/.claude/worktrees/feat` would otherwise read its own main
    checkout `proj/.living` as a parent tier. Same repository means the same
    shared git directory, or (without git metadata) the `.claude/worktrees`
    layout. A different repository nested inside a meta-project directory is
    still a child of that meta-project: the umbrella layout has no other marker.
    """
    parents: list[Path] = []
    home_res = Path.home().resolve()
    root_res = repo_root.resolve()
    own_git = _git_common_dir(root_res)
    layout_main = _claude_worktree_main(root_res)
    cur = root_res.parent
    budget = max_depth
    restarted = False
    while budget > 0:
        budget -= 1
        if cur == cur.parent or cur == home_res:
            break
        if _safe_is_symlink(cur):
            break
        cand = cur / ".living"
        try:
            same_repo = cur == layout_main or (own_git is not None and _git_common_dir(cur) == own_git)
        except OSError:
            same_repo = False
        if same_repo:
            # The session's own main checkout: not a parent, but its parents
            # are this worktree's parents too. Walk on from it with a full budget.
            if not restarted:
                restarted = True
                budget = max_depth
        else:
            try:
                if not _safe_is_symlink(cand) and cand.is_dir():
                    parents.append(cand)
            except OSError:
                pass
        cur = cur.parent
    return parents


def _resolve_read_db_path(
    living_dir: Path,
    *,
    cache_dir: Path | None,
    prefix: str,
) -> Path | None:
    if cache_dir is not None:
        key = hashlib.sha256(str(living_dir.resolve()).encode("utf-8")).hexdigest()[:12]
        return cache_dir / f"{prefix}-{key}.sqlite"
    return None


def _split_exclusions_by_tier(
    exclude_ids: list[str] | None,
) -> tuple[list[str], list[str], list[str]]:
    """Scope bare display IDs away from parent/global so local `L-1` never suppresses parent `L-1`."""
    local_excl: list[str] = []
    parent_excl: list[str] = []
    global_excl: list[str] = []
    for raw in exclude_ids or []:
        tok = str(raw).strip()
        if not tok:
            continue
        low = tok.lower()
        if low.startswith("local:"):
            local_excl.append(tok)
        elif low.startswith("parent:"):
            parent_excl.append(tok)
        elif low.startswith("global:") or tok.upper().startswith("G-"):
            global_excl.append(tok)
        else:
            local_excl.append(tok)
    return local_excl, parent_excl, global_excl


def _parent_exclusions_for_store(parent_excl: list[str], parent_name: str) -> list[str]:
    """Translate ``parent:<store>:<stable-id>`` exclusions into that parent's own ``local:`` keys.

    The parent's index keys its entries ``local:<store>:<stable-id>``, so the
    child's ``parent:`` keys must be rewritten before the parent query, or
    already-shown lessons keep filling the parent's result slots. Keys for
    another store are dropped.
    """
    prefix = f"parent:{mi.sanitize_store_slug(parent_name)}:"
    out: list[str] = []
    for tok in parent_excl:
        if tok.lower().startswith(prefix):
            sid = tok[len(prefix):]
            if sid:
                out.append(mi.make_canonical_key("local", parent_name, sid))
    return out


def _tier_error(exc: BaseException) -> str:
    """A one-line reason for a tier that failed, kept short for the result payload."""
    return f"{type(exc).__name__}: {exc}"[:200]


def query_federated(
    living_dir: Path,
    *,
    mode: str = "turn",
    prompt: str = "",
    files: list[str] | None = None,
    command: str = "",
    error: str = "",
    exclude_ids: list[str] | None = None,
    max_results: int = 4,
    max_chars: int = 1600,
    min_score: float = 6.2,
    include_superseded: bool = False,
    detail_level: str = "pill",
    include_parent: bool | None = None,
    include_global: bool | None = None,
    local_db_path: Path | None = None,
    global_dir: Path | None = None,
    global_db_path: Path | None = None,
    cache_dir: Path | None = None,
    is_error_event: bool = False,
    confirmed_failure: bool = False,
    include_quarantined: bool = False,
) -> dict[str, Any]:
    """Run 3-tier federated retrieval with tier-safe canonical keys & opt-in defaults.

    ``include_quarantined`` is set on error events only: quarantine pauses unprompted
    (proactive) pushes, while a matching error can still surface the entry so it can
    earn an exact re-run credit. ``confirmed_failure`` gates the unreviewed-hint lane.
    """
    t0 = time.perf_counter()
    resolved_local = mi._validate_living_dir(living_dir)
    repo_root = resolved_local.parent
    local_excl, parent_excl, global_excl = _split_exclusions_by_tier(exclude_ids)
    # Each tier returns a wider pool than the display limit: the title dedupe and the
    # pause filter below can drop several of a tier's top lessons, and the limit applies
    # to what is left after them.
    tier_pool = max(max_results * 3, 10) if max_results > 0 else 0
    fed_cache_dir = cache_dir if cache_dir is not None else (repo_root / ".mycelium" / "federated-cache")

    if include_parent is None:
        include_parent = federation_enabled()
    if include_global is None:
        include_global = os.environ.get("MYCELIUM_GLOBAL_RECALL", "0").strip() == "1"

    # Tier 1: Local project
    if local_db_path is None and cache_dir is not None:
        local_db_path = _resolve_read_db_path(resolved_local, cache_dir=cache_dir, prefix="local")
    res_local = mi.query_index(
        resolved_local,
        mode=mode,
        prompt=prompt,
        files=files,
        command=command,
        error=error,
        db_path=local_db_path,
        exclude_ids=local_excl,
        max_results=tier_pool,
        max_chars=max_chars,
        min_score=min_score,
        include_superseded=include_superseded,
        include_quarantined=include_quarantined,
        detail_level=detail_level,
    )
    local_matches: list[dict[str, Any]] = []
    for m in res_local.get("matches", []):
        item = dict(m)
        item["tier"] = "local"
        item["tier_label"] = "local"
        item["_tier_prio"] = 3
        local_matches.append(item)

    excluded_matched: list[str] = list(res_local.get("excluded_matched_ids") or [])
    excluded_keys: list[str] = list(res_local.get("excluded_matched_keys") or [])
    suppressed_excl = int(res_local.get("suppressed_excluded", 0))
    # Already-shown lessons that matched, with their reasons, from every tier. Exclusions
    # apply inside each tier, before the cross-tier title dedupe below, so an unseen
    # parent or global twin of a shown local lesson still comes through.
    excluded_matches: list[dict[str, Any]] = [
        {**m, "tier": "local"} for m in (res_local.get("excluded_matches") or []) if isinstance(m, dict)
    ]
    suppressed_sup = int(res_local.get("suppressed_superseded", 0))

    has_portable_signal = bool((prompt or "").strip() or (command or "").strip() or (error or "").strip())

    # A pause the child recorded for a parent or global lesson (keys parent:/global:
    # in the child's own ledger) holds wherever the child queries that lesson.
    child_paused = set() if include_quarantined else mi._load_quarantined_keys(repo_root)

    # A tier that fails is left out of the answer; the reason is kept here, not printed.
    tier_errors: dict[str, str] = {}

    # Tier 2: Parent meta-project(s)
    parent_matches: list[dict[str, Any]] = []
    if include_parent and has_portable_signal:
        for p_living in find_parent_living_dirs(repo_root):
            existing_p_db = mi.default_db_path(p_living)
            if cache_dir is None and mi._is_index_fresh(p_living, existing_p_db):
                p_db: Path | None = existing_p_db
            else:
                p_db = _resolve_read_db_path(p_living, cache_dir=fed_cache_dir, prefix="parent")
            parent_name = p_living.parent.name
            try:
                p_res = mi.query_index(
                    p_living,
                    mode=mode,
                    prompt=prompt,
                    files=None,
                    command=command,
                    error=error,
                    db_path=p_db,
                    exclude_ids=_parent_exclusions_for_store(parent_excl, parent_name),
                    max_results=tier_pool,
                    max_chars=max_chars,
                    min_score=min_score,
                    include_superseded=include_superseded,
                    include_quarantined=include_quarantined,
                    detail_level=detail_level,
                )
            except Exception as exc:
                tier_errors[f"parent:{parent_name}"] = _tier_error(exc)
                continue
            for m in p_res.get("matches", []):
                item = dict(m)
                sid = str(item.get("stable_id") or item.get("entry_id") or "")
                item["tier"] = "parent"
                item["tier_label"] = f"parent:{parent_name}"
                item["domain"] = parent_name
                item["canonical_key"] = mi.make_canonical_key("parent", parent_name, sid)
                if item["canonical_key"].lower() in child_paused:
                    continue
                item["score"] = round(float(item.get("score", 0.0)) - PARENT_TIER_DISCOUNT, 3)
                item["_tier_prio"] = 2
                parent_matches.append(item)
            for deid in p_res.get("excluded_matched_ids") or []:
                if deid not in excluded_matched:
                    excluded_matched.append(deid)
            for dk in p_res.get("excluded_matched_keys") or []:
                psid = dk.rsplit(":", 1)[-1]
                pck = mi.make_canonical_key("parent", parent_name, psid)
                if pck not in excluded_keys:
                    excluded_keys.append(pck)
            for em in p_res.get("excluded_matches") or []:
                if not isinstance(em, dict):
                    continue
                psid = str(em.get("stable_id") or em.get("entry_id") or "")
                excluded_matches.append({
                    **em,
                    "tier": "parent",
                    "domain": parent_name,
                    "canonical_key": mi.make_canonical_key("parent", parent_name, psid),
                })
            suppressed_excl += int(p_res.get("suppressed_excluded", 0))
            suppressed_sup += int(p_res.get("suppressed_superseded", 0))

    # Tier 3: Global knowledge (opt-in only, two-lane status + scope gated)
    global_matches: list[dict[str, Any]] = []
    if include_global and has_portable_signal and (is_error_event or mode == "turn" or command or error):
        resolved_gdir = resolve_global_knowledge_dir(global_dir)
        if resolved_gdir is not None:
            existing_g_db = default_global_db_path(resolved_gdir)
            if global_db_path is not None:
                g_db: Path | None = global_db_path
            elif cache_dir is None and _is_global_index_fresh(resolved_gdir, existing_g_db):
                g_db = existing_g_db
            else:
                g_db = _resolve_read_db_path(resolved_gdir, cache_dir=fed_cache_dir, prefix="global")
            try:
                g_res = query_global_index(
                    resolved_gdir,
                    mode=mode,
                    prompt=prompt,
                    command=command,
                    error=error,
                    exclude_ids=global_excl,
                    max_results=tier_pool,
                    max_chars=max_chars,
                    db_path=g_db,
                    detail_level=detail_level,
                    score_offset=-GLOBAL_TIER_DISCOUNT,
                    is_error_event=is_error_event,
                    confirmed_failure=confirmed_failure,
                    include_quarantined=include_quarantined,
                    repo_name=repo_root.name,
                )
                for m in g_res.get("matches", []):
                    item = dict(m)
                    if str(item.get("canonical_key") or "").lower() in child_paused:
                        continue
                    item["_tier_prio"] = 1
                    global_matches.append(item)
                for deid in g_res.get("excluded_matched_ids") or []:
                    if deid not in excluded_matched:
                        excluded_matched.append(deid)
                for dk in g_res.get("excluded_matched_keys") or []:
                    if dk not in excluded_keys:
                        excluded_keys.append(dk)
                excluded_matches += [m for m in (g_res.get("excluded_matches") or []) if isinstance(m, dict)]
                suppressed_excl += int(g_res.get("suppressed_excluded", 0))
                suppressed_sup += int(g_res.get("suppressed_superseded", 0))
            except Exception as exc:
                tier_errors["global"] = _tier_error(exc)

    # Merge with tier-priority and canonical_key + normalized-title dedup (`local > parent > global`)
    all_raw = local_matches + parent_matches + global_matches
    all_raw.sort(
        key=lambda r: (
            int(r.get("_tier_prio", 1)),
            float(r.get("score", 0.0)),
            str(r.get("date") or "0000-00-00"),
        ),
        reverse=True,
    )
    deduped: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seen_keys: set[str] = set()
    for item in all_raw:
        ckey = str(item.get("canonical_key") or "") or f"{item.get('tier', 'local')}:{item.get('entry_id', '')}"
        if ckey in seen_keys:
            continue
        tkey = _norm_title_key(str(item.get("title") or ""))
        if tkey and tkey in seen_titles:
            continue
        seen_keys.add(ckey)
        if tkey:
            seen_titles.add(tkey)
        item.pop("_tier_prio", None)
        deduped.append(item)

    deduped.sort(
        key=lambda r: (float(r.get("score", 0.0)), str(r.get("date") or "0000-00-00")),
        reverse=True,
    )
    top = deduped[:max_results] if max_results > 0 else deduped
    formatted, delivered_top = mi._format_context_with_items(top, max_chars, detail_level=detail_level)

    tier_counts = {
        "local": sum(1 for m in delivered_top if m.get("tier") == "local"),
        "parent": sum(1 for m in delivered_top if m.get("tier") == "parent"),
        "global": sum(1 for m in delivered_top if m.get("tier") == "global"),
    }

    return {
        "mode": mode,
        "detail_level": detail_level,
        "db_path": res_local.get("db_path", ""),
        "db_mode": res_local.get("db_mode", "disk"),
        "tier_counts": tier_counts,
        "matches": delivered_top,
        "excluded_matched_ids": excluded_matched,
        "excluded_matched_keys": excluded_keys,
        "excluded_matches": excluded_matches,
        "suppressed_excluded": suppressed_excl,
        "suppressed_superseded": suppressed_sup,
        "formatted_context": formatted,
        "tier_errors": tier_errors,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def is_transferable_entry(entry: dict[str, Any]) -> bool:
    """Heuristic check: True when an entry captures generalizable tool/library/language knowledge."""
    text = "\n".join(
        str(entry.get(k) or "")
        for k in ("title", "rule_summary", "applies_when", "tags_raw")
    )
    if _TRANSFERABLE_HINTS_RE.search(text):
        return True
    for a in entry.get("anchors") or []:
        kind = a[0] if isinstance(a, (tuple, list)) and len(a) >= 2 else ""
        if kind == "error":
            return True
    return False


def _title_word_set(title: str) -> set[str]:
    cleaned = _norm_title_key(title)
    return {w for w in cleaned.split() if len(w) >= 4 and w not in _PROMO_STOPWORDS}


def _passes_local_portability_gate(live: dict[str, Any]) -> bool:
    if not is_transferable_entry(live):
        return False
    title = str(live.get("title") or "")
    rule_sum = str(live.get("rule_summary") or "").strip()
    if len(rule_sum) < 12:
        return False
    scope_kind, _ = _classify_scope(str(live.get("applies_when") or ""))
    if scope_kind == "project_restricted":
        return False
    return bool(_extract_global_anchors(f"{title}\n{rule_sum}\n{live.get('tags_raw', '')}"))


_PROVENANCE_VERBS = (
    r"(?:auto-transferred|transferred|transfer|promoted|adapted|copied|copy|ported|borrowed|"
    r"imported|taken|cross-pollinated|carried|brought|moved)"
)
# A field naming where a learning came from: Source / Source project / Origin /
# Origin project / Original source.
_ORIGIN_FIELD = r"\b(?:source(?:\s+project)?|origin(?:al)?(?:\s+(?:project|source))?)\W{0,6}:\W{0,4}"
# Optional leading path segments, so "lab/alpha L-12" or "lab/alpha/.living/learnings.md" name alpha.
_ORIGIN_PATH_PREFIX = r"(?:[\w.~-]+/)*"
_UMBRELLA_WORDS = r"(?:the\s+)?(?:umbrella|meta-project|meta project|parent project|sibling project|another project|other project)"
# A project name, not a file named after it ("data/alpha.csv") nor a longer name ("alpha-tools").
_NAME_END = r"(?![\w-])(?!\.\w)"


def _is_provenance_copy(body: str, other_projects: set[str]) -> bool:
    """A learning that says it came from another project is a copy, not a recurrence.

    Counts: "auto-transferred"; a provenance verb ("copied", "ported over", "adapted,
    with edits,", ...) + "from" followed (within 40 characters) by a sibling project's
    name or an umbrella/parent-project phrase; "originally [verb] in/from <sibling>";
    or a Source/Origin field naming a sibling, also as a path ("lab/alpha L-12").
    A bare "from", a negated verb ("not copied from"), an unrelated "source:", a file
    named after a sibling ("data/alpha.csv") or a longer name ("alpha-tools") does not.
    """
    if re.search(r"auto-transferred", body, re.IGNORECASE):
        return True
    names = [re.escape(n) for n in sorted(other_projects) if len(n) >= 3]
    targets = _UMBRELLA_WORDS + (("|" + "|".join(rf"(?<![\w-]){n}{_NAME_END}" for n in names)) if names else "")
    if re.search(
        rf"(?<!\bnot\s)(?<!\bnever\s)\b{_PROVENANCE_VERBS}(?:\s+over)?(?:\s*,[^,\n]{{0,30}},)?\s+from\b"
        rf"[^\n]{{0,40}}?(?:{targets})",
        body,
        re.IGNORECASE,
    ):
        return True
    # "Originally learned/caught/came in|from alpha" (one verb, or none), not
    # "Originally I suspected the proxy in alpha" (a subject or article starts a new clause).
    if re.search(
        r"\boriginally\s+(?:(?!(?:i|we|you|they|he|she|it|the|a|an|this|that|my|our)\b)[a-z]+\s+)?"
        rf"(?:in|from|at)\s+(?:the\s+)?(?:project\s+)?(?:{targets})",
        body,
        re.IGNORECASE,
    ):
        return True
    if names and re.search(
        _ORIGIN_FIELD + _ORIGIN_PATH_PREFIX + "(?:" + "|".join(rf"{n}{_NAME_END}" for n in names) + ")",
        body,
        re.IGNORECASE,
    ):
        return True
    return False


def _near_verbatim(a: str, b: str) -> bool:
    """Same rule wording, allowing at most three extra words at the start or end."""
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    extra = len(long_) - len(short)
    if len(short) < 6 or extra > 3:
        return False
    return any(long_[k : k + len(short)] == short for k in range(extra + 1))


def _norm_rule_text(entry: dict[str, Any], strip_names: set[str] | None = None) -> str:
    """Rule text as comparable tokens (dotted identifiers kept, trailing dots and project names dropped)."""
    toks = re.findall(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*", str(entry.get("rule_summary") or "").lower())
    names = {n.lower() for n in (strip_names or set())}
    return " ".join(t for t in toks if t not in names)


# `--confirm` is the user's consent to write to a store every project reads; an
# agent must not supply it on its own.
GLOBAL_WRITES_DISABLED_HINT = (
    "global writes are off. Ask the user whether to write to the shared global store "
    "(~/.mycelium/knowledge) and pass --confirm only after they explicitly agree; "
    "or the user can set MYCELIUM_GLOBAL_RECALL=1"
)


def global_writes_allowed(confirm: bool = False) -> bool:
    """Writes to the shared global store need the global opt-in or an explicit confirm."""
    return bool(confirm) or os.environ.get("MYCELIUM_GLOBAL_RECALL", "").strip() == "1"


def _load_global_ledger_state(resolved: Path) -> tuple[dict[str, Any], str]:
    """Global ledger records plus how they were read.

    The state is ``ok`` (a readable schema-3 ledger), ``absent`` (no ledger file),
    ``pre_v3`` (a readable older ledger with schema "1" or "2"; the ledger writer
    archives and discards these, so they hold no exact re-run credits) or ``unreadable``
    (unparseable, unreadable, symlinked, no or a newer schema, or the wrong shape; every
    build has written a schema_version, so a ledger without one is not an old one). Only
    ``unreadable`` is a failure to measure: callers must not treat it as "no credits"
    when that would rewrite an owner's file.
    """
    lpath = global_ledger_path(resolved)
    try:
        if _safe_is_symlink(lpath) or _safe_is_symlink(lpath.parent):
            return {}, "unreadable"
        if not lpath.exists():
            return {}, "absent"
        if not lpath.is_file():
            return {}, "unreadable"
        raw = json.loads(lpath.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}, "unreadable"
    if not isinstance(raw, dict):
        return {}, "unreadable"
    schema = str(raw.get("schema_version") if raw.get("schema_version") is not None else "").strip()
    if schema != "3":
        if schema in {"1", "2"}:
            return {}, "pre_v3"
        return {}, "unreadable"
    ents = raw.get("entries")
    if not isinstance(ents, dict):
        return {}, "unreadable"
    return ents, "ok"


def _load_global_ledger_entries(resolved: Path) -> dict[str, Any]:
    return _load_global_ledger_state(resolved)[0]


def _ledger_by_lower_key(entries: dict[str, Any]) -> dict[str, Any]:
    """Ledger records keyed by lowercased canonical key: one lookup for query, triage and audit."""
    return {k.lower(): v for k, v in entries.items() if isinstance(k, str)}


def _ledger_record_malformed(rec: Any) -> bool:
    """A ledger record that exists for the key but cannot be read as credits.

    A missing record (None) means "no credits"; a record of the wrong shape means the
    credits could not be measured, which must not be read as "no credits".
    """
    if rec is None:
        return False
    if not isinstance(rec, dict):
        return True
    helped = rec.get("projects_helped")
    return helped is not None and not isinstance(helped, list)


def _auto_verified_backed(rec: Any) -> bool:
    """An auto-verified Status holds only with exact re-run credits from >= 2 distinct projects."""
    if not isinstance(rec, dict):
        return False
    helped = rec.get("projects_helped")
    if not isinstance(helped, list):
        return False
    return len({str(x) for x in helped}) >= 2


def global_write_lock_path(global_dir: Path) -> Path:
    """The one durable lock every writer of a global domain file holds (promote and triage)."""
    return Path(global_dir).resolve() / ".global-write.lock"


def _ledger_count(rec: dict[str, Any], field: str) -> int | None:
    """A ledger counter as an int (missing = 0); None when the stored value is not a count."""
    val = rec.get(field, 0)
    if val is None or val == "":
        return 0
    if isinstance(val, bool):
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def _lifetime_post_injection_error(rec: dict[str, Any]) -> int | None:
    """Repeat failures ever recorded, released ones included; None when unreadable.

    Derived rather than trusted: a release by an earlier build stored 0 at the top
    level and kept the count only in ``released_post_injection_error``.
    """
    outcomes = rec.get("outcomes")
    if outcomes is None:
        outcomes = {}
    if not isinstance(outcomes, dict):
        return None
    stored = _ledger_count(rec, "post_injection_error")
    since = _ledger_count(outcomes, "post_injection_error")
    released = _ledger_count(rec, "released_post_injection_error")
    if stored is None or since is None or released is None:
        return None
    return max(stored, since + released)


def _multi_project_evidence(rec: dict[str, Any]) -> tuple[bool, int]:
    """True when exact re-run credits came from >= 2 distinct projects with no failures.

    A malformed record (projects_helped not a list, an unparseable failure count) is not
    evidence: a string "proj:a" must not count as several projects.
    """
    if not isinstance(rec, dict):
        return False, 0
    raw_helped = rec.get("projects_helped")
    if raw_helped is None:
        raw_helped = []
    if not isinstance(raw_helped, list):
        return False, 0
    helped = len(set(str(x) for x in raw_helped))
    post_err = _lifetime_post_injection_error(rec)
    return (helped >= 2 and post_err == 0 and not rec.get("quarantined")), helped


def _last_credit_date(rec: dict[str, Any]) -> str:
    """The date of the latest exact re-run credit, when the ledger's last outcome is that credit."""
    if str(rec.get("last_outcome") or "") != "verified_crash_resolved":
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(rec.get("last_updated") or ""))
    if not m:
        return ""
    try:  # a corrupted ledger can hold an impossible date; fall back to the promotion date
        datetime.strptime(m.group(1), "%Y-%m-%d")
    except ValueError:
        return ""
    return m.group(1)


def scan_promotion_candidates(
    repo_root: Path,
    *,
    siblings_root: Path | None = None,
    global_dir: Path | None = None,
    max_siblings: int = 25,
) -> dict[str, Any]:
    """Identify objective, portable global promotion candidates (read-only)."""
    repo_root = repo_root.resolve()
    resolved_gdir = resolve_global_knowledge_dir(global_dir)
    global_entries = parse_global_knowledge(resolved_gdir) if resolved_gdir else []
    global_titles = {_norm_title_key(e["title"]) for e in global_entries if e.get("title")}

    # 1. Local ledger verified exact-command crash recoveries (`>= 2`, 0 errors, not quarantined)
    local_candidates: list[dict[str, Any]] = []
    ledger_path = repo_root / ".mycelium" / "recall-ledger.json"
    living_dir = repo_root / ".living"
    # Credited entries are found by canonical key only: entry ids (L-N) are positional
    # and point at a different learning once an earlier one is removed.
    by_ckey: dict[str, dict[str, Any]] = {}
    skipped_missing: list[dict[str, Any]] = []
    # Candidates refused because their text names a path or a project: reported,
    # never dropped silently.
    skipped_private: list[dict[str, Any]] = []
    if living_dir.is_dir() and not _safe_is_symlink(living_dir):
        try:
            for e in mi.parse_living_entries(living_dir):
                if e.get("canonical_key"):
                    by_ckey[str(e["canonical_key"])] = e
        except Exception:
            pass

    if ledger_path.is_file() and not _safe_is_symlink(ledger_path) and not _safe_is_symlink(ledger_path.parent):
        try:
            ledger = json.loads(ledger_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            ledger = {}
        if not isinstance(ledger, dict) or str(ledger.get("schema_version") or "") != "3":
            ledger = {}
        local_entries = ledger.get("entries")
        if not isinstance(local_entries, dict):
            local_entries = {}
        for key, rec in sorted(local_entries.items(), key=lambda kv: str(kv[0])):
            if not isinstance(rec, dict):
                continue
            if str(rec.get("tier") or "local") != "local" or str(key).startswith("global:"):
                continue
            if rec.get("quarantined") is True:
                continue
            crash_res = _ledger_count(rec, "verified_crash_resolved")
            post_err = _lifetime_post_injection_error(rec)
            if crash_res is None or post_err is None:
                continue  # an unreadable counter is not a credit
            eid = str(rec.get("entry_id") or key)
            ckey_str = str(rec.get("canonical_key") or key)
            live = by_ckey.get(ckey_str)
            if not live:
                if crash_res >= 2 and post_err == 0:
                    skipped_missing.append(
                        {
                            "canonical_key": ckey_str,
                            "entry_id": eid,
                            "title": str(rec.get("title") or ""),
                            "reason": "credited_entry_not_found",
                        }
                    )
                continue
            if live.get("status") != "active":
                continue
            title = str(live.get("title") or rec.get("title") or "")
            if crash_res >= 2 and post_err == 0:
                tkey = _norm_title_key(title)
                if tkey in global_titles:
                    continue
                if _passes_local_portability_gate(live):
                    reason = private_text_reason(_promotable_text(live), [])
                    if reason:
                        skipped_private.append(
                            {"canonical_key": str(live.get("canonical_key") or key),
                             "entry_id": str(live.get("entry_id") or eid), "title": title, "reason": reason}
                        )
                        continue
                    local_candidates.append(
                        {
                            "canonical_key": str(live.get("canonical_key") or key),
                            "entry_id": str(live.get("entry_id") or eid),
                            "title": title,
                            "verified_crash_resolved": crash_res,
                            "post_injection_error": post_err,
                            "source_project": repo_root.name,
                            "last_credit_date": _last_credit_date(rec),
                            "reason": "verified_crash_recovery_portable",
                        }
                    )

    # 2. Independent cross-subproject recurrence across sibling .living/learnings.md
    cross_candidates: list[dict[str, Any]] = []
    # Reading sibling projects needs the same opt-in as reading the parent tier
    # (MYCELIUM_FEDERATED_RECALL=1), or an explicit --siblings-root.
    search_root: Path | None = None
    if siblings_root is not None:
        search_root = siblings_root.resolve()
    elif federation_enabled():
        parent_livings = find_parent_living_dirs(repo_root)
        search_root = parent_livings[0].parent if parent_livings else None
    if search_root is not None and search_root.is_dir() and not _safe_is_symlink(search_root):
        skip_names = {".git", "node_modules", "__pycache__", ".venv", "venv", "data", "outputs"}
        # The umbrella's own `.living` aggregates its children, so it is not an
        # independent project and is not scanned.
        sub_livings: list[Path] = []
        try:
            for child in sorted(search_root.iterdir()):
                if len(sub_livings) >= max_siblings:
                    break
                if _safe_is_symlink(child) or not child.is_dir():
                    continue
                if child.name in skip_names or child.name.startswith(("_wt_", ".")):
                    continue
                cl = child / ".living"
                if cl.is_dir() and not _safe_is_symlink(cl):
                    sub_livings.append(cl)
        except OSError:
            pass

        proj_entries: list[tuple[str, dict[str, Any], set[str], str, str]] = []
        all_projects = {ldir.parent.name for ldir in sub_livings}
        for ldir in sub_livings:
            proj = ldir.parent.name
            lpath = ldir / "learnings.md"
            if not lpath.is_file() or _safe_is_symlink(lpath):
                continue
            try:
                ents, _ = mi._parse_single_file(lpath, "learnings", "L")
            except Exception:
                continue
            for e in ents:
                if str(e.get("status") or "active") != "active":
                    continue  # superseded, rejected, contradicted, invalidated or held
                if _is_provenance_copy(str(e.get("body") or ""), all_projects - {proj}):
                    continue  # transferred/promoted copies are not independent recurrences
                tkey = _norm_title_key(str(e.get("title") or ""))
                if not tkey or tkey in global_titles:
                    continue
                wset = _title_word_set(str(e.get("title") or ""))
                if len(wset) < 3 or not _passes_local_portability_gate(e):
                    continue
                proj_entries.append((proj, e, wset, tkey, _norm_rule_text(e, all_projects)))

        visited: set[int] = set()
        for idx, (proj_i, ent_i, ws_i, tk_i, rule_i) in enumerate(proj_entries):
            if idx in visited:
                continue
            cluster_projects = {proj_i}
            cluster_refs = [
                {"project": proj_i, "entry_id": ent_i["entry_id"], "title": ent_i["title"], "date": ent_i.get("date", "")}
            ]
            cluster_ents = [ent_i]
            for jdx in range(idx + 1, len(proj_entries)):
                if jdx in visited:
                    continue
                proj_j, ent_j, ws_j, tk_j, rule_j = proj_entries[jdx]
                if proj_j == proj_i:
                    continue
                if _near_verbatim(rule_i, rule_j):
                    visited.add(jdx)  # (near-)verbatim copy of the same rule: not independent
                    continue
                if tk_i == tk_j:
                    sim = 1.0
                else:
                    inter = len(ws_i & ws_j)
                    if inter < 3:
                        continue
                    union = len(ws_i | ws_j)
                    sim = inter / union if union else 0.0
                if sim >= 0.65:
                    visited.add(jdx)
                    cluster_projects.add(proj_j)
                    cluster_refs.append(
                        {"project": proj_j, "entry_id": ent_j["entry_id"], "title": ent_j["title"], "date": ent_j.get("date", "")}
                    )
                    cluster_ents.append(ent_j)
            if len(cluster_projects) >= 2:
                visited.add(idx)
                # The wording written to the global store is the first one that
                # names no path and no project; a cluster without one is refused.
                names = sorted(cluster_projects)
                reasons = [
                    private_text_reason(f"{e.get('title') or ''}\n{e.get('rule_summary') or ''}", names)
                    for e in cluster_ents
                ]
                clean = [e for e, r in zip(cluster_ents, reasons) if not r]
                if not clean:
                    skipped_private.append(
                        {"title": ent_i["title"], "project_count": len(cluster_projects), "reason": reasons[0]}
                    )
                    continue
                rep_ent = clean[0]
                cross_candidates.append(
                    {
                        "title": rep_ent["title"],
                        "rule_summary": rep_ent.get("rule_summary") or rep_ent["title"],
                        "distinct_projects": sorted(cluster_projects),
                        "project_count": len(cluster_projects),
                        "occurrences": cluster_refs[:8],
                        "earliest_date": min((r["date"] for r in cluster_refs if r.get("date")), default=""),
                        "reason": "cross_project_recurrence",
                    }
                )
        cross_candidates.sort(key=lambda c: (-c["project_count"], c["title"]))

    return {
        "ok": True,
        "repo_root": str(repo_root),
        "global_knowledge_entries": len(global_entries),
        "candidate_global_promotion": local_candidates,
        "skipped_missing_entries": skipped_missing,
        "skipped_private": skipped_private,
        "cross_project_candidates": cross_candidates,
    }


def _promotable_text(entry: dict[str, Any]) -> str:
    """The fields of a learning that promotion copies into the global store."""
    return "\n".join(str(entry.get(k) or "") for k in ("title", "rule_summary", "applies_when", "tags_raw"))


def private_text_reason(text: str, project_names: list[str]) -> str:
    """Why text may not go to the shared store ("absolute_path", "names_a_project"), or "".

    Public: promotion and `record_living_entry.py global` share this one check.
    """
    if _has_absolute_path(text):
        return "absolute_path"
    if _names_a_project(text, project_names):
        return "names_a_project"
    return ""


def _names_a_project(text: str, project_names: list[str]) -> bool:
    """True when text names one of these projects as a whole word (names under 4 chars ignored)."""
    for name in project_names:
        name = str(name or "").strip()
        if len(name) >= 4 and re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.IGNORECASE):
            return True
    return False


def _infer_global_domain(entry_text: str) -> str:
    low = entry_text.lower()
    rules = (
        (("pytest", "conftest", "fixture", "assert "), "testing-patterns"),
        (("matplotlib", "figstyle", "fonttype", "savefig", "600 dpi", "overlap_check"), "figure-standards"),
        (("pydantic", "asyncio", "tarfile", "structlog", "isinstance", "python"), "python-patterns"),
        (("sqlite", "parquet", "csv", "npz", "arrow", "json", "unicode"), "data-formats"),
        (("git", "worktree", "merge", "rebase", "cherry-pick"), "git-workflows"),
        (("slurm", "sbatch", "conda", "venv", "uv ", "docker", "macos"), "environment-setup"),
        (("claude -p", "codex", "haiku", "sonnet", "llm", "prompt"), "llm-patterns"),
    )
    for kws, domain in rules:
        if any(k in low for k in kws):
            return domain
    return "debugging-patterns"


def apply_promotions(
    repo_root: Path,
    *,
    global_dir: Path | None = None,
    siblings_root: Path | None = None,
    domain_override: str | None = None,
    include_cross_project: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Copy verified portable candidates into the global store as `Status: unreviewed`.

    A promoted entry is shown only on matching confirmed failures until
    `triage-global --apply` finds exact re-run credits from at least two distinct
    projects in the global ledger. Writing requires MYCELIUM_GLOBAL_RECALL=1 or
    ``confirm=True``.
    """
    import record_living_entry as rle

    if not global_writes_allowed(confirm):
        return {
            "ok": False,
            "reason": "global_writes_disabled",
            "hint": GLOBAL_WRITES_DISABLED_HINT,
            "promoted": [],
            "skipped_duplicates": [],
            "skipped_missing_entries": [],
            "errors": [],
        }
    repo_root = repo_root.resolve()
    resolved_gdir = resolve_global_knowledge_dir(global_dir)
    if resolved_gdir is None:
        # Not there yet: create the directory the caller or the environment named
        # (MYCELIUM_GLOBAL_KNOWLEDGE_DIR / MYCELIUM_KNOWLEDGE_DIR), never silently
        # fall back to ~/.mycelium/knowledge. Refuse a path that exists but is not
        # a usable directory, or that sits under a symlink.
        cand = global_knowledge_dir_candidate(global_dir)
        if cand.exists() or global_store_symlink(cand) is not None:
            return {
                "ok": False,
                "reason": "global_dir_unavailable",
                "global_dir": str(cand),
                "promoted": [],
                "skipped_duplicates": [],
                "skipped_missing_entries": [],
                "errors": [],
            }
        resolved_gdir = cand
    scan = scan_promotion_candidates(
        repo_root,
        siblings_root=siblings_root,
        global_dir=resolved_gdir,
    )
    by_ckey: dict[str, dict[str, Any]] = {}
    living_dir = repo_root / ".living"
    if living_dir.is_dir() and not _safe_is_symlink(living_dir):
        for e in mi.parse_living_entries(living_dir):
            if e.get("canonical_key"):
                by_ckey[str(e["canonical_key"])] = e

    promoted: list[dict[str, Any]] = []
    skipped_duplicates: list[dict[str, Any]] = []
    skipped_missing: list[dict[str, Any]] = list(scan.get("skipped_missing_entries") or [])
    skipped_private: list[dict[str, Any]] = list(scan.get("skipped_private") or [])
    errors: list[str] = []
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for cand in scan.get("candidate_global_promotion") or []:
        eid = cand["entry_id"]
        live = by_ckey.get(str(cand.get("canonical_key") or ""))
        if not live:  # removed between the scan and now: never substitute another entry
            skipped_missing.append(
                {
                    "canonical_key": str(cand.get("canonical_key") or ""),
                    "entry_id": eid,
                    "title": str(cand.get("title") or ""),
                    "reason": "credited_entry_not_found",
                }
            )
            continue
        title = str(live.get("title") or cand.get("title") or "").strip()
        what = str(live.get("rule_summary") or title).strip()
        when_useful = str(live.get("applies_when") or "Generalizable pattern from one project's learnings.").strip()
        tags = [t.strip() for t in str(live.get("tags_raw") or "").split(",") if t.strip()]
        if _has_absolute_path("\n".join([title, what, when_useful, *tags])):
            skipped_private.append({"entry_id": eid, "title": title, "reason": "absolute_path"})
            continue
        domain = domain_override or _infer_global_domain(f"{title}\n{what}\n{' '.join(tags)}")
        # No project names in the shared store; the scan result keeps the source.
        evidence = (
            "Promoted from one project's learning: the exact failing command passed again "
            f"after a change {cand.get('verified_crash_resolved', 0)} time(s), with "
            f"{cand.get('post_injection_error', 0)} repeat failure(s). One project only; "
            "unreviewed until credited in a second project."
        )
        try:
            res = rle.record_global_learning(
                resolved_gdir,
                domain=domain,
                title=title,
                what=what,
                evidence=evidence,
                when_useful=when_useful,
                scope="transferable",
                status="unreviewed",
                tags=tags or [domain],
                promoted_by="federated_recall.apply_promotions",
                date=str(live.get("date") or "") or None,
                last_validated=str(cand.get("last_credit_date") or "") or today,
            )
            if res.get("skipped"):
                skipped_duplicates.append(res)
            else:
                promoted.append({**res, "source_entry_id": eid, "reason": cand.get("reason")})
        except Exception as exc:
            errors.append(f"{eid}: {exc}")

    if include_cross_project:
        for cc in scan.get("cross_project_candidates") or []:
            title = str(cc.get("title") or "").strip()
            what = str(cc.get("rule_summary") or title).strip()
            n_projects = int(cc.get("project_count", 0) or 0)
            if _has_absolute_path(f"{title}\n{what}"):
                skipped_private.append({"title": title, "reason": "absolute_path"})
                continue
            if _names_a_project(f"{title}\n{what}", cc.get("distinct_projects") or []):
                skipped_private.append({"title": title, "reason": "names_a_project"})
                continue
            domain = domain_override or _infer_global_domain(f"{title}\n{what}")
            try:
                res = rle.record_global_learning(
                    resolved_gdir,
                    domain=domain,
                    title=title,
                    what=what,
                    # Counts only: sibling project names stay out of the shared store.
                    evidence=(
                        f"Similar learnings recorded independently in {n_projects} projects. "
                        "Text similarity only; unreviewed until credited by exact re-runs."
                    ),
                    when_useful=f"Recurring pattern seen in {n_projects} projects.",
                    scope="transferable",
                    status="unreviewed",
                    tags=[domain, "cross-project"],
                    promoted_by="federated_recall.apply_promotions",
                    date=str(cc.get("earliest_date") or "") or None,
                    last_validated=today,
                )
                if res.get("skipped"):
                    skipped_duplicates.append(res)
                else:
                    promoted.append({**res, "reason": "cross_project_recurrence"})
            except Exception as exc:
                errors.append(f"{title[:40]}: {exc}")

    return {
        "ok": len(errors) == 0,
        "repo_root": str(repo_root),
        "global_dir": str(resolved_gdir),
        "promoted": promoted,
        "skipped_duplicates": skipped_duplicates,
        "skipped_missing_entries": skipped_missing,
        "skipped_private": skipped_private,
        "errors": errors,
    }


# The prefix kept when a Status line is rewritten: leading space and the bullet the
# field parser accepts (memory_index._locate_field_line reads `-`/`*` bullets only).
_STATUS_PREFIX_RE = re.compile(r"^(\s*(?:[-*]\s*)?)(?=\*\*)")


class _ConcurrentChange(Exception):
    """The file changed between our read and our replace; redo the edit."""


def _file_state(path: Path) -> tuple[int, int, str]:
    """(size, mtime_ns, sha256) of a file, for detecting a write we did not make."""
    st = os.lstat(path)
    return st.st_size, st.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_bytes(
    target: Path,
    content: bytes,
    *,
    root: Path,
    expect: tuple[int, int, str] | None = None,
) -> None:
    """Replace one existing regular file atomically with exact bytes, keeping its mode.

    With ``expect`` (the state read before the edit), the file is checked again
    after the replacement is fully written and right before the rename; if it
    changed, nothing is replaced and ``_ConcurrentChange`` is raised.
    """
    target = Path(os.path.abspath(target))
    preflight_target(target, Path(os.path.abspath(root)))
    st = os.lstat(target)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"refusing non-regular global file: {target}")
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, stat.S_IMODE(st.st_mode))
        if expect is not None and _file_state(target) != expect:
            raise _ConcurrentChange(str(target))
        os.replace(temporary, target)
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


_REWRITE_ATTEMPTS = 5


def _rewrite_status_lines(fpath: Path, changes: list[tuple[dict[str, Any], str]], lock_root: Path) -> None:
    """Set the Status of exactly these entries (located by heading and body), nothing else.

    Each entry's Status line is found with the parser's own locator
    (memory_index._locate_field_line over the parser's block), so exactly the line the
    parser reads is replaced; lines it does not read (indented examples, `+` bullets,
    empty Status lines) are left alone. An entry without one gets a Status line before
    any `#`/`##` section heading. Every other byte round-trips: line terminators
    (including U+2028 and form feed) and bytes that are not valid UTF-8.
    """
    # Agents append to these files outside the lock (``printf >>``). Redo the
    # edit on fresh bytes when the file changed between our read and the rename.
    for _attempt in range(_REWRITE_ATTEMPTS):
        before = os.lstat(fpath)
        data = fpath.read_bytes()
        expect = (before.st_size, before.st_mtime_ns, hashlib.sha256(data).hexdigest())
        out = _status_rewrite(data, changes)
        if out is None or out == data:
            return
        try:
            _atomic_write_bytes(fpath, out, root=lock_root, expect=expect)
            return
        except _ConcurrentChange:
            continue
    raise RuntimeError(f"{fpath} kept changing during triage; retry later")


def _status_rewrite(data: bytes, changes: list[tuple[dict[str, Any], str]]) -> bytes | None:
    """Return ``data`` with the requested Status lines set, or None if unmappable."""
    text = data.decode("utf-8", errors="surrogateescape")
    texts, ends = _split_keep_terminators(text)
    view = _global_reader_lines(data)
    if len(view) != len(texts):
        return None  # cannot map the parser's lines onto the file's bytes; refuse to write
    dominant = "\r\n" if text.count("\r\n") * 2 > text.count("\n") else "\n"
    fenced = [f for _, f in fences.mark_fenced(view)]
    h3 = _global_h3_indices(view)
    h3_idx = [i for i, _ in h3]
    heading_at = dict(h3)

    end_of = {i: (h3_idx[k + 1] if k + 1 < len(h3_idx) else len(view)) for k, i in enumerate(h3_idx)}

    replace: dict[int, str] = {}
    inserts: list[tuple[int, str]] = []
    claimed: set[int] = set()
    for item, new_status in changes:
        # Locate the entry by heading plus body on these bytes, never by the line it
        # was parsed at: a same-titled entry inserted above must not be relabelled.
        heading = str(item.get("raw_heading") or "").strip()
        recorded = int(item.get("line_no", 0) or 0) - 1
        if "body" in item:
            body = str(item.get("body") or "")
            hits = [
                i for i in h3_idx
                if i not in claimed
                and heading_at[i] == heading
                and "\n".join(_global_block_lines(view, i, end_of[i])[1:]) == body
            ]
        else:
            hits = [recorded] if recorded in heading_at and heading_at[recorded] == heading else []
        if not hits:
            continue
        start = min(hits, key=lambda i: (abs(i - recorded), i))
        claimed.add(start)
        end = end_of[start]
        hit = mi._locate_field_line(view[start + 1 : end], ("Status",))
        if hit is not None:
            j = start + 1 + hit[0]
            m = _STATUS_PREFIX_RE.match(texts[j])
            replace[j] = f"{m.group(1) if m else ''}**Status:** {new_status}"
            continue
        body_end = end
        for k in range(start + 1, end):
            if not fenced[k] and re.match(r"^#{1,2}\s", view[k]):
                body_end = k
                break
        ins = body_end
        while ins - 1 > start and not view[ins - 1].strip():
            ins -= 1
        inserts.append((ins, f"**Status:** {new_status}"))

    for j, new_text in replace.items():
        texts[j] = new_text
    for ins, new_text in sorted(inserts, reverse=True):
        new_end = dominant
        if ends[ins - 1] == "":  # inserting after the last line, which has no terminator
            ends[ins - 1] = dominant
            new_end = ""
        texts.insert(ins, new_text)
        ends.insert(ins, new_end)
    return "".join(t + e for t, e in zip(texts, ends)).encode("utf-8", errors="surrogateescape")


def _entry_ref(e: dict[str, Any]) -> dict[str, Any]:
    return {"entry_id": e["entry_id"], "canonical_key": e["canonical_key"], "domain": e["domain"], "title": e["title"]}


def triage_global_knowledge(
    global_dir: Path | None = None,
    *,
    apply: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Classify global entries; optionally upgrade evidence-backed ones to auto-verified.

    An unreviewed entry is eligible only when it is well formed (portable, general
    scope, concrete symbol/error anchor) AND the global ledger shows exact re-run
    credits from at least two distinct projects with no repeat failures. An entry whose
    Status says auto-verified without such credits (for example one stamped by an older
    similarity rule) is counted as `auto_verified_unbacked`, and `--apply` relabels it
    unreviewed. When the ledger exists but cannot be read (corrupt, unreadable, a newer
    schema), such entries are counted as `auto_verified_unmeasured` and left unchanged:
    a failed read is not "no credits". With `apply`, the whole read-classify-write runs
    under the global write lock that promotion also holds.
    """
    resolved = resolve_global_knowledge_dir(global_dir)
    if resolved is None:
        return {"ok": False, "reason": "global_dir_unavailable", "total_entries": 0}
    if apply and not global_writes_allowed(confirm):
        return {
            "ok": False,
            "reason": "global_writes_disabled",
            "hint": GLOBAL_WRITES_DISABLED_HINT,
            "total_entries": 0,
        }
    if not apply:
        return _triage_pass(resolved, apply=False)
    try:
        with durable_path_lock(global_write_lock_path(resolved), root=resolved.parent):
            return _triage_pass(resolved, apply=True)
    except (OSError, RuntimeError) as exc:
        return {"ok": False, "reason": "global_write_failed", "error": str(exc), "total_entries": 0}


def _triage_pass(resolved: Path, *, apply: bool) -> dict[str, Any]:
    entries = parse_global_knowledge(resolved)
    quarantined_keys = load_global_quarantined_keys(resolved)
    raw_ledger, ledger_state = _load_global_ledger_state(resolved)
    ledger_entries = _ledger_by_lower_key(raw_ledger)
    ledger_unreadable = ledger_state == "unreadable"

    counts = {
        "owner_confirmed": 0,
        "active": 0,
        "auto_verified": 0,
        "auto_verified_unbacked": 0,
        "auto_verified_unmeasured": 0,
        "unreviewed_eligible": 0,
        "unreviewed_blocked": 0,
        "superseded": 0,
        "owner_terminal": 0,
        "quarantined": 0,
    }
    block_reasons: dict[str, int] = {}
    eligible_entries: list[dict[str, Any]] = []
    unbacked_entries: list[dict[str, Any]] = []
    unmeasured_entries: list[dict[str, Any]] = []

    for e in entries:
        st = e["status"]
        ckey = e["canonical_key"]
        # Ledger records are matched by canonical key only; G-<domain>-<n> ids are positional.
        rec = ledger_entries.get(ckey.lower())
        if st == "quarantined" or ckey.lower() in quarantined_keys:
            counts["quarantined"] += 1
        elif st == "superseded":
            counts["superseded"] += 1
        elif st in OWNER_TERMINAL_STATUSES:
            counts["owner_terminal"] += 1
        elif st == "owner-confirmed":
            counts["owner_confirmed"] += 1
        elif st == "active":
            counts["active"] += 1
        elif st == "auto-verified":
            if _auto_verified_backed(rec):
                counts["auto_verified"] += 1
            elif ledger_unreadable or _ledger_record_malformed(rec):
                # The ledger (or this key's record) could not be read: no measurement, not "no credits".
                counts["auto_verified_unmeasured"] += 1
                unmeasured_entries.append(e)
            else:
                counts["auto_verified_unbacked"] += 1
                unbacked_entries.append(e)
        else:
            # Unreviewed: must pass portability AND have explicit general scope + concrete symbol/error anchor
            portable_ok, reasons = assess_global_portability(e)
            has_concrete_anchor = any(k in {"symbol", "error"} for k, _, _ in e.get("anchors") or [])
            if e.get("scope_kind") != "general":
                reasons.append(f"scope_{e.get('scope_kind', 'unspecified')}")
            if not has_concrete_anchor and "no_portable_anchor" not in reasons:
                reasons.append("no_concrete_symbol_or_error_anchor")
            evidence_ok, _helped = _multi_project_evidence(rec or {})
            if not evidence_ok:
                reasons.append("ledger_unreadable" if ledger_unreadable else "needs_exact_rerun_credits_in_2_projects")
            if portable_ok and e.get("scope_kind") == "general" and has_concrete_anchor and evidence_ok:
                counts["unreviewed_eligible"] += 1
                eligible_entries.append(e)
            else:
                counts["unreviewed_blocked"] += 1
                for r in sorted(set(reasons)):
                    block_reasons[r] = block_reasons.get(r, 0) + 1

    upgraded_count = 0
    relabelled: list[dict[str, Any]] = []
    failure: dict[str, str] = {}
    if apply and (eligible_entries or unbacked_entries):
        by_path: dict[Path, list[tuple[dict[str, Any], str]]] = {}
        for e in eligible_entries:
            by_path.setdefault(Path(e["path"]), []).append((e, "auto-verified"))
        for e in unbacked_entries:
            by_path.setdefault(Path(e["path"]), []).append((e, "unreviewed"))
        lock_root = resolved.parent
        # Files may already be rewritten when a later step fails, so every failure
        # below is reported together with what the files now say, never raised past it.
        try:
            for fpath, changes in by_path.items():
                if _safe_is_symlink(fpath) or not fpath.is_file():
                    continue
                _rewrite_status_lines(fpath, changes, lock_root)
        except (OSError, RuntimeError) as exc:
            failure = {"reason": "global_write_failed", "error": _tier_error(exc)}
        if not failure:
            try:
                built = build_global_index(resolved, force=True)
                if not built.get("ok"):
                    failure = {"reason": "index_rebuild_failed", "error": str(built.get("reason") or "build_failed")}
            except Exception as exc:
                failure = {"reason": "index_rebuild_failed", "error": _tier_error(exc)}
        # Count what the parser now reads, so the report can never overstate changes.
        after = {e["canonical_key"]: e for e in parse_global_knowledge(resolved)}
        upgraded_count = sum(
            1 for e in eligible_entries if after.get(e["canonical_key"], {}).get("status") == "auto-verified"
        )
        relabelled = [
            _entry_ref(e) for e in unbacked_entries if after.get(e["canonical_key"], {}).get("status") == "unreviewed"
        ]

    return {
        "ok": not failure,
        **failure,
        "global_dir": str(resolved),
        "applied": bool(apply),
        "upgraded_to_auto_verified": upgraded_count,
        "relabelled_to_unreviewed": relabelled,
        "ledger_state": ledger_state,
        "total_entries": len(entries),
        "counts": counts,
        "block_reasons": block_reasons,
        "sample_eligible": [
            {"entry_id": e["entry_id"], "domain": e["domain"], "title": e["title"]}
            for e in eligible_entries[:10]
        ],
        "sample_unbacked_auto_verified": [_entry_ref(e) for e in unbacked_entries[:10]],
        "sample_unmeasured_auto_verified": [_entry_ref(e) for e in unmeasured_entries[:10]],
    }


def audit_global_knowledge(global_dir: Path | None = None) -> dict[str, Any]:
    """Audit global entries against `global-recall-ledger.json` for health, scope & quarantine."""
    resolved = resolve_global_knowledge_dir(global_dir)
    if resolved is None:
        return {"ok": False, "reason": "global_dir_unavailable", "total_entries": 0}
    entries = parse_global_knowledge(resolved)
    raw_ledger, ledger_state = _load_global_ledger_state(resolved)
    ledger_entries = _ledger_by_lower_key(raw_ledger)

    verified_healthy: list[dict[str, Any]] = []
    quarantined_list: list[dict[str, Any]] = []
    unbacked: list[dict[str, Any]] = []
    unmeasured: list[dict[str, Any]] = []
    for e in entries:
        if e["status"] in OWNER_TERMINAL_STATUSES:
            continue
        ckey = e["canonical_key"]
        raw_rec = ledger_entries.get(ckey.lower())
        rec_malformed = _ledger_record_malformed(raw_rec)
        rec = raw_rec if isinstance(raw_rec, dict) else {}
        crash_res = _ledger_count(rec, "verified_crash_resolved")
        post_err = _lifetime_post_injection_error(rec)
        inj = _ledger_count(rec, "times_injected")
        rec_malformed = rec_malformed or None in (crash_res, post_err, inj)
        quar = bool(rec.get("quarantined")) or e["status"] == "quarantined"
        evidence_ok, helped = _multi_project_evidence(rec)
        row = {
            "canonical_key": ckey,
            "entry_id": e["entry_id"],
            "domain": e["domain"],
            "status": e["status"],
            "scope_kind": e["scope_kind"],
            "title": e["title"],
            "times_injected": inj,
            "verified_crash_resolved": crash_res,
            "post_injection_error": post_err,
            "projects_helped": helped,
            "quarantined": quar,
        }
        if quar:
            quarantined_list.append(row)
            continue
        if e["status"] == "auto-verified" and not _auto_verified_backed(rec):
            (unmeasured if ledger_state == "unreadable" or rec_malformed else unbacked).append(row)
        if evidence_ok:
            verified_healthy.append(row)

    return {
        "ok": True,
        "global_dir": str(resolved),
        "total_entries": len(entries),
        "verified_healthy": verified_healthy,
        "quarantined_global": quarantined_list,
        "unbacked_auto_verified": unbacked,
        "unmeasured_auto_verified": unmeasured,
        "ledger_state": ledger_state,
    }


def _skipped_missing_text(skipped: list[dict[str, Any]]) -> str:
    if not skipped:
        return ""
    return (
        f"\nSkipped {len(skipped)} credited entry(s) whose canonical key no longer resolves "
        "(the learning was removed or rewritten; nothing is promoted in its place): "
        + "; ".join(f"{s.get('canonical_key')} ({s.get('title') or s.get('entry_id')})" for s in skipped)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mycelium grounded-automation federated 3-tier recall & promotion."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_q = sub.add_parser("query", help="Run 3-tier Local -> Parent -> Global query.")
    p_q.add_argument("--living-dir", required=True, type=Path)
    p_q.add_argument("--mode", choices=("turn", "anchor"), default="turn")
    p_q.add_argument("--prompt", default="")
    p_q.add_argument("--files", nargs="*", default=None)
    p_q.add_argument("--command", default="")
    p_q.add_argument("--error", default="")
    p_q.add_argument("--detail", choices=("pill", "full"), default="pill")
    p_q.add_argument("--max-results", type=int, default=4)
    p_q.add_argument("--max-chars", type=int, default=1600)
    p_q.add_argument("--include-parent", action="store_true")
    p_q.add_argument("--include-global", action="store_true")
    p_q.add_argument("--is-error-event", action="store_true")
    p_q.add_argument("--global-dir", type=Path, default=None)
    p_q.add_argument("--json", action="store_true")

    p_bg = sub.add_parser("build-global", help="Build SQLite sidecar index for ~/.mycelium/knowledge.")
    p_bg.add_argument("--global-dir", type=Path, default=None)
    p_bg.add_argument("--db-path", type=Path, default=None)
    p_bg.add_argument("--force", action="store_true")
    p_bg.add_argument("--json", action="store_true")

    p_pr = sub.add_parser("promote", help="List or apply objective global promotions.")
    p_pr.add_argument("--repo", type=Path, default=Path.cwd())
    p_pr.add_argument("--siblings-root", type=Path, default=None)
    p_pr.add_argument("--global-dir", type=Path, default=None)
    p_pr.add_argument("--apply", action="store_true")
    p_pr.add_argument("--domain", default=None)
    p_pr.add_argument("--include-cross-project", action="store_true")
    p_pr.add_argument("--confirm", action="store_true", help="Allow writing to the global store without MYCELIUM_GLOBAL_RECALL=1. Pass only after the user explicitly agrees.")
    p_pr.add_argument("--json", action="store_true")

    p_tr = sub.add_parser("triage-global", help="Classify global knowledge by status, scope, and portability.")
    p_tr.add_argument("--global-dir", type=Path, default=None)
    p_tr.add_argument(
        "--apply",
        action="store_true",
        help="Upgrade well-formed entries with exact re-run credits from 2+ projects to Status: auto-verified.",
    )
    p_tr.add_argument("--confirm", action="store_true", help="Allow writing to the global store without MYCELIUM_GLOBAL_RECALL=1. Pass only after the user explicitly agrees.")
    p_tr.add_argument("--json", action="store_true")

    p_au = sub.add_parser("audit-global", help="Audit global entries against recall ledger.")
    p_au.add_argument("--global-dir", type=Path, default=None)
    p_au.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "build-global":
        res = build_global_index(args.global_dir, db_path=args.db_path, force=args.force)
        print(json.dumps(res, indent=2) if args.json else f"Global index: {res}")
        return 0 if res.get("ok") else 1

    if args.cmd == "query":
        res = query_federated(
            args.living_dir,
            mode=args.mode,
            prompt=args.prompt,
            files=args.files,
            command=args.command,
            error=args.error,
            detail_level=args.detail,
            max_results=args.max_results,
            max_chars=args.max_chars,
            include_parent=True if args.include_parent else None,
            include_global=True if args.include_global else None,
            is_error_event=args.is_error_event,
            confirmed_failure=args.is_error_event,  # a manually supplied error counts as confirmed
            include_quarantined=args.is_error_event,
            global_dir=args.global_dir,
        )
        print(json.dumps(res, indent=2) if args.json else (res["formatted_context"] or "(no matches)"))
        return 0

    if args.cmd == "promote":
        if args.apply:
            res = apply_promotions(
                args.repo,
                global_dir=args.global_dir,
                siblings_root=args.siblings_root,
                domain_override=args.domain,
                include_cross_project=args.include_cross_project,
                confirm=args.confirm,
            )
            print(
                json.dumps(res, indent=2)
                if args.json
                else (
                    f"Not promoted: {res.get('reason')} ({res.get('hint', '')})"
                    if res.get("reason")
                    else f"Promoted {len(res['promoted'])} entry(s) as unreviewed"
                    + _skipped_missing_text(res.get("skipped_missing_entries") or [])
                    + (
                        f"\nRefused {len(res['skipped_private'])} entry(s) that name a filesystem path "
                        "or a project; edit the learning to remove it before promoting."
                        if res.get("skipped_private")
                        else ""
                    )
                )
            )
            return 0 if res.get("ok") else 1

        res = scan_promotion_candidates(
            args.repo,
            siblings_root=args.siblings_root,
            global_dir=args.global_dir,
        )
        print(
            json.dumps(res, indent=2)
            if args.json
            else (
                f"Promotion scan ({res['repo_root']}): "
                f"{len(res['candidate_global_promotion'])} local verified, "
                f"{len(res['cross_project_candidates'])} cross-project clusters"
                + _skipped_missing_text(res.get("skipped_missing_entries") or [])
            )
        )
        return 0

    if args.cmd == "triage-global":
        res = triage_global_knowledge(args.global_dir, apply=args.apply, confirm=args.confirm)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            msg = f"Global triage: {res.get('counts') or res.get('reason')}"
            if res.get("counts") and res.get("reason"):
                msg += (
                    f"\nNot finished ({res['reason']}: {res.get('error', '')}). The changes listed "
                    "below are already in the files; the index rebuilds on the next query."
                    if res["reason"] == "index_rebuild_failed"
                    else f"\nNot finished ({res['reason']}: {res.get('error', '')}). Only the changes "
                    "listed below were written; run triage again to finish."
                )
            if res.get("applied"):
                msg += f"\nUpgraded to auto-verified: {res.get('upgraded_to_auto_verified', 0)}"
            relabelled = res.get("relabelled_to_unreviewed") or []
            if relabelled:
                msg += (
                    f"\nRelabelled {len(relabelled)} auto-verified entry(s) without exact re-run credits "
                    "from 2 projects to unreviewed: " + "; ".join(f"{r['domain']}: {r['title']}" for r in relabelled)
                )
            elif not res.get("applied") and (res.get("counts") or {}).get("auto_verified_unbacked"):
                msg += (
                    "\nAuto-verified without exact re-run credits from 2 projects (shown only as hints; "
                    "--apply relabels them unreviewed): "
                    + "; ".join(f"{r['domain']}: {r['title']}" for r in res.get("sample_unbacked_auto_verified") or [])
                )
            unmeasured = res.get("sample_unmeasured_auto_verified") or []
            if res.get("ledger_state") == "unreadable" and unmeasured:
                msg += (
                    "\nThe global recall ledger exists but could not be read, so auto-verified entries "
                    "were left unchanged (shown only as hints until it is readable): "
                    + "; ".join(f"{r['domain']}: {r['title']}" for r in unmeasured)
                )
            print(msg)
        return 0 if res.get("ok") else 1

    if args.cmd == "audit-global":
        res = audit_global_knowledge(args.global_dir)
        print(json.dumps(res, indent=2) if args.json else f"Global audit: {res}")
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
