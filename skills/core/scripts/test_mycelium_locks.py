"""Safety boundaries for shared durable-writer primitives."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import re
import stat
import time

import pytest

import mycelium_locks as locks

pytestmark = pytest.mark.platform


def test_atomic_replace_failure_preserves_original_bytes_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "registry.md"
    target.write_text("original\n")
    os.chmod(target, 0o640)

    def fail_replace(_source: str, _destination: Path) -> None:
        raise OSError("injected replace failure")

    monkeypatch.setattr(locks.os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected"):
        locks.atomic_write_text(target, "replacement\n", root=tmp_path)

    assert target.read_bytes() == b"original\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert list(tmp_path.glob(".registry.md.*.tmp")) == []


def test_linked_lock_ancestor_fails_closed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".mycelium").symlink_to(outside, target_is_directory=True)

    with pytest.raises(locks.LockError, match="unsafe"):
        with locks.durable_lock(root, "writer.lock"):
            raise AssertionError("unsafe lock unexpectedly acquired")

    assert list(outside.iterdir()) == []


def test_path_lock_and_atomic_write_preserve_existing_mode(tmp_path: Path) -> None:
    target = tmp_path / "INDEX.md"
    target.write_text("before\n")
    os.chmod(target, 0o444)

    with locks.durable_path_lock(target, root=tmp_path):
        locks.atomic_write_text(target, "after\n", root=tmp_path)

    assert target.read_text() == "after\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o444


def test_linked_target_parent_is_rejected_before_lock_state_creation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    living = root / ".living"
    living.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (living / "log").symlink_to(outside, target_is_directory=True)
    target = living / "log" / "LOG_REGISTRY.md"

    with pytest.raises(locks.LockError, match="unsafe"):
        with locks.durable_path_lock(target, root=root):
            raise AssertionError("unsafe target unexpectedly locked")

    assert not (root / ".mycelium").exists()
    assert list(outside.iterdir()) == []


def test_path_target_is_revalidated_after_lock_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "registry.md"
    target.write_text("safe\n")
    outside = tmp_path / "outside.md"
    outside.write_text("private\n")
    original_preflight = locks.preflight_target
    calls = 0

    def swap_after_initial_preflight(path: Path, root: Path) -> None:
        nonlocal calls
        calls += 1
        original_preflight(path, root)
        if calls == 1:
            path.unlink()
            path.symlink_to(outside)

    monkeypatch.setattr(locks, "preflight_target", swap_after_initial_preflight)

    with pytest.raises(locks.LockError, match="unsafe"):
        with locks.durable_path_lock(target, root=tmp_path):
            raise AssertionError("unsafe swapped target was exposed to the writer")

    assert calls == 2
    assert outside.read_text() == "private\n"


def _hold_exclusive_lock(lock_path: Path, payload: bytes) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        if payload:
            os.write(fd, payload)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        raise
    return fd


def test_durable_lock_timeout_reports_wait_holder_pid_and_age(tmp_path: Path) -> None:
    lock_path = tmp_path / ".mycelium" / "locks" / "busy.lock"
    holder_pid = 424242
    holder_ts = int(time.time()) - 12
    holder_fd = _hold_exclusive_lock(lock_path, f"{holder_pid} {holder_ts}\n".encode())
    try:
        with pytest.raises(locks.LockError) as exc_info:
            with locks.durable_lock(tmp_path, "busy.lock", timeout=0.1):
                raise AssertionError("lock unexpectedly acquired while held")
    finally:
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_UN)
        finally:
            os.close(holder_fd)

    msg = str(exc_info.value)
    prefix = f"timed out acquiring durable lock: {lock_path}"
    assert msg.startswith(prefix), msg
    suffix = msg[len(prefix):]
    match = re.fullmatch(
        r" \(waited ([0-9]+\.[0-9])s; last recorded pid 424242, age ([0-9]+)s\)",
        suffix,
    )
    assert match is not None, f"unexpected timeout suffix: {msg!r}"
    assert float(match.group(1)) >= 0.1
    assert 10 <= int(match.group(2)) <= 20
    # Timing out as a non-holder must NOT truncate the live holder's metadata.
    assert lock_path.read_bytes() == f"{holder_pid} {holder_ts}\n".encode()


@pytest.mark.parametrize(
    "case",
    ["pid-only", "zero-timestamp", "future-timestamp"],
)
def test_durable_lock_timeout_pid_without_sane_timestamp_omits_age(
    tmp_path: Path, case: str
) -> None:
    if case == "pid-only":
        payload = b"424242\n"
    elif case == "zero-timestamp":
        payload = b"424242 0\n"
    elif case == "future-timestamp":
        payload = f"424242 {int(time.time()) + 3600}\n".encode()
    else:
        raise AssertionError(f"unexpected case: {case!r}")
    lock_path = tmp_path / ".mycelium" / "locks" / "pidonly.lock"
    holder_fd = _hold_exclusive_lock(lock_path, payload)
    try:
        with pytest.raises(locks.LockError) as exc_info:
            with locks.durable_lock(tmp_path, "pidonly.lock", timeout=0.1):
                raise AssertionError("lock unexpectedly acquired while held")
    finally:
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_UN)
        finally:
            os.close(holder_fd)

    msg = str(exc_info.value)
    prefix = f"timed out acquiring durable lock: {lock_path}"
    assert msg.startswith(prefix), msg
    assert re.fullmatch(
        r" \(waited [0-9]+\.[0-9]s; last recorded pid 424242\)",
        msg[len(prefix):],
    ), msg


def test_durable_lock_clears_metadata_on_release_for_clean_handoff(tmp_path: Path) -> None:
    with locks.durable_lock(tmp_path, "handoff.lock") as lock_path:
        raw_while_held = lock_path.read_bytes()
        assert raw_while_held.startswith(f"{os.getpid()} ".encode())
    assert lock_path.read_bytes() == b""

    # If a successor acquires LOCK_EX and pauses before writing its own PID,
    # a timing-out contender sees empty metadata instead of the previous owner's PID.
    holder_fd = _hold_exclusive_lock(lock_path, b"")
    try:
        with pytest.raises(locks.LockError) as exc_info:
            with locks.durable_lock(tmp_path, "handoff.lock", timeout=0.1):
                raise AssertionError("lock unexpectedly acquired while held")
    finally:
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_UN)
        finally:
            os.close(holder_fd)

    msg = str(exc_info.value)
    assert f"timed out acquiring durable lock: {lock_path} (waited " in msg
    assert "pid" not in msg


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x00\xffSECRET_GARBAGE_TOKEN\n",
        b"not-a-pid 1700000000\n",
        b"0 1700000000\n",
        b"-7 1700000000\n",
        b"12345 1700000000 trailing_secret\n",
        b"12345 1700000000" + b" " * 120 + b"trailing_secret\n",
        b"9" * 500 + b"\n",
    ],
)
def test_durable_lock_timeout_empty_or_corrupt_lock_file_leaks_no_garbage(
    tmp_path: Path, payload: bytes
) -> None:
    lock_path = tmp_path / ".mycelium" / "locks" / "corrupt.lock"
    holder_fd = _hold_exclusive_lock(lock_path, payload)
    try:
        with pytest.raises(locks.LockError) as exc_info:
            with locks.durable_lock(tmp_path, "corrupt.lock", timeout=0.1):
                raise AssertionError("lock unexpectedly acquired while held")
    finally:
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_UN)
        finally:
            os.close(holder_fd)

    msg = str(exc_info.value)
    prefix = f"timed out acquiring durable lock: {lock_path}"
    assert msg.startswith(prefix), msg
    assert re.fullmatch(r" \(waited [0-9]+\.[0-9]s\)", msg[len(prefix):]), msg
    assert "SECRET_GARBAGE_TOKEN" not in msg
    assert "trailing_secret" not in msg
    assert "not-a-pid" not in msg


def test_durable_lock_timeout_tolerates_pread_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / ".mycelium" / "locks" / "preadfail.lock"
    holder_fd = _hold_exclusive_lock(lock_path, f"424242 {int(time.time())}\n".encode())

    def fail_pread(_fd: int, _n: int, _offset: int) -> bytes:
        raise OSError("simulated pread failure")

    monkeypatch.setattr(locks.os, "pread", fail_pread)
    try:
        with pytest.raises(locks.LockError) as exc_info:
            with locks.durable_lock(tmp_path, "preadfail.lock", timeout=0.1):
                raise AssertionError("lock unexpectedly acquired while held")
    finally:
        try:
            fcntl.flock(holder_fd, fcntl.LOCK_UN)
        finally:
            os.close(holder_fd)

    msg = str(exc_info.value)
    prefix = f"timed out acquiring durable lock: {lock_path}"
    assert msg.startswith(prefix), msg
    assert re.fullmatch(r" \(waited [0-9]+\.[0-9]s\)", msg[len(prefix):]), msg
