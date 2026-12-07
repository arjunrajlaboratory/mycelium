#!/usr/bin/env python3
"""Cross-session adaptive telemetry & health scorecard for Mycelium (Phase 3).

Aggregates read-only telemetry across three Mycelium sources inside a repo:
  1. ``.mycelium/recall-ledger.json`` (recall injection, credit, blame, quarantine)
  2. ``.mycelium/sessions/*/auto-lint-events.jsonl`` and
     ``.mycelium/auto-lint-events.jsonl`` (per-rule fix/waive/ignore rates & hotspots)
  3. ``.mycelium/hardening-queue.json`` (pending backlog, dismissed, shipped counts)

Auto-lint telemetry is judged over a recent window and read under a byte cap, so
an old noisy stretch stops alerting and the SessionStart cost does not grow with
history: only the newest ``DEFAULT_WINDOW_SESSIONS`` session logs modified within
``DEFAULT_WINDOW_DAYS`` days, newest first, until ``DEFAULT_MAX_BYTES`` have been
read. ``MYCELIUM_TELEMETRY_WINDOW_SESSIONS``, ``MYCELIUM_TELEMETRY_WINDOW_DAYS``
(``0`` means no limit for either) and ``MYCELIUM_TELEMETRY_MAX_BYTES`` override them.
Logs left out are reported as such (``window``, status ``stale``), never as zero.

Pure Python 3.9+ stdlib only. Strictly read-only and fail-open on missing files,
corrupt JSON/JSONL lines, or symlink violations.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint  # noqa: E402
import hook_budget as hb  # noqa: E402
from mycelium_locks import (  # noqa: E402
    find_living_repo_root,
    path_has_symlink_component as _path_has_symlink_component,
    safe_is_symlink as _safe_is_symlink,
)


DEFAULT_WINDOW_SESSIONS = 20
DEFAULT_WINDOW_DAYS = 30
DEFAULT_MAX_BYTES = 2 * 1024 * 1024


def _env_limit(name: str, default: int, *, zero_ok: bool) -> int:
    """A non-negative integer from the environment, or ``default`` when unset or malformed."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    if val < 0 or (val == 0 and not zero_ok):
        return default
    return val


def _resolve_window(
    window_sessions: int | None, window_days: float | None, max_bytes: int | None
) -> tuple[int, float, int]:
    sessions = (
        _env_limit("MYCELIUM_TELEMETRY_WINDOW_SESSIONS", DEFAULT_WINDOW_SESSIONS, zero_ok=True)
        if window_sessions is None
        else max(0, int(window_sessions))
    )
    days = (
        float(_env_limit("MYCELIUM_TELEMETRY_WINDOW_DAYS", DEFAULT_WINDOW_DAYS, zero_ok=True))
        if window_days is None
        else max(0.0, float(window_days))
    )
    cap = (
        _env_limit("MYCELIUM_TELEMETRY_MAX_BYTES", DEFAULT_MAX_BYTES, zero_ok=False)
        if max_bytes is None or int(max_bytes) <= 0
        else int(max_bytes)
    )
    return sessions, days, cap


def _read_tail_lines(path: Path, budget: int) -> tuple[list[str], int, bool]:
    """Read at most ``budget`` bytes from the end of ``path``, whole lines only.

    Returns ``(lines, bytes_read, truncated)``. Event logs are append-only, so the tail
    holds the newest rows; a row cut by the start of the read is dropped, not parsed.
    """
    with path.open("rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        start = max(0, size - budget)
        fh.seek(start)
        data = fh.read(budget)
    truncated = start > 0
    if truncated:
        nl = data.find(b"\n")
        data = data[nl + 1:] if nl >= 0 else b""
    return data.decode("utf-8", errors="replace").splitlines(), len(data), truncated


def _read_json_safe(path: Path, repo_root: Path) -> Any:
    if _path_has_symlink_component(path, stop_at=repo_root) or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _read_json_status(path: Path, repo_root: Path) -> tuple[str, Any]:
    """Return ``(status, data)``; status is ``absent``, ``unreadable`` or ``ok``.

    Absent (no file) and unreadable (symlink violation, I/O error, corrupt JSON)
    are different facts and must not both look like "measured zero".
    """
    try:
        if _path_has_symlink_component(path, stop_at=repo_root):
            return "unreadable", None
        if not path.exists() and not path.is_symlink():
            return "absent", None
        if not path.is_file():
            return "unreadable", None
        return "ok", json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return "unreadable", None


def _rate(num: int, denom: int) -> float | None:
    """A rate, or None when the denominator is empty (never a confident 0.0)."""
    return round(num / denom, 4) if denom > 0 else None


def _fmt_days(days: Any) -> str:
    if not days:
        return "any age"
    return f"{float(days):g} day(s)"


def _pct(value: Any, fmt: str = ".1%") -> str:
    return "n/a" if value is None else format(value, fmt)


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, (bool, float)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, parsed)


def _collect_recall_metrics(mycelium_dir: Path, repo_root: Path) -> dict[str, Any]:
    status, raw = _read_json_status(mycelium_dir / "recall-ledger.json", repo_root)
    reason = ""
    if status == "ok" and isinstance(raw, dict) and str(raw.get("schema_version") or "") != "3":
        m_status, mirror = _read_json_status(mycelium_dir / "recall-ledger.v3.json", repo_root)
        if m_status == "ok" and isinstance(mirror, dict) and str(mirror.get("schema_version") or "") == "3":
            raw = mirror
        else:
            raw = None
            status, reason = "unreadable", "unsupported_schema_without_v3_mirror"
    elif status == "ok" and not isinstance(raw, dict):
        raw = None
        status, reason = "unreadable", "not_an_object"
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if status == "ok" and not isinstance(entries, dict):
        status, reason = "unreadable", "entries_missing"
    if status != "ok":
        return {
            "present": False,
            "status": status,
            "reason": reason,
            "entries_count": 0,
            "verified_crash_resolved": 0,
            "post_injection_error": 0,
            "injected_proactive": 0,
            "injected_reactive_unresolved": 0,
            "quarantined_count": 0,
            "needs_hardening_count": 0,
            "resolution_rate": None,
        }

    verified = 0
    errors = 0
    proactive = 0
    reactive_unresolved = 0
    quarantined = 0
    needs_hardening = 0

    for rec in entries.values():
        if not isinstance(rec, dict):
            continue
        if rec.get("quarantined"):
            quarantined += 1
        if rec.get("escalation") == "needs_structural_hardening":
            needs_hardening += 1
        outcomes = rec.get("outcomes")
        out_dict = outcomes if isinstance(outcomes, dict) else {}
        verified += _safe_int(out_dict.get("verified_crash_resolved"))
        errors += max(
            _safe_int(rec.get("post_injection_error")),
            _safe_int(out_dict.get("post_injection_error")),
        )
        proactive += _safe_int(out_dict.get("injected_proactive"))
        reactive_unresolved += _safe_int(out_dict.get("injected_reactive_unresolved"))

    denom = verified + errors + reactive_unresolved
    return {
        "present": True,
        "status": "ok",
        "reason": "",
        "entries_count": len(entries),
        "verified_crash_resolved": verified,
        "post_injection_error": errors,
        "injected_proactive": proactive,
        "injected_reactive_unresolved": reactive_unresolved,
        "quarantined_count": quarantined,
        "needs_hardening_count": needs_hardening,
        "resolution_rate": _rate(verified, denom),
    }


def _collect_auto_lint_metrics(
    mycelium_dir: Path,
    repo_root: Path,
    *,
    min_rule_samples: int,
    min_rule_sessions: int = 2,
    noisy_fix_rate_max: float,
    window_sessions: int | None = None,
    window_days: float | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    win_sessions, win_days, byte_cap = _resolve_window(window_sessions, window_days, max_bytes)
    cutoff = time.time() - win_days * 86400 if win_days > 0 else None

    def _mtime(path: Path) -> float | None:
        try:
            return path.stat().st_mtime
        except OSError:
            return None

    session_files: list[tuple[float, str, Path]] = []
    sessions_dir = mycelium_dir / "sessions"
    if (
        not _path_has_symlink_component(sessions_dir, stop_at=repo_root)
        and sessions_dir.is_dir()
    ):
        try:
            for sdir in sessions_dir.iterdir():
                if _safe_is_symlink(sdir) or not sdir.is_dir():
                    continue
                evf = sdir / "auto-lint-events.jsonl"
                if not _safe_is_symlink(evf) and evf.is_file():
                    mt = _mtime(evf)
                    if mt is not None:
                        session_files.append((mt, sdir.name, evf))
        except OSError:
            pass
    shared_events = mycelium_dir / "auto-lint-events.jsonl"
    shared_mtime = None
    if (
        not _path_has_symlink_component(shared_events, stop_at=repo_root)
        and shared_events.is_file()
    ):
        shared_mtime = _mtime(shared_events)

    # Newest first: the window keeps recent sessions, and the byte cap spends its
    # budget on them before older ones. The pooled log is not a session, so it takes
    # no session slot and is read last, from its newest rows.
    session_files.sort(key=lambda t: (-t[0], t[1]))
    in_window = [
        evf for mt, _, evf in session_files if cutoff is None or mt >= cutoff
    ]
    if win_sessions > 0:
        in_window = in_window[:win_sessions]
    files_considered = len(session_files) + (1 if shared_mtime is not None else 0)
    event_files: list[Path] = list(in_window)
    if shared_mtime is not None and (cutoff is None or shared_mtime >= cutoff):
        event_files.append(shared_events)
    files_outside_window = files_considered - len(event_files)

    total_events = 0
    clean_edits = 0
    flagged_runs = 0
    unmeasured_rows = 0
    unmeasured_by_reason: Counter[str] = Counter()
    corrupt_lines = 0
    unreadable_files = 0
    file_flag_counts: Counter[str] = Counter()
    rule_buckets: dict[str, dict[str, int]] = {}
    sessions_per_rule: dict[str, set[str]] = {}
    real_sessions_with_rows: set[str] = set()
    _KEYS = ("flagged", "fixed", "waived", "unresolved_at_stop", "withdrawn_reverted")
    bytes_left = byte_cap
    bytes_read = 0
    files_read = 0
    truncated_files = 0
    files_skipped_for_bytes = 0

    def _bucket(rule: str) -> dict[str, int]:
        if rule not in rule_buckets:
            rule_buckets[rule] = {k: 0 for k in _KEYS}
        return rule_buckets[rule]

    for evf in event_files:
        if bytes_left <= 0:
            files_skipped_for_bytes += 1
            continue
        try:
            lines, nbytes, truncated = _read_tail_lines(evf, bytes_left)
        except OSError:
            unreadable_files += 1
            continue
        files_read += 1
        bytes_read += nbytes
        bytes_left -= nbytes
        if truncated:
            truncated_files += 1
            bytes_left = 0  # the budget ran out inside this file
        # The pooled file at .mycelium/ is not a session; only per-session
        # directories count toward min_rule_sessions.
        is_shared = evf.parent == mycelium_dir
        sid_key = evf.parent.name
        file_buckets: dict[str, dict[str, int]] = {}

        def _fbucket(rule: str) -> dict[str, int]:
            if rule not in file_buckets:
                file_buckets[rule] = {k: 0 for k in _KEYS}
            return file_buckets[rule]

        # Stop rows not yet superseded, by finding: (relpath, rule) -> line -> count. A
        # superseding row (a later fix, waiver or revert of a finding an earlier Stop
        # reported) cancels only its own finding's Stop row: same file and rule, the same
        # line first. A finding can move after its Stop, so a whole log may pair it on
        # file and rule alone; a log cut by the byte cap may have lost the predecessor,
        # and then another finding of the same file and rule is not taken in its place.
        open_stops: dict[tuple[str, str], Counter] = {}

        def _row_line(ev: dict[str, Any]) -> int | None:
            line = ev.get("line")
            return line if isinstance(line, int) and not isinstance(line, bool) else None

        def _supersede(fb: dict[str, int], rule: str, ev: dict[str, Any]) -> None:
            if not ev.get("supersedes_stop"):
                return
            lines_open = open_stops.get((relpath, rule))
            if not lines_open:
                return  # its Stop row is not in what was read: nothing to cancel
            line = _row_line(ev)
            if lines_open[line] > 0:
                lines_open[line] -= 1
            else:
                # A cut log may have lost the predecessor; a whole one may have skipped a
                # torn row. Either way an exhausted counter leaves nothing to cancel.
                taken = None if truncated else next(
                    (ln for ln, n in lines_open.items() if n > 0), None)
                if taken is None:
                    return
                lines_open[taken] -= 1
            fb["unresolved_at_stop"] -= 1

        for raw_line in lines:
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                corrupt_lines += 1
                continue
            if not isinstance(ev, dict):
                corrupt_lines += 1
                continue
            etype = str(ev.get("event") or "")
            total_events += 1
            if not is_shared:
                real_sessions_with_rows.add(sid_key)
            relpath = str(ev.get("relpath") or "")
            if etype == "clean_edit":
                clean_edits += 1
            elif etype == "lint_unmeasured":
                # The linter could not measure: a coverage gap, not an outcome.
                unmeasured_rows += 1
                unmeasured_by_reason[str(ev.get("reason") or "unknown")] += 1
            elif etype == "flagged":
                flagged_runs += 1
                rules = ev.get("rules") or []
                if isinstance(rules, list):
                    for r in rules:
                        rs = str(r).strip()
                        if rs:
                            _fbucket(rs)["flagged"] += 1
                            if relpath:
                                file_flag_counts[relpath] += 1
            elif etype == "resolved_fixed":
                rs = str(ev.get("rule") or "").strip()
                if rs:
                    fb = _fbucket(rs)
                    fb["fixed"] += 1
                    _supersede(fb, rs, ev)
            elif etype == "resolved_waived":
                rs = str(ev.get("rule") or "").strip()
                if rs:
                    fb = _fbucket(rs)
                    fb["waived"] += 1
                    _supersede(fb, rs, ev)
            elif etype == "unresolved_at_stop":
                rs = str(ev.get("rule") or "").strip()
                if rs:
                    _fbucket(rs)["unresolved_at_stop"] += 1
                    open_stops.setdefault((relpath, rs), Counter())[_row_line(ev)] += 1
            elif etype == "withdrawn_reverted":
                rs = str(ev.get("rule") or "").strip()
                if rs:
                    fb = _fbucket(rs)
                    fb["withdrawn_reverted"] += 1
                    _supersede(fb, rs, ev)

        for rule, fcounts in file_buckets.items():
            dst = _bucket(rule)
            for k in _KEYS:
                dst[k] += fcounts[k]
            # A session counts toward a rule's session total only when it holds an
            # outcome the alert judges (fixed, waived, or left at Stop), counted after
            # reverts have superseded Stop rows. A session that only flagged the rule,
            # or only reverted the edit, judged nothing.
            judged_here = fcounts["fixed"] + fcounts["waived"] + fcounts["unresolved_at_stop"]
            if judged_here > 0 and not is_shared:
                sessions_per_rule.setdefault(rule, set()).add(sid_key)

    min_samples = max(1, int(min_rule_samples))
    min_sessions = max(1, int(min_rule_sessions))
    per_rule: dict[str, dict[str, Any]] = {}
    noisy_rules: list[dict[str, Any]] = []
    flagged_total = 0
    outcomes_total = 0
    flagged_without_outcome = 0
    for rule, counts in sorted(rule_buckets.items()):
        total_outcomes = (
            counts["fixed"]
            + counts["waived"]
            + counts["unresolved_at_stop"]
            + counts["withdrawn_reverted"]
        )
        # A reverted edit is neither fixed nor ignored, so the noisy test judges
        # only outcomes where the agent either handled the finding or left it.
        judged = counts["fixed"] + counts["waived"] + counts["unresolved_at_stop"]
        no_outcome = max(0, counts["flagged"] - total_outcomes)
        flagged_total += counts["flagged"]
        outcomes_total += total_outcomes
        flagged_without_outcome += no_outcome
        fix_rate = _rate(counts["fixed"], total_outcomes)
        entry = {
            **counts,
            "sessions": len(sessions_per_rule.get(rule, ())),
            "total_outcomes": total_outcomes,
            "flagged_without_outcome": no_outcome,
            "fix_rate": fix_rate,
            "waive_rate": _rate(counts["waived"], total_outcomes),
            "ignore_rate": _rate(counts["unresolved_at_stop"], total_outcomes),
            "withdrawn_rate": _rate(counts["withdrawn_reverted"], total_outcomes),
            # fixed + waived: findings the agent dealt with on purpose.
            "handled_rate": _rate(counts["fixed"] + counts["waived"], judged),
        }
        per_rule[rule] = entry
        if (
            judged >= min_samples
            and entry["sessions"] >= min_sessions
            and entry["handled_rate"] is not None
            and entry["handled_rate"] <= noisy_fix_rate_max
        ):
            noisy_rules.append({"rule": rule, **entry})

    noisy_rules.sort(
        key=lambda r: (r["handled_rate"], -r["total_outcomes"], r["rule"])
    )
    file_hotspots = [
        {"relpath": rel, "flagged": cnt}
        for rel, cnt in file_flag_counts.most_common(10)
    ]

    if files_considered == 0:
        status = "absent"
    elif not event_files:
        # Logs exist but all are older than the window: unknown, not a clean zero.
        status = "stale"
    elif unreadable_files == len(event_files) or (total_events == 0 and corrupt_lines > 0):
        status = "unreadable"
    else:
        status = "ok"

    return {
        "status": status,
        "sessions_with_lint": len(event_files),
        "window": {
            "sessions": win_sessions,
            "days": win_days,
            "max_bytes": byte_cap,
            "files_considered": files_considered,
            "files_outside_window": files_outside_window,
            "files_read": files_read,
            "files_skipped_for_bytes": files_skipped_for_bytes,
            "truncated_files": truncated_files,
            "bytes_read": bytes_read,
        },
        "distinct_sessions": len(real_sessions_with_rows),
        "unreadable_files": unreadable_files,
        "corrupt_lines": corrupt_lines,
        "total_events": total_events,
        "clean_edits": clean_edits,
        "flagged_runs": flagged_runs,
        "flagged_total": flagged_total,
        "outcomes_total": outcomes_total,
        "flagged_without_outcome": flagged_without_outcome,
        "lint_unmeasured_count": unmeasured_rows,
        "lint_unmeasured_by_reason": dict(sorted(unmeasured_by_reason.items())),
        "per_rule": per_rule,
        "file_hotspots": file_hotspots,
        "noisy_rules": noisy_rules,
    }


def _entry_keys(rec: dict[str, Any], fallback_key: str = "") -> set[str]:
    """Return unique learning entry identifiers represented by one queue/dismissed record."""
    member_ids = rec.get("member_ids")
    if isinstance(member_ids, list) and member_ids:
        keys = {str(m).strip() for m in member_ids if str(m).strip()}
        if keys:
            return keys
    for field in ("entry_id", "stable_id", "canonical_key", "id"):
        val = str(rec.get(field) or "").strip()
        if val:
            return {val}
    return {fallback_key} if fallback_key else set()


def _collect_hardening_metrics(mycelium_dir: Path, repo_root: Path) -> dict[str, Any]:
    status, raw = _read_json_status(mycelium_dir / "hardening-queue.json", repo_root)
    if status == "ok" and (not isinstance(raw, dict) or not isinstance(raw.get("items"), list)):
        status = "unreadable"
    if status != "ok":
        return {
            "present": False,
            "status": status,
            "total_pending": 0,
            "stored_count": 0,
            "dismissed_count": 0,
            "pending_entry_count": 0,
            "dismissed_entry_count": 0,
            "shipped_count": None,
            "by_source": {
                "recall_violated": 0,
                "recurring_cluster": 0,
                "unshipped_candidate": 0,
            },
            "conversion_rate": None,
        }

    items = raw.get("items") or []
    dismissed = raw.get("dismissed")
    raw_dismissed_count = raw.get("dismissed_count")
    if (
        isinstance(raw_dismissed_count, int)
        and not isinstance(raw_dismissed_count, bool)
        and raw_dismissed_count >= 0
    ):
        # The queue keeps dismissals of items absent from this checkout; this
        # count covers only the items that exist now.
        dismissed_count = raw_dismissed_count
    else:
        dismissed_count = len(dismissed) if isinstance(dismissed, dict) else 0
    total_pending = _safe_int(raw.get("total_pending"), len(items))
    raw_shipped = raw.get("shipped_count")
    # A queue written before shipped_count existed (or with a malformed value)
    # does not say how many shipped: unknown, not zero.
    shipped_count: int | None = (
        raw_shipped
        if isinstance(raw_shipped, int) and not isinstance(raw_shipped, bool) and raw_shipped >= 0
        else None
    )

    pending_keys: set[str] = set()
    for it in items:
        if isinstance(it, dict):
            pending_keys.update(_entry_keys(it))

    raw_pending_entries = raw.get("pending_entry_count")
    if (
        isinstance(raw_pending_entries, int)
        and not isinstance(raw_pending_entries, bool)
        and raw_pending_entries >= 0
    ):
        pending_entry_count = raw_pending_entries
    elif len(items) == total_pending:
        pending_entry_count = len(pending_keys)
    else:
        pending_entry_count = total_pending

    raw_dismissed_entries = raw.get("dismissed_entry_count")
    if (
        isinstance(raw_dismissed_entries, int)
        and not isinstance(raw_dismissed_entries, bool)
        and raw_dismissed_entries >= 0
    ):
        dismissed_entry_count = raw_dismissed_entries
    elif isinstance(dismissed, dict):
        dismissed_keys: set[str] = set()
        for k, v in dismissed.items():
            if isinstance(v, dict):
                dismissed_keys.update(_entry_keys(v, str(k)))
            elif str(k).strip():
                dismissed_keys.add(str(k).strip())
        dismissed_keys -= pending_keys
        dismissed_entry_count = len(dismissed_keys)
    else:
        dismissed_entry_count = dismissed_count

    raw_counts = raw.get("counts_by_source")
    if isinstance(raw_counts, dict):
        by_source = {
            "recall_violated": _safe_int(raw_counts.get("recall_violated"), 0),
            "recurring_cluster": _safe_int(raw_counts.get("recurring_cluster"), 0),
            "unshipped_candidate": _safe_int(raw_counts.get("unshipped_candidate"), 0),
        }
    else:
        counted = Counter(
            str(it.get("source") or "")
            for it in items
            if isinstance(it, dict)
        )
        by_source = {
            "recall_violated": counted.get("recall_violated", 0),
            "recurring_cluster": counted.get("recurring_cluster", 0),
            "unshipped_candidate": counted.get("unshipped_candidate", 0),
        }

    denom = (shipped_count or 0) + pending_entry_count + dismissed_entry_count
    return {
        "present": True,
        "status": "ok",
        "total_pending": total_pending,
        "stored_count": len(items),
        "dismissed_count": dismissed_count,
        "pending_entry_count": pending_entry_count,
        "dismissed_entry_count": dismissed_entry_count,
        "shipped_count": shipped_count,
        "by_source": by_source,
        "conversion_rate": (
            _rate(shipped_count, denom) if shipped_count is not None else None
        ),
    }


def build_adaptive_health(
    repo_root: Path,
    *,
    min_rule_samples: int = 5,
    min_rule_sessions: int = 2,
    noisy_fix_rate_max: float = 0.20,
    window_sessions: int | None = None,
    window_days: float | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Compute cross-session adaptive telemetry health metrics for ``repo_root``."""
    try:
        resolved = repo_root.resolve()
    except OSError:
        resolved = repo_root

    eff_min_samples = max(1, int(min_rule_samples))
    eff_min_sessions = max(1, int(min_rule_sessions))
    mycelium_dir = resolved / ".mycelium"
    if _safe_is_symlink(repo_root) or _safe_is_symlink(mycelium_dir):
        return {
            "ok": False,
            "skipped_symlink": True,
            "repo_root": str(resolved),
            "min_rule_samples": eff_min_samples,
            "min_rule_sessions": eff_min_sessions,
            "noisy_fix_rate_max": float(noisy_fix_rate_max),
            "recall": _collect_recall_metrics(Path("/nonexistent"), resolved),
            "auto_lint": _collect_auto_lint_metrics(
                Path("/nonexistent"),
                resolved,
                min_rule_samples=eff_min_samples,
                min_rule_sessions=eff_min_sessions,
                noisy_fix_rate_max=float(noisy_fix_rate_max),
                window_sessions=window_sessions,
                window_days=window_days,
                max_bytes=max_bytes,
            ),
            "hardening_queue": _collect_hardening_metrics(Path("/nonexistent"), resolved),
        }

    return {
        "ok": True,
        "repo_root": str(resolved),
        "min_rule_samples": eff_min_samples,
        "min_rule_sessions": eff_min_sessions,
        "noisy_fix_rate_max": float(noisy_fix_rate_max),
        "recall": _collect_recall_metrics(mycelium_dir, resolved),
        "auto_lint": _collect_auto_lint_metrics(
            mycelium_dir,
            resolved,
            min_rule_samples=eff_min_samples,
            min_rule_sessions=eff_min_sessions,
            noisy_fix_rate_max=float(noisy_fix_rate_max),
            window_sessions=window_sessions,
            window_days=window_days,
            max_bytes=max_bytes,
        ),
        "hardening_queue": _collect_hardening_metrics(mycelium_dir, resolved),
    }


def format_report(data: dict[str, Any]) -> str:
    """Format a human-readable scorecard across recall, auto-lint, and hardening."""
    recall = data.get("recall") or {}
    al = data.get("auto_lint") or {}
    hq = data.get("hardening_queue") or {}

    lines = [f"MYCELIUM ADAPTIVE HEALTH ({data.get('repo_root', '')})"]
    lines.append(
        f"- Recall [{recall.get('status', 'absent')}]: "
        f"{recall.get('entries_count', 0)} entries | "
        f"verified_resolved={recall.get('verified_crash_resolved', 0)} | "
        f"post_error={recall.get('post_injection_error', 0)} | "
        f"proactive={recall.get('injected_proactive', 0)} | "
        f"reactive_unresolved={recall.get('injected_reactive_unresolved', 0)} | "
        f"quarantined={recall.get('quarantined_count', 0)} | "
        f"resolution_rate={_pct(recall.get('resolution_rate'))}"
    )
    lines.append(
        f"- Auto-lint [{al.get('status', 'absent')}]: "
        f"{al.get('sessions_with_lint', 0)} log(s) | "
        f"{al.get('clean_edits', 0)} clean edits | "
        f"{al.get('flagged_runs', 0)} flagged runs | "
        f"{len(al.get('per_rule') or {})} rules seen | "
        f"flagged_without_outcome={al.get('flagged_without_outcome', 0)} | "
        f"lint_unmeasured={al.get('lint_unmeasured_count', 0)}"
    )
    win = al.get("window") or {}
    if win:
        lines.append(
            f"  - Window: newest {win.get('sessions') or 'all'} session log(s) within "
            f"{_fmt_days(win.get('days'))}, {win.get('max_bytes', 0)} bytes max | "
            f"read={win.get('files_read', 0)} of {win.get('files_considered', 0)} | "
            f"outside_window={win.get('files_outside_window', 0)} | "
            f"truncated={win.get('truncated_files', 0)} | "
            f"skipped_for_bytes={win.get('files_skipped_for_bytes', 0)}"
        )
    per_rule = al.get("per_rule") or {}
    if per_rule:
        for rule, st in sorted(
            per_rule.items(),
            key=lambda kv: (-(kv[1]["flagged"] + kv[1]["total_outcomes"]), kv[0]),
        ):
            lines.append(
                f"  - {rule}: flagged={st['flagged']}, fixed={st['fixed']}, "
                f"waived={st['waived']}, unresolved_at_stop={st['unresolved_at_stop']}, "
                f"withdrawn_reverted={st.get('withdrawn_reverted', 0)} "
                f"(fix_rate={_pct(st['fix_rate'], '.0%')}, outcomes={st['total_outcomes']})"
            )
    noisy = al.get("noisy_rules") or []
    if noisy:
        noisy_desc = ", ".join(
            f"{r['rule']} ({r['fixed']} fixed, {r['waived']} waived of {r['total_outcomes']})"
            for r in noisy
        )
        lines.append(f"  - Noisy rule candidates: {noisy_desc}")
    hotspots = al.get("file_hotspots") or []
    if hotspots:
        top_files = ", ".join(f"{h['relpath']} ({h['flagged']})" for h in hotspots[:5])
        lines.append(f"  - File hotspots: {top_files}")

    by_src = hq.get("by_source") or {}
    shipped = hq.get("shipped_count")
    lines.append(
        f"- Hardening queue [{hq.get('status', 'absent')}]: "
        f"pending={hq.get('total_pending', 0)} "
        f"(recall_violated={by_src.get('recall_violated', 0)}, "
        f"recurring={by_src.get('recurring_cluster', 0)}, "
        f"candidate={by_src.get('unshipped_candidate', 0)}) | "
        f"dismissed={hq.get('dismissed_count', 0)} | "
        f"shipped={'unknown' if shipped is None else shipped} | "
        f"conversion_rate={_pct(hq.get('conversion_rate'))}"
    )
    return "\n".join(lines)


def format_summary_line(data: dict[str, Any], *, max_chars: int = 320) -> str:
    """Return a concise one-line noisy-rule anomaly alert, or '' when healthy."""
    al = data.get("auto_lint") or {}
    noisy = al.get("noisy_rules") or []
    if not noisy:
        return ""
    parts = [
        f"{' '.join(str(r['rule']).split())} ({r['fixed']}/{r['total_outcomes']} fixed across "
        f"{r.get('sessions', 0)} sessions, {r['unresolved_at_stop']} ignored"
        + (f", {r['waived']} waived" if r.get("waived") else "")
        + ")"
        for r in noisy[:3]
    ]
    if any(r.get("waived") for r in noisy):
        advice = (
            "Some findings were already waived; review the ones still ignored "
            "or adjust linters via setup_linters.py."
        )
    else:
        advice = (
            "Review recurring findings, add # ANALYSIS_OK[rule] "
            "waivers where justified, or adjust linters via setup_linters.py."
        )
    raw = (
        "MYCELIUM TELEMETRY ALERT: low-yield scilintr rule(s) "
        f"({'; '.join(parts)}). {advice}"
    )
    return hb.budget_channel(raw, max(40, int(max_chars)), marker="...")


def build_summary_line(
    repo_root: Path,
    *,
    max_chars: int = 320,
    min_rule_samples: int = 5,
    min_rule_sessions: int = 2,
    noisy_fix_rate_max: float = 0.20,
    only_if_linter_enabled: bool = False,
    window_sessions: int | None = None,
    window_days: float | None = None,
    max_bytes: int | None = None,
) -> str:
    """Build concise noisy-rule anomaly alert without reading recall or hardening ledgers."""
    try:
        resolved = repo_root.resolve()
    except OSError:
        resolved = repo_root

    mycelium_dir = resolved / ".mycelium"
    if _safe_is_symlink(repo_root) or _safe_is_symlink(mycelium_dir):
        return ""
    if only_if_linter_enabled and not auto_lint.is_any_linter_enabled(resolved):
        return ""

    al = _collect_auto_lint_metrics(
        mycelium_dir,
        resolved,
        min_rule_samples=max(1, int(min_rule_samples)),
        min_rule_sessions=max(1, int(min_rule_sessions)),
        noisy_fix_rate_max=float(noisy_fix_rate_max),
        window_sessions=window_sessions,
        window_days=window_days,
        max_bytes=max_bytes,
    )
    return format_summary_line({"auto_lint": al}, max_chars=max_chars)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cross-session adaptive telemetry & health scorecard."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("report", help="Print cross-session adaptive health report.")
    p_rep.add_argument("--repo", type=Path, default=Path.cwd())
    p_rep.add_argument("--json", action="store_true")
    p_rep.add_argument("--min-rule-samples", type=int, default=5)
    p_rep.add_argument("--min-rule-sessions", type=int, default=2)
    p_rep.add_argument("--noisy-fix-rate-max", type=float, default=0.20)
    p_rep.add_argument(
        "--window-sessions", type=int, default=None,
        help=f"Newest session logs judged (0: all; default {DEFAULT_WINDOW_SESSIONS}).",
    )
    p_rep.add_argument(
        "--window-days", type=float, default=None,
        help=f"Only logs modified within this many days (0: any age; default {DEFAULT_WINDOW_DAYS}).",
    )
    p_rep.add_argument(
        "--max-bytes", type=int, default=None,
        help=f"Most event-log bytes read (default {DEFAULT_MAX_BYTES}).",
    )

    p_sum = sub.add_parser(
        "summary-line", help="Emit concise noisy-rule anomaly alert if applicable."
    )
    p_sum.add_argument("--repo", type=Path, default=Path.cwd())
    p_sum.add_argument("--max-chars", type=int, default=320)
    p_sum.add_argument("--min-rule-samples", type=int, default=5)
    p_sum.add_argument("--min-rule-sessions", type=int, default=2)
    p_sum.add_argument("--noisy-fix-rate-max", type=float, default=0.20)
    p_sum.add_argument(
        "--window-sessions", type=int, default=None,
        help=f"Newest session logs judged (0: all; default {DEFAULT_WINDOW_SESSIONS}).",
    )
    p_sum.add_argument(
        "--window-days", type=float, default=None,
        help=f"Only logs modified within this many days (0: any age; default {DEFAULT_WINDOW_DAYS}).",
    )
    p_sum.add_argument(
        "--max-bytes", type=int, default=None,
        help=f"Most event-log bytes read (default {DEFAULT_MAX_BYTES}).",
    )
    p_sum.add_argument(
        "--only-if-linter-enabled",
        action="store_true",
        help="Return empty unless at least one scilintr linter is enabled in .living/linters.json.",
    )

    args = parser.parse_args(argv)
    resolved = find_living_repo_root(args.repo) or args.repo.resolve()

    if args.cmd == "report":
        data = build_adaptive_health(
            resolved,
            min_rule_samples=args.min_rule_samples,
            min_rule_sessions=args.min_rule_sessions,
            noisy_fix_rate_max=args.noisy_fix_rate_max,
            window_sessions=args.window_sessions,
            window_days=args.window_days,
            max_bytes=args.max_bytes,
        )
        if args.json:
            sys.stdout.write(json.dumps(data, indent=2) + "\n")
        else:
            sys.stdout.write(format_report(data) + "\n")
    elif args.cmd == "summary-line":
        line = build_summary_line(
            resolved,
            max_chars=args.max_chars,
            min_rule_samples=args.min_rule_samples,
            min_rule_sessions=args.min_rule_sessions,
            noisy_fix_rate_max=args.noisy_fix_rate_max,
            only_if_linter_enabled=args.only_if_linter_enabled,
            window_sessions=args.window_sessions,
            window_days=args.window_days,
            max_bytes=args.max_bytes,
        )
        if line:
            sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
