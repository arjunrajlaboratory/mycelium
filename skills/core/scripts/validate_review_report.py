#!/usr/bin/env python3
"""Validate finding IDs and severity tallies in a Mycelium review report."""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import markdown_fences as fences
import review_report_meta

FINDING = re.compile(r"^##### F(\d+)\.\s+\S")
TABLE_ROW = re.compile(r"^\|(.+)\|\s*$")
EXPECTED_CATEGORIES = set(review_report_meta.EXPECTED_REVIEW_CATEGORIES)


def _clean_cell(value: str) -> str:
    return value.strip().replace("**", "")


def _visible_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Return Markdown lines outside CommonMark 4.5 fenced code blocks with source indices."""
    return [
        (index, line)
        for index, (line, is_fenced) in enumerate(fences.mark_fenced(lines))
        if not is_fenced
    ]


def _validate_markdown_bytes(
    raw_bytes: bytes,
    path: Path,
) -> tuple[str, list[review_report_meta.MarkdownFindingDescriptor], dict[str, int], list[str]]:
    report_sha256 = review_report_meta.sha256_bytes(raw_bytes)
    try:
        lines = raw_bytes.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        return report_sha256, [], {}, [f"Invalid UTF-8 in review report {path}: {exc}"]
    unclosed = fences.unclosed_fence_line(lines)
    if unclosed is not None:
        return report_sha256, [], {}, [f"Unclosed code fence at line {unclosed}"]
    visible = _visible_lines(lines)
    ids: list[int] = []
    md_findings: list[review_report_meta.MarkdownFindingDescriptor] = []
    counts: Counter[tuple[str, str]] = Counter()
    categories_seen: set[str] = set()
    category = ""
    severity = ""
    in_findings = False
    findings_index = next(
        (index for index, line in visible if line == "## Findings"),
        None,
    )
    tally_index = next(
        (index for index, line in visible if line == "## Finding tally"),
        None,
    )
    errors: list[str] = []
    if findings_index is None:
        errors.append("Missing ## Findings section")
    if tally_index is not None and findings_index is not None and findings_index > tally_index:
        errors.append("'## Findings' must precede '## Finding tally'")
    scan_end = tally_index if tally_index is not None else len(lines)

    for index, line in visible:
        if index >= scan_end:
            break
        if line == "## Findings":
            in_findings = True
        elif in_findings and line.startswith("## ") and line != "## Findings":
            in_findings = False
            category = ""
            severity = ""
        elif in_findings and line.startswith("### ") and not line.startswith("#### "):
            category = line[4:].strip()
            categories_seen.add(category)
            severity = ""
        elif in_findings and line in {"#### Major", "#### Minor"}:
            severity = line[5:].strip()
        else:
            match = FINDING.match(line)
            if match:
                if not in_findings:
                    return (
                        report_sha256,
                        md_findings,
                        {},
                        [f"Finding F{match.group(1)} appears outside '## Findings'"],
                    )
                ids.append(int(match.group(1)))
                if not category or severity not in {"Major", "Minor"}:
                    return (
                        report_sha256,
                        md_findings,
                        {},
                        [f"Finding {match.group(1)} has no category/severity context"],
                    )
                counts[(category, severity)] += 1
                md_findings.append(
                    review_report_meta.MarkdownFindingDescriptor(
                        id=f"F{match.group(1)}",
                        category=category,
                        severity=severity.lower(),
                    )
                )

    if tally_index is not None:
        for index, line in visible:
            if index <= tally_index:
                continue
            if line == "## Findings":
                errors.append("Unexpected '## Findings' section after '## Finding tally'")
            else:
                m_after = FINDING.match(line)
                if m_after:
                    errors.append(f"Finding F{m_after.group(1)} appears after '## Finding tally'")

    if ids != list(range(1, len(ids) + 1)):
        observed = ", ".join(f"F{num}" for num in ids) or "none"
        errors.append(
            f"Finding IDs must be unique and consecutive from F1 in top-to-bottom order (got {observed})"
        )
    if tally_index is None:
        errors.append("Missing ## Finding tally section")
        cat_totals = {name: counts[(name, "Major")] + counts[(name, "Minor")] for name in EXPECTED_CATEGORIES}
        return report_sha256, md_findings, cat_totals, errors

    unexpected_categories = sorted(categories_seen - EXPECTED_CATEGORIES)
    if unexpected_categories:
        errors.append(
            "Unexpected finding categories: " + ", ".join(unexpected_categories)
        )

    tally: dict[str, tuple[int, int, int]] = {}
    for index, line in visible:
        if index <= tally_index:
            continue
        if line.startswith("## "):
            break
        match = TABLE_ROW.match(line)
        if not match:
            continue
        cells = [_clean_cell(cell) for cell in match.group(1).split("|")]
        if len(cells) != 4 or cells[0] in {"Category", "---"}:
            continue
        if set(cells[0]) <= {"-", ":"}:
            continue
        try:
            if cells[0] in tally:
                errors.append(f"Duplicate tally row for {cells[0]}")
            tally[cells[0]] = tuple(int(value) for value in cells[1:])  # type: ignore[assignment]
        except ValueError:
            errors.append(f"Non-numeric tally row for {cells[0]}")

    unexpected_tally_rows = sorted(tally.keys() - EXPECTED_CATEGORIES - {"Total"})
    if unexpected_tally_rows:
        errors.append("Unexpected tally rows: " + ", ".join(unexpected_tally_rows))

    expected_total = (
        sum(value for (name, sev), value in counts.items() if sev == "Major"),
        sum(value for (name, sev), value in counts.items() if sev == "Minor"),
        len(ids),
    )
    if tally.get("Total") != expected_total:
        errors.append(
            f"Global tally {tally.get('Total')} does not match findings {expected_total}"
        )
    missing_categories = sorted(EXPECTED_CATEGORIES - tally.keys())
    if missing_categories:
        errors.append(
            "Missing category tally rows: " + ", ".join(missing_categories)
        )
    cat_totals: dict[str, int] = {}
    for name in sorted(EXPECTED_CATEGORIES):
        expected = (
            counts[(name, "Major")],
            counts[(name, "Minor")],
            counts[(name, "Major")] + counts[(name, "Minor")],
        )
        cat_totals[name] = expected[2]
        if tally.get(name) != expected:
            errors.append(
                f"Category tally for {name!r} {tally.get(name)} does not match {expected}"
            )
    return report_sha256, md_findings, cat_totals, errors


def validate_report(path: Path, *, require_sidecar: bool = False) -> list[str]:
    try:
        raw_bytes, _, sidecar_path, sidecar_bytes, _ = (
            review_report_meta.read_report_and_optional_sidecar_bytes(path)
        )
    except review_report_meta.ReviewSidecarError as exc:
        return [str(exc)]
    report_sha256, md_findings, cat_totals, errors = _validate_markdown_bytes(raw_bytes, path)
    if sidecar_bytes is not None:
        try:
            review_report_meta.validate_sidecar_bytes(
                sidecar_bytes,
                sidecar_path=sidecar_path,
                report_sha256=report_sha256,
                md_findings=md_findings,
                category_counts=cat_totals,
                allow_unsealed=False,
            )
        except review_report_meta.ReviewSidecarError as exc:
            errors.append(str(exc))
    elif require_sidecar:
        errors.append(f"Missing required review sidecar {sidecar_path}")
    return errors


def seal_report_sidecar(path: Path) -> tuple[str | None, list[str]]:
    """Validate *path* and its companion ``.meta.json`` sidecar, then stamp ``report_sha256``."""
    try:
        raw_bytes, _ = review_report_meta.read_regular_bytes_nofollow(path, label="review report")
    except review_report_meta.ReviewSidecarError as exc:
        return None, [str(exc)]
    report_sha256, md_findings, cat_totals, errors = _validate_markdown_bytes(raw_bytes, path)
    if errors:
        return None, errors
    sidecar_path = review_report_meta.sidecar_path_for(path)
    try:
        review_report_meta.seal_sidecar_file(
            sidecar_path,
            report_sha256=report_sha256,
            md_findings=md_findings,
            category_counts=cat_totals,
            report_path=path,
        )
    except review_report_meta.ReviewSidecarError as exc:
        return None, [str(exc)]
    return report_sha256, []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument(
        "--seal-sidecar",
        action="store_true",
        help="Validate the report and companion .meta.json sidecar, then atomically stamp report_sha256.",
    )
    parser.add_argument(
        "--require-sidecar",
        action="store_true",
        help="Fail validation if the companion .meta.json sidecar is missing.",
    )
    args = parser.parse_args()
    if args.seal_sidecar:
        report_sha256, errors = seal_report_sidecar(args.report)
        for error in errors:
            print(f"error: {error}")
        if errors:
            return 1
        print(f"sealed: {review_report_meta.sidecar_path_for(args.report)} ({report_sha256})")
        return 0
    errors = validate_report(args.report, require_sidecar=args.require_sidecar)
    for error in errors:
        print(f"error: {error}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
