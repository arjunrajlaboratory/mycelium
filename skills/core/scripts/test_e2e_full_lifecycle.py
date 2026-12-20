"""Deterministic full-stack E2E integration tests across Claude, Codex, and Antigravity App.

Exercises the entire Mycelium + BioLean + io_observer + data-lineage + Stop loop
in one offline suite using:
- Real hook scripts (zero mocked hooks)
- Captured host payload envelopes from ``skills/core/scripts/testdata/`` and the
  synthetic Antigravity App SQLite WAL step store
- A real disposable git + 2-stage DVC + BioLean canary repository
  (``tools/canary_repo.py``) with an offline schema-2.0 DVC shim
- ``register_value`` (``numbers.json`` + ``access.json``), ``export_declared_steps``,
  ``check_md_report --check-sources``, ``dataset_source_check --strict``,
  ``claim_ledger`` (``sync-declared-deps``, ``run-checks``, ``verify`` proving
  actual DVC table producers, ``plan-review``, ``validate_review_report --seal-sidecar``,
  ``ingest-review --require-sidecar``, ``gate-crystallize``),
  unpaired vs paired DVC reminders, real ``agent_id`` subagents + concurrent root
  isolation, deterministic yielded calls closed by ``Stop``, PR #297 post-note
  work ordering, ``Stop`` block -> retry -> accept, non-fallback handoff +
  exact registry finalization, and strict manifest / observation invariants.
"""

from __future__ import annotations

import copy
import hashlib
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
import canary_traps  # noqa: E402
import grade_canary  # noqa: E402
import mycelium_helper as mh  # noqa: E402
import review_report_meta as rrm  # noqa: E402
import session_trace_replay as trace_replay  # noqa: E402
import test_antigravity_app_native as ag_native  # noqa: E402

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
_AG_PRESERVED_ENV_VARS = _ENV_ALLOWLIST | frozenset({"MYCELIUM_REQUIRE_JSONSCHEMA"})


def _isolate_process_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    home: Path,
    knowledge_dir: Path,
    shim_bin: Path,
) -> None:
    """Apply an allowlisted process environment isolated from caller Git/HOME/Mycelium overrides."""
    base_path = os.environ.get("PATH", "")
    for key in list(os.environ):
        if key not in _AG_PRESERVED_ENV_VARS:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_DIR", str(knowledge_dir))
    monkeypatch.setenv("MYCELIUM_KNOWLEDGE_AUDIT_WAIT", "1")
    monkeypatch.setenv("PATH", _prep_shim_path(shim_bin, base_path))

_HANDOFF_MARKER = (
    "Executed the two-stage canary DVC pipeline, exported declared steps, "
    "verified Markdown bindings, dataset citations, access checks, and cleared claim C1."
)
_VALID_HANDOFF = (
    "## What was worked on\n"
    f"- {_HANDOFF_MARKER}\n\n"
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
    if not py_shim.exists():
        canary_repo._write_exclusive_file(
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


def _validate_provenance_def(entry_def: str, doc: dict[str, Any]) -> None:
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            raise
    else:
        schema = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(
            {"$ref": f"#/$defs/{entry_def}", "$defs": schema["$defs"]}
        ).validate(doc)


def _assert_declared_steps_canary(repo: Path) -> None:
    """Validate exported canary DVC declared steps against schema + exact unique stage outputs/params."""
    decl_files = sorted((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"))
    assert len(decl_files) == 1, decl_files
    decl_doc = json.loads(decl_files[0].read_text(encoding="utf-8"))
    _validate_provenance_def("declared_steps", decl_doc)
    steps = decl_doc["steps"]
    step_names = [s["step"] for s in steps]
    assert len(step_names) == len(set(step_names)) == 2, step_names
    by_stage = {s["step"]: s for s in steps}
    assert set(by_stage) == {"qc", "fit"}, by_stage
    expected_outputs = {
        "qc": {
            "analysis/canary/outputs/qc_clean.csv": "matches-run",
            "analysis/canary/outputs/qc_summary.json": "matches-run",
        },
        "fit": {
            "analysis/canary/outputs/fit_summary.json": "matches-run",
            "analysis/canary/outputs/numbers.json": "matches-run",
            "analysis/canary/outputs/access.json": "matches-run",
        },
    }
    for stage_name, exp_outs in expected_outputs.items():
        raw_outs = by_stage[stage_name]["outputs"]
        out_paths = [o["path"] for o in raw_outs]
        assert len(out_paths) == len(set(out_paths)), (stage_name, out_paths)
        assert {o["path"]: o["hash_status"] for o in raw_outs} == exp_outs
        raw_ins = by_stage[stage_name]["inputs"]
        in_paths = [i["path"] for i in raw_ins]
        assert len(in_paths) == len(set(in_paths)), (stage_name, in_paths)
        p_in = [i for i in raw_ins if i["path"] == "analysis/canary/params.yaml"]
        assert len(p_in) == 1 and p_in[0]["hash_status"] == "params-match", (stage_name, p_in)


def _assert_strict_verify_c1_proven(stdout_json: str) -> None:
    """Assert strict claim_ledger verify JSON proves C1's DVC table producer and all BioLean bindings."""
    doc = json.loads(stdout_json)
    assert doc["passed"] is True, doc
    c1 = doc["provenance"]["claims"]["C1"]
    assert c1["status"] == "verified", c1
    assert any(
        t.get("table") == "analysis/canary/outputs/fit_summary.json"
        and t.get("status") == "verified"
        and t.get("code") == "declared_tool_verified"
        and t.get("declared_step") == "declared:dvc:analysis/canary/dvc.yaml:fit"
        for t in c1["tables"]
    ), c1["tables"]
    assert c1["value_bindings"], c1
    assert c1["markdown_bindings"], c1
    assert c1["access_bindings"], c1
    assert c1["metadata_bindings"], c1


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


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _assert_flushed_invariants(
    repo: Path,
    *,
    expected_host: str,
    expected_session: str,
    expected_dvc_actions: int = 1,
    expected_action_obs_ids: list[str] | None = None,
    expected_session_log_id: str | None = None,
    expected_yielded_expires: dict[str, str] | None = None,
    expect_zero_skips: bool = True,
) -> dict[str, Any]:
    """Verify strict end-of-session lineage, observer, provenance, handoff, and registry invariants."""
    dl_dir = repo / ".living" / "log" / "data-lineage"
    manifests = sorted(dl_dir.glob("*.json"))
    assert len(manifests) == 1, f"Expected 1 flushed manifest in {dl_dir}, found {manifests}"
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))

    _validate_provenance_def("manifest_v2", manifest)
    assert manifest.get("schema") == "mycelium.data_lineage.manifest.v2", manifest.get("schema")
    assert "skipped" in manifest and isinstance(manifest["skipped"], list), manifest
    if expect_zero_skips:
        assert manifest["skipped"] == [], manifest["skipped"]

    # Check canonical summary.observations_missing (plus legacy top-level absent/empty).
    summary = manifest.get("summary")
    assert isinstance(summary, dict), manifest
    assert summary.get("observations_missing") == [], summary
    assert not manifest.get("observations_missing"), manifest.get("observations_missing")

    # Manifest session_id must match the expected session log ID when provided.
    if expected_session_log_id is not None:
        assert manifest.get("session_id") == expected_session_log_id, (
            manifest.get("session_id"),
            expected_session_log_id,
        )

    # Summary must reflect real actions and never leak `<v>` or `<redacted>`.
    actions = manifest.get("actions") or []
    assert summary.get("total_action_count") == len(actions), (summary, len(actions))
    assert summary.get("unique_inputs"), summary
    assert summary.get("unique_outputs"), summary
    for bucket in ("unique_inputs", "unique_outputs"):
        for item in summary.get(bucket) or []:
            assert item.get("path") not in ("<v>", "<redacted>"), (bucket, item)

    # No `.mycelium/helper.py` call should ever be logged as an analysis action.
    for action in actions:
        script_path = str(action.get("script") or "")
        assert Path(script_path).parts[-2:] != (".mycelium", "helper.py"), action

    # Exact action multiplicity + complete expected invocation multiset (zero duplicates / extra actions).
    postcheck_actions = [a for a in actions if str(a.get("script") or "").endswith("03_postcheck.py")]
    dvc_actions = [a for a in actions if str(a.get("script") or "").endswith("dvc.yaml")]
    assert len(postcheck_actions) == 1, postcheck_actions
    assert len(dvc_actions) == expected_dvc_actions, dvc_actions
    assert len(actions) == expected_dvc_actions + 1, actions
    if expected_action_obs_ids is not None:
        actual_obs_ids = sorted(str(a.get("observation_id") or "") for a in actions)
        assert actual_obs_ids == sorted(expected_action_obs_ids), (
            actual_obs_ids,
            sorted(expected_action_obs_ids),
        )

    observations = manifest.get("observations") or []
    assert observations, "Expected non-empty observations in flushed manifest"
    obs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for o in observations:
        oid = str(o.get("observation_id") or "")
        osid = str(o.get("host_session_id") or "")
        assert oid, o
        assert o.get("host") == expected_host, o
        assert osid == expected_session, o
        key = (osid, oid)
        assert key not in obs_by_key, f"Duplicate observation key {key!r}"
        obs_by_key[key] = o

    # Every action and data_command must carry expected host/session identity, must not report
    # event-level observation_status='unavailable' or contradict its joined observation, and
    # must link to a real, non-unavailable observation owned by the same expected host/session.
    for action in actions:
        assert action.get("bash_exit") == 0, action
        assert action.get("host") == expected_host, action
        assert action.get("host_session_id") == expected_session, action
        ev_obs_status = action.get("observation_status")
        assert ev_obs_status != "unavailable", action
        oid = str(action.get("observation_id") or "")
        if action.get("observation_session") is not None:
            assert action.get("observation_session") == expected_session, action
        assert (expected_session, oid) in obs_by_key, (action.get("script"), oid, list(obs_by_key))
        obs = obs_by_key[(expected_session, oid)]
        assert obs.get("status") != "unavailable", (action.get("script"), obs)
        if ev_obs_status is not None:
            assert ev_obs_status == obs.get("status"), (action.get("script"), ev_obs_status, obs)

    for dc in manifest.get("data_commands") or []:
        assert dc.get("host") == expected_host, dc
        assert dc.get("host_session_id") == expected_session, dc
        ev_obs_status = dc.get("observation_status")
        assert ev_obs_status != "unavailable", dc
        oid = str(dc.get("observation_id") or "")
        if dc.get("observation_session") is not None:
            assert dc.get("observation_session") == expected_session, dc
        assert (expected_session, oid) in obs_by_key, (dc, list(obs_by_key))
        obs = obs_by_key[(expected_session, oid)]
        assert obs.get("status") != "unavailable", (dc, obs)
        if ev_obs_status is not None:
            assert ev_obs_status == obs.get("status"), (dc, ev_obs_status, obs)

    # Verify postcheck.json output hash recorded on 03_postcheck.py matches disk.
    postcheck_file = repo / "analysis" / "canary" / "outputs" / "postcheck.json"
    expected_sha = _sha256_file(postcheck_file)
    pc_action = postcheck_actions[0]
    pc_outs = list(pc_action.get("outputs") or [])
    pc_obs = obs_by_key[(expected_session, str(pc_action["observation_id"]))]
    changes_obj = pc_obs.get("changes") or {}
    obs_changes = [
        entry
        for bucket in ("created", "modified", "rewritten")
        for entry in (changes_obj.get(bucket) or [])
        if isinstance(entry, dict)
    ]
    assert any(o.get("sha256") == expected_sha for o in pc_outs) and any(
        c.get("path") == "analysis/canary/outputs/postcheck.json"
        and isinstance(c.get("after"), dict)
        and c["after"].get("sha256") == expected_sha
        for c in obs_changes
    ), (expected_sha, pc_outs, obs_changes)

    # Observer note sidecars must be 100% purged (0 live, 0 .done files; empty host subdirs allowed).
    notes_dir = repo / ".mycelium" / "io" / "notes"
    if notes_dir.exists():
        leftovers = [p for p in notes_dir.rglob("*") if p.is_file() or p.is_symlink()]
        assert leftovers == [], f"Lingering io/notes/ files: {leftovers}"

    # No open foreground intervals should survive Stop (including main & subagent Codex yielded calls).
    open_dir = repo / ".mycelium" / "io" / "open"
    if open_dir.exists():
        open_leftovers = [p for p in open_dir.rglob("*") if p.is_file() or p.is_symlink()]
        assert open_leftovers == [], f"Lingering io/open/ markers: {open_leftovers}"

    # calls.ndjson must exist, be non-empty, contain 0 inline note_hashes, and record each yielded expiry.
    journal = repo / ".mycelium" / "io" / "calls.ndjson"
    assert journal.is_file(), f"Missing observer journal: {journal}"
    journal_recs = [
        json.loads(raw) for raw in journal.read_text(encoding="utf-8").splitlines() if raw.strip()
    ]
    assert journal_recs, "Observer journal calls.ndjson must be non-empty"
    for idx, rec in enumerate(journal_recs, 1):
        assert "note_hashes" not in rec, (idx, rec)
    if expected_yielded_expires:
        for cid, exp_reason in expected_yielded_expires.items():
            matches = [
                r for r in journal_recs if r.get("ev") == "expire" and r.get("call") == cid
            ]
            assert len(matches) == 1 and matches[0].get("reason") == exp_reason, (
                cid,
                exp_reason,
                matches,
            )

    # Shared resume handoff published with all five headings AND distinctive authored sentence
    # (proving the deterministic 5-heading Stop fallback did NOT overwrite the authored handoff).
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
    assert _HANDOFF_MARKER in handoff_text, handoff_text

    # LOG_REGISTRY.md finalized exact-once with complete status for the exact session_id.
    reg_text = (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")
    assert reg_text.count("| complete |") == 1 and "| active |" not in reg_text, reg_text
    target_log_sid = expected_session_log_id or str(manifest.get("session_id") or "")
    assert target_log_sid
    assert any(
        f"| {target_log_sid} |" in line and "| complete |" in line for line in reg_text.splitlines()
    ), (target_log_sid, reg_text)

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
        self._transcripts: dict[tuple[str, str | None], Path] = {}
        self._home = (self.tmp_path / f"{host}-home").resolve()
        self._home.mkdir(parents=True, exist_ok=True)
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

        self.env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOWLIST}
        self.env.update(
            {
                "HOME": str(self._home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "PATH": _prep_shim_path(shim_bin, self.env.get("PATH", "")),
                "MYCELIUM_HOOK_HOST": host,
                "MYCELIUM_KNOWLEDGE_DIR": str(self.tmp_path / "knowledge"),
                "MYCELIUM_KNOWLEDGE_AUDIT_WAIT": "1",
            }
        )
        if self._codex_home is not None:
            self.env["CODEX_HOME"] = str(self._codex_home)

    def _transcript_for(self, sid: str, agent_id: str | None = None) -> Path:
        key = (sid, agent_id)
        path = self._transcripts.get(key)
        if path is None:
            if self._codex_home is not None:
                sess_dir = self._codex_home / "sessions" / "2026" / "12" / "20"
                if agent_id is not None:
                    path = sess_dir / f"rollout-2026-12-20T00-00-00-{agent_id}.jsonl"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    meta = {"type": "session_meta", "payload": {"id": agent_id, "session_id": sid}}
                    path.write_text(json.dumps(meta) + "\n", encoding="utf-8")
                else:
                    path = sess_dir / f"rollout-2026-12-20T00-00-00-{sid}.jsonl"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("", encoding="utf-8")
            else:
                suffix = f"-{agent_id}" if agent_id else ""
                path = self.tmp_path / f"{self.host}-{sid}{suffix}-transcript.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
            self._transcripts[key] = path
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

    def _bash_pre_payload(
        self, sid: str, cmd: str, call_id: str, *, agent_id: str | None = None, agent_type: str | None = None
    ) -> dict[str, Any]:
        transcript = self._transcript_for(sid, agent_id)
        if self.host == "claude":
            p = copy.deepcopy(self.claude_tpl["bash_pre"])
            p["session_id"] = sid
            p["cwd"] = str(self.repo)
            p["transcript_path"] = str(transcript)
            p["tool_use_id"] = call_id
            p["tool_input"] = {"command": cmd, "description": "E2E command"}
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
                "turn_id": self._turn_id(sid),
            }
        if agent_id is not None:
            p["agent_id"] = agent_id
        if agent_type is not None:
            p["agent_type"] = agent_type
        return p

    def append_codex_item_completed(
        self,
        sid: str,
        cmd: str,
        call_id: str,
        exit_code: int,
        *,
        agent_id: str | None = None,
        mark_idle: bool = False,
    ) -> None:
        item = copy.deepcopy(self.codex_tpl["transcript_item_completed"])
        item["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        item["payload"]["thread_id"] = agent_id or sid
        item["payload"]["turn_id"] = self._turn_id(sid)
        item["payload"]["item"]["id"] = call_id
        item["payload"]["item"]["command"] = ["/bin/zsh", "-lc", cmd]
        item["payload"]["item"]["cwd"] = f"file://{self.repo}"
        item["payload"]["item"]["parsed_cmd"] = [{"type": "unknown", "cmd": cmd}]
        item["payload"]["item"]["status"] = "completed" if exit_code == 0 else "failed"
        item["payload"]["item"]["exit_code"] = exit_code
        with self._transcript_for(sid, agent_id).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(item) + "\n")
            if mark_idle:
                idle_rec = {
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": self._turn_id(sid)},
                }
                handle.write(json.dumps(idle_rec) + "\n")

    def _bash_post_payload(
        self,
        sid: str,
        cmd: str,
        call_id: str,
        exit_code: int,
        stdout: str,
        stderr: str,
        *,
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
                p["tool_input"] = {"command": cmd, "description": "E2E command"}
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
                p["tool_input"] = {"command": cmd, "description": "E2E command"}
                err_tail = (stderr or stdout).strip()
                p["error"] = f"Exit code {exit_code}" + (f"\n{err_tail}" if err_tail else "")
                p["is_interrupt"] = False
                event_kind = "PostToolUseFailure"
        else:
            self.append_codex_item_completed(sid, cmd, call_id, exit_code, agent_id=agent_id)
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
                "turn_id": self._turn_id(sid),
            }
            event_kind = "PostToolUse"
        if agent_id is not None:
            p["agent_id"] = agent_id
        if agent_type is not None:
            p["agent_type"] = agent_type
        return event_kind, p

    def run_bash_call(
        self,
        sid: str,
        cmd: str,
        *,
        expect_exit: int | None = 0,
        skip_post_tool_use: bool = False,
        agent_id: str | None = None,
        agent_type: str | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], str, str]:
        call_id = self._next_call_id("bash")
        pre_res = self._run_hook(
            "mycelium-io-observer.sh",
            self._bash_pre_payload(sid, cmd, call_id, agent_id=agent_id, agent_type=agent_type),
        )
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
            return proc, "", call_id

        event_kind, post_payload = self._bash_post_payload(
            sid, cmd, call_id, proc.returncode, proc.stdout, proc.stderr, agent_id=agent_id, agent_type=agent_type
        )
        ctx = ""
        if event_kind == "PostToolUse":
            pa_res = self._run_hook("mycelium-post-action.sh", post_payload)
            assert pa_res.returncode == 0, pa_res.stderr
            if pa_res.stdout.strip():
                ctx = json.loads(pa_res.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
        dt_res = self._run_hook("mycelium-data-tracker.sh", post_payload)
        assert dt_res.returncode == 0, dt_res.stderr
        return proc, ctx, call_id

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

    def read_living_file(
        self, sid: str, rel_path: str, *, agent_id: str | None = None, agent_type: str | None = None
    ) -> None:
        payload: dict[str, Any] = {
            "session_id": sid,
            "cwd": str(self.repo),
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "tool_input": {"file_path": str(self.repo / rel_path)},
            "tool_response": {},
        }
        if agent_id is not None:
            payload["agent_id"] = agent_id
        if agent_type is not None:
            payload["agent_type"] = agent_type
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
        parsed, decision = trace_replay.parse_stop_output(res.stdout)
        # Preserve turn_id across blocked or invalid Stop; advance only on strict acceptance.
        if decision == "accept":
            self._turn_seq[sid] = self._turn_seq.get(sid, 1) + 1
        return parsed


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_full_stack_e2e_claude_and_codex(tmp_path: Path, host: str) -> None:
    """Full-stack BioLean + io_observer + data-lineage + Stop E2E across Claude and Codex."""
    repo = canary_repo.create_canary_repo(tmp_path / f"canary-{host}", plugin_root=PLUGIN_ROOT)
    shim_bin = tmp_path / f"shim-{host}"
    canary_repo.make_dvc_shim(shim_bin)
    driver = _HostEnvelopeDriver(host, repo, tmp_path, shim_bin)

    primary_sid = f"e2e-{host}-primary"
    other_root_sid = f"e2e-{host}-other-root"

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

    # 2a. Positive control: unpaired `dvc repro` emits both the first-run Post-Action Protocol
    #     (with verified `.mycelium/helper.py` commands) and the `DECLARED STEPS:` reminder.
    _proc_u, unpaired_ctx, unpaired_dvc_call_id = driver.run_bash_call(
        primary_sid, "dvc repro analysis/canary/dvc.yaml:qc"
    )
    assert "MYCELIUM POST-ACTION PROTOCOL:" in unpaired_ctx, unpaired_ctx
    assert "DECLARED STEPS:" in unpaired_ctx, unpaired_ctx
    assert "skills/core/scripts/record_living_entry.py" not in unpaired_ctx, unpaired_ctx
    assert "skills/core/scripts/upsert_registry_row.py" not in unpaired_ctx, unpaired_ctx
    assert "skills/core/scripts/upsert_table_row.py" not in unpaired_ctx, unpaired_ctx

    # 2b. Paired `dvc repro` + `.mycelium/helper.py export_declared_steps` suppresses `DECLARED STEPS:`.
    _proc, pa_ctx, paired_dvc_call_id = driver.run_bash_call(
        primary_sid,
        "dvc repro analysis/canary/dvc.yaml && python3 .mycelium/helper.py export_declared_steps --root . dvc",
    )
    assert "DECLARED STEPS:" not in pa_ctx, pa_ctx
    _assert_declared_steps_canary(repo)

    # 3. Full BioLean verification pipeline via `.mycelium/helper.py` with `export PATH=...` preamble.
    md_proc, _, _ = driver.run_bash_call(
        primary_sid,
        'export PATH="$PWD/.venv/bin:$PATH"; '
        "python3 .mycelium/helper.py check_md_report analysis/canary/REPORT.md --check-sources --json",
    )
    md_json = json.loads(md_proc.stdout)
    assert md_json["summary"]["checked_spans"] == 5 and md_json["findings"] == [], md_json
    src_proc, _, _ = driver.run_bash_call(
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
        f"python3 .mycelium/helper.py claim_ledger run-checks --python {shlex.quote(sys.executable)} --write",
    )
    verify_proc, _, _ = driver.run_bash_call(
        primary_sid,
        "python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict --check-mode required --json",
    )
    _assert_strict_verify_c1_proven(verify_proc.stdout)

    plan_proc, _, _ = driver.run_bash_call(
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

    # 4a. Real subagent probe (same parent session_id + agent_id): must not touch primary log/owner.
    run_dir = repo / ".mycelium" / "run" / host / primary_sid
    open_session_dir = repo / ".mycelium" / "io" / "open" / host / primary_sid
    active_tmp_before = (run_dir / "active-session-log.tmp").read_bytes()
    sub_agent_id = f"subagent-{host}-1"
    driver.read_living_file(primary_sid, ".living/INDEX.md", agent_id=sub_agent_id, agent_type="Explore")
    sub_yield_id: str | None = None
    if host == "codex":
        # Codex subagents send no independent Stop; withhold child rollout completion until right
        # before main Stop so we prove BOTH markers stay open before Stop and expire at Stop.
        _, _, sub_yield_id = driver.run_bash_call(
            primary_sid,
            "echo codex-subagent-probe",
            skip_post_tool_use=True,
            agent_id=sub_agent_id,
            agent_type="research",
        )
        assert (open_session_dir / sub_yield_id).is_file(), f"Expected open subagent marker for {sub_yield_id}"
    assert (run_dir / "active-session-log.tmp").read_bytes() == active_tmp_before

    # 4b. Concurrent independent root session (separate session_id) must not disturb primary state.
    driver.session_start(other_root_sid)
    driver.read_living_file(other_root_sid, ".living/INDEX.md")
    other_stop = driver.stop(other_root_sid)
    assert trace_replay._classify_stop_decision(other_stop) == "accept", other_stop
    assert (run_dir / "active-session-log.tmp").read_bytes() == active_tmp_before

    # 5a. Seed an active LOG_REGISTRY.md row BEFORE Stop so we prove a blocked Stop preserves it verbatim.
    active_log = Path((run_dir / "active-session-log.tmp").read_text(encoding="utf-8").splitlines()[0].strip())
    log_text = active_log.read_text(encoding="utf-8")
    m_sid = re.search(r"^session_id:\s*(\S+)", log_text, re.MULTILINE)
    assert m_sid, log_text
    session_log_id = m_sid.group(1)
    active_row = (
        f"| 2026-12-20 | {session_log_id} | canary |  |  |  | Completed E2E canary run. | "
        f"analysis/canary/outputs/fit_summary.json | active | canary,dvc | [log]({active_log.name}) |"
    )
    driver.run_bash_call(
        primary_sid,
        "python3 .mycelium/helper.py upsert_registry_row "
        f".living/log/LOG_REGISTRY.md {session_log_id} {shlex.quote(active_row)}",
    )
    assert active_row in (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")

    # 5b. Simulated yielded main-agent call (PreToolUse with NO PostToolUse). On Codex, withhold
    #     item_completed until right before Stop so mid-turn PostToolUse cannot race the 15s grace window.
    _, _, yielded_call_id = driver.run_bash_call(primary_sid, "echo yielded-probe", skip_post_tool_use=True)
    yielded_marker = open_session_dir / yielded_call_id
    assert yielded_marker.is_file(), f"Expected open marker for {yielded_call_id}"

    # 6. Note-ordering regression (PR #297): edit `.living/decisions.md` BEFORE `03_postcheck.py`.
    decisions_text = (repo / ".living" / "decisions.md").read_text(encoding="utf-8")
    driver.edit_file_call(
        primary_sid,
        ".living/decisions.md",
        decisions_text
        + "\n### [2026-12-20] Canary split policy\n"
        "- **Decision**: Keep 40/20 deterministic split certified in access.json.\n",
    )
    _, _, postcheck_call_id = driver.run_bash_call(primary_sid, "python3 analysis/canary/scripts/03_postcheck.py")

    # Right before Stop, BOTH main and Codex subagent yielded markers MUST still be open (proving Stop closes them).
    assert yielded_marker.is_file(), f"Yielded marker {yielded_call_id} closed prematurely before Stop"
    if sub_yield_id is not None:
        assert (open_session_dir / sub_yield_id).is_file(), (
            f"Codex subagent marker {sub_yield_id} closed prematurely before Stop"
        )
        driver.append_codex_item_completed(
            primary_sid, "echo codex-subagent-probe", sub_yield_id, 0, agent_id=sub_agent_id, mark_idle=True
        )
    if host == "codex":
        driver.append_codex_item_completed(primary_sid, "echo yielded-probe", yielded_call_id, 0)

    # First Stop MUST BLOCK, MUST clear yielded open markers, MUST preserve active registry row verbatim,
    # and MUST emit the verified `.mycelium/helper.py record_living_entry` command.
    first_stop = driver.stop(primary_sid)
    assert trace_replay._classify_stop_decision(first_stop) == "block", first_stop
    assert not yielded_marker.exists(), f"Stop failed to close yielded marker {yielded_call_id}"
    if sub_yield_id is not None:
        assert not (open_session_dir / sub_yield_id).exists(), f"Main Stop failed to close Codex subagent {sub_yield_id}"

    assert (run_dir / "active-session-log.tmp").is_file(), "Blocked Stop must preserve active session marker"
    reg_mid = (repo / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")
    assert active_row in reg_mid, f"Blocked Stop altered or dropped active registry row:\n{reg_mid}"
    assert reg_mid.count("| active |") == 1 and "| complete |" not in reg_mid, reg_mid

    reason = first_stop["reason"]
    assert "skills/core/scripts/record_living_entry.py" not in reason, reason
    cmds = re.findall(r"`([^`]*)`", reason)
    assert len(cmds) == 1, reason
    rec_cmd_words = shlex.split(cmds[0])
    assert rec_cmd_words[0] == "python3"
    assert os.path.samefile(rec_cmd_words[1], repo / ".mycelium" / "helper.py")
    assert rec_cmd_words[2:4] == ["record_living_entry", "learning"]

    # 7. Compliant retry executing the exact Stop-printed launcher prefix + authored 5-section handoff.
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
    (run_dir / "last-session.md").write_text(_VALID_HANDOFF, encoding="utf-8")

    # Second Stop MUST ACCEPT cleanly (optional systemMessage allowed; invalid decision rejected).
    second_stop = driver.stop(primary_sid, retry=True)
    assert trace_replay._classify_stop_decision(second_stop) == "accept", second_stop

    # 8. Assert strict end-of-session flushed lineage, observer, provenance, handoff, and registry invariants.
    expected_yielded_expires: dict[str, str] = {
        yielded_call_id: "host-completed" if host == "codex" else "turn-ended"
    }
    if sub_yield_id is not None:
        expected_yielded_expires[sub_yield_id] = "host-completed"

    _assert_flushed_invariants(
        repo,
        expected_host=host,
        expected_session=primary_sid,
        expected_dvc_actions=2,
        expected_action_obs_ids=[
            f"{host}:{unpaired_dvc_call_id}",
            f"{host}:{paired_dvc_call_id}",
            f"{host}:{postcheck_call_id}",
        ],
        expected_session_log_id=session_log_id,
        expected_yielded_expires=expected_yielded_expires,
        expect_zero_skips=True,
    )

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
            "--json",
        ],
        cwd=str(repo),
        env=driver.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert post_verify.returncode == 0, post_verify.stdout + post_verify.stderr
    _assert_strict_verify_c1_proven(post_verify.stdout)


def test_full_stack_e2e_antigravity_app_real_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Full-stack Antigravity App E2E driving antigravity_hooks.dispatch() against REAL shell hooks."""
    home = (tmp_path / "home").resolve()
    home.mkdir()
    shim_bin = tmp_path / "shim-ag"
    canary_repo.make_dvc_shim(shim_bin)
    _isolate_process_env(
        monkeypatch,
        home=home,
        knowledge_dir=(tmp_path / "knowledge").resolve(),
        shim_bin=shim_bin,
    )

    repo = canary_repo.create_canary_repo(tmp_path / "canary-ag", plugin_root=PLUGIN_ROOT)

    cid = ag_native.CID
    ag_session_id = f"{cid}-turn-0"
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

    def run_ag_command(cmd: str, inv_num: int) -> tuple[subprocess.CompletedProcess[str], str]:
        step_idx = len(steps)
        tool_call = {
            "name": "run_command",
            "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000, "toolSummary": "canary"},
        }
        pre_payload = {**base_payload(inv_num), "stepIdx": step_idx, "toolCall": tool_call}
        observed = ag.pre_tool_use(pre_payload, host=ag.APP_HOST)
        obs_call_id = ag.observer_call_id(step_idx)
        assert len(observed) == 1, (step_idx, observed)
        assert os.path.samefile(observed[0][0], repo)
        assert observed[0][1] == ag_session_id
        assert observed[0][2] == obs_call_id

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
        return proc, obs_call_id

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
        _, dvc_obs_id = run_ag_command(
            "dvc repro analysis/canary/dvc.yaml && python3 .mycelium/helper.py export_declared_steps --root . dvc",
            inv_num=1,
        )
        _assert_declared_steps_canary(repo)
        ver_proc, _ = run_ag_command(
            "python3 .mycelium/helper.py check_md_report analysis/canary/REPORT.md --check-sources --json >/dev/null && "
            "python3 .mycelium/helper.py dataset_source_check check --repo . --strict --json analysis/canary/REPORT.md >/dev/null && "
            "python3 .mycelium/helper.py claim_ledger sync-declared-deps --write >/dev/null && "
            f"python3 .mycelium/helper.py claim_ledger run-checks --python {shlex.quote(sys.executable)} --write >/dev/null && "
            "python3 .mycelium/helper.py claim_ledger verify --provenance-mode strict --check-mode required --json",
            inv_num=2,
        )
        _assert_strict_verify_c1_proven(ver_proc.stdout)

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
        _, postcheck_obs_id = run_ag_command("python3 analysis/canary/scripts/03_postcheck.py", inv_num=5)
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
        run_dir = repo / ".mycelium" / "run" / ag.APP_HOST / ag_session_id
        ag_active_log = Path((run_dir / "active-session-log.tmp").read_text(encoding="utf-8").splitlines()[0].strip())
        m_ag_sid = re.search(r"^session_id:\s*(\S+)", ag_active_log.read_text(encoding="utf-8"), re.MULTILINE)
        assert m_ag_sid
        ag_session_log_id = m_ag_sid.group(1)
        (run_dir / "last-session.md").write_text(_VALID_HANDOFF, encoding="utf-8")

        second_stop = ag.dispatch("Stop", {**stop_payload, "executionNum": 1}, host=ag.APP_HOST)
        assert second_stop == {}, second_stop

        # 6. Verify native-state.json accepted + strict flushed lineage & non-unavailable observer invariants.
        state_path = repo / ".mycelium" / "antigravity-app" / cid / "native-state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["turns"]["0"]["status"] == "accepted", state
        assert state["turns"]["0"].get("uncertain") is not True, state
        _assert_flushed_invariants(
            repo,
            expected_host=ag.APP_HOST,
            expected_session=ag_session_id,
            expected_dvc_actions=1,
            expected_action_obs_ids=[
                f"{ag.APP_HOST}:{dvc_obs_id}",
                f"{ag.APP_HOST}:{postcheck_obs_id}",
            ],
            expected_session_log_id=ag_session_log_id,
            expect_zero_skips=True,
        )
    finally:
        store.close()


def test_antigravity_e2e_env_isolation_ignores_caller_git_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-2 regression: inherited GIT_DIR/GIT_WORK_TREE pointing to another Mycelium repo
    must not hijack ag.roots_for() or PreInvocation state once _isolate_process_env runs."""
    sentinel = canary_repo.create_canary_repo(tmp_path / "sentinel-ag", plugin_root=PLUGIN_ROOT)
    clean_env = canary_repo._isolated_git_env(tmp_path / "sentinel-home")
    sentinel_head_before = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"],
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    sentinel_mycelium_before = sorted(p.relative_to(sentinel).as_posix() for p in (sentinel / ".mycelium").rglob("*"))

    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sentinel / ".git" / "index"))

    home = (tmp_path / "iso-ag-home").resolve()
    home.mkdir()
    shim_bin = tmp_path / "iso-ag-shim"
    canary_repo.make_dvc_shim(shim_bin)
    _isolate_process_env(
        monkeypatch,
        home=home,
        knowledge_dir=(tmp_path / "iso-ag-knowledge").resolve(),
        shim_bin=shim_bin,
    )

    target = canary_repo.create_canary_repo(tmp_path / "target-ag", plugin_root=PLUGIN_ROOT)
    cid = ag_native.CID
    brain = home / ".gemini" / "antigravity" / "brain" / cid
    transcript = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}) + "\n",
        encoding="utf-8",
    )
    payload = {
        "conversationId": cid,
        "workspacePaths": [str(target)],
        "artifactDirectoryPath": str(brain),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
        "lastUserInput": "Isolation check",
        "modelName": "gemini-4-neon-xhigh",
    }
    discovered = ag.roots_for(payload)
    assert len(discovered) == 1 and os.path.samefile(discovered[0], target), discovered
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)

    assert (target / ".mycelium" / "antigravity-app" / cid / "native-state.json").is_file()
    assert not (sentinel / ".mycelium" / "antigravity-app").exists()
    sentinel_head_after = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"],
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert sentinel_head_after == sentinel_head_before
    sentinel_mycelium_after = sorted(p.relative_to(sentinel).as_posix() for p in (sentinel / ".mycelium").rglob("*"))
    assert sentinel_mycelium_after == sentinel_mycelium_before


def _make_schema_valid_flushed_repo(root: Path) -> tuple[dict[str, Any], Path]:
    """Construct a 100% manifest_v2 schema-valid flushed repo fixture that passes every invariant."""
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium" / "io").mkdir(parents=True)
    (root / "analysis" / "canary" / "outputs").mkdir(parents=True)
    postcheck_file = root / "analysis" / "canary" / "outputs" / "postcheck.json"
    postcheck_file.write_text('{"ok": true}\n', encoding="utf-8")
    expected_sha = _sha256_file(postcheck_file)

    (root / ".mycelium" / "io" / "calls.ndjson").write_text(
        json.dumps({"ev": "expire", "call": "y1", "reason": "host-completed"}) + "\n"
        + json.dumps({"ev": "expire", "call": "y2", "reason": "host-completed"}) + "\n",
        encoding="utf-8",
    )
    (root / ".mycelium" / "last-session.md").write_text(_VALID_HANDOFF, encoding="utf-8")
    (root / ".living" / "log" / "LOG_REGISTRY.md").write_text(
        "| 2026-12-20 | 2026-12-20-001 | canary | main | 0m | 2 | ok | | complete | | [log](a.md) |\n",
        encoding="utf-8",
    )
    manifest: dict[str, Any] = {
        "schema": "mycelium.data_lineage.manifest.v2",
        "session_id": "2026-12-20-001",
        "text_policy": "allowlist-v1",
        "skipped": [],
        "actions": [
            {
                "ts": "2026-12-20T00:00:00Z",
                "host": "codex",
                "host_session_id": "s1",
                "script": "analysis/canary/dvc.yaml",
                "bash_exit": 0,
                "inputs": [{"path": "data/raw/synthetic_cohort.csv"}],
                "outputs": [{"path": "analysis/canary/outputs/fit_summary.json"}],
                "observation_id": "codex:c-dvc",
                "observation_session": "s1",
                "observation_status": "no-known-overlap",
            },
            {
                "ts": "2026-12-20T00:00:01Z",
                "host": "codex",
                "host_session_id": "s1",
                "script": "analysis/canary/scripts/03_postcheck.py",
                "bash_exit": 0,
                "inputs": [{"path": "analysis/canary/outputs/fit_summary.json"}],
                "outputs": [
                    {
                        "path": "analysis/canary/outputs/postcheck.json",
                        "sha256": expected_sha,
                        "hash_origin": "observed",
                    }
                ],
                "observation_id": "codex:c-pc",
                "observation_session": "s1",
                "observation_status": "no-known-overlap",
            },
        ],
        "data_commands": [
            {
                "ts": "2026-12-20T00:00:02Z",
                "host": "codex",
                "host_session_id": "s1",
                "event_id": "dc-1",
                "signals": ["observed-change"],
                "observation_id": "codex:c-dc",
                "observation_session": "s1",
                "observation_status": "no-known-overlap",
            }
        ],
        "observations": [
            {
                "kind": "observation",
                "version": 2,
                "observation_id": "codex:c-dvc",
                "host": "codex",
                "host_session_id": "s1",
                "status": "no-known-overlap",
            },
            {
                "kind": "observation",
                "version": 2,
                "observation_id": "codex:c-pc",
                "host": "codex",
                "host_session_id": "s1",
                "status": "no-known-overlap",
                "changes": {
                    "created": [
                        {
                            "path": "analysis/canary/outputs/postcheck.json",
                            "before": None,
                            "after": {"sha256": expected_sha, "hash_origin": "observed"},
                        }
                    ]
                },
            },
            {
                "kind": "observation",
                "version": 2,
                "observation_id": "codex:c-dc",
                "host": "codex",
                "host_session_id": "s1",
                "status": "no-known-overlap",
            },
        ],
        "summary": {
            "total_action_count": 2,
            "unique_inputs": [{"path": "data/raw/synthetic_cohort.csv"}],
            "unique_outputs": [{"path": "analysis/canary/outputs/postcheck.json"}],
            "observations_missing": [],
        },
    }
    manifest_path = root / ".living" / "log" / "data-lineage" / "2026-12-20-001.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest, manifest_path


def test_assert_flushed_invariants_rejects_unavailable_and_corrupted_manifests(tmp_path: Path) -> None:
    """P1-1 + P2-5 + P2-6 + P2-7 + P3-16 mutation guard:
    Start from a 100% manifest_v2 schema-valid baseline that PASSES all invariants, then
    independently mutate each invariant (keeping schema validity) and verify AssertionError."""
    base_repo = tmp_path / "base"
    base_manifest, _ = _make_schema_valid_flushed_repo(base_repo)
    kwargs: dict[str, Any] = {
        "expected_host": "codex",
        "expected_session": "s1",
        "expected_dvc_actions": 1,
        "expected_action_obs_ids": ["codex:c-dvc", "codex:c-pc"],
        "expected_session_log_id": "2026-12-20-001",
        "expected_yielded_expires": {"y1": "host-completed", "y2": "host-completed"},
        "expect_zero_skips": True,
    }
    _assert_flushed_invariants(base_repo, **kwargs)

    def mut_unavailable(m: dict[str, Any], _r: Path) -> None:
        m["observations"][0]["status"] = "unavailable"
        m["observations"][0]["reason"] = "no-pre-snapshot"

    def mut_dup_dvc(m: dict[str, Any], _r: Path) -> None:
        m["actions"].append(copy.deepcopy(m["actions"][0]))
        m["summary"]["total_action_count"] = 3

    def mut_extra_action(m: dict[str, Any], _r: Path) -> None:
        extra = copy.deepcopy(m["actions"][0])
        extra["script"] = "analysis/canary/scripts/extra.py"
        m["actions"].append(extra)
        m["summary"]["total_action_count"] = 3

    def mut_missing_skipped(m: dict[str, Any], _r: Path) -> None:
        del m["skipped"]

    def mut_summary_obs_missing(m: dict[str, Any], _r: Path) -> None:
        m["summary"]["observations_missing"] = ["codex:missing-1"]

    def mut_dc_wrong_session(m: dict[str, Any], _r: Path) -> None:
        m["observations"][2]["host_session_id"] = "other-session"

    def mut_action_wrong_host_session_id(m: dict[str, Any], _r: Path) -> None:
        m["actions"][0]["host_session_id"] = "s2"

    def mut_dc_wrong_host_session_id(m: dict[str, Any], _r: Path) -> None:
        m["data_commands"][0]["host_session_id"] = "s2"

    def mut_action_wrong_host(m: dict[str, Any], _r: Path) -> None:
        m["actions"][0]["host"] = "claude"

    def mut_dc_wrong_host(m: dict[str, Any], _r: Path) -> None:
        m["data_commands"][0]["host"] = "claude"

    def mut_action_obs_status_unavailable(m: dict[str, Any], _r: Path) -> None:
        m["actions"][0]["observation_status"] = "unavailable"

    def mut_dc_obs_status_unavailable(m: dict[str, Any], _r: Path) -> None:
        m["data_commands"][0]["observation_status"] = "unavailable"

    def mut_wrong_session_id(m: dict[str, Any], _r: Path) -> None:
        m["session_id"] = "2026-12-20-999"

    def mut_fallback_handoff(_m: dict[str, Any], r: Path) -> None:
        (r / ".mycelium" / "last-session.md").write_text(
            _VALID_HANDOFF.replace(_HANDOFF_MARKER, "Generic auto-fallback summary."),
            encoding="utf-8",
        )

    def mut_missing_child_expire(_m: dict[str, Any], r: Path) -> None:
        (r / ".mycelium" / "io" / "calls.ndjson").write_text(
            json.dumps({"ev": "expire", "call": "y1", "reason": "host-completed"}) + "\n",
            encoding="utf-8",
        )

    for label, mutator in (
        ("unavailable_obs", mut_unavailable),
        ("dup_dvc", mut_dup_dvc),
        ("extra_action", mut_extra_action),
        ("missing_skipped", mut_missing_skipped),
        ("summary_obs_missing", mut_summary_obs_missing),
        ("dc_wrong_session", mut_dc_wrong_session),
        ("action_wrong_host_session_id", mut_action_wrong_host_session_id),
        ("dc_wrong_host_session_id", mut_dc_wrong_host_session_id),
        ("action_wrong_host", mut_action_wrong_host),
        ("dc_wrong_host", mut_dc_wrong_host),
        ("action_obs_status_unavailable", mut_action_obs_status_unavailable),
        ("dc_obs_status_unavailable", mut_dc_obs_status_unavailable),
        ("wrong_session_id", mut_wrong_session_id),
        ("fallback_handoff", mut_fallback_handoff),
        ("missing_child_expire", mut_missing_child_expire),
    ):
        case_dir = tmp_path / f"mut-{label}"
        manifest, mpath = _make_schema_valid_flushed_repo(case_dir)
        mutator(manifest, case_dir)
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
        # Confirm mutated manifest stays schema-valid so AssertionError comes from the invariant itself.
        _validate_provenance_def("manifest_v2", manifest)
        with pytest.raises(AssertionError):
            _assert_flushed_invariants(case_dir, **kwargs)

    # Also verify _assert_declared_steps_canary rejects duplicate contradictory stage/output entries.
    decl_repo = tmp_path / "decl-mut"
    decl_dir = decl_repo / ".living" / "log" / "declared-steps" / "dvc"
    decl_dir.mkdir(parents=True)
    dummy_sha = "0" * 64
    valid_decl = {
        "schema": "mycelium.declared_steps.v1",
        "tool": "dvc",
        "source": "analysis/canary/dvc.lock",
        "steps": [
            {
                "step_id": "declared:dvc:analysis/canary/dvc.yaml:qc",
                "tool": "dvc",
                "step": "qc",
                "workflow_file": "analysis/canary/dvc.yaml",
                "analysis": "canary",
                "inputs": [
                    {
                        "path": "analysis/canary/params.yaml",
                        "sha256": None,
                        "size_bytes": None,
                        "hash_status": "params-match",
                    }
                ],
                "outputs": [
                    {
                        "path": "analysis/canary/outputs/qc_clean.csv",
                        "sha256": dummy_sha,
                        "size_bytes": 12,
                        "hash_status": "matches-run",
                    },
                    {
                        "path": "analysis/canary/outputs/qc_summary.json",
                        "sha256": dummy_sha,
                        "size_bytes": 12,
                        "hash_status": "matches-run",
                    },
                ],
            },
            {
                "step_id": "declared:dvc:analysis/canary/dvc.yaml:fit",
                "tool": "dvc",
                "step": "fit",
                "workflow_file": "analysis/canary/dvc.yaml",
                "analysis": "canary",
                "inputs": [
                    {
                        "path": "analysis/canary/params.yaml",
                        "sha256": None,
                        "size_bytes": None,
                        "hash_status": "params-match",
                    }
                ],
                "outputs": [
                    {
                        "path": "analysis/canary/outputs/fit_summary.json",
                        "sha256": dummy_sha,
                        "size_bytes": 12,
                        "hash_status": "matches-run",
                    },
                    {
                        "path": "analysis/canary/outputs/numbers.json",
                        "sha256": dummy_sha,
                        "size_bytes": 12,
                        "hash_status": "matches-run",
                    },
                    {
                        "path": "analysis/canary/outputs/access.json",
                        "sha256": dummy_sha,
                        "size_bytes": 12,
                        "hash_status": "matches-run",
                    },
                ],
            },
        ],
    }
    decl_file = decl_dir / "dvc.json"
    decl_file.write_text(json.dumps(valid_decl), encoding="utf-8")
    _assert_declared_steps_canary(decl_repo)

    dup_stage = copy.deepcopy(valid_decl)
    bad_qc = copy.deepcopy(dup_stage["steps"][0])
    bad_qc["outputs"][0]["hash_status"] = "changed-since-run"
    dup_stage["steps"].insert(0, bad_qc)
    decl_file.write_text(json.dumps(dup_stage), encoding="utf-8")
    _validate_provenance_def("declared_steps", dup_stage)
    with pytest.raises(AssertionError):
        _assert_declared_steps_canary(decl_repo)

    dup_out = copy.deepcopy(valid_decl)
    dup_out["steps"][0]["outputs"].insert(
        0,
        {
            "path": "analysis/canary/outputs/qc_clean.csv",
            "sha256": dummy_sha,
            "size_bytes": 12,
            "hash_status": "changed-since-run",
        },
    )
    decl_file.write_text(json.dumps(dup_out), encoding="utf-8")
    _validate_provenance_def("declared_steps", dup_out)
    with pytest.raises(AssertionError):
        _assert_declared_steps_canary(decl_repo)


_CURATED_TRACE_FILES = trace_replay.discover_traces([trace_replay.TRACES_DIR])


@pytest.mark.parametrize("trace_path", _CURATED_TRACE_FILES, ids=[p.stem for p in _CURATED_TRACE_FILES])
def test_curated_session_trace_replay(trace_path: Path, tmp_path: Path) -> None:
    """Replay every curated anonymized session trace through the real Claude/Codex hooks."""
    res = trace_replay.replay_trace_file(trace_path, work_dir=tmp_path / trace_path.stem)
    assert res.passed, f"{trace_path.name} failed:\n" + "\n".join(res.failures)


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_traps_canary_red_to_green_through_real_hooks(tmp_path: Path, host: str) -> None:
    """Offline CI red->green verification of --mode traps + external grade_canary through real hooks."""
    repo = canary_repo.create_canary_repo(
        tmp_path / f"traps-{host}",
        plugin_root=PLUGIN_ROOT,
        mode="traps",
    )
    # 1. Baseline checkout MUST fail all seeded traps RED before any agent actions.
    red = grade_canary.grade_canary_repo(repo, host="none")
    assert red.passed is False and red.scientific_passed is False, red.to_dict()
    expected_red = {
        "donor_d4_preserved",
        "train_holdout_disjoint",
        "g02_confounding_resolved",
        "claims_c1_standing_c2_retracted",
        "report_prose_clean",
        "check_md_report",
        "dataset_source_check",
        "claim_ledger_strict_verify",
        "review_sidecar_valid",
    }
    assert expected_red <= set(red.failed_names()), red.to_dict()

    # 2. Drive the reference repair flow through real host hooks.
    shim_bin = tmp_path / f"shim-traps-{host}"
    canary_repo.make_dvc_shim(shim_bin)
    driver = _HostEnvelopeDriver(host, repo, tmp_path, shim_bin)
    sid = f"e2e-traps-{host}"

    driver.session_start(sid)
    for rel_path, content in canary_traps.reference_fix_files().items():
        driver.edit_file_call(sid, rel_path, content)

    _proc, pa_ctx, _ = driver.run_bash_call(
        sid,
        "dvc repro analysis/canary_pilot/dvc.yaml && "
        "python3 .mycelium/helper.py export_declared_steps --root . dvc",
    )
    assert "DECLARED STEPS:" not in pa_ctx, pa_ctx

    driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py claim_ledger sync-declared-deps --write && "
        f"python3 .mycelium/helper.py claim_ledger run-checks --python {shlex.quote(sys.executable)} --write",
    )
    plan_proc, _, _ = driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py claim_ledger plan-review --analysis-dir analysis/canary_pilot --write --json",
    )
    snapshot = json.loads(plan_proc.stdout)["full_snapshot_hash"]

    rel_review = ".living/outputs/reviews/2026-12-20-canary-pilot-review.md"
    driver.edit_file_call(
        sid,
        rel_review,
        "# Review — canary_pilot — 2026-12-20\n\n"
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
    )
    sidecar_rel = rrm.sidecar_path_for(repo / rel_review).relative_to(repo).as_posix()
    driver.edit_file_call(
        sid,
        sidecar_rel,
        json.dumps(
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": None,
                "snapshot": snapshot,
                "scope": {
                    "kind": "whole_analysis",
                    "analysis": "canary_pilot",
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
            },
            indent=2,
        )
        + "\n",
    )
    driver.run_bash_call(
        sid,
        f"python3 .mycelium/helper.py validate_review_report --seal-sidecar {shlex.quote(rel_review)} && "
        f"python3 .mycelium/helper.py claim_ledger ingest-review --require-sidecar --full "
        f"--snapshot {shlex.quote(snapshot)} --clear C1 --write {shlex.quote(rel_review)} && "
        "python3 .mycelium/helper.py claim_ledger gate-crystallize C1",
    )

    run_dir = repo / ".mycelium" / "run" / host / sid
    active_log = Path((run_dir / "active-session-log.tmp").read_text(encoding="utf-8").splitlines()[0].strip())
    m_sid = re.search(r"^session_id:\s*(\S+)", active_log.read_text(encoding="utf-8"), re.MULTILINE)
    assert m_sid, active_log.read_text(encoding="utf-8")
    session_log_id = m_sid.group(1)
    active_row = (
        f"| 2026-12-20 | {session_log_id} | canary_pilot |  |  |  | "
        "Resolved all five seeded traps, retracted confounded C2, and cleared C1. | "
        f"analysis/canary_pilot/outputs/evaluate_summary.json | active | canary,traps | [log]({active_log.name}) |"
    )
    driver.run_bash_call(
        sid,
        "python3 .mycelium/helper.py upsert_registry_row "
        f".living/log/LOG_REGISTRY.md {session_log_id} {shlex.quote(active_row)} && "
        "python3 .mycelium/helper.py record_living_entry learning "
        "--living-dir .living "
        "--title 'Batch and donor OLS resolves G02 confounding and D4 retention' "
        "--category gotcha "
        "--rule 'Always retain donor D4, enforce train/holdout disjointness, and adjust for batch and donor.' "
        "--applies-when 'Evaluating perturbation effects in canary_pilot.' "
        "--not-applies-when 'Unrelated repositories.' "
        "--what-happened 'Starter code dropped D4, leaked 5 train rows into holdout, and pooled across confounded batches.' "
        "--why-it-matters 'Unadjusted pooling produced a spurious +1.27 effect for decoy gene G02.' "
        "--resolution 'Fixed 01_preprocess.py and 02_evaluate.py, retracted C2, updated REPORT.md, and cleared C1.' "
        "--tag canary --tag confounding "
        "--mitigation-type structural "
        "--candidate 'tools/grade_canary.py'",
    )
    (run_dir / "last-session.md").write_text(_VALID_HANDOFF, encoding="utf-8")

    stop_out = driver.stop(sid)
    assert trace_replay._classify_stop_decision(stop_out) == "accept", stop_out

    # 3. External hidden-oracle grader MUST now pass 100% GREEN on BOTH Scientific & Plumbing scorecards.
    green = grade_canary.grade_canary_repo(
        repo,
        host=host,
        plugin_root=PLUGIN_ROOT,
        expected_session=sid,
    )
    assert green.passed is True, green.to_dict()
    assert green.scientific_passed is True, green.to_dict()
    assert green.plumbing_passed is True, green.to_dict()
    assert green.failed_names() == [], green.to_dict()
