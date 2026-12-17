#!/usr/bin/env python3
"""Observe which files one tool call changed, for data lineage.

PreToolUse records the call in a repository call journal and, for Bash, takes
a stat snapshot of the watched scope. The matching Post walks again, diffs
the two snapshots, hashes what changed under a stability protocol, and writes
one observation record. A hook cannot see reads, so an observation lists
changes only; inputs are inferred elsewhere and only their pre-run content is
checked here (``input_proofs``).

No clock is compared with a file timestamp: a change is a difference between
two stat identities taken by this process. What the observation cannot prove
(an overlapping call, a background job, a missing snapshot, an unwatched
directory) is recorded as such, never as "nothing changed".

Subcommands (all exit 0 unless the arguments are malformed; failures are
written into the record or reported on stderr for the calling hook):

  pre   --state-dir D --host H --session S --call-id ID --tool T
        [--agent-id A] [--snapshot] [--repo-root R]
  post  --state-dir D --host H --session S --call-id ID --tool T
        [--agent-id A] [--repo-root R] [--outcome success|failure|unknown]
        [--bash-exit N] [--bash-cmd C] [--background] [--inputs-json P]
        [--record-to F]
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import fcntl
import hashlib
import json
import marshal
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, NamedTuple

SNAPSHOT_VERSION = 2
OBSERVATION_VERSION = 2  # 2: adds `journal` (id, pre_seq, post_seq) for write ordering

DEFAULT_ENTRY_CAP = 250_000
DEFAULT_WALK_SECONDS = 3.0
DEFAULT_HASH_SECONDS = 2.0
DEFAULT_CHANGE_CAP = 1_000
HASH_CHUNK = 1 << 20
# A conservative read+hash throughput used to decide, before opening a
# file, whether the remaining budget can finish it.
HASH_BYTES_PER_SECOND = 300 * 1024 * 1024

# Directory names never walked, wherever they appear.
EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        ".mycelium",
        ".living",
        ".claude",
        ".codex",
        "node_modules",
        "__pycache__",
        ".ipynb_checkpoints",
        ".snakemake",
        ".dvc",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
    }
)
# File names never listed.
EXCLUDED_FILE_NAMES = frozenset({".DS_Store"})
# A directory holding one of these is an environment or another repository,
# not project data.
_ENVIRONMENT_MARKERS = ("pyvenv.cfg", "conda-meta", ".git")

_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
SF_DATALESS = 0x40000000  # macOS: content not materialized locally


class Identity(NamedTuple):
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    mode: int


def identity_of(st: os.stat_result) -> Identity:
    return Identity(
        st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode
    )


class Snapshot(NamedTuple):
    entries: dict[str, Identity]
    unwatched: list[dict[str, Any]]
    truncated: bool
    timed_out: bool
    walk_ms: int
    coarse_devices: frozenset[int]


# --------------------------------------------------------------------------
# Scope and walking


def _scope_overrides(repo_root: Path) -> tuple[list[str], list[str]]:
    """Extra excludes and roots from `.mycelium/io/scope`, one per line:
    `exclude <relative path>` or `root <relative path>`. Anything else, and
    any path that escapes the repository, is ignored."""
    path = repo_root / ".mycelium" / "io" / "scope"
    excludes: list[str] = []
    roots: list[str] = []
    try:
        if path.is_symlink() or not path.is_file():
            return excludes, roots
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return excludes, roots
    for line in text.splitlines():
        word, _, value = line.strip().partition(" ")
        value = value.strip().strip("/")
        if not value or value.startswith("..") or "/../" in f"/{value}/" or "\0" in value:
            continue
        # One repository-relative spelling per directory: `./data`,
        # `data/.`, and `data//x` would otherwise walk the same files under
        # a second name, inventing a creation and a deletion for each.
        value = os.path.normpath(value)
        if value in (".", "") or value.startswith(".."):
            continue
        if word == "exclude":
            excludes.append(value)
        elif word == "root":
            roots.append(value)
    return excludes, roots


def _is_environment_dir(path: str) -> bool:
    return any(os.path.lexists(os.path.join(path, marker)) for marker in _ENVIRONMENT_MARKERS)


def walk(
    repo_root: Path,
    *,
    entry_cap: int = DEFAULT_ENTRY_CAP,
    seconds: float = DEFAULT_WALK_SECONDS,
) -> Snapshot:
    """Stat every regular file and symlink in the watched scope.

    Symlinked directories and other devices are not followed; they are
    listed in ``unwatched`` so a consumer knows changes there are unseen.
    """
    started = time.monotonic()
    deadline = started + seconds
    root = os.path.realpath(repo_root)
    try:
        root_dev = os.lstat(root).st_dev
    except OSError:
        return Snapshot({}, [], False, False, 0, frozenset())
    extra_excludes, extra_roots = _scope_overrides(Path(root))
    excluded_rel = {e.rstrip("/") for e in extra_excludes}
    entries: dict[str, Identity] = {}
    unwatched: list[dict[str, Any]] = []
    truncated = False
    timed_out = False
    sub_second: dict[int, bool] = {}
    stack: list[str] = [root]
    for extra in extra_roots:
        # Walked in the listing's spelling, never through a link: a root
        # named `SKILLS/core` on a case-insensitive volume would otherwise
        # claim those inodes under a second spelling, and the real one
        # would vanish from the walk as if deleted.
        spelled = canonical_spelling(root, extra)
        if spelled is None or not os.path.isdir(os.path.join(root, spelled)):
            continue
        linked = False
        current = root
        for part in spelled.split("/"):
            current = os.path.join(current, part)
            if os.path.islink(current):
                linked = True
                break
        if not linked:
            stack.append(os.path.join(root, spelled))
    seen_dirs: set[tuple[int, int]] = set()
    prefix_len = len(root) + 1
    while stack:
        directory = stack.pop()
        if time.monotonic() > deadline:
            timed_out = True
            break
        try:
            dir_st = os.lstat(directory)
        except OSError:
            # Not silently skipped: its contents would read as deleted.
            unwatched.append({"path": directory[prefix_len:] or ".", "why": "unreadable"})
            continue
        key = (dir_st.st_dev, dir_st.st_ino)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)
        try:
            iterator = os.scandir(directory)
        except OSError:
            unwatched.append({"path": directory[prefix_len:] or ".", "why": "unreadable"})
            continue
        with iterator:
            for count, entry in enumerate(iterator):
                # The bound holds inside a directory too: one huge flat
                # directory on slow storage must not stall the tool call.
                if count % 256 == 255 and time.monotonic() > deadline:
                    timed_out = True
                    break
                name = entry.name
                rel = entry.path[prefix_len:]
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    # Listed but not inspectable (a directory without search
                    # permission): never silently absent, or it would read as
                    # a deletion.
                    unwatched.append({"path": rel, "why": "unreadable"})
                    continue
                mode = st.st_mode
                if stat.S_ISDIR(mode):
                    if name in EXCLUDED_DIR_NAMES:
                        continue  # a fixed rule; `watch_status` applies it too
                    if rel in excluded_rel:
                        unwatched.append({"path": rel, "why": "scope-exclude"})
                        continue
                    if st.st_dev != root_dev:
                        unwatched.append({"path": rel, "why": "other-device"})
                        continue
                    if _is_environment_dir(entry.path):
                        why = ("nested-repository"
                               if os.path.lexists(os.path.join(entry.path, ".git"))
                               else "environment")
                        unwatched.append({"path": rel, "why": why})
                        continue
                    stack.append(entry.path)
                    continue
                if name in EXCLUDED_FILE_NAMES or name.startswith("._"):
                    continue
                if rel in excluded_rel:
                    unwatched.append({"path": rel, "why": "scope-exclude"})
                    continue
                if stat.S_ISLNK(mode):
                    try:
                        if os.path.isdir(entry.path):
                            unwatched.append({"path": rel, "why": "symlink",
                                              "target": os.readlink(entry.path)})
                    except OSError:
                        pass
                elif not stat.S_ISREG(mode):
                    continue
                if len(entries) >= entry_cap:
                    truncated = True
                    break
                entries[rel] = identity_of(st)
                # Judge the device's timestamp granularity by ctime, which no
                # user call can set: `cp -p`, `rsync -a`, `tar x` and utime
                # leave whole-second mtimes on fine-grained filesystems.
                if st.st_ctime_ns % 1_000_000_000:
                    sub_second[st.st_dev] = True
                else:
                    sub_second.setdefault(st.st_dev, False)
        if truncated or timed_out:
            # A walk stopped early is incomplete and is never trusted; one
            # that finished, however long it took, listed everything.
            break
    coarse = frozenset(dev for dev, fine in sub_second.items() if not fine)
    walk_ms = int((time.monotonic() - started) * 1000)
    unwatched.sort(key=lambda item: item["path"])
    return Snapshot(entries, unwatched, truncated, timed_out, walk_ms, coarse)


def unwatched_prefixes(unwatched: list[dict[str, Any]]) -> frozenset[str]:
    """The walk's unwatched directories as a set, so a path is checked by
    its ancestors (O(depth)) instead of against every entry."""
    return frozenset(item["path"] for item in unwatched
                     if isinstance(item, dict) and isinstance(item.get("path"), str))


def watch_status(rel: str, unwatched: list[dict[str, Any]] | frozenset[str]) -> str:
    """Whether a repository-relative path lies in the watched scope.

    `outside-scope` (escapes the repository), `unwatched` (under a fixed
    excluded name, an excluded file name, or any unwatched directory the
    walk recorded), or `watched`. A change to a path that is not watched
    can never appear in an observation, so "absent from the change list"
    means "unchanged" only for a watched path.
    """
    if not rel or rel == "." or rel == ".." or rel.startswith("../") or os.path.isabs(rel):
        return "outside-scope"
    parts = rel.split("/")
    if any(part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return "unwatched"
    if parts[-1] in EXCLUDED_FILE_NAMES or parts[-1].startswith("._"):
        return "unwatched"
    prefixes = unwatched if isinstance(unwatched, frozenset) else unwatched_prefixes(unwatched)
    for i in range(1, len(parts) + 1):
        if "/".join(parts[:i]) in prefixes:
            return "unwatched"
    return "watched"


# --------------------------------------------------------------------------
# State files (snapshot, journal, cache)


def _check_dir(io_root: Path, path: Path) -> None:
    """Create ``path`` (at or below ``io_root``) one component at a time,
    refusing any component that is a symlink or not a directory *before*
    anything is created beneath it.

    ``io_root`` is ``<state dir>/io``. The state directory above it was
    validated by the calling hook's shared-state check, so only components
    from ``io`` downward are judged here; a repository under a symlinked
    home directory stays usable. The anchor is explicit: a session or host
    named ``io`` cannot move it.
    """
    try:
        relative = path.relative_to(io_root)
    except ValueError:
        raise OSError(f"not below the io state root: {path}") from None
    if any(part in ("", ".", "..") for part in relative.parts):
        raise OSError(f"unsafe io state path: {path}")
    current = io_root.parent
    for part in ("io", *relative.parts):
        current = current / part
        try:
            os.mkdir(current, 0o755)
        except FileExistsError:
            pass
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"refusing unsafe state directory: {current}")


def _safe_component(value: str) -> str:
    if not _SAFE_ID.fullmatch(value) or value in (".", ".."):
        return "h" + hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return value


def snapshot_path(state_dir: Path, host: str, session: str, call_id: str) -> Path:
    return (
        state_dir
        / "io"
        / "pre"
        / _safe_component(host)
        / _safe_component(session)
        / f"{_safe_component(call_id)}.snap"
    )


def write_snapshot(
    path: Path, snapshot: Snapshot, meta: dict[str, Any], *, io_root: Path
) -> None:
    _check_dir(io_root, path.parent)
    payload = marshal.dumps(
        {
            "version": SNAPSHOT_VERSION,
            "meta": meta,
            "entries": {k: tuple(v) for k, v in snapshot.entries.items()},
            "unwatched": snapshot.unwatched,
            "truncated": snapshot.truncated,
            "timed_out": snapshot.timed_out,
            "walk_ms": snapshot.walk_ms,
            "coarse_devices": sorted(snapshot.coarse_devices),
        }
    )
    fd, temp = tempfile.mkstemp(prefix=".snap.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _snapshot_root(path: Path) -> str | None:
    """The physical checkout a Pre snapshot walked, or None if unreadable."""
    loaded = read_snapshot(path)
    if loaded is None:
        return None
    root = loaded[1].get("repo_root")
    return os.path.realpath(root) if isinstance(root, str) else None


def read_snapshot(path: Path) -> tuple[Snapshot, dict[str, Any]] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = marshal.loads(handle.read())
    except (OSError, EOFError, ValueError, TypeError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(data, dict) or data.get("version") != SNAPSHOT_VERSION:
        return None
    try:
        entries = {str(k): Identity(*v) for k, v in data["entries"].items()}
        snapshot = Snapshot(
            entries,
            list(data["unwatched"]),
            bool(data["truncated"]),
            bool(data["timed_out"]),
            int(data["walk_ms"]),
            frozenset(int(d) for d in data["coarse_devices"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    return snapshot, meta


LOCK_WAIT_SECONDS = 2.0


class LockTimeout(OSError):
    """A state lock stayed busy past the bound; the caller records a gap."""


class AlreadyClosed(Exception):
    """A ``once`` post found its call's interval already ended by an earlier post."""


# A monotonic time no lock wait runs past, while set (see `lock_deadline`).
_LOCK_DEADLINE: float | None = None


@contextlib.contextmanager
def lock_deadline(deadline: float) -> Iterator[None]:
    """Within the block, no lock wait runs past ``deadline`` (a monotonic
    time). A hook that closes another call on the way to recording its own
    keeps its remaining time for its own."""
    global _LOCK_DEADLINE
    saved = _LOCK_DEADLINE
    _LOCK_DEADLINE = deadline if saved is None else min(saved, deadline)
    try:
        yield
    finally:
        _LOCK_DEADLINE = saved


@contextlib.contextmanager
def _locked(path: Path, *, wait_seconds: float | None = None) -> Iterator[None]:
    """Hold the stable `<path>.lock` (never through a symlink), waiting at
    most ``wait_seconds`` (default ``LOCK_WAIT_SECONDS``, never past
    `lock_deadline`): a hook must not stall behind another hook."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(f"{path}.lock", flags, 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("lock is not a regular file")
        budget = LOCK_WAIT_SECONDS if wait_seconds is None else max(0.0, wait_seconds)
        deadline = time.monotonic() + budget
        if _LOCK_DEADLINE is not None:
            deadline = min(deadline, _LOCK_DEADLINE)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if budget <= 0.0 or time.monotonic() > deadline:
                    raise LockTimeout(f"lock busy: {path}.lock") from None
                time.sleep(0.005)
        yield
    finally:
        os.close(fd)


def append_line(path: Path, record: dict[str, Any], *, io_root: Path) -> None:
    """Append one JSON line under the file's stable lock. The observation
    store is kept long-term, so an observation's command text is stored
    under the commit allowlist (its change entries are the evidence)."""
    _check_dir(io_root, path.parent)
    if record.get("kind") == "observation" and isinstance(record.get("bash_cmd"), str):
        record = _allowlisted(record)
    line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    with _locked(path):
        fd = os.open(
            path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a regular file")
            os.write(fd, line)
        finally:
            os.close(fd)


def journal_intact(path: Path) -> bool:
    """Whether every line of the journal parses as a record. A torn line (a
    hook that failed mid-append) may have been a Post or an expiry, so the
    index proves nothing from a journal that is not intact."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read()
    finally:
        if fd >= 0:
            os.close(fd)
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            return False
        if not isinstance(value, dict) or not isinstance(value.get("seq"), int):
            return False
    return True


def _write_all(fd: int, data: bytes) -> None:
    """os.write until every byte is written: a short write would tear a
    journal line."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _read_lines(path: Path) -> list[dict[str, Any]]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return []
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read()
    finally:
        if fd >= 0:
            os.close(fd)
    records = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


def journal_path(state_dir: Path) -> Path:
    return state_dir / "io" / "calls.ndjson"


def cache_path(state_dir: Path) -> Path:
    return state_dir / "io" / "hash-cache.marshal"


def observations_path(state_dir: Path, host: str, session: str) -> Path:
    return (
        state_dir / "io" / "obs" / _safe_component(host) / f"{_safe_component(session)}.ndjson"
    )


# --------------------------------------------------------------------------
# Call journal
#
# One line per event: {"seq", "ev": "pre"|"post"|"expire", "call", "host",
# "session", "agent", "tool", "background", "wall_ns"}. `seq` is assigned
# under the journal lock from a counter kept in the same file, so intervals
# from separate processes are ordered without trusting their clocks. A call
# whose `pre` has no `post` is open. Two intervals overlap when each starts
# before the other ends (an open interval never ends).

# One bound for every open interval. A shorter bound for "ordinary" calls
# would close a call that is still running (a Codex command that became a
# background terminal is never flagged at Pre), letting its writes pass as
# another call's. Claude calls are closed earlier, at the end of their
# turn, where no foreground call can still be running (`turn_end`).
OPEN_INTERVAL_MAX_SECONDS = 24 * 3600
JOURNAL_COMPACT_LINES = 4_000
# Cap per-call fallback marker work under the shared journal lock so a flood
# of stale markers cannot stall concurrent PreToolUse hooks past their 0.5s budget.
MAX_TURN_END_MARKERS = 500
# Bounds for OS process-liveness checks inside `journal_event` (Risk Family G).
MAX_LIVENESS_PROBES = 16
MAX_EXPIRE_PER_CALL = 16
MAX_PID = (1 << 31) - 1
LIVENESS_BUDGET_SECONDS = 0.25
PS_PROBE_TIMEOUT_SECONDS = 0.2
MAX_ANCESTOR_WALK = 12
# Only strictly in-process edit tools may use host-PID liveness (`owner-dead`).
# `apply_patch` is excluded because Codex can delegate sandboxed file writes to
# a separate helper subprocess that may outlive the host process.
_IN_PROCESS_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

_HOST_PROCESS_NAMES: dict[str, frozenset[str]] = {
    "claude": frozenset({"claude"}),
    "codex": frozenset({"codex"}),
    "antigravity-ide": frozenset({"antigravity", "agy"}),
    "antigravity-app": frozenset({"antigravity", "agy"}),
    "antigravity-cli": frozenset({"antigravity", "agy"}),
}
_PS_HMS_RX = re.compile(r"\d{2}:\d{2}:\d{2}")
_PS_YEAR_RX = re.compile(r"\d{4}")
_PS_UTC_TOKEN_RX = re.compile(
    r"^ps-utc:[A-Z][a-z]{2} [A-Z][a-z]{2} \d{1,2} \d{2}:\d{2}:\d{2} \d{4}$"
)
_LINUX_TOKEN_RX = re.compile(r"^linux:[A-Za-z0-9-]{8,128}:\d+$")
_BOOT_ID_RX = re.compile(r"^[A-Za-z0-9-]{8,128}$")
_PID_NS_RX = re.compile(r"^pid:\[\d+\]$")
_DOMAIN_RX = re.compile(
    r"^(?:linux:[A-Za-z0-9-]{8,128}:pid:\[\d+\]|darwin:[A-Za-z0-9-]{8,128})$"
)
_LINUX_BOOT_ID: str | None = None
_LINUX_BOOT_ID_LOADED = False
_PROCESS_DOMAIN_CACHE: str | None = None
_PROCESS_DOMAIN_LOADED = False


# Expiry reasons that prove the call has actually finished (not an age timeout).
CONFIRMED_EXPIRE_REASONS = frozenset({"turn-ended", "host-completed", "owner-dead"})


class Interval(NamedTuple):
    call: str
    host: str
    session: str
    tool: str
    background: bool
    pre_seq: int
    post_seq: int | None  # None while open
    expired: bool
    pre_wall_ns: int
    agent: str | None = None  # a subagent's id; None for the main agent
    # The Post said an observation follows (a Bash call, an edit with named
    # targets): a closed interval with none on record is a gap.
    observe: bool = False
    # Why an expired interval closed: "turn-ended" (the host's turn is over,
    # so no foreground call is still running), "host-completed" (the host's
    # rollout transcript showed the command exited without a Post),
    # "owner-dead" (an in-process edit call's host PID exited), or "age"
    # (only a bound); for a background job, "task-finished" when the host
    # showed it ended.
    end_reason: str | None = None
    # The host's id for a background job (Claude's backgroundTaskId).
    task: str | None = None
    # The command may leave a process running after its shell: the host's
    # task ending is then no evidence that the work ended.
    detached: bool = False
    # True when PreToolUse affirmatively parsed a non-empty command string
    # (so `detached=False` reflects an actual check, not a missing command).
    command_checked: bool = False
    # Optional OS owner-process identity recorded ONLY for in-process edit tools
    # (never Bash, whose child processes can outlive a killed parent).
    owner_pid: int | None = None
    owner_start: str | None = None
    owner_domain: str | None = None
    # Host turn id recorded at PreToolUse (used by Codex prior-turn reconciliation).
    turn_id: str | None = None


def _valid_owner_pid(value: Any) -> int | None:
    return value if type(value) is int and 1 < value <= MAX_PID else None


def _parse_owner_start_canonical(value: Any) -> tuple[str, Any] | None:
    """Validate an owner start token and return a canonical comparable key:
    - `("ps-utc", (Y, M, D, h, m, s))` with strict calendar & weekday validation
    - `("linux", (boot_id, start_ticks))`
    Returns None on any malformed, calendar-invalid, or weekday-inconsistent token."""
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    if _PS_UTC_TOKEN_RX.fullmatch(value):
        body = value[len("ps-utc:"):]
        try:
            tm = time.strptime(body, "%a %b %d %H:%M:%S %Y")
            expected_dow = datetime.date(tm.tm_year, tm.tm_mon, tm.tm_mday).strftime("%a")
        except ValueError:
            return None
        if body.split(None, 1)[0] != expected_dow:
            return None
        return (
            "ps-utc",
            (tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec),
        )
    if _LINUX_TOKEN_RX.fullmatch(value):
        _, boot_id, ticks_s = value.split(":", 2)
        return ("linux", (boot_id, int(ticks_s)))
    return None


def _valid_owner_start(value: Any) -> str | None:
    return value if _parse_owner_start_canonical(value) is not None else None


def _valid_owner_domain(value: Any) -> str | None:
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    return value if _DOMAIN_RX.fullmatch(value) else None


def _owner_start_differs(
    recorded: str, current: str, *, domain: str | None = None
) -> bool:
    """Return True ONLY when ``recorded`` and ``current`` are valid, comparable
    tokens in the same boot/domain scheme representing strictly DIFFERENT start
    instants (so `Dec 1` and `Dec 01` compare equal, and incompatible schemes
    or mismatched Linux boot_ids fail closed to False)."""
    rec_c = _parse_owner_start_canonical(recorded)
    cur_c = _parse_owner_start_canonical(current)
    if rec_c is None or cur_c is None or rec_c[0] != cur_c[0]:
        return False
    scheme = rec_c[0]
    if scheme == "ps-utc":
        if domain is not None and not domain.startswith("darwin:"):
            return False
        return rec_c[1] != cur_c[1]
    if scheme == "linux":
        rec_boot, rec_ticks = rec_c[1]
        cur_boot, cur_ticks = cur_c[1]
        if rec_boot != cur_boot:
            return False
        if domain is not None and not domain.startswith(f"linux:{rec_boot}:"):
            return False
        return rec_ticks != cur_ticks
    return False


def _read_linux_boot_id() -> str | None:
    global _LINUX_BOOT_ID, _LINUX_BOOT_ID_LOADED
    if not _LINUX_BOOT_ID_LOADED:
        _LINUX_BOOT_ID_LOADED = True
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
                value = handle.read().strip()
            _LINUX_BOOT_ID = value if _BOOT_ID_RX.fullmatch(value) else None
        except OSError:
            _LINUX_BOOT_ID = None
    return _LINUX_BOOT_ID


def _process_domain() -> str | None:
    """Return an identifier for the current OS PID namespace / boot session,
    or None if it cannot be established. Liveness probes run ONLY when the
    recorded domain equals the local domain (prevents cross-container and
    cross-machine false `ESRCH` verdicts)."""
    global _PROCESS_DOMAIN_CACHE, _PROCESS_DOMAIN_LOADED
    if not _PROCESS_DOMAIN_LOADED:
        _PROCESS_DOMAIN_LOADED = True
        if sys.platform.startswith("linux"):
            boot_id = _read_linux_boot_id()
            try:
                pid_ns = os.readlink("/proc/self/ns/pid")
            except OSError:
                pid_ns = ""
            if boot_id and _PID_NS_RX.fullmatch(pid_ns):
                _PROCESS_DOMAIN_CACHE = f"linux:{boot_id}:{pid_ns}"
            else:
                _PROCESS_DOMAIN_CACHE = None
        elif sys.platform == "darwin":
            try:
                proc = subprocess.run(
                    ["sysctl", "-n", "kern.bootsessionuuid"],
                    capture_output=True,
                    text=True,
                    timeout=PS_PROBE_TIMEOUT_SECONDS,
                    check=False,
                )
                boot_uuid = proc.stdout.strip() if proc.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError, ValueError):
                boot_uuid = ""
            _PROCESS_DOMAIN_CACHE = (
                f"darwin:{boot_uuid}" if _BOOT_ID_RX.fullmatch(boot_uuid) else None
            )
        else:
            _PROCESS_DOMAIN_CACHE = None
    return _PROCESS_DOMAIN_CACHE


def _parse_proc_stat(
    text: str, *, expected_pid: int, boot_id: str | None = None
) -> tuple[int, str, str, str] | None:
    """Parse Linux `/proc/<pid>/stat` into `(ppid, state, comm, start_token)`.
    Requires a valid `boot_id` so token formats never mix across callers."""
    if _valid_owner_pid(expected_pid) is None and expected_pid != 1:
        return None
    if not isinstance(boot_id, str) or not _BOOT_ID_RX.fullmatch(boot_id):
        return None
    lparen = text.find("(")
    rparen = text.rfind(")")
    if lparen <= 0 or rparen <= lparen:
        return None
    pid_str = text[:lparen].strip()
    if not pid_str.isdigit() or int(pid_str) != expected_pid:
        return None
    comm = text[lparen + 1 : rparen]
    rest = text[rparen + 1 :].split()
    if len(rest) < 20:
        return None
    state = rest[0]
    ppid_str = rest[1]
    start_ticks = rest[19]
    if not state or not ppid_str.isdigit() or not start_ticks.isdigit():
        return None
    token = f"linux:{boot_id}:{start_ticks}"
    if _valid_owner_start(token) is None:
        return None
    return int(ppid_str), state, comm, token


def _parse_ps_info_line(
    line: str, *, expected_pid: int
) -> tuple[int, str, str, str] | None:
    """Parse one `ps -o pid=,ppid=,state=,lstart=,comm=` line under `LC_ALL=C TZ=UTC`."""
    if _valid_owner_pid(expected_pid) is None and expected_pid != 1:
        return None
    text = line.strip()
    if not text:
        return None
    parts = text.split(None, 8)
    if len(parts) < 9:
        return None
    pid_str, ppid_str, state = parts[0], parts[1], parts[2]
    if not pid_str.isdigit() or int(pid_str) != expected_pid or not ppid_str.isdigit():
        return None
    lstart_tokens = parts[3:8]
    if not _PS_HMS_RX.fullmatch(lstart_tokens[3]) or not _PS_YEAR_RX.fullmatch(lstart_tokens[4]):
        return None
    comm = parts[8].strip()
    if not comm:
        return None
    token = f"ps-utc:{' '.join(lstart_tokens)}"
    if _valid_owner_start(token) is None:
        return None
    return int(ppid_str), state, comm, token


def _process_info(
    pid: int, *, timeout: float = PS_PROBE_TIMEOUT_SECONDS
) -> tuple[int, str, str, str] | None:
    """Return `(ppid, state, comm, start_token)` for ``pid``, or None on any error."""
    if _valid_owner_pid(pid) is None and pid != 1:
        return None
    if sys.platform.startswith("linux"):
        boot_id = _read_linux_boot_id()
        if boot_id is None:
            return None
        try:
            fd = os.open(f"/proc/{pid}/stat", os.O_RDONLY | os.O_NONBLOCK)
            try:
                raw = os.read(fd, 8192)
            finally:
                os.close(fd)
            text = raw.decode("utf-8", errors="replace")
        except OSError:
            return None
        return _parse_proc_stat(text, expected_pid=pid, boot_id=boot_id)
    try:
        proc = subprocess.run(
            ["ps", "-o", "pid=,ppid=,state=,lstart=,comm=", "-p", str(pid)],
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            capture_output=True,
            text=True,
            timeout=max(0.05, timeout),
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    for line in proc.stdout.splitlines():
        parsed = _parse_ps_info_line(line, expected_pid=pid)
        if parsed is not None:
            return parsed
    return None


def _is_known_host_process(host: str, comm: str) -> bool:
    names = _HOST_PROCESS_NAMES.get(host)
    if names is None:
        return False
    base = os.path.basename(comm.strip()).lower()
    return base in names


def _detect_host_owner(
    *, host: str, start_pid: int | None = None, deadline: float | None = None
) -> tuple[int, str, str] | None:
    """Walk ancestor processes from ``start_pid`` (default `os.getppid()`) to find
    the enclosing persistent host process for ``host``, accepting only exact
    known host binary names (never wildcards like `codex-helper` or generic
    `node`/`bun`/`deno`/Electron helpers).

    Fails closed (returns None) whenever no unambiguous host ancestor is found
    or OS process inspection / PID-namespace domain identity is unavailable.
    """
    if host not in _HOST_PROCESS_NAMES:
        return None
    domain = _process_domain()
    if domain is None:
        return None
    pid = os.getppid() if start_pid is None else start_pid
    if _valid_owner_pid(pid) is None:
        return None
    end = (time.monotonic() + LIVENESS_BUDGET_SECONDS) if deadline is None else deadline
    seen: set[int] = set()
    for _ in range(MAX_ANCESTOR_WALK):
        if _valid_owner_pid(pid) is None or pid in seen or time.monotonic() >= end:
            return None
        seen.add(pid)
        rem = max(0.05, min(PS_PROBE_TIMEOUT_SECONDS, end - time.monotonic()))
        info = _process_info(pid, timeout=rem)
        if info is None:
            return None
        ppid, state, comm, start_token = info
        if (
            not state.startswith("Z")
            and _valid_owner_start(start_token) is not None
            and _is_known_host_process(host, comm)
        ):
            return pid, start_token, domain
        if _valid_owner_pid(ppid) is None or ppid == pid:
            return None
        pid = ppid
    return None


def _owner_process_dead(
    pid: int,
    recorded_start: str,
    recorded_domain: str,
    *,
    timeout: float = PS_PROBE_TIMEOUT_SECONDS,
) -> bool:
    """Return True ONLY when positive OS evidence in the SAME PID namespace and
    boot session proves `(pid, recorded_start)` has exited (ESRCH, zombie state,
    or PID reuse with a comparable, differing start token). Always fails closed
    (False) across domains, on EPERM, on missing OS info, on uncomparable token
    schemes, or on malformed arguments."""
    if (
        _valid_owner_pid(pid) is None
        or _valid_owner_start(recorded_start) is None
        or _valid_owner_domain(recorded_domain) is None
    ):
        return False
    local_domain = _process_domain()
    if local_domain is None or local_domain != recorded_domain:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Process exists under another uid/sandbox: still verify start token if readable.
        pass
    except (OverflowError, ValueError, OSError):
        return False
    info = _process_info(pid, timeout=timeout)
    if info is None:
        # Re-check once in case the process exited between os.kill and _process_info.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (OverflowError, ValueError, OSError):
            return False
        return False
    _, state, _, current_start = info
    if state.startswith("Z"):
        return True
    return _owner_start_differs(recorded_start, current_start, domain=recorded_domain)


def _resolve_owner(
    *,
    host: str,
    tool: str,
    background: bool,
    detached: bool,
    owner_pid: int | None = None,
    owner_start: str | None = None,
    owner_domain: str | None = None,
) -> tuple[int | None, str | None, str | None]:
    """Resolve `(owner_pid, owner_start, owner_domain)` for strictly in-process
    edit tools only (`_IN_PROCESS_EDIT_TOOLS`). Never attaches owner liveness
    metadata to Bash, `apply_patch`, background, or detached calls."""
    if tool not in _IN_PROCESS_EDIT_TOOLS or background or detached:
        return None, None, None
    if owner_pid is not None:
        valid_pid = _valid_owner_pid(owner_pid)
        if valid_pid is None:
            return None, None, None
        domain = _valid_owner_domain(owner_domain) if owner_domain is not None else _process_domain()
        if domain is None:
            return None, None, None
        if owner_start is not None:
            valid_start = _valid_owner_start(owner_start)
            return (valid_pid, valid_start, domain) if valid_start is not None else (None, None, None)
        info = _process_info(valid_pid)
        if info is not None and not info[1].startswith("Z") and _valid_owner_start(info[3]) is not None:
            return valid_pid, info[3], domain
        return None, None, None
    detected = _detect_host_owner(host=host)
    if detected is not None:
        return detected
    return None, None, None


def _journal_records(path: Path) -> list[dict[str, Any]]:
    return [r for r in _read_lines(path) if isinstance(r.get("seq"), int)]


def interval_key(host: str, session: str, call: str) -> str:
    """A call's journal identity: its id within its host session. The same
    tool id in two sessions is two calls, and one session's Post never
    closes the other's interval."""
    return f"{host}\x00{session}\x00{call}"


def _intervals(records: list[dict[str, Any]]) -> dict[str, Interval]:
    calls: dict[str, Interval] = {}
    by_call: dict[str, list[str]] = {}
    for record in sorted(records, key=lambda r: r["seq"]):
        call = str(record.get("call"))
        event = record.get("ev")
        host, session = record.get("host"), record.get("session")
        if event == "pre":
            key = interval_key(str(host or ""), str(session or ""), call)
            by_call.setdefault(call, []).append(key)
        elif isinstance(host, str) and isinstance(session, str):
            key = interval_key(host, session, call)
        else:
            # A record without its session (written before keys were scoped):
            # it applies only where the bare id names exactly one open call.
            open_keys = [k for k in by_call.get(call, []) if k in calls
                         and calls[k].post_seq is None]
            if len(open_keys) != 1:
                continue
            key = open_keys[0]
        if event == "pre":
            owner_pid = _valid_owner_pid(record.get("owner_pid"))
            owner_start = _valid_owner_start(record.get("owner_start"))
            owner_domain = _valid_owner_domain(record.get("owner_domain"))
            if owner_pid is None or owner_start is None or owner_domain is None:
                owner_pid = None
                owner_start = None
                owner_domain = None
            raw_turn = record.get("turn_id")
            turn_id = (
                raw_turn
                if isinstance(raw_turn, str) and raw_turn and "\0" not in raw_turn
                else None
            )
            calls[key] = Interval(
                call,
                str(record.get("host") or ""),
                str(record.get("session") or ""),
                str(record.get("tool") or ""),
                bool(record.get("background")),
                0 if record.get("start_unknown") else record["seq"],
                None,
                False,
                int(record.get("wall_ns") or 0),
                record.get("agent") if isinstance(record.get("agent"), str) else None,
                detached=record.get("detached") is True,
                command_checked=record.get("command_checked") is True,
                owner_pid=owner_pid,
                owner_start=owner_start,
                owner_domain=owner_domain,
                turn_id=turn_id,
            )
        elif event == "launch" and key in calls:
            # A background call's own Post: the job may still be running,
            # so the interval stays open (reopening any earlier Stop bound).
            calls[key] = calls[key]._replace(
                post_seq=None, expired=False, end_reason=None,
                background=True, observe=calls[key].observe or record.get("observe") is True,
                task=record.get("task") if isinstance(record.get("task"), str)
                else calls[key].task)
        elif event == "end" and key in calls and calls[key].post_seq is None:
            # The host showed the background job ended: a real bound.
            calls[key] = calls[key]._replace(
                post_seq=record["seq"], expired=False, background=True,
                end_reason=str(record.get("reason") or "task-finished"))
        elif (event == "post" and record.get("denied") is True and key in calls
              and calls[key].post_seq is None):
            # The host's own record shows it refused the call before it ran
            # (`close_denied`): an interval that changed nothing. It is a
            # `post` so a release that does not know `denied` still ends it.
            calls[key] = calls[key]._replace(post_seq=record["seq"], expired=False,
                                             background=False, end_reason="denied")
        elif event in ("post", "expire") and key in calls and calls[key].post_seq is None:
            current = calls[key]
            reason = record.get("reason")
            calls[key] = current._replace(
                post_seq=record["seq"],
                expired=event == "expire",
                background=current.background or bool(record.get("background")),
                observe=current.observe or record.get("observe") is True,
                end_reason=((reason if isinstance(reason, str)
                             and reason in CONFIRMED_EXPIRE_REASONS else "age")
                            if event == "expire" else None),
            )
    return calls


def _rewrite(path: Path, records: list[dict[str, Any]]) -> None:
    fd, temp = tempfile.mkstemp(prefix=".calls.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _read_journal_head(state_dir: Path) -> tuple[str | None, int | None]:
    """Return ``(journal_id, max_seq)`` observed strictly before post-call snapshotting.

    Recording this watermark before ``walk()`` / ``_edit_changes()`` lets
    ``lineage_index`` prove that a concurrent call whose ``post_seq`` is at or
    before ``snap_after_seq`` finished and closed before this call observed the
    filesystem state.
    """
    path = journal_path(state_dir)
    try:
        if not _io_dir_chain_safe(state_dir / "io", path.parent):
            return None, None
        with _locked(path, wait_seconds=0.0):
            records = _journal_records(path)
            if not records:
                return None, None
            jid = next(
                (r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)),
                None,
            )
            if jid is None:
                return None, None
            max_seq = max(
                (
                    r["seq"]
                    for r in records
                    if type(r.get("seq")) is int
                ),
                default=None,
            )
            return jid, max_seq
    except (OSError, LockTimeout):
        return None, None


def journal_event(
    state_dir: Path,
    event: str,
    call: str,
    *,
    host: str = "",
    session: str = "",
    agent: str | None = None,
    tool: str = "",
    background: bool = False,
    now_ns: int | None = None,
    meta: dict[str, Any] | None = None,
    observe: bool = False,
    task: str | None = None,
    detached: bool = False,
    command_checked: bool = False,
    once: bool = False,
    owner_pid: int | None = None,
    owner_start: str | None = None,
    owner_domain: str | None = None,
    turn_id: str | None = None,
    current_owner: tuple[int, str, str] | None = None,
) -> tuple[int, dict[str, Interval], list[Interval]]:
    """Append one event under the journal lock.

    Returns its sequence number, every interval known afterwards, and the
    intervals this call expired (open past their age bound). Expiry and
    compaction run here, in whichever hook holds the lock, so no Stop branch
    has to run for the journal to stay bounded.

    Every record carries the journal's id (`jid`), minted when the journal
    starts empty. Sequence numbers are comparable only within one id: a
    deleted journal restarts at 1 under a new id. With ``meta``, the id is
    stored there as ``journal_id``.

    With ``once``, a ``post`` for a call whose interval an earlier ``post`` already
    ended raises AlreadyClosed and appends nothing: of several closers racing for the
    same call (an adapter's early close, a late callback, Stop recovery), only the
    first to reach the journal publishes, and it hashed while the interval was open.
    """
    path = journal_path(state_dir)
    _check_dir(state_dir / "io", path.parent)
    now_ns = time.time_ns() if now_ns is None else now_ns
    with _locked(path):
        records, needs_newline = _read_journal_strict(path)
        existing = len(records)
        seq = max((r["seq"] for r in records), default=0) + 1
        jid = next((r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)), None)
        if jid is None:
            # A fresh journal, or one written before ids existed: a new id,
            # so its sequence numbers are never compared with an older run's.
            jid = uuid.uuid4().hex
        if meta is not None:
            meta["journal_id"] = jid
        intervals = _intervals(records)
        expired: list[Interval] = []
        has_age_expired = False
        own_key = interval_key(host, session, call)
        if once and event == "post":
            own = intervals.get(own_key)
            if own is not None and own.post_seq is not None and not own.expired:
                raise AlreadyClosed(call)
        if event in ("post", "launch") and meta is not None:
            own = intervals.get(own_key)
            if (
                own is not None
                and own.expired
                and isinstance(own.end_reason, str)
                and own.end_reason in CONFIRMED_EXPIRE_REASONS
            ):
                meta["was_confirmed_expired"] = True
                meta["confirmed_end_reason"] = own.end_reason
        liveness_candidates: list[tuple[str, Interval]] = []
        for key, interval in intervals.items():
            if interval.post_seq is not None or key == own_key:
                continue
            if now_ns - interval.pre_wall_ns > OPEN_INTERVAL_MAX_SECONDS * 1_000_000_000:
                records.append({"seq": seq, "ev": "expire", "call": interval.call,
                                "host": interval.host, "session": interval.session,
                                "wall_ns": now_ns, "jid": jid})
                expired.append(interval._replace(post_seq=seq, expired=True, end_reason="age"))
                has_age_expired = True
                seq += 1
                continue
            if (
                interval.tool in _IN_PROCESS_EDIT_TOOLS
                and not interval.background
                and not interval.detached
                and interval.owner_pid is not None
                and interval.owner_start is not None
                and interval.owner_domain is not None
            ):
                liveness_candidates.append((key, interval))
        if liveness_candidates:
            liveness_candidates.sort(key=lambda item: item[0])
            offset = (now_ns // 1_000_000 + seq) % len(liveness_candidates)
            liveness_candidates = liveness_candidates[offset:] + liveness_candidates[:offset]
            probe_cache: dict[tuple[int, str, str], bool] = {}
            probes_used = 0
            owner_dead_count = 0
            probe_deadline = time.monotonic() + LIVENESS_BUDGET_SECONDS
            local_domain = _process_domain()
            for _, interval in liveness_candidates:
                if owner_dead_count >= MAX_EXPIRE_PER_CALL:
                    break
                assert (
                    interval.owner_pid is not None
                    and interval.owner_start is not None
                    and interval.owner_domain is not None
                )
                if local_domain is None or interval.owner_domain != local_domain:
                    continue
                owner_key = (interval.owner_pid, interval.owner_start, interval.owner_domain)
                if owner_key in probe_cache:
                    dead = probe_cache[owner_key]
                elif (
                    current_owner is not None
                    and interval.owner_pid == current_owner[0]
                    and interval.owner_domain == current_owner[2]
                ):
                    dead = _owner_start_differs(
                        interval.owner_start,
                        current_owner[1],
                        domain=interval.owner_domain,
                    )
                    probe_cache[owner_key] = dead
                elif probes_used < MAX_LIVENESS_PROBES and time.monotonic() < probe_deadline:
                    rem = max(0.05, min(PS_PROBE_TIMEOUT_SECONDS, probe_deadline - time.monotonic()))
                    dead = _owner_process_dead(
                        interval.owner_pid,
                        interval.owner_start,
                        interval.owner_domain,
                        timeout=rem,
                    )
                    probes_used += 1
                    probe_cache[owner_key] = dead
                else:
                    continue
                if dead:
                    records.append({
                        "seq": seq, "ev": "expire", "call": interval.call,
                        "host": interval.host, "session": interval.session,
                        "wall_ns": now_ns, "reason": "owner-dead", "jid": jid,
                    })
                    expired.append(
                        interval._replace(post_seq=seq, expired=True, end_reason="owner-dead")
                    )
                    owner_dead_count += 1
                    seq += 1
        if event in ("post", "launch") and own_key not in intervals:
            # This call's Pre never reached the journal (its append timed
            # out). Record it as having started before everything still in
            # the journal: every call it may have run beside then lists it,
            # even after its lock-free open marker is gone.
            records.append({"seq": seq, "ev": "pre", "call": call, "host": host,
                            "session": session, "agent": agent, "tool": tool,
                            "background": background, "wall_ns": now_ns,
                            "start_unknown": True, "jid": jid})
            seq += 1
        record_owner = (
            event == "pre"
            and tool in _IN_PROCESS_EDIT_TOOLS
            and not background
            and not detached
            and _valid_owner_pid(owner_pid) is not None
            and _valid_owner_start(owner_start) is not None
            and _valid_owner_domain(owner_domain) is not None
        )
        record_turn = (
            event == "pre"
            and isinstance(turn_id, str)
            and bool(turn_id)
            and "\0" not in turn_id
        )
        records.append(
            {
                "seq": seq,
                "ev": event,
                "call": call,
                "host": host,
                "session": session,
                "agent": agent,
                "tool": tool,
                "background": background,
                "wall_ns": now_ns,
                "jid": jid,
                **({"observe": True} if observe else {}),
                **({"task": task} if task else {}),
                **({"detached": True} if detached else {}),
                **({"command_checked": True} if command_checked else {}),
                **(
                    {
                        "owner_pid": owner_pid,
                        "owner_start": owner_start,
                        "owner_domain": owner_domain,
                    }
                    if record_owner
                    else {}
                ),
                **({"turn_id": turn_id} if record_turn else {}),
            }
        )
        intervals = _intervals(records)
        # Before compaction or releasing the journal lock, persist durable
        # `.unresolved` stand-ins (so late Edit Posts after compaction cannot
        # claim replacement bytes) and pending retry records for any newly
        # `owner-dead` expired intervals (and any previously `owner-dead`
        # interval being compacted away whose open marker still exists).
        io_root = state_dir / "io"
        compacting = has_age_expired or len(records) > JOURNAL_COMPACT_LINES
        if compacting:
            open_starts = [i.pre_seq for i in intervals.values() if i.post_seq is None]
            horizon = min(open_starts, default=seq)
            keep = {
                i.call
                for i in intervals.values()
                if i.post_seq is None or i.post_seq >= horizon
            }
            for iv in intervals.values():
                if (
                    iv.expired
                    and iv.end_reason == "owner-dead"
                    and isinstance(iv.post_seq, int)
                    and iv.call not in keep
                ):
                    marker = _open_marker_path(state_dir, iv.host, iv.session, iv.call)
                    if (
                        _io_dir_chain_safe(io_root, marker.parent)
                        and os.path.lexists(marker)
                        and not _pending_owner_dead_path(
                            state_dir, iv.host, iv.session, iv.call
                        ).exists()
                    ):
                        with contextlib.suppress(OSError):
                            _persist_owner_dead_durable_state(state_dir, jid, iv)
        for iv in expired:
            if iv.end_reason == "owner-dead" and isinstance(iv.post_seq, int):
                with contextlib.suppress(OSError):
                    _persist_owner_dead_durable_state(state_dir, jid, iv)
        if compacting:
            # Keep every open interval and every closed one that ends after
            # the earliest open start: only those can still overlap a call
            # whose observation is not yet written.
            kept = [r for r in records if str(r.get("call")) in keep]
            # Where compaction cut: an interval that started before this may
            # be gone, so the index proves nothing it cannot see past it.
            floor = max([horizon] + [r.get("floor", 0) for r in records
                                     if r.get("ev") == "floor"])
            kept.insert(0, {"seq": 0, "ev": "floor", "call": "", "floor": floor, "jid": jid})
            if not kept or kept[-1]["seq"] != seq:
                # The counter lives in the file: keep the newest line so
                # sequence numbers never restart after compaction.
                kept.append(records[-1])
            _rewrite(path, kept)
        else:
            # Nothing age-expired: append only the lines this call added,
            # preserving newline separation after any torn trailing line.
            line = ("\n" if needs_newline else "") + "".join(
                json.dumps(r, sort_keys=True) + "\n" for r in records[existing:]
            )
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                         | os.O_NONBLOCK, 0o644)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("journal is not a regular file")
                _write_all(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    pub_deadline = time.monotonic() + min(LOCK_WAIT_SECONDS, LIVENESS_BUDGET_SECONDS)
    _publish_expired(state_dir, jid, expired, deadline=pub_deadline)
    _retry_pending_owner_dead(state_dir, deadline=pub_deadline)
    return seq, intervals, expired


def _has_pending_owner_dead(state_dir: Path, host: str, session: str, call: str) -> bool:
    """True when an unpublished `owner-dead` pending record exists for this call."""
    pending_file = _pending_owner_dead_path(state_dir, host, session, call)
    if not _io_dir_chain_safe(state_dir / "io", pending_file.parent):
        return False
    with contextlib.suppress(OSError):
        return stat.S_ISREG(os.lstat(pending_file).st_mode)
    return False


def _pending_owner_dead_dir(state_dir: Path) -> Path:
    return state_dir / "io" / "pending-owner-dead"


def _pending_owner_dead_path(state_dir: Path, host: str, session: str, call: str) -> Path:
    digest = hashlib.sha256(f"{host}\x00{session}\x00{call}".encode("utf-8")).hexdigest()[:32]
    return _pending_owner_dead_dir(state_dir) / f"{digest}.json"


def _write_pending_owner_dead(
    state_dir: Path, *, host: str, session: str, call: str, record: dict[str, Any]
) -> None:
    io_root = state_dir / "io"
    target = _pending_owner_dead_path(state_dir, host, session, call)
    _check_dir(io_root, target.parent)
    fd, temp = tempfile.mkstemp(prefix=".pending.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"host": host, "session": session, "call": call, "record": record}, handle)
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _append_observations_batch_once(
    obs_path: Path, records: list[dict[str, Any]], *, io_root: Path
) -> None:
    """Append multiple observations to ``obs_path`` under one lock, skipping any
    ``observation_id`` already recorded and fixing any torn trailing newline."""
    if not records:
        return
    _check_dir(io_root, obs_path.parent)
    normalized = [
        _allowlisted(rec)
        if rec.get("kind") == "observation" and isinstance(rec.get("bash_cmd"), str)
        else rec
        for rec in records
    ]
    with _locked(obs_path):
        existing_ids: set[str] = set()
        needs_newline = False
        try:
            rfd = os.open(obs_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            rfd = -1
        if rfd >= 0:
            try:
                if not stat.S_ISREG(os.fstat(rfd).st_mode):
                    raise OSError("observation store is not a regular file")
                with os.fdopen(rfd, "rb") as handle:
                    rfd = -1
                    raw = handle.read()
            finally:
                if rfd >= 0:
                    os.close(rfd)
            needs_newline = bool(raw) and not raw.endswith(b"\n")
            for existing_line in raw.splitlines():
                try:
                    value = json.loads(existing_line)
                except ValueError:
                    continue
                if (
                    isinstance(value, dict)
                    and value.get("kind") == "observation"
                    and isinstance(value.get("observation_id"), str)
                ):
                    existing_ids.add(value["observation_id"])
        lines: list[str] = []
        for rec in normalized:
            obs_id = rec.get("observation_id")
            if isinstance(obs_id, str):
                if obs_id in existing_ids:
                    continue
                existing_ids.add(obs_id)
            lines.append(json.dumps(rec, sort_keys=True) + "\n")
        if not lines:
            if needs_newline:
                wfd = os.open(
                    obs_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
                )
                try:
                    if not stat.S_ISREG(os.fstat(wfd).st_mode):
                        raise OSError("observation store is not a regular file")
                    _write_all(wfd, b"\n")
                finally:
                    os.close(wfd)
            return
        wfd = os.open(
            obs_path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o644,
        )
        try:
            if not stat.S_ISREG(os.fstat(wfd).st_mode):
                raise OSError("observation store is not a regular file")
            payload = ("\n" if needs_newline else "") + "".join(lines)
            _write_all(wfd, payload.encode("utf-8"))
        finally:
            os.close(wfd)


def _unlink_open_marker_safe(state_dir: Path, host: str, session: str, call: str) -> None:
    io_root = state_dir / "io"
    marker = _open_marker_path(state_dir, host, session, call)
    if _io_dir_chain_safe(io_root, marker.parent):
        with contextlib.suppress(OSError):
            if stat.S_ISREG(os.lstat(marker).st_mode):
                os.unlink(marker)


def _owner_dead_observation(
    jid: str, interval: Interval, *, repo_root: str | None = None
) -> dict[str, Any]:
    return {
        "kind": "observation",
        "version": OBSERVATION_VERSION,
        "observation_id": f"{interval.host}:{interval.call}",
        "host": interval.host,
        "host_session_id": interval.session,
        **({"agent_id": interval.agent} if interval.agent is not None else {}),
        "tool": interval.tool,
        "status": "unavailable",
        "reason": "call-unresolved",
        "detail": "the host process owning this call exited without a Post",
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "changes": None,
        "journal": {
            "id": jid,
            "pre_seq": interval.pre_seq,
            "post_seq": interval.post_seq,
            "expired": True,
            "end_reason": "owner-dead",
        },
        "repo_root": repo_root,
    }


def _persist_owner_dead_durable_state(
    state_dir: Path, jid: str, interval: Interval
) -> dict[str, Any]:
    """Write the `.unresolved` stand-in (even for Edit calls with no `.snap`)
    and durable pending-retry record before journal lock release / compaction."""
    io_root = state_dir / "io"
    snap = snapshot_path(state_dir, interval.host, interval.session, interval.call)
    snap_root: str | None = None
    if _io_dir_chain_safe(io_root, snap.parent) and snap.exists() and not snap.is_symlink():
        snap_root = _snapshot_root(snap)
    record = _owner_dead_observation(jid, interval, repo_root=snap_root)
    with contextlib.suppress(OSError):
        _check_dir(io_root, snap.parent)
        _write_unresolved_stand_in(
            snap,
            {
                "call": interval.call,
                "reason": "owner-dead",
                "journal": record["journal"],
                "repo_root": snap_root,
                "published": False,
            },
        )
    _write_pending_owner_dead(
        state_dir,
        host=interval.host,
        session=interval.session,
        call=interval.call,
        record=record,
    )
    return record


def _retry_pending_owner_dead(state_dir: Path, *, deadline: float | None = None) -> int:
    """Retry durable publication of any `owner-dead` gap observations whose
    initial observation-lock append failed. Instant no-op when no pending dir
    exists. Filters out temp files before capping and rotates sessions with a
    per-session lock budget so one locked session never starves others."""
    pending_dir = _pending_owner_dead_dir(state_dir)
    io_root = state_dir / "io"
    if not os.path.lexists(pending_dir) or not _io_dir_chain_safe(io_root, pending_dir):
        return 0
    end = (
        time.monotonic() + min(LOCK_WAIT_SECONDS, LIVENESS_BUDGET_SECONDS)
        if deadline is None
        else deadline
    )
    grouped: dict[tuple[str, str], list[tuple[Path, str, dict[str, Any]]]] = {}
    try:
        raw_entries = sorted(os.scandir(pending_dir), key=lambda e: e.name)
    except OSError:
        return 0
    valid_entries = [
        entry
        for entry in raw_entries
        if (
            not entry.name.startswith(".")
            and entry.name.endswith(".json")
            and entry.is_file(follow_symlinks=False)
        )
    ]
    if valid_entries:
        entry_offset = (time.time_ns() // 1_000_000) % len(valid_entries)
        valid_entries = (
            valid_entries[entry_offset:] + valid_entries[:entry_offset]
        )[:MAX_EXPIRE_PER_CALL]
    for entry in valid_entries:
        p = Path(entry.path)
        data = _read_unresolved_stand_in(p)
        if (
            data is None
            or not isinstance(data.get("host"), str)
            or not isinstance(data.get("session"), str)
            or not isinstance(data.get("call"), str)
            or not isinstance(data.get("record"), dict)
            or data["record"].get("kind") != "observation"
        ):
            continue
        grouped.setdefault((data["host"], data["session"]), []).append(
            (p, data["call"], data["record"])
        )
    if not grouped:
        return 0
    session_keys = sorted(grouped)
    offset = (time.time_ns() // 1_000_000) % len(session_keys)
    session_keys = session_keys[offset:] + session_keys[:offset]
    published = 0
    for idx, (host, session) in enumerate(session_keys):
        rem = end - time.monotonic()
        if rem <= 0:
            break
        remaining_sessions = len(session_keys) - idx
        per_session = min(rem, max(0.03, rem / remaining_sessions))
        items = grouped[(host, session)]
        obs_path = observations_path(state_dir, host, session)
        try:
            with lock_deadline(time.monotonic() + per_session):
                _append_observations_batch_once(
                    obs_path, [rec for _, _, rec in items], io_root=io_root
                )
        except OSError:
            continue
        for p, call, rec in items:
            _unlink_open_marker_safe(state_dir, host, session, call)
            snap = snapshot_path(state_dir, host, session, call)
            if _io_dir_chain_safe(io_root, snap.parent):
                with contextlib.suppress(OSError):
                    _write_unresolved_stand_in(
                        snap,
                        {
                            "call": call,
                            "reason": "owner-dead",
                            "journal": rec.get("journal"),
                            "repo_root": rec.get("repo_root"),
                            "published": True,
                        },
                    )
                    if snap.exists() and not snap.is_symlink() and stat.S_ISREG(os.lstat(snap).st_mode):
                        os.unlink(snap)
            with contextlib.suppress(OSError):
                if stat.S_ISREG(os.lstat(p).st_mode):
                    os.unlink(p)
            published += 1
    with contextlib.suppress(OSError):
        os.rmdir(pending_dir)
    return published


def _publish_expired(
    state_dir: Path, jid: str, expired: list[Interval], *, deadline: float | None = None
) -> None:
    """Publish gap observations for calls expired by `journal_event`.

    - `"age"` expiries keep independent per-call `append_line` with `post_seq:
      None` (`reason: "call-expired"`) so a contended session never drops
      another session's age-expired observation.
    - `"owner-dead"` expiries (already durably persisted in
      `io/pending-owner-dead/` and `.unresolved` before lock release) are
      batched per store under a bounded shared deadline; open markers are
      removed ONLY after observation publication succeeds.
    """
    if not expired:
        return
    io_root = state_dir / "io"
    end = (
        time.monotonic() + min(LOCK_WAIT_SECONDS, LIVENESS_BUDGET_SECONDS)
        if deadline is None
        else deadline
    )
    owner_dead_groups: dict[
        tuple[str, str], list[tuple[Interval, dict[str, Any], Path, bool]]
    ] = {}
    age_items: list[tuple[Interval, dict[str, Any]]] = []
    for interval in expired:
        snap = snapshot_path(state_dir, interval.host, interval.session, interval.call)
        snap_safe = (
            _io_dir_chain_safe(io_root, snap.parent)
            and snap.exists()
            and not snap.is_symlink()
        )
        snap_root = _snapshot_root(snap) if snap_safe else None
        if interval.end_reason == "owner-dead" and isinstance(interval.post_seq, int):
            record = _owner_dead_observation(jid, interval, repo_root=snap_root)
            owner_dead_groups.setdefault((interval.host, interval.session), []).append(
                (interval, record, snap, snap_safe)
            )
        else:
            # Clear the open marker now that the age-expired interval is being
            # compacted out of the journal.
            _unlink_open_marker_safe(state_dir, interval.host, interval.session, interval.call)
            record = {
                "kind": "observation",
                "version": OBSERVATION_VERSION,
                "observation_id": f"{interval.host}:{interval.call}",
                "host": interval.host,
                "host_session_id": interval.session,
                "tool": interval.tool,
                "status": "unavailable",
                "reason": "call-expired",
                "detail": "the call had no Post within the journal's age bound",
                "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "changes": None,
                "journal": {"id": jid, "pre_seq": interval.pre_seq, "post_seq": None,
                            "expired": True, "end_reason": "age"},
                "repo_root": snap_root,
            }
            age_items.append((interval, record))
    od_keys = sorted(owner_dead_groups)
    for idx, (host, session) in enumerate(od_keys):
        rem = end - time.monotonic()
        group = owner_dead_groups[(host, session)]
        obs_path = observations_path(state_dir, host, session)
        published_ok = False
        if rem > 0:
            per_session = min(rem, max(0.03, rem / (len(od_keys) - idx)))
            try:
                with lock_deadline(time.monotonic() + per_session):
                    _append_observations_batch_once(
                        obs_path, [rec for _, rec, _, _ in group], io_root=io_root
                    )
                published_ok = True
            except OSError:
                published_ok = False
        if published_ok:
            for interval, rec, snap, snap_safe in group:
                _unlink_open_marker_safe(state_dir, host, session, interval.call)
                pending_file = _pending_owner_dead_path(state_dir, host, session, interval.call)
                if _io_dir_chain_safe(io_root, pending_file.parent):
                    with contextlib.suppress(OSError):
                        if stat.S_ISREG(os.lstat(pending_file).st_mode):
                            os.unlink(pending_file)
                with contextlib.suppress(OSError):
                    _check_dir(io_root, snap.parent)
                    _write_unresolved_stand_in(
                        snap,
                        {
                            "call": interval.call,
                            "reason": "owner-dead",
                            "journal": rec.get("journal"),
                            "repo_root": rec.get("repo_root"),
                            "published": True,
                        },
                    )
                    if snap_safe and stat.S_ISREG(os.lstat(snap).st_mode):
                        os.unlink(snap)
        else:
            for interval, rec, _, _ in group:
                with contextlib.suppress(OSError):
                    _write_pending_owner_dead(
                        state_dir, host=host, session=session, call=interval.call, record=rec
                    )
    # Age-expired observations each keep their own independent lock budget so a
    # contended session can never cause another session's age-expiry to be dropped.
    for interval, record in age_items:
        with contextlib.suppress(OSError):
            append_line(
                observations_path(state_dir, interval.host, interval.session),
                record,
                io_root=io_root,
            )


_TASK_ID_RX = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
# Statuses that mean a background task is over. Anything else (including a
# status this list does not know) leaves the job open.
_TASK_DONE = frozenset({"completed", "complete", "done", "failed", "error", "errored",
                        "killed", "stopped", "cancelled", "canceled", "exited",
                        "terminated", "finished"})


def end_finished_background(state_dir: Path, *, host: str, session: str,
                            tasks: list[Any]) -> int:
    """End background jobs the host's own task list shows are over.

    ``tasks`` is the host's snapshot of this session's background tasks
    (Claude's Stop `background_tasks`). A job of this session whose task id
    is absent from the snapshot, or present with a finished status, gets an
    `end` record: a real bound, unlike an age expiry. A job with no task id,
    or one listed with any other status, stays open. Returns how many ended.
    """
    listed: dict[str, str] = {}
    for task in tasks:
        if isinstance(task, dict) and isinstance(task.get("id"), str):
            listed[task["id"]] = str(task.get("status") or "").lower()
    path = journal_path(state_dir)
    if not path.exists():
        return 0
    _check_dir(state_dir / "io", path.parent)
    ended = 0
    ends: list[tuple[str, int]] = []
    jid = None
    with _locked(path):
        records = _journal_records(path)
        seq = max((r["seq"] for r in records), default=0)
        jid = next((r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)), None)
        lines = []
        for interval in _intervals(records).values():
            if (interval.post_seq is not None or not interval.background or not interval.task
                    or interval.detached
                    or interval.host != host or interval.session != session):
                continue  # a detached process may outlive the host's task
            status = listed.get(interval.task)
            if status is not None and status not in _TASK_DONE:
                continue  # still running, or a status we cannot read
            if status is None and interval.agent is not None:
                # Absence proves an end only for the main agent's own jobs:
                # it is stopped while its Stop snapshot is taken, but a
                # background subagent may launch a job after the snapshot.
                continue
            seq += 1
            lines.append(json.dumps({"seq": seq, "ev": "end", "call": interval.call,
                                     "host": host, "session": session,
                                     "reason": "task-finished", "task": interval.task,
                                     "wall_ns": time.time_ns(),
                                     **({"jid": jid} if jid else {})},
                                    sort_keys=True) + "\n")
            ends.append((interval.call, seq))
            ended += 1
        if lines:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("journal is not a regular file")
                _write_all(fd, "".join(lines).encode("utf-8"))
            finally:
                os.close(fd)
    # The end also goes to the session's store: compaction drops the ended
    # interval from the journal, and the bound must outlive it.
    for call, end_seq in ends:
        # The job is over, so nothing is left for its marker to announce;
        # left behind, it would overlap every call once compaction drops
        # the interval that hides it.
        clear_open_marker(state_dir, host, session, call)
        with contextlib.suppress(OSError):
            append_line(observations_path(state_dir, host, session),
                        {"kind": "background-end", "observation_id": f"{host}:{call}",
                         "host_session_id": session, "reason": "task-finished",
                         "journal": {"id": jid, "post_seq": end_seq}},
                        io_root=state_dir / "io")
    return ended


def _read_unresolved_stand_in(path: Path) -> dict[str, Any] | None:
    """Read an `.unresolved` stand-in JSON file without following links or
    blocking on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, 65536)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_unresolved_stand_in(snap: Path, payload: dict[str, Any]) -> None:
    """Atomically write the `.unresolved` stand-in next to ``snap`` without
    truncating any pre-existing file or hard link in place."""
    stand_in = snap.with_name(snap.name[: -len(".snap")] + ".unresolved")
    fd, temp = tempfile.mkstemp(prefix=".unresolved.", dir=snap.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temp, stand_in)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _codex_sessions_root() -> Path | None:
    """Codex's session-transcript folder: `$CODEX_HOME/sessions`, else `~/.codex/sessions`."""
    base = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    try:
        root = (Path(base) / "sessions").resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return root if root.is_dir() else None


def _is_contained_codex_transcript(transcript: Any) -> bool:
    """True when ``transcript`` is an absolute `.jsonl` path strictly below
    Codex's sessions folder with no symlink at or below that root."""
    if (
        not isinstance(transcript, str)
        or "\0" in transcript
        or not os.path.isabs(transcript)
        or not transcript.endswith(".jsonl")
    ):
        return False
    sessions_root = _codex_sessions_root()
    if sessions_root is None:
        return False
    candidate = Path(transcript)
    try:
        if candidate.is_symlink():
            return False
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(sessions_root)
    except (OSError, ValueError, RuntimeError):
        return False
    cur = candidate
    while True:
        try:
            if cur.is_symlink():
                return False
            if os.path.samefile(cur, sessions_root):
                return True
        except OSError:
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _read_journal_strict(path: Path) -> tuple[list[dict[str, Any]], bool]:
    """Read an existing journal strictly without swallowing read errors.

    Returns ``(records, needs_leading_newline)``. A missing journal returns
    ``([], False)``. Any existing symlinked, non-regular, or unreadable journal
    raises ``OSError`` so ``turn_end`` fails closed instead of treating it as
    empty and deleting fallback markers.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return [], False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("journal is not a regular file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read()
    finally:
        if fd >= 0:
            os.close(fd)
    records = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("seq"), int):
            records.append(value)
    needs_newline = bool(raw) and not raw.endswith(b"\n")
    return records, needs_newline


def _append_observation_once(
    obs_path: Path, record: dict[str, Any], *, io_root: Path
) -> bool:
    """Append ``record`` to ``obs_path`` under a single lock if no observation
    with the same ``observation_id`` is already present.

    Returns True if a new line was appended, False if an observation with the
    same ``observation_id`` already existed. Raises ``OSError`` (including
    ``LockTimeout``) on any unsafe path, unreadable existing store, or write
    failure so callers retain retry evidence. Prepends ``\\n`` if the existing
    non-empty file lacks a trailing newline (torn prior append) and writes via
    ``_write_all`` so short writes cannot tear a record.
    """
    _check_dir(io_root, obs_path.parent)
    if record.get("kind") == "observation" and isinstance(record.get("bash_cmd"), str):
        record = _allowlisted(record)
    observation_id = record.get("observation_id")
    line = json.dumps(record, sort_keys=True) + "\n"
    with _locked(obs_path):
        needs_newline = False
        try:
            rfd = os.open(obs_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            rfd = -1
        if rfd >= 0:
            try:
                if not stat.S_ISREG(os.fstat(rfd).st_mode):
                    raise OSError("observation store is not a regular file")
                with os.fdopen(rfd, "rb") as handle:
                    rfd = -1
                    raw = handle.read()
            finally:
                if rfd >= 0:
                    os.close(rfd)
            needs_newline = bool(raw) and not raw.endswith(b"\n")
            for existing_line in raw.splitlines():
                try:
                    value = json.loads(existing_line)
                except ValueError:
                    continue
                if (isinstance(value, dict) and value.get("kind") == "observation"
                        and isinstance(observation_id, str)
                        and value.get("observation_id") == observation_id):
                    if needs_newline:
                        wfd = os.open(
                            obs_path,
                            os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                        )
                        try:
                            if not stat.S_ISREG(os.fstat(wfd).st_mode):
                                raise OSError("observation store is not a regular file")
                            _write_all(wfd, b"\n")
                        finally:
                            os.close(wfd)
                    return False
        wfd = os.open(
            obs_path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o644,
        )
        try:
            if not stat.S_ISREG(os.fstat(wfd).st_mode):
                raise OSError("observation store is not a regular file")
            payload = ("\n" if needs_newline else "") + line
            _write_all(wfd, payload.encode("utf-8"))
        finally:
            os.close(wfd)
    return True


def _eligible_open_markers(
    io_root: Path, host: str, session: str, *, limit: int | None = None
) -> list[tuple[str, str, dict[str, Any]]]:
    """Return ``(marker_path, call, data)`` for schema-valid main-agent foreground
    regular markers under ``io/open/<safe(host)>/<safe(session)>/``.

    Streams ``os.scandir`` without materializing an unbounded directory listing
    into memory. Empty, truncated, or schema-invalid markers are skipped untouched
    so a crashed background or subagent marker is never mistaken for foreground work.
    """
    marker_dir = io_root / "open" / _safe_component(host) / _safe_component(session)
    if not _io_dir_chain_safe(io_root, marker_dir):
        return []
    found: list[tuple[str, str, dict[str, Any]]] = []
    max_scan = max(limit * 4, MAX_TURN_END_MARKERS * 4) if limit is not None else None
    try:
        with os.scandir(marker_dir) as entries:
            for scanned, marker in enumerate(entries):
                if limit is not None and len(found) >= limit:
                    break
                if max_scan is not None and scanned >= max_scan:
                    break
                try:
                    if not marker.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                data = _read_marker(marker.path)
                if not isinstance(data, dict):
                    continue
                raw_call = data.get("call")
                if not isinstance(raw_call, str) or not raw_call:
                    continue
                if type(data.get("background")) is not bool:
                    continue
                if "agent" not in data or (data["agent"] is not None and not isinstance(data["agent"], str)):
                    continue
                if data["background"] is not False or data["agent"] is not None:
                    continue
                raw_host = data.get("host")
                if isinstance(raw_host, str) and raw_host and raw_host != host:
                    continue
                raw_session = data.get("session")
                if isinstance(raw_session, str) and raw_session and raw_session != session:
                    continue
                found.append((marker.path, raw_call, data))
    except OSError:
        return found
    return found


def turn_end(state_dir: Path, *, host: str, session: str) -> int:
    """Close a finished turn's foreground calls that never got a Post.

    Only for hosts where no foreground tool call outlives its turn (Claude
    Code: a call is denied, interrupted, or completed before Stop). Each
    still-open, non-background interval of this host session is closed as
    expired, its open marker removed, and a snapshot it left becomes an
    `unavailable: call-unresolved` observation. Background intervals stay
    open. Unjournaled foreground fallback markers (Pre lost the journal lock)
    receive a synthetic `start_unknown` `pre` + `expire(turn-ended)` pair
    inside the journal lock before any marker is unlinked, so concurrent calls
    that overlapped them still see the overlap after the marker is gone.
    Returns how many calls were closed cleanly.
    """
    path = journal_path(state_dir)
    io_root = state_dir / "io"
    closed: list[str] = []
    closed_set: set[str] = set()
    # The journal bound of each call closed here: a confirmed turn end, so
    # a later call's writes are provably after whatever this one hid.
    bounds: dict[str, dict[str, Any]] = {}
    markers_by_call: dict[str, list[str]] = {}
    stale_markers: list[str] = []
    has_journal = os.path.lexists(path)
    pre_markers = [] if has_journal else _eligible_open_markers(io_root, host, session, limit=1)
    if has_journal or pre_markers:
        _check_dir(io_root, path.parent)
        with _locked(path):
            records, needs_newline = _read_journal_strict(path)
            seq = max((r["seq"] for r in records), default=0)
            jid = next((r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)),
                       None)
            now_ns = time.time_ns()
            lines = []
            intervals = _intervals(records)
            for interval in intervals.values():
                # Main-agent calls only: a background subagent carries the
                # parent's session and may still be running its calls.
                if (interval.post_seq is None and not interval.background
                        and interval.agent is None
                        and interval.host == host and interval.session == session):
                    if jid is None:
                        jid = uuid.uuid4().hex
                    seq += 1
                    record = {"seq": seq, "ev": "expire", "call": interval.call,
                              "host": interval.host, "session": interval.session,
                              "wall_ns": now_ns, "reason": "turn-ended",
                              "jid": jid}
                    lines.append(json.dumps(record, sort_keys=True) + "\n")
                    if interval.call not in closed_set:
                        closed_set.add(interval.call)
                        closed.append(interval.call)
                    bounds[interval.call] = {"id": jid, "pre_seq": interval.pre_seq,
                                             "post_seq": seq, "expired": True,
                                             "end_reason": "turn-ended"}
            # Unjournaled foreground calls of this session (their Pre lost the
            # journal lock) cannot be running after the turn either, but they
            # may have overlapped another conversation's still-open call. Record
            # a synthetic `start_unknown` interval + `expire(turn-ended)` under
            # the same journal lock before unlinking any fallback marker.
            synthesized: set[str] = set()
            for marker_path, call, data in _eligible_open_markers(
                io_root, host, session, limit=MAX_TURN_END_MARKERS
            ):
                key = interval_key(host, session, call)
                existing = intervals.get(key)
                if existing is not None:
                    if existing.background or existing.agent is not None:
                        # A call promoted to background via `launch` (or owned by
                        # a subagent) keeps its open marker untouched.
                        continue
                    if existing.expired and existing.end_reason in ("turn-ended", "owner-dead"):
                        # Crash recovery: a prior turn_end or owner-dead expiry
                        # recorded the journal expiry before crashing prior to
                        # unlinking the marker / publishing the observation.
                        if existing.end_reason == "owner-dead":
                            # Leave marker for durable owner-dead retry unless
                            # observation publication succeeds.
                            continue
                        if call not in closed_set:
                            closed_set.add(call)
                            closed.append(call)
                        if jid and call not in bounds:
                            bounds[call] = {
                                "id": jid, "pre_seq": existing.pre_seq,
                                "post_seq": existing.post_seq, "expired": True,
                                "end_reason": "turn-ended",
                            }
                        markers_by_call.setdefault(call, []).append(marker_path)
                    elif call in closed_set:
                        markers_by_call.setdefault(call, []).append(marker_path)
                    else:
                        stale_markers.append(marker_path)
                    continue
                # If journal compaction already dropped an `owner-dead` interval
                # while its observation publication is still pending, do NOT
                # synthesize a `start_unknown` interval or drop its marker.
                pending_od = _pending_owner_dead_path(state_dir, host, session, call)
                if _io_dir_chain_safe(io_root, pending_od.parent) and os.path.lexists(pending_od):
                    continue
                snap_od = snapshot_path(state_dir, host, session, call)
                if _io_dir_chain_safe(io_root, snap_od.parent):
                    stand_in_od = snap_od.with_name(snap_od.name[: -len(".snap")] + ".unresolved")
                    od_data = _read_unresolved_stand_in(stand_in_od)
                    if (
                        od_data is not None
                        and od_data.get("reason") == "owner-dead"
                        and od_data.get("published") is False
                    ):
                        continue
                if key not in synthesized:
                    synthesized.add(key)
                    if jid is None:
                        jid = uuid.uuid4().hex
                    pre_seq = seq + 1
                    exp_seq = seq + 2
                    seq = exp_seq
                    raw_tool = data.get("tool")
                    tool = raw_tool if isinstance(raw_tool, str) and raw_tool else "Bash"
                    pre_record = {
                        "seq": pre_seq, "ev": "pre", "call": call,
                        "host": host, "session": session, "agent": None,
                        "tool": tool,
                        "background": False, "wall_ns": now_ns,
                        "start_unknown": True, "jid": jid,
                    }
                    exp_record = {
                        "seq": exp_seq, "ev": "expire", "call": call,
                        "host": host, "session": session, "wall_ns": now_ns,
                        "reason": "turn-ended", "jid": jid,
                    }
                    lines.append(json.dumps(pre_record, sort_keys=True) + "\n")
                    lines.append(json.dumps(exp_record, sort_keys=True) + "\n")
                    if call not in closed_set:
                        closed_set.add(call)
                        closed.append(call)
                    bounds[call] = {
                        "id": jid, "pre_seq": 0, "post_seq": exp_seq,
                        "expired": True, "end_reason": "turn-ended",
                    }
                markers_by_call.setdefault(call, []).append(marker_path)
            if lines:
                fd = os.open(
                    path,
                    os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o644,
                )
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise OSError("journal is not a regular file")
                    payload = ("\n" if needs_newline else "") + "".join(lines)
                    _write_all(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
    marker_dir = io_root / "open" / _safe_component(host) / _safe_component(session)
    marker_dir_safe = _io_dir_chain_safe(io_root, marker_dir)
    obs_path = observations_path(state_dir, host, session)
    completed = 0
    for call in closed:
        obs_ok = True
        snap = snapshot_path(state_dir, host, session, call)
        if _io_dir_chain_safe(io_root, snap.parent) and snap.exists() and not snap.is_symlink():
            observation_id = f"{host}:{call}"
            try:
                record = {
                    "kind": "observation",
                    "version": OBSERVATION_VERSION,
                    "observation_id": observation_id,
                    "host": host,
                    "host_session_id": session,
                    "status": "unavailable",
                    "reason": "call-unresolved",
                    "detail": "the turn ended without a Post for this call "
                              "(denied, interrupted, or the hook did not run)",
                    "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "changes": None,
                    "journal": bounds.get(call),
                    # The checkout this gap belongs to, from the call's own Pre
                    # snapshot, so it never clouds another worktree's verdicts.
                    "repo_root": _snapshot_root(snap),
                }
                _append_observation_once(obs_path, record, io_root=io_root)
                # A small stand-in replaces the snapshot, so the session's
                # next manifest still lists the call as unresolved (and then
                # claims it) instead of the gap disappearing here.
                _write_unresolved_stand_in(snap, {"call": call, "reason": "turn-ended"})
                os.unlink(snap)
            except OSError:
                obs_ok = False
        if not obs_ok:
            # Keep the open marker and snapshot intact so the next turn_end
            # retry completes observation publication without losing the gap.
            continue
        completed += 1
        if marker_dir_safe:
            for marker_path in markers_by_call.get(call, ()):
                with contextlib.suppress(OSError):
                    if stat.S_ISREG(os.lstat(marker_path).st_mode):
                        os.unlink(marker_path)
        clear_open_marker(state_dir, host, session, call)
    if stale_markers and marker_dir_safe:
        for marker_path in stale_markers:
            with contextlib.suppress(OSError):
                if stat.S_ISREG(os.lstat(marker_path).st_mode):
                    os.unlink(marker_path)
    return completed


# --------------------------------------------------------------------------
# Calls the host refused (issue #178)
#
# Claude Code runs PreToolUse before its permission check. A call it then
# refuses (an ask it cannot put to anyone in `-p`, a deny rule, a PreToolUse
# hook's deny) gets no Post and no other hook event. Its transcript records
# the refusal: a user line holding exactly one tool_result for the call, with
# `is_error` true, and `permissionDecision.decision` "reject" on the line.
# Only that record closes a call early, as a `post` record with `denied: true`
# (a release that predates it still reads that as an end). A call that ran
# and failed is recorded with "accept", an interrupted one with no decision. Any
# doubt (no record yet, a record past the tail read, an unreadable line
# naming the call, another result for the same id) leaves the call open, to
# close at turn end as before.

# How much of the transcript's end is read. A refusal is written right after
# the call's Pre, so it sits near the end when the next hook runs.
TRANSCRIPT_TAIL_BYTES = 8 * 1024 * 1024


def _read_transcript_tail_lines(transcript: Any) -> list[bytes] | None:
    """Read up to ``TRANSCRIPT_TAIL_BYTES`` from the end of an absolute regular
    transcript file as raw lines, dropping a partial first line when seeking
    past byte 0. Never follows a link or blocks on a FIFO."""
    if not isinstance(transcript, str) or "\0" in transcript or not os.path.isabs(transcript):
        return None
    try:
        fd = os.open(transcript, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        # One byte before the tail, so a tail that starts on a line's first
        # byte keeps that line (the partial first line is dropped below).
        start = max(0, info.st_size - TRANSCRIPT_TAIL_BYTES - 1)
        os.lseek(fd, start, os.SEEK_SET)
        chunks, left = [], info.st_size - start
        while left > 0:
            chunk = os.read(fd, min(left, 1 << 20))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    lines = b"".join(chunks).split(b"\n")
    if start > 0:
        lines = lines[1:]  # the first line may begin mid-record
    return lines


def transcript_refusals(transcript: Any, session: str, calls: set[str]) -> set[str]:
    """The ids in ``calls`` that this session's Claude transcript shows the
    host refused before running. Never follows a link or blocks on a FIFO."""
    if not calls:
        return set()
    lines = _read_transcript_tail_lines(transcript)
    if lines is None:
        return set()
    needles = {call: call.encode("utf-8") for call in calls}
    refused: set[str] = set()
    doubtful: set[str] = set()
    for raw in lines:
        named = {call for call, needle in needles.items() if needle in raw}
        if not named:
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            doubtful |= named  # torn or unreadable: proves nothing either way
            continue
        message = line.get("message") if isinstance(line, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
        hits = {b.get("tool_use_id") for b in results} & calls
        if not hits:
            continue
        decision = line.get("permissionDecision")
        refusal = (line.get("type") == "user" and line.get("sessionId") == session
                   and line.get("isSidechain") is not True and len(results) == 1
                   and results[0].get("is_error") is True
                   and isinstance(decision, dict) and decision.get("decision") == "reject")
        (refused if refusal else doubtful).update(hits)
    return refused - doubtful


# --------------------------------------------------------------------------
# Codex calls that exited without a Post hook (yielded PTY sessions)
#
# When Codex's `exec_command` yields a PTY and the agent never polls the
# exited session before the turn ends, Codex fires PreToolUse (`Bash`) and
# never fires PostToolUse, but records `event_msg` / `item_completed` /
# `CommandExecution` with an integer `exit_code` in its rollout transcript.
# Same-turn calls are reconciled ONLY at Stop (`turn-end`) because a yielded
# command can write `item_completed` mid-turn before the agent polls it and
# triggers its real PostToolUse. Prior-turn calls (those with a recorded
# non-empty `turn_id` strictly preceding a subsequent turn's `PreToolUse` or
# `PostToolUse` and matching `payload.turn_id` when present) may also be
# reconciled mid-turn (`only_prior_turn`) so a missed Stop hook does not leave
# prior-turn intervals open.

_CODEX_DONE_STATUSES = frozenset({"completed", "failed"})


def codex_transcript_completed(
    transcript: Any,
    session: str,
    calls: set[str],
    *,
    require_idle: bool = False,
    expected_turns: dict[str, str] | None = None,
    require_turn_ended: bool = False,
) -> set[str]:
    """The ids in ``calls`` that this session's Codex rollout transcript shows
    exited (`event_msg` / `item_completed` / `CommandExecution` with a done
    status and integer exit code).

    Only reads a regular `.jsonl` file strictly contained under Codex's own
    sessions root (`$CODEX_HOME/sessions` or `~/.codex/sessions`), with no
    symlinks at or below that root. Runs in O(N) independent of ``len(calls)``
    on intact non-lifecycle lines, and fails closed on torn, malformed, or
    contradictory lifecycle evidence.
    """
    if not calls or not _is_contained_codex_transcript(transcript):
        return set()
    lines = _read_transcript_tail_lines(transcript)
    if lines is None:
        return set()
    if require_idle and not _codex_turn_idle(lines):
        # Decided from this same read, so a turn that starts after it cannot slip past.
        return set()
    needles: dict[str, bytes] | None = None
    completed: set[str] = set()
    seen_completed: dict[str, tuple[str, int]] = {}
    doubtful: set[str] = set()
    ended_turns: set[str] = set()
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            continue
        has_turn_end = require_turn_ended and (
            b"task_complete" in stripped or b"turn_aborted" in stripped
        )
        has_lifecycle = (
            b"CommandExecution" in stripped
            or b"item_completed" in stripped
            or b"item_started" in stripped
            or has_turn_end
        )
        if not has_lifecycle:
            # Fast O(len(line)) skip for intact non-lifecycle JSON objects.
            if stripped.startswith(b"{") and stripped.endswith(b"}"):
                continue
            try:
                json.loads(stripped)
            except ValueError:
                if needles is None:
                    needles = {call: call.encode("utf-8") for call in calls}
                for call, needle in needles.items():
                    if needle in stripped:
                        doubtful.add(call)
            continue
        try:
            line = json.loads(stripped)
        except ValueError:
            # A torn lifecycle record could belong to any candidate call
            # (including one truncated before its id or with a JSON-escaped id).
            doubtful |= calls
            continue
        if not isinstance(line, dict) or line.get("type") != "event_msg":
            continue
        payload = line.get("payload")
        if not isinstance(payload, dict):
            continue
        ptype = payload.get("type")
        if require_turn_ended and ptype in ("task_complete", "turn_aborted"):
            t_id = payload.get("turn_id")
            if isinstance(t_id, str) and t_id:
                ended_turns.add(t_id)
            continue
        if ptype not in ("item_completed", "item_started"):
            continue
        item = payload.get("item")
        if not isinstance(item, dict) or item.get("type") != "CommandExecution":
            continue
        call_id = item.get("id")
        if not isinstance(call_id, str) or call_id not in calls:
            continue
        if ptype == "item_started":
            # A start recorded after an earlier completion is contradictory.
            if call_id in completed:
                doubtful.add(call_id)
            continue
        status = item.get("status")
        exit_code = item.get("exit_code")
        payload_turn = payload.get("turn_id")
        turn_ok = True
        if expected_turns is not None and call_id in expected_turns:
            if payload_turn is not None:
                turn_ok = isinstance(payload_turn, str) and payload_turn == expected_turns[call_id]
        done = (
            payload.get("thread_id") == session
            and turn_ok
            and isinstance(status, str)
            and status in _CODEX_DONE_STATUSES
            and isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
        )
        if done:
            assert isinstance(status, str) and isinstance(exit_code, int)
            prev = seen_completed.get(call_id)
            if prev is not None and prev != (status, exit_code):
                doubtful.add(call_id)
            else:
                seen_completed[call_id] = (status, exit_code)
                completed.add(call_id)
        else:
            doubtful.add(call_id)
    result = completed - doubtful
    if require_turn_ended and expected_turns is not None:
        result = {c for c in result if expected_turns.get(c) in ended_turns}
    return result


# A Codex thread id as it appears in a rollout file name (`rollout-<time>-<id>.jsonl`).
_CODEX_THREAD_RX = re.compile(r"[A-Za-z0-9-]{1,128}")
# The first rollout line (`session_meta`) carries the base instructions, so it can be long.
CODEX_SESSION_META_BYTES = 1 << 20
# Subagents whose rollouts one main-agent Stop looks up.
MAX_CODEX_SUBAGENTS_PER_STOP = 64


def _codex_session_meta_matches(transcript: str, session: str, agent: str) -> bool:
    """True when the rollout's first line is `session_meta` for thread ``agent`` in
    session ``session``. Reads at most CODEX_SESSION_META_BYTES; never follows a link."""
    try:
        fd = os.open(transcript, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        chunks, size = [], 0
        while size <= CODEX_SESSION_META_BYTES:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if b"\n" in chunk:
                break
    except OSError:
        return False
    finally:
        os.close(fd)
    head = b"".join(chunks)
    end = head.find(b"\n")
    if end < 0 or end > CODEX_SESSION_META_BYTES:
        return False
    try:
        line = json.loads(head[:end])
    except ValueError:
        return False
    if not isinstance(line, dict):
        return False
    payload = line.get("payload")
    return (line.get("type") == "session_meta" and isinstance(payload, dict)
            and payload.get("id") == agent and payload.get("session_id") == session)


def codex_subagent_transcript(
    main_transcript: Any, session: str, agent: Any, started_ns: Any = ()
) -> str | None:
    """The rollout of Codex subagent thread ``agent`` in ``session``, or None.

    Codex writes each subagent's turn to its own `rollout-<time>-<thread id>.jsonl`
    in the date folder of the day it started. Looks only in the main transcript's folder,
    today's (local and UTC) date folders, and the date folders of ``started_ns`` (the open
    calls' start times, at most 8) under the sessions root, and accepts a file only if it is
    contained like any Codex transcript and its `session_meta` names this thread and
    session."""
    if not isinstance(agent, str) or not _CODEX_THREAD_RX.fullmatch(agent):
        return None
    if not _is_contained_codex_transcript(main_transcript):
        return None
    root = _codex_sessions_root()
    if root is None:
        return None
    folders = [Path(main_transcript).parent]
    moments = [time.localtime(), time.gmtime()]
    for wall_ns in sorted({n for n in started_ns if isinstance(n, int) and n > 0})[:8]:
        seconds = wall_ns // 1_000_000_000
        with contextlib.suppress(OverflowError, OSError, ValueError):
            moments += [time.localtime(seconds), time.gmtime(seconds)]
    for moment in moments:
        folder = root.joinpath(*time.strftime("%Y %m %d", moment).split())
        if folder not in folders:
            folders.append(folder)
    suffix = f"-{agent}.jsonl"
    for folder in folders:
        try:
            names = sorted(entry.name for entry in os.scandir(folder)
                           if entry.name.startswith("rollout-") and entry.name.endswith(suffix))
        except OSError:
            continue
        for name in names:
            candidate = str(folder / name)
            if (_is_contained_codex_transcript(candidate)
                    and _codex_session_meta_matches(candidate, session, agent)):
                return candidate
    return None


_CODEX_TURN_EVENTS = {b"task_started": False, b"task_complete": True, b"turn_aborted": True}


def _codex_turn_idle(lines: list[bytes]) -> bool:
    """True when the last turn event in these rollout lines is an end (`task_complete` or
    `turn_aborted`), not a `task_started`. No turn event, or a line naming one that is torn
    or not a JSON object, is not idle, and neither is a partial last line (a record still
    being written may be a new `task_started` cut before its name)."""
    if lines and lines[-1].strip():
        return False
    idle: bool | None = None
    for raw in lines:
        stripped = raw.strip()
        if not any(tag in stripped for tag in _CODEX_TURN_EVENTS):
            continue
        try:
            line = json.loads(stripped)
        except ValueError:
            return False
        if not isinstance(line, dict):
            return False
        payload = line.get("payload")
        kind = payload.get("type") if isinstance(payload, dict) else None
        if (line.get("type") == "event_msg" and isinstance(kind, str)
                and kind.encode() in _CODEX_TURN_EVENTS):
            idle = _CODEX_TURN_EVENTS[kind.encode()]
    return idle is True


def codex_rollout_idle(transcript: Any) -> bool:
    """True when a Codex rollout shows its thread between turns (``_codex_turn_idle``), so
    no poll of a yielded command, and so no real PostToolUse, can still come from a turn."""
    lines = _read_transcript_tail_lines(transcript)
    return lines is not None and _codex_turn_idle(lines)


def close_codex_subagents_completed(
    state_dir: Path, *, host: str, session: str, transcript: Any
) -> list[str]:
    """At a main-agent Stop, close open subagent Bash calls of this session that each
    subagent's own rollout shows exited (``close_codex_completed`` with that agent), once
    that subagent is idle (``codex_rollout_idle``).

    Codex 0.177.3 sends no Stop for a subagent, only the main agent's, so without this a
    subagent's yielded call that exited unpolled stayed open. A subagent still in a turn may
    yet poll its command and send the real PostToolUse, so its calls wait. A call still
    running, a subagent whose rollout cannot be found and matched, and subagents left when
    the shared budget (LOCK_WAIT_SECONDS) runs out all stay open for a later Stop."""
    if host != "codex":
        return []
    path = journal_path(state_dir)
    io_root = state_dir / "io"
    if not path.exists() or not _io_dir_chain_safe(io_root, path.parent):
        return []
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    started: dict[str, set[int]] = {}
    for i in _intervals(_journal_records(path)).values():  # lock-free: a hint only
        if (i.post_seq is None and isinstance(i.agent, str) and i.agent
                and not i.background and not i.detached and i.command_checked
                and i.tool == "Bash" and i.host == host and i.session == session):
            started.setdefault(i.agent, set()).add(i.pre_wall_ns)
    agents = sorted(started)
    if agents:
        # Start somewhere new each Stop, so agents that stay open cannot starve the rest.
        offset = time.time_ns() // 1_000_000 % len(agents)
        agents = (agents[offset:] + agents[:offset])[:MAX_CODEX_SUBAGENTS_PER_STOP]
    closed: list[str] = []
    with lock_deadline(deadline):  # every lock wait below shares the one budget
        for agent in agents:
            if time.monotonic() >= deadline:
                break
            try:
                rollout = codex_subagent_transcript(transcript, session, agent, started[agent])
                if rollout is not None:
                    closed += close_codex_completed(state_dir, host=host, session=session,
                                                    transcript=rollout, agent=agent,
                                                    require_idle=True)
            except Exception:  # noqa: BLE001 - one bad rollout must not stop the others
                continue
    return closed


def _reconcile_lock_path(obs_path: Path) -> Path:
    """Per-session lock file serializing `.unresolved` stand-in publication
    between concurrent Stop hooks and stale-snapshot sweeps. Distinct from
    ``obs_path``'s own `.lock` so `append_line` never deadlocks nested."""
    return obs_path.with_name(obs_path.name + ".reconcile")


def _host_completed_observation(
    *,
    host: str,
    session: str,
    call: str,
    agent: str | None,
    bound: dict[str, Any] | None,
    repo_root: str | None,
) -> dict[str, Any]:
    return {
        "kind": "observation",
        "version": OBSERVATION_VERSION,
        "observation_id": f"{host}:{call}",
        "host": host,
        "host_session_id": session,
        "agent_id": agent,
        "tool": "Bash",
        "status": "unavailable",
        "reason": "call-unresolved",
        "detail": (
            "the host transcript shows this call completed without a Post hook "
            "(for example, a yielded command session)"
        ),
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "changes": None,
        "journal": bound,
        "repo_root": repo_root,
    }


def close_codex_completed(
    state_dir: Path,
    *,
    host: str,
    session: str,
    transcript: Any,
    exclude: str | None = None,
    agent: str | None = None,
    require_idle: bool = False,
    only_prior_turn: str | None = None,
    max_pre_seq: int | None = None,
) -> list[str]:
    """Close this Codex session's open non-background, non-detached Bash calls
    for ``agent`` (`None` for the main agent, or a subagent thread id; whose
    Pre affirmatively checked a non-empty command) that its own rollout
    transcript shows exited without a Post hook.

    Durable 4-step protocol:
      1. Append `expire` (`reason: "host-completed"`) to the journal under lock.
      2. Immediately write the `.unresolved` stand-in with `published: False`
         (and unlink any `.snap` file), so `.snap` can never be diffed by a late
         Post/launch and retry state survives journal compaction.
      3. Append the bounded `unavailable: call-unresolved` observation under a
         shared lock deadline.
      4. After `append_line` succeeds, rewrite `.unresolved` with
         `published: True` and clear the open marker.

    Also scans for any existing `.unresolved` stand-ins with `published: False`
    from an earlier Stop whose `append_line` failed and retries steps 3–4 (a
    subagent Stop retries only its own stand-ins; a main-agent Stop also
    recovers any subagent stand-in stranded when that subagent exited).
    When ``only_prior_turn`` is set (called mid-turn at a subsequent turn's
    PreToolUse/PostToolUse), closes ONLY open intervals that recorded a
    non-empty `turn_id` strictly different from ``only_prior_turn`` (never
    same-turn calls that may still be polled, and never legacy calls without
    `turn_id`), and skips scanning `io/pre` for pending stand-ins.
    Returns the closed/retried call ids.
    """
    if host != "codex":
        return []
    if agent is not None and (not isinstance(agent, str) or not agent or "\0" in agent):
        return []
    if only_prior_turn is not None and (
        not isinstance(only_prior_turn, str)
        or not only_prior_turn
        or "\0" in only_prior_turn
    ):
        return []
    path = journal_path(state_dir)
    io_root = state_dir / "io"

    def open_candidates(records: list[dict[str, Any]]) -> tuple[dict[str, Interval], bool]:
        ivs = _intervals(records)
        # Inspect ALL `pre` records (not just overwritten intervals) so a
        # replayed Pre for the same call ID cannot hide the turn's earliest seq.
        turn_seq_cap = max_pre_seq
        need_turn_ended = False
        if only_prior_turn is not None:
            cur_seqs = [
                r["seq"]
                for r in records
                if (
                    r.get("ev") == "pre"
                    and r.get("host") == host
                    and r.get("session") == session
                    and (r.get("agent") if isinstance(r.get("agent"), str) else None) == agent
                    and r.get("turn_id") == only_prior_turn
                    and type(r.get("seq")) is int
                    and r["seq"] > 0
                    and not r.get("start_unknown")
                )
            ]
            if cur_seqs:
                earliest = min(cur_seqs)
                turn_seq_cap = earliest if turn_seq_cap is None else min(turn_seq_cap, earliest)
            # If compaction advanced `floor > 0`, earlier records of
            # `only_prior_turn` may have been discarded (and a replayed Pre
            # could repopulate `cur_seqs` at a higher seq); always require
            # explicit rollout termination (`task_complete`/`turn_aborted`) for
            # the candidate call's turn before closing it mid-turn.
            floor = max(
                (
                    r["floor"]
                    for r in records
                    if r.get("ev") == "floor" and type(r.get("floor")) is int
                ),
                default=0,
            )
            if floor > 0:
                need_turn_ended = True
        found = {
            i.call: i
            for i in ivs.values()
            if (
                i.post_seq is None
                and i.agent == agent
                and not i.background
                and not i.detached
                and i.command_checked
                and i.tool == "Bash"
                and i.host == host
                and i.session == session
                and i.call != exclude
                and (
                    only_prior_turn is None
                    or (i.turn_id is not None and i.turn_id != only_prior_turn)
                )
                and (turn_seq_cap is None or (i.pre_seq > 0 and i.pre_seq < turn_seq_cap))
            )
        }
        return found, need_turn_ended

    def pending_stand_ins() -> list[tuple[str, dict[str, Any] | None, str | None, str | None, Path]]:
        found: list[tuple[str, dict[str, Any] | None, str | None, str | None, Path]] = []
        pre_dir = io_root / "pre" / _safe_component(host) / _safe_component(session)
        if not _io_dir_chain_safe(io_root, pre_dir):
            return found
        with contextlib.suppress(OSError):
            for entry in sorted(os.scandir(pre_dir), key=lambda e: e.name):
                if not entry.name.endswith(".unresolved"):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                entry_path = Path(entry.path)
                data = _read_unresolved_stand_in(entry_path)
                if (
                    data is None
                    or data.get("published") is not False
                    or data.get("reason") != "host-completed"
                ):
                    continue
                call = data.get("call")
                if not isinstance(call, str) or not call or call == exclude:
                    continue
                raw_stand_in_agent = data.get("agent")
                if raw_stand_in_agent is None:
                    stand_in_agent: str | None = None
                elif (
                    isinstance(raw_stand_in_agent, str)
                    and raw_stand_in_agent
                    and "\0" not in raw_stand_in_agent
                ):
                    stand_in_agent = raw_stand_in_agent
                else:
                    continue
                # A subagent Stop retries only its own pending stand-ins so
                # sibling subagents cannot race each other; a main-agent Stop
                # also recovers any subagent stand-in stranded at subagent exit.
                if agent is not None and stand_in_agent != agent:
                    continue
                bound = data.get("journal") if isinstance(data.get("journal"), dict) else None
                root = data.get("repo_root") if isinstance(data.get("repo_root"), str) else None
                found.append((call, bound, root, stand_in_agent, entry_path))
        return found

    done: set[str] = set()
    if path.exists() and _io_dir_chain_safe(io_root, path.parent):
        open_calls, need_turn_ended = open_candidates(_journal_records(path))  # lock-free: a hint only
        if open_calls:
            transcript_thread = agent if agent is not None else session
            expected_turns = (
                {c: i.turn_id for c, i in open_calls.items() if i.turn_id is not None}
                if only_prior_turn is not None
                else None
            )
            done = codex_transcript_completed(
                transcript,
                transcript_thread,
                set(open_calls),
                require_idle=require_idle,
                expected_turns=expected_turns,
                require_turn_ended=need_turn_ended,
            )
    retries = pending_stand_ins() if only_prior_turn is None else []
    if not done and not retries:
        return []

    # Step 1: expire newly completed calls in the journal under lock.
    newly_closed: list[str] = []
    bounds: dict[str, dict[str, Any] | None] = {}
    if done:
        with _locked(path):
            records, needs_newline = _read_journal_strict(path)
            seq = max((r["seq"] for r in records), default=0)
            jid = next(
                (r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)), None
            )
            now_ns = time.time_ns()
            lines = []
            locked_candidates, locked_need_ended = open_candidates(records)
            if locked_need_ended and not need_turn_ended:
                # Compaction raced between the hint read and lock acquisition:
                # skip closing this call now so the next attempt re-verifies with
                # `require_turn_ended=True`.
                locked_candidates = {}
            for call, interval in sorted(locked_candidates.items()):
                if call not in done:
                    continue
                seq += 1
                record = {
                    "seq": seq,
                    "ev": "expire",
                    "call": call,
                    "host": host,
                    "session": session,
                    "wall_ns": now_ns,
                    "reason": "host-completed",
                    **({"agent": agent} if agent is not None else {}),
                    **({"jid": jid} if jid else {}),
                }
                lines.append(json.dumps(record, sort_keys=True) + "\n")
                newly_closed.append(call)
                bounds[call] = (
                    {
                        "id": jid,
                        "pre_seq": interval.pre_seq,
                        "post_seq": seq,
                        "expired": True,
                        "end_reason": "host-completed",
                    }
                    if jid
                    else None
                )
            if lines:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise OSError("journal is not a regular file")
                    payload_bytes = (("\n" if needs_newline else "") + "".join(lines)).encode("utf-8")
                    _write_all(fd, payload_bytes)
                finally:
                    os.close(fd)

    # Step 2: immediately write `.unresolved` (`published: False`) and drop
    # `.snap` so retry state outlives journal compaction and no late Post can
    # reuse the stale snapshot.
    to_publish: list[tuple[str, dict[str, Any] | None, str | None, str | None, Path | None]] = []
    seen_calls: set[str] = set()
    for call in newly_closed:
        seen_calls.add(call)
        bound = bounds.get(call)
        snap = snapshot_path(state_dir, host, session, call)
        repo_root: str | None = None
        stand_in_snap: Path | None = None
        try:
            _check_dir(io_root, snap.parent)
            snap_exists = False
            with contextlib.suppress(OSError):
                if stat.S_ISREG(os.lstat(snap).st_mode):
                    snap_exists = True
                    repo_root = _snapshot_root(snap)
            _write_unresolved_stand_in(
                snap,
                {
                    "call": call,
                    "reason": "host-completed",
                    "journal": bound,
                    "repo_root": repo_root,
                    "published": False,
                    **({"agent": agent} if agent is not None else {}),
                },
            )
            stand_in_snap = snap
            if snap_exists:
                with contextlib.suppress(OSError):
                    os.unlink(snap)
        except OSError:
            # Unsafe/symlinked `pre` directory: leave external target untouched
            # and still attempt best-effort observation publication below.
            repo_root = None
            stand_in_snap = None
        to_publish.append((call, bound, repo_root, agent, stand_in_snap))

    for call, bound, repo_root, stand_in_agent, entry_path in retries:
        if call in seen_calls:
            continue
        seen_calls.add(call)
        snap = entry_path.with_name(entry_path.name[: -len(".unresolved")] + ".snap")
        to_publish.append((call, bound, repo_root, stand_in_agent, snap))

    # Steps 3 & 4: serialize stand-in re-read + observation publish +
    # `published: True` rewrite + open-marker clear under a per-session
    # reconciliation lock so concurrent parent/subagent Stops (or sweeps)
    # cannot publish duplicate observations.
    obs_path = observations_path(state_dir, host, session)
    reconcile_lock = _reconcile_lock_path(obs_path)
    skipped_already_published: set[str] = set()
    with lock_deadline(time.monotonic() + LOCK_WAIT_SECONDS):
        for call, bound, repo_root, call_agent, stand_in_snap in to_publish:
            record = _host_completed_observation(
                host=host,
                session=session,
                call=call,
                agent=call_agent,
                bound=bound,
                repo_root=repo_root,
            )
            with contextlib.suppress(OSError):
                _check_dir(io_root, obs_path.parent)
                with _locked(reconcile_lock):
                    stand_in_path: Path | None = None
                    existing: dict[str, Any] = {}
                    if stand_in_snap is not None and _io_dir_chain_safe(io_root, stand_in_snap.parent):
                        stand_in_path = stand_in_snap.with_name(
                            stand_in_snap.name[: -len(".snap")] + ".unresolved"
                        )
                        current = _read_unresolved_stand_in(stand_in_path)
                        if current is None or current.get("published") is not False:
                            # Already published by a concurrent Stop or swept
                            # after publishing; avoid duplicate observation.
                            clear_open_marker(state_dir, host, session, call)
                            skipped_already_published.add(call)
                            continue
                        existing = current
                    append_line(obs_path, record, io_root=io_root)
                    if stand_in_path is not None and _io_dir_chain_safe(io_root, stand_in_path.parent):
                        updated = {
                            **existing,
                            "call": call,
                            "reason": "host-completed",
                            "journal": bound,
                            "repo_root": repo_root,
                            "published": True,
                            **({"agent": call_agent} if call_agent is not None else {}),
                        }
                        _write_unresolved_stand_in(stand_in_snap, updated)
                    clear_open_marker(state_dir, host, session, call)
    return [
        call
        for call, _, _, _, _ in to_publish
        if call not in skipped_already_published
    ]


def close_denied(state_dir: Path, *, host: str, session: str, transcript: Any,
                 exclude: str | None = None) -> list[str]:
    """Close this Claude session's open main-agent calls that its transcript
    shows the host refused (`transcript_refusals`) as denied, removing their
    snapshot and open marker. Returns the calls closed.

    A call asked to run in the background is included: refused, it never
    launched (a launched one is recorded as accepted). Subagents' calls are
    not: their refusals are in their own transcripts. ``exclude`` is the
    calling hook's own call.
    """
    if host != "claude":
        return []
    path = journal_path(state_dir)
    io_root = state_dir / "io"

    def candidates(records: list[dict[str, Any]]) -> dict[str, Interval]:
        return {i.call: i for i in _intervals(records).values()
                if i.post_seq is None and i.agent is None
                and i.host == host and i.session == session and i.call != exclude}

    if not path.exists() or not _io_dir_chain_safe(io_root, path.parent):
        return []
    open_calls = candidates(_journal_records(path))  # lock-free: a hint only
    refused = transcript_refusals(transcript, session, set(open_calls))
    if not refused:
        return []
    closed: list[str] = []
    with _locked(path):
        records = _journal_records(path)
        seq = max((r["seq"] for r in records), default=0)
        jid = next((r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)),
                   None)
        now_ns = time.time_ns()
        lines = []
        for call, interval in sorted(candidates(records).items()):
            if call not in refused:
                continue
            seq += 1
            lines.append(json.dumps({"seq": seq, "ev": "post", "denied": True, "call": call,
                                     "host": host, "session": session, "tool": interval.tool,
                                     "wall_ns": now_ns, "reason": "permission-denied",
                                     **({"jid": jid} if jid else {})},
                                    sort_keys=True) + "\n")
            closed.append(call)
        if lines:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("journal is not a regular file")
                _write_all(fd, "".join(lines).encode("utf-8"))
            finally:
                os.close(fd)
    for call in closed:
        clear_open_marker(state_dir, host, session, call)
        # The call never ran, so its Pre snapshot is no unresolved call.
        snap = snapshot_path(state_dir, host, session, call)
        if _io_dir_chain_safe(io_root, snap.parent):
            with contextlib.suppress(OSError):
                if stat.S_ISREG(os.lstat(snap).st_mode):
                    os.unlink(snap)
    return closed


def overlapping(intervals: dict[str, Interval], key: str) -> list[dict[str, Any]]:
    """Every other interval that intersects this call's [pre, post].
    ``key`` is the call's `interval_key`."""
    own = intervals.get(key)
    if own is None and "\x00" not in key:
        # A bare call id: accepted when it names exactly one interval.
        matches = [k for k, i in intervals.items() if i.call == key]
        if len(matches) == 1:
            key = matches[0]
            own = intervals[key]
    if own is None:
        return []
    own_end = own.post_seq if own.post_seq is not None else float("inf")
    found = []
    for other_key, other in intervals.items():
        if other_key == key or other.end_reason == "denied":
            continue  # a call the host refused never ran beside anything
        other_end = other.post_seq if other.post_seq is not None else float("inf")
        if other.pre_seq < own_end and own.pre_seq < other_end:
            found.append(
                {
                    "call": other.call,
                    "host": other.host,
                    "session": other.session,
                    "tool": other.tool,
                    "background": other.background,
                    "open": other.post_seq is None,
                    "expired": other.expired,
                }
            )
    return sorted(found, key=lambda item: item["call"])


# --------------------------------------------------------------------------
# Hashing


class HashResult(NamedTuple):
    sha256: str | None
    status: str  # hashed | cached | pending | unstable | dataless | unavailable


def _cache_key(identity: Identity) -> str:
    return f"{identity.dev}:{identity.ino}:{identity.size}:{identity.mtime_ns}:{identity.ctime_ns}"


CACHE_MAX_ENTRIES = 50_000


def _read_cache_file(path: Path) -> dict[str, str]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {}
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = marshal.loads(handle.read())
    except (OSError, EOFError, ValueError, TypeError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(data, dict):
        return {}
    return {
        k: v
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str) and len(v) == 64
    }


def load_cache(state_dir: Path) -> dict[str, str]:
    return _read_cache_file(cache_path(state_dir))


def is_racy(identity: Identity, now_ns: int, coarse: bool) -> bool:
    """True when a write in the same timestamp tick could hide behind this
    identity (git's racily-clean rule)."""
    granularity = 2_000_000_000 if coarse else 10_000_000
    return identity.ctime_ns >= now_ns - granularity or identity.mtime_ns >= now_ns - granularity


def stable_hash(
    path: Path,
    expected: Identity | None,
    *,
    deadline: float,
    cache: dict[str, str],
    new_cache: dict[str, str],
    coarse: bool = False,
) -> tuple[HashResult, Identity | None]:
    """Hash ``path`` only if its content provably did not change meanwhile.

    The opened descriptor must be a regular file whose identity is the same
    before and after reading, equal to the path's ``lstat`` identity, and
    equal to ``expected`` when given. Anything else is ``unstable``.
    """
    try:
        lst = os.lstat(path)
    except (OSError, ValueError):
        return HashResult(None, "unavailable"), None
    if not stat.S_ISREG(lst.st_mode):
        return HashResult(None, "unavailable"), None
    current = identity_of(lst)
    if expected is not None and current != expected:
        return HashResult(None, "unstable"), current
    if getattr(lst, "st_flags", 0) & SF_DATALESS:
        return HashResult(None, "dataless"), current
    key = _cache_key(current)
    if key in cache:
        return HashResult(cache[key], "cached"), current
    if key in new_cache:
        return HashResult(new_cache[key], "cached"), current
    remaining = deadline - time.monotonic()
    if remaining <= 0 or current.size > remaining * HASH_BYTES_PER_SECOND:
        # Never start a read the budget cannot finish: a hook the host
        # kills for running long loses its whole record, not just a hash.
        return HashResult(None, "pending"), current
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return HashResult(None, "unavailable"), current
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or identity_of(before) != current:
            return HashResult(None, "unstable"), current
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            if time.monotonic() > deadline:
                # Slower storage than estimated: stop at the budget.
                return HashResult(None, "pending"), current
        after = os.fstat(fd)
    except OSError:
        return HashResult(None, "unavailable"), current
    finally:
        os.close(fd)
    try:
        relst = os.lstat(path)
    except OSError:
        return HashResult(None, "unstable"), current
    if identity_of(after) != current or identity_of(relst) != current:
        return HashResult(None, "unstable"), current
    value = digest.hexdigest()
    if not is_racy(current, time.time_ns(), coarse):
        new_cache[key] = value
    return HashResult(value, "hashed"), current


def flush_cache(state_dir: Path, new_cache: dict[str, str]) -> None:
    if not new_cache:
        return
    path = cache_path(state_dir)
    _check_dir(state_dir / "io", path.parent)
    with _locked(path):
        # Merge under the lock so parallel Posts never drop each other's
        # entries; the oldest entries go first once the cap is reached.
        merged = _read_cache_file(path)
        for key in new_cache:
            merged.pop(key, None)
        merged.update(new_cache)
        if len(merged) > CACHE_MAX_ENTRIES:
            merged = dict(list(merged.items())[-CACHE_MAX_ENTRIES:])
        fd, temp = tempfile.mkstemp(prefix=".hash-cache.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(marshal.dumps(merged))
            os.replace(temp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp)
            raise


# --------------------------------------------------------------------------
# Diff


class Diff(NamedTuple):
    created: list[str]
    modified: list[str]
    deleted: list[str]
    rename_candidates: list[tuple[str, str]]


def diff(pre: dict[str, Identity], post: dict[str, Identity]) -> Diff:
    created = sorted(set(post) - set(pre))
    deleted = sorted(set(pre) - set(post))
    modified = sorted(p for p in set(pre) & set(post) if pre[p] != post[p])
    by_identity: dict[tuple[int, int, int, int], list[str]] = {}
    for path in deleted:
        ident = pre[path]
        by_identity.setdefault((ident.dev, ident.ino, ident.size, ident.mtime_ns), []).append(path)
    renames: list[tuple[str, str]] = []
    for path in created:
        ident = post[path]
        sources = by_identity.get((ident.dev, ident.ino, ident.size, ident.mtime_ns))
        if sources and len(sources) == 1:
            renames.append((sources[0], path))
    return Diff(created, modified, deleted, renames)


# --------------------------------------------------------------------------
# Pre and Post


def pre(
    state_dir: Path,
    *,
    host: str,
    session: str,
    call_id: str,
    tool: str,
    agent: str | None = None,
    repo_root: Path | None = None,
    snapshot: bool = False,
    background: bool = False,
    detached: bool = False,
    command_checked: bool = False,
    walk_seconds: float = DEFAULT_WALK_SECONDS,
    owner_pid: int | None = None,
    owner_start: str | None = None,
    owner_domain: str | None = None,
    turn_id: str | None = None,
) -> None:
    """Open the call's interval; for Bash, snapshot the watched scope.

    A lock-free open-call marker is written first, so a call whose journal
    append fails (a lock timeout under parallel hooks) is still visible to
    every other call's overlap check instead of silently letting another
    call take credit for its writes. The snapshot is taken after the
    journal entry, so any call whose Pre lands while it is being taken
    overlaps this one; it is taken even when the journal failed, and then
    says so.
    """
    io_root = state_dir / "io"
    write_open_marker(state_dir, host, session, call_id, tool=tool, background=background,
                      agent=agent)
    resolved_pid, resolved_start, resolved_domain = _resolve_owner(
        host=host,
        tool=tool,
        background=background,
        detached=detached,
        owner_pid=owner_pid,
        owner_start=owner_start,
        owner_domain=owner_domain,
    )
    current_owner = (
        (resolved_pid, resolved_start, resolved_domain)
        if resolved_pid is not None and resolved_start is not None and resolved_domain is not None
        else None
    )
    seq: int | None = None
    journal_error: str | None = None
    try:
        seq, _, _ = journal_event(
            state_dir, "pre", call_id, host=host, session=session, agent=agent,
            tool=tool, background=background, detached=detached,
            command_checked=command_checked,
            owner_pid=resolved_pid, owner_start=resolved_start,
            owner_domain=resolved_domain,
            turn_id=turn_id, current_owner=current_owner,
        )
    except LockTimeout:
        journal_error = "lock-timeout"
    if not snapshot or repo_root is None:
        if journal_error is not None:
            raise LockTimeout(journal_error)
        return
    taken_ns = time.time_ns()
    snap = walk(repo_root, seconds=walk_seconds)
    write_snapshot(
        snapshot_path(state_dir, host, session, call_id),
        snap,
        {"pre_seq": seq, "taken_ns": taken_ns, "repo_root": str(repo_root),
         "journal_error": journal_error},
        io_root=io_root,
    )


# --------------------------------------------------------------------------
# Open-call markers: one empty file per call between its Pre and its Post,
# written without any lock so a Pre whose journal append fails still leaves
# evidence that it is running.

OPEN_MARKER_MAX_SECONDS = 24 * 3600


def _open_marker_path(state_dir: Path, host: str, session: str, call_id: str) -> Path:
    return (
        state_dir / "io" / "open" / _safe_component(host) / _safe_component(session)
        / _safe_component(call_id)
    )


def write_open_marker(
    state_dir: Path, host: str, session: str, call_id: str, *, tool: str, background: bool,
    agent: str | None = None,
) -> None:
    path = _open_marker_path(state_dir, host, session, call_id)
    _check_dir(state_dir / "io", path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o644)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("open marker is not a regular file")
        os.write(fd, json.dumps({"call": call_id, "host": host, "session": session,
                                 "tool": tool, "background": background,
                                 "agent": agent}).encode("utf-8"))
    finally:
        os.close(fd)


def _io_dir_chain_safe(io_root: Path, path: Path) -> bool:
    """Every component from ``io_root`` down to ``path`` exists as a real
    directory (no symlink, nothing created). For readers and deleters."""
    try:
        relative = path.relative_to(io_root)
    except ValueError:
        return False
    current = io_root
    for part in ("", *relative.parts):
        current = current / part if part else current
        try:
            info = os.lstat(current)
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _read_marker(path: str) -> dict[str, Any] | None:
    """A marker's JSON, read without following links or blocking on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = json.loads(os.read(fd, 4096) or b"{}")
    except (OSError, ValueError):
        return {}
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else {}


def clear_open_marker(state_dir: Path, host: str, session: str, call_id: str) -> None:
    marker = _open_marker_path(state_dir, host, session, call_id)
    if not _io_dir_chain_safe(state_dir / "io", marker.parent):
        return
    with contextlib.suppress(OSError):
        if stat.S_ISREG(os.lstat(marker).st_mode):
            os.unlink(marker)


def unjournaled_open_calls(
    state_dir: Path,
    intervals: dict[str, Interval],
    own_call: str,
    *,
    now: float | None = None,
    own_host: str | None = None,
    own_session: str | None = None,
) -> list[dict[str, Any]]:
    """Open-call markers for calls the journal does not know.

    Each is a call that is running (or died) without a journal interval;
    its writes could be in anyone's diff, so it overlaps every observation
    while its marker lives (at most OPEN_MARKER_MAX_SECONDS).
    """
    base = state_dir / "io" / "open"
    now = time.time() if now is None else now
    found: list[dict[str, Any]] = []
    if not _io_dir_chain_safe(state_dir / "io", base):
        return found
    for host_entry in os.scandir(base):
        if not host_entry.is_dir(follow_symlinks=False):
            continue
        for session_entry in os.scandir(host_entry.path):
            if not session_entry.is_dir(follow_symlinks=False):
                continue
            for marker in os.scandir(session_entry.path):
                try:
                    info = marker.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if now - info.st_mtime > OPEN_MARKER_MAX_SECONDS:
                    # Past the journal's own bound: the call is over by any
                    # measure, and the marker would only cost every Post.
                    with contextlib.suppress(OSError):
                        os.unlink(marker.path)
                    continue
                data = _read_marker(marker.path)
                if data is None:
                    continue
                raw_call = data.get("call") if isinstance(data.get("call"), str) and data["call"] else None
                raw_host = data.get("host") if isinstance(data.get("host"), str) and data["host"] else None
                raw_session = data.get("session") if isinstance(data.get("session"), str) and data["session"] else None
                call = raw_call or marker.name
                marker_host = raw_host or host_entry.name
                marker_session = raw_session or session_entry.name
                same_call = raw_call == own_call if raw_call is not None else marker.name == _safe_component(own_call)
                same_host = (own_host is None or (
                    raw_host == own_host if raw_host is not None else host_entry.name == _safe_component(own_host)
                ))
                same_session = (own_session is None or (
                    raw_session == own_session if raw_session is not None
                    else session_entry.name == _safe_component(own_session)
                ))
                if (same_call and same_host and same_session) or interval_key(
                        marker_host, marker_session, call) in intervals:
                    continue
                found.append({
                    "call": call,
                    "host": marker_host,
                    "session": marker_session,
                    "tool": str(data.get("tool") or ""),
                    "background": bool(data.get("background")),
                    "open": True,
                    "expired": False,
                    "unjournaled": True,
                })
    return sorted(found, key=lambda item: item["call"])


def filter_unjournaled(
    markers: list[dict[str, Any]], intervals: dict[str, Interval]
) -> list[dict[str, Any]]:
    """Markers scanned *before* the journal was read, minus the calls the
    journal now knows. A call leaves the marker set only after entering the
    journal, so scanning first means no call can fall between the two."""
    bare = {interval.call for interval in intervals.values()}
    return [marker for marker in markers
            if (interval_key(marker["host"], marker["session"], marker["call"]) not in intervals
                if "host" in marker and "session" in marker else marker["call"] not in bare)]


def _entry(path: str, before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict:
    return {"path": path, "before": before, "after": after}


def _state(ident: Identity | None, result: HashResult | None) -> dict[str, Any] | None:
    if ident is None:
        return None
    state: dict[str, Any] = {
        "sha256": result.sha256 if result else None,
        "size_bytes": ident.size,
        "hash_status": result.status if result else "not-captured",
    }
    if state["sha256"] is not None:
        state["hash_origin"] = "observed"
    # Always kept: a pending hash is resolved later only if the file still
    # has exactly this identity, and an unchanged identity (ctime moves on
    # any change and cannot be set back) proves the file untouched since.
    state["identity"] = {"dev": ident.dev, "ino": ident.ino, "size": ident.size,
                         "mtime_ns": ident.mtime_ns, "ctime_ns": ident.ctime_ns}
    return state


def _before_state(ident: Identity, cache: dict[str, str]) -> dict[str, Any]:
    digest = cache.get(_cache_key(ident))
    return _state(ident, HashResult(digest, "cached") if digest else None)


def repo_relative_unfollowed(raw: str, root_real: str) -> tuple[str | None, str | None]:
    """The repository-relative path of ``raw``, never through a symlink.

    The repository root is found among the path's own ancestors (so an
    alias above it, such as macOS /var for /private/var, still works);
    below the root no component may be a symlink. A symlinked file or
    directory can be retargeted during a call, so the content behind it
    afterwards says nothing about what was read: such a path gets
    `symlinked-path`, never a proof. Returns (rel, None) or (None, reason).
    """
    if ".." in Path(raw).parts:
        # The kernel resolves `..` against a symlink's target, a lexical
        # normalisation against the link's parent: they can name different
        # files, so a path that climbs is never proven.
        return None, "parent-traversal"
    lexical = os.path.normpath(os.path.abspath(raw))
    rel = None
    if lexical == root_real or lexical.startswith(root_real.rstrip(os.sep) + os.sep):
        # Under the root as written: no alias search, so a symlink below the
        # root (`self -> .`) is checked as a component, never taken as one.
        rel = os.path.relpath(lexical, root_real)
    else:
        # An alias above the root (macOS /var for /private/var): the
        # outermost ancestor that resolves to the root. Taking the
        # outermost one keeps any symlink below it inside `rel`, where the
        # component check refuses it.
        ancestors = []
        ancestor = lexical
        while True:
            ancestors.append(ancestor)
            parent = os.path.dirname(ancestor)
            if parent == ancestor:
                break
            ancestor = parent
        for ancestor in reversed(ancestors):
            if os.path.realpath(ancestor) == root_real:
                rel = os.path.relpath(lexical, ancestor)
                break
        if rel is None:
            return None, "outside-scope"
    if rel == ".":
        return None, "outside-scope"
    current = root_real
    for part in rel.split(os.sep):
        current = os.path.join(current, part)
        if os.path.islink(current):
            return None, "symlinked-path"
    return rel, None


def _input_proofs(
    inputs: list[str],
    repo_root: Path,
    pre_snap: Snapshot,
    post_snap: Snapshot,
    taken_ns: int,
    *,
    deadline: float,
    cache: dict[str, str],
    new_cache: dict[str, str],
) -> list[dict[str, Any]]:
    """For each inferred input: its hash and whether that hash is provably
    the content it had when the call started."""
    root = os.path.realpath(repo_root)
    proofs = []
    for raw in inputs:
        record: dict[str, Any] = {"path": raw, "pre_run_proven": False}
        try:
            rel, reason = repo_relative_unfollowed(raw, root)
        except (OSError, ValueError):
            rel, reason = None, "unresolvable"
        if rel is None:
            record["reason"] = reason
            proofs.append(record)
            continue
        before = pre_snap.entries.get(rel)
        after = post_snap.entries.get(rel)
        if before is None or after is None:
            record["reason"] = (
                "outside-scope" if watch_status(rel, pre_snap.unwatched) != "watched"
                else "not-in-snapshot"
            )
            proofs.append(record)
            continue
        coarse = before.dev in pre_snap.coarse_devices
        result, _ = stable_hash(
            Path(root) / rel, after, deadline=deadline, cache=cache,
            new_cache=new_cache, coarse=coarse,
        )
        record.update({"sha256": result.sha256, "hash_status": result.status,
                       "size_bytes": after.size})
        if before != after:
            record["reason"] = "changed-during-call"
        elif is_racy(before, taken_ns, coarse):
            record["reason"] = "racy-timestamp"
        elif result.sha256 is None:
            record["reason"] = f"not-hashed:{result.status}"
        else:
            record["pre_run_proven"] = True
        proofs.append(record)
    return proofs


def _allowlisted(observation: dict[str, Any]) -> dict[str, Any]:
    """The observation with its command text under the commit allowlist."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import lineage_redact

    return {**observation, "bash_cmd": lineage_redact.commit_observation_command(observation)}


def post(
    state_dir: Path,
    *,
    host: str,
    session: str,
    call_id: str,
    tool: str,
    repo_root: Path | None = None,
    agent: str | None = None,
    outcome: str = "unknown",
    bash_exit: int | None = None,
    bash_cmd: str | None = None,
    background: bool = False,
    inputs: list[str] | None = None,
    hash_seconds: float = DEFAULT_HASH_SECONDS,
    change_cap: int = DEFAULT_CHANGE_CAP,
    edited: list[tuple[str, str]] | None = None,
    task_id: str | None = None,
    expected_sha256: str | None = None,
    bytes_unknown: bool = False,
    single_path: bool = False,
    transcript: Any = None,
    once: bool = False,
    turn_id: str | None = None,
) -> dict[str, Any] | None:
    """Close the call's interval and, for Bash, build its observation.

    The walk runs before the interval is closed: a call whose Pre lands
    during the walk still overlaps this one. Returns the observation (also
    appended to the session's observation store), or None for a tool call
    that only needed its interval closed. ``transcript`` is a Claude
    session's transcript path (refused calls close first) or a Codex rollout
    transcript path (when ``turn_id`` is also given, prior-turn completed
    Bash calls close first).
    With ``once`` (see `journal_event`), a call another post already closed
    is left as it is: nothing is journaled or published, and None returned.
    So is a ``once`` post that cannot reach the journal: unable to check for
    an earlier close, it publishes nothing, and its call stays open for a
    later closer (Stop recovery) rather than claiming bytes hashed now.
    """
    if host == "claude" and transcript is not None:
        with contextlib.suppress(Exception):
            close_denied(state_dir, host=host, session=session, transcript=transcript,
                         exclude=call_id)
    if (
        host == "codex"
        and transcript is not None
        and isinstance(turn_id, str)
        and turn_id
        and "\0" not in turn_id
    ):
        # Only reconcile prior-turn calls opened strictly before this call's own
        # Pre (`max_pre_seq=own_iv.pre_seq`), so a delayed prior-turn Post can
        # never close a newer turn's command.
        with contextlib.suppress(Exception):
            jpath = journal_path(state_dir)
            if jpath.exists() and _io_dir_chain_safe(state_dir / "io", jpath.parent):
                own_iv = _intervals(_journal_records(jpath)).get(
                    interval_key(host, session, call_id)
                )
                if (
                    own_iv is not None
                    and own_iv.pre_seq > 0
                    and own_iv.turn_id == turn_id
                ):
                    with lock_deadline(time.monotonic() + min(LOCK_WAIT_SECONDS, 0.15)):
                        close_codex_completed(
                            state_dir,
                            host=host,
                            session=session,
                            transcript=transcript,
                            exclude=call_id,
                            agent=agent,
                            only_prior_turn=turn_id,
                            max_pre_seq=own_iv.pre_seq,
                        )
    if bash_cmd and starts_background_job(bash_cmd):
        background = True
    snap_file = snapshot_path(state_dir, host, session, call_id)
    pre_walk_jid, pre_walk_seq = (
        _read_journal_head(state_dir) if repo_root is not None else (None, None)
    )
    # An edit's targets are hashed while its interval is still open: once it
    # closes, a later call may rewrite them, and those bytes must not be
    # claimed as this edit's. A later call that overlaps the hashing shows
    # up as overlap, not as a false ordering.
    edit_changes = (_edit_changes(repo_root, edited, expected_sha256=expected_sha256,
                                  bytes_unknown=bytes_unknown)
                    if edited is not None and repo_root is not None else None)
    loaded = (read_snapshot(snap_file)
              if repo_root is not None and edited is None else None)
    post_snap = walk(repo_root) if loaded is not None else None
    # Flush any pending `owner-dead` gap observations whose lock contention has
    # cleared BEFORE scanning open markers, so an already-dead edit whose
    # interval was compacted out no longer appears as an unjournaled open call.
    if repo_root is not None:
        with contextlib.suppress(OSError):
            _retry_pending_owner_dead(
                state_dir,
                deadline=time.monotonic() + min(LOCK_WAIT_SECONDS, 0.1),
            )
    # Open markers are scanned before the journal is read (see
    # `filter_unjournaled`), after the walk so a call starting during the
    # walk is still seen in one of the two.
    markers = (
        unjournaled_open_calls(state_dir, {}, call_id, own_host=host, own_session=session)
        if repo_root is not None else []
    )
    journal_error: str | None = None
    intervals: dict[str, Interval] = {}
    journal_meta: dict[str, Any] = {}
    try:
        _, intervals, _ = journal_event(
            state_dir, "launch" if background else "post", call_id, host=host,
            session=session, agent=agent, tool=tool, background=background,
            meta=journal_meta,
            # An observation is owed for this call; if its append later fails,
            # the index sees a closed call with none on record: a gap.
            observe=repo_root is not None,
            task=task_id if background else None,
            once=once,
        )
    except AlreadyClosed:
        return None
    except LockTimeout:
        if once:
            return None
        journal_error = "lock-timeout"
    except OSError:
        if once:
            return None
        journal_error = "journal-unavailable"
    if not background and journal_error is None:
        # A background job may still be running: its marker stays until
        # the journal expires the interval or a late completion arrives.
        clear_open_marker(state_dir, host, session, call_id)
    if edit_changes is not None and repo_root is not None:
        return _publish_edit(state_dir, host=host, session=session, call_id=call_id,
                             tool=tool, agent=agent, repo_root=repo_root,
                             edit_changes=edit_changes, intervals=intervals,
                             journal_meta=journal_meta, journal_error=journal_error,
                             outcome=outcome, single_path=single_path,
                             unjournaled=filter_unjournaled(markers, intervals),
                             pre_walk_journal=(pre_walk_jid, pre_walk_seq))
    if repo_root is None:
        return None
    with contextlib.suppress(OSError):
        sweep_stale_snapshots(state_dir, keep=snap_file)
    observation: dict[str, Any] = {
        "kind": "observation",
        "version": OBSERVATION_VERSION,
        "observation_id": f"{host}:{call_id}",
        "host": host,
        "host_session_id": session,
        "agent_id": agent,
        "tool": tool,
        "bash_cmd": bash_cmd,
        "outcome": outcome,
        "bash_exit": bash_exit,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "overlapping": overlapping(intervals, interval_key(host, session, call_id))
        + filter_unjournaled(markers, intervals),
        "status": None,
        "reason": None,
        "scope": None,
        "changes": None,
        "input_proofs": [],
        "journal": None,
        # The checkout whose files `changes` paths are relative to. A shared
        # state directory can serve several worktrees; the index keeps only
        # observations of its own checkout.
        "repo_root": os.path.realpath(repo_root),
    }
    own = intervals.get(interval_key(host, session, call_id))
    if own is not None and journal_meta.get("journal_id"):
        # Where this call sits in the journal's order: a write by a call
        # whose post_seq precedes another call's pre_seq happened first,
        # with no clock involved. Comparable only under the same id.
        obs_journal: dict[str, Any] = {
            "id": journal_meta["journal_id"],
            "pre_seq": own.pre_seq,
            "post_seq": own.post_seq,
            # An expiry is a bound the journal imposed, not the call's end:
            # no order is asserted from it.
            "expired": own.expired,
        }
        if (
            not own.expired
            and pre_walk_jid == journal_meta["journal_id"]
            and type(pre_walk_seq) is int
            and type(own.post_seq) is int
            and pre_walk_seq < own.post_seq
        ):
            obs_journal["snap_after_seq"] = pre_walk_seq
        observation["journal"] = obs_journal
    if own is not None and own.background:
        background = True
    has_unresolved_stand_in = False
    if _io_dir_chain_safe(state_dir / "io", snap_file.parent):
        stand_in = snap_file.with_name(snap_file.name[: -len(".snap")] + ".unresolved")
        with contextlib.suppress(OSError):
            has_unresolved_stand_in = stat.S_ISREG(os.lstat(stand_in).st_mode)
    confirmed_expired = (
        (
            own is not None
            and own.expired
            and isinstance(own.end_reason, str)
            and own.end_reason in CONFIRMED_EXPIRE_REASONS
        )
        or journal_meta.get("was_confirmed_expired") is True
        or has_unresolved_stand_in
        or _has_pending_owner_dead(state_dir, host, session, call_id)
    )
    if confirmed_expired:
        # The journal already closed this call at an earlier Stop; a late Post
        # (including a late background `launch`) must never diff a stale Pre
        # snapshot against later checkout state or retire it to `.done`.
        if isinstance(observation.get("journal"), dict) and own is not None and own.expired:
            if isinstance(own.end_reason, str):
                observation["journal"]["end_reason"] = own.end_reason
        observation["status"] = "unavailable"
        observation["reason"] = "own-interval-expired"
        append_line(observations_path(state_dir, host, session), observation,
                    io_root=state_dir / "io")
        if _io_dir_chain_safe(state_dir / "io", snap_file.parent):
            with contextlib.suppress(OSError):
                if stat.S_ISREG(os.lstat(snap_file).st_mode):
                    os.unlink(snap_file)
        return observation
    if loaded is None or journal_error is not None:
        # Without the snapshot there is no "before"; without the journal
        # there is no overlap evidence. Either way, no change list is
        # claimed.
        observation["status"] = "unavailable"
        observation["reason"] = journal_error or "no-pre-snapshot"
        _publish(state_dir, host, session, observation, snap_file)
        return observation
    pre_snap, meta = loaded
    assert post_snap is not None
    pre_root = meta.get("repo_root")
    if isinstance(pre_root, str) and os.path.realpath(pre_root) != observation["repo_root"]:
        # Pre walked another checkout (a session that moved, or a shared
        # state directory): diffing two different trees would invent
        # changes, so none are claimed.
        observation["status"] = "unavailable"
        observation["reason"] = "cross-root"
        append_line(observations_path(state_dir, host, session), observation,
                    io_root=state_dir / "io")
        # The snapshot describes another tree: it is withheld from input and
        # config proofs entirely, not retired for the extractor.
        with contextlib.suppress(OSError):
            os.unlink(snap_file)
        return observation
    if own is None or meta.get("journal_error"):
        # This call's own Pre never reached the journal, so which calls
        # overlapped it is unknown: no change list is claimed as its own.
        observation["status"] = "unavailable"
        observation["reason"] = "own-interval-unjournaled"
        _publish(state_dir, host, session, observation, snap_file)
        return observation
    # A directory unwatched at either walk hides changes: one excluded at
    # Pre and removed (with its exclusion) during the call appears in
    # neither snapshot, so its deletion is visible only as this gap.
    merged_unwatched = list(post_snap.unwatched)
    post_prefixes = unwatched_prefixes(post_snap.unwatched)
    for item in pre_snap.unwatched:
        if isinstance(item, dict) and item.get("path") not in post_prefixes:
            merged_unwatched.append({**item, "at": "pre"})
    observation["scope"] = {
        "entries": len(post_snap.entries),
        "unwatched": merged_unwatched,
        "walk_ms": [pre_snap.walk_ms, post_snap.walk_ms],
    }
    for label, snap in (("pre", pre_snap), ("post", post_snap)):
        if "." in unwatched_prefixes(snap.unwatched):
            # The checkout itself could not be listed (`chmod 711 .`): every
            # path would vanish from that walk and read as a deletion, so
            # no change list is claimed at all.
            observation["status"] = "unavailable"
            observation["reason"] = f"{label}-root-unreadable"
            _publish(state_dir, host, session, observation, snap_file)
            return observation
        if snap.truncated or snap.timed_out:
            observation["status"] = "unavailable"
            observation["reason"] = (
                f"{label}-scope-too-large" if snap.truncated else f"{label}-walk-timeout"
            )
            _publish(state_dir, host, session, observation, snap_file)
            return observation

    deadline = time.monotonic() + hash_seconds
    cache = load_cache(state_dir)
    new_cache: dict[str, str] = {}
    result = diff(pre_snap.entries, post_snap.entries)
    # A path that left (or entered) the watched scope during the call, say
    # because the scope file changed, vanished from one walk without being
    # deleted (or appeared without being created). It is recorded as a
    # coverage change, never as a deletion or creation.
    pre_prefixes = unwatched_prefixes(pre_snap.unwatched)
    coverage_changed = sorted(
        [p for p in result.deleted if watch_status(p, post_prefixes) != "watched"]
        + [p for p in result.created if watch_status(p, pre_prefixes) != "watched"])
    if coverage_changed:
        moved = set(coverage_changed)
        result = Diff([p for p in result.created if p not in moved], result.modified,
                      [p for p in result.deleted if p not in moved],
                      [r for r in result.rename_candidates if r[0] not in moved and r[1] not in moved])
    root = Path(os.path.realpath(repo_root))
    taken_ns = int(meta.get("taken_ns") or 0)

    def after_state(path: str) -> dict[str, Any] | None:
        ident = post_snap.entries[path]
        coarse = ident.dev in post_snap.coarse_devices
        hashed, _ = stable_hash(root / path, ident, deadline=deadline, cache=cache,
                                new_cache=new_cache, coarse=coarse)
        return _state(ident, hashed)

    created = [_entry(p, None, after_state(p)) for p in result.created[:change_cap]]
    deleted = [_entry(p, _before_state(pre_snap.entries[p], cache), None)
               for p in result.deleted[:change_cap]]
    modified: list[dict] = []
    metadata_only: list[str] = []
    # Same bytes, new identity (a rerun that reproduced its output): kept
    # with the new identity, so the latest identity of the file is on
    # record and an unchanged one can still be proven later.
    rewritten: list[dict] = []
    for path in result.modified[:change_cap]:
        before = _before_state(pre_snap.entries[path], cache)
        after = after_state(path)
        if (before and after and before["sha256"] and before["sha256"] == after["sha256"]):
            metadata_only.append(path)
            rewritten.append(_entry(path, before, after))
        else:
            modified.append(_entry(path, before, after))
    capped = any(
        len(items) > change_cap for items in (result.created, result.deleted, result.modified)
    )
    observation["changes"] = {
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "metadata_only": metadata_only,
        "rewritten": rewritten,
        "rename_candidates": [
            {"from": a, "to": b} for a, b in result.rename_candidates[:change_cap]
        ],
        "counts": {
            "created": len(result.created),
            "modified": len(result.modified) - len(metadata_only),
            "deleted": len(result.deleted),
        },
        "capped": capped,
    }
    if coverage_changed:
        observation["changes"]["coverage_changed"] = coverage_changed[:change_cap]
        if len(coverage_changed) > change_cap:
            observation["changes"]["coverage_changed_truncated"] = True
    if capped:
        observation["changes"]["top_level"] = _top_level_counts(result)
        # Readers may scope the capped diff's uncertainty to these
        # directories only when the summary names all of them.
        observation["changes"]["top_level_complete"] = (
            _top_level_total(result) <= TOP_LEVEL_SUMMARY_MAX)
    if pre_snap.coarse_devices:
        # On a coarse-timestamp device a same-size rewrite within the tick
        # of the Pre stat leaves the stat identity unchanged, so these
        # paths' "unchanged" is unknown rather than proven.
        racy = sorted(
            path for path, ident in pre_snap.entries.items()
            if ident.dev in pre_snap.coarse_devices
            and post_snap.entries.get(path) == ident
            and is_racy(ident, taken_ns, coarse=True)
        )
        if racy:
            observation["changes"]["racy_unknown"] = racy[:change_cap]
            observation["changes"]["counts"]["racy_unknown"] = len(racy)
    observation["input_proofs"] = _input_proofs(
        inputs or [], root, pre_snap, post_snap, taken_ns,
        deadline=deadline, cache=cache, new_cache=new_cache,
    )
    if background:
        observation["status"] = "background"
    elif own.expired:
        # The journal gave up on this call while it ran: overlap past the
        # expiry point is unknown.
        observation["status"] = "overlap"
        observation["reason"] = "own-interval-expired"
    elif observation["overlapping"]:
        observation["status"] = "overlap"
    else:
        observation["status"] = "no-known-overlap"
    with contextlib.suppress(OSError):
        flush_cache(state_dir, new_cache)
    _publish(state_dir, host, session, observation, snap_file)
    return observation


def prove_inputs(
    state_dir: Path,
    done_snapshot: Path,
    repo_root: Path,
    inputs: list[str],
    *,
    hash_seconds: float = DEFAULT_HASH_SECONDS,
    known_digests: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Input proofs against a retired Pre snapshot, keyed by input path.

    ``known_digests`` are digests the caller already took this call, keyed
    like the hash cache (``dev:ino:size:mtime_ns:ctime_ns``): a file whose
    identity still matches is not read again. They are not persisted.

    An input whose identity is the same now as in the Pre snapshot (ctime
    only moves forward, so equal identities mean no write in between), and
    was not racy when the snapshot was taken, has its current hash proven
    to be its pre-run content. The snapshot is deleted afterwards.
    """
    loaded = read_snapshot(done_snapshot)
    if loaded is None:
        return {path: {"pre_run_proven": False, "reason": "no-pre-snapshot"} for path in inputs}
    pre_snap, meta = loaded
    current: dict[str, Identity] = {}
    root = os.path.realpath(repo_root)
    snap_root = meta.get("repo_root")
    if isinstance(snap_root, str) and os.path.realpath(snap_root) != root:
        # A snapshot of another checkout proves nothing about this one, even
        # where both hold a file at the same relative path.
        with contextlib.suppress(OSError):
            os.unlink(done_snapshot)
        return {path: {"pre_run_proven": False, "reason": "cross-root"} for path in inputs}
    for path in inputs:
        with contextlib.suppress(OSError, ValueError):
            # The same resolution as `_input_proofs`: no symlink followed.
            rel, _ = repo_relative_unfollowed(path, root)
            if rel is not None:
                current[rel] = identity_of(os.lstat(os.path.join(root, rel)))
    post_like = Snapshot(current, pre_snap.unwatched, False, False, 0, pre_snap.coarse_devices)
    cache = {**load_cache(state_dir), **(known_digests or {})}
    new_cache: dict[str, str] = {}
    proofs = _input_proofs(
        inputs, Path(root), pre_snap, post_like, int(meta.get("taken_ns") or 0),
        deadline=time.monotonic() + hash_seconds, cache=cache, new_cache=new_cache,
    )
    with contextlib.suppress(OSError):
        flush_cache(state_dir, new_cache)
    with contextlib.suppress(OSError):
        os.unlink(done_snapshot)
    return {proof["path"]: proof for proof in proofs}


# --------------------------------------------------------------------------
# Hook entry: decode one host payload in this process.

_SESSION_ID_RX = re.compile(r"[A-Za-z0-9._-]{1,200}")
_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"})
_BACKGROUND_AMP_RX = re.compile(r"(?<![&>|<])&(?![&>])")
_BACKGROUND_WORD_RX = re.compile(
    # A launcher as a word of its own, at any position: the text searched
    # holds no quoted data or comments, and what stands before the word
    # (`ROOT=$(pwd) nohup`, `env X=1 nohup`, `/usr/bin/nohup`) need not be
    # parsed. Mentioning one unquoted (`which nohup`) counts as a launch.
    # A quote may touch the word where raw text is searched (`sh -c 'nohup x'`).
    r"(?<![^\s;&|(`'\"])(?:[A-Za-z0-9_.~/-]*/)?"
    r"(?:nohup|setsid|disown|sbatch|qsub|bsub|screen\s+-d|tmux\s+new(?:-session)?\s+-d)"
    r"(?=[\s;&|()<>`'\"]|$)"  # a word, not the start of one (`nohup.out`)
)


# --------------------------------------------------------------------------
# A reader for shell text: which characters the shell reads as commands
# (not quoted data, not a comment), and where heredoc bodies lie. One
# tokenizer serves the background check here and the lineage detector's
# heredoc blanking, so the two cannot disagree about what a region is.

class HeredocBody(NamedTuple):
    first: int        # index of the first body line
    last: int         # index of the last line that is not shell text
    closed: bool      # `last` is the terminator line
    delimiter: str
    quoted: bool      # a quoted delimiter: the shell does not expand the body
    opener_line: int  # index of the line holding this `<<`
    context: tuple[tuple[str, str | None], ...]  # what encloses the `<<`
    clean_line: bool  # the opener line starts a command line of its own


class ShellReading(NamedTuple):
    lines: list[str]
    masked: list[str | None]  # per line: its shell text; None for a body line
    top: list[str | None]     # the same, with all but top-level text as `x`
    open_at_start: list[bool]  # per line: it starts inside a quote, `$(` or `(`
    bodies: list[HeredocBody]
    unterminated: bool        # a heredoc still open, or owed its body, at the end
    uncertain: bool           # the text holds something this reader does not model


# An enclosing construct: (kind, the quote to restore when it closes).
# Kinds: "sub" `$(`, "tick" a backtick, "paren" `(`, "arith" `$((`, "index"
# `$[`, "param" `${`, "index?" `name[` (an array index, or a stray bracket:
# it ends at the next blank), and "arith?" a bare `((` (an arithmetic
# command, or two subshells). The reader's state between lines is the open
# quote (None, `'`, `"`, or `$'`), these frames, and the open parentheses
# of an "arith".
_ARITHMETIC_FRAMES = ("arith", "index", "index?", "arith?", "param")
# Frames whose text another parser reads: a heredoc opened outside one
# waits for it to close before its body starts.
_SUBSTITUTION_FRAMES = ("sub", "tick")
_Frame = tuple[str, "str | None"]
_UNQUOTED_SPECIAL_RX = re.compile(r"""['"\\$()#<`\[\]}]""")
_DOUBLE_QUOTED_SPECIAL_RX = re.compile(r"""["\\$`]""")
_ANSI_QUOTED_SPECIAL_RX = re.compile(r"""['\\]""")
# `case` patterns close with an unmatched `)`, which this reader would take
# for the end of an enclosing `$(` or subshell (where there is one).
_UNMODELLED_WORD_RX = re.compile(r"(?<![^\s;&|()`])(?:case|esac)(?=[\s;&|()`]|$)")


def _heredoc_delimiter(line: str, index: int) -> tuple[str | None, int, bool, bool]:
    """Read the delimiter word after `<<` / `<<-` at ``index`` with quote
    removal (`EOF`, `'EOF'`, `E"OF"`, `\\EOF`), returning (word, end,
    quoted, exact). The word is None when it is missing or a quote does not
    close on the line. ``exact`` is False for a spelling whose reading here
    may differ from the shell's (an escape inside a quoted part, an
    expansion, a backslash that joins the next line into the word)."""
    while index < len(line) and line[index] in " \t":
        index += 1
    parts: list[str] = []
    quoted = False
    exact = True
    while index < len(line) and line[index] not in " \t;&|<>()":
        char = line[index]
        if char == "\\":
            if index + 1 == len(line):
                exact = False
                break
            quoted = True
            parts.append(line[index + 1])
            index += 2
        elif char in "'\"":
            quoted = True
            close = line.find(char, index + 1)
            if close < 0:
                return None, len(line), quoted, False
            part = line[index + 1 : close]
            if char == '"' and "\\" in part:
                exact = False
            parts.append(part)
            index = close + 1
        else:
            if char in "$`":
                exact = False
            parts.append(char)
            index += 1
    word = "".join(parts)
    return (word or None), index, quoted, exact and bool(word)


class _Emitted(list):  # type: ignore[type-arg]
    """A line's shell text in pieces, and beside it the same pieces with
    everything inside a quote or an enclosing construct as `x`."""

    def __init__(self, scan: "_LineScan") -> None:
        super().__init__()
        self.scan = scan
        self.top: list[str] = []

    def append(self, text: str) -> None:
        super().append(text)
        nested = self.scan.quote is not None or bool(self.scan.frames)
        self.top.append("x" * len(text) if nested else text)


class _LineScan:
    """Reads shell lines one after another, carrying quote and nesting
    state across them."""

    def __init__(self) -> None:
        self.quote: str | None = None
        self.frames: list[_Frame] = []
        self.arith_depth = 0
        self.arith_plain = True  # no `;` or inner `(` in the open `$((`
        self.uncertain = False
        self.nested = False  # a `$(`, backtick or `(` was opened somewhere

    def clean(self) -> bool:
        return self.quote is None and not self.frames

    def read(
        self, line: str
    ) -> tuple[str, str, list[tuple[str, bool, bool, tuple[_Frame, ...]]], bool]:
        """(the line's shell text, its top-level text, the heredocs it opens
        as (delimiter, strip tabs, quoted, context), whether a trailing
        backslash joins the next line to it). Shell text keeps every character the shell
        reads as command text and blanks quoted data, escapes and comments;
        offsets are kept. Text inside `$(` and backticks is command text
        even within a double-quoted word."""
        out = _Emitted(self)
        starts: list[tuple[str, bool, bool, tuple[_Frame, ...]]] = []
        continued = False
        index = 0
        length = len(line)

        def blank(end: int) -> None:
            out.append(" " * (end - index))

        # A bitwise `&` in arithmetic starts nothing. In `$[` that is
        # certain; in `$((` only when `))` closes it on this line with no
        # `;` or inner parenthesis before (`$((cmd &); (:))` is a command
        # substitution).
        arithmetic_ampersands: list[int] = []

        def keep(text: str) -> None:
            if self.frames:
                kind = self.frames[-1][0]
                if kind == "index?" and (" " in text or "\t" in text):
                    self.quote = self.frames.pop()[1]  # a stray bracket
                elif kind == "index":
                    text = text.replace("&", " ")
                elif kind == "arith":
                    if ";" in text:
                        self.arith_plain = False
                    if "&" in text:
                        arithmetic_ampersands.append(len(out))
            out.append(text)

        while index < length:
            quote = self.quote
            if quote == "'":
                close = line.find("'", index)
                end = length if close < 0 else close + 1
                blank(end)
                index = end
                if close >= 0:
                    self.quote = None
                continue
            if quote == "$'":
                found = _ANSI_QUOTED_SPECIAL_RX.search(line, index)
                if found is None:
                    blank(length)
                    index = length
                elif found.group() == "\\":
                    blank(min(length, found.start() + 2))
                    index = min(length, found.start() + 2)
                else:
                    blank(found.end())
                    index = found.end()
                    self.quote = None
                continue
            special = (_DOUBLE_QUOTED_SPECIAL_RX if quote == '"'
                       else _UNQUOTED_SPECIAL_RX).search(line, index)
            if special is None:
                if quote == '"':
                    blank(length)
                else:
                    keep(line[index:])
                index = length
                break
            at = special.start()
            if quote == '"':
                blank(at)
            else:
                keep(line[index:at])
            index = at
            char = line[at]
            if char == "\\":
                continued = quote is None and at + 1 == length
                blank(min(length, at + 2))
                index = min(length, at + 2)
            elif char == "$":
                if line.startswith("$((", at):
                    self._open("arith", 2)
                    out.append("$((")
                    index = at + 3
                elif line.startswith("$(", at):
                    self._open("sub")
                    out.append("$(")
                    index = at + 2
                elif line.startswith("$[", at):
                    self._open("index")
                    out.append("$[")
                    index = at + 2
                elif quote is None and line.startswith("${", at):
                    self._open("param")  # no redirection inside `${...}`
                    out.append("${")
                    index = at + 2
                elif quote is None and line.startswith("$'", at):
                    self.quote = "$'"
                    blank(at + 2)
                    index = at + 2
                else:
                    if quote == '"' and line[at + 1 : at + 3] in ("{ ", "{\t", "{|", "{"):
                        self.uncertain = True  # bash 5.3's `${ cmd; }`
                    out.append(" " if quote == '"' else "$")
                    index = at + 1
            elif char == "`":
                if self.frames and self.frames[-1][0] == "tick":
                    self.quote = self.frames.pop()[1]
                else:
                    self._open("tick")
                out.append("`")
                index = at + 1
            elif quote == '"':
                self.quote = None  # the closing `"`
                out.append(" ")
                index = at + 1
            elif char in "'\"":
                self.quote = char
                out.append(" ")
                index = at + 1
            elif char == "(":
                if self.frames and self.frames[-1][0] in ("arith", "arith?"):
                    self.arith_depth += 1
                    self.arith_plain = False
                elif line.startswith("((", at):
                    self._open("arith?", 2)
                    out.append("((")
                    index = at + 2
                    continue
                else:
                    self._open("paren")
                out.append("(")
                index = at + 1
            elif char == ")":
                if self.frames and self.frames[-1][0] in ("arith", "arith?"):
                    self.arith_depth -= 1
                    if self.arith_depth == 0:
                        kind, self.quote = self.frames.pop()
                        if kind == "arith" and self.arith_plain and line[at - 1 : at] == ")":
                            for position in arithmetic_ampersands:
                                out[position] = out[position].replace("&", " ")
                        arithmetic_ampersands.clear()
                elif self.frames and self.frames[-1][0] in ("sub", "paren"):
                    self.quote = self.frames.pop()[1]
                out.append(")")
                index = at + 1
            elif char == "[":
                # `name[`: an array index, which holds arithmetic (`a[1<<2]`).
                if at and (line[at - 1].isalnum() or line[at - 1] == "_") and not (
                        self.frames and self.frames[-1][0] in _ARITHMETIC_FRAMES):
                    self._open("index?")
                out.append("[")
                index = at + 1
            elif char == "]":
                if self.frames and self.frames[-1][0] in ("index", "index?"):
                    self.quote = self.frames.pop()[1]
                out.append("]")
                index = at + 1
            elif char == "}":
                if self.frames and self.frames[-1][0] == "param":
                    self.quote = self.frames.pop()[1]
                out.append("}")
                index = at + 1
            elif char == "#":
                if (at == 0 or line[at - 1] in " \t;&|()`") and not (
                        self.frames and self.frames[-1][0] in _ARITHMETIC_FRAMES):
                    blank(length)
                    index = length
                    continued = False
                    break
                out.append("#")
                index = at + 1
            elif self.frames and self.frames[-1][0] in _ARITHMETIC_FRAMES:
                out.append("<")  # a shift or comparison, not a redirection
                index = at + 1
            elif line.startswith("<<<", at):
                out.append("<<<")  # a here-string: its word is data
                index = at + 3
            elif line.startswith("<<", at):
                strip_tabs = line.startswith("<<-", at)
                word, end, quoted, exact = _heredoc_delimiter(
                    line, at + (3 if strip_tabs else 2))
                if not exact:
                    self.uncertain = True
                if word is not None:
                    starts.append((word, strip_tabs, quoted, tuple(self.frames)))
                out.append(line[at:end])
                index = end
            else:
                out.append("<")
                index = at + 1
        if self.frames and self.frames[-1][0] == "index?":
            self.quote = self.frames.pop()[1]  # a stray bracket ends with its line
        return "".join(out), "".join(out.top), starts, continued

    def _open(self, kind: str, arith_depth: int = 0) -> None:
        self.frames.append((kind, self.quote))
        self.quote = None
        if kind in ("sub", "tick", "paren", "arith?"):
            self.nested = True
        if kind in ("arith", "arith?"):
            self.arith_depth = arith_depth
            self.arith_plain = True


def _substitution_depth(frames: "list[_Frame] | tuple[_Frame, ...]") -> int:
    return sum(1 for kind, _ in frames if kind in _SUBSTITUTION_FRAMES)


def read_shell(command: str) -> ShellReading:
    """Read a command's lines as the shell does: which text is command text
    and where each heredoc body lies.

    A body starts after the line that ends the opener's command line: a
    line joined by a trailing backslash, or inside a quote left open, is
    still shell text, and a heredoc opened outside a `$(` that is still
    open waits until that closes (its own heredocs come first; a plain
    subshell delays nothing). In an
    unquoted heredoc a backslash joins body lines too, so `x \\` + `EOF`
    does not end it. Inside `$(`, bash also ends a heredoc at `EOF)`; the
    rest of that line is shell text. Linear in the command's length.
    """
    lines = command.split("\n")
    masked: list[str | None] = [None] * len(lines)
    top: list[str | None] = [None] * len(lines)
    open_at_start = [False] * len(lines)
    bodies: list[HeredocBody] = []
    scan = _LineScan()
    waiting: list[tuple[str, bool, bool, tuple[_Frame, ...], int, bool]] = []
    # A deque: many heredocs opened on one line are each taken off the
    # front, and a list's pop(0) made that quadratic.
    active: collections.deque[tuple[str, bool, bool, tuple[_Frame, ...], int, bool]] = (
        collections.deque())
    joined = False
    first: int | None = None
    body_joined = False
    number = 0
    offset = 0  # where shell text starts on the current line
    while number < len(lines):
        line = lines[number]
        if active:
            delimiter, strip_tabs, quoted, context, opener_line, clean = active[0]
            if first is None:
                first = number
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delimiter and not body_joined:
                active.popleft()
                bodies.append(HeredocBody(first, number, True, delimiter, quoted,
                                          opener_line, context, clean))
                first, body_joined = None, False
                number += 1
                continue
            if (context and context[-1][0] == "sub" and not body_joined
                    and candidate.startswith(delimiter + ")")):
                # bash's ending for a heredoc inside `$(`; zsh reads on.
                active.popleft()
                bodies.append(HeredocBody(first, number - 1, False, delimiter, quoted,
                                          opener_line, context, clean))
                scan.uncertain = True
                first, body_joined = None, False
                offset = len(line) - len(candidate) + len(delimiter)
            else:
                trailing = len(line) - len(line.rstrip("\\"))
                body_joined = not quoted and trailing % 2 == 1
                number += 1
                continue
        clean = not joined and scan.clean() and offset == 0
        open_at_start[number] = not scan.clean()
        text, top_text, starts, continued = scan.read(line[offset:])
        masked[number] = " " * offset + text
        top[number] = " " * offset + top_text
        offset = 0
        waiting.extend((word, strip_tabs, quoted, context, number, clean)
                       for word, strip_tabs, quoted, context in starts)
        joined = scan.quote is not None or continued
        if not joined and waiting and not active:
            depth = _substitution_depth(scan.frames)
            active = collections.deque(
                entry for entry in waiting if _substitution_depth(entry[3]) >= depth)
            waiting = [entry for entry in waiting if _substitution_depth(entry[3]) < depth]
        number += 1
    if active and first is not None:
        delimiter, _, quoted, context, opener_line, clean = active[0]
        bodies.append(HeredocBody(first, len(lines) - 1, False, delimiter, quoted,
                                  opener_line, context, clean))
    shell_text = "\n".join(text for text in masked if text is not None)
    uncertain = (scan.uncertain or not scan.clean()
                 or (scan.nested and _UNMODELLED_WORD_RX.search(shell_text) is not None))
    return ShellReading(lines, masked, top, open_at_start, bodies,
                        bool(active or waiting), uncertain)


def blank_heredoc_bodies(command: str) -> tuple[str, bool]:
    """The command with heredoc body lines blanked, offsets preserved, and
    whether a heredoc was still open at the end of the text.

    A body is data for the program reading it (a script, a README), not
    shell text; the terminator is not shell text either (`R` closing a
    heredoc is not an R run). An unterminated heredoc has every following
    line blanked; a caller that must not miss shell text there checks the
    flag.
    """
    reading = read_shell(command)
    lines = list(reading.lines)
    for body in reading.bodies:
        for number in range(body.first, body.last + 1):
            lines[number] = " " * len(lines[number])
    return "\n".join(lines), reading.unterminated


# --- Which heredoc bodies the background check may skip ---
# A body is skipped only when its opener line has one of two exact shapes,
# so nothing the shell could run is ever dropped. Every other heredoc (a
# shell reading it, a pipe after it, a reader this grammar does not know)
# is read as shell text, as all of them were before.
#
#   plain:  [LEAD (;|&&) ]... [NAME=v ]... READER [args] <<[-]DELIM TAIL
#           with READER one of cat, tee, python, Rscript, R (optionally
#           through `env`, `uv run`, `poetry run`, `pixi run`), at the top
#           level of the command. Script interpreters (python, Rscript, R)
#           are treated as interpreter code, not shell text; child processes
#           spawned inside Python/R code (`os.system`, `subprocess`, R
#           `system()`) are outside this shell-level detector's contract.
#   LEAD:   a plain assignment, a non-shell command (optionally piped into
#           _TEXT_FILTERS or print-only `sed -n '<range>p'`), or a strictly
#           closed single-line read-only `for NAME in WORDS; do BODY; done`
#           unit, allowing globs (`*`, `?`), non-nested plain brace lists, and
#           read-only pointer substitutions (`$(cat <path>)`,
#           `$(sed -n 1p <path>)`, `$(head -n 1 <path>)`, `$(pwd)`,
#           `$(git rev-parse --show-toplevel)`)
#   TAIL:   [args] [| FILTER [args]]... [; | && plain list]
#           with FILTER a bare name (or one in a system bin directory) from
#           _TEXT_FILTERS: programs that pass text on and never run it
#   quoted: [LEAD (;|&&) ]... git commit|tag ... "$(cat <<[-]'DELIM'
#           [LEAD (;|&&) ]... gh pr|issue|release ... "$(cat <<[-]'DELIM'
#           closed by a line starting `)"`
#
# In the reader command and TAIL, words are plain characters, simple quoted
# literals, or a variable (and prefix `NAME=v` assignments before the reader
# may also hold a read-only pointer substitution): no other command
# substitution, single `&`, parenthesis, brace or backslash anywhere on the
# line, and no pipe except into a FILTER (`|&` counts as a pipe there).
# Redirections in the plain form may hold an `&` only as `>&T`, `N>&T`,
# `&>T` or `&>>T`, T a plain word: never a lone `&` and never `>(...)`. A
# pipe directly feeding the reader, into anything not a FILTER (a shell,
# `sed`, `xargs`, a quoted or computed name), `||`, or a lone `&` after the
# heredoc leaves the body to be read as shell text. No earlier line — and no
# text before the heredoc on the same line — may open a compound command or
# change what a name or a stream means (`exec`, `eval`, `alias`, `trap`, a
# function, or `source` from `<`/`/dev/`).
# Unrolled double-quoted loops: `$[A-Za-z_]` consumes only `$` and the first
# identifier character (remaining `[A-Za-z0-9_]` belong to `[^"$`\\]*`), so no
# two alternatives can partition the same characters on a failing suffix.
_SIMPLE_DQUOTE = (
    r'"[^"$`\\]*(?:(?:\$[A-Za-z_]|\$\{[A-Za-z_][A-Za-z0-9_]*\})[^"$`\\]*)*"'
)
_SIMPLE_WORD_RX = re.compile(
    rf"'[^']*'|{_SIMPLE_DQUOTE}|\$[A-Za-z_][A-Za-z0-9_]*|\$\{{[A-Za-z_][A-Za-z0-9_]*\}}"
)
# A plain path argument for a read-only substitution: never begins with `-`
# (preventing option injection such as GNU `sed -e`), and contains no
# expansions, escapes, or shell metacharacters.
_SAFE_PATH_ARG = (
    r"""(?:[A-Za-z0-9_./~][A-Za-z0-9_./:@%+~-]*"""
    r"""|'[A-Za-z0-9_./~][^'\n]*'"""
    r"""|"[A-Za-z0-9_./~][^"$`\\\n]*")"""
)
# Read-only command substitutions common in Mycelium helper prefixes
# (`P=$(cat .mycelium/plugin-root)`, `ROOT=$(pwd)`): none invokes a shell,
# accepts flag payloads, or launches a background job.
_SAFE_SUBST = (
    r"\$\([ \t]*(?:"
    rf"(?:/bin/|/usr/bin/)?cat[ \t]+(?:--[ \t]+)?{_SAFE_PATH_ARG}"
    rf"|(?:/bin/|/usr/bin/)?sed[ \t]+-n[ \t]+(?:'1p'|\"1p\"|1p)[ \t]+{_SAFE_PATH_ARG}"
    rf"|(?:/bin/|/usr/bin/)?head[ \t]+(?:-n[ \t]*1|-1)[ \t]+{_SAFE_PATH_ARG}"
    r"|pwd(?:[ \t]+-[PL])?"
    r"|git[ \t]+rev-parse[ \t]+--show-toplevel"
    r")[ \t]*\)"
)
_SAFE_DQUOTE = (
    r'"[^"$`\\]*(?:(?:\$[A-Za-z_]|\$\{[A-Za-z_][A-Za-z0-9_]*\}|'
    + _SAFE_SUBST
    + r')[^"$`\\]*)*"'
)
_SAFE_SUBST_WORD_RX = re.compile(
    rf"'[^']*'|{_SAFE_DQUOTE}|\$[A-Za-z_][A-Za-z0-9_]*|\$\{{[A-Za-z_][A-Za-z0-9_]*\}}|{_SAFE_SUBST}"
)
_PREFIX_VAL_PLAIN = r"[A-Za-z0-9_./=,:@%+~-]*"
_PREFIX_VAL_SPECIAL = (
    rf"(?:'[^']*'|{_SAFE_DQUOTE}|\$[A-Za-z_]|\$\{{[A-Za-z_][A-Za-z0-9_]*\}}|{_SAFE_SUBST})"
)
_PREFIX_ASSIGN_RX = re.compile(
    rf"[ \t]*[A-Za-z_][A-Za-z0-9_]*={_PREFIX_VAL_PLAIN}(?:{_PREFIX_VAL_SPECIAL}{_PREFIX_VAL_PLAIN})*[ \t]+"
)
_TOP_LIST_SEP_RX = re.compile(r";|&&")
_LEADING_LIST_SEP_RX = re.compile(r";|&&|\|\|")
_TOP_PIPE_SEP_RX = re.compile(r"(?<!\|)\|(?!\|)&?")
# Print-only `sed -n '<range>p'` pipe stage: strict allowlist of system `sed`
# with `-n` and a single literal numeric print range (no `-e`, `-f`, `-i`,
# `e`/`w` commands, extra args, redirections, or shell expansions).
_SED_PRINT_RANGE_STAGE_RX = re.compile(
    r"[ \t]*(?:(?:/bin|/usr/bin|/usr/local/bin|/opt/homebrew/bin)/)?sed"
    r"[ \t]+-n[ \t]+"
    r"(?:'[0-9]+(?:,(?:[0-9]+|\$))?p'"
    r'|"[0-9]+(?:,[0-9]+)?p"'
    r"|[0-9]+(?:,[0-9]+)?p)"
    r"[ \t]*"
)
_FOR_HEADER_RX = re.compile(
    r"^[ \t]*for[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]+in[ \t]+([^ \t\r\n][^\r\n]*)$"
)
_DO_PREFIX_RX = re.compile(r"^[ \t]*do[ \t]+")
_PLAIN_BRACE_LIST_RX = re.compile(
    r"\{[A-Za-z0-9_./:@%+~*-]+(?:,[A-Za-z0-9_./:@%+~*-]+)+\}"
)
_FOR_WORDS_RX = re.compile(r"[ \tA-Za-z0-9_./=,:@%+~*?\x00-]+")
_DANGEROUS_LOOP_VARS = frozenset({
    "PATH", "IFS", "ENV", "BASH_ENV", "FPATH", "CDPATH", "PYTHONPATH",
    "PYTHONSTARTUP", "PYTHONHOME", "SHELLOPTS", "BASHOPTS", "PROMPT_COMMAND",
    "PS4", "ZDOTDIR", "HOME", "SHELL", "TMPDIR", "POSIXLY_CORRECT",
    "GLOBIGNORE", "HISTFILE", "MAILPATH", "EXECIGNORE", "FUNCNEST",
    "PERL5OPT", "PERL5LIB", "RUBYOPT", "NODE_OPTIONS", "CLASSPATH",
    "PAGER",
    "path", "fpath", "cdpath", "mailpath",
})
_DANGEROUS_LOOP_VAR_PREFIXES = (
    "BASH_", "LD_", "DYLD_", "PYTHON", "R_PROFILE", "R_ENVIRON", "ZSH_", "GIT_",
)
_PREFIX_WRAPPER_COMMANDS = frozenset({
    "env", "command", "builtin", "nice", "noglob", "nocorrect", "-",
})
_FOR_BODY_DISALLOWED_COMMANDS = frozenset({
    "set", "shopt", "setopt", "unsetopt", "unset", "export", "declare",
    "typeset", "local", "readonly", "enable", "disable", "emulate",
    "autoload", "unfunction", "unalias", "builtin", "command", "env",
    "nice", "source", ".",
    "cd", "pushd", "popd", "printf", "noglob", "nocorrect", "-",
    "read", "getopts", "mapfile", "readarray", "functions", "zmodload",
    "fc", "integer", "float", "vared", "bind", "bindkey",
})
_PLAIN_TEXT = r"[ \tA-Za-z0-9_./=,:@%+~>\x00-]"  # \x00 stands for a simple word
_LEADING_PLAIN_TEXT = r"[ \tA-Za-z0-9_./=,:@%+~>*?\x00-]"
_PLAIN_LIST_RX = re.compile(rf"(?:{_PLAIN_TEXT}|;|&&)*")
# A redirection whose operator holds an `&` but starts no job (`2>&1`,
# `>&2`, `&>log`, `&>>log`); it reads as `>`. The operator must reach a
# plain target word, so `& >x`, `&>(sh)`, `>& >(sh)` and a lone `&` keep
# their `&` and are refused.
_AMPERSAND_REDIRECT_RX = re.compile(r"(?:>&|&>>?)(?=[ \t]*[A-Za-z0-9_./=,:@%+~\x00-])")
_PIPE_STAGE_RX = re.compile(rf"{_PLAIN_TEXT}*")
_LEADING_STAGE_RX = re.compile(rf"{_LEADING_PLAIN_TEXT}*")
# Programs that only pass text on: none runs its input or a program named
# in its arguments, except through the options listed below. Not sed, awk,
# perl, xargs, env, sudo, time, less or more (`!cmd`), or any shell.
_TEXT_FILTERS = frozenset({
    "head", "tail", "grep", "egrep", "fgrep", "rg", "tee", "sort", "uniq", "wc",
    "cat", "cut", "tr", "nl", "column", "fold", "jq", "tac", "rev",
})
_TEXT_FILTER_DIRS = frozenset({"", "/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"})
# Options through which a filter runs a program (`sort --compress-program`,
# accepted abbreviated down to `--co`; `rg --pre`). A quoted or variable
# word could spell one, so such a filter takes none.
_FILTER_PROGRAM_OPTIONS = {"sort": "--co", "rg": "--pre"}
_HEREDOC_OPERATOR_RX = re.compile(
    r"<<-?[ \t]*(?:(?P<q>['\"])(?P<quoted>[A-Za-z_][A-Za-z0-9_]*)(?P=q)"
    r"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))")
_ENCLOSING_WORDS = (r"if|then|elif|else|fi|for|while|until|do|done|case|esac|select|repeat"
                    r"|function|coproc|\{|\}")
# Words an opener line may not hold: compound commands, and commands that
# run their arguments.
_COMPOUND_WORD_RX = re.compile(
    rf"(?<![^\s;&|()])(?:{_ENCLOSING_WORDS}|time|eval|exec|hash|!)(?=[\s;&|()<>]|$)")
# Shell text on an earlier line (or before `<<` on the same line) after which
# no body is skipped: a compound command whose output may go on to a shell
# (`{ cat <<EOF ...; } | sh`), or a change to what `cat` or a stream means
# (`exec > >(sh)`, `exec> >(sh)`, `cat() { sh; }`, `alias`, `hash -p`).
_POISON_RX = re.compile(
    rf"(?<![^\s;&|()`])(?:{_ENCLOSING_WORDS}|exec|eval|alias|trap|hash)(?=[\s;&|()`<>]|$)"
    r"|\([ \t]*\)")
_POISON_SEP_RX = re.compile(r"[\n;&|]")
_SOURCE_WORD_RX = re.compile(r"(?<![^\s()`])(?:source|\.)(?=[ \t<>])")
# A later line invoking a local shell, `source`/`.`, `eval`, or `exec` may run
# a file just written by `cat` or `tee` (even without a `.sh` suffix/shebang).
_LATER_SHELL_RX = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:(?:ba|z|da|k|c|tc|fi)?sh|source|eval|exec)(?=[\s;&|()`<>]|$)"
    r"|(?:^|[;&|()`]|(?<![^\s;&|()`])(?:if|while|until|then|do|else|elif|!|builtin|command|time|noglob|nocorrect|\{)(?:[ \t]+-[A-Za-z-]*)*)[ \t]*\.(?=[ \t])"
)
_REDIRECT_OP_RX = re.compile(r"^[0-9]*>>?$")
_REDIRECT_ATTACHED_RX = re.compile(r"^[0-9]*>>?.+")
_STRICT_ATTACHED_OUTPUT_REDIR_RX = re.compile(
    r"^(?:[0-9]*>>?|&>>?)(?P<target>[^&!|<>()]+)$"
)
_INPUT_REDIR_OP_RX = re.compile(r"^[0-9]*(?:<<<|<<-?|<>|<&|<)$")
_STRICT_ATTACHED_INPUT_REDIR_RX = re.compile(r"^[0-9]*<[^&!|<>()]+$")
_SAFE_TRAILING_PY_FLAGS = frozenset({"-u", "-B", "-E", "-s", "-S", "-O", "-OO"})
_TEMP_REDIRECT_DISALLOWED_BASENAMES = frozenset({
    "python", "python3", "bash", "sh", "zsh", "dash", "ksh", "git",
    "uv", "poetry", "pixi", "mkdir", "env", "Rscript", "R",
})


def _redir_operand_is_plain(tok: str) -> bool:
    """True when a 2-token redirection operand contains no chained
    redirection or pipeline/subshell metacharacters (e.g. rejects
    ``> /dev/null>``)."""
    return bool(tok) and not any(ch in tok for ch in "<>&|()")


def _parse_output_redir_token(tok: str) -> tuple[str, str | None]:
    """Classify one shell token's output-redirection role strictly:

    - ``("none", None)``: no ``>`` in token
    - ``("dup", None)``: exact stdout/stderr fd duplication (``2>&1``, ``1>&2``, ``>&1``, ``>&2``)
    - ``("op", None)``: exact 2-token output redirect operator (``>``, ``>>``, ``N>``, ``N>>``, ``&>``, ``&>>``)
    - ``("attached", target)``: exact 1-token attached output redirect with non-operator target (e.g. ``>/tmp/tc``, ``&>/tmp/log``)
    - ``("unknown", None)``: any other ``>`` token (such as ``9>&``, ``>&``, ``>!``, ``&>!``, ``&>>!``, ``>>&``, ``&>(sh)``) — callers fail closed.
    """
    if ">" not in tok:
        return ("none", None)
    if tok in ("2>&1", "1>&2", ">&1", ">&2"):
        return ("dup", None)
    if _REDIRECT_OP_RX.fullmatch(tok) or tok in ("&>", "&>>"):
        return ("op", None)
    m = _STRICT_ATTACHED_OUTPUT_REDIR_RX.fullmatch(tok)
    if m is not None:
        target = m.group("target")
        if "(" not in target and ")" not in target:
            return ("attached", target)
    return ("unknown", None)


def _has_poison(text: str) -> bool:
    """True when shell text holds a compound command, function definition,
    command/stream rebinding, or `source`/`.` reading from `<`, `/dev/`, or
    `/proc/`. Linear in ``len(text)``."""
    if _POISON_RX.search(text):
        return True
    if "<" in text or "/dev/" in text or "/proc/" in text:
        for segment in _POISON_SEP_RX.split(text):
            if (("<" in segment or "/dev/" in segment or "/proc/" in segment)
                    and _SOURCE_WORD_RX.search(segment)):
                return True
    return False
_ASSIGNMENT_WORD_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_ASSIGNMENT_WORD_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_LATER_CMD_SEP_RX = re.compile(r";|&&|\|\||\|&?|\(|\)")
_BESIDE_DOT_SH_SEP_RX = re.compile(r";|&&|\|\||\|&?")
_LATER_SKIP_WORDS = frozenset({
    "{", "if", "while", "until",
    "then", "do", "else", "elif", "!", "time", "env", "command", "builtin",
    "nice", "noglob", "nocorrect", "-", "sudo", "nohup", "exec",
})
_SAFE_VAR_PATH_CMD_RX = re.compile(
    r"^(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})(?:/[A-Za-z0-9_.-]+)+$"
)
_COMPUTED_CMD_CHARS = frozenset("\"'\\`$")
_SCRIPT_READER_RX = re.compile(r"python[0-9.]*|Rscript|R")
# Safe single-letter Python options that take no argument and never execute
# inline code or load a module (excludes -c, -m, -W, -X, -i, -P, -d, -h, -V).
_PYTHON_SAFE_SHORT_FLAG_CHARS = frozenset("uBIsSEOqbv")
# R / Rscript options that take no value and no program.
_R_SCRIPT_READER_FLAGS = frozenset({
    "-", "-q", "-s", "--vanilla", "--no-save", "--no-restore", "--no-echo",
    "--quiet", "--slave", "--no-environ", "--no-site-file", "--no-init-file",
})
_SHELL_WORD_RX = re.compile(
    r"(?:ba|z|da|k|c|tc|fi)?sh|ssh|su|sudo|doas|docker|podman|kubectl|srun|salloc|at|batch"
    r"|crontab|parallel|xargs|expect|tmux|screen|nohup|setsid|sbatch|qsub|bsub|nsenter"
    r"|chroot|script|watch|timeout")
_SUBSTITUTION_CALLER_RX = re.compile(
    r"git[ \t]+(?:commit|tag)(?=[ \t])|gh[ \t]+(?:pr|issue|release)(?=[ \t])")
_BODY_EXPANSION_RX = re.compile(r"`|\$[({]")
# A body stored as a shell script may be run by a later line (`bash run.sh`,
# `./job`): its `&` then starts a job from this same command.
_SHELL_SCRIPT_NAME_RX = re.compile(
    r"\.(?:sh|bash|zsh|ksh|csh|command|slurm|sbatch|pbs|sge|lsf|job)(?![A-Za-z0-9_])")
_SHELL_SHEBANG_RX = re.compile(r"#![^\n]*(?<![A-Za-z0-9_])(?:ba|z|da|k|c|tc)?sh(?![A-Za-z0-9_])")


def _plain_command(text: str) -> list[str] | None:
    """The raw words of the last command in ``text`` (simple words already
    replaced) when ``text`` is a `;`/`&&` list of plain commands with no
    compound command, leading redirection, or shell/launcher word; None
    otherwise."""
    if not _PLAIN_LIST_RX.fullmatch(text) or _COMPOUND_WORD_RX.search(text):
        return None
    raw_words = re.split(r";|&&", text)[-1].split()
    idx = 0
    while (idx < len(raw_words)
           and _ASSIGNMENT_WORD_RX.match(raw_words[idx])
           and ">" not in raw_words[idx]):
        idx += 1
    words = raw_words[idx:]
    if words and (">" in words[0] or "\0" in os.path.basename(words[0])):
        return None
    if any(
        _SHELL_WORD_RX.fullmatch(os.path.basename(word))
        for word in words
        if not (_ASSIGNMENT_WORD_RX.match(word) and ">" not in word)
    ):
        return None
    return words


def _script_reader_flag_safe(word: str, family: str) -> bool:
    """True when option token ``word`` is a safe no-arg flag for the named
    script interpreter family (`"python"` or `"r"`)."""
    if family == "python":
        if word == "-":
            return True
        return (
            len(word) >= 2
            and word[0] == "-"
            and word[1] != "-"
            and all(ch in _PYTHON_SAFE_SHORT_FLAG_CHARS for ch in word[1:])
        )
    if family == "r":
        return word in _R_SCRIPT_READER_FLAGS
    return False


def _script_reader_args_safe(args: list[str], *, family: str) -> bool:
    """True when every non-redirection token in a script interpreter's argv is
    an allowlisted flag for ``family`` or a plain non-option operand (no
    quoted/variable token that could spell `-c`/`-e`)."""
    idx = 0
    while idx < len(args):
        word = args[idx]
        if _REDIRECT_OP_RX.fullmatch(word):
            if idx + 1 >= len(args):
                return False
            idx += 2
            continue
        if _REDIRECT_ATTACHED_RX.fullmatch(word):
            idx += 1
            continue
        if "\0" in word or ">" in word:
            return False
        if word.startswith("-") and not _script_reader_flag_safe(word, family):
            return False
        idx += 1
    return True


def _reader_kind(words: list[str]) -> str | None:
    """`'data'` for `cat`/`tee`, `'python'` or `'r'` for a script interpreter
    reading its program or input from the heredoc (not one given a program in
    its options), or None otherwise."""
    idx = 0
    if (
        idx < len(words)
        and ">" not in words[idx]
        and "\0" not in words[idx]
        and not words[idx].startswith("-")
    ):
        first_name = os.path.basename(words[idx])
        if first_name == "env":
            idx += 1
            if idx < len(words) and words[idx].startswith("-"):
                return None
            while (idx < len(words)
                   and _ASSIGNMENT_WORD_RX.match(words[idx])
                   and ">" not in words[idx]):
                idx += 1
        elif (idx + 1 < len(words)
              and first_name in ("uv", "poetry", "pixi")
              and words[idx + 1] == "run"):
            idx += 2
    if idx >= len(words):
        return None
    cmd = words[idx]
    if ">" in cmd or "\0" in cmd or cmd.startswith("-"):
        return None
    name = os.path.basename(cmd)
    if name in ("cat", "tee"):
        return "data"
    if _SCRIPT_READER_RX.fullmatch(name) is not None:
        family = "python" if name.startswith("python") else "r"
        if _script_reader_args_safe(words[idx + 1:], family=family):
            return family
    return None


class _ListSegment(NamedTuple):
    raw: str
    top: str
    masked: str
    sep_after: str | None


def _is_dangerous_env_var(name: str) -> bool:
    return name in _DANGEROUS_LOOP_VARS or name.startswith(_DANGEROUS_LOOP_VAR_PREFIXES)


def _split_pipe_stages(raw: str, top: str) -> list[str]:
    """Split ``raw`` at top-level unquoted ``|`` and ``|&`` separators found
    in ``top`` (never splitting ``||`` or pipes inside quotes/substitutions)."""
    stages: list[str] = []
    start = 0
    for sep in _TOP_PIPE_SEP_RX.finditer(top):
        stages.append(raw[start : sep.start()])
        start = sep.end()
    stages.append(raw[start:])
    return stages


def _valid_filter_stages(
    raw_stages: list[str],
    *,
    word_rx: re.Pattern[str] = _SIMPLE_WORD_RX,
    allow_sed_print: bool = False,
) -> bool:
    """True when every pipe stage is a bare command from _TEXT_FILTERS (or,
    when ``allow_sed_print`` is True on leading statements before `<<`, a
    strict print-only `sed -n '<range>p'` stage) with no program-running
    option or computed command name."""
    for raw_stage in raw_stages:
        if allow_sed_print and _SED_PRINT_RANGE_STAGE_RX.fullmatch(raw_stage) is not None:
            continue
        stage = _AMPERSAND_REDIRECT_RX.sub(">", word_rx.sub("\0", raw_stage))
        words = stage.split()
        if not _PIPE_STAGE_RX.fullmatch(stage) or not words or "\0" in words[0]:
            return False
        name = os.path.basename(words[0])
        if name not in _TEXT_FILTERS or os.path.dirname(words[0]) not in _TEXT_FILTER_DIRS:
            return False
        option = _FILTER_PROGRAM_OPTIONS.get(name)
        if option and any("\0" in word or word.startswith(option) for word in words[1:]):
            return False
    return True


def _valid_leading_statement(
    raw_stmt: str,
    top_stmt: str,
    *,
    allow_source: bool = True,
    in_for_body: bool = False,
) -> bool:
    """True when one leading statement before `;` or `&&` on a heredoc
    opener line (or inside a safe closed `for` loop) is a plain assignment
    or non-shell command (allowing globs, safe read-only pointer
    substitutions, and pipes into _TEXT_FILTERS or print-only `sed -n`)."""
    if "\0" in raw_stmt:
        return False
    raw_first, *raw_stages = _split_pipe_stages(raw_stmt, top_stmt)
    first = _AMPERSAND_REDIRECT_RX.sub(">", _SAFE_SUBST_WORD_RX.sub("\0", raw_first))
    if not first.strip(" \t") or _COMPOUND_WORD_RX.search(first):
        return False
    if not _LEADING_STAGE_RX.fullmatch(first):
        return False
    raw_words = first.split()
    idx = 0
    while idx < len(raw_words):
        word = raw_words[idx]
        if _SHELL_ASSIGNMENT_WORD_RX.match(word) and ">" not in word:
            if in_for_body and _is_dangerous_env_var(word.split("=", 1)[0].rstrip("+")):
                return False
            idx += 1
            continue
        if "\0" in word or ">" in word:
            return False
        name = os.path.basename(word)
        if in_for_body and (word == "-" or name in _FOR_BODY_DISALLOWED_COMMANDS):
            return False
        if word == "-" or name in _PREFIX_WRAPPER_COMMANDS:
            idx += 1
            if idx < len(raw_words) and raw_words[idx].startswith("-"):
                return False
            continue
        if _SHELL_WORD_RX.fullmatch(name):
            return False
        if name in ("source", "."):
            if not allow_source:
                return False
            if any(
                "\0" in arg or "*" in arg or "?" in arg or "/proc/" in arg
                for arg in raw_words[idx + 1:]
            ):
                return False
        break
    return _valid_filter_stages(
        raw_stages, word_rx=_SAFE_SUBST_WORD_RX, allow_sed_print=True
    )


def _split_top_list(
    raw: str, top: str, masked: str, *, allow_or: bool = False
) -> list[_ListSegment]:
    """Split ``raw``, ``top``, and ``masked`` at top-level `;` and `&&`
    separators (and `||` only when ``allow_or=True`` for proven interpreter
    heredocs) found by `read_shell`."""
    sep_rx = _LEADING_LIST_SEP_RX if allow_or else _TOP_LIST_SEP_RX
    segments: list[_ListSegment] = []
    start = 0
    for sep in sep_rx.finditer(top):
        segments.append(_ListSegment(
            raw[start : sep.start()],
            top[start : sep.start()],
            masked[start : sep.start()],
            sep.group(),
        ))
        start = sep.end()
    segments.append(_ListSegment(raw[start:], top[start:], masked[start:], None))
    return segments


def _valid_for_words(raw_words: str, masked_words: str) -> bool:
    if "\0" in raw_words or not raw_words.strip(" \t"):
        return False
    if _has_poison(masked_words):
        return False
    cleaned = _PLAIN_BRACE_LIST_RX.sub("\0", _SAFE_SUBST_WORD_RX.sub("\0", raw_words))
    return _FOR_WORDS_RX.fullmatch(cleaned) is not None


def _consume_safe_for_unit(
    segments: list[_ListSegment],
    start: int,
) -> int | None:
    """If ``segments[start:]`` begins with a strictly closed single-line
    read-only ``for NAME in <safe-words>; do <safe-leading-stmts>; done``
    unit, return the index of the first segment after ``done``; else None."""
    header = segments[start]
    if header.sep_after != ";":
        return None
    raw_m = _FOR_HEADER_RX.fullmatch(header.raw)
    top_m = _FOR_HEADER_RX.fullmatch(header.top)
    if (
        raw_m is None
        or top_m is None
        or raw_m.group(1) != top_m.group(1)
        or raw_m.start(2) != top_m.start(2)
    ):
        return None
    if _is_dangerous_env_var(raw_m.group(1)):
        return None
    raw_words = raw_m.group(2)
    masked_words = header.masked[raw_m.start(2) : raw_m.end(2)]
    if not _valid_for_words(raw_words, masked_words):
        return None
    do_idx = start + 1
    if do_idx >= len(segments):
        return None
    first_seg = segments[do_idx]
    raw_do = _DO_PREFIX_RX.match(first_seg.raw)
    top_do = _DO_PREFIX_RX.match(first_seg.top)
    if raw_do is None or top_do is None or raw_do.end() != top_do.end():
        return None
    offset = raw_do.end()
    raw_first_body = first_seg.raw[offset:]
    top_first_body = first_seg.top[offset:]
    masked_first_body = first_seg.masked[offset:]
    if _has_poison(masked_first_body) or not _valid_leading_statement(
        raw_first_body, top_first_body, allow_source=False, in_for_body=True
    ):
        return None
    idx = do_idx + 1
    while idx < len(segments):
        seg = segments[idx]
        if seg.top.strip(" \t") == "done" and seg.raw.strip(" \t") == "done":
            if segments[idx - 1].sep_after != ";" or seg.sep_after == "||":
                return None
            return idx + 1
        if _has_poison(seg.masked) or not _valid_leading_statement(
            seg.raw, seg.top, allow_source=False, in_for_body=True
        ):
            return None
        idx += 1
    return None


def _validate_leading_segments(
    segments: list[_ListSegment],
    *,
    require_valid_commands: bool,
    forbid_state_mutation: bool = False,
) -> bool:
    """Validate a sequence of top-level `;`/`&&` segments, allowing strictly
    closed safe `for ...; do ...; done` units alongside plain non-poisoned
    statements. When ``require_valid_commands`` is True, every non-`for`
    segment must also satisfy `_valid_leading_statement`. When
    ``forbid_state_mutation`` is True, non-empty non-`for` segments must also
    not mutate shell state or options."""
    idx = 0
    while idx < len(segments):
        seg = segments[idx]
        if _FOR_HEADER_RX.fullmatch(seg.top) is not None:
            after = _consume_safe_for_unit(segments, idx)
            if after is None:
                return False
            idx = after
            continue
        if _has_poison(seg.masked):
            return False
        if forbid_state_mutation:
            if seg.raw.strip(" \t") and not _valid_leading_statement(
                seg.raw, seg.top, allow_source=False, in_for_body=True
            ):
                return False
        elif require_valid_commands and not _valid_leading_statement(seg.raw, seg.top):
            return False
        idx += 1
    return True


def _line_poison_is_only_safe_for(
    number: int,
    reading: ShellReading,
    *,
    opened_count: int,
) -> bool:
    """True when all poison tokens on line ``number`` belong exclusively to
    validated safe closed single-line `for ...; do ...; done` units (and if
    the line opens a single heredoc, strictly before `<<` with no poison or
    shell-state mutation in the final command or tail)."""
    raw_line = reading.lines[number]
    masked_line = reading.masked[number]
    top_line = reading.top[number]
    if (
        masked_line is None
        or top_line is None
        or reading.open_at_start[number]
        or raw_line.endswith("\\")
    ):
        return False
    if opened_count == 0:
        if number + 1 < len(reading.lines) and reading.open_at_start[number + 1]:
            return False
        segments = _split_top_list(raw_line, top_line, masked_line)
        return _validate_leading_segments(
            segments, require_valid_commands=False, forbid_state_mutation=True
        )
    if opened_count != 1:
        return False
    operator = _HEREDOC_OPERATOR_RX.search(masked_line)
    if operator is None:
        return False
    raw_tail = raw_line[operator.end():]
    top_tail = top_line[operator.end():]
    masked_tail = masked_line[operator.end():]
    if _has_poison(masked_tail):
        return False
    if raw_tail.strip(" \t"):
        if not _plain_tail(raw_tail, top_tail=top_tail, forbid_state_mutation=True):
            return False
    segments = _split_top_list(
        raw_line[: operator.start()],
        top_line[: operator.start()],
        masked_line[: operator.start()],
    )
    leading, final = segments[:-1], segments[-1]
    if (leading and leading[-1].sep_after == "||") or _has_poison(final.masked):
        return False
    return _validate_leading_segments(leading, require_valid_commands=True)


def _strip_prefix_assignments(text: str) -> str:
    """Strip leading `NAME=<simple-or-safe-subst>` assignments before a reader
    command in one linear scan."""
    pos = 0
    while True:
        matched = _PREFIX_ASSIGN_RX.match(text, pos)
        if matched is None:
            break
        pos = matched.end()
    return text[pos:]


def _tail_statement_safe(stmt: str, *, forbid_state_mutation: bool = False) -> bool:
    """True when one `;`/`&&` statement after a heredoc pipeline on the opener
    line does not invoke a shell, launcher, `source`/`.`, compound/rebinding
    command, or computed command (and, when ``forbid_state_mutation`` is True,
    does not mutate shell state/env/cwd)."""
    raw_words = stmt.split()
    idx = 0
    while idx < len(raw_words):
        word = raw_words[idx]
        if _SHELL_ASSIGNMENT_WORD_RX.match(word) and ">" not in word:
            if forbid_state_mutation and _is_dangerous_env_var(
                word.split("=", 1)[0].rstrip("+")
            ):
                return False
            idx += 1
            continue
        if "\0" in word or ">" in word:
            return False
        if _COMPOUND_WORD_RX.fullmatch(word):
            return False
        name = os.path.basename(word)
        if forbid_state_mutation and (
            word == "-" or name in _FOR_BODY_DISALLOWED_COMMANDS
        ):
            return False
        if word == "-" or name in _PREFIX_WRAPPER_COMMANDS:
            idx += 1
            if idx < len(raw_words) and raw_words[idx].startswith("-"):
                return False
            continue
        if _SHELL_WORD_RX.fullmatch(name) or name in ("source", ".", "eval", "exec", "hash"):
            return False
        break
    return True


def _plain_tail(
    tail: str,
    *,
    top_tail: str | None = None,
    script_reader: str | None = None,
    forbid_state_mutation: bool = False,
) -> bool:
    """True when the opener line's text after the heredoc operator is the
    TAIL of the plain form: words and redirections, then pipes into text
    filters only, then an optional `;`/`&&` list of plain non-shell commands."""
    if "\0" in tail:
        return False
    if top_tail is None:
        tail_reading = read_shell(tail)
        if (
            tail_reading.uncertain
            or tail_reading.unterminated
            or len(tail_reading.top) != 1
            or tail_reading.top[0] is None
        ):
            return False
        top_tail = tail_reading.top[0]
    later = _TOP_LIST_SEP_RX.search(top_tail)
    if later is None:
        raw_pipeline, top_pipeline, raw_rest = tail, top_tail, ""
    else:
        raw_pipeline = tail[: later.start()]
        top_pipeline = top_tail[: later.start()]
        raw_rest = tail[later.end():]
    rest = _AMPERSAND_REDIRECT_RX.sub(">", _SIMPLE_WORD_RX.sub("\0", raw_rest))
    if not _PLAIN_LIST_RX.fullmatch(rest):
        return False
    if rest and not all(
        _tail_statement_safe(stmt, forbid_state_mutation=forbid_state_mutation)
        for stmt in _TOP_LIST_SEP_RX.split(rest)
    ):
        return False
    raw_first, *raw_stages = _split_pipe_stages(raw_pipeline, top_pipeline)
    first = _AMPERSAND_REDIRECT_RX.sub(">", _SIMPLE_WORD_RX.sub("\0", raw_first))
    if not _PIPE_STAGE_RX.fullmatch(first):
        return False
    if script_reader is not None and not _script_reader_args_safe(
        first.split(), family=script_reader
    ):
        return False
    return _valid_filter_stages(raw_stages, word_rx=_SIMPLE_WORD_RX)


def _split_top_tokens(raw_seg: str, top_seg: str) -> list[str]:
    """Split ``raw_seg`` into shell words at top-level unquoted whitespace,
    stopping before any top-level `#` comment."""
    tokens: list[str] = []
    length = len(raw_seg)
    idx = 0
    while idx < length:
        while idx < length and raw_seg[idx] in " \t" and top_seg[idx] in " \t":
            idx += 1
        if idx >= length:
            break
        if raw_seg[idx] == "#" and top_seg[idx] == " ":
            break
        start = idx
        while idx < length and not (raw_seg[idx] in " \t" and top_seg[idx] in " \t"):
            idx += 1
        tokens.append(raw_seg[start:idx])
    return tokens


def _segment_has_computed_command(tokens: list[str]) -> bool:
    """True when the command word of a statement segment is quoted, escaped,
    or expanded (such as `"$SHELL" worker`, `$SH worker`, `'sh' worker`,
    `\\sh worker`), excluding plain unquoted `$VAR/non_shell` paths."""
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if re.match(r"^(?:[0-9]*>|&>)", tok):
            out_kind, _ = _parse_output_redir_token(tok)
            if out_kind == "op":
                if idx + 1 >= len(tokens) or not _redir_operand_is_plain(tokens[idx + 1]):
                    return True
                idx += 2
                continue
            if out_kind in ("dup", "attached"):
                idx += 1
                continue
            return True
        if re.match(r"^[0-9]*<", tok):
            if _INPUT_REDIR_OP_RX.fullmatch(tok):
                if idx + 1 >= len(tokens) or not _redir_operand_is_plain(tokens[idx + 1]):
                    return True
                idx += 2
                continue
            if _STRICT_ATTACHED_INPUT_REDIR_RX.fullmatch(tok):
                idx += 1
                continue
            return True
        if _SHELL_ASSIGNMENT_WORD_RX.match(tok) and ">" not in tok and "<" not in tok:
            idx += 1
            continue
        if tok in _LATER_SKIP_WORDS or os.path.basename(tok) in (
            "env", "command", "builtin", "nice", "sudo", "nohup",
        ):
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] != "-":
                flag = tokens[idx]
                if any(ch in _COMPUTED_CMD_CHARS for ch in flag):
                    return True
                idx += 1
                if flag in ("-u", "-C", "-S"):
                    if idx < len(tokens) and any(
                        ch in _COMPUTED_CMD_CHARS for ch in tokens[idx]
                    ):
                        return True
                    idx += 1
            continue
        if any(ch in _COMPUTED_CMD_CHARS for ch in tok):
            if _SAFE_VAR_PATH_CMD_RX.fullmatch(tok) is not None:
                return _SHELL_WORD_RX.fullmatch(os.path.basename(tok)) is not None
            return True
        return False
    return False


def _line_has_computed_command(raw_line: str, top_line: str) -> bool:
    """True when any top-level statement or pipeline stage on ``raw_line``
    invokes a quoted, escaped, or computed command word."""
    start = 0
    for sep in _LATER_CMD_SEP_RX.finditer(top_line):
        tokens = _split_top_tokens(
            raw_line[start : sep.start()], top_line[start : sep.start()]
        )
        if _segment_has_computed_command(tokens):
            return True
        start = sep.end()
    tokens = _split_top_tokens(raw_line[start:], top_line[start:])
    return _segment_has_computed_command(tokens)


_SAFE_NON_SHELL_EXTS = frozenset({
    ".py", ".r", ".yaml", ".yml", ".json", ".md", ".txt", ".csv", ".tsv",
    ".toml", ".tex", ".html", ".css", ".svg", ".ini", ".cfg", ".bib",
    ".qmd", ".rmd", ".sql", ".lock",
})
_DOT_SH_EXTS = frozenset({".sh", ".bash"})
_SAFE_NON_SHELL_REDIR_EXTS = _SAFE_NON_SHELL_EXTS | frozenset({".log", ".out", ".err"})
_PLAIN_SHELL_BIN_RX = re.compile(
    r"^(?:(?:/bin|/usr/bin|/usr/local/bin|/opt/homebrew/bin)/)?(?:ba|da|k|z)?sh$"
)
_SAFE_VAR_TOKEN_RX = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})")
_ANY_SOURCE_CMD_RX = re.compile(r"(?<![^\s;&|()`])(?:source|\.)(?=[ \t<>])")
_READONLY_BESIDE_DOT_SH_CMDS = frozenset({
    "ls", "pwd", "wc", "head", "tail", "cat", "grep", "egrep", "fgrep",
    "diff", "stat", "file", "du", "df", "echo", "date", "uname", "which",
    "pytest", "scilintr",
    "cut", "tr", "nl", "shasum", "sha256sum", "md5sum", "md5",
    "basename", "dirname", "cmp", "comm", "fold", "expand", "unexpand",
    "od", "hexdump", "strings", "seq",
})
_SAFE_SUBST_ASSIGN_RX = re.compile(
    rf"^[A-Za-z_][A-Za-z0-9_]*=(?:{_SAFE_SUBST}|\"{_SAFE_SUBST}\")$"
)
_READONLY_GIT_SUBCMDS = frozenset({
    "status", "diff", "log", "rev-parse", "show", "branch",
})
_READONLY_GIT_ZERO_ARG_FLAGS = frozenset({
    "--stat", "--numstat", "--shortstat", "--name-only", "--name-status",
    "--cached", "--staged", "--short", "--porcelain", "--no-index",
    "--quiet", "-q", "-s", "--oneline", "--all", "--list",
})
_SAFE_SET_FLAG_RX = re.compile(r"^-[eux]+$")
_SAFE_SED_PRINT_SCRIPT_RX = re.compile(
    r"^(?:'[0-9]+(?:,[0-9]+)?p'|\"[0-9]+(?:,[0-9]+)?p\"|[0-9]+(?:,[0-9]+)?p)$"
)
_TRUSTED_SYSTEM_BIN_PREFIXES = (
    "/bin/",
    "/usr/bin/",
    "/usr/local/bin/",
    "/opt/homebrew/bin/",
)
_TRUSTED_VENV_BIN_RX = re.compile(r"^(?:\./)?(?:\.?venv|env)/bin/[A-Za-z0-9_.-]+$")


def _trusted_cmd_basename(cmd_raw: str, *, allow_venv: bool = False) -> str | None:
    """Return the basename of ``cmd_raw`` only when ``cmd_raw`` is a bare
    command name (resolved via trusted PATH), a single-level system binary under
    ``_TRUSTED_SYSTEM_BIN_PREFIXES``, or (when ``allow_venv`` is True) a
    single-level local virtualenv binary (``.venv/bin/<name>``). Rejects local
    relative executables like ``./diff`` or ``./python3``."""
    if not cmd_raw or ".." in cmd_raw:
        return None
    if "/" not in cmd_raw:
        return cmd_raw
    for prefix in _TRUSTED_SYSTEM_BIN_PREFIXES:
        if cmd_raw.startswith(prefix):
            tail = cmd_raw[len(prefix) :]
            if tail and "/" not in tail:
                return tail
            return None
    if allow_venv and _TRUSTED_VENV_BIN_RX.fullmatch(cmd_raw) is not None:
        return os.path.basename(cmd_raw)
    return None


def _reader_words_use_trusted_bins(words: list[str], *, allow_venv: bool = True) -> bool:
    """True when the interpreter (and optional `env`/`uv`/`poetry`/`pixi`
    wrapper) in ``words`` resolves only to bare, system, or (when ``allow_venv``
    is True) `.venv/bin/` paths with no dangerous env overrides (`PATH=...`,
    `PYTHONPATH=...`, etc.)."""
    idx = 0
    if idx >= len(words):
        return False
    first_base = _trusted_cmd_basename(words[idx], allow_venv=allow_venv)
    if first_base == "env":
        if _trusted_cmd_basename(words[idx], allow_venv=False) != "env":
            return False
        idx += 1
        if idx < len(words) and words[idx].startswith("-"):
            return False
        while (
            idx < len(words)
            and _ASSIGNMENT_WORD_RX.match(words[idx])
            and ">" not in words[idx]
        ):
            name = words[idx].split("=", 1)[0].rstrip("+")
            if _is_dangerous_env_var(name):
                return False
            idx += 1
    elif (
        idx + 1 < len(words)
        and first_base in ("uv", "poetry", "pixi")
        and words[idx + 1] == "run"
    ):
        idx += 2
    if idx >= len(words):
        return False
    return _trusted_cmd_basename(words[idx], allow_venv=allow_venv) is not None


def _final_opener_has_dangerous_env(final_raw: str, final_top: str) -> bool:
    """True when any leading `NAME=...` assignment before the opener command
    sets a dangerous environment variable (`PATH`, `PYTHONPATH`, `BASH_ENV`, etc.)."""
    pairs = _split_top_token_spans(final_raw, final_top)
    idx = 0
    while idx < len(pairs):
        _raw_tok, top_tok = pairs[idx]
        out_kind, _ = _parse_output_redir_token(top_tok)
        if out_kind == "op":
            idx += 2
            continue
        if out_kind in ("dup", "attached"):
            idx += 1
            continue
        if _SHELL_ASSIGNMENT_WORD_RX.match(top_tok):
            name = top_tok.split("=", 1)[0].rstrip("+")
            if _is_dangerous_env_var(name):
                return True
            idx += 1
            continue
        break
    return False


def _split_top_token_spans(raw_seg: str, top_seg: str) -> list[tuple[str, str]]:
    """Split ``(raw_seg, top_seg)`` into ``(raw_tok, top_tok)`` pairs at
    top-level unquoted whitespace, stopping before any top-level `#` comment."""
    pairs: list[tuple[str, str]] = []
    length = len(raw_seg)
    idx = 0
    while idx < length:
        while idx < length and raw_seg[idx] in " \t" and top_seg[idx] in " \t":
            idx += 1
        if idx >= length:
            break
        if raw_seg[idx] == "#" and top_seg[idx] == " ":
            break
        start = idx
        while idx < length and not (raw_seg[idx] in " \t" and top_seg[idx] in " \t"):
            idx += 1
        pairs.append((raw_seg[start:idx], top_seg[start:idx]))
    return pairs


def _is_safe_path_token(
    tok: str,
    *,
    allow_vars: bool = True,
    allowed_exts: frozenset[str] | None = None,
    require_non_flag: bool = True,
) -> bool:
    """Linear-time check that ``tok`` is a single plain or simply quoted path
    word (no command substitution, globs, escapes, or quote splicing) with an
    optional allowlisted extension."""
    if not tok or any(ch in tok for ch in "\0\r\n`\\<>*?[]();&|"):
        return False
    quote: str | None = None
    if len(tok) >= 2 and tok[0] in ("'", '"') and tok[-1] == tok[0]:
        quote = tok[0]
        inner = tok[1:-1]
    else:
        inner = tok
    if not inner or "'" in inner or '"' in inner:
        return False
    if quote is None and ("{" in inner or "}" in inner):
        return False
    if quote == "'":
        literal_tail = inner
        has_var = False
    else:
        has_var = "$" in inner
        if has_var and (not allow_vars or quote != '"'):
            return False
        pos = 0
        last_var_end = 0
        while pos < len(inner):
            idx = inner.find("$", pos)
            if idx < 0:
                break
            m = _SAFE_VAR_TOKEN_RX.match(inner, idx)
            if m is None:
                return False
            last_var_end = m.end()
            pos = last_var_end
        literal_tail = inner[last_var_end:]
    if require_non_flag:
        if inner.startswith(("-", "+")):
            return False
        if has_var and inner.startswith("$") and "/" not in literal_tail:
            return False
    if allowed_exts is not None:
        lower_tail = literal_tail.lower()
        matched_ext = next((ext for ext in allowed_exts if lower_tail.endswith(ext)), None)
        if matched_ext is None:
            return False
        stem = os.path.basename(inner)[: -len(matched_ext)]
        if not stem or stem in (".", ".."):
            return False
    return True


def _extract_data_heredoc_targets(
    final_raw: str, raw_tail: str, top_tail: str
) -> list[str] | None:
    """Return all explicit file targets written by a plain `cat`/`tee` heredoc
    opener when every target has an allowlisted non-shell extension and there
    are no pipe stages; else None."""
    raw_first_tail, *pipe_stages = _split_pipe_stages(raw_tail, top_tail)
    if pipe_stages:
        return None
    # Strip any trailing `;`/`&&` list after the heredoc pipeline on the opener line.
    later = _TOP_LIST_SEP_RX.search(top_tail)
    if later is not None:
        raw_first_tail = raw_tail[: later.start()]
        if _TOP_PIPE_SEP_RX.search(top_tail[: later.start()]) is not None:
            return None
    stripped_final = _strip_prefix_assignments(final_raw)
    head_tokens = _split_top_tokens(stripped_final, stripped_final)
    tail_tokens = _split_top_tokens(raw_first_tail, raw_first_tail)
    # Identify reader command word (cat vs tee) and collect output targets.
    reader_name: str | None = None
    targets: list[str] = []

    def _consume_tokens(toks: list[str], *, allow_reader_cmd: bool) -> bool:
        nonlocal reader_name
        idx = 0
        while idx < len(toks):
            tok = toks[idx]
            if _AMPERSAND_REDIRECT_RX.match(tok) and tok in (">&1", ">&2", "2>&1", "1>&2"):
                idx += 1
                continue
            if _REDIRECT_OP_RX.fullmatch(tok):
                if idx + 1 >= len(toks):
                    return False
                targets.append(toks[idx + 1])
                idx += 2
                continue
            if _REDIRECT_ATTACHED_RX.fullmatch(tok):
                # Strip leading digits and > / >>
                target = tok.lstrip("0123456789")
                if target.startswith(">>"):
                    target = target[2:]
                elif target.startswith(">"):
                    target = target[1:]
                else:
                    return False
                targets.append(target)
                idx += 1
                continue
            if "<" in tok or ">" in tok:
                return False
            if allow_reader_cmd and reader_name is None:
                if _SHELL_ASSIGNMENT_WORD_RX.match(tok):
                    idx += 1
                    continue
                base = os.path.basename(tok)
                if base == "env":
                    idx += 1
                    continue
                if base in ("cat", "tee"):
                    reader_name = base
                    idx += 1
                    continue
                return False
            if reader_name == "tee":
                if tok in ("-a", "-i", "--append", "--ignore-interrupts", "--"):
                    idx += 1
                    continue
                if tok.startswith("-"):
                    return False
                targets.append(tok)
                idx += 1
                continue
            # `cat` with non-flag file operand or unknown flag: be conservative.
            if tok == "-":
                idx += 1
                continue
            return False
        return True

    if not _consume_tokens(head_tokens, allow_reader_cmd=True):
        return None
    if reader_name not in ("cat", "tee"):
        return None
    if not _consume_tokens(tail_tokens, allow_reader_cmd=False):
        return None
    if not targets:
        return None
    if not all(
        _is_safe_path_token(t, allow_vars=True, allowed_exts=_SAFE_NON_SHELL_EXTS)
        for t in targets
    ):
        return None
    return targets


def _classify_plain_shell_segment(tokens: list[str]) -> str:
    """Classify one top-level shell-bearing segment as `'syntax_check'`
    (`bash -n <path>`), `'dot_sh'` (plain `bash <path>.sh [args]`), or `'any'`."""
    if not tokens:
        return "any"
    for tok in tokens:
        if "<" in tok or "`" in tok or "$(" in tok:
            return "any"
    idx = 0
    if tokens[0] == "{":
        idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        out_kind, _ = _parse_output_redir_token(tok)
        if out_kind == "op":
            if idx + 1 >= len(tokens) or not _redir_operand_is_plain(tokens[idx + 1]):
                return "any"
            idx += 2
            continue
        if out_kind in ("dup", "attached"):
            idx += 1
            continue
        if out_kind == "unknown":
            return "any"
        if _SHELL_ASSIGNMENT_WORD_RX.match(tok) and ">" not in tok:
            if _is_dangerous_env_var(tok.split("=", 1)[0].rstrip("+")):
                return "any"
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return "any"
    cmd_tok = tokens[idx]
    if _PLAIN_SHELL_BIN_RX.fullmatch(cmd_tok) is None:
        return "any"
    idx += 1
    args: list[str] = []
    while idx < len(tokens):
        tok = tokens[idx]
        out_kind, _ = _parse_output_redir_token(tok)
        if out_kind == "op":
            if idx + 1 >= len(tokens) or not _redir_operand_is_plain(tokens[idx + 1]):
                return "any"
            idx += 2
            continue
        if out_kind in ("dup", "attached"):
            idx += 1
            continue
        if out_kind == "unknown":
            return "any"
        args.append(tok)
        idx += 1
    if not args:
        return "any"
    if args[0] == "-n":
        if len(args) == 2:
            target = args[1]
        elif len(args) == 3 and args[1] == "--":
            target = args[2]
        else:
            return "any"
        if not (
            _is_safe_path_token(target, allow_vars=True, allowed_exts=_DOT_SH_EXTS)
            or _is_safe_path_token(target, allow_vars=False)
        ):
            return "any"
        return "syntax_check"
    if args[0].startswith(("-", "+")):
        return "any"
    if not _is_safe_path_token(args[0], allow_vars=True, allowed_exts=_DOT_SH_EXTS):
        return "any"
    for extra in args[1:]:
        if _SHELL_WORD_RX.fullmatch(os.path.basename(extra.strip("'\""))):
            return "any"
    return "dot_sh"


def _classify_later_shell_line(
    raw_line: str,
    masked_line: str,
    top_line: str | None,
    *,
    open_at_start: bool,
) -> str:
    """Classify a shell line's later-shell impact as `'none'`, `'dot_sh'`, or `'any'`."""
    has_rx = _LATER_SHELL_RX.search(masked_line) is not None
    has_comp = (
        not open_at_start
        and top_line is not None
        and _line_has_computed_command(raw_line, top_line)
    )
    if not has_rx and not has_comp:
        return "none"
    if open_at_start or top_line is None or raw_line.endswith("\\"):
        return "any"
    if len(raw_line) != len(masked_line) or len(masked_line) != len(top_line):
        return "any"
    saw_dot_sh = False
    start = 0
    prev_sep = ""
    seps = list(_LATER_CMD_SEP_RX.finditer(top_line))
    bounds: list[tuple[int, int, str]] = []
    for sep in seps:
        bounds.append((start, sep.start(), prev_sep))
        prev_sep = sep.group()
        start = sep.end()
    bounds.append((start, len(top_line), prev_sep))
    for seg_start, seg_end, before_sep in bounds:
        raw_seg = raw_line[seg_start:seg_end]
        masked_seg = masked_line[seg_start:seg_end]
        top_seg = top_line[seg_start:seg_end]
        tokens = _split_top_tokens(raw_seg, top_seg)
        seg_has_comp = _segment_has_computed_command(tokens)
        seg_has_rx = _LATER_SHELL_RX.search(masked_seg) is not None
        if not seg_has_rx and not seg_has_comp:
            continue
        if seg_has_comp or before_sep in ("|", "|&"):
            return "any"
        kind = _classify_plain_shell_segment(tokens)
        if kind == "any":
            return "any"
        if kind == "dot_sh":
            saw_dot_sh = True
    return "dot_sh" if saw_dot_sh else "none"


def _segment_is_safe_beside_dot_sh(
    raw_seg: str,
    top_seg: str,
    *,
    prev_sep: str,
    allow_redir_vars: bool,
    allow_trailing_interpreter: bool = False,
    allow_dot_sh: bool = True,
    allow_git: bool = True,
    allow_test_runners: bool = True,
    allow_readonly_sed: bool = False,
) -> bool:
    """Strict positive allowlist for every non-heredoc-opener command segment
    when evaluating the `.sh`-runner exemption. Only commands proven not to
    create, modify, or alias shell scripts or mutate shell startup env pass."""
    stripped_seg = raw_seg.strip(" \t")
    if _SAFE_SUBST_ASSIGN_RX.fullmatch(stripped_seg) is not None:
        name = stripped_seg.split("=", 1)[0]
        if not _is_dangerous_env_var(name):
            return True
    pairs = _split_top_token_spans(raw_seg, top_seg)
    if not pairs:
        return True
    if any(ch in top_seg for ch in ";|"):
        return False
    for raw_tok, top_tok in pairs:
        if "<" in top_tok or "`" in raw_tok or "$(" in raw_tok:
            return False
    if _segment_has_unsafe_output_redir(pairs, allow_vars=allow_redir_vars):
        return False
    # Strip top-level output redirections into a clean argv token list while
    # verifying leading `{` / `}` group delimiters used in `|| { tail ...; exit 1; }`.
    cleaned: list[tuple[str, str]] = []
    idx = 0
    while idx < len(pairs):
        raw_tok, top_tok = pairs[idx]
        out_kind, _ = _parse_output_redir_token(top_tok)
        if out_kind == "op":
            if idx + 1 >= len(pairs) or not _redir_operand_is_plain(pairs[idx + 1][1]):
                return False
            idx += 2
            continue
        if out_kind in ("dup", "attached"):
            idx += 1
            continue
        if out_kind == "unknown":
            return False
        cleaned.append((raw_tok, top_tok))
        idx += 1
    if not cleaned:
        return True
    if cleaned == [("}", "}")]:
        return pairs == [("}", "}")]
    pos = 0
    if cleaned[pos] == ("{", "{"):
        pos += 1
        if pos >= len(cleaned):
            return True
    # Consume leading safe `NAME=val` assignments (rejecting shell-startup/env vars).
    while pos < len(cleaned):
        raw_tok, top_tok = cleaned[pos]
        if _SHELL_ASSIGNMENT_WORD_RX.match(top_tok):
            name = top_tok.split("=", 1)[0].rstrip("+")
            if _is_dangerous_env_var(name):
                return False
            pos += 1
            continue
        break
    if pos >= len(cleaned):
        return True
    cmd_raw, cmd_top = cleaned[pos]
    if (
        cmd_raw != cmd_top
        or any(ch in cmd_raw for ch in "$'\"\\`{}*?[]")
        or cmd_raw.startswith(("/tmp/", "/var/tmp/"))
    ):
        return False
    arg_pairs = cleaned[pos + 1 :]
    args = [r for r, _ in arg_pairs]
    sys_base = _trusted_cmd_basename(cmd_raw, allow_venv=False)
    venv_base = _trusted_cmd_basename(cmd_raw, allow_venv=allow_test_runners)
    if sys_base in ("true", "false", ":"):
        return True
    if sys_base == "exit":
        return len(args) <= 1 and (not args or args[0].isdigit())
    if sys_base == "set":
        if not args:
            return False
        a_idx = 0
        while a_idx < len(args):
            a = args[a_idx]
            if _SAFE_SET_FLAG_RX.fullmatch(a):
                a_idx += 1
                continue
            if a == "-o" and a_idx + 1 < len(args) and args[a_idx + 1] == "pipefail":
                a_idx += 2
                continue
            return False
        return True
    if sys_base == "mkdir":
        return True
    if sys_base == "cd":
        if prev_sep in ("|", "|&"):
            return False
        if len(args) == 1:
            cd_target = args[0]
        elif len(args) == 2 and args[0] == "--":
            cd_target = args[1]
        else:
            return False
        return cd_target != "-" and _is_safe_path_token(
            cd_target, allow_vars=True, require_non_flag=True
        )
    if sys_base in _READONLY_BESIDE_DOT_SH_CMDS and sys_base not in ("pytest", "scilintr"):
        return True
    if allow_test_runners and venv_base in ("pytest", "scilintr"):
        return True
    if allow_readonly_sed and sys_base == "sed":
        return (
            len(args) >= 2
            and args[0] == "-n"
            and _SAFE_SED_PRINT_SCRIPT_RX.fullmatch(args[1]) is not None
            and all(
                _is_safe_path_token(a, allow_vars=True, require_non_flag=True)
                for a in args[2:]
            )
        )
    if allow_git and sys_base == "git":
        if not args or arg_pairs[0][0] != arg_pairs[0][1] or args[0] not in _READONLY_GIT_SUBCMDS:
            return False
        after_double_dash = False
        saw_unknown_flag = False
        for raw_a, top_a in arg_pairs[1:]:
            if "`" in raw_a:
                return False
            deq = raw_a.replace("'", "").replace('"', "").replace("\\", "")
            if (
                deq in ("-o", "-c", "--output", "--config-env")
                or deq.startswith(("--output=", "--config-env=", "-o", "-c"))
            ):
                return False
            if after_double_dash:
                continue
            if raw_a == "--" and top_a == "--" and not saw_unknown_flag:
                after_double_dash = True
                continue
            if "$" in raw_a:
                return False
            if deq.startswith("-") and deq not in _READONLY_GIT_ZERO_ARG_FLAGS:
                saw_unknown_flag = True
        return True
    py_base = _trusted_cmd_basename(cmd_raw, allow_venv=allow_test_runners)
    if py_base is not None and _SCRIPT_READER_RX.fullmatch(py_base) is not None and py_base.startswith("python"):
        if allow_test_runners and len(args) >= 2 and args[0] == "-m" and args[1] == "pytest":
            return True
        if allow_trailing_interpreter and prev_sep not in ("|", "|&"):
            a_idx = 0
            while a_idx < len(args) and args[a_idx] in _SAFE_TRAILING_PY_FLAGS:
                a_idx += 1
            if a_idx < len(args) and _is_safe_path_token(
                args[a_idx], allow_vars=True, allowed_exts=frozenset({".py"})
            ):
                return True
        return False
    if allow_test_runners and venv_base in ("uv", "poetry", "pixi"):
        if len(args) >= 2 and args[0] == "run" and args[1] == "pytest":
            return True
        if (
            len(args) >= 4
            and args[0] == "run"
            and arg_pairs[1][0] == arg_pairs[1][1]
            and (inner_py := _trusted_cmd_basename(args[1], allow_venv=True)) is not None
            and _SCRIPT_READER_RX.fullmatch(inner_py) is not None
            and inner_py.startswith("python")
            and args[2] == "-m"
            and args[3] == "pytest"
        ):
            return True
        return False
    if allow_dot_sh and _PLAIN_SHELL_BIN_RX.fullmatch(cmd_raw) is not None:
        if prev_sep in ("|", "|&"):
            return False
        return _classify_plain_shell_segment([r for r, _ in cleaned[pos:]]) in (
            "dot_sh",
            "syntax_check",
        )
    return False


def _segment_has_unsafe_output_redir(
    token_pairs: list[tuple[str, str]], *, allow_vars: bool
) -> bool:
    """True when any top-level output redirection in ``token_pairs`` targets a
    file outside the allowlisted non-shell/log extensions (or `/dev/null`)."""
    idx = 0
    while idx < len(token_pairs):
        raw_tok, top_tok = token_pairs[idx]
        out_kind, top_target = _parse_output_redir_token(top_tok)
        if out_kind in ("none", "dup"):
            idx += 1
            continue
        if out_kind == "op":
            if idx + 1 >= len(token_pairs) or not _redir_operand_is_plain(token_pairs[idx + 1][1]):
                return True
            target = token_pairs[idx + 1][0]
            idx += 2
        elif out_kind == "attached" and top_target is not None:
            prefix_len = len(top_tok) - len(top_target)
            target = raw_tok[prefix_len:]
            idx += 1
        else:
            return True
        if target == "/dev/null":
            continue
        if _is_safe_path_token(
            target, allow_vars=allow_vars, allowed_exts=_SAFE_NON_SHELL_REDIR_EXTS
        ):
            continue
        # Also allow a purely literal, single-level, extensionless, non-dotfile
        # path strictly under `/tmp/<name>` or `/var/tmp/<name>` whose basename
        # is not an allowlisted command name (e.g. `> /tmp/tc`, `>/tmp/eds`):
        # without subdirectories, `$`, or `.`, it cannot name a `.sh` script,
        # shell startup dotfile, or any workspace/venv/temp executable entry point.
        if _is_safe_path_token(target, allow_vars=False):
            inner = (
                target[1:-1]
                if len(target) >= 2 and target[0] in ("'", '"') and target[-1] == target[0]
                else target
            )
            if inner.startswith(("/tmp/", "/var/tmp/")) and not inner.endswith("/"):
                parts = [p for p in inner.split("/") if p]
                expected_depth = 3 if inner.startswith("/var/tmp/") else 2
                base_name = parts[-1] if parts else ""
                if (
                    len(parts) == expected_depth
                    and ".." not in parts
                    and "." not in parts
                    and base_name
                    and "." not in base_name
                    and base_name not in _READONLY_BESIDE_DOT_SH_CMDS
                    and base_name not in _TEMP_REDIRECT_DISALLOWED_BASENAMES
                ):
                    continue
        return True
    return False


def _trailing_opener_is_safe_interpreter(
    final_raw: str,
    final_top: str,
    before_later_raw: str,
    before_later_top: str,
) -> bool:
    """True when a heredoc opener strictly after ``last_dot_sh_line`` invokes
    a plain script interpreter (e.g. ``python3 - <<'PY'``) with no pipes,
    braces, or unsafe output redirections (its body is still validated by
    ``_heredoc_read_as_data``)."""
    if (
        _LATER_CMD_SEP_RX.search(final_top) is not None
        or "{" in final_top
        or "}" in final_top
        or _LEADING_LIST_SEP_RX.search(before_later_top) is not None
        or _TOP_PIPE_SEP_RX.search(before_later_top) is not None
        or "(" in before_later_top
        or ")" in before_later_top
        or "{" in before_later_top
        or "}" in before_later_top
    ):
        return False
    stripped = _strip_prefix_assignments(final_raw)
    prefix_len = len(final_raw) - len(stripped)
    prefix_part = final_raw[:prefix_len]
    for p_tok in prefix_part.split():
        if "=" in p_tok and _is_dangerous_env_var(p_tok.split("=", 1)[0].rstrip("+")):
            return False
    head_pairs = _split_top_token_spans(stripped, final_top[prefix_len:])
    tail_pairs = _split_top_token_spans(before_later_raw, before_later_top)
    all_pairs = head_pairs + tail_pairs
    for raw_tok, top_tok in all_pairs:
        if "<" in top_tok or "`" in raw_tok or "$(" in raw_tok:
            return False
    if _segment_has_unsafe_output_redir(all_pairs, allow_vars=True):
        return False
    cleaned: list[tuple[str, str]] = []
    idx = 0
    while idx < len(all_pairs):
        raw_tok, top_tok = all_pairs[idx]
        out_kind, _ = _parse_output_redir_token(top_tok)
        if out_kind == "op":
            if idx + 1 >= len(all_pairs) or not _redir_operand_is_plain(all_pairs[idx + 1][1]):
                return False
            idx += 2
            continue
        if out_kind in ("dup", "attached"):
            idx += 1
            continue
        if out_kind == "unknown":
            return False
        cleaned.append((raw_tok, top_tok))
        idx += 1
    if not cleaned:
        return False
    cmd_raw, cmd_top = cleaned[0]
    if cmd_raw != cmd_top or any(ch in cmd_raw for ch in "$'\"\\`{}*?[]"):
        return False
    base = os.path.basename(cmd_raw)
    if _SCRIPT_READER_RX.fullmatch(base) is None or not base.startswith("python"):
        return False
    args = [r for r, _ in cleaned[1:]]
    for arg in args:
        if arg != "-" and arg not in _SAFE_TRAILING_PY_FLAGS:
            return False
    return True


def _command_may_alias_or_write_shell_script(
    reading: ShellReading, opener_lines: set[int], *, last_dot_sh_line: int | None = None
) -> bool:
    """Conservative linear-time check before applying the `.sh`-runner
    exemption to allowlisted non-shell data heredocs: returns False ONLY when
    EVERY non-heredoc line and segment in the entire command matches the strict
    positive allowlist of read-only / safe setup / plain `.sh` runner commands
    (plus plain trailing ``python3 <script>.py`` or ``python3 - <<'PY'``
    strictly on lines after ``last_dot_sh_line`` when ``brace_depth == 0``),
    with all ``{ ...; }`` command groups closed and no subshell parentheses or
    cross-line pipelines."""
    brace_depth = 0

    def _split_segs(
        raw_part: str, top_part: str, *, trailing_sep: str = ""
    ) -> list[tuple[str, str, str, str]]:
        out: list[tuple[str, str, str, str]] = []
        pos = 0
        prev_s = ""
        for sep in _BESIDE_DOT_SH_SEP_RX.finditer(top_part):
            nxt_s = sep.group()
            out.append((raw_part[pos : sep.start()], top_part[pos : sep.start()], prev_s, nxt_s))
            prev_s = nxt_s
            pos = sep.end()
        out.append((raw_part[pos:], top_part[pos:], prev_s, trailing_sep))
        return out

    def _check_seg(
        s_raw: str,
        s_top: str,
        s_prev: str,
        s_next: str,
        *,
        after_dot_sh: bool = False,
    ) -> bool:
        nonlocal brace_depth
        stripped = s_raw.strip(" \t")
        if (
            s_prev not in ("|", "|&")
            and s_next not in ("|", "|&")
            and _SAFE_SUBST_ASSIGN_RX.fullmatch(stripped) is not None
        ):
            name = stripped.split("=", 1)[0]
            return not _is_dangerous_env_var(name)
        if "(" in s_top or ")" in s_top:
            return False
        pairs = _split_top_token_spans(s_raw, s_top)
        if not pairs:
            return True
        if pairs == [("}", "}")]:
            if brace_depth != 1 or s_prev not in (";", "") or s_next in ("|", "|&"):
                return False
            brace_depth = 0
            return True
        if pairs[0] == ("{", "{"):
            if brace_depth != 0 or s_prev in ("|", "|&"):
                return False
            brace_depth = 1
        return _segment_is_safe_beside_dot_sh(
            s_raw,
            s_top,
            prev_sep=s_prev,
            allow_redir_vars=True,
            allow_trailing_interpreter=(after_dot_sh and brace_depth == 0),
        )

    for number, masked in enumerate(reading.masked):
        if masked is None:
            continue
        raw_line = reading.lines[number]
        top_line = reading.top[number]
        if top_line is None or reading.open_at_start[number] or len(raw_line) != len(top_line):
            return True
        after_dot_sh = last_dot_sh_line is not None and number > last_dot_sh_line
        if number in opener_lines:
            if last_dot_sh_line is not None and number == last_dot_sh_line:
                return True
            op = _HEREDOC_OPERATOR_RX.search(masked)
            if op is None:
                return True
            # Check leading statements (including every pipe stage) before the heredoc reader.
            segs = _split_top_list(
                raw_line[: op.start()], top_line[: op.start()], masked[: op.start()]
            )
            if len(segs) >= 2 and segs[-2].sep_after == "||":
                return True
            for seg in segs[:-1]:
                for s_raw, s_top, s_prev, s_next in _split_segs(
                    seg.raw, seg.top, trailing_sep=seg.sep_after or ""
                ):
                    if not _check_seg(
                        s_raw, s_top, s_prev, s_next, after_dot_sh=after_dot_sh
                    ):
                        return True
            if brace_depth != 0:
                return True
            final_raw = segs[-1].raw
            final_top = segs[-1].top
            tail_raw = raw_line[op.end() :]
            tail_top = top_line[op.end() :]
            later = _TOP_LIST_SEP_RX.search(tail_top)
            before_later_raw = tail_raw[: later.start()] if later is not None else tail_raw
            before_later_top = tail_top[: later.start()] if later is not None else tail_top
            if after_dot_sh:
                if not _trailing_opener_is_safe_interpreter(
                    final_raw, final_top, before_later_raw, before_later_top
                ):
                    return True
            else:
                # Reject pipes, parens, braces, or dangerous env var prefix assignments on the opener.
                if (
                    _LATER_CMD_SEP_RX.search(final_top) is not None
                    or "{" in final_top
                    or "}" in final_top
                ):
                    return True
                stripped = _strip_prefix_assignments(final_raw)
                prefix_part = final_raw[: len(final_raw) - len(stripped)]
                for p_tok in prefix_part.split():
                    if "=" in p_tok and _is_dangerous_env_var(p_tok.split("=", 1)[0].rstrip("+")):
                        return True
                if _LEADING_LIST_SEP_RX.search(before_later_top) is not None:
                    return True
            # Check trailing statements after `;`/`&&` on the opener line.
            if later is not None:
                rest_raw = tail_raw[later.end() :]
                rest_top = tail_top[later.end() :]
                rest_segs = _split_segs(rest_raw, rest_top)
                if rest_segs and not rest_segs[-1][1].strip(" \t") and rest_segs[-1][2] in ("|", "|&"):
                    return True
                for s_raw, s_top, s_prev, s_next in rest_segs:
                    if not _check_seg(
                        s_raw, s_top, s_prev, s_next, after_dot_sh=after_dot_sh
                    ):
                        return True
            continue
        line_segs = _split_segs(raw_line, top_line)
        # Reject trailing `|` / `|&` at end of line (including before `# comment`).
        if line_segs and not line_segs[-1][1].strip(" \t") and line_segs[-1][2] in ("|", "|&"):
            return True
        for s_raw, s_top, s_prev, s_next in line_segs:
            if not _check_seg(s_raw, s_top, s_prev, s_next, after_dot_sh=after_dot_sh):
                return True
    return brace_depth != 0


def _heredoc_is_non_poisoning_data_writer(
    body: HeredocBody,
    reading: ShellReading,
) -> bool:
    """True when a rejected heredoc (e.g. `cat > run.sh <<'EOF'`) is still a
    validated plain `cat`/`tee` writer with no shell-state mutation or body
    expansion, so scanning its body with `_launches_job` suffices without
    poisoning later heredocs in the same call."""
    line = reading.lines[body.opener_line]
    masked = reading.masked[body.opener_line]
    top = reading.top[body.opener_line]
    if not body.clean_line or not body.closed or masked is None or top is None or body.context:
        return False
    operator = _HEREDOC_OPERATOR_RX.search(masked)
    if operator is None:
        return False
    raw_head = line[: operator.start()]
    top_head = top[: operator.start()]
    masked_head = masked[: operator.start()]
    tail = line[operator.end():]
    top_tail = top[operator.end():]
    segments = _split_top_list(raw_head, top_head, masked_head)
    leading, final = segments[:-1], segments[-1]
    if (leading and leading[-1].sep_after == "||") or _has_poison(final.masked):
        return False
    if not _validate_leading_segments(
        leading, require_valid_commands=True, forbid_state_mutation=True
    ):
        return False
    # Reject dangerous env var prefix assignments on the writer command itself.
    stripped = _strip_prefix_assignments(final.raw)
    prefix_part = final.raw[: len(final.raw) - len(stripped)]
    for p_tok in prefix_part.split():
        if "=" in p_tok and _is_dangerous_env_var(p_tok.split("=", 1)[0].rstrip("+")):
            return False
    final_cmd = _SIMPLE_WORD_RX.sub("\0", stripped)
    words = _plain_command(_AMPERSAND_REDIRECT_RX.sub(">", final_cmd))
    kind = _reader_kind(words) if words is not None else None
    if kind != "data":
        return False
    if not _plain_tail(tail, top_tail=top_tail, forbid_state_mutation=True):
        return False
    if body.quoted:
        return True
    return not any(
        _BODY_EXPANSION_RX.search(reading.lines[number])
        or reading.lines[number].endswith("\\")
        for number in range(body.first, body.last)
    )


def _heredoc_is_allowlisted_non_shell_data(
    body: HeredocBody,
    reading: ShellReading,
) -> bool:
    """True when ``body`` is a plain `cat`/`tee` heredoc with no shell shebang
    whose every write target explicitly has an allowlisted non-shell extension."""
    line = reading.lines[body.opener_line]
    masked = reading.masked[body.opener_line]
    top = reading.top[body.opener_line]
    if not body.clean_line or not body.closed or masked is None or top is None or body.context:
        return False
    if _SHELL_SCRIPT_NAME_RX.search(line) or _SHELL_SHEBANG_RX.match(reading.lines[body.first]):
        return False
    operator = _HEREDOC_OPERATOR_RX.search(masked)
    if operator is None:
        return False
    raw_head = line[: operator.start()]
    top_head = top[: operator.start()]
    masked_head = masked[: operator.start()]
    tail = line[operator.end():]
    top_tail = top[operator.end():]
    segments = _split_top_list(raw_head, top_head, masked_head)
    leading, final = segments[:-1], segments[-1]
    if (leading and leading[-1].sep_after == "||") or _has_poison(final.masked):
        return False
    if not _validate_leading_segments(leading, require_valid_commands=True):
        return False
    final_cmd = _SIMPLE_WORD_RX.sub("\0", _strip_prefix_assignments(final.raw))
    words = _plain_command(_AMPERSAND_REDIRECT_RX.sub(">", final_cmd))
    if words is None or _reader_kind(words) != "data":
        return False
    if not _plain_tail(tail, top_tail=top_tail, forbid_state_mutation=True):
        return False
    if _extract_data_heredoc_targets(final.raw, tail, top_tail) is None:
        return False
    if body.quoted:
        return True
    return not any(
        _BODY_EXPANSION_RX.search(reading.lines[number])
        or reading.lines[number].endswith("\\")
        for number in range(body.first, body.last)
    )


def _heredoc_read_as_data(
    body: HeredocBody,
    reading: ShellReading,
    *,
    later_shell_line: int = -1,
    allow_leading_or_interpreter: bool = False,
) -> bool:
    """True when the opener line has one of the two shapes above and the
    shell substitutes nothing into the body."""
    line = reading.lines[body.opener_line]
    masked = reading.masked[body.opener_line]
    top = reading.top[body.opener_line]
    if not body.clean_line or not body.closed or masked is None or top is None:
        return False
    operator = _HEREDOC_OPERATOR_RX.search(masked)
    if operator is None:
        return False
    if _SHELL_SCRIPT_NAME_RX.search(line) or _SHELL_SHEBANG_RX.match(reading.lines[body.first]):
        return False
    raw_head = line[: operator.start()]
    top_head = top[: operator.start()]
    masked_head = masked[: operator.start()]
    tail = line[operator.end():]
    top_tail = top[operator.end():]
    segments = _split_top_list(raw_head, top_head, masked_head, allow_or=not body.context)
    leading, final = segments[:-1], segments[-1]
    saw_leading_or = any(seg.sep_after == "||" for seg in leading)
    if (leading and leading[-1].sep_after == "||") or _has_poison(final.masked):
        return False
    if not _validate_leading_segments(leading, require_valid_commands=True):
        return False
    if not body.context:
        final_cmd = _SIMPLE_WORD_RX.sub("\0", _strip_prefix_assignments(final.raw))
        words = _plain_command(_AMPERSAND_REDIRECT_RX.sub(">", final_cmd))
        kind = _reader_kind(words) if words is not None else None
        if saw_leading_or and not (
            kind in ("python", "r") and allow_leading_or_interpreter
        ):
            return False
        script_family = kind if kind in ("python", "r") else None
        if kind is None or not _plain_tail(
            tail, top_tail=top_tail, script_reader=script_family
        ):
            return False
        if later_shell_line > body.last:
            return False
        if body.quoted:
            return True
        # An unquoted delimiter: the shell runs `$(...)`, `${ ...; }` and
        # backticks in the body, and a backslash can split one across lines.
        return not any(_BODY_EXPANSION_RX.search(reading.lines[number])
                       or reading.lines[number].endswith("\\")
                       for number in range(body.first, body.last))
    final_head = _SIMPLE_WORD_RX.sub("\0", final.raw)
    if (body.context != (("sub", '"'),) or not body.quoted or tail.strip()
            or not final_head.endswith('"$(cat ')):
        return False
    words_text = final_head[: -len('"$(cat ')]
    if _plain_command(words_text) is None:
        return False
    caller = words_text.lstrip()
    closing = reading.lines[body.last + 1] if body.last + 1 < len(reading.lines) else ""
    return (_SUBSTITUTION_CALLER_RX.match(caller) is not None
            and closing.lstrip(" \t").startswith(')"'))


# Commands that run a string argument as shell text: what is quoted data to
# this shell is a command to the one they start. The named ones count as
# the command of a statement (after assignments and wrappers such as
# `sudo`); a shell with `-c` counts anywhere (`docker exec c sh -c '...'`).
_RUNS_A_STRING_RX = re.compile(
    r"^[ \t(]*(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*|sudo|env|time|command|exec|builtin|nice)[ \t]+)*"
    r"(?:[A-Za-z0-9_.~/-]*/)?(?:eval|trap|ssh|xargs|parallel|watch)(?=[ \t]|$)"
    # `c` anywhere in one cluster of option letters (`-c`, `-lc`, `-ce`);
    # the first `c` is the one matched, so the cluster is read once.
    r"|(?<![A-Za-z0-9_.-])(?:ba|z|da|k|c|tc|fi)?sh[ \t](?:[^\n]*[ \t])?"
    r"-[A-Zabd-z]*c[A-Za-z]*(?=[ \t]|$)"
    r"|(?<![A-Za-z0-9_.-])su[ \t](?:[^\n]*[ \t])?-c(?=[ \t]|$)")
_STATEMENT_END_RX = re.compile(r"[;&|]")


def _string_given_to_a_shell_launches(reading: ShellReading) -> bool:
    """True when a statement that hands a string to another shell (`eval`,
    `sh -c`, `ssh`) holds a launch anywhere in its text, quoted or not.

    A statement runs between top-level operators: one inside a quoted word
    or a `$(` belongs to the string. It goes on through the following lines
    while a quote or `$(` stays open, and ends at the first top-level
    operator after that closes.
    """
    for number, top in enumerate(reading.top):
        if top is None or reading.open_at_start[number]:
            continue
        masked = reading.masked[number] or ""
        raw = reading.lines[number]
        start = 0
        ends = [found.start() for found in _STATEMENT_END_RX.finditer(top)] + [len(top)]
        for position, end in enumerate(ends):
            if _RUNS_A_STRING_RX.search(masked[start:end]):
                parts = [raw[start:end]]
                if position == len(ends) - 1:
                    following = number + 1
                    while (following < len(reading.lines)
                           and reading.open_at_start[following]):
                        text = reading.lines[following]
                        later = reading.top[following]
                        cut = _STATEMENT_END_RX.search(later) if later is not None else None
                        parts.append(text[: cut.start()] if cut else text)
                        following += 1
                        if cut:
                            break
                if _launches_job("\n".join(parts)):
                    return True
            start = end + 1
    return False


def _launches_job(text: str) -> bool:
    return bool(_BACKGROUND_AMP_RX.search(text) or _BACKGROUND_WORD_RX.search(text))


# --- Narrow positive allowlist grammar for synchronous `cmd1 & ...; wait` ---
# Every top-level statement in a command exempted here must match one of:
#   Form A (leading assignment, only before the first `&`):
#       NAME=<plain | 'lit' | simple-dquote | $VAR | ${VAR} | safe-subst>
#   Form B (plain non-shell simple command with optional NAME=<simple> prefixes):
#       [NAME=<simple>]... CMD [safe-arg | safe-output-redir]... [# comment]
#       where CMD is an unquoted plain token whose basename is not a shell,
#       launcher, wrapper, or control/rebinding builtin.
#   Form C (unconditional bare `wait`, at least once strictly after the last `&`):
#       wait [# comment]
# Anything else — heredocs, globs, command substitutions after the first `&`,
# quotes/escapes in command words, `<` redirections, `>&-`, array subscripts,
# pipelines, `&&`/`||`, compound commands, zsh `&!`/`&|` — fails closed (True).
_WAIT_EMPTY_STMT_RX = re.compile(r"[ \t]*(?:#[^\n]*)?")
_WAIT_BARE_RAW_RX = re.compile(r"[ \t]*wait[ \t]*(?:#[^\n]*)?")
_WAIT_BARE_TOP_RX = re.compile(r"[ \t]*wait[ \t]*")
# Leading assignments disallow unquoted `~` (zsh `~nosuchuser` aborts).
_WAIT_PREFIX_VAL_PLAIN = r"[A-Za-z0-9_./=,:@%+-]*"
_WAIT_LEADING_ASSIGN_RX = re.compile(
    rf"[ \t]*[A-Za-z_][A-Za-z0-9_]*={_WAIT_PREFIX_VAL_PLAIN}"
    rf"(?:{_PREFIX_VAL_SPECIAL}{_WAIT_PREFIX_VAL_PLAIN})*[ \t]*(?:#[^\n]*)?"
)
_WAIT_PREFIX_ASSIGN_START_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Unquoted command word: no `~` (zsh named-dir abort), no `=` (zsh `=cmd` abort).
_WAIT_PLAIN_CMD_WORD_RX = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./:@%+-]*(?=[ \t]|$)")
# Pairwise-disjoint first chars (`[A-Za-z0-9_./:@%+=-]`, `'`, `"`, `$`) so
# scanning a composite safe word is strictly deterministic LL(1), O(N).
# Disallows unquoted `~` so zsh `~nosuchuser` fails closed.
_WAIT_SAFE_WORD_PART_RX = re.compile(
    rf"[A-Za-z0-9_./:@%+=-]+|'[^']*'|{_SIMPLE_DQUOTE}"
    r"|\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\}"
)
_WAIT_FD_DUP_RX = re.compile(r"[0-9]*>&[0-9]+(?=[ \t]|$)")
_WAIT_OUT_REDIR_RX = re.compile(r"(?:[0-9]*>>?|&>>?)")
_WAIT_FORBIDDEN_CMDS = frozenset({
    "set", "shopt", "setopt", "unsetopt", "exit", "logout", "return", "kill",
    "source", ".", "readonly", "shift", "break", "continue", "bg", "fg", "jobs",
    "suspend", "builtin", "command", "enable", "disable", "exec", "eval",
    "trap", "alias", "unalias", "hash", "coproc", "function", "emulate",
    "autoload", "zmodload", "disown", "wait", "if", "then", "elif", "else",
    "fi", "for", "while", "until", "do", "done", "case", "esac", "select",
    "repeat", "foreach", "end", "time", "!", "{", "}", "[[", "]]",
    # Special builtins and wrappers/launchers that can execute a shell or abort.
    "export", "unset", "declare", "typeset", "local", "umask", "times",
    "ulimit", "env", "nice", "ionice", "chrt", "taskset", "stdbuf",
    "caffeinate", "rlwrap", "strace", "ltrace", "nohup", "setsid", "sbatch",
    "qsub", "bsub", "screen", "tmux",
})


def _scan_safe_word(
    text: str, pos: int, *, allow_empty: bool = False, allow_leading_eq: bool = False
) -> int | None:
    """Scan one composite safe word starting at ``pos`` up to whitespace or end
    of statement. Returns the new index, or None if any disallowed character
    (glob, unquoted `~`, leading `=`, backslash, `$()`, backtick, `<`, `>`,
    etc.) appears."""
    start = pos
    length = len(text)
    if not allow_leading_eq and pos < length and text[pos] == "=":
        return None  # zsh `=cmd` aborts if command is not found
    while pos < length and text[pos] not in " \t":
        matched = _WAIT_SAFE_WORD_PART_RX.match(text, pos)
        if matched is None:
            return None
        pos = matched.end()
    if pos == start and not allow_empty:
        return None
    return pos


def _arg_looks_like_shell_or_launcher(raw_arg: str) -> bool:
    """True when a Form B argument token (even simply quoted) names a shell or
    background launcher word (e.g. `uv run bash -c ...`, `uv run 'sh' ...`)."""
    unquoted = raw_arg.replace("'", "").replace('"', "")
    if not unquoted:
        return False
    base = os.path.basename(unquoted)
    return (
        _SHELL_WORD_RX.fullmatch(base) is not None
        or _BACKGROUND_WORD_RX.search(unquoted) is not None
    )


def _is_safe_simple_command(raw_stmt: str) -> bool:
    """True when ``raw_stmt`` matches Form B of the synchronous `wait` grammar:
    optional `NAME=<simple>` prefixes, one unquoted non-shell/non-builtin
    command word, and only safe arguments (none naming a shell or background
    launcher) or safe output redirections. Linear in ``len(raw_stmt)``."""
    length = len(raw_stmt)
    pos = 0

    def skip_ws(idx: int) -> int:
        while idx < length and raw_stmt[idx] in " \t":
            idx += 1
        return idx

    pos = skip_ws(pos)
    # Optional `NAME=<simple>` prefix assignments before the command word.
    while pos < length:
        assign = _WAIT_PREFIX_ASSIGN_START_RX.match(raw_stmt, pos)
        if assign is None:
            break
        rhs_start = assign.end()
        after = _scan_safe_word(raw_stmt, rhs_start, allow_empty=True, allow_leading_eq=False)
        if after is None:
            return False
        rhs = raw_stmt[rhs_start:after]
        if rhs.startswith(("=", "~")) or _launches_job(rhs):
            return False
        pos = skip_ws(after)
    if pos >= length:
        return False
    # Command word must be an unquoted plain token (no quotes, escapes, globs,
    # `~`, `=`, substitutions, or redirections).
    cmd_match = _WAIT_PLAIN_CMD_WORD_RX.match(raw_stmt, pos)
    if cmd_match is None:
        return False
    cmd_word = cmd_match.group(0)
    if cmd_word.endswith("/"):
        return False
    base = os.path.basename(cmd_word)
    if (
        not base
        or base in _WAIT_FORBIDDEN_CMDS
        or _SHELL_WORD_RX.fullmatch(base) is not None
        or _BACKGROUND_WORD_RX.search(cmd_word) is not None
    ):
        return False
    pos = skip_ws(cmd_match.end())
    while pos < length:
        if raw_stmt[pos] == "#":
            return True  # comment to end of statement
        fd_dup = _WAIT_FD_DUP_RX.match(raw_stmt, pos)
        if fd_dup is not None:
            pos = skip_ws(fd_dup.end())
            continue
        redir = _WAIT_OUT_REDIR_RX.match(raw_stmt, pos)
        if redir is not None:
            target_pos = skip_ws(redir.end())
            after = _scan_safe_word(raw_stmt, target_pos)
            if after is None:
                return False
            pos = skip_ws(after)
            continue
        arg_start = pos
        after = _scan_safe_word(raw_stmt, arg_start)
        if after is None:
            return False
        arg_token = raw_stmt[arg_start:after]
        if _arg_looks_like_shell_or_launcher(arg_token) or _launches_job(arg_token):
            return False
        pos = skip_ws(after)
    return True


def _all_ampersands_waited(reading: ShellReading) -> bool:
    """True when the whole command matches the strict positive synchronous
    `cmd1 & ...; wait` allowlist grammar (zero heredocs, every `&` at top
    level, every statement Form A/B/C, and a bare `wait` strictly after the
    last `&`). Fails closed (`False`) on any unsupported construct."""
    if reading.bodies or reading.uncertain or reading.unterminated:
        return False
    raw_lines: list[str] = []
    masked_lines: list[str] = []
    top_lines: list[str] = []
    for raw, masked, top in zip(reading.lines, reading.masked, reading.top):
        if masked is None or top is None:
            return False
        if len(raw) != len(masked) or len(masked) != len(top):
            return False
        if "\r" in raw or raw.endswith("\\"):
            return False
        raw_lines.append(raw)
        masked_lines.append(masked)
        top_lines.append(top)
    raw_shell_text = "\n".join(raw_lines)
    masked_shell_text = "\n".join(masked_lines)
    top_shell_text = "\n".join(top_lines)
    if (len(raw_shell_text) != len(masked_shell_text)
            or len(masked_shell_text) != len(top_shell_text)):
        return False
    amp_positions = [match.start() for match in _BACKGROUND_AMP_RX.finditer(masked_shell_text)]
    if not amp_positions:
        return False
    for pos in amp_positions:
        if top_shell_text[pos] != "&" or not _BACKGROUND_AMP_RX.match(top_shell_text, pos):
            return False
        # Zsh `&!` and `&|` launch and disown in one operator, so `wait` does not wait for them.
        if pos + 1 < len(top_shell_text) and top_shell_text[pos + 1] in "!|":
            return False
    amp_set = set(amp_positions)
    items: list[tuple[int, int, bool]] = []
    start = 0
    for idx, char in enumerate(top_shell_text):
        if char in ";\n":
            items.append((start, idx, False))
            start = idx + 1
        elif char == "&" and idx in amp_set:
            items.append((start, idx, True))
            start = idx + 1
    items.append((start, len(top_shell_text), False))
    first_bg_idx = next((idx for idx, (_, _, is_bg) in enumerate(items) if is_bg), -1)
    last_bg_idx = -1
    for idx, (_, _, is_bg) in enumerate(items):
        if is_bg:
            last_bg_idx = idx
    if first_bg_idx < 0 or last_bg_idx < 0:
        return False
    saw_final_wait = False
    for idx, (item_start, item_end, is_bg) in enumerate(items):
        raw_stmt = raw_shell_text[item_start:item_end]
        top_stmt = top_shell_text[item_start:item_end]
        if _WAIT_EMPTY_STMT_RX.fullmatch(raw_stmt):
            if is_bg:
                return False
            continue
        if _WAIT_BARE_RAW_RX.fullmatch(raw_stmt) and _WAIT_BARE_TOP_RX.fullmatch(top_stmt):
            if is_bg:
                return False
            if idx > last_bg_idx:
                saw_final_wait = True
            continue
        if idx < first_bg_idx and not is_bg and _WAIT_LEADING_ASSIGN_RX.fullmatch(raw_stmt):
            _, _, rhs = raw_stmt.partition("=")
            if not rhs.startswith(("=", "~")) and not _launches_job(rhs):
                continue
            return False
        if not _is_safe_simple_command(raw_stmt):
            return False
    return saw_final_wait


def _line_poison_is_only_safe_brace_group(
    number: int,
    reading: ShellReading,
    *,
    opened_count: int,
) -> bool:
    """True when a non-heredoc line's only poison tokens are closed single-line
    ``{ ...; }`` command groups (such as ``bash run.sh || { tail -18 /tmp/log | cut -c1-120; exit 1; }``)
    containing exclusively safe read-only / ``exit`` / ``bash *.sh`` segments,
    with no nesting, no subshells, no redirection/pipe on ``}``, and no shell-state mutation."""
    if opened_count != 0:
        return False
    raw_line = reading.lines[number]
    masked_line = reading.masked[number]
    top_line = reading.top[number]
    if (
        masked_line is None
        or top_line is None
        or reading.open_at_start[number]
        or raw_line.endswith("\\")
        or len(raw_line) != len(top_line)
    ):
        return False
    if number + 1 < len(reading.lines) and reading.open_at_start[number + 1]:
        return False
    seps = list(_LATER_CMD_SEP_RX.finditer(top_line))
    segs: list[tuple[str, str, str, str, str]] = []
    start = 0
    prev_sep = ""
    for sep in seps:
        next_sep = sep.group()
        segs.append((
            raw_line[start : sep.start()],
            top_line[start : sep.start()],
            masked_line[start : sep.start()],
            prev_sep,
            next_sep,
        ))
        prev_sep = next_sep
        start = sep.end()
    segs.append((raw_line[start:], top_line[start:], masked_line[start:], prev_sep, ""))
    depth = 0
    saw_brace = False
    for s_raw, s_top, s_masked, s_prev, s_next in segs:
        if s_prev in ("(", ")") or s_next in ("(", ")"):
            return False
        pairs = _split_top_token_spans(s_raw, s_top)
        if not pairs:
            continue
        if pairs == [("}", "}")]:
            if depth != 1 or s_prev != ";" or s_next in ("|", "|&"):
                return False
            depth = 0
            continue
        if pairs[0] == ("{", "{"):
            if depth != 0 or s_prev in ("|", "|&"):
                return False
            depth = 1
            saw_brace = True
            # Verify no other `{`/`}` or poison token appears after the opening `{`.
            after_brace_pos = s_top.find("{") + 1
            if _has_poison(s_masked[after_brace_pos:]):
                return False
        else:
            if _has_poison(s_masked):
                return False
        if not _segment_is_safe_beside_dot_sh(
            s_raw, s_top, prev_sep=s_prev, allow_redir_vars=True
        ):
            return False
    return saw_brace and depth == 0


def _opener_has_file_output_redir(
    final_raw: str, final_top: str, tail_raw: str, tail_top: str
) -> bool:
    """True when a heredoc opener command has any output redirection targeting
    a file other than `/dev/null` (so an interpreter heredoc like
    `python3 - > worker <<'PY'` cannot write an executable file)."""
    later = _TOP_LIST_SEP_RX.search(tail_top)
    before_raw = tail_raw[: later.start()] if later is not None else tail_raw
    before_top = tail_top[: later.start()] if later is not None else tail_top
    pairs = _split_top_token_spans(final_raw, final_top) + _split_top_token_spans(
        before_raw, before_top
    )
    idx = 0
    while idx < len(pairs):
        raw_tok, top_tok = pairs[idx]
        out_kind, top_target = _parse_output_redir_token(top_tok)
        if out_kind in ("none", "dup"):
            idx += 1
            continue
        if out_kind == "op":
            if idx + 1 >= len(pairs):
                return True
            target = pairs[idx + 1][0]
            idx += 2
        elif out_kind == "attached" and top_target is not None:
            prefix_len = len(top_tok) - len(top_target)
            target = raw_tok[prefix_len:]
            idx += 1
        else:
            return True
        if target != "/dev/null":
            return True
    return False


def _opener_tail_is_only_null_redirs(tail_raw: str, tail_top: str) -> bool:
    """True when the portion of a heredoc opener line after `<<DELIM` contains
    no list separators, pipes, or extra commands — only optional `/dev/null` or
    fd-dup output redirections and comments."""
    if _LATER_CMD_SEP_RX.search(tail_top) is not None:
        return False
    pairs = _split_top_token_spans(tail_raw, tail_top)
    idx = 0
    while idx < len(pairs):
        raw_tok, top_tok = pairs[idx]
        out_kind, top_target = _parse_output_redir_token(top_tok)
        if out_kind == "dup":
            idx += 1
            continue
        if out_kind == "op":
            if idx + 1 >= len(pairs) or pairs[idx + 1][0] != "/dev/null":
                return False
            idx += 2
            continue
        if out_kind == "attached" and top_target is not None:
            prefix_len = len(top_tok) - len(top_target)
            if raw_tok[prefix_len:] != "/dev/null":
                return False
            idx += 1
            continue
        return False
    return True


def _line_segments_are_safe_post_interpreter(
    raw_text: str, top_text: str, *, initial_prev_sep: str = ""
) -> bool:
    """True when every statement/pipeline stage in ``(raw_text, top_text)``
    stays strictly inside the post-interpreter non-shell-executing allowlist."""
    start = 0
    prev_sep = initial_prev_sep
    for sep in _LATER_CMD_SEP_RX.finditer(top_text):
        raw_seg = raw_text[start : sep.start()]
        top_seg = top_text[start : sep.start()]
        if not _segment_is_safe_beside_dot_sh(
            raw_seg,
            top_seg,
            prev_sep=prev_sep,
            allow_redir_vars=True,
            allow_trailing_interpreter=True,
            allow_dot_sh=False,
            allow_git=False,
            allow_test_runners=False,
            allow_readonly_sed=True,
        ):
            return False
        prev_sep = sep.group()
        start = sep.end()
    return _segment_is_safe_beside_dot_sh(
        raw_text[start:],
        top_text[start:],
        prev_sep=prev_sep,
        allow_redir_vars=True,
        allow_trailing_interpreter=True,
        allow_dot_sh=False,
        allow_git=False,
        allow_test_runners=False,
        allow_readonly_sed=True,
    )


def _heredoc_is_strict_script_interpreter(
    body: HeredocBody,
    reading: ShellReading,
    *,
    require_safe_leading: bool = False,
) -> bool:
    """True when ``body``'s opener invokes a script interpreter (`python`,
    `Rscript`, `R`) with no file output redirection (excluding `/dev/null`) and
    no trailing pipe/command after `<<DELIM`."""
    line = reading.lines[body.opener_line]
    masked = reading.masked[body.opener_line]
    top = reading.top[body.opener_line]
    if not body.clean_line or not body.closed or masked is None or top is None or body.context:
        return False
    if require_safe_leading and _has_poison(masked):
        return False
    operator = _HEREDOC_OPERATOR_RX.search(masked)
    if operator is None:
        return False
    segments = _split_top_list(
        line[: operator.start()], top[: operator.start()], masked[: operator.start()], allow_or=True
    )
    if require_safe_leading:
        prev_sep = ""
        for seg in segments[:-1]:
            if not _line_segments_are_safe_post_interpreter(seg.raw, seg.top, initial_prev_sep=prev_sep):
                return False
            prev_sep = seg.sep_after
    final = segments[-1]
    tail_raw = line[operator.end() :]
    tail_top = top[operator.end() :]
    if _final_opener_has_dangerous_env(final.raw, final.top):
        return False
    final_cmd = _SIMPLE_WORD_RX.sub("\0", _strip_prefix_assignments(final.raw))
    words = _plain_command(_AMPERSAND_REDIRECT_RX.sub(">", final_cmd))
    if (
        words is None
        or _reader_kind(words) not in ("python", "r")
        or not _reader_words_use_trusted_bins(words, allow_venv=not require_safe_leading)
    ):
        return False
    if _opener_has_file_output_redir(final.raw, final.top, tail_raw, tail_top):
        return False
    return _opener_tail_is_only_null_redirs(tail_raw, tail_top)


def _compute_post_interp_suffix_safe(
    reading: ShellReading,
    *,
    opener_lines: set[int],
    opened: dict[int, int],
    body_by_opener: dict[int, HeredocBody],
) -> list[bool]:
    """O(L) reverse pass: ``result[i]`` is True iff every non-body line
    strictly after line ``i`` stays strictly inside the post-interpreter
    non-shell-executing allowlist (preventing a Python/R heredoc from writing
    a file that a subsequent shell command executes; Python/R internals such as
    ``os.system`` / ``subprocess.Popen`` are outside ``starts_background_job``'s
    shell-syntax threat model, matching plain ``python3 - <<'PY'``)."""
    n_lines = len(reading.lines)
    suffix_safe = [False] * n_lines
    ok = True
    for number in range(n_lines - 1, -1, -1):
        suffix_safe[number] = ok
        if not ok:
            continue
        masked_line = reading.masked[number]
        if masked_line is None:
            continue
        raw_line = reading.lines[number]
        top_line = reading.top[number]
        if reading.open_at_start[number] or top_line is None or raw_line.endswith("\\"):
            ok = False
            continue
        if number in opener_lines:
            next_body = body_by_opener.get(number)
            if (
                opened.get(number, 0) != 1
                or next_body is None
                or not _heredoc_is_strict_script_interpreter(
                    next_body, reading, require_safe_leading=True
                )
            ):
                ok = False
            continue
        if _has_poison(masked_line) or not _line_segments_are_safe_post_interpreter(
            raw_line, top_line
        ):
            ok = False
    return suffix_safe


def starts_background_job(command: str) -> bool:
    """True when the shell text may leave a job running after the call.

    Deliberately broad: a false positive only downgrades the observation
    to `background`; a miss would let a still-running job's later writes
    pass as nothing.

    The check reads the command's shell text: not quoted data, not
    comments, and not a heredoc body that is provably data (a script being
    written, with its `&`; see the grammar above). A top-level simple list
    matching the strict positive synchronous `wait` grammar (no heredocs,
    only plain non-shell commands collected by an unconditional bare `wait`)
    is synchronous. A body not proven to be data is read whole, quotes and
    all, since whatever runs it has its own quoting. When the reading itself
    is in doubt (a quote or heredoc that never closes, a construct the
    reader does not model), every character of the command counts; so does
    every character of a statement that hands a string to another shell
    (`eval`, `sh -c`, `ssh`).
    """
    reading = read_shell(command)
    if reading.uncertain or reading.unterminated:
        return _launches_job(command)
    shell_text = "\n".join(text for text in reading.masked if text is not None)
    if _BACKGROUND_WORD_RX.search(shell_text):
        return True
    if _BACKGROUND_AMP_RX.search(shell_text):
        if not _all_ampersands_waited(reading):
            return True
    if _string_given_to_a_shell_launches(reading):
        return True
    opened: dict[int, int] = {}
    for body in reading.bodies:
        opened[body.opener_line] = opened.get(body.opener_line, 0) + 1
    poisoned_from = len(reading.lines)
    interp_poisoned_from = len(reading.lines)
    last_any_shell_line = -1
    last_dot_sh_shell_line = -1
    last_source_or_computed_line = -1
    for number, text in enumerate(reading.masked):
        if text is None:
            continue
        if (
            (poisoned_from == len(reading.lines) or interp_poisoned_from == len(reading.lines))
            and _has_poison(text)
            and not _line_poison_is_only_safe_for(
                number, reading, opened_count=opened.get(number, 0)
            )
        ):
            if poisoned_from == len(reading.lines):
                poisoned_from = number + 1  # lines after this one
            if (
                interp_poisoned_from == len(reading.lines)
                and not _line_poison_is_only_safe_brace_group(
                    number, reading, opened_count=opened.get(number, 0)
                )
            ):
                interp_poisoned_from = number + 1  # lines after this one
        if (
            _ANY_SOURCE_CMD_RX.search(text)
            or reading.open_at_start[number]
            or (
                reading.top[number] is not None
                and _line_has_computed_command(reading.lines[number], reading.top[number])
            )
        ):
            last_source_or_computed_line = number
        shell_kind = _classify_later_shell_line(
            reading.lines[number],
            text,
            reading.top[number],
            open_at_start=reading.open_at_start[number],
        )
        if shell_kind == "any":
            last_any_shell_line = number
        elif shell_kind == "dot_sh":
            last_dot_sh_shell_line = number
    opener_lines = set(opened.keys())
    body_by_opener = {
        b.opener_line: b for b in reading.bodies if opened.get(b.opener_line, 0) == 1
    }
    can_exempt_dot_sh = False
    if last_dot_sh_shell_line >= 0 and reading.bodies:
        pre_dot_sh_bodies = [b for b in reading.bodies if b.last < last_dot_sh_shell_line]
        can_exempt_dot_sh = (
            bool(pre_dot_sh_bodies)
            and all(
                opened[b.opener_line] == 1
                and b.opener_line < poisoned_from
                and _heredoc_is_allowlisted_non_shell_data(b, reading)
                for b in pre_dot_sh_bodies
            )
            and not _command_may_alias_or_write_shell_script(
                reading, opener_lines, last_dot_sh_line=last_dot_sh_shell_line
            )
        )
    effective_shell_line = (
        last_any_shell_line
        if can_exempt_dot_sh
        else max(last_any_shell_line, last_dot_sh_shell_line)
    )
    post_interp_suffix_safe: list[bool] | None = None
    for body in sorted(reading.bodies, key=lambda found: found.opener_line):
        relaxed_interp = False
        if (
            opened[body.opener_line] == 1
            and body.opener_line < interp_poisoned_from
            and (
                body.opener_line >= poisoned_from
                or "||" in (reading.top[body.opener_line] or "")
            )
            and _heredoc_is_strict_script_interpreter(body, reading)
        ):
            if post_interp_suffix_safe is None:
                post_interp_suffix_safe = _compute_post_interp_suffix_safe(
                    reading,
                    opener_lines=opener_lines,
                    opened=opened,
                    body_by_opener=body_by_opener,
                )
            relaxed_interp = post_interp_suffix_safe[body.last]
        body_poison_limit = interp_poisoned_from if relaxed_interp else poisoned_from
        if (opened[body.opener_line] == 1 and body.opener_line < body_poison_limit
                and _heredoc_read_as_data(
                    body,
                    reading,
                    later_shell_line=effective_shell_line,
                    allow_leading_or_interpreter=relaxed_interp,
                )):
            continue
        # Read by something this grammar does not know (a shell, `source`):
        # it may also have changed what a later reader's name means. A plain
        # `cat`/`tee` writing a `.sh` file with no state mutation or expansion
        # still has its own body scanned, without poisoning later heredocs —
        # unless a later `source`/`.` or computed command could load that file.
        if not (
            opened[body.opener_line] == 1
            and body.opener_line < poisoned_from
            and last_source_or_computed_line <= body.opener_line
            and _heredoc_is_non_poisoning_data_writer(body, reading)
        ):
            poisoned_from = min(poisoned_from, body.opener_line + 1)
            interp_poisoned_from = min(interp_poisoned_from, body.opener_line + 1)
        end = body.last if body.closed else body.last + 1
        if _launches_job("\n".join(reading.lines[body.first:end])):
            return True
    return False


def _payload_string(payload: dict[str, Any], *keys: str) -> str | None:
    value: Any = payload
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, str) and value and "\0" not in value else None


def hook(state_dir: Path, repo_root: Path, host: str, raw: str) -> int:
    """PreToolUse for Bash and edit tools; Post for edit tools only (the
    Bash Post runs from the data tracker so its record can link the
    observation). Never blocks a tool and never prints."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    session = payload.get("session_id")
    if not isinstance(session, str) or not _SESSION_ID_RX.fullmatch(session) or session in (
        ".", ".."
    ):
        return 0  # a present invalid identity never falls back to anything
    call_id = _payload_string(payload, "tool_use_id")
    tool = _payload_string(payload, "tool_name")
    event = _payload_string(payload, "hook_event_name")
    if call_id is None or tool is None or event is None:
        return 0
    agent = _payload_string(payload, "agent_id")
    turn_id = _payload_string(payload, "turn_id")
    is_bash = tool == "Bash"
    if not is_bash and tool not in _EDIT_TOOLS:
        return 0
    if event == "PreToolUse":
        if host == "codex" and turn_id is not None:
            # Reconcile completed non-detached Bash calls from *earlier* turns
            # whose Stop hook was missed BEFORE opening this call's interval, so
            # their expire_seq strictly precedes this call's pre_seq, bounded so
            # the current call retains its hook budget.
            with contextlib.suppress(Exception):
                with lock_deadline(time.monotonic() + min(LOCK_WAIT_SECONDS, 0.15)):
                    close_codex_completed(
                        state_dir,
                        host=host,
                        session=session,
                        transcript=payload.get("transcript_path"),
                        exclude=call_id,
                        agent=agent,
                        only_prior_turn=turn_id,
                    )
        background = False
        detached = False
        command_checked = False
        if is_bash:
            tool_input = payload.get("tool_input")
            tool_input = tool_input if isinstance(tool_input, dict) else {}
            command = tool_input.get("command")
            # The command itself may leave a process running after its shell
            # (`&`, nohup, setsid, disown): the host's task ending does not
            # end that process. Only a non-empty string command affirmatively
            # checked here is eligible for Stop-time Codex reconciliation.
            command_checked = isinstance(command, str) and bool(command.strip())
            detached = command_checked and starts_background_job(command)
            background = tool_input.get("run_in_background") is True or detached
        pre(state_dir, host=host, session=session, call_id=call_id, tool=tool, agent=agent,
            repo_root=repo_root, snapshot=is_bash, background=background, detached=detached,
            command_checked=command_checked, turn_id=turn_id)
    elif event in ("PostToolUse", "PostToolUseFailure") and not is_bash:
        edited = None
        edit_result = "success"
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        if event == "PostToolUseFailure":
            # A failed edit credits no write, but it may have left changed
            # bytes (a partial write): its targets become uncertain.
            edited = edit_targets(tool, payload.get("tool_input"), cwd)
            if edited is not None:
                edited = [(path, "uncertain") for path, _ in edited]
                edit_result = "failure"
        if event == "PostToolUse":
            # A successful edit names the files it wrote.
            edited = edit_targets(tool, payload.get("tool_input"), cwd)
            if edited is not None and host != "claude":
                # Claude sends PostToolUse only for edits that succeeded. Elsewhere
                # the response says; a failed patch may have applied partly, so
                # its targets become uncertain rather than writes or deletions.
                verdict = edit_outcome(payload.get("tool_response"))
                if verdict == "unknown" and host == "codex" and tool == "apply_patch":
                    # Codex runs PostToolUse for apply_patch only on the Ok
                    # path (a failed, rejected or denied patch returns an
                    # error and fires no hook), and its response is plain
                    # model-facing text: the Post itself is the evidence.
                    verdict = "success"
                if verdict == "failure":
                    edited = [(path, "uncertain") for path, _ in edited]
                    edit_result = "failure"
                elif verdict == "unknown":
                    # Not shown to have succeeded: the targets' hashes are
                    # recorded, but never credited to this call as its own.
                    edit_result = "unknown"
        response = payload.get("tool_response")
        # Only the Antigravity App and CLI adapters set these; a native response never can.
        adapter = (response if host in {"antigravity-app", "antigravity-cli"} and isinstance(response, dict)
                   else {})
        # The IDE adapter builds its edit responses too, and sets only bytes_unknown, which
        # withdraws a claim (an edit through a link or an alias is never hashed) and adds none.
        withheld = (response if host in {"antigravity-app", "antigravity-cli", "antigravity-ide"}
                    and isinstance(response, dict) else {})
        expected = adapter.get(EXPECTED_SHA256_KEY)
        post(state_dir, host=host, session=session, call_id=call_id, tool=tool, agent=agent,
             repo_root=repo_root if edited is not None else None, edited=edited,
             outcome=edit_result,
             expected_sha256=expected if isinstance(expected, str) and _SHA256_RX.fullmatch(expected) else None,
             bytes_unknown=withheld.get(BYTES_UNKNOWN_KEY) is True,
             single_path=adapter.get(SINGLE_PATH_KEY) is True,
             transcript=payload.get("transcript_path"),
             turn_id=turn_id,
             # These adapters may close an edit early, from the next call's PreToolUse
             # (`close_settled_app_edits`): a callback or Stop recovery after that must
             # not close it again with bytes hashed later.
             once=host in {"antigravity-app", "antigravity-cli"} and edited is not None)
    if host == "claude" and event == "PreToolUse":
        # A call this session's host refused since the last hook ran: closed
        # now, so it is not counted as running beside the calls that follow.
        with contextlib.suppress(Exception):
            close_denied(state_dir, host=host, session=session,
                         transcript=payload.get("transcript_path"), exclude=call_id)
    return 0


# Set only by an adapter whose edit evidence names the exact bytes written (an
# Antigravity App write_file observed after the fact, at Stop): a written target
# whose hash differs is recorded without one, never with another writer's bytes.
EXPECTED_SHA256_KEY = "mycelium_expected_sha256"
# Set by the same adapter when the edit is verified but its bytes cannot be tied
# to it (an App edit_file, or a write_file whose file no longer holds its
# Content, observed at Stop): the target is recorded as written, never hashed.
BYTES_UNKNOWN_KEY = "mycelium_bytes_unknown"
# Set by the same adapter for a verified App write_file or edit_file: the tool
# changes only its one named, canonical Path. Such an edit accounts for every
# other path even when its interval's start is unknown (its Pre never ran).
SINGLE_PATH_KEY = "mycelium_single_path_edit"
_SHA256_RX = re.compile(r"[0-9a-f]{64}")


def edit_outcome(response: Any) -> str:
    """`failure`, `success`, or `unknown` from an edit tool's structured
    response (an error flag, `success: false`, or a nonzero exit code)."""

    def code(value: Any) -> int | None:
        if isinstance(value, dict):
            if value.get("isError") is True or value.get("success") is False:
                return 1
            for key in ("exit_code", "exitCode", "return_code", "returncode"):
                candidate = value.get(key)
                if isinstance(candidate, int) and not isinstance(candidate, bool):
                    return candidate
            for candidate in value.values():
                found = code(candidate)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for candidate in value:
                found = code(candidate)
                if found is not None:
                    return found
        elif isinstance(value, str) and value[:1] in "{[":
            try:
                decoded = json.loads(value)
            except ValueError:
                return None
            return code(decoded)
        return None

    found = code(response)
    if found is None:
        found = _textual_edit_code(response)
    if found is None:
        return "unknown"
    return "success" if found == 0 else "failure"


_EDIT_FAILURE_TEXT_RX = re.compile(
    r"^\s*(?:error|failed|patch failed|invalid (?:context|patch))\b", re.IGNORECASE)
_EDIT_SUCCESS_TEXT_RX = re.compile(r"^\s*success\b", re.IGNORECASE)


def _textual_edit_code(value: Any) -> int | None:
    """Plain-text edit responses, decoded as the activity tracker does
    (`Error: invalid patch context` is a failure; `Success. Updated ...` a
    success). Printed `stdout`/`stderr` fields are never read as status."""
    if isinstance(value, dict):
        for key, candidate in value.items():
            if key in ("stdout", "stderr"):
                continue
            found = _textual_edit_code(candidate)
            if found is not None:
                return found
    elif isinstance(value, list):
        for candidate in value:
            found = _textual_edit_code(candidate)
            if found is not None:
                return found
    elif isinstance(value, str):
        if _EDIT_FAILURE_TEXT_RX.match(value):
            return 1
        if _EDIT_SUCCESS_TEXT_RX.match(value):
            return 0
    return None


_PATCH_FILE_RX = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$", re.M)
_PATCH_MOVE_RX = re.compile(r"^\*\*\* Move to: (.+?)\s*$", re.M)


def edit_targets(
    tool: str, tool_input: Any, cwd: str | None
) -> list[tuple[str, str]] | None:
    """The (path, action) pairs an edit tool call wrote, action being
    `written` or `deleted`; None when the payload names none.

    Claude's tools carry the path directly. Codex's apply_patch carries the
    patch text, whose `*** Add/Update/Delete File:` (and `*** Move to:`)
    lines name paths relative to the call's cwd.
    """
    if not isinstance(tool_input, dict):
        return None
    targets: list[tuple[str, str]] = []
    if tool == "apply_patch":
        patch = next(
            (v for v in tool_input.values() if isinstance(v, str) and "*** Begin Patch" in v),
            None,
        )
        if patch is None:
            return None
        # In order: an `Update File: a` followed by `Move to: b` leaves nothing
        # at a (a tombstone) and the updated content at b.
        for line in patch.splitlines():
            file_match = _PATCH_FILE_RX.match(line)
            if file_match:
                action, raw = file_match.groups()
                targets.append((raw, "deleted" if action == "Delete" else "written"))
                continue
            move_match = _PATCH_MOVE_RX.match(line)
            if move_match and targets and targets[-1][1] == "written":
                source, _ = targets.pop()
                targets.append((source, "deleted"))
                targets.append((move_match.group(1), "written"))
    else:
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        raw = tool_input.get(key)
        if isinstance(raw, str) and raw:
            targets.append((raw, "written"))
    resolved = []
    for raw, action in targets:
        if "\0" in raw:
            continue
        path = raw if os.path.isabs(raw) or cwd is None else os.path.join(cwd, raw)
        resolved.append((path, action))
    return resolved or None


EDIT_HASH_SECONDS = 0.5
EDIT_HASH_MAX_BYTES = 50 * 1024 * 1024


_CASE_PROBES: dict[str, bool] = {}


def _case_insensitive(root_real: str) -> bool:
    """Whether the checkout's volume folds case, probed once per root by
    looking up the root's own name with its case swapped."""
    if root_real not in _CASE_PROBES:
        # The nearest ancestor (the root itself first) whose name has a
        # letter: a checkout named `12345` is probed through its parent.
        folds = False
        current = root_real
        while True:
            parent, name = os.path.split(current)
            if not name:
                break
            swapped = name.swapcase()
            if swapped != name:
                with contextlib.suppress(OSError):
                    folds = os.path.samefile(current, os.path.join(parent, swapped))
                break
            current = parent
        _CASE_PROBES[root_real] = folds
    return _CASE_PROBES[root_real]


def canonical_spelling(root_real: str, rel: str) -> str | None:
    """``rel`` spelled as the directory listings spell it (the walk's
    spelling). On a case- or normalization-insensitive volume a tool may
    name `CHANGELOG.md` as `changelog.md`. A component that does not exist
    keeps its spelling (nothing to disagree with); None when a component
    matches no listed name, or several, or cannot be listed."""
    import unicodedata

    def fold(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    parts = rel.split("/")
    current = root_real
    out: list[str] = []
    for index, part in enumerate(parts):
        candidate = os.path.join(current, part)
        if not os.path.lexists(candidate):
            out.extend(parts[index:])  # created later, or absent: as named
            break
        try:
            names = os.listdir(current)
        except OSError:
            return None
        if part in names:
            chosen = part
        else:
            matches = [n for n in names if fold(n) == fold(part)]
            if len(matches) != 1:
                return None
            chosen = matches[0]
        out.append(chosen)
        current = os.path.join(current, chosen)
    return "/".join(out)


def _edit_referent(raw: str, root_real: str) -> dict[str, Any]:
    """Where an edit through a link landed, as a refusal the index turns
    into a gap: `edit-via-link` at the in-checkout file, `edit-target-
    outside` when it resolved outside, `edit-target-unknown` otherwise."""
    try:
        real = os.path.realpath(raw)
    except (OSError, ValueError, RecursionError):
        return {"path": None, "reason": "edit-target-unknown"}
    prefix = root_real.rstrip(os.sep) + os.sep
    if real.startswith(prefix):
        return {"path": os.path.relpath(real, root_real), "reason": "edit-via-link"}
    if real == root_real:
        return {"path": None, "reason": "edit-target-unknown"}
    return {"path": None, "reason": "edit-target-outside"}


def _edit_changes(
    repo_root: Path, edited: list[tuple[str, str]], *, expected_sha256: str | None = None,
    bytes_unknown: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """(written, deleted, refused) entries for an edit call's targets, each
    written entry with the post-edit hash of the file when it is stable and
    within the budget, else a null hash with its status. With
    `expected_sha256`, a written target whose hash is not exactly that (or
    cannot be taken) keeps its path but no hash: the bytes on disk are not
    provably this call's. With `bytes_unknown`, written targets are never
    hashed: the path is recorded as written with no hash."""
    root_real = os.path.realpath(repo_root)
    deadline = time.monotonic() + EDIT_HASH_SECONDS
    written: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for raw, action in edited:
        rel, reason = repo_relative_unfollowed(raw, root_real)
        if rel is None:
            refused.append({"path": raw, "reason": reason})
            if reason in ("symlinked-path", "parent-traversal"):
                # The edit wrote through a link (or a climbing path): the
                # file it changed is wherever that resolved, which may be in
                # this checkout. Never credited as a write, but never silent:
                # the referent becomes uncertain, or the whole checkout when
                # the referent cannot be established.
                refused.append(_edit_referent(raw, root_real))
            continue
        if action != "deleted":
            # The spelling the filesystem lists, so `changelog.md` and
            # `CHANGELOG.md` on a case-insensitive volume are one history.
            canonical = canonical_spelling(root_real, rel)
            if canonical is None:
                # Which entry the edit wrote cannot be named: the whole
                # checkout is uncertain for this call.
                refused.append({"path": None, "reason": "edit-target-unknown",
                                "detail": "spelling-unknown"})
                continue
            rel = canonical
        if action == "uncertain":
            refused.append({"path": rel, "reason": "edit-failed"})
            continue
        if action == "deleted":
            # A tombstone only for a deletion that took effect: a path that
            # is still there was not deleted by this call.
            if os.path.lexists(os.path.join(root_real, rel)):
                refused.append({"path": rel, "reason": "deletion-not-applied"})
            else:
                deleted.append({"path": rel, "after": None})
                if _case_insensitive(root_real):
                    # The deleted entry can no longer be listed, so the
                    # spelling its writes were recorded under is unknown:
                    # every spelling of the name becomes uncertain.
                    refused.append({"path": rel, "reason": "deleted-spelling-unknown",
                                    "casefold": True})
            continue
        path = Path(root_real) / rel
        if not os.path.lexists(path) and _case_insensitive(root_real):
            # The target is gone, so its listed spelling (the one its other
            # writes were recorded under) is unknown: as for a deletion, every
            # spelling of the name becomes uncertain.
            refused.append({"path": rel, "reason": "written-spelling-unknown", "casefold": True})
        if bytes_unknown:
            written.append({"path": rel, "after": {"sha256": None, "hash_status": "unavailable"}})
            continue
        try:
            ident = identity_of(os.lstat(path))
        except OSError:
            written.append({"path": rel, "after": {"sha256": None, "hash_status": "unavailable"}})
            continue
        if ident.size > EDIT_HASH_MAX_BYTES or time.monotonic() >= deadline:
            result = HashResult(None, "pending")
        else:
            result, _ = stable_hash(path, ident, deadline=deadline, cache={}, new_cache={})
        if expected_sha256 is not None and result.sha256 != expected_sha256:
            written.append({"path": rel, "after": {"sha256": None, "hash_status": "unavailable"}})
            continue
        after: dict[str, Any] = {"sha256": result.sha256, "size_bytes": ident.size,
                                 "hash_status": result.status}
        if result.sha256 is not None:
            after["hash_origin"] = "observed"
        if result.status == "pending":
            # As for Bash outputs: enough to resolve the hash later only if
            # the file still has exactly this identity.
            after["identity"] = {"dev": ident.dev, "ino": ident.ino, "size": ident.size,
                                 "mtime_ns": ident.mtime_ns, "ctime_ns": ident.ctime_ns}
        written.append({"path": rel, "after": after})
    return written, deleted, refused


TOP_LEVEL_SUMMARY_MAX = 50


def _top_level_counts(result: Diff) -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in (*result.created, *result.modified, *result.deleted):
        top = path.split("/", 1)[0]
        counts[top] = counts.get(top, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1])[:TOP_LEVEL_SUMMARY_MAX])


def _top_level_total(result: Diff) -> int:
    return len({path.split("/", 1)[0]
                for path in (*result.created, *result.modified, *result.deleted)})


SNAPSHOT_MAX_AGE_SECONDS = 24 * 3600
DONE_SNAPSHOT_MAX_AGE_SECONDS = 3600


def sweep_stale_snapshots(
    state_dir: Path, *, keep: Path | None = None, now: float | None = None
) -> int:
    """Turn Pre snapshots no Post ever claimed into recorded gaps.

    Any session's snapshot older than the bound (a denied or interrupted
    call, a crashed session, a background run that never reported back)
    becomes an `unavailable: call-unresolved` observation in that session's
    store, and only then is deleted. Returns how many were swept.
    """
    base = state_dir / "io" / "pre"
    now = time.time() if now is None else now
    swept = 0
    try:
        hosts = list(os.scandir(base))
    except OSError:
        return 0
    for host_entry in hosts:
        if not host_entry.is_dir(follow_symlinks=False):
            continue
        for session_entry in os.scandir(host_entry.path):
            if not session_entry.is_dir(follow_symlinks=False):
                continue
            for snap_entry in os.scandir(session_entry.path):
                path = Path(snap_entry.path)
                if keep is not None and path == keep:
                    continue
                try:
                    info = snap_entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                if snap_entry.name.startswith((".snap.", ".unresolved.")):
                    # A temp file from a writer killed mid-write.
                    if now - info.st_mtime >= DONE_SNAPSHOT_MAX_AGE_SECONDS:
                        with contextlib.suppress(OSError):
                            os.unlink(path)
                    continue
                if snap_entry.name.endswith(".done"):
                    # Its observation is already published; only the
                    # extractor's input proof was still to use it.
                    if now - info.st_mtime >= DONE_SNAPSHOT_MAX_AGE_SECONDS:
                        with contextlib.suppress(OSError):
                            os.unlink(path)
                    continue
                if snap_entry.name.endswith(".unresolved"):
                    if now - info.st_mtime < SNAPSHOT_MAX_AGE_SECONDS:
                        continue
                    data = _read_unresolved_stand_in(path)
                    if (
                        data is not None
                        and data.get("published") is False
                        and data.get("reason") == "owner-dead"
                    ):
                        # Unpublished owner-dead stand-in: keep intact until
                        # `_retry_pending_owner_dead` publishes its observation
                        # and marks `published: True`.
                        continue
                    if (
                        data is not None
                        and data.get("published") is False
                        and data.get("reason") == "host-completed"
                    ):
                        # Unpublished host-completed stand-in (e.g. a subagent
                        # Stop whose append failed and was never retried within
                        # 24 h): publish its gap under the per-session reconcile
                        # lock before unlinking.
                        obs_path = (
                            state_dir / "io" / "obs" / host_entry.name
                            / f"{session_entry.name}.ndjson"
                        )
                        reconcile_lock = _reconcile_lock_path(obs_path)
                        try:
                            _check_dir(state_dir / "io", obs_path.parent)
                            with _locked(reconcile_lock):
                                current = _read_unresolved_stand_in(path)
                                if current is None:
                                    continue
                                published_now = False
                                if (
                                    current.get("published") is False
                                    and current.get("reason") == "host-completed"
                                ):
                                    call_id = (
                                        current["call"]
                                        if isinstance(current.get("call"), str) and current["call"]
                                        else snap_entry.name[: -len(".unresolved")]
                                    )
                                    raw_agent = current.get("agent")
                                    agent_id = (
                                        raw_agent
                                        if isinstance(raw_agent, str)
                                        and raw_agent
                                        and "\0" not in raw_agent
                                        else None
                                    )
                                    bound = (
                                        current.get("journal")
                                        if isinstance(current.get("journal"), dict)
                                        else None
                                    )
                                    root = (
                                        current.get("repo_root")
                                        if isinstance(current.get("repo_root"), str)
                                        else None
                                    )
                                    record = _host_completed_observation(
                                        host=host_entry.name,
                                        session=session_entry.name,
                                        call=call_id,
                                        agent=agent_id,
                                        bound=bound,
                                        repo_root=root,
                                    )
                                    append_line(obs_path, record, io_root=state_dir / "io")
                                    clear_open_marker(
                                        state_dir, host_entry.name, session_entry.name, call_id
                                    )
                                    published_now = True
                                os.unlink(path)
                                if published_now:
                                    swept += 1
                        except OSError:
                            continue
                        continue
                    # Its gap is already in the observation store; this
                    # stand-in only waited for a manifest to list it.
                    with contextlib.suppress(OSError):
                        os.unlink(path)
                    continue
                if not snap_entry.name.endswith(".snap"):
                    continue
                if now - info.st_mtime < SNAPSHOT_MAX_AGE_SECONDS:
                    continue
                call_id = snap_entry.name[: -len(".snap")]
                record = {
                    "kind": "observation",
                    "version": OBSERVATION_VERSION,
                    "observation_id": f"{host_entry.name}:{call_id}",
                    "host": host_entry.name,
                    "host_session_id": session_entry.name,
                    "status": "unavailable",
                    "reason": "call-unresolved",
                    "detail": "a Pre snapshot was never claimed by a Post within 24 h "
                              "(denied, interrupted, or never reported complete)",
                    "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "changes": None,
                    "repo_root": _snapshot_root(path),
                }
                try:
                    append_line(
                        state_dir / "io" / "obs" / host_entry.name
                        / f"{session_entry.name}.ndjson",
                        record,
                        io_root=state_dir / "io",
                    )
                    os.unlink(path)
                    swept += 1
                except OSError:
                    continue
            with contextlib.suppress(OSError):
                os.rmdir(session_entry.path)  # only succeeds when empty
    _sweep_temp_files(state_dir / "io", now)
    with contextlib.suppress(OSError):
        _retry_pending_owner_dead(state_dir)
    return swept


def _sweep_temp_files(io_root: Path, now: float) -> None:
    """Remove temp files a killed writer left beside the journal, cache, or pending dir."""
    with contextlib.suppress(OSError):
        for entry in os.scandir(io_root):
            if not entry.name.startswith((".calls.", ".hash-cache.")):
                continue
            with contextlib.suppress(OSError):
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and now - info.st_mtime >= DONE_SNAPSHOT_MAX_AGE_SECONDS:
                    os.unlink(entry.path)
    pending_dir = io_root / "pending-owner-dead"
    if _io_dir_chain_safe(io_root, pending_dir):
        with contextlib.suppress(OSError):
            for entry in os.scandir(pending_dir):
                if not entry.name.startswith(".pending."):
                    continue
                with contextlib.suppress(OSError):
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and now - info.st_mtime >= DONE_SNAPSHOT_MAX_AGE_SECONDS:
                        os.unlink(entry.path)


def done_snapshot_path(snap_file: Path) -> Path:
    return snap_file.with_name(snap_file.name[: -len(".snap")] + ".done")


def _observation_already_confirmed_expired(
    state_dir: Path, host: str, session: str, call_id: str
) -> bool:
    """Return True if the session's observation store already records an expired
    gap observation for `host:call_id`. Called only when a late Edit Post finds
    its interval missing/synthesized (`pre_seq == 0`) after compaction."""
    obs_path = observations_path(state_dir, host, session)
    io_root = state_dir / "io"
    if not _io_dir_chain_safe(io_root, obs_path.parent):
        return False
    target_id = f"{host}:{call_id}"
    for rec in _read_lines(obs_path):
        if rec.get("kind") != "observation" or rec.get("observation_id") != target_id:
            continue
        j = rec.get("journal")
        if isinstance(j, dict) and (
            j.get("expired") is True
            or (isinstance(j.get("end_reason"), str) and j["end_reason"] in CONFIRMED_EXPIRE_REASONS)
        ):
            return True
    return False


def _publish_edit(
    state_dir: Path,
    *,
    host: str,
    session: str,
    call_id: str,
    tool: str,
    agent: str | None,
    repo_root: Path,
    edit_changes: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    intervals: dict[str, Interval],
    journal_meta: dict[str, Any],
    journal_error: str | None,
    outcome: str = "success",
    unjournaled: list[dict[str, Any]] | None = None,
    single_path: bool = False,
    pre_walk_journal: tuple[str | None, int | None] = (None, None),
) -> dict[str, Any]:
    """Record the files an edit tool wrote, by path, with their hashes after
    the edit. No snapshot is involved: the tool names its own targets, so
    an edit is a write of known paths, not a whole-repository gap.

    With ``single_path`` (an adapter's assertion that the tool can change only
    the one path it names), a successful edit with exactly one written target
    and nothing deleted or refused is marked `single_path`: the index may then
    let it account for every other path whatever its interval."""
    written, deleted, refused = edit_changes
    own_key = interval_key(host, session, call_id)
    own = intervals.get(own_key)
    snap_file = snapshot_path(state_dir, host, session, call_id)
    has_unresolved_stand_in = False
    if _io_dir_chain_safe(state_dir / "io", snap_file.parent):
        stand_in = snap_file.with_name(snap_file.name[: -len(".snap")] + ".unresolved")
        with contextlib.suppress(OSError):
            has_unresolved_stand_in = stat.S_ISREG(os.lstat(stand_in).st_mode)
    prior_expired = (
        (own is not None and own.expired)
        or has_unresolved_stand_in
        or _has_pending_owner_dead(state_dir, host, session, call_id)
        or (
            (own is None or own.pre_seq == 0)
            and _observation_already_confirmed_expired(state_dir, host, session, call_id)
        )
    )
    if prior_expired:
        # The journal closed this call before its Post (a turn end, owner-dead,
        # or the age bound — even if compaction already dropped the interval,
        # its `.unresolved` stand-in stays): the target may since hold a later
        # call's bytes, and that call is not recorded as overlapping. Its writes
        # keep their paths only, and it asserts nothing about other paths.
        written = [{"path": w["path"], "after": {"sha256": None, "hash_status": "unavailable"}}
                   for w in written]
        single_path = False
        journal_error = journal_error or "own-interval-expired"
    observation: dict[str, Any] = {
        "kind": "observation",
        "version": OBSERVATION_VERSION,
        "observation_id": f"{host}:{call_id}",
        "host": host,
        "host_session_id": session,
        "agent_id": agent,
        "tool": tool,
        "bash_cmd": None,
        "outcome": outcome,
        "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        # A concurrent call whose Pre missed the journal still left a
        # marker: either call could have written these bytes.
        "overlapping": (overlapping(intervals, own_key) if own is not None else [])
        + list(unjournaled or []),
        "status": "edit",
        "reason": journal_error,
        "scope": None,
        "changes": {
            # An edit tool reports what it wrote, not what it found: a
            # written path may be new or modified, so it is not split.
            "edited": written,
            "deleted": deleted,
            "refused": refused,
        },
        "input_proofs": [],
        "journal": (
            {
                "id": journal_meta["journal_id"],
                "pre_seq": own.pre_seq,
                "post_seq": own.post_seq,
                "expired": own.expired,
                **(
                    {"snap_after_seq": pre_walk_journal[1]}
                    if (
                        not own.expired
                        and pre_walk_journal[0] == journal_meta["journal_id"]
                        and type(pre_walk_journal[1]) is int
                        and type(own.post_seq) is int
                        and pre_walk_journal[1] < own.post_seq
                    )
                    else {}
                ),
            }
            if own is not None and journal_meta.get("journal_id") else None
        ),
        "repo_root": os.path.realpath(repo_root),
    }
    if (single_path and outcome == "success" and len(written) == 1 and not deleted and not refused
            and _sole_link(os.path.join(os.path.realpath(repo_root), written[0]["path"]))):
        observation["single_path"] = True
    with contextlib.suppress(OSError):
        append_line(observations_path(state_dir, host, session), observation,
                    io_root=state_dir / "io")
    return observation


def _sole_link(path: str) -> bool:
    """Whether ``path`` is, right now, a regular file with no other hard link.
    A target that is gone (an edit through a directory alias removed since) or
    shares its inode with another name may have changed bytes elsewhere."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _publish(
    state_dir: Path, host: str, session: str, observation: dict[str, Any], snap_file: Path
) -> None:
    """Append the observation to its session's store, then retire the
    snapshot: it is renamed to `.done` only once its observation is
    durable, so the extractor can still prove its inferred inputs against
    it, and the sweep never mistakes it for an unresolved call."""
    append_line(observations_path(state_dir, host, session), observation,
                io_root=state_dir / "io")
    with contextlib.suppress(OSError):
        os.replace(snap_file, done_snapshot_path(snap_file))


# --------------------------------------------------------------------------
# CLI


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    h = sub.add_parser("hook", help="Decode a host payload on stdin (Pre, edit-tool Post).")
    h.add_argument("--state-dir", type=Path, required=True)
    h.add_argument("--repo-root", type=Path, required=True)
    h.add_argument("--host", required=True)
    t = sub.add_parser("turn-end", help="Close a finished turn's calls that got no Post.")
    t.add_argument("--state-dir", type=Path, required=True)
    t.add_argument("--host", required=True)
    t.add_argument("--session", required=True)
    t.add_argument("--stop-payload-stdin", action="store_true",
                   help="Read the Stop payload on stdin; its background_tasks end jobs.")
    for name in ("pre", "post"):
        p = sub.add_parser(name)
        p.add_argument("--state-dir", type=Path, required=True)
        p.add_argument("--host", required=True)
        p.add_argument("--session", required=True)
        p.add_argument("--call-id", required=True)
        p.add_argument("--tool", required=True)
        p.add_argument("--agent-id")
        p.add_argument("--repo-root", type=Path)
        p.add_argument("--background", action="store_true")
        p.add_argument("--turn-id", help="Host turn id (Codex prior-turn reconciliation).")
        if name == "pre":
            p.add_argument("--snapshot", action="store_true")
            p.add_argument("--owner-pid", type=int,
                           help="Owning host PID for in-process edit liveness tracking.")
        else:
            p.add_argument("--outcome", default="unknown",
                           choices=("success", "failure", "unknown"))
            p.add_argument("--bash-exit", type=int)
            p.add_argument("--bash-cmd")
            p.add_argument("--task-id", help="The host's id for a background job.")
            p.add_argument("--transcript-path",
                           help="Session transcript: Claude refused calls or Codex prior-turn completed calls close first.")
            p.add_argument("--inputs-json", type=Path,
                           help="File holding a JSON list of inferred input paths.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "hook":
        return hook(args.state_dir, args.repo_root, args.host, sys.stdin.read())
    if args.command == "turn-end":
        if not _SESSION_ID_RX.fullmatch(args.session) or args.session in (".", ".."):
            return 64
        payload = None
        if args.stop_payload_stdin:
            try:
                payload = json.loads(sys.stdin.read())
            except Exception:  # noqa: BLE001 - nothing here may skip the turn end
                payload = None
        if args.host == "codex":
            # Codex calls can outlive a turn as yielded PTY sessions, so never
            # run blind `turn_end()`. Close only open non-detached Bash calls
            # whose own rollout transcript proves they exited.
            # Missing `agent_id` or explicit JSON `null` (`raw_agent is None`)
            # denotes a main-agent Stop (matching `hook()`); any present
            # non-null malformed `agent_id` (empty, NUL, or non-string) fails
            # closed and never falls back to the main agent.
            if isinstance(payload, dict) and payload.get("session_id") == args.session:
                raw_agent = payload.get("agent_id")
                if raw_agent is None or (
                    isinstance(raw_agent, str) and bool(raw_agent) and "\0" not in raw_agent
                ):
                    with contextlib.suppress(Exception):
                        close_codex_completed(
                            args.state_dir,
                            host=args.host,
                            session=args.session,
                            transcript=payload.get("transcript_path"),
                            agent=raw_agent,
                        )
                if raw_agent is None:
                    # Codex sends no Stop for a subagent: the main Stop closes its
                    # exited calls from the subagent's own rollout.
                    with contextlib.suppress(Exception):
                        close_codex_subagents_completed(
                            args.state_dir,
                            host=args.host,
                            session=args.session,
                            transcript=payload.get("transcript_path"),
                        )
            return 0
        if isinstance(payload, dict) and payload.get("session_id") == args.session:
            # Refused calls close as denied before the rest close as turn-ended.
            # Nothing here may keep the turn end below from running.
            with contextlib.suppress(Exception):
                close_denied(args.state_dir, host=args.host, session=args.session,
                             transcript=payload.get("transcript_path"))
        turn_end(args.state_dir, host=args.host, session=args.session)
        if args.stop_payload_stdin:
            tasks = payload.get("background_tasks") if isinstance(payload, dict) else None
            if isinstance(tasks, list):
                with contextlib.suppress(OSError, LockTimeout):
                    end_finished_background(args.state_dir, host=args.host,
                                            session=args.session, tasks=tasks)
        return 0
    for value in (args.host, args.session, args.call_id):
        if "\0" in value or not value:
            print("io_observer: empty or NUL identity", file=sys.stderr)
            return 64
    if args.command == "pre":
        pre(args.state_dir, host=args.host, session=args.session, call_id=args.call_id,
            tool=args.tool, agent=args.agent_id, repo_root=args.repo_root,
            snapshot=args.snapshot, background=args.background,
            owner_pid=args.owner_pid, turn_id=args.turn_id)
        return 0
    inputs: list[str] = []
    if args.inputs_json is not None:
        try:
            value = json.loads(args.inputs_json.read_text(encoding="utf-8"))
            inputs = [v for v in value if isinstance(v, str) and "\0" not in v]
        except (OSError, ValueError, TypeError):
            inputs = []
    observation = post(
        args.state_dir, host=args.host, session=args.session, call_id=args.call_id,
        tool=args.tool, agent=args.agent_id, repo_root=args.repo_root,
        outcome=args.outcome, bash_exit=args.bash_exit, bash_cmd=args.bash_cmd,
        background=args.background, inputs=inputs,
        task_id=args.task_id if args.task_id and _TASK_ID_RX.fullmatch(args.task_id) else None,
        transcript=args.transcript_path,
        turn_id=args.turn_id,
    )
    if observation is not None:
        # The calling hook reads this one line to link its lineage record.
        summary = {
            "observation_id": observation["observation_id"],
            "host_session_id": observation["host_session_id"],
            "status": observation["status"],
            "reason": observation["reason"],
            "changed": bool(observation["changes"]) and any(
                observation["changes"]["counts"].values()
            ),
        }
        done = done_snapshot_path(snapshot_path(args.state_dir, args.host, args.session,
                                                args.call_id))
        if done.exists():
            # The extractor proves its inferred inputs against this, then
            # deletes it.
            summary["pre_snapshot"] = str(done)
            summary["state_dir"] = str(args.state_dir)
        print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - the hook records this as a gap
        print(f"io_observer: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(70)
