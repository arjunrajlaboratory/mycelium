#!/usr/bin/env python3
"""Sanitized session-trace replay harness for Mycelium lifecycle hooks.

Replays curated, anonymized multi-event session traces (schema
``mycelium.session_trace.v1``) through the real Claude Code and Codex shell
hooks against a disposable repository — capturing real-world failure shapes
(yielded Codex calls without ``PostToolUse``, overlapping same-session calls,
``export PATH=...`` + ``.mycelium/helper.py`` invocations, post-note work
ordering before ``Stop``, user shell-variable wrappers vs helper calls,
redacted ``<v>`` summary filtering, paired DVC declared-step export, and
concurrent subagent isolation) in seconds with zero live LLM calls.

Usage:
    python3 tools/session_trace_replay.py skills/core/scripts/testdata/traces/*.json
    python3 tools/session_trace_replay.py --json skills/core/scripts/testdata/traces/
"""

from __future__ import annotations

import argparse
import copy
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
SUPPORTED_EVENT_TYPES = frozenset(
    {"session_start", "bash", "bash_overlap", "edit", "read", "write_handoff", "stop"}
)
ALLOWED_EXPECTATION_KEYS = frozenset(
    {
        "stop_decisions",
        "expected_manifest_count",
        "max_skips",
        "required_skip_reasons",
        "required_skip_details",
        "required_scripts",
        "required_overlap_scripts",
        "require_declared_steps_matches_run",
        "min_post_action_protocols",
        "forbid_helper_skips",
        "forbid_helper_actions",
        "forbid_redacted_summary_paths",
        "require_redacted_action_io_exercised",
        "require_io_notes_empty",
        "require_io_open_empty",
        "require_zero_inline_note_hashes",
        "max_declared_steps_reminders",
        "require_completed_registry",
    }
)
_SESSION_ID_RX = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_STRIPPED_ENV_VARS = frozenset(
    {
        "MYCELIUM_STATE_DIR",
        "MYCELIUM_SHARED_STATE_DIR",
        "MYCELIUM__INHERITED_SHARED_STATE_DIR",
        "MYCELIUM_GLOBAL_KNOWLEDGE_DIR",
        "MYCELIUM_PLUGIN_ROOT",
        "MYCELIUM_DATA_HELPER",
        "MYCELIUM_DATA_EXTRACTOR",
        "MYCELIUM_IO_OBSERVER",
        "MYCELIUM_STOP_NO_CONTINUATION",
        "CODEX_HOME",
    }
)

_DEFAULT_HANDOFF = (
    "## What was worked on\n"
    "- Replayed sanitized session trace through Mycelium hooks.\n\n"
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


def _prep_shim_path(shim_bin: Path, base_path: str) -> str:
    """Always install a python3 exec shim pinning sys.executable and prepend shim + bash dirs."""
    shim_bin.mkdir(parents=True, exist_ok=True)
    py_shim = shim_bin / "python3"
    py_shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n", encoding="utf-8")
    py_shim.chmod(0o755)
    parts = [str(shim_bin)]
    bash = _bash_bin()
    if os.path.isabs(bash):
        parts.append(str(Path(bash).parent))
    if base_path:
        parts.append(base_path)
    return os.pathsep.join(parts)


def _validate_session_id(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or raw in (".", "..") or not _SESSION_ID_RX.fullmatch(raw):
        raise TraceValidationError(
            f"{field_name}: invalid session_id {raw!r} (must match ^[A-Za-z0-9._-]{{1,128}}$)"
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


def validate_trace(doc: Any) -> dict[str, Any]:
    """Validate a parsed trace document against ``mycelium.session_trace.v1``."""
    if not isinstance(doc, dict):
        raise TraceValidationError("Trace document must be a JSON object")
    if doc.get("schema_version") != SCHEMA_VERSION:
        raise TraceValidationError(
            f"Unsupported schema_version: {doc.get('schema_version')!r} (expected {SCHEMA_VERSION!r})"
        )
    name = doc.get("name")
    if not isinstance(name, str) or not name.strip():
        raise TraceValidationError("Trace 'name' must be a non-empty string")
    host = doc.get("host")
    if host not in SUPPORTED_HOSTS:
        raise TraceValidationError(f"Unsupported host: {host!r} (expected one of {sorted(SUPPORTED_HOSTS)})")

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
        _validate_session_id(ev.get("session_id"), f"events[{idx}].session_id")
        if etype == "bash":
            if not isinstance(ev.get("command"), str) or not ev["command"].strip():
                raise TraceValidationError(f"events[{idx}].command must be a non-empty string")
            if "env" in ev:
                if not isinstance(ev["env"], dict) or not all(
                    isinstance(k, str) and isinstance(v, str) for k, v in ev["env"].items()
                ):
                    raise TraceValidationError(f"events[{idx}].env must map strings to strings")
        if etype == "bash_overlap":
            for k in ("command_a", "command_b"):
                if not isinstance(ev.get(k), str) or not ev[k].strip():
                    raise TraceValidationError(f"events[{idx}].{k} must be a non-empty string")
        if etype in ("edit", "read"):
            _validate_rel_path(ev.get("path"), f"events[{idx}].path")
            if etype == "edit":
                if not ("content" in ev or "append" in ev):
                    raise TraceValidationError(f"events[{idx}] edit requires 'content' or 'append'")
                for k in ("content", "append"):
                    if k in ev and not isinstance(ev[k], str):
                        raise TraceValidationError(f"events[{idx}].{k} must be a string")
        if etype == "write_handoff" and "content" in ev and not isinstance(ev["content"], str):
            raise TraceValidationError(f"events[{idx}].content must be a string")

    expectations = doc.get("expectations", {})
    if not isinstance(expectations, dict):
        raise TraceValidationError("'expectations' must be an object")
    unknown = set(expectations) - ALLOWED_EXPECTATION_KEYS
    if unknown:
        raise TraceValidationError(f"Unknown expectation key(s): {sorted(unknown)}")
    for idx, spec in enumerate(expectations.get("stop_decisions", [])):
        if not isinstance(spec, dict):
            raise TraceValidationError(f"expectations.stop_decisions[{idx}] must be an object")
        _validate_session_id(spec.get("session_id"), f"expectations.stop_decisions[{idx}].session_id")
        s_idx = spec.get("index")
        if not isinstance(s_idx, int) or isinstance(s_idx, bool) or s_idx < 0:
            raise TraceValidationError(f"expectations.stop_decisions[{idx}].index must be a non-negative int")
        if spec.get("decision") not in ("accept", "block"):
            raise TraceValidationError(
                f"expectations.stop_decisions[{idx}].decision must be 'accept' or 'block'"
            )
    return doc


def _init_minimal_repo(repo_dir: Path, repo_files: dict[str, str], plugin_root: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for args in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", "Trace Replay"],
        ["git", "config", "user.email", "replay@example.org"],
        ["git", "config", "commit.gpgsign", "false"],
    ):
        subprocess.run(args, cwd=str(repo_dir), check=True, capture_output=True, text=True)

    init_proc = subprocess.run(
        [sys.executable, str(plugin_root / "skills" / "core" / "scripts" / "init_repo.py"), "--target-dir", str(repo_dir)],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    if init_proc.returncode != 0:
        raise RuntimeError(f"init_repo.py failed: {init_proc.stdout}\n{init_proc.stderr}")

    (repo_dir / ".mycelium" / "plugin-root").write_text(f"{plugin_root}\n", encoding="utf-8")

    for rel, text in repo_files.items():
        dst = repo_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")

    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "init trace replay repo"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )


class _TraceDriver:
    """Runs trace events through real Mycelium hooks using captured host envelopes."""

    def __init__(
        self, host: str, repo: Path, work_dir: Path, shim_bin: Path, plugin_root: Path
    ) -> None:
        self.host = host
        self.repo = repo.resolve()
        self.work_dir = work_dir.resolve()
        self.hooks_dir = plugin_root.resolve() / "skills" / "core" / "hooks"
        self.bash = _bash_bin()
        self._seq = 0
        self._turn_seq: dict[str, int] = {}
        self.declared_steps_reminders = 0
        self.post_action_protocols = 0
        self.had_observed_call = False
        self.helper_observation_ids: set[str] = set()
        self.stop_results: dict[str, list[dict[str, Any]]] = {}
        self.vars: dict[str, str] = {}
        self._transcripts: dict[str, Path] = {}

        if host == "codex":
            self._codex_home: Path | None = (self.work_dir / "codex-home").resolve()
            (self._codex_home / "sessions" / "2026" / "12" / "20").mkdir(parents=True, exist_ok=True)
        else:
            self._codex_home = None

        self.claude_tpl = json.loads(
            (TESTDATA_DIR / "claude-2.1.325-tool-hooks.json").read_text(encoding="utf-8")
        )
        self.codex_tpl = json.loads(
            (TESTDATA_DIR / "codex-0.171-posttooluse-bash.json").read_text(encoding="utf-8")
        )

        self.env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_VARS}
        self.env.update(
            {
                "PATH": _prep_shim_path(shim_bin, os.environ.get("PATH", "")),
                "MYCELIUM_HOOK_HOST": host,
                "MYCELIUM_KNOWLEDGE_DIR": str(self.work_dir / "knowledge"),
                "MYCELIUM_KNOWLEDGE_AUDIT_WAIT": "1",
            }
        )
        if self._codex_home is not None:
            self.env["CODEX_HOME"] = str(self._codex_home)

    def _transcript_for(self, sid: str) -> Path:
        path = self._transcripts.get(sid)
        if path is None:
            if self._codex_home is not None:
                path = self._codex_home / "sessions" / "2026" / "12" / "20" / f"rollout-{sid}.jsonl"
            else:
                path = self.work_dir / f"{self.host}-{sid}-transcript.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
            self._transcripts[sid] = path
        return path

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

    def _append_codex_item_completed(
        self, sid: str, cmd: str, call_id: str, exit_code: int, turn_id: str
    ) -> None:
        item = copy.deepcopy(self.codex_tpl["transcript_item_completed"])
        item["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        item["payload"]["thread_id"] = sid
        item["payload"]["turn_id"] = turn_id
        item["payload"]["item"]["id"] = call_id
        item["payload"]["item"]["command"] = ["/bin/zsh", "-lc", cmd]
        item["payload"]["item"]["cwd"] = f"file://{self.repo}"
        item["payload"]["item"]["parsed_cmd"] = [{"type": "unknown", "cmd": cmd}]
        item["payload"]["item"]["status"] = "completed" if exit_code == 0 else "failed"
        item["payload"]["item"]["exit_code"] = exit_code
        with self._transcript_for(sid).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(item) + "\n")

    def _bash_pre_payload(self, sid: str, cmd: str, call_id: str, turn_id: str) -> dict[str, Any]:
        transcript = self._transcript_for(sid)
        if self.host == "claude":
            p = copy.deepcopy(self.claude_tpl["bash_pre"])
            p["session_id"] = sid
            p["cwd"] = str(self.repo)
            p["transcript_path"] = str(transcript)
            p["tool_use_id"] = call_id
            p["tool_input"] = {"command": cmd, "description": "Trace replay command"}
            return p
        return {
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

    def _bash_post_payload(
        self, sid: str, cmd: str, call_id: str, turn_id: str, exit_code: int, stdout: str, stderr: str
    ) -> dict[str, Any]:
        transcript = self._transcript_for(sid)
        if self.host == "claude":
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
            return p
        self._append_codex_item_completed(sid, cmd, call_id, exit_code, turn_id)
        return {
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

    def _finish_bash_post(
        self, sid: str, cmd: str, call_id: str, turn_id: str, proc: subprocess.CompletedProcess[str]
    ) -> None:
        post_payload = self._bash_post_payload(
            sid, cmd, call_id, turn_id, proc.returncode, proc.stdout, proc.stderr
        )
        pa = self._run_hook("mycelium-post-action.sh", post_payload)
        if pa.returncode != 0:
            raise RuntimeError(f"mycelium-post-action.sh failed: {pa.stderr}")
        if pa.stdout.strip():
            ctx = json.loads(pa.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
            if "MYCELIUM POST-ACTION PROTOCOL:" in ctx:
                self.post_action_protocols += 1
            if "DECLARED STEPS:" in ctx:
                self.declared_steps_reminders += 1
        dt = self._run_hook("mycelium-data-tracker.sh", post_payload)
        if dt.returncode != 0:
            raise RuntimeError(f"mycelium-data-tracker.sh failed: {dt.stderr}")

    def run_event(self, ev: dict[str, Any]) -> None:
        etype = ev["type"]
        sid = ev["session_id"]

        if etype == "session_start":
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
                raise RuntimeError(f"mycelium-health.sh failed: {res.stderr}")
            return

        if etype == "bash":
            cmd = self._expand(ev["command"])
            call_id = self._next_id("bash")
            turn_id = self._turn_id(sid)
            self.had_observed_call = True
            if ".mycelium/helper.py" in cmd:
                self.helper_observation_ids.add(f"{self.host}:{call_id}")
            pre = self._run_hook("mycelium-io-observer.sh", self._bash_pre_payload(sid, cmd, call_id, turn_id))
            if pre.returncode != 0:
                raise RuntimeError(f"mycelium-io-observer.sh (Pre) failed: {pre.stderr}")
            cmd_env = dict(self.env)
            if ev.get("env"):
                cmd_env.update(ev["env"])
            proc = subprocess.run(
                [self.bash, "-c", cmd],
                cwd=str(self.repo),
                env=cmd_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            expect_exit = ev.get("expect_exit", 0)
            if expect_exit is not None and proc.returncode != expect_exit:
                raise RuntimeError(
                    f"Command exited {proc.returncode} (expected {expect_exit}): {cmd}\n"
                    f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
                )
            if ev.get("skip_post_tool_use"):
                if self.host == "codex" and ev.get("codex_item_completed", True):
                    self._append_codex_item_completed(sid, cmd, call_id, proc.returncode, turn_id)
                return
            self._finish_bash_post(sid, cmd, call_id, turn_id, proc)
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
                    raise RuntimeError(f"mycelium-io-observer.sh (Pre overlap) failed: {pre.stderr}")
            proc_a = subprocess.run(
                [self.bash, "-c", cmd_a], cwd=str(self.repo), env=self.env, capture_output=True, text=True, timeout=60
            )
            proc_b = subprocess.run(
                [self.bash, "-c", cmd_b], cwd=str(self.repo), env=self.env, capture_output=True, text=True, timeout=60
            )
            if proc_a.returncode != 0:
                raise RuntimeError(f"Overlap command_a failed ({proc_a.returncode}): {proc_a.stderr}")
            if proc_b.returncode != 0:
                raise RuntimeError(f"Overlap command_b failed ({proc_b.returncode}): {proc_b.stderr}")
            self._finish_bash_post(sid, cmd_a, id_a, turn_id, proc_a)
            self._finish_bash_post(sid, cmd_b, id_b, turn_id, proc_b)
            return

        if etype == "edit":
            rel = ev["path"]
            target = self.repo / rel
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
            pre_payload = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PreToolUse",
                "tool_name": tool_name,
                "tool_input": tool_input,
                "tool_use_id": call_id,
                "transcript_path": str(self._transcript_for(sid)),
            }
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
            payload = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": str(self.repo / rel)},
                "tool_response": {},
            }
            if self._run_hook("mycelium-read-tracker.sh", payload).returncode != 0:
                raise RuntimeError("mycelium-read-tracker.sh failed")
            return

        if etype == "write_handoff":
            _validate_session_id(sid, "write_handoff.session_id")
            host_run_root = self.repo / ".mycelium" / "run" / self.host
            host_run_root.mkdir(parents=True, exist_ok=True)
            run_dir = host_run_root / sid
            run_dir.mkdir(parents=True, exist_ok=True)
            if not os.path.samefile(run_dir.parent, host_run_root):
                raise TraceValidationError(f"Unsafe write_handoff run_dir for session_id={sid!r}")
            (run_dir / "last-session.md").write_text(ev.get("content", _DEFAULT_HANDOFF), encoding="utf-8")
            return

        if etype == "stop":
            payload = {
                "session_id": sid,
                "cwd": str(self.repo),
                "hook_event_name": "Stop",
                "stop_hook_active": bool(ev.get("retry", False)),
                "transcript_path": str(self._transcript_for(sid)),
            }
            res = self._run_hook("mycelium-stop-check.sh", payload)
            if res.returncode != 0:
                raise RuntimeError(f"mycelium-stop-check.sh failed: {res.stderr}")
            parsed = json.loads(res.stdout) if res.stdout.strip() else {}
            self.stop_results.setdefault(sid, []).append(parsed)
            self._turn_seq[sid] = self._turn_seq.get(sid, 1) + 1
            var_name = ev.get("record_stop_command_as")
            if var_name and parsed.get("reason"):
                cmds = re.findall(r"`([^`]*)`", parsed["reason"])
                if cmds:
                    self.vars[var_name] = cmds[0]
                    self.vars[f"{var_name}_prefix"] = cmds[0].replace(" --help", "")
            return

        raise TraceValidationError(f"Unhandled event type: {etype!r}")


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
            sid: [r.get("decision", "accept") for r in rows]
            for sid, rows in driver.stop_results.items()
        },
    }

    # Unconditionally enforce MYCELIUM_REQUIRE_JSONSCHEMA=1 regardless of manifest count.
    jsonschema_mod: Any = None
    try:
        import jsonschema as jsonschema_mod  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            failures.append("jsonschema is required by MYCELIUM_REQUIRE_JSONSCHEMA=1")

    for spec in expectations.get("stop_decisions", []):
        sid = spec["session_id"]
        idx = int(spec["index"])
        expected_dec = spec["decision"]
        rows = driver.stop_results.get(sid, [])
        if idx >= len(rows):
            failures.append(f"stop_decisions[{sid}][{idx}]: missing Stop event (only {len(rows)} recorded)")
            continue
        actual_row = rows[idx]
        actual_dec = "block" if actual_row.get("decision") == "block" else "accept"
        if actual_dec != expected_dec:
            failures.append(
                f"stop_decisions[{sid}][{idx}]: expected {expected_dec!r}, got {actual_dec!r} ({actual_row})"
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
                        f"stop_decisions[{sid}][{idx}]: unexpected Stop helper command: {cmds[0]!r}"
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

    manifests: list[dict[str, Any]] = []
    schema_validator = None
    if jsonschema_mod is not None:
        schema = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))
        schema_validator = jsonschema_mod.Draft202012Validator(
            {"$ref": "#/$defs/manifest_v2", "$defs": schema["$defs"]}
        )
    for mp in manifest_paths:
        m_doc = json.loads(mp.read_text(encoding="utf-8"))
        manifests.append(m_doc)
        if schema_validator is not None:
            try:
                schema_validator.validate(m_doc)
            except Exception as exc:
                failures.append(f"manifest {mp.name} schema validation failed: {exc}")
        if m_doc.get("schema") != "mycelium.data_lineage.manifest.v2":
            failures.append(f"manifest {mp.name} unexpected schema: {m_doc.get('schema')!r}")

    skips = [s for m in manifests for s in (m.get("skipped") or [])]
    actions = [a for m in manifests for a in (m.get("actions") or [])]
    observations = [o for m in manifests for o in (m.get("observations") or [])]
    metrics["skip_count"] = len(skips)
    metrics["skip_reasons"] = sorted({str(s.get("skip_reason") or "") for s in skips})
    metrics["action_count"] = len(actions)
    metrics["observation_count"] = len(observations)

    if expectations.get("expected_manifest_count", 0) > 0 and driver.had_observed_call and not observations:
        failures.append("expected non-empty observations in flushed manifest(s), got 0")

    if "max_skips" in expectations and len(skips) > int(expectations["max_skips"]):
        failures.append(f"skip_count={len(skips)} exceeds max_skips={expectations['max_skips']}: {skips}")

    for req_reason in expectations.get("required_skip_reasons", []):
        if not any(s.get("skip_reason") == req_reason for s in skips):
            failures.append(f"expected skip_reason {req_reason!r} not found in skipped={skips}")

    for req_detail in expectations.get("required_skip_details", []):
        if not any(req_detail in str(s.get("detail") or "") for s in skips):
            failures.append(f"expected skip detail {req_detail!r} not found in skipped={skips}")

    for req_script in expectations.get("required_scripts", []):
        if not any(_script_matches_suffix(str(a.get("script") or ""), req_script) for a in actions):
            failures.append(
                f"required script {req_script!r} not found in actions={[a.get('script') for a in actions]}"
            )

    for req_ov in expectations.get("required_overlap_scripts", []):
        if not any(
            _script_matches_suffix(str(a.get("script") or ""), req_ov)
            and a.get("observation_status") == "overlap"
            for a in actions
        ):
            failures.append(
                f"required overlap script {req_ov!r} not found with observation_status='overlap' "
                f"in actions={[(a.get('script'), a.get('observation_status')) for a in actions]}"
            )

    if expectations.get("forbid_helper_skips"):
        # Note: committed manifest skips redact bash_cmd under allowlist-v1 (replacing
        # .mycelium/helper.py with <v>), so match via tracked helper observation_ids
        # and raw archived skip lines in addition to any unredacted bash_cmd.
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
            failures.append(f"unexpected skips on .mycelium/helper.py commands: {helper_skips}")

    if expectations.get("forbid_helper_actions"):
        helper_actions = [a for a in actions if _is_helper_script(str(a.get("script") or ""))]
        if helper_actions:
            failures.append(f"unexpected .mycelium/helper.py entries in actions: {helper_actions}")

    if expectations.get("forbid_redacted_summary_paths"):
        for m_doc in manifests:
            summary = m_doc.get("summary") or {}
            for bucket in ("unique_inputs", "unique_outputs"):
                bad = [
                    item
                    for item in (summary.get(bucket) or [])
                    if item.get("path") in ("<v>", "<redacted>")
                ]
                if bad:
                    failures.append(f"redacted placeholder leaked into summary.{bucket}: {bad}")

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

    if expectations.get("require_declared_steps_matches_run"):
        decl_dir = repo / ".living" / "log" / "declared-steps" / "dvc"
        decl_files = sorted(decl_dir.glob("*.json")) if decl_dir.is_dir() else []
        if not decl_files:
            failures.append(f"require_declared_steps_matches_run: no JSON files in {decl_dir}")
        else:
            steps = [s for p in decl_files for s in (json.loads(p.read_text(encoding="utf-8")).get("steps") or [])]
            out_statuses = [o.get("hash_status") for s in steps for o in (s.get("outputs") or [])]
            param_statuses = [
                i.get("hash_status")
                for s in steps
                for i in (s.get("inputs") or [])
                if str(i.get("path") or "").endswith("params.yaml")
            ]
            if not steps or not out_statuses or not all(st == "matches-run" for st in out_statuses):
                failures.append(f"declared steps outputs not all matches-run: {out_statuses}")
            if not param_statuses or not all(st == "params-match" for st in param_statuses):
                failures.append(f"declared steps params not all params-match: {param_statuses}")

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

    if expectations.get("require_zero_inline_note_hashes"):
        journal = repo / ".mycelium" / "io" / "calls.ndjson"
        if driver.had_observed_call and not journal.is_file():
            failures.append("require_zero_inline_note_hashes: observer journal calls.ndjson missing")
        elif journal.is_file():
            lines = [raw for raw in journal.read_text(encoding="utf-8").splitlines() if raw.strip()]
            metrics["journal_records"] = len(lines)
            if driver.had_observed_call and not lines:
                failures.append("require_zero_inline_note_hashes: observer journal calls.ndjson is empty")
            for lineno, raw in enumerate(lines, 1):
                rec = json.loads(raw)
                if "note_hashes" in rec:
                    failures.append(f"inline note_hashes found in calls.ndjson line {lineno}")
                    break

    if expectations.get("require_completed_registry"):
        reg = repo / ".living" / "log" / "LOG_REGISTRY.md"
        if not reg.is_file():
            failures.append("LOG_REGISTRY.md is missing")
        else:
            reg_text = reg.read_text(encoding="utf-8")
            if reg_text.count("| complete |") != 1 or "| active |" in reg_text:
                failures.append(f"LOG_REGISTRY.md not finalized exact-once as complete:\n{reg_text}")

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
        work_dir.mkdir(parents=True, exist_ok=True)
        base_dir = work_dir.resolve()

    try:
        repo = base_dir / "repo"
        shim_bin = base_dir / "shim-bin"
        if doc.get("use_canary_repo"):
            if str(TOOLS_DIR) not in sys.path:
                sys.path.insert(0, str(TOOLS_DIR))
            import canary_repo

            repo = canary_repo.create_canary_repo(repo, plugin_root=root_plugin)
            if doc.get("dvc_enabled", True):
                canary_repo.make_dvc_shim(shim_bin)
            extra_files = doc.get("repo_files") or {}
            if extra_files:
                for rel, text in extra_files.items():
                    dst = repo / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(text, encoding="utf-8")
                subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
                subprocess.run(
                    ["git", "commit", "-q", "-m", "add trace files"],
                    cwd=str(repo),
                    check=True,
                    capture_output=True,
                    text=True,
                )
        else:
            _init_minimal_repo(repo, doc.get("repo_files") or {}, root_plugin)
            if doc.get("dvc_enabled"):
                if str(TOOLS_DIR) not in sys.path:
                    sys.path.insert(0, str(TOOLS_DIR))
                import canary_repo

                canary_repo.make_dvc_shim(shim_bin)

        driver = _TraceDriver(doc["host"], repo, base_dir, shim_bin, root_plugin)
        for ev in doc["events"]:
            driver.run_event(ev)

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
    parser = argparse.ArgumentParser(description="Replay sanitized Mycelium session traces through real hooks.")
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
        except Exception as exc:
            res = ReplayResult(name=trace_file.stem, host="unknown", passed=False, failures=[str(exc)])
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
