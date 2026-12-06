"""Round-8 review regressions for active recall: the formatter reports which lessons it
emitted, exclusions come before cross-tier title dedupe, and already-shown lessons keep
their reasons however crowded the query is."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import federated_recall as fr  # noqa: E402
import memory_index as mi  # noqa: E402
from test_active_recall import _make_sample_repo  # noqa: E402

pytestmark = pytest.mark.platform

NAN_ERR = "ValueError: Input contains NaN weights"
SCORE = "python3 analysis/spatial/score_neighborhood.py"
BRACKET_ERR = "KeyError: ['sample_column']"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    return tmp_path


@pytest.fixture()
def repo(env: Path) -> Path:
    return _make_sample_repo(env)


def _fail(repo: Path, sid: str, cmd: str = SCORE, err: str = NAN_ERR) -> dict:
    return ar.run_active_recall({"cwd": str(repo), "hook_event_name": "PostToolUseFailure", "session_id": sid,
                                 "tool_name": "Bash", "tool_input": {"command": cmd}, "error": f"Exit code 1\n{err}"})


def _events(repo: Path, sid: str) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] if p.is_file() else []


def _append(repo: Path, text: str) -> None:
    p = repo / ".living" / "learnings.md"
    p.write_text(p.read_text(encoding="utf-8") + text, encoding="utf-8")


def _heading(m: dict, detail_level: str) -> str:
    """The lesson's own heading, as the formatter writes it, through the first title character."""
    if detail_level == "pill":
        tag = str(m.get("tier_label") or m.get("date") or m.get("source_file") or "")
        return f"- [{m['entry_id']} | {tag}] "
    tier_label = str(m.get("tier_label") or "")
    tier_part = f"{tier_label} | " if (tier_label and tier_label != "local") else ""
    reasons = ", ".join(m["matched_by"][:3])
    return f"- [{m['entry_id']} | {tier_part}{m['date'] or 'undated'} | {reasons}] {m['title'][:1]}"


BRACKET_LESSON = (
    "\n### [2026-11-20] Sample sheet column renamed upstream\n"
    "- **Category:** failure\n"
    f"- **Rule:** The loader raises `{BRACKET_ERR}` when the sheet uses the old header; map it first.\n"
    "- **Tags:** loader\n"
)


# --- 1. Which lessons were emitted comes from the formatter, not from parsing its output --


def test_lesson_whose_reason_holds_a_bracket_is_shown(repo: Path) -> None:
    _append(repo, BRACKET_LESSON)
    res = _fail(repo, "s-bracket", err=BRACKET_ERR)
    ctx = res["hook_output"]["hookSpecificOutput"]["additionalContext"]
    assert "['sample_column']" in ctx
    row = _events(repo, "s-bracket")[-1]
    assert row["injected_ids"], (row, ctx)
    assert row["injected_ids"][0] in ctx


@pytest.mark.parametrize("detail_level", ["full", "pill"])
def test_every_emitted_lesson_shows_its_heading_at_every_budget(repo: Path, detail_level: str) -> None:
    _append(repo, BRACKET_LESSON)
    items = mi.query_index(repo / ".living", mode="anchor", command=SCORE, error=BRACKET_ERR,
                           max_results=6, max_chars=100_000, include_quarantined=True)["matches"]
    assert any("]" in r for m in items for r in m["matched_by"])
    for cap in range(0, 1400, 3):
        text, delivered = ar._fit_recall(items, cap, detail_level=detail_level)
        assert len(text) <= cap
        assert bool(text) == bool(delivered)
        for m in delivered:
            assert _heading(m, detail_level) in text, (cap, m["entry_id"], text)


# --- 4. A lesson whose heading fits is not dropped for a fixed minimum block size --------


@pytest.mark.parametrize("detail_level", ["full", "pill"])
def test_heading_that_fits_is_emitted_without_a_minimum_block(repo: Path, detail_level: str) -> None:
    items = mi.query_index(repo / ".living", mode="anchor", error=NAN_ERR,
                           max_results=1, max_chars=100_000, include_quarantined=True)["matches"]
    assert len(items) == 1
    head = mi._format_context_with_items(items, 100_000, detail_level=detail_level)[0].splitlines()[0]
    # Room for the frame, the header and the heading with a dozen title characters: well
    # under the 72/80-character minimum blocks, more than the lesson's heading needs.
    cap = len(ar.RECALL_DATA_FRAME) + 1 + len(head) + 1 + len(_heading(items[0], detail_level)) + 12
    text, delivered = ar._fit_recall(items, cap, detail_level=detail_level)
    assert [m["entry_id"] for m in delivered] == [items[0]["entry_id"]]
    assert len(text) <= cap and _heading(items[0], detail_level) in text


# --- 2. Session exclusions apply before cross-tier title dedupe ---------------------------


TWIN = (
    "### [2026-11-0{d}] Filter NaN weights before quantile_transform\n"
    "- **Category:** failure\n"
    "- **Rule:** Drop NaN weights first; quantile_transform raises `ValueError: Input contains NaN weights`.\n"
    "- **Tags:** scipy\n"
)


def test_unseen_parent_twin_still_shows_after_the_local_copy(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = env / "workspace"
    (parent / ".living").mkdir(parents=True)
    (parent / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (parent / ".living" / "learnings.md").write_text("# Learnings\n\n" + TWIN.format(d=1), encoding="utf-8")
    child = parent / "child"
    (child / ".living").mkdir(parents=True)
    (child / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (child / ".living" / "learnings.md").write_text("# Learnings\n\n" + TWIN.format(d=2), encoding="utf-8")
    (child / "run.py").write_text("# run\n", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    assert fr.find_parent_living_dirs(child) == [(parent / ".living").resolve()] or fr.find_parent_living_dirs(
        child
    ) == [parent / ".living"]

    sid = "s-twin"
    first = _fail(child, sid, cmd="python3 run.py")
    second = _fail(child, sid, cmd="python3 run.py")
    rows = _events(child, sid)
    assert [k.split(":")[0] for k in rows[0]["injected_keys"]] == ["local"], rows[0]
    assert second["status"] == "hit", (first, second)
    assert [k.split(":")[0] for k in rows[1]["injected_keys"]] == ["parent"], rows[1]
    # The local copy is still evidence for this failure: deduped, and it matched the error.
    local_key = rows[0]["injected_keys"][0]
    assert local_key in rows[1]["deduped_keys"] and local_key in rows[1]["error_matched_keys"]


def test_federated_query_reports_excluded_matches_with_reasons(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(env)
    res = fr.query_federated(repo / ".living", mode="anchor", command=SCORE, error=NAN_ERR,
                             include_parent=False, include_global=False, include_quarantined=True,
                             max_results=4, max_chars=100_000)
    keys = [m["canonical_key"] for m in res["matches"]]
    excl = fr.query_federated(repo / ".living", mode="anchor", command=SCORE, error=NAN_ERR,
                              exclude_ids=keys, include_parent=False, include_global=False,
                              include_quarantined=True, max_results=4, max_chars=100_000)
    assert not excl["matches"]
    got = {m["canonical_key"]: m for m in excl["excluded_matches"]}
    assert set(got) == set(keys)
    assert all(m["matched_by"] and m["title"] for m in got.values())


# --- 3. An already-shown lesson keeps its reasons however many lessons outrank it ---------


def test_crowded_query_keeps_repeat_failure_evidence(repo: Path) -> None:
    sid = "s-crowd"
    _fail(repo, sid)
    shown = {k for r in _events(repo, sid) for k in r["injected_keys"]}
    nan_key = next(k for r in _events(repo, sid) for k in r["error_matched_keys"])
    assert nan_key in shown
    _append(repo, "".join(
        f"\n### [2026-10-{1 + i % 28:02d}] NaN weights in scoring variant {i}\n"
        "- **Category:** failure\n"
        f"- **Rule:** Variant {i}: `analysis/spatial/score_neighborhood.py` raises `{NAN_ERR}` unless weights"
        " are filtered.\n"
        "- **Tags:** spatial\n"
        for i in range(70)
    ))
    _fail(repo, sid)  # 70 lessons that name the error and the path now outrank the shown one
    row = _events(repo, sid)[-1]
    assert nan_key in row["deduped_keys"], row["deduped_keys"]
    assert nan_key in row["error_matched_keys"]
