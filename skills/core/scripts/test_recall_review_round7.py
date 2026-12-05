"""Round-7 review regressions for active recall: the data frame is budgeted, and a lesson's
error-match reason survives display truncation."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import memory_index as mi  # noqa: E402
from test_active_recall import _make_sample_repo  # noqa: E402

pytestmark = pytest.mark.platform

NAN_ERR = "ValueError: Input contains NaN weights"
SCORE = "python3 analysis/spatial/score_neighborhood.py"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    return _make_sample_repo(tmp_path)


def _fail(repo: Path, sid: str, cmd: str = SCORE, err: str = NAN_ERR) -> dict:
    return ar.run_active_recall({"cwd": str(repo), "hook_event_name": "PostToolUseFailure", "session_id": sid,
                                 "tool_name": "Bash", "tool_input": {"command": cmd}, "error": f"Exit code 1\n{err}"})


def _events(repo: Path, sid: str) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] if p.is_file() else []


def _ctx(res: dict) -> str:
    out = res.get("hook_output") or {}
    return str((out.get("hookSpecificOutput") or {}).get("additionalContext") or "")


def _shown_whole(ctx: str, eid: str) -> bool:
    """The lesson's own line is in the output: its id and the start of its title."""
    return re.search(rf"^- \[{re.escape(eid)} \|[^\]]*\] \S", ctx, re.MULTILINE) is not None


def _add_nan_lessons(repo: Path, n: int) -> None:
    p = repo / ".living" / "learnings.md"
    extra = "".join(
        f"\n### [2026-11-{12 + i}] NaN weights lesson {i} for quantile_transform\n"
        "- **Category:** failure\n"
        f"- **Rule:** Variant {i}: drop rows whose weights are NaN before quantile_transform, or it raises "
        "`ValueError: Input contains NaN weights` in the scoring step.\n"
        "- **Tags:** scipy, crash\n"
        for i in range(n)
    )
    p.write_text(p.read_text(encoding="utf-8") + extra, encoding="utf-8")


# --- 1. The "Project notes" frame is part of the budget ------------------------------------


@pytest.mark.parametrize("cap", [120, 160, 200, 260, 320, 420])
def test_every_lesson_marked_shown_was_emitted_whole(
    repo: Path, monkeypatch: pytest.MonkeyPatch, cap: int
) -> None:
    monkeypatch.setenv("MYCELIUM_RECALL_ANCHOR_MAX_CHARS", str(cap))
    _add_nan_lessons(repo, 2)
    res = _fail(repo, f"s-frame-{cap}")
    ctx = _ctx(res)
    assert len(ctx) <= cap and res["chars_injected"] == len(ctx)
    assert "... [trimmed]" not in ctx, "the frame is reserved before selection, never clipped after it"
    for eid in res.get("injected_ids") or []:
        assert _shown_whole(ctx, eid), (eid, ctx)
    row = _events(repo, f"s-frame-{cap}")[-1]
    for eid in row["injected_ids"]:
        assert _shown_whole(ctx, eid), (eid, ctx)
    if not ctx:
        assert not row["injected_ids"] and not row["injected_keys"]


def test_lesson_too_large_for_the_budget_is_not_marked_shown(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_RECALL_ANCHOR_MAX_CHARS", "120")
    res = _fail(repo, "s-frame-small")
    assert res["hook_output"] is None and not res.get("injected_ids")
    state = json.loads((repo / ".mycelium" / "sessions" / "s-frame-small" / "active-recall-state.json")
                       .read_text(encoding="utf-8"))
    assert not state["error_injected_keys"] and state["total_chars_injected"] == 0


def test_fit_keeps_frame_and_lessons_within_the_cap(repo: Path) -> None:
    _add_nan_lessons(repo, 3)
    items = mi.query_index(repo / ".living", mode="anchor", command=SCORE, error=NAN_ERR,
                           max_results=6, max_chars=100_000, include_quarantined=True)["matches"]
    assert len(items) >= 3
    for cap in range(0, 1400, 7):
        text, delivered = ar._fit_recall(items, cap, detail_level="full")
        assert len(text) <= cap
        assert bool(text) == bool(delivered)
        if text:
            assert text.startswith(ar.RECALL_DATA_FRAME + "\n")
            assert all(_shown_whole(text, m["entry_id"]) for m in delivered)
            assert [m["entry_id"] for m in delivered] == [m["entry_id"] for m in items[: len(delivered)]]


def test_lock_time_reformat_also_reserves_the_frame(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another call records a lesson and spends budget between the query and the lock."""
    _add_nan_lessons(repo, 2)
    sid = "s-frame-lock"
    monkeypatch.setenv("MYCELIUM_RECALL_SESSION_MAX_CHARS", "2000")
    first = ar._load_state
    calls = {"n": 0}
    raced: dict = {}

    def racing_load(path: Path) -> dict:
        st = first(path)
        calls["n"] += 1
        if calls["n"] == 2:  # the fresh read inside the lock
            top = mi.query_index(repo / ".living", mode="anchor", command=SCORE, error=NAN_ERR,
                                 max_results=1, max_chars=100_000, include_quarantined=True)["matches"][0]
            raced["key"] = top["canonical_key"]
            st["error_injected_keys"].append(top["canonical_key"])
            st["total_chars_injected"] = 2000 + ar.DEFAULT_REACTIVE_RESERVE_CHARS - 260
        return st

    monkeypatch.setattr(ar, "_load_state", racing_load)
    res = _fail(repo, sid)
    ctx = _ctx(res)
    assert calls["n"] >= 2 and raced
    assert len(ctx) <= 260 and "... [trimmed]" not in ctx
    for eid in res.get("injected_ids") or []:
        assert _shown_whole(ctx, eid), (eid, ctx)
    assert raced["key"] not in _events(repo, sid)[-1]["injected_keys"]


# --- 2. A lesson that matched the error keeps that reason after it has been shown ----------


def test_deduped_lesson_keeps_its_error_reason_beyond_the_display_budget(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two lessons name the error; only one fits at a time. Both stay error-matched once shown."""
    monkeypatch.setenv("MYCELIUM_RECALL_ANCHOR_MAX_CHARS", "420")
    _add_nan_lessons(repo, 1)
    sid = "s-reason"
    for _ in range(4):
        _fail(repo, sid)
    rows = [r for r in _events(repo, sid) if r.get("confirmed_failure")]
    assert len(rows) == 4
    assert all(len(r["injected_keys"]) <= 1 for r in rows), "the budget lets one lesson through per failure"
    # Lessons shown because they named the error, in whichever failure they fitted.
    named = [k for r in rows for k in r["injected_keys"] if k in r["error_matched_keys"]]
    assert len(set(named)) >= 2, rows
    assert set(named) <= set(rows[-1]["deduped_keys"])
    assert set(named) <= set(rows[-1]["error_matched_keys"]), rows[-1]
    pend = json.loads((repo / ".mycelium" / "sessions" / sid / "pending-error-recovery.json")
                      .read_text(encoding="utf-8"))
    recs = list(pend["pending_by_cmd"].values())
    assert set(named) <= set(recs[0]["error_matched_keys"])


def test_reasons_come_from_the_one_query(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No second, display-limited lookup: every candidate's reasons come from the main query."""
    _add_nan_lessons(repo, 1)
    sid = "s-one-query"
    _fail(repo, sid)
    real = mi.query_index
    seen: list[int] = []

    def counting(*a, **kw):
        seen.append(kw.get("max_chars", 0))
        return real(*a, **kw)

    monkeypatch.setattr(mi, "query_index", counting)
    _fail(repo, sid)
    assert len(seen) == 1, seen
