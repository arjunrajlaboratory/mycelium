#!/usr/bin/env python3
"""Optional Claim Ledger (`.living/claims.json`) for Mycelium repositories.

Tracks scientific conclusions, upstream claim/script/table/data-asset
dependencies, human-accepted `contingent` assumptions, and review finding
blockers so long multi-session analyses do not silently crystallize broken
findings or lose track of stale conclusions when upstream scripts, prose,
or shared inputs change.

Pure Python 3.10+ stdlib only; shares `mycelium_locks.py` for fail-closed POSIX
locking + atomic replacement and `markdown_fences.py` for CommonMark fence scanning.
"""

from __future__ import annotations

import argparse
import ast
import copy
import datetime as dt
import errno
import hashlib
import json
import os
import posixpath
import re
import stat
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence, TypeVar

import claim_check_runner
import claim_declared_dag
import claim_provenance_verifier
import markdown_fences as fences
import review_report_meta
from mycelium_locks import (
    LockError,
    atomic_write_text,
    durable_path_lock,
    preflight_target,
)

T = TypeVar("T")

SCHEMA_VERSION = "mycelium-claims/0.1"
DEFAULT_LEDGER_REL = Path(".living") / "claims.json"

DECLARED_STATES = ("asserted", "conjecture", "retracted")
EFFECTIVE_STATES = ("standing", "contingent", "conjecture", "open", "retracted")
ASSUMPTION_KINDS = ("data_quality", "external_metadata", "modeling")
FINDING_KINDS = ("epistemic", "hygiene")
FINDING_STATUSES = ("open", "resolved", "accepted_contingent")
ASSET_STATUSES = ("ok", "flagged")
CHECK_RECEIPT_MODES = claim_check_runner.CHECK_RECEIPT_MODES
PROVENANCE_MODES = claim_provenance_verifier.PROVENANCE_MODES
_VERIFICATION_KEYS = frozenset({"check_receipts", "provenance"})

CORE_REVIEW_CATEGORIES = frozenset({
    "Statistics & causal inference",
    "Data pipeline & leakage",
    "Bioinformatics",
    "LLM coding antipatterns",
    "Documentation & schema fidelity",
    "Code quality",
})
OPTIONAL_REVIEW_CATEGORIES = frozenset({
    "Empirical claims & results",
})
EXPECTED_REVIEW_CATEGORIES = CORE_REVIEW_CATEGORIES | OPTIONAL_REVIEW_CATEGORIES
# Categories where Major findings represent scientific, statistical, data-integrity,
# biological, or silent-failure defects and cannot route to non-blocking :hygiene
# without an explicit human waiver (`--waive-hygiene-by "<Human Name>"`).
EPISTEMIC_REVIEW_CATEGORIES = frozenset({
    "Empirical claims & results",
    "Statistics & causal inference",
    "Data pipeline & leakage",
    "Bioinformatics",
    "LLM coding antipatterns",
})
MECHANICAL_REVIEW_CATEGORIES = frozenset({
    "Documentation & schema fidelity",
    "Code quality",
})

# Automated/agent identifiers refused for human-only `contingent` sign-off.
# Unambiguous non-human tool/bot tokens reject even inside multi-word strings.
_STRICT_AGENT_TOKENS = frozenset({
    "agent", "assistant", "llm", "bot", "automated",
    "codex", "gpt", "chatgpt", "copilot", "antigravity", "mycelium",
    "anthropic", "openai", "xai", "grok", "deepseek", "qwen", "cursor", "windsurf",
    "aider", "cline", "perplexity",
})
# Short tokens that are also real given names ("Ai Tanaka", "Auto Kim"): reject only
# when every token in the signer is automated.
_AMBIGUOUS_AGENT_TOKENS = frozenset({"ai", "auto"})
# Model/family/product tokens that may also occur as ordinary human names (e.g. "Claude Bernard",
# "Devin Smith"): reject when standalone or paired only with model/tool/version tokens.
_MODEL_NAME_TOKENS = frozenset({
    "claude", "opus", "sonnet", "haiku", "fable", "gemini", "gemma",
    "devin", "jules", "llama", "mistral",
})
_MODEL_QUALIFIER_TOKENS = frozenset({
    "code", "cli", "pro", "flash", "lite", "mini", "ultra",
    "turbo", "preview", "exp", "latest", "model", "v1", "v2", "v3", "v4", "v5",
})
# Version-like tokens: "3", "4o", "v2", and OpenAI-style "o3" / "o4".
_VERSION_TOKEN_RE = re.compile(r"v?\d+[a-z0-9]*|o\d+[a-z0-9]*")
_SIGNER_SPLIT_RE = re.compile(r"[\s\-_/.:@()\[\]{},;'\"]+")
# Text before a parenthetical or "for"/"on behalf of" names who actually signed:
# "Claude (for the PI)" and "Claude for Dr. Rivera" are signed by Claude.
_SIGNER_HEAD_RE = re.compile(r"[(\[{]|\bfor\b|\bon behalf\b")

_ANCHOR_RE = re.compile(r"<!--\s*claim\s*:\s*([A-Za-z0-9_.-]+)\s*-->")
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_NUM_HEADING_RE = re.compile(r"^(#{1,6})\s+(\d+)\.\s+(.*)$")
_NUM_LIST_RE = re.compile(r"^(\d+)\.\s+\*\*(.+)")
_FINDING_RE = re.compile(r"^##### F(\d+)\.\s+(.+?)\s*$")
_TABLE_ROW_RE = re.compile(r"^\|(.+)\|\s*$")
_META_TAG_PREFIX_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*([A-Za-z][A-Za-z0-9 _-]{0,40})(?:\s*:\*\*|\*\*\s*:)[ \t]*(.*)$"
)
_LEDGER_TAG_PREFIX_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*(Claims?|Blocking|Type|Claim ledger snapshot)(?:\s*:\*\*|\*\*\s*:)[ \t]*(.*)$",
    re.IGNORECASE,
)
_HEADER_TAG_PREFIX_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*(Claims?|Blocking|Type|Claim ledger snapshot|Scope|Sub-agents run)(?:\s*:\*\*|\*\*\s*:)[ \t]*(.*)$",
    re.IGNORECASE,
)
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+")
_THEMATIC_BREAK_RE = re.compile(r"^(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_PROSE_FIELD_KEYS = frozenset({
    "evidence",
    "fix",
    "why it matters",
    "why it matters here",
    "rationale",
    "explanation",
    "details",
    "note",
    "notes",
    "context",
})
_BLOCKING_TOKEN_RE = re.compile(r"^([A-Za-z]+(?:-[A-Za-z]+)*)(.*)$")
_SNAPSHOT_HASH_RE = re.compile(
    r"^(sha256:[0-9a-f]{64})(?:[.,;!?]?|[ \t]+\([^)]*\)[.,;!?]?)$",
    re.IGNORECASE,
)
_SNAPSHOT_HASH_FULL_RE = re.compile(r"sha256:[0-9a-f]{64}", re.IGNORECASE)
_TRAILING_PUNCT_RE = re.compile(r"^[ \t]*[.,;!]?$")
_SNAPSHOT_REST_RE = re.compile(r"^(?:[ \t]*[.,;!?]?|[ \t]+\([^)]*\)[.,;!?]?)$")
_TABLE_DELIM_CELL_RE = re.compile(r"^:?-{1,}:?$")
_BLOCK_ATX_HEADING_RE = re.compile(r"^#{1,6}(?:[ \t]|$)")
_LIST_FENCE_OPEN_RE = re.compile(r"^(```+|~~~+)(.*)$")
_SOFT_WRAP_STOP_RE = re.compile(r"^(?:[|>]|#{1,6}(?:[ \t]|$)|```|~~~|(?:[-*+]|\d+[.)])[ \t]+)")
_SCOPED_SCOPE_RE = re.compile(
    r"(?:^|[;.,(\s])(?:focus|cleared)\s*:|\b--focus\b|"
    r"\b(?:scoped|focused|targeted|partial)\s+(?:review|re-?review|verification|audit|pass)\b",
    re.IGNORECASE,
)
_DIFF_SCOPE_RE = re.compile(
    r"\b(?:pr\s*#?\d+|pull\s+request|commit\s+range|"
    r"(?:commit|rev(?:ision)?|ref)\s+[`'\"]?(?:[0-9a-f]{6,}|HEAD(?:[~^]\d*)*|[A-Za-z0-9._/-]+[~^]\d+)|"
    r"at\s+[`'\"]?HEAD(?:[~^]\d*)*|"
    r"HEAD[~^]\d*|"
    r"(?:HEAD(?:[~^]\d*)*|origin/[A-Za-z0-9._/-]+|main|master|[0-9a-f]{7,})\.\.\.?"
    r"(?:HEAD(?:[~^]\d*)*|origin/[A-Za-z0-9._/-]+|main|master|[0-9a-f]{7,})|"
    r"working\s+tree|branch\s+vs|pasted\s+diff|git\s+diff)\b",
    re.IGNORECASE,
)
_WHOLE_REPO_SCOPE_RE = re.compile(
    r"\b(?:whole|full|complete|entire)\s+(?:repository|repo|project|codebase)\b",
    re.IGNORECASE,
)
_WHOLE_ANALYSIS_SCOPE_RE = re.compile(
    r"\b(?:whole|full|complete|entire)\s+(?:analysis(?:\s+directory)?|directory|report)\b",
    re.IGNORECASE,
)
_SCOPED_SUBAGENTS_RE = re.compile(
    r"\bscoped\b|\b--focus\b|\btargeted\s+(?:re-?review|verification|audit|pass)\b",
    re.IGNORECASE,
)
_ZERO_INLINE_PHRASE_RE = re.compile(
    r"\b(?:0|zero|no|none)\s+(?:specialists?\s+|sub-?agents?\s+|checklists?\s+)?(?:run\s+)?in[\s-]?line\b"
    r"|\bin[\s-]?line\s*:\s*(?:0|none)\b"
    r"|\bnot\s+(?:run\s+)?in[\s-]?line\b"
    r"|\b(?:0|zero|no|none)\s+(?:in[\s-]?line\s+|main[\s-]?session\s+)?fallback\b"
    r"|\bfallback\s*:\s*(?:0|none)\b",
    re.IGNORECASE,
)
_INLINE_SUBAGENTS_RE = re.compile(r"\bin[\s-]?line\b", re.IGNORECASE)
_NON_INDEPENDENT_DISPATCH_RE = re.compile(
    r"\b(?:thread\s+limit|(?:main|parent|authoring)[\s-]+(?:session|thread|agent|context)|"
    r"sub-?agents?\s+(?:are\s+)?unavailable|unavailable\s+on\s+this\s+host|"
    r"lacks\s+(?:native\s+)?(?:coding\s+)?sub-?agents?|fallback)\b",
    re.IGNORECASE,
)
_CANONICAL_FALLBACK_CLAUSE_RE = re.compile(
    r"(?:^|[(;,:])\s*(?:"
    r"(?:native\s+)?(?:coding\s+)?sub-?agents?(?:\s+are)?\s+unavailable(?:\s+on\s+this\s+host)?"
    r"|host\s+lacks\s+(?:native\s+)?(?:coding\s+)?sub-?agents?"
    r"|no\s+(?:native\s+)?(?:coding\s+)?sub-?agents?\s+available"
    r"|agent\s+thread\s+limit\s+(?:reached|hit|exceeded)"
    r"|(?:\d+\s+)?(?:specialists?|checklists?)\s+run\s+in[\s-]?line\s+after\s+agent\s+thread\s+limit(?:\s+(?:reached|hit|exceeded))?"
    r")\b",
    re.IGNORECASE,
)
_SPECIALIST_DISPATCH_RE = re.compile(
    r"^\s*(?:all\s+)?\d+\s+specialists?\s+(?:in|across|via|using)\s+(\d+)\s+(?:independent\s+)?(?:coding\s+)?sub-?agents?\b",
    re.IGNORECASE,
)
_SCOPE_FOCUS_CLAUSE_RE = re.compile(
    r"(?:^|[;.,(\s])(?:focus\s*:|--focus(?:=|\s+))([^;)]+)",
    re.IGNORECASE,
)
_BQ_PREFIX_RE = re.compile(r"^[ \t]*>[ \t]?")
_SPECIALIST_COUNT_RE = re.compile(r"^\s*(?:all\s+)?(\d+)\s+specialists?\b", re.IGNORECASE)
_ZERO_SKIP_PHRASE_RE = re.compile(
    r"\b(?:0|zero|no|none)\s+(?:specialists?\s+|sub-?agents?\s+)?(?:self-)?skipped\b"
    r"|\b(?:self-)?skipped\s*:\s*(?:0|none)\b",
    re.IGNORECASE,
)
_DOC_BIO_NA_SKIP_RE = re.compile(
    r"\bbioinformatics\s+(?:self-)?skipped\s*:\s*no\s+biology(?:\s+here)?\b",
    re.IGNORECASE,
)
_DOC_EMP_NA_SKIP_RE = re.compile(
    r"\bresults-and-claims\s+(?:self-)?skipped\s*:\s*no\s+empirical\b[^);]*",
    re.IGNORECASE,
)
_ANY_SKIP_RE = re.compile(r"\b(?:self-)?skipped\b", re.IGNORECASE)
_LINEAGE_IGNORED_PREFIXES = (
    ".living/",
    ".mycelium/",
    ".agents/",
    ".claude/",
    ".codex/",
    ".git/",
)


class ClaimLedgerError(ValueError):
    """Raised when `.living/claims.json` violates schema, containment, or sign-off invariants."""


class UnsafePathError(ClaimLedgerError):
    """A declared artifact path that exists on disk but is unsafe to read (symlink, special file).

    Evaluation reports it as a `missing:unsafe_path:` reason on the claims that use the path,
    so one bad path does not disable the whole ledger.
    """


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _open_regular_fd_readonly(path: Path, label: str) -> int:
    """Open `path` without following symlinks or blocking on FIFOs, verifying S_ISREG via fstat."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ClaimLedgerError(f"Unsafe non-regular symlink {label}: {path}") from exc
        if exc.errno == errno.ENXIO:
            raise ClaimLedgerError(f"Unsafe non-regular FIFO/special {label}: {path}") from exc
        raise ClaimLedgerError(f"Cannot open {label} {path}: {exc}") from exc
    try:
        meta = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise ClaimLedgerError(f"Cannot fstat {label} {path}: {exc}") from exc
    if not stat.S_ISREG(meta.st_mode):
        os.close(fd)
        raise ClaimLedgerError(f"Unsafe non-regular {label}: {path}")
    return fd


def _check_regular_file(path: Path, label: str) -> os.stat_result:
    try:
        meta = path.lstat()
    except OSError as exc:
        raise ClaimLedgerError(f"Cannot stat {label} {path}: {exc}") from exc
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
        raise ClaimLedgerError(f"Unsafe non-regular {label}: {path}")
    return meta


def _read_regular_utf8(path: Path, label: str, *, errors: str = "strict") -> str:
    fd = _open_regular_fd_readonly(path, label)
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise ClaimLedgerError(f"Cannot read UTF-8 {label} {path}: {exc}") from exc
    try:
        return raw.decode("utf-8", errors=errors)
    except UnicodeDecodeError as exc:
        raise ClaimLedgerError(f"Cannot read UTF-8 {label} {path}: {exc}") from exc


def _sha256_file(path: Path, digest_cache: dict[Path, str] | None = None) -> str:
    if digest_cache is not None and path in digest_cache:
        return digest_cache[path]
    fd = _open_regular_fd_readonly(path, "file")
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
    except OSError as exc:
        raise ClaimLedgerError(f"Cannot read file {path}: {exc}") from exc
    digest = "sha256:" + h.hexdigest()
    if digest_cache is not None:
        digest_cache[path] = digest
    return digest


def _require_mapping(val: Any, context: str) -> dict[str, Any]:
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ClaimLedgerError(f"{context} must be a JSON object")
    return val


def _require_str_list(val: Any, context: str, *, dedupe: bool = True) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list):
        raise ClaimLedgerError(f"{context} must be a list of strings")
    items: list[str] = []
    seen: set[str] = set()
    for raw in val:
        if not isinstance(raw, str) or not raw.strip():
            raise ClaimLedgerError(f"{context} entries must be non-empty strings")
        s = raw.strip()
        if not dedupe or s not in seen:
            items.append(s)
            seen.add(s)
    return items


def _parse_verification_policy(val: Any, context: str) -> dict[str, str]:
    """Validate optional `verification` policy (`check_receipts` / `provenance`)."""
    raw = _require_mapping(val, context)
    unknown = sorted(set(raw) - _VERIFICATION_KEYS)
    if unknown:
        raise ClaimLedgerError(
            f"{context}: unsupported verification key(s) {', '.join(unknown)} "
            f"(expected subset of {sorted(_VERIFICATION_KEYS)})"
        )
    out: dict[str, str] = {}
    if "check_receipts" in raw and raw["check_receipts"] is not None:
        mode = raw["check_receipts"]
        if not isinstance(mode, str) or mode.strip().lower() not in CHECK_RECEIPT_MODES:
            raise ClaimLedgerError(
                f"{context}.check_receipts: invalid mode {mode!r} "
                f"(expected one of {', '.join(CHECK_RECEIPT_MODES)})"
            )
        out["check_receipts"] = mode.strip().lower()
    if "provenance" in raw and raw["provenance"] is not None:
        mode = raw["provenance"]
        if not isinstance(mode, str) or mode.strip().lower() not in PROVENANCE_MODES:
            raise ClaimLedgerError(
                f"{context}.provenance: invalid mode {mode!r} "
                f"(expected one of {', '.join(PROVENANCE_MODES)})"
            )
        out["provenance"] = mode.strip().lower()
    return out


def validate_human_signer(signer: str, *, action: str = "contingent sign-off") -> str:
    """Reject empty or automated/agent identifiers while allowing ordinary human names."""
    clean = (signer or "").strip()
    if not clean:
        raise ClaimLedgerError(f"Human {action} requires a non-empty signer name")
    lower = clean.lower()
    tokens = [t for t in _SIGNER_SPLIT_RE.split(lower) if t]
    head_tokens = [t for t in _SIGNER_SPLIT_RE.split(_SIGNER_HEAD_RE.split(lower, maxsplit=1)[0]) if t]

    def _automated(t: str) -> bool:
        return (
            t in _STRICT_AGENT_TOKENS
            or t in _AMBIGUOUS_AGENT_TOKENS
            or t in _MODEL_NAME_TOKENS
            or t in _MODEL_QUALIFIER_TOKENS
            or bool(_VERSION_TOKEN_RE.fullmatch(t))
        )

    is_strict_agent = any(t in _STRICT_AGENT_TOKENS for t in tokens)
    all_automated_tokens = bool(tokens) and all(_automated(t) for t in tokens)
    automated_head = bool(head_tokens) and all(_automated(t) for t in head_tokens)
    if is_strict_agent or all_automated_tokens or automated_head:
        raise ClaimLedgerError(
            f"Refusing {action} by automated/agent identity {signer!r}; "
            "a human reviewer must explicitly sign off."
        )
    return clean


def is_human_signer(signer: str | None) -> bool:
    """Return True when `signer` passes `validate_human_signer`."""
    try:
        validate_human_signer(signer or "")
    except ClaimLedgerError:
        return False
    return True


def _reject_nul_bytes(raw_path: str | Path, label: str) -> None:
    if "\x00" in str(raw_path):
        raise ClaimLedgerError(f"{label} must not contain NUL bytes")


def _resolve_contained_path(raw_path: str, repo_root: Path) -> Path:
    """Resolve `raw_path` strictly inside `repo_root`, rejecting escapes, symlinks, NULs, and special files."""
    _reject_nul_bytes(raw_path, "artifact path")
    s = (raw_path or "").strip()
    if not s:
        raise ClaimLedgerError("empty artifact path")
    p = Path(s)
    if p.is_absolute():
        raise ClaimLedgerError(f"artifact path must be repo-relative, not absolute: {raw_path!r}")
    if ".." in p.parts:
        raise ClaimLedgerError(f"artifact path must not contain '..': {raw_path!r}")
    root_abs = Path(os.path.abspath(repo_root))
    candidate = Path(os.path.abspath(root_abs / p))
    try:
        rel = candidate.relative_to(root_abs)
    except ValueError as exc:
        raise ClaimLedgerError(f"artifact path escapes repository root: {raw_path!r}") from exc
    current = root_abs
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise UnsafePathError(f"artifact path traverses symlink directory: {raw_path!r}")
        if current.exists() and not current.is_dir():
            raise UnsafePathError(f"artifact path traverses non-directory: {raw_path!r}")
    if candidate.is_symlink():
        raise UnsafePathError(f"artifact path is a symlink: {raw_path!r}")
    try:
        meta = candidate.lstat()
    except FileNotFoundError:
        return candidate
    except OSError as exc:
        raise ClaimLedgerError(f"Cannot stat artifact path {raw_path!r}: {exc}") from exc
    if not (stat.S_ISREG(meta.st_mode) or stat.S_ISDIR(meta.st_mode)):
        raise UnsafePathError(f"artifact path is a non-regular special file: {raw_path!r}")
    return candidate


def _resolve_or_unsafe(raw_path: str, repo_root: Path, missing: list[str]) -> Path | None:
    """Resolve `raw_path`; on an unsafe on-disk path, record it in `missing` and return None."""
    try:
        return _resolve_contained_path(raw_path, repo_root)
    except UnsafePathError as exc:
        missing.append(f"unsafe_path:{raw_path} ({exc})")
        return None


def _hash_or_unreadable(
    path: Path, rel: str, file_cache: dict[Path, str] | None, missing: list[str]
) -> str | None:
    """Hash `path`; if it cannot be read, record `unreadable:` in `missing` and return None."""
    try:
        return _sha256_file(path, file_cache)
    except ClaimLedgerError as exc:
        missing.append(f"unreadable:{rel} ({exc})")
        return None


def _require_contained_regular_file(path: Path, repo_root: Path, label: str) -> tuple[Path, str]:
    """Verify `path` is inside `repo_root` with real directory ancestors and is a regular file."""
    _reject_nul_bytes(path, label)
    root_abs = Path(os.path.abspath(repo_root))
    target = Path(os.path.abspath(path if path.is_absolute() else root_abs / path))
    try:
        rel = target.relative_to(root_abs)
    except ValueError as exc:
        raise ClaimLedgerError(f"{label} escapes repository root: {path}") from exc
    current = root_abs
    for part in rel.parts[:-1]:
        current = current / part
        try:
            meta = current.lstat()
        except OSError as exc:
            raise ClaimLedgerError(f"Cannot stat {label} ancestor {current}: {exc}") from exc
        if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
            raise ClaimLedgerError(f"{label} traverses unsafe directory: {current}")
    _check_regular_file(target, label)
    return target, rel.as_posix()


def _require_regular_ledger_path(path: Path, repo_root: Path) -> Path:
    """Ensure the ledger path is inside `repo_root` and is not a symlink/non-regular file."""
    _reject_nul_bytes(path, "claim ledger path")
    target = Path(os.path.abspath(path))
    root = Path(os.path.abspath(repo_root))
    try:
        preflight_target(target, root)
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc
    return target


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class DataAsset:
    """Shared dataset, column, or cohort definition tracked across multiple claims."""

    id: str
    path: str | None = None
    column: str | None = None
    description: str = ""
    status: str = "ok"
    caveat: str = ""
    flagged_by: str | None = None
    flagged_at: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    _KNOWN_KEYS = frozenset({
        "path", "column", "description", "status", "caveat", "flagged_by", "flagged_at",
    })

    @classmethod
    def from_dict(cls, asset_id: str, d: dict[str, Any]) -> "DataAsset":
        if not isinstance(d, dict):
            raise ClaimLedgerError(f"data_asset {asset_id}: entry must be a mapping")
        status = str(d.get("status", "ok")).strip()
        if status not in ASSET_STATUSES:
            raise ClaimLedgerError(f"data_asset {asset_id}: invalid status {status!r}")
        extras = {k: v for k, v in d.items() if k not in cls._KNOWN_KEYS}
        return cls(
            id=asset_id,
            path=str(d["path"]) if d.get("path") else None,
            column=str(d["column"]) if d.get("column") else None,
            description=str(d.get("description") or ""),
            status=status,
            caveat=str(d.get("caveat") or ""),
            flagged_by=str(d["flagged_by"]) if d.get("flagged_by") else None,
            flagged_at=str(d["flagged_at"]) if d.get("flagged_at") else None,
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.extras)
        out["status"] = self.status
        if self.path:
            out["path"] = self.path
        if self.column:
            out["column"] = self.column
        if self.description:
            out["description"] = self.description
        if self.caveat:
            out["caveat"] = self.caveat
        if self.flagged_by:
            out["flagged_by"] = self.flagged_by
        if self.flagged_at:
            out["flagged_at"] = self.flagged_at
        return out


@dataclass
class Assumption:
    """Explicit caveat requiring human sign-off bound to exact wording for `contingent` state."""

    id: str
    text: str
    kind: str = "external_metadata"
    accepted_by: str | None = None
    accepted_at: str | None = None
    accepted_digest: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    _KNOWN_KEYS = frozenset({"id", "text", "kind", "accepted_by", "accepted_at", "accepted_digest"})

    def content_digest(self) -> str:
        return _sha256_text(_canonical_json({"id": self.id, "text": self.text, "kind": self.kind}))

    @property
    def is_accepted(self) -> bool:
        return bool(
            self.accepted_by
            and is_human_signer(self.accepted_by)
            and self.accepted_digest == self.content_digest()
        )

    @classmethod
    def from_dict(cls, d: dict[str, Any], claim_id: str) -> "Assumption":
        if not isinstance(d, dict):
            raise ClaimLedgerError(f"claim {claim_id}: assumption entry must be a mapping")
        aid = str(d.get("id") or "").strip()
        text = str(d.get("text") or "").strip()
        kind = str(d.get("kind", "external_metadata")).strip()
        if not aid or not text:
            raise ClaimLedgerError(f"claim {claim_id}: assumption requires non-empty id and text")
        if kind not in ASSUMPTION_KINDS:
            raise ClaimLedgerError(f"claim {claim_id} assumption {aid}: invalid kind {kind!r}")
        # Signer names are validated when signing (`accept_assumption`), not on load: a
        # hand-edited name the check rejects makes that sign-off invalid during evaluation
        # instead of making the whole ledger unloadable.
        accepted_by = d.get("accepted_by")
        if accepted_by is not None:
            accepted_by = str(accepted_by).strip() or None
        extras = {k: v for k, v in d.items() if k not in cls._KNOWN_KEYS}
        return cls(
            id=aid,
            text=text,
            kind=kind,
            accepted_by=accepted_by,
            accepted_at=str(d["accepted_at"]) if d.get("accepted_at") else None,
            accepted_digest=str(d["accepted_digest"]) if d.get("accepted_digest") else None,
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.extras)
        out["id"] = self.id
        out["text"] = self.text
        out["kind"] = self.kind
        if self.accepted_by:
            out["accepted_by"] = self.accepted_by
        if self.accepted_at:
            out["accepted_at"] = self.accepted_at
        if self.accepted_digest:
            out["accepted_digest"] = self.accepted_digest
        return out


def requires_epistemic_hygiene_waiver(severity: str | None, category: str | None) -> bool:
    """Return True when a finding is a Major in an epistemic review category."""
    return (
        str(severity or "").strip().lower() == "major"
        and str(category or "").strip() in EPISTEMIC_REVIEW_CATEGORIES
    )


def has_valid_hygiene_waiver(
    waived_by: Any,
    waived_finding_hash: Any,
    finding_hash: Any,
) -> bool:
    """Return True iff `waived_by` is a human signer bound to a nonempty matching finding hash."""
    if not isinstance(waived_by, str) or not is_human_signer(waived_by):
        return False
    if not isinstance(finding_hash, str) or not finding_hash.strip():
        return False
    if not isinstance(waived_finding_hash, str) or waived_finding_hash != finding_hash:
        return False
    return True


def _unwaived_hygiene_majors(hygiene_todos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return open Major epistemic-category items in `hygiene_todos` lacking valid human waiver."""
    out: list[dict[str, Any]] = []
    for item in hygiene_todos:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "open").strip().lower()
        if status != "open":
            continue
        if not requires_epistemic_hygiene_waiver(item.get("severity"), item.get("category")):
            continue
        if not has_valid_hygiene_waiver(
            item.get("waived_by"),
            item.get("waived_finding_hash"),
            item.get("finding_hash"),
        ):
            out.append(item)
    return out


def _unwaived_hygiene_reasons(items: list[dict[str, Any]]) -> list[str]:
    return [
        f"unwaived_epistemic_hygiene:{u.get('review_report', '?')}#{u.get('id', '?')} "
        f"(Major {u.get('category', '')} finding requires epistemic resolution or human "
        "--waive-hygiene-by sign-off)"
        for u in items
    ]


@dataclass
class FindingLink:
    """Explicitly bound `/mycelium:review` finding attached to a claim."""

    id: str
    summary: str
    severity: str = "major"
    kind: str = "epistemic"
    status: str = "open"
    review_report: str | None = None
    review_hash: str | None = None
    category: str | None = None
    refutes_assumption: str | None = None
    resolved_note: str | None = None
    finding_hash: str | None = None
    accepted_assumption: str | None = None
    explicit_bind: bool = False
    waived_by: str | None = None
    waived_at: str | None = None
    waived_finding_hash: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    _KNOWN_KEYS = frozenset({
        "id", "summary", "severity", "kind", "status", "review_report", "review_hash", "category",
        "refutes_assumption", "resolved_note", "finding_hash", "accepted_assumption",
        "explicit_bind", "waived_by", "waived_at", "waived_finding_hash",
    })

    @classmethod
    def from_dict(cls, d: dict[str, Any], claim_id: str) -> "FindingLink":
        if not isinstance(d, dict):
            raise ClaimLedgerError(f"claim {claim_id}: finding entry must be a mapping")
        fid = str(d.get("id") or "").strip()
        if not fid:
            raise ClaimLedgerError(f"claim {claim_id}: finding requires non-empty id")
        sev = str(d.get("severity", "major")).strip().lower()
        if sev not in ("major", "minor"):
            raise ClaimLedgerError(f"claim {claim_id} finding {fid}: invalid severity {sev!r}")
        kind = str(d.get("kind", "epistemic")).strip().lower()
        if kind not in FINDING_KINDS:
            raise ClaimLedgerError(f"claim {claim_id} finding {fid}: invalid kind {kind!r}")
        status = str(d.get("status", "open")).strip().lower()
        if status not in FINDING_STATUSES:
            raise ClaimLedgerError(f"claim {claim_id} finding {fid}: invalid status {status!r}")
        def _opt_waiver_str(key: str) -> str | None:
            val = d.get(key)
            if val is None or val == "":
                return None
            if not isinstance(val, str):
                raise ClaimLedgerError(f"claim {claim_id} finding {fid}: {key} must be a string")
            return val

        extras = {k: v for k, v in d.items() if k not in cls._KNOWN_KEYS}
        return cls(
            id=fid,
            summary=str(d.get("summary") or ""),
            severity=sev,
            kind=kind,
            status=status,
            review_report=str(d["review_report"]) if d.get("review_report") else None,
            review_hash=_opt_waiver_str("review_hash"),
            category=str(d["category"]) if d.get("category") else None,
            refutes_assumption=str(d["refutes_assumption"]) if d.get("refutes_assumption") else None,
            resolved_note=str(d["resolved_note"]) if d.get("resolved_note") else None,
            finding_hash=str(d["finding_hash"]) if d.get("finding_hash") else None,
            accepted_assumption=str(d["accepted_assumption"]) if d.get("accepted_assumption") else None,
            explicit_bind=bool(d.get("explicit_bind", False)),
            waived_by=_opt_waiver_str("waived_by"),
            waived_at=_opt_waiver_str("waived_at"),
            waived_finding_hash=_opt_waiver_str("waived_finding_hash"),
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.extras)
        out.update({
            "id": self.id,
            "summary": self.summary,
            "severity": self.severity,
            "kind": self.kind,
            "status": self.status,
        })
        if self.review_report:
            out["review_report"] = self.review_report
        if self.review_hash:
            out["review_hash"] = self.review_hash
        if self.category:
            out["category"] = self.category
        if self.refutes_assumption:
            out["refutes_assumption"] = self.refutes_assumption
        if self.resolved_note:
            out["resolved_note"] = self.resolved_note
        if self.finding_hash:
            out["finding_hash"] = self.finding_hash
        if self.accepted_assumption:
            out["accepted_assumption"] = self.accepted_assumption
        if self.explicit_bind:
            out["explicit_bind"] = True
        if self.waived_by:
            out["waived_by"] = self.waived_by
        if self.waived_at:
            out["waived_at"] = self.waived_at
        if self.waived_finding_hash:
            out["waived_finding_hash"] = self.waived_finding_hash
        return out

    @property
    def is_blocking(self) -> bool:
        return self.kind == "epistemic" and self.status == "open"

    @property
    def is_unwaived_epistemic_hygiene(self) -> bool:
        return (
            self.kind == "hygiene"
            and self.status == "open"
            and requires_epistemic_hygiene_waiver(self.severity, self.category)
            and not has_valid_hygiene_waiver(
                self.waived_by, self.waived_finding_hash, self.finding_hash
            )
        )


@dataclass
class Claim:
    """One tracked scientific conclusion."""

    id: str
    title: str
    analysis: str = ""
    report: str | None = None
    section: str | None = None
    declared_state: str = "asserted"
    depends_on_claims: list[str] = field(default_factory=list)
    scripts: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    data_assets: list[str] = field(default_factory=list)
    assumptions: list[Assumption] = field(default_factory=list)
    findings: list[FindingLink] = field(default_factory=list)
    cleared_hash: str | None = None
    cleared_at: str | None = None
    cleared_by_review: str | None = None
    cleared_by_review_hash: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    # New verification fields are keyword-only so older positional Claim(...) calls never shift.
    value_files: list[str] = field(default_factory=list, kw_only=True)
    check_receipt_mode: str | None = field(default=None, kw_only=True)
    provenance_mode: str | None = field(default=None, kw_only=True)

    _KNOWN_KEYS = frozenset({
        "id", "title", "analysis", "report", "section", "declared_state", "depends_on",
        "verification", "assumptions", "findings", "cleared_hash", "cleared_at",
        "cleared_by_review", "cleared_by_review_hash",
    })

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Claim":
        if not isinstance(d, dict):
            raise ClaimLedgerError("claim entry must be a mapping")
        cid = str(d.get("id") or "").strip()
        title = str(d.get("title") or "").strip()
        if not cid:
            raise ClaimLedgerError("claim missing non-empty id")
        if not title:
            raise ClaimLedgerError(f"claim {cid}: missing non-empty title")
        state = str(d.get("declared_state", "asserted")).strip().lower()
        if state not in DECLARED_STATES:
            raise ClaimLedgerError(f"claim {cid}: invalid declared_state {state!r}")
        dep = _require_mapping(d.get("depends_on"), f"claim {cid}: depends_on")
        verification = _parse_verification_policy(d.get("verification"), f"claim {cid}: verification")
        raw_assumptions = d.get("assumptions")
        if raw_assumptions is not None and not isinstance(raw_assumptions, list):
            raise ClaimLedgerError(f"claim {cid}: assumptions must be a list")
        assumptions = [Assumption.from_dict(a, cid) for a in (raw_assumptions or [])]
        seen_aids: set[str] = set()
        for a in assumptions:
            if a.id in seen_aids:
                raise ClaimLedgerError(f"claim {cid}: duplicate assumption id {a.id!r}")
            seen_aids.add(a.id)
        raw_findings = d.get("findings")
        if raw_findings is not None and not isinstance(raw_findings, list):
            raise ClaimLedgerError(f"claim {cid}: findings must be a list")
        findings = [FindingLink.from_dict(f, cid) for f in (raw_findings or [])]
        extras = {k: v for k, v in d.items() if k not in cls._KNOWN_KEYS}
        return cls(
            id=cid,
            title=title,
            analysis=str(d.get("analysis") or ""),
            report=str(d["report"]) if d.get("report") else None,
            section=str(d["section"]) if d.get("section") is not None else None,
            declared_state=state,
            depends_on_claims=_require_str_list(dep.get("claims"), f"claim {cid}: depends_on.claims"),
            scripts=_require_str_list(dep.get("scripts"), f"claim {cid}: depends_on.scripts"),
            tables=_require_str_list(dep.get("tables"), f"claim {cid}: depends_on.tables"),
            checks=_require_str_list(dep.get("checks"), f"claim {cid}: depends_on.checks"),
            value_files=_require_str_list(dep.get("value_files"), f"claim {cid}: depends_on.value_files"),
            data_assets=_require_str_list(dep.get("data_assets"), f"claim {cid}: depends_on.data_assets"),
            check_receipt_mode=verification.get("check_receipts"),
            provenance_mode=verification.get("provenance"),
            assumptions=assumptions,
            findings=findings,
            cleared_hash=str(d["cleared_hash"]) if d.get("cleared_hash") else None,
            cleared_at=str(d["cleared_at"]) if d.get("cleared_at") else None,
            cleared_by_review=str(d["cleared_by_review"]) if d.get("cleared_by_review") else None,
            cleared_by_review_hash=str(d["cleared_by_review_hash"]) if d.get("cleared_by_review_hash") else None,
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.extras)
        out.update({
            "id": self.id,
            "title": self.title,
            "declared_state": self.declared_state,
        })
        if self.analysis:
            out["analysis"] = self.analysis
        if self.report:
            out["report"] = self.report
        if self.section is not None:
            out["section"] = self.section
        dep: dict[str, list[str]] = {}
        if self.depends_on_claims:
            dep["claims"] = list(self.depends_on_claims)
        if self.scripts:
            dep["scripts"] = list(self.scripts)
        if self.tables:
            dep["tables"] = list(self.tables)
        if self.checks:
            dep["checks"] = list(self.checks)
        if self.value_files:
            dep["value_files"] = list(self.value_files)
        if self.data_assets:
            dep["data_assets"] = list(self.data_assets)
        if dep:
            out["depends_on"] = dep
        ver: dict[str, str] = {}
        if self.check_receipt_mode:
            ver["check_receipts"] = self.check_receipt_mode
        if self.provenance_mode:
            ver["provenance"] = self.provenance_mode
        if ver:
            out["verification"] = ver
        if self.assumptions:
            out["assumptions"] = [a.to_dict() for a in self.assumptions]
        if self.findings:
            out["findings"] = [f.to_dict() for f in self.findings]
        if self.cleared_hash:
            out["cleared_hash"] = self.cleared_hash
        if self.cleared_at:
            out["cleared_at"] = self.cleared_at
        if self.cleared_by_review:
            out["cleared_by_review"] = self.cleared_by_review
        if self.cleared_by_review_hash:
            out["cleared_by_review_hash"] = self.cleared_by_review_hash
        return out


@dataclass
class ClaimLedger:
    """Top-level `.living/claims.json` ledger."""

    schema_version: str = SCHEMA_VERSION
    analysis: str = ""
    claims: list[Claim] = field(default_factory=list)
    data_assets: dict[str, DataAsset] = field(default_factory=dict)
    hygiene_todos: list[dict[str, Any]] = field(default_factory=list)
    ingested_reviews: dict[str, dict[str, Any]] = field(default_factory=dict)
    review_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Major review findings not yet bound to a claim or triaged as hygiene. While any
    # remain, no claim can be cleared or crystallized.
    unmapped_findings: list[dict[str, Any]] = field(default_factory=list)
    last_full_review_at: str | None = None
    last_full_review_report: str | None = None
    last_full_review_hash: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    # New verification fields are keyword-only so older positional ClaimLedger(...) calls never shift.
    verification: dict[str, str] = field(default_factory=dict, kw_only=True)
    check_receipts: dict[str, dict[str, Any]] = field(default_factory=dict, kw_only=True)

    _KNOWN_KEYS = frozenset({
        "schema_version", "analysis", "claims", "data_assets", "verification",
        "check_receipts", "hygiene_todos", "ingested_reviews", "review_snapshots",
        "unmapped_findings", "last_full_review_at", "last_full_review_report",
        "last_full_review_hash",
    })

    def claim_map(self) -> dict[str, Claim]:
        return {c.id: c for c in self.claims}

    def get_claim(self, claim_id: str) -> Claim:
        cmap = self.claim_map()
        if claim_id not in cmap:
            raise ClaimLedgerError(f"Unknown claim id {claim_id!r}")
        return cmap[claim_id]

    def check_receipt_mode(self, claim: Claim | None = None) -> str:
        if claim is not None and claim.check_receipt_mode:
            return claim.check_receipt_mode
        return self.verification.get("check_receipts", "advisory")

    def provenance_mode(self, claim: Claim | None = None) -> str:
        if claim is not None and claim.provenance_mode:
            return claim.provenance_mode
        return self.verification.get("provenance", "advisory")

    def has_enforcing_provenance(self) -> bool:
        if self.verification.get("provenance", "advisory") != "advisory":
            return True
        return any(c.provenance_mode and c.provenance_mode != "advisory" for c in self.claims)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ClaimLedger":
        if not isinstance(d, dict):
            raise ClaimLedgerError("Claim ledger root must be a JSON object")
        version = str(d.get("schema_version", SCHEMA_VERSION))
        if version != SCHEMA_VERSION:
            raise ClaimLedgerError(f"Unsupported schema_version {version!r} (expected {SCHEMA_VERSION!r})")
        raw_assets = _require_mapping(d.get("data_assets"), "data_assets")
        assets = {
            str(k): DataAsset.from_dict(str(k), _require_mapping(v, f"data_asset {k}"))
            for k, v in raw_assets.items()
        }
        raw_claims = d.get("claims")
        if raw_claims is None:
            raw_claims = []
        if not isinstance(raw_claims, list):
            raise ClaimLedgerError("claims must be a list")
        claims = [Claim.from_dict(c) for c in raw_claims]
        seen: set[str] = set()
        for c in claims:
            if c.id in seen:
                raise ClaimLedgerError(f"Duplicate claim id {c.id!r}")
            seen.add(c.id)
        raw_hygiene = d.get("hygiene_todos")
        if raw_hygiene is not None:
            if not isinstance(raw_hygiene, list) or not all(isinstance(h, dict) for h in raw_hygiene):
                raise ClaimLedgerError("hygiene_todos must be a list of mappings")
        raw_unmapped = d.get("unmapped_findings")
        if raw_unmapped is not None:
            if not isinstance(raw_unmapped, list) or not all(
                isinstance(u, dict) and isinstance(u.get("id"), str) and isinstance(u.get("review_report"), str)
                for u in raw_unmapped
            ):
                raise ClaimLedgerError("unmapped_findings must be a list of mappings with string id and review_report")
        raw_reviews = _require_mapping(d.get("ingested_reviews"), "ingested_reviews")
        validated_reviews = _validate_snapshot_map(raw_reviews, "ingested_reviews")
        raw_snapshots = _require_mapping(d.get("review_snapshots"), "review_snapshots")
        validated_snapshots = _validate_snapshot_map(raw_snapshots, "review_snapshots")
        verification = _parse_verification_policy(d.get("verification"), "verification")
        check_receipts = claim_check_runner.validate_receipt_map(
            d.get("check_receipts"), "check_receipts"
        )
        extras = {k: v for k, v in d.items() if k not in cls._KNOWN_KEYS}
        return cls(
            schema_version=version,
            analysis=str(d.get("analysis") or ""),
            claims=claims,
            data_assets=assets,
            verification=verification,
            check_receipts=check_receipts,
            hygiene_todos=list(raw_hygiene or []),
            ingested_reviews=validated_reviews,
            review_snapshots=validated_snapshots,
            unmapped_findings=[dict(u) for u in raw_unmapped or []],
            last_full_review_at=str(d["last_full_review_at"]) if d.get("last_full_review_at") else None,
            last_full_review_report=str(d["last_full_review_report"]) if d.get("last_full_review_report") else None,
            last_full_review_hash=str(d["last_full_review_hash"]) if d.get("last_full_review_hash") else None,
            extras=extras,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = dict(self.extras)
        out["schema_version"] = self.schema_version
        if self.analysis:
            out["analysis"] = self.analysis
        if self.verification:
            out["verification"] = dict(self.verification)
        if self.data_assets:
            out["data_assets"] = {k: v.to_dict() for k, v in self.data_assets.items()}
        out["claims"] = [c.to_dict() for c in self.claims]
        if self.check_receipts:
            out["check_receipts"] = claim_check_runner.validate_receipt_map(
                self.check_receipts, "check_receipts"
            )
        if self.hygiene_todos:
            out["hygiene_todos"] = list(self.hygiene_todos)
        if self.ingested_reviews:
            out["ingested_reviews"] = {k: dict(v) for k, v in self.ingested_reviews.items()}
        if self.review_snapshots:
            out["review_snapshots"] = {k: dict(v) for k, v in self.review_snapshots.items()}
        if self.unmapped_findings:
            out["unmapped_findings"] = [dict(u) for u in self.unmapped_findings]
        if self.last_full_review_at:
            out["last_full_review_at"] = self.last_full_review_at
        if self.last_full_review_report:
            out["last_full_review_report"] = self.last_full_review_report
        if self.last_full_review_hash:
            out["last_full_review_hash"] = self.last_full_review_hash
        return out

    def accept_assumption(
        self,
        claim_id: str,
        assumption_id: str,
        *,
        accepted_by: str,
        accepted_at: str | None = None,
    ) -> Assumption:
        """Human-only acceptance of an assumption bound to its exact text and kind."""
        signer = validate_human_signer(accepted_by)
        claim = self.get_claim(claim_id)
        target = next((a for a in claim.assumptions if a.id == assumption_id), None)
        if target is None:
            raise ClaimLedgerError(f"claim {claim_id}: unknown assumption {assumption_id!r}")
        refuting = [
            f for f in claim.findings
            if f.is_blocking and f.refutes_assumption == assumption_id
        ]
        if refuting:
            ids = ", ".join(f.id for f in refuting)
            raise ClaimLedgerError(
                f"claim {claim_id} assumption {assumption_id}: cannot accept as contingent while "
                f"open refutation finding(s) [{ids}] remain unresolved"
            )
        target.accepted_by = signer
        target.accepted_at = accepted_at or utc_now_iso()
        target.accepted_digest = target.content_digest()
        return target

    def flag_data_asset(
        self,
        asset_id: str,
        *,
        caveat: str,
        flagged_by: str,
        flagged_at: str | None = None,
    ) -> DataAsset:
        """Flag a shared data asset, invalidating every claim that depends on it."""
        if asset_id not in self.data_assets:
            raise ClaimLedgerError(f"Unknown data_asset {asset_id!r}")
        if not (caveat or "").strip():
            raise ClaimLedgerError("flag_data_asset requires a non-empty caveat")
        asset = self.data_assets[asset_id]
        asset.status = "flagged"
        asset.caveat = caveat.strip()
        asset.flagged_by = (flagged_by or "").strip() or "unknown"
        asset.flagged_at = flagged_at or utc_now_iso()
        return asset

    def unflag_data_asset(
        self,
        asset_id: str,
        *,
        unflagged_by: str,
        note: str,
        unflagged_at: str | None = None,
    ) -> DataAsset:
        """Human-only release of a flagged asset; keeps the old caveat in `unflag_history`."""
        signer = validate_human_signer(unflagged_by)
        if asset_id not in self.data_assets:
            raise ClaimLedgerError(f"Unknown data_asset {asset_id!r}")
        if not (note or "").strip():
            raise ClaimLedgerError("unflag_data_asset requires a non-empty --note explaining why")
        asset = self.data_assets[asset_id]
        if asset.status != "flagged":
            raise ClaimLedgerError(f"data_asset {asset_id!r} is not flagged")
        history = asset.extras.get("unflag_history")
        if not isinstance(history, list):
            history = []
        history.append({
            "previous_caveat": asset.caveat,
            "flagged_by": asset.flagged_by,
            "flagged_at": asset.flagged_at,
            "unflagged_by": signer,
            "unflagged_at": unflagged_at or utc_now_iso(),
            "note": note.strip(),
        })
        asset.extras["unflag_history"] = history
        asset.status = "ok"
        asset.caveat = ""
        asset.flagged_by = None
        asset.flagged_at = None
        return asset

    def resolve_finding(
        self,
        claim_id: str,
        finding_id: str,
        *,
        status: str = "resolved",
        note: str | None = None,
        assumption_id: str | None = None,
        review_report: str | None = None,
    ) -> FindingLink:
        if status not in ("resolved", "accepted_contingent"):
            raise ClaimLedgerError(f"Invalid resolution status {status!r}")
        rev_filter = review_report
        fid = finding_id
        if "::" in finding_id and rev_filter is None:
            rev_filter, fid = finding_id.rsplit("::", 1)
        claim = self.get_claim(claim_id)
        matches = [
            f for f in claim.findings
            if f.id == fid and (rev_filter is None or f.review_report == rev_filter)
        ]
        if not matches:
            qual = f" in review {rev_filter!r}" if rev_filter else ""
            raise ClaimLedgerError(f"claim {claim_id}: unknown finding {fid!r}{qual}")
        if len(matches) > 1:
            reports = ", ".join(sorted({f.review_report or "(unspecified)" for f in matches}))
            raise ClaimLedgerError(
                f"claim {claim_id}: ambiguous finding id {fid!r} matches {len(matches)} reviews "
                f"[{reports}]; qualify with --review <report> or '<report>::{fid}'"
            )
        target = matches[0]
        if status == "accepted_contingent":
            if not assumption_id:
                raise ClaimLedgerError(
                    f"claim {claim_id} finding {fid}: status 'accepted_contingent' requires "
                    "--assumption <id> referencing a human-accepted caveat"
                )
            assump = next((a for a in claim.assumptions if a.id == assumption_id), None)
            if assump is None:
                raise ClaimLedgerError(
                    f"claim {claim_id} finding {fid}: unknown assumption {assumption_id!r}"
                )
            if target.refutes_assumption == assumption_id:
                raise ClaimLedgerError(
                    f"claim {claim_id} finding {fid}: cannot resolve a refutation of "
                    f"assumption {assumption_id!r} as contingent on that same assumption"
                )
            if not assump.is_accepted:
                raise ClaimLedgerError(
                    f"claim {claim_id} finding {fid}: assumption {assumption_id!r} does not have a "
                    "valid human sign-off matching its current wording; run accept-assumption --by first"
                )
            target.accepted_assumption = assumption_id
        else:
            target.accepted_assumption = None
        target.status = status
        if note:
            target.resolved_note = note
        return target


# ---------------------------------------------------------------------------
# Safe locked transactional I/O
# ---------------------------------------------------------------------------


def _serialize_ledger(ledger: ClaimLedger) -> str:
    return json.dumps(ledger.to_dict(), indent=2, ensure_ascii=False) + "\n"


def load_ledger(path: Path, repo_root: Path) -> ClaimLedger:
    target = _require_regular_ledger_path(path, repo_root)
    if not target.exists():
        raise ClaimLedgerError(f"Claim ledger not found: {target}")
    raw_text = _read_regular_utf8(target, "claim ledger")
    try:
        data = json.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise ClaimLedgerError(f"Invalid JSON in {target}: {exc}") from exc
    return ClaimLedger.from_dict(data)


def save_ledger(ledger: ClaimLedger, path: Path, repo_root: Path) -> None:
    target = _require_regular_ledger_path(path, repo_root)
    root = Path(os.path.abspath(repo_root))
    content = _serialize_ledger(ledger)
    try:
        with durable_path_lock(target, root=root):
            atomic_write_text(target, content, root=root)
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc


def mutate_ledger(
    path: Path,
    repo_root: Path,
    mutator: Callable[[ClaimLedger], T],
    *,
    write: bool = True,
) -> tuple[ClaimLedger, T]:
    """Run a ledger read-modify-write transaction under a single durable lock."""
    target = _require_regular_ledger_path(path, repo_root)
    root = Path(os.path.abspath(repo_root))
    if not write:
        ledger = load_ledger(target, root)
        result = mutator(ledger)
        return ledger, result
    try:
        with durable_path_lock(target, root=root):
            ledger = load_ledger(target, root)
            result = mutator(ledger)
            atomic_write_text(target, _serialize_ledger(ledger), root=root)
            return ledger, result
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Stable Markdown prose extraction and coverage (fence-aware, conclusion-scoped)
# ---------------------------------------------------------------------------


def _validate_snapshot_map(raw: dict[str, Any], field_name: str) -> dict[str, dict[str, Any]]:
    validated: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if not isinstance(v, dict):
            raise ClaimLedgerError(f"{field_name}[{k!r}] must be a JSON object")
        rec = dict(v)
        ev_map = rec.get("evidence_hashes")
        if ev_map is not None:
            if not isinstance(ev_map, dict) or not all(
                isinstance(cid, str) and isinstance(h, str) for cid, h in ev_map.items()
            ):
                raise ClaimLedgerError(
                    f"{field_name}[{k!r}].evidence_hashes must be a mapping of claim IDs to digest strings"
                )
            rec["evidence_hashes"] = dict(ev_map)
        np_map = rec.get("non_prose_hashes")
        if np_map is not None:
            if not isinstance(np_map, dict) or not all(
                isinstance(cid, str) and isinstance(h, str) for cid, h in np_map.items()
            ):
                raise ClaimLedgerError(
                    f"{field_name}[{k!r}].non_prose_hashes must be a mapping of claim IDs to digest strings"
                )
            rec["non_prose_hashes"] = dict(np_map)
        ds = rec.get("dispatched_subagents")
        if ds is not None and not isinstance(ds, bool):
            raise ClaimLedgerError(f"{field_name}[{k!r}].dispatched_subagents must be a boolean")
        cov = rec.get("covered_claims")
        if cov is not None:
            if not isinstance(cov, list) or not all(isinstance(cid, str) for cid in cov):
                raise ClaimLedgerError(f"{field_name}[{k!r}].covered_claims must be a list of claim IDs")
            rec["covered_claims"] = list(cov)
        fsh = rec.get("full_snapshot_hash")
        if fsh is not None and not isinstance(fsh, str):
            raise ClaimLedgerError(f"{field_name}[{k!r}].full_snapshot_hash must be a string")
        validated[str(k)] = rec
    return validated


def _load_tagged_report(
    report_path: Path,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> list[tuple[str, bool]] | None:
    if report_cache is not None and report_path in report_cache:
        return report_cache[report_path]
    if not report_path.is_file():
        return None
    raw_lines = _read_regular_utf8(report_path, "report").splitlines()
    unclosed = fences.unclosed_fence_line(raw_lines)
    if unclosed is not None:
        raise ClaimLedgerError(f"Unclosed code fence at line {unclosed} in report {report_path}")
    tagged = list(fences.mark_fenced(raw_lines))
    if report_cache is not None:
        report_cache[report_path] = tagged
    return tagged


def _conclusion_section_ranges(tagged: list[tuple[str, bool]]) -> list[tuple[int, int]]:
    """Return `(start, end)` line spans of `## ...Conclusion...` sections, if any."""
    ranges: list[tuple[int, int]] = []
    n = len(tagged)
    idx = 0
    while idx < n:
        line, is_fenced = tagged[idx]
        if is_fenced:
            idx += 1
            continue
        mh = _ATX_HEADING_RE.match(line)
        if mh and len(mh.group(1)) <= 2 and "conclusion" in mh.group(2).lower():
            level = len(mh.group(1))
            end = n
            for j in range(idx + 1, n):
                l_j, f_j = tagged[j]
                if f_j:
                    continue
                mh_j = _ATX_HEADING_RE.match(l_j)
                if mh_j and len(mh_j.group(1)) <= level:
                    end = j
                    break
            ranges.append((idx + 1, end))
            idx = end
            continue
        idx += 1
    return ranges


def _index_in_ranges(idx: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= idx < end for start, end in ranges)


def extract_claim_section(
    report_path: Path,
    claim: Claim,
    *,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> tuple[str | None, str | None]:
    """Extract a claim's prose block via `<!-- claim:<id> -->` or conclusion-scoped number."""
    text, method, _ = _extract_claim_section_located(report_path, claim, report_cache=report_cache)
    return text, method


def _extract_claim_section_located(
    report_path: Path,
    claim: Claim,
    *,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> tuple[str | None, str | None, int | None]:
    """Extract `(section_text, anchor_method, resolved_line_index)` for a claim."""
    tagged = _load_tagged_report(report_path, report_cache)
    if tagged is None:
        return None, None, None
    raw_lines = [line for line, _ in tagged]

    target_anchors = {claim.id}
    if claim.section:
        target_anchors.add(claim.section)
    anchor_hits: list[tuple[int, str]] = []
    for idx, (line, is_fenced) in enumerate(tagged):
        if is_fenced:
            continue
        m = _ANCHOR_RE.search(line)
        if m and m.group(1) in target_anchors:
            anchor_hits.append((idx, m.group(1)))

    if len(anchor_hits) > 1:
        return None, "ambiguous_anchor", None
    if len(anchor_hits) == 1:
        idx, anchor_id = anchor_hits[0]
        line = raw_lines[idx]
        start_idx = idx
        anchor_level = 2
        scan_start = idx + 1
        is_list_anchor = False
        mh_self = _ATX_HEADING_RE.match(line)
        if mh_self:
            anchor_level = len(mh_self.group(1))
        elif _NUM_LIST_RE.match(line):
            is_list_anchor = True
        else:
            next_heading: tuple[int, int] | None = None
            next_list_idx: int | None = None
            for k in range(idx + 1, len(tagged)):
                l_k, f_k = tagged[k]
                if f_k:
                    break
                if not l_k.strip():
                    continue
                if _ANCHOR_RE.search(l_k):
                    break
                mh_next = _ATX_HEADING_RE.match(l_k)
                if mh_next:
                    next_heading = (k, len(mh_next.group(1)))
                elif _NUM_LIST_RE.match(l_k):
                    next_list_idx = k
                break

            prev_heading: tuple[int, int] | None = None
            for p in range(idx - 1, -1, -1):
                l_p, f_p = tagged[p]
                if f_p:
                    break
                if not l_p.strip():
                    continue
                if _ANCHOR_RE.search(l_p):
                    break
                mh_prev = _ATX_HEADING_RE.match(l_p)
                if mh_prev:
                    prev_level = len(mh_prev.group(1))
                    # Ignore enclosing section containers like `## Conclusions` when checking trailing placement.
                    if not (prev_level <= 2 and "conclusion" in mh_prev.group(2).lower()):
                        prev_heading = (p, prev_level)
                break

            if prev_heading is not None and (next_heading is not None or next_list_idx is not None):
                return None, "ambiguous_anchor_placement", None
            if next_heading is not None:
                next_idx, next_level = next_heading
                anchor_level = next_level
                scan_start = next_idx + 1
            elif next_list_idx is not None:
                is_list_anchor = True
                scan_start = next_list_idx + 1
            elif prev_heading is not None:
                prev_idx, prev_level = prev_heading
                start_idx = prev_idx
                anchor_level = prev_level
        end = len(tagged)
        for j in range(scan_start, len(tagged)):
            l_j, f_j = tagged[j]
            if f_j:
                continue
            if _ANCHOR_RE.search(l_j):
                end = j
                break
            if is_list_anchor:
                if _NUM_LIST_RE.match(l_j) or _ATX_HEADING_RE.match(l_j) or l_j.strip() == "---":
                    end = j
                    break
            else:
                mh_j = _ATX_HEADING_RE.match(l_j)
                if mh_j and len(mh_j.group(1)) <= anchor_level:
                    end = j
                    break
        return "\n".join(raw_lines[start_idx:end]).strip(), f"anchor:{anchor_id}", idx

    sec_num: str | None = None
    if claim.section and claim.section.strip().isdigit():
        sec_num = claim.section.strip()
    elif not claim.section:
        m_id = re.fullmatch(r"[A-Za-z]+(\d+)", claim.id)
        if m_id:
            sec_num = m_id.group(1)

    if sec_num is not None:
        conc_ranges = _conclusion_section_ranges(tagged)
        if not conc_ranges:
            has_h2_sections = any(
                not f and (mh := _ATX_HEADING_RE.match(ln)) is not None and len(mh.group(1)) == 2
                for ln, f in tagged
            )
            if has_h2_sections:
                return None, "unscoped_numbered_section", None
            search_ranges = [(0, len(tagged))]
        else:
            search_ranges = conc_ranges

        heading_matches: list[tuple[int, int]] = []
        for start, stop in search_ranges:
            for idx in range(start, stop):
                line, is_fenced = tagged[idx]
                if is_fenced:
                    continue
                mh = _NUM_HEADING_RE.match(line)
                if mh and mh.group(2) == sec_num:
                    heading_matches.append((idx, len(mh.group(1))))
        if len(heading_matches) > 1:
            return None, "ambiguous_heading_num", None
        if len(heading_matches) == 1:
            idx, level = heading_matches[0]
            end = len(tagged)
            for j in range(idx + 1, len(tagged)):
                l_j, f_j = tagged[j]
                if f_j:
                    continue
                mh_j = _ATX_HEADING_RE.match(l_j)
                if mh_j and len(mh_j.group(1)) <= level:
                    end = j
                    break
            return "\n".join(raw_lines[idx:end]).strip(), f"heading_num:{sec_num}", idx

        list_matches: list[int] = []
        for start, stop in search_ranges:
            for idx in range(start, stop):
                line, is_fenced = tagged[idx]
                if is_fenced:
                    continue
                ml = _NUM_LIST_RE.match(line)
                if ml and ml.group(1) == sec_num:
                    list_matches.append(idx)
        if len(list_matches) > 1:
            return None, "ambiguous_list_num", None
        if len(list_matches) == 1:
            idx = list_matches[0]
            end = len(tagged)
            for j in range(idx + 1, len(tagged)):
                l_j, f_j = tagged[j]
                if f_j:
                    continue
                if _NUM_LIST_RE.match(l_j) or _ATX_HEADING_RE.match(l_j) or l_j.strip() == "---":
                    end = j
                    break
            return "\n".join(raw_lines[idx:end]).strip(), f"list_num:{sec_num}", idx

    return None, None, None


def scan_report_conclusions(
    report_path: Path,
    *,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> list[tuple[str, set[int]]]:
    """Return `(canonical_label, line_indices)` for every anchored or numbered conclusion in `report_path`."""
    tagged = _load_tagged_report(report_path, report_cache)
    if tagged is None:
        return []

    conc_ranges = _conclusion_section_ranges(tagged)
    if conc_ranges:
        search_ranges = conc_ranges
    else:
        has_h2_sections = any(
            not f and (mh := _ATX_HEADING_RE.match(ln)) is not None and len(mh.group(1)) == 2
            for ln, f in tagged
        )
        search_ranges = [] if has_h2_sections else [(0, len(tagged))]
    entries: list[tuple[str, set[int]]] = []
    consumed_numbered_lines: set[int] = set()

    # 1. Collect all HTML anchors and pair each with its exact line and any paired numbered heading/list line.
    for idx, (line, is_fenced) in enumerate(tagged):
        if is_fenced:
            continue
        m_anc = _ANCHOR_RE.search(line)
        if not m_anc:
            continue
        anchor_id = m_anc.group(1)
        loc_lines = {idx}
        paired = False
        if _NUM_HEADING_RE.match(line) or _NUM_LIST_RE.match(line):
            consumed_numbered_lines.add(idx)
            paired = True
        else:
            for k in range(idx + 1, len(tagged)):
                l_k, f_k = tagged[k]
                if f_k:
                    break
                if not l_k.strip():
                    continue
                if _ANCHOR_RE.search(l_k):
                    break
                if _NUM_HEADING_RE.match(l_k) or _NUM_LIST_RE.match(l_k):
                    loc_lines.add(k)
                    consumed_numbered_lines.add(k)
                    paired = True
                break
            if not paired:
                for p in range(idx - 1, -1, -1):
                    l_p, f_p = tagged[p]
                    if f_p:
                        break
                    if not l_p.strip():
                        continue
                    if _ANCHOR_RE.search(l_p):
                        break
                    if _NUM_HEADING_RE.match(l_p):
                        loc_lines.add(p)
                        consumed_numbered_lines.add(p)
                    break
        entries.append((anchor_id, loc_lines))

    # 2. Collect unanchored numbered headings and numbered list conclusions per conclusion section.
    for start, stop in search_ranges:
        sec_headings: list[tuple[str, set[int]]] = []
        sec_lists: list[tuple[str, set[int]]] = []
        for idx in range(start, stop):
            if idx in consumed_numbered_lines:
                continue
            line, is_fenced = tagged[idx]
            if is_fenced:
                continue
            mh = _NUM_HEADING_RE.match(line)
            if mh:
                sec_headings.append((mh.group(2), {idx}))
                continue
            if conc_ranges:
                ml = _NUM_LIST_RE.match(line)
                if ml:
                    sec_lists.append((ml.group(1), {idx}))
        entries.extend(sec_headings if sec_headings else sec_lists)
    return entries


# ---------------------------------------------------------------------------
# DAG evaluation, hashing, crystallization gate, and scoped-review planner
# ---------------------------------------------------------------------------


def topological_order(ledger: ClaimLedger) -> list[str]:
    """Validate DAG integrity (no cycles, no dangling refs) and return roots-first order."""
    cmap = ledger.claim_map()
    indeg: dict[str, int] = {c.id: 0 for c in ledger.claims}
    children: dict[str, list[str]] = defaultdict(list)

    for c in ledger.claims:
        for aid in c.data_assets:
            if aid not in ledger.data_assets:
                raise ClaimLedgerError(f"claim {c.id}: references unknown data_asset {aid!r}")
        for up in c.depends_on_claims:
            if up not in cmap:
                raise ClaimLedgerError(f"claim {c.id}: depends on unknown claim {up!r}")
            if up == c.id:
                raise ClaimLedgerError(f"claim {c.id}: cannot depend on itself")
            children[up].append(c.id)
            indeg[c.id] += 1

    q = deque([c.id for c in ledger.claims if indeg[c.id] == 0])
    order: list[str] = []
    while q:
        nid = q.popleft()
        order.append(nid)
        for ch in children[nid]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(order) != len(ledger.claims):
        cyclic = sorted(set(cmap) - set(order))
        raise ClaimLedgerError(f"Claim DAG contains a cycle involving: {', '.join(cyclic)}")
    return order


def descendant_counts(ledger: ClaimLedger) -> dict[str, int]:
    children: dict[str, list[str]] = defaultdict(list)
    for c in ledger.claims:
        for up in c.depends_on_claims:
            children[up].append(c.id)
    counts: dict[str, int] = {}
    for c in ledger.claims:
        seen: set[str] = set()
        stack = list(children[c.id])
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(children[cur])
        counts[c.id] = len(seen)
    return counts


def compute_claim_hash(
    claim: Claim,
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    upstream_states: dict[str, str],
    upstream_hashes: dict[str, str],
    upstream_evidence_hashes: dict[str, str] | None = None,
    upstream_non_prose_hashes: dict[str, str] | None = None,
    file_cache: dict[Path, str] | None = None,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
    resolved_line_out: dict[str, int] | None = None,
    check_hashes_out: dict[str, dict[str, str | None]] | None = None,
    value_file_hashes_out: dict[str, dict[str, str | None]] | None = None,
    non_prose_hashes_out: dict[str, str] | None = None,
) -> tuple[str, str, list[str], str | None]:
    """Compute `(current_hash, evidence_hash, missing, anchor_method)` for `claim`."""
    missing: list[str] = []
    anchor_method: str | None = None
    prose_hash: str | None = None
    embedded_tables_hash: str | None = None

    rp = _resolve_or_unsafe(claim.report, repo_root, missing) if claim.report else None
    if claim.report and rp is None:
        pass
    elif claim.report:
        try:
            sec_text, anchor_method, resolved_line = _extract_claim_section_located(
                rp, claim, report_cache=report_cache
            )
        except ClaimLedgerError as exc:
            # One unreadable or malformed report (an unclosed code fence in a draft, a file
            # the user cannot read) blocks only the claims anchored in it.
            missing.append(f"unreadable:{claim.report} ({exc})")
            sec_text, anchor_method, resolved_line = None, "unreadable", None
        if anchor_method == "unreadable":
            pass
        elif sec_text is None:
            if anchor_method and (
                anchor_method.startswith("ambiguous_") or anchor_method == "unscoped_numbered_section"
            ):
                missing.append(f"{anchor_method}:{claim.report}#{claim.section or claim.id}")
            else:
                missing.append(f"report_section:{claim.report}#{claim.section or claim.id}")
        else:
            prose_hash = _sha256_text(sec_text)
            tagged_rep = _load_tagged_report(rp, report_cache=report_cache)
            if tagged_rep is not None:
                table_idxs = _mark_gfm_table_lines(tagged_rep)
                table_lines = [
                    tagged_rep[i][0].strip() for i in sorted(table_idxs)
                ]
                if table_lines:
                    embedded_tables_hash = _sha256_text("\n".join(table_lines))
            if resolved_line_out is not None and resolved_line is not None:
                resolved_line_out[claim.id] = resolved_line
    else:
        prose_hash = _sha256_text(claim.title)

    script_hashes: dict[str, str | None] = {}
    for s in sorted(set(claim.scripts)):
        sp = _resolve_or_unsafe(s, repo_root, missing)
        if sp is None:
            script_hashes[s] = None
        elif sp.is_file():
            script_hashes[s] = _hash_or_unreadable(sp, s, file_cache, missing)
        else:
            script_hashes[s] = None
            missing.append(f"script:{s}")

    table_hashes: dict[str, str | None] = {}
    for t in sorted(set(claim.tables)):
        tp = _resolve_or_unsafe(t, repo_root, missing)
        if tp is None:
            table_hashes[t] = None
        elif tp.is_file():
            table_hashes[t] = _hash_or_unreadable(tp, t, file_cache, missing)
        else:
            table_hashes[t] = None
            missing.append(f"table:{t}")

    check_hashes: dict[str, str | None] = {}
    for chk in sorted(set(claim.checks)):
        cp = _resolve_or_unsafe(chk, repo_root, missing)
        if cp is None:
            check_hashes[chk] = None
        elif cp.is_file():
            check_hashes[chk] = _hash_or_unreadable(cp, chk, file_cache, missing)
        else:
            check_hashes[chk] = None
            missing.append(f"check:{chk}")
    if check_hashes_out is not None:
        check_hashes_out[claim.id] = dict(check_hashes)

    effective_value_files: list[str] = list(claim.value_files)
    _norm_vf = (
        claim_provenance_verifier._normalize_repo_rel_posix
        if hasattr(claim_provenance_verifier, "_normalize_repo_rel_posix")
        else None
    )
    seen_vf_norm: set[str] = set()
    for vf in effective_value_files:
        norm = _norm_vf(vf) if _norm_vf is not None else vf
        if norm:
            seen_vf_norm.add(norm)
    if ledger.provenance_mode(claim) != "advisory" and hasattr(
        claim_provenance_verifier, "discover_claim_value_files"
    ):
        for vf in claim_provenance_verifier.discover_claim_value_files(claim, ledger, repo_root):
            norm = _norm_vf(vf) if _norm_vf is not None else vf
            if vf not in effective_value_files and (norm is None or norm not in seen_vf_norm):
                effective_value_files.append(vf)
                if norm:
                    seen_vf_norm.add(norm)
    value_file_hashes: dict[str, str | None] = {}
    value_file_hashes_norm: dict[str, str | None] = {}
    for vf in sorted(set(effective_value_files)):
        vp = _resolve_or_unsafe(vf, repo_root, missing)
        if vp is None:
            vf_digest: str | None = None
        elif vp.is_file():
            vf_digest = _hash_or_unreadable(vp, vf, file_cache, missing)
        else:
            vf_digest = None
            missing.append(f"value_file:{vf}")
        value_file_hashes[vf] = vf_digest
        norm_key = (_norm_vf(vf) if _norm_vf is not None else vf) or vf
        value_file_hashes_norm[norm_key] = vf_digest
    if value_file_hashes_out is not None:
        value_file_hashes_out[claim.id] = value_file_hashes_norm

    asset_snapshot: dict[str, dict[str, Any]] = {}
    for aid in sorted(set(claim.data_assets)):
        a = ledger.data_assets[aid]
        path_hash = None
        if a.path:
            ap = _resolve_or_unsafe(a.path, repo_root, missing)
            if ap is None:
                pass
            elif ap.is_file():
                path_hash = _hash_or_unreadable(ap, a.path, file_cache, missing)
            else:
                missing.append(f"data_asset:{aid}:{a.path}")
        asset_snapshot[aid] = {
            "status": a.status,
            "caveat": a.caveat,
            "path": a.path,
            "column": a.column,
            "description": a.description,
            "path_hash": path_hash,
        }

    up_ev = upstream_evidence_hashes if upstream_evidence_hashes is not None else upstream_hashes
    evidence_payload: dict[str, Any] = {
        "id": claim.id,
        "declared_state": claim.declared_state,
        "prose_hash": prose_hash,
        "scripts": script_hashes,
        "tables": table_hashes,
        "data_assets": asset_snapshot,
        # Hash assumption text/kind, NOT accepted_by/accepted_at/accepted_digest, so
        # human sign-off on the reviewed wording promotes open -> contingent without
        # redundant re-review, while editing text/kind invalidates BOTH hash and sign-off.
        "assumptions": [{"id": a.id, "text": a.text, "kind": a.kind} for a in claim.assumptions],
        "upstream_evidence": {
            up: up_ev.get(up) for up in sorted(set(claim.depends_on_claims))
        },
    }
    # Omit `"checks"`, `"check_configs"`, and `"value_files"` when empty so existing
    # ledgers without them keep byte-identical evidence_hash and cleared_hash values.
    if check_hashes:
        evidence_payload["checks"] = check_hashes
        check_cfg_hashes = (
            claim_check_runner.collect_pytest_config_hashes(claim, repo_root, file_cache=file_cache)
            if hasattr(claim_check_runner, "collect_pytest_config_hashes")
            else {}
        )
        if check_cfg_hashes:
            evidence_payload["check_configs"] = check_cfg_hashes
    if value_file_hashes:
        evidence_payload["value_files"] = value_file_hashes
    evidence_hash = _sha256_text(_canonical_json(evidence_payload))
    if non_prose_hashes_out is not None:
        up_np = upstream_non_prose_hashes if upstream_non_prose_hashes is not None else {}
        non_prose_payload = {
            k: v for k, v in evidence_payload.items() if k not in ("prose_hash", "upstream_evidence")
        }
        if embedded_tables_hash is not None:
            non_prose_payload["embedded_tables_hash"] = embedded_tables_hash
        non_prose_payload["upstream_non_prose"] = {
            up: up_np.get(up) for up in sorted(set(claim.depends_on_claims))
        }
        non_prose_hashes_out[claim.id] = _sha256_text(_canonical_json(non_prose_payload))
    full_payload = {
        "evidence_hash": evidence_hash,
        "upstream": {
            up: {"state": upstream_states.get(up), "hash": upstream_hashes.get(up)}
            for up in sorted(set(claim.depends_on_claims))
        },
    }
    return _sha256_text(_canonical_json(full_payload)), evidence_hash, missing, anchor_method


@dataclass
class ClaimEvaluation:
    claim_id: str
    title: str
    declared_state: str
    effective_state: str
    current_hash: str
    evidence_hash: str
    cleared_hash: str | None
    hash_synced: bool
    descendant_count: int
    anchor_method: str | None
    reasons: list[str] = field(default_factory=list)
    open_blockers: list[str] = field(default_factory=list)
    hygiene_items: list[str] = field(default_factory=list)
    own_assumptions: list[dict[str, Any]] = field(default_factory=list)
    inherited_assumptions: list[dict[str, Any]] = field(default_factory=list)
    flagged_assets: list[str] = field(default_factory=list)
    check_status: str = "not_applicable"
    provenance_status: str = "not_applicable"
    non_prose_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "title": self.title,
            "declared_state": self.declared_state,
            "effective_state": self.effective_state,
            "current_hash": self.current_hash,
            "evidence_hash": self.evidence_hash,
            "cleared_hash": self.cleared_hash,
            "hash_synced": self.hash_synced,
            "descendant_count": self.descendant_count,
            "anchor_method": self.anchor_method,
            "reasons": self.reasons,
            "open_blockers": self.open_blockers,
            "hygiene_items": self.hygiene_items,
            "own_assumptions": self.own_assumptions,
            "inherited_assumptions": self.inherited_assumptions,
            "flagged_assets": self.flagged_assets,
            "check_status": self.check_status,
            "provenance_status": self.provenance_status,
        }


@dataclass
class EvaluationResult:
    analysis: str
    graph_hash: str
    full_snapshot_hash: str
    topo_order: list[str]
    claims: dict[str, ClaimEvaluation]
    coverage_warnings: list[dict[str, Any]] = field(default_factory=list)
    hygiene_todos: list[dict[str, Any]] = field(default_factory=list)
    unmapped_findings: list[dict[str, Any]] = field(default_factory=list)
    unwaived_hygiene_majors: list[dict[str, Any]] = field(default_factory=list)
    dependency_warnings: list[dict[str, Any]] = field(default_factory=list)
    lineage_warnings: list[dict[str, Any]] = field(default_factory=list)
    check_warnings: list[dict[str, Any]] = field(default_factory=list)
    provenance_contradictions: list[dict[str, Any]] = field(default_factory=list)
    provenance_warnings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        counts: dict[str, int] = defaultdict(int)
        for ev in self.claims.values():
            counts[ev.effective_state] += 1
        return {
            "analysis": self.analysis,
            "graph_hash": self.graph_hash,
            "full_snapshot_hash": self.full_snapshot_hash,
            "state_counts": dict(counts),
            "topo_order": self.topo_order,
            "claims": {cid: self.claims[cid].to_dict() for cid in self.topo_order},
            "coverage_warnings": self.coverage_warnings,
            "hygiene_todos": self.hygiene_todos,
            "unmapped_findings": self.unmapped_findings,
            "unwaived_hygiene_majors": self.unwaived_hygiene_majors,
            "dependency_warnings": self.dependency_warnings,
            "lineage_warnings": self.lineage_warnings,
            "check_warnings": self.check_warnings,
            "provenance_contradictions": self.provenance_contradictions,
            "provenance_warnings": self.provenance_warnings,
        }


_CHECK_BLOCKING_PREFIXES = (
    "check_failed:",
    "check_mutated_artifacts:",
    "check_receipt_missing:",
    "check_receipt_stale:",
    "check_receipt_invalid:",
)
_PROVENANCE_BLOCKING_PREFIXES = (
    "provenance_contradiction:",
    "provenance_unverified:",
)

# Reasons that make a claim itself a known-bad premise for everything downstream.
_OWN_BAD_PREMISE_PREFIXES = (
    "missing:",
    "flagged_data_asset:",
    "open_blocker:",
    "stale_contingent_finding:",
    "unwaived_epistemic_hygiene:",
    "check_failed:",
    "check_mutated_artifacts:",
    "provenance_contradiction:",
)


# ---------------------------------------------------------------------------
# Non-blocking missing-edge floor: Python AST local imports + observed lineage
# ---------------------------------------------------------------------------


def _normalize_repo_rel_posix(raw: str) -> str | None:
    """Normalize a repo-relative POSIX path, returning None if absolute, empty, or escaping."""
    if not raw or "\x00" in raw or "<v>" in raw or "://" in raw:
        return None
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _is_ignored_lineage_path(rel_posix: str) -> bool:
    return any(rel_posix.startswith(prefix) for prefix in _LINEAGE_IGNORED_PREFIXES)


def _is_existing_contained_regular_file(rel_posix: str, repo_root: Path) -> Path | None:
    """Return resolved Path iff `rel_posix` is a contained non-symlink regular file."""
    try:
        target = _resolve_contained_path(rel_posix, repo_root)
    except (UnsafePathError, ClaimLedgerError):
        return None
    try:
        st = os.stat(target, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return target


def _transitive_claim_coverage(
    claim: Claim, ledger: ClaimLedger
) -> tuple[set[str], set[str]]:
    """Return `(covered_code, covered_all)` repo-relative POSIX paths across `claim` and ancestors."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim.id]
    code_paths: set[str] = set()
    all_paths: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        for raw in (*cur.scripts, *cur.checks):
            norm = _normalize_repo_rel_posix(raw)
            if norm:
                code_paths.add(norm)
                all_paths.add(norm)
        for raw in cur.tables:
            norm = _normalize_repo_rel_posix(raw)
            if norm:
                all_paths.add(norm)
        if cur.report:
            norm = _normalize_repo_rel_posix(cur.report)
            if norm:
                all_paths.add(norm)
        for aid in cur.data_assets:
            asset = ledger.data_assets.get(aid)
            if asset and asset.path:
                norm = _normalize_repo_rel_posix(asset.path)
                if norm:
                    all_paths.add(norm)
        stack.extend(cur.depends_on_claims)
    return code_paths, all_paths


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id == "typing"
    ):
        return True
    return False


def _collect_binding_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_binding_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_binding_names(target.value, out)


def _extract_python_imports(
    script_abs: Path,
    *,
    ast_cache: dict[Path, list[tuple[int, str | None, list[str], bool]]],
) -> list[tuple[int, str | None, list[str], bool]]:
    """Parse `script_abs` with `ast` (iteratively) and return `(level, module, names, is_dynamic)` tuples."""
    if script_abs in ast_cache:
        return ast_cache[script_abs]
    try:
        source = _read_regular_utf8(script_abs, "python script")
        tree = ast.parse(source, filename=str(script_abs))
    except (ClaimLedgerError, SyntaxError, ValueError, OSError, RecursionError):
        ast_cache[script_abs] = []
        return []

    imports: list[tuple[int, str | None, list[str], bool]] = []
    importlib_aliases: set[str] = set()
    import_module_aliases: set[str] = set()
    rebound_names: set[str] = set()
    dynamic_calls: list[ast.Call] = []

    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in reversed(node.orelse):
                stack.append(stmt)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((0, alias.name, [], False))
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
            continue
        if isinstance(node, ast.ImportFrom):
            names = [a.name for a in node.names if a.name != "*"]
            imports.append((node.level, node.module, names, False))
            if node.level == 0 and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or "import_module")
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rebound_names.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                    *([node.args.vararg] if node.args.vararg else []),
                    *([node.args.kwarg] if node.args.kwarg else []),
                ):
                    rebound_names.add(arg.arg)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect_binding_names(tgt, rebound_names)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            _collect_binding_names(node.target, rebound_names)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_binding_names(node.target, rebound_names)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _collect_binding_names(item.optional_vars, rebound_names)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                rebound_names.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            _collect_binding_names(node.target, rebound_names)
        elif isinstance(node, ast.Call):
            dynamic_calls.append(node)
        children = list(ast.iter_child_nodes(node))
        for child in reversed(children):
            stack.append(child)

    valid_importlib = importlib_aliases - rebound_names
    valid_import_module = import_module_aliases - rebound_names
    for call in dynamic_calls:
        is_target = False
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "import_module"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in valid_importlib
        ):
            is_target = True
        elif isinstance(call.func, ast.Name) and call.func.id in valid_import_module:
            is_target = True
        if not is_target:
            continue
        if len(call.args) > 2:
            continue
        kw_map: dict[str, ast.expr] = {}
        bad_kw = False
        for kw in call.keywords:
            if kw.arg not in ("name", "package") or kw.arg in kw_map:
                bad_kw = True
                break
            kw_map[kw.arg] = kw.value
        if bad_kw:
            continue
        name_node = call.args[0] if len(call.args) >= 1 else kw_map.get("name")
        pkg_node = call.args[1] if len(call.args) >= 2 else kw_map.get("package")
        if name_node is None or not (
            isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)
        ):
            continue
        raw_mod = name_node.value.strip()
        if not raw_mod:
            continue
        if not raw_mod.startswith("."):
            imports.append((0, raw_mod, [], True))
            continue
        dots = len(raw_mod) - len(raw_mod.lstrip("."))
        rem = raw_mod[dots:]
        if isinstance(pkg_node, ast.Name) and pkg_node.id == "__package__":
            imports.append((dots, rem or None, [], True))
        elif isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) and pkg_node.value.strip():
            pkg_parts = pkg_node.value.strip().split(".")
            climb = dots - 1
            if climb < len(pkg_parts):
                base_parts = pkg_parts[: len(pkg_parts) - climb] if climb > 0 else pkg_parts
                full_mod = ".".join((*base_parts, *(rem.split(".") if rem else ())))
                if full_mod:
                    imports.append((0, full_mod, [], True))

    ast_cache[script_abs] = imports
    return imports


def _is_nonempty_init_file(init_abs: Path, init_cache: dict[Path, bool]) -> bool:
    """Return True if `__init__.py` contains statements beyond an optional module docstring."""
    if init_abs in init_cache:
        return init_cache[init_abs]
    try:
        source = _read_regular_utf8(init_abs, "package init")
        if not source.strip():
            init_cache[init_abs] = False
            return False
        tree = ast.parse(source, filename=str(init_abs))
    except (ClaimLedgerError, SyntaxError, ValueError, OSError, RecursionError):
        init_cache[init_abs] = False
        return False
    body = list(tree.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    res = len(body) > 0
    init_cache[init_abs] = res
    return res


def _resolve_module_files_under_root(
    search_root: Path,
    mod_name: str,
    repo_root: Path,
    init_cache: dict[Path, bool],
) -> list[str]:
    """Resolve dotted `mod_name` under `search_root` to contained repo-relative `.py` paths.

    Returns the resolved module file (or nonempty `__init__.py`) plus any nonempty
    ancestor package `__init__.py` initializers that Python executes when loading it.
    """
    parts = mod_name.split(".")
    if not parts or any(not p or p in (".", "..") or "/" in p or "\\" in p for p in parts):
        return []
    try:
        base_rel = search_root.relative_to(repo_root)
    except ValueError:
        return []

    target_norm: str | None = None
    py_rel = (base_rel / Path(*parts[:-1]) / f"{parts[-1]}.py").as_posix()
    py_norm = _normalize_repo_rel_posix(py_rel)
    if py_norm and _is_existing_contained_regular_file(py_norm, repo_root) is not None:
        target_norm = py_norm
    else:
        init_rel = (base_rel / Path(*parts) / "__init__.py").as_posix()
        init_norm = _normalize_repo_rel_posix(init_rel)
        if init_norm:
            init_abs = _is_existing_contained_regular_file(init_norm, repo_root)
            if init_abs is not None and _is_nonempty_init_file(init_abs, init_cache):
                target_norm = init_norm
    if target_norm is None:
        return []

    resolved_files: list[str] = [target_norm]
    for depth in range(1, len(parts)):
        anc_rel = (base_rel / Path(*parts[:depth]) / "__init__.py").as_posix()
        anc_norm = _normalize_repo_rel_posix(anc_rel)
        if anc_norm and anc_norm not in resolved_files:
            anc_abs = _is_existing_contained_regular_file(anc_norm, repo_root)
            if anc_abs is not None and _is_nonempty_init_file(anc_abs, init_cache):
                resolved_files.append(anc_norm)
    return resolved_files


def _python_search_roots(
    script_abs: Path,
    repo_root: Path,
    extra_dirs: list[Path],
) -> list[Path]:
    """Build deterministic, contained search roots for local Python module lookup."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def _add(d: Path) -> None:
        if d in seen:
            return
        try:
            d.relative_to(repo_root)
        except ValueError:
            return
        if d.is_symlink() or not d.is_dir():
            return
        seen.add(d)
        roots.append(d)

    cur = script_abs.parent
    _add(cur)
    # Climb package directories while `__init__.py` exists, adding the enclosing parent.
    while cur != repo_root:
        init_file = cur / "__init__.py"
        if init_file.is_symlink() or not init_file.is_file():
            break
        parent = cur.parent
        _add(parent)
        cur = parent
    for d in extra_dirs:
        _add(d)
    _add(repo_root)
    src_dir = repo_root / "src"
    if not src_dir.is_symlink() and src_dir.is_dir():
        _add(src_dir)
    return roots


def _scan_python_local_imports(
    ledger: ClaimLedger,
    repo_root: Path,
    order: list[str],
) -> list[dict[str, Any]]:
    """Warn when a claim's declared `.py` scripts/checks import undeclared in-repo `.py` modules."""
    cmap = ledger.claim_map()
    ast_cache: dict[Path, list[tuple[int, str | None, list[str], bool]]] = {}
    init_cache: dict[Path, bool] = {}
    stdlib_names: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", frozenset()))
    warnings: list[dict[str, Any]] = []
    warnings_by_edge: dict[tuple[str, str], dict[str, Any]] = {}

    def _record_import_warning(cid: str, source_rel: str, target_rel: str, mod_name: str) -> None:
        key = (cid, target_rel)
        existing = warnings_by_edge.get(key)
        if existing is not None:
            if source_rel not in existing["sources"]:
                existing["sources"].append(source_rel)
                existing["message"] = (
                    f"{', '.join(existing['sources'])} import local module {target_rel} ({existing['module']}), "
                    f"which is not in {cid} depends_on.scripts"
                )
            return
        entry = {
            "claim_id": cid,
            "kind": "undeclared_local_import",
            "source": source_rel,
            "sources": [source_rel],
            "target": target_rel,
            "module": mod_name,
            "message": (
                f"{source_rel} imports local module {target_rel} ({mod_name}), "
                f"which is not in {cid} depends_on.scripts"
            ),
        }
        warnings_by_edge[key] = entry
        warnings.append(entry)

    for cid in order:
        claim = cmap[cid]
        covered_code, _ = _transitive_claim_coverage(claim, ledger)
        script_parent_dirs: list[Path] = []
        for s in claim.scripts:
            sn = _normalize_repo_rel_posix(s)
            if sn:
                sp = _is_existing_contained_regular_file(sn, repo_root)
                if sp is not None and sp.parent not in script_parent_dirs:
                    script_parent_dirs.append(sp.parent)

        code_entries: list[tuple[str, bool]] = [
            *((s, False) for s in sorted(set(claim.scripts))),
            *((chk, True) for chk in sorted(set(claim.checks))),
        ]
        for raw_rel, is_check in code_entries:
            norm_rel = _normalize_repo_rel_posix(raw_rel)
            if not norm_rel or not norm_rel.endswith(".py"):
                continue
            script_abs = _is_existing_contained_regular_file(norm_rel, repo_root)
            if script_abs is None:
                continue
            imports = _extract_python_imports(script_abs, ast_cache=ast_cache)
            if not imports:
                continue
            search_roots = _python_search_roots(
                script_abs,
                repo_root,
                script_parent_dirs if is_check else [],
            )

            for level, module, names, _is_dyn in imports:
                candidates: list[tuple[str, list[Path]]] = []
                if level > 0:
                    base = script_abs.parent
                    ok = True
                    for _ in range(level - 1):
                        if base == repo_root or base.parent == base:
                            ok = False
                            break
                        base = base.parent
                    if not ok:
                        continue
                    try:
                        base.relative_to(repo_root)
                    except ValueError:
                        continue
                    # Relative imports execute enclosing package `__init__.py` initializers
                    # from the script's package up through its enclosing package chain.
                    pkg_cur = script_abs.parent
                    while pkg_cur != repo_root:
                        try:
                            pkg_rel = (pkg_cur.relative_to(repo_root) / "__init__.py").as_posix()
                        except ValueError:
                            break
                        pkg_norm = _normalize_repo_rel_posix(pkg_rel)
                        pkg_init = (
                            _is_existing_contained_regular_file(pkg_norm, repo_root)
                            if pkg_norm
                            else None
                        )
                        if pkg_init is None:
                            break
                        if (
                            pkg_norm
                            and pkg_norm != norm_rel
                            and pkg_norm not in covered_code
                            and not _is_ignored_lineage_path(pkg_norm)
                            and _is_nonempty_init_file(pkg_init, init_cache)
                        ):
                            _record_import_warning(
                                cid, norm_rel, pkg_norm, f"{'.' * level}{module or ''}"
                            )
                        pkg_cur = pkg_cur.parent
                    if module:
                        for name in names:
                            candidates.append((f"{module}.{name}", [base]))
                        candidates.append((module, [base]))
                    else:
                        for name in names:
                            candidates.append((name, [base]))
                else:
                    if not module:
                        continue
                    top = module.split(".", 1)[0]
                    if top in stdlib_names:
                        continue
                    # For `from pkg import a, b`, resolve submodules `pkg.a`, `pkg.b` first;
                    # only also check `pkg` (`pkg/__init__.py`) if at least one name did not
                    # resolve as a submodule (or for bare `import pkg` / `from pkg import *`).
                    has_unresolved_name = not names
                    if names:
                        for name in names:
                            sub_mod = f"{module}.{name}"
                            matched_sub = False
                            for sroot in search_roots:
                                found_list = _resolve_module_files_under_root(
                                    sroot, sub_mod, repo_root, init_cache
                                )
                                if found_list:
                                    matched_sub = True
                                    for found in found_list:
                                        if found != norm_rel and found not in covered_code and not _is_ignored_lineage_path(found):
                                            _record_import_warning(cid, norm_rel, found, sub_mod)
                                    break
                            if not matched_sub:
                                has_unresolved_name = True
                    if has_unresolved_name:
                        candidates.append((module, search_roots))

                for mod_name, sroots in candidates:
                    resolved_list: list[str] = []
                    for sroot in sroots:
                        resolved_list = _resolve_module_files_under_root(
                            sroot, mod_name, repo_root, init_cache
                        )
                        if resolved_list:
                            break
                    for resolved in resolved_list:
                        if resolved == norm_rel or resolved in covered_code:
                            continue
                        if _is_ignored_lineage_path(resolved):
                            continue
                        _record_import_warning(cid, norm_rel, resolved, mod_name)
    return warnings


def _frame_lineage_path(
    raw: Any,
    rel: Any,
    manifest_root: str | None,
    repo_root: Path,
) -> str | None:
    """Convert a lineage manifest path into a normalized repo-relative POSIX path, or None."""
    if isinstance(rel, str) and rel:
        norm = _normalize_repo_rel_posix(rel)
        if norm:
            return norm
    if not isinstance(raw, str) or not raw or "<v>" in raw or "://" in raw or "\x00" in raw:
        return None
    if not os.path.isabs(raw):
        return _normalize_repo_rel_posix(raw)
    lexical = os.path.normpath(raw)
    bases: list[str] = []
    for candidate in (manifest_root, str(repo_root)):
        if not isinstance(candidate, str) or not candidate or "\x00" in candidate:
            continue
        bases.append(os.path.normpath(candidate))
        try:
            bases.append(os.path.realpath(candidate))
        except (OSError, ValueError):
            pass
    for base in bases:
        prefix = base.rstrip(os.sep) + os.sep
        if lexical.startswith(prefix):
            rel_str = lexical[len(prefix):]
            norm = _normalize_repo_rel_posix(rel_str)
            if norm:
                return norm
    return None


def _scan_observed_lineage(
    ledger: ClaimLedger,
    repo_root: Path,
    order: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Cross-check `.living/log/data-lineage/*.json` against `depends_on` and surface provenance gaps."""
    lineage_parts = (".living", "log", "data-lineage")
    cur_dir = repo_root
    for part in lineage_parts:
        cur_dir = cur_dir / part
        if cur_dir.is_symlink():
            return [], [{
                "manifest": ".living/log/data-lineage",
                "kind": "unsafe_lineage_dir",
                "message": f"{cur_dir.relative_to(repo_root).as_posix()} is a symlink; observed lineage could not be verified",
            }]
        if not cur_dir.exists():
            return [], []
        if not cur_dir.is_dir():
            return [], [{
                "manifest": ".living/log/data-lineage",
                "kind": "unsafe_lineage_dir",
                "message": f"{cur_dir.relative_to(repo_root).as_posix()} is not a directory; observed lineage could not be verified",
            }]
    lineage_dir = cur_dir

    cmap = ledger.claim_map()
    coverage_by_claim: dict[str, tuple[set[str], set[str]]] = {
        cid: _transitive_claim_coverage(cmap[cid], ledger) for cid in order
    }
    claims_by_table: dict[str, list[str]] = defaultdict(list)
    claims_by_code: dict[str, list[str]] = defaultdict(list)
    for cid in order:
        c = cmap[cid]
        for t in c.tables:
            tn = _normalize_repo_rel_posix(t)
            if tn and cid not in claims_by_table[tn]:
                claims_by_table[tn].append(cid)
        for s in (*c.scripts, *c.checks):
            sn = _normalize_repo_rel_posix(s)
            if sn and cid not in claims_by_code[sn]:
                claims_by_code[sn].append(cid)

    dep_warnings: list[dict[str, Any]] = []
    lineage_warnings: list[dict[str, Any]] = []
    seen_dep: set[tuple[str, str, str, str]] = set()
    pending_observed_inputs: dict[tuple[str, str, str], str] = {}

    try:
        entries = sorted(lineage_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return [], [{
            "manifest": ".living/log/data-lineage",
            "kind": "unreadable_lineage_dir",
            "message": f"could not list .living/log/data-lineage: {exc}",
        }]

    def _obs_call_key(rec: dict[str, Any]) -> tuple[str, str] | None:
        oid = rec.get("observation_id")
        if not isinstance(oid, str) or not oid:
            return None
        sess = rec.get("observation_session") or rec.get("host_session_id")
        return (sess if isinstance(sess, str) else "", oid)

    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".json"):
            continue
        manifest_rel = f".living/log/data-lineage/{entry.name}"
        if entry.is_symlink():
            lineage_warnings.append({
                "manifest": manifest_rel,
                "kind": "unsafe_manifest",
                "message": f"{manifest_rel} is a symlink and was skipped",
            })
            continue
        try:
            raw_text = _read_regular_utf8(entry, "lineage manifest")
            doc = json.loads(raw_text)
        except (ClaimLedgerError, ValueError, OSError, RecursionError) as exc:
            lineage_warnings.append({
                "manifest": manifest_rel,
                "kind": "unreadable_manifest",
                "message": f"{manifest_rel} could not be parsed: {exc}",
            })
            continue
        if not isinstance(doc, dict):
            lineage_warnings.append({
                "manifest": manifest_rel,
                "kind": "invalid_manifest",
                "message": f"{manifest_rel} root is not a JSON object",
            })
            continue

        malformed_fields: list[str] = []
        raw_root = doc.get("repo_root")
        if raw_root is None:
            manifest_root: str | None = None
        elif isinstance(raw_root, str) and "\x00" not in raw_root:
            manifest_root = raw_root
        else:
            manifest_root = None
            malformed_fields.append("repo_root")
        session_id = doc.get("session_id") if isinstance(doc.get("session_id"), str) else entry.stem

        raw_obs = doc.get("observations")
        obs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        obs_by_id: dict[str, dict[str, Any]] = {}
        if raw_obs is None:
            pass
        elif isinstance(raw_obs, list):
            for idx, obs in enumerate(raw_obs):
                if not isinstance(obs, dict):
                    malformed_fields.append(f"observations[{idx}]")
                    continue
                oid = obs.get("observation_id")
                if isinstance(oid, str) and oid:
                    ok = _obs_call_key(obs)
                    if ok is not None:
                        obs_by_key[ok] = obs
                    obs_by_id[oid] = obs
                changes = obs.get("changes")
                if changes is not None and not isinstance(changes, dict):
                    malformed_fields.append(f"observations[{idx}].changes")
                elif isinstance(changes, dict):
                    for ch_kind in ("created", "modified"):
                        ch_val = changes.get(ch_kind)
                        if ch_val is not None and not isinstance(ch_val, list):
                            malformed_fields.append(f"observations[{idx}].changes.{ch_kind}")
        else:
            malformed_fields.append("observations")

        raw_actions = doc.get("actions")
        actions_list: list[dict[str, Any]] = []
        if raw_actions is None:
            pass
        elif isinstance(raw_actions, list):
            for idx, act in enumerate(raw_actions):
                if isinstance(act, dict):
                    actions_list.append(act)
                else:
                    malformed_fields.append(f"actions[{idx}]")
        else:
            malformed_fields.append("actions")

        # Count how many actions share each observation call so call-wide filesystem
        # changes are never misattributed across every script in a multi-script shell call.
        actions_per_obs: Counter[tuple[str, str]] = Counter()
        observed_output_claimants: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        for act in actions_list:
            okey = _obs_call_key(act)
            if okey is not None:
                actions_per_obs[okey] += 1
            s_rel = _frame_lineage_path(act.get("script"), None, manifest_root, repo_root)
            raw_outs = act.get("outputs")
            if okey is not None and s_rel and isinstance(raw_outs, list):
                for rec in raw_outs:
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("observed_change") in ("created", "modified"):
                        o_rel = _frame_lineage_path(
                            rec.get("path"), rec.get("rel_path"), manifest_root, repo_root
                        )
                        if o_rel:
                            observed_output_claimants[okey][o_rel].add(s_rel)

        unavailable_obs = 0
        for idx, action in enumerate(actions_list):
            if action.get("observation_status") == "unavailable":
                unavailable_obs += 1
            raw_inputs = action.get("inputs")
            if raw_inputs is not None and not isinstance(raw_inputs, list):
                malformed_fields.append(f"actions[{idx}].inputs")
                raw_inputs = []
            raw_outputs = action.get("outputs")
            if raw_outputs is not None and not isinstance(raw_outputs, list):
                malformed_fields.append(f"actions[{idx}].outputs")
                raw_outputs = []

            script_rel = _frame_lineage_path(
                action.get("script"), None, manifest_root, repo_root
            )
            if (
                not script_rel
                or _is_ignored_lineage_path(script_rel)
                or _is_existing_contained_regular_file(script_rel, repo_root) is None
            ):
                continue

            exit_code = action.get("bash_exit")
            failed = (
                action.get("tool_outcome") == "failure"
                or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
            )

            if not failed:
                okey = _obs_call_key(action)
                obs_obj = None
                if okey is not None:
                    obs_obj = obs_by_key.get(okey) or obs_by_id.get(okey[1])
                single_action_obs = okey is not None and actions_per_obs[okey] == 1
                obs_status = obs_obj.get("status") if isinstance(obs_obj, dict) else None
                act_obs_status = action.get("observation_status")
                isolated_obs = (
                    obs_status not in ("overlap", "background", "unavailable")
                    and act_obs_status not in ("overlap", "background", "unavailable")
                )

                observed_outputs: set[str] = set()
                inferred_outputs: set[str] = set()
                for rec in raw_outputs or []:
                    if not isinstance(rec, dict):
                        continue
                    out_rel = _frame_lineage_path(
                        rec.get("path"), rec.get("rel_path"), manifest_root, repo_root
                    )
                    if not out_rel or _is_ignored_lineage_path(out_rel):
                        continue
                    obs_ch = rec.get("observed_change")
                    if obs_ch in ("created", "modified"):
                        # Only an isolated single-script call proves this script wrote the file;
                        # multi-script calls, overlaps, and background runs stay inferred.
                        if isolated_obs and (okey is None or single_action_obs):
                            observed_outputs.add(out_rel)
                        else:
                            inferred_outputs.add(out_rel)
                    elif obs_ch is None:
                        # Unobserved v1/fallback or unavailable observation: report honestly as inferred.
                        if (
                            action.get("observation_id") is None
                            or act_obs_status == "unavailable"
                            or obs_status == "unavailable"
                        ):
                            inferred_outputs.add(out_rel)

                inferred_outputs -= observed_outputs
                for out_rel in sorted(observed_outputs):
                    for cid in claims_by_table.get(out_rel, ()):
                        covered_code, _ = coverage_by_claim[cid]
                        if script_rel not in covered_code:
                            key = (cid, "lineage_undeclared_producer", out_rel, script_rel)
                            if key not in seen_dep:
                                seen_dep.add(key)
                                dep_warnings.append({
                                    "claim_id": cid,
                                    "kind": "lineage_undeclared_producer",
                                    "evidence": "observed",
                                    "source": out_rel,
                                    "target": script_rel,
                                    "manifest": manifest_rel,
                                    "message": (
                                        f"observed lineage ({manifest_rel}) shows {script_rel} wrote "
                                        f"{out_rel}, but {script_rel} is not in {cid} depends_on.scripts"
                                    ),
                                })
                for out_rel in sorted(inferred_outputs):
                    for cid in claims_by_table.get(out_rel, ()):
                        covered_code, _ = coverage_by_claim[cid]
                        if script_rel not in covered_code:
                            key = (cid, "lineage_inferred_producer", out_rel, script_rel)
                            if key not in seen_dep:
                                seen_dep.add(key)
                                dep_warnings.append({
                                    "claim_id": cid,
                                    "kind": "lineage_inferred_producer",
                                    "evidence": "inferred",
                                    "source": out_rel,
                                    "target": script_rel,
                                    "manifest": manifest_rel,
                                    "message": (
                                        f"inferred lineage ({manifest_rel}) links {script_rel} to "
                                        f"output {out_rel} (unverified by filesystem observation), "
                                        f"and {script_rel} is not in {cid} depends_on.scripts"
                                    ),
                                })

            target_claims = claims_by_code.get(script_rel, ())
            if target_claims:
                for rec in raw_inputs or []:
                    if not isinstance(rec, dict):
                        continue
                    in_rel = _frame_lineage_path(
                        rec.get("path"), rec.get("rel_path"), manifest_root, repo_root
                    )
                    if (
                        not in_rel
                        or in_rel == script_rel
                        or _is_ignored_lineage_path(in_rel)
                        or _is_existing_contained_regular_file(in_rel, repo_root) is None
                    ):
                        continue
                    for cid in target_claims:
                        _, covered_all = coverage_by_claim[cid]
                        if in_rel not in covered_all:
                            pending_observed_inputs.setdefault((cid, script_rel, in_rel), manifest_rel)

        raw_data_cmds = doc.get("data_commands")
        if raw_data_cmds is not None:
            if isinstance(raw_data_cmds, list):
                for idx, dcmd in enumerate(raw_data_cmds):
                    if not isinstance(dcmd, dict):
                        malformed_fields.append(f"data_commands[{idx}]")
                        continue
                    if dcmd.get("observation_status") == "unavailable":
                        unavailable_obs += 1
            else:
                malformed_fields.append("data_commands")

        raw_skipped = doc.get("skipped")
        if raw_skipped is not None and not isinstance(raw_skipped, list):
            malformed_fields.append("skipped")
            skipped_list: list[Any] = []
        else:
            skipped_list = raw_skipped or []

        raw_summary = doc.get("summary")
        if raw_summary is not None and not isinstance(raw_summary, dict):
            malformed_fields.append("summary")
            summary: dict[str, Any] = {}
        else:
            summary = raw_summary or {}
            if summary.get("observations_missing") is not None and not isinstance(
                summary.get("observations_missing"), list
            ):
                malformed_fields.append("summary.observations_missing")
            if summary.get("unresolved_calls") is not None and not isinstance(
                summary.get("unresolved_calls"), list
            ):
                malformed_fields.append("summary.unresolved_calls")
            if summary.get("skipped_count") is not None and (
                not isinstance(summary.get("skipped_count"), int)
                or isinstance(summary.get("skipped_count"), bool)
            ):
                malformed_fields.append("summary.skipped_count")

        if malformed_fields:
            lineage_warnings.append({
                "manifest": manifest_rel,
                "session_id": session_id,
                "kind": "invalid_manifest",
                "malformed_fields": sorted(set(malformed_fields)),
                "message": (
                    f"{manifest_rel} has malformed field(s): "
                    + ", ".join(sorted(set(malformed_fields)))
                ),
            })

        skipped_count = len(skipped_list)
        if not skipped_count and isinstance(summary.get("skipped_count"), int) and not isinstance(summary.get("skipped_count"), bool):
            skipped_count = summary["skipped_count"]
        skip_reasons = sorted({
            str(s.get("skip_reason") or "unknown")
            for s in skipped_list
            if isinstance(s, dict)
        })
        obs_missing = (
            len(summary["observations_missing"])
            if isinstance(summary.get("observations_missing"), list)
            else 0
        )
        unresolved_calls = (
            len(summary["unresolved_calls"])
            if isinstance(summary.get("unresolved_calls"), list)
            else 0
        )
        if skipped_count or unavailable_obs or obs_missing or unresolved_calls:
            parts: list[str] = []
            if skipped_count:
                reason_tag = f" ({', '.join(skip_reasons)})" if skip_reasons else ""
                parts.append(f"{skipped_count} skipped command(s){reason_tag}")
            if unavailable_obs:
                parts.append(f"{unavailable_obs} unavailable observation(s)")
            if obs_missing:
                parts.append(f"{obs_missing} missing observation(s)")
            if unresolved_calls:
                parts.append(f"{unresolved_calls} unresolved call(s)")
            lineage_warnings.append({
                "manifest": manifest_rel,
                "session_id": session_id,
                "kind": "lineage_gap",
                "skipped_count": skipped_count,
                "skip_reasons": skip_reasons,
                "unavailable_observations": unavailable_obs,
                "observations_missing": obs_missing,
                "unresolved_calls": unresolved_calls,
                "message": f"{manifest_rel}: " + "; ".join(parts),
            })

    # Collapse >=3 unique undeclared sibling inputs under one non-root directory per
    # (claim_id, script_rel) into one bounded summary warning (mirroring claim_declared_dag).
    grouped_obs: dict[tuple[str, str, str], list[tuple[str, str]]] = defaultdict(list)
    for (cid, script_rel, in_rel), first_manifest in sorted(pending_observed_inputs.items()):
        parent_dir = posixpath.dirname(in_rel)
        grouped_obs[(cid, script_rel, parent_dir)].append((in_rel, first_manifest))

    group_min = claim_declared_dag.MULTI_FILE_INPUT_GROUP_MIN
    sample_lim = claim_declared_dag.MULTI_FILE_INPUT_SAMPLE_LIMIT
    for (cid, script_rel, parent_dir), items in sorted(grouped_obs.items()):
        if parent_dir and len(items) >= group_min:
            manifests_in_group = sorted({m for _, m in items})
            first_manifest = manifests_in_group[0]
            sample_paths = [p for p, _ in items[:sample_lim]]
            sample_sources = [{"path": p, "manifest": m} for p, m in items[:sample_lim]]
            sample_names = [posixpath.basename(p) for p in sample_paths]
            ellipsis = ", ..." if len(items) > sample_lim else ""
            manifest_desc = (
                first_manifest
                if len(manifests_in_group) == 1
                else f"{len(manifests_in_group)} manifests, e.g., {first_manifest}"
            )
            dep_warnings.append({
                "claim_id": cid,
                "kind": "lineage_undeclared_input",
                "evidence": "inferred",
                "source": script_rel,
                "target": f"{parent_dir}/",
                "manifest": first_manifest,
                "manifests": manifests_in_group,
                "grouped": True,
                "directory": parent_dir,
                "count": len(items),
                "sample_paths": sample_paths,
                "sample_sources": sample_sources,
                "message": (
                    f"inferred lineage ({manifest_desc}) lists {len(items)} possible input files "
                    f"under {parent_dir}/ (e.g., {', '.join(sample_names)}{ellipsis}) for "
                    f"{script_rel}, which are not declared in {cid} depends_on"
                ),
            })
        else:
            for in_rel, first_manifest in items:
                dep_warnings.append({
                    "claim_id": cid,
                    "kind": "lineage_undeclared_input",
                    "evidence": "inferred",
                    "source": script_rel,
                    "target": in_rel,
                    "manifest": first_manifest,
                    "message": (
                        f"inferred lineage ({first_manifest}) lists {in_rel} as a possible "
                        f"input to {script_rel}, which is not declared in {cid} depends_on"
                    ),
                })

    return dep_warnings, lineage_warnings


def _run_provenance_verification(
    ledger: ClaimLedger,
    repo_root: Path,
    order: list[str],
    *,
    provenance_mode_override: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Run read-only mechanical provenance verification once across `order`."""
    if provenance_mode_override is not None:
        default_mode = provenance_mode_override
        claim_modes: dict[str, str] = {cid: provenance_mode_override for cid in order}
    else:
        default_mode = ledger.provenance_mode()
        claim_modes = {c.id: c.provenance_mode for c in ledger.claims if c.provenance_mode}
    value_files_by_claim = {c.id: list(c.value_files) for c in ledger.claims if c.value_files}
    kwargs: dict[str, Any] = {
        "order": order,
        "default_mode": default_mode,
        "claim_modes": claim_modes,
        "value_files_by_claim": value_files_by_claim,
        "state_dir": state_dir,
    }
    if provenance_mode_override is not None:
        kwargs["override_mode"] = provenance_mode_override
    return claim_provenance_verifier.verify_ledger_provenance(ledger, repo_root, **kwargs)


def evaluate_ledger(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    _file_cache: dict[Path, str] | None = None,
    _report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
    _include_advisories: bool = True,
    _include_provenance: bool = True,
    _provenance_result: dict[str, Any] | None = None,
    _value_file_hashes_out: dict[str, dict[str, str | None]] | None = None,
) -> EvaluationResult:
    """Deterministically evaluate claim states, hashes, DAG propagation, and report coverage."""
    root = Path(os.path.abspath(repo_root))
    file_cache = _file_cache if _file_cache is not None else {}
    report_cache = _report_cache if _report_cache is not None else {}
    order = topological_order(ledger)

    # Fail-closed containment check on every declared data_asset path. On-disk hazards
    # (symlinks, special files) only block the claims that use the asset; see compute_claim_hash.
    for asset in ledger.data_assets.values():
        if asset.path:
            try:
                _resolve_contained_path(asset.path, root)
            except UnsafePathError:
                pass

    desc = descendant_counts(ledger)
    cmap = ledger.claim_map()

    prov_result: dict[str, Any] | None = _provenance_result
    if prov_result is None and _include_provenance and (
        _include_advisories or ledger.has_enforcing_provenance()
    ):
        prov_result = _run_provenance_verification(ledger, root, order)
    prov_claims: dict[str, dict[str, Any]] = (
        dict(prov_result.get("claims") or {}) if isinstance(prov_result, dict) else {}
    )

    has_flagged_asset_with_path = any(
        a.status == "flagged" and bool(a.path) for a in ledger.data_assets.values()
    )
    declared_graph: claim_declared_dag.DeclaredStepGraph | None = None
    workflow_cfg: claim_declared_dag.WorkflowConfig | None = None
    if _include_advisories or has_flagged_asset_with_path:
        declared_graph = claim_declared_dag.load_declared_step_graph(root)
    if _include_advisories:
        workflow_cfg = claim_declared_dag.load_workflow_config(root)
    declared_flagged_warnings: list[dict[str, Any]] = []
    declared_flagged_impacts: dict[str, list[dict[str, Any]]] = (
        claim_declared_dag.flagged_asset_declared_impacts(
            ledger,
            root,
            graph=declared_graph,
            warnings_out=declared_flagged_warnings,
        )
        if has_flagged_asset_with_path
        else {}
    )

    eff_states: dict[str, str] = {}
    cur_hashes: dict[str, str] = {}
    ev_hashes: dict[str, str] = {}
    np_hashes: dict[str, str] = {}
    resolved_lines: dict[str, int] = {}
    check_hashes_by_claim: dict[str, dict[str, str | None]] = {}
    all_assumptions_by_claim: dict[str, list[dict[str, Any]]] = {}
    # Known-bad premises (retracted claims, missing/unreadable evidence, flagged assets,
    # open epistemic findings, failed/mutating checks, provenance contradictions) anywhere
    # upstream, carried down the whole DAG.
    bad_roots: dict[str, list[str]] = {}
    evals: dict[str, ClaimEvaluation] = {}
    check_warnings: list[dict[str, Any]] = []
    provenance_contradictions: list[dict[str, Any]] = []
    provenance_warnings: list[dict[str, Any]] = []

    for cid in order:
        c = cmap[cid]
        chash, ehash, missing, anchor = compute_claim_hash(
            c,
            ledger,
            root,
            upstream_states=eff_states,
            upstream_hashes=cur_hashes,
            upstream_evidence_hashes=ev_hashes,
            upstream_non_prose_hashes=np_hashes,
            file_cache=file_cache,
            report_cache=report_cache,
            resolved_line_out=resolved_lines,
            check_hashes_out=check_hashes_by_claim,
            value_file_hashes_out=_value_file_hashes_out,
            non_prose_hashes_out=np_hashes,
        )
        cur_hashes[cid] = chash
        ev_hashes[cid] = ehash
        hash_synced = bool(c.cleared_hash and c.cleared_hash == chash)

        amap = {a.id: a for a in c.assumptions}
        open_blockers: list[str] = []
        stale_contingent_findings: list[str] = []
        unwaived_hygiene_findings: dict[str, str] = {}
        for f in c.findings:
            if f.is_blocking:
                open_blockers.append(f.id)
            elif f.is_unwaived_epistemic_hygiene:
                open_blockers.append(f.id)
                unwaived_hygiene_findings[f.id] = f.category or "epistemic"
            elif f.kind == "epistemic" and f.status == "accepted_contingent":
                linked = amap.get(f.accepted_assumption or "")
                if linked is None or not linked.is_accepted or f.refutes_assumption == linked.id:
                    open_blockers.append(f.id)
                    stale_contingent_findings.append(f.id)

        hygiene_items = [
            f.id for f in c.findings
            if f.kind == "hygiene" and f.status == "open" and f.id not in unwaived_hygiene_findings
        ]
        flagged_assets = [aid for aid in c.data_assets if ledger.data_assets[aid].status == "flagged"]
        declared_flagged = declared_flagged_impacts.get(cid, [])
        for imp in declared_flagged:
            if imp["asset_id"] not in flagged_assets:
                flagged_assets.append(imp["asset_id"])
        unaccepted = [a for a in c.assumptions if not a.is_accepted]
        accepted = [a for a in c.assumptions if a.is_accepted]

        inherited: list[dict[str, Any]] = []
        seen_inh: set[tuple[str, str]] = set()
        for up in c.depends_on_claims:
            for item in all_assumptions_by_claim.get(up, []):
                key = (item["origin_claim"], item["id"])
                if key not in seen_inh:
                    seen_inh.add(key)
                    inherited.append(item)

        own_dicts = [{"origin_claim": cid, **a.to_dict()} for a in accepted]
        all_assumptions_by_claim[cid] = own_dicts + inherited

        reasons: list[str] = []
        for m in missing:
            reasons.append(f"missing:{m}")
        declared_flagged_by_aid = {imp["asset_id"]: imp for imp in declared_flagged}
        for aid in flagged_assets:
            if aid in c.data_assets:
                reasons.append(f"flagged_data_asset:{aid} ({ledger.data_assets[aid].caveat})")
            else:
                imp = declared_flagged_by_aid.get(aid)
                target_label = (
                    (imp.get("matched_table") or imp.get("matched_target"))
                    if imp
                    else None
                )
                if imp and imp.get("truncated"):
                    via_note = (
                        f" [declared workflow walk truncated; impact on {target_label} could not be bounded]"
                        if target_label
                        else " [declared workflow walk truncated; impact could not be bounded]"
                    )
                elif target_label:
                    via_note = f" [via declared workflow -> {target_label}]"
                else:
                    via_note = " [via declared workflow]"
                reasons.append(
                    f"flagged_data_asset:{aid} ({ledger.data_assets[aid].caveat}){via_note}"
                )
        for fid in open_blockers:
            if fid in stale_contingent_findings:
                reasons.append(f"stale_contingent_finding:{fid} (requires valid human-accepted assumption)")
            elif fid in unwaived_hygiene_findings:
                reasons.append(
                    f"unwaived_epistemic_hygiene:{fid} "
                    f"(Major {unwaived_hygiene_findings[fid]} finding requires epistemic resolution "
                    "or human --waive-hygiene-by sign-off)"
                )
            else:
                reasons.append(f"open_blocker:{fid}")
        for a in unaccepted:
            if a.accepted_by and not is_human_signer(a.accepted_by):
                reasons.append(
                    f"unaccepted_assumption:{a.id} (signer {a.accepted_by!r} is not accepted as a "
                    "human reviewer; requires human --by sign-off)"
                )
            elif a.accepted_by and a.accepted_digest != a.content_digest():
                reasons.append(f"stale_assumption_signoff:{a.id} (wording changed; requires human re-sign-off)")
            else:
                reasons.append(f"unaccepted_assumption:{a.id} (requires human --by sign-off)")

        chk_eval = claim_check_runner.evaluate_check_receipt(
            c,
            ledger.check_receipts.get(cid),
            current_evidence_hash=ehash,
            check_hashes=check_hashes_by_claim.get(cid, {}),
            mode=ledger.check_receipt_mode(c),
        )
        check_status = str(chk_eval.get("status") or "not_applicable")
        for r in chk_eval.get("blocking_reasons") or []:
            reasons.append(r)
        if _include_advisories:
            for w in chk_eval.get("advisory_warnings") or []:
                check_warnings.append(dict(w))

        prov_claim = prov_claims.get(cid)
        provenance_status = (
            str(prov_claim.get("status") or "not_applicable")
            if isinstance(prov_claim, dict)
            else "not_applicable"
        )
        if isinstance(prov_claim, dict):
            for r in prov_claim.get("blocking_reasons") or []:
                reasons.append(r)
            if _include_advisories:
                for item in prov_claim.get("contradictions") or []:
                    entry = dict(item) if isinstance(item, dict) else {"detail": str(item)}
                    code = entry.get("code", "contradiction")
                    target = entry.get("target")
                    detail = entry.get("detail") or entry.get("message") or code
                    msg = f"{code}: {target} ({detail})" if target else f"{code}: {detail}"
                    provenance_contradictions.append({
                        "claim_id": cid,
                        "mode": prov_claim.get("mode", ledger.provenance_mode(c)),
                        "message": msg,
                        **entry,
                    })
                for w in prov_claim.get("advisory_warnings") or []:
                    if isinstance(w, dict):
                        provenance_warnings.append(dict(w))
                    else:
                        provenance_warnings.append({
                            "claim_id": cid,
                            "mode": prov_claim.get("mode", ledger.provenance_mode(c)),
                            "message": str(w),
                        })

        for up in c.depends_on_claims:
            up_st = eff_states[up]
            if up_st in ("open", "retracted", "conjecture"):
                reasons.append(f"upstream_{up_st}:{up}")
            if up_st != "retracted" and bad_roots.get(up):
                shown = "; ".join(bad_roots[up][:3]) + ("; ..." if len(bad_roots[up]) > 3 else "")
                reasons.append(f"upstream_compromised:{up} ({shown})")

        own_roots = [f"{cid} retracted"] if c.declared_state == "retracted" else [
            f"{cid} {r}" for r in reasons if r.startswith(_OWN_BAD_PREMISE_PREFIXES)
        ]
        roots = list(own_roots)
        for up in c.depends_on_claims:
            for r in bad_roots.get(up, []):
                if r not in roots:
                    roots.append(r)
        bad_roots[cid] = roots

        if c.declared_state == "retracted":
            eff = "retracted"
        elif c.declared_state == "conjecture":
            eff = "conjecture"
            if not hash_synced and c.cleared_hash:
                reasons.append("hash_changed_since_review")
        else:
            if not c.cleared_hash:
                reasons.append("unreviewed")
            elif not hash_synced:
                reasons.append("hash_changed_since_review")
            if reasons:
                eff = "open"
            elif own_dicts or inherited:
                eff = "contingent"
            else:
                eff = "standing"

        eff_states[cid] = eff
        evals[cid] = ClaimEvaluation(
            claim_id=cid,
            title=c.title,
            declared_state=c.declared_state,
            effective_state=eff,
            current_hash=chash,
            evidence_hash=ehash,
            cleared_hash=c.cleared_hash,
            hash_synced=hash_synced,
            descendant_count=desc[cid],
            anchor_method=anchor,
            reasons=reasons,
            open_blockers=open_blockers,
            hygiene_items=hygiene_items,
            own_assumptions=own_dicts,
            inherited_assumptions=inherited,
            flagged_assets=flagged_assets,
            check_status=check_status,
            provenance_status=provenance_status,
            non_prose_hash=np_hashes.get(cid, ""),
        )

    # Report coverage check ($0) + full-report byte hashes for full-pass invalidation.
    coverage_warnings: list[dict[str, Any]] = []
    report_hashes: dict[str, str | None] = {}
    by_report: dict[str, list[Claim]] = defaultdict(list)
    for c in ledger.claims:
        if c.report:
            by_report[c.report].append(c)
    for rep_rel, rclaims in sorted(by_report.items()):
        try:
            rp = _resolve_contained_path(rep_rel, root)
        except UnsafePathError:
            report_hashes[rep_rel] = None
            continue
        if not rp.is_file():
            report_hashes[rep_rel] = None
            continue
        try:
            report_hashes[rep_rel] = _sha256_file(rp, file_cache)
            conclusions = scan_report_conclusions(rp, report_cache=report_cache)
        except ClaimLedgerError:
            # Reported as missing:unreadable: on the claims anchored in this report.
            report_hashes.setdefault(rep_rel, None)
            continue
        if not conclusions:
            continue
        # Match coverage strictly by resolved section line locations (not bare numbers).
        covered_lines: set[int] = {
            resolved_lines[c.id] for c in rclaims if c.id in resolved_lines
        }
        missing_labels = [
            label for label, loc_lines in conclusions if not (loc_lines & covered_lines)
        ]
        if missing_labels:
            missing_sorted = sorted(
                set(missing_labels),
                key=lambda x: (int(x) if x.isdigit() else 9999, x),
            )
            coverage_warnings.append({"report": rep_rel, "untracked_conclusions": missing_sorted})

    graph_hash = _sha256_text(_canonical_json({cid: cur_hashes[cid] for cid in order}))
    full_snapshot_hash = _sha256_text(
        _canonical_json({
            "evidence_hashes": {cid: ev_hashes[cid] for cid in order},
            "report_hashes": report_hashes,
        })
    )
    dep_warnings: list[dict[str, Any]] = []
    lineage_warnings: list[dict[str, Any]] = []
    if _include_advisories:
        lineage_warnings.extend(declared_flagged_warnings)
        dep_warnings.extend(_scan_python_local_imports(ledger, root, order))
        lin_dep, lin_gaps = _scan_observed_lineage(ledger, root, order)
        dep_warnings.extend(lin_dep)
        lineage_warnings.extend(lin_gaps)
        decl_dep, decl_gaps = claim_declared_dag.audit_declared_dependencies(
            ledger,
            root,
            order,
            graph=declared_graph,
            workflow_cfg=workflow_cfg,
        )
        dep_warnings.extend(decl_dep)
        lineage_warnings.extend(decl_gaps)
    return EvaluationResult(
        analysis=ledger.analysis,
        graph_hash=graph_hash,
        full_snapshot_hash=full_snapshot_hash,
        topo_order=order,
        claims=evals,
        coverage_warnings=coverage_warnings,
        hygiene_todos=list(ledger.hygiene_todos),
        unmapped_findings=[dict(u) for u in ledger.unmapped_findings],
        unwaived_hygiene_majors=[dict(u) for u in _unwaived_hygiene_majors(ledger.hygiene_todos)],
        dependency_warnings=dep_warnings,
        lineage_warnings=lineage_warnings,
        check_warnings=check_warnings,
        provenance_contradictions=provenance_contradictions,
        provenance_warnings=provenance_warnings,
    )


# A conjecture is crystallizable as exploratory, but not when its data, premises,
# or opted-in verification policies are failing or unmet: missing/unsafe/unreadable
# evidence, flagged data asset, open epistemic finding, check/provenance policy blockers,
# or a retracted/compromised claim anywhere upstream.
_CONJECTURE_BLOCKING_PREFIXES = (
    *_OWN_BAD_PREMISE_PREFIXES,
    *_CHECK_BLOCKING_PREFIXES,
    *_PROVENANCE_BLOCKING_PREFIXES,
    "upstream_retracted:",
    "upstream_compromised:",
)


def _unmapped_reasons(unmapped: list[dict[str, Any]]) -> list[str]:
    return [
        f"unmapped_major:{u['review_report']}#{u['id']} (bind it with ingest-review "
        f"--bind {u['id']}=<claim>:epistemic, or --bind {u['id']}=:hygiene if it affects no conclusion)"
        for u in unmapped
    ]


def gate_crystallize(
    ledger: ClaimLedger,
    repo_root: Path,
    claim_ids: list[str],
) -> dict[str, Any]:
    """Check whether `claim_ids` are eligible to crystallize into `.living/findings/`."""
    ev = evaluate_ledger(ledger, repo_root)
    allowed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    global_blockers = (
        _unmapped_reasons(ev.unmapped_findings)
        + _unwaived_hygiene_reasons(ev.unwaived_hygiene_majors)
    )
    cmap = ledger.claim_map()
    relevant_claims: set[str] = set()
    stack = list(claim_ids)
    while stack:
        cur_id = stack.pop()
        if cur_id in relevant_claims:
            continue
        relevant_claims.add(cur_id)
        cobj = cmap.get(cur_id)
        if cobj is not None:
            stack.extend(cobj.depends_on_claims)

    for cid in claim_ids:
        if cid not in ev.claims:
            raise ClaimLedgerError(f"Unknown claim id {cid!r}")
        cev = ev.claims[cid]
        conjecture_blockers = (
            [r for r in cev.reasons if r.startswith(_CONJECTURE_BLOCKING_PREFIXES)]
            if cev.effective_state == "conjecture"
            else []
        )
        bad_state = cev.effective_state in ("open", "retracted") or bool(conjecture_blockers)
        if bad_state or global_blockers:
            base = (conjecture_blockers or cev.reasons or [cev.effective_state]) if bad_state else []
            blocked.append({
                "claim_id": cid,
                "effective_state": cev.effective_state,
                "reasons": global_blockers + base,
            })
        else:
            caveats = cev.own_assumptions + cev.inherited_assumptions
            allowed.append({
                "claim_id": cid,
                "effective_state": cev.effective_state,
                "required_caveats": [
                    {
                        "origin_claim": a["origin_claim"],
                        "id": a["id"],
                        "kind": a["kind"],
                        "text": a["text"],
                        "accepted_by": a.get("accepted_by"),
                    }
                    for a in caveats
                ],
                "exploratory": cev.effective_state == "conjecture",
                "notes": list(cev.reasons),
            })
    relevant_dep_warnings = [
        w for w in ev.dependency_warnings if w.get("claim_id") in relevant_claims
    ]
    relevant_check_warnings = [
        w for w in ev.check_warnings if w.get("claim_id") in relevant_claims
    ]
    relevant_prov_contradictions = [
        w for w in ev.provenance_contradictions if w.get("claim_id") in relevant_claims
    ]
    relevant_prov_warnings = [
        w for w in ev.provenance_warnings if w.get("claim_id") in relevant_claims
    ]
    return {
        "eligible": len(blocked) == 0,
        "allowed": allowed,
        "blocked": blocked,
        "dependency_warnings": relevant_dep_warnings,
        "lineage_warnings": ev.lineage_warnings,
        "check_warnings": relevant_check_warnings,
        "provenance_contradictions": relevant_prov_contradictions,
        "provenance_warnings": relevant_prov_warnings,
        "graph_hash": ev.graph_hash,
    }


def plan_review(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    analysis_dir: str | None = None,
    full_pass_threshold: float = 0.70,
) -> dict[str, Any]:
    """Compute dirty blast radius and emit the recommended `/mycelium:review` command."""
    ev = evaluate_ledger(ledger, repo_root)
    topo_rank = {cid: idx for idx, cid in enumerate(ev.topo_order)}

    dirty: list[str] = []
    cleared: list[str] = []
    conjectures: list[str] = []
    retracted: list[str] = []
    reasons: dict[str, list[str]] = {}

    for cid in ev.topo_order:
        cev = ev.claims[cid]
        if cev.effective_state == "retracted":
            retracted.append(cid)
        elif cev.effective_state == "conjecture":
            conjectures.append(cid)
            conjecture_bad = any(r.startswith(_CONJECTURE_BLOCKING_PREFIXES) for r in cev.reasons)
            if (
                not cev.hash_synced
                or not cev.cleared_hash
                or cev.open_blockers
                or cev.flagged_assets
                or conjecture_bad
            ):
                dirty.append(cid)
                reasons[cid] = cev.reasons or ["unreviewed_conjecture"]
            else:
                cleared.append(cid)
        elif cev.effective_state == "open":
            dirty.append(cid)
            reasons[cid] = cev.reasons
        else:
            cleared.append(cid)

    dirty.sort(key=lambda cid: (topo_rank[cid], -ev.claims[cid].descendant_count))

    active_total = len(dirty) + len(cleared)
    skip_frac = (len(cleared) / active_total) if active_total else 0.0
    full_pass_due = ledger.last_full_review_hash != ev.full_snapshot_hash

    target_dir = analysis_dir or (f"analysis/{ledger.analysis}" if ledger.analysis else ".")
    cmap = ledger.claim_map()

    def _rec_covers_current_non_prose(rec: dict[str, Any], cid: str) -> bool:
        cev = ev.claims[cid]
        np_map = rec.get("non_prose_hashes")
        return bool(
            isinstance(np_map, dict)
            and cev.non_prose_hash
            and np_map.get(cid) == cev.non_prose_hash
        )

    def _claim_has_verified_independent_review(cid: str) -> bool:
        """Return True only with positive proof that an independent sub-agent review covered *cid*
        at its current non-prose evidence hash."""
        for rec in ledger.ingested_reviews.values():
            if rec.get("dispatched_subagents") is not True:
                continue
            if not _rec_covers_current_non_prose(rec, cid):
                continue
            if rec.get("full_snapshot_hash"):
                return True
            covered = rec.get("covered_claims")
            if isinstance(covered, list) and cid in covered:
                return True
        return False

    unreviewed_dirty = [
        cid
        for cid in dirty
        if not ev.claims[cid].cleared_hash
        and not cmap[cid].findings
        and not _claim_has_verified_independent_review(cid)
    ]
    substantive_reason_prefixes = (
        ("missing:", "flagged_data_asset:")
        + _CHECK_BLOCKING_PREFIXES
        + _PROVENANCE_BLOCKING_PREFIXES
    )
    has_substantive_dirty = any(
        (not _claim_has_verified_independent_review(cid))
        or any(r.startswith(substantive_reason_prefixes) for r in reasons.get(cid, ()))
        for cid in dirty
    )
    if not dirty:
        if full_pass_due:
            mode = "full_report_pass"
            cmd: str | None = f"/mycelium:review {target_dir}"
            recommended_dispatch: str | None = "subagents"
        else:
            mode = "clean"
            cmd = None
            recommended_dispatch = None
    elif active_total > 0 and (len(dirty) / active_total) >= full_pass_threshold:
        mode = "full_report_pass"
        cmd = f"/mycelium:review {target_dir}"
        recommended_dispatch = "subagents"
    else:
        mode = "scoped"
        focus_arg = ",".join(dirty)
        cleared_arg = f" --cleared {','.join(cleared)}" if cleared else ""
        cmd = f"/mycelium:review {target_dir} --focus {focus_arg}{cleared_arg}"
        recommended_dispatch = "subagents" if has_substantive_dirty else "verification_re_review"

    return {
        "mode": mode,
        "dirty_claims": dirty,
        "unreviewed_dirty_claims": unreviewed_dirty,
        "cleared_claims": cleared,
        "conjecture_claims": conjectures,
        "retracted_claims": retracted,
        "skip_fraction": round(skip_frac, 4),
        "full_pass_due": full_pass_due,
        "recommended_command": cmd,
        "recommended_dispatch": recommended_dispatch,
        "priority_reasons": reasons,
        "unmapped_findings": ev.unmapped_findings,
        "unwaived_hygiene_majors": ev.unwaived_hygiene_majors,
        "dependency_warnings": ev.dependency_warnings,
        "lineage_warnings": ev.lineage_warnings,
        "check_warnings": ev.check_warnings,
        "provenance_contradictions": ev.provenance_contradictions,
        "provenance_warnings": ev.provenance_warnings,
        "graph_hash": ev.graph_hash,
        "full_snapshot_hash": ev.full_snapshot_hash,
    }


def run_ledger_checks(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    runner: str = "auto",
    python_exe: str | None = None,
    rscript_exe: str | None = None,
    timeout_s: float = claim_check_runner.DEFAULT_CHECK_TIMEOUT_S,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Execute declared `depends_on.checks` and build snapshot-bound receipts without locking."""
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    for asset in ledger.data_assets.values():
        if asset.path:
            try:
                _resolve_contained_path(asset.path, root)
            except UnsafePathError:
                pass
    cmap = ledger.claim_map()
    if claim_ids is not None:
        targets: list[str] = []
        seen: set[str] = set()
        for raw in claim_ids:
            cid = raw.strip()
            if not cid:
                continue
            claim = ledger.get_claim(cid)
            if not claim.checks:
                raise ClaimLedgerError(f"claim {cid}: has no depends_on.checks declared")
            if cid not in seen:
                targets.append(cid)
                seen.add(cid)
    else:
        targets = [cid for cid in order if cmap[cid].checks]

    receipts: dict[str, dict[str, Any]] = {}
    for cid in targets:
        receipts[cid] = claim_check_runner.run_claim_checks(
            cmap[cid],
            ledger,
            root,
            runner=runner,
            python_exe=python_exe,
            rscript_exe=rscript_exe,
            timeout_s=timeout_s,
            ledger_path=ledger_path,
        )
    all_passed = all(r.get("status") == "passed" for r in receipts.values())
    return {
        "analysis": ledger.analysis,
        "ran_claims": targets,
        "receipts": receipts,
        "all_passed": all_passed,
    }


def verify_ledger(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    provenance_mode: str | None = None,
    check_mode: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only verification of check receipts + mechanical table/value provenance."""
    if provenance_mode is not None and provenance_mode not in PROVENANCE_MODES:
        raise ClaimLedgerError(
            f"Invalid provenance_mode {provenance_mode!r} (expected one of {', '.join(PROVENANCE_MODES)})"
        )
    if check_mode is not None and check_mode not in CHECK_RECEIPT_MODES:
        raise ClaimLedgerError(
            f"Invalid check_mode {check_mode!r} (expected one of {', '.join(CHECK_RECEIPT_MODES)})"
        )
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    for asset in ledger.data_assets.values():
        if asset.path:
            try:
                _resolve_contained_path(asset.path, root)
            except UnsafePathError:
                pass
    cmap = ledger.claim_map()
    if claim_ids is not None:
        selected_set: set[str] = set()
        for raw in claim_ids:
            cid = raw.strip()
            if cid:
                ledger.get_claim(cid)
                selected_set.add(cid)
        selected = [cid for cid in order if cid in selected_set]
    else:
        selected = list(order)

    file_cache: dict[Path, str] = {}
    report_cache: dict[Path, list[tuple[str, bool]]] = {}
    ev_hashes: dict[str, str] = {}
    cur_hashes: dict[str, str] = {}
    eff_states: dict[str, str] = {}
    check_hashes_by_claim: dict[str, dict[str, str | None]] = {}
    for cid in order:
        c = cmap[cid]
        chash, ehash, _, _ = compute_claim_hash(
            c,
            ledger,
            root,
            upstream_states=eff_states,
            upstream_hashes=cur_hashes,
            upstream_evidence_hashes=ev_hashes,
            file_cache=file_cache,
            report_cache=report_cache,
            check_hashes_out=check_hashes_by_claim,
        )
        cur_hashes[cid] = chash
        ev_hashes[cid] = ehash
        eff_states[cid] = c.declared_state

    checks_out: dict[str, dict[str, Any]] = {}
    for cid in selected:
        c = cmap[cid]
        eff_chk_mode = check_mode or ledger.check_receipt_mode(c)
        checks_out[cid] = claim_check_runner.evaluate_check_receipt(
            c,
            ledger.check_receipts.get(cid),
            current_evidence_hash=ev_hashes[cid],
            check_hashes=check_hashes_by_claim.get(cid, {}),
            mode=eff_chk_mode,
        )

    prov_full = _run_provenance_verification(
        ledger,
        root,
        order,
        provenance_mode_override=provenance_mode,
        state_dir=state_dir,
    )
    filtered_prov_claims = {
        cid: prov_full["claims"][cid] for cid in selected if cid in prov_full["claims"]
    }
    prov_summary = {
        "verified": 0,
        "unverified": 0,
        "contradiction": 0,
        "not_applicable": 0,
        "total_contradictions": 0,
        "total_unverified": 0,
    }
    for pdata in filtered_prov_claims.values():
        st = pdata.get("status", "not_applicable")
        if st in ("verified", "unverified", "contradiction", "not_applicable"):
            prov_summary[st] += 1
        prov_summary["total_contradictions"] += len(pdata.get("contradictions") or [])
        prov_summary["total_unverified"] += len(pdata.get("unverified") or [])
    prov_out = {
        "default_mode": prov_full["default_mode"],
        "coverage": prov_full["coverage"],
        "claims": filtered_prov_claims,
        "summary": prov_summary,
    }

    blocking_reasons: dict[str, list[str]] = {}
    for cid in selected:
        reasons_cid = list(checks_out[cid].get("blocking_reasons") or []) + list(
            (filtered_prov_claims.get(cid) or {}).get("blocking_reasons") or []
        )
        if reasons_cid:
            blocking_reasons[cid] = reasons_cid

    return {
        "analysis": ledger.analysis,
        "selected_claims": selected,
        "check_mode_override": check_mode,
        "provenance_mode_override": provenance_mode,
        "passed": len(blocking_reasons) == 0,
        "blocking_reasons": blocking_reasons,
        "checks": checks_out,
        "provenance": prov_out,
    }


# ---------------------------------------------------------------------------
# Review report validator, parser, and explicit binder (fence-aware)
# ---------------------------------------------------------------------------


@dataclass
class ParsedFinding:
    id: str
    title: str
    category: str
    severity: str
    finding_hash: str
    declared_claims: list[str] = field(default_factory=list)
    declared_claims_final_unquoted: bool = False
    declared_kind: str | None = None
    metadata_conflicts: list[str] = field(default_factory=list)
    is_boundary: bool = False
    body: str = ""


def _clean_tally_cell(value: str) -> str:
    return value.strip().replace("**", "")


@dataclass
class _ReviewReportMeta:
    snapshot: str | None = None
    scope: str | None = None
    subagents_run: str | None = None
    ambiguous_header_continuation: bool = False
    ambiguous_compact_header: bool = False
    has_empirical_category: bool = False
    empirical_finding_count: int = 0
    sidecar: review_report_meta.ReviewSidecarMeta | None = None
    report_sha256: str = ""
    sidecar_sha256: str | None = None
    report_mtime_ns: int = 0
    sidecar_mtime_ns: int | None = None


def _sidecar_analysis_matches(scope_analysis: str | None, ledger_analysis: str) -> bool:
    """Exact normalized match between a sidecar ``scope.analysis`` and ``ledger.analysis``."""
    target = ledger_analysis.strip()
    if not target:
        return True
    if not scope_analysis:
        return False
    norm_scope = scope_analysis.strip().strip("/")
    if norm_scope.lower().startswith("analysis/"):
        norm_scope = norm_scope[len("analysis/"):].strip("/")
    norm_target = target.strip("/")
    if norm_target.lower().startswith("analysis/"):
        norm_target = norm_target[len("analysis/"):].strip("/")
    return re.sub(r"[-_]+", "_", norm_scope.lower()) == re.sub(r"[-_]+", "_", norm_target.lower())


def _check_specialist_coverage(meta: _ReviewReportMeta) -> str | None:
    """Validate specialist count and skip rules shared by full-review eligibility and dispatch proof."""
    if meta.sidecar is not None:
        disp = meta.sidecar.dispatch
        if disp.skipped_specialists:
            return (
                "incomplete_full_review:specialists_skipped "
                f"(review sidecar records skipped applicable specialist(s): {', '.join(disp.skipped_specialists)}; "
                "rerun without --full)"
            )
        self_skip_set = set(disp.self_skipped)
        bio_na = ("bioinformatics", "no_biology") in self_skip_set
        emp_skip_declared = ("results-and-claims", "no_empirical") in self_skip_set
        if emp_skip_declared and meta.empirical_finding_count > 0:
            return (
                "incomplete_full_review:specialists_skipped "
                "(review sidecar marks results-and-claims no_empirical despite empirical findings; rerun without --full)"
            )
        emp_na = emp_skip_declared and meta.empirical_finding_count == 0
        required = 7 if (meta.has_empirical_category and not emp_na) else 6
        if bio_na:
            required -= 1
        if disp.specialists_run < required:
            return (
                f"incomplete_full_review:insufficient_specialists "
                f"({disp.specialists_run} < {required}; full pass requires all {required} applicable specialists)"
            )
        return None
    if not meta.subagents_run:
        return (
            "incomplete_full_review:missing_subagents_header "
            "(report header must declare '**Sub-agents run**: <N> specialists ...' to record --full)"
        )
    subagents_text = meta.subagents_run.replace("**", "")
    bio_na = bool(_DOC_BIO_NA_SKIP_RE.search(subagents_text))
    emp_na = meta.empirical_finding_count == 0 and bool(_DOC_EMP_NA_SKIP_RE.search(subagents_text))
    stripped_skips = _ZERO_SKIP_PHRASE_RE.sub("", subagents_text)
    stripped_skips = _DOC_BIO_NA_SKIP_RE.sub("", stripped_skips)
    if emp_na:
        stripped_skips = _DOC_EMP_NA_SKIP_RE.sub("", stripped_skips)
    if _ANY_SKIP_RE.search(stripped_skips):
        return (
            "incomplete_full_review:specialists_skipped "
            "(report header records skipped applicable specialist(s); rerun without --full)"
        )
    required = 7 if (meta.has_empirical_category and not emp_na) else 6
    if bio_na:
        required -= 1
    m_cnt = _SPECIALIST_COUNT_RE.search(subagents_text)
    if not m_cnt:
        return (
            f"incomplete_full_review:unverified_specialist_coverage "
            f"(header does not start with '<N> specialists' covering all {required} applicable specialists; "
            "rerun without --full for targeted re-reviews)"
        )
    ran = int(m_cnt.group(1))
    if ran < required:
        return (
            f"incomplete_full_review:insufficient_specialists "
            f"({ran} < {required}; full pass requires all {required} applicable specialists)"
        )
    return None


def _strip_blockquote_prefix(line: str) -> tuple[int, str]:
    """Strip leading CommonMark blockquote markers and return ``(depth, inner)``."""
    depth = 0
    rest = line
    while True:
        m = _BQ_PREFIX_RE.match(rest)
        if not m:
            break
        depth += 1
        rest = rest[m.end():]
    return depth, rest


def _is_gfm_table_delimiter(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    inner = stripped
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    cells = [c.strip() for c in inner.split("|")]
    return bool(cells) and all(_TABLE_DELIM_CELL_RE.fullmatch(c) for c in cells)


def _has_pipe_outside_parens(line: str) -> bool:
    """Return True if *line* contains a ``|`` outside balanced parentheses (ignoring inline ``P(Y | X)``)."""
    depth = 0
    for ch in line:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "|" and depth == 0:
            return True
    return False


def _mark_gfm_table_lines(tagged_lines: list[tuple[str, bool]]) -> set[int]:
    """Identify unfenced table-like lines fail-closed: all delimiter-anchored GFM tables
    (including blockquote tables, ``#Cell`` rows, and pipe-free single-cell body rows) plus
    any unfenced line containing ``|`` outside parentheses (ignoring prose like ``P(Y | X)``)."""
    table_lines: set[int] = set()
    n = len(tagged_lines)
    idx = 0
    while idx < n:
        line, is_fenced = tagged_lines[idx]
        if is_fenced:
            idx += 1
            continue
        bq_depth, inner = _strip_blockquote_prefix(line)
        if _has_pipe_outside_parens(inner):
            table_lines.add(idx)
        if idx > 0 and _is_gfm_table_delimiter(inner) and not tagged_lines[idx - 1][1]:
            prev_bq, prev_inner = _strip_blockquote_prefix(tagged_lines[idx - 1][0])
            if prev_bq == bq_depth and "|" in prev_inner and prev_inner.strip():
                table_lines.add(idx - 1)
                table_lines.add(idx)
                j = idx + 1
                while j < n:
                    row, row_fenced = tagged_lines[j]
                    if row_fenced:
                        break
                    row_bq, row_inner = _strip_blockquote_prefix(row)
                    row_stripped = row_inner.strip()
                    if (
                        row_bq != bq_depth
                        or not row_stripped
                        or _BLOCK_ATX_HEADING_RE.match(row_stripped)
                        or _THEMATIC_BREAK_RE.fullmatch(row_stripped)
                        or _LIST_ITEM_RE.match(row_stripped)
                    ):
                        break
                    table_lines.add(j)
                    j += 1
                idx = j
                continue
        idx += 1
    return table_lines


def _header_dispatched_subagents(meta: _ReviewReportMeta) -> bool:
    """Return True iff *meta* affirmatively records full applicable specialist coverage in
    independent sub-agents with no in-line, main-session, or thread-limit fallback."""
    if meta.sidecar is not None:
        disp = meta.sidecar.dispatch
        return (
            disp.mode == "subagents"
            and disp.subagents_used >= 1
            and _check_specialist_coverage(meta) is None
        )
    if not meta.subagents_run or meta.ambiguous_header_continuation or meta.ambiguous_compact_header:
        return False
    header = meta.subagents_run.replace("**", "")
    if _check_specialist_coverage(meta) is not None:
        return False
    m_disp = _SPECIALIST_DISPATCH_RE.search(header)
    if not m_disp or int(m_disp.group(1)) <= 0:
        return False
    if _CANONICAL_FALLBACK_CLAUSE_RE.search(header):
        return False
    stripped_inline = _ZERO_INLINE_PHRASE_RE.sub("", header)
    if _INLINE_SUBAGENTS_RE.search(stripped_inline):
        return False
    if _NON_INDEPENDENT_DISPATCH_RE.search(stripped_inline):
        return False
    return True


def _scope_targets_ledger_analysis(
    scope: str | None,
    ledger_analysis: str = "",
    *,
    sidecar: review_report_meta.ReviewSidecarMeta | None = None,
) -> bool:
    """Return True if *scope* (or *sidecar*) targets *ledger_analysis* (or whole repository / unset analysis)."""
    if sidecar is not None:
        if sidecar.scope.kind == "whole_repo":
            return True
        if sidecar.scope.kind == "diff":
            return False
        return _sidecar_analysis_matches(sidecar.scope.analysis, ledger_analysis)
    if not scope:
        return False
    scope_text = scope.replace("**", "")
    target = ledger_analysis.strip()
    if not target:
        return True
    if _WHOLE_REPO_SCOPE_RE.search(scope_text):
        return True
    target_rx = re.sub(r"[-_]+", "[-_]", re.escape(target))
    return bool(
        re.search(
            rf"(?:(?<![A-Za-z0-9_/-])|\banalysis/){target_rx}(?:/|(?![A-Za-z0-9_/-]))",
            scope_text,
            re.IGNORECASE,
        )
    )


def _normalize_repo_relpath(raw: str) -> str | None:
    """Normalize a clean repo-relative POSIX path via the shared review sidecar path helper."""
    return review_report_meta.normalize_repo_relpath(raw)


def _extract_scope_focus_claims(
    scope: str | None,
    ledger: ClaimLedger,
    known_ids: set[str],
    *,
    sidecar: review_report_meta.ReviewSidecarMeta | None = None,
) -> set[str] | None:
    """Extract explicitly focused claim IDs (or claims backed by focused file paths)."""
    path_to_claims: dict[str, set[str]] = defaultdict(set)
    for c in ledger.claims:
        for rel in (*c.scripts, *c.tables, *c.checks, *c.value_files):
            norm = _normalize_repo_relpath(rel)
            if norm is not None:
                path_to_claims[norm].add(c.id)
    if sidecar is not None:
        if sidecar.scope.kind != "scoped":
            return None
        out_sc: set[str] = {cid for cid in sidecar.scope.focus_claims if cid in known_ids}
        for rel_p in sidecar.scope.focus_paths:
            norm = _normalize_repo_relpath(rel_p)
            if norm is not None and norm in path_to_claims:
                out_sc |= path_to_claims[norm]
        if sidecar.scope.cleared_claims:
            out_sc -= set(sidecar.scope.cleared_claims)
        return out_sc
    if not scope:
        return None
    m = _SCOPE_FOCUS_CLAUSE_RE.search(scope.replace("**", ""))
    if not m:
        return None
    raw_list = re.split(
        r"(?:^|\s)(?:cleared\s*:|--cleared(?:\b|=))", m.group(1), maxsplit=1, flags=re.IGNORECASE
    )[0]
    tokens = [tok.strip("` ") for tok in re.split(r"[,\s]+", raw_list) if tok.strip("` ")]
    out: set[str] = set()
    for tok in tokens:
        clean = tok.rstrip(".")
        if tok in known_ids:
            out.add(tok)
        elif clean in known_ids:
            out.add(clean)
        else:
            norm = _normalize_repo_relpath(clean)
            if norm is not None and norm in path_to_claims:
                out |= path_to_claims[norm]
    return out


def _check_full_review_eligibility(
    meta: _ReviewReportMeta,
    *,
    ledger_analysis: str = "",
) -> str | None:
    """Return None when `meta` documents an unscoped full specialist review covering this ledger."""
    if meta.sidecar is not None:
        sc = meta.sidecar
        if sc.scope.kind == "scoped":
            return (
                "incomplete_full_review:report_scope_is_scoped "
                "(review sidecar scope.kind is 'scoped'; rerun ingest-review without --full)"
            )
        if sc.scope.kind == "diff":
            return (
                "incomplete_full_review:incremental_diff_scope "
                "(review sidecar scope.kind is 'diff'; rerun ingest-review without --full)"
            )
        if sc.scope.kind == "whole_analysis" and not _sidecar_analysis_matches(
            sc.scope.analysis, ledger_analysis
        ):
            return (
                f"incomplete_full_review:scope_analysis_mismatch "
                f"(review sidecar scope.analysis {sc.scope.analysis!r} does not match ledger analysis {ledger_analysis!r})"
            )
        if sc.dispatch.mode == "inline":
            return (
                "incomplete_full_review:inline_full_review "
                "(full pass requires independent sub-agents unless the review sidecar records "
                "'fallback_unavailable' or 'fallback_thread_limit'; rerun ingest-review without --full)"
            )
        spec_err = _check_specialist_coverage(meta)
        if spec_err is not None:
            return spec_err
        if sc.dispatch.mode == "subagents" and sc.dispatch.subagents_used < 1:
            return (
                "incomplete_full_review:no_subagents_dispatched "
                "(review sidecar dispatch.subagents_used must be >= 1 for mode 'subagents')"
            )
        return None
    if not meta.scope:
        return (
            "incomplete_full_review:missing_scope_header "
            "(report header must declare an unscoped '**Scope**: ...' line to record --full)"
        )
    scope_text = meta.scope.replace("**", "")
    if _SCOPED_SCOPE_RE.search(scope_text):
        return (
            "incomplete_full_review:report_scope_is_scoped "
            "(rerun ingest-review without --full for scoped/focused passes)"
        )
    if _DIFF_SCOPE_RE.search(scope_text):
        return (
            "incomplete_full_review:incremental_diff_scope "
            "(diff/commit/PR/working-tree reviews do not certify a full whole-analysis pass; "
            "rerun ingest-review without --full)"
        )
    covers_whole_repo = bool(_WHOLE_REPO_SCOPE_RE.search(scope_text))
    covers_whole_analysis = bool(_WHOLE_ANALYSIS_SCOPE_RE.search(scope_text))
    target = ledger_analysis.strip()
    if target:
        target_rx = re.sub(r"[-_]+", "[-_]", re.escape(target))
        names_target = bool(
            re.search(
                rf"(?:(?<![A-Za-z0-9_/-])|\banalysis/){target_rx}(?:/(?![A-Za-z0-9_.-]))?(?![A-Za-z0-9_/-])",
                scope_text,
                re.IGNORECASE,
            )
        )
        explicit_analysis_path = bool(
            re.search(
                rf"(?<![A-Za-z0-9_/-])analysis/{target_rx}(?:/(?![A-Za-z0-9_.-]))?(?![A-Za-z0-9_/-])",
                scope_text,
                re.IGNORECASE,
            )
        )
        if not covers_whole_repo and not (covers_whole_analysis and names_target) and not explicit_analysis_path:
            return (
                f"incomplete_full_review:scope_analysis_mismatch "
                f"('**Scope**:' does not document a whole-analysis or whole-repository pass covering {target!r})"
            )
    elif not covers_whole_repo and not covers_whole_analysis:
        return (
            "incomplete_full_review:scope_not_whole_analysis "
            "('**Scope**:' must document a whole-analysis or whole-repository pass to record --full)"
        )

    if not meta.subagents_run:
        return (
            "incomplete_full_review:missing_subagents_header "
            "(report header must declare '**Sub-agents run**: <N> specialists ...' to record --full)"
        )
    subagents_text = meta.subagents_run.replace("**", "")
    if _SCOPED_SUBAGENTS_RE.search(subagents_text):
        return (
            "incomplete_full_review:subagents_header_marks_scoped_review "
            "(rerun ingest-review without --full for scoped/targeted passes)"
        )
    stripped_inline = _ZERO_INLINE_PHRASE_RE.sub("", subagents_text)
    has_inline = bool(_INLINE_SUBAGENTS_RE.search(stripped_inline))
    unavailable_fallback = bool(_CANONICAL_FALLBACK_CLAUSE_RE.search(subagents_text))
    if has_inline and not unavailable_fallback:
        return (
            "incomplete_full_review:inline_full_review "
            "(full pass requires independent sub-agents unless the report explicitly records "
            "that sub-agents are unavailable on this host; rerun ingest-review without --full)"
        )
    spec_err = _check_specialist_coverage(meta)
    if spec_err is not None:
        return spec_err
    if not unavailable_fallback:
        m_disp = _SPECIALIST_DISPATCH_RE.search(subagents_text)
        if not m_disp or int(m_disp.group(1)) <= 0:
            return (
                "incomplete_full_review:no_subagents_dispatched "
                "(header must record a positive sub-agent count such as '<N> specialists in <K> sub-agents' "
                "or explicitly note that sub-agents are unavailable on this host; "
                "rerun ingest-review without --full)"
            )
    if meta.ambiguous_header_continuation:
        return (
            "incomplete_full_review:ambiguous_compact_header_continuation "
            "(continuation line follows a multi-field Scope/Sub-agents header; "
            "put Scope and Sub-agents run on their own lines or rerun without --full)"
        )
    if meta.ambiguous_compact_header:
        return (
            "incomplete_full_review:ambiguous_compact_header "
            "(Scope or Sub-agents run shares a line with another metadata field; "
            "put Scope and Sub-agents run on their own lines or rerun without --full)"
        )
    return None


def _scan_inline_code_spans(text: str) -> list[tuple[int, int, int, int]]:
    """Locate balanced CommonMark inline code spans as (start, end, inner_start, inner_end)."""
    spans: list[tuple[int, int, int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "\\" and i + 1 < n and text[i + 1] in ("\\", "`"):
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        run_len = j - i
        k = j
        closed = False
        while k < n:
            if text[k] == "`":
                k2 = k
                while k2 < n and text[k2] == "`":
                    k2 += 1
                if (k2 - k) == run_len:
                    spans.append((i, k2, j, k))
                    i = k2
                    closed = True
                    break
                k = k2
            else:
                k += 1
        if not closed:
            i = j
    return spans


def _has_unbalanced_backtick(text: str, spans: list[tuple[int, int, int, int]]) -> bool:
    """Return True if *text* contains any backtick outside balanced inline code spans."""
    pos = 0
    for span_start, span_end, _, _ in spans:
        if "`" in text[pos:span_start]:
            return True
        pos = span_end
    return "`" in text[pos:]


def _split_unquoted(
    text: str,
    seps: frozenset[str],
    masked_spans: Sequence[tuple[int, int]] | None = None,
) -> list[str]:
    """Split *text* on characters in *seps* outside balanced inline code spans."""
    spans: list[tuple[int, int]] = (
        sorted(masked_spans)
        if masked_spans is not None
        else [(s, e) for s, e, _, _ in _scan_inline_code_spans(text)]
    )
    parts: list[str] = []
    span_idx = 0
    n_spans = len(spans)
    start = 0
    i = 0
    n = len(text)
    while i < n:
        while span_idx < n_spans and spans[span_idx][1] <= i:
            span_idx += 1
        if span_idx < n_spans and spans[span_idx][0] <= i < spans[span_idx][1]:
            i = spans[span_idx][1]
            continue
        if text[i] == "\\" and i + 1 < n and (
            text[i + 1] == "\\" or text[i + 1] == "`" or text[i + 1] in seps
        ):
            i += 2
            continue
        if text[i] in seps:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _leading_columns(line: str, start_col: int = 0) -> int:
    """Return leading indentation width in CommonMark columns from *start_col* (tabs advance to multiples of 4)."""
    col = start_col
    for ch in line:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col = (col // 4 + 1) * 4
        else:
            break
    return col - start_col


def _comment_state_after_line(line: str, in_comment: bool) -> tuple[bool, bool]:
    """Scan HTML comment openers/closers on *line* outside inline code spans.

    Returns ``(exclude_this_line, still_in_comment)``.
    """
    if in_comment:
        close_idx = line.find("-->")
        if close_idx == -1:
            return True, True
        rest = line[close_idx + 3:]
        _, still_open = _comment_state_after_line(rest, False)
        return True, still_open

    stripped = line.lstrip()
    is_block_opener = stripped.startswith("<!--")
    spans = [(s, e) for s, e, _, _ in _scan_inline_code_spans(line)]
    cur = False
    pos = 0
    n = len(line)
    span_idx = 0
    n_spans = len(spans)
    while pos < n:
        if not cur:
            while span_idx < n_spans and spans[span_idx][1] <= pos:
                span_idx += 1
            if span_idx < n_spans and spans[span_idx][0] <= pos < spans[span_idx][1]:
                pos = spans[span_idx][1]
                continue
            if line.startswith("<!--", pos):
                cur = True
                pos += 4
                continue
            pos += 1
        else:
            close_idx = line.find("-->", pos)
            if close_idx == -1:
                break
            cur = False
            pos = close_idx + 3
    return is_block_opener, cur


def _mark_excluded_code_and_comment_lines(
    tagged_lines: Sequence[tuple[str, bool]],
) -> set[int]:
    """Identify unfenced CommonMark indented code blocks, list-indented fenced code blocks,
    list-marker lines with 5+ spaces of code padding, and block/inline HTML comments."""
    excluded: set[int] = set()
    prev_blank_or_start = True
    in_indented_code = False
    in_comment = False
    list_stack: list[int] = []
    list_fence: tuple[str, int] | None = None
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        if in_comment:
            excluded.add(idx)
            _, in_comment = _comment_state_after_line(line, True)
            if not in_comment:
                prev_blank_or_start = True
                in_indented_code = False
            continue
        if list_fence is not None:
            excluded.add(idx)
            marker, max_close_indent = list_fence
            stripped_close = line.strip()
            indent_close = _leading_columns(line)
            if (
                stripped_close
                and indent_close <= max_close_indent
                and stripped_close[0] == marker[0]
                and set(stripped_close) == {marker[0]}
                and len(stripped_close) >= len(marker)
            ):
                list_fence = None
                prev_blank_or_start = True
            continue
        if is_fenced:
            prev_blank_or_start = True
            in_indented_code = False
            list_stack.clear()
            continue
        stripped = line.strip()
        if not stripped:
            prev_blank_or_start = True
            continue
        indent = _leading_columns(line)
        if in_indented_code:
            active_col = list_stack[-1] if list_stack else 0
            if indent >= active_col + 4:
                excluded.add(idx)
                prev_blank_or_start = False
                continue
            in_indented_code = False
        if prev_blank_or_start:
            while list_stack and indent < list_stack[-1]:
                list_stack.pop()
        active_col = list_stack[-1] if list_stack else 0
        m_fence = _LIST_FENCE_OPEN_RE.match(stripped)
        if m_fence and indent <= active_col + 3:
            f_marker, f_info = m_fence.group(1), m_fence.group(2)
            if not (f_marker[0] == "`" and "`" in f_info):
                excluded.add(idx)
                list_fence = (f_marker, active_col + 3)
                in_indented_code = False
                prev_blank_or_start = False
                continue
        if prev_blank_or_start and indent >= active_col + 4:
            excluded.add(idx)
            in_indented_code = True
            prev_blank_or_start = False
            continue
        is_block_comment, still_in_comment = _comment_state_after_line(line, False)
        if is_block_comment:
            excluded.add(idx)
            in_comment = still_in_comment
            prev_blank_or_start = not still_in_comment
            continue
        if _BLOCK_ATX_HEADING_RE.match(stripped) or _THEMATIC_BREAK_RE.fullmatch(stripped):
            prev_blank_or_start = True
            while list_stack and indent < list_stack[-1]:
                list_stack.pop()
            continue
        m_list = _LIST_ITEM_RE.match(stripped)
        if m_list:
            m_marker = re.match(r"^(?:[-*+]|\d+[.)])", stripped)
            marker_len = m_marker.end() if m_marker else 1
            after_marker = stripped[marker_len:]
            pad_cols = _leading_columns(after_marker, start_col=indent + marker_len)
            while list_stack and indent < list_stack[-1]:
                list_stack.pop()
            if pad_cols >= 5:
                # CommonMark 5.2: 1 mandatory space + 4+ spaces starts an indented code block inside the item.
                excluded.add(idx)
                in_indented_code = True
                list_stack.append(indent + marker_len + 1)
                prev_blank_or_start = False
                continue
            item_content_col = indent + marker_len + pad_cols
            list_stack.append(item_content_col)
            after_text = after_marker.lstrip()
            m_ifence = _LIST_FENCE_OPEN_RE.match(after_text)
            if m_ifence and not (m_ifence.group(1)[0] == "`" and "`" in m_ifence.group(2)):
                excluded.add(idx)
                list_fence = (m_ifence.group(1), item_content_col + 3)
                prev_blank_or_start = False
                continue
        elif prev_blank_or_start and indent == 0:
            list_stack.clear()
        if still_in_comment:
            in_comment = True
        prev_blank_or_start = False
    return excluded


def _mark_blockquote_lines(
    tagged_lines: Sequence[tuple[str, bool]],
    excluded_code_or_comment: set[int],
) -> set[int]:
    """Identify blockquote lines (including CommonMark lazy continuations)."""
    excluded: set[int] = set()
    in_blockquote = False
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        if is_fenced or idx in excluded_code_or_comment:
            in_blockquote = False
            continue
        stripped = line.strip()
        if not stripped:
            in_blockquote = False
            continue
        if stripped.startswith(">"):
            excluded.add(idx)
            bq_inner = stripped.lstrip("> \t")
            in_blockquote = bool(bq_inner) and not (
                _BLOCK_ATX_HEADING_RE.match(bq_inner)
                or bq_inner.startswith(("```", "~~~", "<!--"))
                or _THEMATIC_BREAK_RE.fullmatch(bq_inner)
            )
            continue
        if in_blockquote:
            if (
                _BLOCK_ATX_HEADING_RE.match(stripped)
                or _THEMATIC_BREAK_RE.fullmatch(stripped)
                or _LIST_ITEM_RE.match(stripped)
                or stripped.startswith("|")
            ):
                in_blockquote = False
            else:
                excluded.add(idx)
    return excluded


def _mark_markdown_table_lines(
    tagged_lines: Sequence[tuple[str, bool]],
    indented_code: set[int],
    excluded_blocks: set[int],
) -> set[int]:
    """Identify GFM Markdown table lines (including pipe-free single-cell body rows) via delimiter rows."""
    table_lines: set[int] = set()
    n = len(tagged_lines)
    idx = 0
    while idx < n:
        line, is_fenced = tagged_lines[idx]
        if is_fenced or idx in indented_code or idx in excluded_blocks:
            idx += 1
            continue
        if (
            idx > 0
            and _is_gfm_table_delimiter(line)
            and not tagged_lines[idx - 1][1]
            and (idx - 1) not in indented_code
            and (idx - 1) not in excluded_blocks
            and "|" in tagged_lines[idx - 1][0]
            and tagged_lines[idx - 1][0].strip()
        ):
            table_lines.add(idx - 1)
            table_lines.add(idx)
            j = idx + 1
            while j < n:
                row, row_fenced = tagged_lines[j]
                row_stripped = row.strip()
                if (
                    row_fenced
                    or j in indented_code
                    or j in excluded_blocks
                    or not row_stripped
                    or _BLOCK_ATX_HEADING_RE.match(row_stripped)
                    or row_stripped.startswith(">")
                    or _THEMATIC_BREAK_RE.fullmatch(row_stripped)
                    or _LIST_ITEM_RE.match(row_stripped)
                ):
                    break
                table_lines.add(j)
                j += 1
            idx = j
            continue
        idx += 1
    return table_lines


def _paragraph_code_span_map(
    tagged_lines: Sequence[tuple[str, bool]],
    indented_code: set[int],
    excluded_blocks: set[int],
    table_lines: set[int],
) -> tuple[set[int], dict[int, int], dict[int, list[tuple[int, int]]]]:
    """Scan CommonMark inline code spans within each Markdown block.

    Flushes at fenced blocks, indented code blocks, blockquotes, HTML comments,
    blank lines, ATX headings, thematic breaks, table rows, and list-item starts
    so unmatched backticks in one list item or block never pair across block
    boundaries. Also records ``span_opener_line[idx]`` for lines continuing a
    multiline code span opened by an earlier line in the same block.
    """
    lines_in_span: set[int] = set()
    span_opener_line: dict[int, int] = {}
    line_masked: dict[int, list[tuple[int, int]]] = {}

    def _flush_para(para_indices: list[int]) -> None:
        if not para_indices:
            return
        offsets: list[tuple[int, int, int]] = []
        pos = 0
        parts: list[str] = []
        for idx in para_indices:
            line = tagged_lines[idx][0]
            parts.append(line)
            offsets.append((idx, pos, pos + len(line)))
            pos += len(line) + 1
        para_text = "\n".join(parts)
        for span_start, span_end, _, _ in _scan_inline_code_spans(para_text):
            opener_idx: int | None = None
            for idx, ls, le in offsets:
                if ls <= span_start < le:
                    opener_idx = idx
                    break
            for idx, ls, le in offsets:
                if span_start < ls < span_end:
                    lines_in_span.add(idx)
                    if opener_idx is not None:
                        span_opener_line[idx] = opener_idx
                if span_start < le and span_end > ls:
                    line_masked.setdefault(idx, []).append(
                        (max(span_start, ls) - ls, min(span_end, le) - ls)
                    )

    para: list[int] = []
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        stripped = line.strip()
        if (
            is_fenced
            or idx in indented_code
            or idx in excluded_blocks
            or not stripped
            or _BLOCK_ATX_HEADING_RE.match(stripped)
            or stripped.startswith(">")
            or _THEMATIC_BREAK_RE.fullmatch(stripped)
        ):
            _flush_para(para)
            para = []
            continue
        if stripped.startswith("|") or idx in table_lines:
            _flush_para(para)
            _flush_para([idx])
            para = []
            continue
        if _LIST_ITEM_RE.match(stripped):
            _flush_para(para)
            para = [idx]
            continue
        para.append(idx)
    _flush_para(para)
    return lines_in_span, span_opener_line, line_masked


def _shift_spans(
    spans: Sequence[tuple[int, int]], offset: int, limit: int
) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in spans:
        ns = max(0, s - offset)
        ne = min(limit, e - offset)
        if ns < ne:
            out.append((ns, ne))
    return out


def _normalize_ledger_tag_key(raw_key: str) -> str:
    lowered = " ".join(raw_key.lower().split())
    if lowered in ("claim", "claims"):
        return "claims"
    if lowered in ("blocking", "type"):
        return "blocking"
    if lowered == "claim ledger snapshot":
        return "snapshot"
    if lowered == "scope":
        return "scope"
    if lowered == "sub-agents run":
        return "subagents"
    return lowered


def _claims_val_has_trailing_comma(val: str) -> bool:
    """Return True if *val* ends with a trailing comma (bare or at the end of a code span)."""
    text = val.rstrip()
    if not text:
        return False
    if text.endswith(","):
        return True
    spans = _scan_inline_code_spans(text)
    if spans and spans[-1][1] == len(text):
        return text[spans[-1][2]:spans[-1][3]].rstrip().endswith(",")
    return False


def _iter_metadata_fields(
    tagged_lines: Sequence[tuple[str, bool]],
    *,
    include_header_fields: bool = False,
) -> Iterator[tuple[str, str]]:
    """Yield ``(normalized_key, raw_value)`` pairs from structured Markdown metadata lines.

    Recognizes standalone metadata lines, bullet metadata lines (`-`, `*`, `+`),
    multi-field pipe/semicolon metadata strips, Markdown table rows (e.g. report
    header tables), immediate single-line Markdown soft wraps, comma-wrapped
    claim lists (including commas inside backticks), and indented continuations
    for ``Scope`` / ``Sub-agents run`` headers, while ignoring fenced blocks,
    indented code blocks, single- and multiline inline code spans, blockquotes,
    and prose mentions.
    """
    tag_re = _HEADER_TAG_PREFIX_RE if include_header_fields else _LEDGER_TAG_PREFIX_RE
    n_lines = len(tagged_lines)
    indented_code = _mark_excluded_code_and_comment_lines(tagged_lines)
    excluded_blocks = _mark_blockquote_lines(tagged_lines, indented_code)
    table_lines = _mark_markdown_table_lines(tagged_lines, indented_code, excluded_blocks)
    lines_in_span, span_opener_line, line_masked = _paragraph_code_span_map(
        tagged_lines, indented_code, excluded_blocks, table_lines
    )
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        if is_fenced or idx in indented_code or idx in excluded_blocks or idx in lines_in_span:
            continue
        lead_ws = len(line) - len(line.lstrip())
        stripped = line[lead_ws:].rstrip()
        if not stripped:
            continue
        stripped_spans = _shift_spans(line_masked.get(idx, ()), lead_ws, len(stripped))

        # 1. Markdown table row (with or without outer pipes): recognized in report headers
        #    for snapshot extraction only (never finding evidence tables, Scope, or Sub-agents).
        if stripped.startswith("|") or idx in table_lines:
            if not include_header_fields:
                continue
            for cell in _split_unquoted(stripped, frozenset({"|"}), masked_spans=stripped_spans):
                cell = cell.strip()
                if not cell:
                    continue
                raw_semi = _split_unquoted(cell, frozenset({";"}))
                non_empty_semi = [p.strip() for p in raw_semi if p.strip()]
                m_cell_first = _META_TAG_PREFIX_RE.match(non_empty_semi[0]) if non_empty_semi else None
                cell_first_key = (
                    " ".join(m_cell_first.group(1).lower().split()) if m_cell_first else ""
                )
                if (
                    len(raw_semi) > 1
                    and non_empty_semi
                    and m_cell_first is not None
                    and cell_first_key not in _PROSE_FIELD_KEYS
                    and all(_META_TAG_PREFIX_RE.match(p) for p in non_empty_semi)
                ):
                    cell_segs = non_empty_semi
                else:
                    cell_segs = [cell]
                for seg in cell_segs:
                    m = _LEDGER_TAG_PREFIX_RE.match(seg)
                    if m and _normalize_ledger_tag_key(m.group(1)) == "snapshot":
                        yield ("snapshot", m.group(2).strip())
            continue

        # 2. Metadata / list-item line.
        m_bullet = _LIST_ITEM_RE.match(stripped)
        bullet_len = m_bullet.end() if m_bullet else 0
        body_line = stripped[bullet_len:]
        body_spans = _shift_spans(stripped_spans, bullet_len, len(body_line))
        if include_header_fields:
            m_first = _META_TAG_PREFIX_RE.match(body_line)
            if not m_first:
                continue
            first_key = " ".join(m_first.group(1).lower().split())
            strip_part_re = _META_TAG_PREFIX_RE
            allow_strip = first_key not in _PROSE_FIELD_KEYS
        else:
            # In finding bodies, only allowlisted ledger tags (**Claims**, **Blocking**, **Type**)
            # may start a metadata line — preventing evidence tables or prose fields
            # (e.g. '**Previous review**: F4 | **Claims**: C3') from matching — while permitting
            # sibling metadata fields (e.g. '**Confidence**: high', '**Note**: checked') in strips.
            if not _LEDGER_TAG_PREFIX_RE.match(body_line):
                continue
            strip_part_re = _META_TAG_PREFIX_RE
            allow_strip = True

        raw_pipe = _split_unquoted(body_line, frozenset({"|"}), masked_spans=body_spans)
        non_empty_pipe = [p.strip() for p in raw_pipe if p.strip()]
        raw_semi = _split_unquoted(body_line, frozenset({";"}), masked_spans=body_spans)
        non_empty_semi = [p.strip() for p in raw_semi if p.strip()]
        if (
            allow_strip
            and len(non_empty_pipe) > 1
            and all(strip_part_re.match(p) for p in non_empty_pipe)
        ):
            segments = non_empty_pipe
        elif (
            allow_strip
            and len(non_empty_semi) > 1
            and all(strip_part_re.match(p) for p in non_empty_semi)
        ):
            segments = non_empty_semi
        else:
            segments = [body_line]

        has_non_ledger_header_sibling = False
        if include_header_fields and len(segments) > 1:
            for seg_check in segments:
                mc = _META_TAG_PREFIX_RE.match(seg_check)
                if mc and _normalize_ledger_tag_key(mc.group(1)) not in (
                    "scope",
                    "subagents",
                    "snapshot",
                ):
                    has_non_ledger_header_sibling = True
                    break

        for seg in segments:
            m = tag_re.match(seg)
            if not m:
                continue
            key = _normalize_ledger_tag_key(m.group(1))
            val = m.group(2).strip()
            if len(segments) == 1:
                next_idx = idx + 1
                if key in ("scope", "subagents"):
                    # Fold indented continuations (including sub-bullets such as '- focus: C1',
                    # '- **Coverage**: focused review of C1', or '- **Skipped**: Bioinformatics')
                    # and unindented paragraph soft wraps (such as '(focus: C1)').
                    while next_idx < n_lines:
                        next_line, next_fenced = tagged_lines[next_idx]
                        if (
                            next_fenced
                            or next_idx in indented_code
                            or next_idx in excluded_blocks
                            or next_idx in table_lines
                            or next_idx in lines_in_span
                        ):
                            break
                        next_stripped = next_line.strip()
                        if not next_stripped:
                            break
                        is_indented = next_line.startswith((" ", "\t"))
                        if is_indented:
                            if next_stripped.startswith(("**", "#")):
                                break
                        else:
                            if (
                                _SOFT_WRAP_STOP_RE.match(next_stripped)
                                or _META_TAG_PREFIX_RE.match(next_stripped)
                                or next_stripped.startswith("**")
                            ):
                                break
                        val = f"{val} {next_stripped}".strip()
                        next_idx += 1
                elif key == "blocking":
                    # Preserve soft-wrapped Blocking values (including lowercase/parenthetical continuations
                    # like 'no\ndecision yet' or 'no\n(pending)' and wrapped backticked rationale, even when
                    # the value itself starts on the line below '**Blocking**:') without swallowing a
                    # capitalized following sentence such as 'Note.' or 'Details.'.
                    line_cols = _leading_columns(line)
                    consumed_lines = {idx}
                    while next_idx < n_lines:
                        next_line, next_fenced = tagged_lines[next_idx]
                        in_own_span = span_opener_line.get(next_idx) in consumed_lines
                        if (
                            next_fenced
                            or next_idx in indented_code
                            or next_idx in excluded_blocks
                            or next_idx in table_lines
                            or (next_idx in lines_in_span and not in_own_span)
                        ):
                            break
                        next_stripped = next_line.strip()
                        if (
                            not next_stripped
                            or _SOFT_WRAP_STOP_RE.match(next_stripped)
                            or _META_TAG_PREFIX_RE.match(next_stripped)
                        ):
                            break
                        need_cont = (
                            not val
                            or in_own_span
                            or _has_unbalanced_backtick(val, _scan_inline_code_spans(val))
                            or val.count("(") > val.count(")")
                            or next_stripped[0].islower()
                            or next_stripped.startswith("(")
                            or _leading_columns(next_line) > line_cols
                        )
                        if not need_cont:
                            break
                        val = f"{val} {next_stripped}".strip() if val else next_stripped
                        consumed_lines.add(next_idx)
                        next_idx += 1
                else:
                    # Preserve Markdown soft wraps (**Claims:**\nC1) and comma-wrapped claim lists
                    # (including wrapped claims inside a code span opened by this field).
                    consumed_lines = {idx}
                    while next_idx < n_lines:
                        next_line, next_fenced = tagged_lines[next_idx]
                        in_own_span = span_opener_line.get(next_idx) in consumed_lines
                        need_cont = (
                            not val
                            or (
                                key == "claims"
                                and (
                                    _claims_val_has_trailing_comma(val)
                                    or (
                                        in_own_span
                                        and _has_unbalanced_backtick(
                                            val, _scan_inline_code_spans(val)
                                        )
                                    )
                                )
                            )
                        )
                        if not need_cont:
                            break
                        if (
                            next_fenced
                            or next_idx in indented_code
                            or next_idx in excluded_blocks
                            or next_idx in table_lines
                            or (next_idx in lines_in_span and not in_own_span)
                        ):
                            break
                        next_stripped = next_line.strip()
                        if (
                            not next_stripped
                            or _SOFT_WRAP_STOP_RE.match(next_stripped)
                            or _META_TAG_PREFIX_RE.match(next_stripped)
                        ):
                            break
                        val = f"{val} {next_stripped}".strip() if val else next_stripped
                        consumed_lines.add(next_idx)
                        next_idx += 1
                        if key != "claims":
                            break
            elif key in ("scope", "subagents"):
                if has_non_ledger_header_sibling:
                    yield ("ambiguous_compact_header", "true")
                if idx + 1 < n_lines:
                    next_line, next_fenced = tagged_lines[idx + 1]
                    next_stripped = next_line.strip()
                    next_indented = next_line.startswith((" ", "\t"))
                    if (
                        not next_fenced
                        and (idx + 1) not in indented_code
                        and (idx + 1) not in excluded_blocks
                        and (idx + 1) not in table_lines
                        and next_stripped
                        and (
                            (next_indented and not next_stripped.startswith(("**", "#")))
                            or (
                                not next_indented
                                and not _SOFT_WRAP_STOP_RE.match(next_stripped)
                                and not _META_TAG_PREFIX_RE.match(next_stripped)
                                and not next_stripped.startswith("**")
                            )
                        )
                    ):
                        yield ("ambiguous_header_continuation", "true")
            yield (key, val)


def _parse_declared_claims_detailed(raw: str) -> tuple[list[str], bool]:
    """Parse claim IDs from an inline ``**Claims**:`` tag and note whether the final token was unquoted.

    Recognizes balanced CommonMark inline code spans (including padded spans
    such as `` ` C1 ` `` and multi-claim spans such as `` `C1, C2` ``) only
    when delimited by commas, whitespace, or string boundaries, and strips a
    single trailing sentence terminator (``.`` / ``;``) placed *outside* a
    balanced code span (e.g. `` `C1`. ``). Bare trailing punctuation is
    preserved so ingestion can match exact registered IDs like ``C1.`` before
    falling back to sentence-punctuation stripping. Unbalanced backticks,
    dangling trailing commas (bare or inside backticks), and glued suffixes are
    preserved verbatim so ingestion fails closed.
    """
    text = raw.strip()
    if not text:
        return [], False
    spans = _scan_inline_code_spans(text)
    if spans and spans[-1][1] < len(text) and text[spans[-1][1]:].strip() in (".", ";"):
        text = text[:spans[-1][1]].rstrip()
    if not text:
        return [], False
    trailing_comma = _claims_val_has_trailing_comma(text)
    tokens: list[str] = []
    last_from_span = False
    pos = 0
    n = len(text)
    for span_start, span_end, inner_start, inner_end in spans:
        left_ok = span_start == pos or text[span_start - 1] in " \t,"
        right_ok = span_end == n or text[span_end] in " \t,"
        if not (left_ok and right_ok):
            continue
        for tok in re.split(r"[,\s]+", text[pos:span_start]):
            if tok:
                tokens.append(tok)
                last_from_span = False
        inner = text[inner_start:inner_end].strip()
        inner_toks = [tok for tok in re.split(r"[,\s]+", inner) if tok]
        if inner_toks:
            tokens.extend(inner_toks)
        else:
            tokens.append(text[span_start:span_end])
        last_from_span = True
        pos = span_end
    for tok in re.split(r"[,\s]+", text[pos:]):
        if tok:
            tokens.append(tok)
            last_from_span = False
    if trailing_comma:
        tokens.append(",")
        last_from_span = False
    return tokens, (bool(tokens) and not last_from_span)


def _parse_declared_claims(raw: str) -> list[str]:
    """Parse comma/whitespace-separated claim IDs from an inline ``**Claims**:`` tag."""
    return _parse_declared_claims_detailed(raw)[0]


def _parse_blocking_value(raw: str) -> str | None:
    """Parse a ``**Blocking**:`` / ``**Type**:`` value, rejecting dangling backticks and
    uncertain non-blocking prose while allowing parenthetical rationale after affirmative yes."""
    text = raw.strip()
    if not text:
        return None
    spans = _scan_inline_code_spans(text)
    if _has_unbalanced_backtick(text, spans):
        return None
    token: str | None = None
    rest = ""
    if spans and spans[0][0] == 0:
        _, span_end, inner_start, inner_end = spans[0]
        rest = text[span_end:]
        token = text[inner_start:inner_end].strip().lower()
    else:
        m = _BLOCKING_TOKEN_RE.match(text)
        if m:
            token = m.group(1).lower()
            rest = m.group(2)
    if token in ("yes", "true", "epistemic", "blocking"):
        return "epistemic" if (not rest or not re.match(r"[A-Za-z0-9_-]", rest)) else None
    if token in ("no", "false", "hygiene", "todo", "nonblocking", "non-blocking"):
        return "hygiene" if _TRAILING_PUNCT_RE.fullmatch(rest) else None
    return None


def _parse_snapshot_value(raw: str) -> str | None:
    """Parse a ``**Claim ledger snapshot**:`` sha256 digest, rejecting dangling backticks."""
    text = raw.strip()
    if not text:
        return None
    spans = _scan_inline_code_spans(text)
    if _has_unbalanced_backtick(text, spans):
        return None
    if spans and spans[0][0] == 0:
        _, span_end, inner_start, inner_end = spans[0]
        rest = text[span_end:]
        if not _SNAPSHOT_REST_RE.fullmatch(rest):
            return None
        candidate = text[inner_start:inner_end].strip()
        if _SNAPSHOT_HASH_FULL_RE.fullmatch(candidate):
            return candidate
        return None
    m = _SNAPSHOT_HASH_RE.match(text)
    if m:
        return m.group(1)
    return None


def parse_review_report(path: Path, repo_root: Path | None = None) -> list[ParsedFinding]:
    """Validate structure and parse findings from a 6- or 7-category Mycelium `/review` report."""
    findings, _ = _parse_review_report_with_meta(path, repo_root)
    return findings


def _parse_review_report_with_meta(
    path: Path, repo_root: Path | None = None
) -> tuple[list[ParsedFinding], _ReviewReportMeta]:
    """Validate structure, parse findings, and extract metadata from ``<report>.meta.json`` (preferred)
    or legacy Markdown headers/tags outside code fences."""
    if repo_root is not None:
        root_abs: Path | None = Path(os.path.abspath(repo_root))
    else:
        root_abs = None
    try:
        raw_bytes, md_stat, sidecar_target, sidecar_bytes, sc_stat = (
            review_report_meta.read_report_and_optional_sidecar_bytes(path, root=root_abs)
        )
    except review_report_meta.ReviewSidecarError as exc:
        raise ClaimLedgerError(str(exc)) from exc
    md_sha256 = review_report_meta.sha256_bytes(raw_bytes)
    try:
        raw_lines = raw_bytes.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise ClaimLedgerError(f"Invalid UTF-8 in review report {path}: {exc}") from exc

    has_sidecar = sidecar_bytes is not None

    unclosed = fences.unclosed_fence_line(raw_lines)
    if unclosed is not None:
        raise ClaimLedgerError(f"Invalid review report {path}: unclosed code fence at line {unclosed}")
    tagged = list(fences.mark_fenced(raw_lines))

    tally_index = next(
        (idx for idx, (line, is_fenced) in enumerate(tagged) if not is_fenced and line == "## Finding tally"),
        None,
    )
    findings_index = next(
        (idx for idx, (line, is_fenced) in enumerate(tagged) if not is_fenced and line == "## Findings"),
        None,
    )
    if findings_index is None:
        raise ClaimLedgerError(f"Invalid review report {path}: missing '## Findings' section")
    if tally_index is None:
        raise ClaimLedgerError(f"Invalid review report {path}: missing '## Finding tally' section")
    if findings_index > tally_index:
        raise ClaimLedgerError(
            f"Invalid review report {path}: '## Findings' must precede '## Finding tally'"
        )

    header_snapshot: str | None = None
    header_scope: str | None = None
    header_subagents: str | None = None
    ambiguous_header_continuation = False
    ambiguous_compact_header = False
    if not has_sidecar:
        header_end = next(
            (idx for idx, (line, is_fenced) in enumerate(tagged[:findings_index]) if not is_fenced and line.startswith("## ")),
            findings_index,
        )
        header_snapshots_seen: list[str | None] = []
        header_scopes_seen: list[str] = []
        header_subagents_seen: list[str] = []
        for key, val in _iter_metadata_fields(tagged[:header_end], include_header_fields=True):
            if key == "ambiguous_header_continuation":
                ambiguous_header_continuation = True
            elif key == "ambiguous_compact_header":
                ambiguous_compact_header = True
            elif key == "snapshot":
                header_snapshots_seen.append(_parse_snapshot_value(val))
            elif key == "scope" and val:
                header_scopes_seen.append(val)
            elif key == "subagents" and val:
                header_subagents_seen.append(val)
        valid_snaps = {s for s in header_snapshots_seen if s is not None}
        header_snapshot = (
            next(iter(valid_snaps))
            if len(valid_snaps) == 1 and all(s is not None for s in header_snapshots_seen)
            else None
        )
        header_scope = header_scopes_seen[0] if header_scopes_seen else None
        if len(set(header_scopes_seen)) > 1:
            ambiguous_compact_header = True
        header_subagents = header_subagents_seen[0] if header_subagents_seen else None
        if len(set(header_subagents_seen)) > 1:
            ambiguous_compact_header = True
    extra_findings_after_tally = any(
        not is_fenced and line == "## Findings"
        for line, is_fenced in tagged[tally_index + 1:]
    )
    if extra_findings_after_tally:
        raise ClaimLedgerError(
            f"Invalid review report {path}: unexpected '## Findings' section after '## Finding tally'"
        )
    for line, is_fenced in tagged[tally_index + 1:]:
        if is_fenced:
            continue
        m_after = _FINDING_RE.match(line)
        if m_after:
            raise ClaimLedgerError(
                f"Invalid review report {path}: finding F{m_after.group(1)} appears after '## Finding tally'"
            )

    findings: list[ParsedFinding] = []
    ids: list[int] = []
    counts: Counter[tuple[str, str]] = Counter()
    categories_seen: set[str] = set()
    in_findings = False
    category = ""
    severity = ""
    current_id = ""
    current_title = ""
    current_cat = ""
    current_sev = ""
    all_body_lines: list[str] = []
    body_tagged_lines: list[tuple[str, bool]] = []

    def _flush() -> None:
        nonlocal current_id, current_title, current_cat, current_sev, all_body_lines, body_tagged_lines
        if not current_id:
            return
        body = "\n".join(all_body_lines).strip()
        metadata_conflicts: list[str] = []
        declared_claims: list[str] = []
        declared_claims_final_unquoted = False
        declared_kind: str | None = None
        if not has_sidecar:
            claims_entries: list[tuple[list[str], bool]] = []
            blocking_entries: list[str | None] = []
            for key, val in _iter_metadata_fields(body_tagged_lines):
                if key == "claims":
                    claims_entries.append(_parse_declared_claims_detailed(val))
                elif key == "blocking":
                    blocking_entries.append(_parse_blocking_value(val))
            if len(claims_entries) == 1:
                declared_claims, declared_claims_final_unquoted = claims_entries[0]
            elif len(claims_entries) > 1:
                first_ids = claims_entries[0][0]
                if first_ids and all(ids == first_ids for ids, _ in claims_entries[1:]):
                    declared_claims, declared_claims_final_unquoted = claims_entries[0]
                else:
                    metadata_conflicts.append("conflicting_claims_tags")
            if len(blocking_entries) == 1:
                declared_kind = blocking_entries[0]
            elif len(blocking_entries) > 1:
                first_kind = blocking_entries[0]
                if first_kind is not None and all(k == first_kind for k in blocking_entries[1:]):
                    declared_kind = first_kind
                else:
                    metadata_conflicts.append("conflicting_blocking_tags")
        fhash = _sha256_text(
            _canonical_json({
                "id": current_id,
                "title": current_title,
                "category": current_cat,
                "severity": current_sev,
                "body": body,
            })
        )
        findings.append(
            ParsedFinding(
                id=current_id,
                title=current_title,
                category=current_cat,
                severity=current_sev,
                finding_hash=fhash,
                declared_claims=declared_claims,
                declared_claims_final_unquoted=declared_claims_final_unquoted,
                declared_kind=declared_kind,
                metadata_conflicts=metadata_conflicts,
                body=body,
            )
        )
        current_id = ""
        current_title = ""
        current_cat = ""
        current_sev = ""
        all_body_lines = []
        body_tagged_lines = []

    for idx, (line, is_fenced) in enumerate(tagged):
        if idx >= tally_index:
            _flush()
            break
        if is_fenced:
            if current_id:
                all_body_lines.append(line)
                body_tagged_lines.append((line, True))
            continue
        if line == "## Findings":
            in_findings = True
            continue
        if in_findings and line.startswith("## ") and line != "## Findings":
            _flush()
            in_findings = False
            category = ""
            severity = ""
            continue
        if not in_findings:
            m_out = _FINDING_RE.match(line)
            if m_out:
                raise ClaimLedgerError(
                    f"Invalid review report {path}: finding F{m_out.group(1)} appears outside '## Findings'"
                )
            continue
        if line.startswith("### ") and not line.startswith("#### "):
            _flush()
            category = line[4:].strip()
            categories_seen.add(category)
            severity = ""
            continue
        if line in ("#### Major", "#### Minor"):
            _flush()
            severity = line[5:].strip()
            continue
        m = _FINDING_RE.match(line)
        if m:
            _flush()
            if not category or severity not in ("Major", "Minor"):
                raise ClaimLedgerError(
                    f"Invalid review report {path}: finding F{m.group(1)} lacks category/severity context"
                )
            ids.append(int(m.group(1)))
            counts[(category, severity)] += 1
            current_id = f"F{m.group(1)}"
            current_title = m.group(2).strip()
            current_cat = category
            current_sev = severity.lower()
            continue
        if current_id:
            all_body_lines.append(line)
            body_tagged_lines.append((line, False))

    _flush()

    if ids != list(range(1, len(ids) + 1)):
        observed = ", ".join(f"F{num}" for num in ids) or "none"
        raise ClaimLedgerError(
            f"Invalid review report {path}: finding IDs must be unique and consecutive from F1 "
            f"in top-to-bottom order (got {observed})"
        )
    unexpected_cats = sorted(categories_seen - EXPECTED_REVIEW_CATEGORIES)
    if unexpected_cats:
        raise ClaimLedgerError(
            f"Invalid review report {path}: unexpected finding categories: {', '.join(unexpected_cats)}"
        )

    tally: dict[str, tuple[int, int, int]] = {}
    for idx in range(tally_index + 1, len(tagged)):
        line, is_fenced = tagged[idx]
        if is_fenced:
            continue
        if line.startswith("## "):
            break
        mt = _TABLE_ROW_RE.match(line)
        if not mt:
            continue
        cells = [_clean_tally_cell(c) for c in mt.group(1).split("|")]
        if len(cells) != 4 or cells[0] in {"Category", "---"} or set(cells[0]) <= {"-", ":"}:
            continue
        if cells[0] in tally:
            raise ClaimLedgerError(f"Invalid review report {path}: duplicate tally row for {cells[0]!r}")
        try:
            tally[cells[0]] = (int(cells[1]), int(cells[2]), int(cells[3]))
        except ValueError as exc:
            raise ClaimLedgerError(
                f"Invalid review report {path}: non-numeric tally row for {cells[0]!r}"
            ) from exc

    unexpected_rows = sorted(set(tally) - EXPECTED_REVIEW_CATEGORIES - {"Total"})
    if unexpected_rows:
        raise ClaimLedgerError(
            f"Invalid review report {path}: unexpected tally rows: {', '.join(unexpected_rows)}"
        )

    if has_sidecar:
        required_categories = set(EXPECTED_REVIEW_CATEGORIES)
    else:
        required_categories = set(CORE_REVIEW_CATEGORIES)
        if (
            "Empirical claims & results" in categories_seen
            or "Empirical claims & results" in tally
        ):
            required_categories.add("Empirical claims & results")
    missing_rows = sorted(required_categories - set(tally))
    if missing_rows:
        raise ClaimLedgerError(
            f"Invalid review report {path}: missing category tally rows: {', '.join(missing_rows)}"
        )

    expected_total = (
        sum(v for (_, sev), v in counts.items() if sev == "Major"),
        sum(v for (_, sev), v in counts.items() if sev == "Minor"),
        len(ids),
    )
    if tally.get("Total") != expected_total:
        raise ClaimLedgerError(
            f"Invalid review report {path}: global tally {tally.get('Total')} does not match findings {expected_total}"
        )
    for cat in sorted(required_categories):
        expected = (
            counts[(cat, "Major")],
            counts[(cat, "Minor")],
            counts[(cat, "Major")] + counts[(cat, "Minor")],
        )
        if tally.get(cat) != expected:
            raise ClaimLedgerError(
                f"Invalid review report {path}: category tally for {cat!r} {tally.get(cat)} does not match {expected}"
            )

    sidecar_meta: review_report_meta.ReviewSidecarMeta | None = None
    sidecar_sha256: str | None = None
    sidecar_mtime_ns: int | None = None
    if has_sidecar:
        assert sidecar_bytes is not None and sc_stat is not None
        md_descriptors = [
            review_report_meta.MarkdownFindingDescriptor(
                id=pf.id, category=pf.category, severity=pf.severity
            )
            for pf in findings
        ]
        cat_totals = {
            cat: counts[(cat, "Major")] + counts[(cat, "Minor")]
            for cat in EXPECTED_REVIEW_CATEGORIES
        }
        try:
            sidecar_meta, sidecar_sha256, _ = review_report_meta.validate_sidecar_bytes(
                sidecar_bytes,
                sidecar_path=sidecar_target,
                report_sha256=md_sha256,
                md_findings=md_descriptors,
                category_counts=cat_totals,
                allow_unsealed=False,
            )
        except review_report_meta.ReviewSidecarError as exc:
            raise ClaimLedgerError(str(exc)) from exc
        sidecar_mtime_ns = sc_stat.st_mtime_ns
        header_snapshot = sidecar_meta.snapshot
        for pf, sf in zip(findings, sidecar_meta.findings):
            pf.declared_claims = list(sf.claims)
            pf.declared_claims_final_unquoted = False
            pf.declared_kind = (
                "epistemic" if sf.blocking is True else ("hygiene" if sf.blocking is False else None)
            )
            pf.is_boundary = sf.boundary
            pf.finding_hash = _sha256_text(
                _canonical_json({
                    "id": pf.id,
                    "title": pf.title,
                    "category": pf.category,
                    "severity": pf.severity,
                    "body": pf.body,
                    "sidecar_claims": list(sf.claims),
                    "sidecar_blocking": sf.blocking,
                    "sidecar_boundary": sf.boundary,
                })
            )

    report_meta = _ReviewReportMeta(
        snapshot=header_snapshot,
        scope=header_scope,
        subagents_run=header_subagents,
        ambiguous_header_continuation=ambiguous_header_continuation,
        ambiguous_compact_header=ambiguous_compact_header,
        has_empirical_category="Empirical claims & results" in required_categories,
        empirical_finding_count=(
            counts[("Empirical claims & results", "Major")]
            + counts[("Empirical claims & results", "Minor")]
        ),
        sidecar=sidecar_meta,
        report_sha256=md_sha256,
        sidecar_sha256=sidecar_sha256,
        report_mtime_ns=md_stat.st_mtime_ns,
        sidecar_mtime_ns=sidecar_mtime_ns,
    )
    return findings, report_meta


def parse_bind_specs(bind_args: list[str]) -> dict[str, tuple[list[str], str, str | None]]:
    """Parse `--bind F4=C7,C8:epistemic[:refutes=a1]` or `--bind F15=:hygiene`."""
    out: dict[str, tuple[list[str], str, str | None]] = {}
    for raw in bind_args:
        if "=" not in raw:
            raise ClaimLedgerError(f"Invalid --bind spec {raw!r}; expected F_ID=CLAIMS:epistemic|hygiene")
        fid, rhs = raw.split("=", 1)
        fid = fid.strip()
        parts = rhs.split(":")
        claims_part = parts[0].strip()
        kind = parts[1].strip().lower() if len(parts) >= 2 and parts[1].strip() else "epistemic"
        if kind not in FINDING_KINDS:
            raise ClaimLedgerError(f"Invalid kind {kind!r} in --bind {raw!r}")
        refutes = None
        for extra in parts[2:]:
            if extra.startswith("refutes="):
                refutes = extra.split("=", 1)[1].strip() or None
        cids = [c.strip() for c in claims_part.split(",") if c.strip()]
        if kind == "epistemic" and not cids:
            raise ClaimLedgerError(
                f"Invalid --bind {raw!r}: epistemic binding requires at least one claim ID "
                "(use ':hygiene' for targetless TODOs)"
            )
        out[fid] = (cids, kind, refutes)
    return out


def _transitive_claim_artifacts(
    claim: Claim, ledger: ClaimLedger, repo_root: Path | None = None
) -> list[str]:
    """Collect all repo-relative artifact paths owned by `claim` and its transitive upstream claims."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim.id]
    paths: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        if cur.report:
            paths.add(cur.report)
        paths.update(cur.scripts)
        paths.update(cur.tables)
        paths.update(cur.checks)
        paths.update(cur.value_files)
        if (
            repo_root is not None
            and ledger.provenance_mode(cur) != "advisory"
            and hasattr(claim_provenance_verifier, "discover_claim_value_files")
        ):
            paths.update(claim_provenance_verifier.discover_claim_value_files(cur, ledger, repo_root))
        for aid in cur.data_assets:
            a = ledger.data_assets.get(aid)
            if a and a.path:
                paths.add(a.path)
        stack.extend(cur.depends_on_claims)
    return sorted(paths)


def _artifacts_newer_than(paths: list[str], repo_root: Path, review_mtime_ns: int) -> list[str]:
    """Return repo-relative paths modified strictly after `review_mtime_ns`."""
    newer: list[str] = []
    for rel in sorted(set(paths)):
        try:
            p = _resolve_contained_path(rel, repo_root)
        except UnsafePathError:
            continue  # reported as missing:unsafe_path on the claims that use it
        if p.is_file():
            try:
                st = _check_regular_file(p, "artifact")
            except ClaimLedgerError:
                continue  # reported as missing:unreadable: on the claims that use it
            if st.st_mtime_ns > review_mtime_ns:
                newer.append(rel)
    return newer


def _all_ledger_artifacts(ledger: ClaimLedger, repo_root: Path | None = None) -> list[str]:
    paths: set[str] = set()
    for c in ledger.claims:
        if c.report:
            paths.add(c.report)
        paths.update(c.scripts)
        paths.update(c.tables)
        paths.update(c.checks)
        paths.update(c.value_files)
        if (
            repo_root is not None
            and ledger.provenance_mode(c) != "advisory"
            and hasattr(claim_provenance_verifier, "discover_claim_value_files")
        ):
            paths.update(claim_provenance_verifier.discover_claim_value_files(c, ledger, repo_root))
    for a in ledger.data_assets.values():
        if a.path:
            paths.add(a.path)
    return sorted(paths)


def _claim_has_ledger_only_evidence(claim: Claim, ledger: ClaimLedger) -> bool:
    """Return True when `claim` (or an upstream premise) relies on evidence stored only inside claims.json."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim.id]
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        if not cur.report:
            return True
        if cur.assumptions:
            return True
        for aid in cur.data_assets:
            a = ledger.data_assets.get(aid)
            if a and not a.path:
                return True
        stack.extend(cur.depends_on_claims)
    return False


def ingest_review(
    ledger: ClaimLedger,
    review_path: Path,
    repo_root: Path,
    *,
    bindings: dict[str, tuple[list[str], str, str | None]] | None = None,
    clear_claims: list[str] | None = None,
    is_full_review: bool = False,
    reviewed_at: str | None = None,
    expected_snapshot: str | None = None,
    hygiene_waived_by: str | None = None,
    require_sidecar: bool = False,
) -> dict[str, Any]:
    """Validate and bind findings from a Mycelium `/review` report and stamp cleared hashes."""
    root_abs = Path(os.path.abspath(repo_root))
    waiver_signer = (
        validate_human_signer(hygiene_waived_by, action="epistemic-hygiene waiver")
        if hygiene_waived_by is not None
        else None
    )
    target_rev, rev_rel = _require_contained_regular_file(review_path, root_abs, "review report")
    file_cache: dict[Path, str] = {}
    report_cache: dict[Path, list[tuple[str, bool]]] = {}

    parsed, report_meta = _parse_review_report_with_meta(target_rev, root_abs)
    if require_sidecar and report_meta.sidecar is None:
        raise ClaimLedgerError(
            f"Missing required review sidecar {review_report_meta.sidecar_path_for(target_rev)}"
        )
    if report_meta.sidecar is not None and report_meta.sidecar_sha256 is not None:
        rev_hash = _sha256_text(
            _canonical_json({
                "report_sha256": report_meta.report_sha256,
                "sidecar_sha256": report_meta.sidecar_sha256,
            })
        )
        rev_mtime_ns = min(
            report_meta.report_mtime_ns,
            report_meta.sidecar_mtime_ns if report_meta.sidecar_mtime_ns is not None else report_meta.report_mtime_ns,
        )
    else:
        rev_hash = report_meta.report_sha256
        rev_mtime_ns = report_meta.report_mtime_ns
    header_snapshot = report_meta.snapshot
    if expected_snapshot and header_snapshot and expected_snapshot != header_snapshot:
        raise ClaimLedgerError(
            f"--snapshot {expected_snapshot} conflicts with review report header snapshot {header_snapshot}"
        )
    # Only the snapshot written into the review report when the review was produced shows
    # which evidence the review saw. --snapshot cross-checks that header and never stands
    # in for it: a snapshot taken after the code changed would otherwise clear claims
    # against code no reviewer read.
    snap_id = header_snapshot
    if snap_id is not None:
        missing_snapshot_reason = ""
    elif expected_snapshot:
        missing_snapshot_reason = (
            "missing_review_snapshot:the review report has no '**Claim ledger snapshot:** <sha256>' "
            "header, and --snapshot alone cannot show what the review saw; re-run the review with the "
            "snapshot from plan-review --write (taken before the review) in its header"
        )
    else:
        missing_snapshot_reason = (
            "missing_review_snapshot:embed '**Claim ledger snapshot:** <sha256>' from plan-review "
            "--write, taken before the review ran, in the review report header"
        )
    mismatch_hint = " (evidence changed after the review; re-run the review, do not take a new snapshot)"

    bind_map = bindings or {}
    parsed_by_id = {pf.id: pf for pf in parsed}
    unknown_binds = sorted(set(bind_map) - set(parsed_by_id))
    if unknown_binds:
        raise ClaimLedgerError(
            f"--bind references finding(s) not present in {rev_rel}: {', '.join(unknown_binds)}"
        )

    cmap = ledger.claim_map()
    clear_set = set(clear_claims or [])
    for cid in clear_set:
        if cid not in cmap:
            raise ClaimLedgerError(f"--clear references unknown claim {cid!r}")

    # Preflight all --bind specs before mutating the ledger.
    for fid, (target_claims, kind, refutes) in bind_map.items():
        pf = parsed_by_id[fid]
        if kind == "hygiene" and requires_epistemic_hygiene_waiver(pf.severity, pf.category):
            if waiver_signer is None:
                raise ClaimLedgerError(
                    f"Cannot triage Major {pf.category!r} finding {pf.id} as hygiene without "
                    "explicit human waiver (--waive-hygiene-by \"<Human Name>\"); bind it as "
                    f"epistemic (--bind {pf.id}=<claim>:epistemic) or obtain human sign-off"
                )
        for cid in target_claims:
            if cid not in cmap:
                raise ClaimLedgerError(f"Binding for {fid} references unknown claim {cid!r}")
            if refutes and not any(a.id == refutes for a in cmap[cid].assumptions):
                raise ClaimLedgerError(
                    f"Binding for {fid} on {cid}: refutes unknown assumption {refutes!r}"
                )

    ts = reviewed_at or utc_now_iso()
    stored_by_fid: dict[str, list[tuple[str, FindingLink]]] = defaultdict(list)
    for c in ledger.claims:
        for f in c.findings:
            if f.review_report == rev_rel:
                stored_by_fid[f.id].append((c.id, f))

    existing_hygiene_by_key = {
        (h.get("review_report"), h.get("id")): h for h in ledger.hygiene_todos
    }

    def _has_existing_epistemic_hygiene_clearance(pf: ParsedFinding) -> bool:
        prev_h = existing_hygiene_by_key.get((rev_rel, pf.id))
        if prev_h is not None and prev_h.get("finding_hash") == pf.finding_hash:
            if str(prev_h.get("status") or "open").strip().lower() == "resolved":
                return True
            if has_valid_hygiene_waiver(
                prev_h.get("waived_by"), prev_h.get("waived_finding_hash"), pf.finding_hash
            ):
                return True
        for _, f in stored_by_fid.get(pf.id, []):
            if f.kind == "hygiene" and f.finding_hash == pf.finding_hash:
                if f.status == "resolved" or has_valid_hygiene_waiver(
                    f.waived_by, f.waived_finding_hash, pf.finding_hash
                ):
                    return True
        return False

    def _should_preserve_stored_hygiene(pf: ParsedFinding) -> bool:
        prev_h = existing_hygiene_by_key.get((rev_rel, pf.id))
        if prev_h is None or prev_h.get("finding_hash") != pf.finding_hash:
            return False
        if str(prev_h.get("status") or "open").strip().lower() == "resolved":
            return True
        if not bool(prev_h.get("explicit_bind")):
            return False
        if not requires_epistemic_hygiene_waiver(pf.severity, pf.category):
            return True
        return has_valid_hygiene_waiver(
            prev_h.get("waived_by"), prev_h.get("waived_finding_hash"), pf.finding_hash
        )

    def _resolve_inline_claims(pf: ParsedFinding) -> list[str]:
        if not pf.declared_claims:
            return []
        resolved = list(pf.declared_claims)
        if pf.declared_claims_final_unquoted:
            last = resolved[-1]
            if last not in cmap and len(last) >= 2 and last[-1] in ".;" and last[:-1] in cmap:
                resolved[-1] = last[:-1]
        return resolved

    # Preflight retained bindings and inline claim IDs before mutating the ledger.
    for pf in parsed:
        if pf.id in bind_map:
            continue
        stored_links = stored_by_fid.get(pf.id, [])
        if any(f.explicit_bind for _, f in stored_links):
            for cid, f in stored_links:
                if f.explicit_bind and f.refutes_assumption:
                    if not any(a.id == f.refutes_assumption for a in cmap[cid].assumptions):
                        raise ClaimLedgerError(
                            f"Retained binding for {pf.id} on {cid}: refutes unknown assumption "
                            f"{f.refutes_assumption!r} (rebind with --bind)"
                        )
            continue
        if _should_preserve_stored_hygiene(pf):
            continue
        if pf.metadata_conflicts:
            raise ClaimLedgerError(
                f"Finding {pf.id} in {rev_rel} has conflicting inline metadata "
                f"({', '.join(pf.metadata_conflicts)}); disambiguate the finding body or "
                f"bind explicitly with --bind {pf.id}=<CLAIM_ID>:epistemic (or :hygiene)"
            )
        if pf.declared_claims or pf.declared_kind:
            eff_kind = pf.declared_kind or ("epistemic" if pf.severity == "major" else "hygiene")
            if (
                eff_kind == "hygiene"
                and requires_epistemic_hygiene_waiver(pf.severity, pf.category)
                and not _has_existing_epistemic_hygiene_clearance(pf)
            ):
                eff_kind = "epistemic"
            unknown_inline = [c for c in _resolve_inline_claims(pf) if c not in cmap]
            if unknown_inline:
                raise ClaimLedgerError(
                    f"Finding {pf.id} in {rev_rel} references unknown claim ID(s): {', '.join(unknown_inline)}"
                )
        elif stored_links:
            for cid, f in stored_links:
                if f.refutes_assumption and not any(
                    a.id == f.refutes_assumption for a in cmap[cid].assumptions
                ):
                    raise ClaimLedgerError(
                        f"Retained binding for {pf.id} on {cid}: refutes unknown assumption "
                        f"{f.refutes_assumption!r} (rebind with --bind)"
                    )

    attached: list[dict[str, Any]] = []
    hygiene_added: list[dict[str, Any]] = []
    unmapped_majors: list[dict[str, Any]] = []
    existing_unmapped = {u["id"]: u for u in ledger.unmapped_findings if u["review_report"] == rev_rel}
    still_unmapped: list[dict[str, Any]] = []

    def _record_unmapped(pf: ParsedFinding) -> None:
        unmapped_majors.append({"id": pf.id, "category": pf.category, "title": pf.title})
        item = existing_unmapped.get(pf.id) or {"id": pf.id, "review_report": rev_rel}
        item.update({
            "severity": pf.severity,
            "category": pf.category,
            "summary": pf.title,
            "finding_hash": pf.finding_hash,
            "status": "open",
        })
        still_unmapped.append(item)

    def _drop_hygiene_todo(fid: str) -> None:
        key = (rev_rel, fid)
        if key in existing_hygiene_by_key:
            ledger.hygiene_todos = [
                h for h in ledger.hygiene_todos
                if not (h.get("review_report") == rev_rel and h.get("id") == fid)
            ]
            existing_hygiene_by_key.pop(key, None)

    def _detach_stored_links(fid: str) -> None:
        for old_cid, _ in stored_by_fid.get(fid, []):
            old_claim = cmap[old_cid]
            old_claim.findings = [
                f for f in old_claim.findings
                if not (f.id == fid and f.review_report == rev_rel)
            ]

    for pf in parsed:
        stored_links = stored_by_fid.get(pf.id, [])
        has_explicit_stored = any(f.explicit_bind for _, f in stored_links)
        is_explicit_now = False
        explicit_waiver_now = False
        reconcile_superseded = False

        if pf.id in bind_map:
            target_claims, kind, refutes = bind_map[pf.id]
            target_specs = [(cid, kind, refutes) for cid in target_claims]
            is_explicit_now = True
            explicit_waiver_now = waiver_signer is not None
            reconcile_superseded = True
        elif has_explicit_stored:
            # Preserve explicit --bind overrides across re-ingestion until explicitly rebound.
            target_specs = [(cid, f.kind, f.refutes_assumption) for cid, f in stored_links if f.explicit_bind]
            kind = target_specs[0][1]
            is_explicit_now = True
        elif _should_preserve_stored_hygiene(pf):
            # Preserve explicit targetless --bind F<n>=:hygiene (and resolved legacy targetless
            # hygiene entries) across unchanged re-ingestion even if the report has inline tags.
            continue
        elif pf.declared_claims or pf.declared_kind:
            kind = pf.declared_kind or ("epistemic" if pf.severity == "major" else "hygiene")
            if (
                kind == "hygiene"
                and requires_epistemic_hygiene_waiver(pf.severity, pf.category)
                and not _has_existing_epistemic_hygiene_clearance(pf)
            ):
                # Inline **Blocking:** no cannot silently downgrade a Major epistemic finding;
                # waivers apply only when explicitly selected via --bind ...:hygiene.
                kind = "epistemic"
            target_claims = [c for c in _resolve_inline_claims(pf) if c in cmap]
            if kind == "epistemic" and not target_claims:
                _drop_hygiene_todo(pf.id)
                if stored_links:
                    _detach_stored_links(pf.id)
                _record_unmapped(pf)
                continue
            target_specs = [(cid, kind, None) for cid in target_claims]
            reconcile_superseded = True
        elif stored_links and report_meta.sidecar is None:
            target_specs = [(cid, f.kind, f.refutes_assumption) for cid, f in stored_links]
            kind = stored_links[0][1].kind
        else:
            if stored_links and report_meta.sidecar is not None:
                # Sidecar explicitly cleared claims/blocking without an explicit --bind override;
                # detach stale auto-derived links instead of silently reusing them.
                _detach_stored_links(pf.id)
            prev_h = existing_hygiene_by_key.get((rev_rel, pf.id))
            same_hash = prev_h is not None and prev_h.get("finding_hash") == pf.finding_hash
            if same_hash and requires_epistemic_hygiene_waiver(pf.severity, pf.category):
                prev_status = str(prev_h.get("status") or "open").strip().lower()
                triaged_as_hygiene = (
                    prev_status == "resolved"
                    or has_valid_hygiene_waiver(
                        prev_h.get("waived_by"),
                        prev_h.get("waived_finding_hash"),
                        pf.finding_hash,
                    )
                )
            else:
                triaged_as_hygiene = same_hash
            if prev_h is not None and not same_hash:
                _drop_hygiene_todo(pf.id)
            if pf.severity == "major" and not triaged_as_hygiene:
                _record_unmapped(pf)
            continue

        if reconcile_superseded and stored_links:
            new_target_set = {cid for cid, _, _ in target_specs}
            for old_cid, _ in stored_links:
                if old_cid not in new_target_set:
                    old_claim = cmap[old_cid]
                    old_claim.findings = [
                        f for f in old_claim.findings
                        if not (f.id == pf.id and f.review_report == rev_rel)
                    ]

        if kind == "hygiene" and not target_specs:
            key = (rev_rel, pf.id)
            prev_h = existing_hygiene_by_key.get(key)
            needs_waiver = requires_epistemic_hygiene_waiver(pf.severity, pf.category)
            if prev_h is None:
                item: dict[str, Any] = {
                    "id": pf.id,
                    "severity": pf.severity,
                    "category": pf.category,
                    "summary": pf.title,
                    "review_report": rev_rel,
                    "status": "open",
                    "finding_hash": pf.finding_hash,
                }
                if is_explicit_now:
                    item["explicit_bind"] = True
                if needs_waiver and explicit_waiver_now and waiver_signer is not None:
                    item["waived_by"] = waiver_signer
                    item["waived_at"] = ts
                    item["waived_finding_hash"] = pf.finding_hash
                ledger.hygiene_todos.append(item)
                existing_hygiene_by_key[key] = item
                hygiene_added.append(item)
            elif prev_h.get("finding_hash") != pf.finding_hash:
                prev_h["severity"] = pf.severity
                prev_h["category"] = pf.category
                prev_h["summary"] = pf.title
                prev_h["finding_hash"] = pf.finding_hash
                prev_h["status"] = "open"
                if is_explicit_now:
                    prev_h["explicit_bind"] = True
                else:
                    prev_h.pop("explicit_bind", None)
                if needs_waiver and explicit_waiver_now and waiver_signer is not None:
                    prev_h["waived_by"] = waiver_signer
                    prev_h["waived_at"] = ts
                    prev_h["waived_finding_hash"] = pf.finding_hash
                else:
                    prev_h.pop("waived_by", None)
                    prev_h.pop("waived_at", None)
                    prev_h.pop("waived_finding_hash", None)
                hygiene_added.append(prev_h)
            else:
                if is_explicit_now:
                    prev_h["explicit_bind"] = True
                if needs_waiver and explicit_waiver_now and waiver_signer is not None:
                    prev_h["waived_by"] = waiver_signer
                    prev_h["waived_at"] = ts
                    prev_h["waived_finding_hash"] = pf.finding_hash
            continue

        _drop_hygiene_todo(pf.id)
        for cid, link_kind, link_refutes in target_specs:
            claim = cmap[cid]
            needs_waiver = (
                link_kind == "hygiene"
                and requires_epistemic_hygiene_waiver(pf.severity, pf.category)
            )
            apply_waiver_here = needs_waiver and explicit_waiver_now and waiver_signer is not None
            existing = next(
                (f for f in claim.findings if f.id == pf.id and f.review_report == rev_rel),
                None,
            )
            if existing is None:
                claim.findings.append(
                    FindingLink(
                        id=pf.id,
                        summary=pf.title,
                        severity=pf.severity,
                        kind=link_kind,
                        status="open",
                        review_report=rev_rel,
                        review_hash=rev_hash,
                        category=pf.category,
                        refutes_assumption=link_refutes,
                        finding_hash=pf.finding_hash,
                        explicit_bind=is_explicit_now,
                        waived_by=waiver_signer if apply_waiver_here else None,
                        waived_at=ts if apply_waiver_here else None,
                        waived_finding_hash=pf.finding_hash if apply_waiver_here else None,
                    )
                )
            else:
                changed = (
                    existing.finding_hash != pf.finding_hash
                    or existing.kind != link_kind
                    or existing.refutes_assumption != link_refutes
                )
                existing.summary = pf.title
                existing.severity = pf.severity
                existing.review_hash = rev_hash
                existing.category = pf.category
                existing.kind = link_kind
                existing.refutes_assumption = link_refutes
                existing.finding_hash = pf.finding_hash
                existing.explicit_bind = is_explicit_now
                if apply_waiver_here:
                    existing.waived_by = waiver_signer
                    existing.waived_at = ts
                    existing.waived_finding_hash = pf.finding_hash
                elif changed or not needs_waiver:
                    existing.waived_by = None
                    existing.waived_at = None
                    existing.waived_finding_hash = None
                if changed:
                    # Reopen revised/reused finding IDs rather than inheriting old resolutions.
                    existing.status = "open"
                    existing.resolved_note = None
                    existing.accepted_assumption = None
            attached.append({"finding_id": pf.id, "claim_id": cid, "kind": link_kind, "severity": pf.severity})

    # Retire any targetless hygiene TODOs from this review whose ID disappeared from the report.
    ledger.hygiene_todos = [
        h for h in ledger.hygiene_todos
        if not (h.get("review_report") == rev_rel and h.get("id") not in parsed_by_id)
    ]

    # Replace this review's unmapped entries: triaged or deleted findings drop out.
    ledger.unmapped_findings = [
        u for u in ledger.unmapped_findings if u["review_report"] != rev_rel
    ] + still_unmapped
    unmapped_block = (
        _unmapped_reasons(ledger.unmapped_findings)
        + _unwaived_hygiene_reasons(_unwaived_hygiene_majors(ledger.hygiene_todos))
    )

    prior_review = ledger.ingested_reviews.get(rev_hash)
    pinned_evidence: dict[str, str] = (
        dict(prior_review.get("evidence_hashes") or {}) if prior_review else {}
    )
    pinned_full_hash: str | None = (
        str(prior_review["full_snapshot_hash"])
        if prior_review and prior_review.get("full_snapshot_hash")
        else None
    )
    plan_snap = ledger.review_snapshots.get(snap_id) if snap_id else None

    cleared_now: list[str] = []
    clear_skipped: list[dict[str, Any]] = []
    verified_evidence: dict[str, str] = {}
    hashed_vf_by_claim: dict[str, dict[str, str | None]] = {}
    value_file_race: dict[str, str] = {}
    ev_pre = evaluate_ledger(
        ledger,
        root_abs,
        _file_cache=file_cache,
        _report_cache=report_cache,
        _include_advisories=False,
        _include_provenance=False,
        _value_file_hashes_out=hashed_vf_by_claim,
    )
    prov_cache: dict[str, Any] | None = None
    tracked_vf_rels: set[str] = {
        vf_rel
        for vf_map in hashed_vf_by_claim.values()
        for vf_rel in vf_map
    }
    for c in ledger.claims:
        tracked_vf_rels.update(c.value_files)

    def _evict_vf_cache() -> None:
        for vf_rel in tracked_vf_rels:
            file_cache.pop(root_abs / vf_rel, None)
            file_cache.pop(Path(os.path.abspath(root_abs / vf_rel)), None)

    if ledger.has_enforcing_provenance():
        prov_cache = _run_provenance_verification(ledger, root_abs, ev_pre.topo_order)
        prov_claims_map = prov_cache.get("claims") or {}
        for cid in ev_pre.topo_order:
            if ledger.provenance_mode(cmap[cid]) == "advisory":
                continue
            prov_vf = (prov_claims_map.get(cid) or {}).get("value_file_hashes")
            if not isinstance(prov_vf, dict):
                continue
            tracked_vf_rels.update(prov_vf.keys())
            eval_vf = {
                k: v for k, v in (hashed_vf_by_claim.get(cid) or {}).items() if v is not None
            }
            if eval_vf != prov_vf:
                value_file_race[cid] = "stale_review:value_file_changed_during_verification"
        # Drop cached value-file digests so post-provenance evaluation re-reads live value files
        # and catches a delete-then-restore or same-mtime swap race between prov_cache and ev_cur.
        _evict_vf_cache()
        post_prov_vf: dict[str, dict[str, str | None]] = {}
        ev_cur = evaluate_ledger(
            ledger,
            root_abs,
            _file_cache=file_cache,
            _report_cache=report_cache,
            _include_advisories=False,
            _provenance_result=prov_cache,
            _value_file_hashes_out=post_prov_vf,
        )
        for cid in ev_cur.topo_order:
            tracked_vf_rels.update((post_prov_vf.get(cid) or {}).keys())
            if ledger.provenance_mode(cmap[cid]) == "advisory":
                continue
            prov_vf = (prov_claims_map.get(cid) or {}).get("value_file_hashes")
            if not isinstance(prov_vf, dict):
                continue
            cur_vf = {k: v for k, v in (post_prov_vf.get(cid) or {}).items() if v is not None}
            if cur_vf != prov_vf:
                value_file_race[cid] = "stale_review:value_file_changed_during_verification"
    else:
        ev_cur = ev_pre

    def _evidence_passes_snapshot_and_mtime(cid: str, cev: ClaimEvaluation, claim: Claim) -> str | None:
        """Return None if `cid` passes review-time snapshot + transitive mtime checks, else skip reason."""
        if cid in value_file_race:
            return value_file_race[cid]
        if prior_review is not None:
            if cid not in pinned_evidence:
                return "stale_review:claim_missing_from_pinned_review"
            if pinned_evidence[cid] != cev.evidence_hash:
                return "stale_review:evidence_changed_since_review_ingested"
            pinned_np = prior_review.get("non_prose_hashes")
            if isinstance(pinned_np, dict) and cid in pinned_np and pinned_np[cid] != cev.non_prose_hash:
                return "stale_review:non_prose_changed_since_review_ingested"
        elif snap_id is not None:
            if plan_snap is not None:
                snap_ev = plan_snap.get("evidence_hashes") or {}
                if cid not in snap_ev or snap_ev[cid] != cev.evidence_hash:
                    return "stale_review:evidence_changed_since_snapshot" + mismatch_hint
                snap_np = plan_snap.get("non_prose_hashes")
                if isinstance(snap_np, dict) and cid in snap_np and snap_np[cid] != cev.non_prose_hash:
                    return "stale_review:non_prose_changed_since_snapshot" + mismatch_hint
            elif snap_id not in (ev_cur.full_snapshot_hash, cev.evidence_hash):
                return "stale_review:snapshot_mismatch" + mismatch_hint
        else:
            return missing_snapshot_reason
        newer_artifacts = _artifacts_newer_than(
            _transitive_claim_artifacts(claim, ledger, root_abs), root_abs, rev_mtime_ns
        )
        if newer_artifacts:
            return f"stale_review:artifact_modified_after_review:{','.join(newer_artifacts)}"
        return None

    sidecar_scope_err_all: str | None = None
    sidecar_focus_cids: set[str] | None = None
    if report_meta.sidecar is not None:
        if report_meta.sidecar.scope.kind == "diff":
            sidecar_scope_err_all = "out_of_scope:incremental_diff_scope"
        elif not _scope_targets_ledger_analysis(
            report_meta.scope, ledger.analysis, sidecar=report_meta.sidecar
        ):
            sidecar_scope_err_all = "out_of_scope:wrong_analysis"
        elif report_meta.sidecar.scope.kind == "scoped":
            sidecar_focus_cids = _extract_scope_focus_claims(
                report_meta.scope, ledger, set(ev_cur.topo_order), sidecar=report_meta.sidecar
            )

    def _sidecar_claim_scope_error(cid: str) -> str | None:
        if sidecar_scope_err_all is not None:
            return sidecar_scope_err_all
        if sidecar_focus_cids is not None and cid not in sidecar_focus_cids:
            return "out_of_scope:not_in_focus"
        return None

    def _same_review_report_path(stored_rel: str | None) -> bool:
        if not stored_rel:
            return False
        if stored_rel == rev_rel:
            return True
        if stored_rel.casefold() != rev_rel.casefold():
            return False
        try:
            stored_target = _resolve_contained_path(stored_rel, root_abs)
            return os.path.samefile(stored_target, target_rev)
        except (UnsafePathError, OSError):
            return False

    # If a sidecar's scope was narrowed (or changed to diff / wrong_analysis), revoke any prior
    # clearance that this exact review report previously stamped on now-out-of-scope claims.
    if report_meta.sidecar is not None:
        revoked_any = False
        for claim_obj in ledger.claims:
            if (
                _same_review_report_path(claim_obj.cleared_by_review)
                and _sidecar_claim_scope_error(claim_obj.id) is not None
            ):
                claim_obj.cleared_hash = None
                claim_obj.cleared_at = None
                claim_obj.cleared_by_review = None
                claim_obj.cleared_by_review_hash = None
                revoked_any = True
        if revoked_any:
            _evict_vf_cache()
            ev_cur = evaluate_ledger(
                ledger,
                root_abs,
                _file_cache=file_cache,
                _report_cache=report_cache,
                _include_advisories=False,
                _provenance_result=prov_cache,
            )

    prior_clear_state: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}
    for cid in ev_cur.topo_order:
        if cid not in clear_set:
            continue
        scope_err = _sidecar_claim_scope_error(cid)
        if scope_err is not None:
            clear_skipped.append({"claim_id": cid, "reason": scope_err})
            continue
        if cleared_now:
            # Evict cached value-file digests so each clear-loop re-evaluation reads live
            # value-file bytes from disk (catching same-mtime replacements mid-loop).
            _evict_vf_cache()
            loop_vf: dict[str, dict[str, str | None]] = {}
            ev_cur = evaluate_ledger(
                ledger,
                root_abs,
                _file_cache=file_cache,
                _report_cache=report_cache,
                _include_advisories=False,
                _provenance_result=prov_cache,
                _value_file_hashes_out=loop_vf,
            )
            for _lcid, _lmap in loop_vf.items():
                tracked_vf_rels.update(_lmap.keys())
            if prov_cache is not None and ledger.provenance_mode(cmap[cid]) != "advisory":
                prov_vf = ((prov_cache.get("claims") or {}).get(cid) or {}).get("value_file_hashes")
                cur_vf = {k: v for k, v in (loop_vf.get(cid) or {}).items() if v is not None}
                if isinstance(prov_vf, dict) and cur_vf != prov_vf:
                    value_file_race[cid] = "stale_review:value_file_changed_during_verification"
        cev = ev_cur.claims[cid]
        claim = cmap[cid]
        freshness_err = _evidence_passes_snapshot_and_mtime(cid, cev, claim)
        if freshness_err is not None:
            clear_skipped.append({"claim_id": cid, "reason": freshness_err})
            continue
        verified_evidence[cid] = cev.evidence_hash

        if unmapped_block:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(unmapped_block)})
            continue
        if cev.open_blockers:
            clear_skipped.append({"claim_id": cid, "reason": f"open_blockers:{','.join(cev.open_blockers)}"})
            continue
        if cev.flagged_assets:
            clear_skipped.append({"claim_id": cid, "reason": f"flagged_assets:{','.join(cev.flagged_assets)}"})
            continue
        missing_reasons = [r for r in cev.reasons if r.startswith("missing:")]
        if missing_reasons:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(missing_reasons)})
            continue
        upstream_bad = [
            r for r in cev.reasons
            if r.startswith(("upstream_open:", "upstream_retracted:", "upstream_conjecture:", "upstream_compromised:"))
        ]
        if upstream_bad:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(upstream_bad)})
            continue
        check_bad = [r for r in cev.reasons if r.startswith(_CHECK_BLOCKING_PREFIXES)]
        if check_bad:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(check_bad)})
            continue
        prov_bad = [r for r in cev.reasons if r.startswith(_PROVENANCE_BLOCKING_PREFIXES)]
        if prov_bad:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(prov_bad)})
            continue

        prior_clear_state[cid] = (
            claim.cleared_hash,
            claim.cleared_at,
            claim.cleared_by_review,
            claim.cleared_by_review_hash,
        )
        claim.cleared_hash = cev.current_hash
        claim.cleared_at = ts
        claim.cleared_by_review = rev_rel
        claim.cleared_by_review_hash = rev_hash
        cleared_now.append(cid)

    _evict_vf_cache()
    final_vf: dict[str, dict[str, str | None]] = {}
    ev_final = evaluate_ledger(
        ledger,
        root_abs,
        _file_cache=file_cache,
        _report_cache=report_cache,
        _include_advisories=False,
        _provenance_result=prov_cache,
        _value_file_hashes_out=final_vf,
    )
    if prov_cache is not None:
        prov_claims_map = prov_cache.get("claims") or {}
        for cid in ev_final.topo_order:
            if ledger.provenance_mode(cmap[cid]) == "advisory":
                continue
            prov_vf = (prov_claims_map.get(cid) or {}).get("value_file_hashes")
            if not isinstance(prov_vf, dict):
                continue
            cur_vf = {k: v for k, v in (final_vf.get(cid) or {}).items() if v is not None}
            if cur_vf != prov_vf:
                value_file_race[cid] = "stale_review:value_file_changed_during_verification"

    # [R5-P2-1 + R6-P2-1] Propagate any value-file race (including on already-standing upstream
    # claims not cleared in this ingest) across the DAG: roll back cleared descendants and drop
    # all tainted claims from `verified_evidence` before pinning or returning.
    raced_or_tainted: set[str] = set(value_file_race.keys())
    if raced_or_tainted:
        rolled_back: set[str] = set()
        for cid in ev_final.topo_order:
            raced_ancestor = next(
                (up for up in cmap[cid].depends_on_claims if up in raced_or_tainted), None
            )
            if cid in raced_or_tainted or raced_ancestor is not None:
                raced_or_tainted.add(cid)
                verified_evidence.pop(cid, None)
                if cid in prior_clear_state:
                    prev_hash, prev_at, prev_rev, prev_rev_hash = prior_clear_state[cid]
                    c_obj = cmap[cid]
                    c_obj.cleared_hash = prev_hash
                    c_obj.cleared_at = prev_at
                    c_obj.cleared_by_review = prev_rev
                    c_obj.cleared_by_review_hash = prev_rev_hash
                    rolled_back.add(cid)
                    reason = (
                        value_file_race[cid]
                        if cid in value_file_race
                        else f"upstream_value_file_race:{raced_ancestor}"
                    )
                    clear_skipped.append({"claim_id": cid, "reason": reason})
        if rolled_back:
            cleared_now = [cid for cid in cleared_now if cid not in rolled_back]
            ev_final = evaluate_ledger(
                ledger,
                root_abs,
                _file_cache=file_cache,
                _report_cache=report_cache,
                _include_advisories=False,
                _provenance_result=prov_cache,
            )

    if prior_review is None:
        # Pin every claim whose evidence this review verifiably saw (within scope when a sidecar
        # defines exact scope), not only the --clear list, so a later re-ingest of the same review
        # can clear a claim once its blockers are resolved.
        for cid in ev_final.topo_order:
            if cid in verified_evidence or cid in raced_or_tainted:
                continue
            if _sidecar_claim_scope_error(cid) is not None:
                continue
            cev_pin = ev_final.claims[cid]
            if _evidence_passes_snapshot_and_mtime(cid, cev_pin, cmap[cid]) is None:
                verified_evidence[cid] = cev_pin.evidence_hash

    full_recorded = False
    full_skipped_reason: str | None = None
    if is_full_review:
        all_artifacts = _all_ledger_artifacts(ledger, root_abs)
        missing_artifacts = []
        for rel in all_artifacts:
            try:
                present = _resolve_contained_path(rel, root_abs).is_file()
            except UnsafePathError:
                present = False
            if not present:
                missing_artifacts.append(rel)
        newer_artifacts = _artifacts_newer_than(all_artifacts, root_abs, rev_mtime_ns)
        full_hdr_err = _check_full_review_eligibility(report_meta, ledger_analysis=ledger.analysis)
        if value_file_race:
            full_skipped_reason = "stale_review:value_file_changed_during_verification"
        elif missing_artifacts:
            full_skipped_reason = f"missing_artifacts:{','.join(missing_artifacts)}"
        elif newer_artifacts:
            full_skipped_reason = f"stale_review:artifact_modified_after_review:{','.join(newer_artifacts)}"
        elif full_hdr_err is not None:
            full_skipped_reason = full_hdr_err
        elif prior_review is not None:
            if pinned_full_hash is None:
                full_skipped_reason = "missing_review_snapshot:prior_review_not_verified_for_full_pass"
            elif pinned_full_hash != ev_final.full_snapshot_hash:
                full_skipped_reason = "stale_review:snapshot_changed_since_review_ingested"
            else:
                ledger.last_full_review_at = ts
                ledger.last_full_review_report = rev_rel
                ledger.last_full_review_hash = ev_final.full_snapshot_hash
                full_recorded = True
        elif snap_id is None:
            full_skipped_reason = missing_snapshot_reason
        elif snap_id != ev_final.full_snapshot_hash:
            full_skipped_reason = "stale_review:snapshot_mismatch"
        else:
            ledger.last_full_review_at = ts
            ledger.last_full_review_report = rev_rel
            ledger.last_full_review_hash = ev_final.full_snapshot_hash
            full_recorded = True

    # Pin ONLY evidence verified by snapshot + freshness checks (never skipped/unverified evidence).
    known_cids = set(ev_final.topo_order)
    if report_meta.sidecar is not None:
        is_diff_scope = report_meta.sidecar.scope.kind == "diff"
    else:
        is_diff_scope = bool(report_meta.scope and _DIFF_SCOPE_RE.search(report_meta.scope.replace("**", "")))
    if full_recorded:
        covered_now = set(ev_final.topo_order)
    elif is_diff_scope or not _scope_targets_ledger_analysis(
        report_meta.scope, ledger.analysis, sidecar=report_meta.sidecar
    ):
        # Commit/PR/diff-only or wrong-analysis reports do not certify live coverage for this ledger.
        covered_now = set()
    else:
        focus_cids = _extract_scope_focus_claims(
            report_meta.scope, ledger, known_cids, sidecar=report_meta.sidecar
        )
        if focus_cids is not None:
            # Explicit focus bounds independent coverage even if --clear names out-of-focus claims.
            covered_now = focus_cids & (set(verified_evidence.keys()) | set(pinned_evidence.keys()))
        else:
            covered_now = set(cleared_now)
            for att in attached:
                pf_att = parsed_by_id.get(att["finding_id"])
                is_bnd = (
                    pf_att.is_boundary
                    if report_meta.sidecar is not None
                    else pf_att.title.lower().startswith("boundary:")
                ) if pf_att is not None else False
                if is_bnd:
                    continue
                if att["claim_id"] in verified_evidence:
                    covered_now.add(att["claim_id"])
            if report_meta.sidecar is not None and report_meta.sidecar.scope.cleared_claims:
                covered_now -= set(report_meta.sidecar.scope.cleared_claims)

    # Unconditionally supersede any prior ingested_reviews records for this same report path
    # (including case-insensitive filesystem aliases, and even when re-ingesting an already-known
    # digest) so correcting or reverting a review/sidecar cannot leave ghost independent-review credit.
    stale_keys = [
        h for h, rec in ledger.ingested_reviews.items()
        if h != rev_hash and _same_review_report_path(rec.get("report"))
    ]
    for stale_h in stale_keys:
        ledger.ingested_reviews.pop(stale_h, None)
    if not full_recorded and _same_review_report_path(ledger.last_full_review_report):
        if prior_review is None or prior_review.get("full_snapshot_hash") != ledger.last_full_review_hash:
            ledger.last_full_review_at = None
            ledger.last_full_review_report = None
            ledger.last_full_review_hash = None

    if prior_review is None and (verified_evidence or full_recorded):
        pinned_cids = (
            list(ev_final.topo_order) if full_recorded else sorted(verified_evidence.keys())
        )
        plan_snap_np = (plan_snap.get("non_prose_hashes") or {}) if plan_snap is not None else {}
        non_prose_verified = (
            full_recorded
            or (snap_id is not None and snap_id == ev_final.full_snapshot_hash)
            or bool(plan_snap_np)
        )
        pinned_rec: dict[str, Any] = {
            "report": rev_rel,
            "ingested_at": ts,
            "evidence_hashes": (
                {cid: ev_final.claims[cid].evidence_hash for cid in ev_final.topo_order}
                if full_recorded
                else dict(verified_evidence)
            ),
            "dispatched_subagents": _header_dispatched_subagents(report_meta),
            "covered_claims": sorted(covered_now),
        }
        if non_prose_verified:
            pinned_rec["non_prose_hashes"] = {
                cid: ev_final.claims[cid].non_prose_hash
                for cid in pinned_cids
                if full_recorded
                or (snap_id is not None and snap_id == ev_final.full_snapshot_hash)
                or cid in plan_snap_np
            }
        if full_recorded:
            pinned_rec["full_snapshot_hash"] = ev_final.full_snapshot_hash
        ledger.ingested_reviews[rev_hash] = pinned_rec
    elif prior_review is not None and covered_now:
        existing_cov = set(prior_review.get("covered_claims") or [])
        prior_review["covered_claims"] = sorted(existing_cov | covered_now)

    return {
        "review_report": rev_rel,
        "review_hash": rev_hash,
        "sidecar_used": report_meta.sidecar is not None,
        "parsed_findings": len(parsed),
        "attached": attached,
        "hygiene_added": hygiene_added,
        "unmapped_majors": unmapped_majors,
        "unmapped_findings_open": len(ledger.unmapped_findings),
        "cleared_claims": cleared_now,
        "clear_skipped": clear_skipped,
        "full_review_recorded": full_recorded,
        "full_review_skipped": full_skipped_reason,
        "graph_hash": ev_final.graph_hash,
        "full_snapshot_hash": ev_final.full_snapshot_hash,
        "state_counts": ev_final.to_dict()["state_counts"],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _resolve_root_and_path(args: argparse.Namespace) -> tuple[Path, Path]:
    root = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    claims_arg = getattr(args, "claims", None)
    path = Path(claims_arg) if claims_arg else (root / DEFAULT_LEDGER_REL)
    if not path.is_absolute():
        path = root / path
    return root, path


def _print_dry_run_note(args: argparse.Namespace) -> None:
    """Say that nothing was saved; on stderr under --json so stdout stays valid JSON."""
    if not args.write:
        note = "  (dry-run; nothing was saved; pass --write to persist updates)"
        print(note, file=sys.stderr if getattr(args, "json", False) else sys.stdout)


def _cmd_init(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    target = Path(os.path.abspath(path))
    root_abs = Path(os.path.abspath(root))
    try:
        rel = target.relative_to(root_abs)
    except ValueError as exc:
        raise ClaimLedgerError(f"claim ledger path escapes repository root: {path}") from exc
    cur = root_abs
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink() or (cur.exists() and not cur.is_dir()):
            raise ClaimLedgerError(f"unsafe non-directory ancestor for claim ledger: {cur}")
    if target.is_symlink():
        raise ClaimLedgerError(f"unsafe symlink target for claim ledger: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with durable_path_lock(target, root=root_abs):
            if target.exists() and not args.force:
                print(
                    f"error: claim ledger already exists at {target} (use --force to overwrite)",
                    file=sys.stderr,
                )
                return 1
            atomic_write_text(
                target,
                _serialize_ledger(ClaimLedger(analysis=args.analysis or "")),
                root=root_abs,
            )
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc
    print(f"initialized {target}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    ev = evaluate_ledger(ledger, root)
    if args.json:
        print(json.dumps(ev.to_dict(), indent=2))
    else:
        print(f"claim_ledger check  analysis={ev.analysis or '(unnamed)'}  graph_hash={ev.graph_hash[:19]}")
        for cid in ev.topo_order:
            c = ev.claims[cid]
            inh = f"  (+{len(c.inherited_assumptions)} inherited)" if c.inherited_assumptions else ""
            deps = f"  [desc={c.descendant_count}]" if c.descendant_count else ""
            print(f"  {cid:<8} {c.effective_state:<11} ({c.declared_state}){deps}{inh}  {c.title}")
            for r in c.reasons:
                print(f"             ! {r}")
        for cw in ev.coverage_warnings:
            print(f"  [coverage] {cw['report']}: untracked conclusion(s) {cw['untracked_conclusions']}")
        for dw in ev.dependency_warnings[:10]:
            print(f"  [dep-warning] {dw['claim_id']}: {dw['message']}")
        if len(ev.dependency_warnings) > 10:
            print(f"  [dep-warning] ... and {len(ev.dependency_warnings) - 10} more (use --json for full list)")
        for lw in ev.lineage_warnings[:5]:
            print(f"  [lineage] {lw['message']}")
        if len(ev.lineage_warnings) > 5:
            print(f"  [lineage] ... and {len(ev.lineage_warnings) - 5} more (use --json for full list)")
        for cw in ev.check_warnings[:5]:
            print(f"  [check] {cw['claim_id']}: {cw['message']}")
        if len(ev.check_warnings) > 5:
            print(f"  [check] ... and {len(ev.check_warnings) - 5} more (use --json for full list)")
        for pc in ev.provenance_contradictions[:5]:
            print(f"  [provenance] {pc['claim_id']}: {pc.get('message', pc.get('code', 'contradiction'))}")
        if len(ev.provenance_contradictions) > 5:
            print(
                f"  [provenance] ... and {len(ev.provenance_contradictions) - 5} more "
                "(use --json or `verify` for full list)"
            )
        nc_prov_warns = [w for w in ev.provenance_warnings if w.get("mode") == "no-contradictions"]
        for pw in nc_prov_warns[:5]:
            print(f"  [provenance-unverified] {pw['claim_id']}: {pw['message']}")
        if len(nc_prov_warns) > 5:
            print(
                f"  [provenance-unverified] ... and {len(nc_prov_warns) - 5} more "
                "(use --json or `verify` for full list)"
            )
        if ev.hygiene_todos:
            print(f"  [hygiene] {len(ev.hygiene_todos)} non-blocking todo item(s)")
        for u in ev.unmapped_findings:
            print(
                f"  [unmapped Major] {u['review_report']}#{u['id']}: {u.get('summary', '')} "
                "(blocks clearing and crystallization until bound or triaged as hygiene)"
            )
        for u in ev.unwaived_hygiene_majors:
            print(
                f"  [unwaived Major] {u.get('review_report', '?')}#{u.get('id', '?')}: "
                f"{u.get('summary', '')} (Major {u.get('category', '')} requires epistemic resolution "
                "or human --waive-hygiene-by sign-off)"
            )
    has_open = any(c.effective_state == "open" for c in ev.claims.values())
    return 1 if has_open or ev.unmapped_findings or ev.unwaived_hygiene_majors else 0


def _cmd_gate_crystallize(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    res = gate_crystallize(ledger, root, args.claim_ids)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for item in res["allowed"]:
            print(f"  ALLOW  {item['claim_id']} ({item['effective_state']})")
            for cav in item["required_caveats"]:
                print(
                    f"           caveat [{cav['origin_claim']}/{cav['id']}, {cav['kind']}, "
                    f"accepted by {cav['accepted_by']}]: {cav['text']}"
                )
        for item in res["blocked"]:
            print(f"  BLOCK  {item['claim_id']} ({item['effective_state']}): {'; '.join(item['reasons'])}")
        for dw in res.get("dependency_warnings", [])[:5]:
            print(f"  [dep-warning] {dw['claim_id']}: {dw['message']}")
        if len(res.get("dependency_warnings", [])) > 5:
            print(f"  [dep-warning] ... and {len(res['dependency_warnings']) - 5} more")
        for lw in res.get("lineage_warnings", [])[:5]:
            print(f"  [lineage] {lw['message']}")
        if len(res.get("lineage_warnings", [])) > 5:
            print(f"  [lineage] ... and {len(res['lineage_warnings']) - 5} more")
        for cw in res.get("check_warnings", [])[:5]:
            print(f"  [check] {cw['claim_id']}: {cw['message']}")
        if len(res.get("check_warnings", [])) > 5:
            print(f"  [check] ... and {len(res['check_warnings']) - 5} more")
        for pc in res.get("provenance_contradictions", [])[:5]:
            print(f"  [provenance] {pc['claim_id']}: {pc.get('message', pc.get('code', 'contradiction'))}")
        if len(res.get("provenance_contradictions", [])) > 5:
            print(f"  [provenance] ... and {len(res['provenance_contradictions']) - 5} more")
        nc_prov_warns = [
            w for w in res.get("provenance_warnings", []) if w.get("mode") == "no-contradictions"
        ]
        for pw in nc_prov_warns[:5]:
            print(f"  [provenance-unverified] {pw['claim_id']}: {pw['message']}")
        if len(nc_prov_warns) > 5:
            print(f"  [provenance-unverified] ... and {len(nc_prov_warns) - 5} more")
    return 0 if res["eligible"] else 1


def _cmd_plan_review(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)

    def _op(ledger: ClaimLedger) -> dict[str, Any]:
        plan = plan_review(
            ledger,
            root,
            analysis_dir=args.analysis_dir,
            full_pass_threshold=args.full_threshold,
        )
        if args.write:
            ev = evaluate_ledger(ledger, root, _include_advisories=False, _include_provenance=False)
            ledger.review_snapshots[ev.full_snapshot_hash] = {
                "created_at": utc_now_iso(),
                "evidence_hashes": {cid: ev.claims[cid].evidence_hash for cid in ev.topo_order},
                "non_prose_hashes": {cid: ev.claims[cid].non_prose_hash for cid in ev.topo_order},
                "full_snapshot_hash": ev.full_snapshot_hash,
            }
        return plan

    _, plan = mutate_ledger(path, root, _op, write=args.write)
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"mode: {plan['mode']}  (skip_fraction={plan['skip_fraction']:.0%}, full_pass_due={plan['full_pass_due']})")
        print(f"  snapshot: {plan['full_snapshot_hash']}")
        print(f"  dirty ({len(plan['dirty_claims'])}):   {', '.join(plan['dirty_claims']) or '(none)'}")
        print(f"  cleared ({len(plan['cleared_claims'])}): {', '.join(plan['cleared_claims']) or '(none)'}")
        if plan["recommended_command"]:
            print(f"  command: {plan['recommended_command']}")
        if plan.get("recommended_dispatch"):
            dispatch = plan["recommended_dispatch"]
            if dispatch == "subagents" and plan.get("unreviewed_dirty_claims"):
                unrev = ", ".join(plan["unreviewed_dirty_claims"])
                print(f"  dispatch: {dispatch} (independent cold-read required for unreviewed claim(s): {unrev})")
            elif dispatch == "verification_re_review":
                print(
                    f"  dispatch: {dispatch} (prior review exists; in-line allowed for prose-only/small fixes, "
                    "sub-agents for substantive code/table edits)"
                )
            else:
                print(f"  dispatch: {dispatch}")
        for u in plan["unmapped_findings"]:
            print(f"  [unmapped Major] {u['review_report']}#{u['id']}: {u.get('summary', '')}")
        for u in plan.get("unwaived_hygiene_majors", []):
            print(f"  [unwaived Major] {u.get('review_report', '?')}#{u.get('id', '?')}: {u.get('summary', '')}")
        for dw in plan.get("dependency_warnings", [])[:5]:
            print(f"  [dep-warning] {dw['claim_id']}: {dw['message']}")
        if len(plan.get("dependency_warnings", [])) > 5:
            print(f"  [dep-warning] ... and {len(plan['dependency_warnings']) - 5} more (use --json for full list)")
        for lw in plan.get("lineage_warnings", [])[:5]:
            print(f"  [lineage] {lw['message']}")
        if len(plan.get("lineage_warnings", [])) > 5:
            print(f"  [lineage] ... and {len(plan['lineage_warnings']) - 5} more (use --json for full list)")
        for cw in plan.get("check_warnings", [])[:5]:
            print(f"  [check] {cw['claim_id']}: {cw['message']}")
        if len(plan.get("check_warnings", [])) > 5:
            print(f"  [check] ... and {len(plan['check_warnings']) - 5} more (use --json for full list)")
        for pc in plan.get("provenance_contradictions", [])[:5]:
            print(f"  [provenance] {pc['claim_id']}: {pc.get('message', pc.get('code', 'contradiction'))}")
        if len(plan.get("provenance_contradictions", [])) > 5:
            print(
                f"  [provenance] ... and {len(plan['provenance_contradictions']) - 5} more "
                "(use --json or `verify` for full list)"
            )
        nc_prov_warns = [
            w for w in plan.get("provenance_warnings", []) if w.get("mode") == "no-contradictions"
        ]
        for pw in nc_prov_warns[:5]:
            print(f"  [provenance-unverified] {pw['claim_id']}: {pw['message']}")
        if len(nc_prov_warns) > 5:
            print(
                f"  [provenance-unverified] ... and {len(nc_prov_warns) - 5} more "
                "(use --json or `verify` for full list)"
            )
    _print_dry_run_note(args)
    return 0


def _cmd_ingest_review(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    rev_path = Path(args.review)
    if not rev_path.is_absolute():
        rev_path = root / rev_path
    bindings = parse_bind_specs(args.bind)
    clear_list = [c.strip() for chunk in args.clear for c in chunk.split(",") if c.strip()]

    def _op(ledger: ClaimLedger) -> dict[str, Any]:
        return ingest_review(
            ledger,
            rev_path,
            root,
            bindings=bindings,
            clear_claims=clear_list,
            is_full_review=args.full,
            expected_snapshot=args.snapshot,
            hygiene_waived_by=args.waive_hygiene_by,
            require_sidecar=args.require_sidecar,
        )

    _, summary = mutate_ledger(path, root, _op, write=args.write)
    if args.json:
        print(json.dumps(summary, indent=2))
        _print_dry_run_note(args)
    else:
        print(
            f"ingested {summary['parsed_findings']} findings from {summary['review_report']}: "
            f"{len(summary['attached'])} bound, {len(summary['hygiene_added'])} hygiene, "
            f"{len(summary['unmapped_majors'])} unmapped Major, {len(summary['cleared_claims'])} cleared"
        )
        for um in summary["unmapped_majors"]:
            print(f"  [unmapped Major] {um['id']} ({um['category']}): {um['title']}")
            print(
                f"    hint: bind with --bind {um['id']}=<CLAIM_ID>:epistemic "
                "(or add '**Claims**: <CLAIM_ID>' to the finding body)"
            )
        for sk in summary["clear_skipped"]:
            print(f"  [not cleared] {sk['claim_id']}: {sk['reason']}")
        if summary["full_review_skipped"]:
            print(f"  [full review not recorded] {summary['full_review_skipped']}")
        _print_dry_run_note(args)
    return 0


def _cmd_accept_assumption(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    _, a = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.accept_assumption(args.claim, args.assumption, accepted_by=args.by),
        write=args.write,
    )
    print(f"accepted {args.claim}/{a.id} as contingent (by {a.accepted_by} at {a.accepted_at})")
    _print_dry_run_note(args)
    return 0


def sync_declared_deps(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    include_scripts: bool = True,
    include_assets: bool = True,
    include_claims: bool = True,
) -> dict[str, Any]:
    """Populate missing ``depends_on`` edges from ``.living/log/declared-steps/``."""
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    try:
        res = claim_declared_dag.sync_declared_dependencies(
            ledger,
            root,
            order,
            claim_ids=claim_ids,
            include_scripts=include_scripts,
            include_assets=include_assets,
            include_claims=include_claims,
        )
    except ValueError as exc:
        raise ClaimLedgerError(str(exc)) from exc
    # Verify DAG integrity (no cycles or dangling references) after mutation.
    topological_order(ledger)
    return res


def blast_radius(
    ledger: ClaimLedger,
    repo_root: Path,
    targets: list[str],
    *,
    param_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Compute forward blast radius across declared workflow steps and the claim DAG."""
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    try:
        return claim_declared_dag.compute_blast_radius(
            ledger,
            root,
            order,
            targets,
            param_keys=param_keys,
        )
    except ValueError as exc:
        raise ClaimLedgerError(str(exc)) from exc


def _cmd_flag_asset(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    updated_ledger, asset = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.flag_data_asset(args.asset, caveat=args.caveat, flagged_by=args.by),
        write=args.write,
    )
    br: dict[str, Any] | None = None
    br_error: str | None = None
    try:
        br = blast_radius(updated_ledger, root, [asset.id])
    except ClaimLedgerError as exc:
        br_error = str(exc)
    if getattr(args, "json", False):
        payload: dict[str, Any] = {"asset": asset.to_dict(), "blast_radius": br}
        if br_error is not None:
            payload["blast_radius_error"] = br_error
        print(json.dumps(payload, indent=2))
        _print_dry_run_note(args)
        return 0
    print(f"flagged data_asset {asset.id}: {asset.caveat} (by {asset.flagged_by})")
    if br_error is not None:
        print(f"  [warning] blast radius unavailable: {br_error}")
    elif br is not None:
        if br["affected_claims"] or br["affected_steps"]:
            claims_str = ", ".join(br["affected_claims"]) or "(none)"
            print(
                f"  blast radius: {len(br['affected_steps'])} declared step(s), "
                f"{len(br['affected_outputs'])} output(s), "
                f"{len(br['affected_claims'])} claim(s) [{claims_str}]"
            )
        if br.get("truncated"):
            print("  [warning] declared-workflow blast radius was truncated; downstream impact list is incomplete")
    _print_dry_run_note(args)
    return 0


def _cmd_sync_declared_deps(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    claim_ids = _parse_claim_id_args(args.claim)

    def _op(ledger: ClaimLedger) -> dict[str, Any]:
        return sync_declared_deps(
            ledger,
            root,
            claim_ids=claim_ids,
            include_scripts=not args.no_scripts,
            include_assets=not args.no_assets,
            include_claims=not args.no_claims,
        )

    _, res = mutate_ledger(path, root, _op, write=args.write)
    if args.json:
        print(json.dumps(res, indent=2))
        _print_dry_run_note(args)
        return 0
    if not res["has_declared_steps"]:
        print("sync-declared-deps: no declared steps found in .living/log/declared-steps/")
        return 0
    if not res["updated_claims"]:
        print("sync-declared-deps: all selected claims already declare discovered upstream edges")
        for g in res.get("gaps") or []:
            print(f"  [gap] {g.get('message', g.get('kind', 'declared-steps gap'))}")
        return 0
    print(
        f"sync-declared-deps: {res['total_edges_added']} edge(s) across "
        f"{len(res['updated_claims'])} claim(s)"
    )
    for cid in res["updated_claims"]:
        ch = res["changes"][cid]
        parts: list[str] = []
        if ch.get("claims"):
            parts.append("claims+=" + ",".join(ch["claims"]))
        if ch.get("scripts"):
            parts.append("scripts+=" + ",".join(ch["scripts"]))
        if ch.get("data_assets"):
            parts.append("data_assets+=" + ",".join(ch["data_assets"]))
        print(f"  {cid}: {'; '.join(parts)}")
    for sk in res.get("skipped") or []:
        print(f"  [skipped] {sk['message']}")
    for g in res.get("gaps") or []:
        print(f"  [gap] {g.get('message', g.get('kind', 'declared-steps gap'))}")
    _print_dry_run_note(args)
    return 0


def _cmd_blast_radius(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    param_keys = [
        tok.strip()
        for chunk in (args.param or [])
        for tok in chunk.split(",")
        if tok.strip()
    ]
    res = blast_radius(ledger, root, args.targets, param_keys=param_keys or None)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(claim_declared_dag.format_blast_radius_report(res))
    return 0


def _cmd_unflag_asset(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    _, asset = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.unflag_data_asset(args.asset, unflagged_by=args.by, note=args.note),
        write=args.write,
    )
    print(f"unflagged data_asset {asset.id} (by {args.by.strip()}): {args.note.strip()}")
    _print_dry_run_note(args)
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    _, f = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.resolve_finding(
            args.claim,
            args.finding,
            status=args.status,
            note=args.note,
            assumption_id=args.assumption,
            review_report=args.review,
        ),
        write=args.write,
    )
    print(f"marked {args.claim}/{f.id} -> {f.status}")
    _print_dry_run_note(args)
    return 0


def _parse_claim_id_args(raw_list: list[str]) -> list[str] | None:
    if not raw_list:
        return None
    out: list[str] = []
    for chunk in raw_list:
        for tok in chunk.split(","):
            s = tok.strip()
            if s:
                out.append(s)
    if not out:
        raise ClaimLedgerError("--claim requires at least one non-empty claim ID")
    return out


def persist_check_receipts(
    ledger_path: Path,
    repo_root: Path,
    receipts: dict[str, dict[str, Any]],
    *,
    expected_checks_by_claim: dict[str, set[str]],
    pre_receipts_by_claim: dict[str, dict[str, Any] | None],
) -> ClaimLedger:
    """Atomically publish check receipts under lock, rejecting stale/overtaking writes."""
    root = Path(os.path.abspath(repo_root))

    def _persist(fresh: ClaimLedger) -> None:
        fresh_ev = evaluate_ledger(
            fresh, root, _include_advisories=False, _include_provenance=False
        )
        # Validate every target claim BEFORE mutating so publication is all-or-nothing.
        for cid, receipt in receipts.items():
            fresh_claim = fresh.get_claim(cid)
            if set(fresh_claim.checks) != expected_checks_by_claim.get(cid, set()):
                raise ClaimLedgerError(
                    f"claim {cid}: depends_on.checks changed concurrently while checks ran; "
                    "refusing to publish stale receipt"
                )
            expected_ev = (
                receipt.get("evidence_hash_after")
                if receipt.get("status") == "mutated"
                else receipt.get("evidence_hash")
            )
            current_ev = fresh_ev.claims[cid].evidence_hash
            if current_ev != expected_ev:
                raise ClaimLedgerError(
                    f"claim {cid}: evidence changed concurrently while checks ran "
                    f"(receipt={expected_ev}, current={current_ev}); refusing to publish stale receipt"
                )
            existing = fresh.check_receipts.get(cid)
            prior = pre_receipts_by_claim.get(cid)
            if existing is not None and existing != prior:
                ex_ns = existing.get("ran_at_ns")
                new_ns = receipt.get("ran_at_ns")
                ex_ran = existing.get("ran_at")
                new_ran = receipt.get("ran_at")
                ex_passed = existing.get("status") == "passed"
                new_passed = receipt.get("status") == "passed"
                if (
                    isinstance(ex_ns, int)
                    and not isinstance(ex_ns, bool)
                    and isinstance(new_ns, int)
                    and not isinstance(new_ns, bool)
                ):
                    newer = new_ns > ex_ns or (new_ns == ex_ns and ex_passed and not new_passed)
                elif isinstance(ex_ran, str) and isinstance(new_ran, str):
                    newer = new_ran > ex_ran or (new_ran == ex_ran and ex_passed and not new_passed)
                else:
                    newer = False
                if not newer:
                    raise ClaimLedgerError(
                        f"claim {cid}: a newer or concurrent check receipt was published while "
                        "checks ran; refusing to overwrite newer evidence"
                    )
        for cid, receipt in receipts.items():
            fresh.check_receipts[cid] = copy.deepcopy(receipt)

    updated, _ = mutate_ledger(ledger_path, root, _persist, write=True)
    return updated


def _cmd_run_checks(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    claim_ids = _parse_claim_id_args(args.claim)
    order = topological_order(ledger)
    cmap = ledger.claim_map()
    if claim_ids is not None:
        preview_targets = [cid for cid in claim_ids if cid in cmap]
    else:
        preview_targets = [cid for cid in order if cmap[cid].checks]
    pre_checks = {cid: set(cmap[cid].checks) for cid in preview_targets}
    pre_receipts = {cid: copy.deepcopy(ledger.check_receipts.get(cid)) for cid in preview_targets}

    res = run_ledger_checks(
        ledger,
        root,
        claim_ids=claim_ids,
        runner=args.runner,
        python_exe=args.python,
        rscript_exe=args.rscript,
        timeout_s=args.timeout,
        ledger_path=path,
    )
    if args.write and res["receipts"]:
        persist_check_receipts(
            path,
            root,
            res["receipts"],
            expected_checks_by_claim=pre_checks,
            pre_receipts_by_claim=pre_receipts,
        )

    if args.json:
        print(json.dumps(res, indent=2))
        if res["receipts"]:
            _print_dry_run_note(args)
    else:
        if not res["ran_claims"]:
            print("claim_ledger run-checks: no claims declare depends_on.checks")
        else:
            print(
                f"claim_ledger run-checks  analysis={res['analysis'] or '(unnamed)'}  "
                f"claims={len(res['ran_claims'])}"
            )
            for cid in res["ran_claims"]:
                rec = res["receipts"][cid]
                print(
                    f"  {cid:<8} {rec['status']:<9} "
                    f"({len(rec['checks'])} check(s), {rec['duration_ms']}ms, "
                    f"evidence={rec['evidence_hash'][:19]})"
                )
                for entry in rec["checks"]:
                    counts = []
                    if entry.get("passed_count") is not None:
                        counts.append(f"{entry['passed_count']} passed")
                    if entry.get("failed_count"):
                        counts.append(f"{entry['failed_count']} failed")
                    if entry.get("skipped_count"):
                        counts.append(f"{entry['skipped_count']} skipped")
                    extra = f" [{', '.join(counts)}]" if counts else ""
                    reason = f" ({entry['failure_reason']})" if entry.get("failure_reason") else ""
                    print(
                        f"             - {entry['path']} [{entry['runner']}]: "
                        f"{entry['status']} (exit={entry['exit_code']}){extra}{reason}"
                    )
                if rec.get("mutated_artifacts"):
                    print(f"             ! mutated artifacts: {', '.join(rec['mutated_artifacts'])}")
            _print_dry_run_note(args)
    return 0 if res["all_passed"] else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    claim_ids = _parse_claim_id_args(args.claim)
    res = verify_ledger(
        ledger,
        root,
        claim_ids=claim_ids,
        provenance_mode=args.provenance_mode,
        check_mode=args.check_mode,
        state_dir=args.state_dir,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"claim_ledger verify  analysis={res['analysis'] or '(unnamed)'}  passed={res['passed']}")
        any_checks = any(
            res["checks"][cid]["status"] != "not_applicable" for cid in res["selected_claims"]
        )
        if any_checks:
            print("Check receipts:")
            for cid in res["selected_claims"]:
                chk = res["checks"][cid]
                if chk["status"] == "not_applicable":
                    continue
                print(f"  {cid:<8} [{chk['status']}] (mode={chk['mode']})")
                for r in chk.get("blocking_reasons") or []:
                    print(f"             ! {r}")
                for w in chk.get("advisory_warnings") or []:
                    print(f"             ~ {w['message']}")
        print(claim_provenance_verifier.format_provenance_report(res["provenance"]))
    return 0 if res["passed"] else 1


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", help="repository root (default: current working directory)")
    p.add_argument("--claims", help="path to claims.json (default: .living/claims.json)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="initialize an empty .living/claims.json ledger")
    _add_common_flags(p_init)
    p_init.add_argument("--analysis", default="")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_check = sub.add_parser("check", help="evaluate claim DAG, hashes, coverage, and effective states")
    _add_common_flags(p_check)
    p_check.add_argument("--json", action="store_true")
    p_check.set_defaults(func=_cmd_check)

    p_gate = sub.add_parser("gate-crystallize", help="block crystallization of open/retracted claims and surface contingent caveats")
    p_gate.add_argument("claim_ids", nargs="+", help="claim ID(s) to check before crystallizing into .living/findings/")
    _add_common_flags(p_gate)
    p_gate.add_argument("--json", action="store_true")
    p_gate.set_defaults(func=_cmd_gate_crystallize)

    p_plan = sub.add_parser("plan-review", help="compute dirty claims and emit `/mycelium:review --focus` command")
    _add_common_flags(p_plan)
    p_plan.add_argument("--analysis-dir", help="analysis directory for the recommended review command")
    p_plan.add_argument("--full-threshold", type=float, default=0.70)
    p_plan.add_argument("--write", action="store_true", help="persist pre-review evidence snapshot for ingest-review --snapshot")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=_cmd_plan_review)

    p_ing = sub.add_parser("ingest-review", help="validate and bind findings from a `/mycelium:review` report and stamp cleared hashes")
    p_ing.add_argument("review", help="repo-relative path to validated Mycelium review report")
    _add_common_flags(p_ing)
    p_ing.add_argument("--bind", action="append", default=[], help="F_ID=C1,C2:epistemic|hygiene[:refutes=ASSUMP_ID]")
    p_ing.add_argument("--clear", action="append", default=[], help="comma-separated claim ID(s) to clear if unblocked")
    p_ing.add_argument("--snapshot", help="review-time evidence snapshot sha256 from plan-review")
    p_ing.add_argument(
        "--waive-hygiene-by",
        help="human reviewer name required to triage a Major epistemic-category finding as :hygiene",
    )
    p_ing.add_argument("--full", action="store_true", help="record as a full top-down report-time review pass")
    p_ing.add_argument(
        "--require-sidecar",
        action="store_true",
        help="fail if the companion <report>.meta.json structured sidecar is missing",
    )
    p_ing.add_argument("--write", action="store_true", help="persist updated ledger atomically")
    p_ing.add_argument("--json", action="store_true")
    p_ing.set_defaults(func=_cmd_ingest_review)

    p_acc = sub.add_parser("accept-assumption", help="human-only sign-off for a claim's contingent assumption")
    p_acc.add_argument("claim")
    p_acc.add_argument("assumption")
    p_acc.add_argument("--by", required=True, help="human reviewer name (automated/agent identities rejected)")
    _add_common_flags(p_acc)
    p_acc.add_argument("--write", action="store_true")
    p_acc.set_defaults(func=_cmd_accept_assumption)

    p_flag = sub.add_parser("flag-asset", help="flag a shared data asset so dependent claims become stale")
    p_flag.add_argument("asset")
    p_flag.add_argument("--caveat", required=True)
    p_flag.add_argument("--by", required=True)
    _add_common_flags(p_flag)
    p_flag.add_argument("--write", action="store_true")
    p_flag.add_argument("--json", action="store_true")
    p_flag.set_defaults(func=_cmd_flag_asset)

    p_unflag = sub.add_parser(
        "unflag-asset",
        help="human-only release of a flagged data asset (keeps the old caveat in unflag_history)",
    )
    p_unflag.add_argument("asset")
    p_unflag.add_argument("--by", required=True, help="human reviewer name (automated/agent identities rejected)")
    p_unflag.add_argument("--note", required=True, help="why the flag no longer applies")
    _add_common_flags(p_unflag)
    p_unflag.add_argument("--write", action="store_true")
    p_unflag.set_defaults(func=_cmd_unflag_asset)

    p_res = sub.add_parser("resolve", help="mark an attached finding resolved or accepted_contingent")
    p_res.add_argument("claim")
    p_res.add_argument("finding", help="finding ID (e.g. F1) or '<review_report>::F1'")
    p_res.add_argument("--status", default="resolved", choices=("resolved", "accepted_contingent"))
    p_res.add_argument("--assumption", help="human-accepted assumption ID (required for accepted_contingent)")
    p_res.add_argument("--review", help="repo-relative review report path to disambiguate duplicate finding IDs")
    p_res.add_argument("--note")
    _add_common_flags(p_res)
    p_res.add_argument("--write", action="store_true")
    p_res.set_defaults(func=_cmd_resolve)

    p_run = sub.add_parser(
        "run-checks",
        help="execute declared depends_on.checks and record snapshot-bound receipts",
    )
    p_run.add_argument(
        "--claim",
        action="append",
        default=[],
        help="comma-separated claim ID(s) to run checks for (default: all claims declaring depends_on.checks)",
    )
    p_run.add_argument(
        "--runner",
        default="auto",
        choices=claim_check_runner.RUNNERS,
        help="check runner mode (default: auto)",
    )
    p_run.add_argument("--python", help="explicit Python executable to run .py checks")
    p_run.add_argument("--rscript", help="explicit Rscript executable to run .R checks")
    p_run.add_argument(
        "--timeout",
        type=float,
        default=claim_check_runner.DEFAULT_CHECK_TIMEOUT_S,
        help="per-check timeout in seconds",
    )
    _add_common_flags(p_run)
    p_run.add_argument("--write", action="store_true", help="persist receipts atomically into claims.json")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run_checks)

    p_ver = sub.add_parser(
        "verify",
        help="read-only check-receipt and mechanical table/value provenance verification",
    )
    p_ver.add_argument(
        "--claim",
        action="append",
        default=[],
        help="comma-separated claim ID(s) to verify (default: all claims)",
    )
    p_ver.add_argument(
        "--provenance-mode",
        choices=PROVENANCE_MODES,
        default=None,
        help="override provenance enforcement mode for this verification run",
    )
    p_ver.add_argument(
        "--check-mode",
        choices=CHECK_RECEIPT_MODES,
        default=None,
        help="override check-receipt enforcement mode for this verification run",
    )
    p_ver.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="override Mycelium state directory for read-only lineage lookup",
    )
    _add_common_flags(p_ver)
    p_ver.add_argument("--json", action="store_true")
    p_ver.set_defaults(func=_cmd_verify)

    p_sync = sub.add_parser(
        "sync-declared-deps",
        help="walk .living/log/declared-steps/ backward to auto-populate missing depends_on edges",
    )
    p_sync.add_argument(
        "--claim",
        action="append",
        default=[],
        help="comma-separated claim ID(s) to sync (default: all claims)",
    )
    p_sync.add_argument(
        "--no-scripts",
        action="store_true",
        help="do not add discovered upstream scripts/workflow files to depends_on.scripts",
    )
    p_sync.add_argument(
        "--no-assets",
        action="store_true",
        help="do not add discovered upstream registered data_assets to depends_on.data_assets",
    )
    p_sync.add_argument(
        "--no-claims",
        action="store_true",
        help="do not add discovered upstream claims (from intermediate tables) to depends_on.claims",
    )
    _add_common_flags(p_sync)
    p_sync.add_argument("--write", action="store_true", help="persist updated ledger atomically")
    p_sync.add_argument("--json", action="store_true")
    p_sync.set_defaults(func=_cmd_sync_declared_deps)

    p_br = sub.add_parser(
        "blast-radius",
        help="walk .living/log/declared-steps/ forward to compute affected steps, outputs, and claims",
    )
    p_br.add_argument(
        "targets",
        nargs="+",
        help="data_asset ID(s), repo-relative file path(s), or '<params_file>:<dotted.key>' selector(s)",
    )
    p_br.add_argument(
        "--param",
        action="append",
        default=[],
        help="optional comma-separated DVC dotted parameter key(s) to filter stages reading params.yaml",
    )
    _add_common_flags(p_br)
    p_br.add_argument("--json", action="store_true")
    p_br.set_defaults(func=_cmd_blast_radius)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ClaimLedgerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
