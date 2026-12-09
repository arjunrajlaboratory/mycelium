#!/usr/bin/env python3
"""Read-only mechanical provenance and report-value verifier for Mycelium claim ledgers.

Verifies claim table provenance and registered report values directly on top of
Mycelium's existing ``lineage_index.py``, ``.living/log/data-lineage/*.json``,
``.living/log/declared-steps/``, and ``check_report_values.py``.

Design invariant (three strictly separated verdicts):
  - ``verified``: positive mechanical proof exists (sole isolated observed write
    by a declared transitive script whose recorded ``script_sha256`` matches
    disk, OR a Snakemake/DVC ``declared-tool-verified`` output matching disk
    with clean inputs/params and not superseded; AND all linked report values
    pass ``check_report_values``).
  - ``unverified``: record is incomplete or lossy (no observation store,
    no recorded write, coverage gaps, overlapping/background calls,
    inferred-only write, unattributed Bash write such as an inline shell
    variable, legacy/sanitized ``script_sha256``, ``declared-at-export`` not
    tool-verified, or ``unchecked-value`` warning). Incomplete evidence is
    NEVER classified as a ``contradiction``.
  - ``contradiction``: positive mechanical proof of staleness, tampering, or
    mismatch (missing/unsafe/unreadable table, ``changed-outside-record`` under
    a complete record, sole isolated write from an undeclared script or a
    drifted ``script_sha256`` or a direct file-edit tool, drifted declared
    workflow output/input, ``check_report_values`` error finding, or
    missing/unsafe/invalid explicit ``value_file``).

Pure Python 3.10+ stdlib only; 100% read-only (never creates or updates
``.mycelium/`` cache files).
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import stat
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import check_report_values as crv  # noqa: E402
import io_observer  # noqa: E402
import lineage_index as li  # noqa: E402

PROVENANCE_MODES = ("advisory", "no-contradictions", "strict")

_SHA256_CHARS = frozenset("0123456789abcdef")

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

_DECLARED_INPUT_UNVERIFIED_STATUSES = frozenset({
    "missing",
    "unreadable",
    "linked",
})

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
# Path normalization, containment, and safe read-only file hashing
# ---------------------------------------------------------------------------


def _normalize_repo_rel_posix(raw: Any) -> str | None:
    """Normalize a repo-relative POSIX path, or return None if invalid/escaping."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "\x00" in s or "<v>" in s or "://" in s:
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


def _inspect_contained_regular_file(
    raw_path: Any,
    repo_root: Path,
) -> tuple[Path | None, str | None, str | None]:
    """Validate ``raw_path`` as an existing contained non-symlink regular file.

    Returns ``(resolved_path, error_kind, detail)`` where ``error_kind`` is
    ``None``, ``"unsafe"``, ``"missing"``, or ``"unreadable"``.
    """
    if not isinstance(raw_path, str):
        return None, "unsafe", "path must be a string"
    if "\x00" in raw_path:
        return None, "unsafe", "path contains NUL byte"
    s = raw_path.strip()
    if not s:
        return None, "unsafe", "empty path"
    if "://" in s:
        return None, "unsafe", f"path must be repo-relative, not URL: {raw_path!r}"
    p = Path(s)
    if p.is_absolute() or s.startswith(("/", "\\")):
        return None, "unsafe", f"path must be repo-relative, not absolute: {raw_path!r}"
    if ".." in p.parts:
        return None, "unsafe", f"path must not contain '..': {raw_path!r}"
    root_abs = Path(os.path.abspath(repo_root))
    candidate = Path(os.path.abspath(root_abs / p))
    try:
        rel = candidate.relative_to(root_abs)
    except ValueError:
        return None, "unsafe", f"path escapes repository root: {raw_path!r}"
    if not rel.parts:
        return None, "unsafe", f"path refers to repository root: {raw_path!r}"

    current = root_abs
    for part in rel.parts[:-1]:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None, "missing", f"parent directory missing for {raw_path!r}"
        except OSError as exc:
            return None, "unreadable", f"cannot stat ancestor {current}: {exc}"
        if stat.S_ISLNK(st.st_mode):
            return None, "unsafe", f"path traverses symlink directory ({part}): {raw_path!r}"
        if not stat.S_ISDIR(st.st_mode):
            return None, "unsafe", f"path traverses non-directory ({part}): {raw_path!r}"

    try:
        meta = os.lstat(candidate)
    except FileNotFoundError:
        return None, "missing", f"file does not exist on disk: {raw_path!r}"
    except OSError as exc:
        return None, "unreadable", f"cannot stat {raw_path!r}: {exc}"
    if stat.S_ISLNK(meta.st_mode):
        return None, "unsafe", f"path is a symlink: {raw_path!r}"
    if not stat.S_ISREG(meta.st_mode):
        return None, "unsafe", f"path is not a regular file: {raw_path!r}"
    return candidate, None, None


def _identity_tuple(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class _FileHashCache:
    """Stable read-only SHA-256 cache for regular files (``O_NOFOLLOW`` + identity check)."""

    def __init__(self) -> None:
        self._digests: dict[tuple[str, tuple[int, int, int, int, int]], str] = {}

    def sha256(self, path: Path) -> tuple[str | None, str | None]:
        real = os.path.realpath(path)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None, "missing"
        except OSError as exc:
            return None, f"cannot stat: {exc.strerror or exc}"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None, "not a regular file"
        ident = _identity_tuple(st)
        cached = self._digests.get((real, ident))
        if cached is not None:
            try:
                again = os.lstat(path)
            except OSError:
                again = None
            if again is not None and _identity_tuple(again) == ident:
                return cached, None

        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None, "missing"
        except OSError as exc:
            return None, f"cannot open: {exc.strerror or exc}"
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None, "not a regular file"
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
                return None, "changed while read"
            if (
                _identity_tuple(before) != _identity_tuple(after)
                or _identity_tuple(before) != _identity_tuple(on_path)
            ):
                return None, "changed while read"
            digest = h.hexdigest()
            self._digests[(real, _identity_tuple(before))] = digest
            return digest, None
        except OSError as exc:
            return None, f"cannot read: {exc.strerror or exc}"
        finally:
            os.close(fd)


def _read_regular_utf8_safe(path: Path) -> tuple[str | None, str | None]:
    """Read UTF-8 text from an open regular file descriptor (``O_NOFOLLOW | O_NONBLOCK``)."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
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
        return b"".join(chunks).decode("utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, str(exc)
    finally:
        os.close(fd)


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
# Fail-closed manifest metadata loader (script_sha256 + framed script)
# ---------------------------------------------------------------------------


def _load_manifest_action_metadata(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Scan ``.living/log/data-lineage/*.json`` safely and index action metadata by ``event_id``.

    Returns ``event_id -> {script_rel, script_sha256, script_sha256_sanitized, manifest, conflict}``.
    Symlinks, non-regular files, NUL bytes, and unreadable/malformed manifests are skipped safely.
    Duplicate event IDs with disagreeing metadata are marked ``conflict=True`` and cleared so
    they degrade safely to ``unverified`` rather than falsely verifying or accusing.
    """
    lineage_dir = Path(os.path.abspath(repo_root))
    for part in (".living", "log", "data-lineage"):
        lineage_dir = lineage_dir / part
        try:
            st = os.lstat(lineage_dir)
        except OSError:
            return {}
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return {}

    try:
        entries = sorted(os.scandir(lineage_dir), key=lambda e: e.name)
    except OSError:
        return {}

    meta_by_event: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".json"):
            continue
        if "\x00" in entry.name:
            continue
        entry_path = Path(entry.path)
        try:
            st = os.lstat(entry_path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        raw_text, err = _read_regular_utf8_safe(entry_path)
        if err is not None or raw_text is None:
            continue
        try:
            doc = json.loads(raw_text)
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue

        raw_mroot = doc.get("repo_root")
        manifest_root = (
            raw_mroot if isinstance(raw_mroot, str) and "\x00" not in raw_mroot else None
        )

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
                    ident = f"v1:{entry.name}#{kind}:{idx}"

                raw_rroot = record.get("repo_root")
                own_root = (
                    raw_rroot
                    if isinstance(raw_rroot, str) and "\x00" not in raw_rroot
                    else manifest_root
                )
                raw_script = record.get("script")
                script_rel = _frame_lineage_path(raw_script, None, own_root, repo_root)
                sanitized = record.get("script_sha256_of") == "sanitized"
                script_sha = None if sanitized else _normalize_sha256(record.get("script_sha256"))

                item = {
                    "script_rel": script_rel,
                    "raw_script": raw_script if isinstance(raw_script, str) else None,
                    "script_sha256": script_sha,
                    "script_sha256_sanitized": sanitized,
                    "manifest": entry.name,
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
                    ):
                        existing["conflict"] = True
                        existing["script_sha256"] = None
                        existing["script_rel"] = None
    return meta_by_event


# ---------------------------------------------------------------------------
# Lineage index analysis helpers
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


def _resolve_pending_writes(
    index: Any,
    canonical_path: str,
    writes: list[dict[str, Any]],
    disk_sha256: str,
) -> list[dict[str, Any]]:
    """Resolve pending observed writes whose file identity matches disk and re-derive status."""
    try:
        raw_writes = index.writes_at(canonical_path)
    except Exception:  # noqa: BLE001
        return writes
    if len(raw_writes) != len(writes):
        return writes

    out: list[dict[str, Any]] = []
    for summary, raw in zip(writes, raw_writes):
        if (
            summary.get("sha256") is None
            and summary.get("action") != "deleted"
            and summary.get("evidence") == "observed"
            and raw.get("identity")
            and raw.get("frame") == "repo"
            and raw.get("path") == canonical_path
        ):
            try:
                resolved = summary.get("resolved_sha256")
                if resolved is None:
                    d = index.disk_status(canonical_path, None, identity=raw["identity"])
                    resolved = d.get("resolved_sha256")
                if resolved == disk_sha256:
                    resolved_raw = {**raw, "sha256": disk_sha256}
                    ws = index.write_status(resolved_raw, disk=True)
                    summary = {
                        **summary,
                        "sha256": disk_sha256,
                        "hash_origin": "query-identity-match",
                        **ws,
                    }
            except Exception:  # noqa: BLE001
                pass
        out.append(summary)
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


def _check_declared_step_inputs(
    index: Any,
    step_event_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Inspect declared inputs/params of ``step_event_id`` for drift or unverified status.

    Returns ``(drifted_inputs, unverified_inputs)``.
    """
    drifted: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for read in getattr(index, "reads", ()) or ():
        if read.get("event_id") != step_event_id:
            continue
        if read.get("source") != "declared":
            continue
        status = read.get("hash_status")
        rpath = str(read.get("path") or "")
        if not isinstance(status, str):
            continue
        key = (rpath, status)
        if key in seen:
            continue
        seen.add(key)
        if status in _DECLARED_INPUT_DRIFT_STATUSES:
            drifted.append({"path": rpath, "hash_status": status})
        elif status in _DECLARED_INPUT_UNVERIFIED_STATUSES:
            unverified.append({"path": rpath, "hash_status": status})

    # Also inspect any inputs/params attached directly to index.events[step_event_id] if present.
    ref = (getattr(index, "events", None) or {}).get(step_event_id)
    if isinstance(ref, dict):
        for field in ("inputs", "declared_inputs", "params"):
            items = ref.get(field)
            if not isinstance(items, list):
                continue
            for rec in items:
                if not isinstance(rec, dict):
                    continue
                status = rec.get("hash_status")
                rpath = str(rec.get("path") or "")
                if not isinstance(status, str):
                    continue
                key = (rpath, status)
                if key in seen:
                    continue
                seen.add(key)
                if status in _DECLARED_INPUT_DRIFT_STATUSES:
                    drifted.append({"path": rpath, "hash_status": status})
                elif status in _DECLARED_INPUT_UNVERIFIED_STATUSES:
                    unverified.append({"path": rpath, "hash_status": status})
    return drifted, unverified


def _event_failed(ev: dict[str, Any], write: dict[str, Any]) -> bool:
    if write.get("tool_outcome") == "failure" or ev.get("tool_outcome") == "failure":
        return True
    exit_code = ev.get("bash_exit")
    return isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0


def _evaluate_script_event(
    ev: dict[str, Any],
    *,
    write: dict[str, Any],
    table_rel: str,
    allowed_scripts: set[str],
    repo_root: Path,
    manifest_meta: dict[str, dict[str, Any]],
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

    if script_rel not in allowed_scripts:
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

    script_path, err_kind, err_detail = _inspect_contained_regular_file(script_rel, repo_root)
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
    if err_kind == "unreadable" or script_path is None:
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

    current_sha, hash_err = hash_cache.sha256(script_path)
    if current_sha is None:
        return {
            "verdict": "contradiction",
            "code": "producer_script_unreadable",
            "message": f"producing script {script_rel} could not be hashed ({hash_err})",
            "event_id": event_id,
            "script": script_rel,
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
            f"(script_sha256 {current_sha[:12]}... matches disk)"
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
    index: Any,
    manifest_meta: dict[str, dict[str, Any]],
    hash_cache: _FileHashCache,
) -> dict[str, Any]:
    """Evaluate a sole current observed write that also matched ``declared_steps`` (DVC/Snakemake)."""
    events = write.get("events") or []
    declared_steps = write.get("declared_steps") or []

    # First check whether any linked workflow file script_sha256 drifted on disk.
    wf_script_verified: dict[str, Any] | None = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        event_id = ev.get("event_id")
        meta = manifest_meta.get(event_id) if isinstance(event_id, str) else None
        if meta and meta.get("conflict"):
            continue
        raw_script = ev.get("script") or (meta.get("raw_script") if meta else None)
        script_rel = (meta.get("script_rel") if meta else None) or (
            _frame_lineage_path(raw_script, None, None, repo_root)
            if isinstance(raw_script, str)
            else None
        )
        recorded_sha = meta.get("script_sha256") if meta and not meta.get("script_sha256_sanitized") else None
        if script_rel and recorded_sha:
            sp, err_kind, err_detail = _inspect_contained_regular_file(script_rel, repo_root)
            if err_kind is not None or sp is None:
                return {
                    "verdict": "contradiction",
                    "code": f"producer_script_{err_kind or 'unreadable'}",
                    "message": f"workflow script {script_rel} is {err_kind or 'unreadable'} ({err_detail})",
                    "script": script_rel,
                }
            cur_sha, hash_err = hash_cache.sha256(sp)
            if cur_sha is None:
                return {
                    "verdict": "contradiction",
                    "code": "producer_script_unreadable",
                    "message": f"workflow script {script_rel} could not be hashed ({hash_err})",
                    "script": script_rel,
                }
            if cur_sha != recorded_sha:
                return {
                    "verdict": "contradiction",
                    "code": "producer_script_drifted",
                    "message": (
                        f"workflow script {script_rel} changed since writing {table_rel} "
                        f"(recorded {recorded_sha[:12]}..., disk {cur_sha[:12]}...)"
                    ),
                    "script": script_rel,
                    "recorded_sha256": recorded_sha,
                    "disk_sha256": cur_sha,
                }
            if script_rel in allowed_scripts and not _event_failed(ev, write):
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

    # Check declared step input/param drift across joined steps.
    tool_verified_clean: list[dict[str, Any]] = []
    tool_verified_unv: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    at_export_steps: list[dict[str, Any]] = []
    for ds in declared_steps:
        if not isinstance(ds, dict):
            continue
        step_id = ds.get("event_id")
        origin = ds.get("declared_hash_origin")
        unv_for_step: list[dict[str, Any]] = []
        if isinstance(step_id, str):
            drifted, unv_for_step = _check_declared_step_inputs(index, step_id)
            if drifted:
                parts = ", ".join(f"{d['path']} ({d['hash_status']})" for d in drifted)
                return {
                    "verdict": "contradiction",
                    "code": "declared_input_drifted",
                    "message": (
                        f"declared step {step_id} producing {table_rel} has drifted "
                        f"inputs/params: {parts}"
                    ),
                    "declared_step": step_id,
                    "drifted_inputs": drifted,
                }
        if origin == "declared-tool-verified":
            if unv_for_step:
                tool_verified_unv.append((ds, unv_for_step))
            else:
                tool_verified_clean.append(ds)
        elif origin == "declared-at-export":
            at_export_steps.append(ds)

    if tool_verified_clean:
        step_id = tool_verified_clean[0].get("event_id")
        if any(isinstance(ev, dict) and _event_failed(ev, write) for ev in events):
            return {
                "verdict": "unverified",
                "code": "producer_nonzero_exit",
                "message": f"workflow call producing {table_rel} exited non-zero / failed",
                "declared_step": step_id,
            }
        return {
            "verdict": "verified",
            "code": "declared_tool_verified",
            "message": (
                f"sole observed current write to {table_rel} verified by workflow step {step_id} "
                "(declared-tool-verified)"
            ),
            "declared_step": step_id,
        }

    if tool_verified_unv:
        ds, unv_items = tool_verified_unv[0]
        step_id = ds.get("event_id")
        parts = ", ".join(f"{d['path']} ({d['hash_status']})" for d in unv_items)
        return {
            "verdict": "unverified",
            "code": "declared_input_unverified",
            "message": (
                f"declared step {step_id} has unverified inputs ({parts}); "
                "cannot certify output as verified"
            ),
            "declared_step": step_id,
        }

    if wf_script_verified is not None:
        return wf_script_verified

    step_id = at_export_steps[0].get("event_id") if at_export_steps else None
    return {
        "verdict": "unverified",
        "code": "declared_at_export",
        "message": (
            f"workflow output {table_rel} ({step_id or 'declared step'}) is only "
            "declared-at-export (not cryptographically tool-verified)"
        ),
        "declared_step": step_id,
    }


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


def _verify_table(
    raw_table: str,
    *,
    allowed_scripts: set[str],
    repo_root: Path,
    index: Any,
    manifest_meta: dict[str, dict[str, Any]],
    hash_cache: _FileHashCache,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify one declared table and return ``(table_record, contradictions, unverified)``."""
    table_path, err_kind, err_detail = _inspect_contained_regular_file(raw_table, repo_root)
    norm_table = _normalize_repo_rel_posix(raw_table) or raw_table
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
    if err_kind == "unreadable" or table_path is None:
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

    disk_sha256, hash_err = hash_cache.sha256(table_path)
    if disk_sha256 is None:
        code = "table_missing" if hash_err == "missing" else "table_unreadable"
        msg = f"table {norm_table} could not be hashed ({hash_err})"
        iss = _issue("contradiction", code, norm_table, msg)
        return (
            {
                "table": norm_table,
                "status": "contradiction",
                "code": code,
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

    canonical_path = io_observer.canonical_spelling(index.root_real, norm_table) or norm_table
    q = li.query_path(index, norm_table, disk=True)
    writes = _resolve_pending_writes(index, canonical_path, list(q.get("writes") or []), disk_sha256)

    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    verified_info: dict[str, Any] | None = None

    # 1. Declared Snakemake/DVC outputs with explicit drift/failure hash_status.
    for decl_out in q.get("declared_outputs") or []:
        if not isinstance(decl_out, dict):
            continue
        hstatus = decl_out.get("hash_status")
        if hstatus in _DECLARED_OUTPUT_DRIFT_STATUSES:
            ev_info = decl_out.get("event") if isinstance(decl_out.get("event"), dict) else {}
            step_id = ev_info.get("event_id")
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

    # 2. Positive proof from complete observation record that bytes changed outside the record.
    for w in writes:
        if w.get("status") == "changed-outside-record":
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

    # 3. Current observed writes (taking journal-maximal writes when identical bytes were re-run).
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
        elif w.get("declared_steps"):
            outcome = _evaluate_joined_declared_steps(
                w,
                table_rel=norm_table,
                allowed_scripts=allowed_scripts,
                repo_root=repo_root,
                index=index,
                manifest_meta=manifest_meta,
                hash_cache=hash_cache,
            )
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
                        )
                    )
            else:
                # Multiple manifest events share one Bash call (e.g. `python a.py && python b.py`).
                per_ev = [
                    _evaluate_script_event(
                        ev,
                        write=w,
                        table_rel=norm_table,
                        allowed_scripts=allowed_scripts,
                        repo_root=repo_root,
                        manifest_meta=manifest_meta,
                        hash_cache=hash_cache,
                    )
                    for ev in events
                ]
                if all(r["verdict"] == "verified" for r in per_ev):
                    scripts = [r["script"] for r in per_ev if r.get("script")]
                    verified_info = {
                        "verdict": "verified",
                        "code": "observed_sole_multi_script_verified",
                        "message": (
                            f"sole observed current write to {norm_table} by declared scripts "
                            f"{', '.join(scripts)} (all script_sha256 values match disk)"
                        ),
                        "script": scripts[0] if len(scripts) == 1 else None,
                        "scripts": scripts,
                        "call": w.get("call"),
                    }
                elif all(r["verdict"] == "contradiction" for r in per_ev):
                    all_undeclared = all(r["code"] == "undeclared_observed_producer" for r in per_ev)
                    code = "undeclared_observed_producer" if all_undeclared else "producer_script_drifted"
                    scripts = [r["script"] for r in per_ev if r.get("script")]
                    msg = (
                        f"all {len(per_ev)} script events in sole observed call "
                        f"{w.get('call') or '?'} writing {norm_table} failed verification "
                        f"({', '.join(scripts)})"
                    )
                    contradictions.append(
                        _issue("contradiction", code, norm_table, msg, call=w.get("call"), scripts=scripts)
                    )
                else:
                    msg = (
                        f"sole observed Bash call {w.get('call') or '?'} writing {norm_table} "
                        f"ran {len(per_ev)} events with mixed provenance; cannot isolate producer"
                    )
                    unverified.append(
                        _issue(
                            "unverified",
                            "multi_event_bash_write",
                            norm_table,
                            msg,
                            call=w.get("call"),
                        )
                    )
    else:
        # No current observed write. Evaluate standalone declared workflow writes if present.
        declared_writes = [
            w for w in writes if w.get("evidence") == "declared" and w.get("action") == "written"
        ]
        observed_writes = [w for w in writes if w.get("evidence") == "observed"]
        inferred_writes = [w for w in writes if w.get("evidence") == "inferred"]

        # Any non-superseded observed write with different bytes (or a deletion, or a direct edit)
        # prevents a standalone declared write from proving it wasn't superseded or manually edited.
        conflicting_observed = [
            ow
            for ow in observed_writes
            if (ow.get("record") or {}).get("status") != "superseded"
            and (
                ow.get("action") == "deleted"
                or ow.get("sha256") != disk_sha256
                or _is_direct_edit_write(ow, index)
            )
        ]

        matching_tool_verified = [
            dw
            for dw in declared_writes
            if dw.get("hash_origin") == "declared-tool-verified"
            and dw.get("sha256") == disk_sha256
            and dw.get("disk") in ("match", None)
            and dw.get("status") not in ("superseded", "superseded-unverified")
        ]

        if matching_tool_verified:
            if conflicting_observed:
                msg = (
                    f"declared-tool-verified output {norm_table} matches disk, but an unordered "
                    "observed write with different bytes also exists; order is unproven"
                )
                unverified.append(
                    _issue(
                        "unverified",
                        "declared_write_order_unproven_vs_observed",
                        norm_table,
                        msg,
                    )
                )
            else:
                chosen_verified: dict[str, Any] | None = None
                step_unverified: dict[str, Any] | None = None
                for dw in matching_tool_verified:
                    step_ids = [
                        e.get("event_id")
                        for e in (dw.get("events") or [])
                        if isinstance(e, dict) and isinstance(e.get("event_id"), str)
                    ]
                    drifted_all: list[dict[str, Any]] = []
                    unv_all: list[dict[str, Any]] = []
                    for sid in step_ids:
                        dr, uv = _check_declared_step_inputs(index, sid)
                        drifted_all.extend(dr)
                        unv_all.extend(uv)
                    step_label = step_ids[0] if step_ids else "declared step"
                    if drifted_all:
                        parts = ", ".join(
                            f"{d['path']} ({d['hash_status']})" for d in drifted_all
                        )
                        msg = (
                            f"declared step {step_label} producing {norm_table} has drifted "
                            f"inputs/params: {parts}"
                        )
                        contradictions.append(
                            _issue(
                                "contradiction",
                                "declared_input_drifted",
                                norm_table,
                                msg,
                                declared_step=step_label,
                                drifted_inputs=drifted_all,
                            )
                        )
                    elif unv_all:
                        parts = ", ".join(f"{d['path']} ({d['hash_status']})" for d in unv_all)
                        step_unverified = _issue(
                            "unverified",
                            "declared_input_unverified",
                            norm_table,
                            f"declared step {step_label} has unverified inputs ({parts})",
                            declared_step=step_label,
                        )
                    else:
                        chosen_verified = {
                            "verdict": "verified",
                            "code": "declared_tool_verified",
                            "message": (
                                f"table {norm_table} verified by declared workflow step "
                                f"{step_label} (declared-tool-verified, matches disk)"
                            ),
                            "declared_step": step_label,
                        }
                        break
                if chosen_verified is not None and not contradictions:
                    verified_info = chosen_verified
                elif not contradictions and step_unverified is not None:
                    unverified.append(step_unverified)
        elif not contradictions:
            if any(
                dw.get("hash_origin") == "declared-at-export" and dw.get("sha256") == disk_sha256
                for dw in declared_writes
            ):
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
# Report-value binding verification (check_report_values integration)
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


def _entry_matches_tables(entry: Any, tables_norm: set[str]) -> bool:
    """Return True if a registered value entry references any path in ``tables_norm``."""
    if not isinstance(entry, dict) or not tables_norm:
        return False
    source = entry.get("source")
    if isinstance(source, dict):
        sp = _normalize_repo_rel_posix(source.get("path"))
        if sp and sp in tables_norm:
            return True
    sources = entry.get("sources")
    if isinstance(sources, list):
        for item in sources:
            if isinstance(item, dict):
                sp = _normalize_repo_rel_posix(item.get("path"))
                if sp and sp in tables_norm:
                    return True
    return False


def _load_value_file_cached(
    path: Path,
    cache: dict[Path, tuple[list[Any] | None, str | None]],
) -> tuple[list[Any] | None, str | None]:
    """Read, parse, and extract ``number_entries`` from ``path`` with per-pass caching."""
    if path in cache:
        return cache[path]
    raw_text, read_err = _read_regular_utf8_safe(path)
    if read_err is not None or raw_text is None:
        res: tuple[list[Any] | None, str | None] = (None, f"unreadable: {read_err}")
        cache[path] = res
        return res
    try:
        doc = json.loads(raw_text)
        entries = crv.number_entries(doc)
    except ValueError as exc:
        res = (None, f"invalid JSON or number schema: {exc}")
        cache[path] = res
        return res
    res = (entries, None)
    cache[path] = res
    return res


def _map_crv_findings(
    findings: list[dict[str, Any]],
    *,
    value_file_label: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map ``check_report_values`` findings to ``(contradictions, unverified)``."""
    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for f in findings:
        raw_code = str(f.get("code") or "unknown")
        sev = str(f.get("severity") or "error")
        num_id = f.get("id")
        target = f"{value_file_label}#{num_id}" if num_id is not None else value_file_label
        msg = str(f.get("message") or raw_code)
        extra = {
            "value_file": value_file_label,
            "number_id": num_id,
            "source_path": f.get("path"),
            "crv_code": raw_code,
        }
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
    value_file_cache: dict[Path, tuple[list[Any] | None, str | None]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify explicit and auto-discovered report-value files for ``claim``."""
    bindings: list[dict[str, Any]] = []
    contradictions: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []

    seen_explicit: set[str] = set()
    for raw_vf in explicit_value_files:
        norm_vf = _normalize_repo_rel_posix(raw_vf)
        if norm_vf and norm_vf in seen_explicit:
            continue
        if norm_vf:
            seen_explicit.add(norm_vf)
        label = norm_vf or str(raw_vf)

        vf_path, err_kind, err_detail = _inspect_contained_regular_file(raw_vf, repo_root)
        if err_kind is not None or vf_path is None:
            code = f"value_file_{err_kind or 'unreadable'}"
            if err_kind == "unsafe":
                code = "value_file_unsafe_path"
            msg = f"explicit value_file {label!r} is {err_kind or 'unreadable'} ({err_detail})"
            contradictions.append(_issue("contradiction", code, label, msg, value_file=label))
            bindings.append({
                "path": label,
                "discovery": "explicit",
                "status": "contradiction",
                "checked_entries": 0,
                "findings": [{"code": code, "severity": "error", "message": msg}],
            })
            continue

        entries, parse_err = _load_value_file_cached(vf_path, value_file_cache)
        if parse_err is not None or entries is None:
            code = "value_file_unreadable" if (parse_err or "").startswith("unreadable:") else "value_file_invalid"
            msg = f"explicit value_file {label} could not be loaded ({parse_err})"
            contradictions.append(_issue("contradiction", code, label, msg, value_file=label))
            bindings.append({
                "path": label,
                "discovery": "explicit",
                "status": "contradiction",
                "checked_entries": 0,
                "findings": [{"code": code, "severity": "error", "message": msg}],
            })
            continue

        findings = crv.check_numbers(entries, repo_root, explain=False)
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
    if claim_tables_norm:
        for cand in _discover_value_file_candidates(claim, ledger, claim_tables_norm):
            if cand in seen_explicit:
                continue
            vf_path, err_kind, _err_detail = _inspect_contained_regular_file(cand, repo_root)
            if err_kind is not None or vf_path is None:
                continue
            entries, parse_err = _load_value_file_cached(vf_path, value_file_cache)
            if parse_err is not None or entries is None:
                msg = f"auto-discovered value file {cand} could not be parsed ({parse_err})"
                unverified.append(
                    _issue("unverified", "value_file_malformed", cand, msg, value_file=cand)
                )
                bindings.append({
                    "path": cand,
                    "discovery": "auto",
                    "status": "unverified",
                    "checked_entries": 0,
                    "findings": [{"code": "value_file_malformed", "severity": "warning", "message": msg}],
                })
                continue

            matched = [e for e in entries if _entry_matches_tables(e, claim_tables_norm)]
            if not matched:
                continue
            findings = crv.check_numbers(matched, repo_root, explain=False)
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

    return bindings, contradictions, unverified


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
    claim_modes: dict[str, str] | None = None,
    value_files_by_claim: dict[str, list[str]] | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Mechanically verify table provenance and report-value bindings for ``ledger``.

    100% read-only: loads ``lineage_index`` with ``write=False`` and never creates
    or modifies ``.mycelium/`` cache files.
    """
    if default_mode not in PROVENANCE_MODES:
        raise ValueError(
            f"Invalid default_mode {default_mode!r}; expected one of {PROVENANCE_MODES}"
        )
    if claim_modes:
        for cid, mode in claim_modes.items():
            if mode not in PROVENANCE_MODES:
                raise ValueError(
                    f"Invalid provenance mode {mode!r} for claim {cid!r}; "
                    f"expected one of {PROVENANCE_MODES}"
                )

    root = Path(os.path.abspath(repo_root))
    cmap = _claim_map(ledger)
    if order is None:
        eval_order = _topological_order(ledger)
    else:
        eval_order = list(order)
        for cid in eval_order:
            if cid not in cmap:
                raise ValueError(f"Unknown claim id in order: {cid!r}")

    index: Any = None
    try:
        index = li.load(root, state_dir=state_dir, write=False)
        coverage: dict[str, Any] = li._coverage(index)
    except Exception as exc:  # noqa: BLE001
        index = None
        coverage = {"error": f"{type(exc).__name__}: {exc}"}

    manifest_meta = _load_manifest_action_metadata(root)
    hash_cache = _FileHashCache()
    value_file_cache: dict[Path, tuple[list[Any] | None, str | None]] = {}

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
        if claim_modes is not None and cid in claim_modes:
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
        if not raw_tables and not explicit_vfs:
            claims_out[cid] = {
                "claim_id": cid,
                "mode": eff_mode,
                "status": "not_applicable",
                "tables": [],
                "value_bindings": [],
                "contradictions": [],
                "unverified": [],
                "blocking_reasons": [],
                "advisory_warnings": [],
            }
            status_counts["not_applicable"] += 1
            continue

        allowed_scripts = _transitive_allowed_scripts(claim, cmap)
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
            t_rec, t_contra, t_unv = _verify_table(
                raw_t,
                allowed_scripts=allowed_scripts,
                repo_root=root,
                index=index,
                manifest_meta=manifest_meta,
                hash_cache=hash_cache,
            )
            table_records.append(t_rec)
            contradictions.extend(t_contra)
            unverified.extend(t_unv)

        value_bindings, v_contra, v_unv = _verify_value_bindings(
            claim,
            ledger,
            claim_tables_norm=claim_tables_norm,
            explicit_value_files=explicit_vfs,
            repo_root=root,
            value_file_cache=value_file_cache,
        )
        contradictions.extend(v_contra)
        unverified.extend(v_unv)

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
            "contradictions": contradictions,
            "unverified": unverified,
            "blocking_reasons": blocking_reasons,
            "advisory_warnings": advisory_warnings,
        }
        status_counts[status] += 1
        total_contradictions += len(contradictions)
        total_unverified += len(unverified)

    return {
        "default_mode": default_mode,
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

        if status == "not_applicable":
            lines.append(f"  [{tag}] {cid} (mode: {mode}) — no declared tables or value files")
            continue
        if status == "verified":
            lines.append(
                f"  [{tag}] {cid} (mode: {mode}) — "
                f"{len(tables)} table(s) verified, {len(vbinds)} value binding(s) checked"
            )
            continue

        lines.append(
            f"  [{tag}] {cid} (mode: {mode}) — "
            f"{len(contras)} contradiction(s), {len(unvs)} unverified, {len(blockers)} blocking"
        )
        for item in contras:
            lines.append(
                f"    CONTRADICTION [{item.get('code', '?')}] {item.get('target', '?')}: "
                f"{item.get('message', '')}"
            )
        for item in unvs:
            lines.append(
                f"    UNVERIFIED [{item.get('code', '?')}] {item.get('target', '?')}: "
                f"{item.get('message', '')}"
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
    return "\n".join(lines)
