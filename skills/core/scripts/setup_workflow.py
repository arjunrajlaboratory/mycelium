#!/usr/bin/env python3
"""Record which workflow tool, if any, a repository declares its analysis steps in.

``snakemake`` and ``dvc`` both run a step from a declaration of its inputs
and outputs, so what an analysis read and wrote is stated instead of
inferred. ``none`` keeps Mycelium's own inferred record. The choice lives in
``.living/workflow.json``, committed so collaborators share it. Installing
the tool is left to the agent; ``references/workflow-guide.md`` says how the
tool is used in a Mycelium repository.

Usage::

    python3 setup_workflow.py [--target-dir DIR] status   # exit 2: undecided, ask the user
    python3 setup_workflow.py [--target-dir DIR] choose snakemake|dvc|none

Exit status: 0 decided, 2 undecided, 3 not a Mycelium repo / bad file /
bad arguments / the choice could not be written. Only ``status`` returns 2.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

TOOLS = ("snakemake", "dvc", "none")
EXIT_UNDECIDED = 2
EXIT_ERROR = 3
_MAX_DVC_CONFIG_BYTES = 64 * 1024

# Files that show a tool is already in use, looked for at the root and one
# analysis level down (`analysis/<name>/`), never by walking the tree.
_MARKERS = {
    "snakemake": ("Snakefile", "snakefile", "workflow/Snakefile", "workflow/snakefile",
                  "analysis/*/workflow.smk", "analysis/*/Snakefile"),
    "dvc": ("dvc.yaml", "dvc.lock", ".dvc/config", "analysis/*/dvc.yaml"),
}


def fail(message: str) -> None:
    print(f"setup_workflow: {message}", file=sys.stderr)
    raise SystemExit(EXIT_ERROR)


def load(path: Path) -> str | None:
    """The recorded tool, or None when the repository never chose."""
    if path.is_symlink():
        fail(f"{path} is a symbolic link; replace it with a regular file")
    if not path.exists():
        return None
    try:
        tool = json.loads(path.read_text(encoding="utf-8"))["workflow"]["tool"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        fail(f"cannot read {path} ({exc!r}); fix or delete it, then choose again")
    if tool not in TOOLS:
        fail(f"{path} names an unknown tool {tool!r}; fix or delete it, then choose again")
    return tool


def tools_in_use(root: Path) -> list[str]:
    return [tool for tool, patterns in _MARKERS.items()
            if any(p.is_file() for pattern in patterns for p in root.glob(pattern))]


def _read_fd_regular_text(fd: int, max_bytes: int = _MAX_DVC_CONFIG_BYTES) -> tuple[str | None, bool]:
    """Read a regular file from an open descriptor. Returns ``(text, is_safe)``."""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, False
        if st.st_size > max_bytes:
            return None, True
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, True
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace"), True
    except OSError:
        return None, True
    finally:
        os.close(fd)


def _is_symlink_open_error(exc: OSError) -> bool:
    import errno
    if exc.errno == errno.ELOOP:
        return True
    emlink = getattr(errno, "EMLINK", None)
    return emlink is not None and exc.errno == emlink


def _parse_dvc_ini_scalar(raw: str) -> str:
    """Parse a DVC/ConfigObj scalar value, handling single/double quotes and inline comments."""
    s = raw.strip()
    if not s:
        return ""
    if s[0] in ("'", '"'):
        quote = s[0]
        chars: list[str] = []
        i = 1
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                chars.append(s[i + 1])
                i += 2
                continue
            if ch == quote:
                return "".join(chars).strip()
            chars.append(ch)
            i += 1
        return "".join(chars).strip()
    for idx, ch in enumerate(s):
        if ch in ("#", ";"):
            return s[:idx].strip()
    return s


def _extract_dvc_site_cache_dir(text: str) -> tuple[bool, str]:
    """Return ``(present, value)`` for ``core.site_cache_dir`` in DVC INI text."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return False, ""
    found = False
    value = ""
    for section in parser.sections():
        if section.strip().strip("\"'").lower() != "core":
            continue
        if parser.has_option(section, "site_cache_dir"):
            found = True
            value = _parse_dvc_ini_scalar(parser.get(section, "site_cache_dir"))
    return found, value


def _inspect_dvc_site_cache(root: Path) -> str:
    """Inspect `.dvc` and its configs without following symlinks.

    Returns one of: ``"missing_dvc_dir"``, ``"unsafe"``, ``"configured"``, ``"unconfigured"``.
    """
    dvc_dir = root / ".dvc"
    try:
        st = os.lstat(dvc_dir)
    except FileNotFoundError:
        return "missing_dvc_dir"
    except OSError:
        return "unsafe"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return "unsafe"

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        dir_fd = os.open(dvc_dir, dir_flags)
    except FileNotFoundError:
        return "missing_dvc_dir"
    except OSError:
        return "unsafe"

    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    use_dir_fd = os.open in os.supports_dir_fd
    texts: dict[str, str | None] = {}
    try:
        if not stat.S_ISDIR(os.fstat(dir_fd).st_mode):
            return "unsafe"
        for name in ("config.local", "config"):
            try:
                fd = (
                    os.open(name, file_flags, dir_fd=dir_fd)
                    if use_dir_fd
                    else os.open(dvc_dir / name, file_flags)
                )
            except FileNotFoundError:
                texts[name] = None
                continue
            except OSError as exc:
                if _is_symlink_open_error(exc):
                    return "unsafe"
                texts[name] = None
                continue
            text, is_safe = _read_fd_regular_text(fd)
            if not is_safe:
                return "unsafe"
            texts[name] = text
    finally:
        os.close(dir_fd)

    for name in ("config.local", "config"):
        text = texts.get(name)
        if text is None:
            continue
        present, val = _extract_dvc_site_cache_dir(text)
        if present:
            return "configured" if val else "unconfigured"
    return "unconfigured"


def write(path: Path, tool: str) -> None:
    """Replace the file atomically: a failed write leaves the old choice and
    no temporary file, and an existing file keeps its permissions."""
    tmp = None
    try:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".workflow.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"workflow": {"tool": tool}}, indent=2) + "\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        fail(f"cannot write {path} ({exc!r}); the previous choice, if any, is unchanged")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # usage errors must not look like "undecided"
        self.print_usage(sys.stderr)
        fail(message)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="setup_workflow", description=__doc__.split("\n\n")[0])
    parser.add_argument("--target-dir", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("choose").add_argument("tool", choices=TOOLS)
    args = parser.parse_args(argv)

    living = args.target_dir / ".living"
    if living.is_symlink():
        fail(f"{living} is a symbolic link; the choice is only written inside the repository")
    if not living.is_dir():
        fail(f"{args.target_dir} is not a Mycelium repository (no .living/); pass --target-dir")
    path = living / "workflow.json"
    current = load(path)

    if args.command == "status":
        if current is None:
            print("Workflow: undecided. Ask the user how this repository should track analysis "
                  "steps: Snakemake (declared rules; standard in genomics, handles cluster runs), "
                  "DVC (declared stages with content hashes in a committed lock file), or neither "
                  "(Mycelium records what it can infer). Record the answer with "
                  "`setup_workflow.py choose snakemake`, `choose dvc`, or `choose none`, "
                  "then commit .living/workflow.json.")
            in_use = tools_in_use(args.target_dir)
            if len(in_use) == 1:
                print(f"This repository already has {in_use[0]} files; propose {in_use[0]}.")
            elif in_use:
                print(f"This repository has both {' and '.join(in_use)} files; say so and "
                      "ask the user which one to use, without recommending either.")
            return EXIT_UNDECIDED
        print(f"workflow: {current}")
        return 0

    write(path, args.tool)
    print(f"Recorded in {path}: workflow={args.tool}")
    if args.tool == "dvc":
        cache_state = _inspect_dvc_site_cache(args.target_dir)
        if cache_state == "unsafe":
            print(
                "Warning: .dvc or its config file is a symbolic link or non-regular file; "
                "replace it with a regular workspace-local directory/file before configuring "
                "core.site_cache_dir."
            )
        elif cache_state == "unconfigured":
            print(
                'Note (sandboxed agents / macOS): run '
                '`dvc config --local core.site_cache_dir "$PWD/.dvc/tmp/site-cache"` '
                "from the repository root so DVC keeps its state cache inside the repository "
                "(on macOS, DVC ignores XDG_CACHE_HOME)."
            )
        elif cache_state == "missing_dvc_dir":
            print(
                'Note (sandboxed agents / macOS): prefix `dvc init` with '
                '`DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache"`, then run '
                '`dvc config --local core.site_cache_dir "$PWD/.dvc/tmp/site-cache"` '
                "from the repository root (on macOS, DVC ignores XDG_CACHE_HOME)."
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
