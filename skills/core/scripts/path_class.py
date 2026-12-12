#!/usr/bin/env python3
"""The one rule for what a changed repository path is: runtime, notes or project.

Stop, SessionStart, the edit tracker and the tree comparison all have to tell
project work from the notes that reflect on it and from host or Mycelium
runtime state. Each used to carry its own pattern for that, and the patterns
drifted (one accepted ``.Living``, another only ``.living``; one dropped a
move's source, another kept it). Every component now asks this module.

A repository-relative path, ``/``-separated, is exactly one of:

* ``runtime``: inside a ``.mycelium``, ``.claude`` or ``.codex`` folder at any
  depth. Session state, locks and host scratch files are never project work
  and never notes.
* ``notes``: otherwise, inside a folder whose name is ``.living`` in any
  letter case (on a case-insensitive volume ``.Living`` is the notes folder).
* ``project``: everything else.

Only folder components decide: a regular file named ``.living`` or ``.codex``
is project work. A path with a trailing slash names a folder (git lists an
untracked folder that way), so all of its components are folders.

Command line: reads one path per line on stdin and prints ``<class>``, a tab
and the path, for shell hooks. Stdlib only and Python 3.10+ compatible.
"""

from __future__ import annotations

import os
import sys
import unicodedata

RUNTIME = "runtime"
NOTES = "notes"
PROJECT = "project"

RUNTIME_DIRS = frozenset({".mycelium", ".claude", ".codex"})
NOTES_DIR = ".living"
# The notes files whose content satisfies Stop, beside ``findings/``.
REFLECTION_FILES = ("learnings.md", "decisions.md", "conventions.md")


def _is_notes_name(part: str) -> bool:
    return unicodedata.normalize("NFC", part).casefold() == NOTES_DIR


def classify(path: str) -> str:
    """Return ``runtime``, ``notes`` or ``project`` for a repository-relative path."""
    folders = path.split("/")[:-1]
    if any(part in RUNTIME_DIRS for part in folders):
        return RUNTIME
    if any(_is_notes_name(part) for part in folders):
        return NOTES
    return PROJECT


def notes_location(path: str) -> tuple[str, str, str] | None:
    """Split a notes path at its outermost notes folder.

    Returns ``(owner, notes_dir, inner)``: the folder that holds the notes
    folder (``""`` for the repository root), the notes folder itself as the
    path spells it, and the path inside it (``""`` for the folder alone).
    ``None`` when ``path`` is not notes.
    """
    if classify(path) != NOTES:
        return None
    parts = path.split("/")
    for index, part in enumerate(parts[:-1]):
        if _is_notes_name(part):
            return (
                "/".join(parts[:index]),
                "/".join(parts[: index + 1]),
                "/".join(parts[index + 1:]),
            )
    return None


def is_reflection_file(inner: str) -> bool:
    """True when ``inner``, a path inside a notes folder, is a file Stop reads.

    Stop accepts a turn's work when one of these changed: the three knowledge
    files, or anything under ``findings/``.
    """
    return inner in REFLECTION_FILES or (
        inner.startswith("findings/") and len(inner) > len("findings/")
    )


def is_edit_work(path: str) -> bool:
    """True when an edit-tool change to ``path`` counts as work.

    The edit tracker and the Antigravity adapters record only project paths,
    and skip dependency and build debris an editor may touch.
    """
    if classify(path) != PROJECT:
        return False
    return not (
        "/node_modules/" in path
        or "/__pycache__/" in path
        or path.endswith(".pyc")
        or path.endswith(".lock")
    )


_LINE_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r"}
_LINE_UNESCAPES = {"\\": "\\", "n": "\n", "r": "\r"}


def encode_line(path: str) -> str:
    """``path`` as one line of text: no line break survives, nothing is lost.

    A file name may hold a newline. Callers that pass paths line by line (to
    a shell hook, say) write this form: a backslash becomes ``\\\\``, a newline
    ``\\n`` and a carriage return ``\\r``. Every other path is unchanged.
    """
    return "".join(_LINE_ESCAPES.get(char, char) for char in path)


def decode_line(line: str) -> str:
    """The path ``encode_line`` wrote; an unknown escape is kept as written."""
    out: list[str] = []
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\" and index + 1 < len(line) and line[index + 1] in _LINE_UNESCAPES:
            out.append(_LINE_UNESCAPES[line[index + 1]])
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def main() -> int:
    # Bytes in, bytes out: a path need not be valid UTF-8.
    for raw in sys.stdin.buffer.read().split(b"\n"):
        if raw:
            label = classify(os.fsdecode(raw)).encode("ascii")
            sys.stdout.buffer.write(label + b"\t" + raw + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
