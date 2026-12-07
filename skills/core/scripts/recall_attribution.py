#!/usr/bin/env python3
"""Grounded-automation recall attribution, quarantine, and escalation.

Attributes injected active-recall entries at session end using **only**
objective runtime signals (no git-diff keyword-obedience heuristics):
  1. ``post_injection_error`` — the exact same command (hashed identity) failed
     again after the entry was shown on its failure, or the entry was shown right
     before that exact command ran and it failed; in both cases with no later pass
     of that command. Unrelated failures that share an error class never count.
  2. ``verified_crash_resolved`` — the exact failing command passed again after
     an observed change (edit or mutating shell command). A pass with no change in
     between is a flaky retry and earns nothing.
  3. ``injected_proactive`` — entry was injected on prompt/edit/command
     without subsequent error.
  4. ``injected_reactive_unresolved`` — entry was injected on an error without
     a verified re-run recovery recorded in the session.

Maintains an idempotent, lock-protected, symlink-safe ledger at
``<repo>/.mycelium/recall-ledger.json`` keyed exclusively by collision-free
``canonical_key`` (``tier:store:stable_id``). Never refreshes ``last_validated``
or adds positive ranking boosts from agent compliance.

Python 3.9+ stdlib only. Fail-open on corrupt files, read-only filesystems, and
symlinks.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import memory_index  # noqa: E402
from mycelium_locks import (  # noqa: E402
    LockError,
    _VALID_SESSION_ID_RE,
    atomic_write_text,
    coordination_root_for,
    durable_path_lock,
    path_has_symlink_component as _path_has_symlink_component,
    safe_is_symlink as _safe_is_symlink,
    sanitize_session_id as _validate_session_id,
)

LEDGER_SCHEMA_VERSION = "3"
# Ledgers written before schema 3 were scored by a looser oracle (no exact re-run,
# no change requirement) and are not carried forward.
COMPATIBLE_LEDGER_SCHEMAS = frozenset({"3"})
LEDGER_RELPATH = Path(".mycelium") / "recall-ledger.json"

OUTCOMES = (
    "post_injection_error",
    "verified_crash_resolved",
    "injected_proactive",
    "injected_reactive_unresolved",
)

ESCALATION_LABELS = (
    "needs_structural_hardening",
    "quarantined",
    "verified_helpful",
    "none",
)

# Stop-time ledger writes run inside a hook with a 15 s budget. Waiting longer than
# this for another session's lock skips the write (LockError is caught); the
# session is attributed again at its next Stop.
HOOK_LEDGER_LOCK_TIMEOUT = 2.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_repo_root(start: Path) -> Path | None:
    cur = start.resolve() if start.exists() else start
    for candidate in (cur, *cur.parents):
        if (candidate / ".living").is_dir() or (candidate / ".mycelium").is_dir():
            return candidate
    return None


def _ledger_path(repo_root: Path) -> Path:
    return repo_root / LEDGER_RELPATH


def _empty_ledger() -> dict[str, Any]:
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "updated_at": _utc_now_iso(),
        "sessions_seen": [],
        "session_outcomes": {},
        "folded_sessions": [],
        "entries": {},
    }


def _mirror_path(path: Path) -> Path:
    """Schema-3 copy of a ledger that older builds never read or write."""
    return path.with_name(path.stem + ".v3.json")


def _folded_token(session_id: str) -> str:
    return _h12("sess\0" + session_id)


def _read_json_safe(path: Path, repo_root: Path) -> Any | None:
    if not path.exists() or _path_has_symlink_component(path, stop_at=repo_root):
        return None
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _count(value: Any) -> int:
    """A non-negative count; a malformed value (`"x"`, a list, a bool) reads as zero."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return 0


def _str_list(value: Any) -> list[str]:
    return [x for x in value if isinstance(x, str) and x] if isinstance(value, list) else []


_LEDGER_COUNT_FIELDS = (
    "times_injected",
    "post_injection_error",
    "verified_crash_resolved",
    "released_post_injection_error",
)
_LEDGER_TEXT_FIELDS = (
    "canonical_key", "tier", "store", "stable_id", "entry_id", "source_file", "title",
    "mitigation_type", "status", "escalation", "last_session_id", "last_outcome", "last_updated",
)
# Sessions whose failures a release already moved out of the pause; their later
# re-evaluation withdraws from the released count, never from a live one.
_RELEASED_SESSIONS_MAX = 1000


def _normalize_ledger_entry(rec: dict[str, Any]) -> dict[str, Any]:
    """One ledger record with every field this module reads type-checked.

    A malformed value reads as zero or empty, so a hand-edited or damaged ledger never
    raises; the next write stores the repaired record.
    """
    out = dict(rec)
    raw_outcomes = rec.get("outcomes")
    outcomes = {
        str(k): _count(v) for k, v in raw_outcomes.items() if isinstance(k, str)
    } if isinstance(raw_outcomes, dict) else {}
    for k in OUTCOMES:
        outcomes.setdefault(k, 0)
    out["outcomes"] = outcomes
    for field in _LEDGER_COUNT_FIELDS:
        if field in rec:
            out[field] = _count(rec.get(field))
    for field in _LEDGER_TEXT_FIELDS:
        if field in rec and not isinstance(rec.get(field), str):
            out[field] = ""
    out["quarantined"] = rec.get("quarantined") is True
    for field in ("projects_helped", "projects_errored", "released_sessions"):
        if field in rec:
            out[field] = _str_list(rec.get(field))
    if "project_outcomes" in rec:
        po = rec.get("project_outcomes")
        out["project_outcomes"] = {
            str(t): {str(k): _count(v) for k, v in m.items() if isinstance(k, str)}
            for t, m in po.items()
            if isinstance(t, str) and isinstance(m, dict)
        } if isinstance(po, dict) else {}
    if "project_aliases" in rec:
        pa = rec.get("project_aliases")
        out["project_aliases"] = {
            str(t): _str_list(v) for t, v in pa.items() if isinstance(t, str)
        } if isinstance(pa, dict) else {}
    return out


def _normalize_ledger(raw: dict[str, Any]) -> dict[str, Any]:
    entries = raw.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    sessions_seen = raw.get("sessions_seen")
    if not isinstance(sessions_seen, list):
        sessions_seen = []
    session_outcomes = raw.get("session_outcomes")
    if not isinstance(session_outcomes, dict):
        session_outcomes = {}
    folded = raw.get("folded_sessions")
    if not isinstance(folded, list):
        folded = []
    return {
        "schema_version": str(raw.get("schema_version") or LEDGER_SCHEMA_VERSION),
        "updated_at": str(raw.get("updated_at") or ""),
        "sessions_seen": [str(s) for s in sessions_seen if isinstance(s, str)],
        "session_outcomes": {
            str(sid): {str(k): str(v) for k, v in m.items() if isinstance(k, str) and isinstance(v, str)}
            for sid, m in session_outcomes.items()
            if isinstance(sid, str) and isinstance(m, dict)
        },
        "folded_sessions": sorted({str(t) for t in folded if isinstance(t, str)}),
        "entries": {
            str(ckey): _normalize_ledger_entry(rec)
            for ckey, rec in entries.items()
            if isinstance(ckey, str) and isinstance(rec, dict)
        },
    }


def load_ledger(repo_root: Path) -> dict[str, Any]:
    """Load ``.mycelium/recall-ledger.json`` safely; return empty structure on error."""
    path = _ledger_path(repo_root)
    raw = _read_json_safe(path, repo_root)
    if not isinstance(raw, dict):
        return _empty_ledger()
    if str(raw.get("schema_version") or "") not in COMPATIBLE_LEDGER_SCHEMAS:
        # An older build relabelled the live ledger; its schema-3 mirror still holds
        # this build's history (restored on the next write).
        raw = _read_json_safe(_mirror_path(path), repo_root)
        if not isinstance(raw, dict) or str(raw.get("schema_version") or "") not in COMPATIBLE_LEDGER_SCHEMAS:
            return _empty_ledger()
    return _normalize_ledger(raw)


def get_quarantined_keys(repo_root: Path | None) -> set[str]:
    """Return lowercased canonical/display keys marked ``quarantined=True``."""
    if repo_root is None:
        return set()
    return memory_index._load_quarantined_keys(repo_root)


def compute_escalation_and_quarantine(
    outcomes: dict[str, int],
    *,
    tier: str = "local",
    mitigation_type: str = "unknown",
    source_file: str = "learnings",
    lifetime_post_injection_error: int | None = None,
) -> tuple[str, bool]:
    """Compute ``(escalation, quarantined)`` from objective outcome counts.

    ``outcomes["post_injection_error"]`` counts failures since the last release
    and drives the pause. ``lifetime_post_injection_error`` (released failures
    included) drives the hardening and verified-helpful labels, so a release lifts
    the pause without making past failures disappear.
    """
    post_err = int(outcomes.get("post_injection_error", 0) or 0)
    life_err = max(post_err, int(lifetime_post_injection_error or 0))
    crash_res = int(outcomes.get("verified_crash_resolved", 0) or 0)
    proactive = int(outcomes.get("injected_proactive", 0) or 0)

    mit_norm = (mitigation_type or "unknown").strip().lower()
    tier_norm = (tier or "local").strip().lower()

    # Net evidence: verified exact re-run credits offset same-command failures, so a
    # single credit can no longer exempt an entry forever, and a lesson that keeps
    # helping is not paused. Quarantine pauses only unprompted (proactive) pushes.
    quarantined = (post_err - crash_res) >= 2 or (
        proactive >= 8 and post_err >= 1 and post_err > crash_res
    )

    src_norm = (source_file or "learnings").strip().lower()
    if life_err >= 2 and mit_norm != "structural" and tier_norm == "local" and src_norm != "findings":
        escalation = "needs_structural_hardening"
    elif quarantined:
        escalation = "quarantined"
    elif crash_res >= 2 and life_err == 0:
        escalation = "verified_helpful"
    else:
        escalation = "none"

    return escalation, quarantined


def _load_living_entry_maps(
    repo_root: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Current learnings by canonical key and by stable id.

    Never by ``L-N``: that is a position a branch switch or merge reassigns, so a
    lookup by it would relabel one learning's record with another's fields.
    """
    living_dir = repo_root / ".living"
    if not living_dir.is_dir() or _safe_is_symlink(living_dir):
        return {}, {}
    try:
        entries = memory_index.parse_living_entries(living_dir)
    except Exception:
        return {}, {}
    by_ckey: dict[str, dict[str, Any]] = {}
    by_sid: dict[str, dict[str, Any]] = {}
    for e in entries:
        if e.get("canonical_key"):
            by_ckey[str(e["canonical_key"])] = e
        if e.get("stable_id"):
            by_sid[str(e["stable_id"])] = e
    return by_ckey, by_sid


def _live_entry(
    ckey: str, by_ckey: dict[str, dict[str, Any]], by_sid: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """The current learning for a canonical key: by the key, then by the stable id inside it."""
    live = by_ckey.get(ckey)
    if live is None and ckey.count(":") >= 2:
        sid = ckey.split(":", 2)[2]
        live = by_sid.get(sid) if sid else None
    return live


def _load_session_events(session_dir: Path, repo_root: Path) -> list[dict[str, Any]]:
    telemetry_path = session_dir / "active-recall-events.jsonl"
    if not telemetry_path.is_file() or _path_has_symlink_component(telemetry_path, stop_at=repo_root):
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in telemetry_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(_normalize_event(obj))
    except OSError:
        return []
    return rows


_EVENT_LIST_FIELDS = (
    "injected_ids", "injected_keys", "deduped_keys", "deduped_ids", "canonical_keys",
    "error_matched_keys", "resolved_keys",
)


def _normalize_event(row: dict[str, Any]) -> dict[str, Any]:
    """A telemetry row with the fields Stop iterates type-checked (bad values read as empty)."""
    out = dict(row)
    for field in _EVENT_LIST_FIELDS:
        if field in row:
            out[field] = _str_list(row.get(field))
    for field in ("injected_hits", "hits"):
        if field in row:
            v = row.get(field)
            out[field] = [h for h in v if isinstance(h, dict)] if isinstance(v, list) else []
    return out


def _hit_canonical_key(hit: dict[str, Any], repo_root: Path) -> str:
    ckey = str(hit.get("canonical_key") or "").strip()
    if ckey:
        return ckey
    eid = str(hit.get("entry_id") or "").strip()
    tier = str(hit.get("tier") or "").strip().lower()
    if not tier:
        tier = "global" if eid.startswith("G-") else "local"
    store = str(hit.get("store") or "").strip()
    if not store:
        if tier == "global":
            store = str(hit.get("domain") or "global")
        else:
            store = repo_root.name
    sid = str(hit.get("stable_id") or eid)
    return memory_index.make_canonical_key(tier, store, sid)


def evaluate_session(
    repo_root: Path,
    session_id: str | None = None,
    *,
    update_ledger: bool = False,
    allow_global_ledger: bool | None = None,
) -> dict[str, Any]:
    """Evaluate objective active-recall outcomes for one session (or latest session)."""
    repo_root = repo_root.resolve()
    sessions_root = repo_root / ".mycelium" / "sessions"
    if not sessions_root.is_dir() or _path_has_symlink_component(sessions_root, stop_at=repo_root):
        return {
            "ok": True,
            "session_id": session_id or "",
            "evaluated": [],
            "counts": {k: 0 for k in OUTCOMES},
            "ledger_updated": False,
            "reason": "no_sessions_dir",
        }

    if session_id:
        valid_sid = _validate_session_id(session_id)
        if not valid_sid:
            return {
                "ok": False,
                "session_id": session_id,
                "evaluated": [],
                "counts": {k: 0 for k in OUTCOMES},
                "ledger_updated": False,
                "reason": "invalid_session_id",
            }
        session_dir = sessions_root / valid_sid
    else:
        candidates = [
            p
            for p in sessions_root.iterdir()
            if p.is_dir() and not _safe_is_symlink(p) and (p / "active-recall-events.jsonl").is_file()
        ]
        if not candidates:
            return {
                "ok": True,
                "session_id": "",
                "evaluated": [],
                "counts": {k: 0 for k in OUTCOMES},
                "ledger_updated": False,
                "reason": "no_sessions_found",
            }
        candidates.sort(key=lambda p: (p / "active-recall-events.jsonl").stat().st_mtime, reverse=True)
        session_dir = candidates[0]
        valid_sid = session_dir.name

    events = _load_session_events(session_dir, repo_root)
    state_data = _read_json_safe(session_dir / "active-recall-state.json", repo_root) or {}
    pending_data = _read_json_safe(session_dir / "pending-error-recovery.json", repo_root) or {}

    if not events and not state_data.get("injected_entries"):
        return {
            "ok": True,
            "session_id": valid_sid,
            "evaluated": [],
            "counts": {k: 0 for k in OUTCOMES},
            "ledger_updated": False,
            "reason": "no_recall_events",
        }

    key_hits: dict[str, list[dict[str, Any]]] = {}
    verified_resolved_keys: set[str] = set()
    post_injection_repeat_errors: set[str] = set()
    warned_then_crashed: set[str] = set()

    # Only pending files written by the exact re-run oracle (schema 2) carry credit.
    if (
        isinstance(pending_data, dict)
        and pending_data.get("schema") == 2
        and pending_data.get("status") == "verified_crash_resolved"
    ):
        for k in _str_list(pending_data.get("resolved_keys")):
            verified_resolved_keys.add(k)

    # Evidence is grouped by the exact command (hashed identity) so an unrelated
    # failure that merely shares an error class never counts against a lesson.
    #   proactive_cmd[ckey]  -> [(idx, identity)] PreToolUse injections on a Bash command
    #   error_cmd[ckey]      -> [(idx, identity)] confirmed failures where ckey was shown or re-matched
    #   blame_cmd[ckey]      -> the subset where ckey matched the error text or signature itself;
    #                           only these count as blame (a path or command match is context,
    #                           and rows without a recorded reason never blame)
    #   pass_idx[identity]   -> [idx] passes of that exact command (credited or not)
    proactive_cmd: dict[str, list[tuple[int, str]]] = {}
    error_cmd: dict[str, list[tuple[int, str]]] = {}
    blame_cmd: dict[str, list[tuple[int, str]]] = {}
    pass_idx: dict[str, list[int]] = {}
    verified_pass_idx: dict[str, list[int]] = {}

    for idx, ev in enumerate(events):
        ev_type = str(ev.get("event") or "")
        hook_ev = str(ev.get("hook_event") or ev_type or "")
        ident = str(ev.get("command_identity") or "")

        if ev_type in {"verified_crash_resolved", "recovered_without_change", "recovered_unverifiable"}:
            if ident:
                pass_idx.setdefault(ident, []).append(idx)
            if ev_type == "verified_crash_resolved" and ident:
                verified_pass_idx.setdefault(ident, []).append(idx)
                for k in ev.get("canonical_keys") or []:
                    if isinstance(k, str) and k:
                        verified_resolved_keys.add(k)
            continue

        if ev_type == "compaction_reset":
            continue

        if ev.get("suppressed"):
            continue

        is_error_ev = hook_ev in {"PostToolUse", "PostToolUseFailure"} or ev_type == "error_recall"
        has_confirmed_failure = bool(ev.get("confirmed_failure", False))
        is_confirmed_error_ev = is_error_ev and has_confirmed_failure
        is_command_warning = hook_ev == "PreToolUse" and bool(ident)

        raw_err_keys = ev.get("error_matched_keys")
        error_matched = (
            {k.strip().lower() for k in raw_err_keys if isinstance(k, str) and k.strip()}
            if isinstance(raw_err_keys, list)
            else set()
        )

        raw_hits = ev.get("injected_hits") or ev.get("hits") or []
        if not raw_hits and ev.get("injected_ids"):
            raw_hits = [{"entry_id": str(eid)} for eid in ev.get("injected_ids") if isinstance(eid, str) and eid]

        seen_at_idx: set[str] = set()
        for hit in raw_hits:
            if not isinstance(hit, dict):
                continue
            ckey = _hit_canonical_key(hit, repo_root)
            if not ckey:
                continue
            seen_at_idx.add(ckey)
            key_hits.setdefault(ckey, []).append({**hit, "_hook_event": hook_ev, "canonical_key": ckey})
            if is_command_warning:
                proactive_cmd.setdefault(ckey, []).append((idx, ident))
            if is_confirmed_error_ev:
                error_cmd.setdefault(ckey, []).append((idx, ident))
                if ckey.lower() in error_matched:
                    blame_cmd.setdefault(ckey, []).append((idx, ident))

        if is_command_warning:
            # Already shown earlier this session and re-matched right before this exact command.
            for dk in ev.get("deduped_keys") or []:
                if isinstance(dk, str) and dk.strip() and ":" in dk:
                    proactive_cmd.setdefault(dk.strip(), []).append((idx, ident))

        if is_confirmed_error_ev:
            dedup_list = ev.get("deduped_keys") or ev.get("deduped_ids") or []
            for dk in dedup_list:
                if not isinstance(dk, str):
                    continue
                dk = dk.strip()
                if not dk:
                    continue
                if ":" not in dk:
                    tier = "global" if dk.startswith("G-") else "local"
                    dk = memory_index.make_canonical_key(tier, repo_root.name, dk)
                if dk in seen_at_idx:
                    continue
                seen_at_idx.add(dk)
                if dk not in key_hits:
                    key_hits.setdefault(dk, []).append(
                        {"entry_id": dk, "canonical_key": dk, "_hook_event": hook_ev}
                    )
                error_cmd.setdefault(dk, []).append((idx, ident))
                if dk.lower() in error_matched:
                    blame_cmd.setdefault(dk, []).append((idx, ident))

    def _passed_after(identity: str, after_idx: int) -> bool:
        return any(p > after_idx for p in pass_idx.get(identity, []))

    for ckey, errs in blame_cmd.items():
        by_ident: dict[str, list[int]] = {}
        for ei, ident in errs:
            if ident:
                by_ident.setdefault(ident, []).append(ei)
        # Same command failed again after the lesson was shown, and never passed later.
        # Only failures since that command's last verified fix count, so "fail, fixed
        # (pass after a change), fails once more" is not blame; a lucky retry with no
        # change does not wipe earlier repeat failures.
        for ident, idxs in by_ident.items():
            if _passed_after(ident, idxs[-1]):
                continue
            last_pass = max((p for p in verified_pass_idx.get(ident, []) if p < idxs[-1]), default=-1)
            if len([i for i in idxs if i > last_pass]) >= 2:
                post_injection_repeat_errors.add(ckey)
                break
        # Warned right before running exactly this command, which then failed (and stayed failing).
        if ckey not in post_injection_repeat_errors and ckey not in verified_resolved_keys:
            for wi, wident in proactive_cmd.get(ckey, []):
                hit_fail = [ei for ei in by_ident.get(wident, []) if ei > wi]
                if hit_fail and not _passed_after(wident, hit_fail[-1]):
                    warned_then_crashed.add(ckey)
                    break

    by_ckey, by_sid = _load_living_entry_maps(repo_root)

    evaluated: list[dict[str, Any]] = []
    counts = {k: 0 for k in OUTCOMES}

    for ckey, hits in sorted(key_hits.items()):
        first_hit = hits[0]
        parts = ckey.split(":", 2)
        tier = str(first_hit.get("tier") or (parts[0] if len(parts) >= 1 else "local"))
        store = str(first_hit.get("store") or (parts[1] if len(parts) >= 2 else repo_root.name))
        stable_id = str(first_hit.get("stable_id") or (parts[2] if len(parts) == 3 else ckey))
        display_id = str(first_hit.get("entry_id") or stable_id)
        title = str(first_hit.get("title") or "")
        source_file = str(first_hit.get("source_file") or ("global" if tier == "global" else "learnings"))
        mitigation_type = str(first_hit.get("mitigation_type") or "unknown")
        status = "active"

        if tier == "local":
            live = _live_entry(ckey, by_ckey, by_sid)
            if live:
                display_id = str(live.get("entry_id") or display_id)
                stable_id = str(live.get("stable_id") or stable_id)
                title = str(live.get("title") or title)
                source_file = str(live.get("source_file") or source_file)
                mitigation_type = str(live.get("mitigation_type") or mitigation_type)
                status = str(live.get("status") or status)

        had_error_injection = ckey in error_cmd
        evidence: list[str] = []
        if ckey in post_injection_repeat_errors:
            outcome = "post_injection_error"
            evidence.append("same_command_failed_again_after_injection")
        elif ckey in warned_then_crashed:
            outcome = "post_injection_error"
            evidence.append("warned_before_this_command_then_it_failed")
        elif ckey in verified_resolved_keys:
            outcome = "verified_crash_resolved"
            evidence.append("exact_rerun_passed_after_change")
        elif had_error_injection:
            outcome = "injected_reactive_unresolved"
            evidence.append("reactive_injection_without_verified_rerun")
        else:
            outcome = "injected_proactive"
            evidence.append("proactive_injection_without_error")

        counts[outcome] += 1
        evaluated.append(
            {
                "canonical_key": ckey,
                "tier": tier,
                "store": store,
                "stable_id": stable_id,
                "entry_id": display_id,
                "source_file": source_file,
                "title": title,
                "mitigation_type": mitigation_type,
                "status": status,
                "outcome": outcome,
                "evidence": evidence,
            }
        )

    ledger_updated = False
    ledger_error = ""
    escalations_changed: list[dict[str, Any]] = []

    if update_ledger and evaluated:
        ledger_updated, ledger_error, escalations_changed = _apply_to_ledger(
            repo_root,
            valid_sid,
            evaluated,
        )
        global_items = [it for it in evaluated if it["tier"] == "global"]
        global_consent = (
            bool(allow_global_ledger)
            if allow_global_ledger is not None
            else (os.environ.get("MYCELIUM_GLOBAL_RECALL", "0").strip() == "1")
        )
        if global_items and global_consent:
            _apply_to_global_ledger(repo_root, valid_sid, global_items)

    return {
        "ok": True,
        "session_id": valid_sid,
        "evaluated": evaluated,
        "counts": counts,
        "ledger_updated": ledger_updated,
        "ledger_error": ledger_error,
        "escalations": escalations_changed,
    }


def _archive_incompatible_ledger(path: Path, coord_root: Path) -> None:
    """Keep a one-time copy of a pre-schema-3 ledger instead of silently discarding it."""
    if not path.is_file() or _safe_is_symlink(path):
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict) or str(raw.get("schema_version") or "") in COMPATIBLE_LEDGER_SCHEMAS:
        return
    archive = path.with_name(path.stem + ".pre-v3.json")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        if _safe_is_symlink(archive):
            return
        if archive.exists():
            # A later rewrite by an older build: keep it too, never overwrite the first copy.
            if archive.read_text(encoding="utf-8", errors="replace") != text:
                _keep_rewritten_copy(path, text, coord_root)
            return
        atomic_write_text(archive, text, root=coord_root)
    except (OSError, LockError, ValueError):
        return


def _h12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _lifetime_errors(rec: dict[str, Any], outcomes: dict[str, Any]) -> int:
    """Failures since release plus failures released from the pause."""
    return int(outcomes.get("post_injection_error", 0) or 0) + int(rec.get("released_post_injection_error", 0) or 0)


def _write_ledger_text(path: Path, text: str, coord_root: Path) -> None:
    """Write the ledger, then its schema-3 mirror (a mirror failure never fails the write)."""
    atomic_write_text(path, text, root=coord_root)
    mirror = _mirror_path(path)
    if _safe_is_symlink(mirror):
        return
    try:
        atomic_write_text(mirror, text, root=coord_root)
    except (OSError, LockError, ValueError):
        pass


def _keep_rewritten_copy(path: Path, text: str, coord_root: Path) -> Path:
    """Keep a non-v3 ledger under a content-addressed name; never overwrite a copy."""
    keep = path.with_name(f"{path.stem}.downgraded-{_h12(text)}.json")
    if not keep.exists() and not _safe_is_symlink(keep):
        atomic_write_text(keep, text, root=coord_root)
    return keep


def _recover_downgraded_ledger(path: Path, coord_root: Path) -> None:
    """Undo an older build's relabel of a schema-3 ledger (caller holds the ledger lock).

    Signature: the live ledger exists with a non-v3 schema while the mirror is v3.
    The rewritten file is kept under a content-addressed name and the mirror's
    history is restored. A missing live ledger is never resurrected. Raises OSError
    when the rewritten file cannot be kept, so the caller does not overwrite it.
    """
    mirror = _mirror_path(path)
    if not path.is_file() or _safe_is_symlink(path) or not mirror.is_file() or _safe_is_symlink(mirror):
        return
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        raw = json.loads(text)
        mtext = mirror.read_text(encoding="utf-8", errors="replace")
        mraw = json.loads(mtext)
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict) or str(raw.get("schema_version") or "") in COMPATIBLE_LEDGER_SCHEMAS:
        return
    if not isinstance(mraw, dict) or str(mraw.get("schema_version") or "") not in COMPATIBLE_LEDGER_SCHEMAS:
        return
    try:
        keep = _keep_rewritten_copy(path, text, coord_root)
        atomic_write_text(path, mtext, root=coord_root)
    except (LockError, ValueError) as exc:
        raise OSError(str(exc)) from exc
    print(
        f"mycelium: {path.name} was rewritten by an older build (schema "
        f"{raw.get('schema_version')!s}); restored schema-3 history from {mirror.name}, "
        f"kept the rewritten file as {keep.name}",
        file=sys.stderr,
    )


def project_identity(repo_root: Path) -> dict[str, Any]:
    """Hashed identity of a project: a primary token plus aliases that link checkouts.

    Aliases are the case-folded path (macOS), the repository's shared git directory
    plus the project's folder inside it (worktrees, including orphan branches), and
    the first-parent root commit plus that folder (clones). Two records whose aliases
    overlap are one project, so a project counts once before and after its first
    commit, in every worktree and clone; separate sub-projects (different folders)
    stay distinct.

    Only the first-parent root is used: merging an unrelated history (a vendored
    library, ``subtree add`` without ``--squash``) adds a root on a second parent, so
    the project's own root stays stable across the merge, while the library's own
    checkout, and other projects that merged the same history, stay distinct. Known
    limit: a merge made with the project's history as the second parent changes the
    alias (the gitdir and path aliases still link checkouts of the same clone).
    """
    import subprocess

    root = repo_root.resolve()
    fold = (lambda t: t.lower()) if sys.platform == "darwin" else (lambda t: t)
    path_id = fold(str(root))
    aliases = ["path:" + _h12(path_id)]

    def _git(*args: str) -> str:
        try:
            r = subprocess.run(
                ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=3, check=False
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            return ""
        return r.stdout.strip() if r.returncode == 0 else ""

    common = _git("rev-parse", "--git-common-dir")
    if common:
        prefix = fold(_git("rev-parse", "--show-prefix").rstrip("/"))
        common_path = Path(common) if Path(common).is_absolute() else root / common
        try:
            common_id = fold(str(common_path.resolve()))
        except OSError:
            common_id = fold(str(common_path))
        aliases.append("gitdir:" + _h12(f"{common_id}\0{prefix}"))
        # The first-parent root: a merged-in unrelated history adds roots only on later
        # parents, so clones before and after the merge still overlap, and projects
        # that merged the same history (or that history's own checkout) do not.
        first_parent_roots = _git("rev-list", "--max-parents=0", "--first-parent", "HEAD").split()
        if len(first_parent_roots) == 1:
            aliases.append("root:" + _h12(f"{first_parent_roots[0]}\0{prefix}"))
    return {"token": "proj:" + _h12(path_id), "aliases": aliases}


def project_identity_token(repo_root: Path) -> str:
    return str(project_identity(repo_root)["token"])


def _project_components(
    per_proj: dict[str, Any], aliases: dict[str, list[str]], outcome: str
) -> list[str]:
    """One representative token per real project with a positive count for `outcome`."""
    tokens = sorted(t for t in per_proj if isinstance(per_proj.get(t), dict))
    parent = {t: t for t in tokens}

    def find(t: str) -> str:
        while parent[t] != t:
            parent[t] = parent[parent[t]]
            t = parent[t]
        return t

    owner: dict[str, str] = {}
    for t in tokens:
        for al in aliases.get(t) or ["legacy:" + t]:
            if al in owner:
                ra, rb = find(owner[al]), find(t)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
            else:
                owner[al] = t
    hit = {find(t) for t in tokens if int(per_proj[t].get(outcome, 0) or 0) > 0}
    return sorted(hit)


def compute_global_escalation(
    outcomes: dict[str, int],
    projects_helped: list[str],
    projects_errored: list[str],
    lifetime_post_injection_error: int | None = None,
) -> tuple[str, bool]:
    """Global entries need evidence from at least two distinct projects either way.

    The pause uses failures since the last release (``outcomes``, ``projects_errored``);
    verified-helpful needs no failure at all, released ones included.
    """
    post_err = int(outcomes.get("post_injection_error", 0) or 0)
    life_err = max(post_err, int(lifetime_post_injection_error or 0))
    crash_res = int(outcomes.get("verified_crash_resolved", 0) or 0)
    quarantined = len(set(projects_errored)) >= 2 and (post_err - crash_res) >= 2
    if quarantined:
        return "quarantined", True
    if len(set(projects_helped)) >= 2 and life_err == 0:
        return "verified_helpful", False
    return "none", False


def _withdraw_outcome(
    rec: dict[str, Any], outcomes_dict: dict[str, int], prev_outcome: str, session_key: str
) -> bool:
    """Take back one session's earlier outcome when it is re-evaluated.

    A failure that a release moved out of the pause is withdrawn from the released
    count (and leaves the lifetime count), never from the live count, which by then
    holds other sessions' failures. Returns True when a live count was decremented.
    """
    released = _str_list(rec.get("released_sessions"))
    if prev_outcome == "post_injection_error" and session_key in released:
        released.remove(session_key)
        rec["released_sessions"] = released
        if _count(rec.get("released_post_injection_error")) > 0:
            rec["released_post_injection_error"] = _count(rec.get("released_post_injection_error")) - 1
        return False
    if prev_outcome in outcomes_dict and outcomes_dict[prev_outcome] > 0:
        outcomes_dict[prev_outcome] -= 1
        return True
    if prev_outcome == "post_injection_error" and _count(rec.get("released_post_injection_error")) > 0:
        # A released failure re-evaluated away leaves the lifetime count.
        rec["released_post_injection_error"] = _count(rec.get("released_post_injection_error")) - 1
    return False


def _apply_to_ledger(
    repo_root: Path,
    session_id: str,
    evaluated: list[dict[str, Any]],
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Idempotently update ``.mycelium/recall-ledger.json`` keyed by canonical_key."""
    mycelium_dir = repo_root / ".mycelium"
    ledger_path = _ledger_path(repo_root)

    if _safe_is_symlink(mycelium_dir) or _safe_is_symlink(ledger_path):
        return False, "symlink_refused", []

    try:
        mycelium_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"mkdir_failed:{exc}", []

    coord_root = coordination_root_for(ledger_path)
    escalations_report: list[dict[str, Any]] = []

    try:
        with durable_path_lock(ledger_path, root=coord_root, timeout=HOOK_LEDGER_LOCK_TIMEOUT):
            _recover_downgraded_ledger(ledger_path, coord_root)
            _archive_incompatible_ledger(ledger_path, coord_root)
            ledger = load_ledger(repo_root)
            session_outcomes: dict[str, dict[str, str]] = ledger.setdefault("session_outcomes", {})
            folded: set[str] = set(ledger.get("folded_sessions") or [])
            if session_id not in session_outcomes and _folded_token(session_id) in folded:
                # Already counted, then trimmed from the per-session map: re-evaluating
                # it (``--all-sessions`` or a resumed old session) must not count it twice.
                return True, "", []
            prev_session_map = dict(session_outcomes.get(session_id) or {})
            entries: dict[str, dict[str, Any]] = ledger.setdefault("entries", {})
            now = _utc_now_iso()

            changed = False
            new_session_map = dict(prev_session_map)

            for item in evaluated:
                ckey = item["canonical_key"]
                outcome = item["outcome"]
                prev_outcome = prev_session_map.get(ckey)

                rec = entries.get(ckey)
                if not isinstance(rec, dict):
                    rec = {
                        "canonical_key": ckey,
                        "tier": item["tier"],
                        "store": item["store"],
                        "stable_id": item["stable_id"],
                        "entry_id": item["entry_id"],
                        "source_file": item["source_file"],
                        "title": item["title"],
                        "mitigation_type": item["mitigation_type"],
                        "status": item["status"],
                        "times_injected": 0,
                        "outcomes": {k: 0 for k in OUTCOMES},
                        "post_injection_error": 0,
                        "verified_crash_resolved": 0,
                        "quarantined": False,
                        "escalation": "none",
                        "last_session_id": session_id,
                        "last_outcome": outcome,
                        "last_updated": now,
                    }
                    entries[ckey] = rec

                rec["canonical_key"] = ckey
                rec["tier"] = item["tier"]
                rec["store"] = item["store"]
                rec["stable_id"] = item["stable_id"]
                rec["entry_id"] = item["entry_id"]
                rec["source_file"] = item["source_file"] or rec.get("source_file", "learnings")
                if item["title"]:
                    rec["title"] = item["title"]
                rec["mitigation_type"] = item["mitigation_type"] or rec.get("mitigation_type", "unknown")
                rec["status"] = item["status"] or rec.get("status", "active")

                outcomes_dict = rec.setdefault("outcomes", {k: 0 for k in OUTCOMES})
                for k in OUTCOMES:
                    outcomes_dict.setdefault(k, 0)

                if prev_outcome != outcome:
                    changed = True
                    if prev_outcome is None:
                        rec["times_injected"] = int(rec.get("times_injected", 0)) + 1
                    else:
                        _withdraw_outcome(rec, outcomes_dict, prev_outcome, session_id)
                    outcomes_dict[outcome] = int(outcomes_dict.get(outcome, 0)) + 1
                    new_session_map[ckey] = outcome

                esc, quarantined = compute_escalation_and_quarantine(
                    outcomes_dict,
                    tier=str(rec.get("tier") or "local"),
                    mitigation_type=str(rec.get("mitigation_type") or "unknown"),
                    source_file=str(rec.get("source_file") or "learnings"),
                    lifetime_post_injection_error=_lifetime_errors(rec, outcomes_dict),
                )
                prev_esc = str(rec.get("escalation") or "none")
                prev_quarantined = bool(rec.get("quarantined", False))
                # Lifetime count (released failures included): the helpfulness and
                # promotion gates read this field; the pause reads ``outcomes``.
                rec["post_injection_error"] = _lifetime_errors(rec, outcomes_dict)
                rec["verified_crash_resolved"] = int(outcomes_dict.get("verified_crash_resolved", 0))
                rec["quarantined"] = quarantined
                rec["escalation"] = esc
                rec["last_session_id"] = session_id
                rec["last_outcome"] = outcome
                rec["last_updated"] = now

                if esc != "none" and (esc != prev_esc or (quarantined and not prev_quarantined)):
                    escalations_report.append(
                        {
                            "canonical_key": ckey,
                            "entry_id": rec["entry_id"],
                            "tier": rec["tier"],
                            "escalation": esc,
                            "previous_escalation": prev_esc,
                            "quarantined": quarantined,
                            "outcomes": dict(outcomes_dict),
                        }
                    )

            if session_id not in ledger["sessions_seen"]:
                ledger["sessions_seen"].append(session_id)
                changed = True

            session_outcomes[session_id] = new_session_map

            if len(ledger["sessions_seen"]) > 1000:
                drop_ids = ledger["sessions_seen"][:-1000]
                ledger["sessions_seen"] = ledger["sessions_seen"][-1000:]
                for dsid in drop_ids:
                    session_outcomes.pop(dsid, None)
                    folded.add(_folded_token(dsid))
                ledger["folded_sessions"] = sorted(folded)

            if changed or not ledger_path.exists():
                ledger["updated_at"] = now
                ledger["schema_version"] = LEDGER_SCHEMA_VERSION
                _write_ledger_text(ledger_path, json.dumps(ledger, indent=2, sort_keys=True) + "\n", coord_root)
            return True, "", escalations_report
    except (OSError, LockError, ValueError, TypeError) as exc:
        return False, f"ledger_write_failed:{exc}", []


def _apply_to_global_ledger(
    repo_root: Path,
    session_id: str,
    global_items: list[dict[str, Any]],
) -> bool:
    """Idempotently record global attribution by canonical_key (never auto-revalidates)."""
    try:
        import federated_recall as fr
    except ImportError:
        return False

    resolved_gdir = fr.resolve_global_knowledge_dir()
    if resolved_gdir is None:
        return False
    g_ledger_path = fr.global_ledger_path(resolved_gdir)
    if _safe_is_symlink(g_ledger_path.parent) or _safe_is_symlink(g_ledger_path):
        return False

    project_ident = project_identity(repo_root)
    project_token = str(project_ident["token"])
    session_key = "sess:" + hashlib.sha256(f"{repo_root.resolve()}\0{session_id}".encode("utf-8")).hexdigest()[:12]
    coord_root = g_ledger_path.parent
    try:
        coord_root.mkdir(parents=True, exist_ok=True)
        with durable_path_lock(g_ledger_path, root=coord_root, timeout=HOOK_LEDGER_LOCK_TIMEOUT):
            _recover_downgraded_ledger(g_ledger_path, coord_root)
            _archive_incompatible_ledger(g_ledger_path, coord_root)
            if g_ledger_path.is_file() and not _safe_is_symlink(g_ledger_path):
                try:
                    raw = json.loads(g_ledger_path.read_text(encoding="utf-8", errors="replace"))
                    ledger = raw if isinstance(raw, dict) else _empty_ledger()
                except (OSError, ValueError):
                    ledger = _empty_ledger()
                if str(ledger.get("schema_version") or "") not in COMPATIBLE_LEDGER_SCHEMAS:
                    ledger = _empty_ledger()
            else:
                ledger = _empty_ledger()
            ledger = _normalize_ledger(ledger)

            sess_outcomes: dict[str, dict[str, str]] = ledger.setdefault("session_outcomes", {})
            g_folded: set[str] = set(ledger.get("folded_sessions") or [])
            if session_key not in sess_outcomes and _folded_token(session_key) in g_folded:
                # Counted, then trimmed from the per-session map: never count it twice.
                return True
            prev_map = dict(sess_outcomes.get(session_key) or {})
            entries: dict[str, dict[str, Any]] = ledger.setdefault("entries", {})
            sessions_seen: list[str] = ledger.setdefault("sessions_seen", [])
            now_iso = _utc_now_iso()
            changed = False
            new_map = dict(prev_map)

            for item in global_items:
                ckey = item["canonical_key"]
                outcome = item["outcome"]
                prev_outcome = prev_map.get(ckey)
                rec = entries.get(ckey)
                if not isinstance(rec, dict):
                    rec = {
                        "canonical_key": ckey,
                        "tier": "global",
                        "store": item["store"],
                        "stable_id": item["stable_id"],
                        "entry_id": item["entry_id"],
                        "title": item["title"],
                        "outcomes": {k: 0 for k in OUTCOMES},
                        "times_injected": 0,
                        "verified_crash_resolved": 0,
                        "post_injection_error": 0,
                        "quarantined": False,
                        "escalation": "none",
                        "projects_helped": [],
                        "projects_errored": [],
                        "last_updated": now_iso,
                    }
                    entries[ckey] = rec

                outcomes_dict = rec.setdefault("outcomes", {k: 0 for k in OUTCOMES})
                for k in OUTCOMES:
                    outcomes_dict.setdefault(k, 0)

                per_proj = rec.setdefault("project_outcomes", {})
                if not per_proj and (rec.get("projects_helped") or rec.get("projects_errored")):
                    # Record from before per-project counts: keep its project lists.
                    for t in rec.get("projects_helped") or []:
                        per_proj.setdefault(str(t), {})["verified_crash_resolved"] = 1
                    for t in rec.get("projects_errored") or []:
                        per_proj.setdefault(str(t), {})["post_injection_error"] = 1
                alias_map = rec.setdefault("project_aliases", {})
                merged_aliases = sorted(set(alias_map.get(project_token) or []) | set(project_ident["aliases"]))
                if alias_map.get(project_token) != merged_aliases:
                    alias_map[project_token] = merged_aliases
                    changed = True
                for t in per_proj:
                    alias_map.setdefault(t, ["legacy:" + t])
                mine = per_proj.setdefault(project_token, {})
                if prev_outcome != outcome:
                    changed = True
                    if prev_outcome is None:
                        rec["times_injected"] = int(rec.get("times_injected", 0)) + 1
                    else:
                        live = _withdraw_outcome(rec, outcomes_dict, prev_outcome, session_key)
                        # A released failure was already zeroed in the per-project counts.
                        if (live or prev_outcome != "post_injection_error") and int(mine.get(prev_outcome, 0) or 0) > 0:
                            mine[prev_outcome] = int(mine[prev_outcome]) - 1
                    outcomes_dict[outcome] = int(outcomes_dict.get(outcome, 0)) + 1
                    mine[outcome] = int(mine.get(outcome, 0) or 0) + 1
                    new_map[ckey] = outcome

                # Project lists are derived from live per-project counts, so a credit
                # withdrawn on re-evaluation (or a released failure) also leaves the list.
                for out_name, field in (
                    ("verified_crash_resolved", "projects_helped"),
                    ("post_injection_error", "projects_errored"),
                ):
                    projs = _project_components(per_proj, alias_map, out_name)
                    if projs != list(rec.get(field) or []):
                        rec[field] = projs
                        changed = True

                esc, quarantined = compute_global_escalation(
                    outcomes_dict,
                    list(rec.get("projects_helped") or []),
                    list(rec.get("projects_errored") or []),
                    lifetime_post_injection_error=_lifetime_errors(rec, outcomes_dict),
                )
                rec["verified_crash_resolved"] = int(outcomes_dict.get("verified_crash_resolved", 0))
                rec["post_injection_error"] = _lifetime_errors(rec, outcomes_dict)
                rec["quarantined"] = quarantined
                rec["escalation"] = esc
                rec["last_updated"] = now_iso

            if session_key not in sessions_seen:
                sessions_seen.append(session_key)
                changed = True
            sess_outcomes[session_key] = new_map
            # Bounded like the local ledger: the oldest sessions leave the per-session
            # map, and a folded token keeps them from being counted again.
            if len(sessions_seen) > 1000:
                drop_ids = sessions_seen[:-1000]
                ledger["sessions_seen"] = sessions_seen[-1000:]
                for dsid in drop_ids:
                    sess_outcomes.pop(dsid, None)
                    g_folded.add(_folded_token(dsid))
                ledger["folded_sessions"] = sorted(g_folded)
                changed = True
            if changed or not g_ledger_path.exists():
                ledger["schema_version"] = LEDGER_SCHEMA_VERSION
                ledger["updated_at"] = now_iso
                _write_ledger_text(g_ledger_path, json.dumps(ledger, indent=2, sort_keys=True) + "\n", coord_root)
            return True
    except (OSError, LockError, ValueError, TypeError):
        return False


def _collect_recurrence_summary(repo_root: Path) -> dict[str, Any]:
    living_dir = repo_root / ".living"
    learnings_path = living_dir / "learnings.md"
    if not learnings_path.is_file() or _safe_is_symlink(learnings_path):
        return {"available": False, "strong_clusters": [], "review_clusters": []}
    try:
        import detect_recurrence as dr

        records = dr.collect_learning_records(learnings_path)
        if not records:
            return {"available": True, "total_learnings": 0, "strong_clusters": [], "review_clusters": []}
        records = dr._build_tfidf(records)
        clusters = dr._union_find_cluster(records, 0.45, 0.4)
        clusters.sort(key=lambda c: -len(c[0]))
        strong: list[dict[str, Any]] = []
        review: list[dict[str, Any]] = []
        for cluster, avg_coh in clusters:
            sims = [s for _, s, _, _ in cluster if s < 1.0]
            max_sim = round(max(sims), 4) if sims else 0.0
            items = [
                {
                    "id": r["id"],
                    "date": r.get("date") or "",
                    "title": r.get("title") or "",
                    "mitigation_type": r.get("mitigation_type") or "unknown",
                }
                for r, *_ in cluster
            ]
            payload = {
                "size": len(items),
                "max_similarity": max_sim,
                "avg_cohesion": round(avg_coh, 4),
                "entries": items,
                "suggested_action": dr._suggest_action(cluster),
            }
            (strong if max_sim >= 0.65 else review).append(payload)
        return {
            "available": True,
            "total_learnings": len(records),
            "strong_clusters": strong,
            "review_clusters": review,
        }
    except Exception as exc:
        return {"available": False, "error": str(exc), "strong_clusters": [], "review_clusters": []}


def build_report(
    repo_root: Path,
    *,
    include_recurrence: bool = False,
    include_promotion: bool | None = None,
    refresh_living: bool = True,
) -> dict[str, Any]:
    """Build consolidated objective attribution, quarantine, and hardening report."""
    repo_root = repo_root.resolve()
    ledger = load_ledger(repo_root)
    entries = list(ledger["entries"].values())
    if refresh_living and entries:
        by_ckey, by_sid = _load_living_entry_maps(repo_root)
    else:
        by_ckey, by_sid = {}, {}

    by_escalation: dict[str, list[dict[str, Any]]] = {
        "needs_structural_hardening": [],
        "quarantined": [],
        "verified_helpful": [],
        "none": [],
    }
    superseded_count = 0
    for orig_rec in entries:
        rec = dict(orig_rec)
        ckey = str(rec.get("canonical_key") or "")
        eid = str(rec.get("entry_id") or "")
        tier = str(rec.get("tier") or "local")
        live = _live_entry(ckey, by_ckey, by_sid) if tier == "local" else None
        if tier == "local" and refresh_living and live is None:
            # Not in this checkout under that identity: keep the ledger's own title and
            # mitigation, with no L-N, rather than borrow whatever holds that position now.
            rec["entry_id"] = ""
        if live is not None:
            rec["entry_id"] = str(live.get("entry_id") or "")
            rec["mitigation_type"] = str(live.get("mitigation_type") or rec.get("mitigation_type", "unknown"))
            rec["status"] = str(live.get("status") or rec.get("status", "active"))
            rec["source_file"] = str(live.get("source_file") or rec.get("source_file", "learnings"))
            if live.get("title"):
                rec["title"] = str(live["title"])
        if str(rec.get("status") or "active").strip().lower() != "active":
            superseded_count += 1
            continue

        outcomes_dict = rec.get("outcomes") if isinstance(rec.get("outcomes"), dict) else {}
        lifetime = _lifetime_errors(rec, outcomes_dict)
        esc, quarantined = compute_escalation_and_quarantine(
            outcomes_dict,
            tier=tier,
            mitigation_type=str(rec.get("mitigation_type") or "unknown"),
            source_file=str(rec.get("source_file") or "learnings"),
            lifetime_post_injection_error=lifetime,
        )
        rec["post_injection_error"] = lifetime
        rec["escalation"] = esc
        rec["quarantined"] = quarantined
        by_escalation.setdefault(esc, []).append(rec)

    for bucket in by_escalation.values():
        bucket.sort(
            key=lambda r: (
                -int(r.get("post_injection_error", 0)),
                -int(r.get("verified_crash_resolved", 0)),
                -int(r.get("times_injected", 0)),
                str(r.get("canonical_key") or r.get("entry_id") or ""),
            )
        )

    candidate_global_promotion: list[dict[str, Any]] = []
    if include_promotion is None:
        do_promotion = (
            os.environ.get("MYCELIUM_FEDERATED_RECALL", "0").strip() == "1"
            or os.environ.get("MYCELIUM_GLOBAL_RECALL", "0").strip() == "1"
        )
    else:
        do_promotion = bool(include_promotion)
    if do_promotion:
        try:
            import federated_recall as fr

            scan = fr.scan_promotion_candidates(repo_root)
            candidate_global_promotion = list(scan.get("candidate_global_promotion") or [])
        except Exception:
            candidate_global_promotion = []

    report: dict[str, Any] = {
        "ok": True,
        "repo_root": str(repo_root),
        "generated_at": _utc_now_iso(),
        "sessions_evaluated": len(ledger["sessions_seen"]),
        "total_tracked_entries": len(entries),
        "superseded_excluded": superseded_count,
        "needs_structural_hardening": by_escalation["needs_structural_hardening"],
        "quarantined": by_escalation["quarantined"],
        "verified_helpful": by_escalation["verified_helpful"],
        "candidate_global_promotion": candidate_global_promotion,
        "unclassified_count": len(by_escalation["none"]),
    }
    if include_recurrence:
        report["recurrence"] = _collect_recurrence_summary(repo_root)
    return report


def format_report_text(report: dict[str, Any]) -> str:
    lines = [
        "# Mycelium Grounded Recall Attribution & Hardening Report",
        f"Repo: {report['repo_root']}",
        f"Sessions evaluated: {report['sessions_evaluated']} | Tracked entries: {report['total_tracked_entries']}",
        "",
    ]
    sections = (
        ("needs_structural_hardening", "Needs Structural Hardening (post_injection_error >= 2)"),
        ("quarantined", "Auto-Quarantined (suppressed from proactive push)"),
        ("verified_helpful", "Verified Helpful (exact crash recovery >= 2, 0 errors)"),
        ("candidate_global_promotion", "Candidate Global Promotions (portable + objective evidence)"),
    )
    for key, heading in sections:
        rows = report.get(key) or []
        lines.append(f"## {heading} ({len(rows)})")
        if not rows:
            lines.append("- None")
        else:
            for r in rows[:20]:
                lines.append(
                    f"- {r.get('canonical_key') or r.get('entry_id')} ({r.get('entry_id', '')}): "
                    f"injected={r.get('times_injected', 0)}, "
                    f"verified_resolved={r.get('verified_crash_resolved', 0)}, "
                    f"post_err={r.get('post_injection_error', 0)} — {r.get('title', '')}"
                )
        lines.append("")
    return "\n".join(lines)


def format_escalation_summary_line(report: dict[str, Any]) -> str:
    parts: list[str] = []
    specs = (
        ("needs_structural_hardening", "needs_structural_hardening", "run /harden"),
        ("quarantined", "quarantined", "suppressed automatically"),
        ("candidate_global_promotion", "candidate_global_promotion", "run federated_recall.py promote"),
    )
    for key, label, action in specs:
        rows = report.get(key) or []
        if not rows:
            continue
        ids = ", ".join(
            str(r.get("entry_id") or r.get("canonical_key") or "")
            for r in rows[:4]
            if r.get("entry_id") or r.get("canonical_key")
        )
        more = ", ..." if len(rows) > 4 else ""
        parts.append(f"{len(rows)} {label} [{ids}{more}] ({action})")
    if not parts:
        return ""
    return "MYCELIUM RECALL ESCALATIONS: " + "; ".join(parts) + "."


def release_entry(repo_root: Path, key: str, *, use_global: bool = False) -> dict[str, Any]:
    """Release: lift an entry's pause so it can be pushed again.

    ``key`` is a canonical key (``tier:store:stable_id``) or a display id. A display
    id that matches more than one ledger entry is refused; pass the canonical key.
    Released failures stop counting toward the pause (``outcomes`` and the
    per-project counts restart at zero) but stay in the lifetime
    ``post_injection_error`` (and ``released_post_injection_error``), so the
    verified-helpful and promotion gates still see them.
    """
    repo_root = repo_root.resolve()
    if use_global:
        try:
            import federated_recall as fr
        except ImportError:
            return {"ok": False, "reason": "federated_recall_unavailable"}
        gdir = fr.resolve_global_knowledge_dir()
        if gdir is None:
            return {"ok": False, "reason": "global_dir_unavailable"}
        path = fr.global_ledger_path(gdir)
        coord_root = path.parent
    else:
        path = _ledger_path(repo_root)
        coord_root = coordination_root_for(path)
    if _safe_is_symlink(path) or _safe_is_symlink(path.parent) or not path.is_file():
        return {"ok": False, "reason": "no_ledger"}
    want = key.strip()
    q_tier = q_store = q_eid = ""
    mq = re.match(r"^([a-z]+):([^/:]+)/(.+)$", want)
    if mq:
        q_tier, q_store, q_eid = mq.group(1), mq.group(2), mq.group(3)
    try:
        with durable_path_lock(path, root=coord_root, timeout=5.0):
            _recover_downgraded_ledger(path, coord_root)
            raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(raw, dict) or str(raw.get("schema_version") or "") not in COMPATIBLE_LEDGER_SCHEMAS:
                return {"ok": False, "reason": "incompatible_ledger"}
            entries = raw.get("entries") if isinstance(raw.get("entries"), dict) else {}
            def _hit(ck: str, rec: dict[str, Any]) -> bool:
                if ck == want or str(rec.get("entry_id") or "") == want:
                    return True
                if q_eid:
                    parts = ck.split(":", 2)
                    return (
                        len(parts) == 3
                        and parts[0] == q_tier
                        and parts[1] == q_store
                        and str(rec.get("entry_id") or "") == q_eid
                    )
                return False

            matches = [ck for ck, rec in entries.items() if isinstance(rec, dict) and _hit(ck, rec)]
            if not matches:
                return {"ok": False, "reason": "not_found", "key": want}
            if len(matches) > 1:
                return {"ok": False, "reason": "ambiguous_display_id", "candidates": sorted(matches)}
            ck = matches[0]
            rec = _normalize_ledger_entry(entries[ck])
            entries[ck] = rec
            outcomes = rec["outcomes"]
            released = int(outcomes.get("post_injection_error", 0) or 0)
            outcomes["post_injection_error"] = 0
            rec["released_post_injection_error"] = int(rec.get("released_post_injection_error", 0) or 0) + released
            # The sessions whose failures this release moved out of the pause: when one
            # is re-evaluated, its failure is withdrawn from the released count.
            sess_map = raw.get("session_outcomes") if isinstance(raw.get("session_outcomes"), dict) else {}
            released_sessions = _str_list(rec.get("released_sessions"))
            for sid_k, m in sess_map.items():
                if (isinstance(sid_k, str) and isinstance(m, dict) and m.get(ck) == "post_injection_error"
                        and sid_k not in released_sessions):
                    released_sessions.append(sid_k)
            rec["released_sessions"] = released_sessions[-_RELEASED_SESSIONS_MAX:]
            lifetime = _lifetime_errors(rec, outcomes)
            rec["post_injection_error"] = lifetime
            if "projects_errored" in rec:
                rec["projects_errored"] = []
            for counts in (rec.get("project_outcomes") or {}).values():
                if isinstance(counts, dict) and "post_injection_error" in counts:
                    counts["post_injection_error"] = 0
            if use_global:
                esc, quar = compute_global_escalation(
                    outcomes, list(rec.get("projects_helped") or []), [],
                    lifetime_post_injection_error=lifetime,
                )
            else:
                esc, quar = compute_escalation_and_quarantine(
                    outcomes,
                    tier=str(rec.get("tier") or "local"),
                    mitigation_type=str(rec.get("mitigation_type") or "unknown"),
                    source_file=str(rec.get("source_file") or "learnings"),
                    lifetime_post_injection_error=lifetime,
                )
            rec["quarantined"] = quar
            rec["escalation"] = esc
            rec["released_at"] = _utc_now_iso()
            raw["updated_at"] = rec["released_at"]
            _write_ledger_text(path, json.dumps(raw, indent=2, sort_keys=True) + "\n", coord_root)
            return {"ok": True, "canonical_key": ck, "released_failures": released, "quarantined": quar}
    except (OSError, LockError, ValueError) as exc:
        return {"ok": False, "reason": f"ledger_write_failed:{exc}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mycelium grounded active-recall attribution, quarantine, and reporting."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_eval = sub.add_parser("evaluate", help="Attribute active-recall outcomes for session(s).")
    p_eval.add_argument("--repo", type=Path, default=Path.cwd())
    p_eval.add_argument("--session-id", default=None)
    p_eval.add_argument("--all-sessions", action="store_true")
    p_eval.add_argument("--update-ledger", action="store_true")
    p_eval.add_argument("--json", action="store_true")

    p_rep = sub.add_parser("report", help="Show hardening priority & quarantine report.")
    p_rep.add_argument("--repo", type=Path, default=Path.cwd())
    p_rep.add_argument("--include-recurrence", action="store_true")
    p_rep.add_argument("--local-only", action="store_true", help="Skip external/global promotion scans.")
    p_rep.add_argument("--summary-line", action="store_true")
    p_rep.add_argument("--json", action="store_true")

    p_rel = sub.add_parser("release", help="Release a paused (quarantined) entry.")
    p_rel.add_argument("key", help="Canonical key (tier:store:stable_id) or display id")
    p_rel.add_argument("--repo", type=Path, default=Path.cwd())
    p_rel.add_argument("--global", dest="use_global", action="store_true")
    p_rel.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    repo_root = find_repo_root(args.repo) or args.repo.resolve()

    if args.cmd == "release":
        res = release_entry(repo_root, args.key, use_global=args.use_global)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(
                f"Released {res['canonical_key']} ({res['released_failures']} failure(s) no longer count "
                "toward the pause; they still count against helpfulness and promotion)"
                if res.get("ok")
                else f"Not released: {res.get('reason')} {res.get('candidates', '')}".strip()
            )
        return 0 if res.get("ok") else 1

    if args.cmd == "evaluate":
        if args.all_sessions:
            sessions_dir = repo_root / ".mycelium" / "sessions"
            results: list[dict[str, Any]] = []
            if sessions_dir.is_dir() and not _safe_is_symlink(sessions_dir):
                sdirs = [
                    p
                    for p in sessions_dir.iterdir()
                    if p.is_dir() and not _safe_is_symlink(p) and (p / "active-recall-events.jsonl").is_file()
                ]
                sdirs.sort(key=lambda p: (p / "active-recall-events.jsonl").stat().st_mtime)
                for sdir in sdirs:
                    results.append(
                        evaluate_session(repo_root, session_id=sdir.name, update_ledger=args.update_ledger)
                    )
            out = {"ok": True, "repo_root": str(repo_root), "sessions": results}
            print(json.dumps(out, indent=2) if args.json else f"Evaluated {len(results)} session(s) in {repo_root}")
            return 0

        res = evaluate_session(repo_root, session_id=args.session_id, update_ledger=args.update_ledger)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Session {res.get('session_id', '')}: {res.get('counts')}")
        return 0

    if args.cmd == "report":
        promo_opt = False if (args.local_only or args.summary_line) else None
        rep = build_report(
            repo_root,
            include_recurrence=args.include_recurrence,
            include_promotion=promo_opt,
            refresh_living=not (args.summary_line and args.local_only),
        )
        if args.json:
            print(json.dumps(rep, indent=2))
        elif args.summary_line:
            line = format_escalation_summary_line(rep)
            if line:
                print(line)
        else:
            print(format_report_text(rep))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
