#!/usr/bin/env python3
"""Cross-session adaptive telemetry & health scorecard for Mycelium (Phase 3).

Aggregates read-only telemetry across three Mycelium sources inside a repo:
  1. ``.mycelium/recall-ledger.json`` (recall injection, credit, blame, quarantine)
  2. ``.mycelium/sessions/*/auto-lint-events.jsonl`` and
     ``.mycelium/auto-lint-events.jsonl`` (per-rule fix/waive/ignore rates & hotspots)
  3. ``.mycelium/hardening-queue.json`` (pending backlog, dismissed, shipped counts)

Pure Python 3.9+ stdlib only. Strictly read-only and fail-open on missing files,
corrupt JSON/JSONL lines, or symlink violations.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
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


def _read_json_safe(path: Path, repo_root: Path) -> Any:
    if _path_has_symlink_component(path, stop_at=repo_root) or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, (bool, float)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, parsed)


def _collect_recall_metrics(mycelium_dir: Path, repo_root: Path) -> dict[str, Any]:
    raw = _read_json_safe(mycelium_dir / "recall-ledger.json", repo_root)
    if isinstance(raw, dict) and str(raw.get("schema_version") or "") != "3":
        mirror = _read_json_safe(mycelium_dir / "recall-ledger.v3.json", repo_root)
        raw = (
            mirror
            if (isinstance(mirror, dict) and str(mirror.get("schema_version") or "") == "3")
            else None
        )
    elif not isinstance(raw, dict):
        raw = None
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {
            "present": False,
            "entries_count": 0,
            "verified_crash_resolved": 0,
            "post_injection_error": 0,
            "injected_proactive": 0,
            "injected_reactive_unresolved": 0,
            "quarantined_count": 0,
            "needs_hardening_count": 0,
            "resolution_rate": 0.0,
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
        "entries_count": len(entries),
        "verified_crash_resolved": verified,
        "post_injection_error": errors,
        "injected_proactive": proactive,
        "injected_reactive_unresolved": reactive_unresolved,
        "quarantined_count": quarantined,
        "needs_hardening_count": needs_hardening,
        "resolution_rate": round(verified / denom, 4) if denom > 0 else 0.0,
    }


def _collect_auto_lint_metrics(
    mycelium_dir: Path,
    repo_root: Path,
    *,
    min_rule_samples: int,
    min_rule_sessions: int = 2,
    noisy_fix_rate_max: float,
) -> dict[str, Any]:
    event_files: list[Path] = []
    shared_events = mycelium_dir / "auto-lint-events.jsonl"
    if (
        not _path_has_symlink_component(shared_events, stop_at=repo_root)
        and shared_events.is_file()
    ):
        event_files.append(shared_events)

    sessions_dir = mycelium_dir / "sessions"
    if (
        not _path_has_symlink_component(sessions_dir, stop_at=repo_root)
        and sessions_dir.is_dir()
    ):
        try:
            for sdir in sorted(sessions_dir.iterdir()):
                if _safe_is_symlink(sdir) or not sdir.is_dir():
                    continue
                evf = sdir / "auto-lint-events.jsonl"
                if not _safe_is_symlink(evf) and evf.is_file():
                    event_files.append(evf)
        except OSError:
            pass

    total_events = 0
    clean_edits = 0
    flagged_runs = 0
    file_flag_counts: Counter[str] = Counter()
    rule_buckets: dict[str, dict[str, int]] = {}
    sessions_per_rule: dict[str, set[str]] = {}

    def _bucket(rule: str) -> dict[str, int]:
        if rule not in rule_buckets:
            rule_buckets[rule] = {
                "flagged": 0,
                "fixed": 0,
                "waived": 0,
                "unresolved_at_stop": 0,
            }
        return rule_buckets[rule]

    for evf in event_files:
        try:
            lines = evf.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        sid_key = evf.parent.name if evf.parent != mycelium_dir else "_shared"
        file_buckets: dict[str, dict[str, int]] = {}

        def _fbucket(rule: str) -> dict[str, int]:
            if rule not in file_buckets:
                file_buckets[rule] = {
                    "flagged": 0,
                    "fixed": 0,
                    "waived": 0,
                    "unresolved_at_stop": 0,
                }
            sessions_per_rule.setdefault(rule, set()).add(sid_key)
            return file_buckets[rule]

        for raw_line in lines:
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("event") or "")
            total_events += 1
            relpath = str(ev.get("relpath") or "")
            if etype == "clean_edit":
                clean_edits += 1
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
                    if ev.get("supersedes_stop") and fb["unresolved_at_stop"] > 0:
                        fb["unresolved_at_stop"] -= 1
            elif etype == "resolved_waived":
                rs = str(ev.get("rule") or "").strip()
                if rs:
                    fb = _fbucket(rs)
                    fb["waived"] += 1
                    if ev.get("supersedes_stop") and fb["unresolved_at_stop"] > 0:
                        fb["unresolved_at_stop"] -= 1
            elif etype == "unresolved_at_stop":
                rs = str(ev.get("rule") or "").strip()
                if rs:
                    _fbucket(rs)["unresolved_at_stop"] += 1

        for rule, fcounts in file_buckets.items():
            dst = _bucket(rule)
            for k in ("flagged", "fixed", "waived", "unresolved_at_stop"):
                dst[k] += fcounts[k]

    min_samples = max(1, int(min_rule_samples))
    min_sessions = max(1, int(min_rule_sessions))
    per_rule: dict[str, dict[str, Any]] = {}
    noisy_rules: list[dict[str, Any]] = []
    for rule, counts in sorted(rule_buckets.items()):
        total_outcomes = (
            counts["fixed"] + counts["waived"] + counts["unresolved_at_stop"]
        )
        fix_rate = round(counts["fixed"] / total_outcomes, 4) if total_outcomes > 0 else 0.0
        waive_rate = round(counts["waived"] / total_outcomes, 4) if total_outcomes > 0 else 0.0
        ignore_rate = (
            round(counts["unresolved_at_stop"] / total_outcomes, 4)
            if total_outcomes > 0
            else 0.0
        )
        entry = {
            **counts,
            "sessions": len(sessions_per_rule.get(rule, ())),
            "total_outcomes": total_outcomes,
            "fix_rate": fix_rate,
            "waive_rate": waive_rate,
            "ignore_rate": ignore_rate,
        }
        per_rule[rule] = entry
        if (
            total_outcomes >= min_samples
            and entry["sessions"] >= min_sessions
            and fix_rate <= noisy_fix_rate_max
        ):
            noisy_rules.append({"rule": rule, **entry})

    noisy_rules.sort(key=lambda r: (r["fix_rate"], -r["total_outcomes"], r["rule"]))
    file_hotspots = [
        {"relpath": rel, "flagged": cnt}
        for rel, cnt in file_flag_counts.most_common(10)
    ]

    return {
        "sessions_with_lint": len(event_files),
        "total_events": total_events,
        "clean_edits": clean_edits,
        "flagged_runs": flagged_runs,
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
    raw = _read_json_safe(mycelium_dir / "hardening-queue.json", repo_root)
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return {
            "present": False,
            "total_pending": 0,
            "stored_count": 0,
            "dismissed_count": 0,
            "pending_entry_count": 0,
            "dismissed_entry_count": 0,
            "shipped_count": 0,
            "by_source": {
                "recall_violated": 0,
                "recurring_cluster": 0,
                "unshipped_candidate": 0,
            },
            "conversion_rate": 0.0,
        }

    items = raw.get("items") or []
    dismissed = raw.get("dismissed")
    dismissed_count = len(dismissed) if isinstance(dismissed, dict) else 0
    total_pending = _safe_int(raw.get("total_pending"), len(items))
    shipped_count = _safe_int(raw.get("shipped_count"), 0)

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

    denom = shipped_count + pending_entry_count + dismissed_entry_count
    return {
        "present": True,
        "total_pending": total_pending,
        "stored_count": len(items),
        "dismissed_count": dismissed_count,
        "pending_entry_count": pending_entry_count,
        "dismissed_entry_count": dismissed_entry_count,
        "shipped_count": shipped_count,
        "by_source": by_source,
        "conversion_rate": round(shipped_count / denom, 4) if denom > 0 else 0.0,
    }


def build_adaptive_health(
    repo_root: Path,
    *,
    min_rule_samples: int = 5,
    min_rule_sessions: int = 2,
    noisy_fix_rate_max: float = 0.20,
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
        "- Recall: "
        f"{recall.get('entries_count', 0)} entries | "
        f"verified_resolved={recall.get('verified_crash_resolved', 0)} | "
        f"post_error={recall.get('post_injection_error', 0)} | "
        f"proactive={recall.get('injected_proactive', 0)} | "
        f"reactive_unresolved={recall.get('injected_reactive_unresolved', 0)} | "
        f"quarantined={recall.get('quarantined_count', 0)} | "
        f"resolution_rate={recall.get('resolution_rate', 0.0):.1%}"
    )
    lines.append(
        "- Auto-lint: "
        f"{al.get('sessions_with_lint', 0)} log(s) | "
        f"{al.get('clean_edits', 0)} clean edits | "
        f"{al.get('flagged_runs', 0)} flagged runs | "
        f"{len(al.get('per_rule') or {})} rules seen"
    )
    per_rule = al.get("per_rule") or {}
    if per_rule:
        for rule, st in sorted(
            per_rule.items(),
            key=lambda kv: (-(kv[1]["flagged"] + kv[1]["total_outcomes"]), kv[0]),
        ):
            lines.append(
                f"  - {rule}: flagged={st['flagged']}, fixed={st['fixed']}, "
                f"waived={st['waived']}, unresolved_at_stop={st['unresolved_at_stop']} "
                f"(fix_rate={st['fix_rate']:.0%}, outcomes={st['total_outcomes']})"
            )
    noisy = al.get("noisy_rules") or []
    if noisy:
        noisy_desc = ", ".join(
            f"{r['rule']} ({r['fix_rate']:.0%} fixed over {r['total_outcomes']})"
            for r in noisy
        )
        lines.append(f"  - Noisy rule candidates: {noisy_desc}")
    hotspots = al.get("file_hotspots") or []
    if hotspots:
        top_files = ", ".join(f"{h['relpath']} ({h['flagged']})" for h in hotspots[:5])
        lines.append(f"  - File hotspots: {top_files}")

    by_src = hq.get("by_source") or {}
    lines.append(
        "- Hardening queue: "
        f"pending={hq.get('total_pending', 0)} "
        f"(recall_violated={by_src.get('recall_violated', 0)}, "
        f"recurring={by_src.get('recurring_cluster', 0)}, "
        f"candidate={by_src.get('unshipped_candidate', 0)}) | "
        f"dismissed={hq.get('dismissed_count', 0)} | "
        f"shipped={hq.get('shipped_count', 0)} | "
        f"conversion_rate={hq.get('conversion_rate', 0.0):.1%}"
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
        f"{r.get('sessions', 0)} sessions, {r['unresolved_at_stop']} ignored)"
        for r in noisy[:3]
    ]
    raw = (
        "MYCELIUM TELEMETRY ALERT: low-yield scilintr rule(s) "
        f"({'; '.join(parts)}). Review recurring findings, add # ANALYSIS_OK[rule] "
        "waivers where justified, or adjust linters via setup_linters.py."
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

    p_sum = sub.add_parser(
        "summary-line", help="Emit concise noisy-rule anomaly alert if applicable."
    )
    p_sum.add_argument("--repo", type=Path, default=Path.cwd())
    p_sum.add_argument("--max-chars", type=int, default=320)
    p_sum.add_argument("--min-rule-samples", type=int, default=5)
    p_sum.add_argument("--min-rule-sessions", type=int, default=2)
    p_sum.add_argument("--noisy-fix-rate-max", type=float, default=0.20)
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
        )
        if line:
            sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
