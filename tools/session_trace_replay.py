#!/usr/bin/env python3
"""Sanitized session-trace replay harness for Mycelium lifecycle hooks.

Replays curated, anonymized multi-event session traces (schema
``mycelium.session_trace.v1``) through the real Claude Code and Codex shell
hooks against a disposable repository — capturing real-world failure shapes
(yielded Codex calls without ``PostToolUse``, overlapping same-session calls,
``export PATH=...`` + ``.mycelium/helper.py`` invocations, post-note work
ordering before ``Stop``, user shell-variable wrappers vs helper calls,
redacted ``<v>`` summary filtering, paired vs unpaired DVC declared-step
export, Claude ``PostToolUseFailure``, and subagent / concurrent-root
isolation) in seconds with zero live LLM calls.

Security note:
    Trace JSON files are **trusted executable test inputs** — they execute
    embedded shell commands inside an isolated temporary repository. Never
    replay untrusted external trace files without reviewing their commands.

Usage:
    python3 tools/session_trace_replay.py skills/core/scripts/testdata/traces/*.json
    python3 tools/session_trace_replay.py --json skills/core/scripts/testdata/traces/
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "core" / "scripts"
HOOKS_DIR = PLUGIN_ROOT / "skills" / "core" / "hooks"
TESTDATA_DIR = SCRIPTS_DIR / "testdata"
TRACES_DIR = TESTDATA_DIR / "traces"
PROVENANCE_SCHEMA = PLUGIN_ROOT / "skills" / "core" / "references" / "provenance-schema.json"

SCHEMA_VERSION = "mycelium.session_trace.v1"
SUPPORTED_HOSTS = frozenset({"claude", "codex"})
ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "name",
        "description",
        "host",
        "use_canary_repo",
        "dvc_enabled",
        "repo_files",
        "events",
        "expectations",
    }
)
ALLOWED_EVENT_KEYS: dict[str, frozenset[str]] = {
    "session_start": frozenset({"type", "session_id", "source"}),
    "bash": frozenset(
        {
            "type",
            "session_id",
            "command",
            "expect_exit",
            "env",
            "skip_post_tool_use",
            "codex_item_completed",
            "agent_id",
            "agent_type",
        }
    ),
    "bash_overlap": frozenset({"type", "session_id", "command_a", "command_b"}),
    "deliver_codex_completions": frozenset({"type", "session_id", "agent_id", "mark_idle"}),
    "edit": frozenset({"type", "session_id", "path", "content", "append", "agent_id", "agent_type"}),
    "read": frozenset({"type", "session_id", "path", "agent_id", "agent_type"}),
    "write_handoff": frozenset({"type", "session_id", "content"}),
    "stop": frozenset({"type", "session_id", "retry", "record_stop_command_as"}),
}
SUPPORTED_EVENT_TYPES = frozenset(ALLOWED_EVENT_KEYS)
ALLOWED_STOP_DECISION_KEYS = frozenset(
    {"session_id", "index", "decision", "forbid_substrings", "require_helper_command"}
)
ALLOWED_EXPECTATION_KEYS = frozenset(
    {
        "stop_decisions",
        "expected_manifest_count",
        "max_skips",
        "required_skip_reasons",
        "required_skip_details",
        "required_scripts",
        "required_action_exits",
        "required_overlap_scripts",
        "required_agents_seen",
        "require_observations_non_unavailable",
        "require_declared_steps_matches_run",
        "required_declared_stages",
        "min_post_action_protocols",
        "min_declared_steps_reminders",
        "max_declared_steps_reminders",
        "forbid_helper_skips",
        "forbid_helper_actions",
        "forbid_redacted_summary_paths",
        "require_redacted_action_io_exercised",
        "require_io_notes_empty",
        "require_io_open_empty",
        "require_yielded_expired_reasons",
        "require_zero_inline_note_hashes",
        "require_completed_registry",
        "require_handoff_marker",
    }
)
_SESSION_ID_RX = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_AGENT_ID_RX = re.compile(r"^[A-Za-z0-9-]{1,128}$")
_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMPDIR",
        "USER",
        "LOGNAME",
        "SHELL",
        "SYSTEMROOT",
    }
)

_DEFAULT_HANDOFF_MARKER = "Replayed sanitized session trace through Mycelium hooks."
_DEFAULT_HANDOFF = (
    "## What was worked on\n"
    f"- {_DEFAULT_HANDOFF_MARKER}\n\n"
    "## Key decisions made\n"
    "- Kept all trace fixtures synthetic and free of private repository paths.\n\n"
    "## Blockers & surprises\n"
    "- None.\n\n"
    "## Current state\n"
    "- Session trace completed and flushed cleanly.\n\n"
    "## Next steps\n"
    "- None.\n"
)


class TraceValidationError(ValueError):
    """Raised when a session trace JSON violates ``mycelium.session_trace.v1``."""


@dataclass
class ReplayResult:
    name: str
    host: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "host": self.host,
            "passed": self.passed,
            "failures": list(self.failures),
            "metrics": dict(self.metrics),
        }


def _bash_bin() -> str:
    """Resolve Bash >= 4 when available (macOS Homebrew bash or PATH bash)."""
    for candidate in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", "bash"):
        if candidate == "bash" or Path(candidate).is_file():
            return candidate
    return "bash"


def _write_exclusive_file(path: Path, text: str, mode: int = 0o644) -> None:
    """Create a new regular file without following symlinks or overwriting existing files."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    os.chmod(str(path), mode)


def _append_no_follow(path: Path, text: str) -> None:
    """Append to an existing regular file without following symlinks."""
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(text)


def _format_schema_error(exc: Exception) -> str:
    """Format a jsonschema ValidationError with location and validator only (no record dump)."""
    if hasattr(exc, "absolute_path") and hasattr(exc, "validator"):
        loc = ".".join(str(p) for p in exc.absolute_path) or "$"
        return f"validator={exc.validator!r} at {loc}"
    return type(exc).__name__


def _run_git(args: list[str], env: dict[str, str], op: str) -> subprocess.CompletedProcess[str]:
    """Run git with sanitized failure diagnostics (no raw command/output leaks)."""
    try:
        proc = subprocess.run(
            ["git", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {op} timed out after {exc.timeout}s") from None
    if proc.returncode != 0:
        raise RuntimeError(f"git {op} failed (rc={proc.returncode})")
    return proc


def _ensure_local_ignores_and_stage(repo_dir: Path, git_env: dict[str, str]) -> None:
    """Enforce .gitignore exclusions for machine-local settings AFTER overlays, then stage cleanly."""
    root_ig = _assert_no_symlink_between(repo_dir, ".gitignore")
    existing_ig = root_ig.read_text(encoding="utf-8") if root_ig.is_file() else ""
    lines = existing_ig.splitlines()
    missing_entries = [p for p in (".claude/settings.local.json", ".dvc/config.local") if p not in lines]
    if missing_entries:
        sep = "" if not existing_ig or existing_ig.endswith("\n") else "\n"
        root_ig.write_text(existing_ig + sep + "\n".join(missing_entries) + "\n", encoding="utf-8")
    _assert_git_points_to_target(repo_dir, git_env)
    _run_git(["-C", str(repo_dir), "add", "-A"], git_env, "add")
    _run_git(
        [
            "-C",
            str(repo_dir),
            "rm",
            "--cached",
            "--ignore-unmatch",
            "-q",
            "--",
            ".claude/settings.local.json",
            ".dvc/config.local",
        ],
        git_env,
        "rm-cached",
    )


def _assert_no_symlink_between(root: Path, rel_path: str) -> Path:
    """Resolve ``root / rel_path`` verifying no path component below ``root`` is a symlink."""
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if cur.is_symlink():
            raise TraceValidationError(f"Refusing to traverse or write symlink path: {cur}")
    return cur


def _isolated_base_env(home_dir: Path) -> dict[str, str]:
    """Minimal allowlisted subprocess environment isolated from caller Git & HOME state."""
    env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOWLIST}
    env["HOME"] = str(home_dir)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


def _prep_shim_path(shim_bin: Path, base_path: str) -> str:
    """Install a python3 exec shim pinning sys.executable (no symlink follow) and build PATH."""
    py_shim = shim_bin / "python3"
    if py_shim.is_symlink() or py_shim.exists():
        raise ValueError(f"Refusing to overwrite existing python3 shim: {py_shim}")
    _write_exclusive_file(
        py_shim,
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
        mode=0o755,
    )
    parts = [str(shim_bin)]
    bash = _bash_bin()
    if os.path.isabs(bash):
        parts.append(str(Path(bash).parent))
    if base_path:
        parts.append(base_path)
    return os.pathsep.join(parts)


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _validate_session_id(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or raw in (".", "..") or not _SESSION_ID_RX.fullmatch(raw):
        raise TraceValidationError(
            f"{field_name}: invalid session_id {raw!r} (must match ^[A-Za-z0-9._-]{{1,128}}$)"
        )
    return raw


def _validate_agent_id(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or not _AGENT_ID_RX.fullmatch(raw):
        raise TraceValidationError(
            f"{field_name}: invalid agent_id {raw!r} (must match ^[A-Za-z0-9-]{{1,128}}$)"
        )
    return raw


def _validate_rel_path(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise TraceValidationError(f"{field_name}: must be a non-empty relative path string")
    if "\0" in raw or raw.startswith("/") or raw.startswith("\\"):
        raise TraceValidationError(f"{field_name}: must be a safe relative path, got {raw!r}")
    parts = Path(raw).parts
    if not parts or any(part in ("..", "") for part in parts):
        raise TraceValidationError(f"{field_name}: path traversal not allowed: {raw!r}")
    return raw


def _validate_str_list(raw: Any, field_name: str) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise TraceValidationError(f"{field_name} must be a list of strings")
    return raw


def validate_trace(doc: Any) -> dict[str, Any]:
    """Strictly validate a parsed trace document against ``mycelium.session_trace.v1``."""
    if not isinstance(doc, dict):
        raise TraceValidationError("Trace document must be a JSON object")
    unknown_top = set(doc) - ALLOWED_TOP_LEVEL_KEYS
    if unknown_top:
        raise TraceValidationError(f"Unknown top-level key(s): {sorted(unknown_top)}")
    if doc.get("schema_version") != SCHEMA_VERSION:
        raise TraceValidationError(
            f"Unsupported schema_version: {doc.get('schema_version')!r} (expected {SCHEMA_VERSION!r})"
        )
    name = doc.get("name")
    if not isinstance(name, str) or not name.strip():
        raise TraceValidationError("Trace 'name' must be a non-empty string")
    if "description" in doc and not isinstance(doc["description"], str):
        raise TraceValidationError("Trace 'description' must be a string")
    host = doc.get("host")
    if host not in SUPPORTED_HOSTS:
        raise TraceValidationError(f"Unsupported host: {host!r} (expected one of {sorted(SUPPORTED_HOSTS)})")
    for bool_key in ("use_canary_repo", "dvc_enabled"):
        if bool_key in doc and not isinstance(doc[bool_key], bool):
            raise TraceValidationError(f"{bool_key!r} must be a boolean")

    repo_files = doc.get("repo_files", {})
    if not isinstance(repo_files, dict):
        raise TraceValidationError("'repo_files' must be an object mapping relative paths to file text")
    for rel, content in repo_files.items():
        _validate_rel_path(rel, "repo_files key")
        if not isinstance(content, str):
            raise TraceValidationError(f"repo_files[{rel!r}] must be a string")

    events = doc.get("events")
    if not isinstance(events, list) or not events:
        raise TraceValidationError("'events' must be a non-empty list")
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            raise TraceValidationError(f"events[{idx}] must be an object")
        etype = ev.get("type")
        if etype not in SUPPORTED_EVENT_TYPES:
            raise TraceValidationError(f"events[{idx}].type={etype!r} is unsupported")
        unknown_ev = set(ev) - ALLOWED_EVENT_KEYS[etype]
        if unknown_ev:
            raise TraceValidationError(f"events[{idx}] ({etype}) has unknown key(s): {sorted(unknown_ev)}")
        _validate_session_id(ev.get("session_id"), f"events[{idx}].session_id")
        if "agent_id" in ev:
            _validate_agent_id(ev["agent_id"], f"events[{idx}].agent_id")
        if "agent_type" in ev and not isinstance(ev["agent_type"], str):
            raise TraceValidationError(f"events[{idx}].agent_type must be a string")

        if etype == "session_start":
            if "source" in ev and not isinstance(ev["source"], str):
                raise TraceValidationError(f"events[{idx}].source must be a string")
        elif etype == "bash":
            if not isinstance(ev.get("command"), str) or not ev["command"].strip():
                raise TraceValidationError(f"events[{idx}].command must be a non-empty string")
            if "expect_exit" in ev and ev["expect_exit"] is not None and not _is_strict_int(ev["expect_exit"]):
                raise TraceValidationError(f"events[{idx}].expect_exit must be an int or null")
            for bkey in ("skip_post_tool_use", "codex_item_completed"):
                if bkey in ev and not isinstance(ev[bkey], bool):
                    raise TraceValidationError(f"events[{idx}].{bkey} must be a boolean")
            if "env" in ev:
                if not isinstance(ev["env"], dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in ev["env"].items()
                ):
                    raise TraceValidationError(f"events[{idx}].env must map strings to strings")
        elif etype == "bash_overlap":
            for k in ("command_a", "command_b"):
                if not isinstance(ev.get(k), str) or not ev[k].strip():
                    raise TraceValidationError(f"events[{idx}].{k} must be a non-empty string")
        elif etype == "deliver_codex_completions":
            if "mark_idle" in ev and not isinstance(ev["mark_idle"], bool):
                raise TraceValidationError(f"events[{idx}].mark_idle must be a boolean")
        elif etype in ("edit", "read"):
            _validate_rel_path(ev.get("path"), f"events[{idx}].path")
            if etype == "edit":
                if not ("content" in ev or "append" in ev):
                    raise TraceValidationError(f"events[{idx}] edit requires 'content' or 'append'")
                for k in ("content", "append"):
                    if k in ev and not isinstance(ev[k], str):
                        raise TraceValidationError(f"events[{idx}].{k} must be a string")
        elif etype == "write_handoff":
            if "content" in ev and not isinstance(ev["content"], str):
                raise TraceValidationError(f"events[{idx}].content must be a string")
        elif etype == "stop":
            if "retry" in ev and not isinstance(ev["retry"], bool):
                raise TraceValidationError(f"events[{idx}].retry must be a boolean")
            if "record_stop_command_as" in ev and (
                not isinstance(ev["record_stop_command_as"], str) or not ev["record_stop_command_as"].strip()
            ):
                raise TraceValidationError(f"events[{idx}].record_stop_command_as must be a non-empty string")

    expectations = doc.get("expectations")
    if not isinstance(expectations, dict) or not expectations:
        raise TraceValidationError("'expectations' must be a non-empty object")
    unknown = set(expectations) - ALLOWED_EXPECTATION_KEYS
    if unknown:
        raise TraceValidationError(f"Unknown expectation key(s): {sorted(unknown)}")

    for bkey in (
        "require_observations_non_unavailable",
        "require_declared_steps_matches_run",
        "forbid_helper_skips",
        "forbid_helper_actions",
        "forbid_redacted_summary_paths",
        "require_redacted_action_io_exercised",
        "require_io_notes_empty",
        "require_io_open_empty",
        "require_zero_inline_note_hashes",
        "require_completed_registry",
    ):
        if bkey in expectations and not isinstance(expectations[bkey], bool):
            raise TraceValidationError(f"expectations.{bkey} must be a boolean")

    for ikey in (
        "expected_manifest_count",
        "max_skips",
        "min_post_action_protocols",
        "min_declared_steps_reminders",
        "max_declared_steps_reminders",
    ):
        if ikey in expectations and (not _is_strict_int(expectations[ikey]) or expectations[ikey] < 0):
            raise TraceValidationError(f"expectations.{ikey} must be a non-negative int")

    for lkey in (
        "required_skip_reasons",
        "required_skip_details",
        "required_scripts",
        "required_overlap_scripts",
        "required_agents_seen",
        "require_yielded_expired_reasons",
    ):
        if lkey in expectations:
            _validate_str_list(expectations[lkey], f"expectations.{lkey}")

    if "required_action_exits" in expectations:
        exits_map = expectations["required_action_exits"]
        if not isinstance(exits_map, dict) or not all(
            isinstance(k, str) and _is_strict_int(v) for k, v in exits_map.items()
        ):
            raise TraceValidationError("expectations.required_action_exits must map script suffix to int exit code")

    if "required_declared_stages" in expectations:
        stages_map = expectations["required_declared_stages"]
        if not isinstance(stages_map, dict) or not stages_map:
            raise TraceValidationError("expectations.required_declared_stages must be a non-empty object")
        for s_name, s_spec in stages_map.items():
            if not isinstance(s_name, str) or not isinstance(s_spec, dict):
                raise TraceValidationError(f"expectations.required_declared_stages[{s_name!r}] must be an object")
            bad_s = set(s_spec) - {"outputs", "params"}
            if bad_s:
                raise TraceValidationError(
                    f"expectations.required_declared_stages[{s_name!r}] has unknown key(s): {sorted(bad_s)}"
                )
            if "outputs" in s_spec:
                _validate_str_list(s_spec["outputs"], f"required_declared_stages[{s_name!r}].outputs")
            if "params" in s_spec:
                _validate_str_list(s_spec["params"], f"required_declared_stages[{s_name!r}].params")

    if "require_handoff_marker" in expectations and not isinstance(expectations["require_handoff_marker"], str):
        raise TraceValidationError("expectations.require_handoff_marker must be a string")

    if "stop_decisions" in expectations:
        if not isinstance(expectations["stop_decisions"], list):
            raise TraceValidationError("expectations.stop_decisions must be a list")
        for idx, spec in enumerate(expectations["stop_decisions"]):
            if not isinstance(spec, dict):
                raise TraceValidationError(f"expectations.stop_decisions[{idx}] must be an object")
            bad_sd = set(spec) - ALLOWED_STOP_DECISION_KEYS
            if bad_sd:
                raise TraceValidationError(
                    f"expectations.stop_decisions[{idx}] has unknown key(s): {sorted(bad_sd)}"
                )
            _validate_session_id(spec.get("session_id"), f"expectations.stop_decisions[{idx}].session_id")
            s_idx = spec.get("index")
            if not _is_strict_int(s_idx) or s_idx < 0:
                raise TraceValidationError(f"expectations.stop_decisions[{idx}].index must be a non-negative int")
            if spec.get("decision") not in ("accept", "block"):
                raise TraceValidationError(
                    f"expectations.stop_decisions[{idx}].decision must be 'accept' or 'block'"
                )
            if "forbid_substrings" in spec:
                _validate_str_list(spec["forbid_substrings"], f"stop_decisions[{idx}].forbid_substrings")
            if "require_helper_command" in spec and not isinstance(spec["require_helper_command"], bool):
                raise TraceValidationError(
                    f"expectations.stop_decisions[{idx}].require_helper_command must be a boolean"
                )
    return doc


def _assert_git_points_to_target(target: Path, git_env: dict[str, str]) -> None:
    top = _run_git(["-C", str(target), "rev-parse", "--show-toplevel"], git_env, "rev-parse-toplevel").stdout.strip()
    git_dir = _run_git(["-C", str(target), "rev-parse", "--absolute-git-dir"], git_env, "rev-parse-git-dir").stdout.strip()
    if not os.path.samefile(top, target) or not os.path.samefile(git_dir, target / ".git"):
        raise RuntimeError(f"Git containment check failed for {target}")


def _init_minimal_repo(repo_dir: Path, repo_files: dict[str, str], plugin_root: Path, home_dir: Path) -> None:
    if repo_dir.is_symlink() or repo_dir.exists():
        raise ValueError(f"Refusing to overwrite existing or symlinked replay repo path: {repo_dir}")
    repo_dir.mkdir(parents=False, exist_ok=False)
    git_env = _isolated_base_env(home_dir)

    _run_git(["-c", "core.hooksPath=/dev/null", "init", "-q", "-b", "main", str(repo_dir)], git_env, "init")
    _assert_git_points_to_target(repo_dir, git_env)
    for key, val in (
        ("user.name", "Trace Replay"),
        ("user.email", "replay@example.invalid"),
        ("commit.gpgsign", "false"),
        ("core.hooksPath", "/dev/null"),
    ):
        _run_git(["-C", str(repo_dir), "config", key, val], git_env, f"config-{key}")

    try:
        init_proc = subprocess.run(
            [sys.executable, str(plugin_root / "skills" / "core" / "scripts" / "init_repo.py"), "--target-dir", str(repo_dir)],
            cwd=str(repo_dir),
            env=git_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"init_repo.py timed out after {exc.timeout}s") from None
    if init_proc.returncode != 0:
        raise RuntimeError(f"init_repo.py failed (rc={init_proc.returncode})")

    (repo_dir / ".mycelium" / "plugin-root").write_text(f"{plugin_root}\n", encoding="utf-8")

    for rel, text in repo_files.items():
        dst = _assert_no_symlink_between(repo_dir, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")

    # Apply machine-local exclusions AFTER repo_files so a custom trace .gitignore cannot undo them.
    _ensure_local_ignores_and_stage(repo_dir, git_env)
    _run_git(
        [
            "-C",
            str(repo_dir),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "init trace replay repo",
        ],
        git_env,
        "commit",
    )


class _TraceDriver:
    """Runs trace events through real Mycelium hooks using captured host envelopes."""

    def __init__(
        self,
        host: str,
        repo: Path,
        work_dir: Path,
        shim_bin: Path,
        plugin_root: Path,
        home_dir: Path,
        transcripts_dir: Path,
        knowledge_dir: Path,
        codex_home: Path | None,
    ) -> None:
        self.host = host
        self.repo = repo.resolve()
        self.work_dir = work_dir.resolve()
        self._transcripts_dir = transcripts_dir.resolve()
        self.hooks_dir = plugin_root.resolve() / "skills" / "core" / "hooks"
        self.bash = _bash_bin()
        self._seq = 0
        self._turn_seq: dict[str, int] = {}
        self.declared_steps_reminders = 0
        self.post_action_protocols = 0
        self.had_observed_call = False
        self.helper_observation_ids: set[str] = set()
        self.yielded_call_ids: list[str] = []
        self._pending_codex_completions: dict[tuple[str, str | None], list[tuple[str, str, int, str]]] = {}
        self.stop_results: dict[str, list[dict[str, Any]]] = {}
        self.started_sessions: list[str] = []
        self.session_log_ids: dict[str, str] = {}
        self.session_log_paths: dict[str, list[tuple[str, Path]]] = {}
        self.log_id_to_host_session: dict[str, str] = {}
        self.vars: dict[str, str] = {}
        self._transcripts: dict[tuple[str, str | None], Path] = {}

        if host == "codex":
            if codex_home is None:
                raise ValueError("codex_home is required for Codex trace replay")
            self._codex_home: Path | None = codex_home.resolve()
            cur = self._codex_home
            for part in ("sessions", "2026", "12", "20"):
                cur = cur / part
                cur.mkdir(parents=False, exist_ok=False)
            self._codex_sessions_dir: Path | None = cur
        else:
            self._codex_home = None
            self._codex_sessions_dir = None

        self.claude_tpl = json.loads(
            (TESTDATA_DIR / "claude-2.1.325-tool-hooks.json").read_text(encoding="utf-8")
        )
        self.codex_tpl = json.loads(
            (TESTDATA_DIR / "codex-0.171-posttooluse-bash.json").read_text(encoding="utf-8")
        )

        self.env = _isolated_base_env(home_dir)
        self.env.update(
            {
                "PATH": _prep_shim_path(shim_bin, self.env.get("PATH", "")),
                "MYCELIUM_HOOK_HOST": host,
                "MYCELIUM_KNOWLEDGE_DIR": str(knowledge_dir.resolve()),
                "MYCELIUM_KNOWLEDGE_AUDIT_WAIT": "1",
            }
        )
        if self._codex_home is not None:
            self.env["CODEX_HOME"] = str(self._codex_home)

    def _transcript_for(self, sid: str, agent_id: str | None = None) -> Path:
        key = (sid, agent_id)
        path = self._transcripts.get(key)
        if path is None:
            if self._codex_sessions_dir is not None:
                if agent_id is not None:
                    path = self._codex_sessions_dir / f"rollout-2026-12-20T00-00-00-{agent_id}.jsonl"
                    meta = {
                        "type": "session_meta",
                        "payload": {"id": agent_id, "session_id": sid},
                    }
                    _write_exclusive_file(path, json.dumps(meta) + "\n", mode=0o644)
                else:
                    path = self._codex_sessions_dir / f"rollout-2026-12-20T00-00-00-{sid}.jsonl"
                    _write_exclusive_file(path, "", mode=0o644)
            else:
                suffix = f"-{agent_id}" if agent_id else ""
                path = self._transcripts_dir / f"{self.host}-{sid}{suffix}-transcript.jsonl"
                _write_exclusive_file(path, "", mode=0o644)
            self._transcripts[key] = path
        return path

    def _record_session_log_id(self, sid: str) -> None:
        active_tmp = self.repo / ".mycelium" / "run" / self.host / sid / "active-session-log.tmp"
        if active_tmp.is_file():
            first_line = active_tmp.read_text(encoding="utf-8").splitlines()[0].strip()
            log_path = Path(first_line) if first_line else None
            if log_path is not None and log_path.is_file():
                m_sid = re.search(r"^session_id:\s*(\S+)", log_path.read_text(encoding="utf-8"), re.MULTILINE)
                if m_sid:
                    log_id = m_sid.group(1)
                    self.session_log_ids[sid] = log_id
                    bucket = self.session_log_paths.setdefault(sid, [])
                    entry = (log_id, log_path)
                    if entry not in bucket:
                        bucket.append(entry)
                    self.log_id_to_host_session[log_id] = sid

    def _turn_id(self, sid: str) -> str:
        return f"turn-{self._turn_seq.get(sid, 1)}"

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self.host}-{self._seq:03d}"

    def _expand(self, text: str) -> str:
        out = text
        for key, value in self.vars.items():
            out = out.replace("{" + key + "}", value)
        return out

    def _run_hook(self, hook_name: str, payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self.bash, str(self.hooks_dir / hook_name)],
                cwd=str(self.repo),
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                env=self.env,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"hook {hook_name} timed out after {exc.timeout}s") from None

    def _append_codex_item_completed(
        self, sid: str, cmd: str, call_id: str, exit_code: int, turn_id: str, agent_id: str | None = None
    ) -> None:
        item = copy.deepcopy(self.codex_tpl["transcript_item_completed"])
        item["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        item["payload"]["thread_id"] = agent_id or sid
        item["payload"]["turn_id"] = turn_id
        item["payload"]["item"]["id"] = call_id
        item["payload"]["item"]["command"] = ["/bin/zsh", "-lc", cmd]
        item["payload"]["item"]["cwd"] = f"file://{self.repo}"
        item["payload"]["item"]["parsed_cmd"] = [{"type": "unknown", "cmd": cmd}]
        item["payload"]["item"]["status"] = "completed" if exit_code == 0 else "failed"
        item["payload"]["item"]["exit_code"] = exit_code
        _append_no_follow(self._transcript_for(sid, agent_id), json.dumps(item) + "\n")

    def _bash_pre_payload(
        self, sid: str, cmd: str, call_id: str, turn_id: str, agent_id: str | None = None, agent_type: str | None = None
    ) -> dict[str, Any]:
        transcript = self._transcript_for(sid, agent_id)
        if self.host == "claude":
            p = copy.deepcopy(self.claude_tpl["bash_pre"])
            p["session_id"] = sid
            p["cwd"] = str(self.repo)
            p["transcript_path"] = str(transcript)
            p["tool_use_id"] = call_id
            p["tool_input"] = {"command": cmd, "description": "Trace replay command"}
        else:
            p = {
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "model": "gpt-6.3-astra",
                "permission_mode": "default",
                "session_id": sid,
                "tool_input": {"command": cmd},
                "tool_name": "Bash",
                "tool_use_id": call_id,
                "transcript_path": str(transcript),
                "turn_id": turn_id,
            }
        if agent_id is not None:
            p["agent_id"] = agent_id
        if agent_type is not None:
            p["agent_type"] = agent_type
        return p

    def _bash_post_payload(
        self,
        sid: str,
        cmd: str,
        call_id: str,
        turn_id: str,
        exit_code: int,
        stdout: str,
        stderr: str,
        agent_id: str | None = None,
        agent_type: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        transcript = self._transcript_for(sid, agent_id)
        if self.host == "claude":
            if exit_code == 0:
                p = copy.deepcopy(self.claude_tpl["bash_post"])
                p["session_id"] = sid
                p["cwd"] = str(self.repo)
                p["transcript_path"] = str(transcript)
                p["tool_use_id"] = call_id
                p["tool_input"] = {"command": cmd, "description": "Trace replay command"}
                p["tool_response"] = {
                    "stdout": stdout,
                    "stderr": stderr,
                    "interrupted": False,
                    "isImage": False,
                    "noOutputExpected": False,
                }
                event_kind = "PostToolUse"
            else:
                p = copy.deepcopy(self.claude_tpl["bash_failure"])
                p["session_id"] = sid
                p["cwd"] = str(self.repo)
                p["transcript_path"] = str(transcript)
                p["tool_use_id"] = call_id
                p["tool_input"] = {"command": cmd, "description": "Trace replay command"}
                err_tail = (stderr or stdout).strip()
                p["error"] = f"Exit code {exit_code}" + (f"\n{err_tail}" if err_tail else "")
                p["is_interrupt"] = False
                event_kind = "PostToolUseFailure"
        else:
            self._append_codex_item_completed(sid, cmd, call_id, exit_code, turn_id, agent_id=agent_id)
            p = {
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "model": "gpt-6.3-astra",
                "permission_mode": "default",
                "session_id": sid,
                "tool_input": {"command": cmd},
                "tool_name": "Bash",
                "tool_response": stdout,
                "tool_use_id": call_id,
                "transcript_path": str(transcript),
                "turn_id": turn_id,
            }
            event_kind = "PostToolUse"
        if agent_id is not None:
            p["agent_id"] = agent_id
        if agent_type is not None:
            p["agent_type"] = agent_type
        return event_kind, p

    def _finish_bash_post(
        self,
        sid: str,
        cmd: str,
        call_id: str,
        turn_id: str,
        proc: subprocess.CompletedProcess[str],
        agent_id: str | None = None,
        agent_type: str | None = None,
    ) -> None:
        event_kind, post_payload = self._bash_post_payload(
            sid, cmd, call_id, turn_id, proc.returncode, proc.stdout, proc.stderr, agent_id=agent_id, agent_type=agent_type
        )
        # Real Claude Code routes failed Bash calls to PostToolUseFailure (data-tracker only, not post-action).
        if event_kind == "PostToolUse":
            pa = self._run_hook("mycelium-post-action.sh", post_payload)
            if pa.returncode != 0:
                raise RuntimeError(f"mycelium-post-action.sh failed (rc={pa.returncode})")
            if pa.stdout.strip():
                ctx = json.loads(pa.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
                if "MYCELIUM POST-ACTION PROTOCOL:" in ctx:
                    self.post_action_protocols += 1
                if "DECLARED STEPS:" in ctx:
                    self.declared_steps_reminders += 1
        dt = self._run_hook("mycelium-data-tracker.sh", post_payload)
        if dt.returncode != 0:
            raise RuntimeError(f"mycelium-data-tracker.sh failed (rc={dt.returncode})")

    def run_event(self, ev: dict[str, Any], event_idx: int = 0) -> None:
        etype = ev["type"]
        sid = ev["session_id"]

        if etype == "session_start":
            if sid not in self.started_sessions:
                self.started_sessions.append(sid)
            res = self._run_hook(
                "mycelium-health.sh",
                {
                    "session_id": sid,
                    "cwd": str(self.repo),
                    "hook_event_name": "SessionStart",
                    "source": ev.get("source", "startup"),
                    "transcript_path": str(self._transcript_for(sid)),
                },
            )
            if res.returncode != 0:
                raise RuntimeError(f"event[{event_idx}] (session_start): mycelium-health.sh failed (rc={res.returncode})")
            self._record_session_log_id(sid)
            return

        if etype == "bash":
            cmd = self._expand(ev["command"])
            call_id = self._next_id("bash")
            turn_id = self._turn_id(sid)
            agent_id = ev.get("agent_id")
            agent_type = ev.get("agent_type")
            self.had_observed_call = True
            if ".mycelium/helper.py" in cmd:
                self.helper_observation_ids.add(f"{self.host}:{call_id}")
            pre = self._run_hook(
                "mycelium-io-observer.sh",
                self._bash_pre_payload(sid, cmd, call_id, turn_id, agent_id=agent_id, agent_type=agent_type),
            )
            if pre.returncode != 0:
                raise RuntimeError(f"event[{event_idx}] (bash): mycelium-io-observer.sh (Pre) failed (rc={pre.returncode})")
            cmd_env = dict(self.env)
            if ev.get("env"):
                cmd_env.update(ev["env"])
            try:
                proc = subprocess.run(
                    [self.bash, "-c", cmd],
                    cwd=str(self.repo),
                    env=cmd_env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"event[{event_idx}] (bash): command timed out after {exc.timeout}s") from None
            expect_exit = ev.get("expect_exit", 0)
            if expect_exit is not None and proc.returncode != expect_exit:
                raise RuntimeError(
                    f"event[{event_idx}] (bash): command exited {proc.returncode} (expected {expect_exit}); "
                    f"stdout_bytes={len(proc.stdout)} stderr_bytes={len(proc.stderr)}"
                )
            if ev.get("skip_post_tool_use"):
                self.yielded_call_ids.append(call_id)
                if self.host == "codex":
                    if ev.get("codex_item_completed", False):
                        self._append_codex_item_completed(
                            sid, cmd, call_id, proc.returncode, turn_id, agent_id=agent_id
                        )
                    elif "codex_item_completed" not in ev:
                        # Queue completion for explicit `deliver_codex_completions` (or immediately
                        # before Stop) so mid-turn PostToolUse cannot race the 15s grace window.
                        self._pending_codex_completions.setdefault((sid, agent_id), []).append(
                            (cmd, call_id, proc.returncode, turn_id)
                        )
                return
            self._finish_bash_post(sid, cmd, call_id, turn_id, proc, agent_id=agent_id, agent_type=agent_type)
            return

        if etype == "deliver_codex_completions":
            agent_id = ev.get("agent_id")
            queued = self._pending_codex_completions.pop((sid, agent_id), [])
            for cmd, call_id, rc, turn_id in queued:
                self._append_codex_item_completed(sid, cmd, call_id, rc, turn_id, agent_id=agent_id)
            if ev.get("mark_idle") and self.host == "codex":
                done_line = {
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": self._turn_id(sid)},
                }
                _append_no_follow(self._transcript_for(sid, agent_id), json.dumps(done_line) + "\n")
            return

        if etype == "bash_overlap":
            cmd_a = self._expand(ev["command_a"])
            cmd_b = self._expand(ev["command_b"])
            id_a = self._next_id("bash")
            id_b = self._next_id("bash")
            turn_id = self._turn_id(sid)
            self.had_observed_call = True
            for cid, cmd in ((id_a, cmd_a), (id_b, cmd_b)):
                if ".mycelium/helper.py" in cmd:
                    self.helper_observation_ids.add(f"{self.host}:{cid}")
                pre = self._run_hook("mycelium-io-observer.sh", self._bash_pre_payload(sid, cmd, cid, turn_id))
                if pre.returncode != 0:
                    raise RuntimeError(
                        f"event[{event_idx}] (bash_overlap): mycelium-io-observer.sh (Pre) failed (rc={pre.returncode})"
                    )
            try:
                proc_a = subprocess.run(
                    [self.bash, "-c", cmd_a], cwd=str(self.repo), env=self.env, capture_output=True, text=True, timeout=60
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"event[{event_idx}] (bash_overlap): command_a timed out after {exc.timeout}s") from None
            try:
                proc_b = subprocess.run(
                    [self.bash, "-c", cmd_b], cwd=str(self.repo), env=self.env, capture_output=True, text=True, timeout=60
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"event[{event_idx}] (bash_overlap): command_b timed out after {exc.timeout}s") from None
            if proc_a.returncode != 0:
                raise RuntimeError(f"event[{event_idx}] (bash_overlap): command_a failed (rc={proc_a.returncode})")
            if proc_b.returncode != 0:
                raise RuntimeError(f"event[{event_idx}] (bash_overlap): command_b failed (rc={proc_b.returncode})")
            self._finish_bash_post(sid, cmd_a, id_a, turn_id, proc_a)
            self._finish_bash_post(sid, cmd_b, id_b, turn_id, proc_b)
            return

        if etype == "edit":
            rel = ev["path"]
            target = _assert_no_symlink_between(self.repo, rel)
            call_id = self._next_id("edit")
            self.had_observed_call = True
            existed = target.exists()
            if "append" in ev:
                existing = target.read_text(encoding="utf-8") if target.is_file() else ""
                new_text = existing + ev["append"]
            else:
                new_text = ev["content"]
            patch_verb = "Update" if existed else "Add"
            tool_name = "Write" if self.host == "claude" else "apply_patch"
            tool_input = (
                {"file_path": str(target), "content": new_text}
                if self.host == "claude"
                else {"command": f"*** Begin Patch\n*** {patch_verb} File: {rel}\n*** End Patch\n"}
            )
            pre_payload: dict[str, Any] = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "tool_name": tool_name,
                "tool_input": tool_input,
                "tool_use_id": call_id,
                "transcript_path": str(self._transcript_for(sid, ev.get("agent_id"))),
            }
            if ev.get("agent_id") is not None:
                pre_payload["agent_id"] = ev["agent_id"]
            if ev.get("agent_type") is not None:
                pre_payload["agent_type"] = ev["agent_type"]
            if self._run_hook("mycelium-io-observer.sh", pre_payload).returncode != 0:
                raise RuntimeError("mycelium-io-observer.sh (Pre edit) failed")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_text, encoding="utf-8")
            post_payload = {
                **pre_payload,
                "hook_event_name": "PostToolUse",
                "tool_response": {"success": True} if self.host == "claude" else "Success.",
            }
            if self._run_hook("mycelium-activity-tracker.sh", post_payload).returncode != 0:
                raise RuntimeError("mycelium-activity-tracker.sh failed")
            if self._run_hook("mycelium-io-observer.sh", post_payload).returncode != 0:
                raise RuntimeError("mycelium-io-observer.sh (Post edit) failed")
            return

        if etype == "read":
            rel = ev["path"]
            target = _assert_no_symlink_between(self.repo, rel)
            payload: dict[str, Any] = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(target)},
                "tool_response": {},
            }
            if ev.get("agent_id") is not None:
                payload["agent_id"] = ev["agent_id"]
            if ev.get("agent_type") is not None:
                payload["agent_type"] = ev["agent_type"]
            if self._run_hook("mycelium-read-tracker.sh", payload).returncode != 0:
                raise RuntimeError("mycelium-read-tracker.sh failed")
            return

        if etype == "write_handoff":
            _validate_session_id(sid, "write_handoff.session_id")
            mycelium_dir = self.repo / ".mycelium"
            run_root = mycelium_dir / "run"
            host_run_root = run_root / self.host
            for ancestor in (mycelium_dir, run_root, host_run_root):
                if ancestor.is_symlink():
                    raise TraceValidationError(f"Refusing symlink in run state chain: {ancestor}")
            host_run_root.mkdir(parents=True, exist_ok=True)
            run_dir = host_run_root / sid
            if run_dir.is_symlink():
                raise TraceValidationError(f"Refusing symlink run_dir: {run_dir}")
            run_dir.mkdir(parents=False, exist_ok=True)
            if not os.path.samefile(run_dir.parent, host_run_root):
                raise TraceValidationError(f"Unsafe write_handoff run_dir for session_id={sid!r}")
            handoff_path = run_dir / "last-session.md"
            if handoff_path.is_symlink():
                raise TraceValidationError(f"Refusing symlink handoff path: {handoff_path}")
            handoff_path.write_text(ev.get("content", _DEFAULT_HANDOFF), encoding="utf-8")
            return

        if etype == "stop":
            # Record active session_log_id before Stop potentially finalizes and clears active-session-log.tmp.
            self._record_session_log_id(sid)
            # Deliver any queued main-agent yielded completions immediately before Stop so
            # mid-turn PostToolUse cannot race the 15s grace window.
            for cmd, call_id, rc, turn_id in self._pending_codex_completions.pop((sid, None), []):
                self._append_codex_item_completed(sid, cmd, call_id, rc, turn_id)
            payload = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "Stop",
                "stop_hook_active": bool(ev.get("retry", False)),
                "transcript_path": str(self._transcript_for(sid)),
            }
            res = self._run_hook("mycelium-stop-check.sh", payload)
            if res.returncode != 0:
                raise RuntimeError(f"event[{event_idx}] (stop): mycelium-stop-check.sh failed (rc={res.returncode})")
            parsed, decision = parse_stop_output(res.stdout)
            self.stop_results.setdefault(sid, []).append(parsed)
            # Only advance turn_id when Stop strictly ACCEPTS without continuation channels.
            if decision == "accept":
                self._turn_seq[sid] = self._turn_seq.get(sid, 1) + 1
            var_name = ev.get("record_stop_command_as")
            if var_name and isinstance(parsed, dict) and parsed.get("reason"):
                cmds = re.findall(r"`([^`]*)`", str(parsed["reason"]))
                if cmds:
                    self.vars[var_name] = cmds[0]
                    self.vars[f"{var_name}_prefix"] = cmds[0].replace(" --help", "")
            return

        raise TraceValidationError(f"Unhandled event type: {etype!r}")


_ACCEPTED_STOP_KEYS = frozenset({"systemMessage", "suppressOutput", "stopReason"})
_DATA_ONLY_SID_RX = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _classify_stop_decision(row: Any) -> str:
    """Strictly classify a parsed Claude/Codex mycelium-stop-check.sh response.

    Accepted Stop responses must be empty or carry only non-continuing keys
    (``systemMessage``, ``suppressOutput``, ``stopReason``, or ``decision: "approve"``
    with only those keys). Any continuation channel (such as ``hookSpecificOutput`` /
    ``additionalContext``), non-object JSON (``null``, ``[]``), explicit
    ``{"decision": null}``, or unsupported decision (e.g. ``"continue"``) is invalid.
    """
    if not isinstance(row, dict):
        return f"invalid:non-object:{type(row).__name__}"
    if row.get("_raw_invalid"):
        return "invalid:malformed-json"
    if "_raw_invalid_type" in row:
        return f"invalid:non-object:{row['_raw_invalid_type']}"
    if "decision" in row:
        dec = row["decision"]
        if dec == "block":
            return "block"
        if dec == "approve":
            extra = sorted(set(row) - (_ACCEPTED_STOP_KEYS | {"decision"}))
            if extra:
                return f"invalid:continuation-or-unexpected-accept-keys:{extra}"
            return "accept"
        return f"invalid:{dec!r}"
    extra = sorted(set(row) - _ACCEPTED_STOP_KEYS)
    if extra:
        return f"invalid:continuation-or-unexpected-accept-keys:{extra}"
    return "accept"


def parse_stop_output(raw_stdout: str) -> tuple[dict[str, Any], str]:
    """Parse and strictly classify stdout from mycelium-stop-check.sh."""
    text = raw_stdout.strip()
    if not text:
        return {}, "accept"
    try:
        loaded = json.loads(text)
    except ValueError:
        row = {"_raw_invalid": True}
        return row, _classify_stop_decision(row)
    if not isinstance(loaded, dict):
        row = {"_raw_invalid_type": type(loaded).__name__}
        return row, _classify_stop_decision(row)
    return loaded, _classify_stop_decision(loaded)


def _canonical_data_only_sid_part(sid: str) -> str:
    if _DATA_ONLY_SID_RX.fullmatch(sid):
        return sid
    return "h" + hashlib.sha256(sid.encode("utf-8")).hexdigest()[:16]


def _resolve_manifest_host_session(
    m_doc: dict[str, Any],
    host: str | None,
    log_id_to_host_session: dict[str, str],
    known_sessions: set[str],
) -> tuple[str | None, str]:
    """Resolve manifest['session_id'] to (host_session_id, kind).

    Matches either a recorded session-log ID (``YYYY-MM-DD-NNN``) or the canonical
    data-only manifest identity ``data-commands-<host>-<sid_part>-<first_event_id[:12]>``
    from ``skills/core/hooks/mycelium-data-lineage-stop.sh``.
    """
    m_sid = str(m_doc.get("session_id") or "")
    if m_sid in log_id_to_host_session:
        return log_id_to_host_session[m_sid], "session-log"
    if host and m_sid.startswith(f"data-commands-{host}-"):
        actions = m_doc.get("actions") or []
        data_cmds = m_doc.get("data_commands") or []
        if not actions and data_cmds:
            first_eid = str(data_cmds[0].get("event_id") or "")[:12]
            if first_eid:
                matches = [
                    sid
                    for sid in known_sessions
                    if m_sid == f"data-commands-{host}-{_canonical_data_only_sid_part(sid)}-{first_eid}"
                ]
                if len(matches) == 1:
                    return matches[0], "data-only"
    return None, "unknown"


def _is_helper_script(script_text: str) -> bool:
    if not script_text:
        return False
    parts = Path(script_text).parts
    return len(parts) >= 2 and parts[-2:] == (".mycelium", "helper.py")


def _script_matches_suffix(script_text: str, suffix: str) -> bool:
    if not script_text:
        return False
    s_parts = Path(script_text).parts
    t_parts = Path(suffix).parts
    return bool(t_parts) and len(s_parts) >= len(t_parts) and s_parts[-len(t_parts):] == t_parts


def _evaluate_expectations(
    repo: Path,
    driver: _TraceDriver,
    expectations: dict[str, Any],
) -> tuple[list[str], dict[str, Any]]:
    failures: list[str] = []
    metrics: dict[str, Any] = {
        "declared_steps_reminders": driver.declared_steps_reminders,
        "post_action_protocols": driver.post_action_protocols,
        "stop_decisions": {
            sid: [_classify_stop_decision(r) for r in rows]
            for sid, rows in driver.stop_results.items()
        },
    }

    # Unconditionally enforce MYCELIUM_REQUIRE_JSONSCHEMA=1 regardless of manifest count.
    jsonschema_mod: Any = None
    schema_defs: dict[str, Any] | None = None
    try:
        import jsonschema as jsonschema_mod  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            failures.append("jsonschema is required by MYCELIUM_REQUIRE_JSONSCHEMA=1")
    else:
        schema_defs = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))["$defs"]

    # Unconditionally fail if ANY recorded Stop response across ANY session has an invalid decision.
    for sid, rows in driver.stop_results.items():
        for idx, row in enumerate(rows):
            dec = _classify_stop_decision(row)
            if dec.startswith("invalid:"):
                failures.append(f"stop[{sid}][{idx}]: invalid Stop decision ({dec})")

    for spec in expectations.get("stop_decisions", []):
        sid = spec["session_id"]
        idx = int(spec["index"])
        expected_dec = spec["decision"]
        rows = driver.stop_results.get(sid, [])
        if idx >= len(rows):
            failures.append(f"stop_decisions[{sid}][{idx}]: missing Stop event (only {len(rows)} recorded)")
            continue
        actual_row = rows[idx]
        actual_dec = _classify_stop_decision(actual_row)
        if actual_dec != expected_dec:
            failures.append(
                f"stop_decisions[{sid}][{idx}]: expected {expected_dec!r}, got {actual_dec!r}"
            )
            continue
        reason = str(actual_row.get("reason") or "")
        for forbidden in spec.get("forbid_substrings", []):
            if forbidden in reason:
                failures.append(
                    f"stop_decisions[{sid}][{idx}]: forbidden substring {forbidden!r} appeared in Stop reason"
                )
        if spec.get("require_helper_command"):
            cmds = re.findall(r"`([^`]*)`", reason)
            helper_path = repo / ".mycelium" / "helper.py"
            if len(cmds) != 1:
                failures.append(
                    f"stop_decisions[{sid}][{idx}]: expected 1 backticked helper command, found {len(cmds)}"
                )
            else:
                words = shlex.split(cmds[0])
                if (
                    len(words) < 4
                    or words[0] != "python3"
                    or not Path(words[1]).is_file()
                    or not os.path.samefile(words[1], helper_path)
                    or words[2:4] != ["record_living_entry", "learning"]
                ):
                    failures.append(
                        f"stop_decisions[{sid}][{idx}]: unexpected Stop helper command"
                    )

    if "min_declared_steps_reminders" in expectations:
        floor = int(expectations["min_declared_steps_reminders"])
        if driver.declared_steps_reminders < floor:
            failures.append(
                f"declared_steps_reminders={driver.declared_steps_reminders} below min {floor}"
            )

    if "max_declared_steps_reminders" in expectations:
        limit = int(expectations["max_declared_steps_reminders"])
        if driver.declared_steps_reminders > limit:
            failures.append(
                f"declared_steps_reminders={driver.declared_steps_reminders} exceeds max {limit}"
            )

    if "min_post_action_protocols" in expectations:
        floor = int(expectations["min_post_action_protocols"])
        if driver.post_action_protocols < floor:
            failures.append(
                f"post_action_protocols={driver.post_action_protocols} below min {floor}"
            )

    dl_dir = repo / ".living" / "log" / "data-lineage"
    manifest_paths = sorted(dl_dir.glob("*.json")) if dl_dir.is_dir() else []
    metrics["manifest_count"] = len(manifest_paths)

    if "expected_manifest_count" in expectations:
        exp_count = int(expectations["expected_manifest_count"])
        if len(manifest_paths) != exp_count:
            failures.append(
                f"expected_manifest_count={exp_count}, found {len(manifest_paths)}: {[p.name for p in manifest_paths]}"
            )

    manifest_meta: list[tuple[str, dict[str, Any], str | None, str]] = []
    manifest_validator = (
        jsonschema_mod.Draft202012Validator({"$ref": "#/$defs/manifest_v2", "$defs": schema_defs})
        if (jsonschema_mod is not None and schema_defs is not None)
        else None
    )
    log_id_to_host_session: dict[str, str] = getattr(driver, "log_id_to_host_session", {}) or {}
    expected_host: str | None = getattr(driver, "host", None)
    known_sessions: set[str] = (
        set(getattr(driver, "started_sessions", ()) or ())
        | set(driver.stop_results)
        | set(log_id_to_host_session.values())
    )

    for mp in manifest_paths:
        m_doc = json.loads(mp.read_text(encoding="utf-8"))
        resolved_sid, manifest_kind = _resolve_manifest_host_session(
            m_doc, expected_host, log_id_to_host_session, known_sessions
        )
        manifest_meta.append((mp.name, m_doc, resolved_sid, manifest_kind))
        if manifest_validator is not None:
            try:
                manifest_validator.validate(m_doc)
            except Exception as exc:
                failures.append(f"manifest {mp.name} schema validation failed ({_format_schema_error(exc)})")
        if m_doc.get("schema") != "mycelium.data_lineage.manifest.v2":
            failures.append(f"manifest {mp.name} unexpected schema: {m_doc.get('schema')!r}")
        if "skipped" not in m_doc or not isinstance(m_doc["skipped"], list):
            failures.append(f"manifest {mp.name} missing explicit 'skipped' list")
        summary_obj = m_doc.get("summary")
        if not isinstance(summary_obj, dict):
            failures.append(f"manifest {mp.name} missing summary object")
        else:
            obs_missing = summary_obj.get("observations_missing")
            if not isinstance(obs_missing, list) or obs_missing:
                count_desc = len(obs_missing) if isinstance(obs_missing, list) else type(obs_missing).__name__
                failures.append(f"manifest {mp.name} summary.observations_missing invalid or non-empty ({count_desc})")
        if m_doc.get("observations_missing"):
            failures.append(f"manifest {mp.name} has non-empty top-level observations_missing")
        m_sid = str(m_doc.get("session_id") or "")
        if (log_id_to_host_session or known_sessions) and manifest_kind == "unknown":
            failures.append(
                f"manifest {mp.name} session_id {m_sid!r} does not match any replayed session log or canonical data-only ID"
            )

    manifest_docs = [m for _, m, _, _ in manifest_meta]
    skips = [s for m in manifest_docs for s in (m.get("skipped") or [])]
    actions = [a for m in manifest_docs for a in (m.get("actions") or [])]
    data_cmds = [d for m in manifest_docs for d in (m.get("data_commands") or [])]
    observations = [o for m in manifest_docs for o in (m.get("observations") or [])]
    agents_seen = {
        str(agent.get("agent_id") if isinstance(agent, dict) else agent)
        for m in manifest_docs
        for agent in (m.get("agents_seen") or [])
    }
    metrics["skip_count"] = len(skips)
    metrics["skip_reasons"] = sorted({str(s.get("skip_reason") or "") for s in skips})
    metrics["action_count"] = len(actions)
    metrics["observation_count"] = len(observations)
    metrics["agents_seen"] = sorted(agents_seen)

    # Only require committed manifest observations when the manifest actually contains
    # actions or data_commands eligible for the observation join (skip-only manifests
    # legitimately have 0 joined observations).
    if (actions or data_cmds) and driver.had_observed_call and not observations:
        failures.append("expected non-empty joined observations in flushed manifest(s), got 0")

    if expectations.get("require_observations_non_unavailable"):
        for m_name, m_doc, expected_host_sid, _m_kind in manifest_meta:
            m_obs = m_doc.get("observations") or []
            obs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            for o in m_obs:
                oid = str(o.get("observation_id") or "")
                osid = str(o.get("host_session_id") or "")
                if not oid:
                    failures.append(f"manifest {m_name} contains observation without observation_id")
                    continue
                if expected_host and o.get("host") != expected_host:
                    failures.append(
                        f"manifest {m_name} observation {oid!r} host={o.get('host')!r} != expected {expected_host!r}"
                    )
                if expected_host_sid and osid != expected_host_sid:
                    failures.append(
                        f"manifest {m_name} observation {oid!r} host_session_id={osid!r} != expected {expected_host_sid!r}"
                    )
                key = (osid, oid)
                if key in obs_by_key:
                    failures.append(f"manifest {m_name} duplicate observation key {key!r}")
                else:
                    obs_by_key[key] = o

            for rec_kind, records in (
                ("action", m_doc.get("actions") or []),
                ("data_command", m_doc.get("data_commands") or []),
            ):
                for rec_idx, rec in enumerate(records):
                    oid = rec.get("observation_id")
                    rec_label = (
                        f"action[{rec_idx}] ({rec.get('script')!r})"
                        if rec_kind == "action"
                        else f"data_command[{rec_idx}]"
                    )
                    if expected_host and rec.get("host") != expected_host:
                        failures.append(
                            f"manifest {m_name} {rec_label} host={rec.get('host')!r} != expected {expected_host!r}"
                        )
                    rec_host_sid = rec.get("host_session_id")
                    rec_obs_sid = rec.get("observation_session")
                    if expected_host_sid:
                        if rec_host_sid != expected_host_sid:
                            failures.append(
                                f"manifest {m_name} {rec_label} host_session_id={rec_host_sid!r} != expected {expected_host_sid!r}"
                            )
                        if rec_obs_sid is not None and rec_obs_sid != expected_host_sid:
                            failures.append(
                                f"manifest {m_name} {rec_label} observation_session={rec_obs_sid!r} != expected {expected_host_sid!r}"
                            )
                    elif rec_host_sid and rec_obs_sid and rec_host_sid != rec_obs_sid:
                        failures.append(
                            f"manifest {m_name} {rec_label} host_session_id={rec_host_sid!r} != observation_session={rec_obs_sid!r}"
                        )
                    if not isinstance(oid, str) or not oid:
                        failures.append(f"manifest {m_name} {rec_label} missing observation_id")
                        continue
                    effective_sid = expected_host_sid or str(rec_host_sid or rec_obs_sid or "")
                    obs = obs_by_key.get((effective_sid, oid))
                    ev_obs_status = rec.get("observation_status")
                    if ev_obs_status == "unavailable":
                        failures.append(
                            f"manifest {m_name} {rec_label} has event-level observation_status='unavailable'"
                        )
                    if obs is None:
                        failures.append(
                            f"manifest {m_name} {rec_label} missing linked observation for session {effective_sid!r} ({oid!r})"
                        )
                    elif obs.get("status") == "unavailable":
                        failures.append(
                            f"manifest {m_name} {rec_label} has unavailable observation (reason={obs.get('reason')!r})"
                        )
                    elif ev_obs_status is not None and ev_obs_status != obs.get("status"):
                        failures.append(
                            f"manifest {m_name} {rec_label} observation_status={ev_obs_status!r} != "
                            f"observation.status={obs.get('status')!r}"
                        )

    if "max_skips" in expectations and len(skips) > int(expectations["max_skips"]):
        failures.append(f"skip_count={len(skips)} exceeds max_skips={expectations['max_skips']}")

    for req_reason in expectations.get("required_skip_reasons", []):
        if not any(s.get("skip_reason") == req_reason for s in skips):
            failures.append(f"expected skip_reason {req_reason!r} not found in {metrics['skip_reasons']}")

    for req_detail in expectations.get("required_skip_details", []):
        if not any(req_detail in str(s.get("detail") or "") for s in skips):
            failures.append(f"expected skip detail {req_detail!r} not found")

    for req_script in expectations.get("required_scripts", []):
        if not any(_script_matches_suffix(str(a.get("script") or ""), req_script) for a in actions):
            failures.append(
                f"required script {req_script!r} not found in actions"
            )

    for suffix, expected_exit in (expectations.get("required_action_exits") or {}).items():
        matching = [a for a in actions if _script_matches_suffix(str(a.get("script") or ""), suffix)]
        if not matching or not any(a.get("bash_exit") == expected_exit for a in matching):
            failures.append(
                f"required action {suffix!r} with bash_exit={expected_exit} not found "
                f"(found exits={[a.get('bash_exit') for a in matching]})"
            )

    for req_ov in expectations.get("required_overlap_scripts", []):
        if not any(
            _script_matches_suffix(str(a.get("script") or ""), req_ov)
            and a.get("observation_status") == "overlap"
            for a in actions
        ):
            failures.append(
                f"required overlap script {req_ov!r} not found with observation_status='overlap'"
            )

    for req_agent in expectations.get("required_agents_seen", []):
        if req_agent not in agents_seen:
            failures.append(f"required agent_id {req_agent!r} not found in agents_seen={sorted(agents_seen)}")

    if expectations.get("forbid_helper_skips"):
        helper_skips = [
            s
            for s in skips
            if (s.get("observation_id") in driver.helper_observation_ids)
            or (".mycelium/helper.py" in str(s.get("bash_cmd") or ""))
        ]
        run_root = repo / ".mycelium" / "run"
        if run_root.is_dir():
            for archive in run_root.rglob("mycelium-data-events.tmp.archive"):
                for raw in archive.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not raw.strip():
                        continue
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    if rec.get("kind") == "skip" and ".mycelium/helper.py" in str(rec.get("bash_cmd") or ""):
                        helper_skips.append(rec)
        if helper_skips:
            failures.append(f"unexpected skips on .mycelium/helper.py commands (count={len(helper_skips)})")

    if expectations.get("forbid_helper_actions"):
        helper_actions = [a for a in actions if _is_helper_script(str(a.get("script") or ""))]
        if helper_actions:
            failures.append(f"unexpected .mycelium/helper.py entries in actions (count={len(helper_actions)})")

    if expectations.get("forbid_redacted_summary_paths"):
        for m_doc in manifest_docs:
            summary = m_doc.get("summary") or {}
            for bucket in ("unique_inputs", "unique_outputs"):
                bad = [
                    item
                    for item in (summary.get(bucket) or [])
                    if item.get("path") in ("<v>", "<redacted>")
                ]
                if bad:
                    failures.append(f"redacted placeholder leaked into summary.{bucket}")

    if expectations.get("require_redacted_action_io_exercised"):
        has_redacted = any(
            rec.get("path") in ("<v>", "<redacted>")
            for act in actions
            for key in ("inputs", "outputs")
            for rec in (act.get(key) or [])
        )
        if not has_redacted:
            failures.append(
                "require_redacted_action_io_exercised: no action had a redacted `<v>` input/output"
            )

    if expectations.get("require_declared_steps_matches_run") or expectations.get("required_declared_stages"):
        decl_dir = repo / ".living" / "log" / "declared-steps" / "dvc"
        decl_files = sorted(decl_dir.glob("*.json")) if decl_dir.is_dir() else []
        if not decl_files:
            failures.append(f"declared-steps check: no JSON files in {decl_dir}")
        else:
            decl_validator = (
                jsonschema_mod.Draft202012Validator({"$ref": "#/$defs/declared_steps", "$defs": schema_defs})
                if (jsonschema_mod is not None and schema_defs is not None)
                else None
            )
            all_steps: list[dict[str, Any]] = []
            steps_by_name: dict[str, dict[str, Any]] = {}
            for df in decl_files:
                d_doc = json.loads(df.read_text(encoding="utf-8"))
                if decl_validator is not None:
                    try:
                        decl_validator.validate(d_doc)
                    except Exception as exc:
                        failures.append(f"declared_steps {df.name} schema validation failed ({_format_schema_error(exc)})")
                for st in d_doc.get("steps") or []:
                    all_steps.append(st)
                    st_name = str(st.get("step") or "")
                    if st_name in steps_by_name:
                        failures.append(f"duplicate declared stage {st_name!r} in {df.name}")
                    else:
                        steps_by_name[st_name] = st
                    raw_outs = st.get("outputs") or []
                    out_paths = [str(o.get("path") or "") for o in raw_outs]
                    if len(out_paths) != len(set(out_paths)):
                        failures.append(f"declared stage {st_name!r} contains duplicate output paths")
                    raw_ins = st.get("inputs") or []
                    in_paths = [str(i.get("path") or "") for i in raw_ins]
                    if len(in_paths) != len(set(in_paths)):
                        failures.append(f"declared stage {st_name!r} contains duplicate input paths")

            if expectations.get("require_declared_steps_matches_run"):
                out_statuses = [o.get("hash_status") for s in all_steps for o in (s.get("outputs") or [])]
                param_statuses = [
                    i.get("hash_status")
                    for s in all_steps
                    for i in (s.get("inputs") or [])
                    if str(i.get("path") or "").endswith("params.yaml")
                ]
                if not all_steps or not out_statuses or not all(st == "matches-run" for st in out_statuses):
                    failures.append(f"declared steps outputs not all matches-run: {out_statuses}")
                if not param_statuses or not all(st == "params-match" for st in param_statuses):
                    failures.append(f"declared steps params not all params-match: {param_statuses}")

            req_stages = expectations.get("required_declared_stages") or {}
            if req_stages:
                extra_stages = sorted(set(steps_by_name) - set(req_stages))
                if extra_stages:
                    failures.append(f"unexpected extra declared stage(s): {extra_stages}")
            for s_name, s_spec in req_stages.items():
                st = steps_by_name.get(s_name)
                if st is None:
                    failures.append(f"declared stage {s_name!r} missing from exported declared-steps")
                    continue
                raw_outs = st.get("outputs") or []
                out_map = {str(o.get("path")): o.get("hash_status") for o in raw_outs}
                if "outputs" in s_spec:
                    expected_outs = set(s_spec["outputs"])
                    extra_outs = sorted(set(out_map) - expected_outs)
                    if extra_outs:
                        failures.append(f"declared stage {s_name!r} has unexpected extra output(s): {extra_outs}")
                    for req_out in s_spec["outputs"]:
                        if out_map.get(req_out) != "matches-run":
                            failures.append(
                                f"declared stage {s_name!r} output {req_out!r} status={out_map.get(req_out)!r} != 'matches-run'"
                            )
                in_map = {str(i.get("path")): i.get("hash_status") for i in (st.get("inputs") or [])}
                for req_param in s_spec.get("params", []):
                    if in_map.get(req_param) != "params-match":
                        failures.append(
                            f"declared stage {s_name!r} param {req_param!r} status={in_map.get(req_param)!r} != 'params-match'"
                        )

    if expectations.get("require_io_notes_empty"):
        notes_dir = repo / ".mycelium" / "io" / "notes"
        if notes_dir.exists():
            leftovers = [str(p.relative_to(repo)) for p in notes_dir.rglob("*") if p.is_file() or p.is_symlink()]
            metrics["io_notes_leftovers"] = leftovers
            if leftovers:
                failures.append(f"lingering io/notes/ files: {leftovers}")

    if expectations.get("require_io_open_empty"):
        open_dir = repo / ".mycelium" / "io" / "open"
        if open_dir.exists():
            leftovers = [str(p.relative_to(repo)) for p in open_dir.rglob("*") if p.is_file() or p.is_symlink()]
            metrics["io_open_leftovers"] = leftovers
            if leftovers:
                failures.append(f"lingering io/open/ markers: {leftovers}")

    journal = repo / ".mycelium" / "io" / "calls.ndjson"
    journal_recs: list[dict[str, Any]] = []
    if journal.is_file():
        for raw in journal.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                journal_recs.append(json.loads(raw))
        metrics["journal_records"] = len(journal_recs)

    if expectations.get("require_zero_inline_note_hashes"):
        if driver.had_observed_call and not journal_recs:
            failures.append("require_zero_inline_note_hashes: observer journal calls.ndjson missing or empty")
        for idx, rec in enumerate(journal_recs, 1):
            if "note_hashes" in rec:
                failures.append(f"inline note_hashes found in calls.ndjson line {idx}")
                break

    if expectations.get("require_yielded_expired_reasons"):
        req_reasons = set(expectations["require_yielded_expired_reasons"])
        if not driver.yielded_call_ids:
            failures.append("require_yielded_expired_reasons set, but no yielded calls were recorded")
        else:
            expire_by_call: dict[str, list[str]] = {}
            yielded_set = set(driver.yielded_call_ids)
            for r in journal_recs:
                if r.get("ev") == "expire" and r.get("call") in yielded_set:
                    expire_by_call.setdefault(str(r["call"]), []).append(str(r.get("reason") or ""))
            seen_reasons: list[str] = []
            for cid in driver.yielded_call_ids:
                reasons = expire_by_call.get(cid, [])
                if len(reasons) != 1:
                    failures.append(
                        f"yielded call {cid!r} expected exactly 1 expire record, found {len(reasons)}"
                    )
                else:
                    seen_reasons.append(reasons[0])
                    if reasons[0] not in req_reasons:
                        failures.append(
                            f"yielded call {cid!r} expired with unexpected reason {reasons[0]!r} "
                            f"(expected one of {sorted(req_reasons)})"
                        )
            metrics["yielded_expire_reasons"] = seen_reasons
            for req_exp in expectations["require_yielded_expired_reasons"]:
                if req_exp not in seen_reasons:
                    failures.append(
                        f"expected yielded expire reason {req_exp!r} not found in {seen_reasons}"
                    )

    if expectations.get("require_completed_registry"):
        reg = repo / ".living" / "log" / "LOG_REGISTRY.md"
        if not reg.is_file():
            failures.append("LOG_REGISTRY.md is missing")
        else:
            reg_text = reg.read_text(encoding="utf-8")
            if "| active |" in reg_text:
                failures.append("LOG_REGISTRY.md still contains an unfinalized '| active |' row")
            completed_row_sids: list[str] = []
            for line in reg_text.splitlines():
                if "| complete |" not in line:
                    continue
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) >= 2 and cells[1]:
                    completed_row_sids.append(cells[1])

            # Compute exact expected finalized session-log IDs (excluding idle and data-only
            # turns whose ephemeral session log was dropped at Stop).
            expected_finalized: list[str] = []
            seen_expected: set[str] = set()
            for _m_name, m_doc, _host_sid, m_kind in manifest_meta:
                if m_kind == "session-log":
                    msid = str(m_doc.get("session_id") or "")
                    if msid and msid not in seen_expected:
                        seen_expected.add(msid)
                        expected_finalized.append(msid)
            session_log_paths: dict[str, list[tuple[str, Path]]] = getattr(driver, "session_log_paths", {}) or {}
            for sid, entries in session_log_paths.items():
                accepted = any(_classify_stop_decision(r) == "accept" for r in driver.stop_results.get(sid, []))
                if not accepted:
                    continue
                for log_sid, log_path in entries:
                    if log_path.is_file() and log_sid not in seen_expected:
                        seen_expected.add(log_sid)
                        expected_finalized.append(log_sid)
            if not expected_finalized and not session_log_paths:
                for log_sid in (getattr(driver, "session_log_ids", {}) or {}).values():
                    if log_sid not in seen_expected:
                        seen_expected.add(log_sid)
                        expected_finalized.append(log_sid)

            if not expected_finalized:
                failures.append("require_completed_registry: no finalized session logs found")
            elif len(completed_row_sids) != len(set(completed_row_sids)):
                failures.append(f"LOG_REGISTRY.md contains duplicate completed session rows: {completed_row_sids}")
            elif set(completed_row_sids) != set(expected_finalized):
                failures.append(
                    f"LOG_REGISTRY.md completed sessions {sorted(completed_row_sids)} != "
                    f"expected finalized sessions {sorted(expected_finalized)}"
                )

    if "require_handoff_marker" in expectations:
        shared_handoff = repo / ".mycelium" / "last-session.md"
        marker = expectations["require_handoff_marker"]
        if not shared_handoff.is_file() or marker not in shared_handoff.read_text(encoding="utf-8"):
            failures.append(f"shared handoff missing authored marker {marker!r}")

    return failures, metrics


def replay_trace_dict(
    doc: dict[str, Any],
    *,
    work_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> ReplayResult:
    """Validate and replay an in-memory trace dict through real Mycelium hooks."""
    validate_trace(doc)
    root_plugin = (plugin_root or PLUGIN_ROOT).resolve()
    own_tmp: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        own_tmp = tempfile.TemporaryDirectory(prefix="mycelium-trace-replay-")
        base_dir = Path(own_tmp.name).resolve()
    else:
        raw_work = Path(work_dir).expanduser()
        if raw_work.is_symlink():
            raise ValueError(f"Refusing symlink work_dir: {raw_work}")
        if raw_work.exists() and not raw_work.is_dir():
            raise ValueError(f"Refusing non-directory work_dir: {raw_work}")
        raw_work.mkdir(parents=True, exist_ok=True)
        base_dir = raw_work.resolve()

    try:
        repo = base_dir / "repo"
        shim_bin = base_dir / "shim-bin"
        home_dir = base_dir / "home"
        transcripts_dir = base_dir / "transcripts"
        knowledge_dir = base_dir / "knowledge"
        codex_home = (base_dir / "codex-home") if doc["host"] == "codex" else None

        managed_paths = [repo, shim_bin, home_dir, transcripts_dir, knowledge_dir]
        if codex_home is not None:
            managed_paths.append(codex_home)
        for managed in managed_paths:
            if managed.is_symlink() or managed.exists():
                raise ValueError(f"Refusing to overwrite occupied or symlinked replay path: {managed}")

        shim_bin.mkdir(parents=False, exist_ok=False)
        home_dir.mkdir(parents=False, exist_ok=False)
        transcripts_dir.mkdir(parents=False, exist_ok=False)
        knowledge_dir.mkdir(parents=False, exist_ok=False)
        if codex_home is not None:
            codex_home.mkdir(parents=False, exist_ok=False)

        if doc.get("use_canary_repo"):
            if str(TOOLS_DIR) not in sys.path:
                sys.path.insert(0, str(TOOLS_DIR))
            import canary_repo

            repo = canary_repo.create_canary_repo(repo, plugin_root=root_plugin)
            if doc.get("dvc_enabled", True):
                canary_repo.make_dvc_shim(shim_bin)
            extra_files = doc.get("repo_files") or {}
            if extra_files:
                git_env = _isolated_base_env(home_dir)
                for rel, text in extra_files.items():
                    dst = _assert_no_symlink_between(repo, rel)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(text, encoding="utf-8")
                _ensure_local_ignores_and_stage(repo, git_env)
                _run_git(
                    [
                        "-C",
                        str(repo),
                        "-c",
                        "core.hooksPath=/dev/null",
                        "-c",
                        "commit.gpgsign=false",
                        "commit",
                        "-q",
                        "-m",
                        "add trace files",
                    ],
                    git_env,
                    "commit",
                )
        else:
            _init_minimal_repo(repo, doc.get("repo_files") or {}, root_plugin, home_dir)
            if doc.get("dvc_enabled"):
                if str(TOOLS_DIR) not in sys.path:
                    sys.path.insert(0, str(TOOLS_DIR))
                import canary_repo

                canary_repo.make_dvc_shim(shim_bin)

        driver = _TraceDriver(
            doc["host"],
            repo,
            base_dir,
            shim_bin,
            root_plugin,
            home_dir,
            transcripts_dir,
            knowledge_dir,
            codex_home,
        )
        for idx, ev in enumerate(doc["events"]):
            driver.run_event(ev, event_idx=idx)

        failures, metrics = _evaluate_expectations(repo, driver, doc.get("expectations") or {})
        return ReplayResult(
            name=doc["name"],
            host=doc["host"],
            passed=not failures,
            failures=failures,
            metrics=metrics,
        )
    finally:
        if own_tmp is not None:
            own_tmp.cleanup()


def replay_trace_file(
    trace_path: Path,
    *,
    work_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> ReplayResult:
    """Load, validate, and replay a JSON session trace file."""
    doc = json.loads(trace_path.read_text(encoding="utf-8"))
    return replay_trace_dict(doc, work_dir=work_dir, plugin_root=plugin_root)


def discover_traces(paths: list[Path]) -> list[Path]:
    """Expand directories and files into a sorted list of ``.json`` trace files."""
    out: list[Path] = []
    for item in paths:
        if item.is_dir():
            out.extend(sorted(p for p in item.glob("*.json") if p.is_file()))
        else:
            out.append(item)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay trusted sanitized Mycelium session traces through real hooks."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        default=[TRACES_DIR],
        help=f"Trace JSON files or directories (default: {TRACES_DIR})",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary to stdout")
    args = parser.parse_args(argv)

    trace_files = discover_traces(args.paths)
    if not trace_files:
        print("No trace JSON files found.", file=sys.stderr)
        return 2

    results: list[ReplayResult] = []
    for trace_file in trace_files:
        try:
            res = replay_trace_file(trace_file)
        except TraceValidationError as exc:
            res = ReplayResult(name=trace_file.stem, host="unknown", passed=False, failures=[f"TraceValidationError: {exc}"])
        except subprocess.TimeoutExpired as exc:
            res = ReplayResult(
                name=trace_file.stem,
                host="unknown",
                passed=False,
                failures=[f"TimeoutExpired: subprocess timed out after {exc.timeout}s"],
            )
        except subprocess.CalledProcessError as exc:
            res = ReplayResult(
                name=trace_file.stem,
                host="unknown",
                passed=False,
                failures=[f"CalledProcessError: subprocess exited {exc.returncode}"],
            )
        except RuntimeError as exc:
            res = ReplayResult(name=trace_file.stem, host="unknown", passed=False, failures=[f"RuntimeError: {exc}"])
        except Exception as exc:
            res = ReplayResult(name=trace_file.stem, host="unknown", passed=False, failures=[f"{type(exc).__name__}"])
        results.append(res)

    if args.as_json:
        print(json.dumps([r.to_dict() for r in results], indent=2))
    else:
        for res in results:
            status = "PASS" if res.passed else "FAIL"
            print(f"[{status}] {res.name} ({res.host}): skips={res.metrics.get('skip_count', '?')} actions={res.metrics.get('action_count', '?')}")
            for failure in res.failures:
                print(f"  - {failure}")

    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
