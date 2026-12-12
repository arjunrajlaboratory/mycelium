#!/usr/bin/env python3
"""check_report_values — flag stale or locator-mismatched report numbers.

A number registered with ``register_value(..., source=...)`` records the
repository-relative path, SHA-256 and locator of the file it was read from.
This checker recomputes each source's hash and, for structured dict locators
pointing at CSV, TSV, or JSON files, evaluates the locator against the verified
bytes on disk:

===========================  ========  =======================================
finding                      severity  meaning
===========================  ========  =======================================
``stale-value``              error     the source file's hash differs from the
                                       one recorded when the number was
                                       registered
``source-missing``           error     the source file is gone
``source-invalid``           error     malformed path (absolute, ``..``, a
                                       symlinked component), bad hash, invalid
                                       locator or role, an explicit ``null``
                                       source or sources, or a number entry
                                       that is not an object
``source-unreadable``        error     the file exists but cannot be hashed or
                                       parsed (not a regular file, changed
                                       while read, invalid UTF-8 / JSON / CSV)
``locator-missing``          error     a structured dict locator targets a
                                       row, column, key, pointer, or cell that
                                       does not exist in the source file
``locator-ambiguous``        error     a structured dict locator matched more
                                       than one column, row, duplicate JSON
                                       key, or both a literal and nested JSON
                                       key path
``locator-value-mismatch``   error     the scalar resolved at the locator
                                       disagrees with the registered ``value``
``unchecked-value``          warning   neither a ``source`` nor a ``sources``
                                       field (legacy, or never linked); an
                                       error under ``--strict``
``locator-unchecked``        info      optional (``--report-unchecked-locators``):
                                       locator was not evaluated (legacy string
                                       locator, free-form ``query``, binary /
                                       non-CSV/TSV/JSON format, or oversized)
===========================  ========  =======================================

The fix for a stale number is always to rerun the analysis that registers
it and redo the report's Phase 1 merge. Refreshing the recorded hash would
bless a number computed from bytes that no longer exist.

Used three ways, with one implementation:

- standalone: ``check_report_values.py --manifest reports/.manifest.json``
  (or ``--fragment outputs/numbers.json``); the TeX gate runs this before
  rendering macros;
- from ``sync_html_report.py``: error findings block the sync;
- from ``check_html_report.py --manifest``: findings join the HTML gate.

Exit codes: 0 clean, 1 any error (or any warning with ``--strict``), 2 bad
input. ``--explain`` names, for a stale source, the recorded call that
wrote its current content, from the lineage index (read-only: it never
writes the index cache). A call is named only when its index verdict says
it is still current; a write with the same bytes that a later recorded
write superseded is reported (``current-bytes-match-superseded-write``)
but not credited.
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import errno
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

SHA_RX = re.compile(r"[0-9a-f]{64}")
LOCATOR_KEYS = frozenset({
    "row", "column", "key", "sheet", "cell", "query",
    "where", "index_col", "pointer",
})
SOURCE_ROLES = frozenset({"value", "dependency"})
FINDING_SCHEMA = "mycelium.report_finding.v1"

_TABULAR_EXTS = frozenset({".csv", ".tsv", ".tab"})
_JSON_EXTS = frozenset({".json"})
_LOCATOR_PARSE_EXTS = _TABULAR_EXTS | _JSON_EXTS
_MAX_LOCATOR_PARSE_BYTES = 10 * 1024 * 1024
_MAX_CSV_ROWS = 200_000
_MAX_CSV_CELLS = 2_000_000
_MAX_CSV_FIELD_SIZE = 131_072
_MAX_DIAGNOSTIC_STR = 200
_FLOAT_REL_TOL = 1e-9
_FLOAT_ABS_TOL = 1e-12
_A1_CELL_RX = re.compile(r"^([A-Za-z]{1,8})([1-9][0-9]{0,11})$")
_CANONICAL_INDEX_RX = re.compile(r"^(?:0|[1-9][0-9]{0,11})$")
# Shared strict ASCII CSV numeric grammar (imported by sync_html_report.py):
# linear-time unambiguous grammar rejecting Unicode digits, whitespace-padded
# cells, underscores ("1_000"), leading-zero IDs ("007"), and non-finite tokens.
_STRICT_NUMBER_RX = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_LEADING_ZERO_RX = re.compile(r"[+-]?0[0-9]")
_CSV_UNQUOTED_SPAN_RX = {
    ",": re.compile(r'[^",\r\n]+'),
    "\t": re.compile(r'[^"\t\r\n]+'),
}
_CSV_QUOTED_SPAN_RX = re.compile(r'[^"]+')


def _strict_no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r}")


def _strict_manifest_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ValueError(f"non-finite JSON number {token!r}")
    return val


def load_json_strict_keys(text: str) -> Any:
    """Parse a JSON manifest or fragment, rejecting duplicate object keys,
    non-standard ``NaN``/``Infinity`` constants, overflowing non-finite floats,
    and excessive nesting."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_strict_no_dup_pairs,
            parse_constant=_reject_json_constant,
            parse_float=_strict_manifest_float,
        )
    except (RecursionError, OverflowError) as exc:
        raise ValueError("JSON nesting or number out of range") from exc


def _root_for_traversal(repo_root: Path) -> Path:
    """Return the repository root path for descriptor-pinned traversal.

    Preserves symlinked root spellings (e.g. ``current -> A``) when
    ``repo_root`` contains no ``..`` segments so root-symlink retargeting
    remains detectable; resolves physically via ``os.path.realpath`` whenever
    ``repo_root`` contains ``..`` so lexical normalization never contradicts
    OS symlink traversal (e.g. ``B/sub/..`` where ``B/sub -> A/sub``).
    """
    raw = Path(os.fspath(repo_root))
    if ".." in raw.parts:
        return Path(os.path.realpath(raw))
    if raw.is_absolute():
        return raw
    return Path(os.path.join(os.getcwd(), raw))


def resolve_repo_root(start: Path, explicit: Path | None = None) -> Path:
    """The frame number sources are recorded in: ``explicit`` if given,
    else the nearest ancestor of ``start`` with ``.living/``, else the git
    toplevel, else ``start``. ``register_value`` uses the same order."""
    if explicit is not None:
        return _root_for_traversal(explicit)
    start = _root_for_traversal(start)
    for candidate in (start, *start.parents):
        if (candidate / ".living").is_dir():
            return candidate
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    try:
        top = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5)
        if top.returncode == 0 and top.stdout.strip():
            return Path(top.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return start


def _is_valid_utf8_str(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    try:
        val.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _safe_utf8_text(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _safe_diag_repr(val: Any, *, max_chars: int = _MAX_DIAGNOSTIC_STR) -> str:
    if isinstance(val, str):
        if len(val) > max_chars:
            head = val[:max_chars] + f"... <truncated, {len(val)} chars total>"
            return _safe_utf8_text(repr(head))
        return _safe_utf8_text(repr(val))
    raw = repr(val)
    if len(raw) > max_chars + 64:
        raw = raw[:max_chars] + f"... <truncated, {len(raw)} chars>"
    return _safe_utf8_text(raw)


def _finding(code: str, severity: str, number_id: Any, message: str, **extra: Any) -> dict:
    if isinstance(number_id, float) and not math.isfinite(number_id):
        number_id = None
    elif isinstance(number_id, str):
        number_id = _safe_utf8_text(number_id)
    if "path" in extra:
        raw_path = extra["path"]
        if raw_path is None:
            pass
        elif isinstance(raw_path, str):
            extra["path"] = _safe_utf8_text(raw_path)
        else:
            extra["path"] = None
    return {"schema": FINDING_SCHEMA, "code": code, "severity": severity,
            "id": number_id, "message": _safe_utf8_text(message), **extra}


def _parse_json_pointer(pointer: str) -> list[str] | None:
    """Decode an RFC-6901 JSON Pointer (must start with ``/``), or None if invalid."""
    if not _is_valid_utf8_str(pointer) or not pointer.startswith("/"):
        return None
    tokens: list[str] = []
    for raw in pointer[1:].split("/"):
        out: list[str] = []
        i = 0
        n = len(raw)
        while i < n:
            ch = raw[i]
            if ch == "~":
                if i + 1 >= n:
                    return None
                nxt = raw[i + 1]
                if nxt == "0":
                    out.append("~")
                elif nxt == "1":
                    out.append("/")
                else:
                    return None
                i += 2
            else:
                out.append(ch)
                i += 1
        tokens.append("".join(out))
    return tokens


def _valid_where(where: Any) -> bool:
    if not isinstance(where, dict) or not where:
        return False
    for k, v in where.items():
        if not _is_valid_utf8_str(k) or not k:
            return False
        if isinstance(v, float):
            if not math.isfinite(v):
                return False
        elif isinstance(v, str):
            if not _is_valid_utf8_str(v):
                return False
        elif not isinstance(v, (int, bool)):
            return False
    return True


def _valid_locator(locator: Any) -> bool:
    if isinstance(locator, str):
        return _is_valid_utf8_str(locator) and bool(locator.strip())
    if not isinstance(locator, dict) or not locator:
        return False
    keys = set(locator)
    if keys - LOCATOR_KEYS:
        return False
    for k, v in locator.items():
        if k in ("row", "sheet", "column", "key"):
            if isinstance(v, bool):
                return False
            if isinstance(v, int):
                if v < 0:
                    return False
            elif not _is_valid_utf8_str(v) or v == "":
                return False
        elif k == "where":
            if not _valid_where(v):
                return False
        elif k == "pointer":
            if _parse_json_pointer(v) is None:
                return False
        elif k == "index_col":
            if not _is_valid_utf8_str(v) or v == "":
                return False
        else:
            if isinstance(v, bool) or not _is_valid_utf8_str(v) or v == "":
                return False
    if "query" in keys and len(keys) > 1:
        return False
    if "row" in keys and "where" in keys:
        return False
    if "index_col" in keys and not isinstance(locator.get("row"), str):
        return False
    if "key" in keys and "pointer" in keys:
        return False
    if "cell" in keys and (keys & {"row", "column", "where", "index_col"}):
        return False
    if (keys & {"key", "pointer"}) and (keys & {"row", "column", "where", "index_col", "cell", "sheet"}):
        return False
    return True


def _valid_locator_for_path(locator: Any, rel: Any) -> tuple[bool, str | None]:
    """Validate locator syntax and format-specific constraints for ``rel``.

    Mirrors ``register_value._valid_locator_for_path`` and
    ``provenance-schema.json`` so registration, schema validation, and
    evaluation agree on every supported and unsupported format.
    """
    if not _valid_locator(locator):
        return False, "has no valid locator"
    if isinstance(locator, str) or "query" in locator or not isinstance(rel, str):
        return True, None
    ext = Path(rel).suffix.lower()
    keys = set(locator)
    if ext in _TABULAR_EXTS:
        if keys & {"key", "pointer"}:
            return (
                False,
                f"locator keys {sorted(keys & {'key', 'pointer'})} apply to JSON "
                "sources, not CSV/TSV (use row/column/where/cell)",
            )
        if "sheet" in keys:
            return False, "locator key 'sheet' does not apply to CSV/TSV files"
        if "column" in keys and not isinstance(locator["column"], str):
            return (
                False,
                f"CSV/TSV locator 'column' must be a column name string "
                f"(got {locator['column']!r})",
            )
        if "cell" in keys and _parse_a1_cell(locator["cell"]) is None:
            return (
                False,
                f"cell locator {_safe_diag_repr(locator['cell'])} is not valid A1 notation "
                "(expected e.g. 'B2')",
            )
    elif ext in _JSON_EXTS:
        if keys & {"cell", "sheet"}:
            return (
                False,
                f"locator keys {sorted(keys & {'cell', 'sheet'})} do not apply to JSON files",
            )
        if "key" in keys and not isinstance(locator["key"], str):
            return (
                False,
                f"JSON locator 'key' must be a string path (got {locator['key']!r})",
            )
        if "column" in keys and not isinstance(locator["column"], str):
            return (
                False,
                f"JSON record locator 'column' must be a key name string "
                f"(got {locator['column']!r})",
            )
        if "row" in keys and isinstance(locator["row"], str) and "index_col" not in keys:
            return (
                False,
                "string `row` lookup on a JSON array requires `index_col` or `where`",
            )
    return True, None


def _valid_role(role: Any) -> bool:
    return isinstance(role, str) and role in SOURCE_ROLES


def _identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _is_symlink_errno(err: int | None) -> bool:
    return err in (errno.ELOOP, getattr(errno, "EMLINK", -1))


def _validate_rel_parts(rel: Any) -> tuple[tuple[str, ...] | None, str | None]:
    if not isinstance(rel, str) or not rel:
        return None, "source has no path"
    if "\0" in rel:
        return None, f"source path {rel!r} must be repository-relative without NUL bytes"
    try:
        rel.encode("utf-8")
    except UnicodeEncodeError:
        return None, f"source path {rel!r} is not valid UTF-8"
    if os.path.isabs(rel) or rel.startswith(("/", "\\")):
        return None, f"source path {rel!r} must be repository-relative without `..`"
    raw_parts = Path(rel).parts
    if ".." in raw_parts:
        return None, f"source path {rel!r} must be repository-relative without `..`"
    parts = tuple(p for p in raw_parts if p and p != ".")
    if not parts:
        return None, f"source path {rel!r} refers to repository root"
    return parts, None


def _open_dir_chain_nofollow(
    root_orig: Path,
    parent_parts: tuple[str, ...],
    rel: str,
) -> tuple[int | None, tuple[int, int] | None, str | None, str | None]:
    """Open ``root_orig`` (preserving unresolved symlink spelling so root
    retargeting can be detected on rewalk) and walk ``parent_parts``
    step-by-step with ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW``.

    Returns ``(parent_fd, root_dev_ino, err_kind, detail)`` where ``err_kind``
    is ``None``, ``"invalid"``, ``"missing"``, or ``"unreadable"``."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    use_dir_fd = os.open in os.supports_dir_fd
    try:
        cur_fd = os.open(root_orig, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except FileNotFoundError:
        return None, None, "missing", "missing"
    except OSError as exc:
        return None, None, "unreadable", f"cannot open repository root: {exc.strerror or exc}"
    try:
        root_st = os.fstat(cur_fd)
    except OSError as exc:
        os.close(cur_fd)
        return None, None, "unreadable", f"cannot stat repository root: {exc.strerror or exc}"
    root_dev_ino = (root_st.st_dev, root_st.st_ino)
    cur_path = root_orig
    try:
        for part in parent_parts:
            cur_path = cur_path / part
            try:
                nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd) if use_dir_fd else os.open(cur_path, dir_flags)
            except FileNotFoundError:
                os.close(cur_fd)
                return None, None, "missing", "missing"
            except NotADirectoryError:
                is_link = False
                try:
                    st_bad = (
                        os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
                        if os.stat in os.supports_dir_fd
                        else os.stat(cur_path, follow_symlinks=False)
                    )
                    is_link = stat.S_ISLNK(st_bad.st_mode)
                except OSError:
                    pass
                os.close(cur_fd)
                if is_link:
                    return None, None, "invalid", f"source path {rel!r} goes through a symlink ({part})"
                return None, None, "invalid", f"source path {rel!r} traverses a non-directory ({part})"
            except OSError as exc:
                os.close(cur_fd)
                if _is_symlink_errno(exc.errno):
                    return None, None, "invalid", f"source path {rel!r} goes through a symlink ({part})"
                if exc.errno == errno.ENAMETOOLONG:
                    return None, None, "invalid", f"source path {rel!r} exceeds OS path length limit ({part})"
                return None, None, "unreadable", f"cannot open directory {part!r}: {exc.strerror or exc}"
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd, root_dev_ino, None, None
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise


def _fresh_stat_contained(
    root_orig: Path,
    expected_root_dev_ino: tuple[int, int],
    parent_parts: tuple[str, ...],
    leaf: str,
    rel: str,
) -> os.stat_result:
    """Independently rewalk from the original unresolved ``root_orig`` ->
    ``parent_parts`` -> ``leaf`` with ``O_DIRECTORY | O_NOFOLLOW``, verify
    that ``root_orig`` still resolves to ``expected_root_dev_ino``, and stat
    ``leaf`` without following symlinks."""
    fresh_parent_fd, fresh_root_dev_ino, err_kind, detail = _open_dir_chain_nofollow(
        root_orig, parent_parts, rel
    )
    if err_kind is not None or fresh_parent_fd is None or fresh_root_dev_ino is None:
        raise OSError(detail or "changed while it was read")
    use_dir_fd = os.stat in os.supports_dir_fd
    leaf_path = root_orig.joinpath(*parent_parts, leaf)
    try:
        if fresh_root_dev_ino != expected_root_dev_ino:
            raise OSError("repository root changed while it was read")
        return (
            os.stat(leaf, dir_fd=fresh_parent_fd, follow_symlinks=False)
            if use_dir_fd
            else os.stat(leaf_path, follow_symlinks=False)
        )
    finally:
        os.close(fresh_parent_fd)


def _read_regular_fd_stable(
    fd: int,
    *,
    restat_fn: Any,
    retain_bytes: bool = False,
    max_bytes: int = _MAX_LOCATOR_PARSE_BYTES,
) -> tuple[
    str | None,
    str | None,
    tuple[int, int, int, int, int] | None,
    bytes | None,
    bool,
]:
    try:
        before = os.fstat(fd)
    except OSError as exc:
        return None, f"cannot stat: {exc.strerror or exc}", None, None, False
    if not stat.S_ISREG(before.st_mode):
        return None, "not a regular file", None, None, False
    too_large = retain_bytes and before.st_size > max_bytes
    chunks: list[bytes] | None = [] if (retain_bytes and not too_large) else None
    total = 0
    digest = hashlib.sha256()
    while True:
        try:
            chunk = os.read(fd, 1 << 20)
        except OSError as exc:
            return None, f"cannot read: {exc.strerror or exc}", None, None, False
        if not chunk:
            break
        digest.update(chunk)
        total += len(chunk)
        if chunks is not None:
            if total <= max_bytes:
                chunks.append(chunk)
            else:
                chunks = None
                too_large = True
    try:
        after = os.fstat(fd)
        on_path = restat_fn()
    except OSError:
        return None, "changed while it was read", None, None, False
    if (
        not stat.S_ISREG(on_path.st_mode)
        or _identity(before) != _identity(after)
        or _identity(before) != _identity(on_path)
    ):
        return None, "changed while it was read", None, None, False
    raw = b"".join(chunks) if chunks is not None else None
    return digest.hexdigest(), None, _identity(before), raw, too_large


class _HashCache:
    """Digests (and, when needed for structured locator evaluation, exact
    verified bytes) already read in one check, keyed by canonical path plus
    ``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)``."""

    def __init__(self, *, max_parse_bytes: int = _MAX_LOCATOR_PARSE_BYTES) -> None:
        self._digests: dict[tuple[str, tuple[int, int, int, int, int]], str] = {}
        self._bytes: dict[tuple[str, tuple[int, int, int, int, int]], tuple[bytes | None, bool]] = {}
        self.max_parse_bytes = max_parse_bytes
        self.hashed = 0  # files actually read, for tests

    def evict_bytes(self, canonical_path: str) -> None:
        for k in [k for k in self._bytes if k[0] == canonical_path]:
            self._bytes.pop(k, None)

    def clear_bytes(self) -> None:
        self._bytes.clear()

    def sha256(self, path: Path) -> tuple[str | None, str | None]:
        digest, problem, _raw, _too_large, _ident = self.sha256_and_bytes(
            path, retain_bytes=False
        )
        return digest, problem

    def sha256_and_bytes(
        self,
        path: Path,
        *,
        retain_bytes: bool = False,
    ) -> tuple[
        str | None,
        str | None,
        bytes | None,
        bool,
        tuple[int, int, int, int, int] | None,
    ]:
        real = os.path.realpath(path)
        try:
            st = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            return None, "missing", None, False, None
        except OSError:
            st = None
        if st is not None and stat.S_ISREG(st.st_mode):
            ident = _identity(st)
            key = (real, ident)
            cached = self._digests.get(key)
            if cached is not None and (not retain_bytes or key in self._bytes):
                try:
                    again = os.stat(path, follow_symlinks=False)
                except OSError:
                    again = None
                if again is not None and _identity(again) == ident:
                    raw_bytes, too_large = self._bytes.get(key, (None, False))
                    return cached, None, raw_bytes, too_large, ident
        self.hashed += 1
        digest, problem, ident, raw_bytes, too_large = _stable_sha256_read(
            path, retain_bytes=retain_bytes, max_bytes=self.max_parse_bytes
        )
        if digest is not None and ident is not None:
            key = (real, ident)
            self._digests[key] = digest
            if retain_bytes:
                self._bytes[key] = (raw_bytes, too_large)
        return digest, problem, raw_bytes, too_large, ident

    def sha256_contained(
        self,
        repo_root: Path,
        rel: str,
        parts: tuple[str, ...],
        *,
        retain_bytes: bool = False,
        parsed_already: bool = False,
    ) -> tuple[
        str | None,
        str | None,
        str | None,
        bytes | None,
        bool,
        tuple[int, int, int, int, int] | None,
        str | None,
        tuple[int, int] | None,
    ]:
        """Descriptor-pinned containment read: opens the unresolved ``repo_root``
        (capturing its ``(st_dev, st_ino)``), walks every parent component via
        ``dir_fd`` with ``O_DIRECTORY | O_NOFOLLOW``, opens the leaf with
        ``O_NOFOLLOW | O_NONBLOCK``, and independently rewalks from ``repo_root``
        after reading (and on cache hits) to detect both ancestor renames and
        root symlink retargeting.

        Returns ``(digest, err_kind, detail, raw_bytes, too_large, ident,
        canonical_key, root_dev_ino)`` where ``err_kind`` is ``None``,
        ``"invalid"``, ``"missing"``, or ``"unreadable"``.
        """
        root_orig = _root_for_traversal(repo_root)
        parent_parts, leaf = parts[:-1], parts[-1]
        parent_fd, root_dev_ino, dir_err_kind, dir_detail = _open_dir_chain_nofollow(
            root_orig, parent_parts, rel
        )
        if dir_err_kind is not None or parent_fd is None or root_dev_ino is None:
            return None, dir_err_kind, dir_detail, None, False, None, None, None
        canonical = f"{root_dev_ino[0]}:{root_dev_ino[1]}:{'/'.join(parts)}"
        use_dir_fd = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
        leaf_path = root_orig.joinpath(*parts)
        try:
            def _stat_leaf() -> os.stat_result:
                if use_dir_fd:
                    return os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                return os.stat(leaf_path, follow_symlinks=False)

            def _fresh_stat_leaf() -> os.stat_result:
                return _fresh_stat_contained(root_orig, root_dev_ino, parent_parts, leaf, rel)

            try:
                st = _stat_leaf()
            except FileNotFoundError:
                return None, "missing", "missing", None, False, None, None, root_dev_ino
            except OSError as exc:
                if exc.errno == errno.ENAMETOOLONG:
                    return (
                        None, "invalid",
                        f"source path {rel!r} exceeds OS path length limit ({leaf})",
                        None, False, None, None, root_dev_ino,
                    )
                st = None

            if st is not None:
                if stat.S_ISLNK(st.st_mode):
                    return (
                        None, "invalid",
                        f"source path {rel!r} goes through a symlink ({leaf})",
                        None, False, None, None, root_dev_ino,
                    )
                if stat.S_ISREG(st.st_mode):
                    ident = _identity(st)
                    key = (canonical, ident)
                    cached = self._digests.get(key)
                    if cached is not None and (not retain_bytes or parsed_already or key in self._bytes):
                        try:
                            again = _fresh_stat_leaf()
                        except OSError:
                            again = None
                        if again is not None and stat.S_ISREG(again.st_mode) and _identity(again) == ident:
                            raw_bytes, too_large = self._bytes.get(key, (None, False))
                            return cached, None, None, raw_bytes, too_large, ident, canonical, root_dev_ino

            open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(leaf, open_flags, dir_fd=parent_fd) if use_dir_fd else os.open(leaf_path, open_flags)
            except FileNotFoundError:
                return None, "missing", "missing", None, False, None, None, root_dev_ino
            except OSError as exc:
                if _is_symlink_errno(exc.errno):
                    return (
                        None, "invalid",
                        f"source path {rel!r} goes through a symlink ({leaf})",
                        None, False, None, None, root_dev_ino,
                    )
                if exc.errno == errno.ENAMETOOLONG:
                    return (
                        None, "invalid",
                        f"source path {rel!r} exceeds OS path length limit ({leaf})",
                        None, False, None, None, root_dev_ino,
                    )
                return (
                    None, "unreadable",
                    f"cannot open: {exc.strerror or exc}",
                    None, False, None, None, root_dev_ino,
                )
            try:
                self.hashed += 1
                digest, problem, ident, raw_bytes, too_large = _read_regular_fd_stable(
                    fd,
                    restat_fn=_fresh_stat_leaf,
                    retain_bytes=retain_bytes,
                    max_bytes=self.max_parse_bytes,
                )
            finally:
                os.close(fd)
            if digest is None or ident is None:
                return None, "unreadable", problem, None, False, None, None, root_dev_ino
            key = (canonical, ident)
            self._digests[key] = digest
            if retain_bytes:
                self._bytes[key] = (raw_bytes, too_large)
            return digest, None, None, raw_bytes, too_large, ident, canonical, root_dev_ino
        finally:
            os.close(parent_fd)


def _stable_sha256(path: Path) -> tuple[str | None, str | None]:
    """(digest, problem): the file's hash, only if its identity did not
    change while it was read."""
    digest, problem, _ = _stable_sha256_ident(path)
    return digest, problem


def _stable_sha256_ident(path: Path) -> tuple[str | None, str | None,
                                              tuple[int, int, int, int, int] | None]:
    """(digest, problem, identity) as ``_stable_sha256``, plus the identity
    the file had while it was read."""
    digest, problem, ident, _raw, _too_large = _stable_sha256_read(path, retain_bytes=False)
    return digest, problem, ident


def _stable_sha256_read(
    path: Path,
    *,
    retain_bytes: bool = False,
    max_bytes: int = _MAX_LOCATOR_PARSE_BYTES,
) -> tuple[
    str | None,
    str | None,
    tuple[int, int, int, int, int] | None,
    bytes | None,
    bool,
]:
    """Single-pass ``O_NOFOLLOW | O_NONBLOCK`` read returning
    ``(digest, problem, identity, raw_bytes_or_none, too_large)``."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, "missing", None, None, False
    except OSError as exc:
        return None, f"cannot open: {exc.strerror or exc}", None, None, False
    try:
        return _read_regular_fd_stable(
            fd,
            restat_fn=lambda: os.stat(path, follow_symlinks=False),
            retain_bytes=retain_bytes,
            max_bytes=max_bytes,
        )
    finally:
        os.close(fd)


def _source_path(repo_root: Path, rel: Any) -> tuple[Path | None, str | None]:
    parts, err = _validate_rel_parts(rel)
    if parts is None:
        return None, err
    current = Path(os.path.realpath(repo_root))
    for part in parts:
        current = current / part
        try:
            if current.is_symlink():
                return None, f"source path {rel!r} goes through a symlink ({part})"
        except OSError as exc:
            return None, f"source path {rel!r} cannot be validated ({exc.strerror or exc})"
    return current, None


class _DuplicateJsonKey:
    """Sentinel stored when a JSON object repeats a key."""

    def __init__(self, count: int) -> None:
        self.count = count


def _dedup_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            prev = out[k]
            out[k] = _DuplicateJsonKey(
                prev.count + 1 if isinstance(prev, _DuplicateJsonKey) else 2
            )
        else:
            out[k] = v
    return out


_ParsedTable = tuple[list[list[str]], list[list[str]], dict[str, list[int]]]


def _parse_strict_delimited(
    text: str,
    delim: str,
    kind_label: str,
) -> tuple[_ParsedTable | None, str | None, bool]:
    """Strict linear-time RFC-4180 CSV/TSV parser.

    Enforces:
    - no NUL bytes (checked by caller);
    - no unescaped ``"`` inside unquoted fields;
    - no trailing characters after a closing ``"`` before delimiter/EOL/EOF;
    - no unterminated quoted fields;
    - per-field character cap (``_MAX_CSV_FIELD_SIZE``);
    - uniform column count across all non-empty (logical) rows;
    - row and total-cell caps (``_MAX_CSV_ROWS``, ``_MAX_CSV_CELLS``).

    Blank lines are kept as ``[]`` in ``raw_rows`` (preserving physical A1
    ``cell`` coordinates) and skipped in ``logical_rows`` (matching
    ``sync_html_report.py`` and ``pandas.read_csv``).
    """
    unquoted_rx = _CSV_UNQUOTED_SPAN_RX[delim]
    raw_rows: list[list[str]] = []
    logical_rows: list[list[str]] = []
    expected_width: int | None = None
    cells = 0
    i = 0
    n = len(text)
    line_no = 1

    while i < n:
        if len(raw_rows) >= _MAX_CSV_ROWS:
            return None, None, True
        ch = text[i]
        if ch == "\r":
            i += 2 if (i + 1 < n and text[i + 1] == "\n") else 1
            line_no += 1
            raw_rows.append([])
            continue
        if ch == "\n":
            i += 1
            line_no += 1
            raw_rows.append([])
            continue

        row_start_line = line_no
        row: list[str] = []
        while True:
            cells += 1
            if cells > _MAX_CSV_CELLS:
                return None, None, True
            if i < n and text[i] == '"':
                i += 1
                parts: list[str] = []
                field_len = 0
                closed = False
                while i < n:
                    m = _CSV_QUOTED_SPAN_RX.match(text, i)
                    if m is not None:
                        chunk = m.group(0)
                        field_len += len(chunk)
                        if field_len > _MAX_CSV_FIELD_SIZE:
                            return (
                                None,
                                f"malformed {kind_label}: field larger than field limit "
                                f"({_MAX_CSV_FIELD_SIZE})",
                                False,
                            )
                        if "\n" in chunk:
                            line_no += chunk.count("\n")
                        parts.append(chunk)
                        i = m.end()
                        if i >= n:
                            break
                    if i + 1 < n and text[i + 1] == '"':
                        field_len += 1
                        if field_len > _MAX_CSV_FIELD_SIZE:
                            return (
                                None,
                                f"malformed {kind_label}: field larger than field limit "
                                f"({_MAX_CSV_FIELD_SIZE})",
                                False,
                            )
                        parts.append('"')
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                if not closed:
                    return (
                        None,
                        f"malformed {kind_label}: unterminated quoted field (line {row_start_line})",
                        False,
                    )
                row.append("".join(parts))
                if i >= n:
                    break
                nxt = text[i]
                if nxt == delim:
                    i += 1
                    if i >= n:
                        cells += 1
                        if cells > _MAX_CSV_CELLS:
                            return None, None, True
                        row.append("")
                        break
                    if text[i] in ("\r", "\n"):
                        cells += 1
                        if cells > _MAX_CSV_CELLS:
                            return None, None, True
                        row.append("")
                        if text[i] == "\r":
                            i += 2 if (i + 1 < n and text[i + 1] == "\n") else 1
                        else:
                            i += 1
                        line_no += 1
                        break
                    continue
                if nxt == "\r":
                    i += 2 if (i + 1 < n and text[i + 1] == "\n") else 1
                    line_no += 1
                    break
                if nxt == "\n":
                    i += 1
                    line_no += 1
                    break
                return (
                    None,
                    f"malformed {kind_label}: unexpected character {nxt!r} after closing quote "
                    f"(line {line_no})",
                    False,
                )
            else:
                m = unquoted_rx.match(text, i)
                if m is not None:
                    field = m.group(0)
                    if len(field) > _MAX_CSV_FIELD_SIZE:
                        return (
                            None,
                            f"malformed {kind_label}: field larger than field limit "
                            f"({_MAX_CSV_FIELD_SIZE})",
                            False,
                        )
                    i = m.end()
                else:
                    field = ""
                if i < n and text[i] == '"':
                    return (
                        None,
                        f"malformed {kind_label}: unescaped quote in unquoted field (line {line_no})",
                        False,
                    )
                row.append(field)
                if i >= n:
                    break
                nxt = text[i]
                if nxt == delim:
                    i += 1
                    if i >= n:
                        cells += 1
                        if cells > _MAX_CSV_CELLS:
                            return None, None, True
                        row.append("")
                        break
                    if text[i] in ("\r", "\n"):
                        cells += 1
                        if cells > _MAX_CSV_CELLS:
                            return None, None, True
                        row.append("")
                        if text[i] == "\r":
                            i += 2 if (i + 1 < n and text[i + 1] == "\n") else 1
                        else:
                            i += 1
                        line_no += 1
                        break
                    continue
                if nxt == "\r":
                    i += 2 if (i + 1 < n and text[i + 1] == "\n") else 1
                    line_no += 1
                    break
                if nxt == "\n":
                    i += 1
                    line_no += 1
                    break

        raw_rows.append(row)
        logical_rows.append(row)
        if expected_width is None:
            expected_width = len(row)
        elif len(row) != expected_width:
            return (
                None,
                f"malformed {kind_label}: inconsistent column count at line {row_start_line} "
                f"(expected {expected_width}, got {len(row)})",
                False,
            )

    header_index: dict[str, list[int]] = {}
    if logical_rows:
        for col_pos, col_name in enumerate(logical_rows[0]):
            header_index.setdefault(col_name, []).append(col_pos)
    return (raw_rows, logical_rows, header_index), None, False


class _Check:
    """State shared by one check: the hash cache, parsed sources, and lineage index."""

    def __init__(
        self,
        repo_root: Path,
        explain: bool,
        *,
        include_unchecked_locators: bool = False,
        max_parse_bytes: int = _MAX_LOCATOR_PARSE_BYTES,
        eval_rel_keys: set[str] | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.explain = explain
        self.include_unchecked_locators = include_unchecked_locators
        self.hashes = _HashCache(max_parse_bytes=max_parse_bytes)
        self.eval_rel_keys: set[str] = eval_rel_keys if eval_rel_keys is not None else set()
        self._parsed: dict[tuple[str, tuple[int, int, int, int, int], str], tuple[Any, str | None, str | None]] = {}
        self._index: Any = None
        self._index_loaded = False

    def index(self):
        if not self._index_loaded:
            self._index = _lineage(self.repo_root)
            self._index_loaded = True
        return self._index

    def has_parsed(self, canonical: str, ident: tuple[int, int, int, int, int], kind: str) -> bool:
        return (canonical, ident, kind) in self._parsed

    def clear_active_buffers(self) -> None:
        """Drop all retained raw bytes and parsed tables (keeping tiny digests)."""
        self.hashes.clear_bytes()
        self._parsed.clear()

    def parse_source(
        self,
        canonical: str,
        rel_key: str,
        ident: tuple[int, int, int, int, int],
        raw_bytes: bytes | None,
        kind: str,
    ) -> tuple[Any, str | None, str | None]:
        """Return ``(parsed, unreadable_err, unchecked_reason)``."""
        _ = rel_key
        key = (canonical, ident, kind)
        if key in self._parsed:
            return self._parsed[key]
        if raw_bytes is None:
            return None, None, "file-too-large"
        res: tuple[Any, str | None, str | None]
        if kind in ("csv", "tsv"):
            try:
                text = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                res = (None, f"invalid UTF-8: {exc}", None)
            else:
                if "\x00" in text:
                    res = (None, f"malformed {kind.upper()}: contains NUL byte", None)
                else:
                    delim = "\t" if kind == "tsv" else ","
                    tables, parse_err, too_many = _parse_strict_delimited(text, delim, kind.upper())
                    if too_many:
                        res = (None, None, "table-too-large")
                    elif parse_err is not None:
                        res = (None, parse_err, None)
                    else:
                        res = (tables, None, None)
        elif kind == "json":
            try:
                text = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                res = (None, f"invalid UTF-8: {exc}", None)
            else:
                try:
                    doc = json.loads(
                        text,
                        object_pairs_hook=_dedup_object_pairs,
                        parse_float=Decimal,
                    )
                except (ValueError, RecursionError, InvalidOperation) as exc:
                    res = (None, f"malformed JSON: {exc}", None)
                else:
                    res = (doc, None, None)
        else:
            res = (None, f"unsupported format: {kind}", None)
        self._parsed[key] = res
        # Drop retained raw bytes once parsed so raw + parsed are never held together.
        self.hashes.evict_bytes(canonical)
        return res


def _locator_needs_parse(rel: Any, locator: Any) -> bool:
    if not isinstance(locator, dict) or "query" in locator or not _valid_locator(locator):
        return False
    if not isinstance(rel, str):
        return False
    return Path(rel).suffix.lower() in _LOCATOR_PARSE_EXTS


def _validate_entry_value(number_id: Any, entry: dict[str, Any]) -> dict[str, Any] | None:
    if "value" not in entry:
        return _finding(
            "source-invalid", "error", number_id,
            f"entry {_safe_diag_repr(number_id)} has no 'value' field",
        )
    val = entry["value"]
    if not isinstance(val, (int, float, bool, str)) or (
        isinstance(val, float) and not math.isfinite(val)
    ) or (isinstance(val, str) and not _is_valid_utf8_str(val)):
        return _finding(
            "source-invalid", "error", number_id,
            f"registered value for {_safe_diag_repr(number_id)} must be a finite UTF-8 scalar "
            f"(got {_safe_diag_repr(val)})",
        )
    return None


def _validate_source_spec(
    number_id: Any,
    source: dict[str, Any],
    *,
    default_role: str,
) -> tuple[tuple[str, ...] | None, str | None, str | None, dict[str, Any] | None]:
    rel = source.get("path")
    expected = source.get("sha256")
    if not isinstance(expected, str) or not SHA_RX.fullmatch(expected):
        return None, None, None, _finding(
            "source-invalid", "error", number_id,
            f"source {_safe_diag_repr(rel)} has no valid sha256", path=rel,
        )
    parts, path_err = _validate_rel_parts(rel)
    if parts is None:
        return None, None, None, _finding(
            "source-invalid", "error", number_id,
            path_err or "invalid path", path=rel,
        )
    rel_key = "/".join(parts)
    locator = source.get("locator")
    loc_ok, loc_err = _valid_locator_for_path(locator, rel_key)
    if not loc_ok:
        return None, None, None, _finding(
            "source-invalid", "error", number_id,
            f"source {_safe_diag_repr(rel)}: {loc_err}",
            path=rel,
            **(
                {"locator": locator}
                if isinstance(locator, dict) and _valid_locator(locator)
                else {}
            ),
        )
    if "role" in source:
        role = source["role"]
        if not _valid_role(role):
            return None, None, None, _finding(
                "source-invalid", "error", number_id,
                f"source {_safe_diag_repr(rel)} has invalid role {_safe_diag_repr(role)} "
                f"(expected one of {sorted(SOURCE_ROLES)})", path=rel,
            )
    else:
        role = default_role
    return parts, rel_key, role, None


def _probe_contained_state(
    root_orig: Path,
    parts: tuple[str, ...],
    display_text: str,
    *,
    expected_root_dev_ino: tuple[int, int] | None = None,
) -> tuple[str, tuple[int, int, int, int, int] | None]:
    """Capture the exact contained filesystem state of ``parts`` under ``root_orig``
    using no-follow directory traversal and no-follow ``stat()`` (so ``chmod 000``
    regular files are distinguished from symlinks, FIFOs, directories, and absent
    paths without opening the leaf).

    Returns ``(kind, ident)`` where ``kind`` is one of ``"regular"``, ``"symlink"``,
    ``"dir"``, ``"special"``, ``"absent"``, ``"linked-or-nonregular"``,
    ``"unreadable-parent"``, ``"stat-error"``, or ``"root-changed"``.
    """
    parent_parts, leaf = parts[:-1], parts[-1]
    parent_fd, fresh_root_dev_ino, err_kind, _ = _open_dir_chain_nofollow(
        root_orig, parent_parts, display_text
    )
    if (
        expected_root_dev_ino is not None
        and fresh_root_dev_ino is not None
        and fresh_root_dev_ino != expected_root_dev_ino
    ):
        if parent_fd is not None:
            os.close(parent_fd)
        return "root-changed", None
    if err_kind == "missing":
        return "absent", None
    if err_kind == "invalid":
        return "linked-or-nonregular", None
    if err_kind is not None or parent_fd is None:
        return "unreadable-parent", None
    use_dir_fd = os.stat in os.supports_dir_fd
    leaf_path = root_orig.joinpath(*parts)
    try:
        try:
            st = (
                os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if use_dir_fd
                else os.stat(leaf_path, follow_symlinks=False)
            )
        except FileNotFoundError:
            return "absent", None
        except OSError:
            return "stat-error", None
        ident = _identity(st)
        if stat.S_ISREG(st.st_mode):
            return "regular", ident
        if stat.S_ISLNK(st.st_mode):
            return "symlink", ident
        if stat.S_ISDIR(st.st_mode):
            return "dir", ident
        return "special", ident
    finally:
        os.close(parent_fd)


class SnapshotRegistry:
    """Shared physical-file snapshot ledger spanning a single check or an entire
    claim verification verdict.

    Records the first observed ``(ident, digest)`` per physical file
    ``(st_dev, st_ino)`` and per normalized repo-relative ``rel_key``, plus
    exact no-follow filesystem probe states for negative membership and
    auto-discovery decisions, so hard links, case aliases, atomic replacements,
    non-regular-to-regular swaps, and multi-file value bindings cannot certify
    mutually incompatible versions of any path affecting the verdict.
    """

    def __init__(self) -> None:
        self.by_dev_ino: dict[tuple[int, int], tuple[tuple[int, int, int, int, int], str]] = {}
        self.by_rel_key: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}
        self.conflicted_dev_ino: set[tuple[int, int]] = set()
        self.conflicted_rel_key: set[str] = set()
        self._observed_paths: dict[
            str, tuple[tuple[str, ...], tuple[int, int, int, int, int], tuple[int, int] | None]
        ] = {}
        self._probed_states: dict[
            str,
            tuple[
                tuple[str, ...],
                tuple[str, tuple[int, int, int, int, int] | None],
                tuple[int, int] | None,
            ],
        ] = {}

    def record_or_check(
        self,
        *,
        rel_key: str,
        ident: tuple[int, int, int, int, int],
        digest: str,
        parts: tuple[str, ...] | None = None,
        root_dev_ino: tuple[int, int] | None = None,
    ) -> bool:
        """Record an observed snapshot and return ``True`` iff it is consistent
        with every prior observation of the same physical inode and path."""
        dev_ino = (ident[0], ident[1])
        ok = True
        if dev_ino in self.conflicted_dev_ino or rel_key in self.conflicted_rel_key:
            self.conflicted_rel_key.add(rel_key)
            ok = False
        prev_probe = self._probed_states.get(rel_key)
        if prev_probe is not None and prev_probe[1] != ("regular", ident):
            self.conflicted_rel_key.add(rel_key)
            ok = False
        prev_phys = self.by_dev_ino.get(dev_ino)
        if prev_phys is None:
            self.by_dev_ino[dev_ino] = (ident, digest)
        elif prev_phys != (ident, digest):
            self.conflicted_dev_ino.add(dev_ino)
            ok = False
        prev_rel = self.by_rel_key.get(rel_key)
        if prev_rel is None:
            self.by_rel_key[rel_key] = (ident, digest)
        elif prev_rel != (ident, digest):
            self.conflicted_rel_key.add(rel_key)
            ok = False
        if ok and parts is not None and rel_key not in self._observed_paths:
            self._observed_paths[rel_key] = (parts, ident, root_dev_ino)
        return ok

    def record_probe(
        self,
        *,
        rel_key: str,
        parts: tuple[str, ...] | None,
        state: tuple[str, tuple[int, int, int, int, int] | None],
        root_dev_ino: tuple[int, int] | None = None,
    ) -> bool:
        """Record an observed filesystem probe state ``(kind, ident)`` from
        ``_probe_contained_state``; returns ``False`` if it contradicts a prior
        observation of ``rel_key``."""
        if rel_key in self.conflicted_rel_key:
            return False
        if state[0] == "root-changed":
            self.conflicted_rel_key.add(rel_key)
            return False
        prev_rel = self.by_rel_key.get(rel_key)
        if prev_rel is not None and state != ("regular", prev_rel[0]):
            self.conflicted_rel_key.add(rel_key)
            return False
        prev_probe = self._probed_states.get(rel_key)
        if prev_probe is not None and prev_probe[1] != state:
            self.conflicted_rel_key.add(rel_key)
            return False
        if parts is not None and rel_key not in self._probed_states:
            self._probed_states[rel_key] = (parts, state, root_dev_ino)
        return True

    def observed_regular_dev_ino(self, rel_key: str) -> tuple[int, int] | None:
        """Return previously verified regular ``(st_dev, st_ino)`` for ``rel_key`` if known."""
        prev_rel = self.by_rel_key.get(rel_key)
        if prev_rel is not None:
            return (prev_rel[0][0], prev_rel[0][1])
        prev_probe = self._probed_states.get(rel_key)
        if prev_probe is not None and prev_probe[1][0] == "regular" and prev_probe[1][1] is not None:
            ident = prev_probe[1][1]
            return (ident[0], ident[1])
        return None

    def observed_regular_ident(self, rel_key: str) -> tuple[int, int, int, int, int] | None:
        """Return previously verified regular full ``ident`` tuple for ``rel_key`` if known."""
        prev_rel = self.by_rel_key.get(rel_key)
        if prev_rel is not None:
            return prev_rel[0]
        prev_probe = self._probed_states.get(rel_key)
        if prev_probe is not None and prev_probe[1][0] == "regular":
            return prev_probe[1][1]
        return None

    def changed_observed_paths(self, repo_root: Path) -> list[str]:
        """Re-verify every previously recorded path (verified or probed) from
        ``repo_root`` using the same ``_probe_contained_state`` primitive and
        return sorted ``rel_key``s whose state or root changed."""
        root_orig = _root_for_traversal(repo_root)
        changed: set[str] = set()
        for rel_key in self.conflicted_rel_key:
            changed.add(rel_key)
        for rel_key, (parts, ident, root_dev_ino) in sorted(self._observed_paths.items()):
            dev_ino = (ident[0], ident[1])
            if dev_ino in self.conflicted_dev_ino or rel_key in self.conflicted_rel_key:
                changed.add(rel_key)
                continue
            cur_state = _probe_contained_state(
                root_orig, parts, rel_key, expected_root_dev_ino=root_dev_ino
            )
            if cur_state != ("regular", ident):
                changed.add(rel_key)
        for rel_key, (parts, prev_state, root_dev_ino) in sorted(self._probed_states.items()):
            if rel_key in changed or rel_key in self.conflicted_rel_key:
                changed.add(rel_key)
                continue
            cur_state = _probe_contained_state(
                root_orig, parts, rel_key, expected_root_dev_ino=root_dev_ino
            )
            if cur_state != prev_state:
                changed.add(rel_key)
        return sorted(changed)


def check_numbers(
    entries: Iterable[Any],
    repo_root: Path,
    *,
    explain: bool = False,
    include_unchecked_locators: bool = False,
    max_parse_bytes: int = _MAX_LOCATOR_PARSE_BYTES,
    snapshot_registry: SnapshotRegistry | None = None,
) -> list[dict[str, Any]]:
    """One finding per number that is not verifiably current. Accepts
    fragment entries (``key``) and manifest entries (``id``). Each source
    file is hashed and parsed at most once, grouped by source path so at
    most one active source's raw bytes or parsed table is retained at a
    time, while enforcing physical-inode snapshot consistency across aliases
    and preserving original entry and source-slot finding order."""
    entry_list = list(entries)
    registry = snapshot_registry if snapshot_registry is not None else SnapshotRegistry()
    ctx = _Check(
        repo_root,
        explain,
        include_unchecked_locators=include_unchecked_locators,
        max_parse_bytes=max_parse_bytes,
        eval_rel_keys=set(),
    )
    ordered_findings: list[tuple[int, int, int, dict[str, Any]]] = []
    # Map normalized rel_key -> list of (entry_idx, slot_idx, number_id, entry, source, role, parts).
    grouped_tasks: dict[
        str,
        list[tuple[int, int, Any, dict[str, Any], dict[str, Any], str, tuple[str, ...]]],
    ] = {}

    for entry_idx, entry in enumerate(entry_list):
        if not isinstance(entry, dict):
            ordered_findings.append((
                entry_idx, 0, 0,
                _finding("source-invalid", "error", None,
                         f"a number entry is not an object (got {json.dumps(entry)[:40]})"),
            ))
            continue
        number_id = entry.get("id", entry.get("key"))
        val_err = _validate_entry_value(number_id, entry)
        if val_err is not None:
            ordered_findings.append((entry_idx, 0, 0, val_err))
            continue
        has_sources, has_source = "sources" in entry, "source" in entry
        if has_sources and has_source:
            ordered_findings.append((
                entry_idx, 0, 0,
                _finding("source-invalid", "error", number_id,
                         "the entry has both source and sources"),
            ))
            continue
        if not has_sources and not has_source:
            ordered_findings.append((
                entry_idx, 0, 0,
                _finding(
                    "unchecked-value", "warning", number_id,
                    "no source recorded; this number cannot be checked against its data "
                    "(register it with source=... to link it)",
                ),
            ))
            continue
        if has_sources:
            sources = entry["sources"]
            if not isinstance(sources, list) or not sources:
                ordered_findings.append((
                    entry_idx, 0, 0,
                    _finding("source-invalid", "error", number_id,
                             "sources must be a non-empty list"
                             + (" (it is null)" if sources is None else "")),
                ))
                continue
            for slot_idx, item in enumerate(sources):
                if not isinstance(item, dict):
                    ordered_findings.append((
                        entry_idx, slot_idx, 0,
                        _finding("source-invalid", "error", number_id,
                                 "a member of sources is not a source object"),
                    ))
                    continue
                parts, rel_key, role, spec_err = _validate_source_spec(
                    number_id, item, default_role="dependency"
                )
                if spec_err is not None or parts is None or rel_key is None or role is None:
                    ordered_findings.append((entry_idx, slot_idx, 0, spec_err))  # type: ignore[arg-type]
                    continue
                if _locator_needs_parse(item.get("path"), item.get("locator")):
                    ctx.eval_rel_keys.add(rel_key)
                grouped_tasks.setdefault(rel_key, []).append(
                    (entry_idx, slot_idx, number_id, entry, item, role, parts)
                )
        else:
            source = entry["source"]
            if not isinstance(source, dict):
                ordered_findings.append((
                    entry_idx, 0, 0,
                    _finding("source-invalid", "error", number_id,
                             "source must be an object" + (" (it is null)" if source is None else "")),
                ))
                continue
            parts, rel_key, role, spec_err = _validate_source_spec(
                number_id, source, default_role="value"
            )
            if spec_err is not None or parts is None or rel_key is None or role is None:
                ordered_findings.append((entry_idx, 0, 0, spec_err))  # type: ignore[arg-type]
                continue
            if _locator_needs_parse(source.get("path"), source.get("locator")):
                ctx.eval_rel_keys.add(rel_key)
            grouped_tasks.setdefault(rel_key, []).append(
                (entry_idx, 0, number_id, entry, source, role, parts)
            )

    # Track every certified group so an end-of-check pass detects cross-group
    # mutations (including atomic os.replace on case aliases).
    certified_groups: list[
        tuple[str, tuple[str, ...], tuple[int, int, int, int, int], tuple[int, int], list[tuple[int, int, Any, str]]]
    ] = []
    flagged_slots: set[tuple[int, int]] = set()

    for rel_key, tasks in grouped_tasks.items():
        try:
            # Bind the entire source group to ONE immutable verified snapshot
            # (digest, identity, bytes) so one check can never certify mutually
            # incompatible versions or retain more than one parsed table.
            parts = tasks[0][6]
            first_rel = tasks[0][4]["path"]
            ext = Path(parts[-1]).suffix.lower()
            retain_bytes = (ext in _LOCATOR_PARSE_EXTS) and (rel_key in ctx.eval_rel_keys)
            snapshot = ctx.hashes.sha256_contained(
                ctx.repo_root, first_rel, parts, retain_bytes=retain_bytes, parsed_already=False
            )
            actual, err_kind, detail, raw_bytes, too_large, ident, canonical, root_dev_ino = snapshot

            if (
                actual is not None
                and ident is not None
                and not registry.record_or_check(
                    rel_key=rel_key,
                    ident=ident,
                    digest=actual,
                    parts=parts,
                    root_dev_ino=root_dev_ino,
                )
            ):
                for entry_idx, slot_idx, number_id, _entry, item, _role, _parts in tasks:
                    rel = item["path"]
                    flagged_slots.add((entry_idx, slot_idx))
                    ordered_findings.append((
                        entry_idx, slot_idx, 0,
                        _finding(
                            "source-unreadable", "error", number_id,
                            f"source {rel}: changed while it was read", path=rel,
                        ),
                    ))
                continue

            group_certified: list[tuple[int, int, Any, str]] = []
            for entry_idx, slot_idx, number_id, entry, item, role, _parts in tasks:
                res = _evaluate_against_snapshot(
                    number_id=number_id,
                    entry=entry,
                    source=item,
                    rel_key=rel_key,
                    ext=ext,
                    role=role,
                    snapshot=snapshot,
                    ctx=ctx,
                )
                for sub_idx, finding in enumerate(res):
                    ordered_findings.append((entry_idx, slot_idx, sub_idx, finding))
                if not any(f["severity"] == "error" for f in res):
                    group_certified.append((entry_idx, slot_idx, number_id, item["path"]))

            # Re-verify that neither the repository root nor the source leaf changed
            # while evaluating the group.
            if (
                actual is not None
                and ident is not None
                and root_dev_ino is not None
                and group_certified
            ):
                root_orig = _root_for_traversal(ctx.repo_root)
                parent_parts, leaf = parts[:-1], parts[-1]
                try:
                    post_st = _fresh_stat_contained(
                        root_orig, root_dev_ino, parent_parts, leaf, first_rel
                    )
                    still_same = stat.S_ISREG(post_st.st_mode) and _identity(post_st) == ident
                except OSError:
                    still_same = False
                if not still_same:
                    registry.conflicted_dev_ino.add((ident[0], ident[1]))
                    registry.conflicted_rel_key.add(rel_key)
                    for entry_idx, slot_idx, number_id, rel in group_certified:
                        flagged_slots.add((entry_idx, slot_idx))
                        ordered_findings.append((
                            entry_idx, slot_idx, 1,
                            _finding(
                                "source-unreadable", "error", number_id,
                                f"source {rel}: changed while it was read", path=rel,
                            ),
                        ))
                else:
                    certified_groups.append((rel_key, parts, ident, root_dev_ino, group_certified))
        finally:
            ctx.clear_active_buffers()

    # Cross-group consistency re-check whenever multiple source groups were processed
    # OR when any group recorded a physical-inode / path conflict (ensuring earlier
    # certified groups are also revalidated if a later case-alias fails locator eval
    # after an atomic replacement).
    if certified_groups and (
        len(grouped_tasks) > 1
        or registry.conflicted_dev_ino
        or registry.conflicted_rel_key
    ):
        root_orig = _root_for_traversal(ctx.repo_root)
        for rel_key, parts, ident, root_dev_ino, group_certified in certified_groups:
            dev_ino = (ident[0], ident[1])
            still_ok = (
                dev_ino not in registry.conflicted_dev_ino
                and rel_key not in registry.conflicted_rel_key
            )
            if still_ok:
                try:
                    post_st = _fresh_stat_contained(
                        root_orig, root_dev_ino, parts[:-1], parts[-1], rel_key
                    )
                    still_ok = stat.S_ISREG(post_st.st_mode) and _identity(post_st) == ident
                except OSError:
                    still_ok = False
            if not still_ok:
                registry.conflicted_dev_ino.add(dev_ino)
                registry.conflicted_rel_key.add(rel_key)
                for entry_idx, slot_idx, number_id, rel in group_certified:
                    if (entry_idx, slot_idx) not in flagged_slots:
                        flagged_slots.add((entry_idx, slot_idx))
                        ordered_findings.append((
                            entry_idx, slot_idx, 2,
                            _finding(
                                "source-unreadable", "error", number_id,
                                f"source {rel}: changed while it was read", path=rel,
                            ),
                        ))

    ordered_findings.sort(key=lambda t: (t[0], t[1], t[2]))
    return [f for _, _, _, f in ordered_findings]


def _check_entry(entry: Any, ctx: _Check) -> list[dict[str, Any]]:
    if not isinstance(entry, dict):
        # A null or non-object member of `numbers` is a malformed record, not
        # an absent one: it fails rather than vanishing from the check.
        return [_finding("source-invalid", "error", None,
                         f"a number entry is not an object (got {json.dumps(entry)[:40]})")]
    number_id = entry.get("id", entry.get("key"))
    val_err = _validate_entry_value(number_id, entry)
    if val_err is not None:
        return [val_err]
    has_sources, has_source = "sources" in entry, "source" in entry
    if has_sources and has_source:
        # Which one is the dependency? A stale `source` must not hide
        # behind a fresh `sources` (or the reverse).
        return [_finding("source-invalid", "error", number_id,
                         "the entry has both source and sources")]
    if not has_sources and not has_source:
        # Only a record with neither field is an unlinked (legacy) number.
        return [_finding(
            "unchecked-value", "warning", number_id,
            "no source recorded; this number cannot be checked against its data "
            "(register it with source=... to link it)")]
    if has_sources:
        sources = entry["sources"]
        # A number linked to several files: each is checked on its own,
        # and any one stale, missing or invalid fails the number. An
        # explicit null is a broken link, never an unlinked number.
        if not isinstance(sources, list) or not sources:
            return [_finding("source-invalid", "error", number_id,
                             "sources must be a non-empty list"
                             + (" (it is null)" if sources is None else ""))]
        findings: list[dict[str, Any]] = []
        for item in sources:
            if not isinstance(item, dict):
                # A null or malformed member is a missing dependency, not
                # an unlinked number: it fails, it does not warn.
                findings.append(_finding("source-invalid", "error", number_id,
                                         "a member of sources is not a source object"))
            else:
                findings.extend(_check_source(number_id, entry, item, ctx, default_role="dependency"))
        return findings
    source = entry["source"]
    if not isinstance(source, dict):
        return [_finding("source-invalid", "error", number_id,
                         "source must be an object" + (" (it is null)" if source is None else ""))]
    return _check_source(number_id, entry, source, ctx, default_role="value")


def _check_source(
    number_id: Any,
    entry: dict[str, Any],
    source: dict,
    ctx: _Check,
    *,
    default_role: str = "value",
) -> list[dict[str, Any]]:
    parts, rel_key, role, spec_err = _validate_source_spec(
        number_id, source, default_role=default_role
    )
    if spec_err is not None or parts is None or rel_key is None or role is None:
        return [spec_err]  # type: ignore[list-item]
    return _check_validated_source(number_id, entry, source, parts, rel_key, role, ctx)


def _evaluate_against_snapshot(
    *,
    number_id: Any,
    entry: dict[str, Any],
    source: dict[str, Any],
    rel_key: str,
    ext: str,
    role: str,
    snapshot: tuple[
        str | None,
        str | None,
        str | None,
        bytes | None,
        bool,
        tuple[int, int, int, int, int] | None,
        str | None,
        tuple[int, int] | None,
    ],
    ctx: _Check,
) -> list[dict[str, Any]]:
    rel = source["path"]
    expected = source["sha256"]
    locator = source["locator"]
    actual, err_kind, detail, raw_bytes, too_large, ident, canonical, _root_dev_ino = snapshot
    if err_kind == "invalid":
        return [_finding("source-invalid", "error", number_id, detail or "invalid source", path=rel)]
    if err_kind == "missing":
        finding = _finding(
            "source-missing", "error", number_id,
            f"source {rel} no longer exists; rerun the analysis that registers "
            f"{number_id!r}, then redo the Phase 1 merge", path=rel, expected=expected)
        if ctx.explain:
            finding["lineage"] = _explain(ctx.index(), rel, None)
        return [finding]
    if actual is None or canonical is None:
        return [_finding("source-unreadable", "error", number_id,
                         f"source {rel}: {detail}", path=rel)]
    if actual != expected:
        finding = _finding(
            "stale-value", "error", number_id,
            f"{rel} changed since {number_id!r} was registered "
            f"(recorded {expected[:12]}…, now {actual[:12]}…); rerun the analysis "
            "that registers it and redo the Phase 1 merge. Do not refresh the hash: "
            "that would bless a number computed from bytes that no longer exist.",
            path=rel, expected=expected, actual=actual)
        if ctx.explain:
            finding["lineage"] = _explain(ctx.index(), rel, actual)
        return [finding]
    return _evaluate_locator(
        number_id=number_id,
        entry=entry,
        rel=rel,
        rel_key=rel_key,
        canonical=canonical,
        ext=ext,
        locator=locator,
        role=role,
        raw_bytes=raw_bytes,
        too_large=too_large,
        ident=ident,
        ctx=ctx,
    )


def _check_validated_source(
    number_id: Any,
    entry: dict[str, Any],
    source: dict[str, Any],
    parts: tuple[str, ...],
    rel_key: str,
    role: str,
    ctx: _Check,
) -> list[dict[str, Any]]:
    rel = source["path"]
    ext = Path(parts[-1]).suffix.lower()
    kind = "json" if ext in _JSON_EXTS else ("tsv" if ext in (".tsv", ".tab") else "csv")
    retain_bytes = (ext in _LOCATOR_PARSE_EXTS) and (rel_key in ctx.eval_rel_keys)
    parsed_already = any(k[0].endswith(f":{rel_key}") and k[2] == kind for k in ctx._parsed)
    snapshot = ctx.hashes.sha256_contained(
        ctx.repo_root, rel, parts, retain_bytes=retain_bytes, parsed_already=parsed_already
    )
    return _evaluate_against_snapshot(
        number_id=number_id,
        entry=entry,
        source=source,
        rel_key=rel_key,
        ext=ext,
        role=role,
        snapshot=snapshot,
        ctx=ctx,
    )


def _unchecked_locator(
    number_id: Any,
    rel: str,
    locator: Any,
    reason: str,
    detail: str,
    ctx: _Check,
) -> list[dict[str, Any]]:
    if not ctx.include_unchecked_locators:
        return []
    return [_finding(
        "locator-unchecked",
        "info",
        number_id,
        f"source {rel}: locator was not evaluated ({detail})",
        path=rel,
        locator=locator,
        reason=reason,
    )]


def _is_strict_csv_number(cell: str) -> bool:
    return bool(_STRICT_NUMBER_RX.fullmatch(cell)) and not _LEADING_ZERO_RX.match(cell)


def _parse_strict_decimal(cell: str) -> Decimal | None:
    if not _is_strict_csv_number(cell):
        return None
    try:
        d = Decimal(cell)
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    return d


def _csv_cell_matches(raw_cell: str, expected: Any) -> bool:
    if isinstance(expected, bool):
        low = raw_cell.strip().lower()
        return (low == "true") if expected else (low == "false")
    if isinstance(expected, int):
        if not _is_strict_csv_number(raw_cell):
            return False
        d = _parse_strict_decimal(raw_cell)
        return d is not None and d == Decimal(expected)
    if isinstance(expected, float):
        if not math.isfinite(expected):
            return False
        if not _is_strict_csv_number(raw_cell):
            return False
        try:
            parsed = float(raw_cell)
        except (ValueError, OverflowError):
            return False
        return math.isfinite(parsed) and math.isclose(
            parsed, expected, rel_tol=_FLOAT_REL_TOL, abs_tol=_FLOAT_ABS_TOL
        )
    if isinstance(expected, str):
        return raw_cell == expected
    return False


def _is_nonfinite_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, float):
        return not math.isfinite(val)
    if isinstance(val, Decimal):
        return not val.is_finite()
    return False


def _json_value_matches(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(actual, bool):
        return False
    if isinstance(expected, int):
        if isinstance(actual, int):
            return actual == expected
        if isinstance(actual, Decimal):
            return actual.is_finite() and actual == Decimal(expected)
        if isinstance(actual, float):
            return math.isfinite(actual) and Decimal(str(actual)) == Decimal(expected)
        return False
    if isinstance(expected, float):
        if not math.isfinite(expected):
            return False
        if isinstance(actual, (int, float, Decimal)):
            if isinstance(actual, Decimal) and not actual.is_finite():
                return False
            try:
                a = float(actual)
            except (OverflowError, ValueError):
                return False
            return math.isfinite(a) and math.isclose(
                a, expected, rel_tol=_FLOAT_REL_TOL, abs_tol=_FLOAT_ABS_TOL
            )
        return False
    if isinstance(expected, str):
        return isinstance(actual, str) and actual == expected
    return False


def _display_source_value(actual: Any) -> Any:
    if isinstance(actual, Decimal):
        if not actual.is_finite():
            return str(actual)
        try:
            as_float = float(actual)
        except (OverflowError, ValueError):
            return str(actual)
        if math.isfinite(as_float) and Decimal(str(as_float)) == actual:
            return as_float
        return str(actual)
    if isinstance(actual, float) and not math.isfinite(actual):
        return str(actual)
    if actual is None or isinstance(actual, (str, int, float, bool)):
        return actual
    if isinstance(actual, dict):
        return f"<object with {len(actual)} key(s)>"
    if isinstance(actual, list):
        return f"<array of length {len(actual)}>"
    return repr(actual)[:80]


def _bounded_scalar_payload(actual: Any) -> tuple[Any, int | None, bool]:
    """Sanitize to UTF-8 first, then bound to ``_MAX_DIAGNOSTIC_STR`` characters ONCE.

    Returns ``(bounded_display_val, orig_len_or_none, was_truncated)``.
    """
    shown = _display_source_value(actual)
    if isinstance(shown, str):
        orig_len = len(shown)
        safe = _safe_utf8_text(shown)
        if len(safe) > _MAX_DIAGNOSTIC_STR:
            clipped = safe[:_MAX_DIAGNOSTIC_STR] + f"... <truncated, {orig_len} chars total>"
            return clipped, orig_len, True
        return safe, None, False
    return shown, None, False


def _mismatch_finding(
    *,
    number_id: Any,
    rel: str,
    locator: dict[str, Any],
    subject: str,
    expected_val: Any,
    actual_val: Any,
) -> dict[str, Any]:
    src_shown, src_orig_len, src_trunc = _bounded_scalar_payload(actual_val)
    reg_shown, reg_orig_len, reg_trunc = _bounded_scalar_payload(expected_val)
    extra: dict[str, Any] = {
        "path": rel,
        "locator": locator,
        "registered_value": reg_shown,
        "source_value": src_shown,
    }
    if src_trunc and src_orig_len is not None:
        extra["source_value_truncated"] = True
        extra["source_value_length"] = src_orig_len
    if reg_trunc and reg_orig_len is not None:
        extra["registered_value_truncated"] = True
        extra["registered_value_length"] = reg_orig_len
    return _finding(
        "locator-value-mismatch",
        "error",
        number_id,
        f"source {rel}: {subject} holds {repr(src_shown)}, "
        f"which does not match registered value {repr(reg_shown)}",
        **extra,
    )


def _extract_entry_scalar(
    number_id: Any,
    entry: dict[str, Any],
    rel: str,
    locator: dict[str, Any],
) -> tuple[Any, list[dict[str, Any]]]:
    if "value" not in entry:
        return None, [_finding(
            "source-invalid", "error", number_id,
            f"source {rel}: entry has no 'value' field to verify against locator {_safe_diag_repr(locator)}",
            path=rel, locator=locator,
        )]
    val = entry["value"]
    if not isinstance(val, (int, float, bool, str)) or (
        isinstance(val, float) and not math.isfinite(val)
    ) or (isinstance(val, str) and not _is_valid_utf8_str(val)):
        return None, [_finding(
            "source-invalid", "error", number_id,
            f"source {rel}: registered value for {_safe_diag_repr(number_id)} must be a finite UTF-8 scalar",
            path=rel, locator=locator,
        )]
    return val, []


def _parse_a1_cell(cell: str) -> tuple[int, int] | None:
    m = _A1_CELL_RX.fullmatch(cell.strip(" \t\r\n"))
    if not m:
        return None
    letters, digits = m.groups()
    col = 0
    for ch in letters.upper():
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return int(digits) - 1, col - 1


def _find_csv_column(
    header_index: dict[str, list[int]],
    col_name: str,
    number_id: Any,
    rel: str,
    locator: dict[str, Any],
) -> tuple[int | None, list[dict[str, Any]]]:
    idxs = header_index.get(col_name)
    if not idxs:
        return None, [_finding(
            "locator-missing", "error", number_id,
            f"source {rel}: column {_safe_diag_repr(col_name)} not found in header",
            path=rel, locator=locator,
        )]
    if len(idxs) > 1:
        return None, [_finding(
            "locator-ambiguous", "error", number_id,
            f"source {rel}: column {_safe_diag_repr(col_name)} appears {len(idxs)} times in header",
            path=rel, locator=locator, matches=len(idxs),
        )]
    return idxs[0], []


def _evaluate_tabular_locator(
    *,
    number_id: Any,
    entry: dict[str, Any],
    rel: str,
    tables: tuple[list[list[str]], list[list[str]], dict[str, list[int]]],
    locator: dict[str, Any],
    role: str,
) -> list[dict[str, Any]]:
    raw_rows, logical_rows, header_index = tables
    keys = set(locator)
    if keys & {"key", "pointer"}:
        return [_finding(
            "source-invalid", "error", number_id,
            f"source {rel}: locator keys {sorted(keys & {'key', 'pointer'})} apply to JSON "
            "sources, not CSV/TSV (use row/column/where/cell)",
            path=rel, locator=locator,
        )]
    if "sheet" in keys:
        return [_finding(
            "source-invalid", "error", number_id,
            f"source {rel}: locator key 'sheet' does not apply to CSV/TSV files",
            path=rel, locator=locator,
        )]
    if "column" in keys and not isinstance(locator["column"], str):
        return [_finding(
            "source-invalid", "error", number_id,
            f"source {rel}: CSV/TSV locator 'column' must be a column name string "
            f"(got {locator['column']!r})",
            path=rel, locator=locator,
        )]
    if not raw_rows:
        return [_finding(
            "locator-missing", "error", number_id,
            f"source {rel}: table is empty; locator {_safe_diag_repr(locator)} has no matching cell",
            path=rel, locator=locator,
        )]

    # Direct spreadsheet A1 cell addressing (1-based physical row including header/blanks).
    if "cell" in keys:
        parsed = _parse_a1_cell(locator["cell"])
        if parsed is None:
            return [_finding(
                "source-invalid", "error", number_id,
                f"source {rel}: cell locator {_safe_diag_repr(locator['cell'])} is not valid A1 notation "
                "(expected e.g. 'B2')",
                path=rel, locator=locator,
            )]
        row_idx, col_idx = parsed
        if row_idx >= len(raw_rows) or col_idx >= len(raw_rows[row_idx]):
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: cell {_safe_diag_repr(locator['cell'])} is out of bounds",
                path=rel, locator=locator,
            )]
        cell_val = raw_rows[row_idx][col_idx]
        if role != "value":
            return []
        expected_val, val_err = _extract_entry_scalar(number_id, entry, rel, locator)
        if val_err:
            return val_err
        if not _csv_cell_matches(cell_val, expected_val):
            return [_mismatch_finding(
                number_id=number_id,
                rel=rel,
                locator=locator,
                subject=f"cell {_safe_diag_repr(locator['cell'])}",
                expected_val=expected_val,
                actual_val=cell_val,
            )]
        return []

    if not logical_rows:
        return [_finding(
            "locator-missing", "error", number_id,
            f"source {rel}: table has no non-empty rows; locator {_safe_diag_repr(locator)} has no matching cell",
            path=rel, locator=locator,
        )]
    header = logical_rows[0]
    n_data = len(logical_rows) - 1
    col_idx: int | None = None
    if "column" in keys:
        col_idx, col_err = _find_csv_column(header_index, locator["column"], number_id, rel, locator)
        if col_err:
            return col_err

    matched_row: list[str] | None = None
    if "row" in keys:
        row_sel = locator["row"]
        if isinstance(row_sel, int):
            if row_sel >= n_data:
                return [_finding(
                    "locator-missing", "error", number_id,
                    f"source {rel}: 0-based data row {row_sel} is out of range "
                    f"({n_data} data row(s))",
                    path=rel, locator=locator,
                )]
            matched_row = logical_rows[1 + row_sel]
        else:
            if "index_col" in keys:
                key_col_idx, key_err = _find_csv_column(
                    header_index, locator["index_col"], number_id, rel, locator
                )
                if key_err or key_col_idx is None:
                    return key_err
            else:
                if not header:
                    return [_finding(
                        "locator-missing", "error", number_id,
                        f"source {rel}: table has an empty header row",
                        path=rel, locator=locator,
                    )]
                key_col_idx = 0
            matches: list[list[str]] = []
            for idx in range(1, len(logical_rows)):
                r = logical_rows[idx]
                if key_col_idx < len(r) and _csv_cell_matches(r[key_col_idx], row_sel):
                    matches.append(r)
            if not matches:
                return [_finding(
                    "locator-missing", "error", number_id,
                    f"source {rel}: row {_safe_diag_repr(row_sel)} not found",
                    path=rel, locator=locator,
                )]
            if len(matches) > 1:
                return [_finding(
                    "locator-ambiguous", "error", number_id,
                    f"source {rel}: row {_safe_diag_repr(row_sel)} matched {len(matches)} rows; "
                    "use `where` or a unique row key",
                    path=rel, locator=locator, matches=len(matches),
                )]
            matched_row = matches[0]
    elif "where" in keys:
        where_cols: list[tuple[int, Any]] = []
        for col_name, col_val in locator["where"].items():
            w_idx, w_err = _find_csv_column(header_index, col_name, number_id, rel, locator)
            if w_err or w_idx is None:
                return w_err
            where_cols.append((w_idx, col_val))
        matches = []
        for idx in range(1, len(logical_rows)):
            r = logical_rows[idx]
            if all(w_idx < len(r) and _csv_cell_matches(r[w_idx], w_val)
                   for w_idx, w_val in where_cols):
                matches.append(r)
        if not matches:
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: no row matched where={_safe_diag_repr(locator['where'])}",
                path=rel, locator=locator,
            )]
        if len(matches) > 1:
            return [_finding(
                "locator-ambiguous", "error", number_id,
                f"source {rel}: where={_safe_diag_repr(locator['where'])} matched {len(matches)} rows",
                path=rel, locator=locator, matches=len(matches),
            )]
        matched_row = matches[0]

    # Region-only locator (only `column`, or only `row`/`where`): existence & uniqueness verified.
    if matched_row is None or col_idx is None:
        return []

    if col_idx >= len(matched_row):
        return [_finding(
            "locator-missing", "error", number_id,
            f"source {rel}: matched row is shorter than column {_safe_diag_repr(locator['column'])}",
            path=rel, locator=locator,
        )]
    cell_val = matched_row[col_idx]
    if role != "value":
        return []
    expected_val, val_err = _extract_entry_scalar(number_id, entry, rel, locator)
    if val_err:
        return val_err
    if not _csv_cell_matches(cell_val, expected_val):
        return [_mismatch_finding(
            number_id=number_id,
            rel=rel,
            locator=locator,
            subject=f"locator {_safe_diag_repr(locator)}",
            expected_val=expected_val,
            actual_val=cell_val,
        )]
    return []


def _parse_dotted_json_key(key: str) -> list[tuple[str, str | int]] | None:
    """Parse ``a.b[0].c`` or ``[0].a`` into typed navigation steps in O(n) time, or None."""
    segments = key.split(".")
    steps: list[tuple[str, str | int]] = []
    for seg_idx, seg in enumerate(segments):
        if not seg:
            return None
        pos = seg.find("[")
        if pos == -1:
            if "]" in seg:
                return None
            steps.append(("key", seg))
            continue
        head = seg[:pos]
        if "]" in head:
            return None
        if head:
            steps.append(("key", head))
        elif seg_idx != 0:
            return None
        cur = pos
        seg_len = len(seg)
        while cur < seg_len:
            if seg[cur] != "[":
                return None
            close = seg.find("]", cur + 1)
            if close == -1:
                return None
            raw_idx = seg[cur + 1 : close]
            if not _CANONICAL_INDEX_RX.fullmatch(raw_idx):
                return None
            steps.append(("index", int(raw_idx)))
            cur = close + 1
    return steps if steps else None


def _walk_json_steps(doc: Any, steps: list[tuple[str, str | int]]) -> tuple[str, Any]:
    """Return ``('ok', value)``, ``('missing', None)``, or ``('ambiguous', count)``."""
    cur = doc
    for kind, token in steps:
        if kind == "key":
            if not isinstance(cur, dict) or token not in cur:
                return "missing", None
            cur = cur[token]
            if isinstance(cur, _DuplicateJsonKey):
                return "ambiguous", cur.count
        else:
            if not isinstance(cur, list) or not isinstance(token, int) or token < 0 or token >= len(cur):
                return "missing", None
            cur = cur[token]
    return "ok", cur


def _resolve_json_pointer(doc: Any, tokens: list[str]) -> tuple[str, Any]:
    cur = doc
    for token in tokens:
        if isinstance(cur, dict):
            if token not in cur:
                return "missing", None
            cur = cur[token]
            if isinstance(cur, _DuplicateJsonKey):
                return "ambiguous", cur.count
        elif isinstance(cur, list):
            if not _CANONICAL_INDEX_RX.fullmatch(token):
                return "missing", None
            idx = int(token)
            if idx >= len(cur):
                return "missing", None
            cur = cur[idx]
        else:
            return "missing", None
    return "ok", cur


def _evaluate_json_locator(
    *,
    number_id: Any,
    entry: dict[str, Any],
    rel: str,
    doc: Any,
    locator: dict[str, Any],
    role: str,
) -> list[dict[str, Any]]:
    keys = set(locator)
    if keys & {"cell", "sheet"}:
        return [_finding(
            "source-invalid", "error", number_id,
            f"source {rel}: locator keys {sorted(keys & {'cell', 'sheet'})} do not apply to JSON files",
            path=rel, locator=locator,
        )]

    if "pointer" in keys:
        tokens = _parse_json_pointer(locator["pointer"])
        if tokens is None:
            return [_finding(
                "source-invalid", "error", number_id,
                f"source {rel}: invalid JSON pointer {locator['pointer']!r}",
                path=rel, locator=locator,
            )]
        status, resolved = _resolve_json_pointer(doc, tokens)
        if status == "missing":
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: JSON pointer {locator['pointer']!r} does not exist",
                path=rel, locator=locator,
            )]
        if status == "ambiguous":
            return [_finding(
                "locator-ambiguous", "error", number_id,
                f"source {rel}: JSON pointer {locator['pointer']!r} traverses a duplicate JSON key",
                path=rel, locator=locator, matches=resolved,
            )]
    elif "key" in keys:
        key_expr = locator["key"]
        if not isinstance(key_expr, str):
            return [_finding(
                "source-invalid", "error", number_id,
                f"source {rel}: JSON locator 'key' must be a string path (got {key_expr!r})",
                path=rel, locator=locator,
            )]
        direct_status = "missing"
        direct_val: Any = None
        if isinstance(doc, dict) and key_expr in doc:
            raw_v = doc[key_expr]
            if isinstance(raw_v, _DuplicateJsonKey):
                direct_status, direct_val = "ambiguous", raw_v.count
            else:
                direct_status, direct_val = "ok", raw_v

        path_status = "missing"
        path_val: Any = None
        if "." in key_expr or "[" in key_expr:
            steps = _parse_dotted_json_key(key_expr)
            if steps is not None:
                path_status, path_val = _walk_json_steps(doc, steps)

        if direct_status == "ambiguous":
            return [_finding(
                "locator-ambiguous", "error", number_id,
                f"source {rel}: JSON key {key_expr!r} appears {direct_val} times in object",
                path=rel, locator=locator, matches=direct_val,
            )]
        if path_status == "ambiguous":
            return [_finding(
                "locator-ambiguous", "error", number_id,
                f"source {rel}: JSON key path {key_expr!r} traverses a duplicate JSON key",
                path=rel, locator=locator, matches=path_val,
            )]
        if direct_status == "ok" and path_status == "ok":
            return [_finding(
                "locator-ambiguous", "error", number_id,
                f"source {rel}: JSON key {key_expr!r} matches both a literal top-level key and a "
                "nested path; use an RFC-6901 `pointer` locator to disambiguate",
                path=rel, locator=locator, matches=2,
            )]
        if direct_status == "ok":
            resolved = direct_val
        elif path_status == "ok":
            resolved = path_val
        else:
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: JSON key {key_expr!r} not found "
                "(for keys containing '.' or '/', use a `pointer` locator)",
                path=rel, locator=locator,
            )]
    else:
        # Tabular locator (`row`/`where`/`column`) on JSON list-of-records.
        if "column" in keys and not isinstance(locator["column"], str):
            return [_finding(
                "source-invalid", "error", number_id,
                f"source {rel}: JSON record locator 'column' must be a key name string "
                f"(got {locator['column']!r})",
                path=rel, locator=locator,
            )]
        if not isinstance(doc, list):
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: JSON root is not an array of row objects for locator {locator!r}",
                path=rel, locator=locator,
            )]
        matched_rec: dict[str, Any] | None = None
        if "row" in keys:
            row_sel = locator["row"]
            if isinstance(row_sel, int):
                if row_sel >= len(doc) or not isinstance(doc[row_sel], dict):
                    return [_finding(
                        "locator-missing", "error", number_id,
                        f"source {rel}: row {row_sel} does not exist as a JSON object",
                        path=rel, locator=locator,
                    )]
                matched_rec = doc[row_sel]
            else:
                if "index_col" not in keys:
                    return [_finding(
                        "source-invalid", "error", number_id,
                        f"source {rel}: string `row` lookup on a JSON array requires `index_col` "
                        "or `where`",
                        path=rel, locator=locator,
                    )]
                idx_col = locator["index_col"]
                matches: list[dict[str, Any]] = []
                for rec in doc:
                    if isinstance(rec, dict) and idx_col in rec:
                        val = rec[idx_col]
                        if isinstance(val, _DuplicateJsonKey):
                            return [_finding(
                                "locator-ambiguous", "error", number_id,
                                f"source {rel}: duplicate JSON key {idx_col!r} in record",
                                path=rel, locator=locator, matches=val.count,
                            )]
                        if _json_value_matches(val, row_sel):
                            matches.append(rec)
                if not matches:
                    return [_finding(
                        "locator-missing", "error", number_id,
                        f"source {rel}: no JSON record matched {_safe_diag_repr(idx_col)}={_safe_diag_repr(row_sel)}",
                        path=rel, locator=locator,
                    )]
                if len(matches) > 1:
                    return [_finding(
                        "locator-ambiguous", "error", number_id,
                        f"source {rel}: {_safe_diag_repr(idx_col)}={_safe_diag_repr(row_sel)} matched {len(matches)} JSON records",
                        path=rel, locator=locator, matches=len(matches),
                    )]
                matched_rec = matches[0]
        elif "where" in keys:
            where_items = sorted(locator["where"].items())
            matches = []
            dup_hit: tuple[str, int] | None = None
            for rec in doc:
                if not isinstance(rec, dict):
                    continue
                definitely_false = False
                rec_dup: tuple[str, int] | None = None
                for wk, wv in where_items:
                    if wk not in rec:
                        definitely_false = True
                        break
                    rv = rec[wk]
                    if isinstance(rv, _DuplicateJsonKey):
                        if rec_dup is None:
                            rec_dup = (wk, rv.count)
                        continue
                    if not _json_value_matches(rv, wv):
                        definitely_false = True
                        break
                if definitely_false:
                    continue
                if rec_dup is not None:
                    if dup_hit is None:
                        dup_hit = rec_dup
                    continue
                matches.append(rec)
            if dup_hit is not None:
                return [_finding(
                    "locator-ambiguous", "error", number_id,
                    f"source {rel}: duplicate JSON key {dup_hit[0]!r} in candidate record",
                    path=rel, locator=locator, matches=dup_hit[1],
                )]
            if not matches:
                return [_finding(
                    "locator-missing", "error", number_id,
                    f"source {rel}: no JSON record matched where={locator['where']!r}",
                    path=rel, locator=locator,
                )]
            if len(matches) > 1:
                return [_finding(
                    "locator-ambiguous", "error", number_id,
                    f"source {rel}: where={locator['where']!r} matched {len(matches)} JSON records",
                    path=rel, locator=locator, matches=len(matches),
                )]
            matched_rec = matches[0]
        elif "column" in keys:
            col = locator["column"]
            found_any = False
            for rec in doc:
                if isinstance(rec, dict) and col in rec:
                    if isinstance(rec[col], _DuplicateJsonKey):
                        return [_finding(
                            "locator-ambiguous", "error", number_id,
                            f"source {rel}: duplicate JSON key {col!r} in record",
                            path=rel, locator=locator, matches=rec[col].count,
                        )]
                    found_any = True
            if found_any:
                return []
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: key {col!r} not found in any JSON record",
                path=rel, locator=locator,
            )]

        if matched_rec is None or "column" not in keys:
            return []
        col = locator["column"]
        if col not in matched_rec:
            return [_finding(
                "locator-missing", "error", number_id,
                f"source {rel}: key {col!r} not found in matched JSON record",
                path=rel, locator=locator,
            )]
        resolved = matched_rec[col]
        if isinstance(resolved, _DuplicateJsonKey):
            return [_finding(
                "locator-ambiguous", "error", number_id,
                f"source {rel}: duplicate JSON key {col!r} in matched record",
                path=rel, locator=locator, matches=resolved.count,
            )]

    if role != "value":
        if _is_nonfinite_number(resolved):
            return [_finding(
                "source-unreadable", "error", number_id,
                f"source {rel}: JSON locator {locator!r} resolved to non-standard "
                f"non-finite value {str(resolved)!r}",
                path=rel, locator=locator,
            )]
        return []
    expected_val, val_err = _extract_entry_scalar(number_id, entry, rel, locator)
    if val_err:
        return val_err
    if not _json_value_matches(resolved, expected_val):
        return [_mismatch_finding(
            number_id=number_id,
            rel=rel,
            locator=locator,
            subject=f"locator {_safe_diag_repr(locator)}",
            expected_val=expected_val,
            actual_val=resolved,
        )]
    return []


def _evaluate_locator(
    *,
    number_id: Any,
    entry: dict[str, Any],
    rel: str,
    rel_key: str,
    canonical: str,
    ext: str,
    locator: Any,
    role: str,
    raw_bytes: bytes | None,
    too_large: bool,
    ident: tuple[int, int, int, int, int] | None,
    ctx: _Check,
) -> list[dict[str, Any]]:
    if isinstance(locator, str):
        return _unchecked_locator(
            number_id, rel, locator, "string-locator",
            "free-text string locators are not evaluated; use a structured dict locator", ctx,
        )
    if "query" in locator:
        return _unchecked_locator(
            number_id, rel, locator, "query-locator",
            "free-form `query` locators are not evaluated", ctx,
        )
    if ext not in _LOCATOR_PARSE_EXTS:
        return _unchecked_locator(
            number_id, rel, locator, "unsupported-format",
            f"file format {ext or '<none>'!r} is not evaluated in stdlib "
            "(supported: .csv, .tsv, .tab, .json)", ctx,
        )
    if too_large or ident is None:
        return _unchecked_locator(
            number_id, rel, locator, "file-too-large",
            f"source file exceeds locator parse limit ({ctx.hashes.max_parse_bytes} bytes)", ctx,
        )
    kind = "json" if ext in _JSON_EXTS else ("tsv" if ext in (".tsv", ".tab") else "csv")
    parsed, parse_err, unchecked_reason = ctx.parse_source(canonical, rel_key, ident, raw_bytes, kind)
    if unchecked_reason is not None:
        detail = (
            f"source table exceeds locator parse limit ({_MAX_CSV_ROWS} rows / {_MAX_CSV_CELLS} cells)"
            if unchecked_reason == "table-too-large"
            else f"source file exceeds locator parse limit ({ctx.hashes.max_parse_bytes} bytes)"
        )
        return _unchecked_locator(number_id, rel, locator, unchecked_reason, detail, ctx)
    if parse_err is not None:
        return [_finding(
            "source-unreadable", "error", number_id,
            f"source {rel}: {parse_err}", path=rel, locator=locator,
        )]
    if kind == "json":
        return _evaluate_json_locator(
            number_id=number_id, entry=entry, rel=rel, doc=parsed, locator=locator, role=role,
        )
    return _evaluate_tabular_locator(
        number_id=number_id, entry=entry, rel=rel, tables=parsed, locator=locator, role=role,
    )


def _lineage(repo_root: Path):
    try:
        import lineage_index

        return lineage_index.load(repo_root, write=False)
    except Exception:  # noqa: BLE001 - explanation is optional
        return None


# The index verdict (`record.status` of a write, read with disk=False) that
# lets a write be credited with what the path holds now: no later recorded
# write replaced it and nothing left its currency unproven.
_CURRENT_VERDICTS = frozenset({"current-in-record", "current"})


def _verdict(write: dict[str, Any]) -> str | None:
    return (write.get("record") or {}).get("status")


def _uncredited(status: str, writes: list[dict[str, Any]], detail: str) -> dict[str, Any]:
    """Writes that match the evidence but whose verdict does not make them
    the current producer: listed with their verdicts, never as a producer."""
    return {"status": status, "detail": detail,
            "matching_writes": [{"call": w.get("call"), "verdict": _verdict(w)}
                                for w in writes]}


def _resolve_pending_writes(index, rel: str, writes: list[dict[str, Any]],
                            actual: str) -> list[dict[str, Any]]:
    """``writes`` with each observed write whose hash was pending (or
    unavailable) at Post resolved by the index's identity match: when the
    file still has exactly the identity the observer recorded and hashes to
    ``actual``, that write produced the current bytes, and its verdict is
    re-derived with the resolved hash. A write that cannot be resolved keeps
    its unknown hash."""
    try:
        raw = index.writes_at(rel)
    except Exception:  # noqa: BLE001 - no raw writes, nothing to resolve
        return writes
    if len(raw) != len(writes):
        return writes
    out = []
    for summary, write in zip(writes, raw):
        if (summary.get("sha256") is None and summary.get("action") != "deleted"
                and summary.get("evidence") == "observed" and write.get("identity")
                and write.get("frame") == "repo" and write.get("path") == rel):
            try:
                disk = index.disk_status(rel, None, identity=write["identity"])
                if disk.get("resolved_sha256") == actual:
                    record = index.record_status({**write, "sha256": actual})
                    summary = {**summary, "sha256": actual, "record": record,
                               "hash_origin": "query-identity-match"}
            except Exception:  # noqa: BLE001 - unresolved stays unknown
                pass
        out.append(summary)
    return out


def _incomplete_reasons(index, rel: str, writes: list[dict[str, Any]]) -> list[str]:
    """Why the record cannot show it holds every change to ``rel``: a write
    whose resulting bytes are unknown and not provably replaced, a gap that
    applies to the path, a path Bash observation never watches, or a write
    whose own index verdict is ``unknown`` (its reasons, such as
    ``coverage-unproven`` when the index cannot positively prove that every
    later call was observed at the path, are carried over). Only with none
    of these may a change be called outside the record."""
    reasons: list[str] = []
    for w in writes:
        record = w.get("record") or {}
        if record.get("status") != "unknown":
            continue
        reasons.extend(r for r in record.get("reasons") or ["record-unknown"]
                       if isinstance(r, str))
    if any(w.get("sha256") is None and w.get("action") != "deleted"
           and _verdict(w) != "superseded" for w in writes):
        reasons.append("write-hash-unknown")
    try:
        # Every gap the index keeps is checkout-wide (path-level misses are
        # in each write's own reasons, above).
        if any(g.get("scope") == "repo" for g in getattr(index, "gaps", [])):
            reasons.append("gap")
    except Exception:  # noqa: BLE001 - cannot rule a gap out
        reasons.append("gap")
    try:
        import io_observer

        if io_observer.watch_status(rel, []) != "watched":
            reasons.append("unwatched-path")
    except Exception:  # noqa: BLE001
        reasons.append("unwatched-path")
    return list(dict.fromkeys(reasons))


def _producer_unknown(reasons: list[str], writes: list[dict[str, Any]],
                      detail: str) -> dict[str, Any]:
    return {"status": "producer-unknown", "reasons": reasons, "detail": detail,
            "writes": [{"call": w.get("call"), "sha256": w.get("sha256"),
                        "hash_status": w.get("hash_status"), "verdict": _verdict(w)}
                       for w in writes]}


def _explain(index, rel: str, actual: str | None) -> dict[str, Any] | None:
    """The recorded call that left the path as it is now, when the record
    can establish it: an observed write (or deletion) whose result is
    exactly what is on disk *and* whose index verdict says no later recorded
    write replaced it. A matching but superseded write is reported as such
    and is not credited: the same bytes may have been restored outside the
    record after a later write replaced them.

    A write whose hash was pending at Post is first resolved by file
    identity. "Outside the record" is said only when the record is complete
    for the path; otherwise the status is ``producer-unknown``."""
    if index is None:
        return None
    try:
        import lineage_index

        result = lineage_index.query_path(index, rel, disk=False)
    except Exception:  # noqa: BLE001
        return None
    writes = result.get("writes") or []
    if not writes:
        return dict(result.get("record") or {"status": "no-recorded-write"})
    if actual is not None:
        writes = _resolve_pending_writes(index, rel, writes, actual)
    incomplete = _incomplete_reasons(index, rel, writes)
    if actual is None:
        deletions = [w for w in writes if w.get("action") == "deleted"
                     and w.get("evidence") == "observed"]
        if not deletions:
            return {"status": "no-recorded-deletion"}
        current = [w for w in deletions if _verdict(w) in _CURRENT_VERDICTS]
        if len(current) == 1:
            last = current[0]
            if last.get("attribution") != "sole":
                return _shared(last)
            return {"status": "deleted-in-record", "write_call": last.get("call"),
                    "events": [e.get("event_id") for e in last.get("events") or []],
                    "verdict": _verdict(last)}
        if len(current) > 1:
            return {"status": "producer-ambiguous", "calls": [w.get("call") for w in current]}
        if any(str(_verdict(w)).startswith("superseded") for w in deletions):
            if incomplete:
                return _producer_unknown(incomplete, writes,
                                         "a recorded deletion was followed by a later write, "
                                         "and the record cannot show what removed the file")
            return _uncredited("missing-after-superseded-deletion", deletions,
                               "a recorded deletion was followed by a later recorded write; "
                               "the file was removed again outside the record")
        return _uncredited("deletion-unverified", deletions,
                           "a recorded deletion exists, but the record cannot show it is "
                           "the latest change to the path")
    matching = [w for w in writes if w.get("sha256") == actual and w.get("evidence") == "observed"]
    if not matching:
        if incomplete:
            return _producer_unknown(incomplete, writes,
                                     "no recorded write is known to have produced the bytes now "
                                     "on disk, but the record is incomplete for this path, so "
                                     "the change may be in it")
        return {"status": "current-bytes-not-in-record",
                "detail": "no recorded write produced the bytes now on disk; they changed "
                          "outside the record"}
    current = [w for w in matching if _verdict(w) in _CURRENT_VERDICTS]
    if len(current) > 1:
        return {"status": "producer-ambiguous", "calls": [w.get("call") for w in current]}
    if not current:
        if any(str(_verdict(w)).startswith("superseded") for w in matching):
            if incomplete:
                return _producer_unknown(incomplete, writes,
                                         "a recorded write produced these bytes and a later "
                                         "write replaced them; the record is incomplete for "
                                         "this path, so what restored them is unknown")
            return _uncredited("current-bytes-match-superseded-write", matching,
                               "a recorded write produced these bytes, but a later recorded "
                               "write replaced them; they were restored outside the record")
        return _uncredited("current-bytes-match-unverified-write", matching,
                           "a recorded write produced these bytes, but the record cannot "
                           "show it is the latest change to the path")
    write = current[0]
    if write.get("attribution") != "sole":
        return _shared(write)
    out = {"status": "written-by", "write_call": write.get("call"), "sha256": actual,
           "events": [e.get("event_id") for e in write.get("events") or []],
           "verdict": _verdict(write)}
    if write.get("hash_origin") == "query-identity-match":
        out["hash_origin"] = "query-identity-match"
    return out


def _shared(write: dict[str, Any]) -> dict[str, Any]:
    """An observation that saw the change while other calls overlapped it:
    any of them may have made it, so none is named as the producer."""
    # A background job beside the observing call comes first: the index
    # lists it when one ran (`candidates`).
    candidates = list(write.get("candidates") or []) or (
        [write.get("call")] + [c for c in write.get("overlapping") or [] if isinstance(c, str)])
    return {"status": "producer-shared", "candidates": candidates,
            "verdict": _verdict(write), "attribution": write.get("attribution"),
            "detail": "the change was observed while other calls overlapped; any of the "
                      "candidates may have made it"}


def number_entries(document: Any) -> list[Any]:
    """The number entries of a report manifest (``numbers``) or a fragment
    (``values``). Rejects ambiguous documents containing both fields."""
    if not isinstance(document, dict):
        raise ValueError("expected a JSON object")
    if "numbers" in document and "values" in document:
        raise ValueError("document cannot contain both 'numbers' and 'values'")
    for key in ("numbers", "values"):
        if key in document:
            entries = document[key]
            if entries is None:
                return []  # a legacy figure-only manifest: no numbers
            if not isinstance(entries, list):
                raise ValueError(f"'{key}' must be a list")
            return entries
    return []


def has_errors(findings: list[dict[str, Any]], *, strict: bool = False) -> bool:
    return any(f["severity"] == "error" or (strict and f["severity"] == "warning")
               for f in findings)


def format_finding(finding: dict[str, Any], label: str) -> str:
    return _safe_utf8_text(f"{label}: [{finding['code']}] {finding['severity']}: {finding['message']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--manifest", type=Path, help="report .manifest.json")
    target.add_argument("--fragment", type=Path, help="analysis outputs/numbers.json")
    parser.add_argument("--repo-root", type=Path, default=None,
                        help="Project root the source paths are relative to "
                             "(default: nearest ancestor with .living/).")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true",
                        help="Treat unchecked (unlinked) numbers as errors.")
    parser.add_argument("--explain", action="store_true",
                        help="For stale or missing sources, name the recorded call that "
                             "wrote the current content (read-only lineage lookup).")
    parser.add_argument("--report-unchecked-locators", action="store_true",
                        help="Also emit info-level `locator-unchecked` findings for legacy "
                             "string locators, `query` locators, unsupported formats, or "
                             "oversized files.")
    args = parser.parse_args(argv)
    doc_path = args.manifest or args.fragment
    try:
        document = load_json_strict_keys(doc_path.read_text(encoding="utf-8"))
        entries = number_entries(document)
    except FileNotFoundError:
        print(f"not found: {doc_path}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        print(f"{doc_path}: {exc}", file=sys.stderr)
        return 2
    repo_root = resolve_repo_root(doc_path.parent, args.repo_root)
    findings = check_numbers(
        entries,
        repo_root,
        explain=args.explain,
        include_unchecked_locators=args.report_unchecked_locators,
    )
    if args.json:
        print(json.dumps({"document": str(doc_path), "repo_root": str(repo_root),
                          "numbers": len(entries), "findings": findings}, indent=2))
    else:
        for finding in findings:
            print(format_finding(finding, f"{doc_path}:{finding.get('id')}"))
            lineage = finding.get("lineage")
            if lineage:
                calls = lineage.get("write_call") or ", ".join(lineage.get("calls") or [])
                print(f"    lineage: {lineage.get('status')}"
                      + (f" ({calls})" if calls else ""))
        errors = sum(f["severity"] == "error" for f in findings)
        warnings = sum(f["severity"] == "warning" for f in findings)
        infos = sum(f["severity"] == "info" for f in findings)
        summary = f"{doc_path}: {len(entries)} number(s), {errors} error(s), {warnings} warning(s)"
        if infos:
            summary += f", {infos} info"
        print(summary, file=sys.stderr)
    return 1 if has_errors(findings, strict=args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
