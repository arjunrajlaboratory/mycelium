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


# ---- The lint Stop summary is telemetry: it never spends a later root's Stop budget ----------

import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

import antigravity_hooks as app_ag  # noqa: E402  (the module the App fixtures dispatch through)
from test_antigravity_app import (APP_ROOT, CID as APP_CID, app, doubles,  # noqa: E402,F401
                                  home, native_payload, stop as app_stop)


@pytest.fixture
def two_roots(home, doubles, tmp_path, monkeypatch):  # noqa: F811
    """An App conversation over two opted-in roots, the first with auto-lint state, on a fake clock."""
    home, repo = home
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    payload = dict(native_payload(home, repo, APP_ROOT), workspacePaths=[str(repo), str(second)])
    roots = app_ag.roots_for(payload)
    assert len(roots) == 2
    state = roots[0] / ".mycelium" / "sessions" / APP_CID / "auto-lint-state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"files": {}}), encoding="utf-8")
    clock = [1000.0]
    monkeypatch.setattr(app_ag.time, "monotonic", lambda: clock[0])
    app("PreInvocation", payload)
    return roots, payload, doubles, clock


def _turn(root):
    path = Path(root) / ".mycelium/antigravity-app" / APP_CID / "native-state.json"
    return json.loads(path.read_text())["turns"]["0"]


def test_slow_lint_summary_in_one_root_never_defers_another_roots_stop(two_roots, monkeypatch):
    """Regression: each root ran its lint Stop summary before the next root finalized, so a
    slow linter in the first root spent the shared App Stop budget and the second root's
    required finalization was deferred ("No time remains ...") for telemetry."""
    import auto_lint

    roots, payload, calls, clock = two_roots
    summaries = []

    def slow_summary(root, session_id="", **kw):
        # Every root's required Stop work is already persisted when telemetry starts.
        summaries.append((Path(root), session_id, [_turn(r)["status"] for r in roots], kw.get("deadline")))
        clock[0] += app_ag.APP_STOP_BUDGET_SECONDS + 10  # a linter far slower than the budget
        return {"status": "clean", "unresolved_count": 0, "summary_line": ""}

    monkeypatch.setattr(auto_lint, "record_stop_summary", slow_summary)
    assert app("Stop", app_stop(payload)) == {}
    assert [_turn(r)["status"] for r in roots] == ["accepted", "accepted"]
    stop_checks = [d["cwd"] for _, name, d in calls if name == "mycelium-stop-check.sh"]
    assert stop_checks == [str(r) for r in roots]
    assert [(r, s, st) for r, s, st, _ in summaries] == [(roots[0], APP_CID, ["accepted", "accepted"])]
    deadline = summaries[0][3]
    assert deadline is not None and deadline <= 1000.0 + app_ag.APP_STOP_BUDGET_SECONDS


def test_lint_summary_is_skipped_when_no_stop_budget_remains(two_roots, monkeypatch):
    """Required work that used the shared budget leaves none for telemetry: the summary is
    skipped, not run past the host's Stop timeout, and the findings stay open for a later Stop."""
    import auto_lint

    roots, payload, calls, clock = two_roots
    summaries = []
    monkeypatch.setattr(auto_lint, "record_stop_summary",
                        lambda root, session_id="", **kw: summaries.append(session_id) or {})
    original = app_ag.run_hook

    def slow_stop_check(name, data, root, plugin, **kw):
        if name == "mycelium-stop-check.sh" and Path(root) == roots[-1]:
            # finalization leaves less than the minimum a summary needs
            clock[0] += app_ag.APP_STOP_BUDGET_SECONDS - app_ag.STOP_LINT_MIN_SECONDS / 2
        return original(name, data, root, plugin, **kw)

    monkeypatch.setattr(app_ag, "run_hook", slow_stop_check)
    assert app("Stop", app_stop(payload)) == {}
    assert [_turn(r)["status"] for r in roots] == ["accepted", "accepted"]
    assert summaries == []


def test_preinvocation_lint_of_missed_edits_stays_inside_the_startup_budget(home, doubles, monkeypatch):  # noqa: F811
    """Edit-time lint is advisory: the PreInvocation pass over edits whose callback was missed
    used 8 s per file whatever the hook's budget, so a few files outran the 45 s hook. Each run
    now fits what is left; an edit left unlinted is linted by a later PreInvocation."""
    import auto_lint

    home, repo = home
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    monkeypatch.setattr(auto_lint, "linter_opted_in", lambda *a, **k: True)
    payload = native_payload(home, repo, APP_ROOT)
    app("PreInvocation", payload)
    steps = list(range(2, 9))
    edits = [{"step": s, "source_step": s, "path": str(repo / f"fit{s}.py")} for s in steps]
    monkeypatch.setattr(app_ag.app_store, "recover_edits",
                        lambda *a, **k: {"status": "ok", "edits": edits, "rejected": {}})
    clock, timeouts = [1000.0], []
    monkeypatch.setattr(app_ag.time, "monotonic", lambda: clock[0])
    original = app_ag.run_hook

    def slow_lint(name, data, root, plugin, **kw):
        if name == "mycelium-auto-lint.sh":
            timeouts.append(kw.get("timeout"))
            clock[0] += kw.get("timeout") or 8  # each run uses all the time it is given
            return {}
        return original(name, data, root, plugin, **kw)

    monkeypatch.setattr(app_ag, "run_hook", slow_lint)
    app("PreInvocation", dict(payload, initialNumSteps=10))
    assert clock[0] - 1000.0 <= app_ag.STARTUP_BUDGET_SECONDS
    assert 0 < len(timeouts) < len(steps)
    # A run is started only with its full allowance: one cut short is marked done and
    # would never be retried.
    assert set(timeouts) == {app_ag.LINT_EDIT_TIMEOUT_SECONDS}
    linted = {k for k in _turn(repo)["actions"] if k.endswith(":auto-lint")}
    assert len(linted) == len(timeouts)
    # The next PreInvocation has a fresh budget and lints the rest, each once.
    app("PreInvocation", dict(payload, initialNumSteps=11))
    assert {k for k in _turn(repo)["actions"] if k.endswith(":auto-lint")} == {f"{s}:auto-lint" for s in steps}
    assert len(timeouts) == len(steps)
