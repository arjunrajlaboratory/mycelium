#!/usr/bin/env python3
"""Canonical shell lexing, stage-splitting, and optional `shfmt -tojson` AST adapter.

Consolidates the shell tokenizers, redirection classifiers, and quote-aware
stage splitters previously duplicated across `io_observer.py`,
`lineage_index.py`, and `claim_provenance_verifier.py` into one canonical,
zero-third-party-dependency Python 3.10+ module (Risk Families A & E).

When the standard `shfmt` binary (`mvdan.cc/sh/v3/cmd/shfmt`) is installed on
``PATH``, callers and differential tests may also request a real AST via
``parse_with_shfmt()`` and ``extract_shfmt_simple_commands()``. When `shfmt` is
absent, timed out, or encounters non-literal/unsupported syntax, those helpers
fail closed to ``None``.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import subprocess
import time
from typing import Any

REDACT_PLACEHOLDERS: tuple[str, ...] = ("<v>", "<redacted>", "<comment>")
MAX_PAREN_DEPTH = 16
MAX_SHFMT_INPUT_BYTES = 256 * 1024
MAX_SHFMT_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_SHFMT_AST_NODES = 10_000
MAX_SHFMT_AST_DEPTH = 256
SHFMT_DEFAULT_TIMEOUT = 0.5

# `shfmt -tojson` BinaryCmd.Op for `&&`: integer `11` (`AndStmt` in mvdan.cc/sh/v3
# through v3.13.x) or string `"&&"` (shfmt v3.15+).
_SHFMT_OPS_AND = frozenset({11, "&&"})
_ALLOWED_SHFMT_DIALECTS = frozenset({"bash", "posix", "mksh"})
# Characters that remain in shfmt `Lit` nodes even though Bash/POSIX interprets
# them dynamically (globs, tilde, brace expansion, backslash escapes, CR/LF, history).
_SHFMT_UNQUOTED_LIT_DYNAMIC = frozenset("*?[]~{}\\\r\n!^")
_SHFMT_DBLQUOTED_LIT_ESCAPE = frozenset("\\\r\n")

_REDIRECT_OP_RX = re.compile(r"^[0-9]*>>?$")
_STRICT_ATTACHED_OUTPUT_REDIR_RX = re.compile(
    r"^(?:[0-9]*>>?|&>>?)(?P<target>[^&!|<>()]+)$"
)


# ---------------------------------------------------------------------------
# Redaction placeholder helpers
# ---------------------------------------------------------------------------


def has_redaction_placeholder(bash_cmd: Any) -> bool:
    """Return True if ``bash_cmd`` contains any Mycelium redaction placeholder."""
    return isinstance(bash_cmd, str) and any(ph in bash_cmd for ph in REDACT_PLACEHOLDERS)


def match_redact_placeholder(cmd: str, pos: int) -> str | None:
    """If ``cmd[pos:]`` starts with a bounded Mycelium redaction placeholder, return it."""
    for ph in REDACT_PLACEHOLDERS:
        if not cmd.startswith(ph, pos):
            continue
        if pos > 0:
            prev = cmd[pos - 1]
            if ph == "<comment>":
                if prev not in " \t":
                    continue
            elif prev not in " \t=":
                continue
        end = pos + len(ph)
        if end < len(cmd):
            nxt = cmd[end]
            if ph == "<v>" and nxt == "/":
                # Allow redacted directory prefix on interpreter paths like `<v>/python3`.
                return ph
            if nxt not in " \t" and not cmd.startswith("&&", end):
                continue
        return ph
    return None


# ---------------------------------------------------------------------------
# Output redirection token classification (`io_observer`)
# ---------------------------------------------------------------------------


def redir_operand_is_plain(tok: str) -> bool:
    """True when a 2-token redirection operand contains no chained redirection
    or pipeline/subshell metacharacters (e.g. rejects ``> /dev/null>``)."""
    return bool(tok) and not any(ch in tok for ch in "<>&|()")


def parse_output_redir_token(tok: str) -> tuple[str, str | None]:
    """Classify one shell token's output-redirection role strictly:

    - ``("none", None)``: no ``>`` in token
    - ``("dup", None)``: exact stdout/stderr fd duplication (``2>&1``, ``1>&2``, ``>&1``, ``>&2``)
    - ``("op", None)``: exact 2-token output redirect operator (``>``, ``>>``, ``N>``, ``N>>``, ``&>``, ``&>>``)
    - ``("attached", target)``: exact 1-token attached output redirect with non-operator target (e.g. ``>/tmp/tc``, ``&>/tmp/log``)
    - ``("unknown", None)``: any other ``>`` token (such as ``9>&``, ``>&``, ``>!``, ``&>!``, ``&>>!``, ``>>&``, ``&>(sh)``) — callers fail closed.
    """
    if ">" not in tok:
        return ("none", None)
    if tok in ("2>&1", "1>&2", ">&1", ">&2"):
        return ("dup", None)
    if _REDIRECT_OP_RX.fullmatch(tok) or tok in ("&>", "&>>"):
        return ("op", None)
    m = _STRICT_ATTACHED_OUTPUT_REDIR_RX.fullmatch(tok)
    if m is not None:
        target = m.group("target")
        if "(" not in target and ")" not in target:
            return ("attached", target)
    return ("unknown", None)


# ---------------------------------------------------------------------------
# Quote-aware stage splitting & simple-stage tokenization (`claim_provenance_verifier`)
# ---------------------------------------------------------------------------


def split_isolated_stages(
    bash_cmd: Any,
    *,
    allow_placeholders: bool = False,
) -> list[str] | None:
    """Scan ``bash_cmd`` outside quotes, rejecting compound/redirection/substitution syntax.

    Returns the list of stages split strictly on ``&&``, or ``None`` if any
    disallowed shell construct is present. Redaction placeholders (``<v>``,
    ``<redacted>``, ``<comment>``) are ONLY tolerated when ``allow_placeholders=True``
    (which callers must restrict to events with pre-redaction ``call_isolation == "single-stage"``).
    """
    if not isinstance(bash_cmd, str) or not bash_cmd.strip() or "\x00" in bash_cmd:
        return None
    if not allow_placeholders and has_redaction_placeholder(bash_cmd):
        return None

    n = len(bash_cmd)
    i = 0
    quote: str | None = None
    at_word_start = True
    word_has_content = False
    after_tilde_delim = True
    stage_start = 0
    stages: list[str] = []
    ended_by_comment = False

    while i < n:
        c = bash_cmd[i]
        if quote is None:
            if c in ("\n", "\r"):
                return None
            if c in (" ", "\t"):
                at_word_start = True
                word_has_content = False
                after_tilde_delim = True
                i += 1
                continue
            if c == "\\":
                if i + 1 >= n or bash_cmd[i + 1] in ("\n", "\r"):
                    return None
                at_word_start = False
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                at_word_start = False
                i += 1
                continue
            if c == "#" and at_word_start:
                # Comment runs to end of line; reject if a newline follows.
                if "\n" in bash_cmd[i:] or "\r" in bash_cmd[i:]:
                    return None
                stages.append(bash_cmd[stage_start:i])
                ended_by_comment = True
                break
            if c == "<":
                if allow_placeholders:
                    ph = match_redact_placeholder(bash_cmd, i)
                    if ph is not None:
                        at_word_start = False
                        word_has_content = True
                        after_tilde_delim = False
                        i += len(ph)
                        continue
                return None
            if c == ">":
                return None
            if c == "$":
                if i + 1 < n and bash_cmd[i + 1] == "'":
                    quote = "$'"
                    at_word_start = False
                    i += 2
                    continue
                return None
            if c in ("`", "(", ")", "{", "}", "|", ";", "*", "?", "[", "]", "^", "!"):
                return None
            if c == "=" and not word_has_content:
                return None
            if c == "~" and (after_tilde_delim or not word_has_content):
                return None
            if c == "&":
                if i + 1 < n and bash_cmd[i + 1] == "&":
                    if i + 2 < n and bash_cmd[i + 2] == "&":
                        return None
                    stages.append(bash_cmd[stage_start:i])
                    i += 2
                    stage_start = i
                    at_word_start = True
                    word_has_content = False
                    after_tilde_delim = True
                    continue
                return None
            at_word_start = False
            word_has_content = True
            after_tilde_delim = c in ("=", ":")
            i += 1
        elif quote == "'":
            if c == "'":
                quote = None
            else:
                word_has_content = True
                after_tilde_delim = False
            i += 1
        elif quote == "$'":
            if c == "\\":
                if i + 1 >= n:
                    return None
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c == "'":
                quote = None
            else:
                word_has_content = True
                after_tilde_delim = False
            i += 1
        else:  # double quotes
            if c in ("\n", "\r"):
                return None
            if c == "\\":
                if i + 1 >= n or bash_cmd[i + 1] in ("\n", "\r"):
                    return None
                word_has_content = True
                after_tilde_delim = False
                i += 2
                continue
            if c == '"':
                quote = None
                i += 1
                continue
            if c == "`" or c == "$":
                return None
            word_has_content = True
            after_tilde_delim = False
            i += 1

    if quote is not None:
        return None
    if not ended_by_comment:
        stages.append(bash_cmd[stage_start:])
    return stages


def tokenize_simple_stage(
    stage: str,
    *,
    allow_placeholders: bool = False,
) -> tuple[list[tuple[str, bool]], bool] | None:
    """Tokenize one simple shell stage into ``[(word, quoted_or_placeholder), ...]`` and ``has_lt``.

    Returns ``None`` on malformed quotes/escapes. Drops ``<comment>`` placeholders when allowed.
    """
    tokens: list[tuple[str, bool]] = []
    buf: list[str] = []
    in_word = False
    word_special = False
    has_lt = False
    quote: str | None = None
    n = len(stage)
    i = 0

    while i < n:
        c = stage[i]
        if quote is None:
            if c in " \t":
                if in_word:
                    tok = "".join(buf)
                    if tok != "<comment>" or not word_special:
                        tokens.append((tok, word_special))
                    buf.clear()
                    in_word = False
                    word_special = False
                i += 1
                continue
            if c == "\\":
                if i + 1 >= n:
                    return None
                in_word = True
                word_special = True
                buf.append(stage[i + 1])
                i += 2
                continue
            if c == "$" and i + 1 < n and stage[i + 1] == "'":
                quote = "$'"
                in_word = True
                word_special = True
                i += 2
                continue
            if c in ("'", '"'):
                quote = c
                in_word = True
                word_special = True
                i += 1
                continue
            if c == "<":
                if allow_placeholders:
                    ph = match_redact_placeholder(stage, i)
                    if ph is not None:
                        in_word = True
                        word_special = True
                        buf.append(ph)
                        i += len(ph)
                        continue
                has_lt = True
                i += 1
                continue
            in_word = True
            buf.append(c)
            i += 1
        elif quote == "'":
            if c == "'":
                quote = None
            else:
                buf.append(c)
            i += 1
        elif quote == "$'":
            if c == "\\":
                if i + 1 >= n:
                    return None
                buf.append(stage[i + 1])
                i += 2
                continue
            if c == "'":
                quote = None
            else:
                buf.append(c)
            i += 1
        else:  # double quotes
            if c == "\\":
                if i + 1 >= n:
                    return None
                buf.append(stage[i + 1])
                i += 2
                continue
            if c == '"':
                quote = None
                i += 1
                continue
            buf.append(c)
            i += 1

    if quote is not None:
        return None
    if in_word:
        tok = "".join(buf)
        if tok != "<comment>" or not word_special:
            tokens.append((tok, word_special))
    return tokens, has_lt


def split_shell_stages_quote_aware(cmd: str) -> list[str]:
    """Split ``cmd`` ONLY on unquoted shell operators (`&&`, `||`, `;`, `|`, `&`, `\\n`),
    ignoring unquoted `#...` shell comments at word start and deleting POSIX `\\<LF>`
    line continuations outside single quotes."""
    stages: list[str] = []
    buf: list[str] = []
    n = len(cmd)
    i = 0
    quote: str | None = None
    at_word_start = True
    while i < n:
        c = cmd[i]
        if quote is None:
            if c == "\\" and i + 1 < n:
                if cmd[i + 1] == "\n":
                    i += 2
                    continue
                buf.append(c)
                buf.append(cmd[i + 1])
                at_word_start = False
                i += 2
                continue
            if c in (" ", "\t"):
                buf.append(c)
                at_word_start = True
                i += 1
                continue
            if c == "#" and at_word_start:
                while i < n and cmd[i] != "\n":
                    i += 1
                continue
            if c in ("'", '"'):
                quote = c
                buf.append(c)
                at_word_start = False
                i += 1
                continue
            if c == "$" and i + 1 < n and cmd[i + 1] == "'":
                quote = "$'"
                buf.append("$'")
                at_word_start = False
                i += 2
                continue
            if c in (";", "|", "&", "\n"):
                stage = "".join(buf).strip(" \t\n")
                if stage:
                    stages.append(stage)
                buf = []
                at_word_start = True
                if c in ("&", "|") and i + 1 < n and cmd[i + 1] == c:
                    i += 2
                else:
                    i += 1
                continue
            buf.append(c)
            at_word_start = False
            i += 1
        elif quote == "'":
            buf.append(c)
            if c == "'":
                quote = None
            i += 1
        elif quote == "$'":
            if c == "\\" and i + 1 < n:
                buf.append(c)
                buf.append(cmd[i + 1])
                i += 2
                continue
            buf.append(c)
            if c == "'":
                quote = None
            i += 1
        else:  # double quote
            if c == "\\" and i + 1 < n:
                if cmd[i + 1] == "\n":
                    i += 2
                    continue
                buf.append(c)
                buf.append(cmd[i + 1])
                i += 2
                continue
            buf.append(c)
            if c == '"':
                quote = None
            i += 1
    tail = "".join(buf).strip(" \t\n")
    if tail:
        stages.append(tail)
    return stages


# ---------------------------------------------------------------------------
# Full shell token scanner (`lineage_index`)
# ---------------------------------------------------------------------------


def scan_shell_tokens(
    text: str,
    *,
    max_paren_depth: int = MAX_PAREN_DEPTH,
) -> list[tuple[str, str, str]] | None:
    """Tokenize heredoc-blanked shell text into ``(value, kind, raw)`` tuples.

    ``kind`` is ``'literal'``, ``'argv_pass'``, ``'opaque'``, ``'op'``, or ``'redir'``.
    Returns ``None`` on unterminated quotes/substitutions or excessive nesting.
    """
    tokens: list[tuple[str, str, str]] = []
    n = len(text)
    i = 0

    def _scan_dollar_paren(pos: int) -> int:
        # Iterative bounded scan starting right after `$(`; rejects newlines,
        # backticks, `#` comments, and excessive nesting (fails closed).
        stack: list[str | None] = [None]
        while pos < n and stack:
            ch = text[pos]
            if ch in ("\n", "`"):
                return -1
            quote = stack[-1]
            if quote == "'":
                if ch == "'":
                    stack[-1] = None
                pos += 1
            elif quote == '"':
                if ch == "\\" and pos + 1 < n:
                    if text[pos + 1] == "\n":
                        return -1
                    pos += 2
                elif ch == '"':
                    stack[-1] = None
                    pos += 1
                elif ch == "$" and pos + 1 < n and text[pos + 1] == "(":
                    if len(stack) >= max_paren_depth:
                        return -1
                    stack.append(None)
                    pos += 2
                else:
                    pos += 1
            else:
                if ch == "\\" and pos + 1 < n:
                    if text[pos + 1] == "\n":
                        return -1
                    pos += 2
                elif ch == "#":
                    return -1
                elif ch in ("'", '"'):
                    stack[-1] = ch
                    pos += 1
                elif ch == "(":
                    if len(stack) >= max_paren_depth:
                        return -1
                    stack.append(None)
                    pos += 1
                elif ch == ")":
                    stack.pop()
                    pos += 1
                else:
                    pos += 1
        return pos if not stack else -1

    while i < n:
        ch = text[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
            continue
        if ch == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "\n":
            tokens.append(("\n", "op", "\n"))
            i += 1
            continue
        if ch in (";", "&", "|", "(", ")"):
            if text[i : i + 2] in ("&&", "||", "|&", ";;"):
                op = text[i : i + 2]
                tokens.append((op, "op", op))
                i += 2
            elif ch == "&" and i + 1 < n and text[i + 1] == ">":
                op = "&>>" if text[i : i + 3] == "&>>" else "&>"
                tokens.append((op, "redir", op))
                i += len(op)
            else:
                tokens.append((ch, "op", ch))
                i += 1
            continue
        # Redirection operator (optional leading fd digits, e.g. `2>&1`, `2>err`).
        j = i
        while j < n and text[j].isdigit():
            j += 1
        if j < n and text[j] in ("<", ">"):
            op_start = i
            k = j + 1
            if text[j : j + 3] in ("<<<", "<<-"):
                k = j + 3
            elif text[j : j + 2] in (">>", "<<", ">&", "<&", ">|", "<>"):
                k = j + 2
            op = text[op_start:k]
            tokens.append((op, "redir", op))
            i = k
            continue
        # Scan one shell word.
        start = i
        buf: list[str] = []
        opaque = False
        while i < n:
            c = text[i]
            if c in (" ", "\t", "\n", ";", "&", "|", "(", ")", "<", ">"):
                break
            if c == "\\":
                if i + 1 >= n:
                    return None
                if text[i + 1] == "\n":
                    i += 2
                    continue
                buf.append(text[i + 1])
                i += 2
                continue
            if c == "'":
                end = text.find("'", i + 1)
                if end < 0:
                    return None
                buf.append(text[i + 1 : end])
                i = end + 1
                continue
            if c == '"':
                i += 1
                while i < n and text[i] != '"':
                    dc = text[i]
                    if dc == "\\" and i + 1 < n:
                        nxt_c = text[i + 1]
                        if nxt_c == "\n":
                            i += 2
                            continue
                        if nxt_c in ('"', "\\", "$", "`"):
                            buf.append(nxt_c)
                        else:
                            buf.append("\\" + nxt_c)
                        i += 2
                        continue
                    if dc == "$":
                        opaque = True
                        if i + 1 < n and text[i + 1] == "(":
                            end_sub = _scan_dollar_paren(i + 2)
                            if end_sub < 0:
                                return None
                            buf.append(text[i:end_sub])
                            i = end_sub
                            continue
                    elif dc == "`":
                        return None
                    buf.append(dc)
                    i += 1
                if i >= n or text[i] != '"':
                    return None
                i += 1
                continue
            if c == "`":
                return None
            if c == "$":
                opaque = True
                if i + 1 < n and text[i + 1] == "(":
                    end_sub = _scan_dollar_paren(i + 2)
                    if end_sub < 0:
                        return None
                    buf.append(text[i:end_sub])
                    i = end_sub
                    continue
                if i + 1 < n and text[i + 1] == "'":
                    # ANSI-C quoting `$'...'` -> treat as opaque.
                    i += 2
                    while i < n and text[i] != "'":
                        i += 2 if text[i] == "\\" and i + 1 < n else 1
                    if i >= n:
                        return None
                    i += 1
                    continue
                buf.append(c)
                i += 1
                continue
            if c in ("*", "?", "["):
                opaque = True
            buf.append(c)
            i += 1
        raw = text[start:i]
        val = "".join(buf)
        if raw in ('"$@"', '"${@}"', "$@", "${@}"):
            tokens.append((val, "argv_pass", raw))
        else:
            tokens.append((val, "opaque" if opaque else "literal", raw))
    return tokens


# ---------------------------------------------------------------------------
# Optional standard-tooling `shfmt -tojson` AST adapter
# ---------------------------------------------------------------------------


def shfmt_available() -> bool:
    """Return True if the `shfmt` binary is available on ``PATH``."""
    return shutil.which("shfmt") is not None


def parse_with_shfmt(
    cmd: str,
    *,
    dialect: str = "bash",
    timeout: float = SHFMT_DEFAULT_TIMEOUT,
    max_bytes: int = MAX_SHFMT_INPUT_BYTES,
) -> dict[str, Any] | None:
    """Parse ``cmd`` via ``shfmt -ln <dialect> -tojson`` when installed on ``PATH``.

    Strictly ``shell=False``, bounded by input size, streaming output size
    (kills ``shfmt`` as soon as stdout exceeds ``MAX_SHFMT_OUTPUT_BYTES``),
    and wall timeout. Fails closed (returns ``None``) if ``shfmt`` is absent,
    times out, rejects syntax, or emits malformed/oversized JSON.
    """
    if (
        not isinstance(cmd, str)
        or not cmd.strip()
        or "\x00" in cmd
        or "\r" in cmd
        or dialect not in _ALLOWED_SHFMT_DIALECTS
    ):
        return None
    try:
        raw_in = cmd.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None
    if len(raw_in) > max_bytes:
        return None
    exe = shutil.which("shfmt")
    if exe is None:
        return None
    deadline = time.monotonic() + max(0.05, timeout)
    try:
        proc = subprocess.Popen(
            [exe, "-ln", dialect, "-tojson"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        return None
    assert proc.stdin is not None and proc.stdout is not None
    chunks: list[bytes] = []
    total_out = 0
    oversized = False
    timed_out = False
    in_view = memoryview(raw_in)
    in_offset = 0
    try:
        stdin_fd = proc.stdin.fileno()
        stdout_fd = proc.stdout.fileno()
        os.set_blocking(stdin_fd, False)
        os.set_blocking(stdout_fd, False)
        sel = selectors.DefaultSelector()
        try:
            sel.register(stdout_fd, selectors.EVENT_READ, "out")
            if in_view:
                sel.register(stdin_fd, selectors.EVENT_WRITE, "in")
            else:
                proc.stdin.close()
            while sel.get_map():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    break
                events = sel.select(timeout=rem)
                if not events:
                    timed_out = True
                    break
                for key, _ in events:
                    if key.data == "in":
                        try:
                            written = os.write(stdin_fd, in_view[in_offset : in_offset + 65536])
                        except BlockingIOError:
                            continue
                        except OSError:
                            sel.unregister(stdin_fd)
                            proc.stdin.close()
                            continue
                        in_offset += written
                        if in_offset >= len(in_view):
                            sel.unregister(stdin_fd)
                            proc.stdin.close()
                    else:
                        try:
                            chunk = os.read(stdout_fd, 65536)
                        except BlockingIOError:
                            continue
                        except OSError:
                            sel.unregister(stdout_fd)
                            continue
                        if not chunk:
                            sel.unregister(stdout_fd)
                            continue
                        total_out += len(chunk)
                        if total_out > MAX_SHFMT_OUTPUT_BYTES:
                            oversized = True
                            break
                        chunks.append(chunk)
                if oversized:
                    break
        finally:
            sel.close()
        if timed_out or oversized:
            proc.kill()
            proc.wait(timeout=1.0)
            return None
        rem_wait = max(0.05, deadline - time.monotonic())
        proc.wait(timeout=rem_wait)
    except (OSError, subprocess.SubprocessError, ValueError):
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        return None
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass
    if proc.returncode != 0 or not chunks:
        return None
    try:
        doc = json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return doc if isinstance(doc, dict) else None


def _extract_shfmt_literal_word(word: Any, budget: list[int]) -> str | None:
    """Extract a purely literal string from a `shfmt -tojson` Word node, or None
    if any dynamic expansion (`ParamExp`, `CmdSubst`, `ArithmExp`, `ProcSubst`,
    unquoted glob/tilde/brace/escape, ANSI-C `$'...'`, locale `$"..."`, or
    node-budget overflow) is present."""
    budget[0] += 1
    if budget[0] > MAX_SHFMT_AST_NODES or not isinstance(word, dict):
        return None
    parts = word.get("Parts")
    if not isinstance(parts, list) or not parts:
        return None
    out: list[str] = []
    for part in parts:
        budget[0] += 1
        if budget[0] > MAX_SHFMT_AST_NODES or not isinstance(part, dict):
            return None
        ptype = part.get("Type")
        if ptype == "Lit":
            val = part.get("Value")
            if not isinstance(val, str):
                return None
            if any(ch in _SHFMT_UNQUOTED_LIT_DYNAMIC for ch in val):
                return None
            out.append(val)
        elif ptype == "SglQuoted":
            dollar = part.get("Dollar")
            if dollar is not None and dollar is not False:
                return None  # ANSI-C `$'...'` or malformed Dollar flag; fail closed
            val = part.get("Value", "")
            if not isinstance(val, str):
                return None
            out.append(val)
        elif ptype == "DblQuoted":
            dollar = part.get("Dollar")
            if dollar is not None and dollar is not False:
                return None  # Locale-translated `$"..."` or malformed flag; fail closed
            inner = part.get("Parts")
            if inner is None:
                continue
            if not isinstance(inner, list):
                return None
            for sub in inner:
                budget[0] += 1
                if (
                    budget[0] > MAX_SHFMT_AST_NODES
                    or not isinstance(sub, dict)
                    or sub.get("Type") != "Lit"
                ):
                    return None
                sval = sub.get("Value")
                if not isinstance(sval, str):
                    return None
                if any(ch in _SHFMT_DBLQUOTED_LIT_ESCAPE for ch in sval):
                    return None
                out.append(sval)
        else:
            return None
    return "".join(out)


def _field_false_or_absent(mapping: dict[str, Any], key: str) -> bool:
    return key not in mapping or mapping[key] is False


def _field_empty_list_or_absent(mapping: dict[str, Any], key: str) -> bool:
    if key not in mapping:
        return True
    val = mapping[key]
    return isinstance(val, list) and len(val) == 0


def _is_shfmt_and_op(op: Any) -> bool:
    return (isinstance(op, str) and op == "&&") or (type(op) is int and op == 11)


def extract_shfmt_simple_commands(ast_doc: Any) -> list[list[str]] | None:
    """Iteratively extract purely literal ``&&``-chained simple commands from a
    `shfmt -tojson` AST document.

    Fails closed (returns ``None``) on redirections, backgrounding, coprocesses,
    negation, assignments, non-``&&`` operators, compound commands, dynamic
    expansions, malformed flag types, or AST depth/node count above
    ``MAX_SHFMT_AST_DEPTH`` / ``MAX_SHFMT_AST_NODES``.
    """
    if not isinstance(ast_doc, dict) or ast_doc.get("Type") != "File":
        return None
    stmts = ast_doc.get("Stmts")
    if not isinstance(stmts, list) or len(stmts) != 1:
        return None
    commands: list[list[str]] = []
    stack: list[tuple[Any, int]] = [(stmts[0], 0)]
    budget = [0]
    while stack:
        stmt, depth = stack.pop()
        budget[0] += 1
        if budget[0] > MAX_SHFMT_AST_NODES or depth > MAX_SHFMT_AST_DEPTH:
            return None
        if not isinstance(stmt, dict):
            return None
        if (
            not _field_false_or_absent(stmt, "Background")
            or not _field_false_or_absent(stmt, "Negated")
            or not _field_false_or_absent(stmt, "Coprocess")
            or not _field_empty_list_or_absent(stmt, "Redirs")
        ):
            return None
        cmd = stmt.get("Cmd")
        if not isinstance(cmd, dict):
            return None
        ctype = cmd.get("Type")
        if ctype == "BinaryCmd":
            if not _is_shfmt_and_op(cmd.get("Op")):
                return None
            # Push Y before X so stack pops left-to-right (X then Y).
            stack.append((cmd.get("Y"), depth + 1))
            stack.append((cmd.get("X"), depth + 1))
            continue
        if ctype == "CallExpr":
            if not _field_empty_list_or_absent(cmd, "Assigns"):
                return None
            args = cmd.get("Args")
            if not isinstance(args, list) or not args:
                return None
            words: list[str] = []
            for arg in args:
                lit = _extract_shfmt_literal_word(arg, budget)
                if lit is None:
                    return None
                words.append(lit)
            commands.append(words)
            continue
        return None
    return commands or None
