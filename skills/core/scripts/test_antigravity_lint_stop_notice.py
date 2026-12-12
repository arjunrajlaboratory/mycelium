"""Antigravity delivers the auto-lint Stop summary at the next turn's PreInvocation.

An accepted Antigravity Stop answers ``{}``: the host shows nothing from it to the
user or the model, and its only other answer (``continue``) asks for another model
turn. So the summary line Claude Code puts in the accepted Stop's ``systemMessage``
is queued in the conversation's native state at Stop and injected at the next
PreInvocation, worded for the agent to relay. It is re-sent until the host's own
transcript records the injection (a ``SYSTEM_SDK`` record carrying its token), as
post-action reminders are. With two workspace roots the summary and the edit-time
advisory headers name their root.
"""

import json
import subprocess
from pathlib import Path

import pytest

from test_antigravity_hooks import CID, ag, append, native  # noqa: F401  (fixture)

pytestmark = pytest.mark.platform

LINE = ("MYCELIUM AUTO-LINT SUMMARY: 2 unaddressed scilintr finding(s) in 1 file(s) "
        "(unchecked-merge x1, unannotated-filter x1; e.g. analysis/join/run.py:5). "
        "Fix or waive with # ANALYSIS_OK[rule]: <reason>.")


def _stop(payload, **kw):
    return {**payload, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL", "error": "",
            "executionNum": 0, **kw}


def _lint_state(root):
    path = root / ".mycelium" / "sessions" / CID / "auto-lint-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"files": {}}), encoding="utf-8")


def _state(root):
    return json.loads(next((root / ".mycelium").rglob("native-state.json")).read_text())


def _message(response):
    return response["injectSteps"][0]["ephemeralMessage"] if response else ""


@pytest.fixture
def summary(native, monkeypatch):  # noqa: F811
    """The lint Stop summary of each root, as auto_lint would return it."""
    import auto_lint

    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    _lint_state(native[0])
    lines = {}

    def fake(root, session_id="", **_kw):
        line = lines.get(Path(root), "")
        return {"status": "unresolved" if line else "clean", "summary_line": line,
                "unresolved_count": 2 if line else 0}

    monkeypatch.setattr(auto_lint, "record_stop_summary", fake)
    lines[native[0]] = LINE
    return lines


def _next_turn(transcript, payload, step):
    append(transcript, step_index=step, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    return dict(payload, initialNumSteps=step + 1)


def test_accepted_stop_summary_reaches_the_next_turns_preinvocation(native, summary):  # noqa: F811
    repo, transcript, p, _ = native
    ag.dispatch("PreInvocation", p)
    # Stop itself still answers nothing: it never blocks or asks for a continuation.
    assert ag.dispatch("Stop", _stop(p)) == {}
    turn2 = _next_turn(transcript, p, 10)
    shown = _message(ag.dispatch("PreInvocation", turn2))
    assert LINE in shown
    assert "tell the user" in shown.lower()
    token = f"{CID}-turn-0-lint"
    assert f"[Mycelium reminder {token}]" in shown
    # Re-sent until the host's transcript shows it delivered...
    assert LINE in _message(ag.dispatch("PreInvocation", dict(turn2, initialNumSteps=12)))
    # ...a model record quoting the token proves nothing...
    append(transcript, step_index=12, source="MODEL", type="PLANNER_RESPONSE", status="DONE",
           content=f"[Mycelium reminder {token}]")
    assert LINE in _message(ag.dispatch("PreInvocation", dict(turn2, initialNumSteps=13)))
    # ...the host's own record of the injection does, and then it is gone for good.
    append(transcript, step_index=13, source="SYSTEM_SDK", type="SYSTEM_MESSAGE", status="DONE",
           content=shown)
    assert LINE not in _message(ag.dispatch("PreInvocation", dict(turn2, initialNumSteps=14)))
    assert not _state(repo).get("stop_notices")


def test_a_notice_delivered_in_the_last_invocation_is_acknowledged_at_stop(native, summary):  # noqa: F811
    """A turn with one model call sees the notice once; its Stop reads the transcript, so the
    following turn does not get it again."""
    repo, transcript, p, _ = native
    ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", _stop(p))
    summary[repo] = ""  # turn 10 leaves nothing new open
    turn2 = _next_turn(transcript, p, 10)
    shown = _message(ag.dispatch("PreInvocation", turn2))
    assert LINE in shown
    append(transcript, step_index=11, source="SYSTEM_SDK", type="EPHEMERAL_MESSAGE", status="DONE",
           content=shown)
    assert ag.dispatch("Stop", _stop(turn2)) == {}
    assert not _state(repo).get("stop_notices")
    assert LINE not in _message(ag.dispatch("PreInvocation", _next_turn(transcript, p, 20)))


def test_clean_or_unaccepted_stops_queue_nothing(native, summary):  # noqa: F811
    repo, transcript, p, _ = native
    summary[repo] = ""
    ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", _stop(p))
    assert "AUTO-LINT SUMMARY" not in _message(ag.dispatch("PreInvocation", _next_turn(transcript, p, 10)))
    summary[repo] = LINE
    p20 = _next_turn(transcript, p, 20)
    ag.dispatch("PreInvocation", p20)
    ag.dispatch("Stop", _stop(p20, terminationReason="CANCELLED"))
    assert "AUTO-LINT SUMMARY" not in _message(ag.dispatch("PreInvocation", _next_turn(transcript, p, 30)))
    assert not _state(repo).get("stop_notices")


def test_malformed_queued_notices_are_dropped_not_fatal(native, summary):  # noqa: F811
    """The queue is telemetry: a damaged one must not stop lifecycle tracking."""
    repo, transcript, p, _ = native
    ag.dispatch("PreInvocation", p)
    path = next((repo / ".mycelium").rglob("native-state.json"))
    for bad in ([], {"not-a-token": "x"}, {f"{CID}-turn-0-lint": 7}):
        state = json.loads(path.read_text())
        state["stop_notices"] = bad
        path.write_text(json.dumps(state))
        assert "NATIVE-START" in _message(ag.dispatch("PreInvocation", p))
    assert ag.dispatch("Stop", _stop(p)) == {}
    assert LINE in _message(ag.dispatch("PreInvocation", _next_turn(transcript, p, 10)))


def test_a_failed_queue_write_never_changes_the_stop(native, summary, monkeypatch):  # noqa: F811
    repo, transcript, p, _ = native
    ag.dispatch("PreInvocation", p)
    real = ag.durable_lock
    calls = []

    def lock(root, name, timeout=None):
        calls.append(timeout)
        if len(calls) > 1:  # the Stop's own lock is the first; the queue write's is refused
            raise ag.LockError("busy")
        return real(root, name, timeout=timeout)

    monkeypatch.setattr(ag, "durable_lock", lock)
    assert ag.dispatch("Stop", _stop(p)) == {}
    assert _state(repo)["turns"]["0"]["status"] == "accepted"
    # The queue write waits only briefly for the lock.
    assert calls[1] is not None and calls[1] <= ag.STOP_NOTICE_LOCK_SECONDS


def test_queued_notices_are_bounded(native, summary):  # noqa: F811
    repo, transcript, p, _ = native
    payload = p
    for step in range(0, 10 * (ag.MAX_STOP_NOTICES + 2), 10):
        if step:
            payload = _next_turn(transcript, p, step)
        ag.dispatch("PreInvocation", payload)
        ag.dispatch("Stop", _stop(payload))
    notices = _state(repo)["stop_notices"]
    assert len(notices) == ag.MAX_STOP_NOTICES
    last = 10 * (ag.MAX_STOP_NOTICES + 1)
    assert f"{CID}-turn-{last}-lint" in notices  # the newest are kept


# ---- Two workspace roots: say which root a summary or an advisory belongs to ------------------


@pytest.fixture
def two(native, summary, tmp_path):  # noqa: F811
    repo, transcript, p, calls = native
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    _lint_state(second)
    summary[second] = LINE
    payload = dict(p, workspacePaths=[str(repo), str(second)])
    assert len(ag.roots_for(payload)) == 2
    return repo, second, transcript, payload


def test_two_roots_each_name_their_root_in_the_summary(two):
    repo, second, transcript, payload = two
    ag.dispatch("PreInvocation", payload)
    assert ag.dispatch("Stop", _stop(payload)) == {}
    shown = _message(ag.dispatch("PreInvocation", _next_turn(transcript, payload, 10)))
    assert shown.count("MYCELIUM AUTO-LINT SUMMARY") == 2
    assert f"MYCELIUM AUTO-LINT SUMMARY ({repo.name}):" in shown
    assert f"MYCELIUM AUTO-LINT SUMMARY ({second.name}):" in shown


def test_one_root_summary_keeps_its_wording(native, summary):  # noqa: F811
    repo, transcript, p, _ = native
    ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", _stop(p))
    shown = _message(ag.dispatch("PreInvocation", _next_turn(transcript, p, 10)))
    assert "MYCELIUM AUTO-LINT SUMMARY: 2 unaddressed" in shown


def test_roots_with_the_same_name_are_named_by_path(native, summary, tmp_path):  # noqa: F811
    repo, transcript, p, _ = native
    other = tmp_path / "elsewhere" / repo.name
    other.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / ".living").mkdir()
    _lint_state(other)
    summary[other] = LINE
    payload = dict(p, workspacePaths=[str(repo), str(other)])
    ag.dispatch("PreInvocation", payload)
    ag.dispatch("Stop", _stop(payload))
    shown = _message(ag.dispatch("PreInvocation", _next_turn(transcript, payload, 10)))
    assert f"MYCELIUM AUTO-LINT SUMMARY ({repo}):" in shown
    assert f"MYCELIUM AUTO-LINT SUMMARY ({other}):" in shown


def _advisory(relpath):
    return {"hookSpecificOutput": {"additionalContext": (
        f"MYCELIUM AUTO-LINT (scilintr — {relpath}):\n- L5 [unchecked-merge]: merge\n"
        "Fix these scientific commitments or add a structured waiver.")}}


def _lint_edits(monkeypatch, roots, transcript, payload):
    import auto_lint

    monkeypatch.setattr(auto_lint, "linter_opted_in", lambda *a, **k: True)
    real = ag.run_hook

    def hook(name, data, root, plugin, **kw):
        if name == "mycelium-auto-lint.sh":
            path = Path(data["tool_input"]["file_path"])
            return _advisory(path.relative_to(root).as_posix())
        return real(name, data, root, plugin, **kw)

    monkeypatch.setattr(ag, "run_hook", hook)
    ag.dispatch("PreInvocation", payload)
    for step, root in enumerate(roots, start=2):
        target = root / "analysis/join/run.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n")
        append(transcript, step_index=step, source="MODEL", type="CODE_ACTION", status="DONE")
        edit = {"stepIdx": step, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
        ag.dispatch("PostToolUse", dict(payload, error="", **edit))
    return _message(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=10)))


def test_two_roots_name_their_root_in_edit_advisories(two, monkeypatch):
    repo, second, transcript, payload = two
    shown = _lint_edits(monkeypatch, [repo, second], transcript, payload)
    assert f"MYCELIUM AUTO-LINT (scilintr — {repo.name}: analysis/join/run.py):" in shown
    assert f"MYCELIUM AUTO-LINT (scilintr — {second.name}: analysis/join/run.py):" in shown
    assert "MYCELIUM AUTO-LINT (scilintr — analysis/join/run.py):" not in shown


def test_one_root_edit_advisory_keeps_its_header(native, summary, monkeypatch):  # noqa: F811
    repo, transcript, p, _ = native
    shown = _lint_edits(monkeypatch, [repo], transcript, p)
    assert "MYCELIUM AUTO-LINT (scilintr — analysis/join/run.py):" in shown
