"""Core Claim Ledger data model, path/containment safety, human sign-off, and locked I/O.

Pure Python 3.10+ stdlib only; shares `mycelium_locks.py` for fail-closed POSIX
locking and atomic replacement. Imported by `claim_prose_anchors`, `claim_dag_eval`,
`claim_review_ingest`, and the public `claim_ledger` CLI/facade.
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypeVar

import claim_access_binding
import claim_check_runner
import claim_provenance_verifier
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
ACCESS_CHECK_KINDS = claim_access_binding.ACCESS_CHECK_KINDS
ACCESS_COUNT_FIELDS = claim_access_binding.ACCESS_COUNT_FIELDS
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
    path: Path,
    rel: str,
    file_cache: dict[Path, str] | None,
    missing: list[str],
    *,
    sha256_file_fn: Callable[[Path, dict[Path, str] | None], str] = _sha256_file,
) -> str | None:
    """Hash `path`; if it cannot be read, record `unreadable:` in `missing` and return None."""
    try:
        return sha256_file_fn(path, file_cache)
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
    # Optional canonical metadata sidecar path (keyword-only so positional calls never shift).
    source_file: str | None = field(default=None, kw_only=True)

    _KNOWN_KEYS = frozenset({
        "path", "column", "description", "status", "caveat", "flagged_by", "flagged_at",
        "source_file",
    })

    @classmethod
    def from_dict(cls, asset_id: str, d: dict[str, Any]) -> "DataAsset":
        if not isinstance(d, dict):
            raise ClaimLedgerError(f"data_asset {asset_id}: entry must be a mapping")
        status = str(d.get("status", "ok")).strip()
        if status not in ASSET_STATUSES:
            raise ClaimLedgerError(f"data_asset {asset_id}: invalid status {status!r}")
        raw_sf = d.get("source_file")
        source_file: str | None = None
        if raw_sf is not None and raw_sf != "":
            if not isinstance(raw_sf, str) or not raw_sf.strip():
                raise ClaimLedgerError(f"data_asset {asset_id}: source_file must be a non-empty string")
            source_file = raw_sf.strip()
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
            source_file=source_file,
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
        if self.source_file:
            out["source_file"] = self.source_file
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


def _parse_access_ref_str(raw: Any, ctx: str) -> tuple[str, str, str]:
    """Validate and return ``(canonical_ref, raw_path, record_name)`` for an access ref."""
    raw_path, rec_name, err = claim_access_binding.split_access_ref(raw)
    if err is not None or raw_path is None or rec_name is None:
        raise ClaimLedgerError(f"{ctx}: {err or 'invalid access record reference'}")
    return f"{raw_path}#{rec_name}", raw_path, rec_name


def _ref_identity_key(raw_path: str, rec_name: str) -> tuple[str, str]:
    norm = claim_access_binding._normalize_repo_rel_posix(raw_path)
    return (norm if norm is not None else raw_path, rec_name)


def _parse_access_checks(raw: Any, ctx: str) -> list[dict[str, Any]]:
    """Strictly parse and validate opt-in ``access_checks`` on a claim."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ClaimLedgerError(f"{ctx}: must be a list")
    parsed: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        item_ctx = f"{ctx}[{idx}]"
        if not isinstance(item, dict):
            raise ClaimLedgerError(f"{item_ctx}: must be a mapping")
        raw_kind = item.get("kind")
        if not isinstance(raw_kind, str) or not raw_kind.strip():
            raise ClaimLedgerError(f"{item_ctx}: missing non-empty string 'kind'")
        kind = raw_kind.strip().lower()
        if kind not in ACCESS_CHECK_KINDS:
            raise ClaimLedgerError(
                f"{item_ctx}: invalid kind {kind!r} (expected one of {ACCESS_CHECK_KINDS})"
            )

        out: dict[str, Any] = {"kind": kind}
        if kind in ("same_set", "same_order"):
            allowed = frozenset({"kind", "records", "note"})
            unknown = sorted(set(item) - allowed)
            if unknown:
                raise ClaimLedgerError(f"{item_ctx}: unsupported key(s) {unknown} for {kind!r}")
            raw_recs = item.get("records")
            if not isinstance(raw_recs, list) or len(raw_recs) < 2:
                raise ClaimLedgerError(
                    f"{item_ctx}: {kind!r} requires 'records' list with at least 2 references"
                )
            recs_out: list[str] = []
            seen_keys: set[tuple[str, str]] = set()
            for r_idx, raw_ref in enumerate(raw_recs):
                ref_str, rp, rn = _parse_access_ref_str(raw_ref, f"{item_ctx}.records[{r_idx}]")
                key = _ref_identity_key(rp, rn)
                if key in seen_keys:
                    raise ClaimLedgerError(
                        f"{item_ctx}: duplicate identical record reference {ref_str!r}"
                    )
                seen_keys.add(key)
                recs_out.append(ref_str)
            out["records"] = recs_out
        elif kind == "count_equals_value":
            allowed = frozenset({"kind", "record", "value_key", "value_file", "field", "note"})
            unknown = sorted(set(item) - allowed)
            if unknown:
                raise ClaimLedgerError(f"{item_ctx}: unsupported key(s) {unknown} for {kind!r}")
            ref_str, _rp, _rn = _parse_access_ref_str(item.get("record"), f"{item_ctx}.record")
            raw_vkey = item.get("value_key")
            if not isinstance(raw_vkey, str) or not raw_vkey.strip():
                raise ClaimLedgerError(f"{item_ctx}: 'value_key' must be a non-empty string")
            out["record"] = ref_str
            out["value_key"] = raw_vkey.strip()
            if "value_file" in item and item["value_file"] is not None:
                raw_vf = item["value_file"]
                if not isinstance(raw_vf, str) or not raw_vf.strip():
                    raise ClaimLedgerError(f"{item_ctx}: 'value_file' must be a non-empty string")
                out["value_file"] = raw_vf.strip()
            if "field" in item and item["field"] is not None:
                raw_field = item["field"]
                if not isinstance(raw_field, str) or raw_field.strip() not in ACCESS_COUNT_FIELDS:
                    raise ClaimLedgerError(
                        f"{item_ctx}: 'field' must be one of {ACCESS_COUNT_FIELDS} "
                        f"(got {raw_field!r})"
                    )
                out["field"] = raw_field.strip()
        else:  # disjoint_certified
            allowed = frozenset({"kind", "left", "right", "attestation_file", "note"})
            unknown = sorted(set(item) - allowed)
            if unknown:
                raise ClaimLedgerError(f"{item_ctx}: unsupported key(s) {unknown} for {kind!r}")
            left_str, lp, ln = _parse_access_ref_str(item.get("left"), f"{item_ctx}.left")
            right_str, rp, rn = _parse_access_ref_str(item.get("right"), f"{item_ctx}.right")
            if _ref_identity_key(lp, ln) == _ref_identity_key(rp, rn):
                raise ClaimLedgerError(
                    f"{item_ctx}: 'left' and 'right' must refer to distinct records (got {left_str!r})"
                )
            out["left"] = left_str
            out["right"] = right_str
            if "attestation_file" in item and item["attestation_file"] is not None:
                raw_att = item["attestation_file"]
                if not isinstance(raw_att, str) or not raw_att.strip():
                    raise ClaimLedgerError(
                        f"{item_ctx}: 'attestation_file' must be a non-empty string"
                    )
                out["attestation_file"] = raw_att.strip()

        if "note" in item and item["note"] is not None:
            raw_note = item["note"]
            if not isinstance(raw_note, str):
                raise ClaimLedgerError(f"{item_ctx}: 'note' must be a string")
            if raw_note.strip():
                out["note"] = raw_note
        parsed.append(out)
    return parsed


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
    access_checks: list[dict[str, Any]] = field(default_factory=list, kw_only=True)

    _KNOWN_KEYS = frozenset({
        "id", "title", "analysis", "report", "section", "declared_state", "depends_on",
        "verification", "access_checks", "assumptions", "findings", "cleared_hash", "cleared_at",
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
        access_checks = _parse_access_checks(d.get("access_checks"), f"claim {cid}: access_checks")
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
            access_checks=access_checks,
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
        if self.access_checks:
            copied_checks: list[dict[str, Any]] = []
            for chk in self.access_checks:
                c_copy = dict(chk)
                if isinstance(c_copy.get("records"), list):
                    c_copy["records"] = list(c_copy["records"])
                copied_checks.append(c_copy)
            out["access_checks"] = copied_checks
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


def save_ledger(
    ledger: ClaimLedger,
    path: Path,
    repo_root: Path,
    *,
    _durable_path_lock_fn: Callable[..., Any] | None = None,
    _atomic_write_text_fn: Callable[..., Any] | None = None,
) -> None:
    lock_fn = _durable_path_lock_fn or durable_path_lock
    write_fn = _atomic_write_text_fn or atomic_write_text
    target = _require_regular_ledger_path(path, repo_root)
    root = Path(os.path.abspath(repo_root))
    content = _serialize_ledger(ledger)
    try:
        with lock_fn(target, root=root):
            write_fn(target, content, root=root)
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc


def mutate_ledger(
    path: Path,
    repo_root: Path,
    mutator: Callable[[ClaimLedger], T],
    *,
    write: bool = True,
    _load_ledger_fn: Callable[[Path, Path], ClaimLedger] | None = None,
    _durable_path_lock_fn: Callable[..., Any] | None = None,
    _atomic_write_text_fn: Callable[..., Any] | None = None,
) -> tuple[ClaimLedger, T]:
    """Run a ledger read-modify-write transaction under a single durable lock."""
    load_fn = _load_ledger_fn or load_ledger
    lock_fn = _durable_path_lock_fn or durable_path_lock
    write_fn = _atomic_write_text_fn or atomic_write_text
    target = _require_regular_ledger_path(path, repo_root)
    root = Path(os.path.abspath(repo_root))
    if not write:
        ledger = load_fn(target, root)
        result = mutator(ledger)
        return ledger, result
    try:
        with lock_fn(target, root=root):
            ledger = load_fn(target, root)
            result = mutator(ledger)
            write_fn(target, _serialize_ledger(ledger), root=root)
            return ledger, result
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc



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
