#!/usr/bin/env python3
"""claim_access_binding — verify opt-in ``access_checks`` against ``access.json`` fingerprints.

Evaluates claim-level cohort and split assertions declared under ``Claim.access_checks``:
  - ``same_set``: every referenced ``<access.json>#<name>`` record exists, shares the
    same ``axis`` (``row``/``feature``), has live-verified optional ``source.sha256``,
    and matches identically on ``id_set_sha256`` and ``distinct``.
  - ``same_order``: everything in ``same_set``, plus every record carries ``order_sha256``
    and matches identically on ``order_sha256`` and ``count``.
  - ``count_equals_value``: verifies ``record[field]`` (``distinct`` by default, or
    ``count``) equals a registered integer scalar in ``numbers.json`` / ``.manifest.json``
    and checks backing value sources via ``check_report_values.check_numbers``.
  - ``disjoint_certified``: verifies both records exist with matching ``axis`` and live
    optional ``source.sha256``, finds a matching privacy-preserving ``"disjoint"``
    attestation written by ``record_disjoint(...)``, verifies its digests and distinct
    counts still match both current records, and asserts ``overlap_count == 0``.

Fail-closed verdict separation:
  - Missing ``access.json``, missing named record, missing ``order_sha256``, missing
    disjoint attestation, or missing value file / key -> ``unverified`` (blocks
    ``strict``, warns in ``no-contradictions`` / ``advisory``).
  - Active disagreement (set/order/axis/count mismatch, ``overlap_count > 0``, stale
    attestation, ambiguous conflicting attestations, stale/missing/unsafe record
    ``source.sha256``, non-integer value, unsafe/malformed/non-v1/duplicate-entry
    ``access.json``, or mid-verdict file mutation) -> ``contradiction`` (blocks
    ``strict`` and ``no-contradictions``).

Pure Python 3.9+ runtime-safe stdlib (reusing ``check_md_report`` and
``check_report_values`` for descriptor-pinned ``O_NOFOLLOW`` reads and shared
``SnapshotRegistry`` consistency).
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import check_md_report as cmr  # noqa: E402
import check_report_values as crv  # noqa: E402

ACCESS_SCHEMA = "mycelium.access.v1"
ACCESS_CHECK_KINDS = ("same_set", "same_order", "count_equals_value", "disjoint_certified")
ACCESS_COUNT_FIELDS = ("distinct", "count")

_ACCESS_DOC_KEYS = frozenset({"schema", "namespace", "records", "disjoint"})
_ACCESS_AXES = frozenset({"row", "feature"})
_ACCESS_ROLES = frozenset({"read", "used", "written", "excluded"})
_ACCESS_SOURCE_KEYS = frozenset({"path", "root", "sha256", "size_bytes", "hashed_at"})
_ACCESS_DISJOINT_KEYS = frozenset({
    "left",
    "right",
    "axis",
    "left_distinct",
    "right_distinct",
    "left_id_set_sha256",
    "right_id_set_sha256",
    "overlap_count",
    "computed_at",
    "run",
})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_EMPTY_SET_SHA256 = hashlib.sha256(b"").hexdigest()
_MAX_ACCESS_BYTES = 10 * 1024 * 1024  # 10 MiB safety cap


def _safe_utf8_diag(text: Any) -> str:
    return str(text).encode("utf-8", "backslashreplace").decode("utf-8")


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
        "target": _safe_utf8_diag(target),
        "message": _safe_utf8_diag(message),
    }
    out.update(extra)
    return out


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


def split_access_ref(raw: Any) -> tuple[str | None, str | None, str | None]:
    """Split ``<repo-rel-path>#<record-name>`` into ``(raw_path, record_name, err)``."""
    if not isinstance(raw, str) or not raw:
        return None, None, "access record reference must be a non-empty string"
    if "\x00" in raw:
        return None, None, "access record reference contains NUL byte"
    if "#" not in raw:
        return None, None, (
            f"access record reference {raw!r} must use '<path/to/access.json>#<record_name>'"
        )
    path_part, rec_name = raw.split("#", 1)
    path_clean = path_part.strip()
    if not path_clean:
        return None, None, f"access record reference {raw!r} is missing the file path before '#'"
    if not rec_name:
        return None, None, f"access record reference {raw!r} is missing the record name after '#'"
    return path_clean, rec_name, None


def _is_nonneg_int(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, int) and val >= 0


def _is_sha256_hex(val: Any) -> bool:
    return isinstance(val, str) and bool(_SHA256_RE.fullmatch(val))


def _disjoint_pair_key(axis: str, left: str, right: str) -> tuple[str, str, str]:
    lo, hi = (left, right) if left <= right else (right, left)
    return (axis, lo, hi)


# ---------------------------------------------------------------------------
# Shared discovery helpers (keeps claim_dag_eval and verifier 100% symmetric)
# ---------------------------------------------------------------------------


def collect_access_check_paths(
    claim: Any,
) -> tuple[list[str], list[str], list[str], bool]:
    """Extract repo-relative paths referenced by ``claim.access_checks``.

    Returns ``(all_access_files, count_access_files, explicit_count_value_files,
    needs_auto_value_files)``.
    """
    raw_checks = getattr(claim, "access_checks", None)
    if not isinstance(raw_checks, (list, tuple)) or not raw_checks:
        return [], [], [], False

    access_files: list[str] = []
    seen_access: set[str] = set()
    count_access_files: list[str] = []
    seen_count_access: set[str] = set()
    explicit_count_vfs: list[str] = []
    seen_count_vfs: set[str] = set()
    needs_auto_vfs = False

    def _add_access(raw_ref: Any, *, for_count: bool = False) -> None:
        raw_p, _rec, err = split_access_ref(raw_ref)
        if err is not None or raw_p is None:
            return
        norm = _normalize_repo_rel_posix(raw_p)
        if not norm:
            return
        if norm not in seen_access:
            seen_access.add(norm)
            access_files.append(norm)
        if for_count and norm not in seen_count_access:
            seen_count_access.add(norm)
            count_access_files.append(norm)

    def _add_access_file(raw_p: Any) -> None:
        norm = _normalize_repo_rel_posix(raw_p)
        if norm and norm not in seen_access:
            seen_access.add(norm)
            access_files.append(norm)

    for chk in raw_checks:
        if not isinstance(chk, dict):
            continue
        kind = str(chk.get("kind") or "").strip().lower()
        if kind in ("same_set", "same_order"):
            recs = chk.get("records")
            if isinstance(recs, (list, tuple)):
                for ref in recs:
                    _add_access(ref)
        elif kind == "count_equals_value":
            _add_access(chk.get("record"), for_count=True)
            raw_vf = chk.get("value_file")
            if isinstance(raw_vf, str) and raw_vf.strip():
                norm_vf = _normalize_repo_rel_posix(raw_vf)
                if norm_vf and norm_vf not in seen_count_vfs:
                    seen_count_vfs.add(norm_vf)
                    explicit_count_vfs.append(norm_vf)
            else:
                needs_auto_vfs = True
        elif kind == "disjoint_certified":
            _add_access(chk.get("left"))
            _add_access(chk.get("right"))
            raw_att = chk.get("attestation_file")
            if isinstance(raw_att, str) and raw_att.strip():
                _add_access_file(raw_att)

    return access_files, count_access_files, explicit_count_vfs, needs_auto_vfs


def _sibling_value_candidates_for_access(access_rel: str) -> list[str]:
    """Derive standard sibling value-file paths next to an ``access.json`` file."""
    cands: list[str] = []
    p = Path(access_rel)
    parent_posix = p.parent.as_posix()
    sib_numbers = "numbers.json" if parent_posix in ("", ".") else f"{parent_posix}/numbers.json"
    cands.append(sib_numbers)
    parts = p.parts
    if len(parts) >= 3 and parts[0] == "analysis" and parts[1]:
        ns = parts[1]
        for rel in (f"analysis/{ns}/outputs/numbers.json", f"analysis/{ns}/reports/.manifest.json"):
            if rel not in cands:
                cands.append(rel)
    return cands


def collect_access_auto_value_candidates(
    claim: Any,
    ledger: Any,
    count_access_files: list[str],
    repo_root: Path,
    *,
    explicit_value_files: list[str],
    verified_value_files: set[str],
    discover_value_file_candidates_fn: Callable[[Any, Any, set[str]], list[str]],
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Shared auto-discovery of value files for ``count_equals_value`` checks omitting ``value_file``."""
    cand_vfiles: list[str] = []
    unsafe_findings: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        norm = _normalize_repo_rel_posix(p)
        if norm and norm not in seen:
            seen.add(norm)
            cand_vfiles.append(norm)

    for p in explicit_value_files:
        _add(p)
    for p in sorted(verified_value_files):
        _add(p)

    extra_cands: list[str] = []
    seen_extra: set[str] = set(seen)
    for af in count_access_files:
        for cand in _sibling_value_candidates_for_access(af):
            norm = _normalize_repo_rel_posix(cand)
            if norm and norm not in seen_extra:
                seen_extra.add(norm)
                extra_cands.append(norm)
    for cand in discover_value_file_candidates_fn(claim, ledger, set()):
        norm = _normalize_repo_rel_posix(cand)
        if norm and norm not in seen_extra:
            seen_extra.add(norm)
            extra_cands.append(norm)

    if extra_cands:
        reg_paths, unsafe_extra = cmr._probe_discovery_candidates(
            extra_cands,
            repo_root,
            unsafe_code="access-value-file-unsafe",
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        for p in reg_paths:
            _add(p)
        unsafe_findings.extend(unsafe_extra)

    return cand_vfiles, unsafe_findings


def discover_access_check_files_for_claim(
    claim: Any,
    ledger: Any,
    repo_root: Path,
    *,
    base_value_files: set[str],
    already_discovered: set[str],
    open_contained_regular_fd_fn: Callable[..., tuple[Any, ...]],
    discover_value_file_candidates_fn: Callable[[Any, Any, set[str]], list[str]],
) -> list[str]:
    """Return existing contained regular ``access.json`` and value files needed by ``claim.access_checks``.

    Uses the exact same candidate discovery logic as :func:`verify_access_bindings` so
    ``claim_dag_eval`` and ``claim_provenance_verifier`` always hash identical file sets.
    """
    access_files, count_access_files, explicit_count_vfs, needs_auto_vfs = (
        collect_access_check_paths(claim)
    )
    if not access_files and not explicit_count_vfs and not needs_auto_vfs:
        return []

    candidates: list[str] = []
    seen: set[str] = set(already_discovered)

    def _probe_and_add(rel: str) -> None:
        if rel in seen:
            return
        fd, parent_fd, _leaf, _st, err_kind, _detail = open_contained_regular_fd_fn(rel, repo_root)
        if err_kind is None and fd is not None and parent_fd is not None:
            os.close(fd)
            os.close(parent_fd)
            seen.add(rel)
            candidates.append(rel)

    for af in access_files:
        _probe_and_add(af)
    for vf in explicit_count_vfs:
        _probe_and_add(vf)
    if needs_auto_vfs:
        raw_vfs = getattr(claim, "value_files", None)
        explicit_vfs = list(raw_vfs) if isinstance(raw_vfs, (list, tuple)) else []
        auto_vfs, _unsafe = collect_access_auto_value_candidates(
            claim,
            ledger,
            count_access_files,
            repo_root,
            explicit_value_files=explicit_vfs,
            verified_value_files=base_value_files,
            discover_value_file_candidates_fn=discover_value_file_candidates_fn,
        )
        for vf in auto_vfs:
            _probe_and_add(vf)

    return candidates


# ---------------------------------------------------------------------------
# Access document parsing, record validation, and source verification
# ---------------------------------------------------------------------------


def _load_access_file(
    raw_path: str,
    repo_root: Path,
    *,
    cache: dict[str, dict[str, Any]],
    extra_hashes: dict[str, str],
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Load, hash, and strictly validate a contained ``access.json`` file once per claim."""
    norm = _normalize_repo_rel_posix(raw_path)
    if norm is None:
        return {
            "status": "unsafe",
            "path": _safe_utf8_diag(raw_path),
            "code": "access_file_unsafe_path",
            "detail": f"access file path {raw_path!r} is not a safe repository-relative path",
        }
    if norm in cache:
        return cache[norm]

    text, sha, ident, _parts, err_kind, err_detail = cmr.read_contained_utf8(
        norm,
        repo_root,
        max_bytes=_MAX_ACCESS_BYTES,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    dev_ino: tuple[int, int] | None = (ident[0], ident[1]) if ident is not None else None
    if sha is not None:
        extra_hashes[norm] = f"sha256:{sha}"

    if err_kind == "missing":
        res: dict[str, Any] = {
            "status": "missing",
            "path": norm,
            "dev_ino": None,
            "code": "access_file_missing",
            "detail": err_detail or f"{norm} does not exist",
        }
        cache[norm] = res
        return res
    if err_kind == "changed":
        res = {
            "status": "changed",
            "path": norm,
            "dev_ino": dev_ino,
            "code": "source_changed_during_verification",
            "detail": err_detail or f"{norm} changed while verification was in progress",
        }
        cache[norm] = res
        return res
    if err_kind in ("unsafe", "invalid"):
        res = {
            "status": "unsafe",
            "path": norm,
            "dev_ino": None,
            "code": "access_file_unsafe_path",
            "detail": err_detail or f"{norm} is not a safe regular file inside repository root",
        }
        cache[norm] = res
        return res
    if err_kind is not None or text is None:
        # When sha is present, the file was read cleanly from disk but failed UTF-8/NUL
        # content decoding — classify as corrupt content (contradiction), not an I/O gap.
        if err_kind == "unreadable" and sha is not None:
            res = {
                "status": "invalid",
                "path": norm,
                "dev_ino": dev_ino,
                "code": "access_file_invalid",
                "detail": err_detail or f"{norm} is not valid UTF-8 JSON",
            }
            cache[norm] = res
            return res
        res = {
            "status": "unreadable",
            "path": norm,
            "dev_ino": dev_ino,
            "code": "access_file_unreadable",
            "detail": err_detail or f"cannot read {norm}",
        }
        cache[norm] = res
        return res

    try:
        doc = crv.load_json_strict_keys(text)
    except (ValueError, RecursionError) as exc:
        res = {
            "status": "invalid",
            "path": norm,
            "code": "access_file_invalid",
            "detail": f"{norm} failed strict JSON validation ({exc})",
        }
        cache[norm] = res
        return res

    if not isinstance(doc, dict):
        res = {
            "status": "invalid",
            "path": norm,
            "code": "access_file_invalid",
            "detail": f"{norm} root must be a JSON object",
        }
        cache[norm] = res
        return res

    if doc.get("schema") != ACCESS_SCHEMA:
        res = {
            "status": "invalid",
            "path": norm,
            "code": "access_file_invalid",
            "detail": f"{norm} has invalid or missing schema marker (expected {ACCESS_SCHEMA!r})",
        }
        cache[norm] = res
        return res

    unknown_keys = sorted(set(doc) - _ACCESS_DOC_KEYS)
    if unknown_keys:
        res = {
            "status": "invalid",
            "path": norm,
            "code": "access_file_invalid",
            "detail": f"{norm} contains unsupported top-level keys {unknown_keys}",
        }
        cache[norm] = res
        return res

    if not isinstance(doc.get("namespace"), str) or not doc["namespace"]:
        res = {
            "status": "invalid",
            "path": norm,
            "code": "access_file_invalid",
            "detail": f"{norm} is missing a non-empty string 'namespace'",
        }
        cache[norm] = res
        return res

    raw_records = doc.get("records")
    if not isinstance(raw_records, list):
        res = {
            "status": "invalid",
            "path": norm,
            "code": "access_file_invalid",
            "detail": f"{norm} is missing a 'records' list",
        }
        cache[norm] = res
        return res

    records_by_name: dict[str, dict[str, Any]] = {}
    for idx, rec in enumerate(raw_records):
        if not isinstance(rec, dict):
            res = {
                "status": "invalid",
                "path": norm,
                "code": "access_file_invalid",
                "detail": f"{norm}: records[{idx}] must be a JSON object",
            }
            cache[norm] = res
            return res
        rname = rec.get("name")
        if not isinstance(rname, str) or not rname:
            res = {
                "status": "invalid",
                "path": norm,
                "code": "access_file_invalid",
                "detail": f"{norm}: records[{idx}] is missing a non-empty string 'name'",
            }
            cache[norm] = res
            return res
        if rname in records_by_name:
            res = {
                "status": "invalid",
                "path": norm,
                "code": "access_file_invalid",
                "detail": f"{norm}: duplicate access record name {rname!r}",
            }
            cache[norm] = res
            return res
        records_by_name[rname] = rec

    disjoint_by_pair: dict[tuple[str, str, str], dict[str, Any]] = {}
    if "disjoint" in doc:
        raw_disjoint = doc.get("disjoint")
        if not isinstance(raw_disjoint, list):
            res = {
                "status": "invalid",
                "path": norm,
                "code": "access_file_invalid",
                "detail": f"{norm}: 'disjoint' must be a list",
            }
            cache[norm] = res
            return res
        for idx, dentry in enumerate(raw_disjoint):
            if not isinstance(dentry, dict):
                res = {
                    "status": "invalid",
                    "path": norm,
                    "code": "access_file_invalid",
                    "detail": f"{norm}: disjoint[{idx}] must be a JSON object",
                }
                cache[norm] = res
                return res
            d_left = dentry.get("left")
            d_right = dentry.get("right")
            d_axis = dentry.get("axis")
            if (
                not isinstance(d_left, str)
                or not d_left
                or not isinstance(d_right, str)
                or not d_right
                or d_left == d_right
                or not isinstance(d_axis, str)
                or d_axis not in _ACCESS_AXES
            ):
                res = {
                    "status": "invalid",
                    "path": norm,
                    "dev_ino": dev_ino,
                    "code": "access_file_invalid",
                    "detail": (
                        f"{norm}: disjoint[{idx}] must have distinct non-empty string "
                        "'left'/'right' and axis in ('row', 'feature')"
                    ),
                }
                cache[norm] = res
                return res
            pkey = _disjoint_pair_key(d_axis, d_left, d_right)
            if pkey in disjoint_by_pair:
                res = {
                    "status": "invalid",
                    "path": norm,
                    "dev_ino": dev_ino,
                    "code": "access_file_invalid",
                    "detail": (
                        f"{norm}: duplicate disjoint attestation for pair "
                        f"({d_axis}, {pkey[1]!r}, {pkey[2]!r})"
                    ),
                }
                cache[norm] = res
                return res
            disjoint_by_pair[pkey] = dentry

    res = {
        "status": "ok",
        "path": norm,
        "dev_ino": dev_ino,
        "sha256": f"sha256:{sha}" if sha else None,
        "records": records_by_name,
        "disjoint": disjoint_by_pair,
    }
    cache[norm] = res
    return res


def _validate_access_record_fields(rec: dict[str, Any], label: str) -> str | None:
    axis = rec.get("axis")
    if not isinstance(axis, str) or axis not in _ACCESS_AXES:
        return f"{label}: invalid axis {axis!r} (expected 'row' or 'feature')"
    role = rec.get("role")
    if not isinstance(role, str) or role not in _ACCESS_ROLES:
        return f"{label}: invalid role {role!r} (expected one of {sorted(_ACCESS_ROLES)})"
    count = rec.get("count")
    distinct = rec.get("distinct")
    if not _is_nonneg_int(count):
        return f"{label}: 'count' must be a non-negative integer"
    if not _is_nonneg_int(distinct):
        return f"{label}: 'distinct' must be a non-negative integer"
    if distinct > count:
        return f"{label}: 'distinct' ({distinct}) cannot exceed 'count' ({count})"
    if (count == 0) != (distinct == 0):
        return (
            f"{label}: 'count' ({count}) and 'distinct' ({distinct}) must either both be 0 "
            "or both be positive"
        )
    id_sha = rec.get("id_set_sha256")
    if not _is_sha256_hex(id_sha):
        return f"{label}: 'id_set_sha256' must be a 64-character lowercase hex SHA-256 digest"
    if distinct == 0 and id_sha != _EMPTY_SET_SHA256:
        return f"{label}: empty population (distinct=0) must carry empty-set sha256"
    if distinct > 0 and id_sha == _EMPTY_SET_SHA256:
        return f"{label}: nonempty population (distinct={distinct}) cannot carry empty-set sha256"
    if "order_sha256" in rec:
        ord_sha = rec["order_sha256"]
        if not _is_sha256_hex(ord_sha):
            return f"{label}: 'order_sha256' must be a 64-character lowercase hex SHA-256 digest"
        if count == 0 and ord_sha != _EMPTY_SET_SHA256:
            return f"{label}: empty population (count=0) must carry empty-set order_sha256"
        if count > 0 and ord_sha == _EMPTY_SET_SHA256:
            return f"{label}: nonempty population (count={count}) cannot carry empty-set order_sha256"
    if "source" in rec:
        src = rec["source"]
        if not isinstance(src, dict):
            return f"{label}: 'source' must be a JSON object"
        unknown_src = sorted(set(src) - _ACCESS_SOURCE_KEYS)
        if unknown_src:
            return f"{label}: 'source' contains unsupported key(s) {unknown_src}"
        if not isinstance(src.get("path"), str) or not src["path"].strip():
            return f"{label}: 'source.path' must be a non-empty string"
        if not _is_sha256_hex(src.get("sha256")):
            return f"{label}: 'source.sha256' must be a 64-character lowercase hex SHA-256 digest"
        if "root" in src and src["root"] != "repo":
            return f"{label}: 'source.root' must be 'repo'"
        if "size_bytes" in src and not _is_nonneg_int(src["size_bytes"]):
            return f"{label}: 'source.size_bytes' must be a non-negative integer"
        if "hashed_at" in src and not isinstance(src["hashed_at"], str):
            return f"{label}: 'source.hashed_at' must be a string"
    return None


def _validate_disjoint_entry_fields(dentry: dict[str, Any], label: str) -> str | None:
    unknown_keys = sorted(set(dentry) - _ACCESS_DISJOINT_KEYS)
    if unknown_keys:
        return f"{label}: contains unsupported key(s) {unknown_keys}"
    left_dist = dentry.get("left_distinct")
    right_dist = dentry.get("right_distinct")
    overlap = dentry.get("overlap_count")
    if not _is_nonneg_int(left_dist):
        return f"{label}: 'left_distinct' must be a non-negative integer"
    if not _is_nonneg_int(right_dist):
        return f"{label}: 'right_distinct' must be a non-negative integer"
    if not _is_nonneg_int(overlap):
        return f"{label}: 'overlap_count' must be a non-negative integer"
    if overlap > min(left_dist, right_dist):
        return (
            f"{label}: 'overlap_count' ({overlap}) cannot exceed "
            f"min(left_distinct={left_dist}, right_distinct={right_dist})"
        )
    left_sha = dentry.get("left_id_set_sha256")
    right_sha = dentry.get("right_id_set_sha256")
    if not _is_sha256_hex(left_sha):
        return f"{label}: 'left_id_set_sha256' must be a 64-character lowercase hex SHA-256 digest"
    if not _is_sha256_hex(right_sha):
        return f"{label}: 'right_id_set_sha256' must be a 64-character lowercase hex SHA-256 digest"
    if (left_dist == 0) != (left_sha == _EMPTY_SET_SHA256):
        return f"{label}: 'left_distinct' ({left_dist}) disagrees with empty-set sha256"
    if (right_dist == 0) != (right_sha == _EMPTY_SET_SHA256):
        return f"{label}: 'right_distinct' ({right_dist}) disagrees with empty-set sha256"
    if left_sha == right_sha and (left_dist > 0 or right_dist > 0):
        if left_dist != right_dist or overlap != left_dist:
            return (
                f"{label}: identical nonempty id_set_sha256 requires "
                f"overlap_count == distinct ({left_dist}), got overlap_count={overlap}"
            )
    return None


def _verify_record_source(
    rec: dict[str, Any],
    ref_label: str,
    repo_root: Path,
    *,
    source_file_cache: crv._HashCache,
    verified_sources: dict[tuple[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify optional ``record.source.sha256`` against the live file on disk."""
    src = rec.get("source")
    if not isinstance(src, dict):
        return [], []
    raw_src_path = src["path"]
    expected_sha = src["sha256"]
    cache_key = (raw_src_path, expected_sha)
    if cache_key in verified_sources:
        # Clone issues with this ref's target context if needed; if clean, fast path.
        prev_c, prev_u = verified_sources[cache_key]
        if not prev_c and not prev_u:
            return [], []

    contras: list[dict[str, Any]] = []
    unvs: list[dict[str, Any]] = []
    parts, path_err = crv._validate_rel_parts(raw_src_path)
    if path_err is not None or parts is None:
        contras.append(
            _issue(
                "contradiction",
                "access_source_unsafe",
                ref_label,
                f"{ref_label}: source path {raw_src_path!r} is unsafe ({path_err})",
                source_path=_safe_utf8_diag(raw_src_path),
            )
        )
        verified_sources[cache_key] = (contras, unvs)
        return contras, unvs

    norm_src = "/".join(parts)
    root_orig = crv._root_for_traversal(repo_root)
    digest, err_kind, detail, _raw, _too_large, ident, _canon, opened_root = (
        source_file_cache.sha256_contained(repo_root, norm_src, parts)
    )
    if root_dev_ino is not None and opened_root is not None and opened_root != root_dev_ino:
        contras.append(
            _issue(
                "contradiction",
                "source_changed_during_verification",
                norm_src,
                f"{ref_label}: repository root changed while verifying source {norm_src!r}",
                source_path=norm_src,
            )
        )
        verified_sources[cache_key] = (contras, unvs)
        return contras, unvs

    if err_kind is not None or digest is None:
        if snapshot_registry is not None:
            state = crv._probe_contained_state(
                root_orig, parts, norm_src, expected_root_dev_ino=root_dev_ino
            )
            snapshot_registry.record_probe(
                rel_key=norm_src, parts=parts, state=state, root_dev_ino=root_dev_ino
            )
        if err_kind == "missing":
            contras.append(
                _issue(
                    "contradiction",
                    "access_source_missing",
                    ref_label,
                    f"{ref_label}: recorded source file {norm_src!r} is missing",
                    source_path=norm_src,
                )
            )
        elif err_kind == "invalid":
            contras.append(
                _issue(
                    "contradiction",
                    "access_source_unsafe",
                    ref_label,
                    f"{ref_label}: recorded source file {norm_src!r} is unsafe ({detail})",
                    source_path=norm_src,
                )
            )
        elif isinstance(detail, str) and "changed" in detail.lower():
            contras.append(
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    norm_src,
                    f"{ref_label}: recorded source file {norm_src!r} changed while read ({detail})",
                    source_path=norm_src,
                )
            )
        else:
            unvs.append(
                _issue(
                    "unverified",
                    "access_source_unreadable",
                    ref_label,
                    f"{ref_label}: recorded source file {norm_src!r} could not be read ({detail})",
                    source_path=norm_src,
                )
            )
        verified_sources[cache_key] = (contras, unvs)
        return contras, unvs

    if snapshot_registry is not None and ident is not None:
        if not snapshot_registry.record_or_check(
            rel_key=norm_src,
            ident=ident,
            digest=digest,
            parts=parts,
            root_dev_ino=opened_root or root_dev_ino,
        ):
            contras.append(
                _issue(
                    "contradiction",
                    "source_changed_during_verification",
                    norm_src,
                    f"{ref_label}: recorded source file {norm_src!r} changed during verification",
                    source_path=norm_src,
                )
            )
            verified_sources[cache_key] = (contras, unvs)
            return contras, unvs

    if digest.lower() != expected_sha.lower():
        contras.append(
            _issue(
                "contradiction",
                "access_source_stale",
                ref_label,
                (
                    f"{ref_label}: recorded source {norm_src!r} sha256 drifted "
                    f"(recorded {expected_sha[:12]}..., on disk {digest[:12]}...)"
                ),
                source_path=norm_src,
            )
        )
    verified_sources[cache_key] = (contras, unvs)
    return contras, unvs


def _resolve_access_ref(
    raw_ref: Any,
    repo_root: Path,
    *,
    access_cache: dict[str, dict[str, Any]],
    extra_hashes: dict[str, str],
    source_file_cache: crv._HashCache,
    verified_sources: dict[tuple[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[
    str | None,
    str | None,
    dict[str, Any] | None,
    tuple[int, int] | None,
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Resolve one ``<access.json>#<name>`` reference, validating file, record, and source."""
    raw_path, rec_name, split_err = split_access_ref(raw_ref)
    if split_err is not None or raw_path is None or rec_name is None:
        return (
            None,
            None,
            None,
            None,
            [_issue("contradiction", "access_check_invalid", _safe_utf8_diag(raw_ref), split_err or "invalid access ref")],
            [],
        )

    doc_res = _load_access_file(
        raw_path,
        repo_root,
        cache=access_cache,
        extra_hashes=extra_hashes,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    norm_path = doc_res["path"]
    dev_ino = doc_res.get("dev_ino")
    if dev_ino is None and snapshot_registry is not None and isinstance(norm_path, str):
        dev_ino = snapshot_registry.observed_regular_dev_ino(norm_path)
    ref_label = f"{norm_path}#{rec_name}"
    status = doc_res["status"]
    if status != "ok":
        code = doc_res["code"]
        detail = doc_res["detail"]
        if status in ("missing", "unreadable"):
            return (
                norm_path,
                rec_name,
                None,
                dev_ino,
                [],
                [_issue("unverified", code, ref_label, detail, access_file=norm_path)],
            )
        extra_fields: dict[str, Any] = {"access_file": norm_path}
        if status == "changed":
            extra_fields["source_path"] = norm_path
        return (
            norm_path,
            rec_name,
            None,
            dev_ino,
            [_issue("contradiction", code, ref_label, detail, **extra_fields)],
            [],
        )

    rec = doc_res["records"].get(rec_name)
    if rec is None:
        return (
            norm_path,
            rec_name,
            None,
            dev_ino,
            [],
            [
                _issue(
                    "unverified",
                    "access_record_missing",
                    ref_label,
                    f"record {rec_name!r} was not found in {norm_path!r}",
                    access_file=norm_path,
                    record_name=rec_name,
                )
            ],
        )

    field_err = _validate_access_record_fields(rec, ref_label)
    if field_err is not None:
        return (
            norm_path,
            rec_name,
            None,
            dev_ino,
            [_issue("contradiction", "access_file_invalid", ref_label, field_err, access_file=norm_path)],
            [],
        )

    src_c, src_u = _verify_record_source(
        rec,
        ref_label,
        repo_root,
        source_file_cache=source_file_cache,
        verified_sources=verified_sources,
        snapshot_registry=snapshot_registry,
        root_dev_ino=root_dev_ino,
    )
    return norm_path, rec_name, rec, dev_ino, src_c, src_u


# ---------------------------------------------------------------------------
# Main claim-level access verification entry point
# ---------------------------------------------------------------------------


def verify_access_bindings(
    claim: Any,
    ledger: Any,
    *,
    explicit_value_files: list[str],
    verified_value_files: set[str],
    checked_value_entries_by_file: dict[str, set[int]],
    failed_explicit_value_files: set[str],
    repo_root: Path,
    discover_value_file_candidates_fn: Callable[[Any, Any, set[str]], list[str]],
    map_crv_findings_fn: Callable[..., tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    prior_crv_findings_by_file: dict[str, list[dict[str, Any]]] | None = None,
    snapshot_registry: crv.SnapshotRegistry | None = None,
    root_dev_ino: tuple[int, int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify all ``claim.access_checks`` for one claim.

    Returns ``(access_bindings, extra_file_hashes, contradictions, unverified)``.
    Completely silent no-op when ``claim.access_checks`` is empty.
    """
    raw_checks = getattr(claim, "access_checks", None)
    if not isinstance(raw_checks, (list, tuple)) or not raw_checks:
        return [], {}, [], []

    access_cache: dict[str, dict[str, Any]] = {}
    extra_hashes: dict[str, str] = {}
    source_file_cache = crv._HashCache()
    verified_sources: dict[tuple[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}

    bindings: list[dict[str, Any]] = []
    all_contradictions: list[dict[str, Any]] = []
    all_unverified: list[dict[str, Any]] = []
    seen_claim_contras: set[tuple[str, str, str]] = set()
    seen_claim_unvs: set[tuple[str, str, str]] = set()

    def _record_claim_issues(contras: list[dict[str, Any]], unvs: list[dict[str, Any]]) -> None:
        for item in contras:
            key = (str(item.get("code")), str(item.get("target")), str(item.get("message")))
            if key not in seen_claim_contras:
                seen_claim_contras.add(key)
                all_contradictions.append(item)
        for item in unvs:
            key = (str(item.get("code")), str(item.get("target")), str(item.get("message")))
            if key not in seen_claim_unvs:
                seen_claim_unvs.add(key)
                all_unverified.append(item)

    # Snapshot which value entries were already checked upstream (by _verify_value_bindings /
    # _verify_markdown_bindings) so we propagate per-entry source verdicts to every dependent
    # count_equals_value binding WITHOUT duplicating claim-level findings.
    upstream_checked_entries: set[tuple[str, int]] = {
        (vrel, idx)
        for vrel, idxs in checked_value_entries_by_file.items()
        for idx in idxs
    }
    pending_value_source_checks: list[
        tuple[int, list[cmr.ValueEntryRecord], dict[str, list[Any]]]
    ] = []

    # Value-file loading cache shared across count_equals_value checks for this claim.
    loaded_vfile_cache: dict[str, tuple[dict[str, Any] | None, list[Any] | None, str | None, str | None]] = {}

    def _load_value_doc(vrel: str) -> tuple[dict[str, Any] | None, list[Any] | None, str | None, str | None]:
        if vrel in loaded_vfile_cache:
            return loaded_vfile_cache[vrel]
        vtext, vsha, _vident, _vparts, verr_kind, verr_detail = cmr.read_contained_utf8(
            vrel,
            repo_root,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        if vsha is not None:
            extra_hashes[vrel] = f"sha256:{vsha}"
        if verr_kind is not None or vtext is None:
            if verr_kind in ("unsafe", "invalid"):
                mapped_err = "unsafe"
            elif verr_kind == "unreadable" and vsha is not None:
                mapped_err = "json-invalid"
            else:
                mapped_err = verr_kind or "unreadable"
            out = (None, None, mapped_err, verr_detail)
            loaded_vfile_cache[vrel] = out
            return out
        try:
            vdoc = crv.load_json_strict_keys(vtext)
            if not isinstance(vdoc, dict):
                raise ValueError("root must be a JSON object")
            ventries = crv.number_entries(vdoc)
        except (ValueError, RecursionError) as exc:
            out = (None, None, "json-invalid", f"failed strict JSON validation ({exc})")
            loaded_vfile_cache[vrel] = out
            return out
        out = (vdoc, ventries, None, None)
        loaded_vfile_cache[vrel] = out
        return out

    # Pre-collect auto value candidates once if any count_equals_value omits value_file.
    _af, count_access_files, _exp_count_vfs, needs_auto_vfs = collect_access_check_paths(claim)
    auto_val_index: dict[str, list[cmr.ValueEntryRecord]] = {}
    auto_val_entries_by_file: dict[str, list[Any]] = {}
    auto_val_setup_contras: list[dict[str, Any]] = []
    auto_val_setup_unvs: list[dict[str, Any]] = []
    if needs_auto_vfs:
        cand_vfiles, unsafe_v = collect_access_auto_value_candidates(
            claim,
            ledger,
            count_access_files,
            repo_root,
            explicit_value_files=explicit_value_files,
            verified_value_files=verified_value_files,
            discover_value_file_candidates_fn=discover_value_file_candidates_fn,
            snapshot_registry=snapshot_registry,
            root_dev_ino=root_dev_ino,
        )
        for uf in unsafe_v:
            fp = str(uf.get("path") or "value_file")
            auto_val_setup_contras.append(
                _issue(
                    "contradiction",
                    "access_value_file_unsafe_path",
                    fp,
                    str(uf.get("message") or f"unsafe value file candidate {fp!r}"),
                    value_file=fp,
                )
            )
        auto_docs: list[tuple[str, dict[str, Any]]] = []
        for vrel in cand_vfiles:
            if vrel in failed_explicit_value_files:
                continue
            vdoc, ventries, verr_kind, verr_detail = _load_value_doc(vrel)
            if verr_kind == "missing":
                continue
            if verr_kind == "changed":
                auto_val_setup_contras.append(
                    _issue(
                        "contradiction",
                        "source_changed_during_verification",
                        vrel,
                        f"value file {vrel!r} referenced by access check changed during verification",
                        value_file=vrel,
                        source_path=vrel,
                    )
                )
                continue
            if verr_kind == "unsafe":
                auto_val_setup_contras.append(
                    _issue(
                        "contradiction",
                        "access_value_file_unsafe_path",
                        vrel,
                        f"value file {vrel!r} is unsafe ({verr_detail})",
                        value_file=vrel,
                    )
                )
                continue
            if verr_kind == "json-invalid":
                auto_val_setup_contras.append(
                    _issue(
                        "contradiction",
                        "value_file_invalid",
                        vrel,
                        f"value file {vrel!r} {verr_detail}",
                        value_file=vrel,
                    )
                )
                continue
            if verr_kind is not None or vdoc is None or ventries is None:
                auto_val_setup_unvs.append(
                    _issue(
                        "unverified",
                        "value_file_malformed",
                        vrel,
                        f"value file {vrel!r} is unreadable ({verr_detail or verr_kind})",
                        value_file=vrel,
                    )
                )
                continue
            auto_docs.append((vrel, vdoc))
            auto_val_entries_by_file[vrel] = ventries
        auto_val_index, idx_errors = cmr.build_value_index(auto_docs)
        for ie in idx_errors:
            fp = str(ie.get("path") or "value_file")
            auto_val_setup_contras.append(
                _issue(
                    "contradiction",
                    "value_file_invalid",
                    fp,
                    str(ie.get("message") or f"invalid value file {fp!r}"),
                    value_file=fp,
                )
            )
        _record_claim_issues(auto_val_setup_contras, auto_val_setup_unvs)

    for idx, chk in enumerate(raw_checks):
        chk_c: list[dict[str, Any]] = []
        chk_u: list[dict[str, Any]] = []
        if not isinstance(chk, dict):
            chk_c.append(
                _issue(
                    "contradiction",
                    "access_check_invalid",
                    f"access_checks[{idx}]",
                    "access_check entry must be a JSON object",
                )
            )
            all_contradictions.extend(chk_c)
            bindings.append({"index": idx, "kind": "invalid", "status": "contradiction", "issues": chk_c})
            continue

        kind = str(chk.get("kind") or "").strip().lower()
        if kind not in ACCESS_CHECK_KINDS:
            chk_c.append(
                _issue(
                    "contradiction",
                    "access_check_invalid",
                    f"access_checks[{idx}]",
                    f"unknown access_check kind {chk.get('kind')!r} (expected one of {ACCESS_CHECK_KINDS})",
                )
            )
            all_contradictions.extend(chk_c)
            bindings.append({"index": idx, "kind": kind or "invalid", "status": "contradiction", "issues": chk_c})
            continue

        if kind in ("same_set", "same_order"):
            raw_refs = chk.get("records")
            if not isinstance(raw_refs, (list, tuple)) or len(raw_refs) < 2:
                chk_c.append(
                    _issue(
                        "contradiction",
                        "access_check_invalid",
                        f"access_checks[{idx}]",
                        f"{kind} requires 'records' with at least 2 record references",
                    )
                )
            else:
                resolved: list[tuple[str, dict[str, Any]]] = []
                seen_keys: set[tuple[Any, ...]] = set()
                dup_ref = False
                for raw_ref in raw_refs:
                    npath, rname, rec, dev_ino, rc, ru = _resolve_access_ref(
                        raw_ref,
                        repo_root,
                        access_cache=access_cache,
                        extra_hashes=extra_hashes,
                        source_file_cache=source_file_cache,
                        verified_sources=verified_sources,
                        snapshot_registry=snapshot_registry,
                        root_dev_ino=root_dev_ino,
                    )
                    chk_c.extend(rc)
                    chk_u.extend(ru)
                    if npath is not None and rname is not None:
                        ref_key: tuple[Any, ...] = (
                            ("dev_ino", dev_ino, rname)
                            if dev_ino is not None
                            else ("path", npath, rname)
                        )
                        if ref_key in seen_keys:
                            dup_ref = True
                        seen_keys.add(ref_key)
                    if rec is not None and npath is not None and rname is not None:
                        resolved.append((f"{npath}#{rname}", rec))

                if dup_ref:
                    chk_c.append(
                        _issue(
                            "contradiction",
                            "access_check_invalid",
                            f"access_checks[{idx}]",
                            f"{kind} contains duplicate identical record references",
                        )
                    )

                # Always compare all resolved records so active disagreements are never hidden
                # behind another missing record in the same list.
                if len(resolved) >= 2:
                    first_label, first_rec = resolved[0]
                    axes = {r["axis"] for _lbl, r in resolved}
                    if len(axes) > 1:
                        detail = ", ".join(f"{lbl} ({r['axis']})" for lbl, r in resolved)
                        chk_c.append(
                            _issue(
                                "contradiction",
                                "access_axis_mismatch",
                                f"{first_label}..({len(resolved)})",
                                f"{kind}: records span different axes: {detail}",
                            )
                        )
                    else:
                        set_sigs = {
                            (r["id_set_sha256"], r["distinct"]) for _lbl, r in resolved
                        }
                        if len(set_sigs) > 1:
                            detail = ", ".join(
                                f"{lbl} (distinct={r['distinct']}, sha256={r['id_set_sha256'][:12]}...)"
                                for lbl, r in resolved
                            )
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "access_set_mismatch",
                                    f"{first_label}..({len(resolved)})",
                                    f"{kind}: ID sets disagree across records: {detail}",
                                )
                            )
                        elif kind == "same_order":
                            # Compare counts across ALL resolved records first so a proven length
                            # mismatch is never hidden when one record omits order_sha256.
                            counts = {r["count"] for _lbl, r in resolved}
                            if len(counts) > 1:
                                detail = ", ".join(
                                    f"{lbl} (count={r['count']})" for lbl, r in resolved
                                )
                                chk_c.append(
                                    _issue(
                                        "contradiction",
                                        "access_order_mismatch",
                                        f"{first_label}..({len(resolved)})",
                                        f"same_order: record counts disagree: {detail}",
                                    )
                                )
                            missing_ord = [
                                lbl for lbl, r in resolved if not r.get("order_sha256")
                            ]
                            for lbl in missing_ord:
                                chk_u.append(
                                    _issue(
                                        "unverified",
                                        "access_order_hash_missing",
                                        lbl,
                                        (
                                            f"same_order: {lbl} has no 'order_sha256'; "
                                            "re-record with ordered=True"
                                        ),
                                    )
                                )
                            with_ord = [
                                (lbl, r) for lbl, r in resolved if r.get("order_sha256")
                            ]
                            if len(with_ord) >= 2:
                                ord_hashes = {r["order_sha256"] for _lbl, r in with_ord}
                                if len(ord_hashes) > 1:
                                    detail = ", ".join(
                                        f"{lbl} (count={r['count']}, order_sha256={r['order_sha256'][:12]}...)"
                                        for lbl, r in with_ord
                                    )
                                    chk_c.append(
                                        _issue(
                                            "contradiction",
                                            "access_order_mismatch",
                                            f"{first_label}..({len(resolved)})",
                                            f"same_order: ID ordering disagrees: {detail}",
                                        )
                                    )
            target_desc = [str(r) for r in raw_refs] if isinstance(raw_refs, (list, tuple)) else []
            b_status = "contradiction" if chk_c else ("unverified" if chk_u else "verified")
            bindings.append({
                "index": idx,
                "kind": kind,
                "records": target_desc,
                "status": b_status,
                "issues": chk_c + chk_u,
            })

        elif kind == "count_equals_value":
            raw_ref = chk.get("record")
            raw_vkey = chk.get("value_key")
            raw_field = chk.get("field", "distinct")
            raw_vfile = chk.get("value_file")
            if not isinstance(raw_vkey, str) or not raw_vkey.strip():
                chk_c.append(
                    _issue(
                        "contradiction",
                        "access_check_invalid",
                        f"access_checks[{idx}]",
                        "count_equals_value requires a non-empty string 'value_key'",
                    )
                )
            elif not isinstance(raw_field, str) or raw_field not in ACCESS_COUNT_FIELDS:
                chk_c.append(
                    _issue(
                        "contradiction",
                        "access_check_invalid",
                        f"access_checks[{idx}]",
                        f"count_equals_value 'field' must be one of {ACCESS_COUNT_FIELDS} (got {raw_field!r})",
                    )
                )
            else:
                vkey = raw_vkey.strip()
                npath, rname, rec, _dev_ino, rc, ru = _resolve_access_ref(
                    raw_ref,
                    repo_root,
                    access_cache=access_cache,
                    extra_hashes=extra_hashes,
                    source_file_cache=source_file_cache,
                    verified_sources=verified_sources,
                    snapshot_registry=snapshot_registry,
                    root_dev_ino=root_dev_ino,
                )
                chk_c.extend(rc)
                chk_u.extend(ru)
                ref_label = f"{npath}#{rname}" if (npath and rname) else _safe_utf8_diag(raw_ref)

                # Track issues from upstream-checked value entries so they affect this binding's
                # machine-readable status without being duplicated into claim-level issues.
                binding_only_c: list[dict[str, Any]] = []
                binding_only_u: list[dict[str, Any]] = []

                # Resolve value_key from explicit value_file or claim's auto-discovered value index.
                val_index: dict[str, list[cmr.ValueEntryRecord]] | None = None
                entries_by_file: dict[str, list[Any]] = {}
                if isinstance(raw_vfile, str) and raw_vfile.strip():
                    norm_vf = _normalize_repo_rel_posix(raw_vfile)
                    if norm_vf is None:
                        chk_c.append(
                            _issue(
                                "contradiction",
                                "access_value_file_unsafe_path",
                                _safe_utf8_diag(raw_vfile),
                                f"count_equals_value: value_file {raw_vfile!r} is not a safe repo-relative path",
                                value_file=_safe_utf8_diag(raw_vfile),
                            )
                        )
                    elif norm_vf in failed_explicit_value_files:
                        # Already flagged as contradiction by _verify_value_bindings; ensure
                        # this check itself reflects contradiction without duplicating claim issues.
                        binding_only_c.append(
                            _issue(
                                "contradiction",
                                "access_value_file_failed",
                                f"{norm_vf}#{vkey}",
                                f"count_equals_value: value_file {norm_vf!r} failed validation",
                                value_file=norm_vf,
                            )
                        )
                    else:
                        vdoc, ventries, verr_kind, verr_detail = _load_value_doc(norm_vf)
                        if verr_kind == "missing":
                            chk_u.append(
                                _issue(
                                    "unverified",
                                    "access_value_file_missing",
                                    f"{norm_vf}#{vkey}",
                                    f"count_equals_value: value_file {norm_vf!r} does not exist",
                                    value_file=norm_vf,
                                )
                            )
                        elif verr_kind == "changed":
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "source_changed_during_verification",
                                    norm_vf,
                                    f"count_equals_value: value_file {norm_vf!r} changed during verification",
                                    value_file=norm_vf,
                                    source_path=norm_vf,
                                )
                            )
                        elif verr_kind == "unsafe":
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "access_value_file_unsafe_path",
                                    norm_vf,
                                    f"count_equals_value: value_file {norm_vf!r} is unsafe ({verr_detail})",
                                    value_file=norm_vf,
                                )
                            )
                        elif verr_kind == "json-invalid":
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "value_file_invalid",
                                    norm_vf,
                                    f"count_equals_value: value_file {norm_vf!r} {verr_detail}",
                                    value_file=norm_vf,
                                )
                            )
                        elif verr_kind is not None or vdoc is None or ventries is None:
                            chk_u.append(
                                _issue(
                                    "unverified",
                                    "access_value_file_unreadable",
                                    norm_vf,
                                    f"count_equals_value: value_file {norm_vf!r} is unreadable ({verr_detail or verr_kind})",
                                    value_file=norm_vf,
                                )
                            )
                        else:
                            idx_one, idx_errs = cmr.build_value_index([(norm_vf, vdoc)])
                            for ie in idx_errs:
                                chk_c.append(
                                    _issue(
                                        "contradiction",
                                        "value_file_invalid",
                                        norm_vf,
                                        str(ie.get("message") or f"invalid value file {norm_vf!r}"),
                                        value_file=norm_vf,
                                    )
                                )
                            val_index = idx_one
                            entries_by_file = {norm_vf: ventries}
                else:
                    val_index = auto_val_index
                    entries_by_file = auto_val_entries_by_file
                    # Propagate automatic value-index discovery/indexing failures into this
                    # dependent binding's status so machine-readable results cannot certify
                    # a value selected from a corrupted automatic index.
                    binding_only_c.extend(auto_val_setup_contras)
                    binding_only_u.extend(auto_val_setup_unvs)

                deferred_agreeing: list[cmr.ValueEntryRecord] | None = None
                if val_index is not None:
                    agreeing, _u, _p, resolve_err = cmr._resolve_value_key(vkey, val_index)
                    if resolve_err == "md-unknown-key":
                        chk_u.append(
                            _issue(
                                "unverified",
                                "access_value_key_missing",
                                f"{ref_label}=={vkey}",
                                f"count_equals_value: registered value key {vkey!r} was not found",
                                value_key=vkey,
                            )
                        )
                    elif resolve_err == "md-ambiguous-key":
                        chk_c.append(
                            _issue(
                                "contradiction",
                                "access_value_key_ambiguous",
                                f"{ref_label}=={vkey}",
                                (
                                    f"count_equals_value: registered value key {vkey!r} resolves "
                                    "to conflicting definitions across value files"
                                ),
                                value_key=vkey,
                            )
                        )
                    elif agreeing:
                        deferred_agreeing = agreeing
                        val = agreeing[0].value
                        if isinstance(val, bool) or not isinstance(val, int):
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "access_count_value_not_int",
                                    f"{ref_label}=={vkey}",
                                    (
                                        f"count_equals_value: value key {vkey!r} is "
                                        f"{type(val).__name__} ({val!r}), expected integer"
                                    ),
                                    value_key=vkey,
                                )
                            )
                        elif rec is not None:
                            rec_count = rec[raw_field]
                            if val != rec_count:
                                chk_c.append(
                                    _issue(
                                        "contradiction",
                                        "access_count_value_mismatch",
                                        f"{ref_label}=={vkey}",
                                        (
                                            f"count_equals_value: {ref_label}.{raw_field}={rec_count} "
                                            f"disagrees with registered {vkey}={val}"
                                        ),
                                        value_key=vkey,
                                        record_count=rec_count,
                                        registered_value=val,
                                    )
                                )

            all_bind_c = chk_c + (binding_only_c if isinstance(raw_vkey, str) and raw_vkey.strip() and isinstance(raw_field, str) and raw_field in ACCESS_COUNT_FIELDS else [])
            all_bind_u = chk_u + (binding_only_u if isinstance(raw_vkey, str) and raw_vkey.strip() and isinstance(raw_field, str) and raw_field in ACCESS_COUNT_FIELDS else [])
            b_status = "contradiction" if all_bind_c else ("unverified" if all_bind_u else "verified")
            bind_pos = len(bindings)
            bindings.append({
                "index": idx,
                "kind": kind,
                "record": str(raw_ref) if raw_ref is not None else "",
                "value_key": str(raw_vkey) if raw_vkey is not None else "",
                "field": str(raw_field),
                "status": b_status,
                "issues": all_bind_c + all_bind_u,
            })
            if (
                isinstance(raw_vkey, str)
                and raw_vkey.strip()
                and isinstance(raw_field, str)
                and raw_field in ACCESS_COUNT_FIELDS
                and deferred_agreeing
            ):
                pending_value_source_checks.append((bind_pos, deferred_agreeing, entries_by_file))

        elif kind == "disjoint_certified":
            raw_left = chk.get("left")
            raw_right = chk.get("right")
            raw_att_file = chk.get("attestation_file")

            l_path, l_name, l_rec, l_dev_ino, lc, lu = _resolve_access_ref(
                raw_left,
                repo_root,
                access_cache=access_cache,
                extra_hashes=extra_hashes,
                source_file_cache=source_file_cache,
                verified_sources=verified_sources,
                snapshot_registry=snapshot_registry,
                root_dev_ino=root_dev_ino,
            )
            r_path, r_name, r_rec, r_dev_ino, rc, ru = _resolve_access_ref(
                raw_right,
                repo_root,
                access_cache=access_cache,
                extra_hashes=extra_hashes,
                source_file_cache=source_file_cache,
                verified_sources=verified_sources,
                snapshot_registry=snapshot_registry,
                root_dev_ino=root_dev_ino,
            )
            chk_c.extend(lc)
            chk_u.extend(lu)
            chk_c.extend(rc)
            chk_u.extend(ru)

            pair_label = (
                f"{l_path}#{l_name} vs {r_path}#{r_name}"
                if (l_path and l_name and r_path and r_name)
                else f"{_safe_utf8_diag(raw_left)} vs {_safe_utf8_diag(raw_right)}"
            )

            # Eagerly load any explicit attestation_file so extra_hashes matches
            # discover_access_check_files_for_claim() even if left/right is missing,
            # and unsafe/malformed attestation files are never hidden.
            explicit_att_res: dict[str, Any] | None = None
            att_file_error = False
            if isinstance(raw_att_file, str) and raw_att_file.strip():
                explicit_att_res = _load_access_file(
                    raw_att_file,
                    repo_root,
                    cache=access_cache,
                    extra_hashes=extra_hashes,
                    snapshot_registry=snapshot_registry,
                    root_dev_ino=root_dev_ino,
                )
                if explicit_att_res["status"] != "ok":
                    att_file_error = True
                    a_code = explicit_att_res["code"]
                    a_detail = explicit_att_res["detail"]
                    a_path = explicit_att_res["path"]
                    if explicit_att_res["status"] in ("missing", "unreadable"):
                        chk_u.append(
                            _issue(
                                "unverified",
                                a_code,
                                a_path,
                                a_detail,
                                access_file=a_path,
                            )
                        )
                    else:
                        a_extra: dict[str, Any] = {"access_file": a_path}
                        if explicit_att_res["status"] == "changed":
                            a_extra["source_path"] = a_path
                        chk_c.append(
                            _issue(
                                "contradiction",
                                a_code,
                                a_path,
                                a_detail,
                                **a_extra,
                            )
                        )

            same_physical_ref = False
            if l_path and l_name and r_path and r_name:
                l_id_key: tuple[Any, ...] = (
                    ("dev_ino", l_dev_ino, l_name)
                    if l_dev_ino is not None
                    else ("path", l_path, l_name)
                )
                r_id_key: tuple[Any, ...] = (
                    ("dev_ino", r_dev_ino, r_name)
                    if r_dev_ino is not None
                    else ("path", r_path, r_name)
                )
                same_physical_ref = l_id_key == r_id_key

            def _collect_search_docs() -> list[dict[str, Any]]:
                out_docs: list[dict[str, Any]] = []
                if explicit_att_res is not None:
                    if explicit_att_res["status"] == "ok":
                        out_docs.append(explicit_att_res)
                    return out_docs
                seen_doc_keys: set[tuple[Any, ...]] = set()
                for cand_p in (l_path, r_path):
                    if not cand_p:
                        continue
                    doc_r = access_cache.get(cand_p)
                    if not doc_r or doc_r["status"] != "ok":
                        continue
                    d_ino = doc_r.get("dev_ino")
                    d_key: tuple[Any, ...] = ("dev_ino", d_ino) if d_ino is not None else ("path", cand_p)
                    if d_key not in seen_doc_keys:
                        seen_doc_keys.add(d_key)
                        out_docs.append(doc_r)
                return out_docs

            if same_physical_ref:
                chk_c.append(
                    _issue(
                        "contradiction",
                        "access_check_invalid",
                        pair_label,
                        "disjoint_certified: 'left' and 'right' refer to the exact same record",
                    )
                )
            elif l_rec is not None and r_rec is not None:
                if l_rec["axis"] != r_rec["axis"]:
                    chk_c.append(
                        _issue(
                            "contradiction",
                            "access_axis_mismatch",
                            pair_label,
                            (
                                f"disjoint_certified: axis mismatch "
                                f"({l_rec['axis']} vs {r_rec['axis']})"
                            ),
                        )
                    )
                else:
                    axis = l_rec["axis"]
                    identical_nonempty = (
                        l_rec["id_set_sha256"] == r_rec["id_set_sha256"]
                        and (l_rec["distinct"] > 0 or r_rec["distinct"] > 0)
                    )
                    if identical_nonempty:
                        chk_c.append(
                            _issue(
                                "contradiction",
                                "access_disjoint_overlap",
                                pair_label,
                                (
                                    f"disjoint_certified: {l_name!r} and {r_name!r} have identical "
                                    f"nonempty id_set_sha256 (distinct={l_rec['distinct']}), so "
                                    "their intersection cannot be empty"
                                ),
                                overlap_count=l_rec["distinct"],
                            )
                        )
                    search_docs = _collect_search_docs()
                    if not att_file_error:
                        assert l_name is not None and r_name is not None
                        if l_name == r_name:
                            chk_u.append(
                                _issue(
                                    "unverified",
                                    "access_disjoint_missing",
                                    pair_label,
                                    (
                                        f"disjoint_certified: left and right share record name "
                                        f"{l_name!r}; use distinct names when calling record_disjoint()"
                                    ),
                                )
                            )
                        else:
                            pkey = _disjoint_pair_key(axis, l_name, r_name)
                            matched: list[tuple[str, dict[str, Any]]] = []
                            for sdoc in search_docs:
                                dentry = sdoc["disjoint"].get(pkey)
                                if dentry is not None:
                                    matched.append((sdoc["path"], dentry))
                            if not matched:
                                chk_u.append(
                                    _issue(
                                        "unverified",
                                        "access_disjoint_missing",
                                        pair_label,
                                        (
                                            f"disjoint_certified: no record_disjoint({l_name!r}, "
                                            f"{r_name!r}, axis={axis!r}) attestation found"
                                        ),
                                    )
                                )
                            else:
                                normalized_atts: list[tuple[str, tuple[Any, ...]]] = []
                                invalid_att = False
                                for att_path, dentry in matched:
                                    d_err = _validate_disjoint_entry_fields(
                                        dentry, f"{att_path}:disjoint({l_name},{r_name})"
                                    )
                                    if d_err is not None:
                                        invalid_att = True
                                        chk_c.append(
                                            _issue(
                                                "contradiction",
                                                "access_file_invalid",
                                                pair_label,
                                                d_err,
                                                access_file=att_path,
                                            )
                                        )
                                        continue
                                    if dentry["left"] == l_name and dentry["right"] == r_name:
                                        att_sig = (
                                            axis,
                                            dentry["left_id_set_sha256"],
                                            dentry["left_distinct"],
                                            dentry["right_id_set_sha256"],
                                            dentry["right_distinct"],
                                            dentry["overlap_count"],
                                        )
                                    else:
                                        att_sig = (
                                            axis,
                                            dentry["right_id_set_sha256"],
                                            dentry["right_distinct"],
                                            dentry["left_id_set_sha256"],
                                            dentry["left_distinct"],
                                            dentry["overlap_count"],
                                        )
                                    normalized_atts.append((att_path, att_sig))

                                if not invalid_att and normalized_atts:
                                    unique_sigs = {sig for _p, sig in normalized_atts}
                                    if len(unique_sigs) > 1:
                                        files_str = ", ".join(p for p, _s in normalized_atts)
                                        chk_c.append(
                                            _issue(
                                                "contradiction",
                                                "access_disjoint_ambiguous",
                                                pair_label,
                                                (
                                                    f"disjoint_certified: conflicting disjoint attestations "
                                                    f"for ({l_name!r}, {r_name!r}) across {files_str}"
                                                ),
                                            )
                                        )
                                    else:
                                        _ap, (
                                            _ax,
                                            att_l_sha,
                                            att_l_dist,
                                            att_r_sha,
                                            att_r_dist,
                                            overlap_count,
                                        ) = normalized_atts[0]
                                        if (
                                            att_l_sha != l_rec["id_set_sha256"]
                                            or att_l_dist != l_rec["distinct"]
                                            or att_r_sha != r_rec["id_set_sha256"]
                                            or att_r_dist != r_rec["distinct"]
                                        ):
                                            chk_c.append(
                                                _issue(
                                                    "contradiction",
                                                    "access_disjoint_stale_attestation",
                                                    pair_label,
                                                    (
                                                        f"disjoint_certified: attestation for "
                                                        f"({l_name!r}, {r_name!r}) does not match "
                                                        "current record_ids fingerprints; rerun split "
                                                        "and call record_disjoint()"
                                                    ),
                                                )
                                            )
                                        if overlap_count > 0 and not identical_nonempty:
                                            chk_c.append(
                                                _issue(
                                                    "contradiction",
                                                    "access_disjoint_overlap",
                                                    pair_label,
                                                    (
                                                        f"disjoint_certified: {l_name!r} and {r_name!r} "
                                                        f"overlap on {overlap_count} {axis}(s) (expected 0)"
                                                    ),
                                                    overlap_count=overlap_count,
                                                )
                                            )
            elif not att_file_error and l_name and r_name and l_name != r_name:
                # Even when one or both record_ids entries are missing, inspect any matching
                # disjoint attestation so a positive recorded overlap (or stale resolved side)
                # is surfaced as a blocking contradiction instead of being hidden behind unverified.
                search_docs = _collect_search_docs()
                if l_rec is not None:
                    cand_axes: tuple[str, ...] = (l_rec["axis"],)
                elif r_rec is not None:
                    cand_axes = (r_rec["axis"],)
                else:
                    cand_axes = ("row", "feature")
                for c_axis in cand_axes:
                    pkey = _disjoint_pair_key(c_axis, l_name, r_name)
                    partial_atts: list[tuple[str, tuple[Any, ...]]] = []
                    for sdoc in search_docs:
                        dentry = sdoc["disjoint"].get(pkey)
                        if dentry is None:
                            continue
                        att_path = sdoc["path"]
                        d_err = _validate_disjoint_entry_fields(
                            dentry, f"{att_path}:disjoint({l_name},{r_name})"
                        )
                        if d_err is not None:
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "access_file_invalid",
                                    pair_label,
                                    d_err,
                                    access_file=att_path,
                                )
                            )
                            continue
                        if dentry["left"] == l_name and dentry["right"] == r_name:
                            att_l_sha, att_l_dist = dentry["left_id_set_sha256"], dentry["left_distinct"]
                            att_r_sha, att_r_dist = dentry["right_id_set_sha256"], dentry["right_distinct"]
                        else:
                            att_l_sha, att_l_dist = dentry["right_id_set_sha256"], dentry["right_distinct"]
                            att_r_sha, att_r_dist = dentry["left_id_set_sha256"], dentry["left_distinct"]
                        overlap_count = dentry["overlap_count"]
                        partial_atts.append(
                            (att_path, (c_axis, att_l_sha, att_l_dist, att_r_sha, att_r_dist, overlap_count))
                        )
                        if (
                            (l_rec is not None and (att_l_sha != l_rec["id_set_sha256"] or att_l_dist != l_rec["distinct"]))
                            or (r_rec is not None and (att_r_sha != r_rec["id_set_sha256"] or att_r_dist != r_rec["distinct"]))
                        ):
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "access_disjoint_stale_attestation",
                                    pair_label,
                                    (
                                        f"disjoint_certified: attestation for ({l_name!r}, {r_name!r}) "
                                        "disagrees with resolved record_ids fingerprint"
                                    ),
                                )
                            )
                        if overlap_count > 0:
                            chk_c.append(
                                _issue(
                                    "contradiction",
                                    "access_disjoint_overlap",
                                    pair_label,
                                    (
                                        f"disjoint_certified: {l_name!r} and {r_name!r} "
                                        f"overlap on {overlap_count} {c_axis}(s) (expected 0)"
                                    ),
                                    overlap_count=overlap_count,
                                )
                            )
                    if len({sig for _p, sig in partial_atts}) > 1:
                        files_str = ", ".join(p for p, _s in partial_atts)
                        chk_c.append(
                            _issue(
                                "contradiction",
                                "access_disjoint_ambiguous",
                                pair_label,
                                (
                                    f"disjoint_certified: conflicting disjoint attestations "
                                    f"for ({l_name!r}, {r_name!r}) across {files_str}"
                                ),
                            )
                        )

            b_status = "contradiction" if chk_c else ("unverified" if chk_u else "verified")
            bindings.append({
                "index": idx,
                "kind": kind,
                "left": str(raw_left) if raw_left is not None else "",
                "right": str(raw_right) if raw_right is not None else "",
                "status": b_status,
                "issues": chk_c + chk_u,
            })

        _record_claim_issues(chk_c, chk_u)

    # Batch backing-source verification across all count_equals_value checks so multiple
    # counts backed by the same CSV/JSON file hash and parse that file only once, while
    # reusing prior upstream findings with zero redundant reads.
    if pending_value_source_checks:
        entry_source_outcomes: dict[tuple[str, int], tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
        batch_by_file: dict[str, list[tuple[cmr.ValueEntryRecord, Any]]] = {}
        seen_batch_keys: set[tuple[str, int]] = set()
        for _bpos, agreeing, e_by_file in pending_value_source_checks:
            for vrec in agreeing:
                ekey = (vrec.source_file, vrec.entry_index)
                if ekey in entry_source_outcomes or ekey in seen_batch_keys:
                    continue
                if ekey in upstream_checked_entries and prior_crv_findings_by_file is not None:
                    prior_all = prior_crv_findings_by_file.get(vrec.source_file, [])
                    matched_f = [
                        f for f in prior_all if f.get("id") in (vrec.key, vrec.full_id)
                    ]
                    entry_source_outcomes[ekey] = map_crv_findings_fn(
                        matched_f, value_file_label=vrec.source_file
                    )
                    continue
                seen_batch_keys.add(ekey)
                elist = e_by_file.get(vrec.source_file, [])
                if 0 <= vrec.entry_index < len(elist):
                    batch_by_file.setdefault(vrec.source_file, []).append(
                        (vrec, elist[vrec.entry_index])
                    )
                else:
                    entry_source_outcomes[ekey] = ([], [])

        for vf_label, items in batch_by_file.items():
            entries_batch = [raw_e for _vrec, raw_e in items]
            src_findings = crv.check_numbers(
                entries_batch,
                repo_root,
                explain=False,
                snapshot_registry=snapshot_registry,
            )
            for vrec, _raw_e in items:
                ekey = (vf_label, vrec.entry_index)
                matched_f = [
                    f for f in src_findings if f.get("id") in (vrec.key, vrec.full_id)
                ]
                entry_source_outcomes[ekey] = map_crv_findings_fn(
                    matched_f, value_file_label=vf_label
                )
                checked_value_entries_by_file.setdefault(vf_label, set()).add(vrec.entry_index)

        for bpos, agreeing, _e_by_file in pending_value_source_checks:
            brec = bindings[bpos]
            b_extra_c: list[dict[str, Any]] = []
            b_extra_u: list[dict[str, Any]] = []
            for vrec in agreeing:
                ekey = (vrec.source_file, vrec.entry_index)
                c_src, u_src = entry_source_outcomes.get(ekey, ([], []))
                b_extra_c.extend(c_src)
                b_extra_u.extend(u_src)
                if ekey not in upstream_checked_entries:
                    _record_claim_issues(c_src, u_src)
            if b_extra_c or b_extra_u:
                brec["issues"].extend(b_extra_c)
                brec["issues"].extend(b_extra_u)
                if b_extra_c:
                    brec["status"] = "contradiction"
                elif brec["status"] == "verified" and b_extra_u:
                    brec["status"] = "unverified"

    return bindings, dict(sorted(extra_hashes.items())), all_contradictions, all_unverified
