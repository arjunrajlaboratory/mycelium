"""Fence-aware Markdown prose extraction, conclusion anchors, and GFM table scanning.

Shared by `claim_dag_eval` (conclusion-scoped prose hashing & coverage checks)
and `claim_review_ingest` (CommonMark blockquote/table detection).
"""

from __future__ import annotations

import re
from pathlib import Path

import markdown_fences as fences
from claim_model import (
    Claim,
    ClaimLedgerError,
    _read_regular_utf8,
)

_ANCHOR_RE = re.compile(r"<!--\s*claim\s*:\s*([A-Za-z0-9_.-]+)\s*-->")
_ANCHOR_BODY_RE = re.compile(r"^\s*claim\s*:\s*([A-Za-z0-9_.-]+)\s*$")
_ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_NUM_HEADING_RE = re.compile(r"^(#{1,6})\s+(\d+)\.\s+(.*)$")
_NUM_LIST_RE = re.compile(r"^(\d+)\.\s+\*\*(.+)")
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+")
_THEMATIC_BREAK_RE = re.compile(r"^(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_TABLE_DELIM_CELL_RE = re.compile(r"^:?-{1,}:?$")
_BLOCK_ATX_HEADING_RE = re.compile(r"^#{1,6}(?:[ \t]|$)")
_BQ_PREFIX_RE = re.compile(r"^[ \t]*>[ \t]?")


def _load_tagged_report(
    report_path: Path,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> list[tuple[str, bool]] | None:
    if report_cache is not None and report_path in report_cache:
        return report_cache[report_path]
    if not report_path.is_file():
        return None
    raw_lines = _read_regular_utf8(report_path, "report").splitlines()
    unclosed = fences.unclosed_fence_line(raw_lines)
    if unclosed is not None:
        raise ClaimLedgerError(f"Unclosed code fence at line {unclosed} in report {report_path}")
    tagged = list(fences.mark_fenced(raw_lines))
    if report_cache is not None:
        report_cache[report_path] = tagged
    return tagged


def _live_anchors_by_line(live_comments_by_line: list[list[str]]) -> list[list[str]]:
    out: list[list[str]] = []
    for comments in live_comments_by_line:
        ids: list[str] = []
        for body in comments:
            m = _ANCHOR_BODY_RE.match(body)
            if m:
                ids.append(m.group(1))
        out.append(ids)
    return out


def _conclusion_section_ranges(
    tagged: list[tuple[str, bool]],
    visible_lines: list[str] | None = None,
) -> list[tuple[int, int]]:
    """Return `(start, end)` line spans of `## ...Conclusion...` sections, if any."""
    ranges: list[tuple[int, int]] = []
    n = len(tagged)
    if visible_lines is None:
        raw_lines = [line for line, _ in tagged]
        visible_lines, _ = fences.visible_structure_for_anchors(raw_lines, tagged)
    idx = 0
    while idx < n:
        _, is_fenced = tagged[idx]
        if is_fenced:
            idx += 1
            continue
        vis = visible_lines[idx]
        mh = _ATX_HEADING_RE.match(vis)
        if mh and len(mh.group(1)) <= 2 and "conclusion" in mh.group(2).lower():
            level = len(mh.group(1))
            end = n
            for j in range(idx + 1, n):
                if tagged[j][1]:
                    continue
                mh_j = _ATX_HEADING_RE.match(visible_lines[j])
                if mh_j and len(mh_j.group(1)) <= level:
                    end = j
                    break
            ranges.append((idx + 1, end))
            idx = end
            continue
        idx += 1
    return ranges


def _index_in_ranges(idx: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= idx < end for start, end in ranges)


def extract_claim_section(
    report_path: Path,
    claim: Claim,
    *,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> tuple[str | None, str | None]:
    """Extract a claim's prose block via `<!-- claim:<id> -->` or conclusion-scoped number."""
    text, method, _ = _extract_claim_section_located(report_path, claim, report_cache=report_cache)
    return text, method


def _extract_claim_section_from_tagged(
    tagged: list[tuple[str, bool]],
    claim: Claim,
    *,
    visible_lines: list[str] | None = None,
    live_anchors: list[list[str]] | None = None,
) -> tuple[str | None, str | None, int | None, int | None]:
    """Extract ``(section_text, anchor_method, resolved_line_idx, start_line_idx)``
    from pre-tagged ``(line, is_fenced)`` tuples using CommonMark visibility."""
    raw_lines = [line for line, _ in tagged]
    if visible_lines is None or live_anchors is None:
        vis, live_comments = fences.visible_structure_for_anchors(raw_lines, tagged)
        visible_lines = vis
        live_anchors = _live_anchors_by_line(live_comments)

    target_anchors = {claim.id}
    if claim.section:
        target_anchors.add(claim.section)
    anchor_hits: list[tuple[int, str]] = []
    for idx, anc_ids in enumerate(live_anchors):
        for aid in anc_ids:
            if aid in target_anchors:
                anchor_hits.append((idx, aid))

    if len(anchor_hits) > 1:
        return None, "ambiguous_anchor", None, None
    if len(anchor_hits) == 1:
        idx, anchor_id = anchor_hits[0]
        vis_line = visible_lines[idx]
        start_idx = idx
        anchor_level = 2
        scan_start = idx + 1
        is_list_anchor = False
        mh_self = _ATX_HEADING_RE.match(vis_line)
        if mh_self:
            anchor_level = len(mh_self.group(1))
        elif _NUM_LIST_RE.match(vis_line):
            is_list_anchor = True
        else:
            next_heading: tuple[int, int] | None = None
            next_list_idx: int | None = None
            for k in range(idx + 1, len(tagged)):
                if tagged[k][1]:
                    break
                if live_anchors[k]:
                    break
                vis_k = visible_lines[k]
                if not vis_k.strip():
                    continue
                mh_next = _ATX_HEADING_RE.match(vis_k)
                if mh_next:
                    next_heading = (k, len(mh_next.group(1)))
                elif _NUM_LIST_RE.match(vis_k):
                    next_list_idx = k
                break

            prev_heading: tuple[int, int] | None = None
            for p in range(idx - 1, -1, -1):
                if tagged[p][1]:
                    break
                if live_anchors[p]:
                    break
                vis_p = visible_lines[p]
                if not vis_p.strip():
                    continue
                mh_prev = _ATX_HEADING_RE.match(vis_p)
                if mh_prev:
                    prev_level = len(mh_prev.group(1))
                    # Ignore enclosing section containers like `## Conclusions` when checking trailing placement.
                    if not (prev_level <= 2 and "conclusion" in mh_prev.group(2).lower()):
                        prev_heading = (p, prev_level)
                break

            if prev_heading is not None and (next_heading is not None or next_list_idx is not None):
                return None, "ambiguous_anchor_placement", None, None
            if next_heading is not None:
                next_idx, next_level = next_heading
                anchor_level = next_level
                scan_start = next_idx + 1
            elif next_list_idx is not None:
                is_list_anchor = True
                scan_start = next_list_idx + 1
            elif prev_heading is not None:
                prev_idx, prev_level = prev_heading
                start_idx = prev_idx
                anchor_level = prev_level
        end = len(tagged)
        for j in range(scan_start, len(tagged)):
            if tagged[j][1]:
                continue
            if live_anchors[j]:
                end = j
                break
            vis_j = visible_lines[j]
            if is_list_anchor:
                if _NUM_LIST_RE.match(vis_j) or _ATX_HEADING_RE.match(vis_j) or vis_j.strip() == "---":
                    end = j
                    break
            else:
                mh_j = _ATX_HEADING_RE.match(vis_j)
                if mh_j and len(mh_j.group(1)) <= anchor_level:
                    end = j
                    break
        return "\n".join(raw_lines[start_idx:end]).strip(), f"anchor:{anchor_id}", idx, start_idx

    sec_num: str | None = None
    if claim.section and claim.section.strip().isdigit():
        sec_num = claim.section.strip()
    elif not claim.section:
        m_id = re.fullmatch(r"[A-Za-z]+(\d+)", claim.id)
        if m_id:
            sec_num = m_id.group(1)

    if sec_num is not None:
        conc_ranges = _conclusion_section_ranges(tagged, visible_lines=visible_lines)
        if not conc_ranges:
            has_h2_sections = any(
                not tagged[i][1]
                and (mh := _ATX_HEADING_RE.match(visible_lines[i])) is not None
                and len(mh.group(1)) == 2
                for i in range(len(tagged))
            )
            if has_h2_sections:
                return None, "unscoped_numbered_section", None, None
            search_ranges = [(0, len(tagged))]
        else:
            search_ranges = conc_ranges

        heading_matches: list[tuple[int, int]] = []
        for start, stop in search_ranges:
            for idx in range(start, stop):
                if tagged[idx][1]:
                    continue
                mh = _NUM_HEADING_RE.match(visible_lines[idx])
                if mh and mh.group(2) == sec_num:
                    heading_matches.append((idx, len(mh.group(1))))
        if len(heading_matches) > 1:
            return None, "ambiguous_heading_num", None, None
        if len(heading_matches) == 1:
            idx, level = heading_matches[0]
            end = len(tagged)
            for j in range(idx + 1, len(tagged)):
                if tagged[j][1]:
                    continue
                mh_j = _ATX_HEADING_RE.match(visible_lines[j])
                if mh_j and len(mh_j.group(1)) <= level:
                    end = j
                    break
            return "\n".join(raw_lines[idx:end]).strip(), f"heading_num:{sec_num}", idx, idx

        list_matches: list[int] = []
        for start, stop in search_ranges:
            for idx in range(start, stop):
                if tagged[idx][1]:
                    continue
                ml = _NUM_LIST_RE.match(visible_lines[idx])
                if ml and ml.group(1) == sec_num:
                    list_matches.append(idx)
        if len(list_matches) > 1:
            return None, "ambiguous_list_num", None, None
        if len(list_matches) == 1:
            idx = list_matches[0]
            end = len(tagged)
            for j in range(idx + 1, len(tagged)):
                if tagged[j][1]:
                    continue
                vis_j = visible_lines[j]
                if _NUM_LIST_RE.match(vis_j) or _ATX_HEADING_RE.match(vis_j) or vis_j.strip() == "---":
                    end = j
                    break
            return "\n".join(raw_lines[idx:end]).strip(), f"list_num:{sec_num}", idx, idx

    return None, None, None, None


def extract_claim_section_from_text(
    text: str,
    claim: Claim,
) -> tuple[str | None, str | None, int | None, bool]:
    """Extract ``(section_text, anchor_method, start_line_1based, has_any_claim_anchor)``
    from already-read Markdown *text* without re-reading disk.

    Raises ``ClaimLedgerError`` if *text* contains an unclosed code fence.
    """
    raw_lines = text.splitlines()
    unclosed = fences.unclosed_fence_line(raw_lines)
    if unclosed is not None:
        raise ClaimLedgerError(f"Unclosed code fence at line {unclosed}")
    tagged = list(fences.mark_fenced(raw_lines))
    visible_lines, live_comments = fences.visible_structure_for_anchors(raw_lines, tagged)
    live_anchors = _live_anchors_by_line(live_comments)
    has_any_anchor = any(bool(a) for a in live_anchors)
    sec_text, method, _resolved, start_idx = _extract_claim_section_from_tagged(
        tagged, claim, visible_lines=visible_lines, live_anchors=live_anchors
    )
    if sec_text is not None and start_idx is not None:
        # Dedent common indentation when a claim anchor lives inside an indented list continuation
        # (reconstruct from raw lines before `.strip()` so line 0 and following lines share indent).
        import textwrap

        raw_slice_lines = raw_lines[start_idx : start_idx + len(sec_text.splitlines())]
        if raw_slice_lines and raw_slice_lines[0][:1] in (" ", "\t"):
            sec_text = textwrap.dedent("\n".join(raw_slice_lines)).strip()
    return sec_text, method, (start_idx + 1 if start_idx is not None else None), has_any_anchor


def _extract_claim_section_located(
    report_path: Path,
    claim: Claim,
    *,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> tuple[str | None, str | None, int | None]:
    """Extract `(section_text, anchor_method, resolved_line_index)` for a claim."""
    tagged = _load_tagged_report(report_path, report_cache)
    if tagged is None:
        return None, None, None
    sec_text, method, resolved, _start_idx = _extract_claim_section_from_tagged(tagged, claim)
    return sec_text, method, resolved


def scan_report_conclusions(
    report_path: Path,
    *,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
) -> list[tuple[str, set[int]]]:
    """Return `(canonical_label, line_indices)` for every anchored or numbered conclusion in `report_path`."""
    tagged = _load_tagged_report(report_path, report_cache)
    if tagged is None:
        return []

    raw_lines = [line for line, _ in tagged]
    visible_lines, live_comments = fences.visible_structure_for_anchors(raw_lines, tagged)
    live_anchors = _live_anchors_by_line(live_comments)

    conc_ranges = _conclusion_section_ranges(tagged, visible_lines=visible_lines)
    if conc_ranges:
        search_ranges = conc_ranges
    else:
        has_h2_sections = any(
            not tagged[i][1]
            and (mh := _ATX_HEADING_RE.match(visible_lines[i])) is not None
            and len(mh.group(1)) == 2
            for i in range(len(tagged))
        )
        search_ranges = [] if has_h2_sections else [(0, len(tagged))]
    entries: list[tuple[str, set[int]]] = []
    consumed_numbered_lines: set[int] = set()

    # 1. Collect all live HTML anchors and pair each with its exact line and any paired numbered heading/list line.
    for idx, anc_ids in enumerate(live_anchors):
        if not anc_ids:
            continue
        vis_line = visible_lines[idx]
        for anchor_id in anc_ids:
            loc_lines = {idx}
            paired = False
            if _NUM_HEADING_RE.match(vis_line) or _NUM_LIST_RE.match(vis_line):
                consumed_numbered_lines.add(idx)
                paired = True
            else:
                for k in range(idx + 1, len(tagged)):
                    if tagged[k][1] or live_anchors[k]:
                        break
                    vis_k = visible_lines[k]
                    if not vis_k.strip():
                        continue
                    if _NUM_HEADING_RE.match(vis_k) or _NUM_LIST_RE.match(vis_k):
                        loc_lines.add(k)
                        consumed_numbered_lines.add(k)
                        paired = True
                    break
                if not paired:
                    for p in range(idx - 1, -1, -1):
                        if tagged[p][1] or live_anchors[p]:
                            break
                        vis_p = visible_lines[p]
                        if not vis_p.strip():
                            continue
                        if _NUM_HEADING_RE.match(vis_p):
                            loc_lines.add(p)
                            consumed_numbered_lines.add(p)
                        break
            entries.append((anchor_id, loc_lines))

    # 2. Collect unanchored numbered headings and numbered list conclusions per conclusion section.
    for start, stop in search_ranges:
        sec_headings: list[tuple[str, set[int]]] = []
        sec_lists: list[tuple[str, set[int]]] = []
        for idx in range(start, stop):
            if idx in consumed_numbered_lines or tagged[idx][1]:
                continue
            vis_line = visible_lines[idx]
            mh = _NUM_HEADING_RE.match(vis_line)
            if mh:
                sec_headings.append((mh.group(2), {idx}))
                continue
            if conc_ranges:
                ml = _NUM_LIST_RE.match(vis_line)
                if ml:
                    sec_lists.append((ml.group(1), {idx}))
        entries.extend(sec_headings if sec_headings else sec_lists)
    return entries



def _strip_blockquote_prefix(line: str) -> tuple[int, str]:
    """Strip leading CommonMark blockquote markers and return ``(depth, inner)``."""
    depth = 0
    rest = line
    while True:
        m = _BQ_PREFIX_RE.match(rest)
        if not m:
            break
        depth += 1
        rest = rest[m.end():]
    return depth, rest


def _is_gfm_table_delimiter(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    inner = stripped
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    cells = [c.strip() for c in inner.split("|")]
    return bool(cells) and all(_TABLE_DELIM_CELL_RE.fullmatch(c) for c in cells)


def _has_pipe_outside_parens(line: str) -> bool:
    """Return True if *line* contains a ``|`` outside balanced parentheses (ignoring inline ``P(Y | X)``)."""
    depth = 0
    for ch in line:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "|" and depth == 0:
            return True
    return False


def _mark_gfm_table_lines(tagged_lines: list[tuple[str, bool]]) -> set[int]:
    """Identify unfenced table-like lines fail-closed: all delimiter-anchored GFM tables
    (including blockquote tables, ``#Cell`` rows, and pipe-free single-cell body rows) plus
    any unfenced line containing ``|`` outside parentheses (ignoring prose like ``P(Y | X)``)."""
    table_lines: set[int] = set()
    n = len(tagged_lines)
    idx = 0
    while idx < n:
        line, is_fenced = tagged_lines[idx]
        if is_fenced:
            idx += 1
            continue
        bq_depth, inner = _strip_blockquote_prefix(line)
        if _has_pipe_outside_parens(inner):
            table_lines.add(idx)
        if idx > 0 and _is_gfm_table_delimiter(inner) and not tagged_lines[idx - 1][1]:
            prev_bq, prev_inner = _strip_blockquote_prefix(tagged_lines[idx - 1][0])
            if prev_bq == bq_depth and "|" in prev_inner and prev_inner.strip():
                table_lines.add(idx - 1)
                table_lines.add(idx)
                j = idx + 1
                while j < n:
                    row, row_fenced = tagged_lines[j]
                    if row_fenced:
                        break
                    row_bq, row_inner = _strip_blockquote_prefix(row)
                    row_stripped = row_inner.strip()
                    if (
                        row_bq != bq_depth
                        or not row_stripped
                        or _BLOCK_ATX_HEADING_RE.match(row_stripped)
                        or _THEMATIC_BREAK_RE.fullmatch(row_stripped)
                        or _LIST_ITEM_RE.match(row_stripped)
                    ):
                        break
                    table_lines.add(j)
                    j += 1
                idx = j
                continue
        idx += 1
    return table_lines
