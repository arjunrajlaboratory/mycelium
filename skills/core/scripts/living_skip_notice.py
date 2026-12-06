#!/usr/bin/env python3
"""Wording and note for a turn Stop let end without its .living/ update.

Stop blocks a turn that changed project files until `.living/` is updated.
After a few reminders it lets the turn end anyway (see
mycelium-stop-check.sh), and the user must hear why, what it costs, and what
to do. Text is built here rather than in the shell, so file names are cut by
characters, never by bytes.

``stop`` reads the changed paths (one per line) on stdin and prints two
lines: the one-line summary for the session log footer, then the message for
the user. ``note`` keeps one pending note for the next session: the latest
skip, and how many earlier ones it replaced. ``session-start`` prints the
note's digest, then the notice sized to a character budget; the note stays
until ``ack`` removes it, after the notice was delivered, and only if it is
still the note that was shown.

Stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path

SHOWN_NAMES = 5
NAME_CHARS = 60
NOTE_MAX_BYTES = 16384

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


def _short(name: str, limit: int = NAME_CHARS) -> str:
    if len(name) <= limit:
        return name
    return "..." + name[-(limit - 3):]


def summary(paths: list[str], reminders: int, repo_root: str = "") -> str:
    """The one-line account of what went unrecorded."""
    prefix = repo_root.rstrip("/") + "/" if repo_root else ""
    seen: set[str] = set()
    names: list[str] = []
    for raw in paths:
        name = _clean(raw)
        if prefix and name.startswith(prefix):
            name = name[len(prefix):]
        if name and name not in seen:
            seen.add(name)
            if len(names) < SHOWN_NAMES:
                names.append(name)
    after = f"after {reminders} reminder{'s' if reminders != 1 else ''}"
    if not seen:
        return f"This turn did work, but nothing was recorded in .living/ {after}."
    shown = ", ".join(_short(name) for name in names)
    if len(seen) > SHOWN_NAMES:
        shown += f", +{len(seen) - SHOWN_NAMES} more"
    files = f"{len(seen)} project file{'s' if len(seen) != 1 else ''}"
    return f"This turn changed {files} ({shown}), but nothing was recorded in .living/ {after}."


def message(line: str) -> str:
    """The user-facing warning for one skipped turn."""
    return f"{HEADING}: {line} {WHY} {CONSEQUENCE} {ACTION}"


def _read(path: Path) -> bytes | None:
    """A regular, unlinked file's bytes (b"" when absent), or None."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return b""
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        return handle.read(NOTE_MAX_BYTES + 1)


def _parse(raw: bytes) -> dict | None:
    if not raw or len(raw) > NOTE_MAX_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if (not isinstance(data, dict) or not isinstance(data.get("latest"), str)
            or not isinstance(data.get("earlier"), int) or data["earlier"] < 0):
        return None
    return data


def note(path: Path, line: str, session: str) -> None:
    """Make LINE the pending note, counting the one it replaces."""
    raw = _read(path)
    if raw is None:
        return
    old = _parse(raw)
    session = _clean(session)
    label = f" session {session}" if session and len(session) <= 128 else ""
    data = {
        "latest": f"{time.strftime('%Y-%m-%d %H:%M')}{label}: {_clean(line)}",
        "earlier": old["earlier"] + 1 if old else 0,
    }
    fd, temp = tempfile.mkstemp(prefix=".living-update-skipped.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def session_start(path: Path, max_chars: int) -> tuple[str, str]:
    """The pending note's digest and its notice, sized to MAX_CHARS."""
    raw = _read(path)
    data = _parse(raw) if raw else None
    if data is None:
        return "", ""
    head = f"{HEADING} in an earlier turn (tell the user):"
    earlier = data["earlier"]
    more = (f"{earlier} earlier turn{'s' if earlier != 1 else ''} also ended "
            "without a .living/ update." if earlier else "")
    tail = f"{WHY} {CONSEQUENCE} {ACTION}"
    latest = _clean(data["latest"])
    text = ""
    if max_chars > 0:
        room = max_chars - len(head) - len(more) - len(tail) - 100
        if room < 40:
            # Too tight for the full notice: a compact one, so the note is
            # still delivered rather than left pending at every start.
            found = re.search(r"changed (\d+) project files?", latest)
            count = found.group(1) if found else ""
            files = (f" ({'the latest: ' if earlier else ''}{count} "
                     f"file{'' if count == '1' else 's'})" if count else "")
            turns = f"{earlier + 1} earlier turns'" if earlier else "an earlier turn's"
            text = (f"{HEADING} (tell the user): {turns} changes were not recorded in "
                    f".living/{files}. If that was not intended, they can ask you to record "
                    "them.")
            if len(text) > max_chars - 100:
                return "", ""
        elif len(latest) > room:
            latest = latest[: room - 3].rstrip() + "..."
    text = text or "\n".join(part for part in (head, latest, more, tail) if part)
    return hashlib.sha256(raw).hexdigest(), text


def ack(path: Path, digest: str) -> None:
    """Remove the note if it is still the one with DIGEST."""
    raw = _read(path)
    if raw and hashlib.sha256(raw).hexdigest() == digest:
        path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    stop = sub.add_parser("stop")
    stop.add_argument("--reminders", type=int, default=3)
    stop.add_argument("--repo-root", default="")
    keep = sub.add_parser("note")
    keep.add_argument("--note-file", type=Path, required=True)
    keep.add_argument("--line", required=True)
    keep.add_argument("--session", default="")
    start = sub.add_parser("session-start")
    start.add_argument("--note-file", type=Path, required=True)
    start.add_argument("--max-chars", type=int, default=6000)
    done = sub.add_parser("ack")
    done.add_argument("--note-file", type=Path, required=True)
    done.add_argument("--digest", required=True)
    args = parser.parse_args()

    if args.command == "stop":
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        line = summary(raw.splitlines(), max(1, args.reminders), args.repo_root)
        sys.stdout.write(f"{line}\n{message(line)}\n")
        return 0
    try:
        if args.command == "note":
            note(args.note_file, args.line, args.session)
        elif args.command == "ack":
            ack(args.note_file, args.digest)
        else:
            digest, text = session_start(args.note_file, args.max_chars)
            if text:
                sys.stdout.write(f"{digest}\n{text}")
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
