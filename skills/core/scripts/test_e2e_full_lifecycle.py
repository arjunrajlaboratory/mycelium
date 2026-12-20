"""Deterministic full-stack E2E integration tests across Claude, Codex, and Antigravity App.

Exercises the entire Mycelium + BioLean + io_observer + data-lineage + Stop loop
in one fast offline suite using:
- Real hook scripts (zero mocked hooks)
- Captured host payload envelopes from ``skills/core/scripts/testdata/``
- A real disposable git + 2-stage DVC + BioLean canary repository
  (``tools/canary_repo.py``) with an offline schema-2.0 DVC shim
- ``register_value`` (``numbers.json`` + ``access.json``), ``export_declared_steps``,
  ``check_md_report --check-sources``, ``dataset_source_check --strict``,
  ``claim_ledger`` (``sync-declared-deps``, ``run-checks``, ``verify``,
  ``plan-review``, ``ingest-review --require-sidecar``, ``gate-crystallize``),
  concurrent subagent isolation, simulated yielded calls (missing ``PostToolUse``),
  PR #297 post-note work ordering, ``Stop`` block -> retry -> accept, and
  final flushed lineage/observer invariants.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.platform

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent.parent.parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
TESTDATA_DIR = SCRIPTS_DIR / "testdata"
TOOLS_DIR = PLUGIN_ROOT / "tools"
PROVENANCE_SCHEMA = SCRIPTS_DIR.parent / "references" / "provenance-schema.json"

for _path in (SCRIPTS_DIR, TOOLS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import antigravity_hooks as ag  # noqa: E402
import canary_repo  # noqa: E402
import mycelium_helper as mh  # noqa: E402
import review_report_meta as rrm  # noqa: E402
import session_trace_replay as trace_replay  # noqa: E402
import test_antigravity_app_native as ag_native  # noqa: E402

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


_VALID_HANDOFF = (
    "## What was worked on\n"
    "- Executed the two-stage canary DVC pipeline, exported declared steps, "
    "verified Markdown bindings, dataset citations, access checks, and cleared claim C1.\n\n"
    "## Key decisions made\n"
    "- Kept train/test split disjointness certified via access.json and strict provenance.\n\n"
    "## Blockers & surprises\n"
    "- None.\n\n"
    "## Current state\n"
    "- All DVC outputs, declared-step records, review sidecar, and claim checks are green.\n\n"
    "## Next steps\n"
    "- None.\n"
)


def _bash_bin() -> str:
    """Resolve a Bash >= 4 interpreter when available (macOS Homebrew bash or PATH bash)."""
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


def _write_clean_review_and_sidecar(repo: Path, snapshot: str) -> tuple[Path, Path]:
    """Write a clean Markdown review report + unsealed companion .meta.json sidecar."""
    reviews_dir = repo / ".living" / "outputs" / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    report_path = reviews_dir / "2026-12-20-canary-review.md"
    report_path.write_text(
        "# Review — canary — 2026-12-20\n\n"
        "**Scope**: full\n"
        f"**Claim ledger snapshot:** {snapshot}\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents\n\n"
        "## Findings\n\nNo findings.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 0 | 0 |\n"
        "| **Total** | **0** | **0** | **0** |\n",
        encoding="utf-8",
    )
    sidecar_path = rrm.sidecar_path_for(report_path)
    sidecar_doc = {
        "schema_version": rrm.SCHEMA_VERSION,
        "report_sha256": None,
        "snapshot": snapshot,
        "scope": {
            "kind": "whole_analysis",
            "analysis": "canary",
            "focus_claims": [],
            "cleared_claims": [],
            "focus_paths": [],
        },
        "dispatch": {
            "mode": "subagents",
            "specialists_run": 7,
            "subagents_used": 5,
            "self_skipped": [],
            "skipped_specialists": [],
        },
        "findings": [],
    }
    sidecar_path.write_text(json.dumps(sidecar_doc, indent=2) + "\n", encoding="utf-8")
    return report_path, sidecar_path


def _assert_flushed_invariants(
    repo: Path,
    *,
    expect_zero_skips: bool = True,
) -> dict[str, Any]:
    """Verify all end-of-session lineage, observer, and provenance invariants."""
    dl_dir = repo / ".living" / "log" / "data-lineage"
    manifests = sorted(dl_dir.glob("*.json"))
    assert len(manifests) == 1, f"Expected 1 flushed manifest in {dl_dir}, found {manifests}"
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))

    # Schema validation against provenance-schema.json whenever jsonschema is installed
    # (or strictly enforced in CI via MYCELIUM_REQUIRE_JSONSCHEMA=1).
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            raise
    else:
        schema = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(
            {"$ref": "#/$defs/manifest_v2", "$defs": schema["$defs"]}
        ).validate(manifest)

    assert manifest.get("schema") == "mycelium.data_lineage.manifest.v2", manifest.get("schema")
    if expect_zero_skips:
        assert manifest.get("skipped", []) == [], manifest.get("skipped")

    # Summary unique_inputs / unique_outputs must never leak `<v>` or `<redacted>`.
    summary = manifest.get("summary") or {}
    for bucket in ("unique_inputs", "unique_outputs"):
        for item in summary.get(bucket) or []:
            assert item.get("path") not in ("<v>", "<redacted>"), (bucket, item)

    # No `.mycelium/helper.py` call should ever be logged as an analysis action.
    for action in manifest.get("actions") or []:
        script_path = str(action.get("script") or "")
        assert not script_path.endswith("/.mycelium/helper.py"), action
        assert script_path != ".mycelium/helper.py", action

    # `03_postcheck.py` and DVC repro must be captured in flushed actions.
    scripts_seen = [str(a.get("script") or "") for a in (manifest.get("actions") or [])]
    assert any(s.endswith("03_postcheck.py") for s in scripts_seen), scripts_seen
    assert any(s.endswith("dvc.yaml") for s in scripts_seen), scripts_seen
    assert manifest.get("observations"), "Expected non-empty observer observations in flushed manifest"

    # Observer note sidecars must be 100% purged (0 live, 0 .done files; empty host subdirs allowed).
    notes_dir = repo / ".mycelium" / "io" / "notes"
    if notes_dir.exists():
        leftovers = [p for p in notes_dir.rglob("*") if p.is_file() or p.is_symlink()]
        assert leftovers == [], f"Lingering io/notes/ files: {leftovers}"

    # No open foreground intervals should survive Stop (including Codex yielded calls).
    open_dir = repo / ".mycelium" / "io" / "open"
    if open_dir.exists():
        open_leftovers = [p for p in open_dir.rglob("*") if p.is_file() or p.is_symlink()]
        assert open_leftovers == [], f"Lingering io/open/ markers: {open_leftovers}"

    # calls.ndjson must exist, be non-empty, and contain 0 inline note_hashes (sidecar-only, PR #297).
    journal = repo / ".mycelium" / "io" / "calls.ndjson"
    assert journal.is_file(), f"Missing observer journal: {journal}"
    journal_lines = [raw for raw in journal.read_text(encoding="utf-8").splitlines() if raw.strip()]
    assert journal_lines, "Observer journal calls.ndjson must be non-empty"
    for lineno, raw in enumerate(journal_lines, 1):
        rec = json.loads(raw)
        assert "note_hashes" not in rec, (lineno, rec)

    # Shared resume handoff published with all five sections.
    shared_handoff = repo / ".mycelium" / "last-session.md"
    assert shared_handoff.is_file()
    handoff_text = shared_handoff.read_text(encoding="utf-8")
    for heading in (
        "## What was worked on",
        "## Key decisions made",
        "## Blockers & surprises",
        "## Current state",
        "## Next steps",
    ):
        assert heading in handoff_text, (heading, handoff_text)

    # LOG_REGISTRY.md finalized exact-once with complete status and no lingering active row.
    reg_text = (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")
    assert reg_text.count("| complete |") == 1 and "| active |" not in reg_text, reg_text

    return manifest


class _HostEnvelopeDriver:
    """Drives real Mycelium shell hooks using captured Claude or Codex envelopes."""

    def __init__(self, host: str, repo: Path, tmp_path: Path, shim_bin: Path) -> None:
        self.host = host
        self.repo = repo.resolve()
        self.tmp_path = tmp_path.resolve()
        self.bash = _bash_bin()
        self._call_seq = 0
        self._turn_seq: dict[str, int] = {}
        self._transcripts: dict[str, Path] = {}
        if host == "codex":
            self._codex_home: Path | None = (self.tmp_path / "codex-home").resolve()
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
                "MYCELIUM_KNOWLEDGE_DIR": str(self.tmp_path / "knowledge"),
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
                path = self.tmp_path / f"{self.host}-{sid}-transcript.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
            self._transcripts[sid] = path
        return path

    def _turn_id(self, sid: str) -> str:
        return f"turn-{self._turn_seq.get(sid, 1)}"

    def _next_call_id(self, prefix: str = "call") -> str:
        self._call_seq += 1
        return f"{prefix}-{self.host}-{self._call_seq:03d}"

    def _run_hook(self, hook_name: str, payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.bash, str(HOOKS_DIR / hook_name)],
            cwd=str(self.repo),
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=self.env,
            timeout=60,
            check=False,
        )

    def session_start(self, sid: str, source: str = "startup") -> dict[str, Any]:
        payload = {
            "session_id": sid,
            "cwd": str(self.repo),
            "hook_event_name": "SessionStart",
            "source": source,
            "transcript_path": str(self._transcript_for(sid)),
        }
        res = self._run_hook("mycelium-health.sh", payload)
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout) if res.stdout.strip() else {}

    def _bash_pre_payload(self, sid: str, cmd: str, call_id: str) -> dict[str, Any]:
        transcript = self._transcript_for(sid)
        if self.host == "claude":
            p = copy.deepcopy(self.claude_tpl["bash_pre"])
            p["session_id"] = sid
            p["cwd"] = str(self.repo)
            p["transcript_path"] = str(transcript)
            p["tool_use_id"] = call_id
            p["tool_input"] = {"command": cmd, "description": "E2E command"}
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
            "turn_id": self._turn_id(sid),
        }

    def _append_codex_item_completed(
        self, sid: str, cmd: str, call_id: str, exit_code: int
    ) -> None:
        item = copy.deepcopy(self.codex_tpl["transcript_item_completed"])
        item["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        item["payload"]["thread_id"] = sid
        item["payload"]["turn_id"] = self._turn_id(sid)
        item["payload"]["item"]["id"] = call_id
        item["payload"]["item"]["command"] = ["/bin/zsh", "-lc", cmd]
        item["payload"]["item"]["cwd"] = f"file://{self.repo}"
        item["payload"]["item"]["parsed_cmd"] = [{"type": "unknown", "cmd": cmd}]
        item["payload"]["item"]["status"] = "completed" if exit_code == 0 else "failed"
        item["payload"]["item"]["exit_code"] = exit_code
        with self._transcript_for(sid).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(item) + "\n")

    def _bash_post_payload(
        self, sid: str, cmd: str, call_id: str, exit_code: int, stdout: str, stderr: str
    ) -> dict[str, Any]:
        transcript = self._transcript_for(sid)
        if self.host == "claude":
            p = copy.deepcopy(self.claude_tpl["bash_post"])
            p["session_id"] = sid
            p["cwd"] = str(self.repo)
            p["transcript_path"] = str(transcript)
            p["tool_use_id"] = call_id
            p["tool_input"] = {"command": cmd, "description": "E2E command"}
            p["tool_response"] = {
                "stdout": stdout,
                "stderr": stderr,
                "interrupted": False,
                "isImage": False,
                "noOutputExpected": False,
            }
            return p
        # Real Codex shape from codex-0.171-posttooluse-bash.json: tool_response is output text
        # only, while transcript_path holds item_completed CommandExecution with exact exit_code.
        self._append_codex_item_completed(sid, cmd, call_id, exit_code)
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
            "turn_id": self._turn_id(sid),
        }

    def run_bash_call(
        self,
        sid: str,
        cmd: str,
        *,
        expect_exit: int | None = 0,
        skip_post_tool_use: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], str]:
        call_id = self._next_call_id("bash")
        pre_res = self._run_hook("mycelium-io-observer.sh", self._bash_pre_payload(sid, cmd, call_id))
        assert pre_res.returncode == 0, pre_res.stderr

        proc = subprocess.run(
            [self.bash, "-c", cmd],
            cwd=str(self.repo),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if expect_exit is not None:
            assert proc.returncode == expect_exit, (cmd, proc.returncode, proc.stdout, proc.stderr)

        if skip_post_tool_use:
            if self.host == "codex":
                # Real Codex yielded call writes item_completed to rollout transcript even when PostToolUse is skipped.
                self._append_codex_item_completed(sid, cmd, call_id, proc.returncode)
            return proc, ""

        post_payload = self._bash_post_payload(
            sid, cmd, call_id, proc.returncode, proc.stdout, proc.stderr
        )
        pa_res = self._run_hook("mycelium-post-action.sh", post_payload)
        assert pa_res.returncode == 0, pa_res.stderr
        dt_res = self._run_hook("mycelium-data-tracker.sh", post_payload)
        assert dt_res.returncode == 0, dt_res.stderr
        ctx = ""
        if pa_res.stdout.strip():
            ctx = json.loads(pa_res.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
        return proc, ctx

    def edit_file_call(self, sid: str, rel_path: str, content: str) -> None:
        call_id = self._next_call_id("edit")
        target = self.repo / rel_path
        patch_verb = "Update" if target.exists() else "Add"
        tool_name = "Write" if self.host == "claude" else "apply_patch"
        tool_input = (
            {"file_path": str(target), "content": content}
            if self.host == "claude"
            else {"command": f"*** Begin Patch\n*** {patch_verb} File: {rel_path}\n*** End Patch\n"}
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
        assert self._run_hook("mycelium-io-observer.sh", pre_payload).returncode == 0
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        post_payload = {
            **pre_payload,
            "hook_event_name": "PostToolUse",
            "tool_response": {"success": True} if self.host == "claude" else "Success.",
        }
        assert self._run_hook("mycelium-activity-tracker.sh", post_payload).returncode == 0
        assert self._run_hook("mycelium-io-observer.sh", post_payload).returncode == 0

    def read_living_file(self, sid: str, rel_path: str) -> None:
        payload = {
            "session_id": sid,
            "cwd": str(self.repo),
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(self.repo / rel_path)},
            "tool_response": {},
        }
        assert self._run_hook("mycelium-read-tracker.sh", payload).returncode == 0

    def stop(self, sid: str, *, retry: bool = False) -> dict[str, Any]:
        payload = {
            "session_id": sid,
            "cwd": str(self.repo),
            "hook_event_name": "Stop",
            "stop_hook_active": retry,
            "transcript_path": str(self._transcript_for(sid)),
        }
        res = self._run_hook("mycelium-stop-check.sh", payload)
        assert res.returncode == 0, res.stderr
        self._turn_seq[sid] = self._turn_seq.get(sid, 1) + 1
        return json.loads(res.stdout) if res.stdout.strip() else {}


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_full_stack_e2e_claude_and_codex(tmp_path: Path, host: str) -> None:
    """Full-stack BioLean + io_observer + data-lineage + Stop E2E across Claude and Codex."""
    repo = canary_repo.create_canary_repo(tmp_path / f"canary-{host}", plugin_root=PLUGIN_ROOT)
    shim_bin = tmp_path / f"shim-{host}"
    canary_repo.make_dvc_shim(shim_bin)
    driver = _HostEnvelopeDriver(host, repo, tmp_path, shim_bin)

    primary_sid = f"e2e-{host}-primary"
    subagent_sid = f"e2e-{host}-subagent"

    # 1. SessionStart: seeds/verifies .mycelium/helper.py, builds neutral INDEX.md,
    #    and injects verified recall_lessons command in KNOWLEDGE MAP.
    start_out = driver.session_start(primary_sid)
    start_ctx = start_out.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert (repo / ".mycelium" / "helper.py").read_bytes() == mh.LAUNCHER_SHIM_BYTES
    assert "KNOWLEDGE MAP" in start_ctx
    m_rec = re.search(r"To fetch matching entries:\s*`(python3 [^`]+)`", start_ctx)
    assert m_rec, start_ctx
    rec_argv = shlex.split(m_rec.group(1))
    assert os.path.samefile(rec_argv[1], repo / ".mycelium" / "helper.py")
    assert rec_argv[2] == "recall_lessons"
    assert "python3 .mycelium/helper.py" not in (repo / ".living" / "INDEX.md").read_text(encoding="utf-8")

    # 2. DVC repro + paired launcher export_declared_steps in one command.
    _proc, pa_ctx = driver.run_bash_call(
        primary_sid,
        "dvc repro analysis/canary/dvc.yaml && python3 .mycelium/helper.py export_declared_steps --root . dvc",
    )
    assert "MYCELIUM POST-ACTION PROTOCOL:" in pa_ctx, pa_ctx
    assert "DECLARED STEPS:" not in pa_ctx, pa_ctx
    assert "skills/core/scripts/record_living_entry.py" not in pa_ctx, pa_ctx
    assert "skills/core/scripts/upsert_registry_row.py" not in pa_ctx, pa_ctx
    assert "skills/core/scripts/upsert_table_row.py" not in pa_ctx, pa_ctx
    # Confirm declared steps exported for both stages with matches-run + params-match.
    decl_files = list((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"))
    assert len(decl_files) == 1
    decl_doc = json.loads(decl_files[0].read_text(encoding="utf-8"))
    assert sorted(s["step"] for s in decl_doc["steps"]) == ["fit", "qc"], decl_doc
    out_statuses = [o["hash_status"] for s in decl_doc["steps"] for o in s["outputs"]]
    assert out_statuses and all(st == "matches-run" for st in out_statuses), out_statuses
    param_statuses = [
        i["hash_status"]
        for s in decl_doc["steps"]
        for i in s["inputs"]
        if str(i.get("path") or "").endswith("params.yaml")
    ]
    assert len(param_statuses) == 2 and all(st == "params-match" for st in param_statuses), param_statuses

    # 3. Full BioLean verification pipeline via `.mycelium/helper.py` with `export PATH=...` preamble.
    md_proc, _ = driver.run_bash_call(
        primary_sid,
        'export PATH="$PWD/.venv/bin:$PATH"; '
        "python3 .mycelium/helper.py check_md_report analysis/canary/REPORT.md --check-sources --json",
    )
    md_json = json.loads(md_proc.stdout)
    assert md_json["summary"]["checked_spans"] == 4 and md_json["findings"] == [], md_json
    src_proc, _ = driver.run_bash_call(
        primary_sid,
        'export PATH="$PWD/.venv/bin:$PATH"; '
        "python3 .mycelium/helper.py dataset_source_check check --repo . --strict --json analysis/canary/REPORT.md",
    )
    src_json = json.loads(src_proc.stdout)
    assert src_json["passed"] is True, src_json
    assert src_json["source_files"] == ["data/metadata/synthetic_cohort/source.json"], src_json
    assert src_json["checked_markdown"] == ["analysis/canary/REPORT.md"], src_json
    driver.run_bash_call(
        primary_sid,
        'export PATH="$PWD/.venv/bin:$PATH"; '
        "python3 .mycelium/helper.py claim_ledger sync-declared-deps --write && "
        f"python3 .mycelium/helper.py claim_ledger run-checks --python {shlex.quote(sys.executable)} --write && "
        "python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict --check-mode required",
    )
    plan_proc, _ = driver.run_bash_call(
        primary_sid,
        "python3 .mycelium/helper.py claim_ledger plan-review --analysis-dir analysis/canary --write --json",
    )
    plan_data = json.loads(plan_proc.stdout)
    snapshot = plan_data["full_snapshot_hash"]
    report_path, _sidecar_path = _write_clean_review_and_sidecar(repo, snapshot)
    rel_review = report_path.relative_to(repo).as_posix()

    driver.run_bash_call(
        primary_sid,
        f"python3 .mycelium/helper.py validate_review_report --seal-sidecar {shlex.quote(rel_review)} && "
        f"python3 .mycelium/helper.py claim_ledger ingest-review --require-sidecar --full "
        f"--snapshot {shlex.quote(snapshot)} --clear C1 --write {shlex.quote(rel_review)} && "
        "python3 .mycelium/helper.py claim_ledger gate-crystallize C1",
    )

    # 4. Concurrent subagent start/read/Stop must not disturb primary session state.
    driver.session_start(subagent_sid)
    driver.read_living_file(subagent_sid, ".living/INDEX.md")
    sub_stop = driver.stop(subagent_sid)
    assert sub_stop.get("decision") != "block", sub_stop
    run_dir = repo / ".mycelium" / "run" / host / primary_sid
    assert (run_dir / "active-session-log.tmp").is_file()

    # 5. Simulated yielded call (PreToolUse with NO matching PostToolUse) opens an observer
    #    interval that Stop's turn-end / close_codex_completed must cleanly expire without
    #    stalling or leaking io/notes/ sidecars.
    driver.run_bash_call(primary_sid, "echo yielded-probe", skip_post_tool_use=True)
    open_session_dir = repo / ".mycelium" / "io" / "open" / host / primary_sid
    assert any(open_session_dir.iterdir()), f"Expected open marker for yielded call in {open_session_dir}"

    # 6. Note-ordering regression (PR #297): edit `.living/decisions.md` BEFORE a post-note script run.
    decisions_text = (repo / ".living" / "decisions.md").read_text(encoding="utf-8")
    driver.edit_file_call(
        primary_sid,
        ".living/decisions.md",
        decisions_text
        + "\n### [2026-12-20] Canary split policy\n"
        "- **Decision**: Keep 40/20 deterministic split certified in access.json.\n",
    )
    driver.run_bash_call(primary_sid, "python3 analysis/canary/scripts/03_postcheck.py")

    # Yielded call from step 5 must STILL be open right before Stop (proving Stop's turn-end
    # itself closes it rather than an earlier mid-turn PostToolUse).
    assert any(open_session_dir.iterdir()), f"Expected yielded marker still open before Stop in {open_session_dir}"

    # First Stop MUST BLOCK because 03_postcheck.py ran AFTER the .living/ edit, and
    # MUST emit the verified `.mycelium/helper.py record_living_entry` command.
    first_stop = driver.stop(primary_sid)
    assert first_stop.get("decision") == "block", first_stop
    reason = first_stop["reason"]
    assert "skills/core/scripts/record_living_entry.py" not in reason, reason
    cmds = re.findall(r"`([^`]*)`", reason)
    assert len(cmds) == 1, reason
    rec_cmd_words = shlex.split(cmds[0])
    assert rec_cmd_words[0] == "python3"
    assert os.path.samefile(rec_cmd_words[1], repo / ".mycelium" / "helper.py")
    assert rec_cmd_words[2:4] == ["record_living_entry", "learning"]

    # 7. Compliant retry: run the EXACT Stop-printed launcher prefix (replacing --help with fields),
    #    update LOG_REGISTRY.md via `.mycelium/helper.py upsert_registry_row`, and write handoff.
    recorder_prefix = cmds[0].replace(" --help", "")
    driver.run_bash_call(
        primary_sid,
        f"{recorder_prefix} "
        "--title 'Postcheck confirmed positive effect' "
        "--category gotcha "
        "--rule 'Record a living note after any post-note sensitivity check.' "
        "--applies-when 'Running sensitivity scripts after earlier .living/ edits.' "
        "--not-applies-when 'Read-only inspections.' "
        "--what-happened '03_postcheck.py ran after .living/decisions.md was edited.' "
        "--why-it-matters 'Stop enforces note ordering so post-note runs are reflected.' "
        "--resolution 'Recorded learning via verified .mycelium/helper.py command.' "
        "--tag canary --tag dvc "
        "--mitigation-type structural "
        "--candidate 'test_e2e_full_lifecycle.py'",
    )
    # Extract active session ID from active log and upsert LOG_REGISTRY.md via helper.py.
    active_log = Path((run_dir / "active-session-log.tmp").read_text(encoding="utf-8").splitlines()[0].strip())
    log_text = active_log.read_text(encoding="utf-8")
    m_sid = re.search(r"^session_id:\s*(\S+)", log_text, re.MULTILINE)
    assert m_sid, log_text
    session_log_id = m_sid.group(1)
    driver.run_bash_call(
        primary_sid,
        "python3 .mycelium/helper.py upsert_registry_row "
        f".living/log/LOG_REGISTRY.md {session_log_id} "
        f"'| 2026-12-20 | {session_log_id} | canary |  |  |  | Completed E2E canary run. | "
        f"analysis/canary/outputs/fit_summary.json | active | canary,dvc | [log]({active_log.name}) |'",
    )
    (run_dir / "last-session.md").write_text(_VALID_HANDOFF, encoding="utf-8")

    # Second Stop MUST ACCEPT cleanly.
    second_stop = driver.stop(primary_sid, retry=True)
    assert second_stop.get("decision") != "block", second_stop

    # 8. Assert all end-of-session flushed lineage, observer, and provenance invariants.
    _assert_flushed_invariants(repo, expect_zero_skips=True)

    # Strict provenance verification stays green after flush against committed lineage + declared steps.
    post_verify = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
        ],
        cwd=str(repo),
        env=driver.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert post_verify.returncode == 0, post_verify.stdout + post_verify.stderr


def test_full_stack_e2e_antigravity_app_real_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Full-stack Antigravity App E2E driving antigravity_hooks.dispatch() against REAL shell hooks."""
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str((tmp_path / "knowledge").resolve()))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_AUDIT_WAIT", "1")
    for var in _STRIPPED_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    repo = canary_repo.create_canary_repo(tmp_path / "canary-ag", plugin_root=PLUGIN_ROOT)
    shim_bin = tmp_path / "shim-ag"
    canary_repo.make_dvc_shim(shim_bin)
    monkeypatch.setenv("PATH", _prep_shim_path(shim_bin, os.environ.get("PATH", "")))

    cid = ag_native.CID
    brain = home / ".gemini" / "antigravity" / "brain" / cid
    transcript = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    steps: list[dict[str, Any]] = [
        {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}
    ]
    store = ag_native.Store(home, cid)

    def flush_transcript() -> None:
        transcript.write_text("".join(json.dumps(r) + "\n" for r in steps), encoding="utf-8")

    def base_payload(inv_num: int = 0) -> dict[str, Any]:
        return {
            "conversationId": cid,
            "workspacePaths": [str(repo)],
            "artifactDirectoryPath": str(brain),
            "transcriptPath": str(transcript),
            "invocationNum": inv_num,
            "initialNumSteps": len(steps),
            "lastUserInput": "Run canary analysis end-to-end.",
            "modelName": "gemini-4-neon-xhigh",
        }

    def run_ag_command(cmd: str, inv_num: int) -> subprocess.CompletedProcess[str]:
        step_idx = len(steps)
        tool_call = {
            "name": "run_command",
            "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000, "toolSummary": "canary"},
        }
        pre_payload = {**base_payload(inv_num), "stepIdx": step_idx, "toolCall": tool_call}
        ag.pre_tool_use(pre_payload, host=ag.APP_HOST)
        proc = subprocess.run(
            [_bash_bin(), "-c", cmd],
            cwd=str(repo),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, (cmd, proc.stdout, proc.stderr)
        stdout_text = f"Command exited with code {proc.returncode}.\n{proc.stdout}"
        store.put(
            step_idx,
            ag_native.command_payload(
                str(repo),
                step=step_idx,
                exit_code=proc.returncode,
                call_id=f"call-e2e-cmd-{step_idx}",
                command=cmd,
                args=tool_call["args"],
                cascade=cid,
                stdout=stdout_text,
            ),
        )
        steps.append(
            {
                "step_index": step_idx,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "content": stdout_text,
            }
        )
        flush_transcript()
        post_payload = {**base_payload(inv_num), "stepIdx": step_idx, "toolCall": tool_call, "error": ""}
        ag.dispatch("PostToolUse", post_payload, host=ag.APP_HOST)
        return proc

    def ag_edit_file(rel_path: str, content: str, inv_num: int) -> None:
        step_idx = len(steps)
        target = repo / rel_path
        tool_call = {"name": "write_file", "args": {"Path": str(target), "Content": content, "Overwrite": True}}
        ag.pre_tool_use({**base_payload(inv_num), "stepIdx": step_idx, "toolCall": tool_call}, host=ag.APP_HOST)
        target.write_text(content, encoding="utf-8")
        store.put(
            step_idx,
            ag_native.edit_payload(
                str(target),
                step=step_idx,
                call_id=f"call-e2e-edit-{step_idx}",
                name="write_file",
                args=tool_call["args"],
            ),
        )
        steps.append({"step_index": step_idx, "source": "MODEL", "type": "GENERIC", "status": "DONE"})
        flush_transcript()
        ag.dispatch(
            "PostToolUse",
            {**base_payload(inv_num), "stepIdx": step_idx, "toolCall": tool_call, "error": ""},
            host=ag.APP_HOST,
        )

    try:
        flush_transcript()
        # 1. PreInvocation starts the real SessionStart hook and deduplicates once persisted.
        start_resp = ag.dispatch("PreInvocation", base_payload(0), host=ag.APP_HOST)
        injected = "\n".join(s.get("ephemeralMessage", "") for s in start_resp.get("injectSteps", []))
        assert "-t0-c0-base" in injected
        assert "KNOWLEDGE MAP" in injected
        assert (repo / ".mycelium" / "helper.py").read_bytes() == mh.LAUNCHER_SHIM_BYTES
        assert "python3 .mycelium/helper.py" not in (repo / ".living" / "INDEX.md").read_text(encoding="utf-8")
        steps.append(
            {
                "step_index": len(steps),
                "source": "SYSTEM_SDK",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": injected,
            }
        )
        flush_transcript()
        assert ag.dispatch("PreInvocation", base_payload(0), host=ag.APP_HOST) == {}

        # 2. Run 2-stage DVC + export_declared_steps + BioLean checks through real Antigravity Pre/PostToolUse.
        run_ag_command(
            "dvc repro analysis/canary/dvc.yaml && python3 .mycelium/helper.py export_declared_steps --root . dvc",
            inv_num=1,
        )
        run_ag_command(
            "python3 .mycelium/helper.py check_md_report analysis/canary/REPORT.md --check-sources --json && "
            "python3 .mycelium/helper.py dataset_source_check check --repo . --strict analysis/canary/REPORT.md && "
            "python3 .mycelium/helper.py claim_ledger sync-declared-deps --write && "
            f"python3 .mycelium/helper.py claim_ledger run-checks --python {shlex.quote(sys.executable)} --write && "
            "python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict --check-mode required",
            inv_num=2,
        )

        # 3. Mid-turn compaction CHECKPOINT invalidates prior token and re-delivers base context +
        #    pending Post-Action Protocol (with verified helper.py paths and no duplicate DECLARED STEPS).
        ckpt_idx = len(steps)
        steps.append(
            {
                "step_index": ckpt_idx,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "content": "Context compaction checkpoint completed.",
            }
        )
        flush_transcript()
        compact_resp = ag.dispatch("PreInvocation", base_payload(3), host=ag.APP_HOST)
        compact_injected = "\n".join(s.get("ephemeralMessage", "") for s in compact_resp.get("injectSteps", []))
        assert f"-t0-c{ckpt_idx}-base" in compact_injected, compact_injected
        assert "KNOWLEDGE MAP (" in compact_injected, compact_injected
        assert "MYCELIUM POST-ACTION PROTOCOL:" in compact_injected, compact_injected
        assert "DECLARED STEPS:" not in compact_injected, compact_injected
        assert "skills/core/scripts/record_living_entry.py" not in compact_injected, compact_injected
        steps.append(
            {
                "step_index": len(steps),
                "source": "SYSTEM_SDK",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": compact_injected,
            }
        )
        flush_transcript()
        assert ag.dispatch("PreInvocation", base_payload(3), host=ag.APP_HOST) == {}

        # 4. Post-note work ordering: edit .living/decisions.md THEN run 03_postcheck.py ->
        #    next PreInvocation delivers the step's Post-Action reminder, then Stop MUST BLOCK
        #    via mycelium-stop-check.sh with the verified `.mycelium/helper.py` recorder command.
        ag_edit_file(
            ".living/decisions.md",
            (repo / ".living" / "decisions.md").read_text(encoding="utf-8")
            + "\n### [2026-12-20] Antigravity canary decision\n- **Decision**: Verified compaction.\n",
            inv_num=4,
        )
        run_ag_command("python3 analysis/canary/scripts/03_postcheck.py", inv_num=5)
        post_rem_resp = ag.dispatch("PreInvocation", base_payload(6), host=ag.APP_HOST)
        post_rem_text = "\n".join(s.get("ephemeralMessage", "") for s in post_rem_resp.get("injectSteps", []))
        assert "MYCELIUM POST-ACTION PROTOCOL:" in post_rem_text, post_rem_text
        steps.append(
            {
                "step_index": len(steps),
                "source": "SYSTEM_SDK",
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": post_rem_text,
            }
        )
        flush_transcript()

        stop_payload = {
            **base_payload(6),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
            "error": "",
            "executionNum": 0,
        }
        first_stop = ag.dispatch("Stop", stop_payload, host=ag.APP_HOST)
        assert first_stop.get("decision") == "continue", first_stop
        reason = first_stop.get("reason", "")
        assert "skills/core/scripts/record_living_entry.py" not in reason, reason
        cmds = re.findall(r"`([^`]*)`", reason)
        assert len(cmds) == 1, reason
        assert os.path.samefile(shlex.split(cmds[0])[1], repo / ".mycelium" / "helper.py")

        # 5. Compliant retry executing the Stop-printed launcher command + valid 5-section handoff -> Stop ACCEPTS.
        recorder_prefix = cmds[0].replace(" --help", "")
        run_ag_command(
            f"{recorder_prefix} "
            "--title 'Antigravity postcheck confirmed effect' "
            "--category gotcha "
            "--rule 'Record a learning after post-note sensitivity scripts.' "
            "--applies-when 'Running scripts after .living/ edits.' "
            "--not-applies-when 'Read-only probes.' "
            "--what-happened '03_postcheck.py ran after .living/decisions.md edit.' "
            "--why-it-matters 'Ensures Stop note ordering works under Antigravity App.' "
            "--resolution 'Logged learning via verified .mycelium/helper.py command.' "
            "--tag canary --tag dvc "
            "--mitigation-type structural "
            "--candidate 'test_e2e_full_lifecycle.py'",
            inv_num=7,
        )
        run_dir = repo / ".mycelium" / "run" / ag.APP_HOST / f"{cid}-turn-0"
        (run_dir / "last-session.md").write_text(_VALID_HANDOFF, encoding="utf-8")

        second_stop = ag.dispatch("Stop", {**stop_payload, "executionNum": 1}, host=ag.APP_HOST)
        assert second_stop == {}, second_stop

        # 6. Verify native-state.json accepted + flushed lineage & observer invariants.
        state_path = repo / ".mycelium" / "antigravity-app" / cid / "native-state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["turns"]["0"]["status"] == "accepted", state
        assert state["turns"]["0"].get("uncertain") is not True, state
        _assert_flushed_invariants(repo, expect_zero_skips=True)
    finally:
        store.close()


_CURATED_TRACE_FILES = trace_replay.discover_traces([trace_replay.TRACES_DIR])


@pytest.mark.parametrize("trace_path", _CURATED_TRACE_FILES, ids=[p.stem for p in _CURATED_TRACE_FILES])
def test_curated_session_trace_replay(trace_path: Path, tmp_path: Path) -> None:
    """Replay every curated anonymized session trace through the real Claude/Codex hooks."""
    res = trace_replay.replay_trace_file(trace_path, work_dir=tmp_path / trace_path.stem)
    assert res.passed, f"{trace_path.name} failed:\n" + "\n".join(res.failures)
