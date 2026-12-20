"""Fast unit, security, negative, and CLI tests for tools/session_trace_replay.py.

Note: The full curated multi-event trace corpus under
``skills/core/scripts/testdata/traces/`` is executed in parallel by
``skills/core/scripts/test_e2e_full_lifecycle.py`` (``pytest.mark.platform``,
xdist + 2-way macOS sharding) so sequential ``pytest -q tools`` stays fast.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import session_trace_replay as replay  # noqa: E402


TRACE_FILES = replay.discover_traces([replay.TRACES_DIR])


def test_curated_traces_exist_validate_and_are_anonymized() -> None:
    assert len(TRACE_FILES) >= 4, f"Expected >= 4 curated trace fixtures under {replay.TRACES_DIR}"
    forbidden_patterns = [
        (r"/Users/", "macOS user home path"),
        (r"/home/[A-Za-z0-9_.-]+", "Linux user home path"),
        (r"[A-Za-z]:\\\\", "Windows drive path"),
        (r"\bGSE(?!999\d+)\d{4,}\b", "non-synthetic GEO accession"),
        (r"[\w.+-]+@(?!example\.(?:org|invalid|com)\b)[\w-]+\.[\w.-]+", "non-example email"),
    ]
    for path in TRACE_FILES:
        raw = path.read_text(encoding="utf-8")
        for pat, desc in forbidden_patterns:
            assert not re.search(pat, raw), f"{path.name} leaked {desc}: matched {pat}"
        doc = json.loads(raw)
        replay.validate_trace(doc)


def test_replay_detects_violated_stop_and_codex_apply_patch_edit_work(tmp_path: Path) -> None:
    """Negative + P1-3 test: Codex apply_patch edit of a project code file earns edit-work
    credit in mycelium-activity-tracker.sh and blocks Stop when .living/ is untouched."""
    bad_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "codex-apply-patch-edit-work",
        "host": "codex",
        "repo_files": {
            "analysis/demo/mod.py": "VALUE = 1\n",
        },
        "events": [
            {"type": "session_start", "session_id": "edit-work-1", "source": "startup"},
            {
                "type": "edit",
                "session_id": "edit-work-1",
                "path": "analysis/demo/mod.py",
                "content": "VALUE = 2\n",
            },
            {"type": "stop", "session_id": "edit-work-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "edit-work-1", "index": 0, "decision": "accept"}],
        },
    }
    res = replay.replay_trace_dict(bad_doc, work_dir=tmp_path / "edit-work")
    assert not res.passed
    assert any("expected 'accept', got 'block'" in f for f in res.failures), res.failures


def test_forbid_helper_skips_fails_and_positive_skip_only_manifest_passes(tmp_path: Path) -> None:
    """P1-1 + P2-5 test:
    1. A skipped `.mycelium/helper.py` command fails `forbid_helper_skips` even after
       `allowlist-v1` redacts `bash_cmd` to `<v>`.
    2. A legitimate skip-only manifest (1 skip, 0 actions, 0 joined observations) passes
       when `forbid_helper_skips` is not violated."""
    skip_only_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "skip-only-positive",
        "host": "codex",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "skiponly-1", "source": "startup"},
            {
                "type": "bash",
                "session_id": "skiponly-1",
                "command": "python3 \"$UNSET_USER_DIR/script.py\" || true",
                "expect_exit": 0,
            },
            {
                "type": "edit",
                "session_id": "skiponly-1",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] Skip-only probe\n- **Rule**: ok\n",
            },
            {"type": "write_handoff", "session_id": "skiponly-1"},
            {"type": "stop", "session_id": "skiponly-1", "retry": False},
        ],
        "expectations": {
            "expected_manifest_count": 1,
            "max_skips": 1,
            "required_skip_reasons": ["script-unreadable"],
            "required_skip_details": ["unresolved-variable"],
            "forbid_helper_skips": True,
            "require_zero_inline_note_hashes": True,
        },
    }
    pos = replay.replay_trace_dict(skip_only_doc, work_dir=tmp_path / "skip-only-ok")
    assert pos.passed, pos.failures

    helper_skip_doc = json.loads(json.dumps(skip_only_doc))
    helper_skip_doc["name"] = "helper-skip-negative"
    helper_skip_doc["events"][1]["command"] = "python3 \"$UNSET_HELPER_ROOT/.mycelium/helper.py\" || true"
    neg = replay.replay_trace_dict(helper_skip_doc, work_dir=tmp_path / "hskip")
    assert not neg.passed
    assert any("unexpected skips on .mycelium/helper.py" in f for f in neg.failures), neg.failures


def test_codex_yielded_without_completion_stays_open_at_stop(tmp_path: Path) -> None:
    """P2-7 negative control: a Codex yielded call whose rollout has NO item_completed
    must remain open across Stop (and therefore fail `require_io_open_empty`)."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "codex-uncompleted-yield",
        "host": "codex",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "open-1", "source": "startup"},
            {
                "type": "bash",
                "session_id": "open-1",
                "command": "echo still-running-probe",
                "skip_post_tool_use": True,
                "codex_item_completed": False,
            },
            {"type": "stop", "session_id": "open-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "open-1", "index": 0, "decision": "accept"}],
            "require_io_open_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=tmp_path / "open-yield")
    assert not res.passed
    assert any("lingering io/open/ markers" in f for f in res.failures), res.failures


def test_codex_subagent_yielded_without_task_complete_stays_open_at_stop(tmp_path: Path) -> None:
    """P2-7 child-specific negative control: a Codex subagent yielded call whose child
    rollout has item_completed WITHOUT task_complete (mark_idle=False) must remain open
    across main Stop and fail both require_io_open_empty and require_yielded_expired_reasons."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "codex-subagent-not-idle",
        "host": "codex",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "child-open-1", "source": "startup"},
            {
                "type": "bash",
                "session_id": "child-open-1",
                "command": "echo main-yielded-ok",
                "skip_post_tool_use": True,
            },
            {
                "type": "bash",
                "session_id": "child-open-1",
                "agent_id": "sub-not-idle-1",
                "agent_type": "research",
                "command": "echo child-yielded-still-active",
                "skip_post_tool_use": True,
            },
            {
                "type": "deliver_codex_completions",
                "session_id": "child-open-1",
                "agent_id": "sub-not-idle-1",
                "mark_idle": False,
            },
            {"type": "stop", "session_id": "child-open-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "child-open-1", "index": 0, "decision": "accept"}],
            "require_io_open_empty": True,
            "require_yielded_expired_reasons": ["host-completed"],
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=tmp_path / "child-not-idle")
    assert not res.passed
    joined = "\n".join(res.failures)
    assert "lingering io/open/ markers" in joined, joined
    assert "expected exactly 1 expire record, found 0" in joined, joined


def test_replay_git_isolation_and_occupied_symlink_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1 + P1-2 + P1-3 regression:
    - Inherited GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE never touches a caller sentinel repo.
    - Existing work_dir/repo, transcripts, codex-home, or symlinked destinations are refused.
    - Pre-existing top-level transcript files in work_dir are never truncated."""
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    clean_env = replay._isolated_base_env(tmp_path / "sentinel-home")
    subprocess.run(["git", "init", "-q", "-b", "main", str(sentinel)], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "config", "user.email", "orig@example.invalid"], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "config", "user.name", "Original"], env=clean_env, check=True)
    (sentinel / "file.txt").write_text("keep\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sentinel), "add", "file.txt"], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "commit", "-q", "-m", "init"], env=clean_env, check=True)
    head_before = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()

    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sentinel / ".git" / "index"))

    mini_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "minimal",
        "host": "claude",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "iso-1", "source": "startup"},
            {"type": "read", "session_id": "iso-1", "path": ".living/INDEX.md"},
            {"type": "stop", "session_id": "iso-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "iso-1", "index": 0, "decision": "accept"}],
        },
    }
    work = tmp_path / "iso-work"
    work.mkdir()
    # Pre-existing unrelated file matching old predictable Claude transcript name must survive untouched.
    bystander = work / "claude-iso-1-transcript.jsonl"
    bystander.write_text("do-not-truncate\n", encoding="utf-8")
    res = replay.replay_trace_dict(mini_doc, work_dir=work)
    assert res.passed, res.failures
    assert bystander.read_text(encoding="utf-8") == "do-not-truncate\n"
    assert (work / "transcripts" / "claude-iso-1-transcript.jsonl").is_file()
    head_after = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert head_after == head_before

    # Reusing the same work_dir (occupied repo/) must be refused.
    with pytest.raises(ValueError, match="occupied or symlinked"):
        replay.replay_trace_dict(mini_doc, work_dir=work)

    # Symlinked work_dir, work_dir/repo, work_dir/transcripts, or work_dir/codex-home must be refused.
    link_work = tmp_path / "link-work"
    link_work.symlink_to(tmp_path / "sentinel")
    with pytest.raises(ValueError, match="symlink"):
        replay.replay_trace_dict(mini_doc, work_dir=link_work)

    sym_repo_parent = tmp_path / "sym-repo-parent"
    sym_repo_parent.mkdir()
    (sym_repo_parent / "repo").symlink_to(sentinel)
    with pytest.raises(ValueError, match="occupied or symlinked"):
        replay.replay_trace_dict(mini_doc, work_dir=sym_repo_parent)

    sym_transcripts_parent = tmp_path / "sym-transcripts-parent"
    sym_transcripts_parent.mkdir()
    (sym_transcripts_parent / "transcripts").symlink_to(sentinel)
    with pytest.raises(ValueError, match="occupied or symlinked"):
        replay.replay_trace_dict(mini_doc, work_dir=sym_transcripts_parent)

    codex_mini = json.loads(json.dumps(mini_doc))
    codex_mini["host"] = "codex"
    sym_codex_parent = tmp_path / "sym-codex-parent"
    sym_codex_parent.mkdir()
    (sym_codex_parent / "codex-home").symlink_to(sentinel)
    with pytest.raises(ValueError, match="occupied or symlinked"):
        replay.replay_trace_dict(codex_mini, work_dir=sym_codex_parent)
    assert not (sentinel / "sessions").exists()


def test_trace_custom_gitignore_never_tracks_machine_local_settings(tmp_path: Path) -> None:
    """P2-10 regression: a trace supplying its own .gitignore (both minimal and canary)
    must still keep .claude/settings.local.json and .dvc/config.local untracked."""
    for idx, use_canary in enumerate((False, True)):
        doc = {
            "schema_version": replay.SCHEMA_VERSION,
            "name": f"custom-ig-{idx}",
            "host": "claude",
            "use_canary_repo": use_canary,
            "dvc_enabled": use_canary,
            "repo_files": {
                ".gitignore": "*.tmp\n",
            },
            "events": [
                {"type": "session_start", "session_id": f"ig-{idx}", "source": "startup"},
                {"type": "read", "session_id": f"ig-{idx}", "path": ".living/INDEX.md"},
                {"type": "stop", "session_id": f"ig-{idx}", "retry": False},
            ],
            "expectations": {
                "stop_decisions": [{"session_id": f"ig-{idx}", "index": 0, "decision": "accept"}],
            },
        }
        work = tmp_path / f"ig-work-{idx}"
        res = replay.replay_trace_dict(doc, work_dir=work)
        assert res.passed, res.failures
        tracked = subprocess.run(
            ["git", "-C", str(work / "repo"), "ls-files"],
            env=replay._isolated_base_env(tmp_path / f"git-home-{idx}"),
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert ".claude/settings.local.json" not in tracked, tracked
        assert ".dvc/config.local" not in tracked, tracked
        ig_lines = (work / "repo" / ".gitignore").read_text(encoding="utf-8").splitlines()
        assert ".claude/settings.local.json" in ig_lines
        assert ".dvc/config.local" in ig_lines


def test_replay_handles_relative_work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-5 test: passing a relative work_dir resolves paths cleanly before invoking hooks."""
    monkeypatch.chdir(tmp_path)
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "relative-work-dir",
        "host": "claude",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "rel-1", "source": "startup"},
            {"type": "read", "session_id": "rel-1", "path": ".living/INDEX.md"},
            {"type": "stop", "session_id": "rel-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "rel-1", "index": 0, "decision": "accept"}],
            "require_io_notes_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=Path("nested/rel-replay"))
    assert res.passed, res.failures


def test_evaluate_expectations_rejects_invalid_stop_decision_and_unavailable_obs(tmp_path: Path) -> None:
    """P2-5 + P2-6 + P2-7 + P2-9 + P3-16 + Round-3 P2-4/P2-6 unit test:
    - explicit {"decision": None}, continuation-bearing hookSpecificOutput, non-object JSON
      (null, []), and unreferenced invalid Stop decisions fail unconditionally
    - summary.observations_missing, action/data_command conflicting host_session_id/host,
      and missing per-call yielded expiry records all fail
    - duplicate/extra declared stages and outputs fail."""
    assert replay.parse_stop_output("") == ({}, "accept")
    assert replay.parse_stop_output(json.dumps({"systemMessage": "ok"}))[1] == "accept"
    assert replay.parse_stop_output(json.dumps({"decision": "approve"}))[1] == "accept"
    assert replay.parse_stop_output(json.dumps({"decision": "block", "reason": "x"}))[1] == "block"
    assert replay.parse_stop_output(json.dumps({"decision": None}))[1] == "invalid:None"
    assert replay.parse_stop_output(json.dumps({"decision": "continue"}))[1] == "invalid:'continue'"
    assert replay.parse_stop_output("null")[1] == "invalid:non-object:NoneType"
    assert replay.parse_stop_output("[]")[1] == "invalid:non-object:list"
    assert replay.parse_stop_output("{not-json")[1] == "invalid:malformed-json"
    cont_resp = json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "A lineage gap"}})
    assert replay.parse_stop_output(cont_resp)[1].startswith("invalid:continuation-or-unexpected-accept-keys")

    fake_repo = tmp_path / "fake-repo"
    dl = fake_repo / ".living" / "log" / "data-lineage"
    dl.mkdir(parents=True)
    decl_dir = fake_repo / ".living" / "log" / "declared-steps" / "dvc"
    decl_dir.mkdir(parents=True)
    io_dir = fake_repo / ".mycelium" / "io"
    io_dir.mkdir(parents=True)
    # Only c1 expired; c2 missing expire record.
    (io_dir / "calls.ndjson").write_text(
        json.dumps({"ev": "expire", "call": "c1", "reason": "host-completed"}) + "\n",
        encoding="utf-8",
    )

    bad_manifest = {
        "schema": "mycelium.data_lineage.manifest.v2",
        "session_id": "2026-12-20-001",
        "actions": [
            {
                "ts": "2026-12-20T00:00:00Z",
                "host": "codex",
                "host_session_id": "s2",  # conflicting with expected s1
                "script": "run.py",
                "inputs": [],
                "outputs": [],
                "observation_id": "codex:c1",
                "observation_session": "s1",
                "observation_status": "unavailable",
            }
        ],
        "data_commands": [
            {
                "ts": "2026-12-20T00:00:01Z",
                "host": "claude",  # conflicting with expected codex
                "host_session_id": "s2",  # conflicting with expected s1
                "event_id": "dc1",
                "signals": ["observed-change"],
                "observation_id": "codex:dc1",
                "observation_session": "s1",
                "observation_status": "unavailable",
            }
        ],
        "observations": [
            {
                "kind": "observation",
                "observation_id": "codex:c1",
                "host": "codex",
                "host_session_id": "s1",
                "status": "unavailable",
                "reason": "no-pre-snapshot",
            },
            {
                "kind": "observation",
                "observation_id": "codex:dc1",
                "host": "codex",
                "host_session_id": "other-session",
                "status": "no-known-overlap",
            },
        ],
        "summary": {"observations_missing": ["codex:missing-1"]},
        # intentionally missing 'skipped'
    }
    (dl / "2026-12-20-001.json").write_text(json.dumps(bad_manifest), encoding="utf-8")

    dummy_sha = "0" * 64
    bad_decl = {
        "schema": "mycelium.declared_steps.v1",
        "tool": "dvc",
        "source": "dvc.lock",
        "steps": [
            {
                "step_id": "declared:dvc:dvc.yaml:qc",
                "tool": "dvc",
                "step": "qc",
                "workflow_file": "dvc.yaml",
                "analysis": "canary",
                "inputs": [],
                "outputs": [
                    {"path": "out.csv", "sha256": dummy_sha, "size_bytes": 12, "hash_status": "changed-since-run"},
                    {"path": "out.csv", "sha256": dummy_sha, "size_bytes": 12, "hash_status": "matches-run"},
                    {"path": "unexpected.csv", "sha256": dummy_sha, "size_bytes": 12, "hash_status": "matches-run"},
                ],
            },
            {
                "step_id": "declared:dvc:dvc.yaml:qc",
                "tool": "dvc",
                "step": "qc",
                "workflow_file": "dvc.yaml",
                "analysis": "canary",
                "inputs": [],
                "outputs": [{"path": "out.csv", "sha256": dummy_sha, "size_bytes": 12, "hash_status": "matches-run"}],
            },
            {
                "step_id": "declared:dvc:dvc.yaml:extra",
                "tool": "dvc",
                "step": "extra",
                "workflow_file": "dvc.yaml",
                "analysis": "canary",
                "inputs": [],
                "outputs": [],
            },
        ],
    }
    (decl_dir / "dvc.json").write_text(json.dumps(bad_decl), encoding="utf-8")

    driver = SimpleNamespace(
        host="codex",
        started_sessions=["s1"],
        declared_steps_reminders=0,
        post_action_protocols=0,
        stop_results={
            "s1": [{"decision": None}],
            "unreferenced": [{"decision": "continue"}],
            "cont": [{"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "gap"}}],
        },
        had_observed_call=True,
        helper_observation_ids=set(),
        yielded_call_ids=["c1", "c2"],
        session_log_ids={"s1": "2026-12-20-001"},
        log_id_to_host_session={"2026-12-20-001": "s1"},
    )
    failures, _ = replay._evaluate_expectations(
        fake_repo,
        driver,  # type: ignore[arg-type]
        {
            "expected_manifest_count": 1,
            "require_observations_non_unavailable": True,
            "require_yielded_expired_reasons": ["host-completed"],
            "required_declared_stages": {"qc": {"outputs": ["out.csv"]}},
        },
    )
    joined = "\n".join(failures)
    assert "invalid:None" in joined, joined
    assert "invalid:'continue'" in joined, joined
    assert "hookSpecificOutput" in joined, joined
    assert "missing explicit 'skipped' list" in joined, joined
    assert "summary.observations_missing invalid or non-empty" in joined, joined
    assert "action[0] ('run.py') host_session_id='s2' != expected 's1'" in joined, joined
    assert "action[0] ('run.py') has event-level observation_status='unavailable'" in joined, joined
    assert "data_command[0] host='claude' != expected 'codex'" in joined, joined
    assert "data_command[0] host_session_id='s2' != expected 's1'" in joined, joined
    assert "data_command[0] has event-level observation_status='unavailable'" in joined, joined
    assert "unavailable observation" in joined, joined
    assert "host_session_id='other-session' != expected 's1'" in joined, joined
    assert "data_command[0] missing linked observation for session 's1'" in joined, joined
    assert "yielded call 'c2' expected exactly 1 expire record, found 0" in joined, joined
    assert "duplicate declared stage 'qc'" in joined, joined
    assert "contains duplicate output paths" in joined, joined
    assert "unexpected extra declared stage(s): ['extra']" in joined, joined
    assert "unexpected extra output(s): ['unexpected.csv']" in joined, joined


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_replay_accepts_data_only_session_on_claude_and_codex(tmp_path: Path, host: str) -> None:
    """Round-3 P2-3 regression: an idle turn that only touches data produces a canonical
    data-commands-<host>-<sid>-<event_id> manifest and must validate cleanly on both hosts."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": f"data-only-{host}",
        "host": host,
        "repo_files": {"data/raw/x.csv": "id,val\n1,42\n"},
        "events": [
            {"type": "session_start", "session_id": f"do-{host}-1", "source": "startup"},
            {"type": "bash", "session_id": f"do-{host}-1", "command": "head -n 2 data/raw/x.csv"},
            {"type": "stop", "session_id": f"do-{host}-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": f"do-{host}-1", "index": 0, "decision": "accept"}],
            "expected_manifest_count": 1,
            "require_observations_non_unavailable": True,
            "require_io_notes_empty": True,
            "require_io_open_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=tmp_path / f"data-only-{host}")
    assert res.passed, res.failures


def test_replay_accepts_two_completed_sessions_in_registry(tmp_path: Path) -> None:
    """Round-3 P2-5 regression: replaying two distinct completed sessions in one repo
    finalizes two distinct LOG_REGISTRY.md rows and must pass require_completed_registry."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "two-completed-sessions",
        "host": "codex",
        "repo_files": {
            "data/raw/sample.csv": "id,score\n1,2.0\n",
            "analysis/demo/postcheck.py": (
                "from pathlib import Path\n"
                "Path('analysis/demo/out.txt').write_text(Path('data/raw/sample.csv').read_text())\n"
            ),
        },
        "events": [
            {"type": "session_start", "session_id": "multi-1", "source": "startup"},
            {"type": "bash", "session_id": "multi-1", "command": "python3 analysis/demo/postcheck.py"},
            {
                "type": "edit",
                "session_id": "multi-1",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] First session note\n- **Rule**: first\n",
            },
            {"type": "write_handoff", "session_id": "multi-1"},
            {"type": "stop", "session_id": "multi-1", "retry": False},
            {"type": "session_start", "session_id": "multi-2", "source": "startup"},
            {"type": "bash", "session_id": "multi-2", "command": "python3 analysis/demo/postcheck.py"},
            {
                "type": "edit",
                "session_id": "multi-2",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] Second session note\n- **Rule**: second\n",
            },
            {"type": "write_handoff", "session_id": "multi-2"},
            {"type": "stop", "session_id": "multi-2", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [
                {"session_id": "multi-1", "index": 0, "decision": "accept"},
                {"session_id": "multi-2", "index": 0, "decision": "accept"},
            ],
            "expected_manifest_count": 2,
            "require_observations_non_unavailable": True,
            "require_completed_registry": True,
            "require_io_notes_empty": True,
            "require_io_open_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=tmp_path / "two-sessions")
    assert res.passed, res.failures


def test_replay_tracks_two_completed_edit_only_turns_sharing_one_host_session_id(tmp_path: Path) -> None:
    """Round-4 P2-2 regression: two accepted edit-only turns sharing one host session_id
    finalize two distinct session logs and must both be tracked in require_completed_registry."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "two-turns-same-host-sid",
        "host": "codex",
        "repo_files": {"analysis/demo/mod.py": "X = 1\n"},
        "events": [
            {"type": "session_start", "session_id": "shared-1", "source": "startup"},
            {"type": "edit", "session_id": "shared-1", "path": "analysis/demo/mod.py", "content": "X = 2\n"},
            {
                "type": "edit",
                "session_id": "shared-1",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] Turn 1 note\n- **Rule**: turn 1\n",
            },
            {"type": "write_handoff", "session_id": "shared-1"},
            {"type": "stop", "session_id": "shared-1", "retry": False},
            {"type": "edit", "session_id": "shared-1", "path": "analysis/demo/mod.py", "content": "X = 3\n"},
            {
                "type": "edit",
                "session_id": "shared-1",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] Turn 2 note\n- **Rule**: turn 2\n",
            },
            {"type": "write_handoff", "session_id": "shared-1"},
            {"type": "stop", "session_id": "shared-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [
                {"session_id": "shared-1", "index": 0, "decision": "accept"},
                {"session_id": "shared-1", "index": 1, "decision": "accept"},
            ],
            "expected_manifest_count": 0,
            "require_completed_registry": True,
            "require_io_notes_empty": True,
            "require_io_open_empty": True,
        },
    }
    work = tmp_path / "same-sid-two-turns"
    res = replay.replay_trace_dict(doc, work_dir=work)
    assert res.passed, res.failures
    reg_text = (work / "repo" / ".living" / "log" / "LOG_REGISTRY.md").read_text(encoding="utf-8")
    assert reg_text.count("| complete |") == 2, reg_text


def test_cli_sanitizes_timeout_and_schema_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """P2-11 regression: TimeoutExpired and jsonschema errors must never leak raw command text or records."""
    secret = "SECRET_CMD_TOKEN_98765"
    trace_file = tmp_path / "timeout_trace.json"
    trace_file.write_text(
        json.dumps(
            {
                "schema_version": replay.SCHEMA_VERSION,
                "name": "timeout-probe",
                "host": "claude",
                "repo_files": {},
                "events": [
                    {"type": "session_start", "session_id": "t1", "source": "startup"},
                    {"type": "bash", "session_id": "t1", "command": f"echo {secret}"},
                ],
                "expectations": {"require_io_notes_empty": True},
            }
        ),
        encoding="utf-8",
    )

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1] == "-c" and secret in cmd[2]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = replay.main(["--json", str(trace_file)])
    assert rc == 1
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    rows = json.loads(captured.out)
    assert rows[0]["passed"] is False
    assert any("timed out" in f for f in rows[0]["failures"]), rows[0]["failures"]

    # Also verify _format_schema_error omits str(exc) record dumps.
    class FakeSchemaErr(Exception):
        absolute_path = ["observations", 0]
        validator = "required"

        def __str__(self) -> str:
            return f"SUPER_SECRET_RECORD_DUMP {secret}"

    formatted = replay._format_schema_error(FakeSchemaErr())
    assert formatted == "validator='required' at observations.0"
    assert secret not in formatted


@pytest.mark.parametrize(
    "mutator,match",
    [
        (lambda d: d.update({"schema_version": "wrong/0"}), "Unsupported schema_version"),
        (lambda d: d.update({"host": "unknown-host"}), "Unsupported host"),
        (lambda d: d.update({"expectation": {}}), "Unknown top-level key"),
        (lambda d: d.update({"expectations": {}}), "non-empty object"),
        (lambda d: d["repo_files"].update({"../escape.py": "x"}), "path traversal"),
        (lambda d: d["repo_files"].update({"/abs.py": "x"}), "safe relative path"),
        (lambda d: d["events"][0].update({"session_id": "../escape"}), "invalid session_id"),
        (lambda d: d["events"][0].update({"session_id": "/abs/sid"}), "invalid session_id"),
        (lambda d: d["events"].append({"type": "stop", "session_id": "s1", "retry": "false"}), "must be a boolean"),
        (lambda d: d["events"].append({"type": "edit", "session_id": "s1", "path": "a.py", "content": 123}), "must be a string"),
        (lambda d: d["events"].append({"type": "write_handoff", "session_id": "s1", "content": 123}), "must be a string"),
        (lambda d: d["expectations"].update({"bogus_key": True}), "Unknown expectation key"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": -1, "decision": "accept"}]}), "non-negative int"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": 0, "decision": "maybe"}]}), "accept.*block"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": 0, "decision": "block", "require_helper_comand": True}]}), "unknown key"),
        (lambda d: d["events"].append({"type": "bogus", "session_id": "s1"}), "unsupported"),
    ],
)
def test_validate_trace_rejects_malformed_specs(mutator, match: str) -> None:
    base = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "valid",
        "host": "codex",
        "repo_files": {},
        "events": [{"type": "session_start", "session_id": "s1"}],
        "expectations": {"require_io_notes_empty": True},
    }
    mutator(base)
    with pytest.raises(replay.TraceValidationError, match=match):
        replay.validate_trace(base)


def test_cli_json_output_on_single_trace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mini = tmp_path / "mini_trace.json"
    mini.write_text(
        json.dumps(
            {
                "schema_version": replay.SCHEMA_VERSION,
                "name": "mini-cli-trace",
                "host": "claude",
                "repo_files": {},
                "events": [
                    {"type": "session_start", "session_id": "cli-1", "source": "startup"},
                    {"type": "read", "session_id": "cli-1", "path": ".living/INDEX.md"},
                    {"type": "stop", "session_id": "cli-1", "retry": False},
                ],
                "expectations": {
                    "stop_decisions": [{"session_id": "cli-1", "index": 0, "decision": "accept"}],
                    "require_io_notes_empty": True,
                },
            }
        ),
        encoding="utf-8",
    )
    rc = replay.main(["--json", str(mini)])
    assert rc == 0
    captured = capsys.readouterr()
    rows = json.loads(captured.out)
    assert len(rows) == 1
    assert rows[0]["passed"] is True
    assert rows[0]["name"] == "mini-cli-trace"
