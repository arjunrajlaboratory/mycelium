#!/usr/bin/env python3
"""Carry what an accepted Codex Stop says into the next turn.

Codex keeps a Stop hook's `systemMessage` out of the model's context, and
`codex exec` shows it nowhere (not in `--json`, the terminal, or the rollout).
So the auto-lint summary that Claude Code shows the user when a turn ends never
reaches anyone on Codex. Stop queues it here; the Codex dispatcher injects it
at the next UserPromptSubmit of the same session, or at the next SessionStart
in the project, and the agent tells the user.

Layout: one regular file per session, ``<root>/.mycelium/stop-notices/<id>.txt``,
the root's own `.mycelium/` as auto-lint's state is (`auto_lint.lint_state_dir`).
A newer Stop of the same session replaces its file; a Stop with nothing to say
removes it. Files untouched for a week are pruned. Nothing is read, written or
removed unless `.mycelium/` and `stop-notices/` are real directories this user
owns (no links) and the notice is a regular file this user owns.

``deliver`` reads the hook's own output on stdin, adds the notices to its
`additionalContext`, writes the result, and only then removes each delivered
file, and only if it still holds what was shown. Output it cannot extend
(blocking, stopping, malformed, or for another event) passes through
unchanged and the notices stay queued.

Known limits: a SessionStart takes other sessions' notices, so a second Codex
session started in the same project while the first is still open shows the
first one's notice instead of the first session's next prompt; and a Stop
that replaces a notice between the check and the removal loses the newer one.

Stdlib only, apart from the shared atomic writer.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import time
from pathlib import Path

NOTICE_DIR = "stop-notices"
MAX_NOTICE_CHARS = 2000
MAX_NOTICE_BYTES = 4 * MAX_NOTICE_CHARS
MAX_DELIVERED = 3
PRUNE_SECONDS = 7 * 24 * 3600
SESSION_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
HEADING = (
    "[Mycelium end-of-turn notice] Your previous turn in this project ended with the "
    "message below. Codex does not show the model what Mycelium says when a turn ends, "
    "and `codex exec` does not show the user either, so they may not have seen it. "
    "Tell the user in one or two sentences near the start of your reply, then carry on "
    "with their request."
)
EVENTS = ("UserPromptSubmit", "SessionStart")


def valid_session_id(session_id: str) -> bool:
    return bool(SESSION_ID.fullmatch(session_id)) and session_id not in (".", "..")


def _owned_real_dir(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _notice_dir(root: Path, *, create: bool = False) -> Path | None:
    """`<root>/.mycelium/stop-notices` when it is safe to use, else None."""
    state = Path(os.path.abspath(root)) / ".mycelium"
    if not _owned_real_dir(state):
        return None
    directory = state / NOTICE_DIR
    if create and not os.path.lexists(directory):
        try:
            directory.mkdir(mode=0o700)
        except OSError:
            return None
    return directory if _owned_real_dir(directory) else None


def _read_notice(path: Path) -> str | None:
    """The text of one queued notice, or None for anything but a small regular file of ours.

    Never blocks: anything but a regular file is refused before it is opened, and the
    open itself does not wait (a FIFO swapped in meanwhile)."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        descriptor = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        if info.st_size > MAX_NOTICE_BYTES:
            return None
        data = os.read(descriptor, MAX_NOTICE_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return text or None


def _remove_if_unchanged(path: Path, shown: str) -> None:
    if _read_notice(path) == shown:
        try:
            os.unlink(path)
        except OSError:
            pass


def _prune(directory: Path, now: float) -> None:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if (entry.name.endswith(".txt") and stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid() and now - info.st_mtime > PRUNE_SECONDS):
            try:
                os.unlink(entry.path)
            except OSError:
                pass


def queue_notice(root: Path, session_id: str, text: str) -> bool:
    """Keep TEXT for SESSION_ID's next turn under ROOT; empty TEXT removes a queued one.

    Returns whether the queue now matches TEXT. Never raises."""
    try:
        if not valid_session_id(session_id):
            return False
        text = text.strip()
        directory = _notice_dir(root, create=bool(text))
        if directory is None:
            return not text
        _prune(directory, time.time())
        target = directory / f"{session_id}.txt"
        if not text:
            if os.path.lexists(target) and _read_notice(target) is not None:
                os.unlink(target)
            return True
        if len(text) > MAX_NOTICE_CHARS:
            text = text[: MAX_NOTICE_CHARS - 3] + "..."
        from mycelium_locks import atomic_write_text

        atomic_write_text(target, text + "\n", root=Path(os.path.abspath(root)), default_mode=0o600)
        return True
    except Exception:
        return False


def pending(root: Path, session_id: str, event: str) -> list[tuple[Path, str]]:
    """The notices EVENT delivers: SESSION_ID's own, and at SessionStart also other
    sessions' (newest first), at most MAX_DELIVERED in all."""
    directory = _notice_dir(root)
    if directory is None or not valid_session_id(session_id):
        return []
    found: list[tuple[Path, str]] = []
    own = directory / f"{session_id}.txt"
    text = _read_notice(own)
    if text is not None:
        found.append((own, text))
    if event == "SessionStart":
        others: list[tuple[float, Path]] = []
        now = time.time()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.endswith(".txt") or entry.path == str(own):
                continue
            if not valid_session_id(entry.name[:-4]):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and now - info.st_mtime <= PRUNE_SECONDS:
                others.append((info.st_mtime, Path(entry.path)))
        for _, path in sorted(others, key=lambda item: item[0], reverse=True):
            if len(found) >= MAX_DELIVERED:
                break
            text = _read_notice(path)
            if text is not None:
                found.append((path, text))
    return found[:MAX_DELIVERED]


def merge(output: str, event: str, notices: list[str]) -> str | None:
    """OUTPUT (a hook's stdout) with NOTICES first in its additionalContext, or None when
    it cannot carry them: a block, a stop, malformed JSON, or another event's output."""
    if not notices or event not in EVENTS:
        return None
    body = output.strip()
    if not body:
        base: dict = {}
    elif body.startswith(("{", "[")):
        # JSON-looking output Codex parses as JSON (it fails the hook if that fails).
        try:
            base = json.loads(body)
        except ValueError:
            return None
        if not isinstance(base, dict):
            return None
    else:
        # Codex reads plain stdout from these events as context.
        base = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": body}}
    if base.get("decision") == "block" or base.get("continue") is False:
        return None
    specific = base.setdefault("hookSpecificOutput", {})
    if not isinstance(specific, dict):
        return None
    if specific.setdefault("hookEventName", event) != event:
        return None
    context = specific.get("additionalContext", "")
    if not isinstance(context, str):
        return None
    lines = "\n".join(notices)
    if len(lines) > MAX_NOTICE_CHARS:
        # SessionStart's own context is budgeted before this is added; keep the sum bounded.
        lines = lines[: MAX_NOTICE_CHARS - 3] + "..."
    notice = HEADING + "\n" + lines
    specific["additionalContext"] = notice + ("\n\n" + context if context else "")
    return json.dumps(base, ensure_ascii=False) + "\n"


def deliver(root: Path, session_id: str, event: str, output: str, stream) -> None:
    """Write OUTPUT with ROOT's queued notices for EVENT to STREAM, then dequeue them."""
    try:
        if event == "SessionStart":
            # Old notices no Stop of this root pruned would otherwise cost every start.
            directory = _notice_dir(root)
            if directory is not None:
                _prune(directory, time.time())
        found = pending(root, session_id, event)
        merged = merge(output, event, [text for _, text in found]) if found else None
    except Exception:
        found, merged = [], None
    if merged is None:
        stream.write(output)
        stream.flush()
        return
    stream.write(merged)
    stream.flush()
    # Shown: dequeue each, unless a newer Stop replaced it meanwhile.
    for path, text in found:
        _remove_if_unchanged(path, text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_deliver = sub.add_parser("deliver", help="Add queued notices to a hook's output (stdin).")
    p_deliver.add_argument("--root", type=Path, required=True)
    p_deliver.add_argument("--session-id", required=True)
    p_deliver.add_argument("--event", required=True)
    args = parser.parse_args(argv)
    output = sys.stdin.read()
    try:
        deliver(args.root, args.session_id, args.event, output, sys.stdout)
    except BrokenPipeError:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
