"""Antigravity records auto-lint Stop outcomes only when a work cycle is accepted.

Claude Code fires no Stop on a user interrupt, and its Stop hook writes the lint
summary only on an accepted Stop. An Antigravity turn that ends incomplete
(cancelled, errored, or out of Stop retries) must not log its open findings as
``unresolved_at_stop`` ("ignored"): the agent was cut off, it did not leave them.
The findings stay active, so a later accepted Stop still rules on them.
"""

import json

import pytest

from test_antigravity_hooks import CID, ag, native  # noqa: F401  (fixture)

pytestmark = pytest.mark.platform


@pytest.fixture
def stop_summaries(native, monkeypatch):  # noqa: F811
    """Record each call into the lint Stop summary for this conversation."""
    import auto_lint

    repo = native[0]
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    state = repo / ".mycelium" / "sessions" / CID / "auto-lint-state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"files": {}}), encoding="utf-8")
    calls = []

    def fake_summary(root, session_id="", **_kw):
        calls.append(session_id)
        return {"status": "clean", "unresolved_count": 0, "summary_line": ""}

    monkeypatch.setattr(auto_lint, "record_stop_summary", fake_summary)
    return calls


def _stop(payload, **kw):
    return {**payload, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL", "error": "",
            "executionNum": 0, **kw}


def test_accepted_stop_records_lint_outcomes(native, stop_summaries):  # noqa: F811
    _, _, p, _ = native
    ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", _stop(p))
    assert stop_summaries == [CID]


@pytest.mark.parametrize(
    "end",
    [{"terminationReason": "CANCELLED"}, {"error": "model limit reached"}],
    ids=["cancelled", "errored"],
)
def test_cancelled_or_errored_turn_records_no_lint_outcomes(native, stop_summaries, end):  # noqa: F811
    repo, _, p, _ = native
    ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", dict(_stop(p), **end))
    state = json.loads(next((repo / ".mycelium").rglob("native-state.json")).read_text())
    assert state["turns"]["0"]["status"] == "incomplete"
    assert stop_summaries == []


def test_turn_out_of_stop_retries_records_no_lint_outcomes(native, stop_summaries, monkeypatch):  # noqa: F811
    repo, _, p, _ = native
    original = ag.run_hook

    def blocked(name, data, root, plugin, **kw):
        if name == "mycelium-stop-check.sh":
            return {"decision": "block", "reason": "Update the living layer"}
        return original(name, data, root, plugin, **kw)

    monkeypatch.setattr(ag, "run_hook", blocked)
    ag.dispatch("PreInvocation", p)
    for i in range(ag.MAX_STOP_RETRIES):
        assert ag.dispatch("Stop", _stop(p, executionNum=i))["decision"] == "continue"
        ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", _stop(p, executionNum=ag.MAX_STOP_RETRIES))
    state = json.loads(next((repo / ".mycelium").rglob("native-state.json")).read_text())
    assert state["turns"]["0"]["status"] == "incomplete"
    assert stop_summaries == []
