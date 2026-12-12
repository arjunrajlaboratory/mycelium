#!/usr/bin/env python3
"""Diff-scoped auto-scilintr hook for Mycelium (Pillar B).

Runs `scilintr` on PostToolUse file edits across Claude Code, Codex, and
Antigravity, scoped to git diff hunks (±2 lines) for tracked files and top-5
findings for untracked files. Tracks finding resolution (`resolved_fixed` vs
`resolved_waived` via `# ANALYSIS_OK[...]`) and deduplicates unchanged findings
per session.

Fail-open by design: outside Mycelium repos, when disabled, when `scilintr`
is absent, on symlink violations, or on unexpected errors, emits nothing and
never blocks tool calls.

Stdlib-only and Python 3.9+ compatible.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, deque
from datetime import datetime, timezone
import errno
import fnmatch
import hashlib
import heapq
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, NamedTuple
import uuid

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import hook_budget as hb  # noqa: E402
from mycelium_locks import (  # noqa: E402
    LockError,
    _VALID_SESSION_ID_RE,
    atomic_write_text,
    durable_path_lock,
    find_living_repo_root as _find_living_repo_root,
    path_has_symlink_component as _path_has_symlink_component,
    safe_is_symlink as _safe_is_symlink,
    sanitize_session_id as _sanitize_session_id,
)

MAX_CONTEXT_CHARS = 1200
MAX_UNTRACKED_FINDINGS = 5
SCILINTR_TIMEOUT_SECONDS = 3.0
GIT_TIMEOUT_SECONDS = 2.0
# Overall budget for one hook call: files not reached in time are recorded as
# `lint_unmeasured` with reason `timeout` instead of linted one after another.
LINT_BUDGET_SECONDS = 10.0

_PATCH_FILE_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(.+?)\s*$", re.MULTILINE
)
_PATCH_MOVE_RE = re.compile(r"^\*\*\*\s+Move\s+to:\s*(.+?)\s*$", re.MULTILINE)
_HUNK_HEADER_RE = re.compile(
    r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE
)
_SCILINTR_LINE_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s*\[(?P<rule>[^\]]+)\]\s*(?P<msg>.+)$"
)
_WAIVER_RE = re.compile(r"#\s*ANALYSIS_OK\[[^\]]+\]")
_TEXT_ERROR_RE = re.compile(r"^(?:error|fatal)\s*:", re.IGNORECASE)

SUPPORTED_EXTENSIONS = frozenset({".py", ".R", ".r"})
EXCLUDED_SEGMENTS = frozenset(
    {
        ".living",
        ".mycelium",
        ".git",
        ".claude",
        ".codex",
        ".agents",
        "_agents",
        ".agent",
        "skills",
        "docs",
        "tools",
        "tests",
        "test",
        "__pycache__",
        "site-packages",
    }
)
EXCLUDED_FILENAMES_EXACT = frozenset({"conftest.py", "setup.py"})
EXCLUDED_FILENAME_GLOBS = (
    "test_*.py",
    "*_test.py",
    "test-*.R",
    "test_*.R",
    "test-*.r",
    "test_*.r",
)

# lintr finds `.lintr` (or `.lintr.R`, also under `.github/linters/`) from the
# linted file's own directory upward, whatever the working directory, and
# evaluates its fields as R code: an untrusted repository could run code. Point
# it at a config name that can never exist (one path component longer than any
# filesystem allows), before scilintr loads lintr; the env var is lintr's
# default for that option. This also skips the user's own `~/.lintr`, and
# `parse_settings = FALSE` keeps lintr from reading any config at all.
#
# The edited file is linted on its own. scilintr's R `main(file)` calls
# `lint_project(file)`, which lists no files for a file path, so it reports
# nothing (an upstream bug); and the exported `lint_file()` turns any lintr
# error into an empty result. Both would read as "measured clean" and close
# earlier findings. So this runs lintr with scilintr's own per-file linters and
# waivers, and exits with a status that cannot mean "clean" whenever it could
# not measure: 2 package missing, 3 driver error (including scilintr internals
# this expects being absent), 4 the file does not parse. Exit 0 is clean and 1
# means findings, printed as `file:line:col: [rule] message`.
_R_SCILINTR_EXPR = (
    'local({ nf <- strrep("x", 300); Sys.setenv(R_LINTR_LINTER_FILE = nf); '
    "options(lintr.linter_file = nf) }); "
    'if (!requireNamespace("scilintr", quietly = TRUE)) quit(status = 2); '
    "local({ "
    "p <- commandArgs(trailingOnly = TRUE)[1]; "
    'ns <- asNamespace("scilintr"); '
    'need <- c("per_file_linters", "lint_to_finding", "apply_waivers"); '
    "if (is.na(p) || !file.exists(p) || "
    "!all(vapply(need, exists, logical(1), envir = ns, inherits = FALSE))) quit(status = 3); "
    "lints <- tryCatch(lintr::lint(p, linters = ns$per_file_linters(), cache = FALSE, "
    "parse_settings = FALSE), error = function(e) NULL); "
    "if (is.null(lints)) quit(status = 3); "
    'if (any(vapply(lints, function(l) identical(as.character(l$linter), "error"), '
    "logical(1)))) quit(status = 4); "
    "fs <- tryCatch(ns$apply_waivers(lapply(lints, ns$lint_to_finding), "
    'paste(readLines(p, warn = FALSE), collapse = "\\n")), error = function(e) NULL); '
    "if (is.null(fs)) quit(status = 3); "
    'for (f in fs) cat(sprintf("%s:%d:1: [%s] %s\\n", f$file, as.integer(f$line), '
    'f$rule, gsub("[\\r\\n]+", " ", f$message))); '
    "quit(status = if (length(fs)) 1L else 0L) "
    "})"
)


def _find_unresolved_repo_root(cwd: Path) -> Path | None:
    """Walk up unresolved `cwd` to support mapping symlinked prefix aliases (e.g. /var)."""
    try:
        cur = Path(os.path.abspath(cwd))
    except OSError:
        return None
    for candidate in (cur, *cur.parents):
        living = candidate / ".living"
        try:
            if living.is_dir() and not _safe_is_symlink(living):
                return candidate
            if (candidate / ".git").exists() or _safe_is_symlink(candidate / ".git"):
                return None
        except OSError:
            return None
    return None


def _read_linters_policy(repo_root: Path) -> dict[str, bool]:
    """Safely read `<repo_root>/.living/linters.json`; absent/invalid fails closed (disabled)."""
    linters_path = repo_root / ".living" / "linters.json"
    if not linters_path.exists() or _path_has_symlink_component(
        linters_path, stop_at=repo_root
    ):
        return {}
    if not linters_path.is_file():
        return {}
    try:
        data = json.loads(linters_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    inner = data.get("linters")
    if isinstance(inner, dict):
        return {str(k): v for k, v in inner.items() if isinstance(v, bool)}
    return {str(k): v for k, v in data.items() if isinstance(v, bool)}


def _is_linter_enabled_for_ext(ext: str, policy: dict[str, bool]) -> bool:
    """Enabled only when explicitly opted in via `.living/linters.json`."""
    if ext == ".py":
        return policy.get("scilintr") is True
    if ext in (".R", ".r"):
        return policy.get("scilintr-r") is True
    return False


def linter_opted_in(repo_root: Path, ext: str | None = None) -> bool:
    """Whether `repo_root` opted in to auto-lint for `ext`, or for any file type when None.

    A cheap gate for callers (the Antigravity adapter) that would otherwise do
    expensive work before `run_auto_lint` reaches the same policy check.
    """
    policy = _read_linters_policy(Path(repo_root))
    exts = (ext,) if ext is not None else (".py", ".R")
    return any(_is_linter_enabled_for_ext(e, policy) for e in exts)


def is_any_linter_enabled(repo_root: Path) -> bool:
    """Return True when at least one scilintr linter is enabled in `.living/linters.json`."""
    return linter_opted_in(repo_root)


def _anchored(launcher: str | None) -> str | None:
    """`launcher` made absolute against this process's directory, symlinks kept.

    The linter runs from an empty temporary directory, so a launcher named
    relative to the hook's directory (`./.venv/bin/scilintr`, or one found
    through a relative PATH entry) must be anchored first. It is not resolved:
    a venv's `bin/python` is a symlink whose name selects the venv.
    """
    if not launcher:
        return None
    return os.path.abspath(launcher)


def _resolve_linter_cmd(ext: str) -> list[str] | None:
    """Return command prefix for linting `ext`, or None if linter is unavailable.

    The launcher (first element) is always an absolute path.
    """
    cmd = _resolve_linter_cmd_unanchored(ext)
    if not cmd:
        return None
    first = _anchored(cmd[0])
    return [first, *cmd[1:]] if first else None


def _resolve_linter_cmd_unanchored(ext: str) -> list[str] | None:
    if ext == ".py":
        if "MYCELIUM_SCILINTR_BIN" in os.environ:
            env_bin = os.environ["MYCELIUM_SCILINTR_BIN"].strip()
            if not env_bin:
                return None
            if os.sep in env_bin:
                p = Path(env_bin)
                return [str(p)] if p.is_file() and os.access(p, os.X_OK) else None
            found = shutil.which(env_bin)
            return [found] if found else None
        which = shutil.which("scilintr")
        if which:
            return [which]
        try:
            if importlib.util.find_spec("scilintr") is not None:
                # Isolated (-I): never import a `scilintr/` from the working
                # directory or PYTHONPATH in place of the installed package.
                return [sys.executable, "-I", "-m", "scilintr"]
        except (ImportError, ValueError, OSError):
            pass
        return None

    if ext in (".R", ".r"):
        if "MYCELIUM_RSCRIPT_BIN" in os.environ:
            env_r = os.environ["MYCELIUM_RSCRIPT_BIN"].strip()
            if not env_r:
                return None
            rscript = (
                env_r
                if (os.sep in env_r and Path(env_r).is_file() and os.access(env_r, os.X_OK))
                else shutil.which(env_r)
            )
        else:
            rscript = shutil.which("Rscript")
        if not rscript:
            return None
        # The linter runs from a fresh empty directory (see _lint_file), so R never
        # finds the edited repository's ./.Rprofile, ./.Renviron or ./.RData. The
        # user's own ~/.Rprofile and ~/.Renviron still load: they often set the
        # library that holds scilintr. --vanilla would skip those too.
        return [rscript, "-e", _R_SCILINTR_EXPR]

    return None


def _is_tool_error(payload: dict[str, Any]) -> bool:
    """Return True if the PostToolUse payload indicates the edit tool failed."""
    if payload.get("is_error") or payload.get("error"):
        return True
    resp = payload.get("tool_response")
    if isinstance(resp, dict):
        if resp.get("is_error") or resp.get("error"):
            return True
        if resp.get("success") is False:
            return True
        for key in ("exit_code", "exitCode", "returncode", "exit_status"):
            val = resp.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val != 0:
                return True
    elif isinstance(resp, str):
        stripped = resp.strip()
        if _TEXT_ERROR_RE.match(stripped) or "invalid patch context" in stripped.lower():
            return True
    elif isinstance(resp, list):
        # Codex code-mode output list of {"type": ..., "text": ...}
        for item in resp:
            if not isinstance(item, dict):
                continue
            txt = item.get("text")
            if not isinstance(txt, str) or not txt.strip():
                continue
            try:
                parsed = json.loads(txt)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                if parsed.get("is_error") or parsed.get("error"):
                    return True
                for key in ("exit_code", "exitCode", "returncode", "exit_status"):
                    val = parsed.get(key)
                    if isinstance(val, int) and not isinstance(val, bool) and val != 0:
                        return True
    return False


def _parse_apply_patch_targets(patch_text: str) -> list[str]:
    """Extract written/updated/moved-to file paths from a Codex apply_patch block."""
    targets: list[tuple[str, str]] = []
    for line in patch_text.splitlines():
        m_file = _PATCH_FILE_RE.match(line)
        if m_file:
            header = line.strip()
            raw_path = m_file.group(1).strip()
            action = "deleted" if "Delete File:" in header else "written"
            targets.append((raw_path, action))
            continue
        m_move = _PATCH_MOVE_RE.match(line)
        if m_move and targets and targets[-1][1] == "written":
            source, _ = targets.pop()
            targets.append((source, "deleted"))
            targets.append((m_move.group(1).strip(), "written"))
    return [p for p, action in targets if action == "written" and p]


def _extract_edited_paths(payload: dict[str, Any]) -> list[str]:
    """Extract unique edited target file paths from Claude, Codex, or Antigravity payloads."""
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "").strip()
    raw_ti = payload.get("tool_input")
    patch_strings: list[str] = []
    tool_input: dict[str, Any] = {}

    if isinstance(raw_ti, str):
        try:
            decoded = json.loads(raw_ti)
            if isinstance(decoded, dict):
                tool_input = decoded
            elif "*** " in raw_ti:
                patch_strings.append(raw_ti)
        except ValueError:
            if "*** " in raw_ti:
                patch_strings.append(raw_ti)
    elif isinstance(raw_ti, dict):
        tool_input = raw_ti

    paths: list[str] = []
    seen: set[str] = set()

    def add(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s and "\0" not in s and s not in seen:
                seen.add(s)
                paths.append(s)

    for key in ("file_path", "path", "notebook_path", "target_file"):
        add(tool_input.get(key))

    for list_key in ("file_paths", "paths"):
        vals = tool_input.get(list_key)
        if isinstance(vals, list):
            for item in vals:
                add(item)

    if tool_name == "MultiEdit" or isinstance(tool_input.get("edits"), list):
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict):
                    add(item.get("file_path"))

    if (
        tool_name == "apply_patch"
        or any(k in tool_input for k in ("patch", "input", "raw_input"))
        or patch_strings
    ):
        for key in ("command", "patch", "input", "raw_input"):
            val = tool_input.get(key)
            if isinstance(val, str) and "*** " in val:
                patch_strings.append(val)
        for val in tool_input.values():
            if isinstance(val, str) and "*** Begin Patch" in val and val not in patch_strings:
                patch_strings.append(val)
        for ptxt in patch_strings:
            for p in _parse_apply_patch_targets(ptxt):
                add(p)

    return paths


def _resolve_repo_file(
    raw_path: str,
    *,
    repo_root: Path,
    unresolved_root: Path | None,
    base_cwd: Path,
) -> tuple[Path, str] | None:
    """Resolve `raw_path` inside `repo_root`, rejecting escapes and symlinks."""
    if not raw_path or "\0" in raw_path:
        return None
    p = Path(raw_path)
    if p.is_absolute():
        cand = Path(os.path.abspath(p))
    else:
        cand = Path(os.path.abspath(base_cwd / p))

    rel: Path | None = None
    try:
        rel = cand.relative_to(repo_root)
    except ValueError:
        if unresolved_root is not None:
            try:
                rel = cand.relative_to(unresolved_root)
                cand = repo_root / rel
            except ValueError:
                return None
        else:
            return None

    if not rel.parts:
        return None
    if _path_has_symlink_component(cand, stop_at=repo_root):
        return None
    try:
        if not cand.is_file():
            return None
    except OSError:
        return None
    return cand, rel.as_posix()


def _is_excluded_relpath(relpath: str) -> bool:
    """Return True if `relpath` is not an analysis Python/R source file."""
    posix = PurePosixPath(relpath)
    suffix = posix.suffix
    if suffix not in SUPPORTED_EXTENSIONS:
        return True
    for seg in posix.parts[:-1]:
        if seg in EXCLUDED_SEGMENTS or seg.lower() in EXCLUDED_SEGMENTS:
            return True
    name = posix.name
    if name in EXCLUDED_FILENAMES_EXACT or name.lower() in EXCLUDED_FILENAMES_EXACT:
        return True
    low_name = name.lower()
    for pat in EXCLUDED_FILENAME_GLOBS:
        if fnmatch.fnmatch(low_name, pat.lower()):
            return True
    return False


def _parse_diff_intervals(diff_text: str) -> list[tuple[int, int]]:
    """Parse unified-0 diff hunk headers into inclusive [start, end] line intervals."""
    intervals: list[tuple[int, int]] = []
    for match in _HUNK_HEADER_RE.finditer(diff_text):
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count == 0:
            lo = max(1, start - 2)
            hi = start + 2
        else:
            lo = max(1, start - 2)
            hi = start + count - 1 + 2
        intervals.append((lo, hi))
    return intervals


class _GitTimeout(Exception):
    """A git call hit its timeout or the hook's overall deadline."""


def _git(repo_root: Path, args: list[str], deadline: float | None) -> subprocess.CompletedProcess[str]:
    """Run one git command, bounded by GIT_TIMEOUT_SECONDS and the remaining budget."""
    timeout = GIT_TIMEOUT_SECONDS
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise _GitTimeout()
    try:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _GitTimeout() from exc


def _get_diff_intervals(
    repo_root: Path, relpath: str, *, deadline: float | None = None
) -> tuple[bool, list[tuple[int, int]], str]:
    """Return `(is_tracked, touched_line_intervals, failure)` for `relpath`.

    `failure` is "" when the diff was read, so empty intervals really mean "no
    changes". Otherwise it names why the diff is unknown ("timeout" for a git
    timeout or the hook's deadline, "git_error" when git failed), and the
    caller must record the file as unmeasured rather than unchanged.

    Only two git outcomes are scope rather than failure: a path git does not
    track (linted whole, as untracked) and an unborn HEAD (the unstaged and
    staged diffs stand in for `diff HEAD`). A repository with no `.git`
    anywhere is untracked too. Any other nonzero exit (an unreadable index, a
    failing diff) or a git that cannot start is a failure, never "untracked"
    and never "no changes".
    """
    try:
        ls_res = _git(repo_root, ["ls-files", "--error-unmatch", "--", relpath], deadline)
    except _GitTimeout:
        return False, [], "timeout"
    except (OSError, subprocess.SubprocessError):
        return (False, [], "") if not _has_git_dir(repo_root) else (False, [], "git_error")

    # Exit statuses, not messages (git localizes them): `--error-unmatch` exits 1
    # for a path it does not track; a fatal error (unreadable index, not a
    # repository) exits 128.
    if ls_res.returncode == 1:
        return False, [], ""  # not tracked: scope, not failure
    if ls_res.returncode != 0:
        return (False, [], "") if not _has_git_dir(repo_root) else (False, [], "git_error")

    try:
        diff_res = _git(repo_root, ["diff", "-U0", "HEAD", "--", relpath], deadline)
    except _GitTimeout:
        return True, [], "timeout"
    except (OSError, subprocess.SubprocessError):
        return True, [], "git_error"

    if diff_res.returncode == 0:
        return True, _parse_diff_intervals(diff_res.stdout), ""

    # `diff HEAD` failed: only an unborn HEAD (which resolves to nothing, quietly)
    # falls back to the unstaged and staged diffs.
    try:
        head_res = _git(repo_root, ["rev-parse", "--verify", "--quiet", "HEAD"], deadline)
    except _GitTimeout:
        return True, [], "timeout"
    except (OSError, subprocess.SubprocessError):
        return True, [], "git_error"
    if head_res.returncode != 1 or head_res.stdout.strip() or head_res.stderr.strip():
        return True, [], "git_error"

    intervals: list[tuple[int, int]] = []
    for extra in ((), ("--cached",)):
        try:
            res = _git(repo_root, ["diff", *extra, "-U0", "--", relpath], deadline)
        except _GitTimeout:
            return True, [], "timeout"
        except (OSError, subprocess.SubprocessError):
            return True, [], "git_error"
        if res.returncode != 0:
            return True, [], "git_error"
        intervals.extend(_parse_diff_intervals(res.stdout))
    return True, intervals, ""


def _has_git_dir(repo_root: Path) -> bool:
    """Whether `repo_root` or an ancestor holds `.git` (a git repository is expected)."""
    for candidate in (repo_root, *repo_root.parents):
        try:
            if os.path.lexists(candidate / ".git"):
                return True
        except OSError:
            return True
    return False


def _git_object(repo_root: Path, args: list[str], deadline: float | None) -> str | None:
    """One object id from git, or None when git failed.

    Raises `_GitTimeout` at the per-call timeout or the hook's overall deadline: an
    unknown answer, which the caller records as unmeasured, never as "no such object".
    """
    try:
        res = _git(repo_root, args, deadline)
    except (OSError, subprocess.SubprocessError):
        return None
    out = res.stdout.strip()
    return out if res.returncode == 0 and out else None


def _git_blob_at_head(
    repo_root: Path, relpath: str, *, deadline: float | None = None
) -> str | None:
    """Blob id of `relpath` in HEAD, or None (untracked, unborn HEAD, or git failed)."""
    return _git_object(repo_root, ["rev-parse", "--verify", "-q", f"HEAD:./{relpath}"], deadline)


def _git_blob_of_worktree(
    repo_root: Path, relpath: str, *, deadline: float | None = None
) -> str | None:
    """Blob id the working-tree `relpath` would have if added, or None if git failed."""
    return _git_object(repo_root, ["hash-object", "--", relpath], deadline)


def _line_in_intervals(line: int, intervals: list[tuple[int, int]]) -> bool:
    return any(lo <= line <= hi for lo, hi in intervals)


def _touched_indices(
    findings: list[dict[str, Any]], tracked: bool, intervals: list[tuple[int, int]]
) -> set[int]:
    """Indices of findings on lines the session changed (all of an untracked file)."""
    if not tracked:
        return set(range(len(findings)))
    return {ci for ci, f in enumerate(findings) if _line_in_intervals(int(f["line"]), intervals)}


def _short_hash(snippet: str) -> str:
    return hashlib.sha256(snippet.encode("utf-8", errors="replace")).hexdigest()[:16]


def _line_hash(lines: list[str], line_no: int) -> str:
    """Hash of the stripped flagged line alone: its text, wherever it is."""
    return _short_hash(lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else "")


def _context_hash(lines: list[str], line_no: int) -> str:
    """Hash of the stripped flagged line and one line either side.

    The same formula keyed findings before outcome tracking (state without a
    `version`), so a migrated finding's old `line_hash` is its `ctx_hash`.
    """
    lo = max(0, line_no - 2)
    hi = min(len(lines), line_no + 1)
    return _short_hash("\n".join(ln.strip() for ln in lines[lo:hi]))


def _has_waiver_near(lines: list[str], prev_line: int) -> bool:
    """Check 1-indexed [prev_line - 4, prev_line + 1] for `# ANALYSIS_OK[...]`."""
    lo = max(0, prev_line - 5)
    hi = min(len(lines), prev_line + 1)
    for ln in lines[lo:hi]:
        if _WAIVER_RE.search(ln):
            return True
    return False


def _run_scilintr(
    cmd_prefix: list[str], abs_path: Path, lines: list[str]
) -> list[dict[str, Any]] | None:
    """Invoke scilintr on `abs_path` and parse findings; return None on tool failure."""
    return _lint_file(cmd_prefix, abs_path, lines)[0]


def _timeout_until(deadline: float | None) -> float:
    """One linter call's timeout: the per-call limit, cut short by the hook's overall deadline."""
    if deadline is None:
        return SCILINTR_TIMEOUT_SECONDS
    return min(SCILINTR_TIMEOUT_SECONDS, deadline - time.monotonic())


def _lint_file(
    cmd_prefix: list[str],
    abs_path: Path,
    lines: list[str],
    *,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]] | None, str]:
    """Return `(findings, "")`, or `(None, reason)` when the linter could not measure the file.

    An empty result counts as "measured clean" only when the linter exited 0 and,
    for Python, the file parses: scilintr exits 0 with no output on a file it
    cannot parse, so without the parse check a syntax error would read as clean
    and close every earlier finding as fixed. Exit 1 means "findings reported";
    exit 1 with nothing parseable is a crash (an R error exits 1) or an output
    format this parser does not understand.

    The linter runs from an empty temporary directory, never the edited
    repository: R reads `.Rprofile`, `.Renviron` and `.RData` from its working
    directory, and Python puts it on `sys.path`. `abs_path` is absolute, so the
    working directory does not change what is linted.
    """
    timeout = _timeout_until(deadline)
    if timeout <= 0:
        return None, "timeout"
    try:
        with tempfile.TemporaryDirectory(prefix="mycelium-lint-") as neutral_cwd:
            proc = subprocess.run(
                [*cmd_prefix, str(abs_path)],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                cwd=neutral_cwd,
            )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "linter_error"

    if proc.returncode == 4 and abs_path.suffix in (".R", ".r"):
        return None, "parse_error"  # the R driver's "does not parse" (see _R_SCILINTR_EXPR)
    if proc.returncode not in (0, 1):
        return None, "linter_error"

    findings: list[dict[str, Any]] = []
    for raw_line in proc.stdout.splitlines():
        m = _SCILINTR_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        line_no = int(m.group("line"))
        rule = m.group("rule").strip()
        msg = m.group("msg").strip()
        findings.append(
            {
                "line": line_no,
                "rule": rule,
                "msg": msg,
                "line_hash": _line_hash(lines, line_no),
                "ctx_hash": _context_hash(lines, line_no),
            }
        )
    if proc.returncode == 1 and not findings:
        return None, "linter_error"
    if not findings and abs_path.suffix == ".py":
        reason = _python_parse_status(cmd_prefix, abs_path, deadline=deadline)
        if reason:
            return None, reason
    return findings, ""


# Exit 3: not decodable, exit 4: not parseable, as scilintr reads and parses a file
# (`Path.read_text()` then `ast.parse`); it skips such a file silently.
_PARSE_CHECK_SRC = (
    "import ast, sys\n"
    "from pathlib import Path\n"
    "p = Path(sys.argv[1])\n"
    "try:\n"
    "    src = p.read_text()\n"
    "except UnicodeDecodeError:\n"
    "    sys.exit(3)\n"
    "try:\n"
    "    ast.parse(src, filename=str(p))\n"
    "except SyntaxError:\n"
    "    sys.exit(4)\n"
)


def _linter_python(cmd_prefix: list[str]) -> list[str] | None:
    """The Python interpreter scilintr runs under, or None when it cannot be told.

    Read from `python [-I] -m scilintr`, or from the `#!` line of the `scilintr`
    script (also `#!/usr/bin/env python3`). Any other launcher returns None.
    """
    if (
        len(cmd_prefix) >= 3
        and cmd_prefix[-2:] == ["-m", "scilintr"]
        and all(opt.startswith("-") and opt != "-m" for opt in cmd_prefix[1:-2])
    ):
        return [cmd_prefix[0]]
    if not cmd_prefix:
        return None
    try:
        with open(cmd_prefix[0], "rb") as fh:
            first = fh.readline(512)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    parts = first[2:].decode("utf-8", "replace").split()
    if parts and os.path.basename(parts[0]) == "env" and len(parts) == 2:
        found = shutil.which(parts[1])
        parts = [os.path.abspath(found)] if found else []
    if len(parts) != 1 or not os.path.basename(parts[0]).startswith("python"):
        return None
    return [parts[0]]


def _python_parse_status(
    cmd_prefix: list[str], abs_path: Path, *, deadline: float | None = None
) -> str:
    """"" when scilintr could have read and parsed `abs_path`; otherwise the reason it could not.

    scilintr exits 0 with no output on a file it cannot decode or parse, so an
    empty result is "measured clean" only after this check. The check runs under
    scilintr's own interpreter where it can be found, because syntax accepted by
    one Python version is rejected by another; otherwise it runs in this process.
    """
    interp = _linter_python(cmd_prefix)
    if interp:
        timeout = _timeout_until(deadline)
        if timeout <= 0:
            return "timeout"
        try:
            with tempfile.TemporaryDirectory(prefix="mycelium-lint-") as neutral_cwd:
                res = subprocess.run(
                    [*interp, "-I", "-c", _PARSE_CHECK_SRC, str(abs_path)],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    cwd=neutral_cwd,
                )
        except subprocess.TimeoutExpired:
            return "timeout"
        except (OSError, subprocess.SubprocessError):
            res = None
        if res is not None:
            if res.returncode == 0:
                return ""
            if res.returncode == 3:
                return "decode_error"
            if res.returncode == 4:
                return "parse_error"
        # The interpreter did not run or crashed: fall back to this process.
    try:
        src = abs_path.read_text()
    except UnicodeDecodeError:
        return "decode_error"
    except OSError:
        return "unreadable"
    try:
        ast.parse(src, filename=str(abs_path))
    except (SyntaxError, ValueError):
        return "parse_error"
    return ""


def _unmeasured_event(
    now_iso: str, session_id: str, relpath: str, phase: str, reason: str, pending: int
) -> dict[str, Any]:
    """One `lint_unmeasured` row: the linter could not measure `relpath`; not an outcome."""
    return {
        "ts": now_iso,
        "session_id": session_id or "shared",
        "event": "lint_unmeasured",
        "relpath": relpath,
        "phase": phase,
        "reason": reason,
        "pending": int(pending),
    }


def lint_root_for(cwd: Path) -> Path | None:
    """The repository whose auto-lint state a hook in `cwd` uses, or None.

    The nearest non-symlink `.living/` at or above `cwd`, not past a `.git`: a
    subproject with its own `.living/` inside a larger repository is its own root.
    The edit hook and Stop both resolve through this, so Stop reads the records the
    edit hook wrote for the same directory.
    """
    return _find_living_repo_root(cwd)


def lint_state_dir(root: Path, session_id: str) -> Path:
    """Where auto-lint keeps `session_id`'s state under `root`: `<root>/.mycelium/sessions/<id>`.

    Always the root's own `.mycelium/`, never the lifecycle's `MYCELIUM_STATE_DIR`
    override: every reader (Stop, SessionStart's adaptive health, the Antigravity
    adapter) looks here. Without a session id, `<root>/.mycelium` itself.
    """
    base = root / ".mycelium"
    return base / "sessions" / session_id if session_id else base


def _resolve_state_dir(repo_root: Path, session_id: str) -> tuple[Path | None, bool]:
    """Return `(lint_state_dir(repo_root, session_id), writable)`, creating it.

    Refuses any symlinked `.mycelium` tree.
    """
    base = repo_root / ".mycelium"
    try:
        if _safe_is_symlink(base):
            return None, False
        if not base.exists():
            base.mkdir(mode=0o755, exist_ok=True)
        if _safe_is_symlink(base) or not base.is_dir():
            return None, False
        if session_id:
            sessions_dir = base / "sessions"
            if _safe_is_symlink(sessions_dir):
                return None, False
            sessions_dir.mkdir(mode=0o755, exist_ok=True)
            if _safe_is_symlink(sessions_dir) or not sessions_dir.is_dir():
                return None, False
            sdir = sessions_dir / session_id
            if _safe_is_symlink(sdir):
                return None, False
            sdir.mkdir(mode=0o755, exist_ok=True)
            if _safe_is_symlink(sdir) or not sdir.is_dir():
                return None, False
            return sdir, True
        return base, True
    except OSError:
        return None, False


# 2: `active_findings` holds only the session's findings (flagged on changed lines, and
# what they became), each with a `ctx_hash`; rows not yet appended wait in the outbox.
STATE_VERSION = 2
_OUTBOX = "event_outbox"


def _empty_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "files": {}, "updated_at": ""}


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists() or _safe_is_symlink(state_path):
        return _empty_state()
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    versioned = isinstance(raw.get("version"), int) and not isinstance(raw.get("version"), bool)
    files_raw = raw.get("files")
    files: dict[str, dict[str, Any]] = {}
    if isinstance(files_raw, dict):
        for rel, rec in files_raw.items():
            if not isinstance(rel, str) or not isinstance(rec, dict):
                continue
            active = [
                {
                    "line": int(f["line"]),
                    "rule": str(f["rule"]),
                    "msg": str(f.get("msg", "")),
                    "line_hash": str(f.get("line_hash", "")),
                    "ctx_hash": str(f.get("ctx_hash", "")),
                }
                for f in (rec.get("active_findings") or [])
                if isinstance(f, dict) and isinstance(f.get("line"), int) and f.get("rule")
            ]
            emitted = [list(k) for k in _parse_key_list(rec.get("emitted_keys"))]
            stop_reported = [list(k) for k in _parse_key_list(rec.get("stop_reported_keys"))]
            if not versioned and "stop_reported_keys" not in rec:
                # Written before outcome tracking: `active_findings` held every unwaived
                # finding of an edited file, and `line_hash` hashed the line with one
                # line either side. Only the findings the agent was shown are the
                # session's; their old hash is the context hash, their line hash unknown.
                shown = Counter(_parse_key_list(emitted))
                kept = []
                for f in active:
                    key = (f["rule"], f["line"], f["line_hash"])
                    if shown[key] > 0:
                        shown[key] -= 1
                        kept.append(dict(f, ctx_hash=f["line_hash"], line_hash=""))
                active = kept
                emitted = [[f["rule"], f["line"], ""] for f in active]
            files[rel] = {
                "active_findings": active,
                "emitted_keys": emitted,
                "stop_reported_keys": stop_reported,
            }
            for opt in ("stop_unmeasured", "base_blob"):
                if isinstance(rec.get(opt), str):
                    files[rel][opt] = rec[opt]
    state = _empty_state()
    state["files"] = files
    state["updated_at"] = str(raw.get("updated_at", ""))
    outbox_raw = raw.get(_OUTBOX)
    outbox = [
        r
        for r in (outbox_raw if isinstance(outbox_raw, list) else [])
        if isinstance(r, dict) and isinstance(r.get("event_id"), str)
    ]
    if outbox:
        state[_OUTBOX] = outbox
    return state


def _append_events(events_path: Path, rows: list[dict[str, Any]]) -> None:
    """Append `rows` as JSON lines, all of them or raise OSError.

    `os.write` may write less than it was given; the rest is written until done, and a
    write that makes no progress raises, so the caller keeps the rows queued. A failed
    earlier append can leave a torn last line with no newline: this append then starts
    on a fresh line, so the fragment stays alone on its line, where readers skip it.
    """
    if not rows or _safe_is_symlink(events_path):
        return
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode("utf-8")
    flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(events_path, flags, 0o644)
    try:
        size = os.fstat(fd).st_size
        if size > 0:
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                data = b"\n" + data
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "events append made no progress")
            view = view[written:]
    finally:
        os.close(fd)


def _delivered_event_ids(events_path: Path, wanted: set[str]) -> set[str]:
    """Which of `wanted` the events log already holds (raises OSError if it cannot be read)."""
    found: set[str] = set()
    try:
        text = events_path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return found
    for raw in text.splitlines():
        if '"event_id"' not in raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("event_id") in wanted:
            found.add(row["event_id"])
    return found


def _save_state_and_events(
    state_path: Path,
    events_path: Path,
    state: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    root: Path,
) -> None:
    """Replace the state and append `rows`, so that no outcome row is lost or doubled.

    The rows are saved in the state's outbox in the same replacement that records
    their outcomes, then appended, then cleared from the outbox. A failed append
    leaves them in the outbox for the next run (edit or Stop) to append; a failed
    clear leaves rows that are already in the log, which the next run finds by
    `event_id` and drops. Raises OSError only when the state itself was not replaced.
    Caller holds the state lock.
    """
    pending: list[dict[str, Any]] = list(state.get(_OUTBOX) or [])
    deliverable = True
    if pending:
        try:
            done = _delivered_event_ids(events_path, {r["event_id"] for r in pending})
            pending = [r for r in pending if r["event_id"] not in done]
        except OSError:
            deliverable = False  # cannot tell what was appended: keep everything queued
    batch = uuid.uuid4().hex[:12]
    pending.extend(dict(r, event_id=f"{batch}-{i}") for i, r in enumerate(rows))
    state["version"] = STATE_VERSION
    if pending:
        state[_OUTBOX] = pending
    else:
        state.pop(_OUTBOX, None)
    atomic_write_text(state_path, json.dumps(state, indent=2) + "\n", root=root)
    if not pending or not deliverable:
        return
    try:
        _append_events(events_path, pending)
    except OSError:
        return  # still in the saved outbox: the next run appends them
    state.pop(_OUTBOX, None)
    try:
        atomic_write_text(state_path, json.dumps(state, indent=2) + "\n", root=root)
    except OSError:
        pass  # appended and carrying ids: the next run sees them in the log and drops them


def _finding_key(f: dict[str, Any]) -> tuple[str, int, str]:
    return (str(f["rule"]), int(f["line"]), str(f["line_hash"]))


def _parse_key_list(raw_keys: Any) -> list[tuple[str, int, str]]:
    parsed: list[tuple[str, int, str]] = []
    for k in raw_keys or ():
        if (
            isinstance(k, (list, tuple))
            and len(k) == 3
            and isinstance(k[1], int)
            and not isinstance(k[1], bool)
        ):
            parsed.append((str(k[0]), int(k[1]), str(k[2])))
    return parsed


def _take_key(pool: Counter, key: tuple[str, int, str]) -> bool:
    """Remove one `key` from `pool`; whether there was one."""
    if pool[key] > 0:
        pool[key] -= 1
        return True
    return False


def _greedy_nearest_pairs(
    priors: list[tuple[int, int]], currents: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Pair `(line, index)` priors with currents nearest first, without listing every pair.

    The result is exactly that of taking, again and again, the remaining pair with the
    smallest `(|line difference|, prior index, current index)`. Findings on one line form a
    bucket; same-line pairs (distance 0) are taken first, in index order. Every bucket
    left holds only priors or only currents, and the smallest remaining distance is always
    between two neighbouring buckets of opposite kinds (a bucket between them would be
    nearer to one of the two), so only neighbouring buckets are kept in a heap, keyed by
    the distance and the lowest index on each side. O(n log n) for n findings.
    """
    if not priors or not currents:
        return []
    buckets: dict[int, tuple[deque[int], deque[int]]] = {}
    for line, pi in sorted(priors, key=lambda t: t[1]):
        buckets.setdefault(line, (deque(), deque()))[0].append(pi)
    for line, ci in sorted(currents, key=lambda t: t[1]):
        buckets.setdefault(line, (deque(), deque()))[1].append(ci)

    pairs: list[tuple[int, int]] = []
    order = sorted(buckets)
    for line in order:
        ps, cs = buckets[line]
        while ps and cs:
            pairs.append((ps.popleft(), cs.popleft()))
    order = [line for line in order if buckets[line][0] or buckets[line][1]]
    count = len(order)
    prev = [i - 1 for i in range(count)]
    nxt = [i + 1 if i + 1 < count else -1 for i in range(count)]
    alive = [True] * count

    def key(a: int, b: int) -> tuple[int, int, int, int, int] | None:
        if a < 0 or b < 0:
            return None
        pa, ca = buckets[order[a]]
        pb, cb = buckets[order[b]]
        if pa and cb:
            return (order[b] - order[a], pa[0], cb[0], a, b)
        if ca and pb:
            return (order[b] - order[a], pb[0], ca[0], a, b)
        return None

    heap = [k for k in (key(i, i + 1) for i in range(count - 1)) if k is not None]
    heapq.heapify(heap)
    while heap:
        entry = heapq.heappop(heap)
        a, b = entry[3], entry[4]
        if not (alive[a] and alive[b] and nxt[a] == b) or key(a, b) != entry:
            continue  # stale: the buckets changed after this entry was pushed
        pi, ci = entry[1], entry[2]
        pairs.append((pi, ci))
        for i in (a, b):
            ps, cs = buckets[order[i]]
            if ps and ps[0] == pi:
                ps.popleft()
            elif cs and cs[0] == ci:
                cs.popleft()
        touched: list[int] = []
        for i in (a, b):
            ps, cs = buckets[order[i]]
            if ps or cs:
                touched.append(i)
                continue
            alive[i] = False
            p, n = prev[i], nxt[i]
            if p >= 0:
                nxt[p] = n
            if n >= 0:
                prev[n] = p
            touched.extend(j for j in (p, n) if j >= 0)
        for i in touched:
            if not alive[i]:
                continue
            for k in (key(prev[i], i), key(i, nxt[i])):
                if k is not None:
                    heapq.heappush(heap, k)
    return pairs


def _match_findings_one_to_one(
    prior: list[dict[str, Any]],
    current: list[dict[str, Any]],
    *,
    movable: set[int],
) -> tuple[dict[int, int], set[int]]:
    """Match prior findings to current ones 1-to-1, content first, position last.

    Each pass pairs only findings of the same rule, nearest line first:

    1. the flagged line and the lines either side are unchanged (`ctx_hash`), wherever
       the finding moved;
    2. the flagged line is unchanged and still on the same line number;
    3. the flagged line is unchanged, on a line the session changed (`movable`
       indices of `current`): the agent edited beside it and it moved;
    4. the same line number, on a line the session changed: its text was edited in
       place without fixing it.

    Passes 3 and 4 never pair a prior finding with an untouched current one, so an
    identical committed line elsewhere in the file cannot take over the agent's
    finding, and a finding that moved onto a removed finding's line is matched by
    its own content before position is tried.

    Within a pass, candidates are grouped by what must be equal, and each group is
    paired by `_greedy_nearest_pairs`: as if every pair were listed and sorted by
    distance, then prior index, then current index, but without listing them, so a
    file with thousands of identical flagged lines stays cheap.
    """
    matched: dict[int, int] = {}
    used_cur: set[int] = set()

    def ctx_key(f: dict[str, Any]) -> tuple[Any, ...] | None:
        h = str(f.get("ctx_hash") or "")
        return (str(f["rule"]), h) if h else None

    def text_key(f: dict[str, Any]) -> tuple[Any, ...] | None:
        h = str(f.get("line_hash") or "")
        return (str(f["rule"]), h) if h else None

    def text_line_key(f: dict[str, Any]) -> tuple[Any, ...] | None:
        h = str(f.get("line_hash") or "")
        return (str(f["rule"]), h, int(f["line"])) if h else None

    def line_key(f: dict[str, Any]) -> tuple[Any, ...] | None:
        return (str(f["rule"]), int(f["line"]))

    # (what must be equal, whether the current finding must be on a changed line)
    passes = (
        (ctx_key, False),
        (text_line_key, False),
        (text_key, True),
        (line_key, True),
    )
    for key_of, movable_only in passes:
        groups: dict[tuple[Any, ...], tuple[list[tuple[int, int]], list[tuple[int, int]]]] = {}
        for pi, pf in enumerate(prior):
            if pi in matched:
                continue
            k = key_of(pf)
            if k is not None:
                groups.setdefault(k, ([], []))[0].append((int(pf["line"]), pi))
        if not groups:
            continue
        for ci, cf in enumerate(current):
            if ci in used_cur or (movable_only and ci not in movable):
                continue
            k = key_of(cf)  # None for an empty hash, which never matches
            if k is not None and k in groups:
                groups[k][1].append((int(cf["line"]), ci))
        for ps, cs in groups.values():
            for pi, ci in _greedy_nearest_pairs(ps, cs):
                matched[pi] = ci
                used_cur.add(ci)

    return matched, used_cur


def _withdrawn_events(
    active: list[dict[str, Any]],
    raw_reported_keys: Any,
    *,
    relpath: str,
    session_id: str,
    now_iso: str,
) -> list[dict[str, Any]]:
    """`withdrawn_reverted` rows for findings whose file is back to its baseline content.

    Neither fixed nor left behind: its own outcome. `supersedes_stop` marks a finding
    an earlier Stop already reported as unresolved.
    """
    reported_pool = Counter(_parse_key_list(raw_reported_keys))
    rows: list[dict[str, Any]] = []
    for f in active:
        ev: dict[str, Any] = {
            "ts": now_iso,
            "session_id": session_id or "shared",
            "event": "withdrawn_reverted",
            "relpath": relpath,
            "rule": str(f["rule"]),
            "line": int(f["line"]),
            "msg": str(f.get("msg", "")),
        }
        if _take_key(reported_pool, _finding_key(f)):
            ev["supersedes_stop"] = True
        rows.append(ev)
    return rows


class _Reconciled(NamedTuple):
    """What became of the prior findings, by index into the current findings.

    `surviving` lists, in prior order, the current finding each matched prior became;
    `reported` and `shown` are the current findings whose prior was already reported at
    a Stop or shown to the agent. Indices, not keys: two findings with one key (the same
    rule twice on one line) are two findings, each with its own history.
    """

    surviving: list[int]
    events: list[dict[str, Any]]
    reported: set[int]
    shown: set[int]


def _reconcile_prior_findings(
    prior: list[dict[str, Any]],
    current: list[dict[str, Any]],
    raw_reported_keys: Any,
    *,
    raw_emitted_keys: Any = (),
    movable: set[int],
    lines: list[str],
    relpath: str,
    session_id: str,
    now_iso: str,
) -> _Reconciled:
    """Reconcile prior findings against `current` 1-to-1.

    A prior finding's keys are the ones it was stored under, so whether it was shown
    to the agent (`emitted_keys`) or reported at a Stop (`stop_reported_keys`) moves
    through the match to the current finding it became. The stored key lists are
    multisets: each occurrence of a key stands for one finding.
    """
    matched, _ = _match_findings_one_to_one(prior, current, movable=movable)
    reported_pool = Counter(_parse_key_list(raw_reported_keys))
    emitted_pool = Counter(_parse_key_list(raw_emitted_keys))
    surviving: list[int] = []
    reported: set[int] = set()
    shown: set[int] = set()
    events: list[dict[str, Any]] = []

    for pi, pf in enumerate(prior):
        key = _finding_key(pf)
        was_reported = _take_key(reported_pool, key)
        was_emitted = _take_key(emitted_pool, key)
        ci = matched.get(pi)
        if ci is not None:
            surviving.append(ci)
            if was_reported:
                reported.add(ci)
            if was_emitted:
                shown.add(ci)
            continue
        p_line = int(pf["line"])
        ev: dict[str, Any] = {
            "ts": now_iso,
            "session_id": session_id or "shared",
            "event": "resolved_waived" if _has_waiver_near(lines, p_line) else "resolved_fixed",
            "relpath": relpath,
            "rule": str(pf["rule"]),
            "line": p_line,
            "msg": str(pf.get("msg", "")),
        }
        if was_reported:
            ev["supersedes_stop"] = True
        events.append(ev)

    return _Reconciled(surviving, events, reported, shown)


def _key_list(findings: list[dict[str, Any]], indices: Any) -> list[list[Any]]:
    """Stored keys of `findings[i]` for each index, one entry per finding (a multiset)."""
    return [[r, ln, h] for r, ln, h in sorted(_finding_key(findings[i]) for i in indices)]


def _format_file_block(
    relpath: str, displayed: list[dict[str, Any]], extra_count: int
) -> str:
    lines = [f"MYCELIUM AUTO-LINT (scilintr — {relpath}):"]
    for f in displayed:
        lines.append(f"- L{f['line']} [{f['rule']}]: {f['msg']}")
    if extra_count > 0:
        lines.append(f"... (+ {extra_count} more)")
    lines.append(
        "Fix these scientific commitments or add a structured "
        "`# ANALYSIS_OK[category]: explanation; check` waiver on or above the flagged line."
    )
    return "\n".join(lines)


def run_auto_lint(
    payload: dict[str, Any],
    *,
    event_override: str | None = None,
    cwd_fallback: Path | None = None,
) -> dict[str, Any]:
    """Run diff-scoped auto-scilintr for one PostToolUse payload."""
    deadline = time.monotonic() + LINT_BUDGET_SECONDS
    if os.environ.get("MYCELIUM_AUTO_LINT", "1").strip() != "1":
        return {"status": "disabled", "hook_output": None}
    if not isinstance(payload, dict):
        return {"status": "invalid_payload", "hook_output": None}

    raw_event = (
        event_override
        or payload.get("hook_event_name")
        or payload.get("event")
        or payload.get("hookEventName")
        or ""
    )
    event = raw_event.strip() if isinstance(raw_event, str) else ""
    if not event:
        if (
            "tool_response" in payload
            and "stop_hook_active" not in payload
            and "error" not in payload
            and "error_message" not in payload
        ):
            event = "PostToolUse"
    if event != "PostToolUse":
        return {"status": "ignored_event", "event": event, "hook_output": None}

    if _is_tool_error(payload):
        return {"status": "tool_error", "hook_output": None}

    raw_paths = _extract_edited_paths(payload)
    if not raw_paths:
        return {"status": "no_paths", "hook_output": None}

    cwd_raw = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    cwd_path = Path(cwd_raw) if cwd_raw else (cwd_fallback or Path.cwd())
    if not cwd_path.exists():
        cwd_path = cwd_fallback or Path.cwd()

    repo_root = lint_root_for(cwd_path)
    if repo_root is None:
        return {"status": "not_mycelium_repo", "hook_output": None}
    unresolved_root = _find_unresolved_repo_root(cwd_path)
    try:
        base_cwd = cwd_path.resolve()
        try:
            base_cwd.relative_to(repo_root)
        except ValueError:
            base_cwd = repo_root
    except OSError:
        base_cwd = repo_root

    policy = _read_linters_policy(repo_root)
    session_id = _sanitize_session_id(
        payload.get("session_id") or payload.get("sessionId") or ""
    )
    state_dir, writable = _resolve_state_dir(repo_root, session_id)
    state_path = (state_dir / "auto-lint-state.json") if state_dir else None
    events_path = (state_dir / "auto-lint-events.jsonl") if state_dir else None

    cmd_cache: dict[str, list[str] | None] = {}
    candidates: list[tuple[Path, str, list[str]]] = []
    missing_linter: list[str] = []
    for raw_p in raw_paths:
        resolved = _resolve_repo_file(
            raw_p,
            repo_root=repo_root,
            unresolved_root=unresolved_root,
            base_cwd=base_cwd,
        )
        if resolved is None:
            continue
        cand, relpath = resolved
        if _is_excluded_relpath(relpath):
            continue
        ext = cand.suffix
        if not _is_linter_enabled_for_ext(ext, policy):
            continue
        if ext not in cmd_cache:
            cmd_cache[ext] = _resolve_linter_cmd(ext)
        cmd_prefix = cmd_cache[ext]
        if cmd_prefix is None:
            # Enabled for this file type but no linter to run: a coverage gap, not "clean".
            missing_linter.append(relpath)
            continue
        candidates.append((cand, relpath, cmd_prefix))

    if not candidates and not missing_linter:
        return {"status": "no_eligible_files", "hook_output": None}

    existing_state = (
        _load_state(state_path)
        if state_path is not None
        else {"files": {}, "updated_at": ""}
    )

    def _pending(relpath: str) -> int:
        return len((existing_state["files"].get(relpath) or {}).get("active_findings") or [])

    unmeasured_ts = datetime.now(timezone.utc).isoformat()
    unmeasured: list[dict[str, Any]] = [
        _unmeasured_event(
            unmeasured_ts, session_id, rel, "edit", "linter_missing", _pending(rel)
        )
        for rel in missing_linter
    ]

    analyzed: list[dict[str, Any]] = []
    for cand, relpath, cmd_prefix in candidates:
        if time.monotonic() >= deadline:
            # Over the hook's overall budget: record the rest instead of linting
            # files one after another (a multi-file apply_patch).
            unmeasured.append(
                _unmeasured_event(
                    unmeasured_ts, session_id, relpath, "edit", "timeout", _pending(relpath)
                )
            )
            continue
        tracked, intervals, diff_failure = _get_diff_intervals(
            repo_root, relpath, deadline=deadline
        )
        prev_rec = existing_state["files"].get(relpath) or {}
        prev_active = prev_rec.get("active_findings") or []
        if diff_failure:
            # The diff is unknown, not empty: never read it as "no changes".
            unmeasured.append(
                _unmeasured_event(
                    unmeasured_ts, session_id, relpath, "edit", diff_failure, len(prev_active)
                )
            )
            continue

        if tracked and not intervals and not prev_active:
            # No changes relative to HEAD and no prior active findings to check resolution.
            continue

        # The git probes revert detection needs, taken now, before the linter, under the
        # same deadline: never one file's probe after the budget is spent. A file with
        # open findings and a baseline needs its working-tree blob (is it back to the
        # baseline?); a file without open findings needs HEAD's blob, the baseline of
        # any finding it raises now.
        blobs: dict[str, str | None] = {} if tracked else {"head": None}
        try:
            if prev_active and prev_rec.get("base_blob"):
                blobs["worktree"] = _git_blob_of_worktree(repo_root, relpath, deadline=deadline)
            elif not prev_active and tracked:
                blobs["head"] = _git_blob_at_head(repo_root, relpath, deadline=deadline)
        except _GitTimeout:
            unmeasured.append(
                _unmeasured_event(
                    unmeasured_ts, session_id, relpath, "edit", "timeout", len(prev_active)
                )
            )
            continue

        try:
            lines = cand.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            unmeasured.append(
                _unmeasured_event(
                    unmeasured_ts, session_id, relpath, "edit", "unreadable", len(prev_active)
                )
            )
            continue

        all_findings, unmeasured_reason = _lint_file(
            cmd_prefix, cand, lines, deadline=deadline
        )
        if all_findings is None:
            # Not measured: keep earlier findings active instead of closing them as fixed.
            unmeasured.append(
                _unmeasured_event(
                    unmeasured_ts,
                    session_id,
                    relpath,
                    "edit",
                    unmeasured_reason or "linter_error",
                    len(prev_active),
                )
            )
            continue

        touched_idx = _touched_indices(all_findings, tracked, intervals)
        touched = [all_findings[ci] for ci in sorted(touched_idx)]
        scoped_mode = "diff" if tracked else "untracked"

        analyzed.append(
            {
                "relpath": relpath,
                "lines": lines,
                "all_findings": all_findings,
                "touched": touched,
                "touched_idx": touched_idx,
                "scoped_mode": scoped_mode,
                "had_changes": (not tracked) or bool(intervals),
                "blobs": blobs,
            }
        )

    if not analyzed:
        if unmeasured:
            if writable and events_path is not None and state_path is not None:
                try:
                    with durable_path_lock(state_path, root=repo_root, timeout=3.0):
                        _append_events(events_path, unmeasured)
                except (OSError, LockError):
                    pass
            return {"status": "unmeasured", "events": unmeasured, "hook_output": None}
        return {"status": "no_diff_hunks", "hook_output": None}

    now_iso = datetime.now(timezone.utc).isoformat()

    def _process_with_state(
        state: dict[str, Any],
    ) -> tuple[list[str], list[dict[str, Any]], int]:
        run_blocks: list[str] = []
        run_events: list[dict[str, Any]] = []
        run_flagged = 0
        for item in analyzed:
            relpath = item["relpath"]
            lines = item["lines"]
            all_findings = item["all_findings"]
            touched = item["touched"]
            touched_idx = item["touched_idx"]
            scoped_mode = item["scoped_mode"]
            had_changes = item["had_changes"]

            prev_rec = state["files"].get(relpath) or {}
            prev_active: list[dict[str, Any]] = prev_rec.get("active_findings") or []

            # An edit that puts the file back to the committed content its open findings
            # were raised against is a revert, not a fix (as at Stop). The probes were
            # taken before linting; one this state needs but that was not taken (another
            # hook changed the state meanwhile) is taken now, still under the deadline.
            base_blob = str(prev_rec.get("base_blob") or "") if prev_active else ""
            blobs = item["blobs"]
            try:
                if base_blob and "worktree" not in blobs:
                    blobs["worktree"] = _git_blob_of_worktree(
                        repo_root, relpath, deadline=deadline
                    )
                if not prev_active and "head" not in blobs:
                    blobs["head"] = _git_blob_at_head(repo_root, relpath, deadline=deadline)
            except _GitTimeout:
                run_events.append(
                    _unmeasured_event(
                        now_iso, session_id, relpath, "edit", "timeout", len(prev_active)
                    )
                )
                continue  # state for this file unchanged: measured again next time

            if base_blob and blobs.get("worktree") == base_blob:
                rec = _Reconciled([], [], set(), set())
                res_events = _withdrawn_events(
                    prev_active,
                    prev_rec.get("stop_reported_keys"),
                    relpath=relpath,
                    session_id=session_id,
                    now_iso=now_iso,
                )
            else:
                # Resolution tracking against session-scoped findings on relpath (1-to-1).
                # A finding already shown keeps that through the match, so one that
                # only moved is not flagged again.
                rec = _reconcile_prior_findings(
                    prev_active,
                    all_findings,
                    prev_rec.get("stop_reported_keys"),
                    raw_emitted_keys=prev_rec.get("emitted_keys"),
                    movable=touched_idx,
                    lines=lines,
                    relpath=relpath,
                    session_id=session_id,
                    now_iso=now_iso,
                )
                res_events = rec.events
            run_events.extend(res_events)

            new_idx = [ci for ci in sorted(touched_idx) if ci not in rec.shown]
            new_touched = [all_findings[ci] for ci in new_idx]

            if new_touched:
                if scoped_mode == "untracked" and len(new_touched) > MAX_UNTRACKED_FINDINGS:
                    displayed = new_touched[:MAX_UNTRACKED_FINDINGS]
                    extra_count = len(new_touched) - MAX_UNTRACKED_FINDINGS
                else:
                    displayed = new_touched
                    extra_count = 0
                run_blocks.append(_format_file_block(relpath, displayed, extra_count))
                run_flagged += len(new_touched)
                run_events.append(
                    {
                        "ts": now_iso,
                        "session_id": session_id or "shared",
                        "event": "flagged",
                        "relpath": relpath,
                        "rules": [f["rule"] for f in new_touched],
                        "count": len(new_touched),
                        "scoped_mode": scoped_mode,
                    }
                )
            elif had_changes and not touched:
                run_events.append(
                    {
                        "ts": now_iso,
                        "session_id": session_id or "shared",
                        "event": "clean_edit",
                        "relpath": relpath,
                        "scoped_mode": scoped_mode,
                    }
                )

            scoped_active = [
                all_findings[ci] for ci in sorted(touched_idx | set(rec.surviving))
            ]
            new_rec: dict[str, Any] = {
                "active_findings": scoped_active,
                "emitted_keys": _key_list(all_findings, rec.shown | set(new_idx)),
                "stop_reported_keys": _key_list(all_findings, rec.reported),
            }
            if scoped_active:
                # The file's committed content when its first open finding appeared. Stop
                # calls an edit reverted only when the file is back to exactly this content.
                # "" means no baseline (untracked, unborn HEAD, older state): never inferred.
                if prev_active:
                    new_rec["base_blob"] = str(prev_rec.get("base_blob") or "")
                else:
                    new_rec["base_blob"] = blobs.get("head") or ""
            state["files"][relpath] = new_rec
        state["updated_at"] = now_iso
        return run_blocks, run_events, run_flagged

    blocks: list[str] = []
    all_events: list[dict[str, Any]] = []
    total_flagged = 0
    if writable and state_path is not None and events_path is not None:
        try:
            with durable_path_lock(state_path, root=repo_root, timeout=3.0):
                fresh_state = _load_state(state_path)
                blocks, all_events, total_flagged = _process_with_state(fresh_state)
                _save_state_and_events(
                    state_path, events_path, fresh_state, unmeasured + all_events, root=repo_root
                )
        except (OSError, LockError):
            blocks, all_events, total_flagged = _process_with_state(existing_state)
    else:
        blocks, all_events, total_flagged = _process_with_state(existing_state)
    all_events = unmeasured + all_events

    if not blocks:
        return {
            "status": "clean",
            "flagged_count": 0,
            "events": all_events,
            "hook_output": None,
        }

    combined = "\n\n".join(blocks)
    budgeted = hb.budget_channel(
        combined, MAX_CONTEXT_CHARS, marker="\n... [trimmed]"
    )
    return {
        "status": "flagged",
        "flagged_count": total_flagged,
        "events": all_events,
        "hook_output": {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": budgeted,
            }
        },
    }


def record_stop_summary(
    repo_root: Path,
    session_id: str = "",
    *,
    max_chars: int = 350,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Log unaddressed active findings at Stop (deduplicated) and return 1-line summary.

    The whole pass (lock wait, git probes, linting) is bounded by LINT_BUDGET_SECONDS,
    and by `deadline` (a `time.monotonic()` value) when the caller has a budget of its
    own. With no time left it returns `out_of_time` without measuring or writing
    anything: the findings stay open, and no `lint_unmeasured` row is written for a
    summary that never started.
    """
    if os.environ.get("MYCELIUM_AUTO_LINT", "1").strip() != "1":
        return {"status": "disabled", "unresolved_count": 0, "summary_line": ""}
    own_deadline = time.monotonic() + LINT_BUDGET_SECONDS
    deadline = own_deadline if deadline is None else min(own_deadline, float(deadline))
    out_of_time = {"status": "out_of_time", "unresolved_count": 0, "summary_line": ""}
    if deadline - time.monotonic() <= 0:
        return dict(out_of_time)
    try:
        resolved_root = repo_root.resolve()
    except OSError:
        return {"status": "invalid_root", "unresolved_count": 0, "summary_line": ""}

    mycelium_dir = resolved_root / ".mycelium"
    if _safe_is_symlink(repo_root) or _safe_is_symlink(mycelium_dir) or not mycelium_dir.is_dir():
        return {"status": "no_state", "unresolved_count": 0, "summary_line": ""}

    sid = _sanitize_session_id(session_id)
    state_dir = lint_state_dir(resolved_root, sid)
    if _path_has_symlink_component(state_dir, stop_at=resolved_root):
        return {"status": "symlink_refused", "unresolved_count": 0, "summary_line": ""}
    state_path = state_dir / "auto-lint-state.json"
    events_path = state_dir / "auto-lint-events.jsonl"
    if _safe_is_symlink(state_path) or not state_path.is_file() or _safe_is_symlink(events_path):
        return {"status": "no_state", "unresolved_count": 0, "summary_line": ""}

    now_iso = datetime.now(timezone.utc).isoformat()
    newly_unaddressed: list[tuple[str, str, int]] = []
    stop_events: list[dict[str, Any]] = []
    cmd_cache: dict[str, list[str] | None] = {}
    state_dirty = False
    # As at edit time: lint only file types the repository still opts in to, and bound
    # the whole Stop pass by one overall budget, not one linter timeout per file.
    policy = _read_linters_policy(resolved_root)

    def _note_stop_unmeasured(rec: dict[str, Any], relpath: str, reason: str, pending: int) -> None:
        # One row per file and reason until the file is measured again, so repeated
        # Stops in one session do not multiply the gap.
        nonlocal state_dirty
        if rec.get("stop_unmeasured") == reason:
            return
        rec["stop_unmeasured"] = reason
        state_dirty = True
        stop_events.append(_unmeasured_event(now_iso, sid, relpath, "stop", reason, pending))

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return dict(out_of_time)
    try:
        with durable_path_lock(state_path, root=resolved_root, timeout=min(3.0, remaining)):
            fresh_state = _load_state(state_path)
            files = fresh_state.get("files") or {}
            for relpath in sorted(files):
                rec = files[relpath]
                active = rec.get("active_findings") or []
                if not active:
                    continue
                if Path(relpath).is_absolute():
                    continue
                try:
                    target_file = Path(os.path.abspath(resolved_root / relpath))
                    target_file.relative_to(resolved_root)
                except (ValueError, OSError):
                    continue
                if time.monotonic() >= deadline:
                    # Past the overall budget: no more per-file work (reads, git probes,
                    # linting). The findings stay open, recorded as not measured.
                    _note_stop_unmeasured(rec, relpath, "timeout", len(active))
                    continue
                if _path_has_symlink_component(target_file, stop_at=resolved_root):
                    _note_stop_unmeasured(rec, relpath, "unsafe_path", len(active))
                    continue
                if not target_file.is_file():
                    # Deleted or renamed: nothing to measure. Recorded, not dropped.
                    _note_stop_unmeasured(rec, relpath, "file_missing", len(active))
                    continue
                try:
                    lines = target_file.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    _note_stop_unmeasured(rec, relpath, "unreadable", len(active))
                    continue
                base_blob = str(rec.get("base_blob") or "")
                try:
                    reverted = bool(base_blob) and (
                        _git_blob_of_worktree(resolved_root, relpath, deadline=deadline)
                        == base_blob
                    )
                except _GitTimeout:
                    _note_stop_unmeasured(rec, relpath, "timeout", len(active))
                    continue
                if reverted:
                    # Back to exactly the committed content the findings were raised
                    # against: the edit was reverted. Neither fixed nor left behind.
                    stop_events.extend(
                        _withdrawn_events(
                            active,
                            rec.get("stop_reported_keys"),
                            relpath=relpath,
                            session_id=sid,
                            now_iso=now_iso,
                        )
                    )
                    live_findings = []
                    outcome = _Reconciled([], [], set(), set())
                else:
                    # Anything else (changed, committed, untracked, no baseline): lint the
                    # file again before ruling on any finding.
                    ext = target_file.suffix
                    if not _is_linter_enabled_for_ext(ext, policy):
                        continue  # opted out since: never run the linter here
                    if ext not in cmd_cache:
                        cmd_cache[ext] = _resolve_linter_cmd(ext)
                    cmd_prefix = cmd_cache[ext]
                    # Which lines the session changed, so that a finding is matched by its
                    # text alone only on one of them (as at edit time).
                    tracked, intervals, diff_failure = (
                        _get_diff_intervals(resolved_root, relpath, deadline=deadline)
                        if cmd_prefix is not None
                        else (False, [], "")
                    )
                    measured: list[dict[str, Any]] | None
                    if cmd_prefix is None:
                        measured, unmeasured_reason = None, "linter_missing"
                    elif diff_failure:
                        measured, unmeasured_reason = None, diff_failure
                    elif time.monotonic() >= deadline:
                        measured, unmeasured_reason = None, "timeout"
                    else:
                        measured, unmeasured_reason = _lint_file(
                            cmd_prefix, target_file, lines, deadline=deadline
                        )
                    if measured is None:
                        # Not measured: keep the findings active, and do not call them
                        # unresolved on the strength of an old result.
                        _note_stop_unmeasured(
                            rec, relpath, unmeasured_reason or "linter_error", len(active)
                        )
                        continue
                    live_findings = measured
                    outcome = _reconcile_prior_findings(
                        active,
                        live_findings,
                        rec.get("stop_reported_keys"),
                        raw_emitted_keys=rec.get("emitted_keys"),
                        movable=_touched_indices(live_findings, tracked, intervals),
                        lines=lines,
                        relpath=relpath,
                        session_id=sid,
                        now_iso=now_iso,
                    )
                    stop_events.extend(outcome.events)
                still_active = [live_findings[ci] for ci in outcome.surviving]
                if rec.pop("stop_unmeasured", None) is not None:
                    state_dirty = True
                if not still_active and rec.pop("base_blob", None) is not None:
                    state_dirty = True
                if still_active != active:
                    rec["active_findings"] = still_active
                    state_dirty = True
                # Each open finding is reported once, by its own history: two findings
                # with one key (the same rule twice on a line) are reported twice.
                for ci in outcome.surviving:
                    if ci in outcome.reported:
                        continue
                    f = live_findings[ci]
                    rule = str(f["rule"])
                    line_no = int(f["line"])
                    newly_unaddressed.append((relpath, rule, line_no))
                    stop_events.append(
                        {
                            "ts": now_iso,
                            "session_id": sid or "shared",
                            "event": "unresolved_at_stop",
                            "relpath": relpath,
                            "rule": rule,
                            "line": line_no,
                        }
                    )
                next_reported = _key_list(live_findings, outcome.surviving)
                if next_reported != (rec.get("stop_reported_keys") or []):
                    rec["stop_reported_keys"] = next_reported
                    state_dirty = True
                next_emitted = _key_list(live_findings, outcome.shown)
                if next_emitted != (rec.get("emitted_keys") or []):
                    rec["emitted_keys"] = next_emitted
                    state_dirty = True
            if stop_events or state_dirty or fresh_state.get(_OUTBOX):
                fresh_state["updated_at"] = now_iso
                _save_state_and_events(
                    state_path, events_path, fresh_state, stop_events, root=resolved_root
                )
    except (OSError, LockError, ValueError):
        return {"status": "lock_error", "unresolved_count": 0, "summary_line": ""}

    if not newly_unaddressed:
        return {"status": "clean", "unresolved_count": 0, "summary_line": ""}

    rule_counts = Counter(rule for _, rule, _ in newly_unaddressed)
    files_count = len({rel for rel, _, _ in newly_unaddressed})
    rules_part = ", ".join(
        f"{rule} x{cnt}"
        for rule, cnt in sorted(rule_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
    )
    first_rel, _, first_line = newly_unaddressed[0]
    raw_line = (
        f"MYCELIUM AUTO-LINT SUMMARY: {len(newly_unaddressed)} unaddressed scilintr "
        f"finding(s) in {files_count} file(s) ({rules_part}; e.g. {first_rel}:{first_line}). "
        "Fix or waive with # ANALYSIS_OK[rule]: <reason>."
    )
    summary_line = hb.budget_channel(raw_line, max(40, int(max_chars)), marker="...")
    return {
        "status": "unresolved",
        "unresolved_count": len(newly_unaddressed),
        "file_count": files_count,
        "rules": dict(rule_counts),
        "events_written": len(stop_events),
        "summary_line": summary_line,
    }


def record_stop_summaries(
    repo_root: Path | None,
    session_id: str = "",
    *,
    cwd: Path | None = None,
    max_chars: int = 350,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Stop's entry point: `record_stop_summary` for each root this session's edits used.

    First the root the edit hook resolves for the Stop's `cwd` (`lint_root_for`), then
    `repo_root`, the repository Stop itself acts on, when that is another one (the
    session may have edited there before moving into a subproject). One result is
    returned as is; several are combined, one summary line per root.
    """
    roots: list[Path] = []
    if cwd is not None:
        try:
            found = lint_root_for(cwd) if cwd.is_dir() else None
        except OSError:
            found = None
        if found is not None:
            roots.append(found)
    if repo_root is not None:
        roots.append(repo_root)
    if deadline is None:
        # One budget for the whole Stop, not one per root.
        deadline = time.monotonic() + LINT_BUDGET_SECONDS
    results: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            ident = root.resolve()
        except OSError:
            continue
        if ident in seen:
            continue
        seen.add(ident)
        results.append(
            record_stop_summary(root, session_id, max_chars=max_chars, deadline=deadline)
        )
    if not results:
        return {"status": "no_state", "unresolved_count": 0, "summary_line": ""}
    if len(results) == 1:
        return results[0]
    unresolved = [r for r in results if r.get("status") == "unresolved"]
    return {
        "status": "unresolved" if unresolved else str(results[0].get("status", "")),
        "unresolved_count": sum(int(r.get("unresolved_count") or 0) for r in results),
        "summary_line": "\n".join(r["summary_line"] for r in results if r.get("summary_line")),
        "roots": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Diff-scoped auto-scilintr PostToolUse hook."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_hook = sub.add_parser("hook", help="Handle one PostToolUse hook payload on stdin.")
    p_hook.add_argument("--event", default=None)

    p_stop = sub.add_parser(
        "stop-summary",
        help="Record unresolved active findings at Stop and emit a 1-line summary.",
    )
    p_stop.add_argument("--repo", type=Path, default=None)
    p_stop.add_argument(
        "--cwd",
        type=Path,
        default=None,
        help="The session's directory: its auto-lint root is resolved as the edit hook does.",
    )
    p_stop.add_argument("--session-id", default="")
    p_stop.add_argument("--max-chars", type=int, default=350)
    p_stop.add_argument("--json", action="store_true")
    p_stop.add_argument(
        "--queue-notice-root",
        type=Path,
        default=None,
        help="Codex only: keep the summary under this root for the session's next turn "
        "(stop_notices.py), or drop a queued one when there is none.",
    )

    args = parser.parse_args()
    if args.cmd == "hook":
        try:
            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
            if not isinstance(payload, dict):
                return
            res = run_auto_lint(payload, event_override=args.event)
            if res.get("hook_output"):
                sys.stdout.write(json.dumps(res["hook_output"]) + "\n")
        except Exception as exc:  # fail-open hook boundary
            sys.stderr.write(f"auto_lint hook error: {exc}\n")
            sys.exit(1)
    elif args.cmd == "stop-summary":
        repo = args.repo if (args.repo is not None or args.cwd is not None) else Path.cwd()
        res = record_stop_summaries(
            repo,
            args.session_id,
            cwd=args.cwd,
            max_chars=args.max_chars,
        )
        if args.queue_notice_root is not None:
            # Codex never shows the model, nor in `codex exec` the user, what Stop says.
            try:
                import stop_notices

                stop_notices.queue_notice(
                    args.queue_notice_root, args.session_id, res.get("summary_line") or ""
                )
            except Exception:
                pass
        if args.json:
            sys.stdout.write(json.dumps(res, indent=2) + "\n")
        elif res.get("summary_line"):
            sys.stdout.write(res["summary_line"] + "\n")


if __name__ == "__main__":
    main()
