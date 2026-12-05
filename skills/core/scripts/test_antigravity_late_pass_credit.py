"""Antigravity forwards a command's pass late; credit needs the change frozen before it ran.

Antigravity reads a re-run's exit-0 result from the transcript at the next PreInvocation or
Stop, after the model may already have edited files again. Without the re-run's own
PreToolUse freeze (an App/CLI ``run_command`` with arguments the adapter cannot settle,
such as ``NotificationTimeoutSeconds``, ``IsDaemon`` or ``BypassSandbox``, or a lost hook),
file digests read at forward time cannot tell an edit before the run from one after it,
so such a pass must close without credit. Claude Code and Codex deliver PostToolUse right
after the run and keep their existing behaviour.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import recall_attribution as ra  # noqa: E402
from test_tier3_adaptive_telemetry import _append_step, _setup_antigravity_env  # noqa: E402

CMD = "pytest tests/test_nan_weights.py"
FAIL = (
    "Created At: a\nCompleted At: b\nCommand exited with code 1.\n\n"
    "Command output:\nValueError: Input contains NaN weights\n"
)
PASS = "Created At: a\nCompleted At: b\nCommand exited with code 0.\n\nCommand output:\n1 passed in 0.14s\n"
EDIT_DONE = "Created At: x\nCompleted At: y\nok"

# (host, brain directory under ~/.gemini)
HOSTS = [("antigravity-cli", "antigravity-cli"), ("antigravity-app", "antigravity")]
UNSETTLED_ARGS = [
    {"NotificationTimeoutSeconds": 60},
    {"IsDaemon": True},
    {"BypassSandbox": True},
]


def _env(tmp_path, monkeypatch, brain_name):
    ag, cid, repo, _tx, p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    brain = tmp_path / "home/.gemini" / brain_name / "brain" / cid
    logs = brain / ".system_generated/logs"
    logs.mkdir(parents=True)
    tx = logs / "transcript_full.jsonl"
    tx.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}) + "\n",
        encoding="utf-8",
    )
    return ag, repo, tx, {**p, "artifactDirectoryPath": str(brain), "transcriptPath": str(tx)}, script


def _credit(repo: Path) -> int:
    return sum(e.get("verified_crash_resolved", 0) for e in ra.load_ledger(repo)["entries"].values())


def _recovery_events(repo: Path) -> list[dict]:
    out = []
    for f in (repo / ".mycelium").rglob("active-recall-events.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("mode") == "recovery":
                out.append(rec)
    return out


def _fail_once(ag, host, tx, p, repo):
    """Step 1 plans the command, step 2 fails it; the next PreInvocation forwards the failure."""
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=1, lastUserInput="fix nan"), host=host)
    _append_step(tx, step_index=1, source="MODEL", type="PLANNER_RESPONSE", status="DONE",
                 tool_calls=[{"name": "run_command", "args": {"CommandLine": CMD}}])
    _append_step(tx, step_index=2, source="MODEL", type="GENERIC", status="DONE", content=FAIL)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=3, lastUserInput="fix nan"), host=host)
    assert (repo / ".mycelium" / ".pending-recovery").is_file()


def _pre(ag, host, p, step, name, args):
    return ag.pre_tool_use({**p, "stepIdx": step, "toolCall": {"name": name, "args": args}},
                           host, deadline=time.monotonic() + 2.0)


def _stop(ag, host, p, steps):
    ag.dispatch("Stop", dict(p, initialNumSteps=steps, fullyIdle=True,
                             terminationReason="NO_TOOL_CALL", executionNum=0), host=host)


def _rerun_then_late_edit(ag, host, tx, p, script, rerun_args, *, deliver_pre=True, edit_after=True):
    """Step 3 plans [re-run, edit]; step 4 passes; step 5 edits the file after the pass."""
    calls = [{"name": "run_command", "args": rerun_args}]
    if edit_after:
        calls.append({"name": "edit_file", "args": {"Path": str(script)}})
    observed = _pre(ag, host, p, 4, "run_command", rerun_args) if deliver_pre else None
    _append_step(tx, step_index=3, source="MODEL", type="PLANNER_RESPONSE", status="DONE", tool_calls=calls)
    _append_step(tx, step_index=4, source="MODEL", type="GENERIC", status="DONE", content=PASS)
    if edit_after:
        _pre(ag, host, p, 5, "edit_file", {"Path": str(script)})
        script.write_text("weights = [9.0]\n", encoding="utf-8")
        _append_step(tx, step_index=5, source="MODEL", type="GENERIC", status="DONE", content=EDIT_DONE)
    _stop(ag, host, p, 6)
    return observed


@pytest.mark.parametrize("extra", UNSETTLED_ARGS, ids=lambda e: next(iter(e)))
@pytest.mark.parametrize("host,brain", HOSTS, ids=[h for h, _ in HOSTS])
def test_unsettled_args_rerun_then_late_edit_earns_no_credit(tmp_path, monkeypatch, host, brain, extra):
    ag, repo, tx, p, script = _env(tmp_path, monkeypatch, brain)
    _fail_once(ag, host, tx, p, repo)
    rerun_args = {"CommandLine": CMD, "WaitMsBeforeAsync": 500, "toolSummary": "x", **extra}
    observed = _rerun_then_late_edit(ag, host, tx, p, script, rerun_args)
    assert observed == [], "the re-run must take the unobserved path (no freeze)"
    assert _credit(repo) == 0
    events = _recovery_events(repo)
    assert [e["event"] for e in events] == ["recovered_unverifiable"], events
    assert events[0].get("reason") == "late_pass_unfrozen"


@pytest.mark.parametrize("host,brain", HOSTS, ids=[h for h, _ in HOSTS])
def test_lost_rerun_pre_tool_use_then_late_edit_earns_no_credit(tmp_path, monkeypatch, host, brain):
    ag, repo, tx, p, script = _env(tmp_path, monkeypatch, brain)
    _fail_once(ag, host, tx, p, repo)
    _rerun_then_late_edit(ag, host, tx, p, script, {"CommandLine": CMD}, deliver_pre=False)
    assert _credit(repo) == 0
    assert [e["event"] for e in _recovery_events(repo)] == ["recovered_unverifiable"]


@pytest.mark.parametrize("extra", [{}, {"NotificationTimeoutSeconds": 60}], ids=["plain", "unsettled"])
@pytest.mark.parametrize("host,brain", HOSTS, ids=[h for h, _ in HOSTS])
def test_rerun_without_any_edit_earns_no_credit(tmp_path, monkeypatch, host, brain, extra):
    ag, repo, tx, p, script = _env(tmp_path, monkeypatch, brain)
    _fail_once(ag, host, tx, p, repo)
    _rerun_then_late_edit(ag, host, tx, p, script, {"CommandLine": CMD, **extra}, edit_after=False)
    assert _credit(repo) == 0
    assert [e["event"] for e in _recovery_events(repo)] == ["recovered_without_change"]


@pytest.mark.parametrize("edit_after_too", [False, True], ids=["edit_before", "edit_before_and_after"])
@pytest.mark.parametrize("host,brain", HOSTS, ids=[h for h, _ in HOSTS])
def test_plain_rerun_after_edit_still_earns_credit(tmp_path, monkeypatch, host, brain, edit_after_too):
    """Step 3 plans [edit, re-run]: the edit (step 4) lands before the frozen re-run passes (step 5)."""
    ag, repo, tx, p, script = _env(tmp_path, monkeypatch, brain)
    _fail_once(ag, host, tx, p, repo)
    rerun_args = {"CommandLine": CMD}
    assert _pre(ag, host, p, 4, "edit_file", {"Path": str(script)})
    script.write_text("weights = [1.0, 2.0]\n", encoding="utf-8")
    assert _pre(ag, host, p, 5, "run_command", rerun_args), "plain args must be frozen"
    calls = [{"name": "edit_file", "args": {"Path": str(script)}}, {"name": "run_command", "args": rerun_args}]
    if edit_after_too:
        calls.append({"name": "edit_file", "args": {"Path": str(script)}})
    _append_step(tx, step_index=3, source="MODEL", type="PLANNER_RESPONSE", status="DONE", tool_calls=calls)
    _append_step(tx, step_index=4, source="MODEL", type="GENERIC", status="DONE", content=EDIT_DONE)
    _append_step(tx, step_index=5, source="MODEL", type="GENERIC", status="DONE", content=PASS)
    if edit_after_too:
        _pre(ag, host, p, 6, "edit_file", {"Path": str(script)})
        script.write_text("weights = [3.0]\n", encoding="utf-8")
        _append_step(tx, step_index=6, source="MODEL", type="GENERIC", status="DONE", content=EDIT_DONE)
    _stop(ag, host, p, 7)
    assert _credit(repo) == 1
    assert [e["event"] for e in _recovery_events(repo)] == ["verified_crash_resolved"]


@pytest.mark.parametrize("late", [False, True], ids=["in_time_post", "late_pass"])
def test_unfrozen_pass_fallback_kept_for_in_time_post_tool_use(tmp_path, monkeypatch, late):
    """Claude Code / Codex deliver PostToolUse right after the run: the digest fallback still
    credits an unfrozen pass there. Only a late (Antigravity) pass loses it."""
    _ag, _cid, repo, _tx, _p, script = _setup_antigravity_env(tmp_path, monkeypatch)
    sid = "late-pass-unit"
    base = {"session_id": sid, "cwd": str(repo)}
    ar.run_active_recall({**base, "hook_event_name": "PostToolUseFailure", "tool_name": "Bash",
                          "tool_input": {"command": CMD}, "error": "ValueError: Input contains NaN weights"})
    assert (repo / ".mycelium" / ".pending-recovery").is_file()
    ar.run_active_recall({**base, "hook_event_name": "PreToolUse", "tool_name": "Edit",
                          "tool_input": {"file_path": str(script)}})
    script.write_text("weights = [1.0]\n", encoding="utf-8")
    # No PreToolUse for the re-run: nothing froze pre_run_change.
    res = ar.run_active_recall(
        {**base, "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": CMD},
         "tool_response": {"exit_code": 0, "stdout": "1 passed in 0.14s"}},
        late_pass=late,
    )
    assert res["status"] == ("recovered_unverifiable" if late else "verified_crash_resolved")
