#!/usr/bin/env python3
"""Query .living/learnings.md and .living/decisions.md for matching entries.

Cheap progressive-disclosure tool: instead of pulling whole files into
context, fetch only the entries matching tag(s), text term(s), ID(s), or a
date cutoff.

Usage:
    recall_lessons.py [--living-dir <path>] [--tag X]... [--term X]... [--id L-42]... [--expand L-42 [G-...]] [--since YYYY-MM-DD] [--follow] [--file learnings|decisions|all] [--max N]

ANY-match semantics: if --tag is given multiple times, an entry matches
if it carries ANY of the requested tags; likewise for --term, which matches
a case-insensitive literal substring of the entry's full text (heading and
body), so untagged entries are reachable. --id and --since further filter
the result set. --follow then adds every later entry that cites a returned
entry by heading title, repeatedly, so a supersession chain comes back whole.

Results are newest first and capped at --max (default 20). A cut result says so
on stderr; --max 0 returns every match, and --count-only always reports the
uncapped total.

Exit codes:
    0  matches found (or no filters supplied — prints all)
    1  no matches found
    2  bad arguments
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Import from the sibling generate_index module so we share the parsing helpers.
_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))

import generate_index as gi  # noqa: E402
import markdown_fences as fences  # noqa: E402


def _slice_entry_text(path: Path, header_prefix: str, header_line_no: int) -> str:
    """Return the entry block starting at header_line_no (1-indexed) up to but
    not including the next header line or EOF."""
    lines: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        # Track fences from the top of the file: a heading inside a fenced
        # example belongs to the entry rather than ending it.
        for n, (raw, fenced) in enumerate(fences.mark_fenced(fh), start=1):
            if n < header_line_no:
                continue
            if n > header_line_no and not fenced and raw.startswith(header_prefix):
                break
            lines.append(raw.rstrip("\n"))
    # Trim trailing blanks
    while lines and lines[-1].strip() == "":
        lines.pop()
    return "\n".join(lines)


def recall(
    living_dir: Path,
    tags: list[str] | None = None,
    ids: list[str] | None = None,
    terms: list[str] | None = None,
    since: str | None = None,
    file_filter: str = "all",
    max_results: int = 20,
    follow: bool = False,
) -> list[dict]:
    """Return matching entry records (with `text` field) per filter combination.

    Filters compose AND-style across types but ANY-match within
    `tags`/`ids`/`terms`. ``max_results`` of 0 returns every match.

    ``follow`` then adds, until nothing new appears, every later entry in the
    same file whose text cites a returned entry by its heading title (as a
    ``**Supersedes**:`` line does), whatever its tags, terms, or date. A
    successor that never names the searched method is still returned.
    """
    tags = tags or []
    ids = ids or []
    term_set = [t.casefold() for t in terms or []]
    tag_set = {t.lower() for t in tags}
    id_set = set(ids)

    sources: list[tuple[Path, str, str]] = []
    if file_filter in ("learnings", "all"):
        p = living_dir / "learnings.md"
        if p.exists():
            sources.append((p, "learnings", "L"))
    if file_filter in ("decisions", "all"):
        p = living_dir / "decisions.md"
        if p.exists():
            sources.append((p, "decisions", "D"))

    matched: list[dict] = []
    for path, file_type, prefix in sources:
        header_prefix = "### " if file_type in ("learnings", "decisions") else "## "
        entries = gi.collect_entries(path, file_type, prefix)
        texts: dict[str, str] = {}

        def text_of(e: dict) -> str:
            if e["id"] not in texts:
                texts[e["id"]] = _slice_entry_text(path, header_prefix, e["line_no"])
            return texts[e["id"]]

        hits: list[dict] = []
        for e in entries:
            if id_set and e["id"] not in id_set:
                continue
            if tag_set and not any(t.lower() in tag_set for t in e["tags"]):
                continue
            if since and e["date"] and e["date"] < since:
                continue
            if since and not e["date"]:
                # Entries without dates are excluded when --since is requested
                continue
            text = text_of(e)
            if term_set and not any(t in text.casefold() for t in term_set):
                continue
            hits.append(e)

        if follow:
            hits = _follow_citations(entries, hits, text_of)

        for e in hits:
            matched.append(
                {
                    "id": e["id"],
                    "title": e["title"],
                    "date": e["date"],
                    "tags": e["tags"],
                    "file": file_type,
                    "text": text_of(e),
                }
            )

    matched.sort(key=lambda r: (r["date"] or "0000-00-00"), reverse=True)
    return matched[:max_results] if max_results else matched


def _follow_citations(entries: list[dict], hits: list[dict], text_of) -> list[dict]:
    """Close ``hits`` over later entries that cite a member by heading title.

    The logs are append-only, so a successor sits later in file order; an
    earlier entry that happens to mention the title is not one. Matching is a
    case-insensitive literal on the title, so a short title can pull in an
    unrelated entry, which the reader discards; missing a successor is the
    failure this guards against.
    """
    found = {e["id"] for e in hits}
    frontier = list(hits)
    while frontier:
        cited = frontier.pop()
        title = cited["title"].casefold()
        if not title:
            continue
        for e in entries:
            if e["id"] in found or e["line_no"] <= cited["line_no"]:
                continue
            if title in text_of(e).casefold():
                found.add(e["id"])
                frontier.append(e)
    return [e for e in entries if e["id"] in found]


def _format_match(record: dict) -> str:
    return record["text"]


def _finding_id_aliases(entry_id: str) -> list[str]:
    """Other spellings of a finding ID: `F-002` is also `F-2`, and the reverse."""
    import memory_index as mi

    num = mi.finding_number(entry_id)
    if num is None:
        return []
    return [a for a in (f"F-{num}", f"F-{num:03d}") if a != entry_id.upper()]


def _add_finding_aliases(id_map: dict, entries: list[dict]) -> None:
    """Let `--expand F-2` and `--expand F-002` reach the same finding.

    Real IDs win: an alias never replaces an entry already keyed by that ID.
    """
    for e in entries:
        for alias in _finding_id_aliases(e["entry_id"]):
            id_map.setdefault(alias, e)


def expand_entries(
    living_dir: Path,
    entry_ids: list[str],
    *,
    global_dir: Path | None = None,
    include_parent: bool | None = None,
    include_global: bool | None = None,
) -> list[dict]:
    """Resolve Stage-1 pill IDs (`L-*`, `D-*`, `C-*`, `F-*`, `G-*`, or canonical keys) across tiers."""
    import memory_index as mi

    try:
        import federated_recall as fr
    except ImportError:
        fr = None

    wanted = [eid.strip() for eid in entry_ids if eid.strip()]
    if not wanted:
        return []

    use_parent = (
        (os.environ.get("MYCELIUM_FEDERATED_RECALL", "0").strip() == "1")
        if include_parent is None
        else bool(include_parent)
    )
    use_global = (
        ((global_dir is not None) or (os.environ.get("MYCELIUM_GLOBAL_RECALL", "0").strip() == "1"))
        if include_global is None
        else bool(include_global)
    )

    resolved_local = mi._validate_living_dir(living_dir)
    repo_root = resolved_local.parent
    local_entries = mi.parse_living_entries(resolved_local)
    local_map: dict[str, dict] = {}
    for e in local_entries:
        local_map[e["entry_id"].upper()] = e
        if e.get("canonical_key"):
            local_map[str(e["canonical_key"]).upper()] = e
        if e.get("stable_id"):
            local_map[str(e["stable_id"]).upper()] = e
    _add_finding_aliases(local_map, local_entries)

    parent_maps: list[tuple[str, Path, dict[str, tuple[dict, str]]]] = []
    if use_parent and fr is not None:
        for p_living in fr.find_parent_living_dirs(repo_root):
            try:
                p_name = p_living.parent.name
                p_entries = mi.parse_living_entries(p_living)
                pmap: dict[str, tuple[dict, str]] = {}
                for e in p_entries:
                    sid = str(e.get("stable_id") or e["entry_id"])
                    p_ckey = mi.make_canonical_key("parent", p_name, sid)
                    pair = (e, p_ckey)
                    pmap[p_ckey.upper()] = pair
                    pmap[f"PARENT:{e['entry_id']}".upper()] = pair
                    pmap[f"PARENT:{p_name}:{e['entry_id']}".upper()] = pair
                    pmap[e["entry_id"].upper()] = pair
                for e in p_entries:
                    for alias in _finding_id_aliases(e["entry_id"]):
                        pmap.setdefault(alias, pmap[e["entry_id"].upper()])
                parent_maps.append((f"parent:{p_name}", p_living, pmap))
            except Exception:
                continue

    global_map: dict[str, dict] = {}
    resolved_gdir = (
        fr.resolve_global_knowledge_dir(global_dir)
        if (use_global and fr is not None)
        else None
    )
    if resolved_gdir is not None and fr is not None:
        for ge in fr.parse_global_knowledge(resolved_gdir):
            global_map[ge["entry_id"].upper()] = ge
            if ge.get("canonical_key"):
                global_map[str(ge["canonical_key"]).upper()] = ge

    out: list[dict] = []
    for raw_id in wanted:
        key = raw_id.upper()
        if not key.startswith(("PARENT:", "GLOBAL:")) and key in local_map:
            e = local_map[key]
            relpath = e.get("source_relpath") or f"{e['source_file']}.md"
            out.append(
                {
                    "id": e["entry_id"],
                    "canonical_key": e.get("canonical_key", ""),
                    "tier": "local",
                    "tier_label": "local",
                    "source_path": str(resolved_local / relpath),
                    "line_no": e["line_no"],
                    "title": e["title"],
                    "rule_summary": e["rule_summary"],
                    "applies_when": e["applies_when"],
                    "not_applies_when": e["not_applies_when"],
                    "file": f"local:{e['source_file']}",
                    "text": e["body"],
                }
            )
            continue

        if key.startswith("LOCAL:"):
            continue

        matched_parent = False
        if use_parent and not key.startswith("GLOBAL:"):
            for p_label, p_living, p_map in parent_maps:
                if key in p_map:
                    e, p_ckey = p_map[key]
                    relpath = e.get("source_relpath") or f"{e['source_file']}.md"
                    out.append(
                        {
                            "id": e["entry_id"],
                            "canonical_key": p_ckey,
                            "tier": "parent",
                            "tier_label": p_label,
                            "source_path": str(p_living / relpath),
                            "line_no": e["line_no"],
                            "title": e["title"],
                            "rule_summary": e["rule_summary"],
                            "applies_when": e["applies_when"],
                            "not_applies_when": e["not_applies_when"],
                            "file": f"{p_label}:{e['source_file']}",
                            "text": e["body"],
                        }
                    )
                    matched_parent = True
                    break
        if matched_parent:
            continue

        if use_global and not key.startswith("PARENT:") and key in global_map and resolved_gdir is not None:
            ge = global_map[key]
            g_text = f"### {ge['raw_heading']}\n{ge['body']}".strip()
            out.append(
                {
                    "id": ge["entry_id"],
                    "canonical_key": ge.get("canonical_key", ""),
                    "tier": "global",
                    "tier_label": f"global:{ge['domain']}",
                    "source_path": str(resolved_gdir / f"{ge['domain']}.md"),
                    "line_no": ge["line_no"],
                    "title": ge["title"],
                    "rule_summary": ge["rule_summary"],
                    "applies_when": ge["applies_when"],
                    "not_applies_when": ge["not_applies_when"],
                    "file": f"global:{ge['domain']}",
                    "text": g_text,
                }
            )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Query .living/ for entries matching tag/ID/date filters."
    )
    parser.add_argument(
        "--living-dir",
        type=Path,
        default=Path(".living"),
        help="Path to the .living/ directory (default: .living).",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        help="Match any entry carrying this tag. Repeatable.",
    )
    parser.add_argument(
        "--term",
        action="append",
        default=[],
        help=(
            "Match any entry whose heading or body contains this text "
            "(case-insensitive, literal). Repeatable."
        ),
    )
    parser.add_argument(
        "--id",
        action="append",
        default=[],
        help="Match the entry with this ID (e.g. L-42, D-7). Repeatable.",
    )
    parser.add_argument(
        "--follow",
        action="store_true",
        help=(
            "Also return every later entry that cites a returned entry by its "
            "heading title (e.g. a **Supersedes**: line), repeatedly, so a "
            "whole supersession chain comes back. Ignores the other filters "
            "for the entries it adds."
        ),
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only entries dated >= YYYY-MM-DD (entries without dates are excluded).",
    )
    parser.add_argument(
        "--file",
        choices=["learnings", "decisions", "all"],
        default="all",
        help="Which file(s) to search. Default: all.",
    )
    parser.add_argument(
        "--max",
        dest="max_results",
        type=int,
        default=20,
        help="Maximum entries to return, newest first; 0 returns all. Default: 20.",
    )
    parser.add_argument(
        "--count-only",
        action="store_true",
        help="Print only the match count, no entry text.",
    )
    parser.add_argument(
        "--expand",
        nargs="+",
        action="extend",
        default=[],
        help="Expand Stage-1 pill ID(s) across Local, Parent, and Global tiers.",
    )
    parser.add_argument(
        "--global-dir",
        type=Path,
        default=None,
        help="Optional override for ~/.mycelium/knowledge when expanding G-* IDs.",
    )
    parser.add_argument(
        "--include-parent",
        action="store_true",
        default=None,
        help="Allow expanding parent meta-project entries (also controlled by MYCELIUM_FEDERATED_RECALL=1).",
    )
    parser.add_argument(
        "--include-global",
        action="store_true",
        default=None,
        help="Allow expanding ~/.mycelium/knowledge entries (also controlled by MYCELIUM_GLOBAL_RECALL=1).",
    )

    args = parser.parse_args()

    raw_living_dir: Path = args.living_dir
    if raw_living_dir.is_symlink():
        parser.error(f"--living-dir '{raw_living_dir}' is a symlink (refused).")
    import memory_index as mi

    try:
        living_dir = mi._validate_living_dir(raw_living_dir)
    except ValueError as exc:
        parser.error(str(exc))
    if not living_dir.is_dir():
        parser.error(f"--living-dir '{raw_living_dir}' is not a directory.")
    if args.max_results < 0:
        parser.error("--max must be 0 (no limit) or a positive integer.")

    if args.expand:
        expanded = expand_entries(
            raw_living_dir,
            args.expand,
            global_dir=args.global_dir,
            include_parent=True if args.include_parent else None,
            include_global=True if args.include_global else None,
        )
        if not expanded:
            print("No matches.", file=sys.stderr)
            sys.exit(1)
        for i, rec in enumerate(expanded):
            if i > 0:
                print()
                print("---")
                print()
            print(f"[{rec['tier_label']} | {rec['source_path']}:{rec['line_no']}] {rec['id']}")
            print(rec["text"])
        sys.exit(0)

    all_matches = recall(
        living_dir=living_dir,
        tags=args.tag,
        ids=args.id,
        terms=args.term,
        since=args.since,
        file_filter=args.file,
        max_results=0,
        follow=args.follow,
    )

    if args.count_only:
        print(f"{len(all_matches)} matches")
        sys.exit(0 if all_matches else 1)

    matches = all_matches
    if args.max_results and len(all_matches) > args.max_results:
        matches = all_matches[: args.max_results]
        print(
            f"recall_lessons: showing {len(matches)} of {len(all_matches)} "
            "matches, newest first; pass --max 0 for all.",
            file=sys.stderr,
        )

    if not matches:
        print("No matches.", file=sys.stderr)
        sys.exit(1)

    for i, record in enumerate(matches):
        if i > 0:
            print()
            print("---")
            print()
        print(f"[{record['file']}] {record['id']}")
        print(_format_match(record))

    sys.exit(0)


if __name__ == "__main__":
    main()
