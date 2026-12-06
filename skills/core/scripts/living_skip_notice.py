#!/usr/bin/env python3
"""Wording and queue for a turn Stop let end without its .living/ update.

Stop blocks a turn that changed project files until `.living/` is updated.
After a few reminders it lets the turn end anyway (see
mycelium-stop-check.sh), and the user must hear why, what it costs, and what
to do. Text is built here rather than in the shell, so file names are cut by
characters, never by bytes.

``stop`` reads the changed paths (one per line) on stdin and prints two
lines: the one-line summary for the session log footer, then the message for
the user. With ``--note-file`` it also appends the summary to that queue
(newest last, at most five lines). ``session-start`` takes the queued lines
that fit a character budget, prints the notice for the next session, and
keeps the rest queued.

Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

SHOWN_NAMES = 5
NAME_CHARS = 60
QUEUE_LINES = 5
QUEUE_READ_BYTES = 8192

WHY = (
    "The agent did not write to .living/, usually because you asked it not "
    "to, a permission prompt for a .living/ file was declined, or a sandbox "
    "blocked the write."
)
CONSEQUENCE = (
    "What this turn learned or decided is not in the project's memory, so "
    "later sessions and agents will not know about it. The session log marks "
    "this turn as skipped."
)
ACTION = (
    "If that was not intended, ask the agent to record what it learned this "
    "turn in .living/ and allow the write. If it was intended, there is "
    "nothing to do; Mycelium will remind again the next time a turn changes "
    "files."
)
HEADING = "LIVING UPDATE SKIPPED"


def _clean(text: str) -> str:
    """One line, without control characters."""
    return "".join(ch if ch.isprintable() else " " for ch in text).strip()


def _short(name: str) -> str:
    if len(name) <= NAME_CHARS:
        return name
    return "..." + name[-(NAME_CHARS - 3):]


def summary(paths: list[str], reminders: int, repo_root: str = "") -> str:
    """The one-line account of what went unrecorded."""
    prefix = repo_root.rstrip("/") + "/" if repo_root else ""
    names: list[str] = []
    for raw in paths:
        name = _clean(raw)
        if prefix and name.startswith(prefix):
            name = name[len(prefix):]
        if name and name not in names:
            names.append(name)
    after = f"after {reminders} reminder{'s' if reminders != 1 else ''}"
    if not names:
        return f"This turn did work, but nothing was recorded in .living/ {after}."
    shown = ", ".join(_short(name) for name in names[:SHOWN_NAMES])
    if len(names) > SHOWN_NAMES:
        shown += f", +{len(names) - SHOWN_NAMES} more"
    count = len(names)
    files = f"{count} project file{'s' if count != 1 else ''}"
    return f"This turn changed {files} ({shown}), but nothing was recorded in .living/ {after}."


def message(line: str) -> str:
    """The user-facing warning for one skipped turn."""
    return f"{HEADING}: {line} {WHY} {CONSEQUENCE} {ACTION}"


def _read_tail(path: Path) -> list[str] | None:
    """The newest complete lines of a regular, unlinked file (None if unsafe)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        cut = info.st_size > QUEUE_READ_BYTES
        if cut:
            handle.seek(info.st_size - QUEUE_READ_BYTES)
        data = handle.read(QUEUE_READ_BYTES)
    lines = data.decode("utf-8", errors="replace").splitlines()
    if cut and lines:
        lines = lines[1:]  # the cut landed inside this one
    return [line for line in (_clean(item) for item in lines) if line][-QUEUE_LINES:]


def _replace(path: Path, lines: list[str]) -> None:
    if not lines:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    fd, temp = tempfile.mkstemp(prefix=".living-update-skipped.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines))
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def queue(path: Path, line: str, session: str) -> None:
    """Append LINE (with time and session) to the queue, keeping five."""
    old = _read_tail(path)
    if old is None:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M")
    session = _clean(session)
    label = f" session {session}" if session and len(session) <= 128 else ""
    _replace(path, (old + [f"{stamp}{label}: {line}"])[-QUEUE_LINES:])


def session_start(path: Path, max_chars: int) -> str:
    """The notice for the next session; lines that do not fit stay queued."""
    lines = _read_tail(path)
    if not lines:
        if lines == []:
            _replace(path, [])
        return ""
    head = f"{HEADING} in an earlier turn (tell the user):"
    tail = f"{WHY} {CONSEQUENCE} {ACTION}"
    room = max_chars - len(head) - len(tail) - 100 if max_chars > 0 else 1 << 30
    shown: list[str] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) + 1 > room:
            break
        shown.insert(0, line)
        used += len(line) + 1
    if not shown:
        return ""
    _replace(path, lines[: len(lines) - len(shown)])
    return "\n".join([head, *shown, tail])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    stop = sub.add_parser("stop")
    stop.add_argument("--reminders", type=int, default=3)
    stop.add_argument("--repo-root", default="")
    stop.add_argument("--note-file", type=Path)
    stop.add_argument("--session", default="")
    start = sub.add_parser("session-start")
    start.add_argument("--note-file", type=Path, required=True)
    start.add_argument("--max-chars", type=int, default=6000)
    args = parser.parse_args()

    if args.command == "stop":
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        line = summary(raw.splitlines(), max(1, args.reminders), args.repo_root)
        if args.note_file is not None:
            try:
                queue(args.note_file, line, args.session)
            except OSError:
                pass
        sys.stdout.write(f"{line}\n{message(line)}\n")
        return 0
    try:
        notice = session_start(args.note_file, args.max_chars)
    except OSError:
        return 1
    sys.stdout.write(notice)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
