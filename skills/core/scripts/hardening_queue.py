#!/usr/bin/env python3
"""Automated Hardening Queue for Mycelium (Pillar A).

Builds and incrementally caches ``<repo>/.mycelium/hardening-queue.json`` from
three objective local signals:
  1. ``recall_violated`` (priority 100) — entries flagged
     ``needs_structural_hardening`` in ``.mycelium/recall-ledger.json``.
  2. ``recurring_cluster`` (priority 70) — near-duplicate learning clusters
     from ``detect_recurrence.py`` (``max_sim >= 0.45``, ``avg_cohesion >= 0.40``)
     with 0 structural members and >= 1 ``ambient-awareness`` member.
  3. ``unshipped_candidate`` (priority 40) — active ``ambient-awareness``
     learnings with a concrete ``structural_mitigation_candidate`` that have
     not yet shipped.

Entries automatically retire when ``mitigation_type`` becomes ``structural``,
``Shipped:`` is appended to ``structural_mitigation_candidate``, or ``status``
becomes inactive (e.g. ``superseded``). Manual dismissals are preserved across
refreshes, including refreshes in which their item does not qualify (a branch
without the learning, an edit in progress, or a candidate a cluster covers); a
dismissal is dropped only when its learning is present and shipped or retired.

Python 3.9+ stdlib only. Fail-open on symlinks, corrupt state, and lock errors.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import stat
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import detect_recurrence as dr  # noqa: E402
import generate_index as gi  # noqa: E402
import hook_budget as hb  # noqa: E402
import markdown_fences as fences  # noqa: E402
import memory_index as mi  # noqa: E402
from mycelium_locks import (  # noqa: E402
    LockError,
    atomic_write_text,
    coordination_root_for,
    durable_path_lock,
    path_has_symlink_component as _path_has_symlink_component,
    safe_is_symlink as _safe_is_symlink,
)
import recall_attribution as ra  # noqa: E402

# 2: recall_violated item IDs are ``rv:<canonical key>`` (were ``rv:L-N``); a
# version-1 queue is rebuilt once, carrying its dismissals over.
SCHEMA_VERSION = "2"
QUEUE_RELPATH = Path(".mycelium") / "hardening-queue.json"
LEDGER_RELPATH = Path(".mycelium") / "recall-ledger.json"
MAX_STORED_ITEMS = 50
RECURRENCE_THRESHOLD = 0.45
COHESION_THRESHOLD = 0.4

_INACTIVE_STATUSES = frozenset(
    {
        "superseded",
        "deprecated",
        "retired",
        "archived",
        "retracted",
        "obsolete",
        "rejected",
        "contradicted",
        "invalidated",
    }
)

_CANDIDATE_START_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*\*structural_mitigation_candidate\*\*\s*:\s*(.*)$",
    re.IGNORECASE,
)
_CANDIDATE_COLON_INSIDE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*\*structural_mitigation_candidate:\*\*\s*(.*)$",
    re.IGNORECASE,
)
_NEXT_FIELD_OR_HEADING_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\*\*[^*\n]+?(?::\*\*|\*\*\s*:)|^\s*#{1,6}\s"
)
_SHIPPED_RE = re.compile(r"\bShipped\s*:", re.IGNORECASE)
_PATH_OR_IDENT_RE = re.compile(r"(?:\.py\b|\.R\b|\.sh\b|\.ts\b|\.js\b|\(\)|_|/)")
_PLACEHOLDER_RE = re.compile(
    r"^(?:none|none yet|n/a|na|tbd|todo|-|—|<[^>]+>|\[what test or invariant[^\]]*\])$",
    re.IGNORECASE,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_unsafe_symlink(repo_root: Path) -> bool:
    living_dir = repo_root / ".living"
    mycelium_dir = repo_root / ".mycelium"
    targets = (
        living_dir,
        living_dir / "learnings.md",
        mycelium_dir,
        repo_root / QUEUE_RELPATH,
    )
    return any(_safe_is_symlink(p) for p in targets)


def _file_sig(path: Path, repo_root: Path) -> dict[str, int] | None:
    if _path_has_symlink_component(path, stop_at=repo_root):
        return None
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None
    return {"mtime_ns": int(st.st_mtime_ns), "size": int(st.st_size)}


def _read_json_safe(path: Path, repo_root: Path) -> Any | None:
    if _path_has_symlink_component(path, stop_at=repo_root):
        return None
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _coord_root(repo_root: Path, queue_path: Path) -> Path:
    living_dir = repo_root / ".living"
    if living_dir.is_dir() and not _safe_is_symlink(living_dir):
        return coordination_root_for(queue_path)
    return repo_root


def _extract_candidate_text(body: str) -> str:
    """Extract single- or multi-line ``structural_mitigation_candidate`` text."""
    if "structural_mitigation_candidate" not in body.lower():
        return ""
    lines = body.splitlines()
    collecting = False
    parts: list[str] = []
    for _, line, indent in fences.visible_lines(lines):
        if not collecting:
            if indent >= 4:
                continue
            m = _CANDIDATE_START_RE.match(line) or _CANDIDATE_COLON_INSIDE_RE.match(line)
            if m:
                collecting = True
                first = m.group(1).strip()
                if first:
                    parts.append(first)
        else:
            if not line.strip():
                break
            if _NEXT_FIELD_OR_HEADING_RE.match(line):
                break
            parts.append(line.strip())
    return " ".join(parts).strip()


def _is_concrete_candidate(text: str) -> bool:
    """Return True if candidate names a concrete check rather than a placeholder/vague note."""
    cand = (text or "").strip()
    if not cand:
        return False
    if _PLACEHOLDER_RE.match(cand):
        return False
    low = cand.lower()
    if "<test /" in low or low.startswith("[what test or invariant"):
        return False
    if _SHIPPED_RE.search(cand):
        return False
    return len(cand) >= 20 or bool(_PATH_OR_IDENT_RE.search(cand))


def _date_sort_score(date_str: str) -> int:
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", (date_str or "").strip())
    if not m:
        return 0
    return int(f"{m.group(1)}{m.group(2)}{m.group(3)}")


def _extract_learnings_metadata(learnings_path: Path, repo_root: Path) -> list[dict[str, Any]]:
    """Parse learnings.md via memory_index and attach normalized mitigation and candidate."""
    if not learnings_path.is_file() or _path_has_symlink_component(learnings_path, stop_at=repo_root):
        return []
    entries = mi.parse_learnings_entries(learnings_path, repo_root)
    if not entries:
        return []

    records: list[dict[str, Any]] = []
    for entry in entries:
        body = str(entry.get("body") or "")
        body_lines = body.splitlines()
        raw_heading = str(entry.get("raw_heading") or (body_lines[0] if body_lines else ""))

        status = str(entry.get("status") or "active").lower()
        if status == "active":
            raw_status = (
                mi.extract_field_value(body_lines, ("Status",))
                .strip()
                .strip("`*\"'")
                .lower()
            )
            if raw_status.startswith("archived"):
                status = "archived"

        tags = gi.parse_tag_values(str(entry.get("tags_raw") or ""))
        mitigation_type = dr.normalize_mitigation_type(str(entry.get("mitigation_type") or ""))

        cand = _extract_candidate_text(body)
        has_shipped = bool(_SHIPPED_RE.search(cand))
        concrete = _is_concrete_candidate(cand)

        records.append(
            {
                "id": str(entry.get("entry_id") or ""),
                "entry_id": str(entry.get("entry_id") or ""),
                "stable_id": str(entry.get("stable_id") or ""),
                "canonical_key": str(entry.get("canonical_key") or ""),
                "title": str(entry.get("title") or ""),
                "date": str(entry.get("date") or ""),
                "raw_heading": raw_heading,
                "body": body,
                "line_no": int(entry.get("line_no") or 0),
                "tags": tags,
                "mitigation_type": mitigation_type,
                "status": status,
                "superseded_by": str(entry.get("superseded_by") or ""),
                "structural_mitigation_candidate": cand,
                "has_shipped": has_shipped,
                "concrete_candidate": concrete,
            }
        )

    return records


def _entry_keys(rec: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for field in ("id", "entry_id", "stable_id", "canonical_key"):
        val = str(rec.get(field) or "").strip()
        if val:
            keys.add(val)
    return keys


def _is_covered(rec: dict[str, Any], covered: set[str]) -> bool:
    return bool(_entry_keys(rec) & covered)


def _sort_key(item: dict[str, Any]) -> tuple[int, float, int, str]:
    return (
        -int(item.get("priority", 0)),
        -float(item.get("score", 0.0)),
        -_date_sort_score(str(item.get("date") or "")),
        str(item.get("entry_id") or item.get("id") or ""),
    )


def _str_list(value: Any) -> list[str]:
    """The non-empty strings of a JSON list field; anything else in the queue file is ignored."""
    if not isinstance(value, list):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()]


def _item_entry_keys(item: dict[str, Any]) -> set[str]:
    """Return unique entry identifiers represented by one queue/dismissed record.

    Stable identities first: ``L-N`` is a position that a branch switch or merge
    reassigns, so it is only a fallback for records that carry nothing else.
    """
    for list_field in ("member_stable_ids", "member_ids"):
        keys = set(_str_list(item.get(list_field)))
        if keys:
            return keys
    for field in ("stable_id", "canonical_key", "entry_id", "id"):
        val = str(item.get(field) or "").strip()
        if val:
            return {val}
    return set()


def _strict_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


_POSITIONAL_RV_ID_RE = re.compile(r"^rv:L-\d+$")


def _migrate_positional_dismissals(
    dismissed: dict[str, Any], items: list[dict[str, Any]]
) -> dict[str, Any]:
    """Re-key dismissals stored as ``rv:L-N`` by older queues onto ``rv:<canonical key>``.

    A positional dismissal is honoured only for the item whose canonical key it
    recorded, wherever that learning sits now; it never hides whichever learning
    holds that position today. One that matches no current item is kept as is:
    item IDs are canonical now, so it cannot hide anything.
    """
    by_ckey = {
        str(it.get("canonical_key") or ""): it
        for it in items
        if it.get("source") == "recall_violated" and it.get("canonical_key")
    }
    out = dict(dismissed)
    for key, meta in dismissed.items():
        if not _POSITIONAL_RV_ID_RE.match(str(key)) or not isinstance(meta, dict):
            continue
        item = by_ckey.get(str(meta.get("canonical_key") or ""))
        if item is None or item["id"] in out:
            continue
        out.pop(key, None)
        out[item["id"]] = {**meta, "id": item["id"], "entry_id": item.get("entry_id", "")}
    return out


def _dismissal_identities(key: str, meta: Any) -> tuple[set[str], set[str]]:
    """Stable ids and canonical keys a dismissal names; never a positional ``L-N``."""
    sids: set[str] = set()
    ckeys: set[str] = set()
    if isinstance(meta, dict):
        sids.update(_str_list([meta.get("stable_id"), *_str_list(meta.get("member_stable_ids"))]))
        if str(meta.get("canonical_key") or "").strip():
            ckeys.add(str(meta["canonical_key"]).strip())
    prefix, _, rest = str(key).partition(":")
    if rest and prefix == "uc":
        sids.add(rest)
    elif rest and prefix == "rv" and not _POSITIONAL_RV_ID_RE.match(str(key)):
        ckeys.add(rest)
    return sids, ckeys


def _dismissal_retired(
    key: str,
    meta: Any,
    by_sid: dict[str, dict[str, Any]],
    by_ckey: dict[str, dict[str, Any]],
) -> bool:
    """True only on a positive signal: a learning the dismissal names is here, shipped or retired.

    A learning that is merely absent (another branch, an edit in progress) or whose item
    is covered by another source says nothing about the dismissal, which is kept.
    """
    sids, ckeys = _dismissal_identities(key, meta)
    named = [by_sid[s] for s in sids if s in by_sid] + [by_ckey[c] for c in ckeys if c in by_ckey]
    for rec in named:
        status = str(rec.get("status") or "active").lower()
        if status != "active":
            return True
        if rec.get("has_shipped") or str(rec.get("mitigation_type") or "").lower() == "structural":
            return True
    return False


def _build_queue_data(
    repo_root: Path,
    learnings_sig: dict[str, int] | None,
    ledger_sig: dict[str, int] | None,
    existing_dismissed: dict[str, Any],
) -> dict[str, Any]:
    learnings_path = repo_root / ".living" / "learnings.md"
    records = _extract_learnings_metadata(learnings_path, repo_root)

    # Learnings are matched by identity only. ``L-N`` is a position that a branch
    # switch or merge reassigns, so it is kept for display and never used to match.
    by_sid: dict[str, dict[str, Any]] = {}
    by_ckey: dict[str, dict[str, Any]] = {}
    for rec in records:
        by_sid[str(rec["stable_id"])] = rec
        by_ckey[str(rec["canonical_key"])] = rec

    all_items: list[dict[str, Any]] = []
    rv_covered: set[str] = set()

    # Source 1: recall_violated (priority = 100)
    ledger = ra.load_ledger(repo_root)
    if ledger.get("entries"):
        report = ra.build_report(
            repo_root,
            include_recurrence=False,
            include_promotion=False,
            refresh_living=True,
        )
        rv_rows = report.get("needs_structural_hardening") or []
    else:
        rv_rows = []

    raw_ledger_entries = ledger.get("entries") if isinstance(ledger.get("entries"), dict) else {}
    for row in rv_rows:
        ckey = str(row.get("canonical_key") or "").strip()
        if not ckey:
            continue  # no identity to attach failure evidence to
        sid_from_ckey = ckey.split(":", 2)[2] if ckey.count(":") >= 2 else ""
        live = by_ckey.get(ckey) or (by_sid.get(sid_from_ckey) if sid_from_ckey else None)
        # The report may have re-labelled this row from whatever learning now holds
        # its old L-N; the ledger's own record keeps the title it was credited under.
        raw_rec = raw_ledger_entries.get(ckey)
        ledger_title = str(raw_rec.get("title") or "") if isinstance(raw_rec, dict) else ""
        eid = ""
        if live is not None:
            status = str(live.get("status") or "active").lower()
            mit = str(live.get("mitigation_type") or "unknown").lower()
            if status in _INACTIVE_STATUSES or status != "active":
                continue
            if mit == "structural" or live.get("has_shipped"):
                continue
            eid = str(live.get("id") or "")
            sid = str(live.get("stable_id") or sid_from_ckey)
            cand = str(live.get("structural_mitigation_candidate") or "")
            date_val = str(live.get("date") or "")
            title_val = str(live.get("title") or ledger_title or row.get("title") or "")
            mit_val = mit
        else:
            # Not in this checkout under that identity: show the ledger's own record,
            # with no L-N, rather than borrow another learning's position.
            sid = sid_from_ckey
            cand = ""
            date_val = ""
            title_val = ledger_title or str(row.get("title") or "")
            mit_val = (
                str(raw_rec.get("mitigation_type") or "unknown")
                if isinstance(raw_rec, dict)
                else str(row.get("mitigation_type") or "unknown")
            )

        item_id = f"rv:{ckey}"
        post_err = int(row.get("post_injection_error", 0) or 0)
        all_items.append(
            {
                "id": item_id,
                "source": "recall_violated",
                "priority": 100,
                "score": float(post_err),
                "entry_id": eid,
                "stable_id": sid,
                "canonical_key": ckey,
                "date": date_val,
                "title": title_val,
                "mitigation_type": mit_val,
                "structural_mitigation_candidate": cand,
                "post_injection_error": post_err,
                "times_injected": int(row.get("times_injected", 0) or 0),
                "suggested_action": (
                    "Ship a structural test/check for this entry "
                    "(repeated post_injection_error after active recall)."
                ),
            }
        )
        for k in (eid, sid, ckey):
            if k:
                rv_covered.add(k)

    # Source 2: recurring_cluster (priority = 70)
    active_records = [
        r for r in records if str(r.get("status") or "active").lower() == "active"
    ]
    cluster_covered: set[str] = set()
    if len(active_records) >= 2:
        tfidf_records = dr._build_tfidf(active_records)
        clusters = dr._union_find_cluster(
            tfidf_records, RECURRENCE_THRESHOLD, COHESION_THRESHOLD
        )
        for cluster, avg_coh in clusters:
            members = [r for r, *_ in cluster]
            max_sim = dr.cluster_max_pairwise_sim(members)
            if max_sim < RECURRENCE_THRESHOLD:
                continue

            has_structural = any(
                r.get("mitigation_type") == "structural" or r.get("has_shipped")
                for r in members
            )
            has_ambient = any(
                r.get("mitigation_type") == "ambient-awareness" for r in members
            )
            if has_structural or not has_ambient:
                continue
            if all(_is_covered(r, rv_covered) for r in members):
                continue

            key_parts = sorted(
                str(r.get("stable_id") or r.get("title") or r.get("id"))
                for r in members
            )
            digest = hashlib.sha1("|".join(key_parts).encode("utf-8")).hexdigest()[:10]
            item_id = f"rc:{digest}"
            theme = dr._cluster_theme(cluster)

            best_cand = ""
            for m in members:
                if m.get("concrete_candidate"):
                    best_cand = str(m.get("structural_mitigation_candidate") or "")
                    break
            if not best_cand:
                for m in members:
                    raw_c = str(m.get("structural_mitigation_candidate") or "")
                    if raw_c and not m.get("has_shipped"):
                        best_cand = raw_c
                        break

            dates = [str(m.get("date") or "") for m in members if m.get("date")]
            all_items.append(
                {
                    "id": item_id,
                    "source": "recurring_cluster",
                    "priority": 70,
                    "score": round(float(max_sim), 4),
                    "entry_id": str(members[0]["id"]),
                    "stable_id": str(members[0]["stable_id"]),
                    "member_ids": [str(m["id"]) for m in members],
                    "member_stable_ids": [str(m["stable_id"]) for m in members],
                    "member_titles": [str(m["title"]) for m in members],
                    "theme": theme,
                    "date": max(dates) if dates else "",
                    "title": f"{theme} ({len(members)} entries): {members[0]['title']}",
                    "max_similarity": round(float(max_sim), 4),
                    "avg_cohesion": round(float(avg_coh), 4),
                    "confidence_band": "strong" if max_sim >= 0.65 else "review",
                    "structural_mitigation_candidate": best_cand,
                    "suggested_action": dr._suggest_action(cluster),
                }
            )
            for m in members:
                cluster_covered.update(_entry_keys(m))

    # Source 3: unshipped_candidate (priority = 40)
    for rec in active_records:
        if rec.get("mitigation_type") != "ambient-awareness":
            continue
        if not rec.get("concrete_candidate") or rec.get("has_shipped"):
            continue
        if _is_covered(rec, rv_covered) or _is_covered(rec, cluster_covered):
            continue
        sid = str(rec["stable_id"] or rec["id"])
        item_id = f"uc:{sid}"
        all_items.append(
            {
                "id": item_id,
                "source": "unshipped_candidate",
                "priority": 40,
                "score": float(_date_sort_score(str(rec.get("date") or ""))),
                "entry_id": str(rec["id"]),
                "stable_id": sid,
                "canonical_key": str(rec["canonical_key"]),
                "date": str(rec.get("date") or ""),
                "title": str(rec.get("title") or ""),
                "mitigation_type": "ambient-awareness",
                "structural_mitigation_candidate": str(
                    rec.get("structural_mitigation_candidate") or ""
                ),
                "suggested_action": "Run /mycelium:harden to ship this structural_mitigation_candidate as a test.",
            }
        )

    all_items.sort(key=_sort_key)

    # Older positional dismissals follow their learning first. A dismissal is kept
    # whether or not its item qualifies on this refresh: an item is also absent on a
    # branch without its learning, mid-edit, or while a cluster covers it, and must
    # come back dismissed. Only a positive signal (its learning shipped or retired)
    # drops it. Counts below cover only the items that exist now.
    all_item_ids = {str(it["id"]) for it in all_items}
    dismissed_clean = {
        k: v
        for k, v in _migrate_positional_dismissals(dict(existing_dismissed), all_items).items()
        if k in all_item_ids or not _dismissal_retired(k, v, by_sid, by_ckey)
    }
    active_items = [it for it in all_items if it["id"] not in dismissed_clean]
    total_pending = len(active_items)
    dismissed_count = sum(1 for it in all_items if it["id"] in dismissed_clean)

    pending_entry_keys: set[str] = set()
    for it in active_items:
        pending_entry_keys.update(_item_entry_keys(it))
    dismissed_entry_keys: set[str] = set()
    for it in all_items:
        if it["id"] in dismissed_clean:
            dismissed_entry_keys.update(_item_entry_keys(it))
    dismissed_entry_keys -= pending_entry_keys
    pending_entry_count = len(pending_entry_keys)
    dismissed_entry_count = len(dismissed_entry_keys)

    shipped_count = sum(
        1
        for r in records
        if str(r.get("status") or "active").lower() not in _INACTIVE_STATUSES
        and (
            bool(r.get("has_shipped"))
            or str(r.get("mitigation_type") or "").lower() == "structural"
        )
    )
    counts_by_source = {
        "recall_violated": sum(1 for it in active_items if it.get("source") == "recall_violated"),
        "recurring_cluster": sum(1 for it in active_items if it.get("source") == "recurring_cluster"),
        "unshipped_candidate": sum(1 for it in active_items if it.get("source") == "unshipped_candidate"),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _utc_now_iso(),
        "learnings_sig": learnings_sig,
        "ledger_sig": ledger_sig,
        "recurrence_total_entries": len(records),
        "shipped_count": shipped_count,
        "pending_entry_count": pending_entry_count,
        "dismissed_entry_count": dismissed_entry_count,
        # Dismissals of items that exist now; ``dismissed`` also keeps absent ones.
        "dismissed_count": dismissed_count,
        "counts_by_source": counts_by_source,
        "total_pending": total_pending,
        "items": active_items[:MAX_STORED_ITEMS],
        "dismissed": dismissed_clean,
    }


def refresh_queue(repo_root: Path, *, force: bool = False) -> dict[str, Any]:
    """Build or incrementally refresh ``<repo>/.mycelium/hardening-queue.json``."""
    repo_root = repo_root.resolve()
    if _has_unsafe_symlink(repo_root):
        return {
            "ok": False,
            "skipped_symlink": True,
            "cached": False,
            "total_pending": 0,
            "items": [],
            "dismissed": {},
        }

    mycelium_dir = repo_root / ".mycelium"
    queue_path = repo_root / QUEUE_RELPATH
    learnings_path = repo_root / ".living" / "learnings.md"
    ledger_path = repo_root / LEDGER_RELPATH

    learnings_sig = _file_sig(learnings_path, repo_root)
    ledger_sig = _file_sig(ledger_path, repo_root)

    if not force:
        existing = _read_json_safe(queue_path, repo_root)
        if (
            isinstance(existing, dict)
            and existing.get("schema_version") == SCHEMA_VERSION
            and existing.get("learnings_sig") == learnings_sig
            and existing.get("ledger_sig") == ledger_sig
            and isinstance(existing.get("items"), list)
            and _strict_nonneg_int(existing.get("shipped_count"))
            and _strict_nonneg_int(existing.get("pending_entry_count"))
            and _strict_nonneg_int(existing.get("dismissed_entry_count"))
        ):
            return {
                **existing,
                "ok": True,
                "cached": True,
                "queue_path": str(queue_path),
            }

    try:
        mycelium_dir.mkdir(parents=True, exist_ok=True)
        coord_root = _coord_root(repo_root, queue_path)
        with durable_path_lock(queue_path, root=coord_root, timeout=5.0):
            existing = _read_json_safe(queue_path, repo_root)
            if (
                not force
                and isinstance(existing, dict)
                and existing.get("schema_version") == SCHEMA_VERSION
                and existing.get("learnings_sig") == learnings_sig
                and existing.get("ledger_sig") == ledger_sig
                and isinstance(existing.get("items"), list)
                and _strict_nonneg_int(existing.get("shipped_count"))
                and _strict_nonneg_int(existing.get("pending_entry_count"))
                and _strict_nonneg_int(existing.get("dismissed_entry_count"))
            ):
                return {
                    **existing,
                    "ok": True,
                    "cached": True,
                    "queue_path": str(queue_path),
                }

            existing_dismissed = (
                dict(existing.get("dismissed") or {})
                if isinstance(existing, dict) and isinstance(existing.get("dismissed"), dict)
                else {}
            )
            payload = _build_queue_data(
                repo_root, learnings_sig, ledger_sig, existing_dismissed
            )
            atomic_write_text(
                queue_path,
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                root=coord_root,
            )
            return {
                **payload,
                "ok": True,
                "cached": False,
                "queue_path": str(queue_path),
            }
    except (OSError, LockError, ValueError) as exc:
        return {
            "ok": False,
            "error": str(exc),
            "cached": False,
            "total_pending": 0,
            "items": [],
            "dismissed": {},
        }


def load_queue(repo_root: Path) -> dict[str, Any] | None:
    """Read ``.mycelium/hardening-queue.json`` safely without rebuilding."""
    repo_root = repo_root.resolve()
    if _has_unsafe_symlink(repo_root):
        return None
    data = _read_json_safe(repo_root / QUEUE_RELPATH, repo_root)
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        return None
    if not isinstance(data.get("items"), list):
        return None
    return data


def _find_matching_item(items: list[dict[str, Any]], target_id: str) -> dict[str, Any] | None:
    tid = (target_id or "").strip()
    if not tid:
        return None
    items = [it for it in items if isinstance(it, dict)]
    for it in items:
        if it.get("id") == tid:
            return it
    for it in items:
        if tid in (
            it.get("entry_id"),
            it.get("stable_id"),
            it.get("canonical_key"),
        ):
            return it
    for it in items:
        if tid in _str_list(it.get("member_ids")) or tid in _str_list(it.get("member_stable_ids")):
            return it
    return None


def dismiss_item(repo_root: Path, item_id: str, reason: str = "") -> dict[str, Any]:
    """Dismiss a hardening queue item by item ``id``, ``entry_id``, or ``stable_id``."""
    repo_root = repo_root.resolve()
    if _has_unsafe_symlink(repo_root):
        return {"ok": False, "error": "symlink_refused"}

    queue_path = repo_root / QUEUE_RELPATH
    if not queue_path.exists():
        res = refresh_queue(repo_root)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "queue_unavailable"}

    mycelium_dir = repo_root / ".mycelium"
    canon_id = ""
    total_pending_out = 0
    try:
        mycelium_dir.mkdir(parents=True, exist_ok=True)
        coord_root = _coord_root(repo_root, queue_path)
        with durable_path_lock(queue_path, root=coord_root, timeout=5.0):
            data = _read_json_safe(queue_path, repo_root)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                return {"ok": False, "error": "queue_unavailable"}
            items: list[dict[str, Any]] = list(data["items"])
            raw_dismissed = data.get("dismissed")
            dismissed: dict[str, Any] = dict(raw_dismissed) if isinstance(raw_dismissed, dict) else {}
            match = _find_matching_item(items, item_id)
            if match is None:
                return {"ok": False, "error": f"item_not_found:{item_id}"}

            canon_id = str(match["id"])
            dismissed[canon_id] = {
                "id": canon_id,
                "source": match.get("source", ""),
                "entry_id": match.get("entry_id", ""),
                "stable_id": match.get("stable_id", ""),
                "canonical_key": match.get("canonical_key", ""),
                "member_ids": match.get("member_ids", []),
                "member_stable_ids": match.get("member_stable_ids", []),
                "title": match.get("title", ""),
                "reason": reason.strip(),
                "dismissed_at": _utc_now_iso(),
            }
            # Rebuild under the same lock rather than patch counts in place: the counts
            # cover only items that exist now, and ``dismissed`` also keeps dismissals
            # of items absent from this checkout, which only a rebuild can tell apart.
            payload = _build_queue_data(
                repo_root,
                _file_sig(repo_root / ".living" / "learnings.md", repo_root),
                _file_sig(repo_root / LEDGER_RELPATH, repo_root),
                dismissed,
            )
            atomic_write_text(
                queue_path,
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                root=coord_root,
            )
            total_pending_out = int(payload.get("total_pending", 0))
    except (OSError, LockError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "dismissed_id": canon_id,
        "total_pending": total_pending_out,
    }


def undismiss_item(repo_root: Path, item_id: str) -> dict[str, Any]:
    """Remove an item from ``dismissed`` and refresh the queue."""
    repo_root = repo_root.resolve()
    if _has_unsafe_symlink(repo_root):
        return {"ok": False, "error": "symlink_refused"}

    queue_path = repo_root / QUEUE_RELPATH
    if not queue_path.exists():
        return {"ok": False, "error": f"item_not_dismissed:{item_id}"}

    tid = (item_id or "").strip()
    try:
        coord_root = _coord_root(repo_root, queue_path)
        removed_key = ""
        with durable_path_lock(queue_path, root=coord_root, timeout=5.0):
            data = _read_json_safe(queue_path, repo_root)
            if not isinstance(data, dict) or not isinstance(data.get("dismissed"), dict):
                return {"ok": False, "error": f"item_not_dismissed:{item_id}"}
            dismissed: dict[str, Any] = dict(data["dismissed"])
            if tid in dismissed:
                removed_key = tid
            else:
                for key, meta in dismissed.items():
                    if not isinstance(meta, dict):
                        continue
                    if tid in (
                        meta.get("entry_id"),
                        meta.get("stable_id"),
                        meta.get("canonical_key"),
                    ) or tid in _str_list(meta.get("member_ids")):
                        removed_key = key
                        break
            if not removed_key:
                return {"ok": False, "error": f"item_not_dismissed:{item_id}"}
            dismissed.pop(removed_key, None)
            data["dismissed"] = dismissed
            data["updated_at"] = _utc_now_iso()
            atomic_write_text(
                queue_path,
                json.dumps(data, indent=2, sort_keys=True) + "\n",
                root=coord_root,
            )
    except (OSError, LockError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    refreshed = refresh_queue(repo_root, force=True)
    return {
        "ok": True,
        "undismissed_id": removed_key,
        "total_pending": refreshed.get("total_pending", 0),
    }


def list_items(
    repo_root: Path,
    *,
    limit: int = 20,
    include_dismissed: bool = False,
) -> dict[str, Any]:
    """List pending (and optionally dismissed) hardening queue items."""
    repo_root = repo_root.resolve()
    data = load_queue(repo_root)
    if data is None:
        data = refresh_queue(repo_root)
    raw_items, raw_dismissed = data.get("items"), data.get("dismissed")
    items = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
    dismissed = dict(raw_dismissed) if isinstance(raw_dismissed, dict) else {}
    active = [it for it in items if it.get("id") not in dismissed]
    total_pending = int(data.get("total_pending", len(active)) or len(active))
    if limit > 0:
        shown = active[:limit]
    else:
        shown = active
    out: dict[str, Any] = {
        "ok": bool(data.get("ok", True)),
        "total_pending": total_pending,
        "items": shown,
    }
    if include_dismissed:
        out["dismissed"] = dismissed
    return out


def format_summary_line(
    repo_root: Path,
    *,
    limit: int = 3,
    max_chars: int = 400,
    refresh: bool = False,
) -> str:
    """Format a concise one-line SessionStart summary, or ``""`` when empty."""
    repo_root = repo_root.resolve()
    data = refresh_queue(repo_root) if refresh else load_queue(repo_root)
    if not isinstance(data, dict):
        return ""
    dismissed = data.get("dismissed") if isinstance(data.get("dismissed"), dict) else {}
    active = [
        it for it in (data.get("items") or [])
        if isinstance(it, dict) and it.get("id") not in dismissed
    ]
    if not active:
        return ""
    total_pending = max(len(active), int(data.get("total_pending", len(active)) or len(active)))

    tag_map = {
        "recall_violated": "recall_violated",
        "recurring_cluster": "recurring",
        "unshipped_candidate": "candidate",
    }
    snippets: list[str] = []
    for it in active[: max(1, limit)]:
        src_label = tag_map.get(str(it.get("source") or ""), str(it.get("source") or ""))
        if it.get("source") == "recurring_cluster":
            m_ids = _str_list(it.get("member_ids"))
            id_part = "+".join(str(x) for x in m_ids[:3]) or str(it.get("id") or "")
            label_title = str(it.get("theme") or it.get("title") or "")
        else:
            id_part = str(it.get("entry_id") or it.get("id") or "")
            label_title = str(it.get("title") or "")
        label_title = " ".join(label_title.split())
        if len(label_title) > 55:
            label_title = label_title[:52].rstrip() + "..."
        snippets.append(f"[{src_label}] {id_part}: {label_title}")

    shown_count = len(snippets)
    if total_pending > shown_count:
        snippets.append(f"+{total_pending - shown_count} more")

    line = (
        f"MYCELIUM HARDENING QUEUE ({total_pending} pending; run /mycelium:harden): "
        + "; ".join(snippets)
    )
    if max_chars > 0 and len(line) > max_chars:
        line = hb.budget_channel(line, max_chars, marker="...")
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mycelium automated hardening queue management."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ref = sub.add_parser("refresh", help="Refresh .mycelium/hardening-queue.json.")
    p_ref.add_argument("--repo", required=True, type=Path, help="Repository root.")
    p_ref.add_argument("--force", action="store_true", help="Force rebuild ignoring cache.")
    p_ref.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_list = sub.add_parser("list", help="List pending hardening queue items.")
    p_list.add_argument("--repo", required=True, type=Path, help="Repository root.")
    p_list.add_argument("--limit", type=int, default=20, help="Max items to list.")
    p_list.add_argument(
        "--include-dismissed", action="store_true", help="Include dismissed items."
    )
    p_list.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_sum = sub.add_parser("summary-line", help="Emit single-line SessionStart summary.")
    p_sum.add_argument("--repo", required=True, type=Path, help="Repository root.")
    p_sum.add_argument("--limit", type=int, default=3, help="Max items in summary.")
    p_sum.add_argument("--max-chars", type=int, default=400, help="Max output chars.")
    p_sum.add_argument("--refresh", action="store_true", help="Refresh before summarizing.")

    p_dis = sub.add_parser("dismiss", help="Dismiss a hardening queue item.")
    p_dis.add_argument("--repo", required=True, type=Path, help="Repository root.")
    p_dis.add_argument("--id", required=True, help="Item ID, entry_id, or stable_id.")
    p_dis.add_argument("--reason", default="", help="Optional dismissal reason.")
    p_dis.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_undis = sub.add_parser("undismiss", help="Restore a dismissed hardening queue item.")
    p_undis.add_argument("--repo", required=True, type=Path, help="Repository root.")
    p_undis.add_argument("--id", required=True, help="Item ID, entry_id, or stable_id.")
    p_undis.add_argument("--json", action="store_true", help="Emit JSON output.")

    args = parser.parse_args(argv)

    if args.cmd == "refresh":
        res = refresh_queue(args.repo, force=args.force)
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            status = "cached" if res.get("cached") else "refreshed"
            print(f"hardening-queue {status}: {res.get('total_pending', 0)} pending")
        return 0

    if args.cmd == "list":
        res = list_items(
            args.repo, limit=args.limit, include_dismissed=args.include_dismissed
        )
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            print(f"Pending hardening items: {res['total_pending']}")
            for it in res["items"]:
                print(
                    f"- [{it['source']}] {it['id']} ({it.get('entry_id') or ''}): "
                    f"{it.get('title') or ''}"
                )
            if args.include_dismissed and res.get("dismissed"):
                print(f"Dismissed items: {len(res['dismissed'])}")
                for did, meta in sorted(res["dismissed"].items()):
                    meta = meta if isinstance(meta, dict) else {}
                    print(
                        f"- [dismissed] {did}: {meta.get('title', '')} "
                        f"({meta.get('reason') or 'no reason'})"
                    )
        return 0

    if args.cmd == "summary-line":
        line = format_summary_line(
            args.repo,
            limit=args.limit,
            max_chars=args.max_chars,
            refresh=args.refresh,
        )
        if line:
            print(line)
        return 0

    if args.cmd == "dismiss":
        res = dismiss_item(args.repo, args.id, reason=args.reason)
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        elif res.get("ok"):
            print(f"Dismissed {res['dismissed_id']} ({res['total_pending']} pending)")
        else:
            print(f"error: {res.get('error', 'dismiss failed')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    if args.cmd == "undismiss":
        res = undismiss_item(args.repo, args.id)
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        elif res.get("ok"):
            print(f"Undismissed {res['undismissed_id']} ({res['total_pending']} pending)")
        else:
            print(f"error: {res.get('error', 'undismiss failed')}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
