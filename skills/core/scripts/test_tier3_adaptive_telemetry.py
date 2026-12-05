"""Tests for Phase 3: Antigravity edit-attribution parity, auto-lint Stop summary,
adaptive health scorecard, and bold-tag / hardening-queue hygiene.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
_HOOKS_DIR = _SCRIPT_DIR.parent / "hooks"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import adaptive_health as ah  # noqa: E402
import auto_lint as al  # noqa: E402
import detect_recurrence as dr  # noqa: E402
import generate_index as gi  # noqa: E402
import hardening_queue as hq  # noqa: E402
import recall_attribution as ra  # noqa: E402


def _load_ag():
    spec = importlib.util.spec_from_file_location(
        "antigravity_hooks", _SCRIPT_DIR / "antigravity_hooks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
    )
    (repo / ".living").mkdir()
    (repo / ".mycelium").mkdir()
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True
    )
    return repo


def _install_fake_scilintr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Install a hermetic fake scilintr CLI stub for CI runners lacking scilintr."""
    stub = tmp_path / "fake_scilintr.py"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "target = pathlib.Path(sys.argv[-1])\n"
        "lines = target.read_text(encoding='utf-8').splitlines()\n"
        "hits = []\n"
        "for idx, ln in enumerate(lines, 1):\n"
        "    win = lines[max(0, idx - 5):idx]\n"
        "    if any('# ANALYSIS_OK[' in w for w in win):\n"
        "        continue\n"
        "    if 'except Exception:' in ln:\n"
        "        hits.append(f'{target}:{idx}:1: [broad-exception] broad except Exception')\n"
        "    elif 'pd.merge(' in ln and 'validate=' not in ln:\n"
        "        hits.append(f'{target}:{idx}:1: [unchecked-merge] pd.merge missing validate')\n"
        "for h in hits:\n"
        "    print(h)\n"
        "sys.exit(1 if hits else 0)\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(stub))
    return stub


def _setup_antigravity_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ag = _load_ag()
    cid = "b0000000-0000-4000-8000-000000000002"
    repo = _init_repo(tmp_path, "ag_repo")
    script = repo / "nan_fix.py"
    script.write_text("weights = [float('nan')]\n", encoding="utf-8")

    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Filter NaN weights\n"
        "- **Rule:** Filter NaN weights before computing weighted means; otherwise `ValueError: Input contains NaN weights`.\n"
        "- **Tags:** scipy, crash\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "0")

    brain = tmp_path / "home/.gemini/antigravity-ide/brain" / cid
    logs = brain / ".system_generated/logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    payload = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(brain),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
        "modelName": "gemini-3.8-flash-high",
    }

    def fake_run_hook(name, data, root, plugin, **_kw):
        if name == "mycelium-health.sh":
            return {"hookSpecificOutput": {"additionalContext": "NATIVE-START"}}
        return {}

    monkeypatch.setattr(ag, "run_hook", fake_run_hook)
    return ag, cid, repo, transcript, payload, script


def _append_step(transcript: Path, **rec) -> None:
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


# ---------------------------------------------------------------------------
# Phase 3A: Antigravity edit-attribution parity
# ---------------------------------------------------------------------------


def test_antigravity_real_edit_then_passing_rerun_earns_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail -> PreToolUse edit + file change -> PreToolUse rerun + output -> credit=1."""
    ag, cid, repo, transcript, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    cmd = "pytest tests/test_nan_weights.py"

    ag.dispatch("PreInvocation", dict(p, lastUserInput="fix the nan weights test"))
    _append_step(
        transcript,
        step_index=1,
        source="MODEL",
        type="RUN_COMMAND",
        status="ERROR",
        exit_code=1,
        command=cmd,
        error="ValueError: Input contains NaN weights",
    )
    # Failure reaches active recall and creates .pending-recovery sentinel.
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=2, lastUserInput="fix the nan weights test"))
    assert (repo / ".mycelium" / ".pending-recovery").is_file()

    # Model prepares to edit nan_fix.py -> PreToolUse snaps original file digest.
    observed = ag._pre_tool_use(
        {
            **p,
            "stepIdx": 2,
            "toolCall": {
                "name": "replace_file_content",
                "args": {"TargetFile": str(script)},
            },
        },
        ag.HOST,
        time.monotonic() + 2.0,
    )
    assert observed, "PreToolUse must observe edit step on active turn"
    script.write_text("weights = [1.0, 2.0]\n", encoding="utf-8")
    _append_step(transcript, step_index=2, source="MODEL", type="CODE_ACTION", status="DONE")

    # Model re-runs the exact failed command -> PreToolUse freezes pre_run_change=True.
    ag._pre_tool_use(
        {
            **p,
            "stepIdx": 3,
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": cmd, "Cwd": str(repo)},
            },
        },
        ag.HOST,
        time.monotonic() + 2.0,
    )
    _append_step(
        transcript,
        step_index=3,
        source="MODEL",
        type="RUN_COMMAND",
        status="DONE",
        exit_code=0,
        command=cmd,
        output="1 passed in 0.14s\n",
    )
    ag.dispatch(
        "Stop",
        dict(p, initialNumSteps=4, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0),
    )

    ledger = ra.load_ledger(repo)["entries"]
    assert ledger, "ledger must be populated"
    resolved_total = sum(e.get("verified_crash_resolved", 0) for e in ledger.values())
    assert resolved_total == 1, f"expected verified_crash_resolved==1, got {ledger}"
    assert all(e.get("post_injection_error", 0) == 0 for e in ledger.values())


@pytest.mark.parametrize(
    "case",
    ["no_edit_plain_retry", "noop_same_content_edit", "missing_test_output"],
)
def test_antigravity_credit_negative_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Antigravity must never award credit without both a real change and valid pass output."""
    ag, cid, repo, transcript, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    cmd = "pytest tests/test_nan_weights.py"

    ag.dispatch("PreInvocation", dict(p, lastUserInput="fix the nan weights test"))
    _append_step(
        transcript,
        step_index=1,
        source="MODEL",
        type="RUN_COMMAND",
        status="ERROR",
        exit_code=1,
        command=cmd,
        error="ValueError: Input contains NaN weights",
    )
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=2, lastUserInput="fix the nan weights test"))

    if case == "noop_same_content_edit":
        ag._pre_tool_use(
            {
                **p,
                "stepIdx": 2,
                "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(script)}},
            },
            ag.HOST,
            time.monotonic() + 2.0,
        )
        # Re-write identical bytes (no real change).
        script.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    elif case == "missing_test_output":
        ag._pre_tool_use(
            {
                **p,
                "stepIdx": 2,
                "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(script)}},
            },
            ag.HOST,
            time.monotonic() + 2.0,
        )
        script.write_text("weights = [1.0]\n", encoding="utf-8")

    ag._pre_tool_use(
        {
            **p,
            "stepIdx": 3,
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(repo)}},
        },
        ag.HOST,
        time.monotonic() + 2.0,
    )
    rerun = {
        "step_index": 3,
        "source": "MODEL",
        "type": "RUN_COMMAND",
        "status": "DONE",
        "exit_code": 0,
        "command": cmd,
    }
    if case != "missing_test_output":
        rerun["output"] = "1 passed in 0.10s\n"
    _append_step(transcript, **rerun)

    ag.dispatch(
        "Stop",
        dict(p, initialNumSteps=4, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0),
    )
    ledger = ra.load_ledger(repo)["entries"]
    assert sum(e.get("verified_crash_resolved", 0) for e in ledger.values()) == 0


# ---------------------------------------------------------------------------
# Phase 3B (part 1): Auto-lint Stop summary & telemetry
# ---------------------------------------------------------------------------


def _seed_lint_state(
    repo: Path, session_id: str, relpath: str, findings: list[dict]
) -> Path:
    sdir = repo / ".mycelium" / "sessions" / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    sp = sdir / "auto-lint-state.json"
    sp.write_text(
        json.dumps(
            {
                "files": {
                    relpath: {
                        "active_findings": findings,
                        "emitted_keys": [
                            [f["rule"], f["line"], f["line_hash"]] for f in findings
                        ],
                    }
                },
                "updated_at": "2026-12-03T00:00:00+00:00",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return sp


def test_auto_lint_stop_summary_logs_once_and_resets_on_reedit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stop re-lints before ruling; without a linter it records lint_unmeasured instead.
    _install_fake_scilintr(tmp_path, monkeypatch)
    repo = _init_repo(tmp_path)
    (repo / "analysis.py").write_text("try:\n    pass\nexcept Exception:\n    pass\n")
    findings = [
        {
            "line": 3,
            "rule": "broad-exception",
            "msg": "broad except Exception",
            "line_hash": "abc123",
        }
    ]
    sid = "sess-stop-1"
    _seed_lint_state(repo, sid, "analysis.py", findings)

    res1 = al.record_stop_summary(repo, sid, max_chars=350)
    assert res1["status"] == "unresolved"
    assert res1["unresolved_count"] == 1
    assert "MYCELIUM AUTO-LINT SUMMARY:" in res1["summary_line"]
    assert "broad-exception x1" in res1["summary_line"]
    assert "analysis.py:3" in res1["summary_line"]
    assert len(res1["summary_line"]) <= 350

    events_path = repo / ".mycelium" / "sessions" / sid / "auto-lint-events.jsonl"
    events = [json.loads(ln) for ln in events_path.read_text().splitlines() if ln.strip()]
    assert [e["event"] for e in events] == ["unresolved_at_stop"]

    # Repeated Stop without a new edit must not double-log or re-emit.
    res2 = al.record_stop_summary(repo, sid, max_chars=350)
    assert res2["status"] == "clean"
    assert res2["summary_line"] == ""
    assert len(events_path.read_text().splitlines()) == 1

    # A deleted file is not reported unresolved; the gap is recorded instead.
    (repo / "analysis.py").unlink()
    _seed_lint_state(repo, "sess-deleted", "analysis.py", findings)
    res_del = al.record_stop_summary(repo, "sess-deleted")
    assert res_del["unresolved_count"] == 0
    del_events = [
        json.loads(ln)
        for ln in (repo / ".mycelium" / "sessions" / "sess-deleted" / "auto-lint-events.jsonl")
        .read_text()
        .splitlines()
        if ln.strip()
    ]
    assert [(e["event"], e["reason"]) for e in del_events] == [("lint_unmeasured", "file_missing")]

    # Stop hook script surfaces summary cleanly without blocking.
    sid2 = "sess-stop-hook"
    (repo / "analysis2.py").write_text("try:\n    pass\nexcept Exception:\n    pass\n")
    _seed_lint_state(repo, sid2, "analysis2.py", findings)
    hook_env = {**os.environ, "MYCELIUM_AUTO_LINT": "1", "MYCELIUM_HARDENING_QUEUE": "0"}
    subprocess.run(
        [str(_HOOKS_DIR / "mycelium-health.sh")],
        input=json.dumps({"session_id": sid2, "cwd": str(repo), "source": "startup"}),
        text=True,
        capture_output=True,
        env=hook_env,
        check=True,
    )
    stop_hook = _HOOKS_DIR / "mycelium-stop-check.sh"
    proc = subprocess.run(
        [str(stop_hook)],
        input=json.dumps({"session_id": sid2, "cwd": str(repo), "stop_hook_active": False}),
        text=True,
        capture_output=True,
        env=hook_env,
        check=False,
    )
    assert proc.returncode == 0
    assert "decision" not in proc.stdout or '"block"' not in proc.stdout
    assert "MYCELIUM AUTO-LINT SUMMARY:" in proc.stdout


def test_auto_lint_stop_summary_symlink_refusal(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid = "sess-sym"
    sdir = repo / ".mycelium" / "sessions" / sid
    sdir.mkdir(parents=True)
    target = tmp_path / "outside.json"
    target.write_text('{"files": {}}', encoding="utf-8")
    (sdir / "auto-lint-state.json").symlink_to(target)
    res = al.record_stop_summary(repo, sid)
    assert res["status"] == "no_state"
    assert res["summary_line"] == ""


# ---------------------------------------------------------------------------
# Phase 3B (part 2): Cross-session adaptive health scorecard
# ---------------------------------------------------------------------------


def test_adaptive_health_aggregates_and_flags_noisy_rules(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    s1 = repo / ".mycelium" / "sessions" / "s1"
    s2 = repo / ".mycelium" / "sessions" / "s2"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)

    # unconsumed-cli-flag: 5 fixed / 5 -> high-value (fix_rate=1.0)
    # broad-exception: 0 fixed, 1 waived, 5 unresolved_at_stop -> noisy (waived counts as handled)
    s1_events = [
        {"event": "clean_edit", "relpath": "a.py"},
        {"event": "flagged", "relpath": "b.py", "rules": ["unconsumed-cli-flag"] * 5},
        *[{"event": "resolved_fixed", "relpath": "b.py", "rule": "unconsumed-cli-flag"} for _ in range(5)],
    ]
    s2_events = [
        {"event": "flagged", "relpath": "c.py", "rules": ["broad-exception"] * 6},
        *[{"event": "resolved_waived", "relpath": "c.py", "rule": "broad-exception"} for _ in range(1)],
        *[{"event": "unresolved_at_stop", "relpath": "c.py", "rule": "broad-exception"} for _ in range(5)],
    ]
    (s1 / "auto-lint-events.jsonl").write_text("\n".join(json.dumps(e) for e in s1_events) + "\n")
    (s2 / "auto-lint-events.jsonl").write_text("\n".join(json.dumps(e) for e in s2_events) + "\n")

    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps(
            {
                "schema_version": "3",
                "entries": {
                    "k1": {
                        "outcomes": {
                            "verified_crash_resolved": 3,
                            "post_injection_error": 1,
                            "injected_proactive": 4,
                            "injected_reactive_unresolved": 0,
                        },
                        "quarantined": False,
                        "escalation": "verified_helpful",
                    }
                },
            }
        )
    )
    (repo / ".mycelium" / "hardening-queue.json").write_text(
        json.dumps(
            {
                "schema_version": "1",
                "total_pending": 4,
                "shipped_count": 2,
                "counts_by_source": {
                    "recall_violated": 1,
                    "recurring_cluster": 1,
                    "unshipped_candidate": 2,
                },
                "items": [],
                "dismissed": {"uc:old": {"reason": "deferred"}},
            }
        )
    )

    data_single = ah.build_adaptive_health(repo, min_rule_samples=5, noisy_fix_rate_max=0.20)
    assert data_single["ok"] is True
    assert data_single["auto_lint"]["noisy_rules"] == []  # single-session burst does not alert under min_rule_sessions=2

    # Add a second session hitting broad-exception -> noisy rule spans 2 sessions and alerts
    s3 = repo / ".mycelium" / "sessions" / "s3"
    s3.mkdir(parents=True)
    (s3 / "auto-lint-events.jsonl").write_text(
        json.dumps({"event": "flagged", "relpath": "d.py", "rules": ["broad-exception"]}) + "\n"
        + json.dumps({"event": "unresolved_at_stop", "relpath": "d.py", "rule": "broad-exception"}) + "\n",
        encoding="utf-8",
    )

    data = ah.build_adaptive_health(repo, min_rule_samples=5, noisy_fix_rate_max=0.20)
    assert data["ok"] is True
    assert data["recall"]["verified_crash_resolved"] == 3
    assert data["recall"]["resolution_rate"] == pytest.approx(0.75)
    assert data["auto_lint"]["sessions_with_lint"] == 3
    assert data["auto_lint"]["clean_edits"] == 1
    assert data["auto_lint"]["per_rule"]["unconsumed-cli-flag"]["fix_rate"] == pytest.approx(1.0)
    assert data["auto_lint"]["per_rule"]["broad-exception"]["sessions"] == 2
    assert data["auto_lint"]["per_rule"]["broad-exception"]["ignore_rate"] == pytest.approx(6 / 7, rel=1e-3)
    assert [n["rule"] for n in data["auto_lint"]["noisy_rules"]] == ["broad-exception"]
    assert data["hardening_queue"]["shipped_count"] == 2
    assert data["hardening_queue"]["conversion_rate"] == pytest.approx(2 / 7, rel=1e-3)

    report_txt = ah.format_report(data)
    assert "MYCELIUM ADAPTIVE HEALTH" in report_txt
    assert "broad-exception" in report_txt
    alert = ah.format_summary_line(data, max_chars=320)
    assert "MYCELIUM TELEMETRY ALERT" in alert
    assert "broad-exception" in alert
    assert "2 sessions" in alert

    # CLI --json sanity
    cli = subprocess.run(
        [sys.executable, str(_SCRIPT_DIR / "adaptive_health.py"), "report", "--repo", str(repo), "--json"],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed_cli = json.loads(cli.stdout)
    assert parsed_cli["recall"]["verified_crash_resolved"] == 3

    # Empty repo fails open
    empty_repo = _init_repo(tmp_path, "empty_repo")
    empty_data = ah.build_adaptive_health(empty_repo)
    assert empty_data["ok"] is True
    assert ah.format_summary_line(empty_data) == ""


# ---------------------------------------------------------------------------
# Phase 3B (part 3): Bold-colon tags & hardening queue hygiene
# ---------------------------------------------------------------------------


def test_bold_colon_tags_and_hardening_queue_shipped_count(tmp_path: Path) -> None:
    # 1. Direct tag line parsing
    assert gi.parse_tag_line("**Tags:** openalex, bibliometrics, query-design") == [
        "openalex",
        "bibliometrics",
        "query-design",
    ]
    assert gi.parse_tag_line("- **Tags:** [foo, `bar`, *baz*]") == ["foo", "bar", "baz"]

    # 2. End-to-end across detect_recurrence & hardening_queue
    repo = _init_repo(tmp_path, "tags_repo")
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(
        "# Learnings\n\n"
        "### [2026-11-01] OpenAlex Title and Abstract Query Bug\n"
        "- **Rule:** Never join title terms with raw AND across disparate fields.\n"
        "- **Tags:** openalex, bibliometrics, query-design\n"
        "- **mitigation_type:** ambient-awareness\n"
        "- **structural_mitigation_candidate:** Add tests/test_openalex.py query builder check\n\n"
        "### [2026-11-02] OpenAlex Title and Abstract Co-occurrence Trap\n"
        "- **Rule:** Never join title terms with raw AND across disparate fields in OpenAlex.\n"
        "- **Tags:** openalex, bibliometrics, query-design\n"
        "- **mitigation_type:** ambient-awareness\n\n"
        "### [2026-12-01] Shipped Learning Example\n"
        "- **Rule:** Validate CSV headers.\n"
        "- **mitigation_type:** structural\n"
        "- **structural_mitigation_candidate:** tests/test_csv.py. Shipped: tests/test_csv.py\n\n"
        "### [2026-12-02] Newer Concrete Candidate\n"
        "- **Rule:** Check schema columns.\n"
        "- **mitigation_type:** ambient-awareness\n"
        "- **structural_mitigation_candidate:** Add tests/test_schema_cols.py\n\n"
        "### [2026-10-15] Older Concrete Candidate\n"
        "- **Rule:** Check row counts.\n"
        "- **mitigation_type:** ambient-awareness\n"
        "- **structural_mitigation_candidate:** Add tests/test_row_counts.py\n",
        encoding="utf-8",
    )

    recs = dr.collect_learning_records(learnings)
    assert recs[0]["tags"] == ["openalex", "bibliometrics", "query-design"]

    qres = hq.refresh_queue(repo, force=True)
    assert qres["ok"] is True
    assert qres["shipped_count"] == 1
    assert "**" not in qres["items"][0]["title"]
    assert qres["counts_by_source"]["recurring_cluster"] == 1
    assert qres["counts_by_source"]["unshipped_candidate"] == 2
    uc_dates = [it["date"] for it in qres["items"] if it["source"] == "unshipped_candidate"]
    assert uc_dates == ["2026-12-02", "2026-10-15"]


# ---------------------------------------------------------------------------
# Phase 3 Fixes: Real App/CLI/IDE transcripts, auto_lint Stop accuracy, queue
# ---------------------------------------------------------------------------


def test_antigravity_cli_generic_transcript_shape_earns_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real App/CLI GENERIC transcript (no top-level command/exit_code) earns credit via PLANNER_RESPONSE."""
    ag, cid, repo, _ide_tx, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    brain = tmp_path / "home/.gemini/antigravity-cli/brain" / cid
    logs = brain / ".system_generated/logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cli_p = {
        **p,
        "artifactDirectoryPath": str(brain),
        "transcriptPath": str(transcript),
    }
    cmd = "pytest tests/test_nan_weights.py"

    ag.dispatch("PreInvocation", dict(cli_p, lastUserInput="fix nan weights"), host="antigravity-cli")
    _append_step(
        transcript,
        step_index=1,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": cmd}}],
    )
    _append_step(
        transcript,
        step_index=2,
        source="MODEL",
        type="GENERIC",
        status="DONE",
        content="Created At: 2026-12-03\nCommand exited with code 1.\n\nCommand output:\nValueError: Input contains NaN weights\n",
    )
    ag.dispatch(
        "PreInvocation",
        dict(cli_p, initialNumSteps=3, lastUserInput="fix nan weights"),
        host="antigravity-cli",
    )
    assert (repo / ".mycelium" / ".pending-recovery").is_file()

    observed = ag.pre_tool_use(
        {
            **cli_p,
            "stepIdx": 3,
            "toolCall": {"name": "edit_file", "args": {"Path": str(script)}},
        },
        "antigravity-cli",
        deadline=time.monotonic() + 2.0,
    )
    assert observed
    script.write_text("weights = [1.0, 2.0]\n", encoding="utf-8")

    ag.pre_tool_use(
        {
            **cli_p,
            "stepIdx": 4,
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
        },
        "antigravity-cli",
        deadline=time.monotonic() + 2.0,
    )
    _append_step(
        transcript,
        step_index=4,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[
            {"name": "read_file", "args": {"Path": str(repo / "README.md")}},
            {"name": "run_command", "args": {"CommandLine": cmd}},
        ],
    )
    # Guard: read_file containing "Command exited with code 0." is NOT a command_pass.
    _append_step(
        transcript,
        step_index=5,
        source="MODEL",
        type="GENERIC",
        status="DONE",
        content="Command exited with code 0.\n1 passed\n",
    )
    _append_step(
        transcript,
        step_index=6,
        source="MODEL",
        type="GENERIC",
        status="DONE",
        content="Created At: 2026-12-03\nCommand exited with code 0.\n\nCommand output:\n1 passed in 0.14s\n",
    )
    recs = ag.transcript_records(transcript)
    by_idx = {r["step_index"]: r for r in recs}
    assert by_idx[2].get("command") == cmd
    assert not by_idx[5].get("command_pass")
    assert by_idx[6].get("command_pass") is True
    assert by_idx[6].get("command") == cmd

    ag.dispatch(
        "Stop",
        dict(
            cli_p,
            initialNumSteps=7,
            fullyIdle=True,
            terminationReason="NO_TOOL_CALL",
            executionNum=0,
        ),
        host="antigravity-cli",
    )
    ledger = ra.load_ledger(repo)["entries"]
    assert sum(e.get("verified_crash_resolved", 0) for e in ledger.values()) == 1


def test_antigravity_ide_subdir_cwd_without_top_level_cmd_earns_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real IDE RUN_COMMAND (no top-level command/cwd) + subdir Cwd earns credit consistently."""
    ag, cid, repo, transcript, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    sub = repo / "sub"
    sub.mkdir()
    cmd = "pytest test_sub.py"

    ag.dispatch("PreInvocation", dict(p, lastUserInput="fix subdir test"))
    _append_step(
        transcript,
        step_index=1,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(sub)}}],
    )
    _append_step(
        transcript,
        step_index=2,
        source="MODEL",
        type="RUN_COMMAND",
        status="ERROR",
        exit_code=1,
        output="ValueError: Input contains NaN weights",
    )
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=3, lastUserInput="fix subdir test"))
    assert (repo / ".mycelium" / ".pending-recovery").is_file()

    ag._pre_tool_use(
        {
            **p,
            "stepIdx": 3,
            "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(script)}},
        },
        ag.HOST,
        time.monotonic() + 2.0,
    )
    script.write_text("weights = [1.0]\n", encoding="utf-8")

    ag._pre_tool_use(
        {
            **p,
            "stepIdx": 4,
            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(sub)}},
        },
        ag.HOST,
        time.monotonic() + 2.0,
    )
    _append_step(
        transcript,
        step_index=4,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": cmd, "Cwd": str(sub)}}],
    )
    _append_step(
        transcript,
        step_index=5,
        source="MODEL",
        type="RUN_COMMAND",
        status="DONE",
        exit_code=0,
        output="1 passed in 0.08s\n",
    )
    ag.dispatch(
        "Stop",
        dict(p, initialNumSteps=6, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0),
    )
    ledger = ra.load_ledger(repo)["entries"]
    assert sum(e.get("verified_crash_resolved", 0) for e in ledger.values()) == 1


def test_antigravity_stop_logs_lint_on_terminal_incomplete_but_not_retrying_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Intermediate retrying Stop block skips unresolved_at_stop; terminal incomplete Stop logs it."""
    ag, cid, repo, transcript, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    _install_fake_scilintr(tmp_path, monkeypatch)
    (repo / ".living" / "linters.json").write_text('{"linters": {"scilintr": true}}\n', encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    script.write_text("try:\n    pass\nexcept Exception:\n    pass\n", encoding="utf-8")
    ag.dispatch("PreInvocation", dict(p, lastUserInput="edit"))

    turn_sid = f"{cid}-turn-0"
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": turn_sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
        }
    )

    monkeypatch.setattr(
        ag,
        "run_hook",
        lambda name, data, root, plugin, **_kw: {"decision": "block", "reason": "need living update"}
        if name == "mycelium-stop-check.sh"
        else {},
    )
    # Retrying block (retries 0..2): must NOT emit unresolved_at_stop yet.
    ag.dispatch(
        "Stop",
        dict(p, initialNumSteps=1, fullyIdle=True, terminationReason="NO_TOOL_CALL"),
    )
    events_path = repo / ".mycelium" / "sessions" / turn_sid / "auto-lint-events.jsonl"
    events_mid = [json.loads(ln)["event"] for ln in events_path.read_text().splitlines() if ln.strip()]
    assert "unresolved_at_stop" not in events_mid

    # Exhaust Stop retries -> terminal incomplete Stop MUST finalize unresolved_at_stop.
    for _ in range(ag.MAX_STOP_RETRIES):
        ag.dispatch(
            "Stop",
            dict(p, initialNumSteps=1, fullyIdle=True, terminationReason="NO_TOOL_CALL"),
        )
    events_end = [json.loads(ln)["event"] for ln in events_path.read_text().splitlines() if ln.strip()]
    assert events_end.count("unresolved_at_stop") >= 1


def test_auto_lint_legacy_isolation_checkout_reverify_and_turn2_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_scilintr(tmp_path, monkeypatch)
    repo = _init_repo(tmp_path, "al_fix_repo")
    (repo / ".living" / "linters.json").write_text('{"linters": {"scilintr": true}}\n', encoding="utf-8")
    mod = repo / "mod.py"
    original = (
        "def legacy_bad():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        pass\n\n"
        "def helper():\n"
        "    return 1\n"
    )
    mod.write_text(original, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "mod.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add mod"], check=True)

    # 1. Edit unrelated helper() cleanly -> legacy broad-exception/silent-pass must NOT leak at Stop.
    mod.write_text(original.replace("def helper():\n    return 1\n", "def helper():\n    return 2\n"), encoding="utf-8")
    sid1 = "sess-legacy"
    r_clean = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid1,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    assert r_clean["events"][0]["event"] == "clean_edit"
    stop_clean = al.record_stop_summary(repo, sid1)
    assert stop_clean["unresolved_count"] == 0

    # 2. Introduce a new violation in helper(), Stop reports once, Turn 2 edits another line
    # WITHOUT resolving the violation -> Turn 2 Stop must NOT duplicate Turn 1's Stop event.
    sid2 = "sess-turn2"
    bad_helper = original.replace(
        "def helper():\n    return 1\n",
        "def helper():\n    try:\n        return 1\n    except Exception:\n        pass\n",
    )
    mod.write_text(bad_helper, encoding="utf-8")
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid2,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    s1 = al.record_stop_summary(repo, sid2)
    assert s1["unresolved_count"] >= 1
    first_count = s1["unresolved_count"]

    mod.write_text(bad_helper + "\ndef helper2():\n    return 3\n", encoding="utf-8")
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid2,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    s2 = al.record_stop_summary(repo, sid2)
    assert s2["unresolved_count"] == 0
    ev2 = [
        json.loads(ln)["event"]
        for ln in (repo / ".mycelium" / "sessions" / sid2 / "auto-lint-events.jsonl")
        .read_text()
        .splitlines()
        if ln.strip()
    ]
    assert ev2.count("unresolved_at_stop") == first_count

    # 3. Reverting via git checkout before Stop clears stale unresolved_at_stop.
    sid3 = "sess-checkout"
    mod.write_text(bad_helper, encoding="utf-8")
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid3,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    subprocess.run(["git", "-C", str(repo), "checkout", "--", "mod.py"], check=True)
    s3 = al.record_stop_summary(repo, sid3)
    assert s3["unresolved_count"] == 0


def test_hardening_queue_structural_count_dismiss_sync_and_comment_tags(tmp_path: Path) -> None:
    assert gi.parse_tag_line("**Tags:** <!-- inline note -->") == []

    repo = _init_repo(tmp_path, "hq_fixes")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-12-01] Structural Without Literal Marker\n"
        "- **Rule:** Always pass validate=.\n"
        "- **mitigation_type:** structural\n"
        "- **structural_mitigation_candidate:** tests/test_merge.py\n\n"
        "### [2026-12-02] Pending Candidate\n"
        "- **Rule:** Check null weights.\n"
        "- **mitigation_type:** ambient-awareness\n"
        "- **structural_mitigation_candidate:** tests/test_weights.py\n",
        encoding="utf-8",
    )
    q = hq.refresh_queue(repo, force=True)
    assert q["shipped_count"] == 1
    assert q["total_pending"] == 1
    assert q["counts_by_source"]["unshipped_candidate"] == 1

    dres = hq.dismiss_item(repo, "L-2", reason="tested elsewhere")
    assert dres["ok"] is True
    assert dres["total_pending"] == 0
    stored = json.loads((repo / ".mycelium" / "hardening-queue.json").read_text())
    assert stored["counts_by_source"] == {
        "recall_violated": 0,
        "recurring_cluster": 0,
        "unshipped_candidate": 0,
    }


# ---------------------------------------------------------------------------
# Round 2 Review Fixes: Schema v3, denominators, Stop reconciliation, safety
# ---------------------------------------------------------------------------


def test_adaptive_health_resolution_rate_schema_v3_mirror_and_malformed_json(
    tmp_path: Path,
) -> None:
    """F1/F9/F13: include reactive_unresolved + lifetime errors, reject pre-v3 / use v3 mirror, fail open."""
    repo = _init_repo(tmp_path, "ah_v3_repo")
    myc = repo / ".mycelium"

    # 1. Pre-v3 recall-ledger without v3 mirror -> ignored (present=False)
    (myc / "recall-ledger.json").write_text(
        json.dumps(
            {
                "schema_version": "2",
                "entries": {
                    "k1": {
                        "outcomes": {"verified_crash_resolved": 99, "post_injection_error": 0}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    h_old = ah.build_adaptive_health(repo)
    assert h_old["recall"]["present"] is False
    assert h_old["recall"]["verified_crash_resolved"] == 0

    # 2. v3 mirror rescues downgraded live ledger; lifetime post_injection_error & reactive_unresolved counted;
    #    non-numeric malformed strings safely coerce to 0.
    (myc / "recall-ledger.v3.json").write_text(
        json.dumps(
            {
                "schema_version": "3",
                "entries": {
                    "k1": {
                        "post_injection_error": 2,
                        "outcomes": {
                            "verified_crash_resolved": 1,
                            "post_injection_error": 0,
                            "injected_reactive_unresolved": 7,
                            "injected_proactive": "bad-int",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (myc / "hardening-queue.json").write_text(
        json.dumps(
            {
                "schema_version": "1",
                "total_pending": "not-a-number",
                "shipped_count": True,
                "items": [],
                "dismissed": {},
                "counts_by_source": {"recall_violated": "x", "recurring_cluster": 0, "unshipped_candidate": 0},
            }
        ),
        encoding="utf-8",
    )
    h = ah.build_adaptive_health(repo)
    assert h["recall"]["present"] is True
    assert h["recall"]["verified_crash_resolved"] == 1
    assert h["recall"]["post_injection_error"] == 2
    assert h["recall"]["injected_reactive_unresolved"] == 7
    assert h["recall"]["injected_proactive"] == 0
    # denom = 1 verified + 2 lifetime errors + 7 reactive_unresolved = 10 -> 0.1
    assert h["recall"]["resolution_rate"] == pytest.approx(0.1)
    assert h["hardening_queue"]["present"] is True
    assert h["hardening_queue"]["total_pending"] == 0
    # shipped_count was a bool (malformed): unknown, not zero
    assert h["hardening_queue"]["shipped_count"] is None


def test_auto_lint_supersedes_stop_reconciliation_external_fix_and_checkout_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2/F6: multi-turn fix supersedes Stop without double count; external fix & checkout prune work."""
    _install_fake_scilintr(tmp_path, monkeypatch)
    repo = _init_repo(tmp_path, "al_supersede_repo")
    (repo / ".living" / "linters.json").write_text('{"linters": {"scilintr": true}}\n')
    mod = repo / "work.py"
    mod.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "work.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)

    # Turn 1: introduce violation -> Stop 1 logs unresolved_at_stop
    mod.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    sid = "sess-super"
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    st1 = al.record_stop_summary(repo, sid)
    assert st1["unresolved_count"] == 1

    # Turn 2: fix violation -> resolved_fixed carries supersedes_stop=True -> health shows fixed=1, unres=0, fix_rate=1.0
    mod.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='one_to_one')\n", encoding="utf-8")
    r_fix = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    assert r_fix["events"][0]["event"] == "resolved_fixed"
    assert r_fix["events"][0].get("supersedes_stop") is True
    health = ah.build_adaptive_health(repo)
    st = health["auto_lint"]["per_rule"]["unchecked-merge"]
    assert st["fixed"] == 1 and st["unresolved_at_stop"] == 0
    assert st["fix_rate"] == pytest.approx(1.0)
    assert st["ignore_rate"] == pytest.approx(0.0)
    assert st["sessions"] == 1

    # F2 external/Bash fix before Stop logs resolved_fixed directly at Stop (and supersedes_stop after Turn 1 Stop)
    sid_ext = "sess-ext"
    ext_f = repo / "ext.py"
    ext_f.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid_ext,
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": str(ext_f)},
        }
    )
    al.record_stop_summary(repo, sid_ext)
    # Fix via shell outside Edit tool
    ext_f.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='many_to_one')\n", encoding="utf-8")
    st_ext = al.record_stop_summary(repo, sid_ext)
    assert st_ext["unresolved_count"] == 0
    ev_ext = [
        json.loads(ln)
        for ln in (repo / ".mycelium" / "sessions" / sid_ext / "auto-lint-events.jsonl")
        .read_text()
        .splitlines()
        if ln.strip()
    ]
    assert any(e["event"] == "resolved_fixed" and e.get("supersedes_stop") is True for e in ev_ext)

    # F6 git checkout revert prunes stop_reported_keys so re-introducing the same line later still alerts
    sid_chk = "sess-reintro"
    mod.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    reintro_res = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid_chk,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    assert reintro_res.get("hook_output") is not None
    assert al.record_stop_summary(repo, sid_chk)["unresolved_count"] == 1
    subprocess.run(["git", "-C", str(repo), "checkout", "--", "work.py"], check=True)
    assert al.record_stop_summary(repo, sid_chk)["unresolved_count"] == 0
    mod.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    reintro_res = al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid_chk,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(mod)},
        }
    )
    assert reintro_res.get("hook_output") is not None
    assert al.record_stop_summary(repo, sid_chk)["unresolved_count"] == 1


def test_antigravity_cross_turn_lint_cancelled_stop_header_spoof_and_long_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2/F5/F10/F12: Antigravity cross-turn lint fix, cancelled Stop finalization, header scoping, >1000-char cmd."""
    ag, cid, repo, transcript, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    _install_fake_scilintr(tmp_path, monkeypatch)
    (repo / ".living" / "linters.json").write_text('{"linters": {"scilintr": true}}\n')
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setattr(
        ag,
        "run_hook",
        lambda name, data, root, plugin, **_kw: (
            al.run_auto_lint(data).get("hook_output") or {}
            if name == "mycelium-auto-lint.sh"
            else {"hookSpecificOutput": {"additionalContext": "OK"}}
            if name == "mycelium-health.sh"
            else {}
        ),
    )

    # 1. Conversation-scoped cross-turn Antigravity lint fix (Turn 0 flag -> Stop -> Turn 1 fix)
    long_cmd = "python3 -c \"import nan_fix\" # " + ("x" * 1200)
    ag.dispatch("PreInvocation", dict(p, lastUserInput="fix nan"))
    _append_step(
        transcript,
        step_index=1,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": long_cmd}}],
    )
    _append_step(
        transcript,
        step_index=2,
        source="MODEL",
        type="RUN_COMMAND",
        status="ERROR",
        exit_code=1,
        output="ValueError: Input contains NaN weights",
    )
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=3, lastUserInput="fix nan"))

    ag.pre_tool_use(
        {**p, "stepIdx": 3, "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(script)}}},
        ag.HOST,
        deadline=time.monotonic() + 2.0,
    )
    script.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    _append_step(transcript, step_index=3, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch(
        "PostToolUse",
        dict(p, stepIdx=3, error="", toolCall={"name": "replace_file_content", "args": {"TargetFile": str(script)}}),
    )
    ag.dispatch("Stop", dict(p, initialNumSteps=4, fullyIdle=True, terminationReason="NO_TOOL_CALL"))

    # Turn 1: fix lint issue, run >1000-char passing command whose stdout includes spoof text, then cancelled Stop (F5)
    _append_step(transcript, step_index=5, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=6, lastUserInput="fix merge"))
    ag.pre_tool_use(
        {**p, "stepIdx": 6, "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(script)}}},
        ag.HOST,
        deadline=time.monotonic() + 2.0,
    )
    script.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='one_to_one')\n", encoding="utf-8")
    _append_step(transcript, step_index=6, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch(
        "PostToolUse",
        dict(p, stepIdx=6, error="", toolCall={"name": "replace_file_content", "args": {"TargetFile": str(script)}}),
    )
    ag.pre_tool_use(
        {**p, "stepIdx": 7, "toolCall": {"name": "run_command", "args": {"CommandLine": long_cmd, "Cwd": str(repo)}}},
        ag.HOST,
        deadline=time.monotonic() + 2.0,
    )
    _append_step(
        transcript,
        step_index=7,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": long_cmd, "Cwd": str(repo)}}],
    )
    # F10 guard: RUN_COMMAND with exit_code=0 and stdout printing "Command exited with code 1." stays command_pass=True
    _append_step(
        transcript,
        step_index=8,
        source="MODEL",
        type="RUN_COMMAND",
        status="DONE",
        exit_code=0,
        content="Command exited with code 0.\n\nCommand output:\nCommand exited with code 1.\n1 passed in 0.1s\n",
    )
    # F5: Cancelled Stop still finalizes adaptive telemetry
    ag.dispatch(
        "Stop",
        dict(p, initialNumSteps=9, fullyIdle=True, terminationReason="USER_CANCELLED", error="cancelled"),
    )
    ledger = ra.load_ledger(repo)["entries"]
    assert sum(e.get("verified_crash_resolved", 0) for e in ledger.values()) == 1
    assert sum(e.get("post_injection_error", 0) for e in ledger.values()) == 0
    health = ah.build_adaptive_health(repo)
    assert health["auto_lint"]["per_rule"]["unchecked-merge"]["fixed"] == 1
    assert health["auto_lint"]["per_rule"]["unchecked-merge"]["unresolved_at_stop"] == 0


def test_review_safety_and_tag_cluster_isolation_checks(tmp_path: Path) -> None:
    """F7/F8/F10/F15/F18: comment-only tags, session Stop isolation, GENERIC header, alert copy, path containment."""
    # F7: comment-only **Tags:** in learnings does not cluster via hardening_queue
    r_tag = _init_repo(tmp_path, "tag_cluster_repo")
    (r_tag / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-12-01] Unrelated Alpha Entry\n"
        "- **Rule:** Check missing IDs before merge.\n"
        "- **Tags:** <!-- placeholder -->\n"
        "- **mitigation_type:** ambient-awareness\n\n"
        "### [2026-12-02] Totally Different Beta Entry\n"
        "- **Rule:** Sort dates chronologically for time series.\n"
        "- **Tags:** <!-- placeholder -->\n"
        "- **mitigation_type:** ambient-awareness\n",
        encoding="utf-8",
    )
    hq_res = hq.refresh_queue(r_tag, force=True)
    assert hq_res["counts_by_source"]["recurring_cluster"] == 0

    # F8: mycelium-stop-check.sh with HOST_SESSION_ID ignores un-sessioned root auto-lint-state.json
    r_iso = _init_repo(tmp_path, "iso_stop_repo")
    (r_iso / "root_bad.py").write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    (r_iso / ".mycelium" / "auto-lint-state.json").write_text(
        json.dumps(
            {
                "files": {
                    "root_bad.py": {
                        "active_findings": [
                            {"line": 2, "rule": "unchecked-merge", "msg": "m", "line_hash": "h"}
                        ],
                        "emitted_keys": [["unchecked-merge", 2, "h"]],
                        "stop_reported_keys": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    hook_env = {**os.environ, "MYCELIUM_AUTO_LINT": "1", "MYCELIUM_HARDENING_QUEUE": "0"}
    subprocess.run(
        [str(_HOOKS_DIR / "mycelium-health.sh")],
        input=json.dumps({"session_id": "sess-isolated", "cwd": str(r_iso), "source": "startup"}),
        text=True,
        capture_output=True,
        env=hook_env,
        check=True,
    )
    proc = subprocess.run(
        [str(_HOOKS_DIR / "mycelium-stop-check.sh")],
        input=json.dumps({"session_id": "sess-isolated", "cwd": str(r_iso), "stop_hook_active": False}),
        text=True,
        capture_output=True,
        env=hook_env,
        check=True,
    )
    assert "MYCELIUM AUTO-LINT SUMMARY:" not in proc.stdout

    # F10: GENERIC stdout containing "Command exited with code 1." after "Command output:" does not beat header exit 0
    ag = _load_ag()
    tx = tmp_path / "hdr.jsonl"
    tx.write_text(
        "\n".join(
            [
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}),
                json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest t.py"}}]}),
                json.dumps({"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE",
                            "content": "Created At: 2026-12-04\nCommand exited with code 0.\n\nCommand output:\nCommand exited with code 1.\n1 passed\n"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    recs = ag.transcript_records(tx)
    assert recs[2].get("command_pass") is True
    assert not recs[2].get("tool_error")

    # F15: alert text does not recommend nonexistent per-rule .living/linters.json suppression
    alert = ah.format_summary_line(
        {
            "auto_lint": {
                "noisy_rules": [
                    {"rule": "broad-exception", "fixed": 0, "total_outcomes": 5, "unresolved_at_stop": 5}
                ]
            }
        }
    )
    assert ".living/linters.json" not in alert
    assert "ANALYSIS_OK" in alert

    # F18: traversal relpath in auto-lint-state.json is safely skipped
    outside = tmp_path / "escape.py"
    outside.write_text("import pandas as pd\ndf = pd.merge(a, b)\n", encoding="utf-8")
    _seed_lint_state(
        r_tag,
        "sess-trav",
        "../escape.py",
        [{"line": 2, "rule": "unchecked-merge", "msg": "m", "line_hash": "h"}],
    )
    assert al.record_stop_summary(r_tag, "sess-trav")["unresolved_count"] == 0


def test_round2_hardening_conversion_entry_level_and_dismissed_pruning(tmp_path: Path) -> None:
    """R2 F1: entry-level conversion_rate across recurring clusters and dismissed-item pruning on ship."""
    repo = _init_repo(tmp_path, "hq_conv")
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(
        "# Learnings\n\n"
        "### [2026-11-01] Dropna drops patient rows silently\n"
        "**Tags**: [pandas, cohort]\n"
        "**mitigation_type**: ambient-awareness\n"
        "Using pandas dropna removed cohort rows without logging attrition.\n\n"
        "### [2026-11-02] Dropna removes control patient rows silently\n"
        "**Tags**: [pandas, cohort]\n"
        "**mitigation_type**: ambient-awareness\n"
        "Using pandas dropna removed control cohort rows without logging attrition.\n\n"
        "### [2026-11-03] Already shipped check\n"
        "**Tags**: [schema]\n"
        "**mitigation_type**: structural\n"
        "**structural_mitigation_candidate**: In `tests/test_schema.py`, assert cols. Shipped: tests/test_schema.py\n",
        encoding="utf-8",
    )
    q1 = hq.refresh_queue(repo, force=True)
    assert q1["total_pending"] == 1  # single recurring_cluster item covering 2 entries
    assert q1["pending_entry_count"] == 2
    assert q1["shipped_count"] == 1
    h1 = ah.build_adaptive_health(repo)["hardening_queue"]
    assert h1["pending_entry_count"] == 2
    assert h1["conversion_rate"] == pytest.approx(1 / 3, rel=1e-3)

    # Dismissing the recurring cluster item tracks its 2 member entries as dismissed;
    # later shipping one member retires the cluster & prunes the stale dismissed key.
    cluster_id = q1["items"][0]["id"]
    dres = hq.dismiss_item(repo, cluster_id, reason="triaged")
    assert dres["ok"] is True
    h2 = ah.build_adaptive_health(repo)["hardening_queue"]
    assert h2["dismissed_entry_count"] == 2
    assert h2["conversion_rate"] == pytest.approx(1 / 3, rel=1e-3)

    text = learnings.read_text(encoding="utf-8").replace(
        "**mitigation_type**: ambient-awareness\nUsing pandas dropna removed cohort rows",
        "**mitigation_type**: structural\n**structural_mitigation_candidate**: Shipped: tests/test_cohort.py\nUsing pandas dropna removed cohort rows",
    )
    learnings.write_text(text, encoding="utf-8")
    q3 = hq.refresh_queue(repo, force=True)
    assert q3["dismissed"] == {}
    assert q3["dismissed_entry_count"] == 0
    assert q3["shipped_count"] == 2
    h3 = ah.build_adaptive_health(repo)["hardening_queue"]
    assert h3["conversion_rate"] == pytest.approx(1.0)


def test_round2_auto_lint_one_to_one_duplicates_and_adjacent_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 F3/F6: duplicate identical-context resolution + adjacent line edit during shift."""
    _install_fake_scilintr(tmp_path, monkeypatch)
    repo = _init_repo(tmp_path, "al_r2")
    (repo / ".living" / "linters.json").write_text('{"linters": {"scilintr": true}}\n')
    script = repo / "dup.py"
    script.write_text("x0 = 0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "dup.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add dup"], check=True)

    sid = "sess-dup"
    # 1. Two identical-context pd.merge(a, b) calls; Stop marks both unresolved_at_stop
    script.write_text(
        "import pandas as pd\n"
        "df1 = pd.merge(a, b)\n"
        "mid = 1\n"
        "df2 = pd.merge(a, b)\n",
        encoding="utf-8",
    )
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        }
    )
    # Force Stop with identical context to verify 1-to-1 resolution when one copy is later fixed
    assert al.record_stop_summary(repo, sid)["unresolved_count"] == 2

    # Fix ONLY the first occurrence; insert an adjacent line above the second while shifting it!
    script.write_text(
        "import pandas as pd\n"
        "df1 = pd.merge(a, b, validate='one_to_one')\n"
        "mid = 2\n"
        "extra_adjacent = 99\n"
        "df2 = pd.merge(a, b)\n",
        encoding="utf-8",
    )
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(script)},
        }
    )
    stop2 = al.record_stop_summary(repo, sid)
    assert stop2["unresolved_count"] == 0

    ev_lines = [
        json.loads(ln)
        for ln in (repo / ".mycelium" / "sessions" / sid / "auto-lint-events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip()
    ]
    fixed_evs = [e for e in ev_lines if e["event"] == "resolved_fixed"]
    assert len(fixed_evs) == 1
    assert fixed_evs[0].get("supersedes_stop") is True
    assert len([e for e in ev_lines if e["event"] == "unresolved_at_stop"]) == 2

    # 2. Adjacent ±1 edit paired with a line shift preserves single-line hash (no spurious resolved_fixed)
    sid_adj = "sess-adj"
    adj = repo / "adj.py"
    adj.write_text("import pandas as pd\nx = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "adj.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "add adj"], check=True)
    adj.write_text("import pandas as pd\ny = 2\ndf = pd.merge(a, c)\n", encoding="utf-8")
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid_adj,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(adj)},
        }
    )
    assert al.record_stop_summary(repo, sid_adj)["unresolved_count"] == 1
    adj.write_text("import pandas as pd\ny = 3\nz = 4\ndf = pd.merge(a, c)\n", encoding="utf-8")
    al.run_auto_lint(
        {
            "cwd": str(repo),
            "session_id": sid_adj,
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": str(adj)},
        }
    )
    adj_evs = [
        json.loads(ln)
        for ln in (repo / ".mycelium" / "sessions" / sid_adj / "auto-lint-events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if ln.strip()
    ]
    assert not any(e["event"] == "resolved_fixed" for e in adj_evs)


def test_round2_health_fail_open_v3_deletion_and_antigravity_cancelled_err(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 F5/F7/F8/F9: corrupt Infinity/negative JSON, deleted v3 ledger, header/read_file spoof, cancelled Stop error forwarding."""
    # F7 & F8: corrupt floats/Infinity/negatives fail open; deleted recall-ledger.json hides stale v3 mirror
    repo = _init_repo(tmp_path, "health_r2")
    (repo / ".mycelium" / "recall-ledger.v3.json").write_text(
        json.dumps(
            {
                "schema_version": "3",
                "entries": {
                    "k_stale": {
                        "outcomes": {
                            "verified_crash_resolved": 5,
                            "post_injection_error": 0,
                            "injected_reactive_unresolved": 0,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    h_deleted = ah.build_adaptive_health(repo)
    assert h_deleted["recall"]["present"] is False
    assert h_deleted["recall"]["verified_crash_resolved"] == 0

    (repo / ".mycelium" / "recall-ledger.json").write_text(
        '{"schema_version": "3", "entries": {"k1": {"outcomes": {"verified_crash_resolved": Infinity, "post_injection_error": -4, "injected_reactive_unresolved": 2.9}}}}',
        encoding="utf-8",
    )
    (repo / ".mycelium" / "hardening-queue.json").write_text(
        '{"schema_version": "1", "shipped_count": Infinity, "total_pending": -2, "items": [], "dismissed": {}}',
        encoding="utf-8",
    )
    h_corrupt = ah.build_adaptive_health(repo)
    assert h_corrupt["ok"] is True
    assert h_corrupt["recall"]["verified_crash_resolved"] == 0
    assert h_corrupt["recall"]["post_injection_error"] == 0
    assert h_corrupt["hardening_queue"]["shipped_count"] is None  # malformed: unknown, not 0
    assert h_corrupt["hardening_queue"]["total_pending"] == 0

    # F9: read_file without command metadata containing "Command exited with code 1." is NOT tool_error,
    # and line-1 "Output:\nCommand exited with code 1." does not trigger false tool_error.
    ag, cid, ag_repo, transcript, p, script = _setup_antigravity_env(tmp_path, monkeypatch)

    ag.dispatch("PreInvocation", dict(p, lastUserInput="fix nan weights"))
    _append_step(
        transcript,
        step_index=1,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[
            {"name": "read_file", "args": {"Path": str(ag_repo / "README.md")}},
            {"name": "run_command", "args": {"CommandLine": "python3 run_job.py"}},
        ],
    )
    _append_step(
        transcript,
        step_index=2,
        source="MODEL",
        type="GENERIC",
        status="DONE",
        content=(
            "Created At: 2026-12-04T00:00:00Z\n"
            "Command exited with code 1.\n\n"
            "Command output:\n"
            "some doc note quoting wrapper output\n"
        ),
    )
    _append_step(
        transcript,
        step_index=3,
        source="MODEL",
        type="GENERIC",
        status="DONE",
        content="Output:\nCommand exited with code 1.\n",
    )
    recs = ag.transcript_records(transcript)
    by_idx = {r["step_index"]: r for r in recs}
    assert not by_idx[2].get("tool_error")
    assert not by_idx[3].get("tool_error")

    # F5: Cancelled Stop immediately after a failing RUN_COMMAND (no intermediate PreInvocation)
    # still forwards PostToolUseFailure before Stop ledger attribution.
    _append_step(
        transcript,
        step_index=4,
        source="MODEL",
        type="PLANNER_RESPONSE",
        status="DONE",
        tool_calls=[{"name": "run_command", "args": {"CommandLine": "python3 run_job.py"}}],
    )
    _append_step(
        transcript,
        step_index=5,
        source="MODEL",
        type="RUN_COMMAND",
        status="ERROR",
        exit_code=1,
        output="ValueError: Input contains NaN weights",
    )
    ag.dispatch(
        "Stop",
        dict(p, initialNumSteps=6, fullyIdle=True, terminationReason="USER_CANCELLED", error="cancelled"),
    )
    ledger = ra.load_ledger(ag_repo)["entries"]
    assert sum(
        (e.get("outcomes") or {}).get("injected_reactive_unresolved", 0)
        + e.get("post_injection_error", 0)
        for e in ledger.values()
    ) >= 1


def _write_health_repo_scaffold(
    tmp_path: Path,
    name: str,
    *,
    linters_text: str | None = '{"linters": {"scilintr": true}}\n',
) -> Path:
    repo = _init_repo(tmp_path, name)
    for fname, title in (
        ("decisions.md", "Decisions"),
        ("learnings.md", "Learnings"),
        ("conventions.md", "Conventions"),
    ):
        (repo / ".living" / fname).write_text(f"# {title}\n", encoding="utf-8")
    (repo / ".living" / "log").mkdir(exist_ok=True)
    (repo / ".living" / "findings").mkdir(exist_ok=True)
    if linters_text is not None:
        (repo / ".living" / "linters.json").write_text(linters_text, encoding="utf-8")
    return repo


def _write_lint_events(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows),
        encoding="utf-8",
    )


def _run_health_hook(
    repo: Path,
    *,
    source: str = "startup",
    session_id: str = "telemetry-sess",
    extra_env: dict[str, str] | None = None,
) -> dict:
    env = os.environ.copy()
    for inherited_var in (
        "MYCELIUM_KNOWLEDGE_DIR",
        "MYCELIUM_SESSION_START_MAX_CHARS",
        "MYCELIUM_SYSTEM_MESSAGE_MAX_CHARS",
        "MYCELIUM_STATE_DIR",
        "MYCELIUM_SHARED_STATE_DIR",
        "STATE_DIR",
        "MYCELIUM_HOOK_HOST",
    ):
        env.pop(inherited_var, None)
    env["HOME"] = str(repo.parent / "_home")
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    env["MYCELIUM_HARDENING_QUEUE"] = "0"
    env["MYCELIUM_ADAPTIVE_HEALTH"] = "1"
    env["MYCELIUM_AUTO_LINT"] = "1"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["bash", str(_HOOKS_DIR / "mycelium-health.sh")],
        input=json.dumps({"cwd": str(repo), "source": source, "session_id": session_id}),
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def test_session_start_surfaces_noisy_rule_alert_and_respects_gates(
    tmp_path: Path,
) -> None:
    """SessionStart surfaces anomaly-only MYCELIUM TELEMETRY ALERT when noisy rules recur."""
    noisy_rows_s1 = [
        {"event": "flagged", "relpath": "analysis/a.py", "rules": ["broad-exception"]},
        {"event": "unresolved_at_stop", "relpath": "analysis/a.py", "rule": "broad-exception"},
        {"event": "unresolved_at_stop", "relpath": "analysis/b.py", "rule": "broad-exception"},
        {"event": "unresolved_at_stop", "relpath": "analysis/c.py", "rule": "broad-exception"},
    ]
    noisy_rows_s2 = [
        {"event": "flagged", "relpath": "analysis/d.py", "rules": ["broad-exception"]},
        {"event": "unresolved_at_stop", "relpath": "analysis/d.py", "rule": "broad-exception"},
        {"event": "unresolved_at_stop", "relpath": "analysis/e.py", "rule": "broad-exception"},
    ]

    # 1. Opted in via scilintr + 2 session logs -> alert emitted
    repo = _write_health_repo_scaffold(tmp_path, "ah_hook_enabled")
    _write_lint_events(repo / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl", noisy_rows_s1)
    _write_lint_events(repo / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl", noisy_rows_s2)

    out_enabled = _run_health_hook(repo, session_id="t-enabled")
    ctx_enabled = out_enabled["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT: low-yield scilintr rule(s)" in ctx_enabled
    assert "broad-exception (0/5 fixed across 2 sessions, 5 ignored)" in ctx_enabled

    # 2. Works for R linter (scilintr-r) as well
    repo_r = _write_health_repo_scaffold(
        tmp_path, "ah_hook_r", linters_text='{"linters": {"scilintr-r": true}}\n'
    )
    _write_lint_events(repo_r / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl", noisy_rows_s1)
    _write_lint_events(repo_r / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl", noisy_rows_s2)
    ctx_r = _run_health_hook(repo_r, session_id="t-r")["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" in ctx_r

    # 3. A pooled shared log is not a session: shared + 1 session log must not alert
    repo_shared = _write_health_repo_scaffold(tmp_path, "ah_hook_shared")
    _write_lint_events(repo_shared / ".mycelium" / "auto-lint-events.jsonl", noisy_rows_s1)
    _write_lint_events(
        repo_shared / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl", noisy_rows_s2
    )
    ctx_shared = _run_health_hook(repo_shared, session_id="t-shared")["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_shared

    # 4. Suppress via kill switches MYCELIUM_ADAPTIVE_HEALTH=0 and MYCELIUM_AUTO_LINT=0
    ctx_no_ah = _run_health_hook(
        repo, session_id="t-off-ah", extra_env={"MYCELIUM_ADAPTIVE_HEALTH": "0"}
    )["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_no_ah

    ctx_no_al = _run_health_hook(
        repo, session_id="t-off-al", extra_env={"MYCELIUM_AUTO_LINT": "0"}
    )["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_no_al

    # 5. Never emits on source="compact" or source="reopen"
    ctx_compact = _run_health_hook(repo, source="compact", session_id="t-enabled")[
        "hookSpecificOutput"
    ]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_compact
    out_reopen = _run_health_hook(repo, source="reopen", session_id="t-enabled")
    assert out_reopen == {}

    # 6. Respects tight MYCELIUM_SESSION_START_MAX_CHARS budget without error
    tight_cap = max(250, len(ctx_enabled) - 200)
    ctx_capped = _run_health_hook(
        repo, session_id="t-cap", extra_env={"MYCELIUM_SESSION_START_MAX_CHARS": str(tight_cap)}
    )["hookSpecificOutput"]["additionalContext"]
    assert len(ctx_capped) <= tight_cap
    assert len(ctx_capped) < len(ctx_enabled)

    # 7. Silent when linters.json disables scilintr or is absent
    repo_dis = _write_health_repo_scaffold(
        tmp_path, "ah_hook_disabled", linters_text='{"linters": {"scilintr": false}}\n'
    )
    _write_lint_events(repo_dis / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl", noisy_rows_s1)
    _write_lint_events(repo_dis / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl", noisy_rows_s2)
    ctx_dis = _run_health_hook(repo_dis, session_id="t-dis")["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_dis

    repo_abs = _write_health_repo_scaffold(tmp_path, "ah_hook_absent", linters_text=None)
    _write_lint_events(repo_abs / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl", noisy_rows_s1)
    _write_lint_events(repo_abs / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl", noisy_rows_s2)
    ctx_abs = _run_health_hook(repo_abs, session_id="t-abs")["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_abs

    # 8. Silent when rule is healthy (>20% fixed), when only 1 session log exists, or when empty
    repo_healthy = _write_health_repo_scaffold(tmp_path, "ah_hook_healthy")
    _write_lint_events(
        repo_healthy / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl",
        [
            {"event": "resolved_fixed", "relpath": "analysis/a.py", "rule": "broad-exception"},
            {"event": "resolved_fixed", "relpath": "analysis/b.py", "rule": "broad-exception"},
            {"event": "unresolved_at_stop", "relpath": "analysis/c.py", "rule": "broad-exception"},
        ],
    )
    _write_lint_events(
        repo_healthy / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl",
        [
            {"event": "unresolved_at_stop", "relpath": "analysis/d.py", "rule": "broad-exception"},
            {"event": "unresolved_at_stop", "relpath": "analysis/e.py", "rule": "broad-exception"},
        ],
    )
    ctx_healthy = _run_health_hook(repo_healthy, session_id="t-healthy")[
        "hookSpecificOutput"
    ]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_healthy

    repo_one = _write_health_repo_scaffold(tmp_path, "ah_hook_one")
    _write_lint_events(
        repo_one / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl",
        noisy_rows_s1 + noisy_rows_s2,
    )
    ctx_one = _run_health_hook(repo_one, session_id="t-one")["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_one

    repo_empty = _write_health_repo_scaffold(tmp_path, "ah_hook_empty")
    (repo_empty / ".mycelium" / "sessions" / "s1").mkdir(parents=True)
    (repo_empty / ".mycelium" / "sessions" / "s2").mkdir(parents=True)
    (repo_empty / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl").write_text("", encoding="utf-8")
    (repo_empty / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl").write_text("", encoding="utf-8")
    ctx_empty = _run_health_hook(repo_empty, session_id="t-empty")["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_empty


def test_session_start_telemetry_alert_symlinks_corrupt_and_build_summary_line(
    tmp_path: Path,
) -> None:
    """Symlink safety, corrupt inputs, build_summary_line isolation, and single-line sanitization."""
    outside_target = tmp_path / "outside.json"
    outside_target.write_text('{"linters": {"scilintr": true}}\n', encoding="utf-8")
    outside_events = tmp_path / "outside.jsonl"
    _write_lint_events(
        outside_events,
        [
            {"event": "unresolved_at_stop", "relpath": "a.py", "rule": "broad-exception"}
            for _ in range(5)
        ],
    )

    # 1. Symlinked .living/linters.json refused
    repo_sym_l = _write_health_repo_scaffold(tmp_path, "ah_sym_linters", linters_text=None)
    (repo_sym_l / ".living" / "linters.json").symlink_to(outside_target)
    _write_lint_events(
        repo_sym_l / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl",
        [{"event": "unresolved_at_stop", "relpath": "a.py", "rule": "broad-exception"} for _ in range(3)],
    )
    _write_lint_events(
        repo_sym_l / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl",
        [{"event": "unresolved_at_stop", "relpath": "b.py", "rule": "broad-exception"} for _ in range(2)],
    )
    ctx_sym_l = _run_health_hook(repo_sym_l, session_id="t-sym-l")["hookSpecificOutput"][
        "additionalContext"
    ]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_sym_l
    assert al.is_any_linter_enabled(repo_sym_l) is False
    assert (
        ah.build_summary_line(repo_sym_l, only_if_linter_enabled=True) == ""
    )

    # 2. Symlinked session dir and symlinked event file ignored
    repo_sym_s = _write_health_repo_scaffold(tmp_path, "ah_sym_sess")
    outside_sdir = tmp_path / "outside_sdir"
    _write_lint_events(
        outside_sdir / "auto-lint-events.jsonl",
        [{"event": "unresolved_at_stop", "relpath": "a.py", "rule": "broad-exception"} for _ in range(5)],
    )
    (repo_sym_s / ".mycelium" / "sessions").mkdir(parents=True)
    (repo_sym_s / ".mycelium" / "sessions" / "s1").symlink_to(outside_sdir)
    s2 = repo_sym_s / ".mycelium" / "sessions" / "s2"
    s2.mkdir(parents=True)
    (s2 / "auto-lint-events.jsonl").symlink_to(outside_events)
    ctx_sym_s = _run_health_hook(repo_sym_s, session_id="t-sym-s")["hookSpecificOutput"][
        "additionalContext"
    ]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_sym_s

    # 3. Corrupt linters.json and corrupt JSONL lines fail open
    repo_corrupt = _write_health_repo_scaffold(
        tmp_path, "ah_corrupt", linters_text="{broken-json"
    )
    (repo_corrupt / ".mycelium" / "sessions" / "s1").mkdir(parents=True)
    (repo_corrupt / ".mycelium" / "sessions" / "s2").mkdir(parents=True)
    (repo_corrupt / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl").write_text(
        "{corrupt\n", encoding="utf-8"
    )
    (repo_corrupt / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl").write_text(
        "{still-corrupt\n", encoding="utf-8"
    )
    ctx_corrupt = _run_health_hook(repo_corrupt, session_id="t-corrupt")[
        "hookSpecificOutput"
    ]["additionalContext"]
    assert "MYCELIUM SUMMARY" in ctx_corrupt
    assert "MYCELIUM TELEMETRY ALERT" not in ctx_corrupt

    # 4. Unit + CLI: --only-if-linter-enabled gating vs report history, unused malformed ledgers, newline sanitization
    repo_unit = _write_health_repo_scaffold(
        tmp_path, "ah_unit", linters_text='{"linters": {"scilintr": true}}\n'
    )
    _write_lint_events(
        repo_unit / ".mycelium" / "sessions" / "s1" / "auto-lint-events.jsonl",
        [
            {"event": "unresolved_at_stop", "relpath": "a.py", "rule": "weird\nrule\tname"},
            {"event": "unresolved_at_stop", "relpath": "a.py", "rule": "weird\nrule\tname"},
            {"event": "unresolved_at_stop", "relpath": "a.py", "rule": "weird\nrule\tname"},
        ],
    )
    _write_lint_events(
        repo_unit / ".mycelium" / "sessions" / "s2" / "auto-lint-events.jsonl",
        [
            {"event": "unresolved_at_stop", "relpath": "b.py", "rule": "weird\nrule\tname"},
            {"event": "unresolved_at_stop", "relpath": "b.py", "rule": "weird\nrule\tname"},
        ],
    )
    # Break recall-ledger.json and hardening-queue.json on purpose: build_summary_line skips both
    (repo_unit / ".mycelium" / "recall-ledger.json").write_text("{corrupt", encoding="utf-8")
    (repo_unit / ".mycelium" / "hardening-queue.json").write_text("{corrupt", encoding="utf-8")

    line_enabled = ah.build_summary_line(repo_unit, only_if_linter_enabled=True)
    assert "MYCELIUM TELEMETRY ALERT" in line_enabled
    assert "weird rule name" in line_enabled
    assert "\n" not in line_enabled

    # Disable linter: summary-line --only-if-linter-enabled returns "", but report still includes historical noisy_rules
    (repo_unit / ".living" / "linters.json").write_text(
        '{"linters": {"scilintr": false}}\n', encoding="utf-8"
    )
    cli_sum_off = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_DIR / "adaptive_health.py"),
            "summary-line",
            "--repo",
            str(repo_unit),
            "--only-if-linter-enabled",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    assert cli_sum_off.stdout == ""

    cli_sum_unfiltered = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT_DIR / "adaptive_health.py"),
            "summary-line",
            "--repo",
            str(repo_unit),
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "MYCELIUM TELEMETRY ALERT" in cli_sum_unfiltered.stdout
    assert "\n" not in cli_sum_unfiltered.stdout.strip()

    report_data = ah.build_adaptive_health(repo_unit)
    assert len(report_data["auto_lint"]["noisy_rules"]) == 1
