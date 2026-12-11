"""Exact-grammar structured JSON sidecar (`<report>.meta.json`) for Mycelium review reports.

Shared by `validate_review_report.py` and `claim_ledger.py` so review-report trust
decisions (`snapshot`, `scope`, `dispatch`, per-finding `claims`/`blocking`/`boundary`)
can be parsed from an unambiguous, cryptographically bound JSON schema rather than
reverse-engineered from Markdown formatting heuristics.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import secrets
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

SCHEMA_VERSION = "mycelium-review-meta/0.1"
MAX_SIDECAR_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_FINDING_ID_RE = re.compile(r"^F([1-9]\d*)$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_DARWIN_ROOT_SYMLINKS = frozenset({"tmp", "var", "etc"})

EXPECTED_REVIEW_CATEGORIES = frozenset({
    "Statistics & causal inference",
    "Data pipeline & leakage",
    "Bioinformatics",
    "LLM coding antipatterns",
    "Documentation & schema fidelity",
    "Code quality",
    "Empirical claims & results",
})

CANONICAL_SPECIALISTS = frozenset({
    "results-and-claims",
    "stats-causal",
    "data-pipeline-leakage",
    "llm-failure-modes",
    "bioinformatics",
    "doc-schema-fidelity",
    "code-quality",
})

ALLOWED_SELF_SKIPS = frozenset({
    ("bioinformatics", "no_biology"),
    ("results-and-claims", "no_empirical"),
})

ALLOWED_SCOPE_KINDS = frozenset({"whole_repo", "whole_analysis", "scoped", "diff"})
ALLOWED_DISPATCH_MODES = frozenset({
    "subagents",
    "inline",
    "fallback_unavailable",
    "fallback_thread_limit",
})
ALLOWED_SEVERITIES = frozenset({"major", "minor"})

_TOP_LEVEL_KEYS = frozenset({
    "schema_version",
    "report_sha256",
    "snapshot",
    "scope",
    "dispatch",
    "findings",
})
_SCOPE_KEYS = frozenset({
    "kind",
    "analysis",
    "focus_claims",
    "cleared_claims",
    "focus_paths",
})
_DISPATCH_KEYS = frozenset({
    "mode",
    "specialists_run",
    "subagents_used",
    "self_skipped",
    "skipped_specialists",
})
_SELF_SKIP_KEYS = frozenset({"specialist", "reason"})
_FINDING_KEYS = frozenset({
    "id",
    "category",
    "severity",
    "claims",
    "blocking",
    "boundary",
})


class ReviewSidecarError(ValueError):
    """Raised when a review sidecar fails I/O, safety, JSON, or schema validation."""


@dataclass(frozen=True)
class MarkdownFindingDescriptor:
    """Exact structural descriptor of a finding parsed from the companion Markdown report."""

    id: str
    category: str
    severity: str  # lowercase: "major" | "minor"


@dataclass(frozen=True)
class ReviewScopeMeta:
    kind: str  # "whole_repo" | "whole_analysis" | "scoped" | "diff"
    analysis: str | None = None
    focus_claims: tuple[str, ...] = ()
    cleared_claims: tuple[str, ...] = ()
    focus_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewDispatchMeta:
    mode: str  # "subagents" | "inline" | "fallback_unavailable" | "fallback_thread_limit"
    specialists_run: int
    subagents_used: int
    self_skipped: tuple[tuple[str, str], ...] = ()
    skipped_specialists: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewFindingMeta:
    id: str
    category: str
    severity: str  # "major" | "minor"
    claims: tuple[str, ...] = ()
    blocking: bool | None = None
    boundary: bool = False


@dataclass(frozen=True)
class ReviewSidecarMeta:
    schema_version: str
    report_sha256: str | None
    snapshot: str | None
    scope: ReviewScopeMeta
    dispatch: ReviewDispatchMeta
    findings: tuple[ReviewFindingMeta, ...] = field(default_factory=tuple)


def sidecar_path_for(report_path: Path) -> Path:
    """Return the canonical sidecar path (`<stem>.meta.json`) next to *report_path*."""
    if report_path.suffix.lower() == ".md":
        return report_path.with_suffix(".meta.json")
    return report_path.with_name(f"{report_path.name}.meta.json")


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _dir_open_flags(*, nofollow: bool = True) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    if nofollow and hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _is_darwin_root_symlink(prefix: Path) -> bool:
    """Return True iff *prefix* is a canonical macOS depth-1 OS symlink (/tmp, /var, /etc -> private/*)."""
    if sys.platform != "darwin":
        return False
    parts = prefix.parts
    if len(parts) != 2 or parts[0] != "/" or parts[1] not in _DARWIN_ROOT_SYMLINKS:
        return False
    try:
        return os.readlink(str(prefix)) == f"private/{parts[1]}"
    except OSError:
        return False


def _verify_ancestors_no_symlinks(parent: Path, *, display_path: Path, label: str) -> os.stat_result:
    """Verify every directory component of *parent* via lstat without requiring O_RDONLY on system roots."""
    parts = parent.parts
    if not parts:
        # Bare relative filename in current working directory: Path("review.md").parent == Path(".")
        cur = Path(".")
        rest: tuple[str, ...] = ()
    elif parent.is_absolute():
        cur = Path(parts[0])
        rest = parts[1:]
    else:
        cur = Path(".")
        rest = parts
    last_st: os.stat_result | None = None
    for part in rest:
        if part == ".":
            continue
        cur = cur / part
        if part == "..":
            try:
                last_st = os.lstat(cur)
            except OSError as exc:
                raise ReviewSidecarError(
                    f"Cannot stat {label} ancestor {cur} for {display_path}: {exc}"
                ) from exc
            continue
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise ReviewSidecarError(
                f"Cannot stat {label} ancestor {cur} for {display_path}: {exc}"
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            if _is_darwin_root_symlink(cur):
                continue
            raise ReviewSidecarError(
                f"{label} traverses symlinked directory {cur} in {display_path}"
            )
        if not stat.S_ISDIR(st.st_mode):
            raise ReviewSidecarError(
                f"{label} traverses non-directory ancestor {cur} in {display_path}"
            )
        last_st = st
    if last_st is None:
        try:
            last_st = os.lstat(cur)
        except OSError as exc:
            raise ReviewSidecarError(
                f"Cannot stat {label} parent {cur} for {display_path}: {exc}"
            ) from exc
        if stat.S_ISLNK(last_st.st_mode) or not stat.S_ISDIR(last_st.st_mode):
            raise ReviewSidecarError(
                f"{label} parent {cur} is not a real directory for {display_path}"
            )
    return last_st


def _open_parent_and_name_nofollow(
    path: Path, *, root: Path | None = None, label: str = "file"
) -> tuple[int, str]:
    """Open *path*'s parent directory without following directory symlinks.

    When *root* is supplied, enforces lexical containment inside *root* and walks every
    directory component below *root* with ``O_DIRECTORY | O_NOFOLLOW`` via ``dir_fd``.
    When *root* is ``None``, verifies every ancestor via ``lstat`` (compatible with sandboxes
    and ``0711`` traverse-only system roots), opens the parent with ``O_DIRECTORY | O_NOFOLLOW``,
    and re-verifies ancestor non-symlink identity against ``fstat(parent_fd)``.
    """
    raw_str = str(path)
    if "\x00" in raw_str:
        raise ReviewSidecarError(f"{label} path contains NUL byte")
    if root is not None and "\x00" in str(root):
        raise ReviewSidecarError(f"{label} root path contains NUL byte")

    dir_nf = _dir_open_flags(nofollow=True)
    dir_plain = _dir_open_flags(nofollow=False)

    if root is not None:
        root_abs = Path(os.path.abspath(root))
        target = Path(os.path.abspath(path if path.is_absolute() else root_abs / path))
        try:
            rel = target.relative_to(root_abs)
        except ValueError as exc:
            raise ReviewSidecarError(f"{label} escapes repository root: {path}") from exc
        if not rel.parts:
            raise ReviewSidecarError(f"{label} {path} is not a regular file")
        try:
            cur_fd = os.open(str(root_abs), dir_plain)
        except OSError as exc:
            raise ReviewSidecarError(f"Cannot safely open {label} root {root_abs}: {exc}") from exc
        try:
            for part in rel.parts[:-1]:
                try:
                    next_fd = os.open(part, dir_nf, dir_fd=cur_fd)
                except OSError as exc:
                    raise ReviewSidecarError(
                        f"{label} traverses unsafe or symlinked directory {part!r} in {path}: {exc}"
                    ) from exc
                os.close(cur_fd)
                cur_fd = next_fd
            return cur_fd, rel.parts[-1]
        except Exception:
            os.close(cur_fd)
            raise

    raw_path = Path(path)
    parts = raw_path.parts
    if not parts:
        raise ReviewSidecarError(f"{label} {path} is empty")
    leaf = parts[-1]
    if leaf in ("", ".", "..", os.sep, "/"):
        raise ReviewSidecarError(f"{label} {path} is not a regular file")

    parent = raw_path.parent
    _verify_ancestors_no_symlinks(parent, display_path=path, label=label)
    try:
        parent_fd = os.open(str(parent), dir_nf)
    except OSError as exc:
        raise ReviewSidecarError(
            f"Cannot safely open {label} parent directory {parent}: {exc}"
        ) from exc
    try:
        fd_st = os.fstat(parent_fd)
        if not stat.S_ISDIR(fd_st.st_mode):
            raise ReviewSidecarError(f"{label} parent {parent} is not a directory")
        recheck_st = _verify_ancestors_no_symlinks(parent, display_path=path, label=label)
        if (fd_st.st_dev, fd_st.st_ino) != (recheck_st.st_dev, recheck_st.st_ino):
            raise ReviewSidecarError(
                f"{label} parent directory {parent} changed concurrently during open"
            )
        return parent_fd, leaf
    except Exception:
        os.close(parent_fd)
        raise


def _read_regular_from_dirfd(
    parent_fd: int,
    name: str,
    *,
    display_path: Path,
    label: str = "file",
    max_bytes: int | None = None,
) -> tuple[bytes, os.stat_result]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        raise ReviewSidecarError(f"Cannot safely open {label} {display_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ReviewSidecarError(f"{label} {display_path} is not a regular file")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ReviewSidecarError(
                f"{label} {display_path} exceeds maximum size ({st.st_size} > {max_bytes} bytes)"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ReviewSidecarError(
                    f"{label} {display_path} exceeds maximum size (> {max_bytes} bytes)"
                )
            chunks.append(chunk)
        return b"".join(chunks), st
    finally:
        os.close(fd)


def read_regular_bytes_nofollow(
    path: Path,
    *,
    label: str = "file",
    max_bytes: int | None = None,
    root: Path | None = None,
) -> tuple[bytes, os.stat_result]:
    """Read a regular file without following any directory or file symlinks."""
    parent_fd, name = _open_parent_and_name_nofollow(path, root=root, label=label)
    try:
        return _read_regular_from_dirfd(
            parent_fd, name, display_path=path, label=label, max_bytes=max_bytes
        )
    finally:
        os.close(parent_fd)


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if _has_lone_surrogate(key):
            raise ReviewSidecarError("JSON object key contains invalid lone UTF-16 surrogate")
        if key in out:
            raise ReviewSidecarError(f"Duplicate JSON object key {key!r}")
        out[key] = val
    return out


def _reject_json_constant(token: str) -> Any:
    raise ReviewSidecarError(f"Invalid JSON constant {token!r}")


_MAX_JSON_DEPTH = 64


def _reject_surrogates_and_depth_iterative(root_obj: Any, source: Path | str) -> None:
    """Iteratively reject excessive nesting depth and lone UTF-16 surrogates in decoded JSON."""
    stack: list[tuple[Any, int]] = [(root_obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            raise ReviewSidecarError(
                f"Invalid JSON in {source}: nesting depth exceeded (> {_MAX_JSON_DEPTH})"
            )
        if isinstance(cur, str):
            if _has_lone_surrogate(cur):
                raise ReviewSidecarError(
                    f"Invalid JSON in {source}: string contains lone UTF-16 surrogate"
                )
        elif isinstance(cur, dict):
            next_depth = depth + 1
            for val in cur.values():
                stack.append((val, next_depth))
        elif isinstance(cur, list):
            next_depth = depth + 1
            for item in cur:
                stack.append((item, next_depth))


def parse_strict_json_bytes(raw: bytes, *, source: Path | str = "sidecar") -> dict[str, Any]:
    """Decode UTF-8 and parse a strict JSON object rejecting duplicate keys, surrogates, and NaN/Infinity."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReviewSidecarError(f"Invalid UTF-8 in {source}: {exc}") from exc
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except ReviewSidecarError:
        raise
    except RecursionError as exc:
        raise ReviewSidecarError(f"Invalid JSON in {source}: nesting depth exceeded") from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise ReviewSidecarError(f"Invalid JSON in {source}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ReviewSidecarError(f"Review sidecar {source} must be a JSON object")
    _reject_surrogates_and_depth_iterative(parsed, source)
    return parsed


def _is_exact_int(val: Any) -> bool:
    return type(val) is int


def _is_clean_str(val: Any) -> bool:
    return (
        isinstance(val, str)
        and bool(val)
        and val == val.strip()
        and "\x00" not in val
        and not _has_lone_surrogate(val)
    )


def normalize_repo_relpath(raw: str) -> str | None:
    """Normalize a clean, non-escaping POSIX repo-relative path, or return ``None`` if unsafe."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or "\x00" in cleaned or "\\" in cleaned or _has_lone_surrogate(cleaned):
        return None
    if cleaned.startswith("/") or _WINDOWS_DRIVE_RE.match(cleaned):
        return None
    parts = cleaned.split("/")
    if any(part == ".." for part in parts):
        return None
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".", "..") or norm.startswith(("/", "../")) or _WINDOWS_DRIVE_RE.match(norm):
        return None
    return norm


def _is_safe_repo_relpath(path_str: str) -> bool:
    """Return True iff *path_str* is a clean, non-escaping POSIX repo-relative path."""
    return _is_clean_str(path_str) and normalize_repo_relpath(path_str) is not None


def _validate_str_list(
    mapping: Mapping[str, Any],
    key: str,
    field_name: str,
    errors: list[str],
    *,
    allow_duplicates: bool = False,
) -> tuple[str, ...]:
    if key not in mapping:
        return ()
    raw = mapping[key]
    if not isinstance(raw, list):
        errors.append(f"{field_name} must be a list of non-empty strings")
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not _is_clean_str(item):
            errors.append(
                f"{field_name}[{i}] must be a non-empty string with no leading/trailing whitespace"
            )
            continue
        if not allow_duplicates and item in seen:
            errors.append(f"{field_name} contains duplicate entry {item!r}")
            continue
        seen.add(item)
        out.append(item)
    return tuple(out)


def validate_sidecar_data(
    data: Mapping[str, Any],
    *,
    report_sha256: str,
    md_findings: Sequence[MarkdownFindingDescriptor],
    category_counts: Mapping[str, int] | None = None,
    allow_unsealed: bool = False,
) -> tuple[ReviewSidecarMeta | None, list[str]]:
    """Validate a decoded sidecar JSON object against exact schema and Markdown report parity.

    Returns ``(parsed_sidecar, errors)``. ``parsed_sidecar`` is ``None`` whenever ``errors``
    is non-empty.
    """
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return None, ["Review sidecar root must be a JSON object"]

    extra_top = sorted(set(data.keys()) - _TOP_LEVEL_KEYS)
    if extra_top:
        errors.append(f"Unexpected top-level sidecar key(s): {', '.join(extra_top)}")

    schema_ver = data.get("schema_version")
    if schema_ver != SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {SCHEMA_VERSION!r} (got {schema_ver!r})"
        )

    raw_rep_sha = data.get("report_sha256")
    if allow_unsealed:
        if raw_rep_sha is not None:
            if not (isinstance(raw_rep_sha, str) and _SHA256_RE.fullmatch(raw_rep_sha)):
                errors.append(
                    "report_sha256 must be null or 'sha256:<64 lowercase hex>' before sealing"
                )
            elif raw_rep_sha != report_sha256:
                errors.append(
                    f"Sidecar is already sealed for a different report digest ({raw_rep_sha} != {report_sha256}); "
                    "verify sidecar metadata matches the edited report and reset report_sha256 to null before re-sealing"
                )
    else:
        if not isinstance(raw_rep_sha, str) or not _SHA256_RE.fullmatch(raw_rep_sha):
            errors.append(
                "report_sha256 must be 'sha256:<64 lowercase hex>' matching the Markdown report "
                "(run validate_review_report.py --seal-sidecar <report>)"
            )
        elif raw_rep_sha != report_sha256:
            errors.append(
                f"Sidecar report_sha256 mismatch (sidecar has {raw_rep_sha}, report is {report_sha256}; "
                "report changed after sidecar was sealed)"
            )

    if "snapshot" not in data:
        errors.append("Missing required field 'snapshot' (use null if no claim-ledger snapshot)")
        snapshot: str | None = None
    else:
        raw_snap = data.get("snapshot")
        if raw_snap is None:
            snapshot = None
        elif isinstance(raw_snap, str) and _SHA256_RE.fullmatch(raw_snap):
            snapshot = raw_snap
        else:
            errors.append("snapshot must be null or 'sha256:<64 lowercase hex>'")
            snapshot = None

    # --- scope ---
    scope_meta: ReviewScopeMeta | None = None
    raw_scope = data.get("scope")
    if not isinstance(raw_scope, Mapping):
        errors.append("Missing or invalid 'scope' object")
    else:
        extra_scope = sorted(set(raw_scope.keys()) - _SCOPE_KEYS)
        if extra_scope:
            errors.append(f"Unexpected scope key(s): {', '.join(extra_scope)}")
        kind = raw_scope.get("kind")
        if not isinstance(kind, str) or kind not in ALLOWED_SCOPE_KINDS:
            errors.append(
                f"scope.kind must be one of {sorted(ALLOWED_SCOPE_KINDS)} (got {kind!r})"
            )
            kind = ""
        raw_analysis = raw_scope.get("analysis")
        analysis: str | None = None
        if raw_analysis is not None:
            if not _is_clean_str(raw_analysis):
                errors.append(
                    "scope.analysis must be null or a non-empty string with no leading/trailing whitespace"
                )
            else:
                analysis = raw_analysis
        focus_claims = _validate_str_list(raw_scope, "focus_claims", "scope.focus_claims", errors)
        cleared_claims = _validate_str_list(
            raw_scope, "cleared_claims", "scope.cleared_claims", errors
        )
        focus_paths = _validate_str_list(raw_scope, "focus_paths", "scope.focus_paths", errors)
        for i, fp in enumerate(focus_paths):
            if not _is_safe_repo_relpath(fp):
                errors.append(
                    f"scope.focus_paths[{i}] ({fp!r}) must be a clean repo-relative POSIX path "
                    "without leading '/', backslashes, or '..' segments"
                )

        overlap = sorted(set(focus_claims) & set(cleared_claims))
        if overlap:
            errors.append(
                f"scope.focus_claims and scope.cleared_claims overlap on: {', '.join(overlap)}"
            )
        if kind == "whole_repo":
            if analysis is not None:
                errors.append("scope.analysis must be null when scope.kind is 'whole_repo'")
            if focus_claims or cleared_claims or focus_paths:
                errors.append(
                    "scope.focus_claims, cleared_claims, and focus_paths must be empty for 'whole_repo'"
                )
        elif kind == "whole_analysis":
            if analysis is None:
                errors.append("scope.analysis is required when scope.kind is 'whole_analysis'")
            if focus_claims or cleared_claims or focus_paths:
                errors.append(
                    "scope.focus_claims, cleared_claims, and focus_paths must be empty for 'whole_analysis'"
                )
        elif kind == "scoped":
            if not focus_claims and not focus_paths:
                errors.append(
                    "scope.kind 'scoped' requires at least one entry in scope.focus_claims or scope.focus_paths"
                )
        if kind:
            scope_meta = ReviewScopeMeta(
                kind=kind,
                analysis=analysis,
                focus_claims=focus_claims,
                cleared_claims=cleared_claims,
                focus_paths=focus_paths,
            )

    # --- dispatch ---
    dispatch_meta: ReviewDispatchMeta | None = None
    raw_dispatch = data.get("dispatch")
    if not isinstance(raw_dispatch, Mapping):
        errors.append("Missing or invalid 'dispatch' object")
    else:
        extra_disp = sorted(set(raw_dispatch.keys()) - _DISPATCH_KEYS)
        if extra_disp:
            errors.append(f"Unexpected dispatch key(s): {', '.join(extra_disp)}")
        mode = raw_dispatch.get("mode")
        if not isinstance(mode, str) or mode not in ALLOWED_DISPATCH_MODES:
            errors.append(
                f"dispatch.mode must be one of {sorted(ALLOWED_DISPATCH_MODES)} (got {mode!r})"
            )
            mode = ""
        spec_run = raw_dispatch.get("specialists_run")
        if not _is_exact_int(spec_run) or not (0 <= spec_run <= len(CANONICAL_SPECIALISTS)):
            errors.append(
                f"dispatch.specialists_run must be an integer between 0 and {len(CANONICAL_SPECIALISTS)} "
                f"(got {spec_run!r})"
            )
            spec_run = -1
        sub_used = raw_dispatch.get("subagents_used")
        if not _is_exact_int(sub_used) or sub_used < 0:
            errors.append(
                f"dispatch.subagents_used must be a non-negative integer (got {sub_used!r})"
            )
            sub_used = -1
        if mode == "subagents" and sub_used == 0:
            errors.append("dispatch.subagents_used must be >= 1 when dispatch.mode is 'subagents'")
        elif mode in ("inline", "fallback_unavailable") and sub_used > 0:
            errors.append(
                f"dispatch.subagents_used must be 0 when dispatch.mode is {mode!r}"
            )
        if spec_run == 0 and sub_used > 0:
            errors.append(
                "dispatch.subagents_used must be 0 when dispatch.specialists_run is 0"
            )

        self_skipped_pairs: list[tuple[str, str]] = []
        seen_self_skip: set[str] = set()
        if "self_skipped" in raw_dispatch:
            raw_self_skip = raw_dispatch["self_skipped"]
            if not isinstance(raw_self_skip, list):
                errors.append("dispatch.self_skipped must be a list of {specialist, reason} objects")
            else:
                for i, item in enumerate(raw_self_skip):
                    if not isinstance(item, Mapping):
                        errors.append(f"dispatch.self_skipped[{i}] must be an object")
                        continue
                    extra_ss = sorted(set(item.keys()) - _SELF_SKIP_KEYS)
                    if extra_ss or set(item.keys()) != _SELF_SKIP_KEYS:
                        errors.append(
                            f"dispatch.self_skipped[{i}] must have exact keys 'specialist' and 'reason'"
                        )
                        continue
                    sp = item["specialist"]
                    rs = item["reason"]
                    if not isinstance(sp, str) or not isinstance(rs, str) or (sp, rs) not in ALLOWED_SELF_SKIPS:
                        errors.append(
                            f"dispatch.self_skipped[{i}] ({sp!r}: {rs!r}) is not an allowed N/A self-skip "
                            f"(allowed: {sorted(ALLOWED_SELF_SKIPS)})"
                        )
                        continue
                    if sp in seen_self_skip:
                        errors.append(f"dispatch.self_skipped contains duplicate specialist {sp!r}")
                        continue
                    seen_self_skip.add(sp)
                    self_skipped_pairs.append((sp, rs))

        skipped_specs = _validate_str_list(
            raw_dispatch, "skipped_specialists", "dispatch.skipped_specialists", errors
        )
        for sp in skipped_specs:
            if sp not in CANONICAL_SPECIALISTS:
                errors.append(
                    f"dispatch.skipped_specialists contains unknown specialist {sp!r} "
                    f"(expected one of {sorted(CANONICAL_SPECIALISTS)})"
                )
            elif sp in seen_self_skip:
                errors.append(
                    f"Specialist {sp!r} cannot appear in both self_skipped and skipped_specialists"
                )

        if spec_run >= 0 and (
            spec_run + len(self_skipped_pairs) + len(skipped_specs)
        ) > len(CANONICAL_SPECIALISTS):
            errors.append(
                f"dispatch.specialists_run ({spec_run}) + self_skipped ({len(self_skipped_pairs)}) "
                f"+ skipped_specialists ({len(skipped_specs)}) exceeds total canonical specialists "
                f"({len(CANONICAL_SPECIALISTS)})"
            )

        # Cross-check N/A self-skips against actual findings in the Markdown report.
        counts_by_cat: dict[str, int] = dict(category_counts or {})
        if category_counts is None:
            for mf in md_findings:
                counts_by_cat[mf.category] = counts_by_cat.get(mf.category, 0) + 1
        if ("results-and-claims", "no_empirical") in self_skipped_pairs:
            emp_n = counts_by_cat.get("Empirical claims & results", 0)
            if emp_n > 0:
                errors.append(
                    f"dispatch.self_skipped marks results-and-claims 'no_empirical', "
                    f"but report contains {emp_n} finding(s) under 'Empirical claims & results'"
                )
        if ("bioinformatics", "no_biology") in self_skipped_pairs:
            bio_n = counts_by_cat.get("Bioinformatics", 0)
            if bio_n > 0:
                errors.append(
                    f"dispatch.self_skipped marks bioinformatics 'no_biology', "
                    f"but report contains {bio_n} finding(s) under 'Bioinformatics'"
                )

        if mode and spec_run >= 0 and sub_used >= 0:
            dispatch_meta = ReviewDispatchMeta(
                mode=mode,
                specialists_run=spec_run,
                subagents_used=sub_used,
                self_skipped=tuple(self_skipped_pairs),
                skipped_specialists=skipped_specs,
            )

    # --- findings ---
    parsed_findings: list[ReviewFindingMeta] = []
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list):
        errors.append("Missing or invalid 'findings' list")
    else:
        seen_fids: set[str] = set()
        for i, item in enumerate(raw_findings):
            if not isinstance(item, Mapping):
                errors.append(f"findings[{i}] must be an object")
                continue
            extra_fk = sorted(set(item.keys()) - _FINDING_KEYS)
            if extra_fk:
                errors.append(f"findings[{i}] has unexpected key(s): {', '.join(extra_fk)}")
            fid = item.get("id")
            if not isinstance(fid, str) or not _FINDING_ID_RE.fullmatch(fid):
                errors.append(f"findings[{i}].id must match 'F<n>' (got {fid!r})")
                fid = ""
            elif fid in seen_fids:
                errors.append(f"Duplicate finding id {fid!r} in sidecar")
                fid = ""
            else:
                seen_fids.add(fid)

            cat = item.get("category")
            if not isinstance(cat, str) or cat not in EXPECTED_REVIEW_CATEGORIES:
                errors.append(
                    f"findings[{i}].category must be a canonical review category (got {cat!r})"
                )
                cat = ""

            sev = item.get("severity")
            if not isinstance(sev, str) or sev not in ALLOWED_SEVERITIES:
                errors.append(
                    f"findings[{i}].severity must be 'major' or 'minor' (got {sev!r})"
                )
                sev = ""

            f_claims = _validate_str_list(item, "claims", f"findings[{i}].claims", errors)

            raw_blk = item.get("blocking", None)
            if raw_blk is not None and type(raw_blk) is not bool:
                errors.append(
                    f"findings[{i}].blocking must be true, false, or null (got {raw_blk!r})"
                )
                blk: bool | None = None
            else:
                blk = raw_blk

            raw_bnd = item.get("boundary", False)
            if type(raw_bnd) is not bool:
                errors.append(
                    f"findings[{i}].boundary must be a boolean (got {raw_bnd!r})"
                )
                bnd = False
            else:
                bnd = raw_bnd

            if fid and cat and sev:
                parsed_findings.append(
                    ReviewFindingMeta(
                        id=fid,
                        category=cat,
                        severity=sev,
                        claims=f_claims,
                        blocking=blk,
                        boundary=bnd,
                    )
                )

        # Exact 1-to-1 structural parity with Markdown report findings.
        md_ids = [mf.id for mf in md_findings]
        sc_ids = [sf.id for sf in parsed_findings]
        if len(raw_findings) != len(md_findings) or sc_ids != md_ids:
            errors.append(
                f"Sidecar finding IDs {sc_ids} do not match Markdown report findings {md_ids}"
            )
        else:
            for sf, mf in zip(parsed_findings, md_findings):
                if sf.category != mf.category:
                    errors.append(
                        f"Sidecar {sf.id} category {sf.category!r} does not match "
                        f"Markdown report category {mf.category!r}"
                    )
                if sf.severity != mf.severity:
                    errors.append(
                        f"Sidecar {sf.id} severity {sf.severity!r} does not match "
                        f"Markdown report severity {mf.severity!r}"
                    )

    if errors or scope_meta is None or dispatch_meta is None:
        return None, errors

    return (
        ReviewSidecarMeta(
            schema_version=SCHEMA_VERSION,
            report_sha256=report_sha256 if allow_unsealed else raw_rep_sha,
            snapshot=snapshot,
            scope=scope_meta,
            dispatch=dispatch_meta,
            findings=tuple(parsed_findings),
        ),
        [],
    )


def read_report_and_optional_sidecar_bytes(
    report_path: Path,
    *,
    root: Path | None = None,
) -> tuple[bytes, os.stat_result, Path, bytes | None, os.stat_result | None]:
    """Read *report_path* and its optional sibling ``.meta.json`` from a single pinned parent dirfd.

    Eliminates parent-directory swap TOCTOU between checking/reading the report and its sidecar.
    Raises ``ReviewSidecarError`` if either file traverses a symlink or if a present sidecar is
    a symlink, non-regular file, or exceeds ``MAX_SIDECAR_BYTES``.
    """
    sidecar_path = sidecar_path_for(report_path)
    parent_fd, report_name = _open_parent_and_name_nofollow(
        report_path, root=root, label="review report"
    )
    try:
        report_bytes, report_stat = _read_regular_from_dirfd(
            parent_fd, report_name, display_path=report_path, label="review report"
        )
        sidecar_name = sidecar_path.name
        try:
            os.lstat(sidecar_name, dir_fd=parent_fd)
        except FileNotFoundError:
            return report_bytes, report_stat, sidecar_path, None, None
        except OSError as exc:
            raise ReviewSidecarError(
                f"Cannot safely stat review report sidecar {sidecar_path}: {exc}"
            ) from exc
        sidecar_bytes, sidecar_stat = _read_regular_from_dirfd(
            parent_fd,
            sidecar_name,
            display_path=sidecar_path,
            label="review report sidecar",
            max_bytes=MAX_SIDECAR_BYTES,
        )
        return report_bytes, report_stat, sidecar_path, sidecar_bytes, sidecar_stat
    finally:
        os.close(parent_fd)


def validate_sidecar_bytes(
    raw_bytes: bytes,
    *,
    sidecar_path: Path | str,
    report_sha256: str,
    md_findings: Sequence[MarkdownFindingDescriptor],
    category_counts: Mapping[str, int] | None = None,
    allow_unsealed: bool = False,
) -> tuple[ReviewSidecarMeta, str, dict[str, Any]]:
    """Parse and validate already-read sidecar bytes, returning ``(meta, sidecar_sha256, raw_dict)``."""
    raw_dict = parse_strict_json_bytes(raw_bytes, source=sidecar_path)
    parsed, errors = validate_sidecar_data(
        raw_dict,
        report_sha256=report_sha256,
        md_findings=md_findings,
        category_counts=category_counts,
        allow_unsealed=allow_unsealed,
    )
    if errors or parsed is None:
        raise ReviewSidecarError(
            f"Invalid review sidecar {sidecar_path}: " + "; ".join(errors)
        )
    return parsed, sha256_bytes(raw_bytes), raw_dict


def load_and_validate_sidecar(
    sidecar_path: Path,
    *,
    report_sha256: str,
    md_findings: Sequence[MarkdownFindingDescriptor],
    category_counts: Mapping[str, int] | None = None,
    allow_unsealed: bool = False,
    root: Path | None = None,
) -> tuple[ReviewSidecarMeta, str, os.stat_result, dict[str, Any]]:
    """Load, verify, and parse *sidecar_path*, returning ``(meta, sidecar_sha256, stat, raw_dict)``."""
    raw_bytes, st = read_regular_bytes_nofollow(
        sidecar_path, label="review report sidecar", max_bytes=MAX_SIDECAR_BYTES, root=root
    )
    parsed, sc_sha, raw_dict = validate_sidecar_bytes(
        raw_bytes,
        sidecar_path=sidecar_path,
        report_sha256=report_sha256,
        md_findings=md_findings,
        category_counts=category_counts,
        allow_unsealed=allow_unsealed,
    )
    return parsed, sc_sha, st, raw_dict


def seal_sidecar_file(
    sidecar_path: Path,
    *,
    report_sha256: str,
    md_findings: Sequence[MarkdownFindingDescriptor],
    category_counts: Mapping[str, int] | None = None,
    root: Path | None = None,
    report_path: Path | None = None,
) -> tuple[ReviewSidecarMeta, str]:
    """Validate an unsealed sidecar against *report_sha256* and atomically stamp ``report_sha256``."""
    parent_fd, name = _open_parent_and_name_nofollow(
        sidecar_path, root=root, label="review report sidecar"
    )
    parent_fd_st = os.fstat(parent_fd)
    report_name = report_path.name if report_path is not None else None

    def _assert_parent_unchanged() -> None:
        check_fd, _ = _open_parent_and_name_nofollow(
            sidecar_path, root=root, label="review report sidecar"
        )
        try:
            cur_parent_st = os.fstat(check_fd)
        finally:
            os.close(check_fd)
        if (cur_parent_st.st_dev, cur_parent_st.st_ino) != (
            parent_fd_st.st_dev,
            parent_fd_st.st_ino,
        ):
            raise ReviewSidecarError(
                f"Review sidecar parent directory {sidecar_path.parent} changed concurrently during sealing"
            )

    try:
        if fcntl is not None:
            try:
                fcntl.flock(parent_fd, fcntl.LOCK_EX)
            except OSError as exc:
                raise ReviewSidecarError(
                    f"Cannot acquire lock on parent directory while sealing {sidecar_path}: {exc}"
                ) from exc
        orig_bytes, st = _read_regular_from_dirfd(
            parent_fd,
            name,
            display_path=sidecar_path,
            label="review report sidecar",
            max_bytes=MAX_SIDECAR_BYTES,
        )
        raw_dict = parse_strict_json_bytes(orig_bytes, source=sidecar_path)
        parsed, errors = validate_sidecar_data(
            raw_dict,
            report_sha256=report_sha256,
            md_findings=md_findings,
            category_counts=category_counts,
            allow_unsealed=True,
        )
        if errors or parsed is None:
            raise ReviewSidecarError(
                f"Invalid review sidecar {sidecar_path}: " + "; ".join(errors)
            )
        sealed_dict = dict(raw_dict)
        sealed_dict["report_sha256"] = report_sha256
        try:
            payload = (json.dumps(sealed_dict, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        except (UnicodeEncodeError, ValueError, TypeError) as exc:
            raise ReviewSidecarError(f"Cannot encode sealed sidecar {sidecar_path}: {exc}") from exc

        tmp_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            tmp_flags |= os.O_NOFOLLOW
        mode = stat.S_IMODE(st.st_mode)
        tmp_name = ""
        tmp_fd = -1
        for _ in range(16):
            candidate = f".{name}.{secrets.token_hex(8)}.tmp"
            try:
                tmp_fd = os.open(candidate, tmp_flags, mode, dir_fd=parent_fd)
                tmp_name = candidate
                break
            except FileExistsError:
                continue
        if tmp_fd < 0 or not tmp_name:
            raise ReviewSidecarError(f"Failed to allocate temp file while sealing {sidecar_path}")

        replaced = False
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                os.fchmod(handle.fileno(), mode)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            cur_bytes, st2 = _read_regular_from_dirfd(
                parent_fd,
                name,
                display_path=sidecar_path,
                label="review report sidecar",
                max_bytes=MAX_SIDECAR_BYTES,
            )
            if (
                (st2.st_dev, st2.st_ino, st2.st_size, st2.st_mtime_ns)
                != (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                or cur_bytes != orig_bytes
            ):
                raise ReviewSidecarError(
                    f"Review sidecar {sidecar_path} changed concurrently during sealing; re-run --seal-sidecar"
                )
            if report_name is not None and report_path is not None:
                cur_rep_bytes, _ = _read_regular_from_dirfd(
                    parent_fd,
                    report_name,
                    display_path=report_path,
                    label="review report",
                )
                if sha256_bytes(cur_rep_bytes) != report_sha256:
                    raise ReviewSidecarError(
                        f"Review report {report_path} changed concurrently during sealing; re-run --seal-sidecar"
                    )
            _assert_parent_unchanged()
            os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            replaced = True
        except Exception:
            if not replaced:
                try:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                except OSError:
                    pass
            raise
        if report_name is not None and report_path is not None:
            post_rep_bytes, _ = _read_regular_from_dirfd(
                parent_fd,
                report_name,
                display_path=report_path,
                label="review report",
            )
            if sha256_bytes(post_rep_bytes) != report_sha256:
                raise ReviewSidecarError(
                    f"Review report {report_path} changed concurrently after sealing; re-verify and re-seal"
                )
        _assert_parent_unchanged()
        return parsed, sha256_bytes(payload)
    finally:
        os.close(parent_fd)
