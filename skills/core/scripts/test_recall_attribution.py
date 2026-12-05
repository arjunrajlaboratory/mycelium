"""Unit and integration tests for grounded-automation recall attribution & quarantine."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import memory_index as mi  # noqa: E402
import recall_attribution as ra  # noqa: E402


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "attr_repo"
    (repo / ".living" / "log").mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "http_client.py").write_text("import requests\n", encoding="utf-8")
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-10] Bound HTTP requests with explicit timeout\n"
        "- **Category:** gotcha\n"
        "- **Rule:** Always pass `timeout=15` to `requests.get` inside `src/http_client.py`.\n"
        "- **mitigation_type:** ambient-awareness\n"
        "- **Tags:** http, timeout\n\n"
        "### [2026-11-11] Handle NaN weights in score_helper\n"
        "- **Category:** failure\n"
        "- **Rule:** Drop NaN weights in `src/score_helper.py` to avoid `ValueError: Input contains NaN weights`.\n"
        "- **mitigation_type:** ambient-awareness\n"
        "- **Tags:** nan, scoring\n",
        encoding="utf-8",
    )
    return repo


def test_objective_outcomes_and_zero_compliance_boost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")

    entries = {e["entry_id"]: e for e in mi.parse_living_entries(repo / ".living")}
    ckey_1 = entries["L-1"]["canonical_key"]
    ckey_2 = entries["L-2"]["canonical_key"]

    # Session 1: proactive injection of L-1 without error -> injected_proactive
    res_pre = ar.run_active_recall(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "sess-1",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/http_client.py"},
        }
    )
    assert res_pre["status"] == "hit"

    # Session 1 also has an error injection of L-2 resolved by exact command re-run -> verified_crash_resolved
    res_err = ar.run_active_recall(
        {
            "hook_event_name": "PostToolUseFailure",
            "session_id": "sess-1",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/test_score.py"},
            "error": "ValueError: Input contains NaN weights",
        }
    )
    assert res_err["status"] == "hit"
    # An observed fix between the failure and the exact re-run is required for credit.
    ar.run_active_recall(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "sess-1",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "tests/test_score.py"},
        }
    )
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_score.py").write_text("# fixed\n", encoding="utf-8")
    res_ok = ar.run_active_recall(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "sess-1",
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/test_score.py"},
            "tool_response": {"stdout": "1 passed", "exit_code": 0},
        }
    )
    assert res_ok["status"] == "verified_crash_resolved"

    ev = ra.evaluate_session(repo, session_id="sess-1", update_ledger=True)
    assert ev["ok"] is True
    assert ev["ledger_updated"] is True
    by_ckey = {r["canonical_key"]: r for r in ev["evaluated"]}
    assert by_ckey[ckey_1]["outcome"] == "injected_proactive"
    assert by_ckey[ckey_2]["outcome"] == "verified_crash_resolved"

    # Ledger must be keyed by canonical_key and carry no compliance feedback_delta
    ledger = ra.load_ledger(repo)
    assert ckey_1 in ledger["entries"]
    assert ckey_2 in ledger["entries"]
    assert "feedback_delta" not in ledger["entries"][ckey_1]
    assert "last_validated" not in ledger["entries"][ckey_1]

    # Idempotent re-evaluation must not double-count
    ra.evaluate_session(repo, session_id="sess-1", update_ledger=True)
    ledger2 = ra.load_ledger(repo)
    assert ledger2["entries"][ckey_1]["times_injected"] == 1
    assert ledger2["entries"][ckey_2]["verified_crash_resolved"] == 1


def test_auto_quarantine_and_hardening_escalation_on_post_injection_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    # Blame needs the lesson to match the failure's error, not only its path.
    lp = repo / ".living" / "learnings.md"
    lp.write_text(
        lp.read_text(encoding="utf-8").replace(
            "inside `src/http_client.py`.\n",
            "inside `src/http_client.py`; otherwise raises `TimeoutError: request timed out`.\n",
        ),
        encoding="utf-8",
    )

    entries = {e["entry_id"]: e for e in mi.parse_living_entries(repo / ".living")}
    ckey_1 = entries["L-1"]["canonical_key"]

    # Two separate sessions where L-1 was shown right before running exactly the
    # command that then crashed and never passed (an edit-time warning alone no longer counts).
    for sid in ("s-err-1", "s-err-2"):
        ar.run_active_recall(
            {
                "hook_event_name": "PreToolUse",
                "session_id": sid,
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": "python3 src/http_client.py"},
            }
        )
        ar.run_active_recall(
            {
                "hook_event_name": "PostToolUseFailure",
                "session_id": sid,
                "cwd": str(repo),
                "tool_name": "Bash",
                "tool_input": {"command": "python3 src/http_client.py"},
                "error": "TimeoutError: request timed out",
            }
        )
        stop_res = ar.run_active_recall(
            {"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)}
        )
        assert stop_res["status"] == "stop_evaluated"

    ledger = ra.load_ledger(repo)
    rec = ledger["entries"][ckey_1]
    assert rec["post_injection_error"] == 2
    assert rec["quarantined"] is True
    assert rec["escalation"] == "needs_structural_hardening"
    assert ckey_1.lower() in ra.get_quarantined_keys(repo)

    # Subsequent session: quarantined L-1 is suppressed automatically!
    s3 = ar.run_active_recall(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s-err-3",
            "cwd": str(repo),
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/http_client.py"},
        }
    )
    assert s3["hook_output"] is None

    rep = ra.build_report(repo, include_recurrence=True)
    assert len(rep["needs_structural_hardening"]) == 1
    line = ra.format_escalation_summary_line(rep)
    assert "needs_structural_hardening" in line
    assert "L-1" in line


def test_symlinked_ledger_refused_fail_open(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".mycelium").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (repo / ".mycelium" / "recall-ledger.json").symlink_to(outside)

    ok, err, _ = ra._apply_to_ledger(
        repo,
        "s-sym",
        [
            {
                "canonical_key": "local:attr_repo:abc",
                "tier": "local",
                "store": "attr_repo",
                "stable_id": "abc",
                "entry_id": "L-1",
                "source_file": "learnings",
                "title": "t",
                "mitigation_type": "ambient-awareness",
                "status": "active",
                "outcome": "injected_proactive",
            }
        ],
    )
    assert ok is False
    assert err == "symlink_refused"


def test_local_only_report_consent_anonymized_global_and_transition_only_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    gdir = tmp_path / "home" / ".mycelium" / "knowledge"
    gdir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_GLOBAL_KNOWLEDGE_DIR", str(gdir))
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    sdir = repo / ".mycelium" / "sessions" / "sess-g1"
    sdir.mkdir(parents=True)
    # Mix a global hit + a non-confirmed error_recall event (exit 0 passing output)
    events = [
        {
            "ts": "2026-11-29T10:00:00Z",
            "event": "PreToolUse",
            "hook_event": "PreToolUse",
            "injected_hits": [
                {
                    "entry_id": "G-python-1",
                    "canonical_key": "global:python:g123",
                    "stable_id": "g123",
                    "tier": "global",
                    "store": "python",
                    "title": "Global rule",
                }
            ],
        },
        {
            "ts": "2026-11-29T10:01:00Z",
            "event": "PostToolUse",
            "hook_event": "PostToolUse",
            "confirmed_failure": False,
            "injected_hits": [],
            "deduped_keys": ["global:python:g123"],
        },
    ]
    (sdir / "active-recall-events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    ev = ra.evaluate_session(repo, session_id="sess-g1", update_ledger=True)
    assert ev["counts"]["post_injection_error"] == 0
    # Opted out -> global ledger MUST NOT be created
    assert not (gdir.parent / "global-recall-ledger.json").exists()

    # Now opt in globally and verify hashed anonymization (no literal repo/session name)
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "1")
    sdir2 = repo / ".mycelium" / "sessions" / "sess-secret-name"
    sdir2.mkdir(parents=True)
    (sdir2 / "active-recall-events.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-11-29T11:00:00Z",
                "event": "PostToolUseFailure",
                "injected_hits": events[0]["injected_hits"],
            }
        )
        + "\n"
        + json.dumps(
            {
                "ts": "2026-11-29T11:01:00Z",
                "event": "verified_crash_resolved",
                "canonical_keys": ["global:python:g123"],
                "command_identity": "cmd:0123456789abcdef0123",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    ra.evaluate_session(repo, session_id="sess-secret-name", update_ledger=True)
    gledger_text = (gdir.parent / "global-recall-ledger.json").read_text(encoding="utf-8")
    assert repo.name not in gledger_text
    assert "sess-secret-name" not in gledger_text
    assert "proj:" in gledger_text
    assert "sess:" in gledger_text

    # --local-only report skips scan_promotion_candidates
    called = False

    def _boom(*_a, **_kw):
        nonlocal called
        called = True
        raise AssertionError("scan_promotion_candidates must not be called")

    import federated_recall as fr

    monkeypatch.setattr(fr, "scan_promotion_candidates", _boom)
    rep_local = ra.build_report(repo, include_promotion=False)
    assert called is False
    assert rep_local["candidate_global_promotion"] == []

    # Already-escalated entry does not re-emit Stop escalation on unchanged clean session
    ckey_local = "local:attr_repo:esc1"
    hit_local = [
        {
            "canonical_key": ckey_local,
            "tier": "local",
            "store": repo.name,
            "stable_id": "esc1",
            "entry_id": "L-1",
            "source_file": "learnings",
            "title": "t",
            "mitigation_type": "ambient-awareness",
            "status": "active",
        }
    ]
    _, _, esc1 = ra._apply_to_ledger(repo, "s-e1", [{**hit_local[0], "outcome": "post_injection_error"}])
    _, _, esc2 = ra._apply_to_ledger(repo, "s-e2", [{**hit_local[0], "outcome": "post_injection_error"}])
    _, _, esc3 = ra._apply_to_ledger(repo, "s-e3", [{**hit_local[0], "outcome": "injected_proactive"}])
    assert esc1 == []
    assert len(esc2) == 1
    assert esc3 == []


def test_attribution_ignores_compaction_reset_and_tracks_across_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    repo = _make_repo(tmp_path)
    sid = "sess-compact-attr"
    sdir = repo / ".mycelium" / "sessions" / sid
    sdir.mkdir(parents=True)
    events = [
        {
            "event": "UserPromptSubmit",
            "status": "hit",
            "injected_hits": [
                {
                    "entry_id": "L-1",
                    "canonical_key": "local:attr_repo:a1",
                    "stable_id": "a1",
                    "source_file": "learnings",
                    "tier": "local",
                    "store": "attr_repo",
                    "title": "Rule A",
                    "mitigation_type": "ambient-awareness",
                }
            ],
        },
        {
            "event": "compaction_reset",
            "hook_event": "SessionStart",
            "mode": "compaction",
            "status": "reset",
            "compaction_count": 1,
            "cleared_injected_count": 1,
            "cleared_chars": 180,
        },
        {
            "event": "PreToolUse",
            "hook_event": "PreToolUse",
            "status": "hit",
            "command_identity": "cmd:aaaaaaaaaaaaaaaaaaaa",
            "injected_hits": [
                {
                    "entry_id": "L-1",
                    "canonical_key": "local:attr_repo:a1",
                    "stable_id": "a1",
                    "source_file": "learnings",
                    "tier": "local",
                    "store": "attr_repo",
                    "title": "Rule A",
                    "mitigation_type": "ambient-awareness",
                }
            ],
        },
        {
            "event": "PostToolUseFailure",
            "status": "hit",
            "confirmed_failure": True,
            "command_identity": "cmd:aaaaaaaaaaaaaaaaaaaa",
            "error_matched_keys": ["local:attr_repo:a1"],
            "injected_hits": [
                {
                    "entry_id": "L-1",
                    "canonical_key": "local:attr_repo:a1",
                    "stable_id": "a1",
                    "source_file": "learnings",
                    "tier": "local",
                    "store": "attr_repo",
                    "title": "Rule A",
                    "mitigation_type": "ambient-awareness",
                }
            ],
        },
    ]
    (sdir / "active-recall-events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    res = ra.evaluate_session(repo, session_id=sid, update_ledger=True)
    by_key = {e["canonical_key"]: e for e in res["evaluated"]}
    assert list(by_key.keys()) == ["local:attr_repo:a1"]
    assert by_key["local:attr_repo:a1"]["outcome"] == "post_injection_error"
    assert "warned_before_this_command_then_it_failed" in by_key["local:attr_repo:a1"]["evidence"]

    # Compaction reset followed by verified recovery resolves cleanly
    (sdir / "active-recall-events.jsonl").write_text(
        "\n".join(
            json.dumps(e)
            for e in [
                *events,
                {
                    "event": "verified_crash_resolved",
                    "canonical_keys": ["local:attr_repo:a1"],
                    "entry_ids": ["L-1"],
                    "command_identity": "cmd:aaaaaaaaaaaaaaaaaaaa",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    res2 = ra.evaluate_session(repo, session_id=sid, update_ledger=False)
    by_key2 = {e["canonical_key"]: e["outcome"] for e in res2["evaluated"]}
    assert by_key2["local:attr_repo:a1"] == "verified_crash_resolved"
