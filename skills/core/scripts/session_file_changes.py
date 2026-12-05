#!/usr/bin/env python3
"""Snapshot and report repository changes made during one Mycelium session.

The Stop hook cannot treat the current ``git status`` as a session delta: a
repository may already contain uncommitted or untracked work when Codex starts.
SessionStart therefore records the dirty-state metadata and HEAD revision, and
Stop compares the current state against that baseline.  Explicit activity paths
are included even when the file was subsequently removed (for example, a
create/delete ``apply_patch`` probe).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat as stat_module
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from mycelium_locks import (  # noqa: E402
    LockError,
    atomic_write_text,
    durable_path_lock,
    path_has_symlink_component,
)

SCHEMA_VERSION = 3
# Schema 2 baselines (a content hash for every dirty and untracked file) are
# still read, so a transaction opened by the previous runtime keeps its precise
# accounting after an upgrade. Schema 3 records metadata for every path and a
# content hash only for a bounded, deterministic subset; earlier runtimes reject
# it and use their documented timestamp fallback, which keeps rollback safe.
SUPPORTED_SCHEMA_VERSIONS = (2, 3)
# A path whose metadata changed this close to the snapshot may change again
# inside one timestamp granule (HFS+ keeps whole seconds) without moving its
# ctime, so its content is fingerprinted rather than trusted to metadata.
RACY_MARGIN_NS = 2_000_000_000
# Reading every untracked byte made SessionStart and Stop exceed their host
# timeouts on large output trees. Content hashing is therefore bounded. A path
# whose ctime or inode moved and that cannot be verified within the bound is
# reported as changed (so a metadata-only touch of an unhashed file costs a
# redundant reminder); a write that moves no timestamp outside the fingerprinted
# set is not seen.
# Each budget can be overridden by the environment variable of the same name
# prefixed with MYCELIUM_ (a non-negative decimal integer of at most 18 digits).
SNAPSHOT_CONTENT_BUDGET_FILES = 20_000
SNAPSHOT_CONTENT_BUDGET_BYTES = 256 * 1024 * 1024
# Stop re-reads every fingerprinted file it can afford, not only the ones whose
# metadata moved: some writes move no timestamp at all (FAT and exFAT mirror
# ctime from mtime; shared mmap stores may never touch either). Keeping these
# at least as large as the snapshot budgets lets Stop re-verify the whole
# fingerprinted set.
COLLECT_CONTENT_BUDGET_FILES = 20_000
COLLECT_CONTENT_BUDGET_BYTES = 256 * 1024 * 1024
# Listing every untracked file (``--untracked-files=all``) made SessionStart
# and Stop walk whole generated trees. Untracked directories are expanded only
# while they hold at most UNTRACKED_DIR_FILE_CAP files and the expanded total
# stays within UNTRACKED_TOTAL_FILE_CAP; loose untracked files in one tracked
# directory obey the same caps. A capped directory is recorded once in the
# snapshot's ``overflow_dirs`` and reported as that directory when it appears,
# disappears or (for a per-directory cap) shrinks back under the cap. Changes
# inside it are still seen through activity records, tracked paths and staging.
# Both caps take a MYCELIUM_-prefixed environment override like the budgets.
UNTRACKED_DIR_FILE_CAP = 500
UNTRACKED_TOTAL_FILE_CAP = 2_000
LIVING_FILES = ("learnings.md", "decisions.md", "conventions.md")


def _run_git(repo_root: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args],
        check=False,
        capture_output=True,
    )
    return result.stdout if result.returncode == 0 else b""


def _head(repo_root: Path) -> str | None:
    value = _run_git(repo_root, "rev-parse", "--verify", "HEAD").decode(
        "ascii", errors="ignore"
    ).strip()
    return value or None


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "merge-base",
            "--is-ancestor",
            ancestor,
            descendant,
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _metadata(repo_root: Path, relative_path: str) -> dict[str, Any] | None:
    """Return the cheap identity of one path; reading its bytes is separate.

    ``utime`` can restore mtime after a same-size rewrite, but on ordinary
    filesystems nothing short of changing the clock restores ctime, and an
    atomic replacement changes the inode. Those two fields let unchanged files
    be proven unchanged without reading them. Two kinds of write move neither
    field: FAT and exFAT report ctime as a copy of mtime, and stores through a
    shared mmap may never update either timestamp. Stop therefore also
    re-reads the fingerprinted files it can afford; outside that set such a
    write goes unseen.
    """
    try:
        stat = (repo_root / relative_path).lstat()
    except OSError:
        return None
    return {
        "mode": stat.st_mode,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "ctime_ns": stat.st_ctime_ns,
        "ino": stat.st_ino,
    }


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    # The length cap keeps every interpreter on the same answer: some have no
    # limit on int() digits, others raise ValueError past 4300 (3.11+, and the
    # 3.9.14 / 3.10.7 security releases).
    if raw is None or not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        return default
    return int(raw)


def _decode_path(raw: bytes) -> str:
    return os.fsdecode(raw)


def _decode_paths(payload: bytes) -> set[str]:
    return {_decode_path(raw) for raw in payload.split(b"\0") if raw}


def _head_reflog(repo_root: Path) -> list[tuple[str, str]] | None:
    exists = subprocess.run(
        ["git", "-C", str(repo_root), "reflog", "exists", "HEAD"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if exists.returncode != 0:
        return None
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "reflog",
            "show",
            "--format=%H%x00%gs",
        ],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    payload = result.stdout
    records: list[tuple[str, str]] = []
    for record in payload.splitlines():
        raw_oid, separator, raw_action = record.partition(b"\0")
        oid = raw_oid.decode("ascii", errors="ignore").strip()
        if separator and oid:
            records.append((oid, os.fsdecode(raw_action)))
    return records


_REFLOG_CONTENT_ACTIONS = (
    "commit:",
    "commit (initial):",
    "commit (amend):",
    "commit (merge):",
    "merge ",
    "merge:",
    "cherry-pick:",
    "revert:",
    "rebase (pick):",
    "rebase (reword):",
    "rebase (edit):",
    "rebase (squash):",
    "rebase (fixup):",
    "rebase (continue):",
)


def _session_reflog_change_paths(
    repo_root: Path,
    baseline_head: str,
    baseline_reflog_entries: int,
    *,
    foreign_commits: frozenset[str] = frozenset(),
) -> set[str] | None:
    """Replay content-producing HEAD transitions after the snapshot.

    Reflog entries are newest-first. Comparing each commit-like transition to
    the HEAD immediately before it captures the actual session delta: an amend
    excludes unchanged historical paths, while a normal commit that restores
    baseline content remains visible. Checkout and rebase bookkeeping update
    the prior HEAD but do not themselves claim historical paths as session work;
    content-producing rebase actions do.
    ``None`` asks callers to use the legacy timestamp fallback when the reflog
    was pruned or cannot be aligned with the snapshot.
    """
    records = _head_reflog(repo_root)
    if records is None:
        return None
    if len(records) < baseline_reflog_entries:
        return None
    new_entry_count = len(records) - baseline_reflog_entries
    session_records = list(reversed(records[:new_entry_count]))
    previous_head = baseline_head
    changed: set[str] = set()
    for current_head, action in session_records:
        if action.startswith(_REFLOG_CONTENT_ACTIONS) and current_head not in foreign_commits:
            changed.update(
                _decode_paths(
                    _run_git(
                        repo_root,
                        "diff",
                        "--no-renames",
                        "--name-only",
                        "-z",
                        previous_head,
                        current_head,
                    )
                )
            )
        previous_head = current_head
    return changed


def _parse_porcelain_records(payload: bytes) -> list[tuple[str, str, str | None]]:
    """Split ``git status --porcelain=v1 -z`` output into (status, path, previous)."""
    fields = payload.split(b"\0")
    records: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if not record or len(record) < 4:
            continue
        status = record[:2].decode("ascii", errors="replace")
        path = _decode_path(record[3:])
        previous_path = None
        if "R" in status or "C" in status:
            if index < len(fields) and fields[index]:
                previous_path = _decode_path(fields[index])
                index += 1
        records.append((status, path, previous_path))
    return records


_IGNORED_RUNTIME_DIRS = frozenset({".mycelium", ".claude", ".codex"})
_OVERFLOW_SKIP_DIRS = _IGNORED_RUNTIME_DIRS | frozenset({".git", ".living"})

WRITE_ATTRIBUTION_VERSION = 1
WRITE_ATTRIBUTION_MAX_FILES = 1500
WRITE_ATTRIBUTION_MAX_COMMITS = 500
WRITE_ATTRIBUTION_TTL_NS = 24 * 60 * 60 * 1_000_000_000
WRITE_ATTRIBUTION_MAX_READ_BYTES = 4 * 1024 * 1024
_SAFE_ATTR_ID = re.compile(r"^[A-Za-z0-9._-]{1,200}$")


def _is_ignored_runtime_path(path: str) -> bool:
    """Return True if ``path`` is or lies inside any provider runtime dir."""
    return any(part in _IGNORED_RUNTIME_DIRS for part in path.rstrip("/").split("/"))


_is_mycelium_path = _is_ignored_runtime_path


def _count_untracked_dir(full_dir: Path, limit: int) -> int | None:
    """Return the number of non-directory entries if it is at most ``limit``, else None."""
    count = 0
    stack = [str(full_dir)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as listing:
                for entry in listing:
                    if entry.name in _OVERFLOW_SKIP_DIRS:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if os.path.lexists(os.path.join(entry.path, ".git")):
                            continue
                        stack.append(entry.path)
                    else:
                        count += 1
                        if count > limit:
                            return None
        except OSError:
            return None
    return count


def _bounded_dir_summary(full_dir: Path, limit: int) -> dict[str, Any]:
    """Return a deterministic, O(limit) metadata-only digest for an overflow directory."""
    cap = max(0, int(limit))
    op_cap = max(cap * 4, 2000)
    visited = 0
    ops = 0
    truncated = False
    digest = hashlib.sha256()
    root_str = str(full_dir)
    root_prefix = root_str if root_str.endswith(os.sep) else root_str + os.sep
    stack = [root_str]

    while stack and not truncated:
        current = stack.pop()
        try:
            with os.scandir(current) as listing:
                children = sorted(listing, key=lambda e: e.name)
        except OSError:
            return {"error": True}

        subdirs: list[str] = []
        for entry in children:
            if entry.name in _OVERFLOW_SKIP_DIRS:
                continue
            rel = (
                entry.path[len(root_prefix):]
                if entry.path.startswith(root_prefix)
                else entry.name
            )
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                st = entry.stat(follow_symlinks=False)
            except OSError:
                return {"error": True}

            if is_dir:
                if os.path.lexists(os.path.join(entry.path, ".git")):
                    continue
                ops += 1
                if ops > op_cap:
                    truncated = True
                    break
                digest.update(
                    f"d\0{rel}\0{st.st_mode}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\0{st.st_ino}\n".encode(
                        "utf-8", errors="surrogateescape"
                    )
                )
                subdirs.append(entry.path)
            else:
                if visited >= cap:
                    truncated = True
                    break
                visited += 1
                ops += 1
                digest.update(
                    f"f\0{rel}\0{st.st_mode}\0{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\0{st.st_ino}\n".encode(
                        "utf-8", errors="surrogateescape"
                    )
                )
        for sd in reversed(subdirs):
            stack.append(sd)

    return {
        "visited": visited,
        "truncated": truncated,
        "digest": digest.hexdigest(),
    }


def _bounded_paths_summary(
    repo_root: Path, paths: list[str], limit: int
) -> dict[str, Any]:
    """Return a deterministic, O(limit) metadata-only digest for loose-dir paths."""
    ordered = sorted(paths)
    cap = max(0, int(limit))
    digest = hashlib.sha256()
    for rel in ordered[:cap]:
        try:
            st = (repo_root / rel).lstat()
        except OSError:
            return {"error": True}
        digest.update(
            f"f\0{rel}\0{st.st_mode}\0{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\0{st.st_ino}\n".encode(
                "utf-8", errors="surrogateescape"
            )
        )
    return {
        "entry_count": len(ordered),
        "truncated": len(ordered) > cap,
        "digest": digest.hexdigest(),
    }


def _overflow_changed(before: Any, after: Any) -> bool:
    """Return True if a shared overflow_dirs entry changed between baseline and current."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return True
    b_stat = before.get("stat")
    a_stat = after.get("stat")
    if not isinstance(b_stat, dict) or not isinstance(a_stat, dict):
        return True
    # Tracked-file operations (e.g., `git checkout` or atomic writes) touch a
    # loose_dir parent's mtime/size without altering its untracked files; its
    # loose-file summary captures additions, deletions, and metadata edits.
    is_loose = before.get("kind") == "loose_dir" and after.get("kind") == "loose_dir"
    stat_fields = (
        ("mode", "ino")
        if is_loose
        else ("mode", "size", "mtime_ns", "ctime_ns", "ino")
    )
    for field in stat_fields:
        if b_stat.get(field) != a_stat.get(field):
            return True
    b_sum = before.get("summary")
    a_sum = after.get("summary")
    if not isinstance(b_sum, dict) or not isinstance(a_sum, dict):
        return True
    if b_sum.get("error") or a_sum.get("error"):
        return True
    return b_sum != a_sum


def _loose_parent(path: str) -> str:
    slash = path.rfind("/")
    return path[: slash + 1] if slash != -1 else "./"


def _path_in_overflow(path: str, directory: str, meta: Any) -> bool:
    if isinstance(meta, dict) and meta.get("kind") == "loose_dir":
        return _loose_parent(path) == directory
    return path != directory and path.startswith(directory)


def read_worktree_state_bounded(
    repo_root: Path,
    *,
    baseline_overflow: dict[str, Any] | None = None,
    baseline_files: dict[str, Any] | None = None,
    expanded_prefixes: set[str] | frozenset[str] = frozenset(),
    expanded_loose_parents: set[str] | frozenset[str] = frozenset(),
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return (files, overflow_dirs), expanding large untracked trees only within the caps.

    No file content is read here; see ``_record_snapshot_content`` and
    ``_ContentComparator`` for the bounded content checks. At Stop the
    baseline's overflow directories and its expanded directories are passed
    in, so a directory keeps the form it had at the snapshot unless it crossed
    its own cap: growth elsewhere never pushes an untouched directory into
    overflow, and a deletion never pulls a total-capped one out of it.
    """
    dir_cap = _env_int("MYCELIUM_UNTRACKED_DIR_FILE_CAP", UNTRACKED_DIR_FILE_CAP)
    total_cap = _env_int("MYCELIUM_UNTRACKED_TOTAL_FILE_CAP", UNTRACKED_TOTAL_FILE_CAP)

    baseline_overflow = baseline_overflow or {}
    known_untracked_overflow = {
        d: m for d, m in baseline_overflow.items()
        if not (isinstance(m, dict) and m.get("kind") == "loose_dir")
    }
    known_loose_overflow = {
        d: m for d, m in baseline_overflow.items()
        if isinstance(m, dict) and m.get("kind") == "loose_dir"
    }

    payload = _run_git(
        repo_root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=normal",
    )
    entries: dict[str, dict[str, Any]] = {}
    overflow_dirs: dict[str, dict[str, Any]] = {}
    prior_overflow_dirs: list[tuple[str, str]] = []
    candidate_dirs: list[tuple[str, str]] = []
    loose_by_parent: dict[str, list[str]] = {}
    split_overflow_files: dict[str, list[str]] = {}
    split_overflow_dirs: dict[str, list[str]] = {}

    for status, path, previous_path in _parse_porcelain_records(payload):
        if status != "??":
            entries[path] = {
                "status": status,
                "previous_path": previous_path,
                "stat": _metadata(repo_root, path.rstrip("/") if path.endswith("/") else path),
            }
            continue

        if _is_mycelium_path(path):
            continue

        matched_overflow = next(
            (d for d in known_untracked_overflow if path != d and path.startswith(d)),
            None,
        )
        if matched_overflow is not None:
            if path.endswith("/"):
                split_overflow_dirs.setdefault(matched_overflow, []).append(path.rstrip("/"))
            else:
                split_overflow_files.setdefault(matched_overflow, []).append(path)
            continue

        if not path.endswith("/"):
            loose_by_parent.setdefault(_loose_parent(path), []).append(path)
            continue

        rel_dir = path.rstrip("/")
        if _is_mycelium_path(rel_dir):
            continue
        full_dir = repo_root / rel_dir
        if os.path.lexists(full_dir / ".git"):
            entries[path] = {
                "status": "??",
                "previous_path": None,
                "stat": _metadata(repo_root, rel_dir),
            }
        elif path in known_untracked_overflow:
            prior_overflow_dirs.append((path, rel_dir))
        else:
            candidate_dirs.append((path, rel_dir))

    small_dirs: list[str] = []
    total_expanded = 0

    def _overflow_entry(
        rel_dir: str,
        reason: str,
        kind: str,
        *,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        summary = (
            _bounded_paths_summary(repo_root, paths, dir_cap)
            if kind == "loose_dir" and paths is not None
            else _bounded_dir_summary(repo_root / rel_dir, dir_cap)
        )
        return {
            "status": "??",
            "capped": True,
            "reason": reason,
            "kind": kind,
            "stat": _metadata(repo_root, rel_dir),
            "summary": summary,
        }

    # 1. Directories expanded at the snapshot stay expanded unless they exceed dir_cap.
    prior_expanded = sorted((p, r) for p, r in candidate_dirs if p in expanded_prefixes)
    new_candidates = sorted((p, r) for p, r in candidate_dirs if p not in expanded_prefixes)
    for path, rel_dir in prior_expanded:
        count = _count_untracked_dir(repo_root / rel_dir, dir_cap)
        if count is None:
            overflow_dirs[path] = _overflow_entry(rel_dir, "dir_cap", "untracked_dir")
        else:
            small_dirs.append(rel_dir)
            total_expanded += count

    # 2. Directories capped at the snapshot: total_cap ones stay capped while
    #    present; dir_cap ones re-check dir_cap so shrinking below it is seen.
    for path, rel_dir in sorted(prior_overflow_dirs):
        prior_meta = known_untracked_overflow[path]
        prior_reason = prior_meta.get("reason", "dir_cap") if isinstance(prior_meta, dict) else "dir_cap"
        if prior_reason == "total_cap":
            overflow_dirs[path] = _overflow_entry(rel_dir, "total_cap", "untracked_dir")
        else:
            count = _count_untracked_dir(repo_root / rel_dir, dir_cap)
            if count is None:
                overflow_dirs[path] = _overflow_entry(rel_dir, "dir_cap", "untracked_dir")
            else:
                small_dirs.append(rel_dir)
                total_expanded += count

    # 3. A capped directory that git now lists piecemeal (a file inside it was staged).
    for d in sorted(set(split_overflow_files) | set(split_overflow_dirs)):
        rel_dir = d.rstrip("/")
        prior_meta = known_untracked_overflow[d]
        prior_reason = prior_meta.get("reason", "dir_cap") if isinstance(prior_meta, dict) else "dir_cap"
        if prior_reason == "total_cap" or _count_untracked_dir(repo_root / rel_dir, dir_cap) is None:
            overflow_dirs[d] = _overflow_entry(
                rel_dir, "total_cap" if prior_reason == "total_cap" else "dir_cap", "untracked_dir"
            )
        else:
            for p in split_overflow_files.get(d, []):
                entries[p] = {
                    "status": "??",
                    "previous_path": None,
                    "stat": _metadata(repo_root, p),
                }
            small_dirs.extend(split_overflow_dirs.get(d, []))

    # 4. New untracked directories are bounded by dir_cap and the remaining total_cap.
    for path, rel_dir in new_candidates:
        remaining = max(0, total_cap - total_expanded)
        limit = min(dir_cap, remaining)
        count = _count_untracked_dir(repo_root / rel_dir, limit)
        if count is None:
            reason = "dir_cap" if remaining >= dir_cap else "total_cap"
            overflow_dirs[path] = _overflow_entry(rel_dir, reason, "untracked_dir")
        else:
            small_dirs.append(rel_dir)
            total_expanded += count

    # 5. Loose untracked files in tracked directories, grouped by parent directory.
    staged_loose_by_parent: dict[str, list[str]] = {}
    if baseline_files is not None:
        for p, entry in entries.items():
            if (
                not p.endswith("/")
                and p not in baseline_files
                and str(entry.get("status", ""))[:1] == "A"
            ):
                staged_loose_by_parent.setdefault(_loose_parent(p), []).append(p)
    ordered_loose = sorted(
        loose_by_parent,
        key=lambda p: (
            0 if p in known_loose_overflow else (1 if p in expanded_loose_parents else 2),
            p,
        ),
    )
    for parent in ordered_loose:
        paths = loose_by_parent[parent]
        summary_paths = paths + staged_loose_by_parent.get(parent, [])
        stat_rel = "." if parent == "./" else parent.rstrip("/")
        if parent in known_loose_overflow:
            prior_meta = known_loose_overflow[parent]
            prior_reason = prior_meta.get("reason", "dir_cap") if isinstance(prior_meta, dict) else "dir_cap"
            if prior_reason == "total_cap" or len(paths) > dir_cap:
                overflow_dirs[parent] = _overflow_entry(
                    stat_rel,
                    "total_cap" if prior_reason == "total_cap" else "dir_cap",
                    "loose_dir",
                    paths=summary_paths,
                )
                continue
        elif parent in expanded_loose_parents:
            if len(paths) > dir_cap:
                overflow_dirs[parent] = _overflow_entry(
                    stat_rel, "dir_cap", "loose_dir", paths=paths
                )
                continue
        else:
            if len(paths) > dir_cap:
                overflow_dirs[parent] = _overflow_entry(
                    stat_rel, "dir_cap", "loose_dir", paths=paths
                )
                continue
            if total_expanded + len(paths) > total_cap:
                overflow_dirs[parent] = _overflow_entry(
                    stat_rel, "total_cap", "loose_dir", paths=paths
                )
                continue

        for p in paths:
            entries[p] = {
                "status": "??",
                "previous_path": None,
                "stat": _metadata(repo_root, p),
            }
        total_expanded += len(paths)

    chunk_size = 200
    for start in range(0, len(small_dirs), chunk_size):
        chunk = small_dirs[start : start + chunk_size]
        listed = _run_git(
            repo_root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            *chunk,
        )
        for rel_path in _decode_paths(listed):
            if _is_mycelium_path(rel_path):
                continue
            stat_path = rel_path.rstrip("/") if rel_path.endswith("/") else rel_path
            entries[rel_path] = {
                "status": "??",
                "previous_path": None,
                "stat": _metadata(repo_root, stat_path),
            }
    return entries, overflow_dirs


def read_worktree_state(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Return porcelain status plus file metadata, keyed by repository path.

    Untracked trees are expanded only within the caps; see
    ``read_worktree_state_bounded``. No file content is read here.
    """
    return read_worktree_state_bounded(repo_root)[0]


def _is_racy(stat: dict[str, Any], reference_ns: int, margin_ns: int) -> bool:
    # ctime only: mtime can be set to any value, including the future, and a
    # future mtime would otherwise keep a path racy at every Stop.
    return stat["ctime_ns"] >= reference_ns - margin_ns


def _content_priority(entry: dict[str, Any], racy: bool) -> tuple[int, int]:
    """Order paths for a content budget: tracked dirty, racy, then newest."""
    stat = entry["stat"]
    if entry.get("status") != "??":
        rank = 0
    elif racy:
        rank = 1
    else:
        rank = 2
    return rank, -stat["mtime_ns"]


def _record_snapshot_content(
    repo_root: Path,
    entries: dict[str, dict[str, Any]],
    reference_ns: int,
) -> None:
    """Attach content fingerprints to a bounded, deterministic set of paths.

    Symlinks and non-regular paths are fingerprinted without reading. Regular
    files are hashed in priority order until the file or byte budget runs out:
    tracked dirty files, then racy files, then the most recently modified
    untracked files. Every other path stores ``content: None``; Stop proves it
    unchanged from metadata alone or, when its metadata moved or it was racy
    at the snapshot, counts it as changed because its content cannot be
    verified.
    """
    margin_ns = RACY_MARGIN_NS
    candidates: list[tuple[tuple[int, int], str]] = []
    for path, entry in entries.items():
        stat = entry["stat"]
        if stat is None:
            continue
        stat["content"] = None
        if not stat_module.S_ISREG(stat["mode"]):
            stat["content"] = _content_fingerprint(repo_root / path, scanned=stat)
            continue
        racy = _is_racy(stat, reference_ns, margin_ns)
        candidates.append((_content_priority(entry, racy), path))

    files_left = _env_int(
        "MYCELIUM_SNAPSHOT_CONTENT_BUDGET_FILES", SNAPSHOT_CONTENT_BUDGET_FILES
    )
    bytes_left = _env_int(
        "MYCELIUM_SNAPSHOT_CONTENT_BUDGET_BYTES", SNAPSHOT_CONTENT_BUDGET_BYTES
    )
    for _, path in sorted(candidates):
        stat = entries[path]["stat"]
        if files_left <= 0 or stat["size"] > bytes_left:
            continue
        files_left -= 1
        bytes_left -= stat["size"]
        stat["content"] = _content_fingerprint(repo_root / path, scanned=stat)


_CHANGED = "changed"
_UNCHANGED = "unchanged"
_MUST_VERIFY = "must-verify"
_MAY_VERIFY = "may-verify"


class _ContentComparator:
    """Decide which paths differ from their baseline, reading a bounded amount.

    ``classify`` uses metadata only. A path whose ctime or inode moved (or that
    was racy at the snapshot) must have its content verified; past the budget
    it counts as changed. Every other fingerprinted regular file may be
    verified while budget remains, which catches writes that move no timestamp;
    past the budget it is trusted to its metadata. Reads happen in a fixed
    order so consecutive Stops verify the same files.

    Any malformed or unrecognised baseline value counts as changed: an
    exception here would surface as an empty change list in the Stop hook,
    which reads as "nothing happened".
    """

    def __init__(
        self,
        repo_root: Path,
        baseline: dict[str, Any],
        start_ts: int | None,
        legacy_reference_ns: int | None,
    ) -> None:
        self.repo_root = repo_root
        self.version = baseline.get("schema_version")
        self.margin_ns = RACY_MARGIN_NS
        self.bytes_left = _env_int(
            "MYCELIUM_COLLECT_CONTENT_BUDGET_BYTES", COLLECT_CONTENT_BUDGET_BYTES
        )
        self.files_left = _env_int(
            "MYCELIUM_COLLECT_CONTENT_BUDGET_FILES", COLLECT_CONTENT_BUDGET_FILES
        )
        self.snapshot_ns = baseline.get("snapshot_started_ns")
        # Schema 2 records no snapshot time. The session start (written before
        # SessionStart took the snapshot) bounds it from below; the baseline
        # file's own write time is the fallback when no start is known.
        self.legacy_threshold_ns: int | None = None
        if _is_int(start_ts):
            self.legacy_threshold_ns = start_ts * 1_000_000_000 - self.margin_ns
        elif _is_int(legacy_reference_ns):
            self.legacy_threshold_ns = legacy_reference_ns - self.margin_ns

    def classify(self, before: Any, after: dict[str, Any] | None) -> str:
        try:
            return self._classify(before, after)
        except Exception:  # noqa: BLE001 - a decision must never abort Stop
            return _CHANGED

    def _classify(self, before: Any, after: dict[str, Any] | None) -> str:
        if before is None or after is None:
            return _UNCHANGED if before is after else _CHANGED
        if not isinstance(before, dict):
            return _CHANGED
        if before.get("status") != after["status"]:
            return _CHANGED
        if before.get("previous_path") != after["previous_path"]:
            return _CHANGED
        old = before.get("stat")
        new = after["stat"]
        if old is None or new is None:
            return _UNCHANGED if old is new else _CHANGED
        if not isinstance(old, dict):
            return _CHANGED
        for key in ("mode", "size", "mtime_ns"):
            if not _is_int(old.get(key)) or old[key] != new[key]:
                return _CHANGED
        if self.version == 3:
            if not _is_int(old.get("ctime_ns")) or not _is_int(old.get("ino")):
                return _CHANGED
            suspect = (
                old["ctime_ns"] != new["ctime_ns"]
                or old["ino"] != new["ino"]
                or _is_racy(old, self.snapshot_ns, self.margin_ns)
            )
        else:
            suspect = (
                self.legacy_threshold_ns is None
                or new["ctime_ns"] >= self.legacy_threshold_ns
            )
        if suspect:
            return _MUST_VERIFY
        content = old.get("content")
        if isinstance(content, dict) and content.get("kind") == "file":
            return _MAY_VERIFY
        return _UNCHANGED

    def content_differs(
        self, path: str, before: dict[str, Any], after: dict[str, Any], required: bool
    ) -> bool:
        try:
            return self._content_differs(path, before, after, required)
        except Exception:  # noqa: BLE001 - a decision must never abort Stop
            return True

    def _content_differs(
        self, path: str, before: dict[str, Any], after: dict[str, Any], required: bool
    ) -> bool:
        expected = before["stat"].get("content")
        metadata = after["stat"]
        if not isinstance(expected, dict):
            return required
        full = self.repo_root / path
        is_regular = stat_module.S_ISREG(metadata["mode"])
        if expected.get("kind") == "file":
            if not is_regular:
                return True
            if self.files_left <= 0 or metadata["size"] > self.bytes_left:
                return required
            self.files_left -= 1
            self.bytes_left -= metadata["size"]
        elif is_regular:
            return True
        return _content_fingerprint(full, scanned=metadata) != expected


def _content_fingerprint(
    path: Path, *, scanned: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Return a content identity that does not depend on timestamp precision."""
    try:
        stat = path.lstat()
    except OSError:
        return None
    # The caller charged the size of the scanned file against its budget. If
    # that file changed type, size, or identity in the meantime, leave it
    # unverified. A scanned non-regular path was charged no bytes or files.
    if scanned is not None and (
        stat.st_mode != scanned["mode"]
        or stat.st_size != scanned["size"]
        or stat.st_ino != scanned["ino"]
    ):
        return None
    if stat_module.S_ISLNK(stat.st_mode):
        try:
            target = os.readlink(path)
        except OSError:
            target = ""
        return {"kind": "symlink", "target": target}
    if not stat_module.S_ISREG(stat.st_mode):
        return {"kind": "other", "mode": stat.st_mode}
    # The path can be replaced between the checks above and the open. Open
    # without following links or blocking (a FIFO opened for reading with no
    # writer would otherwise wait forever), then hash only the regular file
    # that was inspected.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    digest = hashlib.sha256()
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        opened = os.fstat(fd)
        if (
            not stat_module.S_ISREG(opened.st_mode)
            or opened.st_ino != stat.st_ino
            or opened.st_dev != stat.st_dev
            or opened.st_size != stat.st_size
        ):
            return None
        # A writer can also append after fstat. Read at most the charged size
        # and discard the hash if the file changed during the read. Unbuffered
        # I/O keeps read-ahead from exceeding the limit.
        handle = os.fdopen(fd, "rb", buffering=0)
        fd = -1
        with handle:
            unread = opened.st_size
            while unread:
                chunk = handle.read(min(65536, unread))
                if not chunk:
                    return None
                digest.update(chunk)
                unread -= len(chunk)
            finished = os.fstat(handle.fileno())
            if (
                finished.st_size != opened.st_size
                or finished.st_mtime_ns != opened.st_mtime_ns
                or finished.st_ctime_ns != opened.st_ctime_ns
            ):
                return None
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return {
        "kind": "file",
        "size": stat.st_size,
        "sha256": digest.hexdigest(),
    }


def _living_candidates(living_dir: Path) -> list[Path]:
    """Return the reflection artifacts one ``.living/`` directory can hold."""
    candidates = [living_dir / name for name in LIVING_FILES]
    findings_dir = living_dir / "findings"
    if findings_dir.is_dir() and not findings_dir.is_symlink():
        candidates.extend(path for path in findings_dir.rglob("*") if not path.is_dir())
    elif findings_dir.exists() or findings_dir.is_symlink():
        candidates.append(findings_dir)
    return candidates


def _fingerprint_candidates(
    repo_root: Path, candidates: Iterable[Path]
) -> dict[str, dict[str, Any]]:
    state: dict[str, dict[str, Any]] = {}
    for path in candidates:
        fingerprint = _content_fingerprint(path)
        if fingerprint is not None:
            state[path.relative_to(repo_root).as_posix()] = fingerprint
    return state


def read_living_state(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Fingerprint lifecycle artifacts whose content satisfies Stop.

    Only the repository root's ``.living/`` is read here; earlier runtimes
    compare this mapping exactly, so it must keep meaning the root alone.
    Subfolder notes are recorded separately (see ``discover_nested_living_roots``).
    """
    return _fingerprint_candidates(repo_root, _living_candidates(repo_root / ".living"))


def _session_anchors(session_dirs: Iterable[str] = ()) -> list[str]:
    """Folders that identify where this session works.

    ``session_dirs`` is the working directory the host reported in the hook
    payload (hooks pass it with ``--session-dir``); it is the only anchor on
    hosts whose dispatcher changes to the repository root before running a
    hook (Codex). The hook process's own working directory and Claude Code's
    ``CLAUDE_PROJECT_DIR`` are added as well. All of them describe where the
    session runs, not which files it touches.
    """
    anchors: list[str] = [d for d in session_dirs if d]
    try:
        anchors.append(os.getcwd())
    except OSError:
        pass
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if project_dir:
        anchors.append(project_dir)
    return anchors


def discover_nested_living_roots(
    repo_root: Path,
    anchors: Iterable[str] | None = None,
    session_dirs: Iterable[str] = (),
) -> list[str]:
    """Return subfolders on the session's path that keep their own ``.living/``.

    One repository can hold several projects, each with its own notes folder
    (``<repo>/<project>/.living/``). A session started inside such a project
    records its reflection there, so those folders count for Stop alongside
    the root. Only folders between a session anchor and the repository root
    are considered: notes folders elsewhere in the tree (another project, or a
    copied fixture) do not. Anchors outside the repository, or inside a nested
    repository below it, contribute nothing; a symlinked ``.living`` is ignored.
    Paths are compared after resolving symlinks on both sides.
    """
    if anchors is None:
        anchors = _session_anchors(session_dirs)
    try:
        root = repo_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return []
    found: set[str] = set()
    for anchor in anchors:
        try:
            current = Path(anchor).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if current != root and root not in current.parents:
            continue
        chain: list[str] = []
        while current != root:
            if os.path.lexists(current / ".git"):
                chain = []  # the anchor belongs to a nested repository
                break
            living = current / ".living"
            if living.is_dir() and not living.is_symlink():
                chain.append(current.relative_to(root).as_posix())
            current = current.parent
        found.update(chain)
    return sorted(found)


def read_nested_living_state(
    repo_root: Path, roots: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Fingerprint the ``.living/`` artifacts of the given subfolders."""
    candidates: list[Path] = []
    try:
        root = repo_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return {}
    for relative in roots:
        base = repo_root / relative
        living = base / ".living"
        try:
            # A subfolder replaced by a link (or removed) contributes nothing,
            # so its earlier files read as removed rather than followed.
            if base.resolve(strict=True) != root / relative:
                continue
        except (OSError, RuntimeError):
            continue
        if living.is_symlink() or not living.is_dir():
            continue
        candidates.extend(_living_candidates(living))
    return _fingerprint_candidates(repo_root, candidates)


def _nested_living_baseline(
    repo_root: Path, session_dirs: Iterable[str] = ()
) -> dict[str, Any]:
    roots = discover_nested_living_roots(repo_root, session_dirs=session_dirs)
    return {
        "nested_living_roots": roots,
        "nested_living_files": read_nested_living_state(repo_root, roots),
    }


def _baseline_nested_roots(baseline: dict[str, Any]) -> list[str]:
    """Validated subfolder list from a baseline; empty when absent or malformed."""
    raw = baseline.get("nested_living_roots")
    if not isinstance(raw, list):
        return []
    roots: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item or "\x00" in item:
            return []
        path = PurePosixPath(item)
        if path.is_absolute() or path.as_posix() != item:
            return []
        if any(part in ("", ".", "..") for part in path.parts):
            return []
        roots.append(item)
    return roots


def _session_scope_roots(baseline: dict[str, Any] | None) -> tuple[str, ...]:
    """Return the deepest subproject roots recorded in ``baseline``, if any."""
    if baseline is None:
        return ()
    roots = _baseline_nested_roots(baseline)
    if not roots:
        return ()
    return tuple(
        root
        for root in roots
        if not any(other.startswith(root + "/") for other in roots)
    )


def _in_scope_roots(path: str, scope_roots: tuple[str, ...]) -> bool:
    """Return True when ``scope_roots`` is empty or ``path`` lies under one of them."""
    if not scope_roots:
        return True
    normalized = path.rstrip("/")
    return any(
        normalized == root or normalized.startswith(root + "/")
        for root in scope_roots
    )


def _overflow_overlaps_scope_roots(
    overflow_dir: str, scope_roots: tuple[str, ...], meta: Any = None
) -> bool:
    """Return True when an overflow directory is inside or covers any scope root."""
    if not scope_roots or _in_scope_roots(overflow_dir, scope_roots):
        return True
    if isinstance(meta, dict) and meta.get("kind") == "loose_dir":
        return False
    normalized = overflow_dir.rstrip("/")
    if overflow_dir == "./" or normalized in {"", "."}:
        return True
    return any(root.startswith(normalized + "/") for root in scope_roots)


def build_snapshot(repo_root: Path, session_dirs: Iterable[str] = ()) -> dict[str, Any]:
    # Taken before any path is observed, so every write that lands after a
    # path's metadata was read has a ctime at or beyond this reference.
    started_ns = time.time_ns()
    reflog = _head_reflog(repo_root)
    files, overflow_dirs = read_worktree_state_bounded(repo_root)
    _record_snapshot_content(repo_root, files, started_ns)
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_started_ns": started_ns,
        "head": _head(repo_root),
        "head_reflog_entries": len(reflog) if reflog is not None else None,
        "files": files,
        "overflow_dirs": overflow_dirs,
        "living_files": read_living_state(repo_root),
        **_nested_living_baseline(repo_root, session_dirs),
    }


def _write_payload(output: Path, payload: dict[str, Any]) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, separators=(",", ":"), sort_keys=True)
            handle.write("\n")
        os.replace(temporary_name, output)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def write_snapshot(
    repo_root: Path, output: Path, session_dirs: Iterable[str] = ()
) -> None:
    _write_payload(output, build_snapshot(repo_root, session_dirs))


def write_living_snapshot(
    repo_root: Path, output: Path, session_dirs: Iterable[str] = ()
) -> None:
    """Write the minimal baseline needed for lifecycle-content comparison."""
    _write_payload(
        output,
        {
            "schema_version": SCHEMA_VERSION,
            "snapshot_started_ns": time.time_ns(),
            "files": {},
            "overflow_dirs": {},
            "living_files": read_living_state(repo_root),
            **_nested_living_baseline(repo_root, session_dirs),
        },
    )


def load_snapshot(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    version = value.get("schema_version")
    if not _is_int(version) or version not in SUPPORTED_SCHEMA_VERSIONS:
        return None
    if version == 3:
        started = value.get("snapshot_started_ns")
        if not _is_int(started) or started < 0:
            return None
    if not isinstance(value.get("files"), dict):
        return None
    if "overflow_dirs" in value and not isinstance(value["overflow_dirs"], dict):
        return None
    return value


def living_changed(
    repo_root: Path,
    baseline: dict[str, Any] | None,
    *,
    host: str | None = None,
    session_id: str | None = None,
    attribution_ledger: Path | None = None,
) -> bool | None:
    """Return lifecycle-content change state, or None for an old baseline."""
    if baseline is None or not isinstance(baseline.get("living_files"), dict):
        return None
    actor = _valid_attribution_actor(host, session_id)
    latest_files: dict[str, dict[str, Any]] = {}
    use_attr = actor is not None and attribution_ledger is not None
    if use_attr:
        min_ts_ns = 0
        if _is_int(baseline.get("snapshot_started_ns")):
            min_ts_ns = max(0, int(baseline["snapshot_started_ns"]) - RACY_MARGIN_NS)
        latest_files, _ = _load_attribution_state(
            attribution_ledger, min_ts_ns=min_ts_ns, repo_root=repo_root
        )
    resolved_root = repo_root.resolve()

    def _is_foreign_living(rel: str) -> bool:
        if not use_attr or actor is None:
            return False
        rec = latest_files.get(rel)
        return (
            rec is not None
            and (rec["host"], rec["session"]) != actor
            and _matches_recorded_file_state(resolved_root, rel, rec, None)
        )

    base_living = baseline["living_files"]
    cur_living = read_living_state(repo_root)
    if not use_attr:
        if cur_living != base_living:
            return True
    else:
        for rel, fp in cur_living.items():
            if fp != base_living.get(rel) and not _is_foreign_living(rel):
                return True
        for rel in base_living:
            if rel not in cur_living and not _is_foreign_living(rel):
                return True

    # Subfolder notes are compared over the folder list the baseline recorded,
    # never one re-derived now, so a session that moves between folders cannot
    # turn a folder's absence into a change. Baselines from earlier runtimes
    # carry no list and keep their root-only meaning.
    roots = _baseline_nested_roots(baseline)
    nested = baseline.get("nested_living_files")
    if not roots or not isinstance(nested, dict):
        return False
    # A disappeared or rejected folder has no current evidence of reflection.
    # Require a new or changed artifact in a folder we can still inspect.
    current = read_nested_living_state(repo_root, roots)
    return any(
        fingerprint != nested.get(path) and not _is_foreign_living(path)
        for path, fingerprint in current.items()
    )


def _normalize_repo_path(repo_root: Path, raw_path: str) -> str | None:
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    try:
        return candidate.resolve(strict=False).relative_to(
            repo_root.resolve(strict=False)
        ).as_posix()
    except (OSError, ValueError):
        return None


def _normalize_repo_path_unfollowed(repo_root: Path, raw_path: str) -> str | None:
    """Normalize a repo-relative or repo-contained path without following leaf symlinks."""
    if not raw_path or "\0" in raw_path:
        return None
    try:
        resolved_root = repo_root.resolve()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = resolved_root / candidate
        if candidate.name in {"", ".", ".."}:
            return None
        rel_parent = candidate.parent.resolve(strict=False).relative_to(resolved_root)
        return candidate.name if rel_parent == Path(".") else (rel_parent / candidate.name).as_posix()
    except (OSError, ValueError):
        return None


def _activity_paths(repo_root: Path, activity_file: Path | None) -> set[str]:
    if activity_file is None:
        return set()
    try:
        lines = activity_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    return {
        normalized
        for line in lines
        if (normalized := _normalize_repo_path(repo_root, line)) is not None
    }


def _valid_attribution_actor(
    host: str | None, session_id: str | None
) -> tuple[str, str] | None:
    if not isinstance(host, str) or not isinstance(session_id, str):
        return None
    h = host.strip()
    s = session_id.strip()
    if (
        not h
        or not s
        or h in {".", ".."}
        or s in {".", ".."}
        or not _SAFE_ATTR_ID.fullmatch(h)
        or not _SAFE_ATTR_ID.fullmatch(s)
    ):
        return None
    return (h, s)


def _ledger_stop_at_repo_root(ledger: Path, repo_root: Path | None) -> Path | None:
    if repo_root is None:
        return None
    abs_ledger = Path(os.path.abspath(ledger))
    resolved_root = repo_root.resolve()
    for anchor in (Path(os.path.abspath(repo_root)), resolved_root):
        try:
            abs_ledger.relative_to(anchor)
            return anchor
        except ValueError:
            continue
    for parent in abs_ledger.parents:
        try:
            if parent.resolve() == resolved_root:
                return parent
        except OSError:
            continue
    return None


def _safe_ledger_path(ledger: Path, repo_root: Path | None = None) -> bool:
    try:
        parent = ledger.parent
        if parent.is_symlink() or not parent.is_dir():
            return False
        if ledger.is_symlink():
            return False
        stop_at = _ledger_stop_at_repo_root(ledger, repo_root)
        if stop_at is not None and path_has_symlink_component(
            Path(os.path.abspath(ledger)), stop_at=stop_at
        ):
            return False
        if ledger.exists():
            st = os.lstat(ledger)
            if not stat_module.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return False
    except OSError:
        return False
    return True


def _ledger_lock_root(ledger: Path, repo_root: Path | None = None) -> Path:
    stop_at = _ledger_stop_at_repo_root(ledger, repo_root)
    if stop_at is not None:
        return stop_at
    parent = ledger.parent
    return parent.parent if parent.name == ".mycelium" else parent


def _read_ledger_lines(ledger: Path, *, repo_root: Path | None = None) -> list[str] | None:
    if not _safe_ledger_path(ledger, repo_root=repo_root):
        return None
    if not ledger.exists():
        return []
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = -1
    try:
        fd = os.open(ledger, flags)
        st = os.fstat(fd)
        if (
            not stat_module.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_size > WRITE_ATTRIBUTION_MAX_READ_BYTES
        ):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _commit_timestamp(repo_root: Path, sha: str) -> int | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", "-s", "--format=%ct", sha],
            check=False,
            capture_output=True,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    text = proc.stdout.decode("ascii", errors="ignore").strip()
    try:
        return int(text)
    except ValueError:
        return None


def _session_commit_shas(
    repo_root: Path,
    baseline_head: str | None,
    baseline_reflog_entries: int | None,
    start_ts: int | None,
) -> list[str]:
    current_head = _head(repo_root)
    if current_head is None:
        return []
    if baseline_head is None:
        if start_ts is None:
            return []
        return [
            line.decode("ascii", errors="ignore").strip()
            for line in _run_git(
                repo_root, "rev-list", "--first-parent", f"--since=@{start_ts}", "HEAD"
            ).splitlines()
            if line.strip()
        ]
    is_descendant = _is_ancestor(repo_root, baseline_head, current_head)
    if (
        (current_head == baseline_head or not is_descendant)
        and _is_int(baseline_reflog_entries)
    ):
        records = _head_reflog(repo_root)
        if records is not None and len(records) >= baseline_reflog_entries:
            new_entry_count = len(records) - baseline_reflog_entries
            shas: list[str] = []
            for sha, action in reversed(records[:new_entry_count]):
                if action.startswith(_REFLOG_CONTENT_ACTIONS) and sha not in shas:
                    shas.append(sha)
            return shas
    if current_head == baseline_head:
        return []
    rev_args = ["rev-list", "--first-parent", f"{baseline_head}..{current_head}"]
    if start_ts is not None:
        rev_args.append(f"--since=@{start_ts}")
    shas = [
        line.decode("ascii", errors="ignore").strip()
        for line in _run_git(repo_root, *rev_args).splitlines()
        if line.strip()
    ]
    if not shas and not is_descendant and current_head != baseline_head:
        if start_ts is None:
            return [current_head]
        commit_ts = _commit_timestamp(repo_root, current_head)
        if commit_ts is not None and commit_ts >= start_ts:
            return [current_head]
    return shas


def record_writes(
    repo_root: Path,
    ledger: Path,
    *,
    host: str,
    session_id: str,
    paths: Iterable[str] = (),
    baseline: dict[str, Any] | None = None,
    start_ts: int | None = None,
    now_ns: int | None = None,
    preserve_foreign_owned: bool = False,
) -> int:
    """Record exact on-disk file states and commits attributed to one session."""
    resolved_root = repo_root.resolve()
    actor = _valid_attribution_actor(host, session_id)
    if actor is None or not _safe_ledger_path(ledger, repo_root=resolved_root):
        return 0
    ts_ns = time.time_ns() if now_ns is None else int(now_ns)

    explicit_paths: list[str] = []
    explicit_set: set[str] = set()
    auto_living_paths: list[str] = []
    seen_paths: set[str] = set()

    def _normalize_candidate(raw_path: str) -> str | None:
        if not raw_path or raw_path.endswith("/"):
            return None
        rel = _normalize_repo_path_unfollowed(resolved_root, raw_path)
        if not rel or rel in seen_paths or _is_ignored_runtime_path(rel):
            return None
        target = resolved_root / rel
        try:
            if not target.is_symlink() and target.is_dir():
                return None
        except OSError:
            return None
        return rel

    for raw in paths:
        rel = _normalize_candidate(raw)
        if rel is not None:
            seen_paths.add(rel)
            explicit_paths.append(rel)
            explicit_set.add(rel)

    commit_shas: list[str] = []
    if baseline is not None:
        base_living = baseline.get("living_files")
        if isinstance(base_living, dict):
            cur_living = read_living_state(resolved_root)
            for rel, fp in cur_living.items():
                if fp != base_living.get(rel):
                    norm = _normalize_candidate(rel)
                    if norm is not None:
                        seen_paths.add(norm)
                        auto_living_paths.append(norm)
            for rel in base_living:
                if rel not in cur_living:
                    norm = _normalize_candidate(rel)
                    if norm is not None:
                        seen_paths.add(norm)
                        auto_living_paths.append(norm)
        roots = _baseline_nested_roots(baseline)
        base_nested = baseline.get("nested_living_files")
        if roots and isinstance(base_nested, dict):
            cur_nested = read_nested_living_state(resolved_root, roots)
            for rel, fp in cur_nested.items():
                if fp != base_nested.get(rel):
                    norm = _normalize_candidate(rel)
                    if norm is not None:
                        seen_paths.add(norm)
                        auto_living_paths.append(norm)
            for rel in base_nested:
                if rel not in cur_nested and "/.living/" in rel:
                    nested_dir = resolved_root / rel.split("/.living/", 1)[0] / ".living"
                    if nested_dir.is_dir() and not nested_dir.is_symlink():
                        norm = _normalize_candidate(rel)
                        if norm is not None:
                            seen_paths.add(norm)
                            auto_living_paths.append(norm)
        raw_reflog = baseline.get("head_reflog_entries")
        commit_shas = _session_commit_shas(
            resolved_root,
            baseline.get("head") if isinstance(baseline.get("head"), str) else None,
            raw_reflog if _is_int(raw_reflog) else None,
            start_ts,
        )

    if not explicit_paths and not auto_living_paths and not commit_shas:
        return 0

    actor_host, actor_sid = actor
    lock_root = _ledger_lock_root(ledger, repo_root=resolved_root)
    cutoff = ts_ns - WRITE_ATTRIBUTION_TTL_NS
    try:
        with durable_path_lock(ledger, root=lock_root, timeout=2.0):
            existing_lines = _read_ledger_lines(ledger, repo_root=resolved_root)
            if existing_lines is None:
                return 0

            existing_files: dict[str, dict[str, Any]] = {}
            existing_commits: dict[str, dict[str, Any]] = {}
            for line in existing_lines:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("v") != WRITE_ATTRIBUTION_VERSION:
                    continue
                rec_actor = _valid_attribution_actor(rec.get("host"), rec.get("session"))
                rec_ts = rec.get("ts_ns")
                if rec_actor is None or not _is_int(rec_ts) or rec_ts < cutoff:
                    continue
                kind = rec.get("kind")
                if kind == "file":
                    path = rec.get("path")
                    if not isinstance(path, str) or not path:
                        continue
                    prev = existing_files.get(path)
                    if prev is None or rec_ts >= prev["ts_ns"]:
                        existing_files[path] = {
                            "v": WRITE_ATTRIBUTION_VERSION,
                            "kind": "file",
                            "host": rec_actor[0],
                            "session": rec_actor[1],
                            "path": path,
                            "stat": rec.get("stat"),
                            "deleted": rec.get("deleted") is True,
                            "ts_ns": rec_ts,
                        }
                elif kind == "commit":
                    sha = rec.get("commit")
                    if isinstance(sha, str) and sha and sha not in existing_commits:
                        existing_commits[sha] = {
                            "v": WRITE_ATTRIBUTION_VERSION,
                            "kind": "commit",
                            "host": rec_actor[0],
                            "session": rec_actor[1],
                            "commit": sha,
                            "ts_ns": rec_ts,
                        }

            def _owned_by_other_on_disk(rel: str) -> bool:
                prev = existing_files.get(rel)
                if prev is None:
                    return False
                if (prev["host"], prev["session"]) == actor:
                    return False
                return _matches_recorded_file_state(resolved_root, rel, prev, None)

            selected_paths: list[str] = [
                rel
                for rel in explicit_paths
                if not (preserve_foreign_owned and _owned_by_other_on_disk(rel))
            ]
            for rel in auto_living_paths:
                if rel not in explicit_set and _owned_by_other_on_disk(rel):
                    continue
                selected_paths.append(rel)

            written_count = 0
            for rel in selected_paths:
                meta = _metadata(resolved_root, rel)
                existing_files[rel] = {
                    "v": WRITE_ATTRIBUTION_VERSION,
                    "kind": "file",
                    "host": actor_host,
                    "session": actor_sid,
                    "path": rel,
                    "stat": meta,
                    "deleted": meta is None,
                    "ts_ns": ts_ns,
                }
                written_count += 1

            for sha in commit_shas:
                if sha in existing_commits:
                    continue
                touched = _decode_paths(
                    _run_git(
                        resolved_root,
                        "diff-tree",
                        "--no-commit-id",
                        "--name-only",
                        "-r",
                        "-z",
                        "--root",
                        "-m",
                        "--first-parent",
                        sha,
                    )
                )
                if any(_owned_by_other_on_disk(path) for path in touched):
                    continue
                existing_commits[sha] = {
                    "v": WRITE_ATTRIBUTION_VERSION,
                    "kind": "commit",
                    "host": actor_host,
                    "session": actor_sid,
                    "commit": sha,
                    "ts_ns": ts_ns,
                }
                written_count += 1

            if written_count == 0:
                return 0

            file_records = sorted(existing_files.values(), key=lambda r: r["ts_ns"])
            if len(file_records) > WRITE_ATTRIBUTION_MAX_FILES:
                file_records = file_records[-WRITE_ATTRIBUTION_MAX_FILES:]
            commit_records = sorted(existing_commits.values(), key=lambda r: r["ts_ns"])
            if len(commit_records) > WRITE_ATTRIBUTION_MAX_COMMITS:
                commit_records = commit_records[-WRITE_ATTRIBUTION_MAX_COMMITS:]

            compacted = sorted(
                (*file_records, *commit_records), key=lambda r: r["ts_ns"]
            )
            serialized = [
                json.dumps(rec, separators=(",", ":"), sort_keys=True)
                for rec in compacted
            ]
            atomic_write_text(
                ledger,
                "\n".join(serialized) + "\n",
                root=lock_root,
                default_mode=0o600,
            )
            return written_count
    except (LockError, OSError):
        return 0


def _load_attribution_state(
    ledger: Path | None,
    *,
    min_ts_ns: int = 0,
    repo_root: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[str, str]]]:
    if ledger is None:
        return {}, {}
    lines = _read_ledger_lines(ledger, repo_root=repo_root)
    if not lines:
        return {}, {}

    latest_files: dict[str, dict[str, Any]] = {}
    commit_owners: dict[str, tuple[str, str]] = {}
    for line in lines:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("v") != WRITE_ATTRIBUTION_VERSION:
            continue
        actor = _valid_attribution_actor(rec.get("host"), rec.get("session"))
        ts_ns = rec.get("ts_ns")
        if actor is None or not _is_int(ts_ns):
            continue
        kind = rec.get("kind")
        if kind == "file":
            path = rec.get("path")
            if not isinstance(path, str) or not path:
                continue
            prev = latest_files.get(path)
            if prev is None or ts_ns >= prev["ts_ns"]:
                latest_files[path] = {
                    "host": actor[0],
                    "session": actor[1],
                    "stat": rec.get("stat"),
                    "deleted": rec.get("deleted") is True,
                    "ts_ns": ts_ns,
                }
        elif kind == "commit":
            sha = rec.get("commit")
            if isinstance(sha, str) and sha and sha not in commit_owners:
                commit_owners[sha] = actor
    if min_ts_ns > 0:
        latest_files = {
            path: rec
            for path, rec in latest_files.items()
            if not (rec["deleted"] and rec["ts_ns"] < min_ts_ns)
        }
    return latest_files, commit_owners


def _matches_recorded_file_state(
    repo_root: Path,
    path: str,
    record: dict[str, Any],
    current_entry: dict[str, Any] | None,
) -> bool:
    live_stat = (
        current_entry.get("stat")
        if isinstance(current_entry, dict)
        else _metadata(repo_root, path)
    )
    if live_stat is None:
        return record.get("deleted") is True and record.get("stat") is None
    rec_stat = record.get("stat")
    if not isinstance(rec_stat, dict) or not isinstance(live_stat, dict):
        return False
    return all(
        _is_int(rec_stat.get(k)) and rec_stat.get(k) == live_stat.get(k)
        for k in ("mode", "size", "mtime_ns", "ctime_ns", "ino")
    )


def _committed_paths(
    repo_root: Path,
    baseline_head: str | None,
    baseline_reflog_entries: int | None,
    start_ts: int | None,
    *,
    foreign_commits: frozenset[str] = frozenset(),
) -> set[str]:
    current_head = _head(repo_root)
    if current_head is None:
        return set()
    if baseline_head:
        is_descendant = _is_ancestor(repo_root, baseline_head, current_head)
        if (
            (current_head == baseline_head or not is_descendant)
            and _is_int(baseline_reflog_entries)
        ):
            reflog_paths = _session_reflog_change_paths(
                repo_root,
                baseline_head,
                baseline_reflog_entries,
                foreign_commits=foreign_commits,
            )
            if reflog_paths is not None:
                return reflog_paths

        if current_head == baseline_head:
            return set()

        if foreign_commits:
            rev_args = ["rev-list", "--first-parent", f"{baseline_head}..{current_head}"]
            if start_ts is not None:
                rev_args.append(f"--since=@{start_ts}")
            shas = [
                line.decode("ascii", errors="ignore").strip()
                for line in _run_git(repo_root, *rev_args).splitlines()
                if line.strip()
            ]
            committed: set[str] = set()
            for sha in shas:
                if sha in foreign_commits:
                    continue
                committed.update(
                    _decode_paths(
                        _run_git(
                            repo_root,
                            "diff-tree",
                            "--no-commit-id",
                            "--name-only",
                            "-r",
                            "-z",
                            "--root",
                            "-m",
                            "--first-parent",
                            sha,
                        )
                    )
                )
        else:
            log_args = ["log", f"{baseline_head}..{current_head}"]
            if start_ts is not None:
                # A HEAD transition may be only a checkout of an existing branch.
                # Restrict the range to commits created during this session so the
                # destination branch's older history is not reported as new work.
                log_args.append(f"--since=@{start_ts}")
            log_args.extend(
                ("-m", "--first-parent", "--no-renames", "--name-only", "-z", "--pretty=format:")
            )
            committed = _decode_paths(_run_git(repo_root, *log_args))
        if not is_descendant:
            # Amend/rebase/branch-switch transitions rewrite ancestry. Commit
            # path lists can then contain unchanged historical files, while a
            # raw tree diff can contain an existing destination branch. Their
            # intersection retains only recent commits whose final tree content
            # actually differs from the session baseline.
            tree_delta = _decode_paths(
                _run_git(
                    repo_root,
                    "diff",
                    "--no-renames",
                    "--name-only",
                    "-z",
                    baseline_head,
                    current_head,
                )
            )
            committed.intersection_update(tree_delta)
        return committed
    elif start_ts is not None:
        if foreign_commits:
            shas = [
                line.decode("ascii", errors="ignore").strip()
                for line in _run_git(
                    repo_root, "rev-list", "--first-parent", f"--since=@{start_ts}", "HEAD"
                ).splitlines()
                if line.strip()
            ]
            committed_no_base: set[str] = set()
            for sha in shas:
                if sha in foreign_commits:
                    continue
                committed_no_base.update(
                    _decode_paths(
                        _run_git(
                            repo_root,
                            "diff-tree",
                            "--no-commit-id",
                            "--name-only",
                            "-r",
                            "-z",
                            "--root",
                            "-m",
                            "--first-parent",
                            sha,
                        )
                    )
                )
            return committed_no_base
        payload = _run_git(
            repo_root,
            "log",
            f"--since=@{start_ts}",
            "-m",
            "--first-parent",
            "--no-renames",
            "--name-only",
            "-z",
            "--pretty=format:",
        )
    else:
        payload = _run_git(repo_root, "ls-tree", "-r", "--name-only", "-z", current_head)
    return _decode_paths(payload)


def _expanded_dir_prefixes(baseline_files: dict[str, Any]) -> set[str]:
    prefixes: set[str] = set()
    for path, entry in baseline_files.items():
        if not isinstance(entry, dict) or entry.get("status") != "??":
            continue
        parts = path.split("/")
        for i in range(1, len(parts)):
            prefixes.add("/".join(parts[:i]) + "/")
    return prefixes


def _expanded_loose_parents(baseline_files: dict[str, Any]) -> set[str]:
    return {
        _loose_parent(path)
        for path, entry in baseline_files.items()
        if isinstance(entry, dict) and entry.get("status") == "??" and not path.endswith("/")
    }


def collect_changes(
    repo_root: Path,
    baseline: dict[str, Any] | None,
    activity_file: Path | None = None,
    start_ts: int | None = None,
    excludes: set[str] | None = None,
    exclude_prefixes: tuple[str, ...] = (".mycelium/",),
    legacy_reference_ns: int | None = None,
    host: str | None = None,
    session_id: str | None = None,
    attribution_ledger: Path | None = None,
) -> list[str]:
    """Return a sorted, de-duplicated list of session-local paths."""
    excludes = excludes or set()
    explicit_activity: set[str] = _activity_paths(repo_root, activity_file)
    unattributed: set[str] = set()
    scope_roots = _session_scope_roots(baseline)
    actor = _valid_attribution_actor(host, session_id)
    latest_files: dict[str, dict[str, Any]] = {}
    foreign_commits: frozenset[str] = frozenset()
    if actor is not None and attribution_ledger is not None:
        min_ts_ns = 0
        if baseline is not None and _is_int(baseline.get("snapshot_started_ns")):
            min_ts_ns = max(0, int(baseline["snapshot_started_ns"]) - RACY_MARGIN_NS)
        elif _is_int(start_ts):
            min_ts_ns = max(0, int(start_ts) * 1_000_000_000 - RACY_MARGIN_NS)
        latest_files, commit_owners = _load_attribution_state(
            attribution_ledger, min_ts_ns=min_ts_ns, repo_root=repo_root
        )
        foreign_commits = frozenset(
            sha for sha, owner in commit_owners.items() if owner != actor
        )

    current: dict[str, dict[str, Any]] = {}
    if baseline is not None:
        baseline_files = baseline.get("files", {})
        raw_overflow = baseline.get("overflow_dirs")
        baseline_overflow = raw_overflow if isinstance(raw_overflow, dict) else {}
        current, current_overflow = read_worktree_state_bounded(
            repo_root,
            baseline_overflow=baseline_overflow,
            baseline_files=baseline_files,
            expanded_prefixes=_expanded_dir_prefixes(baseline_files),
            expanded_loose_parents=_expanded_loose_parents(baseline_files),
        )
        # A capped directory that appeared or disappeared is reported once, as
        # the directory; its files are not also reported one by one.
        disappeared_overflow = {
            d
            for d in (set(baseline_overflow) - set(current_overflow))
            if _overflow_overlaps_scope_roots(d, scope_roots, baseline_overflow[d])
        }
        new_overflow = {
            d
            for d in (set(current_overflow) - set(baseline_overflow))
            if _overflow_overlaps_scope_roots(d, scope_roots, current_overflow[d])
        }
        unattributed.update(disappeared_overflow)
        unattributed.update(new_overflow)
        for shared_overflow in sorted(set(baseline_overflow) & set(current_overflow)):
            if _overflow_overlaps_scope_roots(
                shared_overflow, scope_roots, current_overflow[shared_overflow]
            ) and _overflow_changed(
                baseline_overflow[shared_overflow], current_overflow[shared_overflow]
            ):
                unattributed.add(shared_overflow)
        comparator = _ContentComparator(
            repo_root, baseline, start_ts, legacy_reference_ns
        )
        must_verify: list[str] = []
        may_verify: list[tuple[tuple[int, int], str]] = []
        for path in sorted(set(current) | set(baseline_files)):
            before = baseline_files.get(path)
            after = current.get(path)
            in_scope = _in_scope_roots(path, scope_roots)
            if not in_scope and scope_roots:
                prev_after = after.get("previous_path") if isinstance(after, dict) else None
                prev_before = before.get("previous_path") if isinstance(before, dict) else None
                in_scope = (
                    isinstance(prev_after, str) and _in_scope_roots(prev_after, scope_roots)
                ) or (
                    isinstance(prev_before, str) and _in_scope_roots(prev_before, scope_roots)
                )
            if not in_scope:
                continue
            if (
                before is None
                and isinstance(after, dict)
                and after.get("status") == "??"
                and any(_path_in_overflow(path, d, baseline_overflow[d]) for d in disappeared_overflow)
            ):
                continue
            if (
                after is None
                and isinstance(before, dict)
                and before.get("status") == "??"
                and any(_path_in_overflow(path, d, current_overflow[d]) for d in new_overflow)
            ):
                continue
            decision = comparator.classify(before, after)
            if decision == _CHANGED:
                unattributed.add(path)
            elif decision == _MUST_VERIFY:
                must_verify.append(path)
            elif decision == _MAY_VERIFY:
                may_verify.append((_content_priority(before, racy=False), path))
        for path in must_verify:
            if comparator.content_differs(
                path, baseline_files[path], current[path], required=True
            ):
                unattributed.add(path)
        for _, path in sorted(may_verify):
            if comparator.content_differs(
                path, baseline_files[path], current[path], required=False
            ):
                unattributed.add(path)
    elif start_ts is not None:
        current, current_overflow = read_worktree_state_bounded(repo_root)
        threshold_ns = start_ts * 1_000_000_000
        for path, entry in (*current.items(), *current_overflow.items()):
            stat = entry.get("stat")
            if isinstance(stat, dict) and int(stat.get("mtime_ns", 0)) > threshold_ns:
                unattributed.add(path)

    unattributed.update(
        p
        for p in _committed_paths(
            repo_root,
            baseline.get("head") if baseline else None,
            baseline.get("head_reflog_entries") if baseline else None,
            start_ts,
            foreign_commits=foreign_commits,
        )
        if _in_scope_roots(p, scope_roots)
    )
    if actor is not None and latest_files:
        resolved_root = repo_root.resolve()
        unattributed = {
            p
            for p in unattributed
            if not (
                p not in explicit_activity
                and p in latest_files
                and (latest_files[p]["host"], latest_files[p]["session"]) != actor
                and _matches_recorded_file_state(
                    resolved_root,
                    p,
                    latest_files[p],
                    current.get(p) if baseline is not None else None,
                )
            )
        }
    changed = explicit_activity | unattributed
    return sorted(
        path
        for path in changed
        if path
        and path not in excludes
        and not _is_ignored_runtime_path(path)
        and not any(path.startswith(prefix) for prefix in exclude_prefixes)
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    for name in ("snapshot", "living-snapshot"):
        baseline_parser = subparsers.add_parser(name)
        baseline_parser.add_argument("--repo-root", type=Path, required=True)
        baseline_parser.add_argument("--output", type=Path, required=True)
        baseline_parser.add_argument(
            "--session-dir",
            action="append",
            default=[],
            help=(
                "working directory the host reported for the session (repeatable); "
                "locates a subproject's own .living/ when the hook runs from the "
                "repository root"
            ),
        )

    collect_parser = subparsers.add_parser("collect")
    collect_parser.add_argument("--repo-root", type=Path, required=True)
    collect_parser.add_argument("--baseline", type=Path)
    collect_parser.add_argument("--activity-file", type=Path)
    collect_parser.add_argument("--start-ts", type=int)
    collect_parser.add_argument("--exclude", action="append", default=[])
    collect_parser.add_argument("--exclude-prefix", action="append", default=[])
    collect_parser.add_argument("--host")
    collect_parser.add_argument("--session-id")
    collect_parser.add_argument("--attribution-ledger", type=Path)

    record_parser = subparsers.add_parser("record-writes")
    record_parser.add_argument("--repo-root", type=Path, required=True)
    record_parser.add_argument("--ledger", type=Path, required=True)
    record_parser.add_argument("--host", required=True)
    record_parser.add_argument("--session-id", required=True)
    record_parser.add_argument("--baseline", type=Path)
    record_parser.add_argument("--start-ts", type=int)
    record_parser.add_argument("--paths-stdin", action="store_true")
    record_parser.add_argument("--preserve-foreign-owned", action="store_true")
    record_parser.add_argument("paths", nargs="*")

    living_parser = subparsers.add_parser("living-changed")
    living_parser.add_argument("--repo-root", type=Path, required=True)
    living_parser.add_argument("--baseline", type=Path, required=True)
    living_parser.add_argument("--host")
    living_parser.add_argument("--session-id")
    living_parser.add_argument("--attribution-ledger", type=Path)

    # Prints the subproject notes roots a baseline recorded, one per line
    # (none when absent or malformed), so a shell caller can tell a notes
    # write on the session's path from project work.
    roots_parser = subparsers.add_parser("nested-living-roots")
    roots_parser.add_argument("--repo-root", type=Path, required=True)
    roots_parser.add_argument("--baseline", type=Path, required=True)
    return parser


def main() -> int:
    args = _build_parser().parse_args()
    repo_root = args.repo_root.resolve()
    if args.command == "snapshot":
        write_snapshot(repo_root, args.output, args.session_dir)
        return 0
    if args.command == "living-snapshot":
        write_living_snapshot(repo_root, args.output, args.session_dir)
        return 0

    if args.command == "record-writes":
        raw_paths = list(args.paths)
        if args.paths_stdin:
            raw_paths.extend(
                line for line in sys.stdin.read().splitlines() if line.strip()
            )
        baseline = load_snapshot(args.baseline) if args.baseline is not None else None
        record_writes(
            repo_root,
            args.ledger,
            host=args.host,
            session_id=args.session_id,
            paths=raw_paths,
            baseline=baseline,
            start_ts=args.start_ts,
            preserve_foreign_owned=args.preserve_foreign_owned,
        )
        return 0

    if args.command == "nested-living-roots":
        baseline = load_snapshot(args.baseline)
        if baseline is not None:
            for root in _baseline_nested_roots(baseline):
                if "\n" not in root:
                    print(root)
        return 0

    if args.command == "living-changed":
        changed = living_changed(
            repo_root,
            load_snapshot(args.baseline),
            host=args.host,
            session_id=args.session_id,
            attribution_ledger=args.attribution_ledger,
        )
        if changed is None:
            return 2
        return 0 if changed else 1

    baseline = load_snapshot(args.baseline)
    legacy_reference_ns = None
    if baseline is not None and args.baseline is not None:
        try:
            legacy_reference_ns = args.baseline.stat().st_mtime_ns
        except OSError:
            legacy_reference_ns = None
    changes = collect_changes(
        repo_root,
        baseline,
        activity_file=args.activity_file,
        start_ts=args.start_ts,
        excludes=set(args.exclude),
        exclude_prefixes=(".mycelium/", *args.exclude_prefix),
        legacy_reference_ns=legacy_reference_ns,
        host=args.host,
        session_id=args.session_id,
        attribution_ledger=args.attribution_ledger,
    )
    for path in changes:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
