"""render_report_values_tex — emit LaTeX macros from a report manifest.

Reads ``analysis/<name>/reports/.manifest.json`` and writes
``analysis/<name>/reports/build/report_values.tex`` containing one
``\\newcommand{\\Macro}{value}`` per entry in ``numbers[*]``, plus the
``\\SciVal`` / ``\\SciText`` wrapper definitions.

The id → macro-name transform is the same one scitexlintr uses (see
``scitexlintr/src/scitexlintr/_manifest.py``). They must agree so that
the lint rule ``snapshot-mismatch`` can resolve ``\\Macro`` against the
manifest entry it came from.

Usage::

    python skills/core/scripts/render_report_values_tex.py \\
        analysis/diff-expr/reports/.manifest.json

By default writes to ``<dirname(manifest)>/build/report_values.tex``.
Pass ``-o PATH`` to override.

Collisions (two manifest ids that resolve to the same local macro name)
are surfaced as a hard error — the user resolves by passing an explicit
``namespace=`` argument to one of the ``register_value`` calls so the
id changes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
from check_report_values import load_json_strict_keys, number_entries  # noqa: E402

# ---------------------------------------------------------------------------
# id → macro-name transform (mirrors scitexlintr/_manifest.py exactly)
# ---------------------------------------------------------------------------

_DIGIT_WORDS = {
    "0": "Zero", "1": "One", "2": "Two", "3": "Three", "4": "Four",
    "5": "Five", "6": "Six", "7": "Seven", "8": "Eight", "9": "Nine",
}
_NAMESPACE_SPLIT_RE = re.compile(r"[.:/]")


def id_to_macro_name(manifest_id: str) -> str:
    """Apply the documented id→macro transform. Returns name without leading \\."""
    parts = _NAMESPACE_SPLIT_RE.split(manifest_id)
    local = parts[-1] if parts else manifest_id
    if not local:
        return ""

    out: list[str] = []
    for segment in local.split("_"):
        if not segment:
            continue
        if segment.isascii() and segment.isdigit():
            out.append("".join(_DIGIT_WORDS[d] for d in segment))
        elif segment.isalpha() and len(segment) <= 3:
            out.append(segment.upper())
        else:
            # Mixed or long letter segment. Title-case the letters and spell
            # out any embedded digits: a TeX control word is letters only, so
            # a bare digit would silently terminate the macro name (``\C`` plus
            # literal ``1`` rather than ``\COne``) and break both the emitted
            # \newcommand and scitexlintr's macro lookup.
            chars: list[str] = []
            for j, ch in enumerate(segment):
                if ch in _DIGIT_WORDS:
                    chars.append(_DIGIT_WORDS[ch])
                elif j == 0:
                    chars.append(ch.upper())
                else:
                    chars.append(ch.lower())
            out.append("".join(chars))
    return "".join(out)


# ---------------------------------------------------------------------------
# LaTeX escaping for text values
# ---------------------------------------------------------------------------

# Single-pass character table — avoids the classic re-escape bug where
# ``\\`` → ``\\textbackslash{}`` would then have its inserted ``{``/``}``
# re-processed by later rules. Each character is mapped once.
_TEX_ESCAPE_TABLE = {
    "\\": "\\textbackslash{}",
    "&": "\\&",
    "%": "\\%",
    "$": "\\$",
    "#": "\\#",
    "_": "\\_",
    "{": "\\{",
    "}": "\\}",
    "~": "\\textasciitilde{}",
    "^": "\\textasciicircum{}",
}


def tex_escape(s: str) -> str:
    """Escape a plain-text string for safe inclusion as a LaTeX macro body."""
    return "".join(_TEX_ESCAPE_TABLE.get(c, c) for c in s)


# ---------------------------------------------------------------------------
# Value formatting (numbers / bools / strings)
# ---------------------------------------------------------------------------


def round_half_up(value: Any, precision: int) -> str:
    """``value`` rounded half-up to ``precision`` decimal places, as a string.

    The single rounding rule for rendered report values in this repository
    (TeX macros here, registered HTML tables in sync_html_report.py) and the
    mirror of scitexlintr's ``_display.derive_unit``: rounding happens on the
    value's decimal spelling, so ``0.125`` → ``0.13`` where binary-float
    formatting gives ``0.12``; ``-0.001`` → ``0.00`` (no negative zero); very
    large magnitudes are exact. Non-finite values raise ``ValueError``.
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"cannot round a non-finite value ({value!r})")
        d = Decimal(repr(value))
    else:
        try:
            d = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"cannot round a non-finite value ({value!r})")
    with localcontext() as ctx:
        ctx.prec = max(28, d.adjusted() + precision + 5)
        text = str(d.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP))
    if text.startswith("-") and not text.strip("-0."):
        text = text[1:]
    return text


def round_significant(value: Any, sig: int) -> str:
    """``value`` rounded half-up to ``sig`` significant figures.

    Fixed notation for magnitudes in [1e-3, 1e6); otherwise scientific
    (``5.44e-9``, ``1.23e8``), so a p-value or an effect of 1e-9 never
    renders as ``0.000``. Non-finite values raise ``ValueError``."""
    if isinstance(sig, bool) or not isinstance(sig, int) or sig < 1:
        raise ValueError(f"significant figures must be a positive int, got {sig!r}")
    d = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value).strip())
    if not d.is_finite():
        raise ValueError(f"cannot round a non-finite value ({value!r})")
    if d == 0:
        return "0"
    e = d.adjusted()
    if -3 <= e < 6:
        places = sig - 1 - e
        if places >= 0:
            return round_half_up(d, places)
        # More integer digits than significant figures: round the integer
        # places too (12345.6 at 3 sig figs is 12300, not 12346).
        with localcontext() as ctx:
            ctx.prec = max(28, e + 5)
            q = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        if q.adjusted() < 6:
            return format(q, "f")
        # Rounding carried past 999,999: fall through to scientific notation.
    mantissa = d.scaleb(-e)
    text = round_half_up(mantissa, sig - 1)
    if abs(Decimal(text)) >= 10:  # 9.99 → 10.0 after rounding: renormalize
        e += 1
        text = round_half_up(mantissa.scaleb(-1), sig - 1)
    return f"{text}e{e}"


def format_value(
    value: Any,
    *,
    unit: str | None = None,
    precision: int = 1,
    display: str | None = None,
) -> str:
    """Render a manifest value as it should appear in the generated .tex.

    Display selection, in order:

    1. ``unit`` set    — DERIVE the displayed string from ``value``.
       ``unit="percent"`` turns the stored fraction ``0.978`` into ``97.8\\%``
       at ``precision`` decimal places (default 1; integer precision drops the
       trailing ``.0``); ``unit="decimal"`` rounds the value itself
       (``7.47712`` → ``7.48`` at precision 2). Rounding is half-up on the
       value's decimal form (``0.9535`` → ``95.4\\%``), matching scitexlintr's
       display contract. Because the string is a pure function of the canonical
       ``value``, it can never silently disagree with the number the
       verification layer (Phase 6 / scitexlintr) anchors on.
    2. ``display`` set — emit the author-supplied string VERBATIM (no escaping).
       This is the escape hatch for a rare non-derivable one-off (e.g. a
       fold-change with a math-mode ``$\\times$``); the author owns its LaTeX.
    3. neither         — historical behavior: numbers render as their natural
       Python repr (no comma grouping; scitexlintr tolerates grouping at lint
       time but it is not produced by default), strings are LaTeX-escaped.
    """
    if unit is not None:
        if unit not in ("percent", "decimal"):
            raise ValueError(
                f"render_report_values_tex: unsupported unit {unit!r}. "
                "Supported units: 'percent', 'decimal'."
            )
        # bool is an int subclass — exclude it so True/False can't masquerade
        # as a fraction.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"render_report_values_tex: unit={unit!r} requires a numeric "
                f"value, got {type(value).__name__!r} (value={value!r})."
            )
        if isinstance(precision, bool) or not isinstance(precision, int) or precision < 0:
            raise ValueError(
                "render_report_values_tex: precision must be a non-negative int, "
                f"got {precision!r}."
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(
                f"render_report_values_tex: unit={unit!r} requires a finite value, got {value!r}."
            )
        d = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
        if unit == "percent":
            d = d.scaleb(2)  # exact ×100 on the decimal form
        return round_half_up(d, precision) + (r"\%" if unit == "percent" else "")
    if display is not None:
        if not isinstance(display, str):
            raise ValueError(
                "render_report_values_tex: display override must be a string, "
                f"got {type(display).__name__!r} (display={display!r})."
            )
        return display
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # repr gives the shortest round-trippable form: 0.05 → '0.05'.
        return repr(value)
    if isinstance(value, str):
        return tex_escape(value)
    raise ValueError(
        f"render_report_values_tex: unsupported value type "
        f"{type(value).__name__!r} (value={value!r}). v1 supports only "
        "int / float / bool / str."
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def render(manifest: dict, *, source_label: str | None = None) -> str:
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    number_entries(manifest)
    numbers = manifest.get("numbers") or []
    if not isinstance(numbers, list):
        raise ValueError("manifest.numbers must be a list")

    # macro_name → (id, value, formatted)
    macros: dict[str, tuple[str, Any, str]] = {}
    collisions: dict[str, list[str]] = {}

    for entry in numbers:
        if not isinstance(entry, dict):
            continue
        manifest_id = entry.get("id")
        if not manifest_id:
            continue
        if "value" not in entry:
            continue
        macro = id_to_macro_name(manifest_id)
        if not macro:
            continue
        if not re.fullmatch(r"[A-Za-z]+", macro):
            raise ValueError(
                f"render_report_values_tex: manifest id {manifest_id!r} cannot form a TeX macro "
                f"(\\{macro}): TeX control words are ASCII letters only; rename the id"
            )
        value = entry["value"]
        formatted = format_value(
            value,
            unit=entry.get("unit"),
            precision=entry.get("precision", 1),
            display=entry.get("display"),
        )
        if macro in macros:
            collisions.setdefault(macro, [macros[macro][0]]).append(manifest_id)
        else:
            macros[macro] = (manifest_id, value, formatted)

    if collisions:
        details = []
        for macro, ids in collisions.items():
            details.append(f"  \\{macro}  ←  ids: {', '.join(repr(i) for i in ids)}")
        raise ValueError(
            "render_report_values_tex: macro name collisions:\n"
            + "\n".join(details)
            + "\n\nResolve by passing namespace= to one of the register_value calls "
            "so its id (and therefore its macro name) becomes distinct."
        )

    lines: list[str] = []
    lines.append("% auto-generated by render_report_values_tex.py — DO NOT EDIT.")
    if source_label:
        lines.append(f"% source: {source_label}")
    lines.append("")
    lines.append("% Wrapper macros for checked inline snapshots.")
    lines.append("% \\SciVal{\\Macro}{snapshot} prints only \\Macro; the snapshot")
    lines.append("% is reviewed by scitexlintr for drift.")
    lines.append("\\providecommand{\\SciVal}[2]{#1}")
    lines.append("\\providecommand{\\SciText}[2]{#1}")
    lines.append("")
    lines.append("% Generated value macros (sorted by macro name for stable diffs).")
    for macro in sorted(macros):
        manifest_id, _value, formatted = macros[macro]
        lines.append(f"\\newcommand{{\\{macro}}}{{{formatted}}}  % {manifest_id}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="render_report_values_tex",
        description="Emit LaTeX macros from a report .manifest.json",
    )
    parser.add_argument("manifest", help="path to .manifest.json")
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="output path (default: <dirname(manifest)>/build/report_values.tex)",
    )
    args = parser.parse_args(argv)

    manifest_path = Path(args.manifest)
    if not manifest_path.is_file():
        print(f"manifest not found: {manifest_path}", file=sys.stderr)
        return 2

    try:
        manifest = load_json_strict_keys(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("root must be a JSON object")
        number_entries(manifest)
    except (OSError, ValueError) as exc:
        print(f"{manifest_path}: invalid JSON: {exc}", file=sys.stderr)
        return 2

    if args.output:
        out_path = Path(args.output)
    else:
        out_path = manifest_path.parent / "build" / "report_values.tex"
    try:
        rendered = render(manifest, source_label=str(manifest_path))
        encoded = rendered.encode("utf-8")
    except (ValueError, UnicodeEncodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    target = out_path.resolve() if out_path.is_symlink() else out_path
    try:
        st = os.stat(target)
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    except OSError as exc:
        print(f"cannot stat output {out_path}: {exc}", file=sys.stderr)
        return 1
    else:
        if not stat.S_ISREG(st.st_mode):
            print(
                f"refusing to overwrite non-regular output {out_path}",
                file=sys.stderr,
            )
            return 1
        mode = stat.S_IMODE(st.st_mode)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    n_numbers = len(manifest.get("numbers") or [])
    print(f"wrote {out_path} ({n_numbers} value(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
