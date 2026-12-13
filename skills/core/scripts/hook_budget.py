#!/usr/bin/env python3
"""Shared hook-envelope character budgeting for Mycelium hooks.

Keeps every emitted hook JSON channel (`additionalContext`, `systemMessage`,
etc.) within a configurable character cap via priority-ordered
section shedding rather than per-hook ad-hoc slicing.

Stdlib-only and Python 3.9+ compatible.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Mapping


DEFAULT_CONTEXT_BUDGET = 6000
DEFAULT_SYSTEM_BUDGET = 4000


def trim_lines(text: str, budget: int, suffix_fmt: str) -> str:
    """Trim multi-line text on line boundaries to fit within `budget` chars."""
    if budget <= 0 or len(text) <= budget:
        return text
    lines = text.splitlines()
    kept: list[str] = []
    used = 0
    reserve = len(suffix_fmt.format(omitted=len(text))) + 2
    target = max(120, budget - reserve)
    for line in lines:
        add = len(line) + (1 if kept else 0)
        if kept and used + add > target:
            break
        kept.append(line)
        used += add
    head = "\n".join(kept)
    if len(head) > target:
        head = head[:target].rstrip()
    omitted = max(1, len(text) - len(head))
    candidate = f"{head}\n{suffix_fmt.format(omitted=omitted)}"
    if len(candidate) > budget:
        hard_keep = max(0, budget - len(suffix_fmt.format(omitted=len(text))) - 1)
        head = text[:hard_keep].rstrip()
        omitted = max(1, len(text) - len(head))
        candidate = f"{head}\n{suffix_fmt.format(omitted=omitted)}"
    if len(candidate) > budget:
        return candidate[:budget]
    return candidate if len(candidate) < len(text) else text[:budget]


_LOG_FOOTER = "\n\nFull logs: .living/log/"


def _split_log_piece(text: str) -> list[str]:
    """Split mycelium-health.sh's session-log block into its lines.

    The hook joins the title, header, separator and registry rows with real
    newlines and ends with the footer. A row whose own text holds a
    backslash-n (``C:\\new``) is one line: only real newlines split it.
    """
    head = text.split("\n", 3)
    if len(head) < 4:
        return [text]
    rows = head[3]
    if rows.endswith(_LOG_FOOTER):
        rows = rows[: -len(_LOG_FOOTER)]
    return head[:3] + rows.split("\n")


_SENTENCE_END = re.compile(r"\.\s")
ADVISORY_SEP = "\x1f"
# Within one advisory entry, separates the directive from its compact form.
ADVISORY_SHORT_SEP = "\x1e"


def shorten_advisory(piece: str) -> str:
    """Cut a fixed advisory directive to its first sentence plus a marker."""
    match = _SENTENCE_END.search(piece)
    if not match:
        return piece
    short = piece[: match.start() + 1] + " [details omitted to fit the SessionStart budget]"
    return short if len(short) < len(piece) else piece


def budget_channel(
    text: str,
    max_chars: int,
    *,
    marker: str = "\n... [trimmed]",
    middle: bool = False,
) -> str:
    """Enforce a hard `max_chars` ceiling on one emitted hook channel."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars <= len(marker) + 16:
        return text[:max_chars]
    keep = max_chars - len(marker)
    if middle:
        head_len = keep // 2
        tail_len = keep - head_len
        out = text[:head_len].rstrip() + marker + text[-tail_len:].lstrip()
        return out[:max_chars] if len(out) > max_chars else out
    out = text[:keep].rstrip() + marker
    return out[:max_chars] if len(out) > max_chars else out


def budget_session_start(
    messages: str,
    system_message: str = "",
    *,
    findings_idx: str = "",
    map_piece: str = "",
    log_piece: str = "",
    handoff_piece: str = "",
    advisory_pieces: tuple[str, ...] | list[str] = (),
    advisory_short_forms: Mapping[str, str] | None = None,
    max_context_chars: int = DEFAULT_CONTEXT_BUDGET,
    max_system_chars: int = DEFAULT_SYSTEM_BUDGET,
) -> tuple[str, str]:
    """Priority-budget SessionStart `additionalContext` and `systemMessage`."""
    if max_context_chars > 0 and len(messages) > max_context_chars:
        if findings_idx and findings_idx in messages:
            excess = len(messages) - max_context_chars
            budget = max(450, min(800, len(findings_idx) - excess))
            trimmed = trim_lines(
                findings_idx,
                budget,
                "... [trimmed — {omitted} chars omitted; read the parent project's .living/findings/INDEX.md]",
            )
            if len(trimmed) < len(findings_idx):
                messages = messages.replace(findings_idx, trimmed, 1)

        if len(messages) > max_context_chars and log_piece and log_piece in messages:
            # See _split_log_piece.
            raw_lines = _split_log_piece(log_piece)
            if len(raw_lines) > 1:
                body_lines = raw_lines[3:]
                data_lines = [ln for ln in body_lines if ln.startswith("|")]
                if len(data_lines) > 2:
                    kept_rows = data_lines[-2:]
                    trimmed_log = (
                        "\n".join(raw_lines[:3] + kept_rows)
                        + "\n[trimmed — older rows omitted; full logs: .living/log/]"
                    )
                    if len(trimmed_log) < len(log_piece):
                        messages = messages.replace(log_piece, trimmed_log, 1)

        # The fixed directives (handoff path, knowledge audit, transfer) sit
        # near the head of the context, where the head-keeping hard cut would
        # keep them and drop the summary and map behind. Shorten them,
        # longest first, to their opening sentence (or to the compact form
        # the hook supplied, as for the handoff path, whose later sentences
        # carry rules Stop acceptance depends on) before trimming the map or
        # the handoff, which then shed only what is still over. Older
        # session-log rows (full copies in .living/log/) go before them.
        short_forms = advisory_short_forms or {}
        for piece in sorted(advisory_pieces, key=len, reverse=True):
            if len(messages) <= max_context_chars:
                break
            if piece and piece in messages:
                short = short_forms.get(piece, "")
                if not short or len(short) >= len(piece):
                    short = shorten_advisory(piece)
                messages = messages.replace(piece, short, 1)

        if len(messages) > max_context_chars and map_piece and map_piece in messages:
            candidate_map = map_piece
            if "## By tag" in candidate_map:
                head_part, _, tail_part = candidate_map.partition("## By tag")
                omitted = len(tail_part) + len("## By tag")
                candidate_map = (
                    head_part.rstrip()
                    + f"\n\n... [trimmed — {omitted} chars omitted; read .living/INDEX.md]"
                )
            projected = len(messages) - len(map_piece) + len(candidate_map)
            if projected > max_context_chars:
                excess = projected - max_context_chars
                budget = max(400, min(1800, len(candidate_map) - excess))
                candidate_map = trim_lines(
                    candidate_map,
                    budget,
                    "... [trimmed — {omitted} chars omitted; read .living/INDEX.md]",
                )
            if len(candidate_map) < len(map_piece):
                messages = messages.replace(map_piece, candidate_map, 1)

        if len(messages) > max_context_chars and handoff_piece and handoff_piece in messages:
            excess = len(messages) - max_context_chars
            budget = max(400, len(handoff_piece) - excess)
            if budget < len(handoff_piece):
                trimmed_handoff = budget_channel(
                    handoff_piece,
                    budget,
                    marker="\n... [trimmed — middle omitted] ...\n",
                    middle=True,
                )
                if len(trimmed_handoff) < len(handoff_piece):
                    messages = messages.replace(handoff_piece, trimmed_handoff, 1)

        messages = budget_channel(
            messages,
            max_context_chars,
            marker="\n... [trimmed — read .living/INDEX.md]",
        )

    if max_system_chars > 0 and len(system_message) > max_system_chars:
        if handoff_piece and handoff_piece in system_message:
            excess = len(system_message) - max_system_chars
            budget = max(250, len(handoff_piece) - excess)
            if budget < len(handoff_piece):
                trimmed_handoff = budget_channel(
                    handoff_piece,
                    budget,
                    marker="\n... [trimmed — read last-session.md] ...\n",
                    middle=True,
                )
                if len(trimmed_handoff) < len(handoff_piece):
                    system_message = system_message.replace(handoff_piece, trimmed_handoff, 1)

        system_message = budget_channel(
            system_message,
            max_system_chars,
            marker="\n... [trimmed — read .living/INDEX.md or last-session.md]",
            middle=True,
        )

    return messages, system_message


def main() -> None:
    parser = argparse.ArgumentParser(description="Budget hook output channels.")
    parser.add_argument(
        "--mode",
        choices=["session-start", "channel"],
        default="session-start",
    )
    parser.add_argument("--max-context", type=int, default=DEFAULT_CONTEXT_BUDGET)
    parser.add_argument("--max-system", type=int, default=DEFAULT_SYSTEM_BUDGET)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    # One invalid byte must not disable the cap: decode leniently, and write
    # UTF-8 bytes so the output stays valid whatever the locale.
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if args.mode == "channel":
        out_msg = budget_channel(raw, args.max_context)
        if args.json:
            print(json.dumps({"text": out_msg}))
        else:
            sys.stdout.buffer.write(out_msg.encode("utf-8"))
        return

    parts = raw.split("\0")
    while len(parts) < 7:
        parts.append("")
    messages, system_message, findings_idx, map_piece, log_piece, handoff_piece = parts[:6]
    advisory_pieces: list[str] = []
    advisory_short_forms: dict[str, str] = {}
    for entry in parts[6].split(ADVISORY_SEP):
        piece, _, short = entry.partition(ADVISORY_SHORT_SEP)
        if piece:
            advisory_pieces.append(piece)
            if short:
                advisory_short_forms[piece] = short
    out_msg, out_sys = budget_session_start(
        messages,
        system_message,
        findings_idx=findings_idx,
        map_piece=map_piece,
        log_piece=log_piece,
        handoff_piece=handoff_piece,
        advisory_pieces=advisory_pieces,
        advisory_short_forms=advisory_short_forms,
        max_context_chars=args.max_context,
        max_system_chars=args.max_system,
    )
    if args.json:
        print(json.dumps({"additionalContext": out_msg, "systemMessage": out_sys}))
    else:
        # NUL-delimited fields + 'OK' sentinel for lossless bash `read -r -d ''`.
        sys.stdout.buffer.write(f"{out_msg}\0{out_sys}\0OK\0".encode("utf-8"))


if __name__ == "__main__":
    main()
