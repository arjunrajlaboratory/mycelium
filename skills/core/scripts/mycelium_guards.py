#!/usr/bin/env python3
"""Shared guards for the defect families the develop skill names.

Each helper replaces a local idiom that has produced review findings more
than once (see ``skills/develop/references/risk-families.md``):

* ``Verdict`` (family B, unproven pass): a three-way result in which only
  positive proof passes. Missing, malformed, or unreadable evidence is
  ``UNVERIFIED``, never a pass, and a ``Verdict`` cannot be used as a bool, so
  ``if verdict:`` fails loudly instead of passing silently.
* ``same_file`` and ``is_within`` (family C, path identity): compare files by
  device and inode instead of by path text, so macOS case aliases, Unicode
  spellings, hard links, symlinks, and ``..`` after a symlink agree.
* ``Deadline`` (family G, unbounded work): one deadline, armed when it is
  created, that every loop and subprocess in a hook draws from.

Stdlib only and Python 3.10+ compatible.
"""

from __future__ import annotations

import enum
import math
import os
import time
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

PathLike = Union[str, "os.PathLike[str]"]


class Verdict(enum.Enum):
    """Outcome of a check where only positive proof may pass."""

    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    FAILED = "failed"

    def __bool__(self) -> bool:
        raise TypeError(
            "a Verdict has three states; test `verdict.passed` or compare "
            "with Verdict.VERIFIED instead of using it as a bool"
        )

    @property
    def passed(self) -> bool:
        return self is Verdict.VERIFIED

    @classmethod
    def from_check(cls, value: object) -> "Verdict":
        """Map a raw check result to a verdict.

        Only the boolean ``True`` is proof. ``False`` is a failure. Anything
        else (``None``, a missing value, a string, a number, a list) is not
        evidence either way and is ``UNVERIFIED``.
        """
        if value is True:
            return cls.VERIFIED
        if value is False:
            return cls.FAILED
        if isinstance(value, Verdict):
            return value
        return cls.UNVERIFIED

    @classmethod
    def combine(cls, verdicts: Iterable["Verdict"]) -> "Verdict":
        """Combine the verdicts of every input a decision depends on.

        Any failure fails the whole. Otherwise every input must be verified,
        and an empty set of inputs proves nothing.
        """
        seen = False
        unverified = False
        for verdict in verdicts:
            if not isinstance(verdict, Verdict):
                verdict = cls.from_check(verdict)
            seen = True
            if verdict is cls.FAILED:
                return cls.FAILED
            if verdict is cls.UNVERIFIED:
                unverified = True
        if not seen or unverified:
            return cls.UNVERIFIED
        return cls.VERIFIED


def _identity(path: PathLike, follow_symlinks: bool = True) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path, follow_symlinks=follow_symlinks)
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino)


def same_file(a: PathLike, b: PathLike, *, follow_symlinks: bool = True) -> Optional[bool]:
    """Whether ``a`` and ``b`` are the same file, by device and inode.

    Returns ``None`` when either cannot be examined (missing, unreadable, an
    embedded NUL). Callers must decide what an unknown answer means for their
    check rather than treating it as ``False``.
    """
    ident_a = _identity(a, follow_symlinks)
    ident_b = _identity(b, follow_symlinks)
    if ident_a is None or ident_b is None:
        return None
    return ident_a == ident_b


def is_within(path: PathLike, root: PathLike) -> Optional[bool]:
    """Whether ``path`` is ``root`` or lies inside it, by file identity.

    ``path`` need not exist, but only a plain missing suffix under an
    existing directory is allowed (``root/new/file.py``). The existing part is
    resolved by the filesystem (symlinks and ``..`` included), and each of its
    ancestors is compared with ``root`` by device and inode, so a case alias
    or a hard-linked directory of ``root`` still counts.

    Returns ``None`` when the answer cannot be established: ``root`` cannot be
    examined, the path cannot be traversed (a component is a regular file, a
    loop, or unreadable), or the missing suffix holds ``.`` or ``..``, which
    the filesystem has not resolved.
    """
    root_id = _identity(root)
    if root_id is None:
        return None
    try:
        raw = Path(os.fspath(path))
        if not raw.is_absolute():
            raw = Path.cwd() / raw
    except (OSError, ValueError):
        return None
    parts = raw.parts
    resolved = None
    split = len(parts)
    while split > 0:
        try:
            resolved = Path(*parts[:split]).resolve(strict=True)
            break
        except FileNotFoundError:
            split -= 1
        except (OSError, ValueError, RuntimeError):
            return None
    if resolved is None:
        return None
    missing = parts[split:]
    if any(part in (".", "..") for part in missing):
        return None
    if missing and not resolved.is_dir():
        return None
    for candidate in (resolved, *resolved.parents):
        ident = _identity(candidate)
        if ident is not None and ident == root_id:
            return True
    return False


class DeadlineExceeded(TimeoutError):
    """Raised when work continues past its deadline."""


class Deadline:
    """A single time budget, armed when it is created.

    Create it before the first I/O of a hook and pass it to every loop and
    subprocess, so no step can run on a fresh budget of its own.
    """

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        seconds = float(seconds)
        if not math.isfinite(seconds):
            raise ValueError("a deadline needs a finite number of seconds")
        self._clock = clock
        self._end = clock() + max(0.0, seconds)

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    @property
    def expired(self) -> bool:
        return self._clock() >= self._end

    def check(self) -> None:
        """Raise ``DeadlineExceeded`` once the budget is spent."""
        if self.expired:
            raise DeadlineExceeded("deadline exceeded")

    def timeout(self, cap: Optional[float] = None) -> float:
        """A timeout for one blocking call, never past the deadline.

        Raises ``DeadlineExceeded`` instead of returning zero or less (also
        for a cap of zero or less), because
        ``subprocess.run(timeout=0)`` and similar calls treat zero
        inconsistently.
        """
        left = self.remaining()
        if cap is not None:
            cap = float(cap)
            if math.isnan(cap):
                raise ValueError("a timeout cap cannot be NaN")
            left = min(left, cap)
        if left <= 0:
            raise DeadlineExceeded("deadline exceeded")
        return left

    def child(self, seconds: float) -> "Deadline":
        """A sub-budget that also ends no later than this deadline."""
        sub = Deadline(seconds, clock=self._clock)
        sub._end = min(sub._end, self._end)
        return sub
