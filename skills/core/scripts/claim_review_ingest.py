"""Review report validation, structured JSON sidecar ingestion, legacy Markdown parsing, and binding.

Supports exact-grammar `<report>.meta.json` sidecars via `review_report_meta`
alongside backward-compatible CommonMark/fence-aware Markdown report ingestion.
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import claim_provenance_verifier
import markdown_fences as fences
import review_report_meta
from claim_dag_eval import (
    ClaimEvaluation,
    EvaluationResult,
    _CHECK_BLOCKING_PREFIXES,
    _PROVENANCE_BLOCKING_PREFIXES,
    _run_provenance_verification,
    _unmapped_reasons,
    evaluate_ledger,
)
from claim_model import (
    CORE_REVIEW_CATEGORIES,
    EXPECTED_REVIEW_CATEGORIES,
    FINDING_KINDS,
    Claim,
    ClaimLedger,
    ClaimLedgerError,
    FindingLink,
    UnsafePathError,
    _canonical_json,
    _check_regular_file,
    _require_contained_regular_file,
    _resolve_contained_path,
    _sha256_text,
    _unwaived_hygiene_majors,
    _unwaived_hygiene_reasons,
    has_valid_hygiene_waiver,
    requires_epistemic_hygiene_waiver,
    utc_now_iso,
    validate_human_signer,
)
from claim_prose_anchors import (
    _BLOCK_ATX_HEADING_RE,
    _LIST_ITEM_RE,
    _THEMATIC_BREAK_RE,
    _is_gfm_table_delimiter,
)

_FINDING_RE = re.compile(r"^##### F(\d+)\.\s+(.+?)\s*$")
_TABLE_ROW_RE = re.compile(r"^\|(.+)\|\s*$")
_META_TAG_PREFIX_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*([A-Za-z][A-Za-z0-9 _-]{0,40})(?:\s*:\*\*|\*\*\s*:)[ \t]*(.*)$"
)
_LEDGER_TAG_PREFIX_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*(Claims?|Blocking|Type|Claim ledger snapshot)(?:\s*:\*\*|\*\*\s*:)[ \t]*(.*)$",
    re.IGNORECASE,
)
_HEADER_TAG_PREFIX_RE = re.compile(
    r"^(?:(?:[-*+]|\d+[.)])[ \t]+)?\*\*(Claims?|Blocking|Type|Claim ledger snapshot|Scope|Sub-agents run)(?:\s*:\*\*|\*\*\s*:)[ \t]*(.*)$",
    re.IGNORECASE,
)
_PROSE_FIELD_KEYS = frozenset({
    "evidence",
    "fix",
    "why it matters",
    "why it matters here",
    "rationale",
    "explanation",
    "details",
    "note",
    "notes",
    "context",
})
_BLOCKING_TOKEN_RE = re.compile(r"^([A-Za-z]+(?:-[A-Za-z]+)*)(.*)$")
_SNAPSHOT_HASH_RE = re.compile(
    r"^(sha256:[0-9a-f]{64})(?:[.,;!?]?|[ \t]+\([^)]*\)[.,;!?]?)$",
    re.IGNORECASE,
)
_SNAPSHOT_HASH_FULL_RE = re.compile(r"sha256:[0-9a-f]{64}", re.IGNORECASE)
_TRAILING_PUNCT_RE = re.compile(r"^[ \t]*[.,;!]?$")
_SNAPSHOT_REST_RE = re.compile(r"^(?:[ \t]*[.,;!?]?|[ \t]+\([^)]*\)[.,;!?]?)$")
_LIST_FENCE_OPEN_RE = re.compile(r"^(```+|~~~+)(.*)$")
_SOFT_WRAP_STOP_RE = re.compile(r"^(?:[|>]|#{1,6}(?:[ \t]|$)|```|~~~|(?:[-*+]|\d+[.)])[ \t]+)")
_SCOPED_SCOPE_RE = re.compile(
    r"(?:^|[;.,(\s])(?:focus|cleared)\s*:|\b--focus\b|"
    r"\b(?:scoped|focused|targeted|partial)\s+(?:review|re-?review|verification|audit|pass)\b",
    re.IGNORECASE,
)
_DIFF_SCOPE_RE = re.compile(
    r"\b(?:pr\s*#?\d+|pull\s+request|commit\s+range|"
    r"(?:commit|rev(?:ision)?|ref)\s+[`'\"]?(?:[0-9a-f]{6,}|HEAD(?:[~^]\d*)*|[A-Za-z0-9._/-]+[~^]\d+)|"
    r"at\s+[`'\"]?HEAD(?:[~^]\d*)*|"
    r"HEAD[~^]\d*|"
    r"(?:HEAD(?:[~^]\d*)*|origin/[A-Za-z0-9._/-]+|main|master|[0-9a-f]{7,})\.\.\.?"
    r"(?:HEAD(?:[~^]\d*)*|origin/[A-Za-z0-9._/-]+|main|master|[0-9a-f]{7,})|"
    r"working\s+tree|branch\s+vs|pasted\s+diff|git\s+diff)\b",
    re.IGNORECASE,
)
_WHOLE_REPO_SCOPE_RE = re.compile(
    r"\b(?:whole|full|complete|entire)\s+(?:repository|repo|project|codebase)\b",
    re.IGNORECASE,
)
_WHOLE_ANALYSIS_SCOPE_RE = re.compile(
    r"\b(?:whole|full|complete|entire)\s+(?:analysis(?:\s+directory)?|directory|report)\b",
    re.IGNORECASE,
)
_SCOPED_SUBAGENTS_RE = re.compile(
    r"\bscoped\b|\b--focus\b|\btargeted\s+(?:re-?review|verification|audit|pass)\b",
    re.IGNORECASE,
)
_ZERO_INLINE_PHRASE_RE = re.compile(
    r"\b(?:0|zero|no|none)\s+(?:specialists?\s+|sub-?agents?\s+|checklists?\s+)?(?:run\s+)?in[\s-]?line\b"
    r"|\bin[\s-]?line\s*:\s*(?:0|none)\b"
    r"|\bnot\s+(?:run\s+)?in[\s-]?line\b"
    r"|\b(?:0|zero|no|none)\s+(?:in[\s-]?line\s+|main[\s-]?session\s+)?fallback\b"
    r"|\bfallback\s*:\s*(?:0|none)\b",
    re.IGNORECASE,
)
_INLINE_SUBAGENTS_RE = re.compile(r"\bin[\s-]?line\b", re.IGNORECASE)
_NON_INDEPENDENT_DISPATCH_RE = re.compile(
    r"\b(?:thread\s+limit|(?:main|parent|authoring)[\s-]+(?:session|thread|agent|context)|"
    r"sub-?agents?\s+(?:are\s+)?unavailable|unavailable\s+on\s+this\s+host|"
    r"lacks\s+(?:native\s+)?(?:coding\s+)?sub-?agents?|fallback)\b",
    re.IGNORECASE,
)
_CANONICAL_FALLBACK_CLAUSE_RE = re.compile(
    r"(?:^|[(;,:])\s*(?:"
    r"(?:native\s+)?(?:coding\s+)?sub-?agents?(?:\s+are)?\s+unavailable(?:\s+on\s+this\s+host)?"
    r"|host\s+lacks\s+(?:native\s+)?(?:coding\s+)?sub-?agents?"
    r"|no\s+(?:native\s+)?(?:coding\s+)?sub-?agents?\s+available"
    r"|agent\s+thread\s+limit\s+(?:reached|hit|exceeded)"
    r"|(?:\d+\s+)?(?:specialists?|checklists?)\s+run\s+in[\s-]?line\s+after\s+agent\s+thread\s+limit(?:\s+(?:reached|hit|exceeded))?"
    r")\b",
    re.IGNORECASE,
)
_SPECIALIST_DISPATCH_RE = re.compile(
    r"^\s*(?:all\s+)?\d+\s+specialists?\s+(?:in|across|via|using)\s+(\d+)\s+(?:independent\s+)?(?:coding\s+)?sub-?agents?\b",
    re.IGNORECASE,
)
_SCOPE_FOCUS_CLAUSE_RE = re.compile(
    r"(?:^|[;.,(\s])(?:focus\s*:|--focus(?:=|\s+))([^;)]+)",
    re.IGNORECASE,
)
_SPECIALIST_COUNT_RE = re.compile(r"^\s*(?:all\s+)?(\d+)\s+specialists?\b", re.IGNORECASE)
_ZERO_SKIP_PHRASE_RE = re.compile(
    r"\b(?:0|zero|no|none)\s+(?:specialists?\s+|sub-?agents?\s+)?(?:self-)?skipped\b"
    r"|\b(?:self-)?skipped\s*:\s*(?:0|none)\b",
    re.IGNORECASE,
)
_DOC_BIO_NA_SKIP_RE = re.compile(
    r"\bbioinformatics\s+(?:self-)?skipped\s*:\s*no\s+biology(?:\s+here)?\b",
    re.IGNORECASE,
)
_DOC_EMP_NA_SKIP_RE = re.compile(
    r"\bresults-and-claims\s+(?:self-)?skipped\s*:\s*no\s+empirical\b[^);]*",
    re.IGNORECASE,
)
_ANY_SKIP_RE = re.compile(r"\b(?:self-)?skipped\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Review report validator, parser, and explicit binder (fence-aware)
# ---------------------------------------------------------------------------


@dataclass
class ParsedFinding:
    id: str
    title: str
    category: str
    severity: str
    finding_hash: str
    declared_claims: list[str] = field(default_factory=list)
    declared_claims_final_unquoted: bool = False
    declared_kind: str | None = None
    metadata_conflicts: list[str] = field(default_factory=list)
    is_boundary: bool = False
    body: str = ""


def _clean_tally_cell(value: str) -> str:
    return value.strip().replace("**", "")


@dataclass
class _ReviewReportMeta:
    snapshot: str | None = None
    scope: str | None = None
    subagents_run: str | None = None
    ambiguous_header_continuation: bool = False
    ambiguous_compact_header: bool = False
    has_empirical_category: bool = False
    empirical_finding_count: int = 0
    sidecar: review_report_meta.ReviewSidecarMeta | None = None
    report_sha256: str = ""
    sidecar_sha256: str | None = None
    report_mtime_ns: int = 0
    sidecar_mtime_ns: int | None = None


def _sidecar_analysis_matches(scope_analysis: str | None, ledger_analysis: str) -> bool:
    """Exact normalized match between a sidecar ``scope.analysis`` and ``ledger.analysis``."""
    target = ledger_analysis.strip()
    if not target:
        return True
    if not scope_analysis:
        return False
    norm_scope = scope_analysis.strip().strip("/")
    if norm_scope.lower().startswith("analysis/"):
        norm_scope = norm_scope[len("analysis/"):].strip("/")
    norm_target = target.strip("/")
    if norm_target.lower().startswith("analysis/"):
        norm_target = norm_target[len("analysis/"):].strip("/")
    return re.sub(r"[-_]+", "_", norm_scope.lower()) == re.sub(r"[-_]+", "_", norm_target.lower())


def _check_specialist_coverage(meta: _ReviewReportMeta) -> str | None:
    """Validate specialist count and skip rules shared by full-review eligibility and dispatch proof."""
    if meta.sidecar is not None:
        disp = meta.sidecar.dispatch
        if disp.skipped_specialists:
            return (
                "incomplete_full_review:specialists_skipped "
                f"(review sidecar records skipped applicable specialist(s): {', '.join(disp.skipped_specialists)}; "
                "rerun without --full)"
            )
        self_skip_set = set(disp.self_skipped)
        bio_na = ("bioinformatics", "no_biology") in self_skip_set
        emp_skip_declared = ("results-and-claims", "no_empirical") in self_skip_set
        if emp_skip_declared and meta.empirical_finding_count > 0:
            return (
                "incomplete_full_review:specialists_skipped "
                "(review sidecar marks results-and-claims no_empirical despite empirical findings; rerun without --full)"
            )
        emp_na = emp_skip_declared and meta.empirical_finding_count == 0
        required = 7 if (meta.has_empirical_category and not emp_na) else 6
        if bio_na:
            required -= 1
        if disp.specialists_run < required:
            return (
                f"incomplete_full_review:insufficient_specialists "
                f"({disp.specialists_run} < {required}; full pass requires all {required} applicable specialists)"
            )
        return None
    if not meta.subagents_run:
        return (
            "incomplete_full_review:missing_subagents_header "
            "(report header must declare '**Sub-agents run**: <N> specialists ...' to record --full)"
        )
    subagents_text = meta.subagents_run.replace("**", "")
    bio_na = bool(_DOC_BIO_NA_SKIP_RE.search(subagents_text))
    emp_na = meta.empirical_finding_count == 0 and bool(_DOC_EMP_NA_SKIP_RE.search(subagents_text))
    stripped_skips = _ZERO_SKIP_PHRASE_RE.sub("", subagents_text)
    stripped_skips = _DOC_BIO_NA_SKIP_RE.sub("", stripped_skips)
    if emp_na:
        stripped_skips = _DOC_EMP_NA_SKIP_RE.sub("", stripped_skips)
    if _ANY_SKIP_RE.search(stripped_skips):
        return (
            "incomplete_full_review:specialists_skipped "
            "(report header records skipped applicable specialist(s); rerun without --full)"
        )
    required = 7 if (meta.has_empirical_category and not emp_na) else 6
    if bio_na:
        required -= 1
    m_cnt = _SPECIALIST_COUNT_RE.search(subagents_text)
    if not m_cnt:
        return (
            f"incomplete_full_review:unverified_specialist_coverage "
            f"(header does not start with '<N> specialists' covering all {required} applicable specialists; "
            "rerun without --full for targeted re-reviews)"
        )
    ran = int(m_cnt.group(1))
    if ran < required:
        return (
            f"incomplete_full_review:insufficient_specialists "
            f"({ran} < {required}; full pass requires all {required} applicable specialists)"
        )
    return None



def _header_dispatched_subagents(meta: _ReviewReportMeta) -> bool:
    """Return True iff *meta* affirmatively records full applicable specialist coverage in
    independent sub-agents with no in-line, main-session, or thread-limit fallback."""
    if meta.sidecar is not None:
        disp = meta.sidecar.dispatch
        return (
            disp.mode == "subagents"
            and disp.subagents_used >= 1
            and _check_specialist_coverage(meta) is None
        )
    if not meta.subagents_run or meta.ambiguous_header_continuation or meta.ambiguous_compact_header:
        return False
    header = meta.subagents_run.replace("**", "")
    if _check_specialist_coverage(meta) is not None:
        return False
    m_disp = _SPECIALIST_DISPATCH_RE.search(header)
    if not m_disp or int(m_disp.group(1)) <= 0:
        return False
    if _CANONICAL_FALLBACK_CLAUSE_RE.search(header):
        return False
    stripped_inline = _ZERO_INLINE_PHRASE_RE.sub("", header)
    if _INLINE_SUBAGENTS_RE.search(stripped_inline):
        return False
    if _NON_INDEPENDENT_DISPATCH_RE.search(stripped_inline):
        return False
    return True


def _scope_targets_ledger_analysis(
    scope: str | None,
    ledger_analysis: str = "",
    *,
    sidecar: review_report_meta.ReviewSidecarMeta | None = None,
) -> bool:
    """Return True if *scope* (or *sidecar*) targets *ledger_analysis* (or whole repository / unset analysis)."""
    if sidecar is not None:
        if sidecar.scope.kind == "whole_repo":
            return True
        if sidecar.scope.kind == "diff":
            return False
        return _sidecar_analysis_matches(sidecar.scope.analysis, ledger_analysis)
    if not scope:
        return False
    scope_text = scope.replace("**", "")
    target = ledger_analysis.strip()
    if not target:
        return True
    if _WHOLE_REPO_SCOPE_RE.search(scope_text):
        return True
    target_rx = re.sub(r"[-_]+", "[-_]", re.escape(target))
    return bool(
        re.search(
            rf"(?:(?<![A-Za-z0-9_/-])|\banalysis/){target_rx}(?:/|(?![A-Za-z0-9_/-]))",
            scope_text,
            re.IGNORECASE,
        )
    )


def _normalize_repo_relpath(raw: str) -> str | None:
    """Normalize a clean repo-relative POSIX path via the shared review sidecar path helper."""
    return review_report_meta.normalize_repo_relpath(raw)


def _extract_scope_focus_claims(
    scope: str | None,
    ledger: ClaimLedger,
    known_ids: set[str],
    *,
    sidecar: review_report_meta.ReviewSidecarMeta | None = None,
) -> set[str] | None:
    """Extract explicitly focused claim IDs (or claims backed by focused file paths)."""
    path_to_claims: dict[str, set[str]] = defaultdict(set)
    for c in ledger.claims:
        for rel in (*c.scripts, *c.tables, *c.checks, *c.value_files):
            norm = _normalize_repo_relpath(rel)
            if norm is not None:
                path_to_claims[norm].add(c.id)
    if sidecar is not None:
        if sidecar.scope.kind != "scoped":
            return None
        out_sc: set[str] = {cid for cid in sidecar.scope.focus_claims if cid in known_ids}
        for rel_p in sidecar.scope.focus_paths:
            norm = _normalize_repo_relpath(rel_p)
            if norm is not None and norm in path_to_claims:
                out_sc |= path_to_claims[norm]
        if sidecar.scope.cleared_claims:
            out_sc -= set(sidecar.scope.cleared_claims)
        return out_sc
    if not scope:
        return None
    m = _SCOPE_FOCUS_CLAUSE_RE.search(scope.replace("**", ""))
    if not m:
        return None
    raw_list = re.split(
        r"(?:^|\s)(?:cleared\s*:|--cleared(?:\b|=))", m.group(1), maxsplit=1, flags=re.IGNORECASE
    )[0]
    tokens = [tok.strip("` ") for tok in re.split(r"[,\s]+", raw_list) if tok.strip("` ")]
    out: set[str] = set()
    for tok in tokens:
        clean = tok.rstrip(".")
        if tok in known_ids:
            out.add(tok)
        elif clean in known_ids:
            out.add(clean)
        else:
            norm = _normalize_repo_relpath(clean)
            if norm is not None and norm in path_to_claims:
                out |= path_to_claims[norm]
    return out


def _check_full_review_eligibility(
    meta: _ReviewReportMeta,
    *,
    ledger_analysis: str = "",
) -> str | None:
    """Return None when `meta` documents an unscoped full specialist review covering this ledger."""
    if meta.sidecar is not None:
        sc = meta.sidecar
        if sc.scope.kind == "scoped":
            return (
                "incomplete_full_review:report_scope_is_scoped "
                "(review sidecar scope.kind is 'scoped'; rerun ingest-review without --full)"
            )
        if sc.scope.kind == "diff":
            return (
                "incomplete_full_review:incremental_diff_scope "
                "(review sidecar scope.kind is 'diff'; rerun ingest-review without --full)"
            )
        if sc.scope.kind == "whole_analysis" and not _sidecar_analysis_matches(
            sc.scope.analysis, ledger_analysis
        ):
            return (
                f"incomplete_full_review:scope_analysis_mismatch "
                f"(review sidecar scope.analysis {sc.scope.analysis!r} does not match ledger analysis {ledger_analysis!r})"
            )
        if sc.dispatch.mode == "inline":
            return (
                "incomplete_full_review:inline_full_review "
                "(full pass requires independent sub-agents unless the review sidecar records "
                "'fallback_unavailable' or 'fallback_thread_limit'; rerun ingest-review without --full)"
            )
        spec_err = _check_specialist_coverage(meta)
        if spec_err is not None:
            return spec_err
        if sc.dispatch.mode == "subagents" and sc.dispatch.subagents_used < 1:
            return (
                "incomplete_full_review:no_subagents_dispatched "
                "(review sidecar dispatch.subagents_used must be >= 1 for mode 'subagents')"
            )
        return None
    if not meta.scope:
        return (
            "incomplete_full_review:missing_scope_header "
            "(report header must declare an unscoped '**Scope**: ...' line to record --full)"
        )
    scope_text = meta.scope.replace("**", "")
    if _SCOPED_SCOPE_RE.search(scope_text):
        return (
            "incomplete_full_review:report_scope_is_scoped "
            "(rerun ingest-review without --full for scoped/focused passes)"
        )
    if _DIFF_SCOPE_RE.search(scope_text):
        return (
            "incomplete_full_review:incremental_diff_scope "
            "(diff/commit/PR/working-tree reviews do not certify a full whole-analysis pass; "
            "rerun ingest-review without --full)"
        )
    covers_whole_repo = bool(_WHOLE_REPO_SCOPE_RE.search(scope_text))
    covers_whole_analysis = bool(_WHOLE_ANALYSIS_SCOPE_RE.search(scope_text))
    target = ledger_analysis.strip()
    if target:
        target_rx = re.sub(r"[-_]+", "[-_]", re.escape(target))
        names_target = bool(
            re.search(
                rf"(?:(?<![A-Za-z0-9_/-])|\banalysis/){target_rx}(?:/(?![A-Za-z0-9_.-]))?(?![A-Za-z0-9_/-])",
                scope_text,
                re.IGNORECASE,
            )
        )
        explicit_analysis_path = bool(
            re.search(
                rf"(?<![A-Za-z0-9_/-])analysis/{target_rx}(?:/(?![A-Za-z0-9_.-]))?(?![A-Za-z0-9_/-])",
                scope_text,
                re.IGNORECASE,
            )
        )
        if not covers_whole_repo and not (covers_whole_analysis and names_target) and not explicit_analysis_path:
            return (
                f"incomplete_full_review:scope_analysis_mismatch "
                f"('**Scope**:' does not document a whole-analysis or whole-repository pass covering {target!r})"
            )
    elif not covers_whole_repo and not covers_whole_analysis:
        return (
            "incomplete_full_review:scope_not_whole_analysis "
            "('**Scope**:' must document a whole-analysis or whole-repository pass to record --full)"
        )

    if not meta.subagents_run:
        return (
            "incomplete_full_review:missing_subagents_header "
            "(report header must declare '**Sub-agents run**: <N> specialists ...' to record --full)"
        )
    subagents_text = meta.subagents_run.replace("**", "")
    if _SCOPED_SUBAGENTS_RE.search(subagents_text):
        return (
            "incomplete_full_review:subagents_header_marks_scoped_review "
            "(rerun ingest-review without --full for scoped/targeted passes)"
        )
    stripped_inline = _ZERO_INLINE_PHRASE_RE.sub("", subagents_text)
    has_inline = bool(_INLINE_SUBAGENTS_RE.search(stripped_inline))
    unavailable_fallback = bool(_CANONICAL_FALLBACK_CLAUSE_RE.search(subagents_text))
    if has_inline and not unavailable_fallback:
        return (
            "incomplete_full_review:inline_full_review "
            "(full pass requires independent sub-agents unless the report explicitly records "
            "that sub-agents are unavailable on this host; rerun ingest-review without --full)"
        )
    spec_err = _check_specialist_coverage(meta)
    if spec_err is not None:
        return spec_err
    if not unavailable_fallback:
        m_disp = _SPECIALIST_DISPATCH_RE.search(subagents_text)
        if not m_disp or int(m_disp.group(1)) <= 0:
            return (
                "incomplete_full_review:no_subagents_dispatched "
                "(header must record a positive sub-agent count such as '<N> specialists in <K> sub-agents' "
                "or explicitly note that sub-agents are unavailable on this host; "
                "rerun ingest-review without --full)"
            )
    if meta.ambiguous_header_continuation:
        return (
            "incomplete_full_review:ambiguous_compact_header_continuation "
            "(continuation line follows a multi-field Scope/Sub-agents header; "
            "put Scope and Sub-agents run on their own lines or rerun without --full)"
        )
    if meta.ambiguous_compact_header:
        return (
            "incomplete_full_review:ambiguous_compact_header "
            "(Scope or Sub-agents run shares a line with another metadata field; "
            "put Scope and Sub-agents run on their own lines or rerun without --full)"
        )
    return None


def _scan_inline_code_spans(text: str) -> list[tuple[int, int, int, int]]:
    """Locate balanced CommonMark inline code spans as (start, end, inner_start, inner_end)."""
    spans: list[tuple[int, int, int, int]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "\\" and i + 1 < n and text[i + 1] in ("\\", "`"):
            i += 2
            continue
        if text[i] != "`":
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        run_len = j - i
        k = j
        closed = False
        while k < n:
            if text[k] == "`":
                k2 = k
                while k2 < n and text[k2] == "`":
                    k2 += 1
                if (k2 - k) == run_len:
                    spans.append((i, k2, j, k))
                    i = k2
                    closed = True
                    break
                k = k2
            else:
                k += 1
        if not closed:
            i = j
    return spans


def _has_unbalanced_backtick(text: str, spans: list[tuple[int, int, int, int]]) -> bool:
    """Return True if *text* contains any backtick outside balanced inline code spans."""
    pos = 0
    for span_start, span_end, _, _ in spans:
        if "`" in text[pos:span_start]:
            return True
        pos = span_end
    return "`" in text[pos:]


def _split_unquoted(
    text: str,
    seps: frozenset[str],
    masked_spans: Sequence[tuple[int, int]] | None = None,
) -> list[str]:
    """Split *text* on characters in *seps* outside balanced inline code spans."""
    spans: list[tuple[int, int]] = (
        sorted(masked_spans)
        if masked_spans is not None
        else [(s, e) for s, e, _, _ in _scan_inline_code_spans(text)]
    )
    parts: list[str] = []
    span_idx = 0
    n_spans = len(spans)
    start = 0
    i = 0
    n = len(text)
    while i < n:
        while span_idx < n_spans and spans[span_idx][1] <= i:
            span_idx += 1
        if span_idx < n_spans and spans[span_idx][0] <= i < spans[span_idx][1]:
            i = spans[span_idx][1]
            continue
        if text[i] == "\\" and i + 1 < n and (
            text[i + 1] == "\\" or text[i + 1] == "`" or text[i + 1] in seps
        ):
            i += 2
            continue
        if text[i] in seps:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _leading_columns(line: str, start_col: int = 0) -> int:
    """Return leading indentation width in CommonMark columns from *start_col* (tabs advance to multiples of 4)."""
    col = start_col
    for ch in line:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col = (col // 4 + 1) * 4
        else:
            break
    return col - start_col


def _comment_state_after_line(line: str, in_comment: bool) -> tuple[bool, bool]:
    """Scan HTML comment openers/closers on *line* outside inline code spans.

    Returns ``(exclude_this_line, still_in_comment)``.
    """
    if in_comment:
        close_idx = line.find("-->")
        if close_idx == -1:
            return True, True
        rest = line[close_idx + 3:]
        _, still_open = _comment_state_after_line(rest, False)
        return True, still_open

    stripped = line.lstrip()
    is_block_opener = stripped.startswith("<!--")
    spans = [(s, e) for s, e, _, _ in _scan_inline_code_spans(line)]
    cur = False
    pos = 0
    n = len(line)
    span_idx = 0
    n_spans = len(spans)
    while pos < n:
        if not cur:
            while span_idx < n_spans and spans[span_idx][1] <= pos:
                span_idx += 1
            if span_idx < n_spans and spans[span_idx][0] <= pos < spans[span_idx][1]:
                pos = spans[span_idx][1]
                continue
            if line.startswith("<!--", pos):
                cur = True
                pos += 4
                continue
            pos += 1
        else:
            close_idx = line.find("-->", pos)
            if close_idx == -1:
                break
            cur = False
            pos = close_idx + 3
    return is_block_opener, cur


def _mark_excluded_code_and_comment_lines(
    tagged_lines: Sequence[tuple[str, bool]],
) -> set[int]:
    """Identify unfenced CommonMark indented code blocks, list-indented fenced code blocks,
    list-marker lines with 5+ spaces of code padding, and block/inline HTML comments."""
    excluded: set[int] = set()
    prev_blank_or_start = True
    in_indented_code = False
    in_comment = False
    list_stack: list[int] = []
    list_fence: tuple[str, int] | None = None
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        if in_comment:
            excluded.add(idx)
            _, in_comment = _comment_state_after_line(line, True)
            if not in_comment:
                prev_blank_or_start = True
                in_indented_code = False
            continue
        if list_fence is not None:
            excluded.add(idx)
            marker, max_close_indent = list_fence
            stripped_close = line.strip()
            indent_close = _leading_columns(line)
            if (
                stripped_close
                and indent_close <= max_close_indent
                and stripped_close[0] == marker[0]
                and set(stripped_close) == {marker[0]}
                and len(stripped_close) >= len(marker)
            ):
                list_fence = None
                prev_blank_or_start = True
            continue
        if is_fenced:
            prev_blank_or_start = True
            in_indented_code = False
            list_stack.clear()
            continue
        stripped = line.strip()
        if not stripped:
            prev_blank_or_start = True
            continue
        indent = _leading_columns(line)
        if in_indented_code:
            active_col = list_stack[-1] if list_stack else 0
            if indent >= active_col + 4:
                excluded.add(idx)
                prev_blank_or_start = False
                continue
            in_indented_code = False
        if prev_blank_or_start:
            while list_stack and indent < list_stack[-1]:
                list_stack.pop()
        active_col = list_stack[-1] if list_stack else 0
        m_fence = _LIST_FENCE_OPEN_RE.match(stripped)
        if m_fence and indent <= active_col + 3:
            f_marker, f_info = m_fence.group(1), m_fence.group(2)
            if not (f_marker[0] == "`" and "`" in f_info):
                excluded.add(idx)
                list_fence = (f_marker, active_col + 3)
                in_indented_code = False
                prev_blank_or_start = False
                continue
        if prev_blank_or_start and indent >= active_col + 4:
            excluded.add(idx)
            in_indented_code = True
            prev_blank_or_start = False
            continue
        is_block_comment, still_in_comment = _comment_state_after_line(line, False)
        if is_block_comment:
            excluded.add(idx)
            in_comment = still_in_comment
            prev_blank_or_start = not still_in_comment
            continue
        if _BLOCK_ATX_HEADING_RE.match(stripped) or _THEMATIC_BREAK_RE.fullmatch(stripped):
            prev_blank_or_start = True
            while list_stack and indent < list_stack[-1]:
                list_stack.pop()
            continue
        m_list = _LIST_ITEM_RE.match(stripped)
        if m_list:
            m_marker = re.match(r"^(?:[-*+]|\d+[.)])", stripped)
            marker_len = m_marker.end() if m_marker else 1
            after_marker = stripped[marker_len:]
            pad_cols = _leading_columns(after_marker, start_col=indent + marker_len)
            while list_stack and indent < list_stack[-1]:
                list_stack.pop()
            if pad_cols >= 5:
                # CommonMark 5.2: 1 mandatory space + 4+ spaces starts an indented code block inside the item.
                excluded.add(idx)
                in_indented_code = True
                list_stack.append(indent + marker_len + 1)
                prev_blank_or_start = False
                continue
            item_content_col = indent + marker_len + pad_cols
            list_stack.append(item_content_col)
            after_text = after_marker.lstrip()
            m_ifence = _LIST_FENCE_OPEN_RE.match(after_text)
            if m_ifence and not (m_ifence.group(1)[0] == "`" and "`" in m_ifence.group(2)):
                excluded.add(idx)
                list_fence = (m_ifence.group(1), item_content_col + 3)
                prev_blank_or_start = False
                continue
        elif prev_blank_or_start and indent == 0:
            list_stack.clear()
        if still_in_comment:
            in_comment = True
        prev_blank_or_start = False
    return excluded


def _mark_blockquote_lines(
    tagged_lines: Sequence[tuple[str, bool]],
    excluded_code_or_comment: set[int],
) -> set[int]:
    """Identify blockquote lines (including CommonMark lazy continuations)."""
    excluded: set[int] = set()
    in_blockquote = False
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        if is_fenced or idx in excluded_code_or_comment:
            in_blockquote = False
            continue
        stripped = line.strip()
        if not stripped:
            in_blockquote = False
            continue
        if stripped.startswith(">"):
            excluded.add(idx)
            bq_inner = stripped.lstrip("> \t")
            in_blockquote = bool(bq_inner) and not (
                _BLOCK_ATX_HEADING_RE.match(bq_inner)
                or bq_inner.startswith(("```", "~~~", "<!--"))
                or _THEMATIC_BREAK_RE.fullmatch(bq_inner)
            )
            continue
        if in_blockquote:
            if (
                _BLOCK_ATX_HEADING_RE.match(stripped)
                or _THEMATIC_BREAK_RE.fullmatch(stripped)
                or _LIST_ITEM_RE.match(stripped)
                or stripped.startswith("|")
            ):
                in_blockquote = False
            else:
                excluded.add(idx)
    return excluded


def _mark_markdown_table_lines(
    tagged_lines: Sequence[tuple[str, bool]],
    indented_code: set[int],
    excluded_blocks: set[int],
) -> set[int]:
    """Identify GFM Markdown table lines (including pipe-free single-cell body rows) via delimiter rows."""
    table_lines: set[int] = set()
    n = len(tagged_lines)
    idx = 0
    while idx < n:
        line, is_fenced = tagged_lines[idx]
        if is_fenced or idx in indented_code or idx in excluded_blocks:
            idx += 1
            continue
        if (
            idx > 0
            and _is_gfm_table_delimiter(line)
            and not tagged_lines[idx - 1][1]
            and (idx - 1) not in indented_code
            and (idx - 1) not in excluded_blocks
            and "|" in tagged_lines[idx - 1][0]
            and tagged_lines[idx - 1][0].strip()
        ):
            table_lines.add(idx - 1)
            table_lines.add(idx)
            j = idx + 1
            while j < n:
                row, row_fenced = tagged_lines[j]
                row_stripped = row.strip()
                if (
                    row_fenced
                    or j in indented_code
                    or j in excluded_blocks
                    or not row_stripped
                    or _BLOCK_ATX_HEADING_RE.match(row_stripped)
                    or row_stripped.startswith(">")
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


def _paragraph_code_span_map(
    tagged_lines: Sequence[tuple[str, bool]],
    indented_code: set[int],
    excluded_blocks: set[int],
    table_lines: set[int],
) -> tuple[set[int], dict[int, int], dict[int, list[tuple[int, int]]]]:
    """Scan CommonMark inline code spans within each Markdown block.

    Flushes at fenced blocks, indented code blocks, blockquotes, HTML comments,
    blank lines, ATX headings, thematic breaks, table rows, and list-item starts
    so unmatched backticks in one list item or block never pair across block
    boundaries. Also records ``span_opener_line[idx]`` for lines continuing a
    multiline code span opened by an earlier line in the same block.
    """
    lines_in_span: set[int] = set()
    span_opener_line: dict[int, int] = {}
    line_masked: dict[int, list[tuple[int, int]]] = {}

    def _flush_para(para_indices: list[int]) -> None:
        if not para_indices:
            return
        offsets: list[tuple[int, int, int]] = []
        pos = 0
        parts: list[str] = []
        for idx in para_indices:
            line = tagged_lines[idx][0]
            parts.append(line)
            offsets.append((idx, pos, pos + len(line)))
            pos += len(line) + 1
        para_text = "\n".join(parts)
        for span_start, span_end, _, _ in _scan_inline_code_spans(para_text):
            opener_idx: int | None = None
            for idx, ls, le in offsets:
                if ls <= span_start < le:
                    opener_idx = idx
                    break
            for idx, ls, le in offsets:
                if span_start < ls < span_end:
                    lines_in_span.add(idx)
                    if opener_idx is not None:
                        span_opener_line[idx] = opener_idx
                if span_start < le and span_end > ls:
                    line_masked.setdefault(idx, []).append(
                        (max(span_start, ls) - ls, min(span_end, le) - ls)
                    )

    para: list[int] = []
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        stripped = line.strip()
        if (
            is_fenced
            or idx in indented_code
            or idx in excluded_blocks
            or not stripped
            or _BLOCK_ATX_HEADING_RE.match(stripped)
            or stripped.startswith(">")
            or _THEMATIC_BREAK_RE.fullmatch(stripped)
        ):
            _flush_para(para)
            para = []
            continue
        if stripped.startswith("|") or idx in table_lines:
            _flush_para(para)
            _flush_para([idx])
            para = []
            continue
        if _LIST_ITEM_RE.match(stripped):
            _flush_para(para)
            para = [idx]
            continue
        para.append(idx)
    _flush_para(para)
    return lines_in_span, span_opener_line, line_masked


def _shift_spans(
    spans: Sequence[tuple[int, int]], offset: int, limit: int
) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in spans:
        ns = max(0, s - offset)
        ne = min(limit, e - offset)
        if ns < ne:
            out.append((ns, ne))
    return out


def _normalize_ledger_tag_key(raw_key: str) -> str:
    lowered = " ".join(raw_key.lower().split())
    if lowered in ("claim", "claims"):
        return "claims"
    if lowered in ("blocking", "type"):
        return "blocking"
    if lowered == "claim ledger snapshot":
        return "snapshot"
    if lowered == "scope":
        return "scope"
    if lowered == "sub-agents run":
        return "subagents"
    return lowered


def _claims_val_has_trailing_comma(val: str) -> bool:
    """Return True if *val* ends with a trailing comma (bare or at the end of a code span)."""
    text = val.rstrip()
    if not text:
        return False
    if text.endswith(","):
        return True
    spans = _scan_inline_code_spans(text)
    if spans and spans[-1][1] == len(text):
        return text[spans[-1][2]:spans[-1][3]].rstrip().endswith(",")
    return False


def _iter_metadata_fields(
    tagged_lines: Sequence[tuple[str, bool]],
    *,
    include_header_fields: bool = False,
) -> Iterator[tuple[str, str]]:
    """Yield ``(normalized_key, raw_value)`` pairs from structured Markdown metadata lines.

    Recognizes standalone metadata lines, bullet metadata lines (`-`, `*`, `+`),
    multi-field pipe/semicolon metadata strips, Markdown table rows (e.g. report
    header tables), immediate single-line Markdown soft wraps, comma-wrapped
    claim lists (including commas inside backticks), and indented continuations
    for ``Scope`` / ``Sub-agents run`` headers, while ignoring fenced blocks,
    indented code blocks, single- and multiline inline code spans, blockquotes,
    and prose mentions.
    """
    tag_re = _HEADER_TAG_PREFIX_RE if include_header_fields else _LEDGER_TAG_PREFIX_RE
    n_lines = len(tagged_lines)
    indented_code = _mark_excluded_code_and_comment_lines(tagged_lines)
    excluded_blocks = _mark_blockquote_lines(tagged_lines, indented_code)
    table_lines = _mark_markdown_table_lines(tagged_lines, indented_code, excluded_blocks)
    lines_in_span, span_opener_line, line_masked = _paragraph_code_span_map(
        tagged_lines, indented_code, excluded_blocks, table_lines
    )
    for idx, (line, is_fenced) in enumerate(tagged_lines):
        if is_fenced or idx in indented_code or idx in excluded_blocks or idx in lines_in_span:
            continue
        lead_ws = len(line) - len(line.lstrip())
        stripped = line[lead_ws:].rstrip()
        if not stripped:
            continue
        stripped_spans = _shift_spans(line_masked.get(idx, ()), lead_ws, len(stripped))

        # 1. Markdown table row (with or without outer pipes): recognized in report headers
        #    for snapshot extraction only (never finding evidence tables, Scope, or Sub-agents).
        if stripped.startswith("|") or idx in table_lines:
            if not include_header_fields:
                continue
            for cell in _split_unquoted(stripped, frozenset({"|"}), masked_spans=stripped_spans):
                cell = cell.strip()
                if not cell:
                    continue
                raw_semi = _split_unquoted(cell, frozenset({";"}))
                non_empty_semi = [p.strip() for p in raw_semi if p.strip()]
                m_cell_first = _META_TAG_PREFIX_RE.match(non_empty_semi[0]) if non_empty_semi else None
                cell_first_key = (
                    " ".join(m_cell_first.group(1).lower().split()) if m_cell_first else ""
                )
                if (
                    len(raw_semi) > 1
                    and non_empty_semi
                    and m_cell_first is not None
                    and cell_first_key not in _PROSE_FIELD_KEYS
                    and all(_META_TAG_PREFIX_RE.match(p) for p in non_empty_semi)
                ):
                    cell_segs = non_empty_semi
                else:
                    cell_segs = [cell]
                for seg in cell_segs:
                    m = _LEDGER_TAG_PREFIX_RE.match(seg)
                    if m and _normalize_ledger_tag_key(m.group(1)) == "snapshot":
                        yield ("snapshot", m.group(2).strip())
            continue

        # 2. Metadata / list-item line.
        m_bullet = _LIST_ITEM_RE.match(stripped)
        bullet_len = m_bullet.end() if m_bullet else 0
        body_line = stripped[bullet_len:]
        body_spans = _shift_spans(stripped_spans, bullet_len, len(body_line))
        if include_header_fields:
            m_first = _META_TAG_PREFIX_RE.match(body_line)
            if not m_first:
                continue
            first_key = " ".join(m_first.group(1).lower().split())
            strip_part_re = _META_TAG_PREFIX_RE
            allow_strip = first_key not in _PROSE_FIELD_KEYS
        else:
            # In finding bodies, only allowlisted ledger tags (**Claims**, **Blocking**, **Type**)
            # may start a metadata line — preventing evidence tables or prose fields
            # (e.g. '**Previous review**: F4 | **Claims**: C3') from matching — while permitting
            # sibling metadata fields (e.g. '**Confidence**: high', '**Note**: checked') in strips.
            if not _LEDGER_TAG_PREFIX_RE.match(body_line):
                continue
            strip_part_re = _META_TAG_PREFIX_RE
            allow_strip = True

        raw_pipe = _split_unquoted(body_line, frozenset({"|"}), masked_spans=body_spans)
        non_empty_pipe = [p.strip() for p in raw_pipe if p.strip()]
        raw_semi = _split_unquoted(body_line, frozenset({";"}), masked_spans=body_spans)
        non_empty_semi = [p.strip() for p in raw_semi if p.strip()]
        if (
            allow_strip
            and len(non_empty_pipe) > 1
            and all(strip_part_re.match(p) for p in non_empty_pipe)
        ):
            segments = non_empty_pipe
        elif (
            allow_strip
            and len(non_empty_semi) > 1
            and all(strip_part_re.match(p) for p in non_empty_semi)
        ):
            segments = non_empty_semi
        else:
            segments = [body_line]

        has_non_ledger_header_sibling = False
        if include_header_fields and len(segments) > 1:
            for seg_check in segments:
                mc = _META_TAG_PREFIX_RE.match(seg_check)
                if mc and _normalize_ledger_tag_key(mc.group(1)) not in (
                    "scope",
                    "subagents",
                    "snapshot",
                ):
                    has_non_ledger_header_sibling = True
                    break

        for seg in segments:
            m = tag_re.match(seg)
            if not m:
                continue
            key = _normalize_ledger_tag_key(m.group(1))
            val = m.group(2).strip()
            if len(segments) == 1:
                next_idx = idx + 1
                if key in ("scope", "subagents"):
                    # Fold indented continuations (including sub-bullets such as '- focus: C1',
                    # '- **Coverage**: focused review of C1', or '- **Skipped**: Bioinformatics')
                    # and unindented paragraph soft wraps (such as '(focus: C1)').
                    while next_idx < n_lines:
                        next_line, next_fenced = tagged_lines[next_idx]
                        if (
                            next_fenced
                            or next_idx in indented_code
                            or next_idx in excluded_blocks
                            or next_idx in table_lines
                            or next_idx in lines_in_span
                        ):
                            break
                        next_stripped = next_line.strip()
                        if not next_stripped:
                            break
                        is_indented = next_line.startswith((" ", "\t"))
                        if is_indented:
                            if next_stripped.startswith(("**", "#")):
                                break
                        else:
                            if (
                                _SOFT_WRAP_STOP_RE.match(next_stripped)
                                or _META_TAG_PREFIX_RE.match(next_stripped)
                                or next_stripped.startswith("**")
                            ):
                                break
                        val = f"{val} {next_stripped}".strip()
                        next_idx += 1
                elif key == "blocking":
                    # Preserve soft-wrapped Blocking values (including lowercase/parenthetical continuations
                    # like 'no\ndecision yet' or 'no\n(pending)' and wrapped backticked rationale, even when
                    # the value itself starts on the line below '**Blocking**:') without swallowing a
                    # capitalized following sentence such as 'Note.' or 'Details.'.
                    line_cols = _leading_columns(line)
                    consumed_lines = {idx}
                    while next_idx < n_lines:
                        next_line, next_fenced = tagged_lines[next_idx]
                        in_own_span = span_opener_line.get(next_idx) in consumed_lines
                        if (
                            next_fenced
                            or next_idx in indented_code
                            or next_idx in excluded_blocks
                            or next_idx in table_lines
                            or (next_idx in lines_in_span and not in_own_span)
                        ):
                            break
                        next_stripped = next_line.strip()
                        if (
                            not next_stripped
                            or _SOFT_WRAP_STOP_RE.match(next_stripped)
                            or _META_TAG_PREFIX_RE.match(next_stripped)
                        ):
                            break
                        need_cont = (
                            not val
                            or in_own_span
                            or _has_unbalanced_backtick(val, _scan_inline_code_spans(val))
                            or val.count("(") > val.count(")")
                            or next_stripped[0].islower()
                            or next_stripped.startswith("(")
                            or _leading_columns(next_line) > line_cols
                        )
                        if not need_cont:
                            break
                        val = f"{val} {next_stripped}".strip() if val else next_stripped
                        consumed_lines.add(next_idx)
                        next_idx += 1
                else:
                    # Preserve Markdown soft wraps (**Claims:**\nC1) and comma-wrapped claim lists
                    # (including wrapped claims inside a code span opened by this field).
                    consumed_lines = {idx}
                    while next_idx < n_lines:
                        next_line, next_fenced = tagged_lines[next_idx]
                        in_own_span = span_opener_line.get(next_idx) in consumed_lines
                        need_cont = (
                            not val
                            or (
                                key == "claims"
                                and (
                                    _claims_val_has_trailing_comma(val)
                                    or (
                                        in_own_span
                                        and _has_unbalanced_backtick(
                                            val, _scan_inline_code_spans(val)
                                        )
                                    )
                                )
                            )
                        )
                        if not need_cont:
                            break
                        if (
                            next_fenced
                            or next_idx in indented_code
                            or next_idx in excluded_blocks
                            or next_idx in table_lines
                            or (next_idx in lines_in_span and not in_own_span)
                        ):
                            break
                        next_stripped = next_line.strip()
                        if (
                            not next_stripped
                            or _SOFT_WRAP_STOP_RE.match(next_stripped)
                            or _META_TAG_PREFIX_RE.match(next_stripped)
                        ):
                            break
                        val = f"{val} {next_stripped}".strip() if val else next_stripped
                        consumed_lines.add(next_idx)
                        next_idx += 1
                        if key != "claims":
                            break
            elif key in ("scope", "subagents"):
                if has_non_ledger_header_sibling:
                    yield ("ambiguous_compact_header", "true")
                if idx + 1 < n_lines:
                    next_line, next_fenced = tagged_lines[idx + 1]
                    next_stripped = next_line.strip()
                    next_indented = next_line.startswith((" ", "\t"))
                    if (
                        not next_fenced
                        and (idx + 1) not in indented_code
                        and (idx + 1) not in excluded_blocks
                        and (idx + 1) not in table_lines
                        and next_stripped
                        and (
                            (next_indented and not next_stripped.startswith(("**", "#")))
                            or (
                                not next_indented
                                and not _SOFT_WRAP_STOP_RE.match(next_stripped)
                                and not _META_TAG_PREFIX_RE.match(next_stripped)
                                and not next_stripped.startswith("**")
                            )
                        )
                    ):
                        yield ("ambiguous_header_continuation", "true")
            yield (key, val)


def _parse_declared_claims_detailed(raw: str) -> tuple[list[str], bool]:
    """Parse claim IDs from an inline ``**Claims**:`` tag and note whether the final token was unquoted.

    Recognizes balanced CommonMark inline code spans (including padded spans
    such as `` ` C1 ` `` and multi-claim spans such as `` `C1, C2` ``) only
    when delimited by commas, whitespace, or string boundaries, and strips a
    single trailing sentence terminator (``.`` / ``;``) placed *outside* a
    balanced code span (e.g. `` `C1`. ``). Bare trailing punctuation is
    preserved so ingestion can match exact registered IDs like ``C1.`` before
    falling back to sentence-punctuation stripping. Unbalanced backticks,
    dangling trailing commas (bare or inside backticks), and glued suffixes are
    preserved verbatim so ingestion fails closed.
    """
    text = raw.strip()
    if not text:
        return [], False
    spans = _scan_inline_code_spans(text)
    if spans and spans[-1][1] < len(text) and text[spans[-1][1]:].strip() in (".", ";"):
        text = text[:spans[-1][1]].rstrip()
    if not text:
        return [], False
    trailing_comma = _claims_val_has_trailing_comma(text)
    tokens: list[str] = []
    last_from_span = False
    pos = 0
    n = len(text)
    for span_start, span_end, inner_start, inner_end in spans:
        left_ok = span_start == pos or text[span_start - 1] in " \t,"
        right_ok = span_end == n or text[span_end] in " \t,"
        if not (left_ok and right_ok):
            continue
        for tok in re.split(r"[,\s]+", text[pos:span_start]):
            if tok:
                tokens.append(tok)
                last_from_span = False
        inner = text[inner_start:inner_end].strip()
        inner_toks = [tok for tok in re.split(r"[,\s]+", inner) if tok]
        if inner_toks:
            tokens.extend(inner_toks)
        else:
            tokens.append(text[span_start:span_end])
        last_from_span = True
        pos = span_end
    for tok in re.split(r"[,\s]+", text[pos:]):
        if tok:
            tokens.append(tok)
            last_from_span = False
    if trailing_comma:
        tokens.append(",")
        last_from_span = False
    return tokens, (bool(tokens) and not last_from_span)


def _parse_declared_claims(raw: str) -> list[str]:
    """Parse comma/whitespace-separated claim IDs from an inline ``**Claims**:`` tag."""
    return _parse_declared_claims_detailed(raw)[0]


def _parse_blocking_value(raw: str) -> str | None:
    """Parse a ``**Blocking**:`` / ``**Type**:`` value, rejecting dangling backticks and
    uncertain non-blocking prose while allowing parenthetical rationale after affirmative yes."""
    text = raw.strip()
    if not text:
        return None
    spans = _scan_inline_code_spans(text)
    if _has_unbalanced_backtick(text, spans):
        return None
    token: str | None = None
    rest = ""
    if spans and spans[0][0] == 0:
        _, span_end, inner_start, inner_end = spans[0]
        rest = text[span_end:]
        token = text[inner_start:inner_end].strip().lower()
    else:
        m = _BLOCKING_TOKEN_RE.match(text)
        if m:
            token = m.group(1).lower()
            rest = m.group(2)
    if token in ("yes", "true", "epistemic", "blocking"):
        return "epistemic" if (not rest or not re.match(r"[A-Za-z0-9_-]", rest)) else None
    if token in ("no", "false", "hygiene", "todo", "nonblocking", "non-blocking"):
        return "hygiene" if _TRAILING_PUNCT_RE.fullmatch(rest) else None
    return None


def _parse_snapshot_value(raw: str) -> str | None:
    """Parse a ``**Claim ledger snapshot**:`` sha256 digest, rejecting dangling backticks."""
    text = raw.strip()
    if not text:
        return None
    spans = _scan_inline_code_spans(text)
    if _has_unbalanced_backtick(text, spans):
        return None
    if spans and spans[0][0] == 0:
        _, span_end, inner_start, inner_end = spans[0]
        rest = text[span_end:]
        if not _SNAPSHOT_REST_RE.fullmatch(rest):
            return None
        candidate = text[inner_start:inner_end].strip()
        if _SNAPSHOT_HASH_FULL_RE.fullmatch(candidate):
            return candidate
        return None
    m = _SNAPSHOT_HASH_RE.match(text)
    if m:
        return m.group(1)
    return None


def parse_review_report(path: Path, repo_root: Path | None = None) -> list[ParsedFinding]:
    """Validate structure and parse findings from a 6- or 7-category Mycelium `/review` report."""
    findings, _ = _parse_review_report_with_meta(path, repo_root)
    return findings


def _parse_review_report_with_meta(
    path: Path, repo_root: Path | None = None
) -> tuple[list[ParsedFinding], _ReviewReportMeta]:
    """Validate structure, parse findings, and extract metadata from ``<report>.meta.json`` (preferred)
    or legacy Markdown headers/tags outside code fences."""
    if repo_root is not None:
        root_abs: Path | None = Path(os.path.abspath(repo_root))
    else:
        root_abs = None
    try:
        raw_bytes, md_stat, sidecar_target, sidecar_bytes, sc_stat = (
            review_report_meta.read_report_and_optional_sidecar_bytes(path, root=root_abs)
        )
    except review_report_meta.ReviewSidecarError as exc:
        raise ClaimLedgerError(str(exc)) from exc
    md_sha256 = review_report_meta.sha256_bytes(raw_bytes)
    try:
        raw_lines = raw_bytes.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise ClaimLedgerError(f"Invalid UTF-8 in review report {path}: {exc}") from exc

    has_sidecar = sidecar_bytes is not None

    unclosed = fences.unclosed_fence_line(raw_lines)
    if unclosed is not None:
        raise ClaimLedgerError(f"Invalid review report {path}: unclosed code fence at line {unclosed}")
    tagged = list(fences.mark_fenced(raw_lines))

    tally_index = next(
        (idx for idx, (line, is_fenced) in enumerate(tagged) if not is_fenced and line == "## Finding tally"),
        None,
    )
    findings_index = next(
        (idx for idx, (line, is_fenced) in enumerate(tagged) if not is_fenced and line == "## Findings"),
        None,
    )
    if findings_index is None:
        raise ClaimLedgerError(f"Invalid review report {path}: missing '## Findings' section")
    if tally_index is None:
        raise ClaimLedgerError(f"Invalid review report {path}: missing '## Finding tally' section")
    if findings_index > tally_index:
        raise ClaimLedgerError(
            f"Invalid review report {path}: '## Findings' must precede '## Finding tally'"
        )

    header_snapshot: str | None = None
    header_scope: str | None = None
    header_subagents: str | None = None
    ambiguous_header_continuation = False
    ambiguous_compact_header = False
    if not has_sidecar:
        header_end = next(
            (idx for idx, (line, is_fenced) in enumerate(tagged[:findings_index]) if not is_fenced and line.startswith("## ")),
            findings_index,
        )
        header_snapshots_seen: list[str | None] = []
        header_scopes_seen: list[str] = []
        header_subagents_seen: list[str] = []
        for key, val in _iter_metadata_fields(tagged[:header_end], include_header_fields=True):
            if key == "ambiguous_header_continuation":
                ambiguous_header_continuation = True
            elif key == "ambiguous_compact_header":
                ambiguous_compact_header = True
            elif key == "snapshot":
                header_snapshots_seen.append(_parse_snapshot_value(val))
            elif key == "scope" and val:
                header_scopes_seen.append(val)
            elif key == "subagents" and val:
                header_subagents_seen.append(val)
        valid_snaps = {s for s in header_snapshots_seen if s is not None}
        header_snapshot = (
            next(iter(valid_snaps))
            if len(valid_snaps) == 1 and all(s is not None for s in header_snapshots_seen)
            else None
        )
        header_scope = header_scopes_seen[0] if header_scopes_seen else None
        if len(set(header_scopes_seen)) > 1:
            ambiguous_compact_header = True
        header_subagents = header_subagents_seen[0] if header_subagents_seen else None
        if len(set(header_subagents_seen)) > 1:
            ambiguous_compact_header = True
    extra_findings_after_tally = any(
        not is_fenced and line == "## Findings"
        for line, is_fenced in tagged[tally_index + 1:]
    )
    if extra_findings_after_tally:
        raise ClaimLedgerError(
            f"Invalid review report {path}: unexpected '## Findings' section after '## Finding tally'"
        )
    for line, is_fenced in tagged[tally_index + 1:]:
        if is_fenced:
            continue
        m_after = _FINDING_RE.match(line)
        if m_after:
            raise ClaimLedgerError(
                f"Invalid review report {path}: finding F{m_after.group(1)} appears after '## Finding tally'"
            )

    findings: list[ParsedFinding] = []
    ids: list[int] = []
    counts: Counter[tuple[str, str]] = Counter()
    categories_seen: set[str] = set()
    in_findings = False
    category = ""
    severity = ""
    current_id = ""
    current_title = ""
    current_cat = ""
    current_sev = ""
    all_body_lines: list[str] = []
    body_tagged_lines: list[tuple[str, bool]] = []

    def _flush() -> None:
        nonlocal current_id, current_title, current_cat, current_sev, all_body_lines, body_tagged_lines
        if not current_id:
            return
        body = "\n".join(all_body_lines).strip()
        metadata_conflicts: list[str] = []
        declared_claims: list[str] = []
        declared_claims_final_unquoted = False
        declared_kind: str | None = None
        if not has_sidecar:
            claims_entries: list[tuple[list[str], bool]] = []
            blocking_entries: list[str | None] = []
            for key, val in _iter_metadata_fields(body_tagged_lines):
                if key == "claims":
                    claims_entries.append(_parse_declared_claims_detailed(val))
                elif key == "blocking":
                    blocking_entries.append(_parse_blocking_value(val))
            if len(claims_entries) == 1:
                declared_claims, declared_claims_final_unquoted = claims_entries[0]
            elif len(claims_entries) > 1:
                first_ids = claims_entries[0][0]
                if first_ids and all(ids == first_ids for ids, _ in claims_entries[1:]):
                    declared_claims, declared_claims_final_unquoted = claims_entries[0]
                else:
                    metadata_conflicts.append("conflicting_claims_tags")
            if len(blocking_entries) == 1:
                declared_kind = blocking_entries[0]
            elif len(blocking_entries) > 1:
                first_kind = blocking_entries[0]
                if first_kind is not None and all(k == first_kind for k in blocking_entries[1:]):
                    declared_kind = first_kind
                else:
                    metadata_conflicts.append("conflicting_blocking_tags")
        fhash = _sha256_text(
            _canonical_json({
                "id": current_id,
                "title": current_title,
                "category": current_cat,
                "severity": current_sev,
                "body": body,
            })
        )
        findings.append(
            ParsedFinding(
                id=current_id,
                title=current_title,
                category=current_cat,
                severity=current_sev,
                finding_hash=fhash,
                declared_claims=declared_claims,
                declared_claims_final_unquoted=declared_claims_final_unquoted,
                declared_kind=declared_kind,
                metadata_conflicts=metadata_conflicts,
                body=body,
            )
        )
        current_id = ""
        current_title = ""
        current_cat = ""
        current_sev = ""
        all_body_lines = []
        body_tagged_lines = []

    for idx, (line, is_fenced) in enumerate(tagged):
        if idx >= tally_index:
            _flush()
            break
        if is_fenced:
            if current_id:
                all_body_lines.append(line)
                body_tagged_lines.append((line, True))
            continue
        if line == "## Findings":
            in_findings = True
            continue
        if in_findings and line.startswith("## ") and line != "## Findings":
            _flush()
            in_findings = False
            category = ""
            severity = ""
            continue
        if not in_findings:
            m_out = _FINDING_RE.match(line)
            if m_out:
                raise ClaimLedgerError(
                    f"Invalid review report {path}: finding F{m_out.group(1)} appears outside '## Findings'"
                )
            continue
        if line.startswith("### ") and not line.startswith("#### "):
            _flush()
            category = line[4:].strip()
            categories_seen.add(category)
            severity = ""
            continue
        if line in ("#### Major", "#### Minor"):
            _flush()
            severity = line[5:].strip()
            continue
        m = _FINDING_RE.match(line)
        if m:
            _flush()
            if not category or severity not in ("Major", "Minor"):
                raise ClaimLedgerError(
                    f"Invalid review report {path}: finding F{m.group(1)} lacks category/severity context"
                )
            ids.append(int(m.group(1)))
            counts[(category, severity)] += 1
            current_id = f"F{m.group(1)}"
            current_title = m.group(2).strip()
            current_cat = category
            current_sev = severity.lower()
            continue
        if current_id:
            all_body_lines.append(line)
            body_tagged_lines.append((line, False))

    _flush()

    if ids != list(range(1, len(ids) + 1)):
        observed = ", ".join(f"F{num}" for num in ids) or "none"
        raise ClaimLedgerError(
            f"Invalid review report {path}: finding IDs must be unique and consecutive from F1 "
            f"in top-to-bottom order (got {observed})"
        )
    unexpected_cats = sorted(categories_seen - EXPECTED_REVIEW_CATEGORIES)
    if unexpected_cats:
        raise ClaimLedgerError(
            f"Invalid review report {path}: unexpected finding categories: {', '.join(unexpected_cats)}"
        )

    tally: dict[str, tuple[int, int, int]] = {}
    for idx in range(tally_index + 1, len(tagged)):
        line, is_fenced = tagged[idx]
        if is_fenced:
            continue
        if line.startswith("## "):
            break
        mt = _TABLE_ROW_RE.match(line)
        if not mt:
            continue
        cells = [_clean_tally_cell(c) for c in mt.group(1).split("|")]
        if len(cells) != 4 or cells[0] in {"Category", "---"} or set(cells[0]) <= {"-", ":"}:
            continue
        if cells[0] in tally:
            raise ClaimLedgerError(f"Invalid review report {path}: duplicate tally row for {cells[0]!r}")
        try:
            tally[cells[0]] = (int(cells[1]), int(cells[2]), int(cells[3]))
        except ValueError as exc:
            raise ClaimLedgerError(
                f"Invalid review report {path}: non-numeric tally row for {cells[0]!r}"
            ) from exc

    unexpected_rows = sorted(set(tally) - EXPECTED_REVIEW_CATEGORIES - {"Total"})
    if unexpected_rows:
        raise ClaimLedgerError(
            f"Invalid review report {path}: unexpected tally rows: {', '.join(unexpected_rows)}"
        )

    if has_sidecar:
        required_categories = set(EXPECTED_REVIEW_CATEGORIES)
    else:
        required_categories = set(CORE_REVIEW_CATEGORIES)
        if (
            "Empirical claims & results" in categories_seen
            or "Empirical claims & results" in tally
        ):
            required_categories.add("Empirical claims & results")
    missing_rows = sorted(required_categories - set(tally))
    if missing_rows:
        raise ClaimLedgerError(
            f"Invalid review report {path}: missing category tally rows: {', '.join(missing_rows)}"
        )

    expected_total = (
        sum(v for (_, sev), v in counts.items() if sev == "Major"),
        sum(v for (_, sev), v in counts.items() if sev == "Minor"),
        len(ids),
    )
    if tally.get("Total") != expected_total:
        raise ClaimLedgerError(
            f"Invalid review report {path}: global tally {tally.get('Total')} does not match findings {expected_total}"
        )
    for cat in sorted(required_categories):
        expected = (
            counts[(cat, "Major")],
            counts[(cat, "Minor")],
            counts[(cat, "Major")] + counts[(cat, "Minor")],
        )
        if tally.get(cat) != expected:
            raise ClaimLedgerError(
                f"Invalid review report {path}: category tally for {cat!r} {tally.get(cat)} does not match {expected}"
            )

    sidecar_meta: review_report_meta.ReviewSidecarMeta | None = None
    sidecar_sha256: str | None = None
    sidecar_mtime_ns: int | None = None
    if has_sidecar:
        assert sidecar_bytes is not None and sc_stat is not None
        md_descriptors = [
            review_report_meta.MarkdownFindingDescriptor(
                id=pf.id, category=pf.category, severity=pf.severity
            )
            for pf in findings
        ]
        cat_totals = {
            cat: counts[(cat, "Major")] + counts[(cat, "Minor")]
            for cat in EXPECTED_REVIEW_CATEGORIES
        }
        try:
            sidecar_meta, sidecar_sha256, _ = review_report_meta.validate_sidecar_bytes(
                sidecar_bytes,
                sidecar_path=sidecar_target,
                report_sha256=md_sha256,
                md_findings=md_descriptors,
                category_counts=cat_totals,
                allow_unsealed=False,
            )
        except review_report_meta.ReviewSidecarError as exc:
            raise ClaimLedgerError(str(exc)) from exc
        sidecar_mtime_ns = sc_stat.st_mtime_ns
        header_snapshot = sidecar_meta.snapshot
        for pf, sf in zip(findings, sidecar_meta.findings):
            pf.declared_claims = list(sf.claims)
            pf.declared_claims_final_unquoted = False
            pf.declared_kind = (
                "epistemic" if sf.blocking is True else ("hygiene" if sf.blocking is False else None)
            )
            pf.is_boundary = sf.boundary
            pf.finding_hash = _sha256_text(
                _canonical_json({
                    "id": pf.id,
                    "title": pf.title,
                    "category": pf.category,
                    "severity": pf.severity,
                    "body": pf.body,
                    "sidecar_claims": list(sf.claims),
                    "sidecar_blocking": sf.blocking,
                    "sidecar_boundary": sf.boundary,
                })
            )

    report_meta = _ReviewReportMeta(
        snapshot=header_snapshot,
        scope=header_scope,
        subagents_run=header_subagents,
        ambiguous_header_continuation=ambiguous_header_continuation,
        ambiguous_compact_header=ambiguous_compact_header,
        has_empirical_category="Empirical claims & results" in required_categories,
        empirical_finding_count=(
            counts[("Empirical claims & results", "Major")]
            + counts[("Empirical claims & results", "Minor")]
        ),
        sidecar=sidecar_meta,
        report_sha256=md_sha256,
        sidecar_sha256=sidecar_sha256,
        report_mtime_ns=md_stat.st_mtime_ns,
        sidecar_mtime_ns=sidecar_mtime_ns,
    )
    return findings, report_meta


def parse_bind_specs(bind_args: list[str]) -> dict[str, tuple[list[str], str, str | None]]:
    """Parse `--bind F4=C7,C8:epistemic[:refutes=a1]` or `--bind F15=:hygiene`."""
    out: dict[str, tuple[list[str], str, str | None]] = {}
    for raw in bind_args:
        if "=" not in raw:
            raise ClaimLedgerError(f"Invalid --bind spec {raw!r}; expected F_ID=CLAIMS:epistemic|hygiene")
        fid, rhs = raw.split("=", 1)
        fid = fid.strip()
        parts = rhs.split(":")
        claims_part = parts[0].strip()
        kind = parts[1].strip().lower() if len(parts) >= 2 and parts[1].strip() else "epistemic"
        if kind not in FINDING_KINDS:
            raise ClaimLedgerError(f"Invalid kind {kind!r} in --bind {raw!r}")
        refutes = None
        for extra in parts[2:]:
            if extra.startswith("refutes="):
                refutes = extra.split("=", 1)[1].strip() or None
        cids = [c.strip() for c in claims_part.split(",") if c.strip()]
        if kind == "epistemic" and not cids:
            raise ClaimLedgerError(
                f"Invalid --bind {raw!r}: epistemic binding requires at least one claim ID "
                "(use ':hygiene' for targetless TODOs)"
            )
        out[fid] = (cids, kind, refutes)
    return out


def _transitive_claim_artifacts(
    claim: Claim, ledger: ClaimLedger, repo_root: Path | None = None
) -> list[str]:
    """Collect all repo-relative artifact paths owned by `claim` and its transitive upstream claims."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim.id]
    paths: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        if cur.report:
            paths.add(cur.report)
        paths.update(cur.scripts)
        paths.update(cur.tables)
        paths.update(cur.checks)
        paths.update(cur.value_files)
        if (
            repo_root is not None
            and ledger.provenance_mode(cur) != "advisory"
            and hasattr(claim_provenance_verifier, "discover_claim_value_files")
        ):
            paths.update(claim_provenance_verifier.discover_claim_value_files(cur, ledger, repo_root))
        for aid in cur.data_assets:
            a = ledger.data_assets.get(aid)
            if a and a.path:
                paths.add(a.path)
        stack.extend(cur.depends_on_claims)
    return sorted(paths)


def _artifacts_newer_than(paths: list[str], repo_root: Path, review_mtime_ns: int) -> list[str]:
    """Return repo-relative paths modified strictly after `review_mtime_ns`."""
    newer: list[str] = []
    for rel in sorted(set(paths)):
        try:
            p = _resolve_contained_path(rel, repo_root)
        except UnsafePathError:
            continue  # reported as missing:unsafe_path on the claims that use it
        if p.is_file():
            try:
                st = _check_regular_file(p, "artifact")
            except ClaimLedgerError:
                continue  # reported as missing:unreadable: on the claims that use it
            if st.st_mtime_ns > review_mtime_ns:
                newer.append(rel)
    return newer


def _all_ledger_artifacts(ledger: ClaimLedger, repo_root: Path | None = None) -> list[str]:
    paths: set[str] = set()
    for c in ledger.claims:
        if c.report:
            paths.add(c.report)
        paths.update(c.scripts)
        paths.update(c.tables)
        paths.update(c.checks)
        paths.update(c.value_files)
        if (
            repo_root is not None
            and ledger.provenance_mode(c) != "advisory"
            and hasattr(claim_provenance_verifier, "discover_claim_value_files")
        ):
            paths.update(claim_provenance_verifier.discover_claim_value_files(c, ledger, repo_root))
    for a in ledger.data_assets.values():
        if a.path:
            paths.add(a.path)
    return sorted(paths)


def _claim_has_ledger_only_evidence(claim: Claim, ledger: ClaimLedger) -> bool:
    """Return True when `claim` (or an upstream premise) relies on evidence stored only inside claims.json."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim.id]
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        if not cur.report:
            return True
        if cur.assumptions:
            return True
        for aid in cur.data_assets:
            a = ledger.data_assets.get(aid)
            if a and not a.path:
                return True
        stack.extend(cur.depends_on_claims)
    return False


def ingest_review(
    ledger: ClaimLedger,
    review_path: Path,
    repo_root: Path,
    *,
    bindings: dict[str, tuple[list[str], str, str | None]] | None = None,
    clear_claims: list[str] | None = None,
    is_full_review: bool = False,
    reviewed_at: str | None = None,
    expected_snapshot: str | None = None,
    hygiene_waived_by: str | None = None,
    require_sidecar: bool = False,
    _evaluate_ledger_fn: Callable[..., EvaluationResult] | None = None,
    _run_provenance_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate and bind findings from a Mycelium `/review` report and stamp cleared hashes."""
    eval_fn = _evaluate_ledger_fn or evaluate_ledger
    run_prov_fn = _run_provenance_fn or _run_provenance_verification
    root_abs = Path(os.path.abspath(repo_root))
    waiver_signer = (
        validate_human_signer(hygiene_waived_by, action="epistemic-hygiene waiver")
        if hygiene_waived_by is not None
        else None
    )
    target_rev, rev_rel = _require_contained_regular_file(review_path, root_abs, "review report")
    file_cache: dict[Path, str] = {}
    report_cache: dict[Path, list[tuple[str, bool]]] = {}

    parsed, report_meta = _parse_review_report_with_meta(target_rev, root_abs)
    if require_sidecar and report_meta.sidecar is None:
        raise ClaimLedgerError(
            f"Missing required review sidecar {review_report_meta.sidecar_path_for(target_rev)}"
        )
    if report_meta.sidecar is not None and report_meta.sidecar_sha256 is not None:
        rev_hash = _sha256_text(
            _canonical_json({
                "report_sha256": report_meta.report_sha256,
                "sidecar_sha256": report_meta.sidecar_sha256,
            })
        )
        rev_mtime_ns = min(
            report_meta.report_mtime_ns,
            report_meta.sidecar_mtime_ns if report_meta.sidecar_mtime_ns is not None else report_meta.report_mtime_ns,
        )
    else:
        rev_hash = report_meta.report_sha256
        rev_mtime_ns = report_meta.report_mtime_ns
    header_snapshot = report_meta.snapshot
    if expected_snapshot and header_snapshot and expected_snapshot != header_snapshot:
        raise ClaimLedgerError(
            f"--snapshot {expected_snapshot} conflicts with review report header snapshot {header_snapshot}"
        )
    # Only the snapshot written into the review report when the review was produced shows
    # which evidence the review saw. --snapshot cross-checks that header and never stands
    # in for it: a snapshot taken after the code changed would otherwise clear claims
    # against code no reviewer read.
    snap_id = header_snapshot
    if snap_id is not None:
        missing_snapshot_reason = ""
    elif expected_snapshot:
        missing_snapshot_reason = (
            "missing_review_snapshot:the review report has no '**Claim ledger snapshot:** <sha256>' "
            "header, and --snapshot alone cannot show what the review saw; re-run the review with the "
            "snapshot from plan-review --write (taken before the review) in its header"
        )
    else:
        missing_snapshot_reason = (
            "missing_review_snapshot:embed '**Claim ledger snapshot:** <sha256>' from plan-review "
            "--write, taken before the review ran, in the review report header"
        )
    mismatch_hint = " (evidence changed after the review; re-run the review, do not take a new snapshot)"

    bind_map = bindings or {}
    parsed_by_id = {pf.id: pf for pf in parsed}
    unknown_binds = sorted(set(bind_map) - set(parsed_by_id))
    if unknown_binds:
        raise ClaimLedgerError(
            f"--bind references finding(s) not present in {rev_rel}: {', '.join(unknown_binds)}"
        )

    cmap = ledger.claim_map()
    clear_set = set(clear_claims or [])
    for cid in clear_set:
        if cid not in cmap:
            raise ClaimLedgerError(f"--clear references unknown claim {cid!r}")

    # Preflight all --bind specs before mutating the ledger.
    for fid, (target_claims, kind, refutes) in bind_map.items():
        pf = parsed_by_id[fid]
        if kind == "hygiene" and requires_epistemic_hygiene_waiver(pf.severity, pf.category):
            if waiver_signer is None:
                raise ClaimLedgerError(
                    f"Cannot triage Major {pf.category!r} finding {pf.id} as hygiene without "
                    "explicit human waiver (--waive-hygiene-by \"<Human Name>\"); bind it as "
                    f"epistemic (--bind {pf.id}=<claim>:epistemic) or obtain human sign-off"
                )
        for cid in target_claims:
            if cid not in cmap:
                raise ClaimLedgerError(f"Binding for {fid} references unknown claim {cid!r}")
            if refutes and not any(a.id == refutes for a in cmap[cid].assumptions):
                raise ClaimLedgerError(
                    f"Binding for {fid} on {cid}: refutes unknown assumption {refutes!r}"
                )

    ts = reviewed_at or utc_now_iso()
    stored_by_fid: dict[str, list[tuple[str, FindingLink]]] = defaultdict(list)
    for c in ledger.claims:
        for f in c.findings:
            if f.review_report == rev_rel:
                stored_by_fid[f.id].append((c.id, f))

    existing_hygiene_by_key = {
        (h.get("review_report"), h.get("id")): h for h in ledger.hygiene_todos
    }

    def _has_existing_epistemic_hygiene_clearance(pf: ParsedFinding) -> bool:
        prev_h = existing_hygiene_by_key.get((rev_rel, pf.id))
        if prev_h is not None and prev_h.get("finding_hash") == pf.finding_hash:
            if str(prev_h.get("status") or "open").strip().lower() == "resolved":
                return True
            if has_valid_hygiene_waiver(
                prev_h.get("waived_by"), prev_h.get("waived_finding_hash"), pf.finding_hash
            ):
                return True
        for _, f in stored_by_fid.get(pf.id, []):
            if f.kind == "hygiene" and f.finding_hash == pf.finding_hash:
                if f.status == "resolved" or has_valid_hygiene_waiver(
                    f.waived_by, f.waived_finding_hash, pf.finding_hash
                ):
                    return True
        return False

    def _should_preserve_stored_hygiene(pf: ParsedFinding) -> bool:
        prev_h = existing_hygiene_by_key.get((rev_rel, pf.id))
        if prev_h is None or prev_h.get("finding_hash") != pf.finding_hash:
            return False
        if str(prev_h.get("status") or "open").strip().lower() == "resolved":
            return True
        if not bool(prev_h.get("explicit_bind")):
            return False
        if not requires_epistemic_hygiene_waiver(pf.severity, pf.category):
            return True
        return has_valid_hygiene_waiver(
            prev_h.get("waived_by"), prev_h.get("waived_finding_hash"), pf.finding_hash
        )

    def _resolve_inline_claims(pf: ParsedFinding) -> list[str]:
        if not pf.declared_claims:
            return []
        resolved = list(pf.declared_claims)
        if pf.declared_claims_final_unquoted:
            last = resolved[-1]
            if last not in cmap and len(last) >= 2 and last[-1] in ".;" and last[:-1] in cmap:
                resolved[-1] = last[:-1]
        return resolved

    # Preflight retained bindings and inline claim IDs before mutating the ledger.
    for pf in parsed:
        if pf.id in bind_map:
            continue
        stored_links = stored_by_fid.get(pf.id, [])
        if any(f.explicit_bind for _, f in stored_links):
            for cid, f in stored_links:
                if f.explicit_bind and f.refutes_assumption:
                    if not any(a.id == f.refutes_assumption for a in cmap[cid].assumptions):
                        raise ClaimLedgerError(
                            f"Retained binding for {pf.id} on {cid}: refutes unknown assumption "
                            f"{f.refutes_assumption!r} (rebind with --bind)"
                        )
            continue
        if _should_preserve_stored_hygiene(pf):
            continue
        if pf.metadata_conflicts:
            raise ClaimLedgerError(
                f"Finding {pf.id} in {rev_rel} has conflicting inline metadata "
                f"({', '.join(pf.metadata_conflicts)}); disambiguate the finding body or "
                f"bind explicitly with --bind {pf.id}=<CLAIM_ID>:epistemic (or :hygiene)"
            )
        if pf.declared_claims or pf.declared_kind:
            eff_kind = pf.declared_kind or ("epistemic" if pf.severity == "major" else "hygiene")
            if (
                eff_kind == "hygiene"
                and requires_epistemic_hygiene_waiver(pf.severity, pf.category)
                and not _has_existing_epistemic_hygiene_clearance(pf)
            ):
                eff_kind = "epistemic"
            unknown_inline = [c for c in _resolve_inline_claims(pf) if c not in cmap]
            if unknown_inline:
                raise ClaimLedgerError(
                    f"Finding {pf.id} in {rev_rel} references unknown claim ID(s): {', '.join(unknown_inline)}"
                )
        elif stored_links:
            for cid, f in stored_links:
                if f.refutes_assumption and not any(
                    a.id == f.refutes_assumption for a in cmap[cid].assumptions
                ):
                    raise ClaimLedgerError(
                        f"Retained binding for {pf.id} on {cid}: refutes unknown assumption "
                        f"{f.refutes_assumption!r} (rebind with --bind)"
                    )

    attached: list[dict[str, Any]] = []
    hygiene_added: list[dict[str, Any]] = []
    unmapped_majors: list[dict[str, Any]] = []
    existing_unmapped = {u["id"]: u for u in ledger.unmapped_findings if u["review_report"] == rev_rel}
    still_unmapped: list[dict[str, Any]] = []

    def _record_unmapped(pf: ParsedFinding) -> None:
        unmapped_majors.append({"id": pf.id, "category": pf.category, "title": pf.title})
        item = existing_unmapped.get(pf.id) or {"id": pf.id, "review_report": rev_rel}
        item.update({
            "severity": pf.severity,
            "category": pf.category,
            "summary": pf.title,
            "finding_hash": pf.finding_hash,
            "status": "open",
        })
        still_unmapped.append(item)

    def _drop_hygiene_todo(fid: str) -> None:
        key = (rev_rel, fid)
        if key in existing_hygiene_by_key:
            ledger.hygiene_todos = [
                h for h in ledger.hygiene_todos
                if not (h.get("review_report") == rev_rel and h.get("id") == fid)
            ]
            existing_hygiene_by_key.pop(key, None)

    def _detach_stored_links(fid: str) -> None:
        for old_cid, _ in stored_by_fid.get(fid, []):
            old_claim = cmap[old_cid]
            old_claim.findings = [
                f for f in old_claim.findings
                if not (f.id == fid and f.review_report == rev_rel)
            ]

    for pf in parsed:
        stored_links = stored_by_fid.get(pf.id, [])
        has_explicit_stored = any(f.explicit_bind for _, f in stored_links)
        is_explicit_now = False
        explicit_waiver_now = False
        reconcile_superseded = False

        if pf.id in bind_map:
            target_claims, kind, refutes = bind_map[pf.id]
            target_specs = [(cid, kind, refutes) for cid in target_claims]
            is_explicit_now = True
            explicit_waiver_now = waiver_signer is not None
            reconcile_superseded = True
        elif has_explicit_stored:
            # Preserve explicit --bind overrides across re-ingestion until explicitly rebound.
            target_specs = [(cid, f.kind, f.refutes_assumption) for cid, f in stored_links if f.explicit_bind]
            kind = target_specs[0][1]
            is_explicit_now = True
        elif _should_preserve_stored_hygiene(pf):
            # Preserve explicit targetless --bind F<n>=:hygiene (and resolved legacy targetless
            # hygiene entries) across unchanged re-ingestion even if the report has inline tags.
            continue
        elif pf.declared_claims or pf.declared_kind:
            kind = pf.declared_kind or ("epistemic" if pf.severity == "major" else "hygiene")
            if (
                kind == "hygiene"
                and requires_epistemic_hygiene_waiver(pf.severity, pf.category)
                and not _has_existing_epistemic_hygiene_clearance(pf)
            ):
                # Inline **Blocking:** no cannot silently downgrade a Major epistemic finding;
                # waivers apply only when explicitly selected via --bind ...:hygiene.
                kind = "epistemic"
            target_claims = [c for c in _resolve_inline_claims(pf) if c in cmap]
            if kind == "epistemic" and not target_claims:
                _drop_hygiene_todo(pf.id)
                if stored_links:
                    _detach_stored_links(pf.id)
                _record_unmapped(pf)
                continue
            target_specs = [(cid, kind, None) for cid in target_claims]
            reconcile_superseded = True
        elif stored_links and report_meta.sidecar is None:
            target_specs = [(cid, f.kind, f.refutes_assumption) for cid, f in stored_links]
            kind = stored_links[0][1].kind
        else:
            if stored_links and report_meta.sidecar is not None:
                # Sidecar explicitly cleared claims/blocking without an explicit --bind override;
                # detach stale auto-derived links instead of silently reusing them.
                _detach_stored_links(pf.id)
            prev_h = existing_hygiene_by_key.get((rev_rel, pf.id))
            same_hash = prev_h is not None and prev_h.get("finding_hash") == pf.finding_hash
            if same_hash and requires_epistemic_hygiene_waiver(pf.severity, pf.category):
                prev_status = str(prev_h.get("status") or "open").strip().lower()
                triaged_as_hygiene = (
                    prev_status == "resolved"
                    or has_valid_hygiene_waiver(
                        prev_h.get("waived_by"),
                        prev_h.get("waived_finding_hash"),
                        pf.finding_hash,
                    )
                )
            else:
                triaged_as_hygiene = same_hash
            if prev_h is not None and not same_hash:
                _drop_hygiene_todo(pf.id)
            if pf.severity == "major" and not triaged_as_hygiene:
                _record_unmapped(pf)
            continue

        if reconcile_superseded and stored_links:
            new_target_set = {cid for cid, _, _ in target_specs}
            for old_cid, _ in stored_links:
                if old_cid not in new_target_set:
                    old_claim = cmap[old_cid]
                    old_claim.findings = [
                        f for f in old_claim.findings
                        if not (f.id == pf.id and f.review_report == rev_rel)
                    ]

        if kind == "hygiene" and not target_specs:
            key = (rev_rel, pf.id)
            prev_h = existing_hygiene_by_key.get(key)
            needs_waiver = requires_epistemic_hygiene_waiver(pf.severity, pf.category)
            if prev_h is None:
                item: dict[str, Any] = {
                    "id": pf.id,
                    "severity": pf.severity,
                    "category": pf.category,
                    "summary": pf.title,
                    "review_report": rev_rel,
                    "status": "open",
                    "finding_hash": pf.finding_hash,
                }
                if is_explicit_now:
                    item["explicit_bind"] = True
                if needs_waiver and explicit_waiver_now and waiver_signer is not None:
                    item["waived_by"] = waiver_signer
                    item["waived_at"] = ts
                    item["waived_finding_hash"] = pf.finding_hash
                ledger.hygiene_todos.append(item)
                existing_hygiene_by_key[key] = item
                hygiene_added.append(item)
            elif prev_h.get("finding_hash") != pf.finding_hash:
                prev_h["severity"] = pf.severity
                prev_h["category"] = pf.category
                prev_h["summary"] = pf.title
                prev_h["finding_hash"] = pf.finding_hash
                prev_h["status"] = "open"
                if is_explicit_now:
                    prev_h["explicit_bind"] = True
                else:
                    prev_h.pop("explicit_bind", None)
                if needs_waiver and explicit_waiver_now and waiver_signer is not None:
                    prev_h["waived_by"] = waiver_signer
                    prev_h["waived_at"] = ts
                    prev_h["waived_finding_hash"] = pf.finding_hash
                else:
                    prev_h.pop("waived_by", None)
                    prev_h.pop("waived_at", None)
                    prev_h.pop("waived_finding_hash", None)
                hygiene_added.append(prev_h)
            else:
                if is_explicit_now:
                    prev_h["explicit_bind"] = True
                if needs_waiver and explicit_waiver_now and waiver_signer is not None:
                    prev_h["waived_by"] = waiver_signer
                    prev_h["waived_at"] = ts
                    prev_h["waived_finding_hash"] = pf.finding_hash
            continue

        _drop_hygiene_todo(pf.id)
        for cid, link_kind, link_refutes in target_specs:
            claim = cmap[cid]
            needs_waiver = (
                link_kind == "hygiene"
                and requires_epistemic_hygiene_waiver(pf.severity, pf.category)
            )
            apply_waiver_here = needs_waiver and explicit_waiver_now and waiver_signer is not None
            existing = next(
                (f for f in claim.findings if f.id == pf.id and f.review_report == rev_rel),
                None,
            )
            if existing is None:
                claim.findings.append(
                    FindingLink(
                        id=pf.id,
                        summary=pf.title,
                        severity=pf.severity,
                        kind=link_kind,
                        status="open",
                        review_report=rev_rel,
                        review_hash=rev_hash,
                        category=pf.category,
                        refutes_assumption=link_refutes,
                        finding_hash=pf.finding_hash,
                        explicit_bind=is_explicit_now,
                        waived_by=waiver_signer if apply_waiver_here else None,
                        waived_at=ts if apply_waiver_here else None,
                        waived_finding_hash=pf.finding_hash if apply_waiver_here else None,
                    )
                )
            else:
                changed = (
                    existing.finding_hash != pf.finding_hash
                    or existing.kind != link_kind
                    or existing.refutes_assumption != link_refutes
                )
                existing.summary = pf.title
                existing.severity = pf.severity
                existing.review_hash = rev_hash
                existing.category = pf.category
                existing.kind = link_kind
                existing.refutes_assumption = link_refutes
                existing.finding_hash = pf.finding_hash
                existing.explicit_bind = is_explicit_now
                if apply_waiver_here:
                    existing.waived_by = waiver_signer
                    existing.waived_at = ts
                    existing.waived_finding_hash = pf.finding_hash
                elif changed or not needs_waiver:
                    existing.waived_by = None
                    existing.waived_at = None
                    existing.waived_finding_hash = None
                if changed:
                    # Reopen revised/reused finding IDs rather than inheriting old resolutions.
                    existing.status = "open"
                    existing.resolved_note = None
                    existing.accepted_assumption = None
            attached.append({"finding_id": pf.id, "claim_id": cid, "kind": link_kind, "severity": pf.severity})

    # Retire any targetless hygiene TODOs from this review whose ID disappeared from the report.
    ledger.hygiene_todos = [
        h for h in ledger.hygiene_todos
        if not (h.get("review_report") == rev_rel and h.get("id") not in parsed_by_id)
    ]

    # Replace this review's unmapped entries: triaged or deleted findings drop out.
    ledger.unmapped_findings = [
        u for u in ledger.unmapped_findings if u["review_report"] != rev_rel
    ] + still_unmapped
    unmapped_block = (
        _unmapped_reasons(ledger.unmapped_findings)
        + _unwaived_hygiene_reasons(_unwaived_hygiene_majors(ledger.hygiene_todos))
    )

    prior_review = ledger.ingested_reviews.get(rev_hash)
    pinned_evidence: dict[str, str] = (
        dict(prior_review.get("evidence_hashes") or {}) if prior_review else {}
    )
    pinned_full_hash: str | None = (
        str(prior_review["full_snapshot_hash"])
        if prior_review and prior_review.get("full_snapshot_hash")
        else None
    )
    plan_snap = ledger.review_snapshots.get(snap_id) if snap_id else None

    cleared_now: list[str] = []
    clear_skipped: list[dict[str, Any]] = []
    verified_evidence: dict[str, str] = {}
    hashed_vf_by_claim: dict[str, dict[str, str | None]] = {}
    value_file_race: dict[str, str] = {}
    ev_pre = eval_fn(
        ledger,
        root_abs,
        _file_cache=file_cache,
        _report_cache=report_cache,
        _include_advisories=False,
        _include_provenance=False,
        _value_file_hashes_out=hashed_vf_by_claim,
    )
    prov_cache: dict[str, Any] | None = None
    tracked_vf_rels: set[str] = {
        vf_rel
        for vf_map in hashed_vf_by_claim.values()
        for vf_rel in vf_map
    }
    for c in ledger.claims:
        tracked_vf_rels.update(c.value_files)

    def _evict_vf_cache() -> None:
        for vf_rel in tracked_vf_rels:
            file_cache.pop(root_abs / vf_rel, None)
            file_cache.pop(Path(os.path.abspath(root_abs / vf_rel)), None)

    if ledger.has_enforcing_provenance():
        prov_cache = run_prov_fn(ledger, root_abs, ev_pre.topo_order)
        prov_claims_map = prov_cache.get("claims") or {}
        for cid in ev_pre.topo_order:
            if ledger.provenance_mode(cmap[cid]) == "advisory":
                continue
            prov_vf = (prov_claims_map.get(cid) or {}).get("value_file_hashes")
            if not isinstance(prov_vf, dict):
                continue
            tracked_vf_rels.update(prov_vf.keys())
            eval_vf = {
                k: v for k, v in (hashed_vf_by_claim.get(cid) or {}).items() if v is not None
            }
            if eval_vf != prov_vf:
                value_file_race[cid] = "stale_review:value_file_changed_during_verification"
        # Drop cached value-file digests so post-provenance evaluation re-reads live value files
        # and catches a delete-then-restore or same-mtime swap race between prov_cache and ev_cur.
        _evict_vf_cache()
        post_prov_vf: dict[str, dict[str, str | None]] = {}
        ev_cur = eval_fn(
            ledger,
            root_abs,
            _file_cache=file_cache,
            _report_cache=report_cache,
            _include_advisories=False,
            _provenance_result=prov_cache,
            _value_file_hashes_out=post_prov_vf,
        )
        for cid in ev_cur.topo_order:
            tracked_vf_rels.update((post_prov_vf.get(cid) or {}).keys())
            if ledger.provenance_mode(cmap[cid]) == "advisory":
                continue
            prov_vf = (prov_claims_map.get(cid) or {}).get("value_file_hashes")
            if not isinstance(prov_vf, dict):
                continue
            cur_vf = {k: v for k, v in (post_prov_vf.get(cid) or {}).items() if v is not None}
            if cur_vf != prov_vf:
                value_file_race[cid] = "stale_review:value_file_changed_during_verification"
    else:
        ev_cur = ev_pre

    def _evidence_passes_snapshot_and_mtime(cid: str, cev: ClaimEvaluation, claim: Claim) -> str | None:
        """Return None if `cid` passes review-time snapshot + transitive mtime checks, else skip reason."""
        if cid in value_file_race:
            return value_file_race[cid]
        if prior_review is not None:
            if cid not in pinned_evidence:
                return "stale_review:claim_missing_from_pinned_review"
            if pinned_evidence[cid] != cev.evidence_hash:
                return "stale_review:evidence_changed_since_review_ingested"
            pinned_np = prior_review.get("non_prose_hashes")
            if isinstance(pinned_np, dict) and cid in pinned_np and pinned_np[cid] != cev.non_prose_hash:
                return "stale_review:non_prose_changed_since_review_ingested"
        elif snap_id is not None:
            if plan_snap is not None:
                snap_ev = plan_snap.get("evidence_hashes") or {}
                if cid not in snap_ev or snap_ev[cid] != cev.evidence_hash:
                    return "stale_review:evidence_changed_since_snapshot" + mismatch_hint
                snap_np = plan_snap.get("non_prose_hashes")
                if isinstance(snap_np, dict) and cid in snap_np and snap_np[cid] != cev.non_prose_hash:
                    return "stale_review:non_prose_changed_since_snapshot" + mismatch_hint
            elif snap_id not in (ev_cur.full_snapshot_hash, cev.evidence_hash):
                return "stale_review:snapshot_mismatch" + mismatch_hint
        else:
            return missing_snapshot_reason
        newer_artifacts = _artifacts_newer_than(
            _transitive_claim_artifacts(claim, ledger, root_abs), root_abs, rev_mtime_ns
        )
        if newer_artifacts:
            return f"stale_review:artifact_modified_after_review:{','.join(newer_artifacts)}"
        return None

    sidecar_scope_err_all: str | None = None
    sidecar_focus_cids: set[str] | None = None
    if report_meta.sidecar is not None:
        if report_meta.sidecar.scope.kind == "diff":
            sidecar_scope_err_all = "out_of_scope:incremental_diff_scope"
        elif not _scope_targets_ledger_analysis(
            report_meta.scope, ledger.analysis, sidecar=report_meta.sidecar
        ):
            sidecar_scope_err_all = "out_of_scope:wrong_analysis"
        elif report_meta.sidecar.scope.kind == "scoped":
            sidecar_focus_cids = _extract_scope_focus_claims(
                report_meta.scope, ledger, set(ev_cur.topo_order), sidecar=report_meta.sidecar
            )

    def _sidecar_claim_scope_error(cid: str) -> str | None:
        if sidecar_scope_err_all is not None:
            return sidecar_scope_err_all
        if sidecar_focus_cids is not None and cid not in sidecar_focus_cids:
            return "out_of_scope:not_in_focus"
        return None

    def _same_review_report_path(stored_rel: str | None) -> bool:
        if not stored_rel:
            return False
        if stored_rel == rev_rel:
            return True
        if stored_rel.casefold() != rev_rel.casefold():
            return False
        try:
            stored_target = _resolve_contained_path(stored_rel, root_abs)
            return os.path.samefile(stored_target, target_rev)
        except (UnsafePathError, OSError):
            return False

    # If a sidecar's scope was narrowed (or changed to diff / wrong_analysis), revoke any prior
    # clearance that this exact review report previously stamped on now-out-of-scope claims.
    if report_meta.sidecar is not None:
        revoked_any = False
        for claim_obj in ledger.claims:
            if (
                _same_review_report_path(claim_obj.cleared_by_review)
                and _sidecar_claim_scope_error(claim_obj.id) is not None
            ):
                claim_obj.cleared_hash = None
                claim_obj.cleared_at = None
                claim_obj.cleared_by_review = None
                claim_obj.cleared_by_review_hash = None
                revoked_any = True
        if revoked_any:
            _evict_vf_cache()
            ev_cur = eval_fn(
                ledger,
                root_abs,
                _file_cache=file_cache,
                _report_cache=report_cache,
                _include_advisories=False,
                _provenance_result=prov_cache,
            )

    prior_clear_state: dict[str, tuple[str | None, str | None, str | None, str | None]] = {}
    for cid in ev_cur.topo_order:
        if cid not in clear_set:
            continue
        scope_err = _sidecar_claim_scope_error(cid)
        if scope_err is not None:
            clear_skipped.append({"claim_id": cid, "reason": scope_err})
            continue
        if cleared_now:
            # Evict cached value-file digests so each clear-loop re-evaluation reads live
            # value-file bytes from disk (catching same-mtime replacements mid-loop).
            _evict_vf_cache()
            loop_vf: dict[str, dict[str, str | None]] = {}
            ev_cur = eval_fn(
                ledger,
                root_abs,
                _file_cache=file_cache,
                _report_cache=report_cache,
                _include_advisories=False,
                _provenance_result=prov_cache,
                _value_file_hashes_out=loop_vf,
            )
            for _lcid, _lmap in loop_vf.items():
                tracked_vf_rels.update(_lmap.keys())
            if prov_cache is not None and ledger.provenance_mode(cmap[cid]) != "advisory":
                prov_vf = ((prov_cache.get("claims") or {}).get(cid) or {}).get("value_file_hashes")
                cur_vf = {k: v for k, v in (loop_vf.get(cid) or {}).items() if v is not None}
                if isinstance(prov_vf, dict) and cur_vf != prov_vf:
                    value_file_race[cid] = "stale_review:value_file_changed_during_verification"
        cev = ev_cur.claims[cid]
        claim = cmap[cid]
        freshness_err = _evidence_passes_snapshot_and_mtime(cid, cev, claim)
        if freshness_err is not None:
            clear_skipped.append({"claim_id": cid, "reason": freshness_err})
            continue
        verified_evidence[cid] = cev.evidence_hash

        if unmapped_block:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(unmapped_block)})
            continue
        if cev.open_blockers:
            clear_skipped.append({"claim_id": cid, "reason": f"open_blockers:{','.join(cev.open_blockers)}"})
            continue
        if cev.flagged_assets:
            clear_skipped.append({"claim_id": cid, "reason": f"flagged_assets:{','.join(cev.flagged_assets)}"})
            continue
        missing_reasons = [r for r in cev.reasons if r.startswith("missing:")]
        if missing_reasons:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(missing_reasons)})
            continue
        upstream_bad = [
            r for r in cev.reasons
            if r.startswith(("upstream_open:", "upstream_retracted:", "upstream_conjecture:", "upstream_compromised:"))
        ]
        if upstream_bad:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(upstream_bad)})
            continue
        check_bad = [r for r in cev.reasons if r.startswith(_CHECK_BLOCKING_PREFIXES)]
        if check_bad:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(check_bad)})
            continue
        prov_bad = [r for r in cev.reasons if r.startswith(_PROVENANCE_BLOCKING_PREFIXES)]
        if prov_bad:
            clear_skipped.append({"claim_id": cid, "reason": ";".join(prov_bad)})
            continue

        prior_clear_state[cid] = (
            claim.cleared_hash,
            claim.cleared_at,
            claim.cleared_by_review,
            claim.cleared_by_review_hash,
        )
        claim.cleared_hash = cev.current_hash
        claim.cleared_at = ts
        claim.cleared_by_review = rev_rel
        claim.cleared_by_review_hash = rev_hash
        cleared_now.append(cid)

    _evict_vf_cache()
    final_vf: dict[str, dict[str, str | None]] = {}
    ev_final = eval_fn(
        ledger,
        root_abs,
        _file_cache=file_cache,
        _report_cache=report_cache,
        _include_advisories=False,
        _provenance_result=prov_cache,
        _value_file_hashes_out=final_vf,
    )
    if prov_cache is not None:
        prov_claims_map = prov_cache.get("claims") or {}
        for cid in ev_final.topo_order:
            if ledger.provenance_mode(cmap[cid]) == "advisory":
                continue
            prov_vf = (prov_claims_map.get(cid) or {}).get("value_file_hashes")
            if not isinstance(prov_vf, dict):
                continue
            cur_vf = {k: v for k, v in (final_vf.get(cid) or {}).items() if v is not None}
            if cur_vf != prov_vf:
                value_file_race[cid] = "stale_review:value_file_changed_during_verification"

    # [R5-P2-1 + R6-P2-1] Propagate any value-file race (including on already-standing upstream
    # claims not cleared in this ingest) across the DAG: roll back cleared descendants and drop
    # all tainted claims from `verified_evidence` before pinning or returning.
    raced_or_tainted: set[str] = set(value_file_race.keys())
    if raced_or_tainted:
        rolled_back: set[str] = set()
        for cid in ev_final.topo_order:
            raced_ancestor = next(
                (up for up in cmap[cid].depends_on_claims if up in raced_or_tainted), None
            )
            if cid in raced_or_tainted or raced_ancestor is not None:
                raced_or_tainted.add(cid)
                verified_evidence.pop(cid, None)
                if cid in prior_clear_state:
                    prev_hash, prev_at, prev_rev, prev_rev_hash = prior_clear_state[cid]
                    c_obj = cmap[cid]
                    c_obj.cleared_hash = prev_hash
                    c_obj.cleared_at = prev_at
                    c_obj.cleared_by_review = prev_rev
                    c_obj.cleared_by_review_hash = prev_rev_hash
                    rolled_back.add(cid)
                    reason = (
                        value_file_race[cid]
                        if cid in value_file_race
                        else f"upstream_value_file_race:{raced_ancestor}"
                    )
                    clear_skipped.append({"claim_id": cid, "reason": reason})
        if rolled_back:
            cleared_now = [cid for cid in cleared_now if cid not in rolled_back]
            ev_final = eval_fn(
                ledger,
                root_abs,
                _file_cache=file_cache,
                _report_cache=report_cache,
                _include_advisories=False,
                _provenance_result=prov_cache,
            )

    if prior_review is None:
        # Pin every claim whose evidence this review verifiably saw (within scope when a sidecar
        # defines exact scope), not only the --clear list, so a later re-ingest of the same review
        # can clear a claim once its blockers are resolved.
        for cid in ev_final.topo_order:
            if cid in verified_evidence or cid in raced_or_tainted:
                continue
            if _sidecar_claim_scope_error(cid) is not None:
                continue
            cev_pin = ev_final.claims[cid]
            if _evidence_passes_snapshot_and_mtime(cid, cev_pin, cmap[cid]) is None:
                verified_evidence[cid] = cev_pin.evidence_hash

    full_recorded = False
    full_skipped_reason: str | None = None
    if is_full_review:
        all_artifacts = _all_ledger_artifacts(ledger, root_abs)
        missing_artifacts = []
        for rel in all_artifacts:
            try:
                present = _resolve_contained_path(rel, root_abs).is_file()
            except UnsafePathError:
                present = False
            if not present:
                missing_artifacts.append(rel)
        newer_artifacts = _artifacts_newer_than(all_artifacts, root_abs, rev_mtime_ns)
        full_hdr_err = _check_full_review_eligibility(report_meta, ledger_analysis=ledger.analysis)
        if value_file_race:
            full_skipped_reason = "stale_review:value_file_changed_during_verification"
        elif missing_artifacts:
            full_skipped_reason = f"missing_artifacts:{','.join(missing_artifacts)}"
        elif newer_artifacts:
            full_skipped_reason = f"stale_review:artifact_modified_after_review:{','.join(newer_artifacts)}"
        elif full_hdr_err is not None:
            full_skipped_reason = full_hdr_err
        elif prior_review is not None:
            if pinned_full_hash is None:
                full_skipped_reason = "missing_review_snapshot:prior_review_not_verified_for_full_pass"
            elif pinned_full_hash != ev_final.full_snapshot_hash:
                full_skipped_reason = "stale_review:snapshot_changed_since_review_ingested"
            else:
                ledger.last_full_review_at = ts
                ledger.last_full_review_report = rev_rel
                ledger.last_full_review_hash = ev_final.full_snapshot_hash
                full_recorded = True
        elif snap_id is None:
            full_skipped_reason = missing_snapshot_reason
        elif snap_id != ev_final.full_snapshot_hash:
            full_skipped_reason = "stale_review:snapshot_mismatch"
        else:
            ledger.last_full_review_at = ts
            ledger.last_full_review_report = rev_rel
            ledger.last_full_review_hash = ev_final.full_snapshot_hash
            full_recorded = True

    # Pin ONLY evidence verified by snapshot + freshness checks (never skipped/unverified evidence).
    known_cids = set(ev_final.topo_order)
    if report_meta.sidecar is not None:
        is_diff_scope = report_meta.sidecar.scope.kind == "diff"
    else:
        is_diff_scope = bool(report_meta.scope and _DIFF_SCOPE_RE.search(report_meta.scope.replace("**", "")))
    if full_recorded:
        covered_now = set(ev_final.topo_order)
    elif is_diff_scope or not _scope_targets_ledger_analysis(
        report_meta.scope, ledger.analysis, sidecar=report_meta.sidecar
    ):
        # Commit/PR/diff-only or wrong-analysis reports do not certify live coverage for this ledger.
        covered_now = set()
    else:
        focus_cids = _extract_scope_focus_claims(
            report_meta.scope, ledger, known_cids, sidecar=report_meta.sidecar
        )
        if focus_cids is not None:
            # Explicit focus bounds independent coverage even if --clear names out-of-focus claims.
            covered_now = focus_cids & (set(verified_evidence.keys()) | set(pinned_evidence.keys()))
        else:
            covered_now = set(cleared_now)
            for att in attached:
                pf_att = parsed_by_id.get(att["finding_id"])
                is_bnd = (
                    pf_att.is_boundary
                    if report_meta.sidecar is not None
                    else pf_att.title.lower().startswith("boundary:")
                ) if pf_att is not None else False
                if is_bnd:
                    continue
                if att["claim_id"] in verified_evidence:
                    covered_now.add(att["claim_id"])
            if report_meta.sidecar is not None and report_meta.sidecar.scope.cleared_claims:
                covered_now -= set(report_meta.sidecar.scope.cleared_claims)

    # Unconditionally supersede any prior ingested_reviews records for this same report path
    # (including case-insensitive filesystem aliases, and even when re-ingesting an already-known
    # digest) so correcting or reverting a review/sidecar cannot leave ghost independent-review credit.
    stale_keys = [
        h for h, rec in ledger.ingested_reviews.items()
        if h != rev_hash and _same_review_report_path(rec.get("report"))
    ]
    for stale_h in stale_keys:
        ledger.ingested_reviews.pop(stale_h, None)
    if not full_recorded and _same_review_report_path(ledger.last_full_review_report):
        if prior_review is None or prior_review.get("full_snapshot_hash") != ledger.last_full_review_hash:
            ledger.last_full_review_at = None
            ledger.last_full_review_report = None
            ledger.last_full_review_hash = None

    if prior_review is None and (verified_evidence or full_recorded):
        pinned_cids = (
            list(ev_final.topo_order) if full_recorded else sorted(verified_evidence.keys())
        )
        plan_snap_np = (plan_snap.get("non_prose_hashes") or {}) if plan_snap is not None else {}
        non_prose_verified = (
            full_recorded
            or (snap_id is not None and snap_id == ev_final.full_snapshot_hash)
            or bool(plan_snap_np)
        )
        pinned_rec: dict[str, Any] = {
            "report": rev_rel,
            "ingested_at": ts,
            "evidence_hashes": (
                {cid: ev_final.claims[cid].evidence_hash for cid in ev_final.topo_order}
                if full_recorded
                else dict(verified_evidence)
            ),
            "dispatched_subagents": _header_dispatched_subagents(report_meta),
            "covered_claims": sorted(covered_now),
        }
        if non_prose_verified:
            pinned_rec["non_prose_hashes"] = {
                cid: ev_final.claims[cid].non_prose_hash
                for cid in pinned_cids
                if full_recorded
                or (snap_id is not None and snap_id == ev_final.full_snapshot_hash)
                or cid in plan_snap_np
            }
        if full_recorded:
            pinned_rec["full_snapshot_hash"] = ev_final.full_snapshot_hash
        ledger.ingested_reviews[rev_hash] = pinned_rec
    elif prior_review is not None and covered_now:
        existing_cov = set(prior_review.get("covered_claims") or [])
        prior_review["covered_claims"] = sorted(existing_cov | covered_now)

    return {
        "review_report": rev_rel,
        "review_hash": rev_hash,
        "sidecar_used": report_meta.sidecar is not None,
        "parsed_findings": len(parsed),
        "attached": attached,
        "hygiene_added": hygiene_added,
        "unmapped_majors": unmapped_majors,
        "unmapped_findings_open": len(ledger.unmapped_findings),
        "cleared_claims": cleared_now,
        "clear_skipped": clear_skipped,
        "full_review_recorded": full_recorded,
        "full_review_skipped": full_skipped_reason,
        "graph_hash": ev_final.graph_hash,
        "full_snapshot_hash": ev_final.full_snapshot_hash,
        "state_counts": ev_final.to_dict()["state_counts"],
    }
