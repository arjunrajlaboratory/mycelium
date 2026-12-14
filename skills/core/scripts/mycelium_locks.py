#!/usr/bin/env python3
"""Fail-closed POSIX locks and mode-preserving atomic text replacement."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from collections.abc import Iterator


class LockError(RuntimeError):
    """A shared mutation could not establish its safety boundary."""


_VALID_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def safe_is_symlink(path: Path) -> bool:
    """Return True if `path` is a symlink or cannot be inspected safely."""
    try:
        return path.is_symlink()
    except OSError:
        return True


def path_has_symlink_component(path: Path, stop_at: Path | None = None) -> bool:
    """Return True if `path` or any ancestor up to `stop_at` is a symlink."""
    cur = path
    resolved_stop = stop_at.resolve() if stop_at is not None else None
    while True:
        if safe_is_symlink(cur):
            return True
        if resolved_stop is not None:
            try:
                if cur == stop_at or cur.resolve() == resolved_stop:
                    break
            except OSError:
                break
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


def sanitize_session_id(raw_sid: object) -> str:
    """Validate and return a safe single-segment session identifier, else ''."""
    sid = str(raw_sid).strip() if isinstance(raw_sid, str) else ""
    if not sid or sid in {".", ".."} or not _VALID_SESSION_ID_RE.match(sid):
        return ""
    if ".." in sid or "/" in sid or "\\" in sid:
        return ""
    return sid


def find_living_repo_root(cwd: Path, *, resolve_cwd: bool = True) -> Path | None:
    """Walk up from `cwd` looking for a non-symlink `.living/` dir, stopping at `.git`."""
    try:
        cur = cwd.resolve() if (resolve_cwd and cwd.exists()) else Path(os.path.abspath(cwd))
    except OSError:
        return None
    for candidate in (cur, *cur.parents):
        living = candidate / ".living"
        git_marker = candidate / ".git"
        try:
            if safe_is_symlink(living):
                return None
            if living.is_dir():
                if safe_is_symlink(candidate):
                    return None
                return candidate
            if git_marker.exists() or safe_is_symlink(git_marker):
                return None
        except OSError:
            return None
    return None


def _regular_or_absent(path: Path) -> int | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise LockError(f"unsafe non-regular target: {path}")
    return stat.S_IMODE(metadata.st_mode)


def _real_directory(path: Path) -> None:
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
        raise LockError(f"unsafe non-directory path: {path}")


def _ensure_private_directory(parent: Path, name: str) -> Path:
    _real_directory(parent)
    child = parent / name
    try:
        child.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _real_directory(child)
    return child


def preflight_target(target: Path, root: Path) -> None:
    _real_directory(root)
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise LockError(f"target escapes coordination root: {target}") from exc
    current = root
    for part in relative.parts[:-1]:
        current /= part
        _real_directory(current)
    _regular_or_absent(target)


def preflight_lock_root(root: Path) -> None:
    root = Path(os.path.abspath(root))
    _real_directory(root)
    state_candidate = root / ".mycelium"
    if state_candidate.exists() or state_candidate.is_symlink():
        _real_directory(state_candidate)
        locks_candidate = state_candidate / "locks"
        if locks_candidate.exists() or locks_candidate.is_symlink():
            _real_directory(locks_candidate)


def coordination_root_for(target: Path) -> Path:
    """Find the nearest project/portfolio root that should own target's locks."""
    target = Path(os.path.abspath(target))
    for candidate in (target.parent, *target.parents):
        if candidate.name == ".living":
            return candidate.parent
        living = candidate / ".living"
        try:
            metadata = living.lstat()
        except FileNotFoundError:
            metadata = None
        if metadata is not None:
            if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                raise LockError(f"unsafe .living directory: {living}")
            return candidate
        if (candidate / ".git").exists():
            return candidate
    return target.parent


def _lock_name_for(target: Path, root: Path) -> str:
    target = Path(os.path.abspath(target))
    root = Path(os.path.abspath(root))
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise LockError(f"target escapes coordination root: {target}") from exc
    digest = hashlib.sha256(relative.as_posix().encode()).hexdigest()[:20]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", target.name).strip("-") or "target"
    return f"{stem[:60]}-{digest}.lock"


_LOCK_HOLDER_RE = re.compile(rb"[ \t]*([1-9][0-9]{0,9})(?:[ \t]+([0-9]{1,12}))?[ \t\r\n]*")
_LOCK_HOLDER_READ_MAX = 128


def _timeout_seconds() -> float:
    raw = os.environ.get("MYCELIUM_DURABLE_LOCK_TIMEOUT", "30")
    try:
        value = float(raw)
    except ValueError:
        value = 30.0
    return value if 0 < value <= 300 else 30.0


def _read_lock_holder(descriptor: int) -> tuple[int, int | None] | None:
    """Safely parse ``(pid, epoch_ts_or_none)`` from an already-validated lock fd."""
    try:
        raw = os.pread(descriptor, _LOCK_HOLDER_READ_MAX, 0)
    except (OSError, AttributeError):
        return None
    if len(raw) >= _LOCK_HOLDER_READ_MAX:
        return None
    match = _LOCK_HOLDER_RE.fullmatch(raw)
    if match is None:
        return None
    pid = int(match.group(1))
    ts_bytes = match.group(2)
    ts = int(ts_bytes) if ts_bytes is not None else None
    return pid, ts


def _format_lock_timeout(lock_path: Path, descriptor: int, wait_s: float) -> str:
    """Format a timeout LockError with wait duration and validated holder metadata."""
    detail = f"waited {max(0.0, wait_s):.1f}s"
    holder = _read_lock_holder(descriptor)
    if holder is not None:
        pid, ts = holder
        now_ts = int(time.time())
        if ts is not None and 0 < ts <= now_ts:
            detail += f"; last recorded pid {pid}, age {now_ts - ts}s"
        else:
            detail += f"; last recorded pid {pid}"
    return f"timed out acquiring durable lock: {lock_path} ({detail})"


@contextmanager
def durable_lock(root: Path, name: str, timeout: float | None = None) -> Iterator[Path]:
    """Hold one stable fcntl lock under ``root/.mycelium/locks``."""
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - unsupported platform
        raise LockError("POSIX fcntl locking is unavailable") from exc

    if name in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise LockError(f"invalid lock name: {name!r}")
    root = Path(os.path.abspath(root))
    preflight_lock_root(root)
    state_dir = _ensure_private_directory(root, ".mycelium")
    locks_dir = _ensure_private_directory(state_dir, "locks")
    lock_path = locks_dir / name
    _regular_or_absent(lock_path)

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(lock_path, flags, 0o600)
    acquired = False
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise LockError(f"lock is not a regular file: {lock_path}")
        started = time.monotonic()
        deadline = started + (timeout if timeout is not None else _timeout_seconds())
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                now = time.monotonic()
                if now >= deadline:
                    raise LockError(_format_lock_timeout(lock_path, descriptor, now - started))
                time.sleep(0.05)
        os.ftruncate(descriptor, 0)
        os.write(descriptor, f"{os.getpid()} {int(time.time())}\n".encode())
        os.fsync(descriptor)
        yield lock_path
    finally:
        try:
            if acquired:
                try:
                    os.ftruncate(descriptor, 0)
                except OSError:
                    pass
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


@contextmanager
def durable_path_lock(
    target: Path, root: Path | None = None, timeout: float | None = None
) -> Iterator[Path]:
    target = Path(os.path.abspath(target))
    root = coordination_root_for(target) if root is None else Path(os.path.abspath(root))
    preflight_target(target, root)
    with durable_lock(root, _lock_name_for(target, root), timeout=timeout) as lock:
        # The target may have changed while this writer waited. Revalidate inside
        # the serialization boundary before callers can read or derive from it.
        preflight_target(target, root)
        yield lock


def atomic_write_text(
    target: Path,
    content: str,
    *,
    root: Path | None = None,
    default_mode: int = 0o644,
) -> None:
    """Replace one regular file atomically while preserving its current mode."""
    target = Path(os.path.abspath(target))
    root = coordination_root_for(target) if root is None else Path(os.path.abspath(root))
    preflight_target(target, root)
    mode = _regular_or_absent(target)
    if mode is None:
        mode = default_mode

    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, target)
        directory_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
