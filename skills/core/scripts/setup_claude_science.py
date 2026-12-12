#!/usr/bin/env python3
"""Record what a repository does about the Claude Science core plugin.

Claude Science is a set of Claude Code plugins hosted on claude.ai. Its core
plugin (``claude-science@claudeai-claude-science``) runs analysis in its own
cells, which Mycelium's hooks do not see, and tells the agent to keep all
analysis out of the shell, which is where Mycelium works. This script finds
out whether that plugin is enabled for a repository and records the user's
answer in ``.living/claude-science.json``, committed so collaborators share
it. ``references/claude-science.md`` explains the conflict.

Usage::

    python3 setup_claude_science.py [--target-dir DIR] status   # exit 2: ask the user
    python3 setup_claude_science.py [--target-dir DIR] choose off|keep

``choose off`` turns the plugin off for this repository only (the host's
``local`` scope) and records that; the plugin stays available in the user's
other projects. ``choose keep`` records that the user wants it left on, and
changes nothing on the host.

Exit status: 0 nothing to ask, 2 ask the user, 3 not a Mycelium repo / bad
file / bad arguments / the plugin could not be turned off / the choice could
not be written. Only ``status`` returns 2. A plugin state that cannot be read
is reported and is never a reason to ask.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PLUGIN_ID = "claude-science@claudeai-claude-science"
CHOICES = ("off", "keep")
DISABLE_ARGS = ("plugin", "disable", PLUGIN_ID, "--scope", "local")
EXIT_ASK = 2
EXIT_ERROR = 3
_CLI_TIMEOUT_SECONDS = 30
_RECORD_MAX_BYTES = 4096  # the record is one short object; larger is malformed
_GUIDE = "skills/core/references/claude-science.md"
_MANUAL = "claude " + " ".join(DISABLE_ARGS)
_WHY = (
    "Mycelium and that plugin give opposite instructions about where analysis runs. "
    "The plugin runs it in its own cells and says to keep it out of the shell; Mycelium's "
    "hooks, lineage record and Stop check see only the shell and file edits, so a cell's "
    "runs are not recorded. It also exports into analysis/<name>/, which Mycelium uses."
)
_KEEP_NOTE = (
    "Its cell runs are not in Mycelium's record: results that are kept still come from "
    "scripts run through the shell or the repository's workflow tool."
)


def fail(message: str) -> None:
    print(f"setup_claude_science: {message}", file=sys.stderr)
    raise SystemExit(EXIT_ERROR)


def load(path: Path) -> str | None:
    """The recorded choice, or None when the repository never chose."""
    if path.is_symlink():
        fail(f"{path} is a symbolic link; replace it with a regular file")
    if not path.exists():
        return None
    if not path.is_file():  # a FIFO would block the read; a directory cannot be one
        fail(f"{path} is not a regular file; replace it, then choose again")
    try:
        with path.open("rb") as handle:
            raw = handle.read(_RECORD_MAX_BYTES + 1)
        if len(raw) > _RECORD_MAX_BYTES:
            raise ValueError(f"larger than {_RECORD_MAX_BYTES} bytes")
        choice = json.loads(raw.decode("utf-8"))["claude_science"]["core_plugin"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        fail(f"cannot read {path} ({exc!r}); fix or delete it, then choose again")
    if choice not in CHOICES:
        fail(f"{path} holds an unknown choice {choice!r}; fix or delete it, then choose again")
    return choice


def write(path: Path, choice: str) -> None:
    """Replace the file atomically: a failed write leaves the old choice and
    no temporary file, and an existing file keeps its permissions."""
    tmp = None
    try:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".claude-science.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"claude_science": {"core_plugin": choice}}, indent=2) + "\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        fail(f"cannot write {path} ({exc!r}); the previous choice, if any, is unchanged")


def _claude(root: Path, *args: str) -> tuple[int, str] | str:
    """Run the `claude` CLI in `root`: (exit status, stdout), or why it could not run.

    The host reports and changes the plugin state that applies to its working
    directory, so every call runs in the repository. The program must come
    from an absolute PATH entry: a relative one could resolve to a file the
    repository supplies.
    """
    cli = shutil.which("claude")
    if cli is None:
        return "no `claude` command on PATH"
    if not os.path.isabs(cli):
        return f"`claude` resolves through a relative PATH entry ({cli})"
    try:
        done = subprocess.run(
            [cli, *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=_CLI_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"`claude {' '.join(args)}` did not finish in {_CLI_TIMEOUT_SECONDS} s"
    except OSError as exc:
        return f"`claude` could not be started ({exc!r})"
    return done.returncode, done.stdout


def plugin_state(root: Path) -> tuple[bool | None, str]:
    """Whether the core plugin is enabled for `root`.

    (True, "") enabled in some scope; (False, "") installed nowhere or off in
    every scope; (None, reason) when the host's answer cannot be read, which
    is never treated as either.
    """
    result = _claude(root, "plugin", "list", "--json")
    if isinstance(result, str):
        return None, result
    status, out = result
    if status != 0:
        return None, f"`claude plugin list --json` exited {status}"
    try:
        plugins = json.loads(out)
    except ValueError:
        return None, "`claude plugin list --json` did not print JSON"
    if not isinstance(plugins, list) or not all(isinstance(p, dict) for p in plugins):
        return None, "`claude plugin list --json` did not print a list of plugins"
    flags = [p.get("enabled") for p in plugins if p.get("id") == PLUGIN_ID]
    if not all(isinstance(flag, bool) for flag in flags):
        return None, f"`claude plugin list --json` gave no true/false `enabled` for {PLUGIN_ID}"
    return any(flags), ""


def turn_off(root: Path) -> None:
    """Turn the plugin off for this repository, or fail without recording."""
    enabled, reason = plugin_state(root)
    if enabled is None:
        fail(f"could not check the plugin ({reason}). Nothing was changed or recorded. "
             f"Run `{_MANUAL}` from the repository root, then `choose off` again.")
    if not enabled:
        return
    result = _claude(root, *DISABLE_ARGS)
    if isinstance(result, str) or result[0] != 0:
        detail = result if isinstance(result, str) else f"it exited {result[0]}"
        fail(f"`{_MANUAL}` failed ({detail}). Nothing was recorded. Ask the user to run "
             "that command from the repository root, then `choose off` again.")
    enabled, reason = plugin_state(root)
    if enabled is not False:
        why = reason or "another settings file with higher precedence may turn it on"
        fail(f"`{_MANUAL}` ran, but {PLUGIN_ID} is still enabled here or could not be "
             f"checked ({why}). Nothing was recorded.")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # usage errors must not look like a question
        self.print_usage(sys.stderr)
        fail(message)


def _status(root: Path, current: str | None) -> int:
    # Claude Code sets CLAUDECODE in the shells it starts for the agent. A
    # Codex or Antigravity session on a machine that also has Claude Code
    # must not be asked about a plugin its host never loads.
    if not os.environ.get("CLAUDECODE"):
        print("claude-science: not running under Claude Code, where the plugin loads; "
              "nothing to check." + (f" Recorded choice: {current}." if current else ""))
        return 0
    if current == "keep":
        print(f"claude-science core plugin: keep (recorded). {_KEEP_NOTE}")
        return 0
    enabled, reason = plugin_state(root)
    if enabled is None:
        print(f"claude-science: could not check the plugin ({reason}); nothing to ask."
              + (f" Recorded choice: {current}." if current else ""))
        return 0
    if not enabled:
        print("claude-science core plugin: off in this repository"
              + (" (recorded)." if current else " (not enabled; no choice needed)."))
        return 0
    if current == "off":
        print(f"claude-science: this repository records the core plugin ({PLUGIN_ID}) as off, "
              "but it is enabled on this machine. Ask the user before changing their setup. "
              "`setup_claude_science.py choose off` turns it off for this repository only; "
              "`choose keep` records that it stays on. " + _WHY + f" Details: {_GUIDE}.")
        return EXIT_ASK
    print(f"claude-science: the core plugin ({PLUGIN_ID}) is enabled in this repository and "
          "no choice is recorded. Ask the user, strongly recommending off. " + _WHY
          + " Turning it off here changes this repository only: it stays available in the "
          "user's other projects, "
          "and the Claude Science domain plugins (sci-*) are not affected. Record the answer "
          "with `setup_claude_science.py choose off` (turns it off for this repository and "
          "records that) or `choose keep` (leaves it on and records that), then commit "
          f".living/claude-science.json. Details: {_GUIDE}.")
    return EXIT_ASK


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="setup_claude_science", description=__doc__.split("\n\n")[0])
    parser.add_argument("--target-dir", type=Path, default=Path.cwd())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("choose").add_argument("choice", choices=CHOICES)
    args = parser.parse_args(argv)

    living = args.target_dir / ".living"
    if living.is_symlink():
        fail(f"{living} is a symbolic link; the choice is only written inside the repository")
    if not living.is_dir():
        fail(f"{args.target_dir} is not a Mycelium repository (no .living/); pass --target-dir")
    path = living / "claude-science.json"
    current = load(path)

    if args.command == "status":
        return _status(args.target_dir, current)

    if args.choice == "off":
        turn_off(args.target_dir)
    write(path, args.choice)
    if args.choice == "off":
        print(f"Recorded in {path}: core_plugin=off. {PLUGIN_ID} is off for this repository "
              "only; a session already running keeps it until it restarts.")
    else:
        print(f"Recorded in {path}: core_plugin=keep. {_KEEP_NOTE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
