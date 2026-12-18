#!/usr/bin/env python3
"""Read-only mechanical provenance and report-value verifier for Mycelium claim ledgers.

Verifies claim table provenance and registered report values directly on top of
Mycelium's existing ``lineage_index.py``, ``.living/log/data-lineage/*.json``,
``.living/log/declared-steps/``, and ``check_report_values.py``.

Design invariant (three strictly separated verdicts):
  - ``verified``: positive mechanical proof exists (sole isolated observed write
    by a single declared transitive script whose execution-bound ``script_sha256``
    matches disk, OR a Snakemake/DVC ``declared-tool-verified`` output matching
    disk with live-verified inputs/params and not superseded; AND all linked
    report values pass ``check_report_values``).
  - ``unverified``: record is incomplete or lossy (no observation store,
    no recorded write, coverage gaps, overlapping/background calls,
    compound/unisolated shell calls, inferred-only write, unattributed Bash write
    such as an inline shell variable, legacy/stop-backfilled/sanitized
    ``script_sha256``, ``declared-at-export`` not tool-verified, unverifiable
    declared inputs/params, or ``unchecked-value`` warning). Incomplete evidence
    is NEVER classified as a ``contradiction``.
  - ``contradiction``: positive mechanical proof of staleness, tampering, or
    mismatch (missing/unsafe/unreadable table, ``changed-outside-record`` under
    a complete record, sole isolated write from an undeclared script or a
    drifted ``script_sha256`` or a direct file-edit tool, drifted declared
    workflow output/input/parameter, ``check_report_values`` error finding, or
    missing/unsafe/invalid explicit ``value_file``).

Pure Python 3.10+ stdlib only (with optional YAML parser delegated to
``export_declared_steps._yaml_loader`` for live DVC parameter checks);
100% read-only (never creates, reads, or updates ``.mycelium/lineage/`` cache
files or ``.mycelium/io/hash-cache.marshal``).
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import posixpath
import re
import shlex
import stat
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import check_md_report as cmr  # noqa: E402
import check_report_values as crv  # noqa: E402
import claim_access_binding as cab  # noqa: E402
import claim_declared_dag  # noqa: E402
import dataset_source_check as dsc  # noqa: E402
import export_declared_steps as eds  # noqa: E402
import io_observer  # noqa: E402
import lineage_index as li  # noqa: E402
import shell_ast  # noqa: E402

PROVENANCE_MODES = ("advisory", "no-contradictions", "strict")

_SHA256_CHARS = frozenset("0123456789abcdef")

_EXECUTION_BOUND_SCRIPT_ORIGINS = frozenset({
    "pre-run-proven",
})

_ISOLATION_SHELL_BINARIES = frozenset({
    "sh",
    "bash",
    "zsh",
    "dash",
    "ksh",
    "fish",
})

# Direct file-edit tools across Claude Code, Codex, Antigravity IDE, and Antigravity App.
_DIRECT_EDIT_TOOLS = frozenset({
    "edit",
    "write",
    "multiedit",
    "notebookedit",
    "apply_patch",
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
})

_DECLARED_OUTPUT_DRIFT_STATUSES = frozenset({
    "changed-since-run",
    "missing",
    "unreadable",
    "params-changed",
})

_DECLARED_INPUT_DRIFT_STATUSES = frozenset({
    "changed-since-run",
    "params-changed",
})

_DECLARED_INPUT_NON_HASH_STATUSES = frozenset({
    "directory",
    "missing",
    "unreadable",
    "linked",
    "unresolved",
    "external",
    "outside-repository",
})

_DECLARED_STEP_BLOCKING_WARNINGS = frozenset({
    "wdir-unresolved",
    "wdir-outside-repository",
})

_REDACT_PLACEHOLDERS = ("<v>", "<redacted>", "<comment>")

_STATUS_DISPLAY_ORDER = {
    "contradiction": 0,
    "unverified": 1,
    "verified": 2,
    "not_applicable": 3,
}

_STATUS_TAG = {
    "verified": "verified",
    "unverified": "unverified",
    "contradiction": "contradiction",
    "not_applicable": "n/a",
}


# ---------------------------------------------------------------------------
# Path normalization, containment, and safe read-only file/dir I/O
# ---------------------------------------------------------------------------


def _normalize_repo_rel_posix(raw: Any) -> str | None:
    """Normalize a repo-relative POSIX path, or return None if invalid/escaping."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "\x00" in s or "<v>" in s or "://" in s:
        return None
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return None
    norm = s.replace("\\", "/")
    if norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _normalize_sha256(raw: Any) -> str | None:
    """Normalize a bare 64-hex or ``sha256:<64-hex>`` digest to lowercase 64-hex."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower()
    if s.startswith("sha256:"):
        s = s[len("sha256:"):]
    if len(s) != 64 or not (set(s) <= _SHA256_CHARS):
        return None
    return s


def _lexical_under(path: str, base: str) -> str | None:
    if path == base:
        return None
    prefix = base.rstrip(os.sep) + os.sep
    if not path.startswith(prefix):
        return None
    return os.path.relpath(path, base)


def _frame_lineage_path(
    raw: Any,
    rel: Any,
    manifest_root: str | None,
    repo_root: Path,
) -> str | None:
    """Convert a lineage path into a normalized repo-relative POSIX path, or None."""
    if isinstance(rel, str) and rel:
        norm = _normalize_repo_rel_posix(rel)
        if norm:
            return norm
    if not isinstance(raw, str) or not raw or "<v>" in raw or "://" in raw or "\x00" in raw:
        return None
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if not os.path.isabs(raw):
        return _normalize_repo_rel_posix(raw)
    if ".." in Path(raw).parts:
        return None
    lexical = os.path.normpath(raw)
    root_str = str(repo_root)
    for base in (manifest_root, root_str):
        if not isinstance(base, str) or not base or "\x00" in base:
            continue
        for candidate in (os.path.normpath(base), os.path.realpath(base)):
            rel_str = _lexical_under(lexical, candidate)
            if rel_str:
                norm = _normalize_repo_rel_posix(rel_str)
                if norm:
                    return norm
        # Handle OS-level aliases above the repo root (e.g., macOS /var -> /private/var)
        # without resolving symlinks inside the repository.
        try:
            base_real = os.path.realpath(base)
        except OSError:
            continue
        ancestors: list[str] = []
        ancestor = lexical
        while True:
            parent = os.path.dirname(ancestor)
            if parent == ancestor:
                break
            ancestors.append(parent)
            ancestor = parent
        for ancestor in reversed(ancestors):
            try:
                if os.path.realpath(ancestor) == base_real:
                    rel_str = os.path.relpath(lexical, ancestor)
                    norm = _normalize_repo_rel_posix(rel_str)
                    if norm:
                        return norm
                    break
            except OSError:
                continue
    return None


def _path_has_symlink_component(root: Path, rel: str) -> bool:
    """Return True if any component of ``rel`` under ``root`` is a symlink."""
    cur = Path(os.path.abspath(root))
    for part in rel.split("/"):
        if not part:
            continue
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _safe_repo_path(root: Path, base: str, raw: str) -> tuple[str | None, str | None]:
    """Resolve ``raw`` relative to ``base`` inside ``root`` without traversing symlinks."""
    if not isinstance(raw, str) or not raw or "\x00" in raw or "://" in raw:
        return None, "external"
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError:
        return None, "external"
    joined = posixpath.join(base.replace(os.sep, "/"), raw.replace(os.sep, "/"))
    if posixpath.isabs(joined):
        root_abs = Path(os.path.abspath(root)).as_posix()
        root_real = Path(os.path.realpath(root)).as_posix()
        for prefix in dict.fromkeys((root_abs, root_real)):
            p_norm = prefix.rstrip("/") + "/"
            if joined.startswith(p_norm):
                joined = joined[len(p_norm):]
                break
        else:
            return None, "outside-repository"
    parts: list[str] = []
    for segment in joined.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                return None, "outside-repository"
            if _path_has_symlink_component(root, "/".join(parts)):
                return None, "linked"
            parts.pop()
        else:
            parts.append(segment)
    if not parts:
        return None, "outside-repository"
    rel = "/".join(parts)
    if _path_has_symlink_component(root, rel):
        return None, "linked"
    return rel, None


def _validate_contained_rel_parts(
    raw_path: Any,
    repo_root: Path,
) -> tuple[Path | None, tuple[str, ...] | None, str | None, str | None]:
    """Validate lexical containment of ``raw_path`` inside ``repo_root``.

    Returns ``(root_abs, rel_parts, error_kind, detail)``.
    """
    if not isinstance(raw_path, str):
        return None, None, "unsafe", "path must be a string"
    if "\x00" in raw_path:
        return None, None, "unsafe", "path contains NUL byte"
    try:
        raw_path.encode("utf-8")
    except UnicodeEncodeError:
        return None, None, "unsafe", "path is not valid UTF-8"
    s = raw_path.strip()
    if not s:
        return None, None, "unsafe", "empty path"
    if "://" in s:
        return None, None, "unsafe", f"path must be repo-relative, not URL: {raw_path!r}"
    p = Path(s)
    if p.is_absolute() or s.startswith(("/", "\\")):
        return None, None, "unsafe", f"path must be repo-relative, not absolute: {raw_path!r}"
    if ".." in p.parts:
        return None, None, "unsafe", f"path must not contain '..': {raw_path!r}"
    root_abs = crv._root_for_traversal(repo_root)
    rel_parts = tuple(part for part in p.parts if part and part != ".")
    if not rel_parts:
        return None, None, "unsafe", f"path refers to repository root: {raw_path!r}"
    return root_abs, rel_parts, None, None


def _is_symlink_open_error(exc: OSError) -> bool:
    return exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1))


def _open_contained_regular_fd(
    raw_path: Any,
    repo_root: Path,
) -> tuple[int | None, int | None, str | None, os.stat_result | None, str | None, str | None]:
    """Atomically open a contained regular file via pinned ``dir_fd`` with ``O_NOFOLLOW | O_NONBLOCK``.

    Returns ``(fd, parent_fd, leaf, fstat_result, error_kind, detail)`` where
    ``error_kind`` is ``None``, ``"unsafe"``, ``"missing"``, or ``"unreadable"``.
    Caller owns both ``fd`` and ``parent_fd`` when ``error_kind is None`` and must close both.
    Zero ``lstat`` calls precede ``os.open``, eliminating ``lstat``->``open`` TOCTOU and FIFO blocks.
    """
    root_abs, rel_parts, err_kind, err_detail = _validate_contained_rel_parts(raw_path, repo_root)
    if err_kind is not None or root_abs is None or rel_parts is None:
        return None, None, None, None, err_kind, err_detail

    parent_parts = rel_parts[:-1]
    leaf = rel_parts[-1]
    parent_fd, parent_dir, dir_err = _open_dir_chain_nofollow(root_abs, parent_parts)
    if dir_err is not None or parent_fd is None or parent_dir is None:
        if dir_err == "missing":
            return None, None, None, None, "missing", f"parent directory missing for {raw_path!r}"
        if dir_err == "linked":
            return (
                None,
                None,
                None,
                None,
                "unsafe",
                f"path traverses symlink directory: {raw_path!r}",
            )
        if dir_err == "irregular":
            return (
                None,
                None,
                None,
                None,
                "unsafe",
                f"path traverses non-directory: {raw_path!r}",
            )
        return None, None, None, None, "unreadable", f"cannot open ancestor ({dir_err}): {raw_path!r}"

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    use_dir_fd = os.open in os.supports_dir_fd
    try:
        try:
            fd = os.open(leaf, flags, dir_fd=parent_fd) if use_dir_fd else os.open(parent_dir / leaf, flags)
        except FileNotFoundError:
            os.close(parent_fd)
            return None, None, None, None, "missing", f"file does not exist on disk: {raw_path!r}"
        except OSError as exc:
            os.close(parent_fd)
            if _is_symlink_open_error(exc):
                return None, None, None, None, "unsafe", f"path is a symlink: {raw_path!r}"
            return None, None, None, None, "unreadable", f"cannot open {raw_path!r}: {exc.strerror or exc}"
        try:
            st = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            os.close(parent_fd)
            return None, None, None, None, "unreadable", f"cannot fstat {raw_path!r}: {exc.strerror or exc}"
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            os.close(parent_fd)
            return None, None, None, None, "unsafe", f"path is not a regular file: {raw_path!r}"
        return fd, parent_fd, leaf, st, None, None
    except BaseException:
        try:
            os.close(parent_fd)
        except OSError:
            pass
        raise


def _inspect_contained_regular_file(
    raw_path: Any,
    repo_root: Path,
) -> tuple[Path | None, str | None, str | None]:
    """Validate ``raw_path`` as an existing contained non-symlink regular file without pre-``lstat``."""
    fd, parent_fd, _leaf, _st, err_kind, err_detail = _open_contained_regular_fd(raw_path, repo_root)
    if err_kind is not None or fd is None or parent_fd is None:
        return None, err_kind, err_detail
    os.close(fd)
    os.close(parent_fd)
    root_abs, rel_parts, _, _ = _validate_contained_rel_parts(raw_path, repo_root)
    assert root_abs is not None and rel_parts is not None
    return root_abs.joinpath(*rel_parts), None, None


def _identity_tuple(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _identity_dict(st: os.stat_result) -> dict[str, int]:
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
    }


def _stat_leaf_nofollow(parent_fd: int, leaf: str, fallback_path: Path | None) -> os.stat_result:
    if os.stat in os.supports_dir_fd:
        return os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    assert fallback_path is not None
    return os.lstat(fallback_path)


def _read_contained_regular_bytes(
    raw_path: Any,
    repo_root: Path,
) -> tuple[bytes | None, dict[str, int] | None, str | None, str | None]:
    """Atomically read bytes of a contained regular file (pinned ``dir_fd``, ``O_NOFOLLOW | O_NONBLOCK``)."""
    fd, parent_fd, leaf, before, err_kind, err_detail = _open_contained_regular_fd(raw_path, repo_root)
    if err_kind is not None or fd is None or parent_fd is None or leaf is None or before is None:
        return None, None, err_kind, err_detail
    root_abs, rel_parts, _, _ = _validate_contained_rel_parts(raw_path, repo_root)
    fallback = root_abs.joinpath(*rel_parts) if (root_abs and rel_parts) else None
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
        try:
            on_path = _stat_leaf_nofollow(parent_fd, leaf, fallback)
        except OSError:
            return None, None, "unreadable", "changed while read"
        if (
            _identity_tuple(before) != _identity_tuple(after)
            or _identity_tuple(before) != _identity_tuple(on_path)
        ):
            return None, None, "unreadable", "changed while read"
        return b"".join(chunks), _identity_dict(before), None, None
    except OSError as exc:
        return None, None, "unreadable", f"cannot read: {exc.strerror or exc}"
    finally:
        os.close(fd)
        os.close(parent_fd)


def _stable_sha256_regular(path: Path) -> tuple[str | None, dict[str, int] | None, str | None]:
    """Perform one safe, no-follow, nonblocking, identity-stable SHA-256 read without pre-``lstat``."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as exc:
        if _is_symlink_open_error(exc):
            return None, None, "not a regular file"
        return None, None, f"cannot open: {exc.strerror or exc}"
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            return None, None, "not a regular file"
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk)
        after = os.fstat(fd)
        try:
            on_path = os.lstat(path)
        except OSError:
            return None, None, "changed while read"
        if (
            _identity_tuple(before) != _identity_tuple(after)
            or _identity_tuple(before) != _identity_tuple(on_path)
        ):
            return None, None, "changed while read"
        return h.hexdigest(), _identity_dict(before), None
    except OSError as exc:
        return None, None, f"cannot read: {exc.strerror or exc}"
    finally:
        os.close(fd)


class _FileHashCache:
    """Stable read-only hash cache for regular files (pinned ``dir_fd``, ``O_NOFOLLOW | O_NONBLOCK``)."""

    def __init__(self, *, snapshot_registry: Any | None = None) -> None:
        self._digests: dict[
            tuple[str, str, tuple[int, int, int, int, int]], tuple[str, dict[str, int]]
        ] = {}
        self._snapshot_registry = snapshot_registry

    def digest_with_identity_contained(
        self,
        raw_path: Any,
        repo_root: Path,
        *,
        algo: str = "sha256",
    ) -> tuple[str | None, dict[str, int] | None, str | None, str | None]:
        """Atomically validate containment and compute identity-stable ``algo`` digest."""
        if algo not in ("sha256", "md5"):
            return None, None, "unreadable", f"unsupported hash algorithm: {algo!r}"
        fd, parent_fd, leaf, before, err_kind, err_detail = _open_contained_regular_fd(
            raw_path, repo_root
        )
        if err_kind is not None or fd is None or parent_fd is None or leaf is None or before is None:
            return None, None, err_kind, err_detail
        root_abs, rel_parts, _, _ = _validate_contained_rel_parts(raw_path, repo_root)
        assert root_abs is not None and rel_parts is not None
        rel_key = "/".join(rel_parts)
        cache_scope = os.path.realpath(root_abs) + "/" + rel_key
        fallback = root_abs.joinpath(*rel_parts)
        ident = _identity_tuple(before)
        try:
            cached = self._digests.get((cache_scope, algo, ident))
            if cached is not None:
                try:
                    on_path = _stat_leaf_nofollow(parent_fd, leaf, fallback)
                except OSError:
                    on_path = None
                if on_path is not None and _identity_tuple(on_path) == ident:
                    if self._snapshot_registry is not None:
                        if algo == "sha256":
                            if not self._snapshot_registry.record_or_check(
                                rel_key=rel_key, ident=ident, digest=cached[0], parts=rel_parts
                            ):
                                return None, None, "unreadable", "changed while read"
                        elif not self._snapshot_registry.record_probe(
                            rel_key=rel_key, parts=rel_parts, state=("regular", ident)
                        ):
                            return None, None, "unreadable", "changed while read"
                    return cached[0], cached[1], None, None

            # Compute both SHA-256 and MD5 in a single read pass so DVC directory
            # verification (which checks both `.dir` member MD5 and exported SHA-256)
            # never reads multi-GB files off disk twice.
            h_sha = hashlib.sha256()
            h_md5 = hashlib.md5()
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                h_sha.update(chunk)
                h_md5.update(chunk)
            after = os.fstat(fd)
            try:
                on_path = _stat_leaf_nofollow(parent_fd, leaf, fallback)
            except OSError:
                return None, None, "unreadable", "changed while read"
            if (
                _identity_tuple(before) != _identity_tuple(after)
                or _identity_tuple(before) != _identity_tuple(on_path)
            ):
                return None, None, "unreadable", "changed while read"
            sha_digest = h_sha.hexdigest()
            md5_digest = h_md5.hexdigest()
            if self._snapshot_registry is not None:
                if not self._snapshot_registry.record_or_check(
                    rel_key=rel_key, ident=ident, digest=sha_digest, parts=rel_parts
                ):
                    return None, None, "unreadable", "changed while read"
            ident_dict = _identity_dict(before)
            self._digests[(cache_scope, "sha256", ident)] = (sha_digest, ident_dict)
            self._digests[(cache_scope, "md5", ident)] = (md5_digest, ident_dict)
            digest = sha_digest if algo == "sha256" else md5_digest
            return digest, ident_dict, None, None
        except OSError as exc:
            return None, None, "unreadable", f"cannot read: {exc.strerror or exc}"
        finally:
            os.close(fd)
            os.close(parent_fd)

    def sha256_with_identity_contained(
        self, raw_path: Any, repo_root: Path
    ) -> tuple[str | None, dict[str, int] | None, str | None, str | None]:
        return self.digest_with_identity_contained(raw_path, repo_root, algo="sha256")

    def sha256_contained(
        self, raw_path: Any, repo_root: Path
    ) -> tuple[str | None, str | None, str | None]:
        digest, _ident, err_kind, err_detail = self.digest_with_identity_contained(
            raw_path, repo_root, algo="sha256"
        )
        return digest, err_kind, err_detail

    def sha256_with_identity(
        self, path: Path
    ) -> tuple[str | None, dict[str, int] | None, str | None]:
        return _stable_sha256_regular(path)

    def sha256(self, path: Path) -> tuple[str | None, str | None]:
        digest, _ident, err = self.sha256_with_identity(path)
        return digest, err


def _read_regular_bytes_safe(
    path: Path,
    *,
    dir_fd: int | None = None,
    entry_name: str | None = None,
) -> tuple[bytes | None, str | None]:
    """Read bytes from an open regular file descriptor (``O_NOFOLLOW | O_NONBLOCK``).

    Opens directly without a preceding ``lstat``, then checks ``S_ISREG`` on the
    opened descriptor via ``fstat`` so FIFOs/symlinks/devices never block or race.
    """
    use_dir = dir_fd is not None and entry_name is not None and os.open in os.supports_dir_fd
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(entry_name, flags, dir_fd=dir_fd) if use_dir else os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if _is_symlink_open_error(exc):
            return None, "not a regular file"
        return None, f"cannot open: {exc.strerror or exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "not a regular file"
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), None
    except OSError as exc:
        return None, str(exc)
    finally:
        os.close(fd)


def _read_regular_utf8_safe(
    path: Path,
    *,
    dir_fd: int | None = None,
    entry_name: str | None = None,
) -> tuple[str | None, str | None]:
    """Read UTF-8 text from an open regular file descriptor (``O_NOFOLLOW | O_NONBLOCK``)."""
    raw, err = _read_regular_bytes_safe(path, dir_fd=dir_fd, entry_name=entry_name)
    if err is not None or raw is None:
        return None, err
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError as exc:
        return None, str(exc)


def _open_dir_chain_nofollow(
    base: Path,
    rel_parts: tuple[str, ...],
    *,
    check_base_nofollow: bool = False,
) -> tuple[int | None, Path | None, str | None]:
    """Open ``base / rel_parts`` strictly without following symlinks in ``rel_parts``.

    Opens every directory component directly with ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK``
    (zero ``stat``/``lstat`` before ``os.open``). Returns ``(dir_fd, full_path, error_kind)``:
      - ``None`` on success (caller owns ``dir_fd`` and must close it),
      - ``"missing"`` if any component does not exist,
      - ``"linked"`` if any checked component is a symlink,
      - ``"irregular"`` if any component is not a directory,
      - ``"unreadable:<Exc>"`` on other ``OSError``.
    """
    base_abs = Path(os.path.abspath(base))
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    use_dir_fd = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd

    base_flags = (
        dir_flags
        if check_base_nofollow
        else (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0))
    )
    try:
        cur_fd = os.open(base_abs, base_flags)
    except FileNotFoundError:
        return None, None, "missing"
    except NotADirectoryError:
        if check_base_nofollow:
            try:
                if stat.S_ISLNK(os.lstat(base_abs).st_mode):
                    return None, None, "linked"
            except OSError:
                pass
        return None, None, "irregular"
    except OSError as exc:
        if _is_symlink_open_error(exc):
            return None, None, "linked"
        return None, None, f"unreadable:{type(exc).__name__}"

    cur_path = base_abs
    try:
        if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
            os.close(cur_fd)
            return None, None, "irregular"

        for part in rel_parts:
            next_path = cur_path / part
            try:
                next_fd = (
                    os.open(part, dir_flags, dir_fd=cur_fd)
                    if use_dir_fd
                    else os.open(next_path, dir_flags)
                )
            except FileNotFoundError:
                os.close(cur_fd)
                return None, None, "missing"
            except NotADirectoryError:
                # On macOS/Darwin, O_DIRECTORY | O_NOFOLLOW raises ENOTDIR on a symlink.
                # Inspect only AFTER the open has already failed (zero TOCTOU).
                err_label = "irregular"
                try:
                    st_fail = (
                        os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
                        if use_dir_fd
                        else os.lstat(next_path)
                    )
                    if stat.S_ISLNK(st_fail.st_mode):
                        err_label = "linked"
                except OSError:
                    pass
                os.close(cur_fd)
                return None, None, err_label
            except OSError as exc:
                os.close(cur_fd)
                if _is_symlink_open_error(exc):
                    return None, None, "linked"
                return None, None, f"unreadable:{type(exc).__name__}"
            os.close(cur_fd)
            cur_fd = next_fd
            cur_path = next_path
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                os.close(cur_fd)
                return None, None, "irregular"

        return cur_fd, cur_path, None
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Shell-quote-aware single-script isolation checker (P1-4 / R2-P1-1)
# ---------------------------------------------------------------------------


_has_redaction_placeholder = shell_ast.has_redaction_placeholder
_match_redact_placeholder = shell_ast.match_redact_placeholder
_split_isolated_stages = shell_ast.split_isolated_stages
_tokenize_simple_stage = shell_ast.tokenize_simple_stage


def _is_plain_cd_stage(stage: str, *, allow_placeholders: bool = False) -> bool:
    """Return True iff ``stage`` is a plain ``cd [-P|-L] [--] <single_target>`` with no redirects."""
    parsed = _tokenize_simple_stage(stage, allow_placeholders=allow_placeholders)
    if parsed is None:
        return False
    tokens, has_lt = parsed
    if has_lt or not tokens:
        return False
    first_word, first_special = tokens[0]
    if first_word != "cd" or first_special:
        return False
    seen_ddash = False
    targets: list[str] = []
    for tok, special in tokens[1:]:
        if not seen_ddash and not special:
            if tok == "--":
                seen_ddash = True
                continue
            if tok in ("-P", "-L"):
                continue
            if tok.startswith("-"):
                return False
        if not tok:
            return False
        targets.append(tok)
    return len(targets) == 1


def _is_simple_non_eval_stage(stage: str, *, allow_placeholders: bool = False) -> bool:
    """Return True iff ``stage`` is a non-empty simple command (not ``eval`` or shell ``-c``)."""
    parsed = _tokenize_simple_stage(stage, allow_placeholders=allow_placeholders)
    if parsed is None:
        return False
    tokens, has_lt = parsed
    if has_lt or not tokens:
        return False
    idx = 0
    while idx < len(tokens):
        word, special = tokens[idx]
        if not special and "=" in word:
            name, _, _ = word.partition("=")
            if name and (name[0].isalpha() or name[0] == "_") and all(
                ch.isalnum() or ch == "_" for ch in name
            ):
                idx += 1
                continue
        break
    if idx >= len(tokens):
        return False
    cmd_word = os.path.basename(tokens[idx][0])
    if cmd_word == "eval":
        return False
    if cmd_word in _ISOLATION_SHELL_BINARIES:
        for arg, _ in tokens[idx + 1:]:
            if arg == "--":
                break
            if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                return False
    return True


def _is_isolated_single_script_cmd(
    bash_cmd: Any,
    *,
    allow_placeholders: bool = False,
) -> bool:
    """Return True iff ``bash_cmd`` is one isolated simple command (optionally prefixed by ``cd <dir> &&``).

    By default (``allow_placeholders=False``), redaction placeholders (``<v>``,
    ``<redacted>``, ``<comment>``) are REJECTED because redaction can hide a quoted
    command substitution. Pass ``allow_placeholders=True`` ONLY when hook-time
    ``call_isolation == "single-stage"`` proved isolation prior to redaction.
    """
    stages = _split_isolated_stages(bash_cmd, allow_placeholders=allow_placeholders)
    if stages is None:
        return False
    if len(stages) == 1:
        return _is_simple_non_eval_stage(stages[0], allow_placeholders=allow_placeholders)
    if len(stages) == 2:
        return (
            _is_plain_cd_stage(stages[0], allow_placeholders=allow_placeholders)
            and _is_simple_non_eval_stage(stages[1], allow_placeholders=allow_placeholders)
        )
    return False


# ---------------------------------------------------------------------------
# Ledger DAG helpers (duck-typed to avoid circular import with claim_ledger)
# ---------------------------------------------------------------------------


def _claim_map(ledger: Any) -> dict[str, Any]:
    if hasattr(ledger, "claim_map") and callable(ledger.claim_map):
        return ledger.claim_map()
    return {c.id: c for c in getattr(ledger, "claims", ())}


def _topological_order(ledger: Any) -> list[str]:
    cmap = _claim_map(ledger)
    claims = list(getattr(ledger, "claims", ()))
    indeg: dict[str, int] = {c.id: 0 for c in claims}
    children: dict[str, list[str]] = defaultdict(list)
    for c in claims:
        for up in getattr(c, "depends_on_claims", ()) or ():
            if up not in cmap:
                raise ValueError(f"claim {c.id}: depends on unknown claim {up!r}")
            if up == c.id:
                raise ValueError(f"claim {c.id}: cannot depend on itself")
            children[up].append(c.id)
            indeg[c.id] += 1
    q = deque([c.id for c in claims if indeg[c.id] == 0])
    order: list[str] = []
    while q:
        nid = q.popleft()
        order.append(nid)
        for ch in children[nid]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(order) != len(claims):
        cyclic = sorted(set(cmap) - set(order))
        raise ValueError(f"Claim DAG contains a cycle involving: {', '.join(cyclic)}")
    return order


def _transitive_allowed_scripts(claim: Any, cmap: dict[str, Any]) -> set[str]:
    """Return normalized repo-relative POSIX paths of ``scripts | checks`` across ``claim`` and ancestors."""
    visited: set[str] = set()
    stack = [claim.id]
    allowed: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        for raw in (*(getattr(cur, "scripts", ()) or ()), *(getattr(cur, "checks", ()) or ())):
            norm = _normalize_repo_rel_posix(raw)
            if norm:
                allowed.add(norm)
        stack.extend(getattr(cur, "depends_on_claims", ()) or ())
    return allowed


# ---------------------------------------------------------------------------
# Fail-closed safe read-only lineage index & metadata snapshot (P1-4/P1-5/P1-6/P2-1)
# ---------------------------------------------------------------------------


@dataclass
class _CallBucket:
    action_ids: set[str] = field(default_factory=set)
    data_command_ids: set[str] = field(default_factory=set)
    skip_ids: set[str] = field(default_factory=set)
    has_stages_not_recorded: bool = False
    has_failed_record: bool = False


def _record_indicates_failure(rec: dict[str, Any]) -> bool:
    if rec.get("tool_outcome") == "failure":
        return True
    if "outcome" in rec and rec["outcome"] != "success":
        return True
    exit_code = rec.get("bash_exit")
    return type(exit_code) is int and exit_code != 0


class _CallMetadataIndex:
    """Per-call manifest accounting keyed by ``(host_session, observation_id)`` + ``observation_id``."""

    def __init__(self) -> None:
        self._by_pair: dict[tuple[str, str], _CallBucket] = {}
        self._by_obs: dict[str, _CallBucket] = {}

    def _bucket(self, host_session: str, obs_id: str) -> tuple[_CallBucket, _CallBucket]:
        pair_b = self._by_pair.setdefault((host_session, obs_id), _CallBucket())
        obs_b = self._by_obs.setdefault(obs_id, _CallBucket())
        return pair_b, obs_b

    def add_action(
        self,
        host_session: str,
        obs_id: str,
        event_id: str,
        *,
        has_stages_not_recorded: bool,
        failed: bool = False,
    ) -> None:
        pair_b, obs_b = self._bucket(host_session, obs_id)
        for b in (pair_b, obs_b):
            b.action_ids.add(event_id)
            if has_stages_not_recorded:
                b.has_stages_not_recorded = True
            if failed:
                b.has_failed_record = True

    def add_data_command(
        self, host_session: str, obs_id: str, event_id: str, *, failed: bool = False
    ) -> None:
        pair_b, obs_b = self._bucket(host_session, obs_id)
        for b in (pair_b, obs_b):
            b.data_command_ids.add(event_id)
            if failed:
                b.has_failed_record = True

    def add_skip(
        self, host_session: str, obs_id: str, skip_key: str, *, failed: bool = False
    ) -> None:
        pair_b, obs_b = self._bucket(host_session, obs_id)
        for b in (pair_b, obs_b):
            b.skip_ids.add(skip_key)
            if failed:
                b.has_failed_record = True

    def lookup(self, call_key: str | None, obs_id: str | None) -> dict[str, Any]:
        """Return merged counts for a write's ``(host_session, observation_id)``."""
        sess = ""
        oid = obs_id if isinstance(obs_id, str) and obs_id else None
        if isinstance(call_key, str) and "|" in call_key:
            sess, _, parsed_oid = call_key.partition("|")
            if parsed_oid:
                oid = parsed_oid
        if not oid:
            return {
                "action_count": 0,
                "data_command_count": 0,
                "skip_count": 0,
                "has_stages_not_recorded": False,
                "has_failed_record": False,
            }

        if not sess:
            b = self._by_obs.get(oid)
            if b is None:
                return {
                    "action_count": 0,
                    "data_command_count": 0,
                    "skip_count": 0,
                    "has_stages_not_recorded": False,
                    "has_failed_record": False,
                }
            return {
                "action_count": len(b.action_ids),
                "data_command_count": len(b.data_command_ids),
                "skip_count": len(b.skip_ids),
                "has_stages_not_recorded": b.has_stages_not_recorded,
                "has_failed_record": b.has_failed_record,
            }

        action_ids: set[str] = set()
        dc_ids: set[str] = set()
        skip_ids: set[str] = set()
        has_snr = False
        has_failed = False
        # Include exact session match plus any legacy sessionless records for the same obs_id.
        for key in ((sess, oid), ("", oid)):
            b = self._by_pair.get(key)
            if b is None:
                continue
            action_ids.update(b.action_ids)
            dc_ids.update(b.data_command_ids)
            skip_ids.update(b.skip_ids)
            has_snr = has_snr or b.has_stages_not_recorded
            has_failed = has_failed or b.has_failed_record
        return {
            "action_count": len(action_ids),
            "data_command_count": len(dc_ids),
            "skip_count": len(skip_ids),
            "has_stages_not_recorded": has_snr,
            "has_failed_record": has_failed,
        }


@dataclass
class _SafeLineageSnapshot:
    index: Any
    manifest_meta: dict[str, dict[str, Any]]
    call_meta: _CallMetadataIndex
    declared_steps_meta: dict[str, dict[str, Any]]
    has_manifest_gap: bool = False
    has_declared_gap: bool = False


def _has_unrecorded_stages(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw > 0
    return bool(raw)


def _collect_manifest_metadata(
    doc: dict[str, Any],
    manifest_name: str,
    repo_root: Path,
    root_real: str,
    meta_by_event: dict[str, dict[str, Any]],
    call_meta: _CallMetadataIndex,
) -> None:
    """Extract per-event and per-call metadata from one parsed manifest JSON dict."""
    raw_mroot = doc.get("repo_root")
    manifest_root = (
        raw_mroot if isinstance(raw_mroot, str) and "\x00" not in raw_mroot else None
    )
    local_manifest = manifest_root is None or os.path.realpath(manifest_root) == root_real

    for kind, records in (
        ("analysis", doc.get("actions")),
        ("data_command", doc.get("data_commands")),
    ):
        if not isinstance(records, list):
            continue
        for idx, record in enumerate(records):
            if not isinstance(record, dict):
                continue
            raw_id = record.get("event_id")
            if isinstance(raw_id, str) and raw_id and "\x00" not in raw_id:
                ident = raw_id
            else:
                ident = f"v1:{manifest_name}#{kind}:{idx}"

            raw_rroot = record.get("repo_root")
            own_root = (
                raw_rroot
                if isinstance(raw_rroot, str) and "\x00" not in raw_rroot
                else manifest_root
            )
            foreign = isinstance(own_root, str) and os.path.realpath(own_root) != root_real

            obs_id = record.get("observation_id")
            raw_hs = record.get("host_session_id") or record.get("observation_session")
            host_session = raw_hs if isinstance(raw_hs, str) else ""
            snr = _has_unrecorded_stages(record.get("stages_not_recorded"))
            if not foreign and isinstance(obs_id, str) and obs_id and "\x00" not in obs_id:
                rec_failed = _record_indicates_failure(record)
                if kind == "analysis":
                    call_meta.add_action(
                        host_session,
                        obs_id,
                        ident,
                        has_stages_not_recorded=snr,
                        failed=rec_failed,
                    )
                else:
                    call_meta.add_data_command(host_session, obs_id, ident, failed=rec_failed)

            raw_script = record.get("script")
            script_rel = _frame_lineage_path(raw_script, None, own_root, repo_root)
            sanitized = record.get("script_sha256_of") == "sanitized"
            script_sha = None if sanitized else _normalize_sha256(record.get("script_sha256"))
            raw_origin = record.get("script_sha256_origin")
            script_sha_origin = (
                raw_origin if isinstance(raw_origin, str) and raw_origin else None
            )
            raw_bash = record.get("bash_cmd")
            bash_cmd = raw_bash if isinstance(raw_bash, str) else None
            raw_iso = record.get("call_isolation")
            if raw_iso in ("single-stage", "unisolated"):
                call_isolation: str | None = raw_iso
            elif raw_iso is not None:
                call_isolation = "unisolated"
            else:
                call_isolation = None
            raw_outputs = record.get("outputs")
            outputs = list(raw_outputs) if isinstance(raw_outputs, list) else []
            raw_step_obj = record.get("step")
            step_runner = (
                raw_step_obj.get("runner")
                if isinstance(raw_step_obj, dict) and isinstance(raw_step_obj.get("runner"), str)
                else None
            )
            raw_wf_obj = record.get("workflow")
            workflow_tool = (
                raw_wf_obj.get("tool")
                if isinstance(raw_wf_obj, dict) and isinstance(raw_wf_obj.get("tool"), str)
                else None
            )

            item = {
                "kind": kind,
                "script_rel": script_rel,
                "raw_script": raw_script if isinstance(raw_script, str) else None,
                "script_sha256": script_sha,
                "script_sha256_sanitized": sanitized,
                "script_sha256_origin": script_sha_origin,
                "bash_cmd": bash_cmd,
                "call_isolation": call_isolation,
                "step_runner": step_runner,
                "workflow_tool": workflow_tool,
                "outputs": outputs,
                "stages_not_recorded": snr,
                "manifest": manifest_name,
                "conflict": False,
            }
            existing = meta_by_event.get(ident)
            if existing is None:
                meta_by_event[ident] = item
            else:
                if (
                    existing["script_rel"] != item["script_rel"]
                    or existing["script_sha256"] != item["script_sha256"]
                    or existing["script_sha256_sanitized"] != item["script_sha256_sanitized"]
                    or existing["script_sha256_origin"] != item["script_sha256_origin"]
                    or existing["bash_cmd"] != item["bash_cmd"]
                    or existing["call_isolation"] != item["call_isolation"]
                ):
                    existing["conflict"] = True
                    existing["script_sha256"] = None
                    existing["script_sha256_origin"] = None
                    existing["script_rel"] = None
                    existing["call_isolation"] = None

    skipped = doc.get("skipped")
    if local_manifest and isinstance(skipped, list):
        for idx, skip in enumerate(skipped):
            if not isinstance(skip, dict):
                continue
            obs_id = skip.get("observation_id")
            if not isinstance(obs_id, str) or not obs_id or "\x00" in obs_id:
                continue
            raw_hs = skip.get("host_session_id")
            host_session = raw_hs if isinstance(raw_hs, str) else ""
            raw_skip_id = skip.get("skip_id")
            skip_key = (
                raw_skip_id
                if isinstance(raw_skip_id, str) and raw_skip_id
                else f"skip:{manifest_name}#{idx}"
            )
            call_meta.add_skip(
                host_session, obs_id, skip_key, failed=_record_indicates_failure(skip)
            )


def _manifest_contribution_from_doc(
    manifest: Any,
    name: str,
    root_real: str,
) -> dict[str, Any]:
    """Pure in-memory equivalent of ``lineage_index._manifest_contribution``."""
    out = li._empty()
    if not isinstance(manifest, dict):
        out["gaps"].append({
            "kind": "manifest-invalid",
            "scope": "repo",
            "source": name,
            "detail": "not an object",
        })
        return out
    manifest_root = (
        manifest.get("repo_root") if isinstance(manifest.get("repo_root"), str) else None
    )
    session_id = manifest.get("session_id")
    for kind, records in (
        ("analysis", manifest.get("actions")),
        ("data_command", manifest.get("data_commands")),
    ):
        if records is None:
            continue
        if not isinstance(records, list):
            out["gaps"].append({
                "kind": "manifest-invalid",
                "scope": "repo",
                "source": name,
                "detail": f"{kind} records are not a list",
            })
            continue
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                out["gaps"].append({
                    "kind": "manifest-invalid",
                    "scope": "repo",
                    "source": name,
                    "detail": f"{kind}[{index}]",
                })
                continue
            ident = record.get("event_id")
            synthetic = not isinstance(ident, str) or not ident
            if synthetic:
                ident = f"v1:{name}#{kind}:{index}"
            ref = li._event_ref(
                record,
                kind=kind,
                manifest=name,
                session_id=session_id,
                ident=ident,
                synthetic=synthetic,
            )
            out["events"].append(ref)
            own_root = (
                record.get("repo_root")
                if isinstance(record.get("repo_root"), str)
                else manifest_root
            )
            foreign = isinstance(own_root, str) and os.path.realpath(own_root) != root_real
            if foreign:
                ref["checkout"] = "foreign"
            raw_script = record.get("script")
            if not foreign and isinstance(raw_script, str) and raw_script:
                if os.path.isabs(raw_script):
                    s_key, s_frame = li._frame(raw_script, None, own_root, root_real)
                    if s_frame == "repo" and s_key is not None and li._declared_path(s_key) is not None:
                        ref["script_rel"] = s_key
                else:
                    s_key = li._declared_path(raw_script)
                    if s_key is not None:
                        ref["script_rel"] = s_key
            if (
                not foreign
                and ref["call"] is None
                and record.get("observation_status") == "unavailable"
            ):
                out["gaps"].append({
                    "kind": "observation-unavailable",
                    "scope": "repo",
                    "source": name,
                    "event_id": ident,
                    "reason": record.get("observation_reason"),
                    "ts": record.get("ts"),
                    "ts_ns": record.get("ts_ns"),
                })
            for direction in ("inputs", "outputs"):
                files = record.get(direction)
                if not isinstance(files, list):
                    continue
                for file_rec in files:
                    if not isinstance(file_rec, dict):
                        continue
                    key, frame = li._frame(
                        file_rec.get("path"),
                        file_rec.get("rel_path"),
                        own_root,
                        root_real,
                        framed_at_hook="rel_path" in file_rec,
                    )
                    if key is None:
                        continue
                    sha = (
                        file_rec.get("sha256")
                        if isinstance(file_rec.get("sha256"), str)
                        else None
                    )
                    if direction == "inputs":
                        read: dict[str, Any] = {
                            "event_id": ident,
                            "path": key,
                            "frame": frame,
                            "sha256": sha,
                            "hash_origin": li._read_origin(file_rec),
                            "hash_status": file_rec.get("hash_status"),
                            "pre_run_proven": file_rec.get("pre_run_proven"),
                            "source": file_rec.get("source"),
                        }
                        if foreign:
                            read["checkout"] = "foreign"
                        out["reads"].append(read)
                    elif not foreign:
                        out["candidates"].append({
                            "event_id": ident,
                            "path": key,
                            "frame": frame,
                            "sha256": sha,
                            "hash_origin": file_rec.get("hash_origin") or "unknown",
                            "call": ref["call"],
                            "observed_change": file_rec.get("observed_change"),
                            "ts": record.get("ts"),
                            "ts_ns": record.get("ts_ns"),
                        })
    observations = manifest.get("observations")
    for observation in observations if isinstance(observations, list) else []:
        if isinstance(observation, dict):
            out["observations"].append({
                "record": li._slim_observation(observation),
                "source": name,
                "manifest_root": manifest_root,
            })
    skipped = manifest.get("skipped")
    local_manifest = (
        not isinstance(manifest_root, str) or os.path.realpath(manifest_root) == root_real
    )
    for skip in skipped if isinstance(skipped, list) else []:
        if isinstance(skip, dict) and local_manifest:
            out["pending_gaps"].append({
                "kind": "skip-unreconciled",
                "scope": "repo",
                "source": name,
                "reason": skip.get("skip_reason"),
                "ts": skip.get("ts"),
                "ts_ns": skip.get("ts_ns"),
                "observation_id": skip.get("observation_id"),
                "host_session_id": skip.get("host_session_id"),
            })
    summary = manifest.get("summary") if isinstance(manifest.get("summary"), dict) else {}
    for kind, field_name in (
        ("observation-missing", "observations_missing"),
        ("call-unresolved", "unresolved_calls"),
    ):
        items = summary.get(field_name) if local_manifest else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str):
                out["pending_gaps"].append({
                    "kind": kind,
                    "scope": "repo",
                    "source": name,
                    "observation_id": item,
                })
    return out


def _declared_contribution_from_doc(
    doc: Any,
    name: str,
    raw_steps_out: dict[str, dict[str, Any]],
    root_real: str | None = None,
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
) -> dict[str, Any]:
    """Pure in-memory equivalent of ``lineage_index._declared_contribution``, also retaining raw steps."""
    out = li._empty()
    if (
        not isinstance(doc, dict)
        or not isinstance(doc.get("schema"), str)
        or doc.get("schema") != li.DECLARED_SCHEMA
        or not isinstance(doc.get("tool"), str)
        or doc.get("tool") not in ("dvc", "snakemake")
        or not isinstance(doc.get("steps"), list)
    ):
        out["gaps"].append({"kind": "declared-record-invalid", "scope": "info", "source": name})
        return out

    def text(value: Any) -> str | None:
        return value if isinstance(value, str) else None

    for step in doc["steps"]:
        if not isinstance(step, dict) or not isinstance(step.get("step_id"), str) or not step["step_id"].strip():
            out["gaps"].append({"kind": "declared-record-invalid", "scope": "info", "source": name})
            continue
        ident = f"declared:{step['step_id']}"
        raw_in_list = step.get("inputs")
        raw_out_list = step.get("outputs")
        malformed_inputs = not isinstance(raw_in_list, list) or any(
            not isinstance(rec, dict) or not isinstance(rec.get("hash_status"), str)
            for rec in raw_in_list
        )
        malformed_outputs = not isinstance(raw_out_list, list) or any(
            not isinstance(rec, dict) or not isinstance(rec.get("hash_status"), str)
            for rec in raw_out_list
        )
        raw_warnings = step.get("warnings")
        malformed_warnings = ("warnings" in step) and (
            not isinstance(raw_warnings, list)
            or any(not isinstance(w, str) for w in raw_warnings)
        )
        raw_step_copy = {
            "event_id": ident,
            "step_id": step["step_id"],
            "tool": text(step.get("tool")),
            "record_tool": doc["tool"],
            "source": name,
            "step": text(step.get("step")),
            "workflow_file": text(step.get("workflow_file")),
            "warnings": [w for w in raw_warnings if isinstance(w, str)]
            if isinstance(raw_warnings, list)
            else [],
            "inputs": [dict(rec) if isinstance(rec, dict) else rec for rec in raw_in_list]
            if isinstance(raw_in_list, list)
            else None,
            "outputs": [dict(rec) if isinstance(rec, dict) else rec for rec in raw_out_list]
            if isinstance(raw_out_list, list)
            else None,
            "malformed_inputs": malformed_inputs,
            "malformed_outputs": malformed_outputs,
            "malformed_warnings": malformed_warnings,
            "conflict": False,
        }
        prior = raw_steps_out.get(ident)
        if prior is None:
            raw_steps_out[ident] = raw_step_copy
        elif prior != raw_step_copy:
            prior["conflict"] = True

        wf_file = text(step.get("workflow_file"))
        tool_name = text(step.get("tool"))
        step_name = text(step.get("step"))
        ref = {
            "event_id": ident,
            "kind": "declared_step",
            "manifest": None,
            "source": name,
            "session_id": None,
            "host": None,
            "host_session_id": None,
            "agent_id": None,
            "ts": None,
            "ts_ns": None,
            "script": None,
            "bash_exit": None,
            "tool_outcome": None,
            "observation_id": None,
            "observation_status": None,
            "call": None,
            "workflow": {
                "tool": tool_name,
                "step": step_name,
                "file": wf_file,
            },
            "declared_outputs": [],
        }
        out["events"].append(ref)
        for direction in ("inputs", "outputs"):
            files = step.get(direction)
            for file_rec in files if isinstance(files, list) else []:
                if not isinstance(file_rec, dict):
                    continue
                status = text(file_rec.get("hash_status"))
                raw_rel = li._declared_path(file_rec.get("path"))
                rel = (
                    (_canonical_repo_rel(raw_rel, root_real, dir_cache=dir_cache) or raw_rel)
                    if raw_rel is not None
                    else None
                )
                if rel is None or status is None or status in li._DECLARED_NO_PATH:
                    continue
                is_dir = li._is_declared_directory_record(file_rec)
                members = file_rec.get("members") if is_dir else None
                has_verified_members = isinstance(members, list)
                if direction == "outputs":
                    decl_rec: dict[str, Any] = {"path": rel, "hash_status": status}
                    if has_verified_members:
                        decl_rec["members_verified"] = True
                    ref["declared_outputs"].append(decl_rec)
                    if is_dir and not has_verified_members:
                        out["declared_dir_outputs"].append({"event_id": ident, "path": rel})
                origin = li._DECLARED_ORIGIN.get(status)
                digest = file_rec.get("sha256")
                digest = (
                    digest
                    if origin
                    and isinstance(digest, str)
                    and len(digest) == 64
                    and set(digest) <= _SHA256_CHARS
                    else None
                )
                if direction == "inputs":
                    out["reads"].append({
                        "event_id": ident,
                        "path": rel,
                        "frame": "repo",
                        "sha256": digest,
                        "hash_origin": origin if digest else "unknown",
                        "hash_status": status,
                        "pre_run_proven": None,
                        "source": "declared",
                    })
                elif digest:
                    out["declared_outputs"].append({
                        "event_id": ident,
                        "path": rel,
                        "sha256": digest,
                        "hash_origin": origin,
                        "tool": tool_name,
                        "workflow_file": wf_file,
                        "step": step_name,
                    })
                if has_verified_members:
                    for member in members:
                        if not isinstance(member, dict):
                            continue
                        m_status = text(member.get("hash_status"))
                        m_raw_rel = li._declared_path(member.get("path"))
                        m_rel = (
                            (_canonical_repo_rel(m_raw_rel, root_real, dir_cache=dir_cache) or m_raw_rel)
                            if m_raw_rel is not None
                            else None
                        )
                        if (
                            m_rel is None
                            or m_status is None
                            or m_status in li._DECLARED_NO_PATH
                            or not li._strict_child_path(m_rel, rel)
                        ):
                            continue
                        m_origin = li._DECLARED_ORIGIN.get(m_status)
                        m_digest = member.get("sha256")
                        m_digest = (
                            m_digest
                            if m_origin
                            and isinstance(m_digest, str)
                            and len(m_digest) == 64
                            and set(m_digest) <= _SHA256_CHARS
                            else None
                        )
                        if direction == "inputs":
                            out["reads"].append({
                                "event_id": ident,
                                "path": m_rel,
                                "frame": "repo",
                                "sha256": m_digest,
                                "hash_origin": m_origin if m_digest else "unknown",
                                "hash_status": m_status,
                                "pre_run_proven": None,
                                "source": "declared",
                                "via_directory": rel,
                            })
                        else:
                            ref["declared_outputs"].append({
                                "path": m_rel,
                                "hash_status": m_status,
                                "via_directory": rel,
                            })
                            if m_digest:
                                out["declared_outputs"].append({
                                    "event_id": ident,
                                    "path": m_rel,
                                    "sha256": m_digest,
                                    "hash_origin": m_origin,
                                    "tool": tool_name,
                                    "workflow_file": wf_file,
                                    "step": step_name,
                                    "via_directory": rel,
                                })
    return out


def _store_contribution_from_bytes(raw_bytes: bytes, name: str) -> dict[str, Any]:
    """Pure in-memory equivalent of ``lineage_index._store_contribution``."""
    out = li._empty()
    for number, line in enumerate(raw_bytes.split(b"\n"), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            out["gaps"].append({
                "kind": "store-record-unreadable",
                "scope": "repo",
                "source": name,
                "detail": f"line {number}",
            })
            continue
        if isinstance(record, dict) and record.get("kind") == "background-end":
            key = li._obs_key(record.get("host_session_id"), record.get("observation_id"))
            bound = record.get("journal")
            if key and isinstance(bound, dict) and isinstance(bound.get("post_seq"), int):
                out["ends"].append({"call": key, "journal": bound})
            continue
        if isinstance(record, dict) and record.get("kind") == "observation":
            out["observations"].append({"record": li._slim_observation(record), "source": name})
    return out


def _gap_source(
    kind: str,
    scope: str,
    source_name: str,
    detail: str | None = None,
) -> dict[str, Any]:
    out = li._empty()
    gap: dict[str, Any] = {"kind": kind, "scope": scope, "source": source_name}
    if detail is not None:
        gap["detail"] = detail
    out["gaps"].append(gap)
    return {"key": None, "contribution": out}


def _frame_state_dir_candidate(
    root_abs: Path,
    candidate: Path,
) -> tuple[Path, tuple[str, ...], bool]:
    """Frame ``candidate`` relative to ``root_abs`` without resolving symlinks inside the checkout."""
    if not candidate.is_absolute():
        candidate = root_abs / candidate
    cand_abs = Path(os.path.abspath(candidate))

    # 1. Lexical containment directly under root_abs.
    try:
        rel = cand_abs.relative_to(root_abs)
    except ValueError:
        rel = None
    if rel is not None:
        return root_abs, rel.parts, False

    # 2. Lexical containment under realpath(root_abs) or an OS-level alias above root_abs
    #    (e.g., macOS /var -> /private/var) WITHOUT calling realpath on components inside repo.
    root_real_str = os.path.realpath(root_abs)
    root_real = Path(root_real_str)
    try:
        rel_real = cand_abs.relative_to(root_real)
    except ValueError:
        rel_real = None
    if rel_real is not None:
        return root_real, rel_real.parts, False

    cand_str = str(cand_abs)
    ancestors: list[str] = []
    ancestor = cand_str
    while True:
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestors.append(parent)
        ancestor = parent
    for ancestor in reversed(ancestors):
        try:
            if os.path.realpath(ancestor) == root_real_str:
                rel_alias = Path(os.path.relpath(cand_str, ancestor))
                if rel_alias.parts and rel_alias.parts != (".",):
                    return root_real, rel_alias.parts, False
                return root_real, (), False
        except OSError:
            continue

    # 3. Genuinely outside the repository checkout: still check candidate itself with O_NOFOLLOW.
    return cand_abs, (), True


def _resolve_state_dir_safe(
    root: Path,
    explicit: Path | None,
) -> tuple[Path, tuple[str, ...], bool]:
    """Return ``(base, rel_parts, check_base_nofollow)`` for the checkout's state dir.

    Whenever the state dir (explicit or from ``MYCELIUM_STATE_DIR``) lies inside
    ``root`` (or is relative), ``base`` is the checkout root and ``rel_parts`` are
    every component below ``root`` so EVERY ancestor inside the repo is checked via
    ``_open_dir_chain_nofollow`` (rejecting any symlinked ancestor as a repo gap).
    When an explicit external ``state_dir`` lies outside ``root``, ``base == explicit``
    and ``check_base_nofollow == True`` so ``explicit`` itself and everything under it
    is checked for symlinks without flagging OS-level aliases above ``tmp_path``.
    """
    root_abs = Path(os.path.abspath(root))
    if explicit is not None:
        return _frame_state_dir_candidate(root_abs, Path(explicit))

    requested = os.environ.get("MYCELIUM_STATE_DIR")
    if requested and "\x00" not in requested:
        return _frame_state_dir_candidate(root_abs, Path(requested))
    return root_abs, (".mycelium",), False


def _build_safe_index_readonly(
    repo_root: Path,
    *,
    state_dir: Path | None = None,
) -> _SafeLineageSnapshot:
    """Build a fresh in-memory ``lineage_index.Index`` + raw metadata strictly read-only.

    - NEVER reads or writes ``.mycelium/lineage/index-*.json``.
    - Validates every ancestor directory component for symlinks (``lstat`` +
      ``O_DIRECTORY | O_NOFOLLOW``) and turns symlinked/irregular dirs into explicit
      coverage gaps instead of traversing them.
    - Opens every regular source file with ``O_RDONLY | O_NONBLOCK | O_NOFOLLOW`` and
      checks ``S_ISREG`` on the descriptor so FIFOs/special files never block.
    """
    root = crv._root_for_traversal(repo_root)
    root_real = os.path.realpath(root)
    sources: dict[str, Any] = {}
    manifest_meta: dict[str, dict[str, Any]] = {}
    call_meta = _CallMetadataIndex()
    declared_steps_meta: dict[str, dict[str, Any]] = {}
    has_manifest_gap = False
    has_declared_gap = False

    # 1. Manifests: .living/log/data-lineage/*.json
    m_fd, m_dir, m_err = _open_dir_chain_nofollow(root, (".living", "log", "data-lineage"))
    if m_err is not None:
        if m_err != "missing":
            sources["unreadable:manifests"] = _gap_source(
                "source-unreadable", "repo", "unreadable:manifests", m_err
            )
            has_manifest_gap = True
    elif m_fd is not None and m_dir is not None:
        try:
            try:
                names = sorted(os.listdir(m_fd))
            except OSError as exc:
                sources["unreadable:manifests"] = _gap_source(
                    "source-unreadable", "repo", "unreadable:manifests", type(exc).__name__
                )
                has_manifest_gap = True
                names = []
            for name in names:
                if name.startswith(".") or not name.endswith(".json") or "\x00" in name:
                    continue
                entry_path = m_dir / name
                raw_text, r_err = _read_regular_utf8_safe(
                    entry_path, dir_fd=m_fd, entry_name=name
                )
                if r_err is not None or raw_text is None:
                    sources[f"unreadable:manifest/{name}"] = _gap_source(
                        "source-unreadable",
                        "repo",
                        f"unreadable:manifest/{name}",
                        r_err,
                    )
                    has_manifest_gap = True
                    continue
                try:
                    doc = json.loads(raw_text)
                except (ValueError, RecursionError) as exc:
                    sources[f"manifest:{name}"] = _gap_source(
                        "manifest-unreadable", "repo", name, type(exc).__name__
                    )
                    has_manifest_gap = True
                    continue
                part = _manifest_contribution_from_doc(doc, name, root_real)
                if any(
                    g.get("kind") in ("manifest-invalid", "manifest-unreadable")
                    for g in part.get("gaps", ())
                ):
                    has_manifest_gap = True
                if isinstance(doc, dict):
                    _collect_manifest_metadata(
                        doc, name, root, root_real, manifest_meta, call_meta
                    )
                sources[f"manifest:{name}"] = {"key": None, "contribution": part}
        finally:
            os.close(m_fd)

    # 2. Declared steps: .living/log/declared-steps/<tool>/*.json
    decl_dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] = {}
    d_fd, d_dir, d_err = _open_dir_chain_nofollow(root, (".living", "log", "declared-steps"))
    if d_err is not None:
        if d_err == "linked":
            sources["unreadable:declared-linked"] = _gap_source(
                "declared-records-linked", "info", "unreadable:declared-linked", "linked"
            )
            has_declared_gap = True
        elif d_err != "missing":
            sources["unreadable:declared"] = _gap_source(
                "source-unreadable", "repo", "unreadable:declared", d_err
            )
            has_declared_gap = True
    elif d_fd is not None and d_dir is not None:
        try:
            try:
                tool_names = sorted(os.listdir(d_fd))
            except OSError as exc:
                sources["unreadable:declared"] = _gap_source(
                    "source-unreadable", "repo", "unreadable:declared", type(exc).__name__
                )
                has_declared_gap = True
                tool_names = []
            for tool_name in tool_names:
                if tool_name.startswith(".") or "\x00" in tool_name:
                    continue
                t_fd, t_dir, t_err = _open_dir_chain_nofollow(
                    root, (".living", "log", "declared-steps", tool_name)
                )
                if t_err == "linked":
                    sources["unreadable:declared-linked"] = _gap_source(
                        "declared-records-linked", "info", "unreadable:declared-linked", "linked"
                    )
                    has_declared_gap = True
                    continue
                if t_err is not None or t_fd is None or t_dir is None:
                    if t_err not in ("missing", "irregular"):
                        sources[f"unreadable:declared/{tool_name}"] = _gap_source(
                            "source-unreadable",
                            "repo",
                            f"unreadable:declared/{tool_name}",
                            t_err,
                        )
                        has_declared_gap = True
                    continue
                try:
                    try:
                        step_files = sorted(os.listdir(t_fd))
                    except OSError as exc:
                        sources[f"unreadable:declared/{tool_name}"] = _gap_source(
                            "source-unreadable",
                            "repo",
                            f"unreadable:declared/{tool_name}",
                            type(exc).__name__,
                        )
                        has_declared_gap = True
                        step_files = []
                    for fname in step_files:
                        if fname.startswith(".") or not fname.endswith(".json") or "\x00" in fname:
                            continue
                        src_name = f"declared:{tool_name}/{fname}"
                        raw_text, r_err = _read_regular_utf8_safe(
                            t_dir / fname, dir_fd=t_fd, entry_name=fname
                        )
                        if r_err is not None or raw_text is None:
                            sources[f"unreadable:declared/{tool_name}/{fname}"] = _gap_source(
                                "source-unreadable",
                                "repo",
                                f"unreadable:declared/{tool_name}/{fname}",
                                r_err,
                            )
                            has_declared_gap = True
                            continue
                        try:
                            doc = json.loads(raw_text)
                        except (ValueError, RecursionError) as exc:
                            sources[src_name] = _gap_source(
                                "declared-record-unreadable",
                                "info",
                                src_name,
                                type(exc).__name__,
                            )
                            has_declared_gap = True
                            continue
                        part = _declared_contribution_from_doc(
                            doc, src_name, declared_steps_meta, root_real, dir_cache=decl_dir_cache
                        )
                        if any(
                            g.get("kind") in ("declared-record-invalid", "declared-record-unreadable")
                            for g in part.get("gaps", ())
                        ):
                            has_declared_gap = True
                        sources[src_name] = {"key": None, "contribution": part}
                finally:
                    os.close(t_fd)
        finally:
            os.close(d_fd)

    # 3. Observation stores (<state_dir>/io/obs/<host>/*.ndjson) and journal safety check
    sd_base, sd_parts, sd_check_base = _resolve_state_dir_safe(root, state_dir)
    resolved_state_dir = sd_base.joinpath(*sd_parts) if sd_parts else sd_base
    journal_safe = False

    io_fd, io_dir, io_err = _open_dir_chain_nofollow(
        sd_base, (*sd_parts, "io"), check_base_nofollow=sd_check_base
    )
    if io_err is not None:
        if io_err != "missing":
            sources["unreadable:stores"] = _gap_source(
                "source-unreadable", "repo", "unreadable:stores", io_err
            )
    elif io_fd is not None and io_dir is not None:
        try:
            # Verify calls.ndjson (if present) is a regular non-symlink file via atomic open+fstat.
            j_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            use_dir_fd = os.open in os.supports_dir_fd
            try:
                j_fd = (
                    os.open("calls.ndjson", j_flags, dir_fd=io_fd)
                    if use_dir_fd
                    else os.open(io_dir / "calls.ndjson", j_flags)
                )
            except FileNotFoundError:
                journal_safe = True
            except OSError as exc:
                detail = "irregular" if _is_symlink_open_error(exc) else type(exc).__name__
                sources["unreadable:journal"] = _gap_source(
                    "source-unreadable", "repo", "unreadable:journal", detail
                )
                journal_safe = False
            else:
                try:
                    j_st = os.fstat(j_fd)
                except OSError as exc:
                    sources["unreadable:journal"] = _gap_source(
                        "source-unreadable", "repo", "unreadable:journal", type(exc).__name__
                    )
                    journal_safe = False
                else:
                    if not stat.S_ISREG(j_st.st_mode):
                        sources["unreadable:journal"] = _gap_source(
                            "source-unreadable", "repo", "unreadable:journal", "irregular"
                        )
                        journal_safe = False
                    else:
                        journal_safe = True
                finally:
                    os.close(j_fd)
        finally:
            os.close(io_fd)

        obs_fd, obs_dir, obs_err = _open_dir_chain_nofollow(
            sd_base, (*sd_parts, "io", "obs"), check_base_nofollow=sd_check_base
        )
        if obs_err is not None:
            if obs_err != "missing":
                sources["unreadable:stores"] = _gap_source(
                    "source-unreadable", "repo", "unreadable:stores", obs_err
                )
        elif obs_fd is not None and obs_dir is not None:
            try:
                try:
                    host_names = sorted(os.listdir(obs_fd))
                except OSError as exc:
                    sources["unreadable:stores"] = _gap_source(
                        "source-unreadable", "repo", "unreadable:stores", type(exc).__name__
                    )
                    host_names = []
                for host_name in host_names:
                    if "\x00" in host_name:
                        continue
                    h_fd, h_dir, h_err = _open_dir_chain_nofollow(
                        sd_base,
                        (*sd_parts, "io", "obs", host_name),
                        check_base_nofollow=sd_check_base,
                    )
                    if h_err is not None or h_fd is None or h_dir is None:
                        sources[f"unreadable:store/{host_name}"] = _gap_source(
                            "source-unreadable",
                            "repo",
                            f"unreadable:store/{host_name}",
                            h_err or "irregular",
                        )
                        continue
                    try:
                        try:
                            store_files = sorted(os.listdir(h_fd))
                        except OSError as exc:
                            sources[f"unreadable:store/{host_name}"] = _gap_source(
                                "source-unreadable",
                                "repo",
                                f"unreadable:store/{host_name}",
                                type(exc).__name__,
                            )
                            store_files = []
                        for sname in store_files:
                            if not sname.endswith(".ndjson") or "\x00" in sname:
                                continue
                            src_name = f"store:{host_name}/{sname}"
                            raw_bytes, b_err = _read_regular_bytes_safe(
                                h_dir / sname, dir_fd=h_fd, entry_name=sname
                            )
                            if b_err is not None or raw_bytes is None:
                                sources[f"unreadable:store/{host_name}/{sname}"] = _gap_source(
                                    "source-unreadable",
                                    "repo",
                                    f"unreadable:store/{host_name}/{sname}",
                                    b_err,
                                )
                                continue
                            part = _store_contribution_from_bytes(raw_bytes, src_name)
                            sources[src_name] = {"key": None, "contribution": part}
                    finally:
                        os.close(h_fd)
            finally:
                os.close(obs_fd)

    # When journal_safe is False, pass /dev/null so li.Index never traverses a symlinked state dir.
    index_state_dir = resolved_state_dir if journal_safe else Path("/dev/null")
    index = li.Index(root, index_state_dir, sources)
    return _SafeLineageSnapshot(
        index=index,
        manifest_meta=manifest_meta,
        call_meta=call_meta,
        declared_steps_meta=declared_steps_meta,
        has_manifest_gap=has_manifest_gap,
        has_declared_gap=has_declared_gap,
    )


def _load_manifest_action_metadata(
    repo_root: Path,
) -> tuple[dict[str, dict[str, Any]], _CallMetadataIndex]:
    """Scan ``.living/log/data-lineage/*.json`` safely and return ``(event_meta, call_meta)``."""
    root = crv._root_for_traversal(repo_root)
    root_real = os.path.realpath(root)
    meta_by_event: dict[str, dict[str, Any]] = {}
    call_meta = _CallMetadataIndex()
    m_fd, m_dir, m_err = _open_dir_chain_nofollow(root, (".living", "log", "data-lineage"))
    if m_err is not None or m_fd is None or m_dir is None:
        return meta_by_event, call_meta
    try:
        try:
            names = sorted(os.listdir(m_fd))
        except OSError:
            return meta_by_event, call_meta
        for name in names:
            if name.startswith(".") or not name.endswith(".json") or "\x00" in name:
                continue
            raw_text, r_err = _read_regular_utf8_safe(m_dir / name, dir_fd=m_fd, entry_name=name)
            if r_err is not None or raw_text is None:
                continue
            try:
                doc = json.loads(raw_text)
            except (ValueError, RecursionError):
                continue
            if isinstance(doc, dict):
                _collect_manifest_metadata(doc, name, root, root_real, meta_by_event, call_meta)
    finally:
        os.close(m_fd)
    return meta_by_event, call_meta


# ---------------------------------------------------------------------------
# Lineage index analysis helpers (disk-cache-free, P1-7)
# ---------------------------------------------------------------------------


def _is_direct_edit_write(write: dict[str, Any], index: Any) -> bool:
    """Return True if observed ``write`` came from a direct file-edit tool (not Bash)."""
    if write.get("change") == "edited":
        return True
    tool = write.get("tool")
    if isinstance(tool, str) and tool.strip().lower() in _DIRECT_EDIT_TOOLS:
        return True
    call = write.get("call")
    if call and hasattr(index, "observations"):
        obs = index.observations.get(call)
        if isinstance(obs, dict):
            rec = obs.get("record")
            if isinstance(rec, dict):
                if rec.get("status") == "edit":
                    return True
                rec_tool = rec.get("tool")
                if isinstance(rec_tool, str) and rec_tool.strip().lower() in _DIRECT_EDIT_TOOLS:
                    return True
    return False


def _identity_matches(recorded: Any, disk_identity: dict[str, int]) -> bool:
    if not isinstance(recorded, dict):
        return False
    for key in ("dev", "ino", "size", "mtime_ns", "ctime_ns"):
        val = recorded.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val != disk_identity[key]:
            return False
    return True


def _apply_fresh_disk_status(
    index: Any,
    canonical_path: str,
    writes: list[dict[str, Any]],
    disk_sha256: str,
    disk_identity: dict[str, int],
) -> list[dict[str, Any]]:
    """Combine record-only ``writes`` with OUR fresh ``(disk_sha256, disk_identity)``.

    Completely bypasses ``lineage_index.disk_status`` and ``io_observer``'s hash cache.
    """
    try:
        raw_writes = index.writes_at(canonical_path)
    except Exception:  # noqa: BLE001
        raw_writes = []
    paired = (
        list(zip(writes, raw_writes))
        if len(raw_writes) == len(writes)
        else [(w, None) for w in writes]
    )

    out: list[dict[str, Any]] = []
    for summary, raw in paired:
        cur = dict(summary)
        # 1. Pending observed write resolution strictly by fresh disk_identity + disk_sha256.
        if (
            raw is not None
            and cur.get("sha256") is None
            and cur.get("action") != "deleted"
            and cur.get("evidence") == "observed"
            and raw.get("frame") == "repo"
            and raw.get("path") == canonical_path
            and _identity_matches(raw.get("identity"), disk_identity)
        ):
            resolved_raw = {**raw, "sha256": disk_sha256}
            try:
                rec = index.record_status(resolved_raw)
            except Exception:  # noqa: BLE001
                rec = cur.get("record") or {"status": "unknown", "reasons": ["record-error"]}
            cur["sha256"] = disk_sha256
            cur["hash_origin"] = "query-identity-match"
            cur["record"] = rec

        # 2. Fresh disk comparison (we already proved the regular file exists with disk_sha256).
        action = cur.get("action")
        w_sha = cur.get("sha256")
        rec_dict = cur.get("record") if isinstance(cur.get("record"), dict) else {}
        rec_status = rec_dict.get("status")

        if action == "deleted":
            disk_cmp = "differs"
        elif isinstance(w_sha, str):
            disk_cmp = "match" if w_sha == disk_sha256 else "differs"
        else:
            disk_cmp = "unverified"

        # 3. Headline status combining record_status + our fresh disk comparison.
        if rec_status in ("superseded", "superseded-unverified"):
            status = rec_status
        elif rec_status == "current-in-record":
            if action == "deleted":
                status = "changed-outside-record"
            elif disk_cmp == "match":
                status = "current"
            elif disk_cmp == "differs":
                status = "changed-outside-record"
            else:
                status = "unverified"
        else:
            status = "unknown"
            # Identity-unchanged continuity (matching lineage_index.write_status), using
            # ONLY our freshly verified disk_identity + disk_sha256.
            if (
                raw is not None
                and disk_cmp == "match"
                and cur.get("evidence") == "observed"
                and action != "deleted"
                and isinstance(w_sha, str)
                and not index._background_open()
                and _identity_matches(raw.get("identity"), disk_identity)
            ):
                ident = raw["identity"]
                whole_second = (
                    ident["ctime_ns"] % 1_000_000_000 == 0
                    and ident["mtime_ns"] % 1_000_000_000 == 0
                )
                if not whole_second:
                    status = "current"
                    cur["basis"] = "identity-unchanged-since-write"

        cur["disk"] = disk_cmp
        cur["disk_sha256"] = disk_sha256
        cur["status"] = status
        if (
            raw is not None
            and isinstance(raw.get("identity"), dict)
            and isinstance(raw["identity"].get("mtime_ns"), int)
            and not isinstance(raw["identity"].get("mtime_ns"), bool)
        ):
            cur["_observed_mtime_ns"] = raw["identity"]["mtime_ns"]
        out.append(cur)
    return out


def _maximal_current_writes(writes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return journal-maximal writes (dropping writes provably earlier than another current write).

    When a deterministic script is re-run and produces identical bytes, ``lineage_index``
    leaves both the earlier and later writes with ``status == "current"``. Keeping only
    journal-maximal writes credits the latest run while preserving genuine unordered ties.
    """
    if len(writes) <= 1:
        return list(writes)
    maximal: list[dict[str, Any]] = []
    for idx, w in enumerate(writes):
        has_strictly_later = False
        for jdx, other in enumerate(writes):
            if idx == jdx:
                continue
            if li._before(w.get("journal"), other.get("journal")) is True:
                has_strictly_later = True
                break
        if not has_strictly_later:
            maximal.append(w)
    return maximal or list(writes)


# ---------------------------------------------------------------------------
# Live declared-step input & DVC parameter verification (P1-6)
# ---------------------------------------------------------------------------


def _param_values_equal(a: Any, b: Any) -> bool:
    """Strict type-preserving YAML parameter equality (``1 != 1.0``, ``True != 1``)."""
    return eds.params_equal(a, b)


def _load_yaml_safe_cached(
    rel_path: str,
    repo_root: Path,
    loader: Any,
    yaml_cache: dict[str, tuple[Any, str | None]],
) -> tuple[Any, str | None]:
    """Read and parse a contained regular YAML file safely (pinned ``dir_fd``, ``O_NOFOLLOW | O_NONBLOCK``)."""
    if rel_path in yaml_cache:
        return yaml_cache[rel_path]
    raw_bytes, _ident, err_kind, _err_detail = _read_contained_regular_bytes(rel_path, repo_root)
    if err_kind is not None or raw_bytes is None:
        res: tuple[Any, str | None] = (None, err_kind or "unreadable")
        yaml_cache[rel_path] = res
        return res
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        res = (None, "unreadable")
        yaml_cache[rel_path] = res
        return res
    try:
        parsed = loader(text)
    except Exception:  # noqa: BLE001
        res = (None, "parse-error")
        yaml_cache[rel_path] = res
        return res
    res = (parsed, None)
    yaml_cache[rel_path] = res
    return res


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _is_valid_tool_digest(algo: str, digest: str, *, allow_dir: bool = False) -> bool:
    """Validate hexadecimal syntax and algorithm-specific length (`.dir` only when ``allow_dir=True``)."""
    if algo == "md5":
        body = digest[:-4] if (allow_dir and digest.endswith(".dir")) else digest
        return len(body) == 32 and all(ch in _HEX_CHARS for ch in body)
    if algo == "sha256":
        body = digest[:-4] if (allow_dir and digest.endswith(".dir")) else digest
        return len(body) == 64 and all(ch in _HEX_CHARS for ch in body)
    return False


def _is_snakemake_workflow_script(path: str | None) -> bool:
    """Return True if ``path`` names a Snakefile or `.smk` workflow script."""
    if not isinstance(path, str) or not path:
        return False
    base = posixpath.basename(path)
    return base.lower() == "snakefile" or base.lower().endswith(".smk")


def _stage_tokens_invoke_snakemake(stage_tokens: list[str]) -> bool:
    """Return True iff a single shell stage's command position invokes ``snakemake`` [R17-P2-4]."""
    idx = 0
    n = len(stage_tokens)

    def _skip_assignments(pos: int) -> int:
        while pos < n:
            tok = stage_tokens[pos]
            if "=" in tok:
                name, _, _val = tok.partition("=")
                if name and (name[0].isalpha() or name[0] == "_") and all(
                    ch.isalnum() or ch == "_" for ch in name
                ):
                    pos += 1
                    continue
            break
        return pos

    idx = _skip_assignments(idx)
    while idx < n:
        cmd_base = posixpath.basename(stage_tokens[idx].replace("\\", "/")).lower()
        if cmd_base == "env":
            idx += 1
            while idx < n:
                tok = stage_tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-u", "-C", "--unset", "--chdir") and idx + 1 < n:
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            idx = _skip_assignments(idx)
            continue
        if cmd_base in ("command", "builtin", "nohup", "setsid", "time"):
            idx += 1
            while idx < n and stage_tokens[idx] in ("-p", "--"):
                end = stage_tokens[idx] == "--"
                idx += 1
                if end:
                    break
            continue
        if cmd_base == "exec":
            idx += 1
            while idx < n:
                tok = stage_tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-a" and idx + 1 < n:
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if cmd_base == "nice":
            idx += 1
            while idx < n:
                tok = stage_tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-n" and idx + 1 < n:
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if cmd_base == "timeout":
            idx += 1
            while idx < n:
                tok = stage_tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-s", "--signal", "-k", "--kill-after") and idx + 1 < n:
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            if idx < n:
                idx += 1  # duration
            continue
        if cmd_base in ("stdbuf", "caffeinate"):
            idx += 1
            while idx < n:
                tok = stage_tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-i", "-o", "-e", "-t", "-w", "--input", "--output", "--error") and idx + 1 < n:
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if cmd_base in ("uv", "poetry", "conda", "mamba", "micromamba", "pixi", "pipenv", "pdm", "hatch"):
            # Unwrap `<runner> [opts] run [opts] <cmd>` only when `"run"` is the subcommand.
            sub = idx + 1
            while sub < n and stage_tokens[sub].startswith("-"):
                sub += 1
            if sub < n and stage_tokens[sub] == "run":
                idx = sub + 1
                while idx < n:
                    tok = stage_tokens[idx]
                    if tok == "--":
                        idx += 1
                        break
                    if tok in ("-n", "-p", "--name", "--prefix", "--with", "--python", "-e", "--env") and idx + 1 < n:
                        idx += 2
                        continue
                    if tok.startswith("-"):
                        idx += 1
                        continue
                    break
                continue
        break

    if idx >= n:
        return False
    cmd_base = posixpath.basename(stage_tokens[idx].replace("\\", "/")).lower()
    if cmd_base in ("snakemake", "snakemake.exe"):
        return True
    if re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*(?:[td]{1,2})?)?(?:\.exe)?", cmd_base):
        pos = idx + 1
        while pos < n:
            tok = stage_tokens[pos]
            if tok in ("--", "-") or tok == "-c" or tok.startswith("-c"):
                break
            if tok == "-msnakemake":
                return True
            if tok == "-m":
                return pos + 1 < n and stage_tokens[pos + 1] == "snakemake"
            if tok in ("-W", "-X", "-Q", "--check-hash-based-pycs") and pos + 1 < n:
                pos += 2
                continue
            if tok.startswith("-"):
                pos += 1
                continue
            # First non-option token is the Python script path; do NOT inspect script arguments!
            break
    return False


_split_shell_stages_quote_aware = shell_ast.split_shell_stages_quote_aware


def _bash_cmd_invokes_snakemake(bash_cmd: str | None) -> bool:
    """Return True if a recorded ``bash_cmd`` invokes ``snakemake`` in command position
    (even with a custom `-s` file or `\\<LF>` line continuation, while ignoring script
    arguments, comments like `--label ';'` / `# old; snakemake`, and bare CR) [R21-P3-1, R24-P3-1]."""
    if not isinstance(bash_cmd, str):
        return False
    collapsed_for_prefilter = bash_cmd.replace("\\\n", "")
    if "snakemake" not in collapsed_for_prefilter.lower():
        return False
    for stage_str in _split_shell_stages_quote_aware(bash_cmd):
        try:
            lex = shlex.shlex(stage_str, posix=True)
            lex.whitespace = " \t\n"
            lex.whitespace_split = True
            lex.commenters = ""
            tokens = list(lex)
        except ValueError:
            tokens = [t for t in re.split(r"[ \t\n]+", stage_str) if t]
        if tokens and _stage_tokens_invoke_snakemake(tokens):
            return True
    return False


def _is_snakemake_event(
    ev: dict[str, Any] | None,
    meta: dict[str, Any] | None,
    canon_script_rel: str | None,
) -> bool:
    """Return True if an observed event is a Snakemake invocation (by workflow metadata, runner,
    recorded `bash_cmd`, or Snakefile/`.smk` filename) [R15-P2-3]."""
    if isinstance(ev, dict):
        wf = ev.get("workflow")
        if isinstance(wf, dict) and wf.get("tool") == "snakemake":
            return True
        if _bash_cmd_invokes_snakemake(ev.get("bash_cmd")):
            return True
    if isinstance(meta, dict):
        if meta.get("workflow_tool") == "snakemake" or meta.get("step_runner") == "snakemake":
            return True
        if _bash_cmd_invokes_snakemake(meta.get("bash_cmd")):
            return True
    return _is_snakemake_workflow_script(canon_script_rel)


def _dvc_lock_item_hash(item: dict[str, Any]) -> tuple[dict[str, str] | None, bool, bool]:
    """Extract ``(tool_hash, comparable, is_dir)`` from a ``dvc.lock`` dep/out entry."""
    tool_hash, comparable, is_dir = eds._lock_hash(item)
    if tool_hash is not None:
        if all(_is_valid_tool_digest(k, v, allow_dir=is_dir) for k, v in tool_hash.items()):
            norm = {k: v.lower() if k in ("md5", "sha256") else v for k, v in tool_hash.items()}
            return norm, comparable, is_dir
        return None, True, False
    sha = item.get("sha256")
    if isinstance(sha, str) and _is_valid_tool_digest("sha256", sha, allow_dir=sha.endswith(".dir")):
        if sha.endswith(".dir"):
            return {"sha256": sha.lower()}, True, True
        return {"sha256": sha.lower()}, item.get("hash") in (None, "sha256"), False
    return None, True, False


def _normalize_tool_hash(raw: Any, *, allow_dir: bool = True) -> dict[str, str] | None:
    """Validate an exported ``tool_hash`` mapping ``{algo: digest_str}``."""
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k or not isinstance(v, str) or not v:
            return None
        if k in ("md5", "sha256") and not _is_valid_tool_digest(k, v, allow_dir=allow_dir):
            return None
        out[k] = v.lower() if k in ("md5", "sha256") else v
    return out


def _resolve_dvc_stage_base(
    norm_wf: str,
    step_name: str,
    folder: str,
    repo_root: Path,
    loader: Any,
    yaml_cache: dict[str, tuple[Any, str | None]],
) -> tuple[str | None, str | None]:
    """Resolve stage ``wdir`` relative to repo root from companion ``dvc.yaml`` when present."""
    wf_doc, wf_err = _load_yaml_safe_cached(norm_wf, repo_root, loader, yaml_cache)
    if wf_err == "missing":
        return folder, None
    if wf_err is not None or not isinstance(wf_doc, dict):
        return None, f"dvc-yaml-{wf_err or 'invalid'}"
    wf_stages = wf_doc.get("stages")
    base_name = step_name.split("@", 1)[0]
    stage_def = wf_stages.get(base_name) if isinstance(wf_stages, dict) else None
    if not isinstance(stage_def, dict):
        return None, "dvc-yaml-stage-missing"
    body = stage_def.get("do") if isinstance(stage_def.get("do"), dict) else stage_def
    wdir = body.get("wdir", ".")
    if not isinstance(wdir, str) or "${" in wdir or "\x00" in wdir:
        return None, "wdir-unresolved"
    base = posixpath.normpath(posixpath.join(folder, wdir))
    base = "" if base == "." else base
    if posixpath.isabs(base) or base == ".." or base.startswith("../"):
        return None, "wdir-outside-repository"
    return base, None


def _canonical_repo_rel(
    raw: Any,
    repo_root_real: str | None,
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
) -> str | None:
    """Normalize ``raw`` to a repo-relative POSIX path using the filesystem's canonical case when safe."""
    norm = _normalize_repo_rel_posix(raw)
    if norm is None:
        return None
    if repo_root_real:
        if _path_has_symlink_component(Path(repo_root_real), norm):
            return norm
        spelled = (
            claim_declared_dag._canonical_spelling_cached(repo_root_real, norm, dir_cache)
            if dir_cache is not None
            else io_observer.canonical_spelling(repo_root_real, norm)
        )
        if isinstance(spelled, str) and spelled:
            norm_spelled = _normalize_repo_rel_posix(spelled)
            if norm_spelled is not None:
                return norm_spelled
    return norm


def _safe_strict_lock_path(root: Path, base: str, raw: str) -> tuple[str | None, str | None]:
    """Resolve a `dvc.lock` path without allowing backslashes, leading/trailing whitespace, or control chars."""
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or "\\" in raw
        or "\n" in raw
        or "\r" in raw
        or "\x00" in raw
    ):
        return None, "invalid-path"
    rel, err = _safe_repo_path(root, base, raw)
    if err is not None or rel is None:
        return None, err
    if rel != rel.strip() or "\\" in rel or "\n" in rel or "\r" in rel:
        return None, "invalid-path"
    return rel, None


def _verify_dvc_lock_stage_bindings(
    raw_step: dict[str, Any],
    lock_stage: dict[str, Any],
    base: str,
    repo_root: Path,
    root_real: str,
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
) -> tuple[str, str | None, str | None, dict[str, dict[str, str]] | None, set[str] | None]:
    """Validate stage-wide ``dvc.lock`` ``outs`` and ``deps`` bindings against ``raw_step``."""
    raw_outputs = raw_step.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        return "unverifiable", "exported-outputs-invalid", "declared_param_lock_mismatch", None, None
    exp_outs: dict[str, dict[str, str]] = {}
    for o in raw_outputs:
        if not isinstance(o, dict):
            return "unverifiable", "exported-output-malformed", "declared_param_lock_mismatch", None, None
        raw_o_path = o.get("path")
        if (
            not isinstance(raw_o_path, str)
            or raw_o_path != raw_o_path.strip()
            or "\\" in raw_o_path
            or "\n" in raw_o_path
            or "\r" in raw_o_path
        ):
            return "unverifiable", "exported-output-path-invalid", "declared_param_lock_mismatch", None, None
        out_rel = _canonical_repo_rel(raw_o_path, root_real, dir_cache=dir_cache)
        out_hash = _normalize_tool_hash(o.get("tool_hash"))
        if out_rel is None or out_hash is None:
            return "unverifiable", "exported-output-missing-tool-hash", "declared_param_lock_mismatch", None, None
        if out_rel in exp_outs and exp_outs[out_rel] != out_hash:
            return "unverifiable", "exported-output-duplicate", "declared_param_lock_mismatch", None, None
        exp_outs[out_rel] = out_hash

    lock_outs_raw = lock_stage.get("outs")
    if not isinstance(lock_outs_raw, list) or not lock_outs_raw:
        return "unverifiable", "dvc-lock-outs-missing", "declared_param_lock_mismatch", None, None
    lock_outs: dict[str, dict[str, str]] = {}
    dir_outs: set[str] = set()
    for item in lock_outs_raw:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return "unverifiable", "dvc-lock-out-invalid", "declared_param_lock_mismatch", None, None
        out_rel_raw, out_err = _safe_strict_lock_path(repo_root, base, item["path"])
        if out_err is not None or out_rel_raw is None:
            return "unverifiable", f"dvc-lock-out-{out_err or 'invalid'}", "declared_param_lock_mismatch", None, None
        out_rel = _canonical_repo_rel(out_rel_raw, root_real, dir_cache=dir_cache) or out_rel_raw
        out_hash, out_comparable, out_is_dir = _dvc_lock_item_hash(item)
        if out_hash is None or not out_comparable:
            return "unverifiable", "dvc-lock-output-hash-uncomparable", "declared_param_lock_mismatch", None, None
        if out_is_dir:
            dir_outs.add(out_rel)
        if out_rel in lock_outs and lock_outs[out_rel] != out_hash:
            return "unverifiable", "dvc-lock-output-duplicate", "declared_param_lock_mismatch", None, None
        lock_outs[out_rel] = out_hash

    if lock_outs != exp_outs:
        return "unverifiable", "dvc-lock-outputs-mismatch", "declared_param_lock_mismatch", None, None

    raw_lock_deps = lock_stage.get("deps")
    if raw_lock_deps is not None and not isinstance(raw_lock_deps, list):
        return "unverifiable", "dvc-lock-deps-invalid", "declared_param_lock_mismatch", None, None
    lock_deps: dict[str, dict[str, str]] = {}
    for item in raw_lock_deps or []:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return "unverifiable", "dvc-lock-dep-invalid", "declared_param_lock_mismatch", None, None
        dep_rel_raw, dep_err = _safe_strict_lock_path(repo_root, base, item["path"])
        if dep_err is not None or dep_rel_raw is None:
            return "unverifiable", f"dvc-lock-dep-{dep_err or 'invalid'}", "declared_param_lock_mismatch", None, None
        dep_rel = _canonical_repo_rel(dep_rel_raw, root_real, dir_cache=dir_cache) or dep_rel_raw
        dep_hash, dep_comparable, _dep_is_dir = _dvc_lock_item_hash(item)
        if dep_hash is None or not dep_comparable:
            return "unverifiable", "dvc-lock-dep-hash-uncomparable", "declared_param_lock_mismatch", None, None
        if dep_rel in lock_deps and lock_deps[dep_rel] != dep_hash:
            return "unverifiable", "dvc-lock-dep-duplicate", "declared_param_lock_mismatch", None, None
        lock_deps[dep_rel] = dep_hash

    raw_inputs = raw_step.get("inputs")
    if not isinstance(raw_inputs, list):
        return "unverifiable", "exported-inputs-invalid", "declared_param_lock_mismatch", None, None
    exp_deps: dict[str, dict[str, str]] = {}
    for inp in raw_inputs:
        if not isinstance(inp, dict):
            return "unverifiable", "exported-input-malformed", "declared_param_lock_mismatch", None, None
        hstatus_inp = inp.get("hash_status")
        if isinstance(hstatus_inp, str) and hstatus_inp in ("params-match", "params-changed"):
            continue
        raw_i_path = inp.get("path")
        if (
            not isinstance(raw_i_path, str)
            or raw_i_path != raw_i_path.strip()
            or "\\" in raw_i_path
            or "\n" in raw_i_path
            or "\r" in raw_i_path
        ):
            return "unverifiable", "exported-dep-path-invalid", "declared_param_lock_mismatch", None, None
        inp_rel = _canonical_repo_rel(raw_i_path, root_real, dir_cache=dir_cache)
        inp_hash = _normalize_tool_hash(inp.get("tool_hash"))
        if inp_rel is None or inp_hash is None:
            return "unverifiable", "exported-dep-missing-tool-hash", "declared_param_lock_mismatch", None, None
        if inp_rel in exp_deps and exp_deps[inp_rel] != inp_hash:
            return "unverifiable", "exported-dep-duplicate", "declared_param_lock_mismatch", None, None
        exp_deps[inp_rel] = inp_hash

    if lock_deps != exp_deps:
        return "unverifiable", "dvc-lock-deps-mismatch", "declared_param_lock_mismatch", None, None

    return "ok", None, None, lock_outs, dir_outs


def _get_verified_dvc_dir_manifest_indexed(
    rec: dict[str, Any],
    manifest_cache: dict[
        int,
        tuple[
            str | None,
            dict[str, tuple[str, str | None]] | None,
            dict[str, list[tuple[str, tuple[str, str | None]]]] | None,
            str | None,
        ],
    ]
    | None = None,
) -> tuple[
    str | None,
    dict[str, tuple[str, str | None]] | None,
    dict[str, list[tuple[str, tuple[str, str | None]]]] | None,
    str | None,
]:
    """Parse and cryptographically verify a DVC `.dir` manifest at most once per
    record object and build an O(1) NFC+casefold lookup index over its members."""
    import unicodedata

    cache_key = id(rec)
    if manifest_cache is not None and cache_key in manifest_cache:
        return manifest_cache[cache_key]
    norm_dir, expected_members, err = _parse_verified_dvc_dir_manifest(rec)
    if err is not None or norm_dir is None or expected_members is None:
        res: tuple[
            str | None,
            dict[str, tuple[str, str | None]] | None,
            dict[str, list[tuple[str, tuple[str, str | None]]]] | None,
            str | None,
        ] = (norm_dir, expected_members, None, err)
    else:
        by_fold: dict[str, list[tuple[str, tuple[str, str | None]]]] = defaultdict(list)
        for sub_rel, vals in expected_members.items():
            full_rel = f"{norm_dir}/{sub_rel}"
            by_fold[unicodedata.normalize("NFC", full_rel).casefold()].append((full_rel, vals))
        res = (norm_dir, expected_members, dict(by_fold), None)
    if manifest_cache is not None:
        manifest_cache[cache_key] = res
    return res


def _lookup_verified_dvc_dir_member(
    norm_dir: str,
    expected_members: dict[str, tuple[str, str | None]],
    canon_target: str,
    root_real: str,
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    by_fold: dict[str, list[tuple[str, tuple[str, str | None]]]] | None = None,
) -> tuple[str, str | None] | None:
    """Locate ``canon_target`` uniquely inside a verified DVC `.dir` member map.

    Returns ``(member_md5, member_sha256_or_none)`` on a unique match (exact or
    case/Unicode-canonicalized), or ``None`` when absent or ambiguous.
    """
    import unicodedata

    if by_fold is not None:
        target_fold = unicodedata.normalize("NFC", canon_target).casefold()
        cands = by_fold.get(target_fold)
        if not cands:
            return None
        if len(cands) == 1:
            full_rel, vals = cands[0]
            if full_rel == canon_target:
                return vals
            canon_m = _canonical_repo_rel(full_rel, root_real, dir_cache=dir_cache) or full_rel
            return vals if canon_m == canon_target else None
        matched_fast: list[tuple[str, str | None]] = []
        for full_rel, vals in cands:
            canon_m = (
                full_rel
                if full_rel == canon_target
                else (_canonical_repo_rel(full_rel, root_real, dir_cache=dir_cache) or full_rel)
            )
            if canon_m == canon_target:
                matched_fast.append(vals)
        return matched_fast[0] if len(matched_fast) == 1 else None

    prefix = norm_dir + "/"
    if canon_target.startswith(prefix):
        exact_sub = canon_target[len(prefix):]
        exact = expected_members.get(exact_sub)
        if exact is not None:
            # Verify no other case/Unicode alias also resolves to `canon_target`.
            target_fold = unicodedata.normalize("NFC", canon_target).casefold()
            matches = [exact]
            for sub_rel, vals in expected_members.items():
                if sub_rel == exact_sub:
                    continue
                full_rel = f"{norm_dir}/{sub_rel}"
                if unicodedata.normalize("NFC", full_rel).casefold() != target_fold:
                    continue
                canon_m = _canonical_repo_rel(full_rel, root_real, dir_cache=dir_cache) or full_rel
                if canon_m == canon_target:
                    matches.append(vals)
            return exact if len(matches) == 1 else None

    target_fold = unicodedata.normalize("NFC", canon_target).casefold()
    matched: list[tuple[str, str | None]] = []
    for sub_rel, vals in expected_members.items():
        full_rel = f"{norm_dir}/{sub_rel}"
        if unicodedata.normalize("NFC", full_rel).casefold() != target_fold:
            continue
        canon_member = _canonical_repo_rel(full_rel, root_real, dir_cache=dir_cache) or full_rel
        if canon_member == canon_target:
            matched.append(vals)
    return matched[0] if len(matched) == 1 else None


def _resolve_verified_dvc_dir_output_member(
    raw_step: dict[str, Any],
    canon_table: str,
    lock_dir_outs: dict[str, dict[str, str]],
    root_real: str,
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve ``canon_table`` as a cryptographically `.dir`-verified member of a DVC directory output.

    Returns ``(dir_out, member_md5, None)`` iff ``canon_table`` is a strict child of a unique
    directory output in ``lock_dir_outs``, the matching exported ``raw_step["outputs"]`` record
    has the exact same `.dir` ``tool_hash``, its exported ``members`` cryptographically match
    that `.dir` MD5 manifest, and ``canon_table`` matches a unique verified member.
    Otherwise returns ``(None, None, reason)`` (fail-closed).
    """
    matching_dirs = [d for d in lock_dir_outs if canon_table.startswith(d + "/")]
    if len(matching_dirs) != 1:
        return None, None, "dvc-lock-output-missing"
    dir_out = matching_dirs[0]
    lock_th = lock_dir_outs[dir_out]

    raw_outputs = raw_step.get("outputs")
    if not isinstance(raw_outputs, list):
        return None, None, "dvc-lock-output-missing"
    exp_idx_key = ("exp_dir_outputs_by_canon", id(raw_step))
    exp_by_canon = (
        stage_binding_cache.get(exp_idx_key) if stage_binding_cache is not None else None
    )
    if exp_by_canon is None:
        exp_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ro in raw_outputs:
            if not isinstance(ro, dict):
                continue
            ro_c = _canonical_repo_rel(ro.get("path"), root_real, dir_cache=dir_cache) or _normalize_repo_rel_posix(ro.get("path"))
            if ro_c is not None:
                exp_map[ro_c].append(ro)
        exp_by_canon = dict(exp_map)
        if stage_binding_cache is not None:
            stage_binding_cache[exp_idx_key] = exp_by_canon
    exp_dir_recs = exp_by_canon.get(dir_out, ())
    if len(exp_dir_recs) != 1:
        return None, None, "dvc-lock-output-missing"
    dir_rec = exp_dir_recs[0]
    exp_th = _normalize_tool_hash(dir_rec.get("tool_hash"), allow_dir=True)
    if exp_th is None or exp_th != lock_th:
        return None, None, "dvc-lock-output-superseded"

    norm_dir, expected_members, by_fold, manifest_err = (
        _get_verified_dvc_dir_manifest_indexed(dir_rec, dir_manifest_cache)
    )
    if manifest_err is not None or norm_dir is None or expected_members is None:
        return None, None, "dvc-lock-output-missing"

    found = _lookup_verified_dvc_dir_member(
        norm_dir,
        expected_members,
        canon_table,
        root_real,
        dir_cache=dir_cache,
        by_fold=by_fold,
    )
    if found is None:
        return None, None, "dvc-lock-output-missing"
    return dir_out, found[0], None


def _verify_dvc_lock_outs_and_deps(
    raw_step: dict[str, Any],
    lock_stage: dict[str, Any],
    base: str,
    norm_table: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
    verify_table_output: bool = True,
) -> tuple[str, str | None, str | None]:
    """Verify ALL ``dvc.lock`` ``outs`` and ``deps`` match ``raw_step`` and live ``norm_table``.

    Checks BOTH ``outs`` AND ``deps`` binding (and raw-byte ``comparable=True`` on every entry)
    before comparing live disk bytes of ``norm_table`` against ``dvc.lock`` (when
    ``verify_table_output`` is True; upstream chain hops set ``verify_table_output=False``
    because per-output verification already ran before reusable stage-wide input checks).
    Returns ``("ok", None, None)``, ``("drifted", reason, code)``, or ``("unverifiable", reason, code)``.
    """
    root_real = os.path.realpath(repo_root)
    canon_table = _canonical_repo_rel(norm_table, root_real, dir_cache=dir_cache) or norm_table

    bind_key = (raw_step.get("event_id") or id(raw_step), id(lock_stage), base)
    cached_bind = stage_binding_cache.get(bind_key) if stage_binding_cache is not None else None
    if cached_bind is None:
        cached_bind = _verify_dvc_lock_stage_bindings(
            raw_step, lock_stage, base, repo_root, root_real, dir_cache=dir_cache
        )
        if stage_binding_cache is not None:
            stage_binding_cache[bind_key] = cached_bind
    b_status, b_reason, b_code, lock_outs, dir_outs = cached_bind
    if b_status != "ok" or lock_outs is None or dir_outs is None:
        return b_status, b_reason, b_code
    if not verify_table_output:
        return "ok", None, None

    if canon_table in dir_outs:
        lock_out_hash = lock_outs.get(canon_table)
        if not lock_out_hash or len(lock_out_hash) != 1:
            return "unverifiable", "dvc-lock-output-missing", "declared_param_lock_mismatch"
        algo, expected_lock_digest = next(iter(lock_out_hash.items()))
        if algo != "md5" or not expected_lock_digest.endswith(".dir"):
            return "unverifiable", f"dvc-lock-unsupported-algo:{algo}", "declared_param_lock_mismatch"
        dmd5_key = ("live_dir_md5", canon_table, expected_lock_digest.lower())
        dir_res = (
            stage_binding_cache.get(dmd5_key) if stage_binding_cache is not None else None
        )
        if dir_res is None:
            dir_res = _verify_live_dvc_dir_md5(
                canon_table, expected_lock_digest, repo_root, hash_cache
            )
            if stage_binding_cache is not None:
                stage_binding_cache[dmd5_key] = dir_res
        if dir_res == "matches":
            return "ok", None, None
        if dir_res == "missing":
            return "drifted", "dvc-lock-output-missing-on-disk", "declared_output_drifted"
        if dir_res == "drifted":
            return "drifted", "dvc-lock-output-drifted", "declared_output_drifted"
        return "unverifiable", "dvc-lock-output-dir-unverified", "declared_param_lock_mismatch"
    if canon_table not in lock_outs:
        lock_dir_outs = {d: lock_outs[d] for d in dir_outs if d in lock_outs}
        _dir_out, member_md5, dir_err = _resolve_verified_dvc_dir_output_member(
            raw_step,
            canon_table,
            lock_dir_outs,
            root_real,
            dir_cache=dir_cache,
            stage_binding_cache=stage_binding_cache,
            dir_manifest_cache=dir_manifest_cache,
        )
        if dir_err is not None or member_md5 is None:
            return "unverifiable", dir_err or "dvc-lock-output-missing", "declared_param_lock_mismatch"
        algo = "md5"
        expected_lock_digest = member_md5
    else:
        lock_out_hash = lock_outs[canon_table]
        algo, expected_lock_digest = next(iter(lock_out_hash.items()))
    if algo not in ("md5", "sha256"):
        return "unverifiable", f"dvc-lock-unsupported-algo:{algo}", "declared_param_lock_mismatch"
    live_digest, _live_ident, live_err_kind, _live_err_detail = (
        hash_cache.digest_with_identity_contained(canon_table, repo_root, algo=algo)
    )
    if live_err_kind == "missing":
        return "drifted", "dvc-lock-output-missing-on-disk", "declared_output_drifted"
    if live_err_kind is not None or live_digest is None:
        return (
            "unverifiable",
            f"dvc-lock-output-{live_err_kind or 'unreadable'}",
            "declared_param_lock_mismatch",
        )
    if live_digest.lower() != expected_lock_digest.lower():
        return "drifted", "dvc-lock-output-drifted", "declared_output_drifted"
    return "ok", None, None


def _verify_dvc_lock_params_match(
    raw_step: dict[str, Any],
    lock_stage: dict[str, Any],
    base: str,
    repo_root: Path,
    root_real: str,
) -> bool:
    """Return True iff live ``dvc.lock`` ``params`` match ``raw_step``'s exported param inputs + fingerprints."""
    raw_inputs = raw_step.get("inputs")
    if not isinstance(raw_inputs, list):
        return False
    exp_params: dict[str, str | None] = {}
    for inp in raw_inputs:
        if not isinstance(inp, dict):
            return False
        hstatus_inp = inp.get("hash_status")
        if isinstance(hstatus_inp, str) and hstatus_inp in ("params-match", "params-changed"):
            p_rel = _canonical_repo_rel(inp.get("path"), root_real)
            if p_rel is None:
                return False
            fp = _normalize_sha256(inp.get("params_sha256"))
            if fp is None:
                return False
            if p_rel in exp_params and exp_params[p_rel] != fp:
                return False
            exp_params[p_rel] = fp

    lock_params = lock_stage.get("params")
    if not exp_params:
        return lock_params is None or lock_params == {}
    if not isinstance(lock_params, dict):
        return False
    lock_map: dict[str, dict[str, Any]] = {}
    for params_key, tracked_val in lock_params.items():
        if not isinstance(params_key, str) or not isinstance(tracked_val, dict):
            return False
        resolved_raw, res_err = _safe_strict_lock_path(repo_root, base, params_key)
        if res_err is not None or resolved_raw is None:
            return False
        resolved_rel = _canonical_repo_rel(resolved_raw, root_real) or resolved_raw
        if resolved_rel in lock_map:
            return False
        lock_map[resolved_rel] = tracked_val
    if set(lock_map.keys()) != set(exp_params.keys()):
        return False
    for p_rel, exp_fp in exp_params.items():
        try:
            actual_fp = eds.params_fingerprint(lock_map[p_rel])
        except (ValueError, RecursionError):
            return False
        if actual_fp != exp_fp:
            return False
    return True


def _dvc_lock_proves_comparable_hash(
    raw_step: dict[str, Any] | None,
    table_rel: str | None,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]] | None,
) -> bool:
    """Return True iff live ``dvc.lock`` binds to ``raw_step`` and proves plain-byte ``hash: md5``."""
    if not isinstance(raw_step, dict) or raw_step.get("tool") != "dvc" or not table_rel or yaml_cache is None:
        return False
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name:
        return False
    loader = eds._yaml_loader()
    if loader is None:
        return False
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return False
    locked_stages = lock_doc.get("stages")
    lock_stage = locked_stages.get(step_name) if isinstance(locked_stages, dict) else None
    if not isinstance(lock_stage, dict):
        return False
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return False
    od_verdict, _od_reason, _od_code = _verify_dvc_lock_outs_and_deps(
        raw_step, lock_stage, base, table_rel, repo_root, hash_cache
    )
    return od_verdict == "ok"


def _check_live_dvc_output_drift(
    raw_step: dict[str, Any],
    table_rel: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
) -> tuple[str, str | None, str | None]:
    """Check whether live ``dvc.lock`` still binds to ``raw_step`` while ``table_rel`` drifted on disk.

    Returns ``("drifted", reason, "declared_output_drifted")`` ONLY when live ``dvc.lock`` proves
    ``outs``, ``deps``, AND ``params`` still belong to ``raw_step`` and ``table_rel``'s bytes on disk
    disagree with ``dvc.lock``. Otherwise returns ``("unverifiable", reason, code)``.
    """
    if raw_step.get("tool") != "dvc":
        return "unverifiable", "non-dvc-step", "declared_write_unverified"
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name or not table_rel:
        return "unverifiable", "missing-workflow-metadata", "declared_write_unverified"
    loader = eds._yaml_loader()
    if loader is None:
        return "unverifiable", "no-yaml-loader", "declared_write_unverified"
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return "unverifiable", f"dvc-lock-{lock_err or 'invalid'}", "declared_write_unverified"
    locked_stages = lock_doc.get("stages")
    lock_stage = locked_stages.get(step_name) if isinstance(locked_stages, dict) else None
    if not isinstance(lock_stage, dict):
        return "unverifiable", "dvc-lock-stage-missing", "declared_write_unverified"
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return "unverifiable", base_err or "dvc-yaml-invalid", "declared_write_unverified"
    od_verdict, od_reason, od_code = _verify_dvc_lock_outs_and_deps(
        raw_step, lock_stage, base, table_rel, repo_root, hash_cache
    )
    if od_verdict != "drifted":
        return "unverifiable", od_reason or "dvc-lock-not-drifted", "declared_write_unverified"
    root_real = os.path.realpath(repo_root)
    if not _verify_dvc_lock_params_match(raw_step, lock_stage, base, repo_root, root_real):
        return "unverifiable", "dvc-lock-params-unmatched", "declared_write_unverified"
    return "drifted", od_reason or "dvc-lock-output-drifted", od_code or "declared_output_drifted"


def _dvc_lock_superseded_and_matches_disk(
    raw_step: dict[str, Any],
    table_rel: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
) -> bool:
    """Return True iff live ``dvc.lock`` updated ``table_rel`` to a newer comparable hash matching disk.

    [R11-P2-3] When a stale export recorded `changed-since-run` against an older lock hash A, and
    the user subsequently ran DVC so live `dvc.lock` now records B matching disk bytes, return True
    so the stale export degrades to `unverified` instead of emitting a false contradiction.
    """
    if raw_step.get("tool") != "dvc":
        return False
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name or not table_rel:
        return False
    loader = eds._yaml_loader()
    if loader is None:
        return False
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return False
    locked_stages = lock_doc.get("stages")
    lock_stage = locked_stages.get(step_name) if isinstance(locked_stages, dict) else None
    if not isinstance(lock_stage, dict):
        return False
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return False

    root_real = os.path.realpath(repo_root)
    canon_table = _canonical_repo_rel(table_rel, root_real) or table_rel
    raw_outputs = raw_step.get("outputs")
    if not isinstance(raw_outputs, list):
        return False
    exp_matches = [
        o
        for o in raw_outputs
        if isinstance(o, dict) and _canonical_repo_rel(o.get("path"), root_real) == canon_table
    ]
    if len(exp_matches) != 1:
        return False
    exp_out_hash = _normalize_tool_hash(exp_matches[0].get("tool_hash"))

    lock_outs_raw = lock_stage.get("outs")
    if not isinstance(lock_outs_raw, list):
        return False
    lock_matches: list[tuple[dict[str, str], bool]] = []
    for item in lock_outs_raw:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        out_rel_raw, out_err = _safe_strict_lock_path(repo_root, base, item["path"])
        if out_err is not None or out_rel_raw is None:
            continue
        out_rel = _canonical_repo_rel(out_rel_raw, root_real) or out_rel_raw
        if out_rel != canon_table:
            continue
        out_hash, out_comparable, out_is_dir = _dvc_lock_item_hash(item)
        if out_hash is None or not out_comparable or out_is_dir:
            return False
        lock_matches.append((out_hash, out_comparable))
    if len(lock_matches) != 1:
        return False
    lock_hash = lock_matches[0][0]
    if exp_out_hash is not None and lock_hash == exp_out_hash:
        return False
    algo, expected_digest = next(iter(lock_hash.items()))
    if algo not in ("md5", "sha256"):
        return False
    live_digest, _ident, err_kind, _detail = hash_cache.digest_with_identity_contained(
        canon_table, repo_root, algo=algo
    )
    return err_kind is None and live_digest is not None and live_digest.lower() == expected_digest.lower()


def _verify_dvc_params_live(
    raw_step: dict[str, Any],
    param_input: dict[str, Any],
    table_rel: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
    verify_table_output: bool = True,
) -> tuple[str, str | None, str | None]:
    """Live read-only verification of a DVC ``params-match``/``params-changed`` input against ``dvc.lock`` + param file.

    Before trusting ``dvc.lock``'s ``stages[step_name]["params"]``, proves that ``dvc.lock``
    belongs to the EXACT same run as ``raw_step`` and the live bytes of ``table_rel`` on disk:
      1. ALL ``dvc.lock`` ``outs`` entries EXACTLY match ALL ``raw_step["outputs"]`` ``tool_hash``
         entries, AND ``norm_table``'s live computed hash on disk matches ``dvc.lock``.
      2. ALL ``dvc.lock`` ``deps`` hash entries EXACTLY match ``raw_step["inputs"]``'s non-param
         ``tool_hash`` entries.
      3. ``dvc.lock``'s tracked parameter dict for ``param_input["path"]`` matches the exported
         ``params_sha256`` canonical fingerprint (binding the lock's parameter values to the export).

    Returns ``(verdict, reason, code)`` where ``verdict`` is ``"verified"``, ``"drifted"``,
    or ``"unverifiable"``.
    """
    if raw_step.get("tool") != "dvc":
        return "unverifiable", "non-dvc-params-match", "declared_param_unverifiable"
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    param_path_raw = str(param_input.get("path") or "")
    norm_param = _normalize_repo_rel_posix(param_path_raw)
    norm_table = _normalize_repo_rel_posix(table_rel)
    if not norm_wf or not isinstance(step_name, str) or not step_name or not norm_param or not norm_table:
        return "unverifiable", "missing-workflow-metadata", "declared_param_unverifiable"

    has_params_fp = "params_sha256" in param_input and param_input.get("params_sha256") is not None
    exp_params_sha256 = _normalize_sha256(param_input.get("params_sha256"))
    if has_params_fp and exp_params_sha256 is None:
        return "unverifiable", "declared-param-fingerprint-invalid", "declared_param_unverifiable"

    loader = eds._yaml_loader()
    if loader is None:
        return "unverifiable", "no-yaml-loader", "declared_param_unverifiable"

    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return "unverifiable", f"dvc-lock-{lock_err or 'invalid'}", "declared_param_unverifiable"

    locked_stages = lock_doc.get("stages")
    if not isinstance(locked_stages, dict):
        return "unverifiable", "dvc-lock-no-stages", "declared_param_unverifiable"
    lock_stage = locked_stages.get(step_name)
    if not isinstance(lock_stage, dict):
        return "unverifiable", "dvc-lock-stage-missing", "declared_param_unverifiable"
    lock_params = lock_stage.get("params")
    if not isinstance(lock_params, dict) or not lock_params:
        return "unverifiable", "dvc-lock-params-missing", "declared_param_unverifiable"

    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return "unverifiable", base_err or "dvc-yaml-invalid", "declared_param_unverifiable"

    # Checks 1 & 2: bind ALL dvc.lock `outs` and `deps` to exported `raw_step` and live `norm_table`.
    od_verdict, od_reason, od_code = _verify_dvc_lock_outs_and_deps(
        raw_step,
        lock_stage,
        base,
        norm_table,
        repo_root,
        hash_cache,
        dir_cache=dir_cache,
        stage_binding_cache=stage_binding_cache,
        dir_manifest_cache=dir_manifest_cache,
        verify_table_output=verify_table_output,
    )
    if od_verdict != "ok":
        return od_verdict, od_reason, od_code

    raw_inputs = raw_step.get("inputs") or []

    # Check 3 (R4-P2-1 + R10-P2-1): verify dvc.lock's ENTIRE tracked parameter file set matches
    # the exported step's parameter inputs using filesystem-canonical paths on case-insensitive FS.
    root_real = os.path.realpath(repo_root)
    canon_param = _canonical_repo_rel(norm_param, root_real) or norm_param
    lock_param_map: dict[str, dict[str, Any]] = {}
    for params_key, tracked_val in lock_params.items():
        if not isinstance(params_key, str) or not isinstance(tracked_val, dict):
            return "unverifiable", "dvc-lock-param-key-invalid", "declared_param_unverifiable"
        resolved_raw, res_err = _safe_strict_lock_path(repo_root, base, params_key)
        if res_err is not None or resolved_raw is None:
            return "unverifiable", f"dvc-lock-param-{res_err or 'invalid'}", "declared_param_lock_mismatch"
        resolved_rel = _canonical_repo_rel(resolved_raw, root_real) or resolved_raw
        if resolved_rel in lock_param_map:
            return "unverifiable", "dvc-lock-param-duplicate", "declared_param_lock_mismatch"
        lock_param_map[resolved_rel] = tracked_val

    exp_param_paths: set[str] = set()
    for inp in raw_inputs:
        if not isinstance(inp, dict):
            return "unverifiable", "exported-input-malformed", "declared_param_lock_mismatch"
        hstatus_inp = inp.get("hash_status")
        if isinstance(hstatus_inp, str) and hstatus_inp in ("params-match", "params-changed"):
            p_rel = _canonical_repo_rel(inp.get("path"), root_real)
            if p_rel is None:
                return "unverifiable", "exported-param-path-invalid", "declared_param_lock_mismatch"
            exp_param_paths.add(p_rel)

    if set(lock_param_map.keys()) != exp_param_paths:
        return "unverifiable", "dvc-lock-params-set-mismatch", "declared_param_lock_mismatch"
    if canon_param not in lock_param_map:
        return "unverifiable", "dvc-lock-param-file-missing", "declared_param_unverifiable"
    tracked = lock_param_map[canon_param]

    # Check 4 (R3-P1-3 + R4-P2-2 + R9-P2-3): bind dvc.lock's tracked params to the exported
    # params_sha256 fingerprint BEFORE using dvc.lock's tracked params to assert live drift
    # (a legacy export lacking params_sha256 cannot prove a replacement lock belongs to the run).
    if exp_params_sha256 is None:
        return "unverifiable", "declared-param-fingerprint-absent", "declared_param_unverifiable"
    try:
        actual_params_sha256 = eds.params_fingerprint(tracked)
    except (ValueError, RecursionError):
        return "unverifiable", "dvc-lock-param-cyclic", "declared_param_unverifiable"
    if actual_params_sha256 != exp_params_sha256:
        return "unverifiable", "dvc-lock-params-fingerprint-mismatch", "declared_param_lock_mismatch"

    # Check parameter file on disk right now against the fingerprint-bound dvc.lock params.
    param_doc, param_err = _load_yaml_safe_cached(norm_param, repo_root, loader, yaml_cache)
    if param_err == "missing":
        return "drifted", "params-file-missing", "declared_param_drifted"
    if param_err is not None:
        return "unverifiable", f"params-file-{param_err}", "declared_param_unverifiable"

    for key, expected in tracked.items():
        if not isinstance(key, str):
            return "unverifiable", "invalid-param-key", "declared_param_unverifiable"
        actual = eds._lookup(param_doc, key)
        if actual is eds._MISSING:
            return "drifted", f"param-changed:{key}", "declared_param_drifted"
        try:
            same = _param_values_equal(actual, expected)
        except (ValueError, RecursionError):
            return "unverifiable", "dvc-lock-param-cyclic", "declared_param_unverifiable"
        if not same:
            return "drifted", f"param-changed:{key}", "declared_param_drifted"

    return "verified", None, None


def _has_malformed_tool_hash(rec: dict[str, Any], *, allow_dir: bool = False) -> bool:
    """Return True when ``rec`` carries a non-null ``tool_hash`` that fails digest validation."""
    raw_th = rec.get("tool_hash")
    return raw_th is not None and _normalize_tool_hash(raw_th, allow_dir=allow_dir) is None


def _finite_float(val: Any) -> float | None:
    """Convert JSON int/float (excluding bool) to a finite float, or None on overflow/NaN/Inf [R18-P2-4]."""
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (OverflowError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _rec_has_timing_bound(rec: dict[str, Any]) -> bool:
    """Return True when ``rec`` carries a finite numeric ``expected_mtime`` or ``not_after_mtime``."""
    for key in ("expected_mtime", "not_after_mtime"):
        if _finite_float(rec.get(key)) is not None:
            return True
    return False


def _parse_iso_epoch_window(raw: Any) -> tuple[float, float, bool] | None:
    """Parse a timezone-aware ISO-8601 timestamp into ``(lo, hi, is_whole_second)`` UTC epoch seconds.

    Whole-second timestamps (e.g. ``io_observer``'s ``%Y-%m-%dT%H:%M:%SZ``) are truncated to
    integer seconds, so they represent the half-open interval ``[ts, ts + 1.0)``; sub-second
    timestamps represent the exact instant ``(ts, ts, False)`` [R18-P2-2, R19-P2-1].
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    has_fractional = "." in text
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None:
        return None
    ts = dt.timestamp()
    if not math.isfinite(ts):
        return None
    return (ts, ts, False) if has_fractional else (ts, ts + 1.0, True)


def _snakemake_export_superseded_by_observed(
    raw_step: dict[str, Any],
    table_rel: str,
    repo_root: Path,
    root_real: str,
    hash_cache: _FileHashCache,
    write: dict[str, Any] | None,
) -> bool:
    """Return True iff ``write`` proves a strictly newer Snakemake rerun superseded ``raw_step``.

    [R15-P2-2 + R17-P2-2 + R18-P2-2 + R19-P2-1] Requires ALL THREE:
      1. ``write._observed_mtime_ns`` matches the live disk mtime (not a later `touch`), AND
      2. ``obs_mtime > expected_mtime + _MTIME_SLACK`` (output mtime is strictly newer than the
         exported run's `endtime`, rejecting backdated earlier observations), AND
      3. ``write.observed_at`` does not precede ``expected_mtime``: for whole-second observer
         timestamps representing the half-open interval ``[obs_lo, obs_lo + 1.0)``, rejects
         earlier seconds (``obs_hi <= expected_mtime + _MTIME_SLACK``) AND rejects file mtimes at
         or past the excluded upper endpoint (``obs_mtime >= obs_hi``).
    """
    if write is None or not isinstance(raw_step, dict) or raw_step.get("tool") != "snakemake":
        return False
    outs = raw_step.get("outputs")
    if not isinstance(outs, list):
        return False
    canon_table = _canonical_repo_rel(table_rel, root_real) or table_rel
    matching = [
        ro
        for ro in outs
        if isinstance(ro, dict) and _canonical_repo_rel(ro.get("path"), root_real) == canon_table
    ]
    if len(matching) != 1:
        return False
    exp_f = _finite_float(matching[0].get("expected_mtime"))
    if exp_f is None:
        return False
    obs_win = _parse_iso_epoch_window(write.get("observed_at"))
    if obs_win is None:
        return False
    obs_lo, obs_hi, is_whole_sec = obs_win
    if obs_hi <= exp_f + eds._MTIME_SLACK:
        return False
    obs_mtime_ns = write.get("_observed_mtime_ns")
    if not isinstance(obs_mtime_ns, int) or isinstance(obs_mtime_ns, bool):
        return False
    _sha, live_ident, err_kind, _detail = hash_cache.digest_with_identity_contained(
        canon_table, repo_root, algo="sha256"
    )
    if err_kind is not None or live_ident is None:
        return False
    if obs_mtime_ns != live_ident["mtime_ns"]:
        return False
    obs_mtime = obs_mtime_ns / 1_000_000_000.0
    if obs_mtime <= exp_f + eds._MTIME_SLACK:
        return False
    # [R19-P2-1 + R20-P3-2] Enforce strict half-open upper bound `< obs_hi` in exact integer
    # nanoseconds for whole-second observations (`00:00:10Z` accepts `10.999999999Z` without float
    # rounding and excludes `11.000000000Z`), and `<= obs_hi + slack` for fractional observations.
    if is_whole_sec:
        obs_hi_ns = int(round(obs_hi)) * 1_000_000_000
        if obs_mtime_ns >= obs_hi_ns:
            return False
    elif obs_mtime > obs_hi + eds._MTIME_SLACK:
        return False
    return True


def _check_declared_step_output_mtime(
    raw_step: dict[str, Any],
    table_rel: str,
    repo_root: Path,
    root_real: str,
    hash_cache: _FileHashCache,
    write: dict[str, Any] | None = None,
) -> str | None:
    """Check persisted ``expected_mtime`` for ``table_rel`` on ``raw_step``.

    Returns ``"drifted"`` if live mtime disagrees with ``expected_mtime`` and ``write`` does not
    prove a strictly newer observed rerun at that exact live mtime, else ``None``.
    """
    if _snakemake_export_superseded_by_observed(
        raw_step, table_rel, repo_root, root_real, hash_cache, write
    ):
        return None
    outs = raw_step.get("outputs")
    if not isinstance(outs, list):
        return None
    canon_table = _canonical_repo_rel(table_rel, root_real) or table_rel
    matching = [
        ro
        for ro in outs
        if isinstance(ro, dict) and _canonical_repo_rel(ro.get("path"), root_real) == canon_table
    ]
    if len(matching) != 1:
        return None
    exp_f = _finite_float(matching[0].get("expected_mtime"))
    if exp_f is None:
        return None
    _sha, live_ident, err_kind, _detail = hash_cache.digest_with_identity_contained(
        canon_table, repo_root, algo="sha256"
    )
    if err_kind is not None or live_ident is None:
        return None
    live_mtime = live_ident["mtime_ns"] / 1_000_000_000.0
    if abs(live_mtime - exp_f) <= eds._MTIME_SLACK:
        return None
    return "drifted"


def _live_file_matches_declared_record(
    rec: dict[str, Any],
    norm_path: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    *,
    step_tool: str | None = None,
    raw_step: dict[str, Any] | None = None,
    table_rel: str | None = None,
    yaml_cache: dict[str, tuple[Any, str | None]] | None = None,
) -> str | None:
    """Check whether live bytes and timing of ``norm_path`` match a declared file record.

    Soundness guarantees (R10-P1-3, R11-P2-6, R14-P2-3, R15-P2-6):
      - A ``recorded`` entry created by ``export_declared_steps._reverify`` carries a previously
        proven SHA-256 and ``hash_status`` (``"matches-run"`` -> ``"tool-verified"``,
        ``"at-export"`` -> ``"at-export"``), and still enforces any persisted ``expected_mtime`` /
        ``not_after_mtime`` timing bounds before accepting restoration.
      - Without ``recorded``, Snakemake records never promote to ``"tool-verified"``:
        - When persisted timing bounds (``expected_mtime`` / ``not_after_mtime``) are present, live
          mtime is re-checked against those bounds (and any valid flat-file ``tool_hash`` SHA-256),
          clearing restored timing to ``"at-export"`` (``unverified``) while keeping live timing or
          byte mismatches as drift contradictions.
        - On legacy Snakemake records lacking persisted timing bounds, valid flat-file ``tool_hash``
          mismatches remain drift contradictions, while records with no independent byte proof of
          drift degrade to ``"at-export"`` (``unverified``).
      - Without ``recorded``, DVC ``tool_hash`` promotes to ``"tool-verified"`` ONLY when raw-byte
        comparability is proven: explicit ``tool_hash_comparable is True``, a non-mtime
        ``changed-since-run`` DVC export, or a bound live ``dvc.lock`` carrying ``hash: md5``. DVC 2
        normalized MD5s (``tool_hash_comparable is False``) and legacy ``missing`` exports with no
        bound live lock degrade to ``"at-export"`` so ``strict`` never accepts unproven bytes.
    """
    recorded = rec.get("recorded")
    if isinstance(recorded, dict):
        rec_sha = _normalize_sha256(recorded.get("sha256"))
        rec_status = recorded.get("hash_status")
        if rec_sha is not None and rec_status in ("matches-run", "at-export"):
            cur_sha, cur_ident, err_kind, _detail = hash_cache.digest_with_identity_contained(
                norm_path, repo_root, algo="sha256"
            )
            if err_kind is None and cur_sha is not None:
                if cur_sha != rec_sha:
                    return "drifted"
                # [R14-P2-3] Also enforce persisted Snakemake timing bounds before accepting a
                # restored `recorded` digest (bytes restored with a later mtime still drifted!).
                if cur_ident is not None:
                    live_mtime = cur_ident["mtime_ns"] / 1_000_000_000.0
                    exp_f = _finite_float(rec.get("expected_mtime"))
                    if exp_f is not None:
                        if abs(live_mtime - exp_f) > eds._MTIME_SLACK:
                            return "drifted"
                    not_after_f = _finite_float(rec.get("not_after_mtime"))
                    if not_after_f is not None:
                        if live_mtime > not_after_f + eds._MTIME_SLACK:
                            return "drifted"
                return "tool-verified" if rec_status == "matches-run" else "at-export"
            return None

    # [R10-P2-2 + R11-P2-6] Snakemake records without a previously proven `recorded` digest:
    # NEVER promote to `"tool-verified"`; re-check persisted timing bounds (`expected_mtime` /
    # `not_after_mtime`) and any `tool_hash` sha256 so restored mtime clears false contradictions
    # (`"at-export"` -> `unverified`), while live byte/mtime violations stay contradictions.
    if step_tool == "snakemake":
        if rec.get("hash_status") != "changed-since-run":
            return None
        live_sha, live_ident, err_kind, _detail = hash_cache.digest_with_identity_contained(
            norm_path, repo_root, algo="sha256"
        )
        if err_kind is not None or live_sha is None or live_ident is None:
            return None
        sm_tool_hash = _normalize_tool_hash(rec.get("tool_hash"), allow_dir=False)
        if sm_tool_hash is not None and "sha256" in sm_tool_hash:
            if live_sha.lower() != sm_tool_hash["sha256"].lower():
                return None
        live_mtime = live_ident["mtime_ns"] / 1_000_000_000.0
        exp_f = _finite_float(rec.get("expected_mtime"))
        if exp_f is not None:
            return "at-export" if abs(live_mtime - exp_f) <= eds._MTIME_SLACK else None
        not_after_f = _finite_float(rec.get("not_after_mtime"))
        if not_after_f is not None:
            return "at-export" if live_mtime <= not_after_f + eds._MTIME_SLACK else None
        # Timing bound unavailable and no independent byte mismatch vs tool_hash -> degrade to
        # `unverified` (`at-export`), never certifying `strict` and never falsely contradicting.
        return "at-export"

    if step_tool != "dvc":
        return None

    tool_hash = _normalize_tool_hash(rec.get("tool_hash"), allow_dir=False)
    if tool_hash is None or len(tool_hash) != 1:
        return None
    algo, expected_digest = next(iter(tool_hash.items()))
    if algo not in ("md5", "sha256") or expected_digest.endswith(".dir"):
        return None

    live_digest, _ident, err_kind, _detail = hash_cache.digest_with_identity_contained(
        norm_path, repo_root, algo=algo
    )
    if err_kind is not None or live_digest is None:
        return None

    # [R10-P1-3 + R12-P2-2] Determine raw-byte comparability before deciding between
    # `"tool-verified"` / `"drifted"` (proven comparable) vs `"at-export"` / `None` (incomparable).
    explicit_comp = rec.get("tool_hash_comparable")
    is_comparable = (
        explicit_comp is True
        or (
            explicit_comp is None
            and rec.get("hash_status") == "changed-since-run"
            and rec.get("drift_reason") != "mtime-changed"
        )
        or (
            explicit_comp is None
            and _dvc_lock_proves_comparable_hash(
                raw_step, table_rel, repo_root, hash_cache, yaml_cache
            )
        )
    )
    if live_digest.lower() != expected_digest.lower():
        return "drifted" if is_comparable else None
    return "tool-verified" if is_comparable else "at-export"


def _dvc_step_metadata_valid(
    raw_step: dict[str, Any],
    *,
    strict_step_id: bool = True,
) -> tuple[str | None, str | None]:
    """Return ``(norm_wf, step_name)`` iff ``raw_step``'s ``workflow_file``, ``step``, and ``step_id`` agree."""
    raw_wf = raw_step.get("workflow_file")
    step_name = raw_step.get("step")
    step_id = raw_step.get("step_id")
    norm_wf = _strict_declared_rel_posix(raw_wf)
    if not norm_wf or not isinstance(step_name, str) or not step_name:
        return None, None
    expected_id = f"dvc:{norm_wf}:{step_name}"
    if isinstance(step_id, str) and step_id != expected_id:
        if strict_step_id:
            return None, None
        parts = step_id.split(":", 2)
        if len(parts) != 3 or parts[0] != "dvc" or parts[2] != step_name:
            return None, None
        wf_seg = parts[1]
        if "/" in wf_seg or wf_seg.endswith((".yaml", ".yml")):
            return None, None
    return norm_wf, step_name


def _dvc_lock_check_zero_params(
    raw_step: dict[str, Any],
    table_rel: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
    verify_table_output: bool = True,
) -> tuple[str, str | None, str | None]:
    """For a DVC step whose export listed ZERO param inputs, validate live ``dvc.lock`` when present.

    Uses ``yaml_cache`` so multiple stages sharing one ``dvc.lock`` read the file at most once.
    Fails closed when ``dvc.lock`` exists on disk and either no YAML parser is installed,
    ``dvc.lock`` or ``lock_stage`` is malformed (e.g. ``deps: true, outs: true``), ``outs``/``deps``
    do not match the export, or ``params`` is non-empty.
    Returns ``("ok", None, None)``, ``("drifted", reason, code)``, or ``("unverifiable", reason, code)``.
    """
    if raw_step.get("tool") != "dvc":
        return "ok", None, None
    has_dir_input = any(
        isinstance(i, dict) and i.get("hash_status") == "directory"
        for i in (raw_step.get("inputs") if isinstance(raw_step.get("inputs"), list) else ())
    )
    norm_wf, step_name = _dvc_step_metadata_valid(raw_step, strict_step_id=has_dir_input)
    norm_table = _normalize_repo_rel_posix(table_rel)
    if not norm_wf or not step_name or not norm_table:
        return "unverifiable", "missing-workflow-metadata", "declared_param_lock_mismatch"
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    loader = eds._yaml_loader()
    if loader is None:
        raw_key = f"__raw_lock__:{lock_rel}"
        cached_raw = yaml_cache.get(raw_key)
        if cached_raw is None:
            _raw_bytes, _ident, raw_err, _detail = _read_contained_regular_bytes(lock_rel, repo_root)
            cached_raw = (None, raw_err)
            yaml_cache[raw_key] = cached_raw
        raw_err = cached_raw[1]
        if raw_err == "missing":
            return "ok", None, None
        if raw_err is not None:
            return "unverifiable", f"dvc-lock-{raw_err}", "declared_param_lock_mismatch"
        return "unverifiable", "no-yaml-loader", "declared_param_lock_mismatch"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err == "missing":
        return "ok", None, None
    if lock_err is not None or not isinstance(lock_doc, dict):
        return "unverifiable", f"dvc-lock-{lock_err or 'invalid'}", "declared_param_lock_mismatch"
    locked_stages = lock_doc.get("stages")
    if not isinstance(locked_stages, dict):
        return "unverifiable", "dvc-lock-no-stages", "declared_param_lock_mismatch"
    lock_stage = locked_stages.get(step_name)
    if not isinstance(lock_stage, dict):
        return "unverifiable", "dvc-lock-stage-missing", "declared_param_lock_mismatch"
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return "unverifiable", base_err or "dvc-yaml-invalid", "declared_param_lock_mismatch"
    od_verdict, od_reason, od_code = _verify_dvc_lock_outs_and_deps(
        raw_step,
        lock_stage,
        base,
        norm_table,
        repo_root,
        hash_cache,
        dir_cache=dir_cache,
        stage_binding_cache=stage_binding_cache,
        dir_manifest_cache=dir_manifest_cache,
        verify_table_output=verify_table_output,
    )
    if od_verdict != "ok":
        return od_verdict, od_reason, od_code
    lock_params = lock_stage.get("params")
    if lock_params is not None and lock_params != {}:
        return "unverifiable", "dvc-lock-unexpected-params", "declared_param_lock_mismatch"
    return "ok", None, None


def _strict_declared_rel_posix(raw: Any) -> str | None:
    """Validate an exact, non-lossy repo-relative POSIX path with no whitespace stripping or control chars."""
    if not isinstance(raw, str) or not raw:
        return None
    if "\x00" in raw or "\n" in raw or "\r" in raw or "\\" in raw:
        return None
    if raw != raw.strip():
        return None
    norm = _normalize_repo_rel_posix(raw)
    if norm is None or norm != raw:
        return None
    if claim_declared_dag._normalize_repo_rel_posix(raw) != raw:
        return None
    return raw


def _parse_verified_dvc_dir_manifest(
    inp: dict[str, Any],
) -> tuple[str | None, dict[str, tuple[str, str | None]] | None, str | None]:
    """Validate and cryptographically verify a DVC `.dir` input's exported ``members``.

    Returns ``(norm_path, expected_members, err_reason)`` where ``expected_members`` maps
    ``sub_rel -> (expected_md5, run_proven_sha256_or_none)`` ONLY when the input has a
    valid `.dir` MD5 ``tool_hash``, structurally valid/comparable members within
    ``eds._MAX_DIR_MEMBERS``, and ``eds._dvc_dir_digest_matches`` returns True.
    """
    if inp.get("hash_status") != "directory":
        return None, None, "directory-status-invalid"
    if "tool_hash_comparable" in inp:
        dir_comp = inp["tool_hash_comparable"]
        if type(dir_comp) is not bool or dir_comp is False:
            return None, None, "directory-uncomparable"
    norm_path = _strict_declared_rel_posix(inp.get("path"))
    if norm_path is None:
        return None, None, "directory"

    tool_hash = _normalize_tool_hash(inp.get("tool_hash"), allow_dir=True)
    if (
        tool_hash is None
        or len(tool_hash) != 1
        or "md5" not in tool_hash
        or not tool_hash["md5"].endswith(".dir")
    ):
        return None, None, "directory"
    expected_dir_md5 = tool_hash["md5"][:-4]

    raw_members = inp.get("members")
    if not isinstance(raw_members, list):
        return None, None, "directory"
    max_members = eds._MAX_DIR_MEMBERS
    if len(raw_members) > max_members:
        return None, None, "directory-too-large"

    dir_prefix = norm_path + "/"
    expected_members: dict[str, tuple[str, str | None]] = {}
    manifest_entries: list[dict[str, str]] = []
    for member in raw_members:
        if not isinstance(member, dict):
            return None, None, "directory-member-invalid"
        m_comp: Any = None
        if "tool_hash_comparable" in member:
            m_comp = member["tool_hash_comparable"]
            if type(m_comp) is not bool or m_comp is False:
                return None, None, "directory-member-uncomparable"
        m_norm = _strict_declared_rel_posix(member.get("path"))
        if m_norm is None or not m_norm.startswith(dir_prefix):
            return None, None, "directory-member-path-invalid"
        sub_rel = m_norm[len(dir_prefix):]
        if (
            eds._safe_member_relpath(sub_rel) != sub_rel
            or "\n" in sub_rel
            or "\r" in sub_rel
            or sub_rel in expected_members
        ):
            return None, None, "directory-member-path-invalid"
        try:
            sub_rel.encode("utf-8")
        except UnicodeEncodeError:
            return None, None, "directory-member-path-invalid"

        m_th = _normalize_tool_hash(member.get("tool_hash"), allow_dir=False)
        if m_th is None or len(m_th) != 1 or "md5" not in m_th:
            return None, None, "directory-member-hash-invalid"
        m_md5 = m_th["md5"]

        # Strictly validate `recorded` whenever the key is present (including explicit JSON `null`).
        has_recorded = "recorded" in member
        rec_sha: str | None = None
        if has_recorded:
            recorded = member["recorded"]
            if not isinstance(recorded, dict):
                return None, None, "directory-member-recorded-invalid"
            if recorded.get("hash_status") != "matches-run":
                return None, None, "directory-member-recorded-invalid"
            rec_sha = _normalize_sha256(recorded.get("sha256"))
            if rec_sha is None:
                return None, None, "directory-member-recorded-invalid"

        m_status = member.get("hash_status")
        expected_sha: str | None = None
        if m_status == "matches-run":
            expected_sha = _normalize_sha256(member.get("sha256"))
            if expected_sha is None:
                return None, None, "directory-member-sha256-invalid"
            if has_recorded and rec_sha != expected_sha:
                return None, None, "directory-member-recorded-invalid"
        elif m_status in ("changed-since-run", "missing", "directory"):
            if has_recorded:
                expected_sha = rec_sha
            elif m_comp is not True:
                return None, None, (
                    "directory-member-unverified"
                    if m_status == "directory"
                    else "directory-member-uncomparable"
                )
        else:
            return None, None, "directory-member-unverified"

        expected_members[sub_rel] = (m_md5, expected_sha)
        manifest_entries.append({"md5": m_md5, "relpath": sub_rel})

    if not eds._dvc_dir_digest_matches(manifest_entries, expected_dir_md5):
        return None, None, "directory-manifest-mismatch"

    return norm_path, expected_members, None


def _dvc_lock_binds_dir_dep(
    raw_step: dict[str, Any],
    norm_dep: str,
    exp_tool_hash: dict[str, str],
    table_rel: str,
    repo_root: Path,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
    verify_table_output: bool = True,
) -> tuple[bool, str | None]:
    """Return ``(still_bound, unverified_reason)`` for a DVC `.dir` dep before attributing drift.

    If live ``dvc.lock`` is absent on disk, returns ``(True, None)`` (consistent with standalone
    declared-step records). If live ``dvc.lock`` exists and has moved to a different `.dir`
    digest, removed the dep/output, or cannot be parsed, returns ``(False, reason)`` so stale
    exports degrade to ``declared_input_unverified`` instead of emitting a false contradiction.
    """
    if raw_step.get("tool") != "dvc":
        return True, None
    norm_wf, step_name = _dvc_step_metadata_valid(raw_step)
    norm_table = _normalize_repo_rel_posix(table_rel)
    if not norm_wf or not step_name or not norm_table:
        return False, "missing-workflow-metadata"
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    loader = eds._yaml_loader()
    if loader is None:
        raw_key = f"__raw_lock__:{lock_rel}"
        cached_raw = yaml_cache.get(raw_key)
        if cached_raw is None:
            _raw_bytes, _ident, raw_err, _detail = _read_contained_regular_bytes(lock_rel, repo_root)
            cached_raw = (None, raw_err)
            yaml_cache[raw_key] = cached_raw
        raw_err = cached_raw[1]
        if raw_err == "missing":
            return True, None
        return False, "no-yaml-loader" if raw_err is None else f"dvc-lock-{raw_err}"

    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err == "missing":
        return True, None
    if lock_err is not None or not isinstance(lock_doc, dict):
        return False, f"dvc-lock-{lock_err or 'invalid'}"
    locked_stages = lock_doc.get("stages")
    lock_stage = locked_stages.get(step_name) if isinstance(locked_stages, dict) else None
    if not isinstance(lock_stage, dict):
        return False, "dvc-lock-stage-missing"
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return False, base_err or "dvc-yaml-invalid"

    raw_outs = lock_stage.get("outs")
    raw_deps = lock_stage.get("deps")
    if not isinstance(raw_outs, list) or not isinstance(raw_deps, list):
        return False, "dvc-lock-stage-invalid"

    root_real = os.path.realpath(repo_root)
    canon_dep = _canonical_repo_rel(norm_dep, root_real, dir_cache=dir_cache) or norm_dep

    if verify_table_output:
        canon_table = _canonical_repo_rel(norm_table, root_real, dir_cache=dir_cache) or norm_table
        out_bound_key = ("lock_dir_dep_out_bound", id(raw_step), id(lock_stage), base, canon_table)
        cached_out_bound = (
            stage_binding_cache.get(out_bound_key) if stage_binding_cache is not None else None
        )
        if cached_out_bound is None:
            outs_idx_key = ("lock_dir_dep_outs_idx", id(lock_stage), base)
            cached_outs_idx = (
                stage_binding_cache.get(outs_idx_key) if stage_binding_cache is not None else None
            )
            if cached_outs_idx is None:
                out_canons: set[str] = set()
                lock_dir_outs_map: dict[str, dict[str, str]] = {}
                dup_dir_out = False
                for item in raw_outs:
                    if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                        continue
                    rel_p, st = _safe_strict_lock_path(repo_root, base, item["path"])
                    if rel_p is None or st is not None:
                        continue
                    out_canon = _canonical_repo_rel(rel_p, root_real, dir_cache=dir_cache) or rel_p
                    out_canons.add(out_canon)
                    out_th, out_comp, out_is_dir = _dvc_lock_item_hash(item)
                    if out_is_dir and out_comp and out_th is not None:
                        if out_canon in lock_dir_outs_map and lock_dir_outs_map[out_canon] != out_th:
                            dup_dir_out = True
                            break
                        lock_dir_outs_map[out_canon] = out_th
                cached_outs_idx = (out_canons, lock_dir_outs_map, dup_dir_out)
                if stage_binding_cache is not None:
                    stage_binding_cache[outs_idx_key] = cached_outs_idx
            out_canons, lock_dir_outs, dup_dir_out = cached_outs_idx
            if canon_table in out_canons:
                cached_out_bound = (True, None)
            elif dup_dir_out:
                cached_out_bound = (False, "dvc-lock-output-duplicate")
            elif lock_dir_outs:
                _dir_out, _m_md5, dir_err = _resolve_verified_dvc_dir_output_member(
                    raw_step,
                    canon_table,
                    lock_dir_outs,
                    root_real,
                    dir_cache=dir_cache,
                    stage_binding_cache=stage_binding_cache,
                    dir_manifest_cache=dir_manifest_cache,
                )
                cached_out_bound = (True, None) if dir_err is None else (False, dir_err)
            else:
                cached_out_bound = (False, "dvc-lock-output-missing")
            if stage_binding_cache is not None:
                stage_binding_cache[out_bound_key] = cached_out_bound
        out_ok, out_err = cached_out_bound
        if not out_ok:
            return False, out_err or "dvc-lock-output-missing"
    elif not raw_outs:
        return False, "dvc-lock-output-missing"

    deps_idx_key = ("lock_dir_deps_idx", id(lock_stage), base)
    deps_idx = stage_binding_cache.get(deps_idx_key) if stage_binding_cache is not None else None
    if deps_idx is None:
        deps_idx_map: dict[str, list[tuple[dict[str, str] | None, bool, bool]]] = defaultdict(list)
        for item in raw_deps:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                continue
            rel_p, st = _safe_strict_lock_path(repo_root, base, item["path"])
            if rel_p is None or st is not None:
                continue
            dep_canon = _canonical_repo_rel(rel_p, root_real, dir_cache=dir_cache) or rel_p
            deps_idx_map[dep_canon].append(_dvc_lock_item_hash(item))
        deps_idx = dict(deps_idx_map)
        if stage_binding_cache is not None:
            stage_binding_cache[deps_idx_key] = deps_idx
    matched_deps = deps_idx.get(canon_dep, ())
    if len(matched_deps) != 1:
        return False, "dvc-lock-dep-unmatched"
    lock_th, lock_comp, lock_is_dir = matched_deps[0]
    if not lock_is_dir or not lock_comp or lock_th != exp_tool_hash:
        return False, "dvc-lock-dep-superseded"
    return True, None


def _register_dvcignore_probes(
    ign_probes: list[tuple[str, str, tuple[int, int, int, int, int] | None, str | None]],
    snap_reg: Any,
) -> bool:
    """Bind consulted ancestor `.dvcignore` states (present or absent) to ``snap_reg``."""
    if snap_reg is None:
        return True
    for ign_rel, kind, ign_ident, ign_sha in ign_probes:
        ign_parts = tuple(ign_rel.split("/"))
        if kind == "regular" and ign_ident is not None and ign_sha is not None:
            if not snap_reg.record_or_check(
                rel_key=ign_rel, ident=ign_ident, digest=ign_sha, parts=ign_parts
            ):
                return False
        elif kind == "absent":
            if not snap_reg.record_probe(
                rel_key=ign_rel, parts=ign_parts, state=("absent", None)
            ):
                return False
        else:
            return False
    return True


def _recheck_dvcignore_probes(
    root_abs: Path,
    ign_probes: list[tuple[str, str, tuple[int, int, int, int, int] | None, str | None]],
    snap_reg: Any,
) -> bool:
    """Re-verify that every consulted ancestor `.dvcignore` kept its initial state."""
    for ign_rel, kind, ign_ident, _ign_sha in ign_probes:
        ign_parts = tuple(ign_rel.split("/"))
        parent_parts, leaf = ign_parts[:-1], ign_parts[-1]
        pfd, _ppath, perr = _open_dir_chain_nofollow(root_abs, parent_parts)
        if perr is not None or pfd is None:
            if kind == "absent" and perr == "missing":
                continue
            if snap_reg is not None:
                snap_reg.conflicted_rel_key.add(ign_rel)
            return False
        try:
            try:
                cur_st = _stat_leaf_nofollow(pfd, leaf, root_abs.joinpath(*ign_parts))
            except FileNotFoundError:
                if kind == "absent":
                    continue
                if snap_reg is not None:
                    snap_reg.conflicted_rel_key.add(ign_rel)
                return False
            except OSError:
                if snap_reg is not None:
                    snap_reg.conflicted_rel_key.add(ign_rel)
                return False
            if (
                kind != "regular"
                or not stat.S_ISREG(cur_st.st_mode)
                or _identity_tuple(cur_st) != ign_ident
            ):
                if snap_reg is not None:
                    snap_reg.conflicted_rel_key.add(ign_rel)
                return False
        finally:
            os.close(pfd)
    return True


def _verify_live_dvc_dir_md5(
    norm_path: str,
    expected_dir_md5: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
) -> str:
    """Verify a live directory on disk against a DVC `.dir` MD5 digest.

    Returns ``"matches"``, ``"missing"``, ``"drifted"``, or ``"unverified"`` (fail-closed on
    symlinks, irregular files, unsafe names, bounds exceeded, I/O errors, or concurrent edits).
    """
    if not _is_valid_tool_digest("md5", expected_dir_md5, allow_dir=True) or not expected_dir_md5.endswith(".dir"):
        return "unverified"
    root_abs, rel_parts, err_kind, _err_detail = _validate_contained_rel_parts(norm_path, repo_root)
    if err_kind is not None or root_abs is None or rel_parts is None:
        return "unverified"
    ignore_spec, ignore_err, ign_probes = eds.load_dvcignore_for_dir_with_probes(repo_root, norm_path)
    if ignore_err is not None or ignore_spec is None:
        return "unverified"
    snap_reg = hash_cache._snapshot_registry
    if not _register_dvcignore_probes(ign_probes, snap_reg):
        return "unverified"

    max_members = eds._MAX_DIR_MEMBERS
    max_depth = claim_declared_dag.MAX_WALK_DEPTH
    use_scandir_fd = os.scandir in os.supports_fd
    dirs_queued = 1
    queue: deque[tuple[str, ...]] = deque([()])
    live_files: dict[str, tuple[str, tuple[int, int]]] = {}
    dir_idents: dict[tuple[str, ...], tuple[tuple[str, ...], str, tuple[int, int, int, int, int]]] = {}

    while queue:
        sub_parts = queue.popleft()
        full_parts = rel_parts + sub_parts
        cur_fd, cur_path, sub_err = _open_dir_chain_nofollow(root_abs, full_parts)
        if sub_err is not None or cur_fd is None or cur_path is None:
            if not sub_parts and sub_err == "missing":
                return "missing"
            return "unverified"
        try:
            try:
                cur_st = os.fstat(cur_fd)
            except OSError:
                return "unverified"
            dir_rel_key = "/".join(full_parts)
            dir_ident = _identity_tuple(cur_st)
            dir_idents[sub_parts] = (full_parts, dir_rel_key, dir_ident)
            if snap_reg is not None:
                if not snap_reg.record_probe(
                    rel_key=dir_rel_key,
                    parts=full_parts,
                    state=("dir", dir_ident),
                ):
                    return "unverified"
            child_dirs: list[tuple[str, ...]] = []
            try:
                with (os.scandir(cur_fd) if use_scandir_fd else os.scandir(cur_path)) as it:
                    for entry in it:
                        name = entry.name
                        if "\n" in name or "\r" in name:
                            return "unverified"
                        try:
                            name.encode("utf-8")
                        except UnicodeEncodeError:
                            return "unverified"
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            return "unverified"
                        if stat.S_ISLNK(st.st_mode):
                            return "unverified"
                        child_parts = sub_parts + (name,)
                        sub_rel = "/".join(child_parts)
                        if eds._safe_member_relpath(sub_rel) != sub_rel:
                            return "unverified"
                        if stat.S_ISDIR(st.st_mode):
                            if ignore_spec.is_ignored(f"{norm_path}/{sub_rel}", is_dir=True):
                                continue
                            if len(child_parts) > max_depth:
                                return "unverified"
                            dirs_queued += 1
                            if dirs_queued > max_members:
                                return "unverified"
                            child_dirs.append(child_parts)
                        elif stat.S_ISREG(st.st_mode):
                            if name == ".dvcignore":
                                return "unverified"
                            if ignore_spec.is_ignored(f"{norm_path}/{sub_rel}", is_dir=False):
                                continue
                            if len(live_files) >= max_members:
                                return "unverified"
                            live_files[sub_rel] = (f"{norm_path}/{sub_rel}", (st.st_dev, st.st_ino))
                        else:
                            return "unverified"
            except OSError:
                return "unverified"
            child_dirs.sort()
            queue.extend(child_dirs)
        finally:
            os.close(cur_fd)

    entries: list[dict[str, str]] = []
    for sub_rel in sorted(live_files):
        m_repo_rel, expected_dev_ino = live_files[sub_rel]
        live_md5, md5_ident, md5_err, _ = hash_cache.digest_with_identity_contained(
            m_repo_rel, repo_root, algo="md5"
        )
        if md5_err is not None or live_md5 is None or md5_ident is None:
            return "unverified"
        if (md5_ident["dev"], md5_ident["ino"]) != expected_dev_ino:
            return "unverified"
        entries.append({"md5": live_md5.lower(), "relpath": sub_rel})

    for _sub_parts, (full_parts, dir_rel_key, expected_dir_ident) in dir_idents.items():
        end_fd, _end_path, end_err = _open_dir_chain_nofollow(root_abs, full_parts)
        if end_err is not None or end_fd is None:
            if snap_reg is not None:
                snap_reg.conflicted_rel_key.add(dir_rel_key)
            return "unverified"
        try:
            end_st = os.fstat(end_fd)
            if _identity_tuple(end_st) != expected_dir_ident:
                if snap_reg is not None:
                    snap_reg.conflicted_rel_key.add(dir_rel_key)
                return "unverified"
        except OSError:
            return "unverified"
        finally:
            os.close(end_fd)

    if not _recheck_dvcignore_probes(root_abs, ign_probes, snap_reg):
        return "unverified"

    return (
        "matches"
        if eds._dvc_dir_digest_matches(entries, expected_dir_md5[:-4].lower())
        else "drifted"
    )


def _verify_dvc_dir_input_cached(
    inp: dict[str, Any],
    repo_root: Path,
    hash_cache: _FileHashCache,
    dir_raw_cache: dict[tuple[str, str, int], tuple[str, str | None, str | None]] | None,
) -> tuple[str, str | None, str | None]:
    """Cached wrapper around ``_verify_dvc_dir_input`` scoped to one claim verification."""
    if dir_raw_cache is None:
        return _verify_dvc_dir_input(inp, repo_root, hash_cache)
    norm_path = _strict_declared_rel_posix(inp.get("path"))
    raw_th = _normalize_tool_hash(inp.get("tool_hash"), allow_dir=True)
    if norm_path is None or raw_th is None or "md5" not in raw_th:
        return _verify_dvc_dir_input(inp, repo_root, hash_cache)
    cache_key = (norm_path, raw_th["md5"], id(inp))
    cached = dir_raw_cache.get(cache_key)
    if cached is not None:
        return cached
    res = _verify_dvc_dir_input(inp, repo_root, hash_cache)
    dir_raw_cache[cache_key] = res
    return res


def _verify_dvc_dir_input(
    inp: dict[str, Any],
    repo_root: Path,
    hash_cache: _FileHashCache,
) -> tuple[str, str | None, str | None]:
    """Cryptographically verify a DVC `.dir` declared directory input against live disk.

    Returns ``(verdict, reason, code)`` where ``verdict`` is:
      - ``"verified"``: exported ``members`` match the `.dir` MD5 manifest AND live directory
        contains the exact same non-symlink regular files with matching bytes.
      - ``"drifted"``: exported ``members`` cryptographically match the `.dir` MD5 manifest,
        and live disk disagrees (missing directory, missing/extra member, or modified bytes).
      - ``"unverified"``: fail-closed on missing/malformed metadata, forged `.dir` manifest,
        unsafe/duplicate/escaping paths, symlinks, irregular files, I/O errors, or bounds
        exceeded (``eds._MAX_DIR_MEMBERS`` / ``claim_declared_dag.MAX_WALK_DEPTH``).
    """
    import unicodedata

    norm_path, expected_members, manifest_err = _parse_verified_dvc_dir_manifest(inp)
    if manifest_err is not None or norm_path is None or expected_members is None:
        return "unverified", manifest_err or "directory", "declared_input_unverified"

    root_abs, rel_parts, err_kind, _err_detail = _validate_contained_rel_parts(norm_path, repo_root)
    if err_kind is not None or root_abs is None or rel_parts is None:
        return "unverified", "unsafe", "declared_input_unverified"

    ignore_spec, ignore_err, ign_probes = eds.load_dvcignore_for_dir_with_probes(repo_root, norm_path)
    if ignore_err is not None or ignore_spec is None:
        return "unverified", ignore_err or "dvcignore-unsupported", "declared_input_unverified"
    snap_reg = hash_cache._snapshot_registry
    if not _register_dvcignore_probes(ign_probes, snap_reg):
        return "unverified", "changed-while-read", "declared_input_unverified"

    max_members = eds._MAX_DIR_MEMBERS
    live_files: dict[str, str] = {}
    live_inodes: dict[str, tuple[int, int]] = {}
    dir_idents: dict[tuple[str, ...], tuple[tuple[str, ...], str, tuple[int, int, int, int, int]]] = {}
    dirs_queued = 1
    queue: deque[tuple[str, ...]] = deque([()])
    use_scandir_fd = os.scandir in os.supports_fd
    max_depth = claim_declared_dag.MAX_WALK_DEPTH

    while queue:
        sub_parts = queue.popleft()
        full_parts = rel_parts + sub_parts
        cur_fd, cur_path, sub_err = _open_dir_chain_nofollow(root_abs, full_parts)
        if sub_err is not None or cur_fd is None or cur_path is None:
            if not sub_parts:
                if sub_err == "missing":
                    return "drifted", "missing-on-disk", "declared_input_drifted"
                if sub_err == "irregular":
                    return "unverified", "not-a-directory", "declared_input_unverified"
            if sub_err == "linked":
                return "unverified", "linked", "declared_input_unverified"
            return "unverified", sub_err or "unreadable", "declared_input_unverified"
        try:
            try:
                cur_st = os.fstat(cur_fd)
            except OSError:
                return "unverified", "unreadable", "declared_input_unverified"
            dir_rel_key = "/".join(full_parts)
            dir_ident = _identity_tuple(cur_st)
            dir_idents[sub_parts] = (full_parts, dir_rel_key, dir_ident)
            if snap_reg is not None:
                if not snap_reg.record_probe(
                    rel_key=dir_rel_key,
                    parts=full_parts,
                    state=("dir", dir_ident),
                ):
                    return "unverified", "changed-while-read", "declared_input_unverified"
            child_dirs: list[tuple[str, ...]] = []
            try:
                with (os.scandir(cur_fd) if use_scandir_fd else os.scandir(cur_path)) as it:
                    for entry in it:
                        name = entry.name
                        if "\n" in name or "\r" in name:
                            return "unverified", "unsafe-member-name", "declared_input_unverified"
                        try:
                            name.encode("utf-8")
                        except UnicodeEncodeError:
                            return "unverified", "unsafe-member-name", "declared_input_unverified"
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            return "unverified", "unreadable", "declared_input_unverified"
                        if stat.S_ISLNK(st.st_mode):
                            return "unverified", "linked", "declared_input_unverified"
                        child_parts = sub_parts + (name,)
                        sub_rel = "/".join(child_parts)
                        if eds._safe_member_relpath(sub_rel) != sub_rel:
                            return "unverified", "unsafe-member-name", "declared_input_unverified"
                        if stat.S_ISDIR(st.st_mode):
                            if ignore_spec.is_ignored(f"{norm_path}/{sub_rel}", is_dir=True):
                                continue
                            if len(child_parts) > max_depth:
                                return "unverified", "directory-too-deep", "declared_input_unverified"
                            dirs_queued += 1
                            if dirs_queued > max_members:
                                return "unverified", "directory-too-large", "declared_input_unverified"
                            child_dirs.append(child_parts)
                        elif stat.S_ISREG(st.st_mode):
                            if name == ".dvcignore":
                                return "unverified", "dvcignore-nested", "declared_input_unverified"
                            if ignore_spec.is_ignored(f"{norm_path}/{sub_rel}", is_dir=False):
                                continue
                            if len(live_files) >= max_members:
                                return "unverified", "directory-too-large", "declared_input_unverified"
                            live_files[sub_rel] = f"{norm_path}/{sub_rel}"
                            live_inodes[sub_rel] = (st.st_dev, st.st_ino)
                        else:
                            return "unverified", "irregular", "declared_input_unverified"
            except OSError:
                return "unverified", "unreadable", "declared_input_unverified"
            child_dirs.sort()
            queue.extend(child_dirs)
        finally:
            os.close(cur_fd)

    # Match expected members to live files: exact spelling first, then OS-confirmed inode
    # identity for case/Unicode (NFC/NFD) aliases on case/normalization-insensitive volumes
    # (failing closed if two distinct expected members collide onto the same live entry/inode).
    matched_live: dict[str, str] = {}
    claimed_live: set[str] = set()
    for exp_rel in sorted(expected_members):
        if exp_rel in live_files:
            matched_live[exp_rel] = exp_rel
            claimed_live.add(exp_rel)

    unmatched_exp = [r for r in sorted(expected_members) if r not in matched_live]
    if unmatched_exp:
        def _fold_rel(rel_str: str) -> str:
            return unicodedata.normalize("NFC", rel_str).casefold()

        live_by_fold: dict[str, list[str]] = defaultdict(list)
        live_by_inode_fold: dict[tuple[tuple[int, int], str], list[str]] = defaultdict(list)
        for l_rel, l_ino in live_inodes.items():
            lf = _fold_rel(l_rel)
            live_by_fold[lf].append(l_rel)
            live_by_inode_fold[(l_ino, lf)].append(l_rel)

        for exp_rel in unmatched_exp:
            exp_fold = _fold_rel(exp_rel)
            if exp_fold not in live_by_fold:
                continue
            fd, parent_fd, _leaf, st_alias, alias_err, _det = _open_contained_regular_fd(
                f"{norm_path}/{exp_rel}", repo_root
            )
            if fd is not None:
                os.close(fd)
            if parent_fd is not None:
                os.close(parent_fd)
            if alias_err == "missing":
                continue
            if alias_err is not None or st_alias is None:
                return "unverified", alias_err or "unreadable", "declared_input_unverified"
            exp_dev_ino = (st_alias.st_dev, st_alias.st_ino)
            same_cands = live_by_inode_fold.get((exp_dev_ino, exp_fold), ())
            if not same_cands:
                continue
            if any(c in claimed_live for c in same_cands) or len(same_cands) != 1:
                return "unverified", "directory-member-alias-collision", "declared_input_unverified"
            chosen_live = same_cands[0]
            matched_live[exp_rel] = chosen_live
            claimed_live.add(chosen_live)

    missing_members = sorted(set(expected_members) - set(matched_live))
    if missing_members:
        return "drifted", f"missing-member-on-disk:{missing_members[0]}", "declared_input_drifted"
    extra_members = sorted(set(live_files) - claimed_live)
    if extra_members:
        return "drifted", f"extra-member-on-disk:{extra_members[0]}", "declared_input_drifted"

    for exp_rel in sorted(expected_members):
        expected_md5, expected_sha = expected_members[exp_rel]
        live_sub = matched_live[exp_rel]
        m_repo_rel = live_files[live_sub]
        live_md5, md5_ident, md5_err, _ = hash_cache.digest_with_identity_contained(
            m_repo_rel, repo_root, algo="md5"
        )
        if md5_err == "missing":
            return "drifted", f"missing-member-on-disk:{exp_rel}", "declared_input_drifted"
        if md5_err is not None or live_md5 is None or md5_ident is None:
            return "unverified", md5_err or "unreadable", "declared_input_unverified"
        if (md5_ident["dev"], md5_ident["ino"]) != live_inodes[live_sub]:
            return "unverified", "changed-while-read", "declared_input_unverified"
        if live_md5.lower() != expected_md5:
            return "drifted", f"member-changed-on-disk:{exp_rel}", "declared_input_drifted"
        if expected_sha is not None:
            live_sha, sha_ident, sha_err, _ = hash_cache.sha256_with_identity_contained(
                m_repo_rel, repo_root
            )
            if sha_err == "missing":
                return "drifted", f"missing-member-on-disk:{exp_rel}", "declared_input_drifted"
            if sha_err is not None or live_sha is None or sha_ident is None:
                return "unverified", sha_err or "unreadable", "declared_input_unverified"
            if sha_ident != md5_ident:
                return "unverified", "changed-while-read", "declared_input_unverified"
            if live_sha != expected_sha:
                return "drifted", f"member-changed-on-disk:{exp_rel}", "declared_input_drifted"

    for _sub_parts, (full_parts, dir_rel_key, expected_dir_ident) in dir_idents.items():
        end_fd, _end_path, end_err = _open_dir_chain_nofollow(root_abs, full_parts)
        if end_err is not None or end_fd is None:
            if snap_reg is not None:
                snap_reg.conflicted_rel_key.add(dir_rel_key)
            return "unverified", "changed-while-read", "declared_input_unverified"
        try:
            end_st = os.fstat(end_fd)
            if _identity_tuple(end_st) != expected_dir_ident:
                if snap_reg is not None:
                    snap_reg.conflicted_rel_key.add(dir_rel_key)
                return "unverified", "changed-while-read", "declared_input_unverified"
        except OSError:
            return "unverified", "unreadable", "declared_input_unverified"
        finally:
            os.close(end_fd)

    if not _recheck_dvcignore_probes(root_abs, ign_probes, snap_reg):
        return "unverified", "changed-while-read", "declared_input_unverified"

    return "verified", None, None


def _check_declared_step_inputs(
    step_event_id: str,
    *,
    table_rel: str,
    declared_steps_meta: dict[str, dict[str, Any]],
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_verify_cache: dict[tuple[str, int, str], dict[str, Any]] | None = None,
    dir_raw_cache: dict[tuple[str, str, int], tuple[str, str | None, str | None]] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
    verify_table_output: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Live-verify EVERY declared input/param of ``step_event_id``.

    Only ``matches-run`` (with live disk SHA-256 match) and lock-bound live-verified
    ``params-match`` qualify as verified inputs. Malformed inputs (e.g. ``[null]``)
    and export-time-only ``at-export`` inputs fail closed to ``unverified`` (while
    still checking ``at-export`` hashes against disk for drift contradictions).

    Returns ``(drifted_inputs, unverified_inputs)``, where each item carries
    ``path``, ``hash_status``, and ``code``.
    """
    drifted: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []

    raw_step = declared_steps_meta.get(step_event_id)
    if raw_step is None:
        unverified.append({
            "path": step_event_id,
            "hash_status": "step-metadata-unavailable",
            "code": "declared_input_unverified",
        })
        return drifted, unverified

    if raw_step.get("conflict"):
        unverified.append({
            "path": step_event_id,
            "hash_status": "conflicting-step-metadata",
            "code": "declared_input_unverified",
        })
        return drifted, unverified

    step_tool = raw_step.get("tool")
    record_tool = raw_step.get("record_tool")
    src_name = raw_step.get("source")
    src_tool = (
        src_name.split(":", 1)[1].split("/", 1)[0]
        if isinstance(src_name, str) and src_name.startswith("declared:")
        else None
    )
    if (
        (step_tool is not None and step_tool not in ("dvc", "snakemake"))
        or (record_tool is not None and step_tool != record_tool)
        or (src_tool is not None and step_tool != src_tool)
        or (
            record_tool is not None
            and (
                not isinstance(raw_step.get("workflow_file"), str)
                or not raw_step["workflow_file"].strip()
                or not isinstance(raw_step.get("step"), str)
                or not raw_step["step"].strip()
            )
        )
    ):
        unverified.append({
            "path": str(raw_step.get("workflow_file") or step_event_id),
            "hash_status": "invalid-step-metadata",
            "code": "declared_step_metadata_invalid",
        })

    if raw_step.get("malformed_warnings"):
        unverified.append({
            "path": str(raw_step.get("workflow_file") or step_event_id),
            "hash_status": "malformed-warnings",
            "code": "declared_step_malformed_warnings",
        })

    for warning in raw_step.get("warnings") or []:
        if isinstance(warning, str) and warning in _DECLARED_STEP_BLOCKING_WARNINGS:
            unverified.append({
                "path": str(raw_step.get("workflow_file") or step_event_id),
                "hash_status": warning,
                "code": "declared_input_unverified",
            })

    if raw_step.get("malformed_outputs"):
        unverified.append({
            "path": step_event_id,
            "hash_status": "malformed-outputs",
            "code": "declared_input_malformed",
        })

    raw_inputs = raw_step.get("inputs")
    if raw_inputs is None:
        unverified.append({
            "path": step_event_id,
            "hash_status": "invalid-inputs-list",
            "code": "declared_input_malformed",
        })
        return drifted, unverified

    for inp in raw_inputs:
        if not isinstance(inp, dict):
            unverified.append({
                "path": step_event_id,
                "hash_status": "invalid-input-record",
                "code": "declared_input_malformed",
            })
            continue

        status = inp.get("hash_status")
        raw_path = inp.get("path")
        rpath = str(raw_path or "")

        if isinstance(status, str) and status in ("params-match", "params-changed"):
            # [R7-P2-3 + R8-P2-1] Always judge DVC parameter inputs against live disk + dvc.lock:
            # confirmed live mismatch -> `contradiction`, live match -> `verified`, unavailable/unverifiable
            # lock -> `unverified` (never blocking `no-contradictions` on an unverifiable stale export).
            p_verdict, p_reason, p_code = _verify_dvc_params_live(
                raw_step,
                inp,
                table_rel,
                repo_root,
                hash_cache,
                yaml_cache,
                dir_cache=dir_cache,
                stage_binding_cache=stage_binding_cache,
                dir_manifest_cache=dir_manifest_cache,
                verify_table_output=verify_table_output,
            )
            if p_verdict == "drifted":
                drifted.append({
                    "path": rpath,
                    "hash_status": p_reason or "params-changed",
                    "code": p_code or "declared_param_drifted",
                })
            elif p_verdict != "verified":
                unverified.append({
                    "path": rpath,
                    "hash_status": p_reason or "params-unverifiable",
                    "code": p_code or "declared_param_unverifiable",
                })
            continue

        if isinstance(status, str) and status in _DECLARED_INPUT_DRIFT_STATUSES:
            # [R9-P2-2] If the user restored the original input bytes after a `changed-since-run`
            # export, check live bytes against `tool_hash` / `recorded` before claiming drift.
            norm_drift_path = _normalize_repo_rel_posix(raw_path)
            if norm_drift_path is not None:
                restored = _live_file_matches_declared_record(
                    inp,
                    norm_drift_path,
                    repo_root,
                    hash_cache,
                    step_tool=raw_step.get("tool"),
                    raw_step=raw_step,
                    table_rel=table_rel,
                    yaml_cache=yaml_cache,
                )
                if restored == "tool-verified":
                    continue
                if restored == "at-export":
                    unverified.append({
                        "path": norm_drift_path,
                        "hash_status": "at-export",
                        "code": "declared_input_not_tool_verified",
                    })
                    continue
            # [R14-P2-2] A previously exported `changed-since-run` whose sole basis was a malformed
            # `tool_hash` (e.g. `{"md5": "invalid"}`) degrades to `unverified`, not contradiction.
            if (
                status == "changed-since-run"
                and not isinstance(inp.get("recorded"), dict)
                and not _rec_has_timing_bound(inp)
                and _has_malformed_tool_hash(inp)
            ):
                unverified.append({
                    "path": rpath,
                    "hash_status": "malformed-tool-hash",
                    "code": "declared_input_unverified",
                })
                continue
            drifted.append({
                "path": rpath,
                "hash_status": status,
                "code": "declared_input_drifted",
            })
            continue

        recorded_sha = _normalize_sha256(inp.get("sha256"))
        norm_path = _normalize_repo_rel_posix(raw_path)

        if isinstance(status, str) and status in ("matches-run", "at-export"):
            if recorded_sha is not None and norm_path is not None:
                cur_sha, err_kind, _err_detail = hash_cache.sha256_contained(norm_path, repo_root)
                if err_kind == "missing":
                    drifted.append({
                        "path": norm_path,
                        "hash_status": "missing-on-disk",
                        "code": "declared_input_drifted",
                        "recorded_sha256": recorded_sha,
                    })
                    continue
                if err_kind is not None or cur_sha is None:
                    unverified.append({
                        "path": norm_path,
                        "hash_status": err_kind or "unreadable",
                        "code": "declared_input_unverified",
                    })
                    continue
                if cur_sha != recorded_sha:
                    drifted.append({
                        "path": norm_path,
                        "hash_status": "changed-on-disk",
                        "code": "declared_input_drifted",
                        "recorded_sha256": recorded_sha,
                        "disk_sha256": cur_sha,
                    })
                    continue
                # [R13-P2-2 + R18-P2-4] For Snakemake inputs with a persisted `not_after_mtime`,
                # re-check live mtime alongside content digest; guard non-finite/overflow values.
                raw_not_after = inp.get("not_after_mtime")
                if raw_not_after is not None:
                    not_after_f = _finite_float(raw_not_after)
                    if not_after_f is None:
                        unverified.append({
                            "path": norm_path,
                            "hash_status": "malformed-timing-bound",
                            "code": "declared_input_unverified",
                        })
                        continue
                    _msha, live_ident, m_err, _ = hash_cache.digest_with_identity_contained(
                        norm_path, repo_root, algo="sha256"
                    )
                    if m_err is None and live_ident is not None:
                        live_mtime = live_ident["mtime_ns"] / 1_000_000_000.0
                        if live_mtime > not_after_f + eds._MTIME_SLACK:
                            drifted.append({
                                "path": norm_path,
                                "hash_status": "mtime-changed-on-disk",
                                "code": "declared_input_drifted",
                            })
                            continue
                if status == "matches-run":
                    raw_th = inp.get("tool_hash")
                    if raw_th is not None:
                        th_norm = _normalize_tool_hash(raw_th, allow_dir=False)
                        if th_norm is None:
                            unverified.append({
                                "path": norm_path,
                                "hash_status": "malformed-tool-hash",
                                "code": "declared_input_unverified",
                            })
                            continue
                        if inp.get("tool_hash_comparable") is not False:
                            th_drifted = False
                            th_unreadable = False
                            for algo, expected_digest in th_norm.items():
                                if algo not in ("md5", "sha256") or expected_digest.endswith(".dir"):
                                    continue
                                if algo == "sha256":
                                    live_d = cur_sha
                                    d_err = None
                                else:
                                    live_d, _ident, d_err, _ = hash_cache.digest_with_identity_contained(
                                        norm_path, repo_root, algo=algo
                                    )
                                if d_err is not None or live_d is None:
                                    th_unreadable = True
                                    break
                                if live_d.lower() != expected_digest.lower():
                                    drifted.append({
                                        "path": norm_path,
                                        "hash_status": "tool-hash-changed-on-disk",
                                        "code": "declared_input_drifted",
                                    })
                                    th_drifted = True
                                    break
                            if th_drifted:
                                continue
                            if th_unreadable:
                                unverified.append({
                                    "path": norm_path,
                                    "hash_status": "unreadable",
                                    "code": "declared_input_unverified",
                                })
                                continue
                    # Live disk sha256 (and any comparable tool_hash) matches matches-run digest!
                    continue
                # status == "at-export": disk matches export-time hash, but workflow tool
                # never recorded a run-time digest to prove the run actually read these bytes!
                unverified.append({
                    "path": norm_path,
                    "hash_status": "at-export",
                    "code": "declared_input_not_tool_verified",
                })
                continue
            unverified.append({
                "path": rpath,
                "hash_status": status,
                "code": (
                    "declared_input_not_tool_verified"
                    if status == "at-export"
                    else "declared_input_unverified"
                ),
            })
            continue

        if status == "missing":
            # [R11-P2-5] If an input was `missing` at export time (e.g. DVC 3 with
            # `tool_hash_comparable: true` or previously proven `recorded` sha256) and has since
            # been restored on disk with the exact run bytes, allow live restoration.
            norm_miss_path = _normalize_repo_rel_posix(raw_path)
            if norm_miss_path is not None:
                restored_miss = _live_file_matches_declared_record(
                    inp,
                    norm_miss_path,
                    repo_root,
                    hash_cache,
                    step_tool=raw_step.get("tool"),
                    raw_step=raw_step,
                    table_rel=table_rel,
                    yaml_cache=yaml_cache,
                )
                if restored_miss == "tool-verified":
                    continue
                if restored_miss == "drifted":
                    drifted.append({
                        "path": norm_miss_path,
                        "hash_status": "changed-on-disk",
                        "code": "declared_input_drifted",
                    })
                    continue
                if restored_miss == "at-export":
                    unverified.append({
                        "path": norm_miss_path,
                        "hash_status": "at-export",
                        "code": "declared_input_not_tool_verified",
                    })
                    continue

        if status == "directory" and raw_step.get("tool") == "dvc":
            d_verdict, d_reason, d_code = _verify_dvc_dir_input_cached(
                inp, repo_root, hash_cache, dir_raw_cache
            )
            exp_dir_th = _normalize_tool_hash(inp.get("tool_hash"), allow_dir=True)
            still_bound = True
            unbind_reason: str | None = None
            if d_verdict in ("verified", "drifted") and norm_path is not None and exp_dir_th is not None:
                still_bound, unbind_reason = _dvc_lock_binds_dir_dep(
                    raw_step,
                    norm_path,
                    exp_dir_th,
                    table_rel,
                    repo_root,
                    yaml_cache,
                    dir_cache=dir_cache,
                    stage_binding_cache=stage_binding_cache,
                    dir_manifest_cache=dir_manifest_cache,
                    verify_table_output=verify_table_output,
                )
            if dir_verify_cache is not None:
                dv_scope = table_rel if verify_table_output else ""
                dir_verify_cache[(step_event_id, id(inp), dv_scope)] = {
                    "verdict": d_verdict if still_bound else "unverified",
                    "superseded": not still_bound,
                    "expand_upstream": d_verdict in ("verified", "drifted") and still_bound,
                }
            if d_verdict == "verified":
                if not still_bound:
                    unverified.append({
                        "path": norm_path or rpath,
                        "hash_status": unbind_reason or "dvc-lock-dep-superseded",
                        "code": "declared_input_unverified",
                    })
                continue
            if d_verdict == "drifted":
                if not still_bound:
                    unverified.append({
                        "path": norm_path or rpath,
                        "hash_status": unbind_reason or "dvc-lock-dep-superseded",
                        "code": "declared_input_unverified",
                    })
                    continue
                drifted.append({
                    "path": norm_path or rpath,
                    "hash_status": d_reason or "directory-drifted",
                    "code": d_code or "declared_input_drifted",
                })
                continue
            unverified.append({
                "path": norm_path or rpath,
                "hash_status": d_reason or "directory",
                "code": d_code or "declared_input_unverified",
            })
            continue

        # Any other status (`directory`, `missing`, `unreadable`, `linked`, `unresolved`,
        # `external`, `outside-repository`, unknown/missing) cannot verify the input.
        unverified.append({
            "path": rpath,
            "hash_status": str(status or "unknown"),
            "code": "declared_input_unverified",
        })

    if raw_step.get("tool") == "dvc" and not any(
        isinstance(i, dict)
        and isinstance(i.get("hash_status"), str)
        and i.get("hash_status") in ("params-match", "params-changed")
        for i in raw_inputs
    ):
        zp_verdict, zp_reason, zp_code = _dvc_lock_check_zero_params(
            raw_step,
            table_rel,
            repo_root,
            hash_cache,
            yaml_cache,
            dir_cache=dir_cache,
            stage_binding_cache=stage_binding_cache,
            dir_manifest_cache=dir_manifest_cache,
            verify_table_output=verify_table_output,
        )
        if zp_verdict == "drifted":
            drifted.append({
                "path": str(raw_step.get("workflow_file") or step_event_id),
                "hash_status": zp_reason or "dvc-lock-output-drifted",
                "code": zp_code or "declared_output_drifted",
            })
        elif zp_verdict != "ok":
            unverified.append({
                "path": str(raw_step.get("workflow_file") or step_event_id),
                "hash_status": zp_reason or "dvc-lock-unexpected-params",
                "code": zp_code or "declared_param_lock_mismatch",
            })

    return drifted, unverified


def _effective_declared_record_sha256(rec: dict[str, Any]) -> str | None:
    """Return the digest the declared step originally recorded for ``rec``."""
    recorded = rec.get("recorded")
    if isinstance(recorded, dict):
        rsha = _normalize_sha256(recorded.get("sha256"))
        if rsha is not None:
            return rsha
    return _normalize_sha256(rec.get("sha256"))


def _resolve_declared_record_run_sha256(
    rec: dict[str, Any],
    norm_path: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    *,
    step_tool: str | None = None,
    raw_step: dict[str, Any] | None = None,
    table_rel: str | None = None,
    yaml_cache: dict[str, tuple[Any, str | None]] | None = None,
) -> tuple[str | None, bool]:
    """Return ``(run_sha256, tool_verified)`` for a declared input/output file record.

    - Uses ``recorded.sha256`` when ``recorded`` carries a proven ``matches-run``/``at-export`` digest.
    - Uses ``rec.sha256`` directly when ``hash_status`` is ``matches-run`` or ``at-export``.
    - For ``changed-since-run`` / ``missing`` (where ``rec.sha256`` is the dirty export-time file,
      NOT the run bytes), checks ``_live_file_matches_declared_record``: if ``"tool-verified"``,
      verifies live digest + SHA-256 identity stability and returns ``(live_sha, True)``; otherwise
      returns ``(None, False)`` so dirty export-time bytes are never mistaken for run bytes.
    """
    recorded = rec.get("recorded")
    if isinstance(recorded, dict):
        rec_status = recorded.get("hash_status")
        rec_sha = _normalize_sha256(recorded.get("sha256"))
        if rec_sha is not None and rec_status in ("matches-run", "at-export"):
            return rec_sha, rec_status == "matches-run"

    status = rec.get("hash_status")
    if status == "matches-run":
        return _normalize_sha256(rec.get("sha256")), True
    if status == "at-export":
        return _normalize_sha256(rec.get("sha256")), False
    if status not in ("changed-since-run", "missing"):
        return None, False

    restored = _live_file_matches_declared_record(
        rec,
        norm_path,
        repo_root,
        hash_cache,
        step_tool=step_tool,
        raw_step=raw_step,
        table_rel=table_rel,
        yaml_cache=yaml_cache,
    )
    if restored != "tool-verified":
        return None, False

    tool_hash = _normalize_tool_hash(rec.get("tool_hash"), allow_dir=False)
    if tool_hash is None or len(tool_hash) != 1:
        return None, False
    algo, expected_digest = next(iter(tool_hash.items()))
    if algo == "sha256":
        live_sha, _ident, sha_err, _ = hash_cache.sha256_with_identity_contained(norm_path, repo_root)
        if sha_err is None and live_sha is not None and live_sha.lower() == expected_digest.lower():
            return live_sha, True
        return None, False
    if algo == "md5":
        live_md5, md5_ident, md5_err, _ = hash_cache.digest_with_identity_contained(
            norm_path, repo_root, algo="md5"
        )
        if (
            md5_err is None
            and live_md5 is not None
            and md5_ident is not None
            and live_md5.lower() == expected_digest.lower()
        ):
            live_sha, sha_ident, sha_err, _ = hash_cache.sha256_with_identity_contained(
                norm_path, repo_root
            )
            if sha_err is None and live_sha is not None and sha_ident == md5_ident:
                return live_sha, True
    return None, False


def _inspect_live_dvc_lock_stage(
    raw_step: dict[str, Any],
    canon_out: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    dir_manifest_cache: dict[int, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare live ``dvc.lock`` for ``raw_step`` against both the exported record and live disk.

    Returns ``(state, drifted_items, live_input_recs)`` where ``state`` is one of:
      - ``"unchanged"``: live ``dvc.lock`` is absent/unparseable, still reflects the exported
        step, or does not list a comparable entry for ``canon_out`` (never attribute drift from
        a renamed/unrelated live stage to ``canon_out``).
      - ``"clean_rerun"``: live ``dvc.lock`` moved to a newer run naming ``canon_out`` AND every
        live out, dep, and param matches current disk; ``live_input_recs`` contains the live
        bound ``deps`` and ``params`` so multi-hop recursion follows the rerun's actual edges.
      - ``"live_drifted"``: live ``dvc.lock`` moved to a newer run naming ``canon_out`` AND
        either ``canon_out`` itself disagrees with live ``dvc.lock`` or ``canon_out`` matches
        live ``dvc.lock`` while one or more live deps/params disagree with current disk.
      - ``"unverifiable"``: live ``dvc.lock`` moved to a newer run whose ``canon_out`` matches
        disk, no live dep/param proved drifted, but at least one entry could not be verified.
    """
    if raw_step.get("tool") != "dvc":
        return "unchanged", [], []
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name:
        return "unchanged", [], []
    loader = eds._yaml_loader()
    if loader is None:
        return "unchanged", [], []
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return "unchanged", [], []
    locked_stages = lock_doc.get("stages")
    if not isinstance(locked_stages, dict):
        return "unchanged", [], []
    lock_stage = locked_stages.get(step_name)
    if not isinstance(lock_stage, dict):
        return "unchanged", [], []
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return "unchanged", [], []

    root_real = os.path.realpath(repo_root)

    # Check whether live `dvc.lock` differs from the exported step in at least one dep/out/param.
    bind_key = (raw_step.get("event_id") or id(raw_step), id(lock_stage), base)
    cached_bind = stage_binding_cache.get(bind_key) if stage_binding_cache is not None else None
    if cached_bind is None:
        cached_bind = _verify_dvc_lock_stage_bindings(
            raw_step, lock_stage, base, repo_root, root_real, dir_cache=dir_cache
        )
        if stage_binding_cache is not None:
            stage_binding_cache[bind_key] = cached_bind
    b_status, _b_reason, _b_code, _lock_outs, dir_outs = cached_bind
    canon_out_rel = _canonical_repo_rel(canon_out, root_real, dir_cache=dir_cache) or canon_out
    if b_status == "ok" and dir_outs is not None and canon_out_rel in dir_outs:
        od_verdict = "ok"
    else:
        od_verdict, _od_reason, _od_code = _verify_dvc_lock_outs_and_deps(
            raw_step,
            lock_stage,
            base,
            canon_out,
            repo_root,
            hash_cache,
            dir_cache=dir_cache,
            stage_binding_cache=stage_binding_cache,
            dir_manifest_cache=dir_manifest_cache,
        )
    lock_params = lock_stage.get("params")
    params_key = ("params_diff", raw_step.get("event_id") or id(raw_step), id(lock_stage), base)
    cached_pdiff = stage_binding_cache.get(params_key) if stage_binding_cache is not None else None
    if cached_pdiff is not None:
        if cached_pdiff == "abort":
            return "unchanged", [], []
        params_differ = bool(cached_pdiff)
    else:
        params_differ = False
        if isinstance(lock_params, dict):
            exp_params_by_file: dict[str, str | None] = {}
            for rec in raw_step.get("inputs") or []:
                if (
                    isinstance(rec, dict)
                    and isinstance(rec.get("hash_status"), str)
                    and rec["hash_status"] in ("params-match", "params-changed")
                ):
                    cp = _canonical_repo_rel(rec.get("path"), root_real, dir_cache=dir_cache)
                    if cp:
                        exp_params_by_file[cp] = (
                            rec.get("params_sha256")
                            if isinstance(rec.get("params_sha256"), str)
                            else None
                        )
            seen_lock_pfiles: set[str] = set()
            for raw_pf, tracked in lock_params.items():
                if not isinstance(raw_pf, str) or not isinstance(tracked, dict):
                    if stage_binding_cache is not None:
                        stage_binding_cache[params_key] = "abort"
                    return "unchanged", [], []
                rel_pf, st_pf = _safe_strict_lock_path(repo_root, base, raw_pf)
                if rel_pf is None or st_pf is not None:
                    if stage_binding_cache is not None:
                        stage_binding_cache[params_key] = "abort"
                    return "unchanged", [], []
                cp = _canonical_repo_rel(rel_pf, root_real, dir_cache=dir_cache) or rel_pf
                seen_lock_pfiles.add(cp)
                try:
                    fp = eds.params_fingerprint(tracked)
                except (ValueError, RecursionError):
                    if stage_binding_cache is not None:
                        stage_binding_cache[params_key] = "abort"
                    return "unchanged", [], []
                if cp not in exp_params_by_file or exp_params_by_file[cp] != fp:
                    params_differ = True
            if seen_lock_pfiles != set(exp_params_by_file):
                params_differ = True
        elif lock_params is not None:
            if stage_binding_cache is not None:
                stage_binding_cache[params_key] = "abort"
            return "unchanged", [], []
        if stage_binding_cache is not None:
            stage_binding_cache[params_key] = params_differ

    if od_verdict == "ok" and not params_differ:
        return "unchanged", [], []

    # Live `dvc.lock` moved on from the exported step! Evaluate stage-wide `outs` ONCE per
    # `(raw_step, lock_stage, base)` when `stage_binding_cache` is provided, so superseded
    # multi-output producers stay O(M) instead of rescanning every output for each member.
    stage_key = raw_step.get("event_id") or id(raw_step)
    live_outs_key = ("live_stage_outs", stage_key, id(lock_stage), base)
    cached_live_outs = (
        stage_binding_cache.get(live_outs_key) if stage_binding_cache is not None else None
    )
    if cached_live_outs is None:
        raw_outs = lock_stage.get("outs")
        if not isinstance(raw_outs, list):
            cached_live_outs = ("invalid", {}, False)
        else:
            outs_all_verified = True
            outs_eval: dict[str, tuple[bool, list[dict[str, Any]]]] = {}
            for item in raw_outs:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    outs_all_verified = False
                    continue
                rel_p, st = _safe_strict_lock_path(repo_root, base, item["path"])
                if rel_p is None or st is not None:
                    outs_all_verified = False
                    continue
                canon_p = _canonical_repo_rel(rel_p, root_real, dir_cache=dir_cache) or rel_p
                prev_match, prev_dr = outs_eval.get(canon_p, (False, []))
                tool_hash, comparable, is_dir = _dvc_lock_item_hash(item)
                if not comparable or not tool_hash or len(tool_hash) != 1:
                    outs_all_verified = False
                    outs_eval[canon_p] = (prev_match, prev_dr)
                    continue
                algo, expected = next(iter(tool_hash.items()))
                if is_dir:
                    outs_all_verified = False
                    if algo == "md5" and expected.endswith(".dir"):
                        dir_res = _verify_live_dvc_dir_md5(canon_p, expected, repo_root, hash_cache)
                        if dir_res == "matches":
                            outs_eval[canon_p] = (True, prev_dr)
                        elif dir_res in ("missing", "drifted"):
                            outs_eval[canon_p] = (
                                prev_match,
                                prev_dr
                                + [{
                                    "path": canon_p,
                                    "hash_status": (
                                        "missing-on-disk" if dir_res == "missing" else "changed-on-disk"
                                    ),
                                    "code": "declared_upstream_output_drifted",
                                }],
                            )
                        else:
                            outs_eval[canon_p] = (prev_match, prev_dr)
                    else:
                        outs_eval[canon_p] = (prev_match, prev_dr)
                    continue
                live_dig, _ident, d_err, _det = hash_cache.digest_with_identity_contained(
                    canon_p, repo_root, algo=algo
                )
                if d_err == "missing":
                    outs_all_verified = False
                    outs_eval[canon_p] = (
                        prev_match,
                        prev_dr
                        + [{
                            "path": canon_p,
                            "hash_status": "missing-on-disk",
                            "code": "declared_upstream_output_drifted",
                        }],
                    )
                elif d_err is not None or live_dig is None:
                    outs_all_verified = False
                    outs_eval[canon_p] = (prev_match, prev_dr)
                elif live_dig.lower() != expected.lower():
                    outs_all_verified = False
                    outs_eval[canon_p] = (
                        prev_match,
                        prev_dr
                        + [{
                            "path": canon_p,
                            "hash_status": "changed-on-disk",
                            "code": "declared_upstream_output_drifted",
                        }],
                    )
                else:
                    outs_eval[canon_p] = (True, prev_dr)
            cached_live_outs = ("ok", outs_eval, outs_all_verified)
        if stage_binding_cache is not None:
            stage_binding_cache[live_outs_key] = cached_live_outs

    lo_status, outs_eval_map, outs_all_verified = cached_live_outs
    if lo_status != "ok" or canon_out not in outs_eval_map:
        return "unchanged", [], []
    target_out_matches_disk, target_out_drifted = outs_eval_map[canon_out]
    if target_out_drifted:
        return "live_drifted", list(target_out_drifted), []
    if not target_out_matches_disk:
        # `canon_out` is in live lock but non-comparable/unreadable; cannot attribute live dep drift.
        return "unchanged", [], []

    # `canon_out` positively matches live `dvc.lock`! Verify every live `deps` and `params` entry
    # ONCE per superseded stage and collect the live input edges for bounded upstream traversal.
    live_deps_key = ("live_stage_deps", stage_key, id(lock_stage), base)
    cached_live_deps = (
        stage_binding_cache.get(live_deps_key) if stage_binding_cache is not None else None
    )
    if cached_live_deps is None:
        deps_all_verified = True
        live_dep_or_param_drifted: list[dict[str, Any]] = []
        live_input_recs: list[dict[str, Any]] = []
        raw_deps = lock_stage.get("deps")
        if raw_deps is not None:
            if not isinstance(raw_deps, list):
                deps_all_verified = False
            else:
                for item in raw_deps:
                    if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                        deps_all_verified = False
                        continue
                    rel_p, st = _safe_strict_lock_path(repo_root, base, item["path"])
                    if rel_p is None or st is not None:
                        deps_all_verified = False
                        continue
                    canon_p = _canonical_repo_rel(rel_p, root_real, dir_cache=dir_cache) or rel_p
                    tool_hash, comparable, is_dir = _dvc_lock_item_hash(item)
                    if is_dir or not comparable or not tool_hash or len(tool_hash) != 1:
                        deps_all_verified = False
                        live_input_recs.append({
                            "path": canon_p,
                            "hash_status": "directory" if is_dir else "unverified",
                            "sha256": None,
                        })
                        continue
                    algo, expected = next(iter(tool_hash.items()))
                    live_dig, dep_ident, d_err, _det = hash_cache.digest_with_identity_contained(
                        canon_p, repo_root, algo=algo
                    )
                    if d_err == "missing":
                        deps_all_verified = False
                        live_dep_or_param_drifted.append({
                            "path": canon_p,
                            "hash_status": "missing-on-disk",
                            "code": "declared_upstream_input_drifted",
                        })
                    elif d_err is not None or live_dig is None:
                        deps_all_verified = False
                    elif live_dig.lower() != expected.lower():
                        deps_all_verified = False
                        live_dep_or_param_drifted.append({
                            "path": canon_p,
                            "hash_status": "changed-on-disk",
                            "code": "declared_upstream_input_drifted",
                        })
                    else:
                        if algo == "sha256":
                            live_sha: str | None = live_dig.lower()
                        else:
                            sha_val, sha_ident, sha_err, _ = hash_cache.sha256_with_identity_contained(
                                canon_p, repo_root
                            )
                            if (
                                sha_err is None
                                and sha_val is not None
                                and dep_ident is not None
                                and sha_ident is not None
                                and sha_ident == dep_ident
                            ):
                                live_sha = sha_val
                            else:
                                live_sha = None
                                deps_all_verified = False
                        live_input_recs.append({
                            "path": canon_p,
                            "hash_status": "matches-run" if live_sha is not None else "unverified",
                            "sha256": live_sha,
                        })

        if isinstance(lock_params, dict):
            for raw_pf, tracked in lock_params.items():
                if not isinstance(raw_pf, str) or not isinstance(tracked, dict):
                    deps_all_verified = False
                    continue
                rel_pf, st = _safe_strict_lock_path(repo_root, base, raw_pf)
                if rel_pf is None or st is not None:
                    deps_all_verified = False
                    continue
                canon_pf = _canonical_repo_rel(rel_pf, root_real, dir_cache=dir_cache) or rel_pf
                pdoc, perr = _load_yaml_safe_cached(canon_pf, repo_root, loader, yaml_cache)
                if perr == "missing":
                    deps_all_verified = False
                    live_dep_or_param_drifted.append({
                        "path": canon_pf,
                        "hash_status": "params-missing-on-disk",
                        "code": "declared_upstream_param_drifted",
                    })
                    continue
                if perr is not None:
                    deps_all_verified = False
                    continue
                pf_drifted = False
                for key, expected in tracked.items():
                    if not isinstance(key, str):
                        deps_all_verified = False
                        continue
                    actual = eds._lookup(pdoc, key)
                    if actual is eds._MISSING:
                        deps_all_verified = False
                        pf_drifted = True
                        live_dep_or_param_drifted.append({
                            "path": canon_pf,
                            "hash_status": f"param-missing:{key}",
                            "code": "declared_upstream_param_drifted",
                        })
                        break
                    try:
                        same = _param_values_equal(actual, expected)
                    except (ValueError, RecursionError):
                        deps_all_verified = False
                        continue
                    if not same:
                        deps_all_verified = False
                        pf_drifted = True
                        live_dep_or_param_drifted.append({
                            "path": canon_pf,
                            "hash_status": f"params-changed-on-disk:{key}",
                            "code": "declared_upstream_param_drifted",
                        })
                        break
                if not pf_drifted:
                    live_input_recs.append({
                        "path": canon_pf,
                        "hash_status": "params-match",
                        "sha256": None,
                    })
        cached_live_deps = (deps_all_verified, live_dep_or_param_drifted, live_input_recs)
        if stage_binding_cache is not None:
            stage_binding_cache[live_deps_key] = cached_live_deps

    deps_all_verified, live_dep_or_param_drifted, live_input_recs = cached_live_deps
    if live_dep_or_param_drifted:
        return "live_drifted", live_dep_or_param_drifted, []
    if outs_all_verified and deps_all_verified:
        return "clean_rerun", [], live_input_recs
    return "unverifiable", [], live_input_recs


def _dvc_lock_stage_retired(
    raw_step: dict[str, Any],
    canon_out: str,
    repo_root: Path,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
) -> bool:
    """Return True iff live ``dvc.lock`` exists and positively proves ``raw_step`` no longer produces ``canon_out``."""
    if raw_step.get("tool") != "dvc":
        return False
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name:
        return False
    loader = eds._yaml_loader()
    if loader is None:
        return False
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return False
    locked_stages = lock_doc.get("stages")
    if not isinstance(locked_stages, dict):
        return False
    lock_stage = locked_stages.get(step_name)
    if lock_stage is None:
        return True
    if not isinstance(lock_stage, dict):
        return False
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return False
    stage_key = raw_step.get("event_id") or id(raw_step)
    out_set_key = ("live_stage_out_set", stage_key, id(lock_stage), base)
    cached_outs = stage_binding_cache.get(out_set_key) if stage_binding_cache is not None else None
    if cached_outs is None:
        raw_outs = lock_stage.get("outs")
        if not isinstance(raw_outs, list):
            cached_outs = None
        else:
            root_real = os.path.realpath(repo_root)
            out_paths: set[str] = set()
            for item in raw_outs:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    continue
                rel_p, st = _safe_strict_lock_path(repo_root, base, item["path"])
                if rel_p is None or st is not None:
                    continue
                out_paths.add(_canonical_repo_rel(rel_p, root_real, dir_cache=dir_cache) or rel_p)
            cached_outs = frozenset(out_paths)
        if stage_binding_cache is not None:
            stage_binding_cache[out_set_key] = cached_outs if cached_outs is not None else "invalid"
    if cached_outs is None or cached_outs == "invalid":
        return False
    return canon_out not in cached_outs


def _dvc_lock_stage_lists_output(
    raw_step: dict[str, Any],
    canon_out: str,
    repo_root: Path,
    yaml_cache: dict[str, tuple[Any, str | None]],
) -> bool:
    """Return True iff live ``dvc.lock`` still lists ``raw_step`` producing ``canon_out`` (file or dir)."""
    if raw_step.get("tool") != "dvc":
        return False
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name:
        return False
    loader = eds._yaml_loader()
    if loader is None:
        return False
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return False
    locked_stages = lock_doc.get("stages")
    if not isinstance(locked_stages, dict):
        return False
    lock_stage = locked_stages.get(step_name)
    if not isinstance(lock_stage, dict):
        return False
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return False
    root_real = os.path.realpath(repo_root)
    raw_outs = lock_stage.get("outs")
    if not isinstance(raw_outs, list):
        return False
    for item in raw_outs:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        rel_p, st = _safe_strict_lock_path(repo_root, base, item["path"])
        if rel_p is None or st is not None:
            continue
        if (_canonical_repo_rel(rel_p, root_real) or rel_p) == canon_out:
            return True
    return False


def _dvc_lock_binds_output_record(
    raw_step: dict[str, Any],
    out_rec: dict[str, Any],
    canon_out: str,
    repo_root: Path,
    yaml_cache: dict[str, tuple[Any, str | None]],
    *,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    stage_binding_cache: dict[tuple[Any, ...], Any] | None = None,
    allow_dir: bool = False,
) -> bool:
    """Return True iff live ``dvc.lock`` still binds ``raw_step``'s ``canon_out`` to ``out_rec``'s tool_hash."""
    if raw_step.get("tool") != "dvc":
        return False
    exp_th = _normalize_tool_hash(out_rec.get("tool_hash"), allow_dir=allow_dir)
    if exp_th is None or len(exp_th) != 1:
        return False
    norm_wf = _normalize_repo_rel_posix(raw_step.get("workflow_file"))
    step_name = raw_step.get("step")
    if not norm_wf or not isinstance(step_name, str) or not step_name:
        return False
    loader = eds._yaml_loader()
    if loader is None:
        return False
    folder = posixpath.dirname(norm_wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
    lock_doc, lock_err = _load_yaml_safe_cached(lock_rel, repo_root, loader, yaml_cache)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return False
    locked_stages = lock_doc.get("stages")
    if not isinstance(locked_stages, dict):
        return False
    lock_stage = locked_stages.get(step_name)
    if not isinstance(lock_stage, dict):
        return False
    base, base_err = _resolve_dvc_stage_base(norm_wf, step_name, folder, repo_root, loader, yaml_cache)
    if base_err is not None or base is None:
        return False
    root_real = os.path.realpath(repo_root)
    raw_outs = lock_stage.get("outs")
    if not isinstance(raw_outs, list):
        return False
    outs_idx_key = ("lock_bind_outs_idx", id(lock_stage), base)
    outs_idx = stage_binding_cache.get(outs_idx_key) if stage_binding_cache is not None else None
    if outs_idx is None:
        outs_map: dict[str, tuple[dict[str, str] | None, bool, bool]] = {}
        for item in raw_outs:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                continue
            rel_p, st = eds._repo_path(repo_root, base, item["path"])
            if rel_p is None or st is not None:
                continue
            out_c = _canonical_repo_rel(rel_p, root_real, dir_cache=dir_cache) or rel_p
            if out_c not in outs_map:
                outs_map[out_c] = eds._lock_hash(item)
        outs_idx = outs_map
        if stage_binding_cache is not None:
            stage_binding_cache[outs_idx_key] = outs_idx
    entry = outs_idx.get(canon_out)
    if entry is None:
        return False
    th, comparable, is_dir = entry
    return (
        (is_dir if allow_dir else not is_dir)
        and comparable
        and th is not None
        and _normalize_tool_hash(th, allow_dir=allow_dir) == exp_th
    )


def _annotate_declared_chain_item(
    item: dict[str, Any],
    *,
    upstream_step: str,
    hop: int,
    via: list[str],
    is_drifted: bool,
) -> dict[str, Any]:
    """Attach upstream-step hop/via metadata and map direct issue codes to upstream chain codes."""
    orig_code = str(item.get("code") or "")
    if orig_code.startswith("declared_upstream_") or orig_code.startswith("declared_chain_"):
        out = dict(item)
        out.setdefault("upstream_step", upstream_step)
        out.setdefault("hop", hop)
        out.setdefault("via", list(via))
        return out
    if is_drifted:
        new_code = (
            "declared_upstream_param_drifted"
            if "param" in orig_code
            else "declared_upstream_input_drifted"
        )
    else:
        new_code = (
            "declared_upstream_param_unverifiable"
            if "param" in orig_code
            else "declared_upstream_input_unverified"
        )
    out = dict(item)
    out["code"] = new_code
    out["upstream_step"] = upstream_step
    out["hop"] = hop
    out["via"] = list(via)
    return out


def _check_declared_step_chain(
    step_event_id: str,
    *,
    table_rel: str,
    declared_steps_meta: dict[str, dict[str, Any]],
    declared_graph: claim_declared_dag.DeclaredStepGraph | None,
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    has_declared_gap: bool = False,
    chain_cache: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify direct inputs/params of ``step_event_id`` AND walk chained upstream declared steps.

    Hop-1 direct checks preserve exact single-hop verdict codes. For every input of a step
    produced by an upstream declared step (hop >= 2), recursively checks:
      - upstream step integrity, output drift/mtime, and live DVC lock supersession,
      - inter-step handoff consistency (recorded digest & Snakemake mtime ordering),
      - upstream inputs & DVC parameters (including generated parameter files; propagating drift
        as ``declared_upstream_input_drifted`` or ``declared_upstream_param_drifted``),
      - cycles (``declared_chain_cycle``), ambiguous multi-producers (``declared_upstream_ambiguous``),
        incomplete declared-steps records (``declared_workflow_records_incomplete``), and
        ``at-export`` / unverified upstream steps (``declared_upstream_*`` -> ``unverified``).
    Diamond DAGs are deduplicated at every memo boundary so finding count stays bounded.
    """
    dir_cache = declared_graph._dir_cache if declared_graph is not None else None
    if chain_cache is not None:
        stage_binding_cache = chain_cache.setdefault("stage_binding_cache", {})
        dir_verify_cache = chain_cache.setdefault("dir_verify_cache", {})
        dir_raw_cache = chain_cache.setdefault("dir_raw_cache", {})
        dir_manifest_cache = chain_cache.setdefault("dir_manifest_cache", {})
        live_lock_memo = chain_cache.setdefault("live_lock_memo", {})
        step_outputs_index = chain_cache.setdefault("step_outputs_index", {})
        complete_memo = chain_cache.setdefault("complete_memo", {})
        live_complete_memo = chain_cache.setdefault("live_complete_memo", {})
    else:
        stage_binding_cache = {}
        dir_verify_cache = {}
        dir_raw_cache = {}
        dir_manifest_cache = {}
        live_lock_memo = {}
        step_outputs_index = {}
        complete_memo = {}
        live_complete_memo = {}
    drifted, unverified = _check_declared_step_inputs(
        step_event_id,
        table_rel=table_rel,
        declared_steps_meta=declared_steps_meta,
        repo_root=repo_root,
        hash_cache=hash_cache,
        yaml_cache=yaml_cache,
        dir_cache=dir_cache,
        stage_binding_cache=stage_binding_cache,
        dir_verify_cache=dir_verify_cache,
        dir_raw_cache=dir_raw_cache,
        dir_manifest_cache=dir_manifest_cache,
    )
    records_incomplete = has_declared_gap or (
        declared_graph is not None and declared_graph.has_gaps
    )
    if records_incomplete:
        unverified.append({
            "path": table_rel,
            "hash_status": "declared-records-incomplete",
            "code": "declared_workflow_records_incomplete",
        })
    if declared_graph is None or not declared_graph.has_steps:
        return drifted, unverified

    root_real = declared_graph.root_real
    # Depth-specific fallback memo for subgraphs that hit MAX_WALK_DEPTH; complete
    # cycle-free, depth-limit-free subgraphs are cached in `complete_memo` keyed
    # independently of hop depth (with `sub_height` checked against MAX_WALK_DEPTH)
    # so deep diamond DAGs stay linear in unique stages instead of O(paths).
    step_memo: dict[
        tuple[Any, ...],
        tuple[
            list[tuple[dict[str, Any], int, tuple[str, ...]]],
            list[tuple[dict[str, Any], int, tuple[str, ...]]],
            bool,
            int,
        ],
    ] = {}

    def _indexed_outputs(
        sid: str,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        cached_idx = step_outputs_index.get(sid)
        if cached_idx is not None:
            return cached_idx
        direct_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
        dir_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
        s_obj = declared_steps_meta.get(sid)
        raw_outs = s_obj.get("outputs") if isinstance(s_obj, dict) else None
        if isinstance(raw_outs, list):
            for ro in raw_outs:
                if not isinstance(ro, dict):
                    continue
                rc = declared_graph.canonical(ro.get("path"))
                if rc is None:
                    continue
                direct_map[rc].append(ro)
                if claim_declared_dag._is_dir_record(ro):
                    dir_map[rc].append(ro)
        idx_val = (dict(direct_map), dict(dir_map))
        step_outputs_index[sid] = idx_val
        return idx_val

    def _dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[tuple[Any, ...]] = set()
        out: list[dict[str, Any]] = []
        for it in items:
            raw_ups = it.get("upstream_steps")
            ups_key = tuple(raw_ups) if isinstance(raw_ups, (list, tuple)) else ()
            key = (
                it.get("code"),
                it.get("path"),
                it.get("upstream_step"),
                ups_key,
                it.get("hash_status"),
            )
            if key not in seen:
                seen.add(key)
                out.append(it)
        return out

    def _annotate(
        item: dict[str, Any],
        *,
        upstream_step: str,
        hop: int,
        via: list[str],
        is_drifted: bool,
    ) -> dict[str, Any]:
        return _annotate_declared_chain_item(
            item,
            upstream_step=upstream_step,
            hop=hop,
            via=via,
            is_drifted=is_drifted,
        )

    def _relativize_items(
        items: list[dict[str, Any]], *, base_hop: int, base_via_len: int
    ) -> list[tuple[dict[str, Any], int, tuple[str, ...]]]:
        rel_items: list[tuple[dict[str, Any], int, tuple[str, ...]]] = []
        for it in items:
            it_hop = it.get("hop")
            rel_hop = (it_hop - base_hop) if isinstance(it_hop, int) else 0
            it_via = it.get("via")
            rel_via = tuple(it_via[base_via_len:]) if isinstance(it_via, list) else ()
            rel_items.append((dict(it), rel_hop, rel_via))
        return rel_items

    def _materialize_items(
        rel_items: list[tuple[dict[str, Any], int, tuple[str, ...]]],
        *,
        base_hop: int,
        base_via: list[str],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for base_it, rel_hop, rel_via in rel_items:
            it = dict(base_it)
            it["hop"] = base_hop + rel_hop
            it["via"] = list(base_via) + list(rel_via)
            out.append(it)
        return out

    def _walk_upstream(
        cur_step_id: str,
        active_stack: frozenset[str],
        hop: int,
        via_chain: list[str],
        cur_out_rel: str,
        override_inputs: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool, int]:
        """Return ``(up_drifted, up_unverified, hit_cycle, hit_depth_limit, max_subdepth)``."""
        cur_step = declared_steps_meta.get(cur_step_id)
        if not isinstance(cur_step, dict) or cur_step.get("conflict"):
            return [], [], False, False, 0
        raw_inputs = override_inputs if override_inputs is not None else cur_step.get("inputs")
        if not isinstance(raw_inputs, list):
            return [], [], False, False, 0

        # For DVC directory inputs whose exported `members` cryptographically match the `.dir`
        # digest, also traverse upstream declared producers of individual member files (not
        # already covered by a directory producer), synthesizing run-proven SHA-256 values so
        # neither forged `members` nor dirty export-time `sha256` can cause false contradictions.
        walk_inputs: list[dict[str, Any]] = []
        for raw_inp in raw_inputs:
            if not isinstance(raw_inp, dict):
                continue
            if (
                override_inputs is None
                and cur_step.get("tool") == "dvc"
                and raw_inp.get("hash_status") == "directory"
            ):
                # Share the authoritative direct directory verification result (manifest validity,
                # live `dvc.lock` binding, and alias-collision-free live scan): when superseded by
                # live `dvc.lock`, suppress BOTH the directory record itself and member expansion;
                # when alias-colliding or unverified, keep the directory record without expanding members.
                dv_scope = cur_out_rel if hop == 2 else ""
                dv_key = (cur_step_id, id(raw_inp), dv_scope)
                dv_res = dir_verify_cache.get(dv_key)
                if dv_res is None:
                    d_verdict, _d_reason, _d_code = _verify_dvc_dir_input_cached(
                        raw_inp, repo_root, hash_cache, dir_raw_cache
                    )
                    norm_d = _strict_declared_rel_posix(raw_inp.get("path"))
                    exp_th = _normalize_tool_hash(raw_inp.get("tool_hash"), allow_dir=True)
                    bound = True
                    if d_verdict in ("verified", "drifted") and norm_d is not None and exp_th is not None:
                        bound, _ = _dvc_lock_binds_dir_dep(
                            cur_step,
                            norm_d,
                            exp_th,
                            cur_out_rel,
                            repo_root,
                            yaml_cache,
                            dir_cache=dir_cache,
                            stage_binding_cache=stage_binding_cache,
                            dir_manifest_cache=dir_manifest_cache,
                            verify_table_output=(hop == 2),
                        )
                    dv_res = {
                        "verdict": d_verdict if bound else "unverified",
                        "superseded": not bound,
                        "expand_upstream": d_verdict in ("verified", "drifted") and bound,
                    }
                    dir_verify_cache[dv_key] = dv_res
                if dv_res.get("superseded"):
                    continue
                walk_inputs.append(raw_inp)
                if not dv_res.get("expand_upstream"):
                    continue
                norm_dir, verified_members, _by_fold, manifest_err = (
                    _get_verified_dvc_dir_manifest_indexed(raw_inp, dir_manifest_cache)
                )
                if manifest_err is not None or norm_dir is None or verified_members is None:
                    continue
                dir_canon = declared_graph.canonical(norm_dir)
                if dir_canon is None:
                    continue
                dir_producers = set(declared_graph.producers_for_output(dir_canon))
                dir_pfx = dir_canon + "/"
                for sub_rel, (m_md5, expected_sha) in sorted(verified_members.items()):
                    m_repo_rel = f"{norm_dir}/{sub_rel}"
                    m_canon = declared_graph.canonical(m_repo_rel)
                    if m_canon is None or not m_canon.startswith(dir_pfx):
                        continue
                    m_prods = declared_graph.producers_for_output(m_canon)
                    if not any(sid not in dir_producers for sid in m_prods):
                        continue
                    synth_rec: dict[str, Any] = {
                        "path": m_canon,
                        "hash_status": "matches-run" if expected_sha is not None else "changed-since-run",
                        "sha256": expected_sha,
                        "tool_hash": {"md5": m_md5},
                        "tool_hash_comparable": True,
                    }
                    walk_sha, walk_verified = _resolve_declared_record_run_sha256(
                        synth_rec,
                        m_canon,
                        repo_root,
                        hash_cache,
                        step_tool="dvc",
                    )
                    walk_inputs.append({
                        "path": m_canon,
                        "hash_status": "matches-run" if (walk_sha is not None and walk_verified) else "changed-since-run",
                        "sha256": walk_sha,
                        "tool_hash": {"md5": m_md5},
                        "tool_hash_comparable": True,
                        "_from_dvc_dir": True,
                    })
                continue
            walk_inputs.append(raw_inp)

        up_drifted: list[dict[str, Any]] = []
        up_unverified: list[dict[str, Any]] = []
        hit_cycle = False
        hit_depth_limit = False
        max_subdepth = 0
        emitted_stage_findings: set[tuple[Any, ...]] = set()
        emitted_live_stage_drift: set[tuple[str, int]] = set()

        for inp in walk_inputs:
            if not isinstance(inp, dict):
                continue
            status = inp.get("hash_status")
            if isinstance(status, str) and status in claim_declared_dag._DECLARED_NO_PATH:
                continue
            is_param_input = isinstance(status, str) and status in ("params-match", "params-changed")
            canon_in = declared_graph.canonical(inp.get("path"))
            if canon_in is None:
                continue

            candidates = declared_graph.producers_for_output(canon_in)
            if not candidates:
                continue

            # Disambiguate competing producers strictly by proven run-time handoff digest across
            # ALL candidates (never matching on dirty export-time `changed-since-run` SHAs).
            chosen_up: str | None = None
            if len(candidates) == 1:
                chosen_up = candidates[0]
            else:
                in_sha, _in_tv = _resolve_declared_record_run_sha256(
                    inp,
                    canon_in,
                    repo_root,
                    hash_cache,
                    step_tool=cur_step.get("tool"),
                    raw_step=cur_step,
                    table_rel=table_rel if hop == 2 else None,
                    yaml_cache=yaml_cache,
                )
                if in_sha is not None:
                    sha_matched: list[str] = []
                    for sid in candidates:
                        s_obj = declared_steps_meta.get(sid)
                        if not isinstance(s_obj, dict):
                            continue
                        s_direct, _s_dir = _indexed_outputs(sid)
                        for ro in s_direct.get(canon_in, ()):
                            ro_sha, _ro_tv = _resolve_declared_record_run_sha256(
                                ro,
                                canon_in,
                                repo_root,
                                hash_cache,
                                step_tool=s_obj.get("tool"),
                                raw_step=s_obj,
                                table_rel=canon_in,
                                yaml_cache=yaml_cache,
                            )
                            if ro_sha == in_sha:
                                sha_matched.append(sid)
                                break
                    if len(sha_matched) == 1:
                        chosen_up = sha_matched[0]

            next_via = via_chain + [canon_in]
            if chosen_up is None:
                up_unverified.append({
                    "path": canon_in,
                    "hash_status": "ambiguous-upstream-producers",
                    "code": "declared_upstream_ambiguous",
                    "upstream_steps": list(candidates),
                    "hop": hop,
                    "via": next_via,
                })
                continue

            if chosen_up in active_stack:
                hit_cycle = True
                up_unverified.append({
                    "path": canon_in,
                    "hash_status": "cycle",
                    "code": "declared_chain_cycle",
                    "upstream_step": chosen_up,
                    "hop": hop,
                    "via": next_via,
                })
                continue

            if hop > claim_declared_dag.MAX_WALK_DEPTH:
                hit_depth_limit = True
                max_subdepth = max(max_subdepth, 1)
                up_unverified.append({
                    "path": canon_in,
                    "hash_status": "max-depth-exceeded",
                    "code": "declared_chain_depth_exceeded",
                    "upstream_step": chosen_up,
                    "hop": hop,
                    "via": next_via,
                })
                continue
            max_subdepth = max(max_subdepth, 1)

            up_step = declared_steps_meta.get(chosen_up)
            if not isinstance(up_step, dict) or up_step.get("conflict"):
                up_unverified.append({
                    "path": canon_in,
                    "hash_status": "conflicting-step-metadata" if up_step else "step-metadata-unavailable",
                    "code": "declared_upstream_unverified",
                    "upstream_step": chosen_up,
                    "hop": hop,
                    "via": next_via,
                })
                continue

            # Locate the upstream output record matching `canon_in` (direct file/dir or ancestor dir)
            # in O(1) using the lazily built per-step canonical output index.
            up_direct_map, up_dir_map = _indexed_outputs(chosen_up)
            direct_outs = up_direct_map.get(canon_in, [])
            out_rec: dict[str, Any] | None = direct_outs[0] if len(direct_outs) == 1 else None
            is_dir_match = out_rec is not None and claim_declared_dag._is_dir_record(out_rec)
            if out_rec is None and not direct_outs and up_dir_map:
                # Matched via a declared directory output ancestor.
                parts = canon_in.split("/")
                for depth in range(len(parts) - 1, 0, -1):
                    prefix = "/".join(parts[:depth])
                    dir_matches = up_dir_map.get(prefix, [])
                    if dir_matches:
                        out_rec = dir_matches[0]
                        is_dir_match = True
                        break

            # Evaluate upstream step output + handoff against `inp`.
            if out_rec is None:
                up_unverified.append({
                    "path": canon_in,
                    "hash_status": "upstream-output-ambiguous",
                    "code": "declared_upstream_unverified",
                    "upstream_step": chosen_up,
                    "hop": hop,
                    "via": next_via,
                })
                continue

            matched_out_canon = (
                declared_graph.canonical(out_rec.get("path"))
                if is_dir_match
                else canon_in
            ) or canon_in

            # When traversing from a superseded DVC stage's live lock dependencies
            # (`override_inputs is not None`), confirm `chosen_up` is still attributable to this
            # live input before propagating any contradictions (prevents retired producers whose
            # old export still shares `canon_in` from emitting false handoff/input contradictions).
            if override_inputs is not None:
                if up_step.get("tool") == "dvc":
                    if not _dvc_lock_stage_lists_output(
                        up_step, matched_out_canon, repo_root, yaml_cache
                    ):
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": "retired-or-unconfirmed-upstream-producer",
                            "code": "declared_upstream_export_stale",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                        continue
                else:
                    in_sha_live = _effective_declared_record_sha256(inp)
                    out_sha_up = _effective_declared_record_sha256(out_rec)
                    if is_dir_match or in_sha_live is None or out_sha_up != in_sha_live:
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": "unconfirmed-upstream-producer",
                            "code": "declared_upstream_export_stale",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                        continue

            # For a synthesized `.dir` member whose upstream producer was retired from live
            # `dvc.lock` (stage removed or output renamed away), degrade to stale export instead
            # of propagating old raw-input drift while the consumer `.dir` manifest is valid.
            if (
                override_inputs is None
                and inp.get("_from_dvc_dir")
                and up_step.get("tool") == "dvc"
                and _dvc_lock_stage_retired(
                    up_step,
                    matched_out_canon,
                    repo_root,
                    yaml_cache,
                    dir_cache=dir_cache,
                    stage_binding_cache=stage_binding_cache,
                )
            ):
                up_unverified.append({
                    "path": canon_in,
                    "hash_status": "retired-or-unconfirmed-upstream-producer",
                    "code": "declared_upstream_export_stale",
                    "upstream_step": chosen_up,
                    "hop": hop,
                    "via": next_via,
                })
                continue

            # For DVC upstream steps, inspect live `dvc.lock` outs, deps, AND params against disk
            # BEFORE treating a superseded export as a clean rerun (`declared_upstream_export_stale`).
            if up_step.get("tool") == "dvc":
                rem_depth_live = max(0, claim_declared_dag.MAX_WALK_DEPTH - hop)
                if (chosen_up, rem_depth_live) in emitted_live_stage_drift:
                    continue
                lk_key = (chosen_up, matched_out_canon)
                lk_res = live_lock_memo.get(lk_key)
                if lk_res is None:
                    lk_res = _inspect_live_dvc_lock_stage(
                        up_step,
                        matched_out_canon,
                        repo_root,
                        hash_cache,
                        yaml_cache,
                        dir_cache=dir_cache,
                        stage_binding_cache=stage_binding_cache,
                        dir_manifest_cache=dir_manifest_cache,
                    )
                    live_lock_memo[lk_key] = lk_res
                lock_state, live_items, live_input_recs = lk_res
                if lock_state == "live_drifted":
                    is_stage_wide_drift = bool(live_items) and all(
                        it.get("code") != "declared_upstream_output_drifted" for it in live_items
                    )
                    if is_stage_wide_drift:
                        emitted_live_stage_drift.add((chosen_up, rem_depth_live))
                    for item in live_items:
                        up_drifted.append(
                            _annotate(
                                item,
                                upstream_step=chosen_up,
                                hop=hop,
                                via=next_via,
                                is_drifted=True,
                            )
                        )
                    continue
                if lock_state in ("clean_rerun", "unverifiable"):
                    up_unverified.append({
                        "path": canon_in,
                        "hash_status": "export-stale-vs-live-lock",
                        "code": "declared_upstream_export_stale",
                        "upstream_step": chosen_up,
                        "hop": hop,
                        "via": next_via,
                    })
                    # Follow ONLY the live lock's actual bound deps/params (even when an unrelated
                    # `.dir` dep made the stage `unverifiable`) and memoize cleanly across depths!
                    if live_input_recs:
                        rem_depth = max(0, claim_declared_dag.MAX_WALK_DEPTH - hop)
                        live_comp_key = (chosen_up, matched_out_canon)
                        cached_live_comp = live_complete_memo.get(live_comp_key)
                        if (
                            cached_live_comp is not None
                            and hop + cached_live_comp[2] <= claim_declared_dag.MAX_WALK_DEPTH
                        ):
                            sub_dr_rel, sub_uv_rel, sub_h = cached_live_comp
                            max_subdepth = max(max_subdepth, 1 + sub_h)
                            up_drifted.extend(
                                _materialize_items(sub_dr_rel, base_hop=hop, base_via=next_via)
                            )
                            up_unverified.extend(
                                _materialize_items(sub_uv_rel, base_hop=hop, base_via=next_via)
                            )
                        else:
                            live_memo_key = (f"live:{chosen_up}", matched_out_canon, rem_depth)
                            cached_live = step_memo.get(live_memo_key)
                            if cached_live is not None:
                                sub_dr_rel, sub_uv_rel, sub_dl, sub_h = cached_live
                                if sub_dl:
                                    hit_depth_limit = True
                                max_subdepth = max(max_subdepth, 1 + sub_h)
                                up_drifted.extend(
                                    _materialize_items(sub_dr_rel, base_hop=hop, base_via=next_via)
                                )
                                up_unverified.extend(
                                    _materialize_items(sub_uv_rel, base_hop=hop, base_via=next_via)
                                )
                            else:
                                rec_dr, rec_uv, rec_cycle, rec_dl, rec_h = _walk_upstream(
                                    chosen_up,
                                    active_stack | {chosen_up},
                                    hop + 1,
                                    next_via,
                                    matched_out_canon,
                                    override_inputs=live_input_recs,
                                )
                                if rec_cycle:
                                    hit_cycle = True
                                if rec_dl:
                                    hit_depth_limit = True
                                max_subdepth = max(max_subdepth, 1 + rec_h)
                                rec_dr_d = _dedupe(rec_dr)
                                rec_uv_d = _dedupe(rec_uv)
                                if not rec_cycle:
                                    rel_dr = _relativize_items(
                                        rec_dr_d, base_hop=hop, base_via_len=len(next_via)
                                    )
                                    rel_uv = _relativize_items(
                                        rec_uv_d, base_hop=hop, base_via_len=len(next_via)
                                    )
                                    if not rec_dl:
                                        live_complete_memo[live_comp_key] = (
                                            rel_dr,
                                            rel_uv,
                                            rec_h,
                                        )
                                    else:
                                        step_memo[live_memo_key] = (
                                            rel_dr,
                                            rel_uv,
                                            rec_dl,
                                            rec_h,
                                        )
                                up_drifted.extend(rec_dr_d)
                                up_unverified.extend(rec_uv_d)
                    continue

            if is_dir_match:
                if up_step.get("tool") == "dvc" and canon_in == matched_out_canon:
                    # Whole-directory DVC output handoff: cryptographically verify the upstream
                    # `.dir` output against live disk AND verify `.dir` MD5 handoff agreement.
                    d_verdict, d_reason, _d_code = _verify_dvc_dir_input_cached(
                        out_rec, repo_root, hash_cache, dir_raw_cache
                    )
                    if d_verdict == "drifted":
                        if _dvc_lock_binds_output_record(
                            up_step,
                            out_rec,
                            matched_out_canon,
                            repo_root,
                            yaml_cache,
                            dir_cache=dir_cache,
                            stage_binding_cache=stage_binding_cache,
                            allow_dir=True,
                        ):
                            up_drifted.append({
                                "path": canon_in,
                                "hash_status": d_reason or "directory-drifted",
                                "code": "declared_upstream_output_drifted",
                                "upstream_step": chosen_up,
                                "hop": hop,
                                "via": next_via,
                            })
                        else:
                            up_unverified.append({
                                "path": canon_in,
                                "hash_status": d_reason or "directory-drifted",
                                "code": "declared_upstream_unverified",
                                "upstream_step": chosen_up,
                                "hop": hop,
                                "via": next_via,
                            })
                    elif d_verdict != "verified":
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": d_reason or "upstream-directory-output",
                            "code": "declared_upstream_unverified",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                    else:
                        out_th = _normalize_tool_hash(out_rec.get("tool_hash"), allow_dir=True)
                        in_th = _normalize_tool_hash(inp.get("tool_hash"), allow_dir=True)
                        out_comp = out_rec.get("tool_hash_comparable") is not False
                        in_comp = inp.get("tool_hash_comparable") is not False
                        if (
                            out_comp
                            and in_comp
                            and out_th
                            and in_th
                            and out_th.get("md5", "").endswith(".dir")
                            and in_th.get("md5", "").endswith(".dir")
                        ):
                            if out_th != in_th:
                                if _dvc_lock_binds_output_record(
                                    up_step,
                                    out_rec,
                                    matched_out_canon,
                                    repo_root,
                                    yaml_cache,
                                    dir_cache=dir_cache,
                                    stage_binding_cache=stage_binding_cache,
                                    allow_dir=True,
                                ):
                                    up_drifted.append({
                                        "path": canon_in,
                                        "hash_status": "handoff-digest-mismatch",
                                        "code": "declared_chain_handoff_mismatch",
                                        "upstream_step": chosen_up,
                                        "hop": hop,
                                        "via": next_via,
                                    })
                                else:
                                    up_unverified.append({
                                        "path": canon_in,
                                        "hash_status": "handoff-digest-mismatch-unproven",
                                        "code": "declared_chain_handoff_unverified",
                                        "upstream_step": chosen_up,
                                        "hop": hop,
                                        "via": next_via,
                                    })
                        else:
                            up_unverified.append({
                                "path": canon_in,
                                "hash_status": "upstream-directory-output",
                                "code": "declared_upstream_unverified",
                                "upstream_step": chosen_up,
                                "hop": hop,
                                "via": next_via,
                            })
                elif up_step.get("tool") == "dvc" and canon_in != matched_out_canon:
                    # Single file consumed from an upstream DVC `.dir` output: verify the `.dir`
                    # manifest cryptographically binds `canon_in` (cached O(1) per directory),
                    # verify the upstream `.dir` output against live disk (cached O(1) per dir),
                    # and verify inter-step digest handoff against consumer `inp`.
                    norm_dir, exp_members, exp_by_fold, m_err = (
                        _get_verified_dvc_dir_manifest_indexed(out_rec, dir_manifest_cache)
                    )
                    found_m = (
                        _lookup_verified_dvc_dir_member(
                            norm_dir,
                            exp_members,
                            canon_in,
                            root_real,
                            dir_cache=dir_cache,
                            by_fold=exp_by_fold,
                        )
                        if (m_err is None and norm_dir is not None and exp_members is not None)
                        else None
                    )
                    if found_m is None:
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": "upstream-directory-output",
                            "code": "declared_upstream_unverified",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                    else:
                        d_verdict, d_reason, _d_code = _verify_dvc_dir_input_cached(
                            out_rec, repo_root, hash_cache, dir_raw_cache
                        )
                        if d_verdict == "drifted":
                            if _dvc_lock_binds_output_record(
                                up_step,
                                out_rec,
                                matched_out_canon,
                                repo_root,
                                yaml_cache,
                                dir_cache=dir_cache,
                                stage_binding_cache=stage_binding_cache,
                                allow_dir=True,
                            ):
                                up_drifted.append({
                                    "path": canon_in,
                                    "hash_status": d_reason or "directory-drifted",
                                    "code": "declared_upstream_output_drifted",
                                    "upstream_step": chosen_up,
                                    "hop": hop,
                                    "via": next_via,
                                })
                            else:
                                up_unverified.append({
                                    "path": canon_in,
                                    "hash_status": d_reason or "directory-drifted",
                                    "code": "declared_upstream_unverified",
                                    "upstream_step": chosen_up,
                                    "hop": hop,
                                    "via": next_via,
                                })
                        elif d_verdict != "verified":
                            up_unverified.append({
                                "path": canon_in,
                                "hash_status": d_reason or "upstream-directory-output",
                                "code": "declared_upstream_unverified",
                                "upstream_step": chosen_up,
                                "hop": hop,
                                "via": next_via,
                            })
                        else:
                            m_md5, m_sha = found_m
                            out_sha = m_sha
                            if out_sha is None:
                                live_md5, md5_ident, md5_err, _ = (
                                    hash_cache.digest_with_identity_contained(
                                        canon_in, repo_root, algo="md5"
                                    )
                                )
                                live_sha, sha_ident, sha_err, _ = (
                                    hash_cache.sha256_with_identity_contained(
                                        canon_in, repo_root
                                    )
                                )
                                if (
                                    md5_err is None
                                    and sha_err is None
                                    and live_md5 is not None
                                    and live_sha is not None
                                    and md5_ident is not None
                                    and sha_ident == md5_ident
                                    and live_md5.lower() == m_md5.lower()
                                ):
                                    out_sha = live_sha
                            if out_sha is None:
                                up_unverified.append({
                                    "path": canon_in,
                                    "hash_status": "changed-while-read",
                                    "code": "declared_upstream_unverified",
                                    "upstream_step": chosen_up,
                                    "hop": hop,
                                    "via": next_via,
                                })
                            else:
                                in_sha, in_tv = _resolve_declared_record_run_sha256(
                                    inp,
                                    canon_in,
                                    repo_root,
                                    hash_cache,
                                    step_tool=cur_step.get("tool"),
                                    raw_step=cur_step,
                                    table_rel=cur_out_rel if hop == 2 else None,
                                    yaml_cache=yaml_cache,
                                )
                                if in_sha is not None:
                                    if out_sha != in_sha:
                                        if in_tv or _dvc_lock_binds_output_record(
                                            up_step,
                                            out_rec,
                                            matched_out_canon,
                                            repo_root,
                                            yaml_cache,
                                            dir_cache=dir_cache,
                                            stage_binding_cache=stage_binding_cache,
                                            allow_dir=True,
                                        ):
                                            up_drifted.append({
                                                "path": canon_in,
                                                "hash_status": "handoff-digest-mismatch",
                                                "code": "declared_chain_handoff_mismatch",
                                                "upstream_step": chosen_up,
                                                "upstream_sha256": out_sha,
                                                "consumer_sha256": in_sha,
                                                "hop": hop,
                                                "via": next_via,
                                            })
                                        else:
                                            up_unverified.append({
                                                "path": canon_in,
                                                "hash_status": "handoff-digest-mismatch-unproven",
                                                "code": "declared_chain_handoff_unverified",
                                                "upstream_step": chosen_up,
                                                "hop": hop,
                                                "via": next_via,
                                            })
                                else:
                                    in_th = _normalize_tool_hash(inp.get("tool_hash"), allow_dir=False)
                                    if (
                                        inp.get("tool_hash_comparable") is not False
                                        and in_th
                                        and "md5" in in_th
                                    ):
                                        if in_th["md5"].lower() != m_md5.lower():
                                            up_drifted.append({
                                                "path": canon_in,
                                                "hash_status": "handoff-digest-mismatch",
                                                "code": "declared_chain_handoff_mismatch",
                                                "upstream_step": chosen_up,
                                                "hop": hop,
                                                "via": next_via,
                                            })
                                    else:
                                        up_unverified.append({
                                            "path": canon_in,
                                            "hash_status": "upstream-directory-output",
                                            "code": "declared_upstream_unverified",
                                            "upstream_step": chosen_up,
                                            "hop": hop,
                                            "via": next_via,
                                        })
                else:
                    up_unverified.append({
                        "path": canon_in,
                        "hash_status": "upstream-directory-output",
                        "code": "declared_upstream_unverified",
                        "upstream_step": chosen_up,
                        "hop": hop,
                        "via": next_via,
                    })
            else:
                out_status = out_rec.get("hash_status")
                if isinstance(out_status, str) and out_status in _DECLARED_OUTPUT_DRIFT_STATUSES:
                    restored = _live_file_matches_declared_record(
                        out_rec,
                        canon_in,
                        repo_root,
                        hash_cache,
                        step_tool=up_step.get("tool"),
                        raw_step=up_step,
                        table_rel=canon_in,
                        yaml_cache=yaml_cache,
                    )
                    if restored == "tool-verified":
                        pass
                    elif restored == "at-export":
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": "at-export",
                            "code": "declared_upstream_not_tool_verified",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                    elif (
                        out_status == "changed-since-run"
                        and not isinstance(out_rec.get("recorded"), dict)
                        and not _rec_has_timing_bound(out_rec)
                        and _has_malformed_tool_hash(out_rec)
                    ):
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": "malformed-tool-hash",
                            "code": "declared_upstream_unverified",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                    else:
                        up_drifted.append({
                            "path": canon_in,
                            "hash_status": out_status,
                            "code": "declared_upstream_output_drifted",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                elif out_status == "at-export":
                    out_mtime_res = _check_declared_step_output_mtime(
                        up_step, canon_in, repo_root, root_real, hash_cache, None
                    )
                    if out_mtime_res == "drifted":
                        up_drifted.append({
                            "path": canon_in,
                            "hash_status": "mtime-changed-on-disk",
                            "code": "declared_upstream_output_drifted",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                    else:
                        up_unverified.append({
                            "path": canon_in,
                            "hash_status": "at-export",
                            "code": "declared_upstream_not_tool_verified",
                            "upstream_step": chosen_up,
                            "hop": hop,
                            "via": next_via,
                        })
                elif out_status == "matches-run":
                    # Check live disk bytes of the produced output itself (catches tampering of
                    # generated parameter files or upstream outputs after a downstream rerun).
                    out_sha_live = _effective_declared_record_sha256(out_rec)
                    if out_sha_live is not None:
                        cur_sha, err_k, _err_d = hash_cache.sha256_contained(canon_in, repo_root)
                        if err_k == "missing" or (
                            err_k is None and cur_sha is not None and cur_sha != out_sha_live
                        ):
                            if _dvc_lock_binds_output_record(
                                up_step,
                                out_rec,
                                canon_in,
                                repo_root,
                                yaml_cache,
                                dir_cache=dir_cache,
                                stage_binding_cache=stage_binding_cache,
                            ):
                                up_drifted.append({
                                    "path": canon_in,
                                    "hash_status": "missing-on-disk" if err_k == "missing" else "changed-on-disk",
                                    "code": "declared_upstream_output_drifted",
                                    "upstream_step": chosen_up,
                                    "hop": hop,
                                    "via": next_via,
                                })
                            else:
                                up_unverified.append({
                                    "path": canon_in,
                                    "hash_status": "missing-on-disk" if err_k == "missing" else "changed-on-disk",
                                    "code": "declared_upstream_unverified",
                                    "upstream_step": chosen_up,
                                    "hop": hop,
                                    "via": next_via,
                                })
                        elif err_k is not None:
                            up_unverified.append({
                                "path": canon_in,
                                "hash_status": err_k,
                                "code": "declared_upstream_unverified",
                                "upstream_step": chosen_up,
                                "hop": hop,
                                "via": next_via,
                            })
                else:
                    up_unverified.append({
                        "path": canon_in,
                        "hash_status": str(out_status or "unknown"),
                        "code": "declared_upstream_unverified",
                        "upstream_step": chosen_up,
                        "hop": hop,
                        "via": next_via,
                    })

                # Inter-step handoff check: timing & recorded digest agreement.
                exp_f = _finite_float(out_rec.get("expected_mtime"))
                not_after_f = _finite_float(inp.get("not_after_mtime"))
                if (
                    exp_f is not None
                    and not_after_f is not None
                    and exp_f > not_after_f + eds._MTIME_SLACK
                ):
                    up_drifted.append({
                        "path": canon_in,
                        "hash_status": "upstream-output-newer-than-consumer",
                        "code": "declared_chain_handoff_mismatch",
                        "upstream_step": chosen_up,
                        "hop": hop,
                        "via": next_via,
                    })
                else:
                    out_sha, out_tool_verified = _resolve_declared_record_run_sha256(
                        out_rec,
                        canon_in,
                        repo_root,
                        hash_cache,
                        step_tool=up_step.get("tool"),
                        raw_step=up_step,
                        table_rel=canon_in,
                        yaml_cache=yaml_cache,
                    )
                    in_sha, in_tool_verified = _resolve_declared_record_run_sha256(
                        inp,
                        canon_in,
                        repo_root,
                        hash_cache,
                        step_tool=cur_step.get("tool"),
                        raw_step=cur_step,
                        table_rel=table_rel if hop == 2 else None,
                        yaml_cache=yaml_cache,
                    )
                    if out_sha is not None and in_sha is not None and out_sha != in_sha:
                        proven_handoff_mismatch = (
                            (out_tool_verified and in_tool_verified)
                            or _dvc_lock_binds_output_record(
                                up_step,
                                out_rec,
                                canon_in,
                                repo_root,
                                yaml_cache,
                                dir_cache=dir_cache,
                                stage_binding_cache=stage_binding_cache,
                            )
                        )
                        if proven_handoff_mismatch:
                            up_drifted.append({
                                "path": canon_in,
                                "hash_status": "handoff-digest-mismatch",
                                "code": "declared_chain_handoff_mismatch",
                                "upstream_step": chosen_up,
                                "upstream_sha256": out_sha,
                                "consumer_sha256": in_sha,
                                "hop": hop,
                                "via": next_via,
                            })
                        else:
                            up_unverified.append({
                                "path": canon_in,
                                "hash_status": "handoff-digest-mismatch-unproven",
                                "code": "declared_chain_handoff_unverified",
                                "upstream_step": chosen_up,
                                "hop": hop,
                                "via": next_via,
                            })

            # Check `chosen_up`'s own stage-wide inputs/params + recurse further upstream.
            # Per-output verification for `out_rec` / `canon_in` (including live `.dir`
            # checks for every distinct directory output) has already run above, so stage-wide
            # input verification (`verify_table_output=False`) is independent of which output
            # was consumed and is memoized once per `chosen_up` using relative hop/via offsets
            # and exact height `sub_height`.
            comp_key = (chosen_up,)
            rem_depth = max(0, claim_declared_dag.MAX_WALK_DEPTH - hop)
            memo_key = (chosen_up, rem_depth)
            if comp_key in emitted_stage_findings or memo_key in emitted_stage_findings:
                continue
            cached_comp = complete_memo.get(comp_key)
            if (
                cached_comp is not None
                and hop + cached_comp[2] <= claim_declared_dag.MAX_WALK_DEPTH
            ):
                emitted_stage_findings.add(comp_key)
                sub_dr_rel, sub_uv_rel, sub_h = cached_comp
                max_subdepth = max(max_subdepth, 1 + sub_h)
                up_drifted.extend(
                    _materialize_items(sub_dr_rel, base_hop=hop, base_via=next_via)
                )
                up_unverified.extend(
                    _materialize_items(sub_uv_rel, base_hop=hop, base_via=next_via)
                )
                continue
            cached = step_memo.get(memo_key)
            if cached is not None:
                emitted_stage_findings.add(memo_key)
                sub_dr_rel, sub_uv_rel, sub_dl, sub_h = cached
                if sub_dl:
                    hit_depth_limit = True
                max_subdepth = max(max_subdepth, 1 + sub_h)
                up_drifted.extend(
                    _materialize_items(sub_dr_rel, base_hop=hop, base_via=next_via)
                )
                up_unverified.extend(
                    _materialize_items(sub_uv_rel, base_hop=hop, base_via=next_via)
                )
                continue

            s_dr, s_uv = _check_declared_step_inputs(
                chosen_up,
                table_rel=matched_out_canon,
                declared_steps_meta=declared_steps_meta,
                repo_root=repo_root,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
                dir_cache=dir_cache,
                stage_binding_cache=stage_binding_cache,
                dir_verify_cache=dir_verify_cache,
                dir_raw_cache=dir_raw_cache,
                dir_manifest_cache=dir_manifest_cache,
                verify_table_output=False,
            )
            rec_dr, rec_uv, rec_cycle, rec_dl, rec_h = _walk_upstream(
                chosen_up,
                active_stack | {chosen_up},
                hop + 1,
                next_via,
                matched_out_canon,
            )
            if rec_cycle:
                hit_cycle = True
            if rec_dl:
                hit_depth_limit = True
            max_subdepth = max(max_subdepth, 1 + rec_h)

            ann_dr = _dedupe(
                [
                    _annotate(item, upstream_step=chosen_up, hop=hop, via=next_via, is_drifted=True)
                    for item in s_dr
                ]
                + rec_dr
            )
            ann_uv = _dedupe(
                [
                    _annotate(item, upstream_step=chosen_up, hop=hop, via=next_via, is_drifted=False)
                    for item in s_uv
                ]
                + rec_uv
            )
            if not rec_cycle:
                rel_dr = _relativize_items(ann_dr, base_hop=hop, base_via_len=len(next_via))
                rel_uv = _relativize_items(ann_uv, base_hop=hop, base_via_len=len(next_via))
                if not rec_dl:
                    complete_memo[comp_key] = (rel_dr, rel_uv, rec_h)
                    emitted_stage_findings.add(comp_key)
                else:
                    step_memo[memo_key] = (rel_dr, rel_uv, rec_dl, rec_h)
                    emitted_stage_findings.add(memo_key)
            up_drifted.extend(ann_dr)
            up_unverified.extend(ann_uv)

        return _dedupe(up_drifted), _dedupe(up_unverified), hit_cycle, hit_depth_limit, max_subdepth

    chain_dr, chain_uv, _cy, _dl, _h = _walk_upstream(
        step_event_id,
        frozenset({step_event_id}),
        2,
        [],
        table_rel,
    )
    drifted.extend(chain_dr)
    unverified.extend(chain_uv)

    return _dedupe(drifted), _dedupe(unverified)


def _format_declared_issue_part(item: dict[str, Any]) -> str:
    base = f"{item['path']} ({item['hash_status']})"
    hop = item.get("hop")
    up = item.get("upstream_step")
    if isinstance(hop, int) and up:
        return f"{base} [hop {hop} via {up}]"
    if isinstance(hop, int):
        return f"{base} [hop {hop}]"
    return base


def _event_failed(ev: dict[str, Any], write: dict[str, Any]) -> bool:
    if write.get("tool_outcome") == "failure" or ev.get("tool_outcome") == "failure":
        return True
    exit_code = ev.get("bash_exit")
    return isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0


def _check_shell_call_isolation(
    write: dict[str, Any],
    ev: dict[str, Any],
    meta: dict[str, Any] | None,
    *,
    call_meta: _CallMetadataIndex,
    has_manifest_gap: bool,
    table_rel: str,
) -> dict[str, Any] | None:
    """Return an ``unverified`` verdict dict if the Bash call is compound/unisolated, else ``None``."""
    call_key = write.get("call")
    obs_id = write.get("observation_id") or ev.get("observation_id")
    if has_manifest_gap:
        return {
            "verdict": "unverified",
            "code": "compound_or_unisolated_shell_call",
            "message": (
                f"unreadable/irregular manifest coverage gap prevents proving that call "
                f"{call_key or '?'} writing {table_rel} was an isolated single-script run"
            ),
            "event_id": ev.get("event_id"),
        }

    counts = call_meta.lookup(call_key, obs_id)
    reasons: list[str] = []
    if counts["action_count"] != 1:
        reasons.append(f"action_count={counts['action_count']}")
    if counts["data_command_count"] > 0:
        reasons.append(f"data_command_count={counts['data_command_count']}")
    if counts["skip_count"] > 0:
        reasons.append(f"skip_count={counts['skip_count']}")
    if counts["has_stages_not_recorded"] or (meta and meta.get("stages_not_recorded")):
        reasons.append("stages_not_recorded>0")

    call_isolation = meta.get("call_isolation") if meta else None
    if call_isolation == "unisolated":
        reasons.append("call_isolation=unisolated")
    elif call_isolation is not None and call_isolation != "single-stage":
        reasons.append(f"call_isolation={call_isolation}")

    bash_cmd = meta.get("bash_cmd") if meta else None
    has_placeholders = _has_redaction_placeholder(bash_cmd)
    if has_placeholders:
        if call_isolation == "single-stage":
            if not _is_isolated_single_script_cmd(bash_cmd, allow_placeholders=True):
                reasons.append("bash_cmd_not_isolated_single_script")
        elif not reasons:
            # Redacted shell command with no hook-time pre-redaction `call_isolation == "single-stage"`:
            # redaction could hide a quoted command substitution like `"$(echo x > t.csv)"`.
            return {
                "verdict": "unverified",
                "code": "redacted_shell_call_unprovable",
                "message": (
                    f"observed Bash call {call_key or '?'} writing {table_rel} has redacted "
                    "command text without hook-time call_isolation='single-stage'; "
                    "cannot prove no hidden command substitution ran"
                ),
                "event_id": ev.get("event_id"),
                "reasons": ["redacted_bash_cmd_without_single_stage_isolation"],
            }
    else:
        if not _is_isolated_single_script_cmd(bash_cmd, allow_placeholders=False):
            reasons.append("bash_cmd_not_isolated_single_script")

    if not reasons:
        return None
    return {
        "verdict": "unverified",
        "code": "compound_or_unisolated_shell_call",
        "message": (
            f"observed Bash call {call_key or '?'} writing {table_rel} is not provably "
            f"an isolated single-script command ({', '.join(reasons)})"
        ),
        "event_id": ev.get("event_id"),
        "reasons": reasons,
    }


def _evaluate_script_event(
    ev: dict[str, Any],
    *,
    write: dict[str, Any],
    table_rel: str,
    allowed_scripts: set[str],
    repo_root: Path,
    manifest_meta: dict[str, dict[str, Any]],
    call_meta: _CallMetadataIndex,
    has_manifest_gap: bool,
    hash_cache: _FileHashCache,
) -> dict[str, Any]:
    """Evaluate a single manifest event attached to a sole current observed write.

    Returns a dict with ``verdict`` in ``("verified", "unverified", "contradiction")``,
    ``code``, ``message``, and optional diagnostic fields.
    """
    event_id = ev.get("event_id")
    meta = manifest_meta.get(event_id) if isinstance(event_id, str) else None
    if meta and meta.get("conflict"):
        return {
            "verdict": "unverified",
            "code": "conflicting_manifest_event_metadata",
            "message": (
                f"duplicate manifest entries for event {event_id!r} disagree on script metadata; "
                "cannot verify producer"
            ),
            "event_id": event_id,
        }

    # Enforce local shell-call isolation BEFORE both positive verified AND negative
    # undeclared_observed_producer contradiction. Global `has_manifest_gap` is deferred
    # until after locally proven contradictions (undeclared / pre-run-proven drifted
    # producer) so an unrelated corrupt manifest cannot suppress a genuine contradiction,
    # while still gating positive Tier-2 certification.
    iso_fail = _check_shell_call_isolation(
        write,
        ev,
        meta,
        call_meta=call_meta,
        has_manifest_gap=False,
        table_rel=table_rel,
    )
    if iso_fail is not None:
        return iso_fail
    manifest_gap_fail = (
        _check_shell_call_isolation(
            write,
            ev,
            meta,
            call_meta=call_meta,
            has_manifest_gap=True,
            table_rel=table_rel,
        )
        if has_manifest_gap
        else None
    )

    raw_script = ev.get("script")
    if raw_script is None and meta:
        raw_script = meta.get("raw_script")
    script_rel = meta.get("script_rel") if meta else None
    if script_rel is None and isinstance(raw_script, str) and raw_script.strip():
        script_rel = _frame_lineage_path(raw_script, None, None, repo_root)

    if not raw_script or not str(raw_script).strip():
        return {
            "verdict": "unverified",
            "code": "unattributed_bash_write",
            "message": (
                f"observed write to {table_rel} is linked to event {event_id or '?'} "
                "without a file-backed script path"
            ),
            "event_id": event_id,
        }

    if script_rel is None:
        return {
            "verdict": "unverified",
            "code": "unframed_producer_script",
            "message": (
                f"producing script {raw_script!r} for {table_rel} could not be framed "
                "inside the repository"
            ),
            "event_id": event_id,
            "raw_script": raw_script,
        }

    root_real = os.path.realpath(repo_root)
    canon_script_rel = _canonical_repo_rel(script_rel, root_real) or script_rel
    if script_rel not in allowed_scripts and canon_script_rel not in allowed_scripts:
        return {
            "verdict": "contradiction",
            "code": "undeclared_observed_producer",
            "message": (
                f"sole observed current write to {table_rel} came from {script_rel}, "
                "which is not in this claim's (or upstream claims') declared scripts/checks"
            ),
            "event_id": event_id,
            "script": script_rel,
        }

    current_sha, err_kind, err_detail = hash_cache.sha256_contained(script_rel, repo_root)
    if err_kind == "unsafe":
        return {
            "verdict": "contradiction",
            "code": "producer_script_unsafe",
            "message": f"producing script {script_rel} is unsafe on disk ({err_detail})",
            "event_id": event_id,
            "script": script_rel,
        }
    if err_kind == "missing":
        return {
            "verdict": "contradiction",
            "code": "producer_script_missing",
            "message": f"producing script {script_rel} is missing on disk",
            "event_id": event_id,
            "script": script_rel,
        }
    if err_kind is not None or current_sha is None:
        return {
            "verdict": "contradiction",
            "code": "producer_script_unreadable",
            "message": f"producing script {script_rel} is unreadable ({err_detail})",
            "event_id": event_id,
            "script": script_rel,
        }

    if meta and meta.get("script_sha256_sanitized"):
        return {
            "verdict": "unverified",
            "code": "producer_script_sha256_sanitized",
            "message": (
                f"recorded script_sha256 for {script_rel} was computed over sanitized text "
                "and cannot be compared to disk bytes"
            ),
            "event_id": event_id,
            "script": script_rel,
        }

    recorded_sha = meta.get("script_sha256") if meta else None
    if recorded_sha is None:
        return {
            "verdict": "unverified",
            "code": "producer_script_sha256_missing",
            "message": (
                f"manifest event {event_id or '?'} for {script_rel} has no valid script_sha256; "
                "cannot verify script has not drifted since the run"
            ),
            "event_id": event_id,
            "script": script_rel,
        }

    sha_origin = meta.get("script_sha256_origin") if meta else None
    if sha_origin not in _EXECUTION_BOUND_SCRIPT_ORIGINS:
        # [R6-P2-4 + R9-P2-4] Only a pre-run-proven digest (`script_sha256_origin == "pre-run-proven"`)
        # proves the bytes that executed. Any post-run digest (`hook-post`, `stop-backfill`, or
        # legacy/unknown) cannot positively prove script drift (e.g. a script rewritten A -> B
        # before Post or Stop and later restored to A), so it must degrade to `unverified`.
        origin_label = sha_origin or "unknown/legacy"
        return {
            "verdict": "unverified",
            "code": "producer_script_not_pre_run_proven",
            "message": (
                f"recorded script_sha256 for {script_rel} is not pre-run-proven "
                f"(origin={origin_label!r}); cannot prove pre-execution script identity or drift"
            ),
            "event_id": event_id,
            "script": script_rel,
            "script_sha256_origin": sha_origin,
        }

    if recorded_sha != current_sha:
        return {
            "verdict": "contradiction",
            "code": "producer_script_drifted",
            "message": (
                f"producing script {script_rel} changed since writing {table_rel} "
                f"(recorded {recorded_sha[:12]}..., disk {current_sha[:12]}...)"
            ),
            "event_id": event_id,
            "script": script_rel,
            "recorded_sha256": recorded_sha,
            "disk_sha256": current_sha,
        }

    if manifest_gap_fail is not None:
        return manifest_gap_fail

    if _event_failed(ev, write):
        return {
            "verdict": "unverified",
            "code": "producer_nonzero_exit",
            "message": (
                f"producing call for {script_rel} exited non-zero / failed while writing {table_rel}"
            ),
            "event_id": event_id,
            "script": script_rel,
        }

    return {
        "verdict": "verified",
        "code": "observed_sole_script_verified",
        "message": (
            f"sole observed current write to {table_rel} by declared script {script_rel} "
            f"(script_sha256 {current_sha[:12]}... [{sha_origin}] matches disk)"
        ),
        "event_id": event_id,
        "script": script_rel,
        "script_sha256": current_sha,
    }


def _evaluate_joined_declared_steps(
    write: dict[str, Any],
    *,
    table_rel: str,
    allowed_scripts: set[str],
    repo_root: Path,
    manifest_meta: dict[str, dict[str, Any]],
    call_meta: _CallMetadataIndex,
    has_manifest_gap: bool,
    declared_steps_meta: dict[str, dict[str, Any]],
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    declared_graph: claim_declared_dag.DeclaredStepGraph | None = None,
    has_declared_gap: bool = False,
    index: li.Index | None = None,
    allow_script_fallback: bool = True,
    chain_cache: dict[str, Any] | None = None,
    expected_tool: str | None = None,
) -> dict[str, Any]:
    """Evaluate an observed write that also matched ``declared_steps`` (DVC/Snakemake).

    Invariants:
      - Require an EXACT normalized ``workflow_file`` path match (or wrapper proof; NEVER
        basename-only!) between an observed workflow event's script path and the joined
        declared step; enforce ``joined_workflow_file_mismatch`` even under manifest gaps
        or compound multi-event shell calls, and return ``mismatched_step_ids`` so callers
        never reconsider rejected joins as standalone proof.
      - Under Tier-1 Authoritative Declared Provenance, a clean ``declared-tool-verified``
        step whose workflow file, configured workflow tool, output mtime, ``.dir``
        membership, metadata, and full transitive input/param chain all pass verifies even
        when the surrounding Bash hook call was compound/unisolated, exited non-zero, or
        hit an unrelated manifest gap.
      - Pre-run-proven workflow-script drift (``producer_script_drifted``) is checked even
        for multi-event compound calls.
      - Shell-call isolation, manifest completeness, and exit-code checks remain strictly
        enforced for Tier-2 ``observed_sole_script_verified`` fallback and ``at-export``
        steps.
    """
    events = [ev for ev in (write.get("events") or []) if isinstance(ev, dict)]
    declared_steps = [ds for ds in (write.get("declared_steps") or []) if isinstance(ds, dict)]
    call_key = write.get("call")

    if not events:
        return {
            "verdict": "unverified",
            "code": "compound_or_unisolated_shell_call",
            "message": (
                f"observed workflow call {call_key or '?'} writing {table_rel} contains "
                "0 manifest events; cannot isolate single workflow run"
            ),
        }

    root_real = os.path.realpath(repo_root)
    ev_infos: list[dict[str, Any]] = []
    for ev_item in events:
        ev_id = ev_item.get("event_id")
        ev_meta = manifest_meta.get(ev_id) if isinstance(ev_id, str) else None
        ev_raw_script = ev_item.get("script") or (ev_meta.get("raw_script") if ev_meta else None)
        ev_script_rel = (ev_meta.get("script_rel") if ev_meta else None) or (
            _frame_lineage_path(ev_raw_script, None, None, repo_root)
            if isinstance(ev_raw_script, str)
            else None
        )
        ev_canon = _canonical_repo_rel(ev_script_rel, root_real)
        ev_recorded_sha = (
            ev_meta.get("script_sha256")
            if ev_meta and not ev_meta.get("script_sha256_sanitized")
            else None
        )
        ev_sha_origin = ev_meta.get("script_sha256_origin") if ev_meta else None
        ev_infos.append({
            "ev": ev_item,
            "event_id": ev_id,
            "meta": ev_meta,
            "script_rel": ev_script_rel,
            "canon_script_rel": ev_canon,
            "recorded_sha": ev_recorded_sha,
            "sha_origin": ev_sha_origin,
        })

    ev = ev_infos[0]["ev"]
    event_id = ev_infos[0]["event_id"]
    meta = ev_infos[0]["meta"]
    script_rel = ev_infos[0]["script_rel"]
    canon_script_rel = ev_infos[0]["canon_script_rel"]
    recorded_sha = ev_infos[0]["recorded_sha"]
    sha_origin = ev_infos[0]["sha_origin"]

    isolation_error: dict[str, Any] | None = None
    if len(events) != 1:
        isolation_error = {
            "verdict": "unverified",
            "code": "compound_or_unisolated_shell_call",
            "message": (
                f"observed workflow call {call_key or '?'} writing {table_rel} contains "
                f"{len(events)} manifest events; cannot isolate single workflow run"
            ),
        }
    elif has_manifest_gap:
        isolation_error = {
            "verdict": "unverified",
            "code": "compound_or_unisolated_shell_call",
            "message": (
                f"unreadable/irregular manifest coverage gap prevents verifying joined workflow "
                f"call {call_key or '?'} writing {table_rel}"
            ),
        }
    elif meta and meta.get("conflict"):
        isolation_error = {
            "verdict": "unverified",
            "code": "conflicting_manifest_event_metadata",
            "message": (
                f"duplicate manifest entries for workflow event {event_id!r} disagree on "
                "script metadata; cannot verify producer"
            ),
            "event_id": event_id,
        }
    else:
        isolation_error = _check_shell_call_isolation(
            write,
            ev,
            meta,
            call_meta=call_meta,
            has_manifest_gap=has_manifest_gap,
            table_rel=table_rel,
        )

    def _check_wf_script_drift(info: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        s_rel = info["script_rel"]
        rec_sha = info["recorded_sha"]
        s_origin = info["sha_origin"]
        if not (s_rel and rec_sha):
            return None, None
        cur_sha, err_kind, err_detail = hash_cache.sha256_contained(s_rel, repo_root)
        if err_kind is not None or cur_sha is None:
            return {
                "verdict": "contradiction",
                "code": f"producer_script_{err_kind or 'unreadable'}",
                "message": f"workflow script {s_rel} is {err_kind or 'unreadable'} ({err_detail})",
                "script": s_rel,
            }, None
        # [R7-P2-1 + R9-P2-4] Only a pre-run-proven digest (`script_sha256_origin == "pre-run-proven"`)
        # can positively prove `producer_script_drifted`; post-run digests (`hook-post`, `stop-backfill`,
        # legacy) must never emit false contradictions when restored.
        if cur_sha != rec_sha and s_origin in _EXECUTION_BOUND_SCRIPT_ORIGINS:
            return {
                "verdict": "contradiction",
                "code": "producer_script_drifted",
                "message": (
                    f"workflow script {s_rel} changed since writing {table_rel} "
                    f"(recorded {rec_sha[:12]}..., disk {cur_sha[:12]}...)"
                ),
                "script": s_rel,
                "recorded_sha256": rec_sha,
                "disk_sha256": cur_sha,
            }, None
        return None, cur_sha

    wf_script_verified: dict[str, Any] | None = None
    if len(events) == 1:
        drift_err, cur_sha = _check_wf_script_drift(ev_infos[0])
        if drift_err is not None:
            return drift_err
        if (
            cur_sha is not None
            and allow_script_fallback
            and isolation_error is None
            and cur_sha == recorded_sha
            and sha_origin in _EXECUTION_BOUND_SCRIPT_ORIGINS
            and (script_rel in allowed_scripts or (canon_script_rel is not None and canon_script_rel in allowed_scripts))
            and not _event_failed(ev, write)
        ):
            wf_script_verified = {
                "verdict": "verified",
                "code": "observed_sole_script_verified",
                "message": (
                    f"sole observed current write to {table_rel} by declared workflow "
                    f"script {script_rel} (script_sha256 {cur_sha[:12]}... matches disk)"
                ),
                "script": script_rel,
                "script_sha256": cur_sha,
            }

    # Live-check ONLY joined declared steps whose canonicalized `workflow_file` EXACTLY
    # matches an observed workflow event (or wrapper).
    tool_verified_clean: list[dict[str, Any]] = []
    tool_verified_unv: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    malformed_steps: list[dict[str, Any]] = []
    ambiguous_drifted_steps: list[tuple[str, str]] = []
    at_export_steps: list[dict[str, Any]] = []
    workflow_mismatches: list[str] = []
    mismatched_step_ids: list[str] = []
    any_ev_is_snakemake = any(
        _is_snakemake_event(info["ev"], info["meta"], info["canon_script_rel"])
        for info in ev_infos
    )

    for ds in declared_steps:
        step_id = ds.get("event_id")
        origin = ds.get("declared_hash_origin")
        raw_step = declared_steps_meta.get(step_id) if isinstance(step_id, str) else None
        raw_wf = (
            raw_step.get("workflow_file")
            if raw_step is not None
            else (
                ds.get("workflow").get("file")
                if isinstance(ds.get("workflow"), dict)
                else None
            )
        )
        step_wf = _canonical_repo_rel(raw_wf, root_real)
        # [R15-P2-2] If this observed write proves a strictly newer Snakemake rerun than the
        # exported step (`obs_mtime == live_mtime > expected_mtime`), do not judge the newer rerun
        # by the superseded export's inputs or output mtime.
        if (
            isinstance(raw_step, dict)
            and _snakemake_export_superseded_by_observed(
                raw_step, table_rel, repo_root, root_real, hash_cache, write
            )
        ):
            continue
        matched_infos: list[dict[str, Any]] = []
        for info in ev_infos:
            ev_canon = info["canon_script_rel"]
            ev_id_i = info["event_id"]
            wrapper_matches_workflow = False
            if (
                index is not None
                and isinstance(raw_step, dict)
                and isinstance(raw_step.get("tool"), str)
                and raw_step.get("tool") in ("dvc", "snakemake")
            ):
                idx_ev = index.events.get(ev_id_i) if isinstance(ev_id_i, str) else None
                if isinstance(idx_ev, dict):
                    wrapper_matches_workflow = index._event_wrapper_ran_tool(
                        idx_ev,
                        raw_step["tool"],
                        raw_wf if isinstance(raw_wf, str) else None,
                        raw_step.get("step") if isinstance(raw_step.get("step"), str) else None,
                    )
            if wrapper_matches_workflow or (
                ev_canon is not None and step_wf is not None and ev_canon == step_wf
            ):
                matched_infos.append(info)
        if not matched_infos:
            # [R13-P2-3 + R14-P2-4 + R15-P2-1 + R15-P2-3] When a Snakemake declared step has
            # `workflow_file: null`, check its output drift/mtime and inputs when the observed
            # invocation is Snakemake (including custom `-s` workflow filenames) so drift blocks
            # `strict` (`unverified`) without falsely contradicting an unrelated Snakefile.
            if (
                step_wf is None
                and isinstance(raw_step, dict)
                and raw_step.get("tool") == "snakemake"
                and any_ev_is_snakemake
                and isinstance(step_id, str)
            ):
                if origin == "declared-drifted":
                    ambiguous_drifted_steps.append(
                        (step_id, "exported output drifted vs live disk/mtime")
                    )
                else:
                    dr_smk, _uv_smk = _check_declared_step_chain(
                        step_id,
                        table_rel=table_rel,
                        declared_steps_meta=declared_steps_meta,
                        declared_graph=declared_graph,
                        repo_root=repo_root,
                        hash_cache=hash_cache,
                        yaml_cache=yaml_cache,
                        has_declared_gap=has_declared_gap,
                        chain_cache=chain_cache,
                    )
                    out_mtime_drift = _check_declared_step_output_mtime(
                        raw_step, table_rel, repo_root, root_real, hash_cache, write
                    )
                    if dr_smk:
                        parts = ", ".join(_format_declared_issue_part(d) for d in dr_smk)
                        ambiguous_drifted_steps.append((step_id, f"drifted inputs/params: {parts}"))
                    elif out_mtime_drift == "drifted":
                        ambiguous_drifted_steps.append(
                            (step_id, "output mtime drifted vs expected_mtime")
                        )
            workflow_mismatches.append(f"{step_id or '?'} ({step_wf or '?'})")
            if isinstance(step_id, str):
                mismatched_step_ids.append(step_id)
            continue

        # In multi-event compound calls, verify execution-bound drift on the matched
        # workflow event(s) (single-event calls already checked above).
        if len(events) > 1:
            for m_info in matched_infos:
                drift_err, _ = _check_wf_script_drift(m_info)
                if drift_err is not None:
                    return drift_err

        # [R15-P2-1] Exact workflow match whose exported output drifted (e.g. touched before export):
        if origin == "declared-drifted" and isinstance(step_id, str):
            return {
                "verdict": "contradiction",
                "code": "declared_output_drifted",
                "message": (
                    f"declared workflow output {table_rel} ({step_id}) drifted relative to "
                    "recorded run state/mtime"
                ),
                "declared_step": step_id,
            }

        # [R14-P2-3] Exact workflow match: also verify persisted output `expected_mtime`!
        if isinstance(raw_step, dict) and isinstance(step_id, str):
            out_mtime_drift = _check_declared_step_output_mtime(
                raw_step, table_rel, repo_root, root_real, hash_cache, write
            )
            if out_mtime_drift == "drifted":
                return {
                    "verdict": "contradiction",
                    "code": "declared_output_drifted",
                    "message": (
                        f"declared workflow output {table_rel} ({step_id}) mtime changed on disk "
                        "relative to expected_mtime"
                    ),
                    "declared_step": step_id,
                }

        unv_for_step: list[dict[str, Any]] = []
        if isinstance(step_id, str):
            drifted, unv_for_step = _check_declared_step_chain(
                step_id,
                table_rel=table_rel,
                declared_steps_meta=declared_steps_meta,
                declared_graph=declared_graph,
                repo_root=repo_root,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
                has_declared_gap=has_declared_gap,
                chain_cache=chain_cache,
            )
            if drifted:
                primary_code = drifted[0].get("code") or "declared_input_drifted"
                parts = ", ".join(_format_declared_issue_part(d) for d in drifted)
                return {
                    "verdict": "contradiction",
                    "code": primary_code,
                    "message": (
                        f"declared step {step_id} producing {table_rel} has drifted "
                        f"inputs/params: {parts}"
                    ),
                    "declared_step": step_id,
                    "drifted_inputs": drifted,
                }
        if origin == "declared-tool-verified":
            step_tool = raw_step.get("tool") if isinstance(raw_step, dict) else None
            record_tool = raw_step.get("record_tool") if isinstance(raw_step, dict) else None
            src_name = raw_step.get("source") if isinstance(raw_step, dict) else None
            src_tool = (
                src_name.split(":", 1)[1].split("/", 1)[0]
                if isinstance(src_name, str) and src_name.startswith("declared:")
                else None
            )
            dir_cache = declared_graph._dir_cache if declared_graph is not None else None
            if (
                not isinstance(raw_step, dict)
                or raw_step.get("conflict")
                or step_tool not in ("dvc", "snakemake")
                or (record_tool is not None and record_tool != step_tool)
                or (src_tool is not None and src_tool != step_tool)
                or not isinstance(raw_step.get("workflow_file"), str)
                or not raw_step["workflow_file"].strip()
                or not isinstance(raw_step.get("step"), str)
                or not raw_step["step"].strip()
            ):
                unv_for_step = list(unv_for_step) + [{
                    "path": table_rel,
                    "hash_status": "invalid-step-metadata",
                    "code": "declared_step_metadata_invalid",
                }]
            elif expected_tool is not None and step_tool != expected_tool:
                unv_for_step = list(unv_for_step) + [{
                    "path": table_rel,
                    "hash_status": "wrong-workflow-tool",
                    "code": "table_not_in_declared_workflow",
                }]
            elif not _declared_output_dir_membership_valid(
                raw_step, table_rel, repo_root, hash_cache, dir_cache=dir_cache
            ):
                unv_for_step = list(unv_for_step) + [{
                    "path": table_rel,
                    "hash_status": "invalid-dir-members-digest",
                    "code": "declared_dir_membership_unverified",
                }]
            if unv_for_step:
                tool_verified_unv.append((ds, unv_for_step))
            else:
                tool_verified_clean.append(ds)
        elif origin == "declared-malformed":
            malformed_steps.append(ds)
        elif origin == "declared-at-export":
            at_export_steps.append(ds)

    def _with_mismatches(res: dict[str, Any]) -> dict[str, Any]:
        if mismatched_step_ids:
            return {**res, "mismatched_step_ids": list(mismatched_step_ids)}
        return res

    if tool_verified_clean:
        step_id = tool_verified_clean[0].get("event_id")
        if allow_script_fallback:
            verified_msg = (
                f"sole observed current write to {table_rel} verified by workflow step {step_id} "
                "(declared-tool-verified)"
            )
        else:
            verified_msg = (
                f"table {table_rel} verified by declared workflow step {step_id} "
                "(declared-tool-verified, matches disk)"
            )
        return _with_mismatches({
            "verdict": "verified",
            "code": "declared_tool_verified",
            "message": verified_msg,
            "declared_step": step_id,
        })

    if tool_verified_unv:
        ds, unv_items = tool_verified_unv[0]
        step_id = ds.get("event_id")
        primary_code = unv_items[0].get("code") or "declared_input_unverified"
        parts = ", ".join(_format_declared_issue_part(d) for d in unv_items)
        return _with_mismatches({
            "verdict": "unverified",
            "code": primary_code,
            "message": (
                f"declared step {step_id} has unverified inputs ({parts}); "
                "cannot certify output as verified"
            ),
            "declared_step": step_id,
        })

    if malformed_steps:
        step_id = malformed_steps[0].get("event_id")
        return _with_mismatches({
            "verdict": "unverified",
            "code": "declared_output_malformed",
            "message": (
                f"declared workflow step {step_id or '?'} for {table_rel} has a malformed output "
                "record; cannot certify output as verified"
            ),
            "declared_step": step_id,
        })

    if ambiguous_drifted_steps:
        step_id, detail = ambiguous_drifted_steps[0]
        return _with_mismatches({
            "verdict": "unverified",
            "code": "ambiguous_workflow_step_drifted",
            "message": (
                f"matching workflow step {step_id} for {table_rel} has no workflow_file binding "
                f"and shows drift ({detail}); cannot certify observed script {script_rel or '?'} "
                "without disambiguating workflow provenance"
            ),
            "declared_step": step_id,
        })

    if workflow_mismatches and not at_export_steps and wf_script_verified is None:
        return _with_mismatches({
            "verdict": "unverified",
            "code": "joined_workflow_file_mismatch",
            "message": (
                f"observed workflow script {script_rel or '?'} writing {table_rel} does not match "
                f"joined declared step workflow_file ({', '.join(workflow_mismatches)})"
            ),
            "script": script_rel,
        })

    if isolation_error is not None:
        return _with_mismatches(isolation_error)

    if wf_script_verified is not None:
        return _with_mismatches(wf_script_verified)

    if at_export_steps:
        step_id = at_export_steps[0].get("event_id")
        return _with_mismatches({
            "verdict": "unverified",
            "code": "declared_at_export",
            "message": (
                f"workflow output {table_rel} ({step_id or 'declared step'}) is only "
                "declared-at-export (not cryptographically tool-verified)"
            ),
            "declared_step": step_id,
        })

    if workflow_mismatches:
        return _with_mismatches({
            "verdict": "unverified",
            "code": "joined_workflow_file_mismatch",
            "message": (
                f"observed workflow script {script_rel or '?'} writing {table_rel} does not match "
                f"joined declared step workflow_file ({', '.join(workflow_mismatches)})"
            ),
            "script": script_rel,
        })

    return _with_mismatches({
        "verdict": "unverified",
        "code": "declared_at_export",
        "message": (
            f"workflow output {table_rel} is not cryptographically tool-verified"
        ),
    })


def _filter_active_joined_steps(
    write: dict[str, Any],
    *,
    canonical_path: str,
    repo_root: Path,
    root_real: str,
    declared_steps_meta: dict[str, dict[str, Any]],
    hash_cache: _FileHashCache,
) -> list[dict[str, Any]]:
    """Return joined `declared_steps` on ``write`` excluding older Snakemake
    exports superseded by a strictly newer observed rerun."""
    return [
        ds
        for ds in (write.get("declared_steps") or [])
        if isinstance(ds, dict)
        and not (
            isinstance(ds.get("event_id"), str)
            and isinstance(declared_steps_meta.get(ds["event_id"]), dict)
            and _snakemake_export_superseded_by_observed(
                declared_steps_meta[ds["event_id"]],
                canonical_path,
                repo_root,
                root_real,
                hash_cache,
                write,
            )
        )
    ]


def _issue(
    verdict: str,
    code: str,
    target: str,
    message: str,
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "verdict": verdict,
        "code": code,
        "target": target,
        "message": message,
    }
    for k, v in extra.items():
        if v is not None:
            out[k] = v
    return out


def _collect_restored_declared_steps_for_observed(
    write: dict[str, Any],
    *,
    q_declared_outputs: list[Any],
    canonical_path: str,
    disk_sha256: str,
    repo_root: Path,
    root_real: str,
    manifest_meta: dict[str, dict[str, Any]],
    declared_steps_meta: dict[str, dict[str, Any]],
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
) -> list[dict[str, Any]]:
    """Resolve restored or case-aliased declared steps matching a sole observed workflow write.

    [R10-P1-2 & R10-P2-1] When a workflow output was exported while drifted (`changed-since-run` /
    `missing`) and later restored on disk, ``lineage_index`` does not join the declared step onto
    the observed write because export-time output sha256 did not match disk. Resolving restored
    declared outputs before selecting the observed-write branch ensures exact workflow-path joins
    and live input checks still execute.
    """
    events = [ev for ev in (write.get("events") or []) if isinstance(ev, dict)]
    if len(events) != 1:
        return []
    ev = events[0]
    ev_id = ev.get("event_id")
    meta = manifest_meta.get(ev_id) if isinstance(ev_id, str) else None
    raw_script = ev.get("script") or (meta.get("raw_script") if meta else None)
    ev_script_rel = (meta.get("script_rel") if meta else None) or (
        _frame_lineage_path(raw_script, None, None, repo_root)
        if isinstance(raw_script, str)
        else None
    )
    canon_ev_script = _canonical_repo_rel(ev_script_rel, root_real)
    if canon_ev_script is None:
        return []

    existing_ids = {
        ds.get("event_id")
        for ds in (write.get("declared_steps") or [])
        if isinstance(ds, dict) and isinstance(ds.get("event_id"), str)
    }

    candidate_step_ids: list[str] = []
    seen_candidates: set[str] = set()
    for decl_out in q_declared_outputs:
        if not isinstance(decl_out, dict):
            continue
        ev_info = decl_out.get("event") if isinstance(decl_out.get("event"), dict) else {}
        sid = ev_info.get("event_id")
        if isinstance(sid, str) and sid not in existing_ids and sid not in seen_candidates:
            seen_candidates.add(sid)
            candidate_step_ids.append(sid)
    ev_is_snakemake = _is_snakemake_event(ev, meta, canon_ev_script)
    for sid, raw_step in declared_steps_meta.items():
        if sid in existing_ids or sid in seen_candidates or not isinstance(raw_step, dict):
            continue
        raw_step_wf = _canonical_repo_rel(raw_step.get("workflow_file"), root_real)
        if raw_step_wf == canon_ev_script or (
            raw_step_wf is None
            and raw_step.get("tool") == "snakemake"
            and ev_is_snakemake
        ):
            seen_candidates.add(sid)
            candidate_step_ids.append(sid)

    restored_joined: list[dict[str, Any]] = []
    for sid in candidate_step_ids:
        raw_step = declared_steps_meta.get(sid)
        if (
            not isinstance(raw_step, dict)
            or raw_step.get("conflict")
            or not isinstance(raw_step.get("outputs"), list)
        ):
            continue
        step_wf = _canonical_repo_rel(raw_step.get("workflow_file"), root_real)
        is_snakemake_null_wf = (
            step_wf is None
            and raw_step.get("tool") == "snakemake"
            and ev_is_snakemake
        )
        if step_wf != canon_ev_script and not is_snakemake_null_wf:
            continue
        # [R15-P2-2] Skip older Snakemake exports superseded by this strictly newer observed rerun.
        if _snakemake_export_superseded_by_observed(
            raw_step, canonical_path, repo_root, root_real, hash_cache, write
        ):
            continue
        matching_outs = [
            ro
            for ro in raw_step["outputs"]
            if isinstance(ro, dict) and _canonical_repo_rel(ro.get("path"), root_real) == canonical_path
        ]
        if len(matching_outs) != 1:
            continue
        ro = matching_outs[0]
        hstatus = ro.get("hash_status")
        origin: str | None = None
        if not isinstance(hstatus, str):
            # [R11-P2-7] Non-string / malformed `hash_status` (e.g. `[]`) must not raise TypeError
            # on set membership or be silently skipped; report malformed declared evidence as unverified.
            origin = "declared-malformed"
        elif hstatus in _DECLARED_OUTPUT_DRIFT_STATUSES:
            restored = _live_file_matches_declared_record(
                ro,
                canonical_path,
                repo_root,
                hash_cache,
                step_tool=raw_step.get("tool"),
                raw_step=raw_step,
                table_rel=canonical_path,
                yaml_cache=yaml_cache,
            )
            if restored == "tool-verified":
                origin = "declared-tool-verified"
            elif restored == "at-export":
                origin = "declared-at-export"
            elif (
                raw_step.get("tool") == "snakemake"
                and hstatus == "changed-since-run"
                and (
                    _normalize_sha256(ro.get("sha256")) == disk_sha256
                    or _rec_has_timing_bound(ro)
                )
            ):
                # [R15-P2-1] Output touched/modified before export (failed timing check):
                # carry into join so exact binding reports `declared_output_drifted` and null
                # binding reports `ambiguous_workflow_step_drifted` instead of `observed_sole_script_verified`.
                origin = "declared-drifted"
        elif hstatus == "matches-run":
            if _normalize_sha256(ro.get("sha256")) == disk_sha256:
                origin = "declared-tool-verified"
            elif raw_step.get("tool") == "snakemake" and (
                _check_declared_step_output_mtime(
                    raw_step, canonical_path, repo_root, root_real, hash_cache, write
                )
                == "drifted"
                or _rec_has_timing_bound(ro)
            ):
                origin = "declared-drifted"
        elif hstatus == "at-export":
            if _normalize_sha256(ro.get("sha256")) == disk_sha256:
                origin = "declared-at-export"
            elif raw_step.get("tool") == "snakemake" and (
                _check_declared_step_output_mtime(
                    raw_step, canonical_path, repo_root, root_real, hash_cache, write
                )
                == "drifted"
                or _rec_has_timing_bound(ro)
            ):
                # [R17-P2-3 + R18-P2-3] Clean `at-export` record carrying persisted `expected_mtime`
                # whose export digest differs from disk (and NOT superseded by a strictly newer
                # observed rerun): carry into join as `declared-drifted` even when mtime matches!
                origin = "declared-drifted"
        if origin is None:
            continue
        existing_ids.add(sid)
        restored_joined.append({
            "event_id": sid,
            "declared_hash_origin": origin,
            "workflow": {
                "tool": raw_step.get("tool"),
                "step": raw_step.get("step"),
                "file": raw_step.get("workflow_file"),
            },
        })
    return restored_joined


def _declared_output_dir_membership_valid(
    raw_step: dict[str, Any],
    canonical_path: str,
    repo_root: Path,
    hash_cache: _FileHashCache,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
) -> bool:
    """Return True iff ``raw_step`` declares ``canonical_path`` directly as a
    non-directory output (with matching live MD5 if `tool_hash.md5` is present)
    OR via a DVC directory output whose exported `members` list cryptographically
    matches its `.dir` MD5 digest AND whose matching member's `tool_hash.md5`
    matches the live file on disk."""
    outputs = raw_step.get("outputs")
    if not isinstance(outputs, list):
        return False
    root_real = os.path.realpath(repo_root)
    live_md5_checked = False
    live_md5: str | None = None

    def _matches_live_md5(entry: dict[str, Any], *, required: bool) -> bool:
        nonlocal live_md5_checked, live_md5
        raw_th = entry.get("tool_hash")
        if raw_th is None:
            return not required
        th_norm = _normalize_tool_hash(raw_th, allow_dir=False)
        if th_norm is None:
            return False
        expected_md5 = th_norm.get("md5")
        if expected_md5 is None:
            return not required
        if entry.get("tool_hash_comparable") is False:
            return not required
        if not live_md5_checked:
            live_md5_checked = True
            digest, _, err, _ = hash_cache.digest_with_identity_contained(
                canonical_path, repo_root, algo="md5"
            )
            live_md5 = digest.lower() if (err is None and digest is not None) else None
        return live_md5 is not None and live_md5 == expected_md5.lower()

    for out in outputs:
        if not isinstance(out, dict):
            continue
        raw_p = li._declared_path(out.get("path"))
        if raw_p is None:
            continue
        canon_p = _canonical_repo_rel(raw_p, root_real, dir_cache=dir_cache) or raw_p
        if out.get("hash_status") != "directory":
            if canon_p == canonical_path or raw_p == canonical_path:
                if _matches_live_md5(out, required=False):
                    return True
            continue
        members = out.get("members")
        if not isinstance(members, list):
            continue
        norm_dir = _normalize_repo_rel_posix(out.get("path"))
        if norm_dir is None or not claim_declared_dag._dir_members_match_digest(out, norm_dir):
            continue
        for mem in members:
            if not isinstance(mem, dict) or mem.get("hash_status") != "matches-run":
                continue
            m_raw = li._declared_path(mem.get("path"))
            if m_raw is None:
                continue
            m_canon = _canonical_repo_rel(m_raw, root_real, dir_cache=dir_cache) or m_raw
            if m_canon == canonical_path or m_raw == canonical_path:
                if _matches_live_md5(mem, required=True):
                    return True
    return False


def _evaluate_standalone_declared_tool_verified(
    matching_tool_verified: list[dict[str, Any]],
    *,
    norm_table: str,
    canonical_path: str,
    declared_steps_meta: dict[str, dict[str, Any]],
    declared_graph: dict[str, Any],
    repo_root: Path,
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any | None, str | None]],
    has_declared_gap: bool,
    chain_cache: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None,
    initial_verified: dict[str, Any] | None = None,
    expected_tool: str | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
    """Evaluate standalone `declared-tool-verified` writes matching disk bytes
    through `_check_declared_step_chain`, returning
    `(verified_info, new_contradictions, step_unverified)`."""
    chosen_verified: dict[str, Any] | None = initial_verified
    new_contradictions: list[dict[str, Any]] = []
    step_unverified: dict[str, Any] | None = None
    dir_cache = declared_graph._dir_cache if declared_graph is not None else None
    root_real = (
        declared_graph.root_real
        if declared_graph is not None
        else os.path.realpath(repo_root)
    )
    for dw in matching_tool_verified:
        step_ids = [
            e.get("event_id")
            for e in (dw.get("events") or [])
            if isinstance(e, dict) and isinstance(e.get("event_id"), str)
        ]
        drifted_all: list[dict[str, Any]] = []
        unv_all: list[dict[str, Any]] = []
        if not step_ids:
            unv_all.append({
                "path": norm_table,
                "hash_status": "missing-step-id",
                "code": "declared_step_metadata_invalid",
            })
        for sid in step_ids:
            raw_step = declared_steps_meta.get(sid)
            step_tool = raw_step.get("tool") if isinstance(raw_step, dict) else None
            record_tool = raw_step.get("record_tool") if isinstance(raw_step, dict) else None
            src_name = raw_step.get("source") if isinstance(raw_step, dict) else None
            src_tool = (
                src_name.split(":", 1)[1].split("/", 1)[0]
                if isinstance(src_name, str) and src_name.startswith("declared:")
                else None
            )
            if (
                not isinstance(raw_step, dict)
                or raw_step.get("conflict")
                or step_tool not in ("dvc", "snakemake")
                or (record_tool is not None and record_tool != step_tool)
                or (src_tool is not None and src_tool != step_tool)
                or not isinstance(raw_step.get("workflow_file"), str)
                or not raw_step["workflow_file"].strip()
                or not isinstance(raw_step.get("step"), str)
                or not raw_step["step"].strip()
            ):
                unv_all.append({
                    "path": norm_table,
                    "hash_status": "invalid-step-metadata",
                    "code": "declared_step_metadata_invalid",
                })
            else:
                out_mtime_drift = _check_declared_step_output_mtime(
                    raw_step, canonical_path, repo_root, root_real, hash_cache
                )
                if out_mtime_drift == "drifted":
                    drifted_all.append({
                        "path": canonical_path,
                        "hash_status": "output-mtime-drifted",
                        "code": "declared_output_drifted",
                    })
                if not _declared_output_dir_membership_valid(
                    raw_step, canonical_path, repo_root, hash_cache, dir_cache=dir_cache
                ):
                    unv_all.append({
                        "path": norm_table,
                        "hash_status": "invalid-dir-members-digest",
                        "code": "declared_dir_membership_unverified",
                    })
                if expected_tool is not None and step_tool != expected_tool:
                    unv_all.append({
                        "path": norm_table,
                        "hash_status": "wrong-workflow-tool",
                        "code": "table_not_in_declared_workflow",
                    })
            dr, uv = _check_declared_step_chain(
                sid,
                table_rel=canonical_path,
                declared_steps_meta=declared_steps_meta,
                declared_graph=declared_graph,
                repo_root=repo_root,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
                has_declared_gap=has_declared_gap,
                chain_cache=chain_cache,
            )
            drifted_all.extend(dr)
            unv_all.extend(uv)
        step_label = step_ids[0] if step_ids else "declared step"
        if drifted_all:
            primary_code = drifted_all[0].get("code") or "declared_input_drifted"
            parts = ", ".join(_format_declared_issue_part(d) for d in drifted_all)
            msg = (
                f"declared step {step_label} producing {norm_table} has drifted "
                f"inputs/params: {parts}"
            )
            new_contradictions.append(
                _issue(
                    "contradiction",
                    primary_code,
                    norm_table,
                    msg,
                    declared_step=step_label,
                    drifted_inputs=drifted_all,
                )
            )
        elif unv_all:
            primary_code = unv_all[0].get("code") or "declared_input_unverified"
            parts = ", ".join(_format_declared_issue_part(d) for d in unv_all)
            step_unverified = _issue(
                "unverified",
                primary_code,
                norm_table,
                f"declared step {step_label} has unverified inputs ({parts})",
                declared_step=step_label,
            )
        elif chosen_verified is None:
            chosen_verified = {
                "verdict": "verified",
                "code": "declared_tool_verified",
                "message": (
                    f"table {norm_table} verified by declared workflow step "
                    f"{step_label} (declared-tool-verified, matches disk)"
                ),
                "declared_step": step_label,
            }
    return chosen_verified, new_contradictions, step_unverified


def _verify_table(
    raw_table: str,
    *,
    allowed_scripts: set[str],
    repo_root: Path,
    index: Any,
    manifest_meta: dict[str, dict[str, Any]],
    call_meta: _CallMetadataIndex,
    has_manifest_gap: bool,
    declared_steps_meta: dict[str, dict[str, Any]],
    hash_cache: _FileHashCache,
    yaml_cache: dict[str, tuple[Any, str | None]],
    declared_graph: claim_declared_dag.DeclaredStepGraph | None = None,
    workflow_cfg: claim_declared_dag.WorkflowConfig | None = None,
    has_declared_gap: bool = False,
    chain_cache: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify one declared table and return ``(table_record, contradictions, unverified)``."""
    norm_table = _normalize_repo_rel_posix(raw_table) or raw_table
    # Single atomic dir_fd-pinned, no-follow, nonblocking, identity-stable read of table bytes (P1-7/R2-P2-5a).
    disk_sha256, disk_identity, err_kind, err_detail = hash_cache.sha256_with_identity_contained(
        raw_table, repo_root
    )
    if err_kind == "unsafe":
        msg = f"table path {raw_table!r} is unsafe ({err_detail})"
        iss = _issue("contradiction", "table_unsafe_path", norm_table, msg)
        return (
            {
                "table": norm_table,
                "status": "contradiction",
                "code": "table_unsafe_path",
                "message": msg,
                "disk_sha256": None,
            },
            [iss],
            [],
        )
    if err_kind == "missing":
        msg = f"table {norm_table} is missing on disk"
        iss = _issue("contradiction", "table_missing", norm_table, msg)
        return (
            {
                "table": norm_table,
                "status": "contradiction",
                "code": "table_missing",
                "message": msg,
                "disk_sha256": None,
            },
            [iss],
            [],
        )
    if err_kind is not None or disk_sha256 is None or disk_identity is None:
        msg = f"table {norm_table} is unreadable ({err_detail})"
        iss = _issue("contradiction", "table_unreadable", norm_table, msg)
        return (
            {
                "table": norm_table,
                "status": "contradiction",
                "code": "table_unreadable",
                "message": msg,
                "disk_sha256": None,
            },
            [iss],
            [],
        )

    if index is None:
        msg = f"lineage index unavailable; cannot verify producer of {norm_table}"
        iss = _issue("unverified", "lineage_index_unavailable", norm_table, msg)
        return (
            {
                "table": norm_table,
                "status": "unverified",
                "code": "lineage_index_unavailable",
                "message": msg,
                "disk_sha256": disk_sha256,
            },
            [],
            [iss],
        )

    root_real = index.root_real
    canonical_path = _canonical_repo_rel(norm_table, root_real) or norm_table
    # Record-only query: NEVER let lineage_index's disk/hash cache overrule our fresh read.
    q = li.query_path(index, norm_table, disk=False)
    writes = _apply_fresh_disk_status(
        index, canonical_path, list(q.get("writes") or []), disk_sha256, disk_identity
    )

    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    verified_info: dict[str, Any] | None = None

    # 1. Direct-edit tripwire (always a hard contradiction even under Tier-1 declared
    #    workflows): if any direct Edit/Write tool call not proven superseded by a later
    #    known-hash write (`status != "superseded"`; `superseded-unverified` such as a
    #    pending-hash `chmod` is NOT exempt) wrote the current disk bytes (or unhashed
    #    bytes), flag `table_written_by_direct_edit` so an accidental Edit + `dvc commit`
    #    cannot pass.
    for ow in writes:
        if (
            ow.get("evidence") == "observed"
            and ow.get("action") != "deleted"
            and (ow.get("record") or {}).get("status") != "superseded"
            and _is_direct_edit_write(ow, index)
            and (ow.get("sha256") == disk_sha256 or ow.get("sha256") is None)
        ):
            tool_name = ow.get("tool") or "Edit"
            msg = (
                f"table {norm_table} was written directly by edit tool {tool_name!r} "
                f"(call {ow.get('call') or '?'}) rather than a declared analysis script"
            )
            contradictions.append(
                _issue(
                    "contradiction",
                    "table_written_by_direct_edit",
                    norm_table,
                    msg,
                    call=ow.get("call"),
                    tool=tool_name,
                )
            )
            break

    # Defer `changed-outside-record` until after Tier-1 declared-workflow evaluation:
    # an out-of-hook `dvc repro` / Snakemake run cleanly accounts for `disk_sha256`,
    # whereas unverified outside-hook tampering still emits `table_changed_outside_record`.
    changed_outside_writes = [w for w in writes if w.get("status") == "changed-outside-record"]
    expected_wf_tool = (
        workflow_cfg.tool
        if workflow_cfg is not None and workflow_cfg.expects_declared_steps
        else None
    )
    rejected_joined_sids: set[str] = set()

    def _observed_workflow_script_drift_for_step(
        step_id: str | None, obs_list: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        if not isinstance(step_id, str):
            return None
        raw_step = declared_steps_meta.get(step_id)
        if not isinstance(raw_step, dict):
            return None
        step_wf = _canonical_repo_rel(raw_step.get("workflow_file"), root_real)
        if step_wf is None:
            return None
        drifted_issue: dict[str, Any] | None = None
        for ow in obs_list:
            for ev in ow.get("events") or []:
                if not isinstance(ev, dict):
                    continue
                ev_id = ev.get("event_id")
                ev_meta = manifest_meta.get(ev_id) if isinstance(ev_id, str) else None
                ev_raw_script = ev.get("script") or (
                    ev_meta.get("raw_script") if ev_meta else None
                )
                ev_script_rel = (ev_meta.get("script_rel") if ev_meta else None) or (
                    _frame_lineage_path(ev_raw_script, None, None, repo_root)
                    if isinstance(ev_raw_script, str)
                    else None
                )
                if not ev_script_rel or _canonical_repo_rel(ev_script_rel, root_real) != step_wf:
                    continue
                rec_sha = (
                    ev_meta.get("script_sha256")
                    if ev_meta and not ev_meta.get("script_sha256_sanitized")
                    else None
                )
                s_origin = ev_meta.get("script_sha256_origin") if ev_meta else None
                if not rec_sha:
                    continue
                cur_sha, err_kind, err_detail = hash_cache.sha256_contained(
                    ev_script_rel, repo_root
                )
                if err_kind is not None or cur_sha is None:
                    return _issue(
                        "contradiction",
                        f"producer_script_{err_kind or 'unreadable'}",
                        norm_table,
                        f"workflow script {ev_script_rel} is {err_kind or 'unreadable'} ({err_detail})",
                        call=ow.get("call"),
                        script=ev_script_rel,
                    )
                if cur_sha == rec_sha:
                    return None
                if s_origin in _EXECUTION_BOUND_SCRIPT_ORIGINS and drifted_issue is None:
                    drifted_issue = _issue(
                        "contradiction",
                        "producer_script_drifted",
                        norm_table,
                        (
                            f"workflow script {ev_script_rel} changed since writing {norm_table} "
                            f"(recorded {rec_sha[:12]}..., disk {cur_sha[:12]}...)"
                        ),
                        call=ow.get("call"),
                        script=ev_script_rel,
                        recorded_sha256=rec_sha,
                        disk_sha256=cur_sha,
                    )
        return drifted_issue

    # 2. Resolve current observed writes FIRST (P2-2): a clean current observed write
    #    matching disk_sha256 supersedes older exported `changed-since-run` declared outputs.
    current_observed = _maximal_current_writes([
        w
        for w in writes
        if w.get("evidence") == "observed"
        and w.get("status") == "current"
        and w.get("action") == "written"
    ])
    if len(current_observed) > 1:
        calls = [w.get("call") for w in current_observed if w.get("call")]
        msg = (
            f"multiple unordered current observed writes exist for {norm_table} "
            f"({', '.join(calls) or len(current_observed)}); producer is ambiguous"
        )
        unverified.append(
            _issue("unverified", "multiple_current_writes", norm_table, msg, calls=calls)
        )
    elif len(current_observed) == 1:
        w = current_observed[0]
        attribution = w.get("attribution")
        if attribution != "sole":
            active_joined_ns = (
                _filter_active_joined_steps(
                    w,
                    canonical_path=canonical_path,
                    repo_root=repo_root,
                    root_real=root_real,
                    declared_steps_meta=declared_steps_meta,
                    hash_cache=hash_cache,
                )
                if not _is_direct_edit_write(w, index)
                else []
            )
            if active_joined_ns:
                outcome = _evaluate_joined_declared_steps(
                    {**w, "declared_steps": active_joined_ns},
                    table_rel=canonical_path,
                    allowed_scripts=allowed_scripts,
                    repo_root=repo_root,
                    manifest_meta=manifest_meta,
                    call_meta=call_meta,
                    has_manifest_gap=has_manifest_gap,
                    declared_steps_meta=declared_steps_meta,
                    hash_cache=hash_cache,
                    yaml_cache=yaml_cache,
                    declared_graph=declared_graph,
                    has_declared_gap=has_declared_gap,
                    index=index,
                    allow_script_fallback=False,
                    chain_cache=chain_cache,
                    expected_tool=expected_wf_tool,
                )
                rejected_joined_sids.update(outcome.get("mismatched_step_ids") or ())
                if outcome["verdict"] == "contradiction":
                    contradictions.append(
                        _issue(
                            "contradiction",
                            outcome["code"],
                            norm_table,
                            outcome["message"],
                            call=w.get("call"),
                            script=outcome.get("script"),
                            declared_step=outcome.get("declared_step"),
                            recorded_sha256=outcome.get("recorded_sha256"),
                            disk_sha256=outcome.get("disk_sha256"),
                            drifted_inputs=outcome.get("drifted_inputs"),
                        )
                    )
                elif outcome["verdict"] == "verified":
                    verified_info = {**outcome, "call": w.get("call")}
                else:
                    unverified.append(
                        _issue(
                            "unverified",
                            outcome["code"],
                            norm_table,
                            outcome["message"],
                            call=w.get("call"),
                            declared_step=outcome.get("declared_step"),
                            script=outcome.get("script"),
                        )
                    )
            else:
                code = f"observed_write_{attribution or 'non_sole'}"
                overlap = w.get("candidates") or w.get("overlapping") or []
                msg = (
                    f"observed write to {norm_table} (call {w.get('call') or '?'}) has "
                    f"attribution={attribution!r} (overlapping/concurrent execution); "
                    "cannot isolate sole producer"
                )
                unverified.append(
                    _issue(
                        "unverified",
                        code,
                        norm_table,
                        msg,
                        call=w.get("call"),
                        attribution=attribution,
                        overlapping=overlap or None,
                    )
                )
        elif _is_direct_edit_write(w, index):
            # Already recorded by the Step-1 direct-edit tripwire (avoid duplicate entry).
            if not any(c.get("code") == "table_written_by_direct_edit" for c in contradictions):
                tool_name = w.get("tool") or "Edit"
                msg = (
                    f"table {norm_table} was written directly by edit tool {tool_name!r} "
                    f"(call {w.get('call') or '?'}) rather than a declared analysis script"
                )
                contradictions.append(
                    _issue(
                        "contradiction",
                        "table_written_by_direct_edit",
                        norm_table,
                        msg,
                        call=w.get("call"),
                        tool=tool_name,
                    )
                )
        else:
            restored_joined = _collect_restored_declared_steps_for_observed(
                w,
                q_declared_outputs=list(q.get("declared_outputs") or []),
                canonical_path=canonical_path,
                disk_sha256=disk_sha256,
                repo_root=repo_root,
                root_real=root_real,
                manifest_meta=manifest_meta,
                declared_steps_meta=declared_steps_meta,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
            )
            # [R15-P2-2] Drop older Snakemake exports superseded by a strictly newer observed rerun
            # before branching so script-level evaluation (undeclared script, non-zero exit, etc.)
            # runs normally when no active declared step remains.
            active_joined = [
                ds
                for ds in (w.get("declared_steps") or [])
                if not (
                    isinstance(ds, dict)
                    and isinstance(ds.get("event_id"), str)
                    and isinstance(declared_steps_meta.get(ds["event_id"]), dict)
                    and _snakemake_export_superseded_by_observed(
                        declared_steps_meta[ds["event_id"]],
                        canonical_path,
                        repo_root,
                        root_real,
                        hash_cache,
                        w,
                    )
                )
            ]
            effective_declared_steps = active_joined + restored_joined
            if effective_declared_steps:
                w_effective = {**w, "declared_steps": effective_declared_steps}
                outcome = _evaluate_joined_declared_steps(
                    w_effective,
                    table_rel=canonical_path,
                    allowed_scripts=allowed_scripts,
                    repo_root=repo_root,
                    manifest_meta=manifest_meta,
                    call_meta=call_meta,
                    has_manifest_gap=has_manifest_gap,
                    declared_steps_meta=declared_steps_meta,
                    hash_cache=hash_cache,
                    yaml_cache=yaml_cache,
                    declared_graph=declared_graph,
                    has_declared_gap=has_declared_gap,
                    index=index,
                    chain_cache=chain_cache,
                    expected_tool=expected_wf_tool,
                )
                rejected_joined_sids.update(outcome.get("mismatched_step_ids") or ())
                if outcome["verdict"] == "verified":
                    verified_info = {**outcome, "call": w.get("call")}
                elif outcome["verdict"] == "contradiction":
                    contradictions.append(
                        _issue(
                            "contradiction",
                            outcome["code"],
                            norm_table,
                            outcome["message"],
                            call=w.get("call"),
                            script=outcome.get("script"),
                            declared_step=outcome.get("declared_step"),
                            recorded_sha256=outcome.get("recorded_sha256"),
                            disk_sha256=outcome.get("disk_sha256"),
                        )
                    )
                else:
                    unverified.append(
                        _issue(
                            "unverified",
                            outcome["code"],
                            norm_table,
                            outcome["message"],
                            call=w.get("call"),
                            declared_step=outcome.get("declared_step"),
                        )
                    )
            else:
                events = [ev for ev in (w.get("events") or []) if isinstance(ev, dict)]
                if not events:
                    counts = call_meta.lookup(w.get("call"), w.get("observation_id"))
                    if (
                        counts["data_command_count"] > 0
                        or counts["skip_count"] > 0
                        or counts["has_stages_not_recorded"]
                    ):
                        msg = (
                            f"observed Bash call {w.get('call') or '?'} writing {norm_table} "
                            "has non-isolated data commands/skips/unrecorded stages"
                        )
                        unverified.append(
                            _issue(
                                "unverified",
                                "compound_or_unisolated_shell_call",
                                norm_table,
                                msg,
                                call=w.get("call"),
                            )
                        )
                    else:
                        msg = (
                            f"sole observed Bash write to {norm_table} (call {w.get('call') or '?'}) "
                            "has no linked manifest script event (e.g. inline variable or unconsolidated session)"
                        )
                        unverified.append(
                            _issue(
                                "unverified",
                                "unattributed_bash_write",
                                norm_table,
                                msg,
                                call=w.get("call"),
                            )
                        )
                elif len(events) == 1:
                    ev_res = _evaluate_script_event(
                        events[0],
                        write=w,
                        table_rel=norm_table,
                        allowed_scripts=allowed_scripts,
                        repo_root=repo_root,
                        manifest_meta=manifest_meta,
                        call_meta=call_meta,
                        has_manifest_gap=has_manifest_gap,
                        hash_cache=hash_cache,
                    )
                    if ev_res["verdict"] == "verified":
                        verified_info = {**ev_res, "call": w.get("call")}
                    elif ev_res["verdict"] == "contradiction":
                        contradictions.append(
                            _issue(
                                "contradiction",
                                ev_res["code"],
                                norm_table,
                                ev_res["message"],
                                call=w.get("call"),
                                event_id=ev_res.get("event_id"),
                                script=ev_res.get("script"),
                                recorded_sha256=ev_res.get("recorded_sha256"),
                                disk_sha256=ev_res.get("disk_sha256"),
                            )
                        )
                    else:
                        unverified.append(
                            _issue(
                                "unverified",
                                ev_res["code"],
                                norm_table,
                                ev_res["message"],
                                call=w.get("call"),
                                event_id=ev_res.get("event_id"),
                                script=ev_res.get("script"),
                                reasons=ev_res.get("reasons"),
                            )
                        )
                else:
                    # Multiple manifest events share one Bash call (action_count > 1 / compound call):
                    # cannot attribute the write to a sole isolated script (P1-4).
                    msg = (
                        f"observed Bash call {w.get('call') or '?'} writing {norm_table} "
                        f"contains {len(events)} manifest events; cannot isolate sole producing script"
                    )
                    unverified.append(
                        _issue(
                            "unverified",
                            "compound_or_unisolated_shell_call",
                            norm_table,
                            msg,
                            call=w.get("call"),
                        )
                    )
    # Tier-1 Authoritative Declared Provenance for `current_observed`:
    # When an output has an active, transitive-chain-verified `declared-tool-verified`
    # DVC/Snakemake step matching disk bytes (whether standalone in `writes` or joined
    # onto a current observed write), that lockfile proof is authoritative over
    # ambient Bash-hook noise (solo `dvc repro` without a file-backed script path,
    # compound `dvc repro && export_declared_steps.py` wrappers, overlap/background tags,
    # earlier draft writes, or unrelated corrupt hook manifests). Hard contradictions
    # (direct Edit matching disk, drifted inputs/params/workflow file, undeclared sole
    # script), corrupt declared-steps (`has_declared_gap`), malformed step/dir metadata,
    # `declared-at-export`-only records, and explicit `joined_workflow_file_mismatch`
    # remain enforced.
    if current_observed and verified_info is None and not contradictions:
        matching_tool_verified_fb: list[dict[str, Any]] = []
        for dw in writes:
            if not (
                dw.get("evidence") == "declared"
                and dw.get("action") == "written"
                and dw.get("hash_origin") == "declared-tool-verified"
                and dw.get("sha256") == disk_sha256
                and dw.get("disk") in ("match", None)
                and dw.get("status") not in ("superseded", "superseded-unverified")
            ):
                continue
            active_events = [
                e
                for e in (dw.get("events") or [])
                if not (
                    isinstance(e, dict)
                    and isinstance(e.get("event_id"), str)
                    and (
                        e["event_id"] in rejected_joined_sids
                        or (
                            isinstance(declared_steps_meta.get(e["event_id"]), dict)
                            and any(
                                _snakemake_export_superseded_by_observed(
                                    declared_steps_meta[e["event_id"]],
                                    canonical_path,
                                    repo_root,
                                    root_real,
                                    hash_cache,
                                    ow_cur,
                                )
                                for ow_cur in current_observed
                            )
                        )
                    )
                )
            ]
            if active_events or not (dw.get("events") or []):
                matching_tool_verified_fb.append({**dw, "events": active_events})
        seen_fb_sids = {
            e.get("event_id")
            for dw in matching_tool_verified_fb
            for e in (dw.get("events") or [])
            if isinstance(e, dict) and isinstance(e.get("event_id"), str)
        }
        for ow_cur in current_observed:
            if _is_direct_edit_write(ow_cur, index):
                continue
            for ds in _filter_active_joined_steps(
                ow_cur,
                canonical_path=canonical_path,
                repo_root=repo_root,
                root_real=root_real,
                declared_steps_meta=declared_steps_meta,
                hash_cache=hash_cache,
            ):
                sid = ds.get("event_id")
                if (
                    ds.get("declared_hash_origin") == "declared-tool-verified"
                    and isinstance(sid, str)
                    and sid not in seen_fb_sids
                    and sid not in rejected_joined_sids
                ):
                    seen_fb_sids.add(sid)
                    matching_tool_verified_fb.append({"events": [{"event_id": sid}]})
        if matching_tool_verified_fb:
            chosen_fb, new_contras_fb, _ = _evaluate_standalone_declared_tool_verified(
                matching_tool_verified_fb,
                norm_table=norm_table,
                canonical_path=canonical_path,
                declared_steps_meta=declared_steps_meta,
                declared_graph=declared_graph,
                repo_root=repo_root,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
                has_declared_gap=has_declared_gap,
                chain_cache=chain_cache,
                expected_tool=expected_wf_tool,
            )
            if new_contras_fb:
                contradictions.extend(new_contras_fb)
            elif chosen_fb is not None:
                wf_drift_iss = _observed_workflow_script_drift_for_step(
                    chosen_fb.get("declared_step"), current_observed
                )
                if wf_drift_iss is not None:
                    contradictions.append(wf_drift_iss)
                elif (
                    not has_declared_gap
                    and not any(
                        u.get("code") == "joined_workflow_file_mismatch"
                        for u in unverified
                    )
                ):
                    unverified.clear()
                    verified_info = chosen_fb
    if not current_observed:
        # 3. No current observed write accounts for the fresh disk bytes.
        #    Evaluate standalone declared workflow writes AND joined declared steps
        #    attached to non-current observed writes via the same canonical evaluator.
        declared_writes = [
            w for w in writes if w.get("evidence") == "declared" and w.get("action") == "written"
        ]
        observed_writes = [w for w in writes if w.get("evidence") == "observed"]
        inferred_writes = [w for w in writes if w.get("evidence") == "inferred"]

        # Any non-superseded observed write matching disk_sha256 (or with unknown hash)
        # prevents an older exported `changed-since-run` declared output from asserting
        # a false contradiction when ordering is unproven (P2-2).
        ambiguous_matching_observed = [
            ow
            for ow in observed_writes
            if (ow.get("record") or {}).get("status") not in ("superseded", "superseded-unverified")
            and ow.get("action") == "written"
            and (ow.get("sha256") == disk_sha256 or ow.get("sha256") is None)
        ]

        # Declared Snakemake/DVC outputs with explicit drift/failure hash_status.
        restored_tool_verified: list[dict[str, Any]] = []
        if not ambiguous_matching_observed:
            for decl_out in q.get("declared_outputs") or []:
                if not isinstance(decl_out, dict):
                    continue
                hstatus = decl_out.get("hash_status")
                if isinstance(hstatus, str) and hstatus in _DECLARED_OUTPUT_DRIFT_STATUSES:
                    ev_info = (
                        decl_out.get("event") if isinstance(decl_out.get("event"), dict) else {}
                    )
                    step_id = ev_info.get("event_id")
                    # [R9-P2-2] Check whether the user restored the original output bytes on disk
                    # matching the step's `tool_hash` or `recorded` digest before flagging drift.
                    restored_out: str | None = None
                    raw_step_out: dict[str, Any] | None = None
                    if isinstance(step_id, str):
                        raw_step_out = declared_steps_meta.get(step_id)
                        if (
                            isinstance(raw_step_out, dict)
                            and not raw_step_out.get("conflict")
                            and isinstance(raw_step_out.get("outputs"), list)
                        ):
                            matching_outs = [
                                ro
                                for ro in raw_step_out["outputs"]
                                if isinstance(ro, dict)
                                and _canonical_repo_rel(ro.get("path"), root_real) == canonical_path
                            ]
                            if len(matching_outs) == 1:
                                restored_out = _live_file_matches_declared_record(
                                    matching_outs[0],
                                    canonical_path,
                                    repo_root,
                                    hash_cache,
                                    step_tool=raw_step_out.get("tool"),
                                    raw_step=raw_step_out,
                                    table_rel=canonical_path,
                                    yaml_cache=yaml_cache,
                                )
                    if restored_out == "tool-verified" and isinstance(step_id, str):
                        restored_tool_verified.append({"events": [{"event_id": step_id}]})
                        continue
                    if restored_out == "at-export":
                        if isinstance(step_id, str):
                            dr_at_exp, _uv_at_exp = _check_declared_step_chain(
                                step_id,
                                table_rel=canonical_path,
                                declared_steps_meta=declared_steps_meta,
                                declared_graph=declared_graph,
                                repo_root=repo_root,
                                hash_cache=hash_cache,
                                yaml_cache=yaml_cache,
                                has_declared_gap=has_declared_gap,
                                chain_cache=chain_cache,
                            )
                            if dr_at_exp:
                                primary_code = dr_at_exp[0].get("code") or "declared_input_drifted"
                                parts = ", ".join(
                                    _format_declared_issue_part(d) for d in dr_at_exp
                                )
                                contradictions.append(
                                    _issue(
                                        "contradiction",
                                        primary_code,
                                        norm_table,
                                        (
                                            f"declared step {step_id} producing {norm_table} has drifted "
                                            f"inputs/params: {parts}"
                                        ),
                                        declared_step=step_id,
                                        drifted_inputs=dr_at_exp,
                                    )
                                )
                                continue
                        unverified.append(
                            _issue(
                                "unverified",
                                "declared_output_not_tool_verified",
                                norm_table,
                                (
                                    f"declared workflow output {norm_table} ({step_id or 'declared step'}) "
                                    "matches restored export-time bytes, but was not tool-verified"
                                ),
                                declared_step=step_id,
                            )
                        )
                        continue
                    # [R11-P2-3] If live `dvc.lock` moved on to a newer run whose output hash matches
                    # current disk bytes, degrade the stale export to `unverified` until re-exported.
                    if (
                        isinstance(raw_step_out, dict)
                        and not raw_step_out.get("conflict")
                        and _dvc_lock_superseded_and_matches_disk(
                            raw_step_out,
                            canonical_path,
                            repo_root,
                            hash_cache,
                            yaml_cache,
                        )
                    ):
                        unverified.append(
                            _issue(
                                "unverified",
                                "declared_export_stale_vs_live_lock",
                                norm_table,
                                (
                                    f"declared workflow export for {norm_table} ({step_id or 'declared step'}) "
                                    "is stale relative to live dvc.lock, which matches current disk bytes; "
                                    "re-export declared steps to verify"
                                ),
                                declared_step=step_id,
                            )
                        )
                        continue
                    # [R14-P2-2] A previously exported `changed-since-run` output whose sole basis
                    # was a malformed `tool_hash` degrades to `unverified`, not contradiction.
                    if (
                        hstatus == "changed-since-run"
                        and isinstance(raw_step_out, dict)
                        and not raw_step_out.get("conflict")
                        and isinstance(raw_step_out.get("outputs"), list)
                    ):
                        m_outs_chk = [
                            ro
                            for ro in raw_step_out["outputs"]
                            if isinstance(ro, dict)
                            and _canonical_repo_rel(ro.get("path"), root_real) == canonical_path
                        ]
                        if (
                            len(m_outs_chk) == 1
                            and not isinstance(m_outs_chk[0].get("recorded"), dict)
                            and not _rec_has_timing_bound(m_outs_chk[0])
                            and _has_malformed_tool_hash(m_outs_chk[0])
                        ):
                            unverified.append(
                                _issue(
                                    "unverified",
                                    "declared_output_unverified",
                                    norm_table,
                                    (
                                        f"declared workflow output {norm_table} ({step_id or 'declared step'}) "
                                        "has a malformed tool_hash; cannot treat export drift as proven"
                                    ),
                                    declared_step=step_id,
                                    hash_status="malformed-tool-hash",
                                )
                            )
                            continue
                    msg = (
                        f"declared workflow output {norm_table} ({step_id or 'declared step'}) "
                        f"has hash_status={hstatus!r}"
                    )
                    contradictions.append(
                        _issue(
                            "contradiction",
                            "declared_output_drifted",
                            norm_table,
                            msg,
                            hash_status=hstatus,
                            declared_step=step_id,
                        )
                    )

        joined_verified_info: dict[str, Any] | None = None
        joined_unverified_issue: dict[str, Any] | None = None
        joined_mismatch_issue: dict[str, Any] | None = None
        for ow in observed_writes:
            if (
                ow.get("action") != "written"
                or ow.get("sha256") != disk_sha256
                or ow.get("disk") not in ("match", None)
                or (ow.get("record") or {}).get("status") in ("superseded", "superseded-unverified")
                or _is_direct_edit_write(ow, index)
            ):
                continue
            active_ds = _filter_active_joined_steps(
                ow,
                canonical_path=canonical_path,
                repo_root=repo_root,
                root_real=root_real,
                declared_steps_meta=declared_steps_meta,
                hash_cache=hash_cache,
            )
            if not active_ds:
                ow_events = [e for e in (ow.get("events") or []) if isinstance(e, dict)]
                ow_mtime_ns = ow.get("_observed_mtime_ns")
                identity_matches_disk = (
                    isinstance(ow_mtime_ns, int)
                    and not isinstance(ow_mtime_ns, bool)
                    and ow_mtime_ns == disk_identity["mtime_ns"]
                )
                if (
                    ow.get("attribution") == "sole"
                    and len(ow_events) == 1
                    and (
                        identity_matches_disk
                        or (ow_mtime_ns is None and len(observed_writes) == 1)
                    )
                ):
                    ev_res = _evaluate_script_event(
                        ow_events[0],
                        write=ow,
                        table_rel=canonical_path,
                        allowed_scripts=allowed_scripts,
                        repo_root=repo_root,
                        manifest_meta=manifest_meta,
                        call_meta=call_meta,
                        has_manifest_gap=has_manifest_gap,
                        hash_cache=hash_cache,
                    )
                    if ev_res["verdict"] == "contradiction":
                        contradictions.append(
                            _issue(
                                "contradiction",
                                ev_res["code"],
                                norm_table,
                                ev_res["message"],
                                call=ow.get("call"),
                                script=ev_res.get("script"),
                                event_id=ev_res.get("event_id"),
                                recorded_sha256=ev_res.get("recorded_sha256"),
                                disk_sha256=ev_res.get("disk_sha256"),
                            )
                        )
                continue
            outcome = _evaluate_joined_declared_steps(
                {**ow, "declared_steps": active_ds},
                table_rel=canonical_path,
                allowed_scripts=allowed_scripts,
                repo_root=repo_root,
                manifest_meta=manifest_meta,
                call_meta=call_meta,
                has_manifest_gap=has_manifest_gap,
                declared_steps_meta=declared_steps_meta,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
                declared_graph=declared_graph,
                has_declared_gap=has_declared_gap,
                index=index,
                allow_script_fallback=False,
                chain_cache=chain_cache,
                expected_tool=expected_wf_tool,
            )
            rejected_joined_sids.update(outcome.get("mismatched_step_ids") or ())
            if outcome["verdict"] == "contradiction":
                contradictions.append(
                    _issue(
                        "contradiction",
                        outcome["code"],
                        norm_table,
                        outcome["message"],
                        call=ow.get("call"),
                        script=outcome.get("script"),
                        declared_step=outcome.get("declared_step"),
                        recorded_sha256=outcome.get("recorded_sha256"),
                        disk_sha256=outcome.get("disk_sha256"),
                        drifted_inputs=outcome.get("drifted_inputs"),
                    )
                )
            elif outcome["verdict"] == "verified":
                if joined_verified_info is None:
                    joined_verified_info = {**outcome, "call": ow.get("call")}
            else:
                unv_iss = _issue(
                    "unverified",
                    outcome["code"],
                    norm_table,
                    outcome["message"],
                    call=ow.get("call"),
                    declared_step=outcome.get("declared_step"),
                    script=outcome.get("script"),
                )
                if joined_unverified_issue is None:
                    joined_unverified_issue = unv_iss
                if (
                    outcome["code"] == "joined_workflow_file_mismatch"
                    and joined_mismatch_issue is None
                ):
                    joined_mismatch_issue = unv_iss

        raw_matching_tool_verified = [
            dw
            for dw in declared_writes
            if dw.get("hash_origin") == "declared-tool-verified"
            and dw.get("sha256") == disk_sha256
            and dw.get("disk") in ("match", None)
            and dw.get("status") not in ("superseded", "superseded-unverified")
        ] + restored_tool_verified
        matching_tool_verified: list[dict[str, Any]] = []
        matching_non_superseded_obs = [
            ow
            for ow in observed_writes
            if ow.get("action") == "written"
            and ow.get("sha256") == disk_sha256
            and (ow.get("record") or {}).get("status") not in ("superseded", "superseded-unverified")
        ]
        for dw in raw_matching_tool_verified:
            active_nc_events = [
                e
                for e in (dw.get("events") or [])
                if not (
                    isinstance(e, dict)
                    and isinstance(e.get("event_id"), str)
                    and (
                        e["event_id"] in rejected_joined_sids
                        or (
                            isinstance(declared_steps_meta.get(e["event_id"]), dict)
                            and any(
                                _snakemake_export_superseded_by_observed(
                                    declared_steps_meta[e["event_id"]],
                                    canonical_path,
                                    repo_root,
                                    root_real,
                                    hash_cache,
                                    ow_m,
                                )
                                for ow_m in matching_non_superseded_obs
                            )
                        )
                    )
                )
            ]
            if active_nc_events or not (dw.get("events") or []):
                matching_tool_verified.append({**dw, "events": active_nc_events})
        seen_nc_sids = {
            e.get("event_id")
            for dw in matching_tool_verified
            for e in (dw.get("events") or [])
            if isinstance(e, dict) and isinstance(e.get("event_id"), str)
        }
        for ow in observed_writes:
            if (
                ow.get("action") != "written"
                or ow.get("sha256") != disk_sha256
                or ow.get("disk") not in ("match", None)
                or _is_direct_edit_write(ow, index)
            ):
                continue
            ow_superseded = (ow.get("record") or {}).get("status") in (
                "superseded",
                "superseded-unverified",
            )
            for ds in _filter_active_joined_steps(
                ow,
                canonical_path=canonical_path,
                repo_root=repo_root,
                root_real=root_real,
                declared_steps_meta=declared_steps_meta,
                hash_cache=hash_cache,
            ):
                sid = ds.get("event_id")
                if not (
                    ds.get("declared_hash_origin") == "declared-tool-verified"
                    and isinstance(sid, str)
                    and sid not in seen_nc_sids
                    and sid not in rejected_joined_sids
                ):
                    continue
                raw_s = declared_steps_meta.get(sid)
                if ow_superseded and not (
                    isinstance(raw_s, dict) and raw_s.get("tool") == "dvc"
                ):
                    continue
                if isinstance(raw_s, dict) and any(
                    _snakemake_export_superseded_by_observed(
                        raw_s, canonical_path, repo_root, root_real, hash_cache, ow_m
                    )
                    for ow_m in matching_non_superseded_obs
                ):
                    continue
                seen_nc_sids.add(sid)
                matching_tool_verified.append({"events": [{"event_id": sid}]})

        if (matching_tool_verified or joined_verified_info is not None) and not contradictions:
            # Always evaluate declared-step chains first so genuine input/param
            # drift contradictions are NEVER hidden behind unverified guards.
            chosen_verified, new_contras, step_unverified = (
                _evaluate_standalone_declared_tool_verified(
                    matching_tool_verified,
                    norm_table=norm_table,
                    canonical_path=canonical_path,
                    declared_steps_meta=declared_steps_meta,
                    declared_graph=declared_graph,
                    repo_root=repo_root,
                    hash_cache=hash_cache,
                    yaml_cache=yaml_cache,
                    has_declared_gap=has_declared_gap,
                    chain_cache=chain_cache,
                    initial_verified=joined_verified_info,
                    expected_tool=expected_wf_tool,
                )
            )
            contradictions.extend(new_contras)
            if not contradictions and chosen_verified is not None:
                wf_drift_iss = _observed_workflow_script_drift_for_step(
                    chosen_verified.get("declared_step"), matching_non_superseded_obs
                )
                if wf_drift_iss is not None:
                    contradictions.append(wf_drift_iss)
            if not contradictions:
                if joined_mismatch_issue is not None:
                    unverified.append(joined_mismatch_issue)
                elif chosen_verified is not None and not has_declared_gap:
                    verified_info = chosen_verified
                elif step_unverified is not None:
                    unverified.append(step_unverified)
                elif has_declared_gap:
                    unverified.append(
                        _issue(
                            "unverified",
                            "declared_steps_coverage_gap",
                            norm_table,
                            (
                                f"corrupt or unreadable declared-steps file prevents verifying "
                                f"declared workflow provenance for {norm_table}"
                            ),
                        )
                    )
        elif not contradictions:
            # [R10-P2-3] When a DVC `matches-run` output disagrees with current disk bytes and
            # no observed/inferred or newer declared write accounts for disk, check live `dvc.lock`:
            # if `dvc.lock` still binds `outs`, `deps`, and `params` to the exported step, live disk
            # mismatch is positive proof of `declared_output_drifted` even before re-export.
            has_matching_at_export = any(
                dw.get("hash_origin") == "declared-at-export" and dw.get("sha256") == disk_sha256
                for dw in declared_writes
            )
            # [R11-P2-4] Only inferred writes with matching or unknown bytes conservatively suppress
            # live-lock drift; an inferred write with a known different digest cannot explain disk.
            ambiguous_matching_inferred = [
                iw
                for iw in inferred_writes
                if iw.get("action") == "written"
                and (iw.get("sha256") == disk_sha256 or iw.get("sha256") is None)
            ]
            if (
                not has_matching_at_export
                and not ambiguous_matching_observed
                and not ambiguous_matching_inferred
            ):
                for dw in declared_writes:
                    if (
                        dw.get("hash_origin") != "declared-tool-verified"
                        or dw.get("sha256") == disk_sha256
                        or dw.get("status") in ("superseded", "superseded-unverified")
                    ):
                        continue
                    step_ids = [
                        e.get("event_id")
                        for e in (dw.get("events") or [])
                        if isinstance(e, dict) and isinstance(e.get("event_id"), str)
                    ]
                    for sid in step_ids:
                        raw_step_chk = declared_steps_meta.get(sid)
                        if not isinstance(raw_step_chk, dict) or raw_step_chk.get("conflict"):
                            continue
                        ld_verdict, ld_reason, ld_code = _check_live_dvc_output_drift(
                            raw_step_chk,
                            canonical_path,
                            repo_root,
                            hash_cache,
                            yaml_cache,
                        )
                        if ld_verdict == "drifted":
                            contradictions.append(
                                _issue(
                                    "contradiction",
                                    ld_code or "declared_output_drifted",
                                    norm_table,
                                    (
                                        f"declared workflow output {norm_table} ({sid}) drifted on disk "
                                        f"relative to live bound dvc.lock ({ld_reason})"
                                    ),
                                    declared_step=sid,
                                    hash_status=ld_reason,
                                    recorded_sha256=dw.get("sha256"),
                                    disk_sha256=disk_sha256,
                                )
                            )
                            break
                    if contradictions:
                        break
                # [R17-P2-3 + R18-P2-3 + R18-P2-4] Standalone clean `declared-at-export` outputs
                # (e.g. Snakemake) whose live bytes changed on disk ALSO carry persisted
                # `expected_mtime`; verify finite timing bounds (catching both mtime drift and
                # same-mtime byte replacement) without crashing on malformed overflow integers.
                if not contradictions:
                    for dw in declared_writes:
                        if (
                            dw.get("hash_origin") != "declared-at-export"
                            or dw.get("sha256") == disk_sha256
                            or dw.get("status") in ("superseded", "superseded-unverified")
                        ):
                            continue
                        step_ids = [
                            e.get("event_id")
                            for e in (dw.get("events") or [])
                            if isinstance(e, dict) and isinstance(e.get("event_id"), str)
                        ]
                        for sid in step_ids:
                            raw_step_ae = declared_steps_meta.get(sid)
                            if (
                                isinstance(raw_step_ae, dict)
                                and not raw_step_ae.get("conflict")
                                and isinstance(raw_step_ae.get("outputs"), list)
                            ):
                                for ro in raw_step_ae["outputs"]:
                                    if (
                                        isinstance(ro, dict)
                                        and _canonical_repo_rel(ro.get("path"), root_real) == canonical_path
                                    ):
                                        exp_f = _finite_float(ro.get("expected_mtime"))
                                        if exp_f is not None:
                                            live_out_mtime = disk_identity["mtime_ns"] / 1_000_000_000.0
                                            mtime_changed = abs(live_out_mtime - exp_f) > eds._MTIME_SLACK
                                            contradictions.append(
                                                _issue(
                                                    "contradiction",
                                                    "declared_output_drifted",
                                                    norm_table,
                                                    (
                                                        f"declared workflow output {norm_table} ({sid}) "
                                                        + (
                                                            "mtime changed on disk relative to expected_mtime"
                                                            if mtime_changed
                                                            else "bytes changed on disk relative to exported digest at expected_mtime"
                                                        )
                                                    ),
                                                    declared_step=sid,
                                                    hash_status=(
                                                        "mtime-changed-on-disk"
                                                        if mtime_changed
                                                        else "changed-on-disk"
                                                    ),
                                                    recorded_sha256=dw.get("sha256"),
                                                    disk_sha256=disk_sha256,
                                                )
                                            )
                                        break
                            if contradictions:
                                break
                        if contradictions:
                            break
            if contradictions:
                pass
            elif has_matching_at_export:
                # [R12-P2-1 + R13-P2-2 + R18-P2-4] Even when the workflow output is only
                # `declared-at-export` (e.g., normal Snakemake output), verify the step's declared
                # inputs AND any finite persisted `expected_mtime` on the output!
                matching_at_export = [
                    dw
                    for dw in declared_writes
                    if dw.get("hash_origin") == "declared-at-export"
                    and dw.get("sha256") == disk_sha256
                    and dw.get("status") not in ("superseded", "superseded-unverified")
                ]
                for dw in matching_at_export:
                    step_ids = [
                        e.get("event_id")
                        for e in (dw.get("events") or [])
                        if isinstance(e, dict) and isinstance(e.get("event_id"), str)
                    ]
                    for sid in step_ids:
                        raw_step_ae = declared_steps_meta.get(sid)
                        if (
                            isinstance(raw_step_ae, dict)
                            and not raw_step_ae.get("conflict")
                            and isinstance(raw_step_ae.get("outputs"), list)
                        ):
                            for ro in raw_step_ae["outputs"]:
                                if (
                                    isinstance(ro, dict)
                                    and _canonical_repo_rel(ro.get("path"), root_real) == canonical_path
                                ):
                                    exp_f = _finite_float(ro.get("expected_mtime"))
                                    if exp_f is not None:
                                        live_out_mtime = disk_identity["mtime_ns"] / 1_000_000_000.0
                                        if abs(live_out_mtime - exp_f) > eds._MTIME_SLACK:
                                            contradictions.append(
                                                _issue(
                                                    "contradiction",
                                                    "declared_output_drifted",
                                                    norm_table,
                                                    (
                                                        f"declared workflow output {norm_table} ({sid}) "
                                                        "mtime changed on disk relative to expected_mtime"
                                                    ),
                                                    declared_step=sid,
                                                    hash_status="mtime-changed-on-disk",
                                                )
                                            )
                                    break
                        dr_ae, _uv_ae = _check_declared_step_chain(
                            sid,
                            table_rel=canonical_path,
                            declared_steps_meta=declared_steps_meta,
                            declared_graph=declared_graph,
                            repo_root=repo_root,
                            hash_cache=hash_cache,
                            yaml_cache=yaml_cache,
                            has_declared_gap=has_declared_gap,
                            chain_cache=chain_cache,
                        )
                        if dr_ae:
                            primary_code = dr_ae[0].get("code") or "declared_input_drifted"
                            parts = ", ".join(
                                _format_declared_issue_part(d) for d in dr_ae
                            )
                            contradictions.append(
                                _issue(
                                    "contradiction",
                                    primary_code,
                                    norm_table,
                                    (
                                        f"declared step {sid} producing {norm_table} has drifted "
                                        f"inputs/params: {parts}"
                                    ),
                                    declared_step=sid,
                                    drifted_inputs=dr_ae,
                                )
                            )
                if not contradictions:
                    msg = (
                        f"table {norm_table} is recorded only as declared-at-export "
                        "(workflow tool kept no content hash to verify against the run)"
                    )
                    unverified.append(_issue("unverified", "declared_at_export", norm_table, msg))
            elif declared_writes and not observed_writes:
                msg = (
                    f"declared workflow record for {norm_table} does not match current disk "
                    f"bytes ({disk_sha256[:12]}...) without a tool drift status"
                )
                unverified.append(_issue("unverified", "declared_write_unverified", norm_table, msg))
            elif joined_unverified_issue is not None:
                unverified.append(joined_unverified_issue)
            elif observed_writes:
                reasons: list[str] = []
                for ow in observed_writes:
                    rec = ow.get("record") or {}
                    for r in rec.get("reasons") or []:
                        if isinstance(r, str) and r not in reasons:
                            reasons.append(r)
                matching_obs = [ow for ow in observed_writes if ow.get("sha256") == disk_sha256]
                if matching_obs:
                    if any(
                        str((ow.get("record") or {}).get("status")).startswith("superseded")
                        for ow in matching_obs
                    ):
                        code = "matching_write_superseded_incomplete_record"
                        msg = (
                            f"table {norm_table} matches an earlier superseded write, and the "
                            f"lineage record is incomplete ({', '.join(reasons) or 'incomplete'})"
                        )
                    else:
                        code = "observed_write_record_incomplete"
                        msg = (
                            f"observed write to {norm_table} matches disk, but the lineage record "
                            f"cannot prove currency ({', '.join(reasons) or 'record-unknown'})"
                        )
                else:
                    code = "disk_bytes_unattributed_incomplete_record"
                    msg = (
                        f"current bytes of {norm_table} are not matched by a current write, and "
                        f"the lineage record is incomplete ({', '.join(reasons) or 'record-unknown'})"
                    )
                unverified.append(
                    _issue("unverified", code, norm_table, msg, reasons=reasons or None)
                )
            else:
                # [R12-P3-1 + R13-P3-1] Preserve `declared_output_malformed` diagnostic before
                # falling back to `inferred_write_only` / `no_observations` / `no_recorded_write`.
                malformed_standalone_steps = [
                    sid
                    for sid, raw_s in declared_steps_meta.items()
                    if isinstance(raw_s, dict)
                    and isinstance(raw_s.get("outputs"), list)
                    and any(
                        isinstance(ro, dict)
                        and _canonical_repo_rel(ro.get("path"), root_real) == canonical_path
                        and not isinstance(ro.get("hash_status"), str)
                        for ro in raw_s["outputs"]
                    )
                ]
                if malformed_standalone_steps:
                    sid0 = malformed_standalone_steps[0]
                    unverified.append(
                        _issue(
                            "unverified",
                            "declared_output_malformed",
                            norm_table,
                            (
                                f"declared workflow step {sid0} for {norm_table} has a malformed output "
                                "record; cannot verify producer"
                            ),
                            declared_step=sid0,
                        )
                    )
                elif inferred_writes:
                    msg = (
                        f"table {norm_table} has only inferred (unobserved) manifest writes; "
                        "filesystem observation is absent"
                    )
                    unverified.append(_issue("unverified", "inferred_write_only", norm_table, msg))
                else:
                    rec = q.get("record") or {}
                    rec_reasons = rec.get("reasons") or []
                    if "no-observations" in rec_reasons:
                        msg = f"no observation store exists; cannot verify provenance of {norm_table}"
                        unverified.append(_issue("unverified", "no_observations", norm_table, msg))
                    else:
                        msg = f"no recorded write exists for {norm_table}"
                        unverified.append(_issue("unverified", "no_recorded_write", norm_table, msg))

    # Emit deferred `changed-outside-record` contradictions whenever Tier-1 declared
    # provenance did not certify the live disk bytes.
    if verified_info is None and changed_outside_writes:
        for w in changed_outside_writes:
            msg = (
                f"table {norm_table} changed on disk outside the complete lineage record "
                f"(last recorded call {w.get('call') or '?'}, recorded "
                f"{(w.get('sha256') or 'deleted')[:12]}..., disk {disk_sha256[:12]}...)"
            )
            contradictions.append(
                _issue(
                    "contradiction",
                    "table_changed_outside_record",
                    norm_table,
                    msg,
                    call=w.get("call"),
                    recorded_sha256=w.get("sha256"),
                    disk_sha256=disk_sha256,
                )
            )

    # Feature #4: Enforce declared-workflow coverage when `.living/workflow.json` declares
    # `snakemake` or `dvc` (or surface invalid/unsafe `.living/workflow.json`).
    if not contradictions and workflow_cfg is not None:
        if workflow_cfg.error is not None:
            wf_iss = _issue(
                "unverified",
                "workflow_config_invalid",
                norm_table,
                (
                    f".living/workflow.json is invalid or unsafe ({workflow_cfg.error}); "
                    f"cannot verify declared-workflow coverage for {norm_table}"
                ),
            )
            verified_info = None
            unverified.insert(0, wf_iss)
        elif workflow_cfg.expects_declared_steps:
            covered_by_declared = (
                declared_graph is not None
                and any(
                    isinstance(declared_steps_meta.get(sid), dict)
                    and declared_steps_meta[sid].get("tool") == workflow_cfg.tool
                    for sid in declared_graph.producers_for_output(canonical_path)
                )
            )
            certifying_step_id = (
                verified_info.get("declared_step")
                if isinstance(verified_info, dict)
                else None
            )
            certifying_wrong_tool = (
                isinstance(certifying_step_id, str)
                and isinstance(declared_steps_meta.get(certifying_step_id), dict)
                and declared_steps_meta[certifying_step_id].get("tool") != workflow_cfg.tool
            )
            records_incomplete = has_declared_gap or (
                declared_graph is not None and declared_graph.has_gaps
            )
            if (
                not covered_by_declared
                or certifying_wrong_tool
                or (records_incomplete and verified_info is not None)
            ):
                if records_incomplete:
                    wf_iss = _issue(
                        "unverified",
                        "declared_workflow_records_incomplete",
                        norm_table,
                        (
                            f"cannot confirm declared {workflow_cfg.tool} coverage and upstream chain for "
                            f"{norm_table} because .living/log/declared-steps/ has unreadable, invalid, "
                            "conflicting, or symlinked records"
                        ),
                        workflow_tool=workflow_cfg.tool,
                    )
                else:
                    wf_iss = _issue(
                        "unverified",
                        "table_not_in_declared_workflow",
                        norm_table,
                        (
                            f"table {norm_table} is not produced by any declared {workflow_cfg.tool} "
                            f"step (.living/workflow.json declares workflow tool {workflow_cfg.tool!r})"
                        ),
                        workflow_tool=workflow_cfg.tool,
                    )
                if verified_info is not None:
                    verified_info = None
                    unverified.insert(0, wf_iss)
                else:
                    generic_codes = {"no_recorded_write", "no_observations", "inferred_write_only"}
                    if unverified and all(u.get("code") in generic_codes for u in unverified):
                        unverified.insert(0, wf_iss)
                    else:
                        unverified.append(wf_iss)

    if contradictions:
        primary = contradictions[0]
        record: dict[str, Any] = {
            "table": norm_table,
            "status": "contradiction",
            "code": primary["code"],
            "message": primary["message"],
            "disk_sha256": disk_sha256,
        }
        for key in ("script", "call", "tool", "declared_step"):
            if key in primary:
                record[key] = primary[key]
        return record, contradictions, []

    if verified_info is not None:
        record = {
            "table": norm_table,
            "status": "verified",
            "code": verified_info["code"],
            "message": verified_info["message"],
            "disk_sha256": disk_sha256,
        }
        for key in ("script", "scripts", "call", "declared_step", "script_sha256"):
            if verified_info.get(key) is not None:
                record[key] = verified_info[key]
        return record, [], []

    if not unverified:
        unverified.append(
            _issue(
                "unverified",
                "provenance_unverified",
                norm_table,
                f"provenance of {norm_table} could not be mechanically verified",
            )
        )
    primary = unverified[0]
    record = {
        "table": norm_table,
        "status": "unverified",
        "code": primary["code"],
        "message": primary["message"],
        "disk_sha256": disk_sha256,
    }
    for key in ("script", "call", "declared_step", "reasons"):
        if key in primary:
            record[key] = primary[key]
    return record, [], unverified


# ---------------------------------------------------------------------------
# Report-value binding verification (check_report_values integration, P2-3)
# ---------------------------------------------------------------------------


def _discover_value_file_candidates(
    claim: Any,
    ledger: Any,
    claim_tables_norm: set[str],
) -> list[str]:
    """Return deduplicated standard Mycelium value-file candidate paths for ``claim``."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        norm = _normalize_repo_rel_posix(raw)
        if norm and norm not in seen:
            seen.add(norm)
            candidates.append(norm)

    report_rel = _normalize_repo_rel_posix(getattr(claim, "report", None))
    if report_rel:
        parent = posixpath.dirname(report_rel)
        if parent:
            _add(f"{parent}/outputs/numbers.json")
            _add(f"{parent}/numbers.json")
            _add(f"{parent}/.manifest.json")
        else:
            _add("outputs/numbers.json")
            _add("numbers.json")
            _add(".manifest.json")

    analysis_dirs: list[str] = []
    seen_ana: set[str] = set()

    def _add_analysis(raw_name: Any) -> None:
        if not isinstance(raw_name, str) or not raw_name.strip():
            return
        norm = _normalize_repo_rel_posix(raw_name)
        if not norm:
            return
        if norm.startswith("analysis/"):
            parts = norm.split("/")
            base = f"analysis/{parts[1]}" if len(parts) >= 2 else None
        elif "/" not in norm:
            base = f"analysis/{norm}"
        else:
            base = norm
        if base and base not in seen_ana:
            seen_ana.add(base)
            analysis_dirs.append(base)

    _add_analysis(getattr(claim, "analysis", ""))
    _add_analysis(getattr(ledger, "analysis", ""))

    for p in (
        *sorted(claim_tables_norm),
        *(getattr(claim, "scripts", ()) or ()),
        *(getattr(claim, "checks", ()) or ()),
        *([report_rel] if report_rel else ()),
    ):
        norm = _normalize_repo_rel_posix(p)
        if norm and norm.startswith("analysis/"):
            parts = norm.split("/")
            if len(parts) >= 3:
                base = f"analysis/{parts[1]}"
                if base not in seen_ana:
                    seen_ana.add(base)
                    analysis_dirs.append(base)

    for base in analysis_dirs:
        _add(f"{base}/outputs/numbers.json")
        _add(f"{base}/reports/.manifest.json")

    _add("outputs/numbers.json")
    return candidates


def _build_table_match_keys(
    tables_norm: set[str],
    repo_root: Path,
    root_real: str,
    *,
    snapshot_registry: Any | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[set[str], set[tuple[int, int]]]:
    """Build ``(path_keys, dev_ino_keys)`` for alias-safe matching against ``tables_norm``.

    Anchors ``dev_ino_keys`` on verified table snapshots already recorded in
    ``snapshot_registry`` and cross-checks fresh probes against them so a
    transient rename during membership setup can never drop a table's inode
    identity or produce a false verified verdict.
    """
    root_orig = crv._root_for_traversal(repo_root)
    path_keys: set[str] = set()
    dev_ino_keys: set[tuple[int, int]] = set()
    for rel in tables_norm:
        path_keys.add(rel)
        prev_ident = (
            snapshot_registry.observed_regular_ident(rel)
            if snapshot_registry is not None
            else None
        )
        if prev_ident is not None:
            dev_ino_keys.add((prev_ident[0], prev_ident[1]))
        _rabs, rel_parts, _vk, _vd = _validate_contained_rel_parts(rel, repo_root)
        fd, parent_fd, _leaf, st, err_kind, _ = _open_contained_regular_fd(rel, repo_root)
        if err_kind is not None or fd is None or parent_fd is None or st is None:
            if snapshot_registry is not None:
                if prev_ident is not None:
                    snapshot_registry.conflicted_rel_key.add(rel)
                elif rel_parts is not None:
                    state = crv._probe_contained_state(
                        root_orig, rel_parts, rel, expected_root_dev_ino=root_dev_ino
                    )
                    snapshot_registry.record_probe(
                        rel_key=rel, parts=rel_parts, state=state, root_dev_ino=root_dev_ino
                    )
            continue
        os.close(fd)
        os.close(parent_fd)
        cur_ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if snapshot_registry is not None:
            if prev_ident is not None and prev_ident != cur_ident:
                snapshot_registry.conflicted_rel_key.add(rel)
            elif rel_parts is not None:
                snapshot_registry.record_probe(
                    rel_key=rel,
                    parts=rel_parts,
                    state=("regular", cur_ident),
                    root_dev_ino=root_dev_ino,
                )
        spelled = io_observer.canonical_spelling(root_real, rel)
        if spelled:
            spelled_norm = _normalize_repo_rel_posix(spelled)
            if spelled_norm:
                path_keys.add(spelled_norm)
        dev_ino_keys.add((st.st_dev, st.st_ino))
    return path_keys, dev_ino_keys


def _source_path_matches_tables(
    raw_src_path: Any,
    path_keys: set[str],
    dev_ino_keys: set[tuple[int, int]],
    repo_root: Path,
    root_real: str,
    probe_cache: dict[str, tuple[str | None, tuple[int, int] | None]],
    *,
    snapshot_registry: Any | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> bool:
    sp = _normalize_repo_rel_posix(raw_src_path)
    if not sp:
        return False
    if sp in path_keys:
        return True
    if sp not in probe_cache:
        _rabs, sp_parts, _vk, _vd = _validate_contained_rel_parts(sp, repo_root)
        if sp_parts is None:
            probe_cache[sp] = (None, None)
        else:
            root_orig = crv._root_for_traversal(repo_root)
            state = crv._probe_contained_state(
                root_orig, sp_parts, sp, expected_root_dev_ino=root_dev_ino
            )
            if state[0] == "regular" and state[1] is not None:
                ident = state[1]
                dev_ino_val = (ident[0], ident[1])
                spelled = io_observer.canonical_spelling(root_real, sp)
                spelled_norm = _normalize_repo_rel_posix(spelled) if spelled else None
                probe_cache[sp] = (spelled_norm, dev_ino_val)
                if (
                    snapshot_registry is not None
                    and not (spelled_norm is not None and spelled_norm in path_keys)
                    and dev_ino_val not in dev_ino_keys
                ):
                    snapshot_registry.record_probe(
                        rel_key=sp,
                        parts=sp_parts,
                        state=state,
                        root_dev_ino=root_dev_ino,
                    )
            else:
                probe_cache[sp] = (None, None)
                if snapshot_registry is not None:
                    snapshot_registry.record_probe(
                        rel_key=sp,
                        parts=sp_parts,
                        state=state,
                        root_dev_ino=root_dev_ino,
                    )
    spelled_norm, dev_ino = probe_cache[sp]
    if spelled_norm is not None and spelled_norm in path_keys:
        return True
    if dev_ino is not None and dev_ino in dev_ino_keys:
        return True
    return False


def _entry_matches_tables(
    entry: Any,
    path_keys: set[str],
    dev_ino_keys: set[tuple[int, int]],
    repo_root: Path,
    root_real: str,
    probe_cache: dict[str, tuple[str | None, tuple[int, int] | None]],
    *,
    snapshot_registry: Any | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> bool:
    """Return True if a registered value entry references any table in ``path_keys``/``dev_ino_keys``."""
    if not isinstance(entry, dict) or (not path_keys and not dev_ino_keys):
        return False
    source = entry.get("source")
    if isinstance(source, dict):
        if _source_path_matches_tables(
            source.get("path"),
            path_keys,
            dev_ino_keys,
            repo_root,
            root_real,
            probe_cache,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        ):
            return True
    sources = entry.get("sources")
    if isinstance(sources, list):
        for item in sources:
            if isinstance(item, dict) and _source_path_matches_tables(
                item.get("path"),
                path_keys,
                dev_ino_keys,
                repo_root,
                root_real,
                probe_cache,
                snapshot_registry=snapshot_registry,
                root_dev_ino=root_dev_ino,
            ):
                return True
    return False


class _RawJsonObject:
    """Collision-free wrapper holding raw ``(key, value)`` pairs from permissive
    recovery parsing. Cannot collide with any JSON property name and never
    mutates user dicts."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        self.pairs = pairs


def _recovery_parse_int(token: str) -> Any:
    # Tolerate >4300-digit integers that raise ValueError under Python 3.11+'s
    # int_max_str_digits limit; returning None guarantees strict JSON safety and
    # still fails entry value validation if placed in `value`.
    if len(token) > 1000:
        return None
    try:
        return int(token)
    except ValueError:
        return None


def _recovery_parse_float(token: str) -> Any:
    val = float(token)
    return val if math.isfinite(val) else None


def _recovery_parse_constant(_token: str) -> Any:
    return None


def _recovery_scalar(val: Any) -> Any:
    """Return a strict-JSON-safe scalar (never NaN/Inf, never _RawJsonObject/container)."""
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, str):
        return val
    return None


def _recovery_locator(raw_loc: Any) -> Any:
    """Shallow, bounded materialization of a locator (string or dict) without
    recursively copying arbitrary deep metadata."""
    if isinstance(raw_loc, str):
        return raw_loc
    if not isinstance(raw_loc, _RawJsonObject):
        return None
    out: dict[str, Any] = {}
    for k, v in raw_loc.pairs:
        if k == "where":
            if isinstance(v, _RawJsonObject):
                where_d: dict[str, Any] = {}
                for wk, wv in v.pairs:
                    where_d[wk] = _recovery_scalar(wv)
                out["where"] = where_d
            else:
                out["where"] = None
        else:
            out[k] = _recovery_scalar(v)
    return out


def _recovery_source(raw_src: Any) -> tuple[dict[str, Any] | None, list[Any]]:
    """Materialize a single source object and collect ALL raw ``path`` values
    (including shadowed duplicates)."""
    if not isinstance(raw_src, _RawJsonObject):
        return None, []
    out: dict[str, Any] = {}
    paths: list[Any] = []
    for k, v in raw_src.pairs:
        if k == "path":
            paths.append(v)
            out["path"] = _recovery_scalar(v)
        elif k in ("sha256", "role"):
            out[k] = _recovery_scalar(v)
        elif k == "locator":
            out["locator"] = _recovery_locator(v)
    return out, paths


def _probe_strict_rejected_value_file(
    raw_text: str,
) -> list[tuple[list[dict[str, Any]], list[Any]]] | None:
    """When ``load_json_strict_keys`` rejects a candidate auto-discovered value file
    (e.g. duplicate key, legacy ``NaN``, overflowing ``1e999``, >4300-digit int,
    or both ``numbers`` and ``values``), perform a non-recursive, collision-free
    structural probe so identifiable bindings targeting a claim's tables still
    preserve blocking contradictions instead of downgrading to ``unverified``.

    Returns one ``(entry_variants, deduped_raw_source_paths)`` tuple per original
    entry so membership is checked O(1) times per entry (never quadratically over
    duplicate source candidates), or ``None`` if genuinely unparseable.
    """
    try:
        doc = json.loads(
            raw_text,
            object_pairs_hook=_RawJsonObject,
            parse_int=_recovery_parse_int,
            parse_float=_recovery_parse_float,
            parse_constant=_recovery_parse_constant,
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, _RawJsonObject):
        return None

    # Collect EVERY list under any top-level `numbers`/`values` pair — never bail
    # out just because a trailing duplicate key is `{}` or non-list!
    raw_lists: list[list[Any]] = [
        v for k, v in doc.pairs if k in ("numbers", "values") and isinstance(v, list)
    ]
    if not raw_lists:
        return None

    probed: list[tuple[list[dict[str, Any]], list[Any]]] = []
    max_variants_per_entry = 8
    max_sources_per_variant = 8

    def _bound_recovery_id(val: Any) -> Any:
        if isinstance(val, str):
            safe = _safe_utf8_diag(val)
            if len(safe) > 200:
                return safe[:197] + "..."
            return safe
        return val

    def _cand_sig(obj: Any) -> str:
        try:
            return json.dumps(obj, sort_keys=True, ensure_ascii=True, allow_nan=False)
        except (TypeError, ValueError):
            return repr(obj)

    for entries_list in raw_lists:
        for raw_entry in entries_list:
            if not isinstance(raw_entry, _RawJsonObject):
                continue
            entry_id: Any = None
            has_id = False
            entry_key: Any = None
            has_key = False
            entry_val: Any = None
            has_val = False
            source_candidates: list[dict[str, Any]] = []
            seen_source_sigs: set[str] = set()
            sources_candidates: list[list[Any]] = []
            seen_sources_sigs: set[str] = set()
            all_paths: list[Any] = []
            seen_str_paths: set[str] = set()

            def _add_paths(ps: list[Any]) -> None:
                for p in ps:
                    if isinstance(p, str) and p not in seen_str_paths:
                        seen_str_paths.add(p)
                        all_paths.append(p)

            for k, v in raw_entry.pairs:
                if k == "id":
                    has_id = True
                    entry_id = _bound_recovery_id(_recovery_scalar(v))
                elif k == "key":
                    has_key = True
                    entry_key = _bound_recovery_id(_recovery_scalar(v))
                elif k == "value":
                    has_val = True
                    entry_val = _recovery_scalar(v)
                elif k == "source":
                    src_obj, src_paths = _recovery_source(v)
                    _add_paths(src_paths)
                    if src_obj is not None and len(source_candidates) < max_variants_per_entry:
                        sig = _cand_sig(src_obj)
                        if sig not in seen_source_sigs:
                            seen_source_sigs.add(sig)
                            source_candidates.append(src_obj)
                elif k == "sources" and isinstance(v, list):
                    mat_list: list[Any] = []
                    seen_item_sigs: set[str] = set()
                    for item in v:
                        src_obj, src_paths = _recovery_source(item)
                        _add_paths(src_paths)
                        if len(mat_list) < max_sources_per_variant:
                            elem = src_obj if src_obj is not None else None
                            item_sig = _cand_sig(elem)
                            if item_sig not in seen_item_sigs:
                                seen_item_sigs.add(item_sig)
                                mat_list.append(elem)
                    if len(sources_candidates) < max_variants_per_entry:
                        sig = _cand_sig(mat_list)
                        if sig not in seen_sources_sigs:
                            seen_sources_sigs.add(sig)
                            sources_candidates.append(mat_list)

            base: dict[str, Any] = {}
            if has_id:
                base["id"] = entry_id
            if has_key:
                base["key"] = entry_key
            if has_val:
                base["value"] = entry_val

            variants: list[dict[str, Any]] = []
            for src_obj in source_candidates:
                if len(variants) >= max_variants_per_entry:
                    break
                variants.append({**base, "source": src_obj})
            for src_list in sources_candidates:
                if len(variants) >= max_variants_per_entry:
                    break
                variants.append({**base, "sources": src_list})
            if not variants:
                variants.append(base)
            probed.append((variants, all_paths))
    return probed if probed else None


def _ident_dict_to_tuple(ident_dict: dict[str, int] | None) -> tuple[int, int, int, int, int] | None:
    if not isinstance(ident_dict, dict):
        return None
    try:
        return (
            int(ident_dict["dev"]),
            int(ident_dict["ino"]),
            int(ident_dict["size"]),
            int(ident_dict["mtime_ns"]),
            int(ident_dict["ctime_ns"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _load_value_file_cached(
    raw_path: Any,
    repo_root: Path,
    cache: dict[str, tuple[Any, ...]],
) -> tuple[
    list[Any] | None,
    str | None,
    str | None,
    str | None,
    list[tuple[list[dict[str, Any]], list[Any]]] | None,
    tuple[int, int, int, int, int] | None,
    tuple[str, ...] | None,
    tuple[str, tuple[int, int, int, int, int] | None] | None,
]:
    """Atomically read, hash, parse, and extract ``number_entries`` from a contained value file.

    Returns ``(entries, sha256_prefixed, err_kind, err_detail, strict_probe,
    ident_tuple, rel_parts, probe_state)`` so callers can bind the value file's
    exact physical identity, digest, or non-regular/absent probe state into the
    shared claim ``SnapshotRegistry``.
    """
    cache_key = _normalize_repo_rel_posix(raw_path) if isinstance(raw_path, str) else None
    if cache_key is not None and cache_key in cache:
        cached = cache[cache_key]
        cached_parts = cached[6]
        cached_probe_state = cached[7]
        if cached_parts is not None and cached_probe_state is not None:
            cur_state = crv._probe_contained_state(
                crv._root_for_traversal(repo_root), cached_parts, cache_key
            )
            if cur_state == cached_probe_state:
                return cached  # type: ignore[return-value]
        cache.pop(cache_key, None)

    root_abs, rel_parts, _vk, _vd = _validate_contained_rel_parts(raw_path, repo_root)
    raw_bytes, ident_dict, err_kind, err_detail = _read_contained_regular_bytes(raw_path, repo_root)
    ident_tuple = _ident_dict_to_tuple(ident_dict)
    if err_kind is not None or raw_bytes is None:
        probe_state: tuple[str, tuple[int, int, int, int, int] | None] | None = None
        if err_kind == "unreadable" and err_detail == "changed while read":
            probe_state = ("root-changed", None)
        elif root_abs is not None and rel_parts is not None:
            probe_state = crv._probe_contained_state(
                root_abs, rel_parts, cache_key or str(raw_path)
            )
            # If the object already flipped to regular/present between open and probe,
            # mark as changed so discovery cannot accept a stale negative outcome.
            if (err_kind == "missing" and probe_state[0] != "absent") or (
                err_kind == "unsafe" and probe_state[0] == "regular"
            ):
                probe_state = ("root-changed", None)
        res: tuple[Any, ...] = (
            None,
            None,
            err_kind or "unreadable",
            err_detail,
            None,
            None,
            rel_parts,
            probe_state,
        )
        if cache_key is not None and (probe_state is None or probe_state[0] != "root-changed"):
            cache[cache_key] = res
        return res  # type: ignore[return-value]

    reg_state: tuple[str, tuple[int, int, int, int, int] | None] | None = (
        ("regular", ident_tuple) if ident_tuple is not None else None
    )
    digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        res = (None, digest, "invalid", f"invalid UTF-8: {exc}", None, ident_tuple, rel_parts, reg_state)
        if cache_key is not None:
            cache[cache_key] = res
        return res  # type: ignore[return-value]
    try:
        doc = crv.load_json_strict_keys(raw_text)
        entries = crv.number_entries(doc)
    except (ValueError, RecursionError) as exc:
        probe = _probe_strict_rejected_value_file(raw_text)
        res = (
            None,
            digest,
            "invalid",
            f"invalid JSON or number schema: {exc}",
            probe,
            ident_tuple,
            rel_parts,
            reg_state,
        )
        if cache_key is not None:
            cache[cache_key] = res
        return res  # type: ignore[return-value]
    res = (entries, digest, None, None, None, ident_tuple, rel_parts, reg_state)
    if cache_key is not None:
        cache[cache_key] = res
    return res  # type: ignore[return-value]


def _collect_markdown_value_file_candidates(
    claim: Any,
    ledger: Any,
    norm_report: str,
    repo_root: Path,
    *,
    explicit_value_files: list[str],
    verified_value_files: set[str],
    snapshot_registry: Any | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Shared Markdown-aware value-file discovery used by both evidence hashing and verification.

    Probes every candidate safely through ``O_NOFOLLOW`` containment, recording probes in
    ``snapshot_registry`` and surfacing unsafe (symlink/FIFO/non-regular) siblings instead
    of silently omitting them.
    """
    cand_vfiles: list[str] = []
    unsafe_findings: list[dict[str, Any]] = []
    seen_vf: set[str] = set()

    def _add_vf(p: str) -> None:
        norm = _normalize_repo_rel_posix(p)
        if norm and norm not in seen_vf:
            seen_vf.add(norm)
            cand_vfiles.append(norm)

    for p in explicit_value_files:
        _add_vf(p)
    for p in sorted(verified_value_files):
        _add_vf(p)

    default_vfs, unsafe_def = cmr.discover_default_value_files_checked(
        norm_report,
        repo_root,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    for p in default_vfs:
        _add_vf(p)
    for f in unsafe_def:
        fp = f.get("path")
        if not isinstance(fp, str) or fp not in seen_vf:
            unsafe_findings.append(f)
            if isinstance(fp, str):
                seen_vf.add(fp)

    extra_cands = [
        p
        for p in _discover_value_file_candidates(claim, ledger, set())
        if p not in seen_vf
    ]
    if extra_cands:
        extra_reg, unsafe_extra = cmr._probe_discovery_candidates(
            extra_cands,
            repo_root,
            unsafe_code="md-values-invalid",
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        for p in extra_reg:
            _add_vf(p)
        unsafe_findings.extend(unsafe_extra)

    return cand_vfiles, unsafe_findings


def _collect_markdown_param_files(
    spans: list[Any],
    norm_report: str,
    repo_root: Path,
    *,
    default_params: list[str] | None = None,
) -> list[str]:
    """Return sorted unique repo-relative existing regular param files referenced by ``param:`` spans."""
    has_unqualified = False
    explicit_files: list[str] = []
    seen: set[str] = set()
    for span in spans:
        if getattr(span, "kind", None) != "param":
            continue
        explicit_file, _dotted = cmr._split_param_target(span.target)
        if explicit_file is not None:
            norm = _normalize_repo_rel_posix(explicit_file)
            if norm and norm not in seen:
                seen.add(norm)
                explicit_files.append(norm)
        else:
            has_unqualified = True

    cands: list[str] = []
    cands.extend(explicit_files)
    if has_unqualified:
        d_params = (
            default_params
            if default_params is not None
            else cmr.discover_default_params_files(norm_report, repo_root)
        )
        for p in d_params:
            norm = _normalize_repo_rel_posix(p)
            if norm and norm not in seen:
                seen.add(norm)
                cands.append(norm)

    existing: list[str] = []
    for cand in cands:
        fd, parent_fd, _leaf, _st, err_kind, _ = _open_contained_regular_fd(cand, repo_root)
        if err_kind is None and fd is not None and parent_fd is not None:
            os.close(fd)
            os.close(parent_fd)
            existing.append(cand)
    return existing


def _discover_markdown_value_files_for_claim(
    claim: Any,
    ledger: Any,
    repo_root: Path,
    *,
    already_discovered: set[str],
) -> list[str]:
    """Return existing contained regular value and parameter files needed by live Markdown markers."""
    raw_report = getattr(claim, "report", None)
    if not isinstance(raw_report, str) or not raw_report.strip():
        return []
    if Path(raw_report.strip()).suffix.lower() not in (".md", ".markdown"):
        return []
    norm_report = _normalize_repo_rel_posix(raw_report)
    if not norm_report:
        return []
    report_text, _sha, _ident, _parts, err_kind, _detail = cmr.read_contained_utf8(
        norm_report, repo_root
    )
    if err_kind is not None or report_text is None:
        return []

    import claim_prose_anchors as cpa  # noqa: PLC0415
    from claim_model import ClaimLedgerError  # noqa: PLC0415

    try:
        sec_text, anchor_method, _start_line, has_any_claim_anchor = (
            cpa.extract_claim_section_from_text(report_text, claim)
        )
    except ClaimLedgerError:
        return []

    if sec_text is not None:
        target_text = sec_text
    elif isinstance(anchor_method, str) and anchor_method.startswith("ambiguous_"):
        return []
    elif not has_any_claim_anchor:
        target_text = report_text
    else:
        return []

    spans, _struct = cmr.scan_markdown_spans(target_text)
    if not spans:
        return []

    existing: list[str] = []
    seen_out: set[str] = set(already_discovered)

    if any(s.kind in ("val", "spec") for s in spans):
        raw_vfs = getattr(claim, "value_files", None)
        explicit_vfs = list(raw_vfs) if isinstance(raw_vfs, (list, tuple)) else []
        cands, _unsafe = _collect_markdown_value_file_candidates(
            claim,
            ledger,
            norm_report,
            repo_root,
            explicit_value_files=explicit_vfs,
            verified_value_files=already_discovered,
        )
        for cand in cands:
            if cand in seen_out:
                continue
            fd, parent_fd, _leaf, _st, c_err, _ = _open_contained_regular_fd(cand, repo_root)
            if c_err is None and fd is not None and parent_fd is not None:
                os.close(fd)
                os.close(parent_fd)
                seen_out.add(cand)
                existing.append(cand)

    if any(s.kind == "param" for s in spans):
        for pf in _collect_markdown_param_files(spans, norm_report, repo_root):
            if pf not in seen_out:
                seen_out.add(pf)
                existing.append(pf)

    return existing


def discover_claim_value_files(
    claim: Any,
    ledger: Any,
    repo_root: Path,
) -> list[str]:
    """Return sorted unique repo-relative paths of existing contained regular value files for ``claim``.

    Includes explicit ``claim.value_files`` (when existing contained regular files),
    auto-discovered standard Mycelium value files containing at least one entry matching
    ``claim.tables``, and value files discovered for live ``val:``/``spec:`` markers in
    ``claim.report``.
    """
    root = crv._root_for_traversal(repo_root)
    root_real = os.path.realpath(root)
    discovered: set[str] = set()

    raw_vfs = getattr(claim, "value_files", None)
    if isinstance(raw_vfs, (list, tuple)):
        for raw_vf in raw_vfs:
            norm_vf = _normalize_repo_rel_posix(raw_vf)
            if not norm_vf:
                continue
            fd, parent_fd, _leaf, _st, err_kind, _ = _open_contained_regular_fd(norm_vf, root)
            if err_kind is None and fd is not None and parent_fd is not None:
                os.close(fd)
                os.close(parent_fd)
                discovered.add(norm_vf)

    claim_tables_norm = {
        norm
        for raw_t in (getattr(claim, "tables", ()) or ())
        if (norm := _normalize_repo_rel_posix(raw_t))
    }
    if claim_tables_norm:
        path_keys, dev_ino_keys = _build_table_match_keys(claim_tables_norm, root, root_real)
        probe_cache: dict[str, tuple[str | None, tuple[int, int] | None]] = {}
        value_file_cache: dict[str, tuple[Any, ...]] = {}
        for cand in _discover_value_file_candidates(claim, ledger, path_keys):
            if cand in discovered:
                continue
            entries, _digest, err_kind, _err_detail, strict_probe, _ident, _parts, _pstate = (
                _load_value_file_cached(cand, root, value_file_cache)
            )
            if err_kind is None and entries is not None:
                if any(
                    _entry_matches_tables(e, path_keys, dev_ino_keys, root, root_real, probe_cache)
                    for e in entries
                ):
                    discovered.add(cand)
            elif strict_probe:
                if any(
                    any(
                        _source_path_matches_tables(
                            sp, path_keys, dev_ino_keys, root, root_real, probe_cache
                        )
                        for sp in raw_paths
                    )
                    for _variants, raw_paths in strict_probe
                ):
                    discovered.add(cand)

    base_value_files = set(discovered)
    for md_vf in _discover_markdown_value_files_for_claim(
        claim, ledger, root, already_discovered=discovered
    ):
        discovered.add(md_vf)

    for acc_vf in cab.discover_access_check_files_for_claim(
        claim,
        ledger,
        root,
        base_value_files=base_value_files,
        already_discovered=discovered,
        open_contained_regular_fd_fn=_open_contained_regular_fd,
        discover_value_file_candidates_fn=_discover_value_file_candidates,
    ):
        discovered.add(acc_vf)

    for src_vf in dsc.discover_dataset_source_files_for_claim(
        claim,
        ledger,
        root,
        already_discovered=discovered,
        open_contained_regular_fd_fn=_open_contained_regular_fd,
    ):
        discovered.add(src_vf)

    return sorted(discovered)


def _safe_utf8_diag(text: Any) -> str:
    return str(text).encode("utf-8", "backslashreplace").decode("utf-8")


def _record_value_file_snapshot(
    snapshot_registry: Any | None,
    *,
    rel_key: str | None,
    ident: tuple[int, int, int, int, int] | None,
    digest: str | None,
    parts: tuple[str, ...] | None,
    root_dev_ino: tuple[int, int] | None = None,
) -> bool:
    if (
        snapshot_registry is None
        or rel_key is None
        or ident is None
        or digest is None
        or parts is None
    ):
        return True
    raw_hex = digest[len("sha256:"):] if digest.startswith("sha256:") else digest
    return bool(
        snapshot_registry.record_or_check(
            rel_key=rel_key,
            ident=ident,
            digest=raw_hex,
            parts=parts,
            root_dev_ino=root_dev_ino,
        )
    )


def _map_crv_findings(
    findings: list[dict[str, Any]],
    *,
    value_file_label: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map ``check_report_values`` findings to ``(contradictions, unverified)``.

    Error findings (including ``locator-missing``, ``locator-ambiguous``, and
    ``locator-value-mismatch``) map to ``contradiction``; warning findings
    (``unchecked-value``) map to ``unverified``; ``info`` findings
    (``locator-unchecked``) are advisory only.
    """
    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for f in findings:
        raw_code = str(f.get("code") or "unknown")
        sev = str(f.get("severity") or "error")
        if sev == "info":
            continue
        num_id = f.get("id")
        target = _safe_utf8_diag(f"{value_file_label}#{num_id}" if num_id is not None else value_file_label)
        msg = _safe_utf8_diag(f.get("message") or raw_code)
        extra: dict[str, Any] = {
            "value_file": value_file_label,
            "number_id": num_id,
            "source_path": f.get("path"),
            "crv_code": raw_code,
        }
        if "locator" in f:
            extra["locator"] = f["locator"]
        if sev == "error":
            code = "report_value_" + raw_code.replace("-", "_")
            contradictions.append(_issue("contradiction", code, target, msg, **extra))
        else:
            code = (
                "report_value_unchecked"
                if raw_code == "unchecked-value"
                else "report_value_" + raw_code.replace("-", "_")
            )
            unverified.append(_issue("unverified", code, target, msg, **extra))
    return contradictions, unverified


def _verify_value_bindings(
    claim: Any,
    ledger: Any,
    *,
    claim_tables_norm: set[str],
    explicit_value_files: list[str],
    repo_root: Path,
    root_real: str,
    value_file_cache: dict[str, tuple[Any, ...]],
    source_probe_cache: dict[str, tuple[str | None, tuple[int, int] | None]],
    snapshot_registry: Any | None = None,
    root_dev_ino: tuple[int, int] | None = None,
    checked_entries_by_file: dict[str, set[int]] | None = None,
    failed_explicit_value_files: set[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify explicit and auto-discovered report-value files for ``claim``."""
    bindings: list[dict[str, Any]] = []
    value_file_hashes: dict[str, str] = {}
    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []

    seen_explicit: set[str] = set()
    for raw_vf in explicit_value_files:
        norm_vf = _normalize_repo_rel_posix(raw_vf)
        if norm_vf and norm_vf in seen_explicit:
            continue
        if norm_vf:
            seen_explicit.add(norm_vf)
        label = norm_vf or _safe_utf8_diag(raw_vf)

        entries, digest, err_kind, err_detail, _strict_probe, vf_ident, vf_parts, _vf_pstate = (
            _load_value_file_cached(raw_vf, repo_root, value_file_cache)
        )
        if digest is not None and norm_vf is not None:
            value_file_hashes[norm_vf] = digest
        vf_consistent = _record_value_file_snapshot(
            snapshot_registry,
            rel_key=norm_vf,
            ident=vf_ident,
            digest=digest,
            parts=vf_parts,
            root_dev_ino=root_dev_ino,
        )
        if not vf_consistent:
            if failed_explicit_value_files is not None and norm_vf is not None:
                failed_explicit_value_files.add(norm_vf)
            msg = _safe_utf8_diag(
                f"explicit value_file {label!r} changed while verification was in progress"
            )
            contradictions.append(
                _issue("contradiction", "source_changed_during_verification", label, msg, value_file=label, source_path=label)
            )
            bindings.append({
                "path": label,
                "discovery": "explicit",
                "status": "contradiction",
                "checked_entries": 0,
                "findings": [{"code": "source_changed_during_verification", "severity": "error", "message": msg}],
            })
            continue

        if err_kind is not None or entries is None:
            if failed_explicit_value_files is not None and norm_vf is not None:
                failed_explicit_value_files.add(norm_vf)
            if err_kind == "unsafe":
                code = "value_file_unsafe_path"
            elif err_kind == "missing":
                code = "value_file_missing"
            elif err_kind == "invalid":
                code = "value_file_invalid"
            else:
                code = "value_file_unreadable"
            msg = _safe_utf8_diag(
                f"explicit value_file {label!r} is {err_kind or 'unreadable'} ({err_detail})"
            )
            contradictions.append(_issue("contradiction", code, label, msg, value_file=label))
            bindings.append({
                "path": label,
                "discovery": "explicit",
                "status": "contradiction",
                "checked_entries": 0,
                "findings": [{"code": code, "severity": "error", "message": msg}],
            })
            continue

        findings = crv.check_numbers(
            entries, repo_root, explain=False, snapshot_registry=snapshot_registry
        )
        if checked_entries_by_file is not None and norm_vf is not None:
            checked_entries_by_file.setdefault(norm_vf, set()).update(range(len(entries)))
        c_list, u_list = _map_crv_findings(findings, value_file_label=label)
        contradictions.extend(c_list)
        unverified.extend(u_list)
        b_status = "contradiction" if c_list else ("unverified" if u_list else "verified")
        bindings.append({
            "path": label,
            "discovery": "explicit",
            "status": b_status,
            "checked_entries": len(entries),
            "findings": findings,
        })

    # Auto-discover standard value files only when the claim has tables to match against.
    max_recovery_source_slots_total = 64
    if claim_tables_norm:
        root_orig = crv._root_for_traversal(repo_root)
        path_keys, dev_ino_keys = _build_table_match_keys(
            claim_tables_norm,
            repo_root,
            root_real,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        for cand in _discover_value_file_candidates(claim, ledger, path_keys):
            if cand in seen_explicit:
                continue
            entries, digest, err_kind, err_detail, strict_probe, vf_ident, vf_parts, vf_pstate = (
                _load_value_file_cached(cand, repo_root, value_file_cache)
            )
            if err_kind in ("missing", "unsafe"):
                # Bind the exact pre-return on-disk probe state (absent, symlink,
                # FIFO, dir, or linked ancestor) for every lexically valid candidate
                # path so a mid-verdict swap to a contradictory fragment is caught.
                if snapshot_registry is not None and vf_parts is not None and vf_pstate is not None:
                    if not snapshot_registry.record_probe(
                        rel_key=cand,
                        parts=vf_parts,
                        state=vf_pstate,
                        root_dev_ino=root_dev_ino,
                    ):
                        msg = _safe_utf8_diag(
                            f"auto-discovered value file {cand} changed while verification was in progress"
                        )
                        contradictions.append(
                            _issue("contradiction", "source_changed_during_verification", cand, msg, value_file=cand, source_path=cand)
                        )
                continue

            # Bind EVERY candidate's snapshot or probe state (including negative
            # matches, strict-rejected files, unreadable files, and interrupted
            # reads) into the claim's SnapshotRegistry before deciding whether it
            # matches, so mid-verdict replacements can never escape detection.
            if vf_ident is not None and digest is not None:
                vf_consistent = _record_value_file_snapshot(
                    snapshot_registry,
                    rel_key=cand,
                    ident=vf_ident,
                    digest=digest,
                    parts=vf_parts,
                    root_dev_ino=root_dev_ino,
                )
            elif snapshot_registry is not None and vf_parts is not None and vf_pstate is not None:
                vf_consistent = snapshot_registry.record_probe(
                    rel_key=cand,
                    parts=vf_parts,
                    state=vf_pstate,
                    root_dev_ino=root_dev_ino,
                )
            else:
                vf_consistent = True
            if not vf_consistent:
                msg = _safe_utf8_diag(
                    f"auto-discovered value file {cand} changed while verification was in progress"
                )
                contradictions.append(
                    _issue("contradiction", "source_changed_during_verification", cand, msg, value_file=cand, source_path=cand)
                )
                bindings.append({
                    "path": cand,
                    "discovery": "auto",
                    "status": "contradiction",
                    "checked_entries": 0,
                    "findings": [{"code": "source_changed_during_verification", "severity": "error", "message": msg}],
                })
                continue

            if err_kind is not None or entries is None:
                if strict_probe:
                    matched_any_probed = False
                    matched_probed: list[dict[str, Any]] = []
                    used_slots = 0
                    for variants, raw_paths in strict_probe:
                        if any(
                            _source_path_matches_tables(
                                sp,
                                path_keys,
                                dev_ino_keys,
                                repo_root,
                                root_real,
                                source_probe_cache,
                                snapshot_registry=snapshot_registry,
                                root_dev_ino=root_dev_ino,
                            )
                            for sp in raw_paths
                        ):
                            matched_any_probed = True
                            for variant in variants:
                                v_sources = variant.get("sources")
                                slot_cost = len(v_sources) if isinstance(v_sources, list) and v_sources else 1
                                if used_slots + slot_cost > max_recovery_source_slots_total:
                                    break
                                matched_probed.append(variant)
                                used_slots += slot_cost
                    if matched_any_probed:
                        if digest is not None:
                            value_file_hashes[cand] = digest
                        strict_msg = _safe_utf8_diag(
                            f"auto-discovered value file {cand} failed strict JSON validation "
                            f"({err_detail})"
                        )
                        contradictions.append(
                            _issue(
                                "contradiction",
                                "value_file_invalid",
                                cand,
                                strict_msg,
                                value_file=cand,
                            )
                        )
                        findings = crv.check_numbers(
                            matched_probed, repo_root, explain=False, snapshot_registry=snapshot_registry
                        )
                        c_list, u_list = _map_crv_findings(findings, value_file_label=cand)
                        contradictions.extend(c_list)
                        unverified.extend(u_list)
                        bindings.append({
                            "path": cand,
                            "discovery": "auto",
                            "status": "contradiction",
                            "checked_entries": len(matched_probed),
                            "findings": [
                                {"code": "value_file_invalid", "severity": "error", "message": strict_msg},
                                *findings,
                            ],
                        })
                        continue
                msg = _safe_utf8_diag(
                    f"auto-discovered value file {cand} could not be parsed ({err_detail})"
                )
                unverified.append(
                    _issue("unverified", "value_file_malformed", cand, msg, value_file=cand)
                )
                bindings.append({
                    "path": cand,
                    "discovery": "auto",
                    "status": "unverified",
                    "checked_entries": 0,
                    "findings": [
                        {"code": "value_file_malformed", "severity": "warning", "message": msg}
                    ],
                })
                continue

            matched_pairs = [
                (idx, e)
                for idx, e in enumerate(entries)
                if _entry_matches_tables(
                    e,
                    path_keys,
                    dev_ino_keys,
                    repo_root,
                    root_real,
                    source_probe_cache,
                    snapshot_registry=snapshot_registry,
                    root_dev_ino=root_dev_ino,
                )
            ]
            if not matched_pairs:
                continue
            matched = [e for _, e in matched_pairs]
            if digest is not None:
                value_file_hashes[cand] = digest
            findings = crv.check_numbers(
                matched, repo_root, explain=False, snapshot_registry=snapshot_registry
            )
            if checked_entries_by_file is not None:
                checked_entries_by_file.setdefault(cand, set()).update(
                    idx for idx, _ in matched_pairs
                )
            c_list, u_list = _map_crv_findings(findings, value_file_label=cand)
            contradictions.extend(c_list)
            unverified.extend(u_list)
            b_status = "contradiction" if c_list else ("unverified" if u_list else "verified")
            bindings.append({
                "path": cand,
                "discovery": "auto",
                "status": b_status,
                "checked_entries": len(matched),
                "findings": findings,
            })

    return bindings, dict(sorted(value_file_hashes.items())), contradictions, unverified


def _map_md_findings(
    findings: list[dict[str, Any]],
    *,
    report_label: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map ``check_md_report`` findings to ``(contradictions, unverified)``."""
    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for f in findings:
        raw_code = str(f.get("code") or "unknown")
        sev = str(f.get("severity") or "error")
        if sev == "info":
            continue
        suffix = raw_code[3:] if raw_code.startswith("md-") else raw_code
        code = "md_report_" + suffix.replace("-", "_")
        f_target = f.get("target")
        f_line = f.get("line")
        if f_target:
            target = _safe_utf8_diag(f"{report_label}#{f_target}")
        elif f_line is not None:
            target = _safe_utf8_diag(f"{report_label}:L{f_line}")
        else:
            target = _safe_utf8_diag(report_label)
        msg = _safe_utf8_diag(f.get("message") or raw_code)
        extra: dict[str, Any] = {
            "report": report_label,
            "md_code": raw_code,
        }
        if f_line is not None:
            extra["line"] = f_line
        if f_target is not None:
            extra["marker_target"] = f_target
        if f.get("kind") is not None:
            extra["marker_kind"] = f["kind"]
        if f.get("path") is not None:
            extra["source_path"] = f["path"]
        if sev == "error":
            contradictions.append(_issue("contradiction", code, target, msg, **extra))
        else:
            unverified.append(_issue("unverified", code, target, msg, **extra))
    return contradictions, unverified


def _verify_markdown_bindings(
    claim: Any,
    ledger: Any,
    *,
    explicit_value_files: list[str],
    verified_value_files: set[str],
    checked_value_entries_by_file: dict[str, set[int]],
    failed_explicit_value_files: set[str],
    repo_root: Path,
    snapshot_registry: Any | None = None,
    root_dev_ino: tuple[int, int] | None = None,
    md_params_cache: dict[str, tuple[Any, str | None, str | None]] | None = None,
    crv_findings_by_file: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify inline ``<!-- val:/spec:/param: -->`` markers in a claim's anchored Markdown report.

    Completely silent no-op when the report is absent, non-Markdown, or contains
    no Markdown value/spec/param markers (preserving backward compatibility).
    """
    raw_report = getattr(claim, "report", None)
    if not isinstance(raw_report, str) or not raw_report.strip():
        return [], {}, [], []
    if Path(raw_report.strip()).suffix.lower() not in (".md", ".markdown"):
        return [], {}, [], []
    norm_report = _normalize_repo_rel_posix(raw_report)
    if not norm_report:
        return [], {}, [], []

    report_text, rep_sha, _rep_ident, _rep_parts, err_kind, err_detail = cmr.read_contained_utf8(
        norm_report,
        repo_root,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    if err_kind == "missing":
        return [], {}, [], []
    if err_kind == "changed":
        msg = _safe_utf8_diag(
            f"Markdown report {norm_report!r} changed while verification was in progress"
        )
        return (
            [
                {
                    "path": norm_report,
                    "status": "contradiction",
                    "checked_spans": 0,
                    "findings": [{"code": "source_changed_during_verification", "severity": "error", "message": msg}],
                }
            ],
            {},
            [
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    norm_report,
                    msg,
                    report=norm_report,
                    source_path=norm_report,
                )
            ],
            [],
        )
    if err_kind is not None or report_text is None:
        msg = _safe_utf8_diag(
            f"Markdown report {norm_report!r} could not be read ({err_detail or err_kind})"
        )
        return (
            [
                {
                    "path": norm_report,
                    "status": "unverified",
                    "checked_spans": 0,
                    "findings": [{"code": "md-report-unreadable", "severity": "warning", "message": msg}],
                }
            ],
            {},
            [],
            [_issue("unverified", "md_report_unreadable", norm_report, msg, report=norm_report)],
        )

    # Lazy import avoids claim_model <-> claim_provenance_verifier <-> claim_prose_anchors cycle.
    import claim_prose_anchors as cpa  # noqa: PLC0415
    from claim_model import ClaimLedgerError  # noqa: PLC0415

    try:
        sec_text, anchor_method, start_line_1based, has_any_claim_anchor = (
            cpa.extract_claim_section_from_text(report_text, claim)
        )
    except ClaimLedgerError as exc:
        # Preserve backward compatibility for plain unmarked Markdown reports that happen to
        # end in an unclosed code fence, while failing closed if any binding marker might be concealed.
        if not cmr.has_raw_marker_hint(report_text):
            return [], {}, [], []
        msg = _safe_utf8_diag(f"{norm_report}: {exc}")
        b_unc: dict[str, Any] = {
            "path": norm_report,
            "status": "contradiction",
            "checked_spans": 0,
            "findings": [{"code": "md-unclosed-fence", "severity": "error", "message": msg}],
        }
        if rep_sha:
            b_unc["report_sha256"] = f"sha256:{rep_sha}"
        return (
            [b_unc],
            {},
            [_issue("contradiction", "md_report_unclosed_fence", norm_report, msg, report=norm_report)],
            [],
        )

    if sec_text is not None:
        target_text = sec_text
        line_offset = (start_line_1based - 1) if start_line_1based is not None else 0
        resolved_anchor_label = anchor_method or "anchor"
    elif isinstance(anchor_method, str) and anchor_method.startswith("ambiguous_"):
        # Never silently disable Markdown binding verification when an ambiguous claim anchor
        # prevents section slicing on a report that actually contains live binding markers.
        if not cmr.has_markdown_markers(report_text):
            return [], {}, [], []
        msg = _safe_utf8_diag(
            f"{norm_report}: cannot scope Markdown value/spec/param markers for claim "
            f"{getattr(claim, 'id', '?')!r} because anchor resolution returned {anchor_method!r}"
        )
        b_rec: dict[str, Any] = {
            "path": norm_report,
            "anchor_method": anchor_method,
            "status": "unverified",
            "checked_spans": 0,
            "findings": [{"code": "md-ambiguous-anchor", "severity": "warning", "message": msg}],
        }
        if rep_sha:
            b_rec["report_sha256"] = f"sha256:{rep_sha}"
        return (
            [b_rec],
            {},
            [],
            [_issue("unverified", "md_report_ambiguous_anchor", norm_report, msg, report=norm_report)],
        )
    elif not has_any_claim_anchor:
        # Report uses no `<!-- claim:... -->` anchors at all (including reports with `## Methods` /
        # `## Results` headings and no `## Conclusions` container): verify all markers in the file.
        target_text = report_text
        line_offset = 0
        resolved_anchor_label = "full_report"
    else:
        return [], {}, [], []

    spans, struct_findings = cmr.scan_markdown_spans(target_text, line_offset=line_offset)
    if not spans and not struct_findings:
        return [], {}, [], []

    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    extra_hashes: dict[str, str] = {}
    report_sha256 = f"sha256:{rep_sha}" if rep_sha else None

    needs_values = any(s.kind in ("val", "spec") for s in spans)
    needs_params = any(s.kind == "param" for s in spans)
    value_docs: list[tuple[str, dict[str, Any]]] = []
    raw_entries_by_file: dict[str, list[Any]] = {}
    discovery_md_findings: list[dict[str, Any]] = []
    if needs_values:
        cand_vfiles, unsafe_v = _collect_markdown_value_file_candidates(
            claim,
            ledger,
            norm_report,
            repo_root,
            explicit_value_files=explicit_value_files,
            verified_value_files=verified_value_files,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        discovery_md_findings.extend(unsafe_v)

        for vrel in cand_vfiles:
            if vrel in failed_explicit_value_files:
                # Already surfaced by `_verify_value_bindings`; avoid emitting duplicate contradictions.
                continue
            vtext, vsha, _vident, _vparts, verr_kind, verr_detail = cmr.read_contained_utf8(
                vrel,
                repo_root,
                snapshot_registry=snapshot_registry,
                root_dev_ino=root_dev_ino,
            )
            if verr_kind == "missing":
                continue
            if verr_kind == "changed":
                msg = _safe_utf8_diag(
                    f"value file {vrel!r} referenced by Markdown report {norm_report!r} changed during verification"
                )
                contradictions.append(
                    _issue("contradiction", "source_changed_during_verification", vrel, msg, value_file=vrel, source_path=vrel)
                )
                continue
            if verr_kind is not None or vtext is None:
                msg = _safe_utf8_diag(
                    f"value file {vrel!r} for Markdown report {norm_report!r} is unreadable ({verr_detail or verr_kind})"
                )
                unverified.append(_issue("unverified", "value_file_malformed", vrel, msg, value_file=vrel))
                continue
            if vsha:
                extra_hashes[vrel] = f"sha256:{vsha}"
            try:
                vdoc = crv.load_json_strict_keys(vtext)
                if not isinstance(vdoc, dict):
                    raise ValueError("root must be a JSON object")
                ventries = crv.number_entries(vdoc)
            except ValueError as exc:
                msg = _safe_utf8_diag(
                    f"value file {vrel!r} for Markdown report {norm_report!r} failed strict JSON validation ({exc})"
                )
                contradictions.append(_issue("contradiction", "value_file_invalid", vrel, msg, value_file=vrel))
                continue
            value_docs.append((vrel, vdoc))
            raw_entries_by_file[vrel] = ventries

    value_index, idx_errors = cmr.build_value_index(value_docs)
    default_params, unsafe_p = cmr.discover_default_params_files_checked(
        norm_report,
        repo_root,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    if needs_params:
        discovery_md_findings.extend(unsafe_p)

    md_findings, _edits, md_summary = cmr.check_markdown_text(
        target_text,
        value_index=value_index,
        repo_root=repo_root,
        default_params_paths=default_params,
        params_cache=md_params_cache,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
        line_offset=line_offset,
        report_label=norm_report,
    )
    for pf, psha in (md_summary.get("referenced_param_hashes") or {}).items():
        extra_hashes.setdefault(pf, psha)
    all_md_findings = discovery_md_findings + idx_errors + md_findings
    c_md, u_md = _map_md_findings(all_md_findings, report_label=norm_report)
    contradictions.extend(c_md)
    unverified.extend(u_md)

    # Verify backing sources for EVERY agreeing (file, entry_index) referenced by Markdown
    # markers that was not already checked by `_verify_value_bindings`, so agreeing values
    # across fragments can never conceal a stale source.
    raw_ref_entries = md_summary.get("referenced_value_entries") or []
    to_check_by_file: dict[str, list[Any]] = {}
    seen_entry_pairs: set[tuple[str, int]] = set()
    for pair in raw_ref_entries:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        vrel, entry_idx = str(pair[0]), int(pair[1])
        if (vrel, entry_idx) in seen_entry_pairs:
            continue
        seen_entry_pairs.add((vrel, entry_idx))
        if entry_idx in checked_value_entries_by_file.get(vrel, set()):
            continue
        entries = raw_entries_by_file.get(vrel, [])
        if 0 <= entry_idx < len(entries):
            checked_value_entries_by_file.setdefault(vrel, set()).add(entry_idx)
            to_check_by_file.setdefault(vrel, []).append(entries[entry_idx])
    for vrel, to_check in to_check_by_file.items():
        src_findings = crv.check_numbers(
            to_check, repo_root, explain=False, snapshot_registry=snapshot_registry
        )
        if crv_findings_by_file is not None:
            crv_findings_by_file.setdefault(vrel, []).extend(src_findings)
        c_src, u_src = _map_crv_findings(src_findings, value_file_label=vrel)
        contradictions.extend(c_src)
        unverified.extend(u_src)

    b_status = "contradiction" if contradictions else ("unverified" if unverified else "verified")
    binding_rec: dict[str, Any] = {
        "path": norm_report,
        "anchor_method": resolved_anchor_label,
        "status": b_status,
        "checked_spans": md_summary["checked_spans"],
        "referenced_value_files": md_summary["referenced_value_files"],
        "referenced_param_files": md_summary["referenced_param_files"],
        "findings": all_md_findings,
    }
    if report_sha256 is not None:
        binding_rec["report_sha256"] = report_sha256
    return [binding_rec], extra_hashes, contradictions, unverified


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _format_issue_reason(item: dict[str, Any]) -> str:
    prefix = (
        "provenance_contradiction"
        if item.get("verdict") == "contradiction"
        else "provenance_unverified"
    )
    return f"{prefix}:{item['code']}:{item['target']} ({item['message']})"


def verify_ledger_provenance(
    ledger: Any,
    repo_root: Path,
    *,
    order: list[str] | None = None,
    default_mode: str = "advisory",
    override_mode: str | None = None,
    claim_modes: dict[str, str] | None = None,
    value_files_by_claim: dict[str, list[str]] | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Mechanically verify table provenance and report-value bindings for ``ledger``.

    100% read-only: builds an in-memory lineage index safely without reading or writing
    ``.mycelium/lineage/`` cache files or ``.mycelium/io/hash-cache.marshal``.
    """
    if default_mode not in PROVENANCE_MODES:
        raise ValueError(
            f"Invalid default_mode {default_mode!r}; expected one of {PROVENANCE_MODES}"
        )
    if override_mode is not None and override_mode not in PROVENANCE_MODES:
        raise ValueError(
            f"Invalid override_mode {override_mode!r}; expected one of {PROVENANCE_MODES}"
        )
    if claim_modes:
        for cid, mode in claim_modes.items():
            if mode not in PROVENANCE_MODES:
                raise ValueError(
                    f"Invalid provenance mode {mode!r} for claim {cid!r}; "
                    f"expected one of {PROVENANCE_MODES}"
                )

    root = crv._root_for_traversal(repo_root)
    root_real = os.path.realpath(root)
    cmap = _claim_map(ledger)
    if order is None:
        eval_order = _topological_order(ledger)
    else:
        eval_order = list(order)
        for cid in eval_order:
            if cid not in cmap:
                raise ValueError(f"Unknown claim id in order: {cid!r}")

    index: Any = None
    manifest_meta: dict[str, dict[str, Any]] = {}
    call_meta = _CallMetadataIndex()
    declared_steps_meta: dict[str, dict[str, Any]] = {}
    has_manifest_gap = False
    has_declared_gap = False
    try:
        snapshot = _build_safe_index_readonly(root, state_dir=state_dir)
        index = snapshot.index
        manifest_meta = snapshot.manifest_meta
        call_meta = snapshot.call_meta
        declared_steps_meta = snapshot.declared_steps_meta
        has_manifest_gap = snapshot.has_manifest_gap
        has_declared_gap = snapshot.has_declared_gap
        coverage: dict[str, Any] = li._coverage(index)
    except Exception as exc:  # noqa: BLE001
        index = None
        coverage = {"error": f"{type(exc).__name__}: {exc}"}

    workflow_cfg = claim_declared_dag.load_workflow_config(root)
    declared_graph = claim_declared_dag.build_declared_step_graph(
        declared_steps_meta, root
    )

    hash_cache = _FileHashCache()
    yaml_cache: dict[str, tuple[Any, str | None]] = {}
    value_file_cache: dict[str, tuple[Any, ...]] = {}

    claims_out: dict[str, dict[str, Any]] = {}
    status_counts = {
        "verified": 0,
        "unverified": 0,
        "contradiction": 0,
        "not_applicable": 0,
    }
    total_contradictions = 0
    total_unverified = 0

    for cid in eval_order:
        claim = cmap[cid]
        if override_mode is not None:
            eff_mode = override_mode
        elif claim_modes is not None and cid in claim_modes:
            eff_mode = claim_modes[cid]
        else:
            raw_claim_mode = getattr(claim, "provenance_mode", None)
            if isinstance(raw_claim_mode, str) and raw_claim_mode.strip():
                eff_mode = raw_claim_mode.strip()
                if eff_mode not in PROVENANCE_MODES:
                    raise ValueError(
                        f"Invalid provenance_mode {eff_mode!r} on claim {cid!r}; "
                        f"expected one of {PROVENANCE_MODES}"
                    )
            else:
                eff_mode = default_mode

        if value_files_by_claim is not None and cid in value_files_by_claim:
            explicit_vfs = list(value_files_by_claim[cid] or ())
        else:
            raw_vf = getattr(claim, "value_files", None)
            explicit_vfs = list(raw_vf) if isinstance(raw_vf, (list, tuple)) else []

        raw_tables = list(getattr(claim, "tables", ()) or ())
        raw_report = getattr(claim, "report", None)
        has_md_report = isinstance(raw_report, str) and Path(raw_report.strip()).suffix.lower() in (
            ".md",
            ".markdown",
        )
        has_access_checks = bool(getattr(claim, "access_checks", ()))
        has_metadata_scope = has_md_report or bool(getattr(claim, "data_assets", ()))
        if (
            not raw_tables
            and not explicit_vfs
            and not has_md_report
            and not has_access_checks
            and not has_metadata_scope
        ):
            claims_out[cid] = {
                "claim_id": cid,
                "mode": eff_mode,
                "status": "not_applicable",
                "tables": [],
                "value_bindings": [],
                "markdown_bindings": [],
                "access_bindings": [],
                "metadata_bindings": [],
                "value_file_hashes": {},
                "contradictions": [],
                "unverified": [],
                "blocking_reasons": [],
                "advisory_warnings": [],
            }
            status_counts["not_applicable"] += 1
            continue

        allowed_scripts = _transitive_allowed_scripts(claim, cmap)
        if root_real:
            allowed_scripts = {
                p
                for s in allowed_scripts
                for p in (s, _canonical_repo_rel(s, root_real))
                if p
            }
        claim_snapshot_registry = crv.SnapshotRegistry()
        hash_cache._snapshot_registry = claim_snapshot_registry
        claim_chain_cache: dict[str, Any] = {}
        source_probe_cache: dict[str, tuple[str | None, tuple[int, int] | None]] = {}
        try:
            _rst = os.stat(root)
            claim_root_dev_ino: tuple[int, int] | None = (_rst.st_dev, _rst.st_ino)
        except OSError:
            claim_root_dev_ino = None
        table_records: list[dict[str, Any]] = []
        contradictions: list[dict[str, Any]] = []
        unverified: list[dict[str, Any]] = []
        seen_tables: set[str] = set()
        claim_tables_norm: set[str] = set()

        for raw_t in raw_tables:
            norm_t = _normalize_repo_rel_posix(raw_t)
            if norm_t:
                if norm_t in seen_tables:
                    continue
                seen_tables.add(norm_t)
                claim_tables_norm.add(norm_t)
                if root_real:
                    canon_t = _canonical_repo_rel(norm_t, root_real)
                    if canon_t:
                        claim_tables_norm.add(canon_t)
            t_rec, t_contra, t_unv = _verify_table(
                raw_t,
                allowed_scripts=allowed_scripts,
                repo_root=root,
                index=index,
                manifest_meta=manifest_meta,
                call_meta=call_meta,
                has_manifest_gap=has_manifest_gap,
                declared_steps_meta=declared_steps_meta,
                hash_cache=hash_cache,
                yaml_cache=yaml_cache,
                declared_graph=declared_graph,
                workflow_cfg=workflow_cfg,
                has_declared_gap=has_declared_gap,
                chain_cache=claim_chain_cache,
            )
            table_records.append(t_rec)
            contradictions.extend(t_contra)
            unverified.extend(t_unv)

        checked_idxs_by_file: dict[str, set[int]] = {}
        failed_explicit_vfs: set[str] = set()
        value_bindings, value_file_hashes, v_contra, v_unv = _verify_value_bindings(
            claim,
            ledger,
            claim_tables_norm=claim_tables_norm,
            explicit_value_files=explicit_vfs,
            repo_root=root,
            root_real=root_real,
            value_file_cache=value_file_cache,
            source_probe_cache=source_probe_cache,
            snapshot_registry=claim_snapshot_registry,
            root_dev_ino=claim_root_dev_ino,
            checked_entries_by_file=checked_idxs_by_file,
            failed_explicit_value_files=failed_explicit_vfs,
        )
        contradictions.extend(v_contra)
        unverified.extend(v_unv)

        verified_vfiles = {
            str(b["path"])
            for b in value_bindings
            if isinstance(b, dict) and isinstance(b.get("path"), str)
        }
        verified_vfiles_hashed = {p for p in verified_vfiles if p in value_file_hashes}

        prior_crv_findings_by_file: dict[str, list[dict[str, Any]]] = {}
        for vb in value_bindings:
            if isinstance(vb, dict) and isinstance(vb.get("path"), str):
                vfs = vb.get("findings")
                if isinstance(vfs, list) and vfs:
                    prior_crv_findings_by_file.setdefault(vb["path"], []).extend(vfs)

        md_params_cache: dict[str, tuple[Any, str | None, str | None]] = {}
        markdown_bindings, md_hashes, m_contra, m_unv = _verify_markdown_bindings(
            claim,
            ledger,
            explicit_value_files=explicit_vfs,
            verified_value_files=verified_vfiles,
            checked_value_entries_by_file=checked_idxs_by_file,
            failed_explicit_value_files=failed_explicit_vfs,
            repo_root=root,
            snapshot_registry=claim_snapshot_registry,
            root_dev_ino=claim_root_dev_ino,
            md_params_cache=md_params_cache,
            crv_findings_by_file=prior_crv_findings_by_file,
        )
        for hk, hv in md_hashes.items():
            value_file_hashes.setdefault(hk, hv)
        contradictions.extend(m_contra)
        unverified.extend(m_unv)

        access_bindings, acc_hashes, a_contra, a_unv = cab.verify_access_bindings(
            claim,
            ledger,
            explicit_value_files=explicit_vfs,
            verified_value_files=verified_vfiles_hashed,
            checked_value_entries_by_file=checked_idxs_by_file,
            failed_explicit_value_files=failed_explicit_vfs,
            repo_root=root,
            discover_value_file_candidates_fn=_discover_value_file_candidates,
            map_crv_findings_fn=_map_crv_findings,
            prior_crv_findings_by_file=prior_crv_findings_by_file,
            snapshot_registry=claim_snapshot_registry,
            root_dev_ino=claim_root_dev_ino,
        )
        for hk, hv in acc_hashes.items():
            value_file_hashes.setdefault(hk, hv)
        contradictions.extend(a_contra)
        unverified.extend(a_unv)

        metadata_bindings, meta_hashes, meta_contra, meta_unv = dsc.verify_metadata_bindings(
            claim,
            ledger,
            repo_root=root,
            snapshot_registry=claim_snapshot_registry,
            root_dev_ino=claim_root_dev_ino,
        )
        for hk, hv in meta_hashes.items():
            value_file_hashes.setdefault(hk, hv)
        contradictions.extend(meta_contra)
        unverified.extend(meta_unv)

        # Final cross-binding consistency re-check across all source files touched
        # during this claim's table verification, value bindings, Markdown checks,
        # access checks, and dataset-metadata checks.
        for changed_rel in claim_snapshot_registry.changed_observed_paths(root):
            already_flagged = any(
                c.get("source_path") == changed_rel or c.get("target") == changed_rel
                for c in contradictions
            )
            if not already_flagged:
                contradictions.append(
                    _issue(
                        "contradiction",
                        "source_changed_during_verification",
                        changed_rel,
                        f"source {changed_rel} changed while verification was in progress",
                        source_path=changed_rel,
                    )
                )

        # If a claim had no tables, no explicit value_files, no Markdown markers,
        # no access_checks, and no active dataset metadata sources, treat as `not_applicable`.
        if (
            not raw_tables
            and not explicit_vfs
            and not markdown_bindings
            and not access_bindings
            and not metadata_bindings
            and not contradictions
            and not unverified
        ):
            claims_out[cid] = {
                "claim_id": cid,
                "mode": eff_mode,
                "status": "not_applicable",
                "tables": [],
                "value_bindings": [],
                "markdown_bindings": [],
                "access_bindings": [],
                "metadata_bindings": [],
                "value_file_hashes": {},
                "contradictions": [],
                "unverified": [],
                "blocking_reasons": [],
                "advisory_warnings": [],
            }
            status_counts["not_applicable"] += 1
            continue

        if contradictions:
            status = "contradiction"
        elif unverified:
            status = "unverified"
        else:
            status = "verified"

        contra_reasons = [_format_issue_reason(item) for item in contradictions]
        unv_reasons = [_format_issue_reason(item) for item in unverified]

        if eff_mode == "advisory":
            blocking_reasons: list[str] = []
            advisory_warnings = contra_reasons + unv_reasons
        elif eff_mode == "no-contradictions":
            blocking_reasons = contra_reasons
            advisory_warnings = unv_reasons
        else:  # strict
            blocking_reasons = contra_reasons + unv_reasons
            advisory_warnings = []

        claims_out[cid] = {
            "claim_id": cid,
            "mode": eff_mode,
            "status": status,
            "tables": table_records,
            "value_bindings": value_bindings,
            "markdown_bindings": markdown_bindings,
            "access_bindings": access_bindings,
            "metadata_bindings": metadata_bindings,
            "value_file_hashes": dict(sorted(value_file_hashes.items())),
            "contradictions": contradictions,
            "unverified": unverified,
            "blocking_reasons": blocking_reasons,
            "advisory_warnings": advisory_warnings,
        }
        status_counts[status] += 1
        total_contradictions += len(contradictions)
        total_unverified += len(unverified)

    effective_default_mode = override_mode if override_mode is not None else default_mode
    return {
        "default_mode": effective_default_mode,
        "workflow": workflow_cfg.to_dict(),
        "coverage": coverage,
        "claims": claims_out,
        "summary": {
            "verified": status_counts["verified"],
            "unverified": status_counts["unverified"],
            "contradiction": status_counts["contradiction"],
            "not_applicable": status_counts["not_applicable"],
            "total_contradictions": total_contradictions,
            "total_unverified": total_unverified,
        },
    }


def format_provenance_report(result: dict[str, Any]) -> str:
    """Render a concise human-readable CLI summary of a provenance verification result."""
    default_mode = result.get("default_mode", "advisory")
    summary = result.get("summary") or {}
    claims = result.get("claims") or {}
    coverage = result.get("coverage") or {}

    lines: list[str] = [
        (
            f"Provenance verification (mode: {default_mode}): "
            f"{summary.get('verified', 0)} verified, "
            f"{summary.get('unverified', 0)} unverified, "
            f"{summary.get('contradiction', 0)} contradiction, "
            f"{summary.get('not_applicable', 0)} n/a"
        )
    ]

    ordered_claims = sorted(
        claims.values(),
        key=lambda c: _STATUS_DISPLAY_ORDER.get(str(c.get("status")), 99),
    )
    for c in ordered_claims:
        cid = c.get("claim_id", "?")
        status = str(c.get("status", "unverified"))
        tag = _STATUS_TAG.get(status, status)
        mode = c.get("mode", default_mode)
        contras = c.get("contradictions") or []
        unvs = c.get("unverified") or []
        blockers = c.get("blocking_reasons") or []
        tables = c.get("tables") or []
        vbinds = c.get("value_bindings") or []
        mbinds = c.get("markdown_bindings") or []
        abinds = c.get("access_bindings") or []
        metabinds = c.get("metadata_bindings") or []

        if status == "not_applicable":
            lines.append(f"  [{tag}] {cid} (mode: {mode}) — no declared tables or value files")
            continue
        if status == "verified":
            md_note = f", {len(mbinds)} markdown binding(s) checked" if mbinds else ""
            acc_note = f", {len(abinds)} access check(s) verified" if abinds else ""
            meta_note = f", {len(metabinds)} metadata binding(s) checked" if metabinds else ""
            lines.append(
                f"  [{tag}] {cid} (mode: {mode}) — "
                f"{len(tables)} table(s) verified, {len(vbinds)} value binding(s) checked"
                f"{md_note}{acc_note}{meta_note}"
            )
            continue

        lines.append(
            f"  [{tag}] {cid} (mode: {mode}) — "
            f"{len(contras)} contradiction(s), {len(unvs)} unverified, {len(blockers)} blocking"
        )
        for item in contras:
            lines.append(
                _safe_utf8_diag(
                    f"    CONTRADICTION [{item.get('code', '?')}] {item.get('target', '?')}: "
                    f"{item.get('message', '')}"
                )
            )
        for item in unvs:
            lines.append(
                _safe_utf8_diag(
                    f"    UNVERIFIED [{item.get('code', '?')}] {item.get('target', '?')}: "
                    f"{item.get('message', '')}"
                )
            )

    workflow = result.get("workflow")
    if isinstance(workflow, dict):
        if workflow.get("error"):
            lines.append(
                f"Workflow: INVALID ({workflow.get('path', '.living/workflow.json')}: {workflow['error']})"
            )
        elif workflow.get("expects_declared_steps"):
            lines.append(
                f"Workflow: {workflow.get('tool')} ({workflow.get('path', '.living/workflow.json')})"
            )

    if "error" in coverage:
        lines.append(f"Coverage: unavailable ({coverage['error']})")
    else:
        gaps = coverage.get("gaps") or {}
        gap_text = (
            ", ".join(f"{k}={v}" for k, v in sorted(gaps.items()))
            if isinstance(gaps, dict) and gaps
            else "none"
        )
        lines.append(
            "Coverage: "
            f"manifests={coverage.get('manifests', 0)}, "
            f"stores={coverage.get('stores', 0)}, "
            f"declared_records={coverage.get('declared_records', 0)}, "
            f"observed_calls={coverage.get('observed_calls', 0)}, "
            f"writes={coverage.get('writes', 0)}, "
            f"gaps={gap_text}"
        )
    return _safe_utf8_diag("\n".join(lines))
