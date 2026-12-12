#!/usr/bin/env python3
"""CommonMark 4.5 fenced-code-block tracking, shared across Mycelium scripts.

Several call sites need to know whether a line sits inside a fenced code block:

- `validate_structure.py`, which must not mistake a heading inside a documented
  example for a real knowledge entry,
- the entry parsers (`generate_index.py`, `detect_recurrence.py`,
  `recall_lessons.py`, `crystallize_findings.py`,
  `knowledge_map/extract_entries.py`, `knowledge_map/extract_logs.py`), which
  must not count or split on such a heading either (via `mark_fenced`), and
- `finalize_session_log.py`, which must not strip a machine-shaped footer that a
  human deliberately wrote inside a fence.

The first and last each grew their own copy of this logic and drifted apart,
which produced a run of defects: a four-backtick fence closed by its own inner
three-backtick line, a fence opened on a list marker's line going unrecognized
so its closer became a phantom opener, blockquoted fences that could never
close, and tab offsets measured in characters rather than columns. This module is the single
implementation; every call site delegates to it.

Container tracking is still not a full Markdown parser -- nested containers with
irregular indentation can defeat it. Callers must therefore treat a fence left
open at end of input as a reportable condition rather than a clean parse; see
`unclosed_fence_line`.
"""

from __future__ import annotations

import re
from typing import Iterable, Iterator, NamedTuple

# An opening fence may sit up to three spaces in, optionally behind a run of
# list-item or blockquote markers ("- ```markdown", "> ```", "1. ```").
_FENCE_OPEN_RE = re.compile(
    r"^(?P<prefix> {0,3}(?:(?:[-+*]|\d{1,9}[.)])[ \t]+|>[ \t]?)*)"
    r"(?P<marker>```+|~~~+)(?P<info>.*)$"
)

# A closing fence carries only whitespace and blockquote continuations before
# its marker: a list marker would begin a new block, not continue this one.
_FENCE_CLOSE_RE = re.compile(
    r"^(?P<prefix>[ \t>]*)(?P<marker>```+|~~~+)(?P<info>.*)$"
)

# How far past the opener's marker column a closer may still sit (CommonMark
# allows three spaces of indentation relative to the container).
CLOSE_SLACK = 3

# Markdown expands a tab to the next four-column stop, so offsets have to be
# measured in columns: a leading tab puts a marker at column 4 (fenced content),
# not column 1.
TAB_STOP = 4


class Fence(NamedTuple):
    """An open fenced code block."""

    marker: str
    """The run of backticks or tildes that opened it."""

    column: int
    """Visual column where the marker begins; bounds a matching closer."""

    quote_depth: int
    """Blockquote continuations in its prefix; a closer must match exactly."""


def visual_column(prefix: str) -> int:
    """Column at which `prefix` ends, with tabs expanded to Markdown tab stops."""
    column = 0
    for character in prefix:
        if character == "\t":
            column += TAB_STOP - (column % TAB_STOP)
        else:
            column += 1
    return column


def opening_fence(line: str) -> Fence | None:
    """Return the `Fence` this line opens, or None if it opens none.

    A backtick fence's info string may not contain backticks; such a line is
    ordinary content rather than a fence (CommonMark 4.5).
    """
    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    marker = match.group("marker")
    if marker[0] == "`" and "`" in match.group("info"):
        return None
    prefix = match.group("prefix")
    return Fence(marker, visual_column(prefix), prefix.count(">"))


def closes(line: str, fence: Fence) -> bool:
    """True when `line` closes `fence`.

    Requires the same fence character, a run at least as long as the opener's,
    nothing but whitespace after the marker, the opener's blockquote depth, and a
    marker column no more than `CLOSE_SLACK` past the opener's. Anything further
    indented -- including via a tab, which reaches column 4 -- is fenced content.
    """
    match = _FENCE_CLOSE_RE.match(line)
    if match is None:
        return False
    marker = match.group("marker")
    prefix = match.group("prefix")
    return (
        marker[0] == fence.marker[0]
        and len(marker) >= len(fence.marker)
        and not match.group("info").strip()
        and prefix.count(">") == fence.quote_depth
        and visual_column(prefix) <= fence.column + CLOSE_SLACK
    )


def mark_fenced(lines: Iterable[str]) -> Iterator[tuple[str, bool]]:
    """Yield each line unchanged, paired with whether it belongs to a fence.

    Opening and closing fence lines count as fenced along with their content,
    so a caller looking for structure (headings, tag lines) only has to act on
    lines paired with False. Trailing line endings are ignored for matching.
    A fence left open marks the rest of the input as fenced; callers that need
    to surface that use `unclosed_fence_line`.
    """
    fence: Fence | None = None
    for line in lines:
        bare = line.rstrip("\r\n")
        if fence is not None:
            if closes(bare, fence):
                fence = None
            yield line, True
            continue
        fence = opening_fence(bare)
        yield line, fence is not None


def unclosed_fence_line(lines: Iterable[str]) -> int | None:
    """1-based line number of a fence left open at end of input, if any.

    Container tracking here is deliberately incomplete, so callers must surface
    this instead of treating a scan that ended inside a fence as clean: whatever
    followed the opener was never examined.
    """
    fence: Fence | None = None
    opened_at: int | None = None
    for lineno, line in enumerate(lines, start=1):
        if fence is not None:
            if closes(line, fence):
                fence, opened_at = None, None
            continue
        opened = opening_fence(line)
        if opened is not None:
            fence, opened_at = opened, lineno
    return opened_at


def visible_lines(lines: Iterable[str]) -> Iterator[tuple[int, str, int]]:
    """Yield (line number, text, indent column) for lines a reader sees.

    Lines inside fenced code blocks (and the fence delimiters) and inside HTML
    comments are skipped; inline comments are removed from the text. The
    indent column is the visual column of the leading whitespace: four or
    more marks an indented code block, which callers that look for fields
    should skip. One shared reader keeps every consumer of a field choosing
    the same line.
    """
    fence: Fence | None = None
    in_comment = False
    for lineno, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if fence is not None:
            if closes(line, fence):
                fence = None
            continue
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        opened = opening_fence(line)
        if opened is not None:
            fence = opened
            continue
        text = re.sub(r"<!--.*?-->", "", line)
        if "<!--" in text:
            in_comment = True
            text = text[: text.index("<!--")]
        indent = text[: len(text) - len(text.lstrip(" \t"))]
        yield lineno, text, visual_column(indent)


# ---------------------------------------------------------------------------
# Shared linear-time CommonMark block & inline-code visibility helpers
# ---------------------------------------------------------------------------

_BLOCK_ATX_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]|$)")
_THEMATIC_BREAK_RE = re.compile(
    r"^[ ]{0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$"
)
_SETEXT_UNDERLINE_RE = re.compile(r"^[ ]{0,3}(?:=+|-+)[ \t]*$")
_LIST_ITEM_RE = re.compile(r"^[ ]{0,3}(?:[-+*]|\d{1,9}[.)])(?:[ \t]+|$)")
_GFM_TABLE_DELIM_RE = re.compile(
    r"^[ ]{0,3}\|?(?:[ \t]*:?-{1,}:?[ \t]*\|)+[ \t]*:?-{1,}:?[ \t]*\|?[ \t]*$"
)
_GFM_TABLE_SINGLE_COL_DELIM_RE = re.compile(r"^[ ]{0,3}\|[ \t]*:?-{1,}:?[ \t]*\|?[ \t]*$")
_BLOCK_HTML_START_RE = re.compile(
    r"^[ ]{0,3}(?:<!--|</?(?:address|article|aside|base|basefont|blockquote|body|"
    r"caption|center|col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|"
    r"figure|footer|form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|"
    r"link|main|menu|menuitem|nav|noframes|ol|optgroup|option|p|param|pre|script|"
    r"search|section|style|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul)"
    r"(?:[ \t/>]|$))",
    re.IGNORECASE,
)


def _strip_bq(line: str) -> tuple[int, str]:
    """Return ``(blockquote_depth, inner_text)`` for a CommonMark line."""
    depth = 0
    rest = line
    while True:
        stripped = rest.lstrip(" ")
        leading_spaces = len(rest) - len(stripped)
        if leading_spaces <= 3 and stripped.startswith(">"):
            depth += 1
            after = stripped[1:]
            if after.startswith((" ", "\t")):
                after = after[1:]
            rest = after
        else:
            break
    return depth, rest


def _gfm_table_line_flags(bare_lines: list[str], tagged: list[tuple[str, bool]]) -> list[bool]:
    """Identify GFM pipe-table lines in O(N) so ordinary `|` in prose never splits blocks."""
    n = len(bare_lines)
    flags = [False] * n
    i = 1
    while i < n:
        _, fenced_cur = tagged[i]
        _, fenced_prev = tagged[i - 1]
        if fenced_cur or fenced_prev:
            i += 1
            continue
        cur_depth, cur_inner = _strip_bq(bare_lines[i])
        prev_depth, prev_inner = _strip_bq(bare_lines[i - 1])
        if (
            cur_depth == prev_depth
            and "|" in prev_inner
            and prev_inner.strip()
            and not _BLOCK_ATX_HEADING_RE.match(prev_inner)
            and not _THEMATIC_BREAK_RE.match(prev_inner)
            and (
                _GFM_TABLE_DELIM_RE.match(cur_inner) is not None
                or _GFM_TABLE_SINGLE_COL_DELIM_RE.match(cur_inner) is not None
            )
        ):
            flags[i - 1] = True
            flags[i] = True
            j = i + 1
            while j < n:
                if tagged[j][1]:
                    break
                j_depth, j_inner = _strip_bq(bare_lines[j])
                if (
                    j_depth != cur_depth
                    or not j_inner.strip()
                    or _BLOCK_ATX_HEADING_RE.match(j_inner)
                    or _THEMATIC_BREAK_RE.match(j_inner)
                    or _LIST_ITEM_RE.match(j_inner)
                    or _BLOCK_HTML_START_RE.match(j_inner)
                ):
                    break
                flags[j] = True
                j += 1
            i = j
            continue
        i += 1
    return flags


def _indented_code_line_flags(
    bare_lines: list[str],
    tagged: list[tuple[str, bool]],
) -> list[bool]:
    """Identify CommonMark 4.4 indented code block lines (4+ visual columns outside paragraphs)."""
    n = len(bare_lines)
    flags = [False] * n
    in_para = False
    in_indented = False
    list_indent_col: int | None = None
    cur_bq_depth = 0
    for idx in range(n):
        if tagged[idx][1]:
            in_para = False
            in_indented = False
            list_indent_col = None
            cur_bq_depth = 0
            continue
        bq_depth, inner = _strip_bq(bare_lines[idx])
        if bq_depth != cur_bq_depth:
            in_para = False
            in_indented = False
            list_indent_col = None
            cur_bq_depth = bq_depth
        if not inner.strip():
            in_para = False
            continue
        lead_ws = inner[: len(inner) - len(inner.lstrip(" \t"))]
        col = visual_column(lead_ws)
        threshold = 4 if list_indent_col is None else list_indent_col + 4
        if in_indented:
            if col >= threshold:
                flags[idx] = True
                continue
            in_indented = False
        if not in_para and col >= threshold:
            flags[idx] = True
            in_indented = True
            continue
        m_list = _LIST_ITEM_RE.match(inner)
        if m_list:
            list_indent_col = visual_column(m_list.group(0))
            in_para = True
            continue
        if (
            _BLOCK_ATX_HEADING_RE.match(inner)
            or _THEMATIC_BREAK_RE.match(inner)
            or _BLOCK_HTML_START_RE.match(inner)
        ):
            in_para = False
            list_indent_col = None
            continue
        if list_indent_col is not None and col < list_indent_col:
            list_indent_col = None
        in_para = True
    return flags


def _split_gfm_table_cells(line_full: str, line_offset: int) -> list[tuple[int, int]]:
    """Split a GFM table row into per-cell character ranges on unescaped ``|``."""
    cells: list[tuple[int, int]] = []
    cur = 0
    i = 0
    n = len(line_full)
    while i < n:
        ch = line_full[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "|":
            if i > cur:
                cells.append((line_offset + cur, line_offset + i))
            cur = i + 1
        i += 1
    if cur < n:
        cells.append((line_offset + cur, line_offset + n))
    return cells or [(line_offset, line_offset + n)]


def is_type2_html_comment_start(text: str, line_start: int, pos: int) -> bool:
    """Return True if ``text[line_start:pos]`` has only blockquote markers and <=3 spaces (O(1) fail-fast)."""
    p = line_start
    while p < pos:
        spaces = 0
        while p < pos and text[p] == " " and spaces < 3:
            p += 1
            spaces += 1
        if p == pos:
            return True
        if text[p] == ">":
            p += 1
            if p < pos and text[p] in (" ", "\t"):
                p += 1
            continue
        return False
    return True


def split_unfenced_blocks(
    lines_keep: list[str],
    tagged: list[tuple[str, bool]],
    *,
    indented_flags: list[bool] | None = None,
) -> list[tuple[int, int, bool]]:
    """Partition unfenced, non-indented-code Markdown lines into CommonMark leaf-block / table-cell ranges.

    Returns ``[(start_char, end_char, fence_before), ...]`` in strictly O(N) time.
    GFM table rows are split into individual cells on unescaped ``|`` so inline code
    spans and markers never cross cell boundaries. Indented code blocks (4+ columns
    outside paragraphs) and fenced code blocks are excluded.
    """
    bare_lines = [ln.rstrip("\r\n") for ln in lines_keep]
    if indented_flags is None:
        indented_flags = _indented_code_line_flags(bare_lines, tagged)
    table_flags = _gfm_table_line_flags(bare_lines, tagged)
    blocks: list[tuple[int, int, bool]] = []
    cur_start: int | None = None
    cur_end = 0
    cur_bq_depth = 0
    saw_fence_gap = False
    offset = 0

    def _flush() -> None:
        nonlocal cur_start, cur_end, saw_fence_gap
        if cur_start is not None:
            blocks.append((cur_start, cur_end, saw_fence_gap))
            cur_start = None
            saw_fence_gap = False

    for idx, (ln_full, (_, is_fenced)) in enumerate(zip(lines_keep, tagged)):
        ln_end = offset + len(ln_full)
        bare = bare_lines[idx]
        if is_fenced:
            _flush()
            saw_fence_gap = True
            cur_bq_depth = 0
            offset = ln_end
            continue

        if indented_flags[idx]:
            _flush()
            cur_bq_depth = 0
            offset = ln_end
            continue

        bq_depth, inner = _strip_bq(bare)
        if not inner.strip():
            _flush()
            cur_bq_depth = bq_depth
            offset = ln_end
            continue

        if table_flags[idx]:
            _flush()
            first_cell = True
            for c_start, c_end in _split_gfm_table_cells(ln_full, offset):
                blocks.append((c_start, c_end, saw_fence_gap if first_cell else False))
                first_cell = False
            saw_fence_gap = False
            cur_bq_depth = bq_depth
            offset = ln_end
            continue

        if (
            _BLOCK_ATX_HEADING_RE.match(inner)
            or _THEMATIC_BREAK_RE.match(inner)
            or _SETEXT_UNDERLINE_RE.match(inner)
        ):
            _flush()
            blocks.append((offset, ln_end, saw_fence_gap))
            saw_fence_gap = False
            cur_bq_depth = bq_depth
            offset = ln_end
            continue

        starts_new = (
            (cur_start is not None and bq_depth != cur_bq_depth)
            or bool(_LIST_ITEM_RE.match(inner))
            or bool(_BLOCK_HTML_START_RE.match(inner))
        )
        if starts_new:
            _flush()
            cur_start = offset
            cur_end = ln_end
            cur_bq_depth = bq_depth
            offset = ln_end
            continue

        if cur_start is None:
            cur_start = offset
            cur_bq_depth = bq_depth
        cur_end = ln_end
        offset = ln_end

    _flush()
    return blocks


def index_backtick_runs(
    text: str, start: int, end: int
) -> tuple[list[tuple[int, int]], dict[int, list[int]], dict[int, int]]:
    """Pre-index backtick runs in ``text[start:end]`` in O(end - start) for O(1) amortized matching."""
    runs: list[tuple[int, int]] = []
    runs_by_len: dict[int, list[int]] = {}
    pos = start
    while pos < end:
        if text[pos] == "`":
            j = pos + 1
            while j < end and text[j] == "`":
                j += 1
            r_idx = len(runs)
            runs.append((pos, j))
            runs_by_len.setdefault(j - pos, []).append(r_idx)
            pos = j
        else:
            pos += 1
    cursors: dict[int, int] = {rlen: 0 for rlen in runs_by_len}
    return runs, runs_by_len, cursors


def inline_code_spans_in_slice(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Return CommonMark inline code spans ``[(span_start, span_end), ...]`` inside ``text[start:end]``."""
    runs, runs_by_len, cursors = index_backtick_runs(text, start, end)
    if not runs:
        return []
    spans: list[tuple[int, int]] = []
    run_ptr = 0
    n_runs = len(runs)
    i = start
    while i < end:
        ch = text[i]
        if ch == "\\" and i + 1 < end and text[i + 1] in ("\\", "`"):
            i += 2
            continue
        if ch == "`":
            while run_ptr < n_runs and runs[run_ptr][0] < i:
                run_ptr += 1
            if run_ptr >= n_runs or runs[run_ptr][0] != i:
                i += 1
                continue
            r_start, r_end = runs[run_ptr]
            r_len = r_end - r_start
            idxs = runs_by_len[r_len]
            c = cursors[r_len]
            while c < len(idxs) and idxs[c] <= run_ptr:
                c += 1
            cursors[r_len] = c
            if c < len(idxs):
                close_r = runs[idxs[c]]
                spans.append((r_start, close_r[1]))
                cursors[r_len] = c + 1
                i = close_r[1]
            else:
                i = r_end
            continue
        i += 1
    return spans


def visible_structure_for_anchors(
    raw_lines: list[str],
    tagged: list[tuple[str, bool]],
) -> tuple[list[str], list[list[str]]]:
    """Compute strictly O(N) live Markdown visibility for claim anchor & heading extraction.

    Returns ``(visible_lines, live_comments_by_line)`` where:
    - ``visible_lines[i]`` masks fenced blocks, indented code blocks, and HTML
      comments with spaces, and masks inline code spans with ``'_'`` (so code-only
      content lines remain non-blank prose while anchor/heading examples inside
      backticks are hidden).
    - ``live_comments_by_line[i]`` lists the raw interior text of every live
      ``<!-- ... -->`` comment opening on 0-based line ``i`` (respecting left-to-right
      CommonMark precedence between inline code spans and HTML comments).
    """
    import bisect

    n = len(raw_lines)
    if n == 0:
        return [], []
    lines_keep = [ln + "\n" for ln in raw_lines]
    text = "".join(lines_keep)
    line_starts: list[int] = [0] * n
    off = 0
    for idx, ln in enumerate(lines_keep):
        line_starts[idx] = off
        off += len(ln)

    indented_flags = _indented_code_line_flags(raw_lines, tagged)
    blocks = split_unfenced_blocks(lines_keep, tagged, indented_flags=indented_flags)
    n_blocks = len(blocks)
    next_fence_char: list[int] = [len(text)] * n_blocks
    cur_fence = len(text)
    for b_idx in range(n_blocks - 1, -1, -1):
        next_fence_char[b_idx] = cur_fence
        if blocks[b_idx][2]:
            cur_fence = blocks[b_idx][0]

    close_positions: list[int] = []
    cp = 0
    while True:
        idx_c = text.find("-->", cp)
        if idx_c < 0:
            break
        close_positions.append(idx_c)
        cp = idx_c + 3

    chars = list(text)
    for idx in range(n):
        if tagged[idx][1] or indented_flags[idx]:
            s = line_starts[idx]
            e = s + len(raw_lines[idx])
            for p in range(s, e):
                chars[p] = " "

    def _mask_range(s: int, e: int, fill: str = " ") -> None:
        for p in range(s, e):
            if chars[p] != "\n":
                chars[p] = fill

    live_comments_by_line: list[list[str]] = [[] for _ in range(n)]
    comment_skip_until = 0
    line_ptr = 0

    for b_idx, (b_start, b_end, _fence_before) in enumerate(blocks):
        if b_end <= comment_skip_until:
            _mask_range(b_start, b_end, " ")
            continue
        scan_start = max(b_start, comment_skip_until)
        if scan_start > b_start:
            _mask_range(b_start, scan_start, " ")

        runs, runs_by_len, cursors = index_backtick_runs(text, scan_start, b_end)
        run_ptr = 0
        n_runs = len(runs)
        i = scan_start
        while i < b_end:
            while line_ptr + 1 < n and line_starts[line_ptr + 1] <= i:
                line_ptr += 1
            ch = text[i]
            if ch == "\\" and i + 1 < b_end and text[i + 1] in ("\\", "`"):
                i += 2
                continue
            if ch == "`":
                while run_ptr < n_runs and runs[run_ptr][0] < i:
                    run_ptr += 1
                if run_ptr < n_runs and runs[run_ptr][0] == i:
                    r_start, r_end = runs[run_ptr]
                    r_len = r_end - r_start
                    idxs = runs_by_len[r_len]
                    c = cursors[r_len]
                    while c < len(idxs) and idxs[c] <= run_ptr:
                        c += 1
                    cursors[r_len] = c
                    if c < len(idxs):
                        close_r = runs[idxs[c]]
                        _mask_range(r_start, close_r[1], "_")
                        cursors[r_len] = c + 1
                        i = close_r[1]
                    else:
                        i = r_end
                    continue
                i += 1
                continue
            if ch == "<" and text.startswith("<!--", i):
                if text.startswith("<!-->", i):
                    _mask_range(i, i + 5, " ")
                    i += 5
                    continue
                if text.startswith("<!--->", i):
                    _mask_range(i, i + 6, " ")
                    i += 6
                    continue
                pos_idx = bisect.bisect_left(close_positions, i + 4)
                close_pos = close_positions[pos_idx] if pos_idx < len(close_positions) else -1
                if close_pos >= 0 and close_pos + 3 <= b_end:
                    live_comments_by_line[line_ptr].append(text[i + 4 : close_pos])
                    _mask_range(i, close_pos + 3, " ")
                    i = close_pos + 3
                    continue
                if is_type2_html_comment_start(text, line_starts[line_ptr], i):
                    limit = next_fence_char[b_idx]
                    if close_pos >= 0 and close_pos + 3 <= limit:
                        _mask_range(i, min(b_end, close_pos + 3), " ")
                        comment_skip_until = close_pos + 3
                        i = b_end
                        break
                    _mask_range(i, b_end, " ")
                    comment_skip_until = limit
                    i = b_end
                    break
                i += 4
                continue
            i += 1

    masked_text = "".join(chars)
    visible_lines = masked_text.splitlines()
    if len(visible_lines) < n:
        visible_lines.extend([""] * (n - len(visible_lines)))
    return visible_lines[:n], live_comments_by_line
