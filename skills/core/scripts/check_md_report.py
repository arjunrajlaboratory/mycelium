#!/usr/bin/env python3
"""check_md_report — verify and sync Markdown inline value/spec/param snapshots.

Checks invisible HTML-comment spans in working Markdown reports (such as
``analysis/<name>/REPORT.md``) against registered ``outputs/numbers.json`` /
``reports/.manifest.json`` values and ``params.yaml`` configuration files::

    <!-- val:n_cells -->1,248<!-- /val -->
    <!-- val:pass_rate unit=percent precision=1 -->91.3%<!-- /val -->
    <!-- val:median_ic50 fmt=.2f -->3.25<!-- /val -->
    <!-- val:p_value sig=3 -->4.20e-4<!-- /val -->
    <!-- spec:primary_covariates -->sample_id + log(UMI) + log(n_genes)<!-- /spec -->
    <!-- spec:clone_key wrap=code -->`{arm}_rep{rep}:{raw_id}`<!-- /spec -->
    <!-- param:primary.covariates join=" + " -->sample_id + log_umi + log_n_genes<!-- /param -->
    <!-- param:analysis/qc/params.yaml:qc.min_genes sep=, -->1,000<!-- /param -->

Fenced code blocks (``markdown_fences.py``) and CommonMark inline code spans
(backtick runs) are skipped so documented examples never trigger false matches;
unclosed code fences fail closed (``md-unclosed-fence``).

Usage::

    python3 skills/core/scripts/check_md_report.py analysis/qc/REPORT.md \\
        --values analysis/qc/outputs/numbers.json --params params.yaml
    python3 skills/core/scripts/check_md_report.py analysis/qc/REPORT.md \\
        --values analysis/qc/outputs/numbers.json --write

Exit codes:
    0 — all checked spans match (or cleanly synced under ``--write``)
    1 — one or more mismatch / missing-key / malformed-tag / source findings
    2 — usage, I/O, or invalid manifest/report file error
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import hashlib
import json
import math
import os
import re
import stat
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import check_report_values as crv  # noqa: E402
import markdown_fences as fences  # noqa: E402
import mycelium_locks  # noqa: E402
from render_report_values_tex import round_half_up, round_significant  # noqa: E402

_MAX_MD_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap
_MAX_PARAMS_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap
_MAX_YAML_DEPTH = 64
_MAX_DIAG_CHARS = 200

_MARKER_KINDS = frozenset({"val", "spec", "param"})
_FMT_SPEC_RE = re.compile(r"^(,)?\.([0-9]{1,2})f$")
_UNIT_VALUES = frozenset({"percent", "decimal"})
_WRAP_VALUES = frozenset({"code"})
_RAW_MARKER_HINT_RE = re.compile(r"<!--\s*/?(?:val|spec|param)(?:[:\s>]|$)", re.IGNORECASE)
_MAX_PRECISION = 12
_MISSING = object()


def has_raw_marker_hint(text: str) -> bool:
    """Return True if *text* contains any marker-shaped HTML comment opener (even inside a fence)."""
    return _RAW_MARKER_HINT_RE.search(text) is not None


@dataclass(frozen=True)
class _MarkerToken:
    kind: str  # "val" | "spec" | "param"
    is_close: bool
    raw_body: str
    start: int
    end: int
    line: int


@dataclass(frozen=True)
class MarkdownSpan:
    """One parsed ``<!-- kind:target [attrs] -->snapshot<!-- /kind -->`` span."""

    kind: str  # "val" | "spec" | "param"
    target: str
    attrs: dict[str, str]
    open_start: int
    open_end: int
    close_start: int
    close_end: int
    body_start: int
    body_end: int
    snapshot: str
    line: int


@dataclass(frozen=True)
class ValueEntryRecord:
    """One normalized registered value entry with its originating file label and index."""

    key: str
    full_id: str
    value: Any
    unit: str | None
    precision: int | None
    source_file: str
    entry_index: int = 0


def _safe_diag(text: Any, *, limit: int = _MAX_DIAG_CHARS) -> str:
    safe = str(text).encode("utf-8", "backslashreplace").decode("utf-8")
    if len(safe) > limit:
        return safe[: limit - 3] + "..."
    return safe


def _finding(
    code: str,
    severity: str,
    message: str,
    *,
    line: int | None = None,
    kind: str | None = None,
    target: str | None = None,
    expected: str | None = None,
    actual: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "code": code,
        "severity": severity,
        "message": _safe_diag(message, limit=600),
    }
    if line is not None:
        out["line"] = line
    if kind is not None:
        out["kind"] = kind
    if target is not None:
        out["target"] = _safe_diag(target)
    if expected is not None:
        out["expected"] = _safe_diag(expected)
    if actual is not None:
        out["actual"] = _safe_diag(actual)
    if path is not None:
        out["path"] = _safe_diag(path)
    return out


# ---------------------------------------------------------------------------
# Strict YAML / JSON parameter loading (duplicate-key & non-finite rejection)
# ---------------------------------------------------------------------------


def _strict_yaml_loader() -> Callable[[str], Any] | None:
    """Return a strict safe YAML loader that rejects duplicate mapping keys.

    Prefers ``ruamel.yaml`` (safe, pure — rejects duplicate keys by default),
    falling back to a ``PyYAML`` ``SafeLoader`` subclass that raises
    ``ValueError`` on duplicate keys. Returns ``None`` if neither is installed.
    """
    try:
        from ruamel.yaml import YAML  # type: ignore[import-not-found]

        def _load_ruamel(text: str) -> Any:
            return YAML(typ="safe", pure=True).load(text)

        return _load_ruamel
    except ImportError:
        pass
    try:
        import yaml  # type: ignore[import-not-found]

        class _StrictSafeLoader(yaml.SafeLoader):
            pass

        def _construct_mapping_no_dups(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
            mapping: dict[Any, Any] = {}
            for key_node, value_node in node.value:
                key = loader.construct_object(key_node, deep=deep)
                try:
                    dup = key in mapping
                except TypeError as exc:
                    raise ValueError(f"unhashable YAML mapping key {key!r}") from exc
                if dup:
                    raise ValueError(f"duplicate YAML key {key!r}")
                mapping[key] = loader.construct_object(value_node, deep=deep)
            return mapping

        _StrictSafeLoader.add_constructor(
            yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
            _construct_mapping_no_dups,
        )

        def _load_pyyaml(text: str) -> Any:
            return yaml.load(text, Loader=_StrictSafeLoader)

        return _load_pyyaml
    except ImportError:
        return None


def load_params_text(text: str, ext: str, *, yaml_loader: Callable[[str], Any] | None = None) -> tuple[Any, str | None, str | None]:
    """Parse parameter file text (``.json`` via stdlib strict JSON, ``.yaml``/``.yml`` via strict YAML).

    Returns ``(parsed_obj, err_code, err_detail)`` where ``err_code`` is ``None``,
    ``"md-yaml-unavailable"``, or ``"md-params-invalid"``.
    """
    ext_l = ext.lower()
    if ext_l == ".json":
        try:
            data = crv.load_json_strict_keys(text)
        except ValueError as exc:
            return None, "md-params-invalid", f"invalid JSON: {exc}"
        if not isinstance(data, dict):
            return None, "md-params-invalid", "params file root must be an object/mapping"
        return data, None, None
    loader = yaml_loader if yaml_loader is not None else _strict_yaml_loader()
    if loader is None:
        return (
            None,
            "md-yaml-unavailable",
            "PyYAML or ruamel.yaml is required to evaluate `param:` markers against YAML files",
        )
    try:
        data = loader(text)
    except Exception as exc:  # noqa: BLE001
        return None, "md-params-invalid", f"invalid YAML: {exc}"
    if data is None:
        return {}, None, None
    if not isinstance(data, dict):
        return None, "md-params-invalid", "params file root must be a mapping"
    return data, None, None


def lookup_param_path(tree: Any, dotted: str) -> Any:
    """Resolve ``a.b.c`` (or literal key containing dots if present directly) in a YAML/JSON mapping."""
    if not isinstance(tree, dict) or not isinstance(dotted, str) or not dotted:
        return _MISSING
    if dotted in tree:
        return tree[dotted]
    node: Any = tree
    parts = dotted.split(".")
    if len(parts) > _MAX_YAML_DEPTH or any(not p for p in parts):
        return _MISSING
    for part in parts:
        if isinstance(node, dict):
            if part in node:
                node = node[part]
                continue
            return _MISSING
        if isinstance(node, list) and part.isascii() and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(node):
                node = node[idx]
                continue
            return _MISSING
        return _MISSING
    return node


# ---------------------------------------------------------------------------
# Descriptor-pinned contained file reading (shared with SnapshotRegistry)
# ---------------------------------------------------------------------------


def _validate_contained_rel(raw_path: str, repo_root: Path) -> tuple[Path | None, tuple[str, ...] | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, None, "empty path"
    if "\x00" in raw_path:
        return None, None, "path contains NUL byte"
    try:
        raw_path.encode("utf-8")
    except UnicodeEncodeError:
        return None, None, "path is not valid UTF-8"
    p = Path(raw_path)
    if p.is_absolute() or raw_path.startswith(("/", "\\")):
        return None, None, f"path must be repo-relative, not absolute ({raw_path!r})"
    if ".." in p.parts:
        return None, None, f"path must not contain '..' ({raw_path!r})"
    parts = tuple(part for part in p.parts if part and part != ".")
    if not parts:
        return None, None, "path refers to repository root"
    return crv._root_for_traversal(repo_root), parts, None


def read_contained_utf8(
    rel_path: str,
    repo_root: Path,
    *,
    max_bytes: int = _MAX_MD_BYTES,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[str | None, str | None, tuple[int, int, int, int, int] | None, tuple[str, ...] | None, str | None, str | None]:
    """Descriptor-pinned read of a contained regular UTF-8 file.

    Returns ``(text, sha256_hex, ident, parts, err_kind, err_detail)``.
    Records the exact snapshot (or probe state on missing/unsafe) in
    ``snapshot_registry`` when supplied.
    """
    root_orig, parts, path_err = _validate_contained_rel(rel_path, repo_root)
    if path_err is not None or root_orig is None or parts is None:
        return None, None, None, None, "unsafe", path_err or "invalid path"
    rel_key = "/".join(parts)
    parent_parts, leaf = parts[:-1], parts[-1]
    parent_fd, opened_root_dev_ino, dir_err_kind, dir_detail = crv._open_dir_chain_nofollow(
        root_orig, parent_parts, rel_key
    )
    if dir_err_kind is not None or parent_fd is None or opened_root_dev_ino is None:
        if snapshot_registry is not None:
            state = crv._probe_contained_state(
                root_orig, parts, rel_key, expected_root_dev_ino=root_dev_ino
            )
            snapshot_registry.record_probe(
                rel_key=rel_key, parts=parts, state=state, root_dev_ino=root_dev_ino
            )
        return None, None, None, parts, dir_err_kind or "unreadable", dir_detail
    if root_dev_ino is not None and opened_root_dev_ino != root_dev_ino:
        os.close(parent_fd)
        return None, None, None, parts, "changed", "repository root changed during verification"

    use_dir_fd = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    leaf_path = root_orig.joinpath(*parts)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        try:
            fd = os.open(leaf, open_flags, dir_fd=parent_fd) if use_dir_fd else os.open(leaf_path, open_flags)
        except FileNotFoundError:
            if snapshot_registry is not None:
                state = crv._probe_contained_state(
                    root_orig, parts, rel_key, expected_root_dev_ino=opened_root_dev_ino
                )
                snapshot_registry.record_probe(
                    rel_key=rel_key, parts=parts, state=state, root_dev_ino=opened_root_dev_ino
                )
            return None, None, None, parts, "missing", f"{rel_key} does not exist"
        except OSError as exc:
            is_sym = exc.errno in (crv.errno.ELOOP, getattr(crv.errno, "EMLINK", -1))
            if snapshot_registry is not None:
                state = crv._probe_contained_state(
                    root_orig, parts, rel_key, expected_root_dev_ino=opened_root_dev_ino
                )
                snapshot_registry.record_probe(
                    rel_key=rel_key, parts=parts, state=state, root_dev_ino=opened_root_dev_ino
                )
            if is_sym:
                return None, None, None, parts, "unsafe", f"{rel_key} is a symlink"
            return None, None, None, parts, "unreadable", f"cannot open {rel_key}: {exc}"

        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            if snapshot_registry is not None:
                state = crv._probe_contained_state(
                    root_orig, parts, rel_key, expected_root_dev_ino=opened_root_dev_ino
                )
                snapshot_registry.record_probe(
                    rel_key=rel_key, parts=parts, state=state, root_dev_ino=opened_root_dev_ino
                )
            return None, None, None, parts, "unsafe", f"{rel_key} is not a regular file"
        if before.st_size > max_bytes:
            return None, None, None, parts, "too-large", f"{rel_key} exceeds {max_bytes} byte cap"

        chunks: list[bytes] = []
        total = 0
        hasher = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, None, None, parts, "too-large", f"{rel_key} exceeds {max_bytes} byte cap"
            chunks.append(chunk)
            hasher.update(chunk)
        after = os.fstat(fd)
        ident = crv._identity(before)
        try:
            post_st = crv._fresh_stat_contained(
                root_orig, opened_root_dev_ino, parent_parts, leaf, rel_key
            )
        except OSError:
            return None, None, None, parts, "changed", f"{rel_key} changed while read"
        if (
            not stat.S_ISREG(post_st.st_mode)
            or crv._identity(after) != ident
            or crv._identity(post_st) != ident
        ):
            return None, None, None, parts, "changed", f"{rel_key} changed while read"

        digest = hasher.hexdigest()
        if snapshot_registry is not None:
            if not snapshot_registry.record_or_check(
                rel_key=rel_key,
                ident=ident,
                digest=digest,
                parts=parts,
                root_dev_ino=opened_root_dev_ino,
            ):
                return None, digest, ident, parts, "changed", f"{rel_key} changed during verification"

        raw_bytes = b"".join(chunks)
        if b"\x00" in raw_bytes:
            return None, digest, ident, parts, "unreadable", f"{rel_key} contains NUL bytes"
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            return None, digest, ident, parts, "unreadable", f"{rel_key} is not valid UTF-8: {exc}"
        return text, digest, ident, parts, None, None
    finally:
        if fd >= 0:
            os.close(fd)
        os.close(parent_fd)


# ---------------------------------------------------------------------------
# Linear-time CommonMark-aware comment marker scanner
# ---------------------------------------------------------------------------


def _line_starts(text: str) -> list[int]:
    starts = [0]
    pos = 0
    while True:
        idx = text.find("\n", pos)
        if idx < 0:
            break
        starts.append(idx + 1)
        pos = idx + 1
    return starts


def _offset_to_line(starts: list[int], offset: int, *, line_offset: int = 0) -> int:
    return bisect.bisect_right(starts, offset) + line_offset


def _classify_comment_head(body: str) -> tuple[str | None, bool]:
    """Return ``(kind, is_close)`` if *body* looks like a Mycelium md marker comment.

    Recognizes ``val:...``, ``spec:...``, ``param:...``, ``/val``, ``/spec``, ``/param``
    (case-insensitive on the directive token so typos like ``VAL:foo`` or ``/VAL``
    fail closed as ``md-malformed-tag`` rather than silently vanishing).
    """
    stripped = body.strip()
    if not stripped:
        return None, False
    head = stripped.split(None, 1)[0]
    head_l = head.lower()
    if head_l in ("/val", "/spec", "/param"):
        return head_l[1:], True
    for kind in ("val", "spec", "param"):
        if head_l.startswith(f"/{kind}:") or head_l.startswith(f"/{kind}") and len(head_l) == len(kind) + 1:
            return kind, True
        if head_l.startswith(f"{kind}:"):
            return kind, False
    return None, False


def _parse_open_marker_body(
    raw_body: str,
    kind: str,
    line: int,
) -> tuple[str | None, dict[str, str] | None, dict[str, Any] | None]:
    """Strictly parse ``<kind>:<target> [attr=val ...]``.

    Rejects:
    - invalid casing on the directive prefix (must be lowercase ``val:``, ``spec:``, ``param:``),
    - ``--`` inside the comment interior (invalid HTML comment syntax),
    - empty target key,
    - unknown, duplicate, or syntactically invalid attributes,
    - incompatible attribute combinations.
    """
    if "--" in raw_body:
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: invalid '--' inside <!-- {kind}:... --> marker comment",
            line=line,
            kind=kind,
        )
    stripped = raw_body.strip()
    prefix = f"{kind}:"
    if not stripped.startswith(prefix):
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: marker directive must use lowercase '{prefix}' (got {_safe_diag(stripped)})",
            line=line,
            kind=kind,
        )
    rest = stripped[len(prefix):]
    if not rest or rest[0].isspace():
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: missing key after '{prefix}'",
            line=line,
            kind=kind,
        )

    # Extract target up to first whitespace.
    i = 0
    n = len(rest)
    while i < n and not rest[i].isspace():
        i += 1
    target = rest[:i]
    attr_str = rest[i:]

    attrs: dict[str, str] = {}
    j = 0
    m = len(attr_str)
    while j < m:
        while j < m and attr_str[j].isspace():
            j += 1
        if j >= m:
            break
        eq = attr_str.find("=", j)
        if eq < 0:
            return None, None, _finding(
                "md-malformed-tag",
                "error",
                f"line {line}: malformed attribute in {kind}:{target} ({_safe_diag(attr_str[j:])})",
                line=line,
                kind=kind,
                target=target,
            )
        name = attr_str[j:eq]
        if not name or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            return None, None, _finding(
                "md-malformed-tag",
                "error",
                f"line {line}: invalid attribute name {name!r} in {kind}:{target}",
                line=line,
                kind=kind,
                target=target,
            )
        if name in attrs:
            return None, None, _finding(
                "md-malformed-tag",
                "error",
                f"line {line}: duplicate attribute {name!r} in {kind}:{target}",
                line=line,
                kind=kind,
                target=target,
            )
        v_start = eq + 1
        if v_start >= m or attr_str[v_start].isspace():
            return None, None, _finding(
                "md-malformed-tag",
                "error",
                f"line {line}: missing value for attribute {name!r} in {kind}:{target}",
                line=line,
                kind=kind,
                target=target,
            )
        if attr_str[v_start] in ('"', "'"):
            quote = attr_str[v_start]
            k = v_start + 1
            buf: list[str] = []
            closed = False
            while k < m:
                ch = attr_str[k]
                if ch == "\\" and k + 1 < m and attr_str[k + 1] in (quote, "\\"):
                    buf.append(attr_str[k + 1])
                    k += 2
                    continue
                if ch == quote:
                    closed = True
                    k += 1
                    break
                buf.append(ch)
                k += 1
            if not closed:
                return None, None, _finding(
                    "md-malformed-tag",
                    "error",
                    f"line {line}: unterminated quoted attribute {name!r} in {kind}:{target}",
                    line=line,
                    kind=kind,
                    target=target,
                )
            if k < m and not attr_str[k].isspace():
                return None, None, _finding(
                    "md-malformed-tag",
                    "error",
                    f"line {line}: missing space after attribute {name!r} in {kind}:{target}",
                    line=line,
                    kind=kind,
                    target=target,
                )
            attrs[name] = "".join(buf)
            j = k
        else:
            k = v_start
            while k < m and not attr_str[k].isspace():
                k += 1
            attrs[name] = attr_str[v_start:k]
            j = k

    # Validate attribute names, values, and compatibility per marker kind.
    if kind == "spec":
        allowed = {"wrap"}
    elif kind == "val":
        allowed = {"fmt", "unit", "precision", "sig", "sep", "wrap"}
    else:  # param
        allowed = {"fmt", "unit", "precision", "sig", "sep", "join", "wrap"}

    unknown = sorted(set(attrs) - allowed)
    if unknown:
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: unsupported attribute(s) {unknown} on {kind}:{target}",
            line=line,
            kind=kind,
            target=target,
        )

    fmt_modes = [k for k in ("fmt", "unit", "sig") if k in attrs]
    if len(fmt_modes) > 1:
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: mutually exclusive formatting attributes {fmt_modes} on {kind}:{target}",
            line=line,
            kind=kind,
            target=target,
        )
    if "precision" in attrs and "unit" not in attrs:
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: 'precision' requires 'unit' on {kind}:{target}",
            line=line,
            kind=kind,
            target=target,
        )
    if "fmt" in attrs and not _FMT_SPEC_RE.fullmatch(attrs["fmt"]):
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: invalid fmt={attrs['fmt']!r} on {kind}:{target} (expected e.g. '.2f' or ',.2f')",
            line=line,
            kind=kind,
            target=target,
        )
    if "unit" in attrs and attrs["unit"] not in _UNIT_VALUES:
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: unsupported unit={attrs['unit']!r} on {kind}:{target} (expected 'percent' or 'decimal')",
            line=line,
            kind=kind,
            target=target,
        )
    if "precision" in attrs:
        if not (attrs["precision"].isascii() and attrs["precision"].isdigit()) or int(attrs["precision"]) > 12:
            return None, None, _finding(
                "md-malformed-tag",
                "error",
                f"line {line}: precision must be an integer 0..12 on {kind}:{target} (got {attrs['precision']!r})",
                line=line,
                kind=kind,
                target=target,
            )
    if "sig" in attrs:
        if not (attrs["sig"].isascii() and attrs["sig"].isdigit()) or not (1 <= int(attrs["sig"]) <= 12):
            return None, None, _finding(
                "md-malformed-tag",
                "error",
                f"line {line}: sig must be an integer 1..12 on {kind}:{target} (got {attrs['sig']!r})",
                line=line,
                kind=kind,
                target=target,
            )
    if "sep" in attrs and attrs["sep"] != ",":
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: unsupported sep={attrs['sep']!r} on {kind}:{target} (only ',' is supported)",
            line=line,
            kind=kind,
            target=target,
        )
    if "wrap" in attrs and attrs["wrap"] not in _WRAP_VALUES:
        return None, None, _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: unsupported wrap={attrs['wrap']!r} on {kind}:{target} (expected 'code')",
            line=line,
            kind=kind,
            target=target,
        )

    return target, attrs, None


def _parse_close_marker_body(raw_body: str, kind: str, line: int) -> dict[str, Any] | None:
    stripped = raw_body.strip()
    if "--" in raw_body or stripped != f"/{kind}":
        return _finding(
            "md-malformed-tag",
            "error",
            f"line {line}: malformed closing marker (expected '<!-- /{kind} -->', got {_safe_diag(stripped)})",
            line=line,
            kind=kind,
        )
    return None


def scan_markdown_spans(
    text: str,
    *,
    line_offset: int = 0,
) -> tuple[list[MarkdownSpan], list[dict[str, Any]]]:
    """Scan Markdown *text* in linear time, returning ``(spans, structural_findings)``.

    Skips fenced code blocks (failing closed on unclosed fences) and CommonMark
    inline code spans (bounded per paragraph/heading/table block so unmatched
    backticks never bleed across blocks).
    """
    lines_keep = text.splitlines(keepends=True)
    bare_lines = [ln.rstrip("\r\n") for ln in lines_keep]
    unclosed = fences.unclosed_fence_line(bare_lines)
    if unclosed is not None:
        return [], [
            _finding(
                "md-unclosed-fence",
                "error",
                f"line {unclosed + line_offset}: unclosed fenced code block prevents reliable Markdown marker scanning",
                line=unclosed + line_offset,
            )
        ]

    tagged = list(fences.mark_fenced(bare_lines))
    starts = _line_starts(text)

    # Partition unfenced, non-indented-code lines into CommonMark leaf blocks & GFM table cells
    # in O(N) time. Marker pairing and inline code spans NEVER cross block or table-cell boundaries.
    blocks = fences.split_unfenced_blocks(lines_keep, tagged)
    n_blocks = len(blocks)
    next_fence_char: list[int] = [len(text)] * n_blocks
    cur_fence = len(text)
    for b_idx in range(n_blocks - 1, -1, -1):
        next_fence_char[b_idx] = cur_fence
        if blocks[b_idx][2]:
            cur_fence = blocks[b_idx][0]

    # Precompute all `-->` positions once in O(N) so comment scanning is strictly linear.
    close_positions: list[int] = []
    cp = 0
    while True:
        c_idx = text.find("-->", cp)
        if c_idx < 0:
            break
        close_positions.append(c_idx)
        cp = c_idx + 3

    # Scan HTML comments and inline code spans strictly left-to-right per block/cell in O(N) time,
    # and pair opening/closing markers strictly within each single block/cell (never across blank lines,
    # headings, fences, list items, table cells, or other HTML comments such as `<!-- claim:... -->`).
    spans: list[MarkdownSpan] = []
    findings: list[dict[str, Any]] = []
    comment_skip_until = 0
    n_lines = len(starts)
    line_ptr = 0

    for b_idx, (b_start, b_end, _fence_before) in enumerate(blocks):
        if b_end <= comment_skip_until:
            continue
        scan_start = max(b_start, comment_skip_until)
        runs, runs_by_len, cursors = fences.index_backtick_runs(text, scan_start, b_end)
        run_ptr = 0
        n_runs = len(runs)
        open_tok: tuple[_MarkerToken, str, dict[str, str]] | None = None
        i = scan_start
        while i < b_end:
            while line_ptr + 1 < n_lines and starts[line_ptr + 1] <= i:
                line_ptr += 1
            ch = text[i]
            if ch == "\\" and i + 1 < b_end and text[i + 1] in ("\\", "`"):
                i += 2
                continue
            if ch == "`":
                while run_ptr < n_runs and runs[run_ptr][0] < i:
                    run_ptr += 1
                if run_ptr < n_runs and runs[run_ptr][0] == i:
                    r_start, r_end = runs[run_ptr]
                    r_len = r_end - r_start
                    idxs = runs_by_len[r_len]
                    c = cursors[r_len]
                    while c < len(idxs) and idxs[c] <= run_ptr:
                        c += 1
                    cursors[r_len] = c
                    if c < len(idxs):
                        close_r = runs[idxs[c]]
                        cursors[r_len] = c + 1
                        i = close_r[1]
                    else:
                        i = r_end
                    continue
                i += 1
                continue
            if ch == "<" and text.startswith("<!--", i):
                # CommonMark raw HTML empty comments: <!--> and <!--->
                if text.startswith("<!-->", i):
                    i += 5
                    continue
                if text.startswith("<!--->", i):
                    i += 6
                    continue
                pos_idx = bisect.bisect_left(close_positions, i + 4)
                close_pos = close_positions[pos_idx] if pos_idx < len(close_positions) else -1
                close_idx = close_pos if (close_pos >= 0 and close_pos + 3 <= b_end) else -1
                if close_idx < 0:
                    # CommonMark 4.6 Type-2 HTML blocks (`^[ ]{0,3}<!--`) can span blank lines
                    # up to the first `-->` (before the next fence); inline `<!--` stops at block end.
                    is_block_html = fences.is_type2_html_comment_start(text, starts[line_ptr], i)
                    limit = next_fence_char[b_idx]
                    far_close = (
                        close_pos
                        if (is_block_html and close_pos >= 0 and close_pos + 3 <= limit)
                        else -1
                    )
                    if far_close >= 0:
                        head_kind, _ = _classify_comment_head(text[i + 4 : min(far_close, i + 80)])
                        if head_kind is not None:
                            ln_no = line_ptr + 1 + line_offset
                            findings.append(
                                _finding(
                                    "md-malformed-tag",
                                    "error",
                                    f"line {ln_no}: marker comment cannot span across blank lines",
                                    line=ln_no,
                                    kind=head_kind,
                                )
                            )
                        comment_skip_until = far_close + 3
                        i = b_end
                        break
                    else:
                        head_kind, _ = _classify_comment_head(text[i + 4 : min(b_end, i + 80)])
                        if head_kind is not None:
                            ln_no = line_ptr + 1 + line_offset
                            findings.append(
                                _finding(
                                    "md-malformed-tag",
                                    "error",
                                    f"line {ln_no}: unterminated marker comment starting with '<!-- {head_kind}:'",
                                    line=ln_no,
                                    kind=head_kind,
                                )
                            )
                        if is_block_html and head_kind is None:
                            # Unclosed non-marker Type-2 HTML comment extends to next fence / EOF.
                            comment_skip_until = limit
                            i = b_end
                            break
                        i += 4
                        continue
                body = text[i + 4 : close_idx]
                kind, is_close = _classify_comment_head(body)
                ln_no = line_ptr + 1 + line_offset
                if kind is None:
                    # Non-marker HTML comment (e.g. `<!-- claim:C2 -->`) cannot appear inside an open span.
                    if open_tok is not None:
                        o_tok, o_target, _ = open_tok
                        findings.append(
                            _finding(
                                "md-malformed-tag",
                                "error",
                                f"line {o_tok.line}: marker {o_tok.kind}:{o_target} cannot span across another HTML comment at line {ln_no}",
                                line=o_tok.line,
                                kind=o_tok.kind,
                                target=o_target,
                            )
                        )
                        open_tok = None
                    i = close_idx + 3
                    continue

                tok = _MarkerToken(
                    kind=kind,
                    is_close=is_close,
                    raw_body=body,
                    start=i,
                    end=close_idx + 3,
                    line=ln_no,
                )
                if not tok.is_close:
                    if open_tok is not None:
                        o_tok, o_target, _ = open_tok
                        findings.append(
                            _finding(
                                "md-nested-tag",
                                "error",
                                f"line {tok.line}: nested marker {tok.kind}: opened before closing {o_tok.kind}:{o_target} (opened at line {o_tok.line})",
                                line=tok.line,
                                kind=tok.kind,
                                target=o_target,
                            )
                        )
                        open_tok = None
                    target, attrs, err = _parse_open_marker_body(tok.raw_body, tok.kind, tok.line)
                    if err is not None:
                        findings.append(err)
                    else:
                        assert target is not None and attrs is not None
                        open_tok = (tok, target, attrs)
                else:
                    close_err = _parse_close_marker_body(tok.raw_body, tok.kind, tok.line)
                    if close_err is not None:
                        findings.append(close_err)
                        if open_tok is not None and open_tok[0].kind == tok.kind:
                            open_tok = None
                    elif open_tok is None:
                        findings.append(
                            _finding(
                                "md-malformed-tag",
                                "error",
                                f"line {tok.line}: stray closing marker <!-- /{tok.kind} --> with no matching opener",
                                line=tok.line,
                                kind=tok.kind,
                            )
                        )
                    else:
                        o_tok, o_target, o_attrs = open_tok
                        if o_tok.kind != tok.kind:
                            findings.append(
                                _finding(
                                    "md-malformed-tag",
                                    "error",
                                    f"line {tok.line}: closing <!-- /{tok.kind} --> does not match open {o_tok.kind}:{o_target} (line {o_tok.line})",
                                    line=tok.line,
                                    kind=tok.kind,
                                    target=o_target,
                                )
                            )
                            open_tok = None
                        else:
                            spans.append(
                                MarkdownSpan(
                                    kind=o_tok.kind,
                                    target=o_target,
                                    attrs=o_attrs,
                                    open_start=o_tok.start,
                                    open_end=o_tok.end,
                                    close_start=tok.start,
                                    close_end=tok.end,
                                    body_start=o_tok.end,
                                    body_end=tok.start,
                                    snapshot=text[o_tok.end : tok.start],
                                    line=o_tok.line,
                                )
                            )
                            open_tok = None
                i = close_idx + 3
                continue
            i += 1

        if open_tok is not None:
            o_tok, o_target, _ = open_tok
            findings.append(
                _finding(
                    "md-unclosed-tag",
                    "error",
                    f"line {o_tok.line}: unclosed marker {o_tok.kind}:{o_target} before end of block/cell (missing <!-- /{o_tok.kind} -->)",
                    line=o_tok.line,
                    kind=o_tok.kind,
                    target=o_target,
                )
            )
            open_tok = None

    return spans, findings


def has_markdown_markers(text: str) -> bool:
    """Fast check returning True if *text* has any live marker span or structural marker error."""
    spans, findings = scan_markdown_spans(text)
    return bool(spans or findings)


# ---------------------------------------------------------------------------
# Value formatting & comparison (shared rounding with render_report_values_tex)
# ---------------------------------------------------------------------------


def _add_thousands_sep(num_text: str) -> str:
    """Insert ASCII comma grouping into the integer part of a fixed decimal string."""
    if "e" in num_text or "E" in num_text:
        return num_text
    sign = ""
    body = num_text
    if body.startswith(("-", "+")):
        sign, body = body[0], body[1:]
    if "." in body:
        int_part, frac_part = body.split(".", 1)
        dot_frac = "." + frac_part
    else:
        int_part, dot_frac = body, ""
    if not int_part.isascii() or not int_part.isdigit():
        return num_text
    grouped = f"{int(int_part):,}"
    return f"{sign}{grouped}{dot_frac}"


def _wrap_inline_code(rendered: str) -> str:
    """Wrap *rendered* in minimal non-colliding CommonMark inline backticks."""
    max_run = 0
    cur = 0
    for ch in rendered:
        if ch == "`":
            cur += 1
            if cur > max_run:
                max_run = cur
        else:
            cur = 0
    ticks = "`" * (max_run + 1)
    if rendered.startswith("`") or rendered.endswith("`") or (rendered.startswith(" ") and rendered.endswith(" ") and rendered.strip()):
        return f"{ticks} {rendered} {ticks}"
    return f"{ticks}{rendered}{ticks}"


def _is_valid_finite_scalar(val: Any) -> bool:
    if isinstance(val, bool):
        return True
    if isinstance(val, int):
        return True
    if isinstance(val, float):
        return math.isfinite(val)
    if isinstance(val, str):
        try:
            val.encode("utf-8")
            return True
        except UnicodeEncodeError:
            return False
    return False


def _format_scalar_for_md(
    val: Any,
    *,
    kind: str,
    attrs: dict[str, str],
    entry_unit: str | None = None,
    entry_precision: int | None = None,
) -> tuple[str | None, bool, str | None]:
    """Render *val* into its canonical Markdown text.

    Returns ``(rendered_text, allow_comma_int_alias, err_message)``.
    """
    # Convert YAML date/datetime scalars cleanly for `param:` markers.
    if kind == "param" and isinstance(val, (datetime.date, datetime.datetime)):
        val = val.isoformat()

    if kind == "param" and isinstance(val, list):
        if any(k in attrs for k in ("fmt", "unit", "precision", "sig", "sep")):
            return None, False, "numeric formatting attributes cannot be applied to a YAML list parameter"
        joiner = attrs.get("join", ", ")
        parts: list[str] = []
        for item in val:
            if isinstance(item, (datetime.date, datetime.datetime)):
                parts.append(item.isoformat())
            elif isinstance(item, bool):
                parts.append("true" if item else "false")
            elif isinstance(item, int):
                parts.append(str(item))
            elif isinstance(item, float):
                if not math.isfinite(item):
                    return None, False, f"non-finite float in list parameter ({item!r})"
                parts.append(repr(item))
            elif isinstance(item, str):
                try:
                    item.encode("utf-8")
                except UnicodeEncodeError:
                    return None, False, "invalid UTF-8 string in list parameter"
                parts.append(item)
            else:
                return None, False, f"unsupported non-scalar element ({type(item).__name__}) in list parameter"
        rendered = joiner.join(parts)
        if attrs.get("wrap") == "code":
            rendered = _wrap_inline_code(rendered)
        return rendered, False, None

    if not _is_valid_finite_scalar(val):
        return None, False, f"value must be a finite UTF-8 scalar (got {type(val).__name__}: {_safe_diag(val)})"

    if kind == "spec":
        if not isinstance(val, str):
            return None, False, f"spec: markers require a registered string value (got {type(val).__name__})"
        rendered = val
        if attrs.get("wrap") == "code":
            rendered = _wrap_inline_code(rendered)
        return rendered, False, None

    # `val:` or scalar `param:`
    if "join" in attrs:
        return None, False, "'join' attribute applies only to list parameters"

    fmt_spec = attrs.get("fmt")
    unit = attrs.get("unit")
    sig_str = attrs.get("sig")
    sep = attrs.get("sep")
    precision = int(attrs["precision"]) if "precision" in attrs else None

    # Inherit manifest entry's declared unit/precision when no explicit marker formatting is set.
    if fmt_spec is None and unit is None and sig_str is None and entry_unit is not None:
        unit = entry_unit
        precision = entry_precision if entry_precision is not None else 1

    if unit is not None:
        if unit not in _UNIT_VALUES:
            return None, False, f"unsupported unit {unit!r}"
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None, False, f"unit={unit!r} requires a numeric value (got {type(val).__name__})"
        prec = precision if precision is not None else 1
        if isinstance(prec, bool) or not isinstance(prec, int) or not (0 <= prec <= _MAX_PRECISION):
            return None, False, f"precision must be an integer 0..{_MAX_PRECISION} (got {prec!r})"
        try:
            d = Decimal(repr(val)) if isinstance(val, float) else Decimal(val)
            if unit == "percent":
                d = d.scaleb(2)
            num_text = round_half_up(d, prec)
        except (InvalidOperation, OverflowError, ValueError) as exc:
            return None, False, f"cannot format numeric value with unit={unit!r}: {exc}"
        if sep == ",":
            num_text = _add_thousands_sep(num_text)
        rendered = num_text + ("%" if unit == "percent" else "")
        if attrs.get("wrap") == "code":
            rendered = _wrap_inline_code(rendered)
        return rendered, False, None

    if fmt_spec is not None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None, False, f"fmt={fmt_spec!r} requires a numeric value (got {type(val).__name__})"
        m = _FMT_SPEC_RE.fullmatch(fmt_spec)
        assert m is not None
        use_comma = bool(m.group(1)) or sep == ","
        prec = int(m.group(2))
        if prec > _MAX_PRECISION:
            return None, False, f"fmt precision must be 0..{_MAX_PRECISION} (got {prec})"
        try:
            num_text = round_half_up(val, prec)
        except (InvalidOperation, OverflowError, ValueError) as exc:
            return None, False, f"cannot format numeric value with fmt={fmt_spec!r}: {exc}"
        if use_comma:
            num_text = _add_thousands_sep(num_text)
        if attrs.get("wrap") == "code":
            num_text = _wrap_inline_code(num_text)
        return num_text, False, None

    if sig_str is not None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None, False, f"sig={sig_str!r} requires a numeric value (got {type(val).__name__})"
        try:
            num_text = round_significant(val, int(sig_str))
        except (InvalidOperation, OverflowError, ValueError) as exc:
            return None, False, f"cannot format numeric value with sig={sig_str!r}: {exc}"
        if sep == ",":
            num_text = _add_thousands_sep(num_text)
        if attrs.get("wrap") == "code":
            num_text = _wrap_inline_code(num_text)
        return num_text, False, None

    if sep is not None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None, False, f"sep={sep!r} requires a numeric value (got {type(val).__name__})"
        num_text = _add_thousands_sep(str(val) if isinstance(val, int) else repr(val))
        if attrs.get("wrap") == "code":
            num_text = _wrap_inline_code(num_text)
        return num_text, False, None

    # Default unformatted rendering.
    if isinstance(val, bool):
        rendered = "true" if val else "false"
        allow_comma = False
    elif isinstance(val, int):
        rendered = str(val)
        allow_comma = attrs.get("wrap") != "code"
    elif isinstance(val, float):
        rendered = repr(val)
        allow_comma = False
    else:
        rendered = val
        allow_comma = False
    if attrs.get("wrap") == "code":
        rendered = _wrap_inline_code(rendered)
    return rendered, allow_comma, None


def _snapshot_matches(
    snapshot: str,
    expected: str,
    *,
    allow_comma_int_alias: bool,
    raw_value: Any,
) -> bool:
    if snapshot == expected:
        return True
    if allow_comma_int_alias and not isinstance(raw_value, bool) and isinstance(raw_value, int):
        if snapshot == f"{raw_value:,}":
            return True
    return False


# ---------------------------------------------------------------------------
# Value-index construction from numbers.json / .manifest.json documents
# ---------------------------------------------------------------------------


def build_value_index(
    value_docs: list[tuple[str, dict[str, Any]]],
) -> tuple[dict[str, list[ValueEntryRecord]], list[dict[str, Any]]]:
    """Index entries from loaded ``(label, parsed_doc)`` manifests/fragments.

    Indexes each entry by its exact ``id`` / ``key``, and when a fragment carries
    ``"namespace"``, by both ``"<namespace>.<key>"`` and local ``"<key>"``.
    Rejects duplicate logical identifiers within a single value document and
    validates supplied ``unit``/``precision`` metadata.
    """
    index: dict[str, list[ValueEntryRecord]] = {}
    errors: list[dict[str, Any]] = []
    for label, doc in value_docs:
        try:
            entries = crv.number_entries(doc)
        except ValueError as exc:
            errors.append(_finding("md-values-invalid", "error", f"{label}: {exc}", path=label))
            continue
        ns = doc.get("namespace") if isinstance(doc.get("namespace"), str) else None
        seen_ids_in_doc: set[str] = set()
        for entry_idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                errors.append(
                    _finding(
                        "md-values-invalid",
                        "error",
                        f"{label}: entry {entry_idx} is not an object",
                        path=label,
                    )
                )
                continue
            raw_id = entry.get("id")
            raw_key = entry.get("key")
            key_str = raw_id if isinstance(raw_id, str) and raw_id else (raw_key if isinstance(raw_key, str) and raw_key else None)
            if not key_str:
                errors.append(
                    _finding(
                        "md-values-invalid",
                        "error",
                        f"{label}: entry {entry_idx} is missing a non-empty string 'id'/'key'",
                        path=label,
                    )
                )
                continue
            full_id = f"{ns}.{key_str}" if (ns and raw_id is None and "." not in key_str) else key_str
            if full_id in seen_ids_in_doc or key_str in seen_ids_in_doc:
                errors.append(
                    _finding(
                        "md-values-invalid",
                        "error",
                        f"{label}: duplicate value identifier {key_str!r}",
                        target=key_str,
                        path=label,
                    )
                )
                continue
            seen_ids_in_doc.add(full_id)
            seen_ids_in_doc.add(key_str)

            if "value" not in entry:
                errors.append(
                    _finding(
                        "md-values-invalid",
                        "error",
                        f"{label}: entry {key_str!r} is missing required 'value' field",
                        target=key_str,
                        path=label,
                    )
                )
                continue

            if "unit" in entry:
                raw_unit = entry["unit"]
                if not isinstance(raw_unit, str) or raw_unit not in _UNIT_VALUES:
                    errors.append(
                        _finding(
                            "md-values-invalid",
                            "error",
                            f"{label}: entry {key_str!r} has invalid unit {raw_unit!r} (expected 'percent' or 'decimal')",
                            target=key_str,
                            path=label,
                        )
                    )
                    continue
                unit: str | None = raw_unit
            else:
                unit = None

            if "precision" in entry:
                raw_prec = entry["precision"]
                if (
                    isinstance(raw_prec, bool)
                    or not isinstance(raw_prec, int)
                    or not (0 <= raw_prec <= _MAX_PRECISION)
                ):
                    errors.append(
                        _finding(
                            "md-values-invalid",
                            "error",
                            f"{label}: entry {key_str!r} has invalid precision {raw_prec!r} (expected integer 0..{_MAX_PRECISION})",
                            target=key_str,
                            path=label,
                        )
                    )
                    continue
                prec: int | None = raw_prec
            else:
                prec = None

            rec = ValueEntryRecord(
                key=key_str,
                full_id=full_id,
                value=entry["value"],
                unit=unit,
                precision=prec,
                source_file=label,
                entry_index=entry_idx,
            )
            lookup_keys = {key_str, full_id}
            # Also allow local suffix of `ns.key` in manifests when unambiguous.
            if "." in full_id:
                lookup_keys.add(full_id.rsplit(".", 1)[-1])
            for lk in lookup_keys:
                index.setdefault(lk, []).append(rec)
    return index, errors


def _resolve_value_key(
    key: str,
    index: dict[str, list[ValueEntryRecord]],
) -> tuple[list[ValueEntryRecord] | None, str | None, int | None, str | None]:
    """Return ``(agreeing_records, effective_unit, effective_precision, err_code)``.

    Explicitly qualified keys (containing ``'.'``) narrow to exact ``full_id`` matches.
    Unqualified keys compare ALL matching definitions across loaded value files (so a
    stale bare-id manifest entry can never silently override a current namespaced fragment).
    When values strictly agree and one file (e.g. ``reports/.manifest.json``) adds framing
    metadata (``unit`` / ``precision``) omitted by ``outputs/numbers.json``, that metadata
    merges cleanly; conflicting non-null ``unit`` or ``precision`` values fail as
    ``md-ambiguous-key``.
    """
    recs = index.get(key)
    if not recs:
        return None, None, None, "md-unknown-key"
    if "." in key:
        exact = [r for r in recs if r.full_id == key]
        candidates = exact if exact else recs
    else:
        candidates = recs
    if len(candidates) == 1:
        r0 = candidates[0]
        return candidates, r0.unit, r0.precision, None
    first = candidates[0]
    if not all(type(r.value) is type(first.value) and r.value == first.value for r in candidates[1:]):
        return None, None, None, "md-ambiguous-key"
    units = {r.unit for r in candidates if r.unit is not None}
    precs = {r.precision for r in candidates if r.precision is not None}
    if len(units) > 1 or len(precs) > 1:
        return None, None, None, "md-ambiguous-key"
    eff_unit = next(iter(units)) if units else None
    eff_prec = next(iter(precs)) if precs else None
    return candidates, eff_unit, eff_prec, None


# ---------------------------------------------------------------------------
# Core Markdown checker & sync planner
# ---------------------------------------------------------------------------


def _strict_values_equal(a: Any, b: Any) -> bool:
    """Compare values strictly by runtime type (so ``True != 1`` even inside lists)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_strict_values_equal(x, y) for x, y in zip(a, b))
    return bool(a == b)


def _split_param_target(target: str) -> tuple[str | None, str]:
    """Split ``<rel/path.yaml>:<dotted.key>`` vs bare ``<dotted.key>``."""
    if ":" in target:
        file_part, key_part = target.split(":", 1)
        return file_part, key_part
    return None, target


def check_markdown_text(
    text: str,
    *,
    value_index: dict[str, list[ValueEntryRecord]],
    repo_root: Path,
    default_params_paths: list[str] | None = None,
    params_cache: dict[str, tuple[Any, str | None, str | None]] | None = None,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
    yaml_loader: Callable[[str], Any] | None = None,
    line_offset: int = 0,
    report_label: str = "<markdown>",
) -> tuple[list[dict[str, Any]], list[tuple[int, int, str]], dict[str, Any]]:
    """Verify all ``val:`` / ``spec:`` / ``param:`` spans in Markdown *text*.

    Returns ``(findings, planned_edits, summary)`` where ``planned_edits`` is a
    list of ``(body_start, body_end, replacement_text)`` character spans for
    ``--write`` synchronization (populated only for cleanly resolved mismatches).
    """
    spans, struct_findings = scan_markdown_spans(text, line_offset=line_offset)
    findings: list[dict[str, Any]] = list(struct_findings)
    planned_edits: list[tuple[int, int, str]] = []
    cache: dict[str, tuple[Any, str | None, str | None]] = params_cache if params_cache is not None else {}
    referenced_value_keys: set[str] = set()
    referenced_value_files: set[str] = set()
    referenced_value_entries: set[tuple[str, int]] = set()
    referenced_param_files: set[str] = set()
    referenced_param_hashes: dict[str, str] = {}

    def _load_param_file(rel: str) -> tuple[Any, str | None, str | None]:
        if rel in cache:
            return cache[rel]
        raw_text, sha, _ident, parts, err_kind, err_detail = read_contained_utf8(
            rel,
            repo_root,
            max_bytes=_MAX_PARAMS_BYTES,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        norm_key = "/".join(parts) if parts else rel
        if sha is not None:
            referenced_param_hashes[norm_key] = f"sha256:{sha}"
        if err_kind is not None or raw_text is None:
            code = "md-params-missing" if err_kind == "missing" else "md-params-invalid"
            res: tuple[Any, str | None, str | None] = (None, code, err_detail or err_kind)
            cache[rel] = res
            return res
        parsed, p_code, p_detail = load_params_text(raw_text, Path(rel).suffix, yaml_loader=yaml_loader)
        res = (parsed, p_code, p_detail)
        cache[rel] = res
        return res

    for span in spans:
        if span.kind in ("val", "spec"):
            recs, eff_unit, eff_prec, k_err = _resolve_value_key(span.target, value_index)
            if k_err == "md-ambiguous-key":
                findings.append(
                    _finding(
                        "md-ambiguous-key",
                        "error",
                        f"{report_label}:{span.line}: {span.kind}:{span.target} matches conflicting values across loaded value files; qualify with <namespace>.<key>",
                        line=span.line,
                        kind=span.kind,
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if k_err == "md-unknown-key" or not recs:
                findings.append(
                    _finding(
                        "md-unknown-key",
                        "error",
                        f"{report_label}:{span.line}: {span.kind}:{span.target} not found in registered value files",
                        line=span.line,
                        kind=span.kind,
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            rec = recs[0]
            for r in recs:
                referenced_value_keys.add(r.full_id)
                referenced_value_files.add(r.source_file)
                referenced_value_entries.add((r.source_file, r.entry_index))
            rendered, allow_comma, fmt_err = _format_scalar_for_md(
                rec.value,
                kind=span.kind,
                attrs=span.attrs,
                entry_unit=eff_unit if span.kind == "val" else None,
                entry_precision=eff_prec if span.kind == "val" else None,
            )
            if fmt_err is not None or rendered is None:
                findings.append(
                    _finding(
                        "md-invalid-value",
                        "error",
                        f"{report_label}:{span.line}: cannot format {span.kind}:{span.target}: {fmt_err}",
                        line=span.line,
                        kind=span.kind,
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if "\x00" in rendered or "<!--" in rendered or "-->" in rendered:
                findings.append(
                    _finding(
                        "md-invalid-value",
                        "error",
                        f"{report_label}:{span.line}: formatted value for {span.kind}:{span.target} contains NUL or HTML comment delimiter",
                        line=span.line,
                        kind=span.kind,
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if not _snapshot_matches(
                span.snapshot,
                rendered,
                allow_comma_int_alias=allow_comma,
                raw_value=rec.value,
            ):
                # Preserve comma grouping in `--write` if the old integer snapshot used commas.
                write_text = rendered
                if (
                    allow_comma
                    and not isinstance(rec.value, bool)
                    and isinstance(rec.value, int)
                    and re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", span.snapshot)
                ):
                    write_text = f"{rec.value:,}"
                findings.append(
                    _finding(
                        "md-snapshot-mismatch",
                        "error",
                        f"{report_label}:{span.line}: {span.kind}:{span.target} snapshot is "
                        f"{_safe_diag(span.snapshot)!r}, expected {_safe_diag(rendered)!r} "
                        f"(from {rec.source_file})",
                        line=span.line,
                        kind=span.kind,
                        target=span.target,
                        expected=rendered,
                        actual=span.snapshot,
                        path=report_label,
                    )
                )
                planned_edits.append((span.body_start, span.body_end, write_text))

        else:  # param
            explicit_file, dotted_key = _split_param_target(span.target)
            if not dotted_key:
                findings.append(
                    _finding(
                        "md-malformed-tag",
                        "error",
                        f"{report_label}:{span.line}: empty parameter key in param:{span.target}",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if explicit_file is not None:
                cand_files = [explicit_file]
            else:
                cand_files = list(default_params_paths or [])
                if not cand_files:
                    findings.append(
                        _finding(
                            "md-params-missing",
                            "error",
                            f"{report_label}:{span.line}: param:{span.target} requires a params file (pass --params or qualify as <path>:<key>)",
                            line=span.line,
                            kind="param",
                            target=span.target,
                            path=report_label,
                        )
                    )
                    continue

            resolved_val: Any = _MISSING
            resolved_from: str | None = None
            ambiguous = False
            first_load_err: tuple[str, str, str] | None = None  # (code, detail, file)

            for pf in cand_files:
                tree, p_code, p_detail = _load_param_file(pf)
                if p_code is not None:
                    if explicit_file is not None or p_code != "md-params-missing":
                        first_load_err = (p_code, p_detail or p_code, pf)
                        break
                    if first_load_err is None:
                        first_load_err = (p_code, p_detail or p_code, pf)
                    continue
                referenced_param_files.add(pf)
                val = lookup_param_path(tree, dotted_key)
                if val is not _MISSING:
                    if resolved_val is _MISSING:
                        resolved_val = val
                        resolved_from = pf
                    elif not _strict_values_equal(resolved_val, val):
                        ambiguous = True
                        break

            if first_load_err is not None and (
                resolved_val is _MISSING or first_load_err[0] != "md-params-missing"
            ):
                err_code, err_detail, err_file = first_load_err
                sev = "warning" if err_code == "md-yaml-unavailable" else "error"
                findings.append(
                    _finding(
                        err_code,
                        sev,
                        f"{report_label}:{span.line}: param:{span.target} ({err_file}): {err_detail}",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        path=err_file,
                    )
                )
                continue
            if ambiguous:
                findings.append(
                    _finding(
                        "md-ambiguous-key",
                        "error",
                        f"{report_label}:{span.line}: param:{span.target} matches conflicting values across params files; qualify as <path>:<key>",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if resolved_val is _MISSING:
                findings.append(
                    _finding(
                        "md-unknown-key",
                        "error",
                        f"{report_label}:{span.line}: param:{span.target} not found in {cand_files}",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        path=report_label,
                    )
                )
                continue

            rendered, allow_comma, fmt_err = _format_scalar_for_md(
                resolved_val,
                kind="param",
                attrs=span.attrs,
            )
            if fmt_err is not None or rendered is None:
                findings.append(
                    _finding(
                        "md-invalid-value",
                        "error",
                        f"{report_label}:{span.line}: cannot format param:{span.target}: {fmt_err}",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if "\x00" in rendered or "<!--" in rendered or "-->" in rendered:
                findings.append(
                    _finding(
                        "md-invalid-value",
                        "error",
                        f"{report_label}:{span.line}: formatted value for param:{span.target} contains NUL or HTML comment delimiter",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        path=report_label,
                    )
                )
                continue
            if not _snapshot_matches(
                span.snapshot,
                rendered,
                allow_comma_int_alias=allow_comma,
                raw_value=resolved_val,
            ):
                write_text = rendered
                if (
                    allow_comma
                    and not isinstance(resolved_val, bool)
                    and isinstance(resolved_val, int)
                    and re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", span.snapshot)
                ):
                    write_text = f"{resolved_val:,}"
                findings.append(
                    _finding(
                        "md-snapshot-mismatch",
                        "error",
                        f"{report_label}:{span.line}: param:{span.target} snapshot is "
                        f"{_safe_diag(span.snapshot)!r}, expected {_safe_diag(rendered)!r} "
                        f"(from {resolved_from})",
                        line=span.line,
                        kind="param",
                        target=span.target,
                        expected=rendered,
                        actual=span.snapshot,
                        path=report_label,
                    )
                )
                planned_edits.append((span.body_start, span.body_end, write_text))

    summary = {
        "checked_spans": len(spans),
        "referenced_value_keys": sorted(referenced_value_keys),
        "referenced_value_files": sorted(referenced_value_files),
        "referenced_value_entries": [[f, idx] for f, idx in sorted(referenced_value_entries)],
        "referenced_param_files": sorted(referenced_param_files),
        "referenced_param_hashes": dict(sorted(referenced_param_hashes.items())),
        "mismatches": len(planned_edits),
    }
    return findings, planned_edits, summary


def apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping ``(start, end, replacement)`` edits back-to-front."""
    out = text
    for start, end, repl in sorted(edits, key=lambda e: e[0], reverse=True):
        out = out[:start] + repl + out[end:]
    return out


# ---------------------------------------------------------------------------
# Default discovery helpers & CLI
# ---------------------------------------------------------------------------


def _probe_discovery_candidates(
    candidates: list[str],
    repo_root: Path,
    *,
    unsafe_code: str,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Probe auto-discovery candidates safely, distinguishing absent vs unsafe (symlink/FIFO/etc.)."""
    root_orig = crv._root_for_traversal(repo_root)
    existing: list[str] = []
    unsafe_findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in candidates:
        if rel in seen:
            continue
        seen.add(rel)
        _, rel_parts, err = _validate_contained_rel(rel, repo_root)
        if err is not None or rel_parts is None:
            continue
        state = crv._probe_contained_state(
            root_orig, rel_parts, rel, expected_root_dev_ino=root_dev_ino
        )
        if snapshot_registry is not None:
            if not snapshot_registry.record_probe(
                rel_key=rel, parts=rel_parts, state=state, root_dev_ino=root_dev_ino
            ):
                unsafe_findings.append(
                    _finding(
                        "md-source-changed",
                        "error",
                        f"{rel}: candidate file changed during verification",
                        path=rel,
                    )
                )
                continue
        kind = state[0]
        if kind == "regular":
            existing.append(rel)
        elif kind == "absent":
            continue
        else:
            unsafe_findings.append(
                _finding(
                    unsafe_code,
                    "error",
                    f"{rel}: auto-discovered candidate is unsafe or unreadable ({kind}); refusing to fall back silently",
                    path=rel,
                )
            )
    return existing, unsafe_findings


def discover_default_value_files_checked(
    report_rel: str,
    repo_root: Path,
    *,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Find standard ``outputs/numbers.json`` / ``reports/.manifest.json`` siblings, flagging unsafe files."""
    parts = Path(report_rel).parts
    candidates: list[str] = []
    if len(parts) >= 2 and parts[0] == "analysis":
        base = f"analysis/{parts[1]}"
        candidates.extend([f"{base}/outputs/numbers.json", f"{base}/reports/.manifest.json"])
    else:
        parent = Path(report_rel).parent
        if parent.name == "reports":
            base = parent.parent.as_posix()
            if base and base != ".":
                candidates.extend([f"{base}/outputs/numbers.json", f"{base}/reports/.manifest.json"])
            else:
                candidates.extend(["outputs/numbers.json", "reports/.manifest.json"])
        else:
            base = parent.as_posix()
            if base and base != ".":
                candidates.extend([f"{base}/outputs/numbers.json", f"{base}/reports/.manifest.json"])
            candidates.extend(["outputs/numbers.json", "reports/.manifest.json"])
    return _probe_discovery_candidates(
        candidates,
        repo_root,
        unsafe_code="md-values-invalid",
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )


def discover_default_value_files(report_rel: str, repo_root: Path) -> list[str]:
    """Find standard ``outputs/numbers.json`` / ``reports/.manifest.json`` siblings for *report_rel*."""
    existing, _unsafe = discover_default_value_files_checked(report_rel, repo_root)
    return existing


def discover_default_params_files_checked(
    report_rel: str,
    repo_root: Path,
    *,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Find analysis-local and/or repo-root ``params.yaml``, flagging unsafe candidates."""
    parts = Path(report_rel).parts
    candidates: list[str] = []
    if len(parts) >= 2 and parts[0] == "analysis":
        candidates.append(f"analysis/{parts[1]}/params.yaml")
    else:
        parent = Path(report_rel).parent
        if parent.name == "reports" and parent.parent.as_posix() not in ("", "."):
            candidates.append(f"{parent.parent.as_posix()}/params.yaml")
        elif parent.as_posix() not in ("", "."):
            candidates.append(f"{parent.as_posix()}/params.yaml")
    candidates.append("params.yaml")
    return _probe_discovery_candidates(
        candidates,
        repo_root,
        unsafe_code="md-params-invalid",
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )


def discover_default_params_files(report_rel: str, repo_root: Path) -> list[str]:
    """Find analysis-local ``params.yaml`` and/or repo-root ``params.yaml``."""
    existing, _unsafe = discover_default_params_files_checked(report_rel, repo_root)
    return existing


def _rel_from_arg(path_arg: Path, repo_root: Path) -> str | None:
    """Convert CLI path argument to a repo-relative POSIX string without resolving symlinks inside root.

    Refuses ``..`` traversal across symlinked directory components so arguments like
    ``outputs/../sym.md`` preserve ``sym.md`` for strict ``O_NOFOLLOW`` containment checking
    instead of resolving the leaf symlink early.
    """
    root_orig = crv._root_for_traversal(repo_root)
    raw = Path(os.fspath(path_arg))
    if raw.is_absolute():
        raw_abs = raw
    else:
        raw_abs = Path(os.path.join(os.getcwd(), raw))

    # Collapse '.' and '..' step-by-step WITHOUT resolving symlinks on final or surviving components;
    # refuse collapsing '..' across a symlinked directory.
    stack: list[str] = []
    anchor = raw_abs.anchor
    for part in raw_abs.parts[1:] if anchor else raw_abs.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                return None
            cur_dir = Path(anchor).joinpath(*stack) if anchor else Path(*stack)
            try:
                lst = os.lstat(cur_dir)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                return None
            stack.pop()
            continue
        stack.append(part)
    abs_p = Path(anchor).joinpath(*stack) if anchor else Path(*stack)

    try:
        root_st = os.stat(root_orig)
        root_di = (root_st.st_dev, root_st.st_ino)
    except OSError:
        return None
    for anc in reversed(abs_p.parents):
        try:
            st = os.stat(anc)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) == root_di:
            try:
                rel = abs_p.relative_to(anc)
                if rel.parts:
                    return rel.as_posix()
            except ValueError:
                continue
            break
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_md_report",
        description="Verify or sync <!-- val:/spec:/param: --> snapshots in a Markdown report.",
    )
    parser.add_argument("report", type=Path, help="path to the Markdown report file")
    parser.add_argument(
        "--values",
        action="append",
        type=Path,
        default=[],
        metavar="FILE",
        help="registered value file (outputs/numbers.json or .manifest.json); repeatable (default: auto-discover)",
    )
    parser.add_argument(
        "--params",
        action="append",
        type=Path,
        default=[],
        metavar="FILE",
        help="params file (params.yaml or .json); repeatable (default: auto-discover)",
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="override repository root")
    parser.add_argument(
        "--check-sources",
        action="store_true",
        help="also verify source file hashes and structured locators in loaded value files via check_report_values",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="update mismatched snapshots in place atomically (refuses to write on structural/missing-key/source errors or warnings)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="emit machine-readable JSON output")
    args = parser.parse_args(argv)

    repo_root = crv.resolve_repo_root(args.report.parent, args.repo_root)
    try:
        rst = os.stat(repo_root)
        root_dev_ino: tuple[int, int] | None = (rst.st_dev, rst.st_ino)
    except OSError as exc:
        print(f"check_md_report: cannot stat repo root {repo_root}: {exc}", file=sys.stderr)
        return 2

    report_rel = _rel_from_arg(args.report, repo_root)
    if report_rel is None:
        print(f"check_md_report: report {args.report} is outside repository root {repo_root}", file=sys.stderr)
        return 2

    registry = crv.SnapshotRegistry()
    report_text, _rep_sha, _rep_ident, _rep_parts, rep_err_kind, rep_err_detail = read_contained_utf8(
        report_rel,
        repo_root,
        max_bytes=_MAX_MD_BYTES,
        snapshot_registry=registry,
        root_dev_ino=root_dev_ino,
    )
    if rep_err_kind is not None or report_text is None:
        print(f"check_md_report: cannot read {report_rel}: {rep_err_detail or rep_err_kind}", file=sys.stderr)
        return 2

    # Pre-scan markers so auto-discovery only flags unsafe sibling files relevant to markers present.
    orig_spans, _orig_struct = scan_markdown_spans(report_text)
    needs_values = any(s.kind in ("val", "spec") for s in orig_spans)
    needs_params = any(s.kind == "param" for s in orig_spans)

    all_findings: list[dict[str, Any]] = []
    value_rels: list[str] = []
    if args.values:
        for vp in args.values:
            vrel = _rel_from_arg(vp, repo_root)
            if vrel is None:
                print(f"check_md_report: values file {vp} is outside repository root {repo_root}", file=sys.stderr)
                return 2
            value_rels.append(vrel)
    else:
        value_rels, unsafe_v = discover_default_value_files_checked(
            report_rel, repo_root, snapshot_registry=registry, root_dev_ino=root_dev_ino
        )
        if needs_values or args.check_sources:
            all_findings.extend(unsafe_v)

    value_docs: list[tuple[str, dict[str, Any]]] = []
    for vrel in value_rels:
        vtext, _vsha, _vident, _vparts, verr_kind, verr_detail = read_contained_utf8(
            vrel,
            repo_root,
            max_bytes=_MAX_MD_BYTES,
            snapshot_registry=registry,
            root_dev_ino=root_dev_ino,
        )
        if verr_kind is not None or vtext is None:
            print(f"check_md_report: cannot read values file {vrel}: {verr_detail or verr_kind}", file=sys.stderr)
            return 2
        try:
            doc = crv.load_json_strict_keys(vtext)
            if not isinstance(doc, dict):
                raise ValueError("root must be a JSON object")
            crv.number_entries(doc)
        except ValueError as exc:
            print(f"check_md_report: invalid values file {vrel}: {exc}", file=sys.stderr)
            return 2
        value_docs.append((vrel, doc))
        if args.check_sources:
            src_findings = crv.check_numbers(
                crv.number_entries(doc), repo_root, explain=False, snapshot_registry=registry
            )
            for sf in src_findings:
                sev = sf.get("severity")
                if sev in ("error", "warning"):
                    all_findings.append(
                        _finding(
                            f"source-{sf['code']}",
                            sev,
                            f"{vrel}: [{sf['code']}] {sf.get('message', '')}",
                            path=sf.get("path") or vrel,
                        )
                    )

    params_cache: dict[str, tuple[Any, str | None, str | None]] = {}
    if args.params:
        param_rels: list[str] = []
        for pp in args.params:
            prel = _rel_from_arg(pp, repo_root)
            if prel is None:
                print(f"check_md_report: params file {pp} is outside repository root {repo_root}", file=sys.stderr)
                return 2
            ptext, _psha, _pident, _pparts, perr_kind, perr_detail = read_contained_utf8(
                prel,
                repo_root,
                max_bytes=_MAX_PARAMS_BYTES,
                snapshot_registry=registry,
                root_dev_ino=root_dev_ino,
            )
            if perr_kind is not None or ptext is None:
                print(f"check_md_report: cannot read params file {prel}: {perr_detail or perr_kind}", file=sys.stderr)
                return 2
            parsed_p, p_code, p_detail = load_params_text(ptext, Path(prel).suffix)
            if p_code == "md-params-invalid":
                print(f"check_md_report: invalid params file {prel}: {p_detail}", file=sys.stderr)
                return 2
            if p_code == "md-yaml-unavailable":
                all_findings.append(
                    _finding(
                        p_code,
                        "warning",
                        f"{prel}: {p_detail}",
                        path=prel,
                    )
                )
            params_cache[prel] = (parsed_p, p_code, p_detail)
            param_rels.append(prel)
    else:
        param_rels, unsafe_p = discover_default_params_files_checked(
            report_rel, repo_root, snapshot_registry=registry, root_dev_ino=root_dev_ino
        )
        if needs_params:
            all_findings.extend(unsafe_p)

    value_index, idx_errors = build_value_index(value_docs)
    all_findings.extend(idx_errors)
    md_findings, planned_edits, summary = check_markdown_text(
        report_text,
        value_index=value_index,
        repo_root=repo_root,
        default_params_paths=param_rels,
        params_cache=params_cache,
        snapshot_registry=registry,
        root_dev_ino=root_dev_ino,
        report_label=report_rel,
    )
    all_findings.extend(md_findings)

    for changed in registry.changed_observed_paths(repo_root):
        all_findings.append(
            _finding(
                "md-source-changed",
                "error",
                f"{changed}: file changed while Markdown check was in progress",
                path=changed,
            )
        )

    non_mismatch_issues = [f for f in all_findings if f["code"] != "md-snapshot-mismatch"]
    wrote = False
    if args.write:
        if non_mismatch_issues:
            # Refuse to rewrite when structural, unknown-key, source, or YAML errors/warnings exist.
            pass
        elif planned_edits:
            new_text = apply_edits(report_text, planned_edits)
            if new_text != report_text:
                # Rescan & re-verify proposed output in memory before touching disk so a
                # replacement containing backticks, fences, etc. can never corrupt the report.
                new_spans, new_struct = scan_markdown_spans(new_text)
                orig_sig = [(s.kind, s.target, s.attrs) for s in orig_spans]
                new_sig = [(s.kind, s.target, s.attrs) for s in new_spans]
                post_findings, post_edits, _post_summary = check_markdown_text(
                    new_text,
                    value_index=value_index,
                    repo_root=repo_root,
                    default_params_paths=param_rels,
                    params_cache=params_cache,
                    snapshot_registry=registry,
                    root_dev_ino=root_dev_ino,
                    report_label=report_rel,
                )
                if new_struct or post_findings or post_edits or new_sig != orig_sig:
                    all_findings.append(
                        _finding(
                            "md-unsafe-write",
                            "error",
                            (
                                f"{report_rel}: proposed --write update would alter Markdown marker "
                                "structure or fail re-verification (consider wrap=code for values "
                                "containing backticks); refusing to overwrite"
                            ),
                            path=report_rel,
                        )
                    )
                else:
                    lock_root = Path(os.path.realpath(repo_root))
                    target_path = lock_root / report_rel
                    try:
                        with mycelium_locks.durable_path_lock(target_path, root=lock_root):
                            # Re-verify snapshot under lock so concurrent edits are never overwritten.
                            if registry.changed_observed_paths(repo_root):
                                all_findings.append(
                                    _finding(
                                        "md-source-changed",
                                        "error",
                                        f"{report_rel}: report or backing source changed before write; refusing to overwrite",
                                        path=report_rel,
                                    )
                                )
                            else:
                                mycelium_locks.atomic_write_text(target_path, new_text, root=lock_root)
                                wrote = True
                    except (mycelium_locks.LockError, OSError) as exc:
                        print(f"check_md_report: cannot write {report_rel}: {exc}", file=sys.stderr)
                        return 2
            if wrote:
                all_findings = [f for f in all_findings if f["code"] != "md-snapshot-mismatch"]

    has_err = any(f["severity"] in ("error", "warning") for f in all_findings)
    if args.as_json:
        print(
            json.dumps(
                {
                    "report": report_rel,
                    "wrote": wrote,
                    "summary": summary,
                    "findings": all_findings,
                },
                indent=2,
            )
        )
    else:
        for f in all_findings:
            print(f"{report_rel}: [{f['code']}] {f['severity']}: {f['message']}")
        if wrote:
            print(f"{report_rel}: updated {len(planned_edits)} snapshot(s) ({summary['checked_spans']} span(s) checked)")
        elif not all_findings:
            print(f"{report_rel}: {summary['checked_spans']} span(s), 0 error(s), 0 warning(s)")
    return 1 if has_err else 0


if __name__ == "__main__":
    sys.exit(main())
