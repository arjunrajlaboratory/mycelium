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
from datetime import datetime, timezone
import fnmatch
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
from typing import Any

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

_R_SCILINTR_EXPR = (
    'if (!requireNamespace("scilintr", quietly = TRUE)) quit(status = 2); '
    "scilintr::main()"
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


def _resolve_linter_cmd(ext: str) -> list[str] | None:
    """Return command prefix for linting `ext`, or None if linter is unavailable."""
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
                return [sys.executable, "-m", "scilintr"]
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


def _get_diff_intervals(
    repo_root: Path, relpath: str
) -> tuple[bool, list[tuple[int, int]]]:
    """Return `(is_tracked, touched_line_intervals)` for `relpath`."""
    try:
        ls_res = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--error-unmatch", "--", relpath],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False, []

    if ls_res.returncode != 0:
        return False, []

    try:
        diff_res = subprocess.run(
            ["git", "-C", str(repo_root), "diff", "-U0", "HEAD", "--", relpath],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True, []

    if diff_res.returncode == 0:
        return True, _parse_diff_intervals(diff_res.stdout)

    # Unborn HEAD fallback: combine unstaged and staged diffs.
    intervals: list[tuple[int, int]] = []
    for extra in ((), ("--cached",)):
        try:
            res = subprocess.run(
                ["git", "-C", str(repo_root), "diff", *extra, "-U0", "--", relpath],
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
            if res.returncode == 0:
                intervals.extend(_parse_diff_intervals(res.stdout))
        except (OSError, subprocess.SubprocessError):
            continue
    return True, intervals


def _line_in_intervals(line: int, intervals: list[tuple[int, int]]) -> bool:
    return any(lo <= line <= hi for lo, hi in intervals)


def _line_context_hash(lines: list[str], line_no: int) -> str:
    """Sha256 (16 hex chars) of source line ±1 stripped for change-sensitive dedupe."""
    lo = max(0, line_no - 2)
    hi = min(len(lines), line_no + 1)
    snippet = "\n".join(ln.strip() for ln in lines[lo:hi])
    return hashlib.sha256(snippet.encode("utf-8", errors="replace")).hexdigest()[:16]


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
    try:
        proc = subprocess.run(
            [*cmd_prefix, str(abs_path)],
            capture_output=True,
            text=True,
            timeout=SCILINTR_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode not in (0, 1):
        return None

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
                "line_hash": _line_context_hash(lines, line_no),
            }
        )
    return findings


def _resolve_state_dir(repo_root: Path, session_id: str) -> tuple[Path | None, bool]:
    """Return `(state_dir, writable)` refusing any symlinked `.mycelium` trees."""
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


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists() or _safe_is_symlink(state_path):
        return {"files": {}, "updated_at": ""}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"files": {}, "updated_at": ""}
    if not isinstance(raw, dict):
        return {"files": {}, "updated_at": ""}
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
                }
                for f in (rec.get("active_findings") or [])
                if isinstance(f, dict) and isinstance(f.get("line"), int) and f.get("rule")
            ]
            emitted = [
                [str(k[0]), int(k[1]), str(k[2])]
                for k in (rec.get("emitted_keys") or [])
                if isinstance(k, list)
                and len(k) == 3
                and isinstance(k[1], int)
            ]
            files[rel] = {"active_findings": active, "emitted_keys": emitted}
    return {"files": files, "updated_at": str(raw.get("updated_at", ""))}


def _append_events(events_path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows or _safe_is_symlink(events_path):
        return
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(events_path, flags, 0o644)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def _finding_key(f: dict[str, Any]) -> tuple[str, int, str]:
    return (str(f["rule"]), int(f["line"]), str(f["line_hash"]))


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

    repo_root = _find_living_repo_root(cwd_path)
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
            continue
        candidates.append((cand, relpath, cmd_prefix))

    if not candidates:
        return {"status": "no_eligible_files", "hook_output": None}

    existing_state = (
        _load_state(state_path)
        if state_path is not None
        else {"files": {}, "updated_at": ""}
    )

    analyzed: list[dict[str, Any]] = []
    for cand, relpath, cmd_prefix in candidates:
        tracked, intervals = _get_diff_intervals(repo_root, relpath)
        prev_rec = existing_state["files"].get(relpath) or {}
        prev_active = prev_rec.get("active_findings") or []

        if tracked and not intervals and not prev_active:
            # No changes relative to HEAD and no prior active findings to check resolution.
            continue

        try:
            lines = cand.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        all_findings = _run_scilintr(cmd_prefix, cand, lines)
        if all_findings is None:
            continue

        if tracked:
            touched = (
                [f for f in all_findings if _line_in_intervals(f["line"], intervals)]
                if intervals
                else []
            )
            scoped_mode = "diff"
        else:
            touched = list(all_findings)
            scoped_mode = "untracked"

        analyzed.append(
            {
                "relpath": relpath,
                "lines": lines,
                "all_findings": all_findings,
                "touched": touched,
                "scoped_mode": scoped_mode,
                "had_changes": (not tracked) or bool(intervals),
            }
        )

    if not analyzed:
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
            scoped_mode = item["scoped_mode"]
            had_changes = item["had_changes"]

            prev_rec = state["files"].get(relpath) or {}
            prev_active: list[dict[str, Any]] = prev_rec.get("active_findings") or []
            prev_emitted_set = {
                (str(k[0]), int(k[1]), str(k[2]))
                for k in (prev_rec.get("emitted_keys") or [])
            }

            current_rule_lines = {(f["rule"], f["line"]) for f in all_findings}
            current_rule_hashes = {(f["rule"], f["line_hash"]) for f in all_findings}
            current_all_keys = {_finding_key(f) for f in all_findings}

            # Resolution tracking against ALL unwaived findings on relpath
            for pf in prev_active:
                p_rule = str(pf["rule"])
                p_line = int(pf["line"])
                p_hash = str(pf.get("line_hash", ""))
                still_present = (p_rule, p_line) in current_rule_lines or (
                    bool(p_hash) and (p_rule, p_hash) in current_rule_hashes
                )
                if not still_present:
                    waived = _has_waiver_near(lines, p_line)
                    run_events.append(
                        {
                            "ts": now_iso,
                            "session_id": session_id or "shared",
                            "event": "resolved_waived" if waived else "resolved_fixed",
                            "relpath": relpath,
                            "rule": p_rule,
                            "line": p_line,
                            "msg": str(pf.get("msg", "")),
                        }
                    )

            new_touched = [
                f for f in touched if _finding_key(f) not in prev_emitted_set
            ]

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

            retained_emitted = prev_emitted_set & current_all_keys
            newly_emitted = {_finding_key(f) for f in new_touched}
            updated_emitted = sorted(retained_emitted | newly_emitted)
            state["files"][relpath] = {
                "active_findings": all_findings,
                "emitted_keys": [[r, ln, h] for r, ln, h in updated_emitted],
            }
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
                atomic_write_text(
                    state_path,
                    json.dumps(fresh_state, indent=2) + "\n",
                    root=repo_root,
                )
                _append_events(events_path, all_events)
        except (OSError, LockError):
            blocks, all_events, total_flagged = _process_with_state(existing_state)
    else:
        blocks, all_events, total_flagged = _process_with_state(existing_state)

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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Diff-scoped auto-scilintr PostToolUse hook."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_hook = sub.add_parser("hook", help="Handle one PostToolUse hook payload on stdin.")
    p_hook.add_argument("--event", default=None)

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


if __name__ == "__main__":
    main()
