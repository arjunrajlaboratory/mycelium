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
import errno
import hashlib
import heapq
import json
import math
import os
import signal
import stat as stat_module
import subprocess
import unicodedata
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import path_class  # noqa: E402

LIVING_FILES = path_class.REFLECTION_FILES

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
# while they hold at most UNTRACKED_DIR_FILE_CAP files that git lists (ignored
# files do not count) and the expanded total stays within
# UNTRACKED_TOTAL_FILE_CAP; loose untracked files in one tracked directory obey
# the same caps. The total cap collapses the largest new groups first, so small
# directories and root files stay listed one by one. A capped directory is
# recorded once in the snapshot's ``overflow_dirs`` and reported as that
# directory when it appears, disappears or (for a per-directory cap) shrinks
# back under the cap. A change inside it is reported as the directory too:
# its fingerprint covers the name and metadata of every path git lists there
# (``_untracked_summaries``), not a sample. Only when that fingerprint runs
# out of time are changes inside seen through activity records, tracked paths
# and staging alone.
# Both caps take a MYCELIUM_-prefixed environment override like the budgets.
UNTRACKED_DIR_FILE_CAP = 500
UNTRACKED_TOTAL_FILE_CAP = 2_000
# Untracked directories are counted by git alone (it skips ignored paths, and
# nothing is read in the hook process). Counting directories new since the
# snapshot shares this many milliseconds per read; one still uncounted then is
# capped with reason "count_budget". Override with
# MYCELIUM_UNTRACKED_COUNT_BUDGET_MS.
UNTRACKED_COUNT_BUDGET_MS = 2_000
# At Stop the directories the snapshot already sized are counted under this
# timeout per git call instead, so the budget running out never reads as a
# change: a count slower than this means a directory grew a large tree, and it
# is treated as over the cap. Override with
# MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS.
UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS = 2_000


def _git_env() -> dict[str, str]:
    """Return the environment for git calls: every pathspec is a literal path.

    Untracked directory names reach git as pathspecs. Read as magic, a name
    such as ``:(top)odd`` names a different path and ``:(foo)x`` makes git exit
    128, which empties a whole batch; read as a glob, ``[ab]`` lists a capped
    ``a/``. The other global pathspec modes cannot be combined with the literal
    one, so they are dropped.
    """
    env = dict(os.environ)
    for name in ("GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
        env.pop(name, None)
    env["GIT_LITERAL_PATHSPECS"] = "1"
    return env


class GitFailed(RuntimeError):
    """A git read that ``collect`` depends on failed: the result is unknown."""


# Set by ``collect``: a failed `git status` (or commit listing) raises
# GitFailed instead of reading as an empty worktree, so a failure is never
# reported as "no changes". Snapshots keep the lenient behaviour.
_STRICT_GIT = False


def _run_git(repo_root: Path, *args: str, strict: bool = False) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            check=False,
            capture_output=True,
            env=_git_env(),
        )
    except OSError as exc:
        if strict and _STRICT_GIT:
            raise GitFailed(f"git {args[0] if args else ''}: {exc}") from exc
        raise
    if result.returncode != 0 and strict and _STRICT_GIT:
        raise GitFailed(f"git {args[0] if args else ''} exited {result.returncode}")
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


def _session_reflog_change_paths(
    repo_root: Path,
    baseline_head: str,
    baseline_reflog_entries: int,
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
    content_actions = (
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
        "am:",
    )
    for current_head, action in session_records:
        if action.startswith(content_actions):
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
                        strict=True,
                    )
                )
            )
        previous_head = current_head
    return changed


_REFLOG_CONTENT_ACTIONS = (
    "commit:", "commit (initial):", "commit (amend):", "commit (merge):",
    "merge ", "merge:", "cherry-pick:", "revert:", "rebase (pick):",
    "rebase (reword):", "rebase (edit):", "rebase (squash):",
    "rebase (fixup):", "rebase (continue):", "am:",
)


def _session_transition_entries(
    repo_root: Path, baseline_head: str | None, baseline_reflog_entries: Any
) -> dict[str, list[tuple[str, str]]] | None:
    """Every entry the session's content-producing HEAD transitions gave a path.

    The same replay as ``_session_reflog_change_paths``: each commit, amend,
    merge or pick is compared with the HEAD just before it (so an amend
    shows what it changed, a temporary branch's commits count, and a mere
    checkout gives nothing). Per path, (status letter, ``"<mode> <object
    id>"``), a deletion with an empty entry. A baseline with no commit yet
    starts from the empty tree. None when the reflog cannot be aligned.
    """
    if baseline_head is None and baseline_reflog_entries is None:
        baseline_reflog_entries = 0  # no commit yet, so no reflog yet
    if not isinstance(baseline_reflog_entries, int):
        return None
    records = _head_reflog(repo_root)
    if records is None:
        return {} if baseline_head is None and baseline_reflog_entries == 0 else None
    if len(records) < baseline_reflog_entries:
        return None
    previous = baseline_head or _run_git(
        repo_root, "hash-object", "-t", "tree", os.devnull
    ).decode("ascii", errors="replace").strip()
    found: dict[str, list[tuple[str, str]]] = {}
    for current, action in reversed(records[: len(records) - baseline_reflog_entries]):
        if action.startswith(_REFLOG_CONTENT_ACTIONS):
            fields = _run_git(
                repo_root, "diff", "--raw", "--no-abbrev", "--no-renames", "-z",
                previous, current, strict=True,
            ).split(b"\0")
            for index in range(0, len(fields) - 1, 2):
                parts = fields[index].lstrip(b":").split(b" ")
                if len(parts) != 5:
                    continue
                status = parts[4][:1].decode("ascii", errors="replace")
                entry = b" ".join((parts[1], parts[3])).decode("ascii", errors="replace")
                found.setdefault(_decode_path(fields[index + 1]), []).append(
                    (status, "" if status == "D" else entry)
                )
        previous = current
    return found


# What a path is (runtime state, notes, or project work) is decided in
# ``path_class.py`` and nowhere else. A subproject keeps its own
# ``.mycelium/`` (and often ``.claude/`` or ``.codex/``) beside its notes.
def _is_runtime_path(path: str) -> bool:
    """Return True if ``path`` lies inside a host or Mycelium runtime folder."""
    return path_class.classify(path) == path_class.RUNTIME


def _is_notes_path(path: str) -> bool:
    """Return True if ``path`` lies inside a notes folder (and no runtime one)."""
    return path_class.classify(path) == path_class.NOTES


# The untracked listing filters git's raw bytes before it decodes them, for
# speed: runtime paths first (``_raw_inside`` with these markers), then notes
# (``_raw_is_notes``). Both follow path_class.classify; a test runs them over
# its corpus (test_session_file_changes_path_classes.py).
_RUNTIME_RAW = tuple(
    b"/" + os.fsencode(name) + b"/" for name in sorted(path_class.RUNTIME_DIRS)
)


def _raw_is_notes(raw: bytes) -> bool:
    """True when a non-runtime path from git's listing is notes."""
    return path_class.classify(os.fsdecode(raw)) == path_class.NOTES


def _raw_inside(raw: bytes, markers: tuple[bytes, ...]) -> bool:
    """True when a path from git's listing lies inside one of ``markers``.

    As in ``_is_runtime_path``, only folders count: git lists an untracked
    folder with a trailing slash, and a file's own name is never a folder.
    """
    folder = raw if raw.endswith(b"/") else raw.rpartition(b"/")[0] + b"/"
    wrapped = b"/" + folder
    return any(marker in wrapped for marker in markers)
# A status record whose index entry cannot be read off it (see below).
_UNKNOWN_INDEX = "unknown"


def _parse_porcelain_records(
    payload: bytes,
) -> list[tuple[str, str, str | None, str | None]]:
    """Split ``git status --porcelain=v2 -z`` output into records.

    Each is (status, path, previous, index): the two-letter status as v1
    spells it (``.`` read as a blank), the path, the old path of a rename or
    copy, and the entry the index holds for the path (``"<mode> <object
    id>"``, as ``git ls-tree`` spells a tree entry), or None when it
    holds none (untracked, deleted from the index, unmerged). The index id is
    what lets a comparison see staged content change under unchanged status
    letters, or a staged rewrite hidden by restoring the file on disk.
    """
    fields = payload.split(b"\0")
    records: list[tuple[str, str, str | None, str | None]] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if not record:
            continue
        kind = record[:2]
        if kind in (b"? ", b"! "):
            status = "??" if kind == b"? " else "!!"
            records.append((status, _decode_path(record[2:]), None, None))
            continue
        if kind == b"1 ":
            parts = record.split(b" ", 8)
            previous_path = None
        elif kind == b"2 ":
            parts = record.split(b" ", 9)
            previous_path = (
                _decode_path(fields[index]) if index < len(fields) and fields[index] else None
            )
            index += 1
        elif kind == b"u ":
            parts = record.split(b" ", 10)
            if len(parts) == 11:
                status = parts[1].decode("ascii", errors="replace").replace(".", " ")
                records.append((status, _decode_path(parts[10]), None, None))
            continue
        else:
            continue
        if len(parts) < 9:
            continue
        status = parts[1].decode("ascii", errors="replace").replace(".", " ")
        if kind == b"2 " and status[:1] not in "RC":
            # A rename git found only in the work tree: the record's index
            # fields need not describe the destination's own entry.
            records.append((status, _decode_path(parts[-1]), previous_path, _UNKNOWN_INDEX))
            continue
        oid = parts[7].decode("ascii", errors="replace")
        mode = parts[4].decode("ascii", errors="replace")
        records.append(
            (
                status,
                _decode_path(parts[-1]),
                previous_path,
                None if not oid.strip("0") else f"{mode} {oid}",
            )
        )
    return records


# A count from _untracked_under whose git listing ran out of time.
_OUT_OF_TIME = object()
# Caps that say nothing about a directory's own size; they hold while it exists.
_STICKY_CAP_REASONS = ("total_cap", "count_budget")


_DIGEST_MODULUS = 1 << 128


# Metadata reads go through a descriptor of the repository root, so a listed
# path is never spelled from the filesystem root: macOS refuses a spelling
# longer than 1,024 bytes, which a deep file in a deep checkout exceeds.
_DIR_FD_READS = os.stat in os.supports_dir_fd and os.open in os.supports_dir_fd
_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
# A path longer than the limit even from the root is walked in pieces of at
# most this many bytes (far under every platform's limit).
_PATH_PIECE_BYTES = 512


class _ListedReader:
    """Read the metadata of paths git lists, relative to the repository root."""

    def __init__(self, repo_root: Path) -> None:
        self._root = os.fsencode(repo_root)
        self._fd = os.open(self._root, _DIR_OPEN_FLAGS) if _DIR_FD_READS else None

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def lstat(self, rel: bytes) -> os.stat_result:
        if self._fd is None:
            return os.lstat(os.path.join(self._root, rel))
        try:
            return os.lstat(rel, dir_fd=self._fd)
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
        # Too long even from the root: open the folders above it piece by
        # piece (no folder is listed), then read the last name from there.
        *folders, name = rel.split(b"/")
        opened: list[int] = []
        fd = self._fd
        try:
            piece: list[bytes] = []
            for folder in (*folders, None):
                size = sum(len(part) + 1 for part in piece)
                if piece and (folder is None or size + len(folder) > _PATH_PIECE_BYTES):
                    fd = os.open(b"/".join(piece), _DIR_OPEN_FLAGS, dir_fd=fd)
                    opened.append(fd)
                    piece = []
                if folder is not None:
                    piece.append(folder)
            return os.lstat(name, dir_fd=fd)
        finally:
            for extra in opened:
                os.close(extra)


def _entry_hash(raw: bytes, reader: _ListedReader) -> int | None:
    """Hash one listed path with its metadata; None when it cannot be read.

    A path git lists that is not on disk (an index path deleted from the
    worktree, or one removed since the listing) is hashed as absent: that is
    a stable state, and its return or removal still changes the hash.
    """
    try:
        st = reader.lstat(raw.rstrip(b"/"))
    except (FileNotFoundError, NotADirectoryError):
        fields = b"absent"
    except OSError:
        return None
    else:
        fields = (
            f"{st.st_mode}\0{st.st_size}\0{st.st_mtime_ns}\0{st.st_ctime_ns}\0{st.st_ino}"
        ).encode()
    return int.from_bytes(hashlib.sha256(raw + b"\0" + fields).digest()[:16], "big")


# How long a caller waits past a time limit for the reads to notice it.
_READ_GRACE_S = 0.25


def _finishes_within(seconds: float, work: Callable[[], None]) -> bool:
    """Run ``work`` apart from the caller; False when it has not ended in time.

    A metadata read that stalls (a dead network mount) cannot be interrupted
    from Python, so no check between reads can hold a time limit. The reads
    therefore run in a daemon thread and the caller stops waiting at the
    limit. A thread left behind is stuck in its read, publishes nothing (the
    callers close its results first) and ends with the process. The cost is
    one thread start per call, not per read.
    """
    failure: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as exc:  # re-raised in the caller below
            failure.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(max(0.0, seconds))
    if thread.is_alive():
        return False
    if failure:
        raise failure[0]
    return True


def _bounded_paths_summary(
    repo_root: Path, paths: list[str], budget_s: float
) -> dict[str, Any]:
    """Return a metadata digest of every loose-dir path, within ``budget_s`` seconds.

    Every path is covered (see ``_untracked_summaries``): a sample would
    leave an edit outside it unseen. Out of time gives ``{"unknown": True}``:
    the limit is checked before each read and again before the digest is
    published, and a single read that stalls is left behind
    (``_finishes_within``).
    """
    deadline = time.monotonic() + budget_s
    result: list[dict[str, Any]] = []

    def work() -> None:
        reader = _ListedReader(repo_root)
        try:
            total = 0
            for rel in paths:
                if time.monotonic() >= deadline:
                    return
                entry = _entry_hash(os.fsencode(rel), reader)
                if entry is None:
                    result.append({"error": True})
                    return
                total = (total + entry) % _DIGEST_MODULUS
        finally:
            reader.close()
        result.append({
            "format": _UNTRACKED_SUMMARY_FORMAT,
            "entry_count": len(paths),
            "digest": f"{total:032x}",
        })

    if budget_s <= 0 or not _finishes_within(budget_s + _READ_GRACE_S, work):
        return {"unknown": True}
    # Anything finished after the limit is unknown, a read error included:
    # an error reported late would count the folder as changed every time.
    if not result or time.monotonic() >= deadline:
        return {"unknown": True}
    return result[0]


def _stale_listing_summary(summary: dict[str, Any]) -> bool:
    if summary.get("unknown"):
        return False
    from_listing = "visited" in summary or "listed" in summary
    return from_listing and summary.get("format") != _UNTRACKED_SUMMARY_FORMAT


_NOTES_SUMMARY_KEYS = ("notes", "notes_more")


def _overflow_change(before: Any, after: Any) -> str | None:
    """How a shared overflow_dirs entry changed: None, ``"notes"`` or ``"work"``.

    ``"notes"`` when only the notes inside it changed (see
    ``_untracked_summaries``); any other change, or one that cannot be told
    apart, is ``"work"``.
    """
    if not _overflow_changed(before, after):
        return None
    b_sum = before.get("summary") if isinstance(before, dict) else None
    a_sum = after.get("summary") if isinstance(after, dict) else None
    if not (isinstance(b_sum, dict) and isinstance(a_sum, dict)):
        return "work"
    if not all(key in b_sum and key in a_sum for key in _NOTES_SUMMARY_KEYS):
        return "work"
    if _stale_listing_summary(b_sum) or _stale_listing_summary(a_sum):
        return "work"
    b_stat, a_stat = before.get("stat"), after.get("stat")
    if not (isinstance(b_stat, dict) and isinstance(a_stat, dict)):
        return "work"
    for field in ("mode", "ino"):
        if b_stat.get(field) != a_stat.get(field):
            return "work"
    project = {k: v for k, v in b_sum.items() if k not in _NOTES_SUMMARY_KEYS}
    if project != {k: v for k, v in a_sum.items() if k not in _NOTES_SUMMARY_KEYS}:
        return "work"
    if not _overflow_notes_changed(before, after):
        return "work"  # malformed notes evidence: cannot be told apart
    return "notes"


def _overflow_notes_changed(
    before: Any, after: Any, unowned: set[str] | None = None
) -> list[str]:
    """The notes folders whose evidence differs between two overflow entries.

    Each is the folder itself as git spells it (``projects/lab/.living``),
    wherever it lies below the capped folder: the capped folder owns none of
    the notes folders inside it, so a change is reported under the folder it
    happened in and classified from there.
    """
    b_sum = before.get("summary") if isinstance(before, dict) else None
    a_sum = after.get("summary") if isinstance(after, dict) else None
    if not (isinstance(b_sum, dict) and isinstance(a_sum, dict)):
        return []
    changed: set[str] = set()
    # ``notes``: one entry per notes folder. ``notes_more``: the notes
    # folders past ``_NOTES_FOLDERS_PER_DIR`` together, under a label that
    # is itself a notes path (``<capped folder>/*/.living``) and that no
    # session owns (``_Delta.unowned``).
    b_notes, a_notes = b_sum.get("notes"), a_sum.get("notes")
    b_more, a_more = b_sum.get("notes_more"), a_sum.get("notes_more")
    if not all(isinstance(m, dict) for m in (b_notes, a_notes, b_more, a_more)):
        return []

    def spills(more: dict[str, Any]) -> bool:
        return any(isinstance(v, list) and v and v[0] for v in more.values())

    b_spills, a_spills = spills(b_more), spills(a_more)
    membership_moved = False
    for folder in set(b_notes) | set(a_notes):
        if not (isinstance(folder, str) and _is_notes_path(folder + "/")):
            continue
        if folder in b_notes and folder in a_notes:
            if b_notes[folder] != a_notes[folder]:
                changed.add(folder)
        elif (folder in b_notes and a_spills) or (folder in a_notes and b_spills):
            # The folder may only have moved into or out of the folders
            # tracked one by one (another folder's arrival or departure
            # reorders them), so it is no evidence about this folder.
            membership_moved = True
        else:
            changed.add(folder)
    for label in set(b_more) | set(a_more):
        if isinstance(label, str) and _is_notes_path(label + "/") and (
            membership_moved or b_more.get(label) != a_more.get(label)
        ):
            changed.add(label)
            if unowned is not None:
                # Reported for the folders past the limit, whoever they are:
                # a real folder spelled like the label owns none of it.
                unowned.add(label)
    return sorted(changed)


def _overflow_changed(before: Any, after: Any) -> bool:
    """Return True if a shared overflow_dirs entry changed between baseline and current."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return True
    b_stat = before.get("stat")
    a_stat = after.get("stat")
    if not isinstance(b_stat, dict) or not isinstance(a_stat, dict):
        return True
    b_sum = before.get("summary")
    a_sum = after.get("summary")
    if not isinstance(b_sum, dict) or not isinstance(a_sum, dict):
        return True
    if b_sum.get("error") or a_sum.get("error"):
        return True
    # A git-listing summary written by an older runtime (``visited``, or
    # ``listed`` without the current format) cannot be compared with a new
    # one, and the directory's own metadata misses an edit made in place. So
    # it counts as a change: one triage after an upgrade, after which the
    # next baseline holds a current summary.
    if _stale_listing_summary(b_sum) or _stale_listing_summary(a_sum):
        return True
    # A summary covers every path git lists: additions, deletions and
    # metadata edits of untracked files. The directory's own mtime and size
    # also move for ignored files (a rotated log) and tracked-file operations
    # (a checkout, an atomic write), so they are compared only when a listing
    # ran out of time and left no summary to compare.
    #
    # Out of time ("unknown") is deliberately not "changed": a folder too
    # large to fingerprint within the time limit would then be reported on
    # every turn although nothing in it moved. The cost is stated, not
    # hidden: while either side is unknown, an in-place edit of a file inside
    # (which moves no directory metadata) is seen only through activity
    # records, tracked paths and staging.
    if b_sum.get("unknown") or a_sum.get("unknown"):
        stat_fields: tuple[str, ...] = ("mode", "size", "mtime_ns", "ctime_ns", "ino")
    else:
        stat_fields = ("mode", "ino")
    for field in stat_fields:
        if b_stat.get(field) != a_stat.get(field):
            return True
    if b_sum.get("unknown") or a_sum.get("unknown"):
        return False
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
    count_budget_s = _env_int(
        "MYCELIUM_UNTRACKED_COUNT_BUDGET_MS", UNTRACKED_COUNT_BUDGET_MS
    ) / 1000
    recount_timeout_s = _env_int(
        "MYCELIUM_UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS", UNTRACKED_EXPANDED_RECOUNT_TIMEOUT_MS
    ) / 1000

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
        "--porcelain=v2",
        "-z",
        "--untracked-files=normal",
        strict=True,
    )
    # The recount budget starts after git status, which can be slow in a
    # big repository; its spending is also never read as a change (below).
    count_deadline = time.monotonic() + count_budget_s
    entries: dict[str, dict[str, Any]] = {}
    overflow_dirs: dict[str, dict[str, Any]] = {}
    prior_overflow_dirs: list[tuple[str, str]] = []
    candidate_dirs: list[tuple[str, str]] = []
    loose_by_parent: dict[str, list[str]] = {}
    split_overflow_files: dict[str, list[str]] = {}
    split_overflow_dirs: dict[str, list[str]] = {}

    for status, path, previous_path, index_oid in _parse_porcelain_records(payload):
        if status == "!!":
            continue
        if _is_runtime_path(path):
            if (
                previous_path is not None
                and "R" in status
                and not _is_runtime_path(previous_path)
            ):
                # A project file moved into a runtime folder: its old path
                # was removed, and that removal is project work. (A copy
                # leaves its source alone, and a source with a record of its
                # own keeps it.)
                entries.setdefault(previous_path, {
                    "status": status,
                    "previous_path": None,
                    "stat": _metadata(repo_root, previous_path),
                    "index": None,
                })
            continue
        if status != "??":
            entries[path] = {
                "status": status,
                "previous_path": previous_path,
                "stat": _metadata(repo_root, path.rstrip("/") if path.endswith("/") else path),
            }
            if index_oid != _UNKNOWN_INDEX:
                entries[path]["index"] = index_oid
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

    summarize: list[str] = []  # capped directories, fingerprinted at the end
    # Loose groups share one time limit: each group's own would add up, one
    # stalled read per group, past a host's hook timeout.
    loose_deadline: list[float] = []

    def _overflow_entry(
        rel_dir: str,
        reason: str,
        kind: str,
        *,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "status": "??",
            "capped": True,
            "reason": reason,
            "kind": kind,
            "stat": _metadata(repo_root, rel_dir),
            "summary": None,
        }
        if kind == "loose_dir" and paths is not None:
            if not loose_deadline:
                loose_deadline.append(time.monotonic() + recount_timeout_s)
            entry["summary"] = _bounded_paths_summary(
                repo_root, paths, loose_deadline[0] - time.monotonic()
            )
        else:
            # Fingerprinted from git's listing in one batch at the end.
            summarize.append(rel_dir)
            entry["_summarize"] = rel_dir
        return entry

    def _expand(paths: list[str]) -> None:
        for p in paths:
            entries[p] = {
                "status": "??",
                "previous_path": None,
                "stat": _metadata(repo_root, p.rstrip("/") if p.endswith("/") else p),
            }

    # Untracked directories are counted only by git, which skips ignored
    # paths, in a subprocess killed with its process group at a timeout. No
    # directory is read in this process: an ignored network mount that stalls
    # would block it where no timer can interrupt the call.
    #
    # Whether a count finishes in time must not change what Stop reports: a
    # directory keeps its snapshot form unless a count proves it crossed
    # dir_cap. Directories the snapshot already sized are counted under a
    # timeout of their own (a directory that grew enough to make git take
    # that long did change), and one capped for the budget stays capped.
    prior_expanded = sorted((p, r) for p, r in candidate_dirs if p in expanded_prefixes)
    new_candidates = sorted((p, r) for p, r in candidate_dirs if p not in expanded_prefixes)
    recounted: list[tuple[str, str]] = list(prior_expanded)
    for path, rel_dir in sorted(prior_overflow_dirs):
        prior_meta = known_untracked_overflow[path]
        prior_reason = prior_meta.get("reason", "dir_cap") if isinstance(prior_meta, dict) else "dir_cap"
        if prior_reason in _STICKY_CAP_REASONS:
            overflow_dirs[path] = _overflow_entry(rel_dir, prior_reason, "untracked_dir")
        else:
            recounted.append((path, rel_dir))
    # A capped directory that git now lists piecemeal (a file inside it was
    # staged) is recounted as a whole.
    for d in sorted(set(split_overflow_files) | set(split_overflow_dirs)):
        prior_meta = known_untracked_overflow[d]
        prior_reason = prior_meta.get("reason", "dir_cap") if isinstance(prior_meta, dict) else "dir_cap"
        if prior_reason in _STICKY_CAP_REASONS:
            overflow_dirs[d] = _overflow_entry(d.rstrip("/"), prior_reason, "untracked_dir")
        else:
            recounted.append((d, d.rstrip("/")))

    # 1. Directories expanded or dir_cap-capped at the snapshot are expanded
    #    while within dir_cap (so shrinking below it is seen), else capped.
    total_expanded = 0
    recounts, recount_listed = _untracked_under(
        repo_root,
        [rel_dir for _, rel_dir in recounted],
        keep_budget=None,
        limit=dir_cap,
        call_timeout=recount_timeout_s,
    )
    for path, rel_dir in recounted:
        if _is_int(recounts[rel_dir]):
            _expand(recount_listed[rel_dir])
            total_expanded += len(recount_listed[rel_dir])
        else:
            overflow_dirs[path] = _overflow_entry(rel_dir, "dir_cap", "untracked_dir")

    # 2. New directories over dir_cap are capped. The rest compete by exact
    #    count; the listing keeps paths only for the smallest ones that fit in
    #    what is left of the total, so memory stays bounded by the total cap.
    new_counts, new_listed = _untracked_under(
        repo_root,
        [rel_dir for _, rel_dir in new_candidates],
        keep_budget=max(0, total_cap - total_expanded),
        limit=dir_cap,
        deadline=count_deadline,
    )
    # (count, overflow key, kind, path for the overflow stat, loose paths or None)
    competing: list[tuple[int, str, str, str, list[str] | None]] = []
    for path, rel_dir in new_candidates:
        count = new_counts[rel_dir]
        if count is _OUT_OF_TIME:
            overflow_dirs[path] = _overflow_entry(rel_dir, "count_budget", "untracked_dir")
        elif count is None:
            overflow_dirs[path] = _overflow_entry(rel_dir, "dir_cap", "untracked_dir")
        else:
            competing.append((count, path, "untracked_dir", rel_dir, None))

    # 3. Loose untracked files in tracked directories, grouped by parent directory.
    staged_loose_by_parent: dict[str, list[str]] = {}
    if baseline_files is not None:
        for p, entry in entries.items():
            if (
                not p.endswith("/")
                and p not in baseline_files
                and str(entry.get("status", ""))[:1] == "A"
            ):
                staged_loose_by_parent.setdefault(_loose_parent(p), []).append(p)
    for parent in sorted(loose_by_parent):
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
        elif len(paths) > dir_cap:
            overflow_dirs[parent] = _overflow_entry(
                stat_rel, "dir_cap", "loose_dir", paths=paths
            )
            continue
        elif parent not in expanded_loose_parents:
            competing.append((len(paths), parent, "loose_dir", stat_rel, paths))
            continue
        _expand(paths)
        total_expanded += len(paths)

    # 4. The total cap. New groups (untracked directories and loose files of
    #    one directory) are expanded smallest first, so the total collapses
    #    the largest new groups and never a small directory or a few root
    #    files that merely sort after big directories by name. Groups kept
    #    from the snapshot were counted first and are never collapsed here.
    chosen: list[tuple[str, str]] = []
    for count, key, kind, stat_rel, paths in sorted(competing, key=lambda item: item[:2]):
        if total_expanded + count > total_cap:
            overflow_dirs[key] = _overflow_entry(stat_rel, "total_cap", kind, paths=paths)
            continue
        total_expanded += count
        if paths is None:
            chosen.append((key, stat_rel))
        else:
            _expand(paths)
    # The chosen directories are a smallest-first run within the budget, so
    # the listing above kept them; relist any it could not (a failed batch or
    # an unexpected listing order).
    missing = [rel_dir for _, rel_dir in chosen if rel_dir not in new_listed]
    relisted, relisted_paths = _untracked_under(
        repo_root, missing, keep_budget=None, limit=dir_cap, call_timeout=recount_timeout_s
    )
    for path, rel_dir in chosen:
        if rel_dir in new_listed:
            _expand(new_listed[rel_dir])
        elif _is_int(relisted[rel_dir]):
            _expand(relisted_paths[rel_dir])
        else:
            overflow_dirs[path] = _overflow_entry(rel_dir, "count_budget", "untracked_dir")
    summaries = _untracked_summaries(repo_root, summarize, recount_timeout_s)
    for meta in overflow_dirs.values():
        pending_dir = meta.pop("_summarize", None)
        if pending_dir is not None:
            meta["summary"] = summaries.get(pending_dir, {"error": True})
    return entries, overflow_dirs


_UNTRACKED_CHUNK = 200


def _stream_untracked(
    repo_root: Path,
    chunk: list[str],
    timeout: float,
    owners: dict[bytes, str],
    visit: Callable[[str, bytes], None],
    *,
    cached: bool = False,
    others: bool = True,
    skip: tuple[bytes, ...] = _RUNTIME_RAW,
) -> str:
    """Stream git's untracked listing under ``chunk``, calling ``visit(dir, raw path)``.

    Paths inside a folder named in ``skip`` are never visited (runtime
    folders by default). With ``cached`` the index entries under ``chunk`` are
    listed too (alone when ``others`` is False): every path git does not
    ignore. ``owners`` maps each directory's encoded name
    plus "/" to the directory. Returns "ok", "failed" (git could not run or
    exited nonzero) or "timeout". git runs in its own process group, killed
    as a whole after ``timeout`` seconds, so neither git nor a child holding
    its output can stall the read. Nothing here reads a directory in this
    process.
    """
    if timeout <= 0:
        return "timeout"
    try:
        process = subprocess.Popen(
            [
                "git",
                "-C",
                str(repo_root),
                "ls-files",
                *(("--others",) if others else ()),
                *(("--cached",) if cached else ()),
                "--exclude-standard",
                "-z",
                "--",
                *chunk,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_env(),
            start_new_session=hasattr(os, "killpg"),
        )
    except OSError:
        return "failed"
    assert process.stdout is not None
    timed_out: list[bool] = []

    def expire() -> None:
        timed_out.append(True)
        try:
            if hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, expire) if timeout != math.inf else None
    if timer is not None:
        timer.start()
    pending = b""
    prefix = b""
    owner: str | None = None
    try:
        with process.stdout:
            while True:
                block = process.stdout.read(65536)
                if not block:
                    break
                records = (pending + block).split(b"\0")
                pending = records.pop()
                for raw in records:
                    if timed_out:
                        break  # visits may read the disk: none past the limit
                    if _raw_inside(raw, skip):
                        continue
                    if owner is None or not raw.startswith(prefix):
                        index = raw.find(b"/")
                        while index != -1 and raw[: index + 1] not in owners:
                            index = raw.find(b"/", index + 1)
                        if index == -1:
                            continue
                        prefix = raw[: index + 1]
                        owner = owners[prefix]
                    visit(owner, raw)
    finally:
        if timer is not None:
            timer.cancel()
        returncode = process.wait()
    if timed_out:
        return "timeout"
    return "ok" if returncode == 0 else "failed"


_UNTRACKED_SUMMARY_FORMAT = 7
# Notes folders fingerprinted one by one per capped directory, so memory
# stays bounded. The further ones share one notes digest (``notes_more``),
# still apart from project files: notes are never work, however many folders
# hold them. Whose notes changed is then unknown, so the change is reported
# under ``<capped folder>/*/.living/``: a notes path that no session owns (a
# session rooted in a subproject gets no credit for it; one whose scope
# holds the capped folder counts it like any notes in its scope).
_NOTES_FOLDERS_PER_DIR = 256
_NOTES_MORE_OWNER = "*"


class _ListingProgress:
    """Which directories a sorted git listing has finished.

    git lists the paths of each directory together, in byte order of the
    directory's prefix. Once the listing is inside one directory, every
    directory whose prefix sorts before it is complete, the ones with no
    path included. A listing cut off by a time limit therefore still
    answers for those; only the directory it was in, and the later ones,
    are unknown. One that ever moved backwards answers for none.
    """

    def __init__(self) -> None:
        self.reached: bytes | None = None
        self.ordered = True

    def enter(self, prefix: bytes) -> None:
        if self.reached is not None and prefix < self.reached:
            self.ordered = False
        self.reached = prefix

    def finished(self, prefix: bytes) -> bool:
        return self.ordered and self.reached is not None and prefix < self.reached


class _ChunkSummaries:
    """What one batch of capped directories has read so far.

    The reads run apart from the caller (``_finishes_within``); ``lock``
    lets the caller close the results at the time limit and keep exactly the
    directories that were finished by then.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.closed = False
        # owner -> [listed paths, sum of hashes, {notes folder: [count, sum]},
        #           [count, sum] of the notes folders past the limit]
        self.totals: dict[str, list[Any]] = {}
        self.unreadable: set[str] = set()
        # Where the untracked listing is; None until it has begun.
        self.progress = _ListingProgress()
        self.outcome: str | None = None
        # A read ran into the time limit; nothing after it was recorded.
        self.late = False

    def add(self, owner: str, raw: bytes, entry: int | None) -> None:
        with self.lock:
            if self.closed:
                return
            if entry is None:
                self.unreadable.add(owner)
                return
            total = self.totals.setdefault(owner, [0, 0, {}, [0, 0]])
            location = path_class.notes_location(os.fsdecode(raw))
            if location is not None:
                folder = location[1]
                if folder in total[2] or len(total[2]) < _NOTES_FOLDERS_PER_DIR:
                    total = total[2].setdefault(folder, [0, 0])
                else:
                    total = total[3]
            total[0] += 1
            total[1] = (total[1] + entry) % _DIGEST_MODULUS

    def summary(self, rel_dir: str) -> dict[str, Any]:
        if rel_dir in self.unreadable:
            return {"error": True}
        count, total, notes, more = self.totals.get(rel_dir, (0, 0, {}, (0, 0)))
        more_label = f"{rel_dir}/{_NOTES_MORE_OWNER}/{path_class.NOTES_DIR}"
        return {
            "format": _UNTRACKED_SUMMARY_FORMAT,
            "listed": count,
            "digest": f"{total:032x}",
            "notes": {
                folder: [n_count, f"{n_total:032x}"]
                for folder, (n_count, n_total) in sorted(notes.items())
            },
            "notes_more": {more_label: [more[0], f"{more[1]:032x}"]},
        }


def _untracked_summaries(
    repo_root: Path, rel_dirs: list[str], call_timeout: float
) -> dict[str, dict[str, Any]]:
    """Fingerprint capped directories from every path git does not ignore in them.

    git lists the index paths and then the untracked paths under each
    directory (index paths too, so staging a file inside does not change the
    fingerprint). Every listed path is read with ``lstat`` as the listing
    streams and its name and metadata are folded into an order-independent
    digest (a sum of per-path hashes), so an edit, rename, addition or
    removal anywhere in the directory changes the fingerprint, memory stays
    constant per directory, and ignored logs and caches changing inside
    never count. No directory is listed in this process. An earlier format
    covered only the ``dir_cap`` smallest paths, and an edit outside that
    sample was unseen.

    Notes (paths inside a ``.living`` folder, any spelling) are kept apart
    from project files, with a count and digest for each notes folder, keyed
    by that folder's own path. A change to notes alone can then be reported
    as notes rather than work, under the folder it happened in
    (``_overflow_change``, ``_overflow_notes_changed``): a capped directory
    may hold several subprojects, and owns none of their notes.

    The two listings and the reads of one batch share ``call_timeout``. Past
    it, a directory whose untracked listing had already been left behind
    (the listing is sorted, and the index listing had ended) keeps its
    fingerprint; every other directory of the batch is ``{"unknown": True}``
    (compare the directory's own metadata instead; see ``_overflow_changed``
    for why that is not counted as a change). The reads run apart from the
    caller, so one that stalls cannot outlive the limit
    (``_finishes_within``). A listing git fails on, or a listed path whose
    metadata cannot be read, gives ``{"error": True}`` (changed).
    """
    ordered = sorted(set(rel_dirs))
    owners = {os.fsencode(rel_dir) + b"/": rel_dir for rel_dir in ordered}
    prefixes = {rel_dir: prefix for prefix, rel_dir in owners.items()}

    def read_chunk(chunk: list[str], state: _ChunkSummaries, deadline: float) -> None:
        reader = _ListedReader(repo_root)
        untracked = False

        def visit(owner: str, raw: bytes) -> None:
            # The limit counts from before git started, and a read that
            # ends past it is no evidence: nothing after it is recorded, so
            # the listing's progress stops where the limit was reached.
            if state.late or time.monotonic() >= deadline:
                state.late = True
                return
            if untracked:
                # Reaching this path already proves the folders before it
                # finished, whether or not its own read returns in time.
                prefix = prefixes[owner]
                with state.lock:
                    state.progress.enter(prefix)
            entry = _entry_hash(raw, reader)
            if time.monotonic() >= deadline:
                state.late = True
                return
            state.add(owner, raw, entry)

        try:
            outcome = _stream_untracked(
                repo_root, chunk, deadline - time.monotonic(), owners, visit,
                cached=True, others=False,
            )
            if outcome == "ok":
                untracked = True
                outcome = _stream_untracked(
                    repo_root, chunk, deadline - time.monotonic(), owners, visit
                )
                if outcome == "timeout":
                    outcome = "partial"
        finally:
            reader.close()
        with state.lock:
            state.outcome = outcome

    summaries: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ordered), _UNTRACKED_CHUNK):
        chunk = ordered[start : start + _UNTRACKED_CHUNK]
        state = _ChunkSummaries()
        if call_timeout > 0:
            deadline = time.monotonic() + call_timeout
            finished = _finishes_within(
                call_timeout + _READ_GRACE_S,
                lambda chunk=chunk, state=state, deadline=deadline: read_chunk(
                    chunk, state, deadline
                ),
            )
        else:
            finished = True
            state.outcome = "timeout"
        with state.lock:
            state.closed = True
            # A read still running when the wait ended was in the untracked
            # listing only if that listing had begun.
            outcome = state.outcome if finished and not state.late else (
                "partial" if state.progress.reached is not None else "timeout"
            )
            for rel_dir in chunk:
                if outcome == "ok":
                    summaries[rel_dir] = state.summary(rel_dir)
                elif outcome == "partial" and state.progress.finished(prefixes[rel_dir]):
                    summaries[rel_dir] = state.summary(rel_dir)
                elif outcome == "failed":
                    summaries[rel_dir] = {"error": True}
                else:
                    summaries[rel_dir] = {"unknown": True}
    return summaries


def _untracked_under(
    repo_root: Path,
    rel_dirs: list[str],
    *,
    keep_budget: int | None,
    limit: int,
    deadline: float | None = None,
    call_timeout: float | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Count the paths git lists as untracked under each directory, keeping some.

    Returns (counts, kept). A count is the number of paths when it is at most
    ``limit``, None past ``limit`` or when git failed, and ``_OUT_OF_TIME``
    when git had not finished by ``deadline`` (a ``time.monotonic()`` value
    shared by all batches) or within ``call_timeout`` seconds of a batch's
    start. A directory the listing had already finished by then keeps its
    count (``_ListingProgress``, as for ``_untracked_summaries``); only the
    one it was in and the later ones of the batch are out of time. git runs
    in its own process group, killed as a whole at the time limit, so
    neither git nor a child holding its output can stall the read.

    git's listing is read as it streams; no directory holds more than
    ``limit`` + 1 paths in memory. With ``keep_budget`` None the paths of
    every directory within ``limit`` are kept (an empty list for one that
    vanished after git status). Otherwise paths are kept only for the
    smallest directories (by count, then name) whose counts sum to at most
    ``keep_budget``: whenever the kept paths exceed it, the largest kept
    directory is dropped. git lists each directory's paths together, so a
    directory is weighed once complete, and memory stays within
    ``keep_budget`` plus one directory.
    """
    counts: dict[str, Any] = {rel_dir: 0 for rel_dir in rel_dirs}
    kept_raw: dict[str, list[bytes]] = {}
    kept_total = 0
    finished: set[str] = set()
    ordered = sorted(counts)
    rank = {rel_dir: index for index, rel_dir in enumerate(ordered)}
    owners = {os.fsencode(rel_dir) + b"/": rel_dir for rel_dir in ordered}
    prefixes = {rel_dir: prefix for prefix, rel_dir in owners.items()}
    largest: list[tuple[int, int, str]] = []  # heap of (-count, -rank, dir)

    def finish(owner: str, raws: list[bytes]) -> None:
        nonlocal kept_total
        if counts[owner] > limit:
            kept_total -= len(kept_raw.pop(owner, []))
            return
        if keep_budget is None:
            kept_raw.setdefault(owner, []).extend(raws)
            return
        if owner in finished:
            # Listed in two runs: its count is right, its paths incomplete.
            kept_total -= len(kept_raw.pop(owner, []))
            return
        finished.add(owner)
        kept_raw[owner] = raws
        kept_total += len(raws)
        heapq.heappush(largest, (-len(raws), -rank[owner], owner))
        while kept_total > keep_budget and largest:
            _, _, dropped = heapq.heappop(largest)
            if dropped in kept_raw:
                kept_total -= len(kept_raw.pop(dropped))

    def fail(chunk: list[str], outcome: Any) -> None:
        nonlocal kept_total
        for rel_dir in chunk:
            counts[rel_dir] = outcome
            kept_total -= len(kept_raw.pop(rel_dir, []))

    for start in range(0, len(ordered), _UNTRACKED_CHUNK):
        chunk = ordered[start : start + _UNTRACKED_CHUNK]
        timeout = call_timeout if call_timeout is not None else math.inf
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        run: list[Any] = [None, []]  # owner of the current run, its kept paths
        progress = _ListingProgress()

        def visit(
            owner: str,
            raw: bytes,
            run: list[Any] = run,
            progress: _ListingProgress = progress,
        ) -> None:
            if owner != run[0]:
                if run[0] is not None:
                    finish(run[0], run[1])
                run[0], run[1] = owner, []
                progress.enter(prefixes[owner])
            counts[owner] += 1
            if counts[owner] <= limit:
                run[1].append(raw)

        outcome = _stream_untracked(repo_root, chunk, timeout, owners, visit)
        if outcome == "ok" and run[0] is not None:
            finish(run[0], run[1])
        if outcome == "timeout":
            fail(
                [d for d in chunk if not progress.finished(prefixes[d])], _OUT_OF_TIME
            )
        elif outcome == "failed":
            fail(chunk, None)
    for rel_dir, count in counts.items():
        if _is_int(count) and count > limit:
            counts[rel_dir] = None
    kept = {rel_dir: [_decode_path(raw) for raw in raws] for rel_dir, raws in kept_raw.items()}
    if keep_budget is None:
        for rel_dir in rel_dirs:
            if _is_int(counts[rel_dir]):
                kept.setdefault(rel_dir, [])
    return counts, kept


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


def _status_moved(before: Any, after: dict[str, Any] | None) -> bool:
    """The path's git status (or rename source) differs from the baseline's."""
    if not isinstance(before, dict):
        return False
    if after is None:
        return True
    return (
        before.get("status") != after["status"]
        or before.get("previous_path") != after["previous_path"]
    )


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
        self._forms: dict[str, str] = {}
        self._object_format: str | None = None
        self._trust_exec_bit: bool | None = None
        # The mode each recorded path had in the index at the baseline.
        self._index_modes: dict[str, str] = {
            path: entry["index"].partition(" ")[0]
            for path, entry in (baseline.get("files") or {}).items()
            if isinstance(entry, dict) and isinstance(entry.get("index"), str)
        }
        # The file identity each keeps_baseline_bytes success read.
        self._verified: dict[str, tuple[int, int, int, int, int]] = {}
        self.files_left = _env_int(
            "MYCELIUM_COLLECT_CONTENT_BUDGET_FILES", COLLECT_CONTENT_BUDGET_FILES
        )
        self.snapshot_ns = baseline.get("snapshot_started_ns")
        self._kept: dict[str, bool] = {}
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

    def keeps_baseline_bytes(self, path: str, before: Any) -> bool:
        """True when ``path`` provably holds the file the baseline recorded.

        For paths whose git status moved without the file changing: a dirty
        or untracked file committed, staged or added since the snapshot (by
        the user between turns, say) is not a change to the project. Proof
        needs the recorded mode (an executable bit is a change even with the
        same bytes) and a recorded content fingerprint; anything else (no
        fingerprint, a size, mode or type change, an unreadable file) is not
        proof. A path recorded as deleted keeps its state while it is absent.
        Reads are charged to this comparator's budget, and a path past it is
        not proven, so it counts as changed: never hide work to save a read.
        Each path is decided once per collect (the worktree comparison and
        the commit history both ask).
        """
        if path in self._kept:
            return self._kept[path]
        try:
            kept = self._keeps_baseline_bytes(path, before)
        except Exception:  # noqa: BLE001 - a decision must never abort Stop
            kept = False
        self._kept[path] = kept
        return kept

    def staged_forms(self, paths: list[str]) -> dict[str, str]:
        """The index entry git would write for each path's file on disk.

        ``"<mode> <object id>"``, as staging the file now would record it.
        Regular files are hashed by git itself (``hash-object
        --stdin-paths``, so clean filters and line-ending rules apply), in
        one process with a time limit, each name C-quoted as that input
        reads it; a file that changed size, identity or type while git read
        it proves nothing. A symlink's entry is computed from its target.
        Callers pass only paths whose file already proved to hold the
        baseline's bytes (``keeps_baseline_bytes``, which charged the
        budget); a path left out of the result proves nothing.
        """
        regular: list[tuple[str, os.stat_result]] = []
        for path in sorted(set(paths)):
            if path in self._forms:
                continue
            try:
                stat = (self.repo_root / path).lstat()
            except OSError:
                continue
            if self._verified.get(path) != _identity(stat):
                continue  # not the file keeps_baseline_bytes verified
            if stat_module.S_ISLNK(stat.st_mode):
                oid = self._symlink_oid(path)
                if oid is not None:
                    self._forms[path] = f"120000 {oid}"
            elif stat_module.S_ISREG(stat.st_mode):
                regular.append((path, stat))
        if regular:
            try:
                # In a process group of its own: a clean filter git starts is
                # stopped with it at the time limit.
                process = subprocess.Popen(
                    ["git", "-C", str(self.repo_root), "hash-object", "--stdin-paths"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=_git_env(),
                    start_new_session=True,
                )
                try:
                    out, _ = process.communicate(
                        b"".join(_c_quoted(path) + b"\n" for path, _ in regular),
                        timeout=_HASH_TIMEOUT_S,
                    )
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    process.wait()
                    raise
                oids = out.decode("ascii", errors="replace").split()
                if process.returncode == 0 and len(oids) == len(regular):
                    for (path, before), oid in zip(regular, oids):
                        try:
                            after = (self.repo_root / path).lstat()
                        except OSError:
                            continue
                        if _identity(after) != _identity(before):
                            continue
                        self._forms[path] = f"{self._file_mode(path, before)} {oid}"
            except (OSError, subprocess.TimeoutExpired):
                pass
        return {path: self._forms[path] for path in paths if path in self._forms}

    def _file_mode(self, path: str, stat: os.stat_result) -> str:
        """The mode ``git add`` would record for a regular file."""
        if self._trust_exec_bit is None:
            self._trust_exec_bit = _run_git(
                self.repo_root, "config", "--bool", "core.fileMode"
            ).strip() != b"false"
        if self._trust_exec_bit:
            return "100755" if stat.st_mode & 0o100 else "100644"
        # The executable bit on disk is ignored: git keeps the index's mode,
        # or 100644 for a new file.
        mode = self._index_modes.get(path)
        return mode if mode else "100644"

    def _symlink_oid(self, path: str) -> str | None:
        try:
            target = os.fsencode(os.readlink(self.repo_root / path))
        except OSError:
            return None
        if self._object_format is None:
            self._object_format = (
                _run_git(self.repo_root, "rev-parse", "--show-object-format")
                .decode("ascii", errors="replace").strip() or "sha1"
            )
        if self._object_format not in ("sha1", "sha256"):
            return None
        header = b"blob %d\0" % len(target)
        return hashlib.new(self._object_format, header + target).hexdigest()

    def git_holds_baseline(
        self, path: str, before: Any, entry: str | None, forms: dict[str, str]
    ) -> bool:
        """True when git's ``entry`` for ``path`` (index or commit) is the baseline's.

        Either the entry staged at the baseline, or what staging the
        baseline's file would have written: the file still holds the
        baseline's bytes (``keeps_baseline_bytes``) and hashes, as git would
        store it, to ``entry``'s object. The mode is compared with the entry
        staged at the baseline when there was one, else with the file's.
        ``entry`` None (no file in git) matches a baseline with no file.
        """
        if not isinstance(before, dict):
            return False
        staged_then = before.get("index")
        if entry is not None and entry == staged_then:
            return True
        if not self.keeps_baseline_bytes(path, before):
            return False
        if entry is None:
            return before.get("stat") is None
        form = forms.get(path)
        if form is None:
            return False
        mode, _, oid = entry.partition(" ")
        form_mode, _, form_oid = form.partition(" ")
        # The mode staged at the baseline, or the baseline file's own (its
        # mode is part of what keeps_baseline_bytes proved).
        modes = {form_mode}
        if isinstance(staged_then, str):
            modes.add(staged_then.partition(" ")[0])
        return oid == form_oid and mode in modes

    def _keeps_baseline_bytes(self, path: str, before: Any) -> bool:
        if not isinstance(before, dict) or "stat" not in before:
            return False
        old = before["stat"]
        new = _metadata(self.repo_root, path)
        if old is None:
            return new is None
        if not isinstance(old, dict) or new is None:
            return False
        if not _is_int(old.get("mode")) or old["mode"] != new["mode"]:
            return False
        expected = old.get("content")
        if not isinstance(expected, dict):
            return False
        kind = expected.get("kind")
        if kind == "file":
            if expected.get("size") != new["size"]:
                return False
            if self.files_left <= 0 or new["size"] > self.bytes_left:
                return False
            self.files_left -= 1
            self.bytes_left -= new["size"]
        elif kind != "symlink":
            return False
        if _content_fingerprint(self.repo_root / path, scanned=new) != expected:
            return False
        self._verified[path] = (
            new["ino"], new["size"], new["mtime_ns"], new["ctime_ns"], new["mode"]
        )
        return True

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
    for relative, path in _reflection_paths(repo_root, candidates):
        fingerprint = _content_fingerprint(path)
        if fingerprint is not None:
            state[relative] = fingerprint
    return state


def _reflection_paths(
    repo_root: Path, candidates: Iterable[Path]
) -> Iterable[tuple[str, Path]]:
    """The candidates that are notes, each with its repository-relative path.

    Walking ``findings/`` can reach what is not notes at all: a host's
    runtime folder there (``findings/.codex/``) is no reflection.
    """
    for path in candidates:
        relative = path.relative_to(repo_root).as_posix()
        if path_class.classify(relative) != path_class.RUNTIME:
            yield relative, path


def _reflection_entries(recorded: dict[str, Any]) -> dict[str, Any]:
    """A recorded reflection map without the paths ``_reflection_paths`` leaves out."""
    return {
        path: fingerprint
        for path, fingerprint in recorded.items()
        if not isinstance(path, str) or path_class.classify(path) != path_class.RUNTIME
    }


def bash_note_hashes(
    repo_root: Path,
    session_dirs: Iterable[str] = (),
    *,
    nested_roots: Iterable[str] | None = None,
) -> dict[str, str] | None:
    """Small, bounded subset of Stop's eligible notes for pre/post call comparison.

    Covers the repository root's ``.living/`` plus any eligible nested subproject
    ``.living/`` roots on the session's ancestor path (never sibling projects).
    Returns ``{}`` when ``.living/`` exists with no reflection files yet, or
    ``None`` when ``.living/`` is absent, symlinked, or exceeds safety caps.
    The full Stop baseline remains authoritative; two snapshots establish only
    that a reflection file changed during the call, not intra-command order.
    """
    root = repo_root / ".living"
    if root.is_symlink() or not root.is_dir():
        return None
    if nested_roots is None:
        resolved_nested = (
            discover_nested_living_roots(repo_root, anchors=list(session_dirs))
            if session_dirs
            else []
        )
    else:
        resolved_nested = list(nested_roots)
    living_dirs: list[Path] = [root]
    for rel_sub in resolved_nested:
        if not isinstance(rel_sub, str) or not rel_sub or "\0" in rel_sub:
            return None
        sub_path = Path(rel_sub)
        if sub_path.is_absolute() or ".." in sub_path.parts:
            return None
        sub_living = repo_root / sub_path / ".living"
        if sub_living.is_symlink() or not sub_living.is_dir():
            return None
        living_dirs.append(sub_living)
    paths: list[Path] = []
    findings_seen = 0
    out: dict[str, str] = {}
    try:
        for living_dir in living_dirs:
            paths.extend(living_dir / name for name in LIVING_FILES)
            findings = living_dir / "findings"
            if findings.is_symlink():
                return None
            if findings.is_dir():
                with os.scandir(findings) as entries:
                    for entry in entries:
                        findings_seen += 1
                        if findings_seen > 64:
                            return None
                        if entry.is_symlink():
                            return None
                        if entry.is_file(follow_symlinks=False):
                            paths.append(Path(entry.path))
        budget = 2 * 1024 * 1024
        for key, path in _reflection_paths(repo_root, paths):
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue
            if stat_module.S_ISLNK(st.st_mode) or not stat_module.S_ISREG(st.st_mode):
                return None
            budget -= st.st_size
            if budget < 0:
                return None
            fp = _content_fingerprint(path, scanned={
                "mode": st.st_mode, "size": st.st_size, "ino": st.st_ino,
            })
            if not fp or fp["kind"] != "file":
                return None
            out[key] = fp["sha256"]
    except OSError:
        return None
    return out


def bash_note_snapshot(
    repo_root: Path, session_dirs: Iterable[str] = ()
) -> tuple[dict[str, str], list[str]] | None:
    """Capture both bounded note hashes and the eligible nested roots covered."""
    nested = (
        discover_nested_living_roots(repo_root, anchors=list(session_dirs))
        if session_dirs
        else []
    )
    hashes = bash_note_hashes(repo_root, nested_roots=nested)
    if hashes is None:
        return None
    return hashes, nested


def notes_during_bash(
    repo_root: Path,
    host: str,
    session: str,
    call: str,
    *,
    state_dir: Path | None = None,
    session_dirs: Iterable[str] = (),
    baseline_path: Path | None = None,
    session_baseline_path: Path | None = None,
) -> bool:
    """True when this matched, non-overlapping foreground Bash call changed notes.

    Rejects ALL overlapping calls (journaled same-session/foreign/subagent and
    unjournaled open markers), potentially active detached background writers,
    histories spanning journal compaction, missing or tampered sidecars, and
    post-close races where a later call started before validation. Captures
    post-call note hashes BEFORE scanning open markers and reading the journal
    so a concurrent writer starting during hashing is caught. Includes eligible
    subproject `.living/` roots on the session's path that were also snapshotted
    at Pre. Two snapshots cannot prove intra-command order; prefer running the
    bundled note writer in its own step when ordering matters.
    """
    import io_observer as io
    import mycelium_guards

    state = state_dir if state_dir is not None else (repo_root / ".mycelium")
    journal = io.journal_path(state)
    io_root = state / "io"
    if (
        not (host and session and call)
        or state.is_symlink()
        or io_root.is_symlink()
        or journal.parent.is_symlink()
    ):
        return False
    try:
        sidecar = io.read_note_hashes_for_call(
            state, host, session, call, io_root=io_root
        )
        if (
            not isinstance(sidecar, dict)
            or sidecar.get("version") != 1
            or sidecar.get("host") != host
            or sidecar.get("session") != session
            or sidecar.get("call") != call
            or not isinstance(sidecar.get("jid"), str)
            or not sidecar["jid"]
            or type(sidecar.get("pre_seq")) is not int
            or sidecar["pre_seq"] <= 0
            or not isinstance(sidecar.get("repo_root"), str)
            or mycelium_guards.same_file(repo_root, sidecar["repo_root"]) is not True
        ):
            return False
        raw_nested = sidecar.get("nested_roots", [])
        if not isinstance(raw_nested, list) or not all(
            isinstance(r, str) and bool(r) and "\0" not in r for r in raw_nested
        ):
            return False
        before = sidecar.get("note_hashes")
        if not isinstance(before, dict) or not all(
            isinstance(k, str)
            and isinstance(v, str)
            and len(v) == 64
            and set(v) <= set("0123456789abcdef")
            for k, v in before.items()
        ):
            return False
        # Only compare subproject notes roots that were snapshotted at Pre,
        # eligible for this session's path, AND recorded in the baseline Stop
        # will actually read (when baseline paths are supplied). Match roots by
        # filesystem identity so case-only path differences do not drop a valid
        # subproject root, while retaining the Pre spelling for `before` lookup.
        def _same_root(a: str, b: str) -> bool:
            if a == b:
                return True
            return mycelium_guards.same_file(repo_root / a, repo_root / b) is True

        def _safe_load_snapshot(path: Path) -> tuple[str, dict[str, Any] | None]:
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            try:
                sfd = os.open(path, flags)
            except FileNotFoundError:
                return "missing", None
            except OSError:
                return "invalid", None
            try:
                st_b = os.fstat(sfd)
                if not stat_module.S_ISREG(st_b.st_mode) or st_b.st_size > 8 * 1024 * 1024:
                    return "invalid", None
                with os.fdopen(sfd, "rb") as bfh:
                    sfd = -1
                    raw_b = bfh.read(8 * 1024 * 1024 + 1)
                if len(raw_b) > 8 * 1024 * 1024:
                    return "invalid", None
                parsed_b = json.loads(raw_b.decode("utf-8"))
                return ("ok", parsed_b) if isinstance(parsed_b, dict) else ("invalid", None)
            except (OSError, UnicodeDecodeError, ValueError):
                return "invalid", None
            finally:
                if sfd >= 0:
                    try:
                        os.close(sfd)
                    except OSError:
                        pass

        post_nested = (
            discover_nested_living_roots(repo_root, anchors=list(session_dirs))
            if session_dirs
            else []
        )
        eligible_nested: list[str] = []
        for pre_rel in raw_nested:
            if os.path.isabs(pre_rel) or ".." in Path(pre_rel).parts:
                continue
            if not any(_same_root(pre_rel, p_rel) for p_rel in post_nested):
                continue
            if any(_same_root(pre_rel, kept_rel) for kept_rel in eligible_nested):
                continue
            eligible_nested.append(pre_rel)
        if eligible_nested and (baseline_path is not None or session_baseline_path is not None):
            active_bl: dict[str, Any] | None = None
            if baseline_path is not None:
                st_bl, data_bl = _safe_load_snapshot(baseline_path)
                if st_bl == "ok":
                    active_bl = data_bl
                elif st_bl == "missing" and session_baseline_path is not None:
                    st_sb, data_sb = _safe_load_snapshot(session_baseline_path)
                    if st_sb == "ok":
                        active_bl = data_sb
            elif session_baseline_path is not None:
                st_sb, data_sb = _safe_load_snapshot(session_baseline_path)
                if st_sb == "ok":
                    active_bl = data_sb
            if active_bl is not None:
                bl_roots = _baseline_nested_roots(active_bl)
                eligible_nested = [
                    pre_rel
                    for pre_rel in eligible_nested
                    if any(_same_root(pre_rel, bl_rel) for bl_rel in bl_roots)
                ]
            else:
                eligible_nested = []
        eligible_nested.sort()
        # Capture post-call note hashes BEFORE scanning open markers and reading
        # the journal (matching io_observer.post() ordering), so a concurrent
        # call starting before or during hashing cannot slip past overlap checks.
        after = bash_note_hashes(repo_root, nested_roots=eligible_nested)
        if not after or not any(before.get(k) != v for k, v in after.items()):
            return False
        # Scan open markers BEFORE reading the journal so a call leaving the
        # marker set to enter the journal cannot fall between the two reads.
        markers = io.unjournaled_open_calls(
            state, {}, call, own_host=host, own_session=session
        )
        if not io.journal_intact(journal):
            return False
        records, torn = io._read_journal_strict(journal)
        key = io.interval_key(host, session, call)
        intervals = io._intervals(records)
        own = intervals.get(key)
        if (
            torn
            or not own
            or own.expired
            or own.background
            or own.tool != "Bash"
            or own.pre_seq <= 0
            or own.agent is not None
            or own.detached
            or not own.command_checked
            or not 0 <= time.time_ns() - own.pre_wall_ns < io.OPEN_INTERVAL_MAX_SECONDS * 10**9
        ):
            return False
        starts = [
            r for r in records
            if r.get("ev") == "pre"
            and (r.get("host"), r.get("session"), r.get("call")) == (host, session, call)
        ]
        if len(starts) != 1:
            return False
        jid = starts[0].get("jid")
        pre_seq = starts[0].get("seq")
        if (
            not isinstance(jid, str)
            or jid != sidecar["jid"]
            or type(pre_seq) is not int
            or pre_seq != own.pre_seq
            or pre_seq != sidecar["pre_seq"]
        ):
            return False
        # Reject histories spanning journal compaction: a call that overlapped
        # `own` and ended before the compaction horizon may have been dropped.
        # Also carry forward any unconfirmed background/detached writer
        # timestamp across compaction and apply the same OPEN_INTERVAL_MAX_SECONDS
        # window to both retained and compacted background intervals.
        journal_floor = 0
        latest_bg_ns: int | None = None
        for rec in records:
            if rec.get("ev") == "floor":
                fl = rec.get("floor")
                fl_jid = rec.get("jid")
                if type(fl) is not int or fl < 0 or (fl_jid is not None and fl_jid != jid):
                    return False
                if fl > journal_floor:
                    journal_floor = fl
                for bg_key in ("unconfirmed_bg_wall_ns", "detached_wall_ns"):
                    if bg_key in rec and rec[bg_key] is not None:
                        d_ns = rec[bg_key]
                        if type(d_ns) is not int or d_ns < 0:
                            return False
                        if latest_bg_ns is None or d_ns > latest_bg_ns:
                            latest_bg_ns = d_ns
        if own.pre_seq < journal_floor:
            return False
        # Reject ALL overlapping writers — journaled (same-session, foreign,
        # subagent) AND unjournaled open markers (e.g. journal lock timeouts).
        if io.overlapping(intervals, key) or io.filter_unjournaled(markers, intervals):
            return False
        # Unconfirmed background/detached writers (no host completion task ID)
        # close at shell Post while their child may still write `.living/`.
        # Apply the same OPEN_INTERVAL_MAX_SECONDS age bound to both retained
        # and compacted records.
        for iv in intervals.values():
            if io.is_unconfirmed_background(iv):
                if type(iv.pre_wall_ns) is not int or iv.pre_wall_ns < 0:
                    return False
                if latest_bg_ns is None or iv.pre_wall_ns > latest_bg_ns:
                    latest_bg_ns = iv.pre_wall_ns
        if latest_bg_ns is not None and (
            own.pre_wall_ns < latest_bg_ns
            or own.pre_wall_ns - latest_bg_ns < io.OPEN_INTERVAL_MAX_SECONDS * 10**9
        ):
            return False
        # Cross-host safety: Antigravity's edit observer excludes ordinary
        # `.living/` edits from `calls.ndjson`. Fail closed if any Antigravity
        # host state directory has a non-terminal turn, a `native-state.json`
        # modified during (or within 2s before) this call's interval, or an
        # unreadable/symlinked state tree.
        ag_state_roots: list[Path] = []
        seen_state_reals: set[str] = set()
        for candidate_state in (state, repo_root / ".mycelium"):
            if not os.path.lexists(candidate_state):
                continue
            try:
                cs_info = os.lstat(candidate_state)
            except OSError:
                return False
            if stat_module.S_ISLNK(cs_info.st_mode) or not stat_module.S_ISDIR(cs_info.st_mode):
                return False
            cs_real = os.path.realpath(candidate_state)
            if cs_real not in seen_state_reals:
                seen_state_reals.add(cs_real)
                ag_state_roots.append(candidate_state)
        ag_checked = 0
        open_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        for ag_state_root in ag_state_roots:
            for ag_host in ("antigravity", "antigravity-ide", "antigravity-app", "antigravity-cli"):
                ag_root = ag_state_root / ag_host
                if not os.path.lexists(ag_root):
                    continue
                if ag_root.is_symlink() or not ag_root.is_dir():
                    return False
                for entry in os.scandir(ag_root):
                    if entry.is_symlink():
                        return False
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    ag_checked += 1
                    if ag_checked > 64:
                        return False
                    ns_path = Path(entry.path) / "native-state.json"
                    if not os.path.lexists(ns_path):
                        return False
                    try:
                        fd = os.open(ns_path, open_flags)
                    except OSError:
                        return False
                    try:
                        st = os.fstat(fd)
                        if (
                            not stat_module.S_ISREG(st.st_mode)
                            or st.st_size > 8 * 1024 * 1024
                        ):
                            return False
                        if st.st_mtime_ns >= own.pre_wall_ns - 2 * 10**9:
                            return False
                        with os.fdopen(fd, "rb") as fh:
                            fd = -1
                            raw_ns = fh.read(8 * 1024 * 1024 + 1)
                        if len(raw_ns) > 8 * 1024 * 1024:
                            return False
                        ns_data = json.loads(raw_ns.decode("utf-8"))
                    except (OSError, UnicodeDecodeError, ValueError):
                        return False
                    finally:
                        if fd >= 0:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                    if not isinstance(ns_data, dict):
                        return False
                    turns = ns_data.get("turns")
                    if not isinstance(turns, dict) or any(
                        not isinstance(t, dict)
                        or t.get("status") not in ("accepted", "incomplete")
                        for t in turns.values()
                    ):
                        return False
        # If io_observer.post() already closed this interval (parallel PostToolUse),
        # refuse credit once any later call has started after own.post_seq.
        if own.post_seq is not None and any(
            iv.pre_seq > own.post_seq for iv in intervals.values()
        ):
            return False
        return True
    except (OSError, ValueError, TypeError):
        return False


def living_touched_since(repo_root: Path, since_ts: int) -> bool:
    """True when a root reflection file was modified after ``since_ts`` seconds.

    For a baseline from before content fingerprints (``living_changed``
    returns None). Nanosecond times avoid a same-second false negative.
    """
    threshold_ns = since_ts * 1_000_000_000
    for _, path in _reflection_paths(repo_root, _living_candidates(repo_root / ".living")):
        try:
            if path.is_file() and path.stat().st_mtime_ns > threshold_ns:
                return True
        except OSError:
            continue
    return False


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


def _session_scope_from_anchors(
    repo_root: Path, session_dirs: Iterable[str] = ()
) -> list[str]:
    """The subprojects the session runs in now; empty means the repository.

    The anchor is the folder the host reported (``--session-dir``), or the
    hook's own folder when it reported none. ``CLAUDE_PROJECT_DIR`` names
    where a session started, not where it runs now, so it is not used. Each
    anchor contributes the deepest notes root on its path; an anchor in no
    subproject leaves the whole repository in scope.
    """
    anchors = [d for d in session_dirs if d]
    if not anchors:
        try:
            anchors = [os.getcwd()]
        except OSError:
            return []
    roots: set[str] = set()
    for anchor in anchors:
        chain = discover_nested_living_roots(repo_root, anchors=[anchor])
        if not chain:
            return []
        roots.update(_deepest(chain))
    return list(_shallowest(roots))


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
    return _valid_root_list(baseline.get("nested_living_roots")) or []


def _valid_root_list(raw: Any) -> list[str] | None:
    """A list of repository-relative folders, or None when ``raw`` is not one."""
    if not isinstance(raw, list):
        return None
    roots: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item or "\x00" in item:
            return None
        path = PurePosixPath(item)
        if path.is_absolute() or path.as_posix() != item:
            return None
        if any(part in ("", ".", "..") for part in path.parts):
            return None
        roots.append(item)
    return roots


def _deepest(roots: Iterable[str]) -> tuple[str, ...]:
    """The roots with no other root below them, sorted."""
    unique = sorted(set(roots))
    return tuple(r for r in unique if not any(o.startswith(r + "/") for o in unique))


def _shallowest(roots: Iterable[str]) -> tuple[str, ...]:
    """The roots with no other root above them, sorted."""
    unique = sorted(set(roots))
    return tuple(r for r in unique if not any(r.startswith(o + "/") for o in unique))


def read_scope_file(path: Path | None) -> tuple[str, ...]:
    """The subprojects a session is confined to; empty means the repository.

    SessionStart writes the file once, at a fresh start, with the deepest
    notes roots on the folder the session started in (``snapshot
    --scope-output``), and only when it started in a subproject. Stop removes
    it for good the first time it sees the session anywhere else, so a scope
    can only ever be dropped, never moved. A missing, empty, linked,
    unreadable or malformed file leaves the whole
    repository in scope: a session that moved here from another checkout, a
    resumed session from an earlier runtime, a scope that was dropped.
    """
    if path is None:
        return ()
    try:
        if path.is_symlink() or not path.is_file():
            return ()
        # No newline translation: a folder name may end in "\r".
        text = path.read_bytes().decode("utf-8")
    except (OSError, ValueError):
        return ()
    # Lines end in "\n" only (as the hooks read them); a folder name with any
    # other line separator stays one root.
    roots = _valid_root_list([line for line in text.split("\n") if line])
    return tuple(roots) if roots else ()


def _scope_key(path: str) -> str:
    """A path as it compares for scope: NFC-normalized and case-folded.

    A host can report a folder in a different case or Unicode form than git
    lists it (``alpha/`` for ``Alpha/``, decomposed ``é``). Matching more
    loosely only ever puts more paths in scope, so Stop sees more, never less.
    """
    return unicodedata.normalize("NFC", path).casefold()


def _in_scope(path: str, scope_roots: tuple[str, ...]) -> bool:
    """True when no scope is set or ``path`` is a scope root or lies inside one.

    This is about place only. What the path is (notes, project work) is
    ``path_class.classify``'s answer, and callers that must see a notes
    change outside the scope (``_seen``) ask for it separately, so a notes
    path never brings the other end of a move into scope.
    """
    if not scope_roots:
        return True
    normalized = _scope_key(path.rstrip("/"))
    roots = [_scope_key(root) for root in scope_roots]
    return any(normalized == root or normalized.startswith(root + "/") for root in roots)


def _seen(path: str, scope_roots: tuple[str, ...]) -> bool:
    """True when a change at ``path`` must be reported: in scope, or notes.

    Stop never treats notes as work, but a turn that changed only notes must
    still be seen, so the next turn's baseline moves past them: any notes
    folder Stop accepts as reflection (the root's, one on the session's path,
    one named by the host's project folder) can then never excuse a later
    turn's work.
    """
    return _in_scope(path, scope_roots) or _is_notes_path(path)


def _overflow_in_scope(
    overflow_dir: str,
    meta: Any,
    scope_roots: tuple[str, ...],
    notes_roots: tuple[str, ...] = (),
) -> bool:
    """True when a capped directory is in scope or contains a scope root.

    A capped untracked directory above the subproject holds it, so a change
    inside counts. So does one holding a subproject whose notes Stop accepts
    (``notes_roots``): a notes-only turn there must be seen, as for any other
    notes. A capped group of loose files covers only the files directly in
    its folder, never a subfolder, so it counts only in scope.
    """
    if _seen(overflow_dir, scope_roots):
        return True
    if isinstance(meta, dict) and meta.get("kind") == "loose_dir":
        return False
    normalized = _scope_key(overflow_dir.rstrip("/"))
    if normalized in ("", "."):
        return True
    return any(
        _scope_key(root) == normalized or _scope_key(root).startswith(normalized + "/")
        for root in (*scope_roots, *notes_roots)
    )


def build_snapshot(
    repo_root: Path,
    session_dirs: Iterable[str] = (),
) -> dict[str, Any]:
    # Taken before any path is observed, so every write that lands after a
    # path's metadata was read has a ctime at or beyond this reference.
    started_ns = time.time_ns()
    reflog = _head_reflog(repo_root)
    files, overflow_dirs = read_worktree_state_bounded(repo_root)
    _record_snapshot_content(repo_root, files, started_ns)
    nested = _nested_living_baseline(repo_root, session_dirs)
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_started_ns": started_ns,
        "head": _head(repo_root),
        "head_reflog_entries": len(reflog) if reflog is not None else None,
        "files": files,
        "overflow_dirs": overflow_dirs,
        "living_files": read_living_state(repo_root),
        **nested,
    }


def _write_payload(output: Path, payload: dict[str, Any]) -> None:
    _write_text(output, json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")


def _write_text(output: Path, text: str) -> None:
    """Publish ``text`` at ``output`` by atomic replacement (never through a link)."""
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary_name, output)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def write_snapshot(
    repo_root: Path,
    output: Path,
    session_dirs: Iterable[str] = (),
    scope_output: Path | None = None,
) -> None:
    _write_payload(output, build_snapshot(repo_root, session_dirs))
    if scope_output is not None:
        # Written only for a session that starts in a subproject; no file
        # means the whole repository.
        roots = _session_scope_from_anchors(repo_root, session_dirs)
        text = "".join(f"{root}\n" for root in roots)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            roots = []  # a name the hooks cannot read back: no scope
        if roots:
            _write_text(scope_output, text)
        else:
            try:
                scope_output.unlink()
            except FileNotFoundError:
                pass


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
    except (OSError, ValueError):  # JSONDecodeError and UnicodeDecodeError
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


def living_changed(repo_root: Path, baseline: dict[str, Any] | None) -> bool | None:
    """Return lifecycle-content change state, or None for an old baseline."""
    if baseline is None or not isinstance(baseline.get("living_files"), dict):
        return None
    # Both maps hold reflection files only, as this runtime chooses them: a
    # baseline written by an earlier one may list a path that no longer
    # counts (a runtime folder under ``findings/``), and dropping it from one
    # side alone would read as an update.
    if read_living_state(repo_root) != _reflection_entries(baseline["living_files"]):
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
    nested = _reflection_entries(nested)
    return any(fingerprint != nested.get(path) for path, fingerprint in current.items())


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


def _activity_paths(repo_root: Path, activity_file: Path | None) -> set[str]:
    if activity_file is None:
        return set()
    # One path per line, as the edit tracker writes them
    # (path_class.encode_line): a name may hold a line break of its own.
    try:
        lines = activity_file.read_bytes().split(b"\n")
    except OSError:
        return set()
    return {
        normalized
        for line in lines
        if (
            normalized := _normalize_repo_path(
                repo_root, path_class.decode_line(os.fsdecode(line))
            )
        )
        is not None
    }


def _identity(stat: os.stat_result) -> tuple[int, int, int, int, int]:
    # ctime too: an in-place rewrite can restore the mtime, never the ctime.
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_mode)


# git hash-object reads names one per line and unquotes a line that starts
# with a double quote; every name is therefore quoted, so none is misread.
_HASH_TIMEOUT_S = 10.0


def _c_quoted(path: str) -> bytes:
    out = bytearray(b'"')
    for byte in os.fsencode(path):
        if byte in (0x22, 0x5C):
            out += b"\\" + bytes([byte])
        elif byte < 0x20 or byte == 0x7F:
            out += b"\\%03o" % byte
        else:
            out.append(byte)
    return bytes(out + b'"')


def _tree_entries(repo_root: Path, tree: str | None, paths: list[str]) -> dict[str, str]:
    """``tree``'s entry (``"<mode> <object id>"``) for each of ``paths`` it holds."""
    found: dict[str, str] = {}
    if not tree:
        return found
    for start in range(0, len(paths), 256):
        chunk = paths[start : start + 256]
        payload = _run_git(repo_root, "ls-tree", "-z", tree, "--", *chunk, strict=True)
        for record in payload.split(b"\0"):
            meta, sep, raw = record.partition(b"\t")
            parts = meta.split(b" ")
            if sep and len(parts) == 3:
                found[_decode_path(raw)] = b" ".join((parts[0], parts[2])).decode(
                    "ascii", errors="replace"
                )
    return found


def _committed_paths(
    repo_root: Path,
    baseline_head: str | None,
    baseline_reflog_entries: int | None,
    start_ts: int | None,
    replay: dict[str, Any] | None = None,
) -> set[str]:
    """Paths the session's commits touched. ``replay``, when given, is
    ``_session_transition_entries``' answer, used instead of replaying the
    reflog a second time."""
    current_head = _head(repo_root)
    if current_head is None:
        return set()
    if baseline_head:
        is_descendant = _is_ancestor(repo_root, baseline_head, current_head)
        if (
            (current_head == baseline_head or not is_descendant)
            and isinstance(baseline_reflog_entries, int)
        ):
            reflog_paths = (
                set(replay)
                if replay is not None
                else _session_reflog_change_paths(
                    repo_root,
                    baseline_head,
                    baseline_reflog_entries,
                )
            )
            if reflog_paths is not None:
                return reflog_paths

        if current_head == baseline_head:
            return set()

        log_args = ["log", f"{baseline_head}..{current_head}"]
        if start_ts is not None:
            # A HEAD transition may be only a checkout of an existing branch.
            # Restrict the range to commits created during this session so the
            # destination branch's older history is not reported as new work.
            log_args.append(f"--since=@{start_ts}")
        # --no-renames: a move lists its old path too, so a file moved out of
        # the session's subproject still counts there.
        log_args.extend(("--no-renames", "--name-only", "-z", "--pretty=format:"))
        committed = _decode_paths(_run_git(repo_root, *log_args, strict=True))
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
                    strict=True,
                )
            )
            committed.intersection_update(tree_delta)
        return committed
    elif start_ts is not None:
        payload = _run_git(
            repo_root,
            "log",
            f"--since=@{start_ts}",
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


@dataclass(frozen=True)
class SessionChanges:
    """A session's changed paths, each in exactly one sorted list.

    ``work``: project paths, in the session's scope or touched by its own
    tools. They owe a reflection. ``notes``: notes paths that count for this
    session (its registry row, handoff and file count): everything when the
    whole repository is in scope, otherwise notes in the scope, in a folder
    Stop reads as this session's reflection (the root's, and the folders the
    baseline recorded), or touched by its own tools. ``other_notes``: notes
    anywhere else. They are no part of this session, and are reported only so
    a caller can move its baseline past them. Runtime paths are in none.

    ``baseline_stale`` is separate from all three: the tree or the history
    differs from the baseline somewhere, in a listed path or in one that is
    no part of this session (project work outside its scope). The next
    turn's baseline must then be taken afresh; a caller must not decide that
    from the lists, which say only what counts for this session.
    """

    work: list[str]
    notes: list[str]
    other_notes: list[str]
    baseline_stale: bool = False

    def all_paths(self) -> list[str]:
        return sorted({*self.work, *self.notes, *self.other_notes})


def _excluded(
    path: str, notes: bool, excludes: set[str], exclude_prefixes: tuple[str, ...]
) -> bool:
    """True when a caller asked not to see ``path``.

    Callers name notes files to skip (``.living/log/``) in the usual
    spelling; a notes path is compared in any spelling, as it is classified.
    """
    if path in excludes or any(path.startswith(prefix) for prefix in exclude_prefixes):
        return True
    if not notes:
        return False
    key = _scope_key(path)
    return any(key == _scope_key(item) for item in excludes) or any(
        key.startswith(_scope_key(prefix)) for prefix in exclude_prefixes
    )


def collect_changes(
    repo_root: Path,
    baseline: dict[str, Any] | None,
    activity_file: Path | None = None,
    start_ts: int | None = None,
    excludes: set[str] | None = None,
    exclude_prefixes: tuple[str, ...] = (".mycelium/",),
    legacy_reference_ns: int | None = None,
    failures: list[str] | None = None,
    scope_roots: tuple[str, ...] = (),
) -> list[str]:
    """Return every path ``collect_session_changes`` reports, as one sorted list."""
    return collect_session_changes(
        repo_root,
        baseline,
        activity_file=activity_file,
        start_ts=start_ts,
        excludes=excludes,
        exclude_prefixes=exclude_prefixes,
        legacy_reference_ns=legacy_reference_ns,
        failures=failures,
        scope_roots=scope_roots,
    ).all_paths()


def collect_session_changes(
    repo_root: Path,
    baseline: dict[str, Any] | None,
    activity_file: Path | None = None,
    start_ts: int | None = None,
    excludes: set[str] | None = None,
    exclude_prefixes: tuple[str, ...] = (".mycelium/",),
    legacy_reference_ns: int | None = None,
    failures: list[str] | None = None,
    scope_roots: tuple[str, ...] = (),
) -> SessionChanges:
    """Return the session-local paths, split by what they are.

    With ``scope_roots`` (see ``read_scope_file``), project changes seen only
    by comparing the tree or the history count inside those folders alone;
    notes changes are seen everywhere (see ``SessionChanges``).

    Under ``collect`` a failed git read raises GitFailed. With ``failures``
    given, each failed part (the worktree comparison, the commit history) is
    recorded there and the other parts still run, so a caller keeps the
    paths it could see while knowing the result is incomplete.
    """
    excludes = excludes or set()
    # Paths this session's own tools touched count wherever they are. Paths
    # seen only by comparing the tree or the history count when they lie in
    # the session's subproject.
    activity = _activity_paths(repo_root, activity_file)
    changed: set[str] = set(activity)
    # One comparator, so one content budget and one decision per path, for
    # both the worktree comparison and the commit history below.
    comparator = (
        _ContentComparator(repo_root, baseline, start_ts, legacy_reference_ns)
        if baseline is not None
        else None
    )
    # Changed paths that are no part of this session. They are never listed;
    # they only say the baseline is no longer the tree (``baseline_stale``).
    outside: set[str] = set()
    unowned: set[str] = set()
    try:
        _collect_worktree_changes(
            repo_root, baseline, comparator, changed, start_ts, scope_roots, outside, unowned
        )
    except GitFailed as exc:
        if failures is None:
            raise
        failures.append(str(exc))
    try:
        given = (
            _session_transition_entries(
                repo_root,
                baseline.get("head") or None,
                baseline.get("head_reflog_entries"),
            )
            if baseline
            else None
        )
        committed = _committed_paths(
            repo_root,
            baseline.get("head") if baseline else None,
            baseline.get("head_reflog_entries") if baseline else None,
            start_ts,
            given,
        )
        # A file that was already dirty or untracked at the snapshot and was
        # committed with exactly those bytes changed status, not content. A
        # file clean at the snapshot has no recorded bytes and still counts.
        # Each path by its own state at the baseline: the old path of a move
        # staged then is recorded as deleted, and keeps that state.
        baseline_files = _unpaired(baseline.get("files", {})) if baseline else {}
        # Paths any content-producing transition touched (a temporary
        # branch's commits included) are candidates too.
        committed = set(committed) | set(given or ())
        outside.update(path for path in committed if not _seen(path, scope_roots))
        candidates = [
            path for path in sorted(committed) if _seen(path, scope_roots) and path not in changed
        ]
        if comparator is None:
            # No baseline to compare with: every commit is the session's.
            changed.update(candidates)
            candidates = []
        # The file on disk speaks only for itself. What was committed is read
        # from git: the entry staged at the baseline, or what staging the
        # baseline's file would write, or (for a path with neither) no file,
        # with no commit since that gave it one. A snapshot that recorded no
        # index entries is judged by the file alone, as before.
        recorded = [
            p for p in candidates if isinstance(baseline_files.get(p), dict) and (given or {}).get(p)
        ]
        recorded_set = set(recorded)
        base_entries = (
            _tree_entries(repo_root, baseline.get("head"), recorded)
            if recorded and baseline and baseline.get("head")
            else {}
        )

        def plainly_baseline(path: str, entry: str) -> bool:
            before = baseline_files[path]
            return entry in (before.get("index"), base_entries.get(path))

        forms = (
            comparator.staged_forms(
                [
                    p
                    for p in recorded
                    if any(
                        status != "D" and not plainly_baseline(p, entry)
                        for status, entry in (given or {}).get(p, ())
                    )
                    and comparator.keeps_baseline_bytes(p, baseline_files[p])
                ]
            )
            if comparator is not None
            else {}
        )
        for path in candidates:
            before = baseline_files.get(path)
            assert comparator is not None
            if path not in recorded_set:
                # With an index entry recorded at the baseline but no
                # replay of the session's commits (no reflog), nothing
                # proves what was committed: it counts. With no entry
                # recorded, the file alone decides, as before.
                excused = (
                    not _index_known(before) or given is not None
                ) and comparator.keeps_baseline_bytes(path, before)
            else:
                # Every entry a commit of the session gave this path must be
                # the baseline's: staged then, in HEAD then, or what staging
                # the baseline's file writes. A deletion is the baseline's
                # when the index or the disk held no file then.
                excused = all(
                    (_index_known(before) and before.get("index") is None)
                    or before.get("stat") is None
                    if status == "D"
                    else plainly_baseline(path, entry)
                    or comparator.git_holds_baseline(path, before, entry, forms)
                    for status, entry in (given or {}).get(path, ())
                )
            # Excused or not, git moved on: the baseline is stale.
            (outside if excused else changed).add(path)
    except GitFailed as exc:
        if failures is None:
            raise
        failures.append(str(exc))
    # Every path in ``changed`` was admitted above: by the session's own
    # tools, by its scope, or as notes. What each one is decides its list.
    accepted_notes = {""}
    if baseline is not None:
        accepted_notes.update(_scope_key(root) for root in _baseline_nested_roots(baseline))
    work: list[str] = []
    notes: list[str] = []
    other_notes: list[str] = []
    stale = False
    for path in sorted(changed | outside):
        kind = path_class.classify(path)
        if not path or kind == path_class.RUNTIME:
            continue
        if path not in unowned and _excluded(
            path, kind == path_class.NOTES, excludes, exclude_prefixes
        ):
            continue
        stale = True
        if path not in changed:
            continue
        if kind == path_class.PROJECT:
            work.append(path)
            continue
        if path in unowned:
            # Notes past the per-folder limit of a capped folder: they belong
            # to whichever session the capped folder itself belongs to.
            mine = _in_scope(path[: -len(f"{_NOTES_MORE_OWNER}/{path_class.NOTES_DIR}/")], scope_roots)
        else:
            location = path_class.notes_location(path)
            owner = location[0] if location else ""
            mine = _in_scope(path, scope_roots) or _scope_key(owner) in accepted_notes
        if path in activity or mine:
            notes.append(path)
        else:
            other_notes.append(path)
    return SessionChanges(work, notes, other_notes, stale)


def _unpaired(files: Any) -> dict[str, Any]:
    """One worktree state with every rename record split into its two paths.

    git shows a staged move as one record at the new path that names the old
    one, and whether it pairs two paths at all depends on how alike their
    contents are. The same index and tree can therefore read as ``R old ->
    new`` in one snapshot and as ``D old`` beside ``A new`` in the next. So
    that every path has a state of its own to compare, each record is read as
    the pair it stands for: the new path added (``R`` and ``C`` become ``A``
    in either status column), the old path deleted in the index with no file
    (``"D "``, only for a rename; a copy leaves its source alone). A path
    with a record of its own keeps it.
    """
    state: dict[str, Any] = {}
    if not isinstance(files, dict):
        return state
    sources: list[str] = []
    records_index = any(isinstance(e, dict) and "index" in e for e in files.values())
    for path, entry in files.items():
        if not isinstance(entry, dict):
            state[path] = entry  # malformed: the comparison counts it as changed
            continue
        status = str(entry.get("status", ""))
        previous = entry.get("previous_path")
        if isinstance(previous, str) and ("R" in status or "C" in status):
            if status[:1] == "R":
                sources.append(previous)
            elif "R" in status:
                # Renamed only in the work tree: the index still holds the
                # old path, so it is gone from disk, not from the index.
                state.setdefault(
                    previous, {"status": " D", "previous_path": None, "stat": None}
                )
            state[path] = dict(
                entry,
                status=status.replace("R", "A").replace("C", "A"),
                previous_path=None,
            )
        elif "R" in status and previous is None and entry.get("stat") is None:
            # The old path of a move into a runtime folder, recorded alone
            # (read_worktree_state_bounded).
            state[path] = dict(entry, status="D ")
        else:
            state[path] = entry
    for source in sources:
        synthetic: dict[str, Any] = {"status": "D ", "previous_path": None, "stat": None}
        if records_index:
            synthetic["index"] = None  # the index holds no file at a move's old path
        state.setdefault(source, synthetic)
    return state


def _index_known(entry: Any) -> bool:
    """The snapshot recorded what the index holds for this path."""
    return isinstance(entry, dict) and ("index" in entry or entry.get("status") == "??")


def _staged_evidence(before: Any, after: Any) -> str | None:
    """What the index says about a path, from the object ids both snapshots record.

    None when it says nothing: an id is missing from either snapshot (one
    written before ids were recorded, or a path clean in one of them), the
    index holds the same object as at the baseline, or it now holds no file.
    ``_CHANGED`` when it holds new content and the baseline had no file to
    compare it with. ``_INDEX_MOVED`` when it holds new content that may be
    the baseline file's own bytes (staged or committed since), which only a
    hash of the file can say (``git_holds_baseline``).
    """
    if not (_index_known(before) and _index_known(after)):
        return None
    old, new = before.get("index"), after.get("index")
    if new is None or old == new:
        return None
    if str(after.get("status", "")).ljust(2)[0] in " ?":
        # The index agrees with HEAD: staging was undone, or what was staged
        # was committed (the commit history answers for that).
        return None
    stat = before.get("stat")
    content = stat.get("content") if isinstance(stat, dict) else None
    if isinstance(content, dict) and content.get("kind") in ("file", "symlink"):
        return _INDEX_MOVED
    return _CHANGED


def _changed_moves(before: Any, after: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The rename records of each snapshot that the other does not share."""

    def moves(files: Any) -> dict[str, Any]:
        if not isinstance(files, dict):
            return {}
        return {
            path: entry
            for path, entry in files.items()
            if isinstance(entry, dict)
            and isinstance(entry.get("previous_path"), str)
            and "R" in str(entry.get("status", ""))
        }

    old, new = moves(before), moves(after)

    def key(entry: Any) -> Any:
        return entry.get("previous_path")

    return (
        {p: e for p, e in old.items() if p not in new or key(new[p]) != key(e)},
        {p: e for p, e in new.items() if p not in old or key(old[p]) != key(e)},
    )


def _move_ends(*states: Any) -> dict[str, set[str]]:
    """For each end of a recorded move, in any of ``states``, its other ends."""
    ends: dict[str, set[str]] = {}
    for files in states:
        if not isinstance(files, dict):
            continue
        for path, entry in files.items():
            if not isinstance(entry, dict):
                continue
            previous = entry.get("previous_path")
            if isinstance(previous, str) and "R" in str(entry.get("status", "")):
                ends.setdefault(path, set()).add(previous)
                ends.setdefault(previous, set()).add(path)
    return ends


def _index_unproven(before: Any, after: Any) -> bool:
    """True when the index now holds content the file on disk cannot vouch for.

    A path whose status moved is excused when its file still holds the
    baseline's bytes (``keeps_baseline_bytes``), or is still absent. That
    speaks for the index only while the index agrees with the file (second
    status column blank), holds nothing of its own (unstaged, a deletion,
    untracked) or did not move. ``MD`` after ``D `` is none of these: new
    content was staged and the file then removed.
    """
    if not isinstance(after, dict):
        return False
    status = str(after.get("status", "")).ljust(2)
    index, worktree = status[0], status[1]
    if index in " D?!":
        return False
    if isinstance(before, dict) and str(before.get("status", "")).ljust(2)[0] == index:
        return False
    return worktree != " "


# How a path's difference is known (``_Delta.suspects``).
_STATUS_MOVED = "status-moved"
# The index holds a new object: is it the baseline file's bytes, and is the
# file on disk still the baseline's?
_INDEX_MOVED = "index-moved"


@dataclass
class _Delta:
    """What differs between a baseline and the tree, path by path.

    Nothing here knows about a session: no scope, no notes or project, no
    exclusion. ``changed`` holds the paths (and capped folders) proven to
    differ. ``suspects`` holds paths whose metadata cannot settle it without
    reading the file: a status that moved (same bytes or not?), metadata
    that must be verified, metadata that may be. ``dirs`` gives the recorded
    entry of each capped folder in ``changed``, for the scope test. ``ends``
    ties the two paths of every move either snapshot recorded.
    """

    before: dict[str, Any]
    after: dict[str, Any]
    changed: set[str]
    suspects: dict[str, str]
    dirs: dict[str, Any]
    ends: dict[str, set[str]]
    sourced: set[str]
    # Paths whose git status or index moved with no change to report: they
    # still make the baseline stale.
    moved: set[str] = field(default_factory=set)
    # Labels for notes past the per-folder limit (``_overflow_notes_changed``):
    # notes, but no session's own, whatever folder shares their spelling.
    unowned: set[str] = field(default_factory=set)

    def unsettled(self) -> set[str]:
        """Suspects that count as differing until a read says otherwise."""
        return {p for p, kind in self.suspects.items() if kind != _MAY_VERIFY}


def _worktree_delta(
    repo_root: Path, baseline: dict[str, Any], comparator: _ContentComparator
) -> _Delta:
    """Compare the tree with ``baseline``, every path on its own."""
    raw_before = baseline.get("files", {})
    raw_overflow = baseline.get("overflow_dirs")
    baseline_overflow = raw_overflow if isinstance(raw_overflow, dict) else {}
    raw_after, current_overflow = read_worktree_state_bounded(
        repo_root,
        baseline_overflow=baseline_overflow,
        baseline_files=raw_before,
        expanded_prefixes=_expanded_dir_prefixes(raw_before),
        expanded_loose_parents=_expanded_loose_parents(raw_before),
    )
    before = _unpaired(raw_before)
    after = _unpaired(raw_after)
    raw_before = raw_before if isinstance(raw_before, dict) else {}
    delta = _Delta(
        before=before,
        after=after,
        changed=set(),
        suspects={},
        dirs={},
        # Only moves the session made or undid: a move already staged at
        # the baseline and unchanged since brings nothing into scope.
        ends=_move_ends(*_changed_moves(raw_before, raw_after)),
        # Paths with a record of their own in neither snapshot: all that is
        # known of them is that a move left or rejoined them.
        sourced={p for p in set(before) | set(after) if p not in raw_before and p not in raw_after},
    )
    # A capped directory that appeared or disappeared is one change, the
    # directory; its files are not also compared one by one.
    disappeared = set(baseline_overflow) - set(current_overflow)
    appeared = set(current_overflow) - set(baseline_overflow)
    for directory in disappeared:
        delta.dirs[directory] = baseline_overflow[directory]
    for directory in appeared:
        delta.dirs[directory] = current_overflow[directory]
    for directory in sorted(set(baseline_overflow) & set(current_overflow)):
        old, new = baseline_overflow[directory], current_overflow[directory]
        kind = _overflow_change(old, new)
        if kind == "work" or (kind == "notes" and _is_notes_path(directory)):
            # A capped folder inside a notes folder (``.living/log/``) keeps
            # its own path, the most specific one known, so a caller's
            # exclusion of it still matches.
            delta.dirs[directory] = new
        elif kind == "notes":
            # Notes alone changed: each notes folder that changed, by its
            # own path.
            labels: set[str] = set()
            delta.changed.update(
                f"{folder}/" for folder in _overflow_notes_changed(old, new, labels)
            )
            delta.unowned.update(f"{label}/" for label in labels)
    delta.changed.update(delta.dirs)
    for path in sorted(set(before) | set(after)):
        old, new = before.get(path), after.get(path)
        if (
            old is None
            and isinstance(new, dict)
            and new.get("status") == "??"
            and any(_path_in_overflow(path, d, baseline_overflow[d]) for d in disappeared)
        ):
            continue
        if (
            new is None
            and isinstance(old, dict)
            and old.get("status") == "??"
            and any(_path_in_overflow(path, d, current_overflow[d]) for d in appeared)
        ):
            continue
        staged = _staged_evidence(old, new)
        if staged == _CHANGED:
            delta.changed.add(path)
            continue
        if staged == _INDEX_MOVED:
            delta.suspects[path] = _INDEX_MOVED
            continue
        decision = comparator.classify(old, new)
        if decision == _CHANGED:
            if _status_moved(old, new) and not _index_unproven(old, new):
                # Committed, staged or added: no change if the bytes are the
                # baseline's, which only a read can say.
                delta.suspects[path] = _STATUS_MOVED
            else:
                delta.changed.add(path)
        elif decision in (_MUST_VERIFY, _MAY_VERIFY):
            delta.suspects[path] = decision
    return delta


def _settle(delta: _Delta, comparator: _ContentComparator, wanted: Callable[[str], bool]) -> None:
    """Read the suspects a caller needs decided, within the comparator's budget.

    A settled path moves to ``changed`` or is dropped. Reads run in a fixed
    order (status moves, then required checks, then optional ones by
    priority), so consecutive Stops verify the same files. Suspects nobody
    asked about stay: see ``_Delta.unsettled``.
    """
    chosen = [path for path in sorted(delta.suspects) if wanted(path)]
    forms = comparator.staged_forms(
        [
            path
            for path in chosen
            if delta.suspects[path] == _INDEX_MOVED
            and comparator.keeps_baseline_bytes(path, delta.before.get(path))
        ]
    )
    optional: list[tuple[tuple[int, int], str]] = []
    required: list[str] = []
    for path in chosen:
        kind = delta.suspects[path]
        if kind == _STATUS_MOVED:
            del delta.suspects[path]
            if comparator.keeps_baseline_bytes(path, delta.before.get(path)):
                delta.moved.add(path)
            else:
                delta.changed.add(path)
        elif kind == _INDEX_MOVED:
            del delta.suspects[path]
            if comparator.git_holds_baseline(
                path, delta.before.get(path), delta.after[path].get("index"), forms
            ):
                delta.moved.add(path)
            else:
                delta.changed.add(path)
        elif kind == _MUST_VERIFY:
            required.append(path)
        else:
            optional.append((_content_priority(delta.before[path], racy=False), path))
    for path in required:
        del delta.suspects[path]
        if comparator.content_differs(path, delta.before[path], delta.after[path], required=True):
            delta.changed.add(path)
    for _, path in sorted(optional):
        del delta.suspects[path]
        if comparator.content_differs(path, delta.before[path], delta.after[path], required=False):
            delta.changed.add(path)


def _collect_worktree_changes(
    repo_root: Path,
    baseline: dict[str, Any] | None,
    comparator: _ContentComparator | None,
    changed: set[str],
    start_ts: int | None = None,
    scope_roots: tuple[str, ...] = (),
    outside: set[str] | None = None,
    unowned: set[str] | None = None,
) -> None:
    """Add the worktree's changes against the baseline to ``changed`` or ``outside``.

    In three steps that do not look at each other's concerns:

    1. ``_worktree_delta`` compares the two snapshots path by path, both
       ends of every move and both status columns included. It knows no
       scope and no classes.
    2. Every path that differs, or may until a read says otherwise, goes to
       ``changed`` or ``outside``; together they are the difference from the
       baseline (``SessionChanges.baseline_stale``).
    3. Only which of the two is a question of attribution: a notes path is
       always this session's to see (``changed``), a project path when it or
       the other end of its move lies in ``scope_roots``, a capped folder by
       ``_overflow_in_scope``. Content is read only for those.
    """
    if outside is None:
        outside = set()
    if baseline is None:
        if start_ts is None:
            return
        current, current_overflow = read_worktree_state_bounded(repo_root)
        threshold_ns = start_ts * 1_000_000_000
        for path, entry in (*current.items(), *current_overflow.items()):
            stat = entry.get("stat")
            if isinstance(stat, dict) and int(stat.get("mtime_ns", 0)) > threshold_ns:
                (changed if _seen(path, scope_roots) else outside).add(path)
        return
    if comparator is None:
        comparator = _ContentComparator(repo_root, baseline, start_ts, None)
    delta = _worktree_delta(repo_root, baseline, comparator)
    notes_roots = tuple(_baseline_nested_roots(baseline))

    def mine(path: str) -> bool:
        if path in delta.dirs:
            return _overflow_in_scope(path, delta.dirs[path], scope_roots, notes_roots)
        if _is_notes_path(path) or _in_scope(path, scope_roots):
            return True
        # A move counts by both of its paths, by where they lie: a notes
        # path at the other end brings nothing into the scope.
        return any(_in_scope(end, scope_roots) for end in delta.ends.get(path, ()))

    _settle(delta, comparator, mine)
    if unowned is not None:
        unowned.update(delta.unowned)
    outside.update(delta.moved)
    outside.update(delta.unsettled())
    admitted = {path for path in delta.changed if mine(path)}
    outside.update(delta.changed - admitted)
    for path in sorted(admitted):
        if path in delta.sourced and not _is_notes_path(path) and any(
            end in admitted
            and end not in delta.dirs
            and path_class.classify(end) == path_class.PROJECT
            for end in delta.ends.get(path, ())
        ):
            # One project file moved to another project path is one entry,
            # the path that holds the file. It still made the baseline stale.
            outside.add(path)
            continue
        changed.add(path)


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
        if name == "snapshot":
            baseline_parser.add_argument(
                "--scope-output",
                type=Path,
                help=(
                    "also write the subprojects the session starts in, one per "
                    "line, or remove the file when it starts in none; see "
                    "read_scope_file"
                ),
            )

    collect_parser = subparsers.add_parser("collect")
    collect_parser.add_argument("--repo-root", type=Path, required=True)
    collect_parser.add_argument("--baseline", type=Path)
    collect_parser.add_argument("--activity-file", type=Path)
    collect_parser.add_argument("--start-ts", type=int)
    collect_parser.add_argument("--exclude", action="append", default=[])
    collect_parser.add_argument("--exclude-prefix", action="append", default=[])
    collect_parser.add_argument(
        "--scope-file",
        type=Path,
        help="the session's scope file; without it the whole repository is in scope",
    )
    collect_parser.add_argument(
        "--classes",
        action="store_true",
        help=(
            "print each path after its class and a tab: 'work' (project paths), "
            "'notes' (notes that count for this session) or 'other-notes' "
            "(notes elsewhere); then 'baseline' and 'stale' when anything at all "
            "differs from the baseline. One line per path, whatever its name: "
            "see path_class.encode_line and SessionChanges"
        ),
    )
    collect_parser.add_argument(
        "--require-baseline",
        action="store_true",
        help="exit 3 when the baseline cannot be read, instead of guessing from mtimes",
    )

    call_parser = subparsers.add_parser("notes-during-bash")
    call_parser.add_argument("--repo-root", type=Path, required=True)
    call_parser.add_argument("--state-dir", type=Path, default=None)
    call_parser.add_argument("--session-dir", action="append", default=[])
    call_parser.add_argument("--baseline", type=Path, default=None)
    call_parser.add_argument("--session-baseline", type=Path, default=None)
    call_parser.add_argument("--identity", nargs=3, required=True)

    living_parser = subparsers.add_parser("living-changed")
    living_parser.add_argument("--repo-root", type=Path, required=True)
    living_parser.add_argument("--baseline", type=Path, required=True)

    # Exits 0 when a root reflection file is newer than --since, else 1.
    touched_parser = subparsers.add_parser("living-touched-since")
    touched_parser.add_argument("--repo-root", type=Path, required=True)
    touched_parser.add_argument("--since", type=int, required=True)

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
        write_snapshot(repo_root, args.output, args.session_dir, args.scope_output)
        return 0
    if args.command == "living-snapshot":
        write_living_snapshot(repo_root, args.output, args.session_dir)
        return 0

    if args.command == "nested-living-roots":
        baseline = load_snapshot(args.baseline)
        if baseline is not None:
            for root in _baseline_nested_roots(baseline):
                if "\n" not in root:
                    print(root)
        return 0

    if args.command == "living-touched-since":
        return 0 if living_touched_since(repo_root, args.since) else 1

    if args.command == "notes-during-bash":
        return 0 if notes_during_bash(
            repo_root,
            *args.identity,
            state_dir=args.state_dir,
            session_dirs=args.session_dir,
            baseline_path=args.baseline,
            session_baseline_path=args.session_baseline,
        ) else 1

    if args.command == "living-changed":
        changed = living_changed(repo_root, load_snapshot(args.baseline))
        if changed is None:
            return 2
        return 0 if changed else 1

    baseline = load_snapshot(args.baseline)
    if args.require_baseline and baseline is None:
        # Nothing to compare with: the result would be a guess.
        return 3
    legacy_reference_ns = None
    if baseline is not None and args.baseline is not None:
        try:
            legacy_reference_ns = args.baseline.stat().st_mtime_ns
        except OSError:
            legacy_reference_ns = None
    global _STRICT_GIT
    _STRICT_GIT = True
    failures: list[str] = []
    try:
        changes = collect_session_changes(
            repo_root,
            baseline,
            activity_file=args.activity_file,
            start_ts=args.start_ts,
            excludes=set(args.exclude),
            exclude_prefixes=(".mycelium/", *args.exclude_prefix),
            legacy_reference_ns=legacy_reference_ns,
            failures=failures,
            scope_roots=read_scope_file(args.scope_file),
        )
    finally:
        _STRICT_GIT = False
    if args.classes:
        for label, paths in (
            ("work", changes.work),
            ("notes", changes.notes),
            ("other-notes", changes.other_notes),
        ):
            for path in paths:
                print(f"{label}\t{path_class.encode_line(path)}")
        if changes.baseline_stale:
            print("baseline\tstale")
    else:
        for path in changes.all_paths():
            print(path)
    if failures:
        # Incomplete, not "no changes": the paths above are what could be
        # seen; exit 4 says the rest is unknown.
        for failure in failures:
            print(f"session_file_changes: {failure}", file=sys.stderr)
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
