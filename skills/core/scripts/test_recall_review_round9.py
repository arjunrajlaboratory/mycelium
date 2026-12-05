"""Round-9 review regressions for recall: an already-shown lesson passes the same relevance
gate as a fresh one, and the display limit applies after the federated merge."""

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


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    return tmp_path


def _fail(repo: Path, sid: str, cmd: str, err: str) -> dict:
    return ar.run_active_recall({"cwd": str(repo), "hook_event_name": "PostToolUseFailure", "session_id": sid,
                                 "tool_name": "Bash", "tool_input": {"command": cmd}, "error": f"Exit code 1\n{err}"})


def _events(repo: Path, sid: str) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] if p.is_file() else []


# --- 1. Excluded lessons pass the same relevance gate as fresh ones ----------------------

GLOBAL_LESSON = (
    "# Data pipelines\n\n"
    "### [2026-11-10] Parquet writer crash on mixed dtypes\n"
    "- **What:** Cast object columns before `write_shard_table()`; otherwise "
    "`ArrowTypeError: Expected bytes, got a 'int' object` stops the export.\n"
    "- **When useful:** `ArrowTypeError: Expected bytes, got a 'int' object`\n"
    "- **Scope:** general\n"
    "- **Tags:** parquet\n"
    "- **Status:** owner-confirmed\n"
)
ARROW_ERR = "ArrowTypeError: Expected bytes, got a 'int' object"
# Shares only the weak command symbol with the lesson; the error is unrelated.
OTHER_CMD = "python3 -c 'from shards import write_shard_table'"
OTHER_ERR = "ModuleNotFoundError: No module named 'shards'"


def _global_dir(env: Path) -> Path:
    gdir = env / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True, exist_ok=True)
    (gdir / "data-pipelines.md").write_text(GLOBAL_LESSON, encoding="utf-8")
    return gdir


def _gq(gdir: Path, exclude: list[str] | None = None, **kw) -> dict:
    return fr.query_global_index(gdir, mode="anchor", command=OTHER_CMD, error=OTHER_ERR, exclude_ids=exclude,
                                 max_results=0, max_chars=100_000, is_error_event=True, confirmed_failure=True, **kw)


def test_excluded_global_lesson_must_pass_the_relevance_gate(env: Path) -> None:
    gdir = _global_dir(env)
    hit = fr.query_global_index(gdir, mode="anchor", command=OTHER_CMD, error=ARROW_ERR, max_results=0,
                                max_chars=100_000, is_error_event=True, confirmed_failure=True)
    assert hit["matches"], "positive control: the lesson matches its own error"
    key = hit["matches"][0]["canonical_key"]
    fresh = _gq(gdir)
    assert not fresh["matches"], "the unrelated failure does not reach the lesson"
    excl = _gq(gdir, exclude=[key])
    assert not excl["excluded_matches"] and not excl["excluded_matched_keys"], excl


def test_shown_global_lesson_is_not_armed_for_an_unrelated_failure(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gdir = _global_dir(env)
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    repo = _make_sample_repo(env)
    sid = "s-global-gate"
    _fail(repo, sid, "python3 export.py", ARROW_ERR)
    shown = _events(repo, sid)[-1]["injected_keys"]
    assert any(k.startswith("global:") for k in shown), _events(repo, sid)
    _fail(repo, sid, OTHER_CMD, OTHER_ERR)
    row = _events(repo, sid)[-1]
    assert not [k for k in row["deduped_keys"] if k.startswith("global:")], row
    pend = json.loads((repo / ".mycelium" / "sessions" / sid / "pending-error-recovery.json").read_text("utf-8"))
    for rec in pend["pending_by_cmd"].values():
        if "shards" in json.dumps(rec):
            assert not [k for k in rec["canonical_keys"] if k.startswith("global:")], rec


@pytest.mark.parametrize(
    ("mode", "kw"),
    [
        ("anchor", {"command": SCORE, "error": NAN_ERR}),
        ("anchor", {"command": "python3 -c 'import quantile_norm_zero_safe'", "error": "ImportError: nope"}),
        ("turn", {"prompt": "Check quantile_norm_zero_safe for sparse FOVs"}),
        ("turn", {"prompt": "float64 parquet exports in export_shards"}),
        ("turn", {"prompt": "neighborhood"}),
    ],
)
def test_local_excluded_matches_are_exactly_the_fresh_matches(env: Path, mode: str, kw: dict) -> None:
    repo = _make_sample_repo(env)
    (repo / ".living" / "conventions.md").write_text(
        "# Conventions\n\n## Sparse FOV scoring\n\nUse `quantile_norm_zero_safe()` for sparse FOVs in neighborhood"
        " scoring.\n", encoding="utf-8")
    living = repo / ".living"
    fresh = mi.query_index(living, mode=mode, max_results=0, max_chars=100_000, **kw)
    every = [m["canonical_key"] for m in mi.query_index(
        living, mode=mode, max_results=0, max_chars=100_000, min_score=0.0, anchor_min_score=0.0, **kw)["matches"]]
    excl = mi.query_index(living, mode=mode, max_results=0, max_chars=100_000, exclude_ids=every,
                          **kw)
    assert {m["canonical_key"] for m in excl["excluded_matches"]} == {m["canonical_key"] for m in fresh["matches"]}
    assert not excl["matches"]


# --- 2. The display limit applies after the federated merge ------------------------------


def test_federated_limit_applies_after_title_dedupe(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(env)
    p = repo / ".living" / "learnings.md"
    twin = (
        "\n### [2026-11-1{d}] NaN weights break quantile_transform\n"
        "- **Category:** failure\n"
        "- **Rule:** Variant {d}: `analysis/spatial/score_neighborhood.py` raises `{err}` unless weights are"
        " filtered.\n"
        "- **Tags:** scipy\n"
    )
    p.write_text(p.read_text(encoding="utf-8") + twin.format(d=5, err=NAN_ERR) + twin.format(d=6, err=NAN_ERR),
                 encoding="utf-8")
    res = fr.query_federated(repo / ".living", mode="anchor", command=SCORE, error=NAN_ERR, max_results=2,
                             max_chars=100_000, include_parent=False, include_global=False, include_quarantined=True)
    titles = [m["title"] for m in res["matches"]]
    assert len(titles) == 2 and len(set(titles)) == 2, titles

    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "1")
    out = _fail(repo, "s-fed-limit", SCORE, NAN_ERR)
    assert len(out["injected_ids"]) == 2, out
