"""Adaptive health must not turn missing data into confident numbers.

Absent, unreadable and unmeasured sources report their own status and a null
rate; the SessionStart alert fires only for real anomalies (a pooled log is not
a session, and waived findings are handled, not ignored).
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import adaptive_health as ah  # noqa: E402
from test_tier3_adaptive_telemetry import (  # noqa: E402
    _init_repo,
    _run_health_hook,
    _write_health_repo_scaffold,
    _write_lint_events,
)


def _rows(rule: str, kind: str, n: int, relpath: str = "a.py") -> list[dict]:
    return [{"event": kind, "relpath": relpath, "rule": rule} for _ in range(n)]


def _flag(rule: str, n: int, relpath: str = "a.py") -> dict:
    return {"event": "flagged", "relpath": relpath, "rules": [rule] * n}


def _sess(repo: Path, sid: str) -> Path:
    return repo / ".mycelium" / "sessions" / sid / "auto-lint-events.jsonl"


def test_empty_repo_rates_are_null_and_statuses_absent(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    data = ah.build_adaptive_health(repo)
    assert data["recall"]["status"] == "absent"
    assert data["recall"]["resolution_rate"] is None
    assert data["auto_lint"]["status"] == "absent"
    assert data["hardening_queue"]["status"] == "absent"
    assert data["hardening_queue"]["conversion_rate"] is None
    assert data["hardening_queue"]["shipped_count"] is None
    text = ah.format_report(data)
    assert "0.0%" not in text
    assert "resolution_rate=n/a" in text and "conversion_rate=n/a" in text
    assert "[absent]" in text


def test_corrupt_ledger_is_unreadable_not_zero(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".mycelium" / "recall-ledger.json").write_text("{not json", encoding="utf-8")
    (repo / ".mycelium" / "hardening-queue.json").write_text("[[", encoding="utf-8")
    data = ah.build_adaptive_health(repo)
    assert data["recall"]["status"] == "unreadable"
    assert data["recall"]["present"] is False
    assert data["recall"]["resolution_rate"] is None
    assert data["hardening_queue"]["status"] == "unreadable"
    assert data["hardening_queue"]["conversion_rate"] is None


def test_wrong_schema_without_mirror_is_unreadable(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps({"schema_version": "2", "entries": {"k": {}}}), encoding="utf-8"
    )
    rec = ah.build_adaptive_health(repo)["recall"]
    assert rec["status"] == "unreadable" and rec["resolution_rate"] is None


def test_ledger_with_entries_but_no_outcomes_has_null_rate(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps({"schema_version": "3", "entries": {"k": {"outcomes": {}}}}),
        encoding="utf-8",
    )
    rec = ah.build_adaptive_health(repo)["recall"]
    assert rec["status"] == "ok" and rec["entries_count"] == 1
    assert rec["resolution_rate"] is None


def test_legacy_queue_without_shipped_count_reports_unknown(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    (repo / ".mycelium" / "hardening-queue.json").write_text(
        json.dumps({"schema_version": "1", "total_pending": 2, "items": [], "dismissed": {}}),
        encoding="utf-8",
    )
    hq = ah.build_adaptive_health(repo)["hardening_queue"]
    assert hq["status"] == "ok" and hq["present"] is True
    assert hq["shipped_count"] is None
    assert hq["conversion_rate"] is None
    assert "shipped=unknown" in ah.format_report({"hardening_queue": hq})


def test_flagged_without_outcome_and_unmeasured_are_reported(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"),
        [
            _flag("broad-exception", 4),
            *_rows("broad-exception", "resolved_fixed", 1),
            {"event": "lint_unmeasured", "relpath": "a.py", "phase": "stop",
             "reason": "timeout", "pending": 2},
            {"event": "lint_unmeasured", "relpath": "b.py", "phase": "edit",
             "reason": "linter_missing", "pending": 0},
        ],
    )
    al = ah.build_adaptive_health(repo)["auto_lint"]
    assert al["status"] == "ok"
    assert al["flagged_without_outcome"] == 3
    assert al["per_rule"]["broad-exception"]["flagged_without_outcome"] == 3
    assert al["lint_unmeasured_count"] == 2
    assert al["lint_unmeasured_by_reason"] == {"linter_missing": 1, "timeout": 1}
    # unmeasured rows are not outcomes
    assert al["outcomes_total"] == 1
    text = ah.format_report({"auto_lint": al})
    assert "flagged_without_outcome=3" in text and "lint_unmeasured=2" in text


def test_withdrawn_reverted_is_its_own_bucket(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"),
        [
            _flag("broad-exception", 3),
            *_rows("broad-exception", "withdrawn_reverted", 2),
            *_rows("broad-exception", "resolved_fixed", 1),
        ],
    )
    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"]["broad-exception"]
    assert r["withdrawn_reverted"] == 2
    assert r["total_outcomes"] == 3
    assert r["fixed"] == 1 and r["unresolved_at_stop"] == 0
    assert r["flagged_without_outcome"] == 0
    assert r["fix_rate"] == pytest.approx(1 / 3, rel=1e-3)


def test_no_outcomes_gives_null_rule_rates(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_lint_events(_sess(repo, "s1"), [_flag("r1", 2)])
    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"]["r1"]
    assert r["fix_rate"] is None and r["ignore_rate"] is None and r["waive_rate"] is None


def test_shared_log_is_not_a_session(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    noisy = [_flag("r1", 3), *_rows("r1", "unresolved_at_stop", 3)]
    _write_lint_events(repo / ".mycelium" / "auto-lint-events.jsonl", noisy)
    _write_lint_events(_sess(repo, "s1"), noisy)
    al = ah.build_adaptive_health(repo)["auto_lint"]
    assert al["per_rule"]["r1"]["sessions"] == 1
    assert al["per_rule"]["r1"]["total_outcomes"] == 6  # pooled outcomes still counted
    assert al["noisy_rules"] == []
    assert ah.format_summary_line({"auto_lint": al}) == ""


def test_hook_does_not_alert_for_one_session_log_plus_shared(tmp_path: Path) -> None:
    repo = _write_health_repo_scaffold(tmp_path, "shared_plus_one")
    noisy = [_flag("r1", 3), *_rows("r1", "unresolved_at_stop", 3)]
    _write_lint_events(repo / ".mycelium" / "auto-lint-events.jsonl", noisy)
    _write_lint_events(_sess(repo, "s1"), noisy)
    ctx = _run_health_hook(repo)["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx


def test_all_waived_rule_does_not_alert(tmp_path: Path) -> None:
    waived = [_flag("r1", 3), *_rows("r1", "resolved_waived", 3)]
    repo = _write_health_repo_scaffold(tmp_path, "all_waived")
    _write_lint_events(repo / ".mycelium" / "auto-lint-events.jsonl", waived)
    _write_lint_events(_sess(repo, "s1"), waived)
    ctx = _run_health_hook(repo)["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx

    # Also with two real sessions: waived is handled, so the rule is not noisy,
    # but fixed and waived stay separately visible.
    repo2 = _write_health_repo_scaffold(tmp_path, "all_waived_two")
    _write_lint_events(_sess(repo2, "s1"), waived)
    _write_lint_events(_sess(repo2, "s2"), waived)
    data = ah.build_adaptive_health(repo2)
    r = data["auto_lint"]["per_rule"]["r1"]
    assert data["auto_lint"]["noisy_rules"] == []
    assert r["waived"] == 6 and r["fixed"] == 0
    assert r["fix_rate"] == 0.0 and r["handled_rate"] == 1.0
    assert "waived=6" in ah.format_report(data)


def test_genuinely_noisy_rule_still_alerts(tmp_path: Path) -> None:
    repo = _write_health_repo_scaffold(tmp_path, "noisy")
    _write_lint_events(
        _sess(repo, "s1"),
        [_flag("r1", 3), *_rows("r1", "unresolved_at_stop", 3)],
    )
    _write_lint_events(
        _sess(repo, "s2"),
        [_flag("r1", 3), *_rows("r1", "unresolved_at_stop", 2), *_rows("r1", "resolved_waived", 1)],
    )
    ctx = _run_health_hook(repo)["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" in ctx
    assert "r1" in ctx
    # a waiver already exists, so the advice must not ask for waivers
    assert "add # ANALYSIS_OK" not in ctx
    assert "already waived" in ctx


def test_noisy_alert_without_waivers_still_suggests_waivers(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    for sid in ("s1", "s2"):
        _write_lint_events(_sess(repo, sid), [_flag("r1", 3), *_rows("r1", "unresolved_at_stop", 3)])
    line = ah.build_summary_line(repo)
    assert "MYCELIUM TELEMETRY ALERT" in line and "ANALYSIS_OK" in line


def test_withdrawn_reverted_does_not_make_a_rule_noisy(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    for sid in ("s1", "s2"):
        _write_lint_events(_sess(repo, sid), [_flag("r1", 3), *_rows("r1", "withdrawn_reverted", 3)])
    assert ah.build_adaptive_health(repo)["auto_lint"]["noisy_rules"] == []


def test_session_that_only_flagged_does_not_count_toward_the_session_gate(tmp_path: Path) -> None:
    """All judged outcomes come from one session; a second session only flagged the rule."""
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"), [_flag("r1", 8), *_rows("r1", "unresolved_at_stop", 8)]
    )
    _write_lint_events(_sess(repo, "s2"), [_flag("r1", 1)])
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["per_rule"]["r1"]["sessions"] == 1
    assert not any(r.get("rule") == "r1" for r in data.get("noisy_rules") or [])


def test_session_with_only_a_revert_does_not_count_toward_the_session_gate(tmp_path: Path) -> None:
    """A revert is not judged, so a revert-only session is not evidence of noise."""
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"), [_flag("r1", 5), *_rows("r1", "unresolved_at_stop", 5)]
    )
    _write_lint_events(
        _sess(repo, "s2"), [_flag("r1", 1), *_rows("r1", "withdrawn_reverted", 1)]
    )
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["per_rule"]["r1"]["sessions"] == 1
    assert data["per_rule"]["r1"]["withdrawn_reverted"] == 1
    assert data["noisy_rules"] == []
    assert ah.build_summary_line(repo) == ""


def test_session_whose_ignored_finding_was_later_reverted_is_not_judged(tmp_path: Path) -> None:
    """A Stop row superseded by a revert leaves the session with no judged outcome."""
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"), [_flag("r1", 5), *_rows("r1", "unresolved_at_stop", 5)]
    )
    _write_lint_events(
        _sess(repo, "s2"),
        [
            _flag("r1", 1),
            *_rows("r1", "unresolved_at_stop", 1),
            {"event": "withdrawn_reverted", "relpath": "a.py", "rule": "r1", "supersedes_stop": True},
        ],
    )
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["per_rule"]["r1"]["sessions"] == 1
    assert data["noisy_rules"] == []


# --- The alert judges a recent window, and its read is bounded ---


def _age(path: Path, days: float) -> None:
    import os
    import time

    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))


def _noisy_session(repo: Path, sid: str, *, days_old: float = 0.0, n: int = 3) -> Path:
    path = _sess(repo, sid)
    _write_lint_events(path, [_flag("r1", n), *_rows("r1", "unresolved_at_stop", n)])
    _age(path, days_old)
    return path


def test_alert_clears_once_noisy_sessions_age_out_of_the_day_window(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _noisy_session(repo, "s1", days_old=60)
    _noisy_session(repo, "s2", days_old=45)
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["noisy_rules"] == []
    assert ah.build_summary_line(repo) == ""
    # Old logs are left out, not read as zero: the window says what it skipped.
    assert data["status"] == "stale"
    assert data["per_rule"] == {}
    assert data["window"]["files_outside_window"] == 2
    assert data["window"]["days"] == ah.DEFAULT_WINDOW_DAYS
    assert "[stale]" in ah.format_report({"auto_lint": data})

    # The same history inside the window still alerts.
    assert "MYCELIUM TELEMETRY ALERT" in ah.build_summary_line(repo, window_days=90)


def test_alert_judges_only_the_most_recent_sessions(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _noisy_session(repo, "old1", days_old=3)
    _noisy_session(repo, "old2", days_old=2)
    for i in range(ah.DEFAULT_WINDOW_SESSIONS):
        path = _sess(repo, f"new{i:02d}")
        _write_lint_events(path, [_flag("r1", 1), *_rows("r1", "resolved_fixed", 1)])
        _age(path, 1 - i / 100)
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["noisy_rules"] == []
    assert data["per_rule"]["r1"]["unresolved_at_stop"] == 0
    assert data["window"]["files_read"] == ah.DEFAULT_WINDOW_SESSIONS
    assert data["window"]["files_outside_window"] == 2

    # Widening the window brings the old noisy sessions back into view.
    wide = ah.build_adaptive_health(repo, window_sessions=0)["auto_lint"]
    assert wide["per_rule"]["r1"]["unresolved_at_stop"] == 6


def test_window_defaults_are_overridable_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    _noisy_session(repo, "s1", days_old=60)
    _noisy_session(repo, "s2", days_old=45)
    _noisy_session(repo, "s3", days_old=40)
    monkeypatch.setenv("MYCELIUM_TELEMETRY_WINDOW_DAYS", "90")
    assert "MYCELIUM TELEMETRY ALERT" in ah.build_summary_line(repo)
    monkeypatch.setenv("MYCELIUM_TELEMETRY_WINDOW_SESSIONS", "1")
    assert ah.build_summary_line(repo) == ""
    # A malformed value falls back to the default instead of failing or reading everything.
    monkeypatch.setenv("MYCELIUM_TELEMETRY_WINDOW_DAYS", "lots")
    monkeypatch.delenv("MYCELIUM_TELEMETRY_WINDOW_SESSIONS")
    assert ah.build_summary_line(repo) == ""


def test_read_is_bounded_in_bytes_newest_first(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    big = _sess(repo, "big")
    _write_lint_events(big, [_flag("r1", 1), *_rows("r1", "resolved_fixed", 1)] * 400)
    _age(big, 2)
    _noisy_session(repo, "s1", days_old=1)
    _noisy_session(repo, "s2", days_old=0.5)
    cap = big.stat().st_size // 4
    data = ah.build_adaptive_health(repo, max_bytes=cap)["auto_lint"]
    w = data["window"]
    assert w["bytes_read"] <= cap
    # The newest sessions are read in full; the oldest is cut, and the cut is reported.
    assert data["per_rule"]["r1"]["unresolved_at_stop"] == 6
    assert w["truncated_files"] == 1
    assert data["per_rule"]["r1"]["fixed"] < 400
    # A truncated read never starts mid-row.
    assert data["corrupt_lines"] == 0


def test_hook_alert_clears_when_noisy_history_is_old(tmp_path: Path) -> None:
    repo = _write_health_repo_scaffold(tmp_path, "aged_out")
    _noisy_session(repo, "s1", days_old=60)
    _noisy_session(repo, "s2", days_old=45)
    ctx = _run_health_hook(repo)["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM TELEMETRY ALERT" not in ctx


# --- A superseding row cancels only its own finding's Stop row ---


def _stop_row(relpath: str, line: int, rule: str = "r1") -> dict:
    return {"event": "unresolved_at_stop", "relpath": relpath, "rule": rule, "line": line}


def _fixed_later(relpath: str, line: int, rule: str = "r1") -> dict:
    return {"event": "resolved_fixed", "relpath": relpath, "rule": rule, "line": line,
            "supersedes_stop": True}


def test_superseding_row_whose_stop_row_was_cut_off_cancels_no_other_finding(tmp_path: Path) -> None:
    """Regression: with the byte cap cutting off a.py's Stop row, its later superseding fix
    subtracted b.py's still-unresolved finding of the same rule, hiding an ignored finding."""
    repo = _init_repo(tmp_path)
    path = _sess(repo, "s1")
    padding = [{"event": "clean_edit", "relpath": "c.py"}] * 200
    _write_lint_events(
        path, [_flag("r1", 1, "a.py"), _stop_row("a.py", 3), *padding,
               _flag("r1", 1, "b.py"), _stop_row("b.py", 7), _fixed_later("a.py", 3)]
    )
    rows = path.read_text(encoding="utf-8").splitlines()
    tail = "\n".join(rows[-(len(padding) // 2):]) + "\n"
    data = ah.build_adaptive_health(repo, max_bytes=len(tail.encode()))["auto_lint"]
    assert data["window"]["truncated_files"] == 1
    assert data["per_rule"]["r1"]["fixed"] == 1
    assert data["per_rule"]["r1"]["unresolved_at_stop"] == 1  # b.py's finding is still ignored
    # Read whole, the same log pairs the fix with a.py's own Stop row.
    whole = ah.build_adaptive_health(repo)["auto_lint"]
    assert whole["per_rule"]["r1"]["unresolved_at_stop"] == 1


def test_superseding_row_never_cancels_another_files_stop_row(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"),
        [_flag("r1", 1, "b.py"), _stop_row("b.py", 7), _fixed_later("a.py", 7),
         {"event": "withdrawn_reverted", "relpath": "a.py", "rule": "r1", "line": 7,
          "supersedes_stop": True}],
    )
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["per_rule"]["r1"]["unresolved_at_stop"] == 1


def test_superseding_row_follows_its_finding_after_the_finding_moved(tmp_path: Path) -> None:
    """A finding reported at line 10 and fixed after it moved to line 12 is the same finding."""
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"), [_flag("r1", 1), _stop_row("a.py", 10), _fixed_later("a.py", 12)]
    )
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["per_rule"]["r1"]["unresolved_at_stop"] == 0
    assert data["per_rule"]["r1"]["fixed"] == 1


def test_superseding_row_with_no_stop_row_left_never_aborts_the_report(tmp_path: Path) -> None:
    """Regression: a whole log whose finding's Stop row was already cancelled (or skipped as
    a torn row) left an exhausted counter; the next superseding row raised StopIteration and
    aborted the whole adaptive-health report."""
    repo = _init_repo(tmp_path)
    _write_lint_events(
        _sess(repo, "s1"),
        [_flag("r1", 1), _stop_row("a.py", 3), _fixed_later("a.py", 3), _fixed_later("a.py", 5)],
    )
    data = ah.build_adaptive_health(repo)["auto_lint"]
    assert data["per_rule"]["r1"]["unresolved_at_stop"] == 0
    assert data["per_rule"]["r1"]["fixed"] == 2
