#!/usr/bin/env python3
"""Optional Claim Ledger (`.living/claims.json`) for Mycelium repositories.

CLI entrypoint and backward-compatible facade over focused internal modules:
- `claim_model.py`: schema constants, path/containment safety, data model, locked I/O
- `claim_prose_anchors.py`: fence-aware Markdown conclusion extraction & GFM table scanning
- `claim_dag_eval.py`: DAG evaluation, hashing, missing-edge floor, gates, planner, checks
- `claim_review_ingest.py`: review report validation, JSON sidecar & legacy Markdown ingestion

Pure Python 3.10+ stdlib only; shares `mycelium_locks.py` for fail-closed POSIX
locking + atomic replacement and `markdown_fences.py` for CommonMark fence scanning.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import claim_check_runner  # noqa: E402
import claim_dag_eval as _dag_eval  # noqa: E402
import claim_declared_dag  # noqa: E402
import claim_model as _model  # noqa: E402
import claim_provenance_verifier  # noqa: E402
import claim_review_ingest as _review_ingest  # noqa: E402
import markdown_fences as fences  # noqa: E402, F401
import review_report_meta as review_report_meta  # noqa: E402
from claim_dag_eval import (  # noqa: E402
    ClaimEvaluation as ClaimEvaluation,
    EvaluationResult as EvaluationResult,
    _CHECK_BLOCKING_PREFIXES as _CHECK_BLOCKING_PREFIXES,
    _CONJECTURE_BLOCKING_PREFIXES as _CONJECTURE_BLOCKING_PREFIXES,
    _OWN_BAD_PREMISE_PREFIXES as _OWN_BAD_PREMISE_PREFIXES,
    _PROVENANCE_BLOCKING_PREFIXES as _PROVENANCE_BLOCKING_PREFIXES,
    _collect_binding_names as _collect_binding_names,
    _extract_python_imports as _extract_python_imports,
    _frame_lineage_path as _frame_lineage_path,
    _is_existing_contained_regular_file as _is_existing_contained_regular_file,
    _is_ignored_lineage_path as _is_ignored_lineage_path,
    _is_nonempty_init_file as _is_nonempty_init_file,
    _is_type_checking_guard as _is_type_checking_guard,
    _normalize_repo_rel_posix as _normalize_repo_rel_posix,
    _python_search_roots as _python_search_roots,
    _resolve_module_files_under_root as _resolve_module_files_under_root,
    _run_provenance_verification as _run_provenance_verification,
    _scan_observed_lineage as _scan_observed_lineage,
    _scan_python_local_imports as _scan_python_local_imports,
    _transitive_claim_coverage as _transitive_claim_coverage,
    _unmapped_reasons as _unmapped_reasons,
    blast_radius as blast_radius,
    descendant_counts as descendant_counts,
    run_ledger_checks as run_ledger_checks,
    sync_declared_deps as sync_declared_deps,
    topological_order as topological_order,
)
from claim_model import (  # noqa: E402
    ASSET_STATUSES as ASSET_STATUSES,
    ASSUMPTION_KINDS as ASSUMPTION_KINDS,
    CHECK_RECEIPT_MODES as CHECK_RECEIPT_MODES,
    CORE_REVIEW_CATEGORIES as CORE_REVIEW_CATEGORIES,
    DECLARED_STATES as DECLARED_STATES,
    DEFAULT_LEDGER_REL as DEFAULT_LEDGER_REL,
    EFFECTIVE_STATES as EFFECTIVE_STATES,
    EPISTEMIC_REVIEW_CATEGORIES as EPISTEMIC_REVIEW_CATEGORIES,
    EXPECTED_REVIEW_CATEGORIES as EXPECTED_REVIEW_CATEGORIES,
    FINDING_KINDS as FINDING_KINDS,
    FINDING_STATUSES as FINDING_STATUSES,
    MECHANICAL_REVIEW_CATEGORIES as MECHANICAL_REVIEW_CATEGORIES,
    OPTIONAL_REVIEW_CATEGORIES as OPTIONAL_REVIEW_CATEGORIES,
    PROVENANCE_MODES as PROVENANCE_MODES,
    SCHEMA_VERSION as SCHEMA_VERSION,
    Assumption as Assumption,
    Claim as Claim,
    ClaimLedger as ClaimLedger,
    ClaimLedgerError as ClaimLedgerError,
    DataAsset as DataAsset,
    FindingLink as FindingLink,
    LockError as LockError,
    T as T,
    UnsafePathError as UnsafePathError,
    _AMBIGUOUS_AGENT_TOKENS as _AMBIGUOUS_AGENT_TOKENS,
    _LINEAGE_IGNORED_PREFIXES as _LINEAGE_IGNORED_PREFIXES,
    _MODEL_NAME_TOKENS as _MODEL_NAME_TOKENS,
    _MODEL_QUALIFIER_TOKENS as _MODEL_QUALIFIER_TOKENS,
    _SIGNER_HEAD_RE as _SIGNER_HEAD_RE,
    _SIGNER_SPLIT_RE as _SIGNER_SPLIT_RE,
    _STRICT_AGENT_TOKENS as _STRICT_AGENT_TOKENS,
    _VERIFICATION_KEYS as _VERIFICATION_KEYS,
    _VERSION_TOKEN_RE as _VERSION_TOKEN_RE,
    _canonical_json as _canonical_json,
    _check_regular_file as _check_regular_file,
    _open_regular_fd_readonly as _open_regular_fd_readonly,
    _parse_verification_policy as _parse_verification_policy,
    _read_regular_utf8 as _read_regular_utf8,
    _reject_nul_bytes as _reject_nul_bytes,
    _require_contained_regular_file as _require_contained_regular_file,
    _require_mapping as _require_mapping,
    _require_regular_ledger_path as _require_regular_ledger_path,
    _require_str_list as _require_str_list,
    _resolve_contained_path as _resolve_contained_path,
    _resolve_or_unsafe as _resolve_or_unsafe,
    _serialize_ledger as _serialize_ledger,
    _sha256_file as _sha256_file,
    _sha256_text as _sha256_text,
    _unwaived_hygiene_majors as _unwaived_hygiene_majors,
    _unwaived_hygiene_reasons as _unwaived_hygiene_reasons,
    _validate_snapshot_map as _validate_snapshot_map,
    atomic_write_text as atomic_write_text,
    durable_path_lock as durable_path_lock,
    has_valid_hygiene_waiver as has_valid_hygiene_waiver,
    is_human_signer as is_human_signer,
    load_ledger as load_ledger,
    preflight_target as preflight_target,
    requires_epistemic_hygiene_waiver as requires_epistemic_hygiene_waiver,
    utc_now_iso as utc_now_iso,
    validate_human_signer as validate_human_signer,
)
from claim_prose_anchors import (  # noqa: E402
    _ANCHOR_RE as _ANCHOR_RE,
    _ATX_HEADING_RE as _ATX_HEADING_RE,
    _BLOCK_ATX_HEADING_RE as _BLOCK_ATX_HEADING_RE,
    _BQ_PREFIX_RE as _BQ_PREFIX_RE,
    _LIST_ITEM_RE as _LIST_ITEM_RE,
    _NUM_HEADING_RE as _NUM_HEADING_RE,
    _NUM_LIST_RE as _NUM_LIST_RE,
    _TABLE_DELIM_CELL_RE as _TABLE_DELIM_CELL_RE,
    _THEMATIC_BREAK_RE as _THEMATIC_BREAK_RE,
    _conclusion_section_ranges as _conclusion_section_ranges,
    _extract_claim_section_located as _extract_claim_section_located,
    _has_pipe_outside_parens as _has_pipe_outside_parens,
    _index_in_ranges as _index_in_ranges,
    _is_gfm_table_delimiter as _is_gfm_table_delimiter,
    _load_tagged_report as _load_tagged_report,
    _mark_gfm_table_lines as _mark_gfm_table_lines,
    _strip_blockquote_prefix as _strip_blockquote_prefix,
    extract_claim_section as extract_claim_section,
    scan_report_conclusions as scan_report_conclusions,
)
from claim_review_ingest import (  # noqa: E402
    ParsedFinding as ParsedFinding,
    _ANY_SKIP_RE as _ANY_SKIP_RE,
    _BLOCKING_TOKEN_RE as _BLOCKING_TOKEN_RE,
    _CANONICAL_FALLBACK_CLAUSE_RE as _CANONICAL_FALLBACK_CLAUSE_RE,
    _DIFF_SCOPE_RE as _DIFF_SCOPE_RE,
    _DOC_BIO_NA_SKIP_RE as _DOC_BIO_NA_SKIP_RE,
    _DOC_EMP_NA_SKIP_RE as _DOC_EMP_NA_SKIP_RE,
    _FINDING_RE as _FINDING_RE,
    _HEADER_TAG_PREFIX_RE as _HEADER_TAG_PREFIX_RE,
    _INLINE_SUBAGENTS_RE as _INLINE_SUBAGENTS_RE,
    _LEDGER_TAG_PREFIX_RE as _LEDGER_TAG_PREFIX_RE,
    _LIST_FENCE_OPEN_RE as _LIST_FENCE_OPEN_RE,
    _META_TAG_PREFIX_RE as _META_TAG_PREFIX_RE,
    _NON_INDEPENDENT_DISPATCH_RE as _NON_INDEPENDENT_DISPATCH_RE,
    _PROSE_FIELD_KEYS as _PROSE_FIELD_KEYS,
    _SCOPED_SCOPE_RE as _SCOPED_SCOPE_RE,
    _SCOPED_SUBAGENTS_RE as _SCOPED_SUBAGENTS_RE,
    _SCOPE_FOCUS_CLAUSE_RE as _SCOPE_FOCUS_CLAUSE_RE,
    _SNAPSHOT_HASH_FULL_RE as _SNAPSHOT_HASH_FULL_RE,
    _SNAPSHOT_HASH_RE as _SNAPSHOT_HASH_RE,
    _SNAPSHOT_REST_RE as _SNAPSHOT_REST_RE,
    _SOFT_WRAP_STOP_RE as _SOFT_WRAP_STOP_RE,
    _SPECIALIST_COUNT_RE as _SPECIALIST_COUNT_RE,
    _SPECIALIST_DISPATCH_RE as _SPECIALIST_DISPATCH_RE,
    _TABLE_ROW_RE as _TABLE_ROW_RE,
    _TRAILING_PUNCT_RE as _TRAILING_PUNCT_RE,
    _WHOLE_ANALYSIS_SCOPE_RE as _WHOLE_ANALYSIS_SCOPE_RE,
    _WHOLE_REPO_SCOPE_RE as _WHOLE_REPO_SCOPE_RE,
    _ZERO_INLINE_PHRASE_RE as _ZERO_INLINE_PHRASE_RE,
    _ZERO_SKIP_PHRASE_RE as _ZERO_SKIP_PHRASE_RE,
    _ReviewReportMeta as _ReviewReportMeta,
    _all_ledger_artifacts as _all_ledger_artifacts,
    _artifacts_newer_than as _artifacts_newer_than,
    _check_full_review_eligibility as _check_full_review_eligibility,
    _check_specialist_coverage as _check_specialist_coverage,
    _claim_has_ledger_only_evidence as _claim_has_ledger_only_evidence,
    _claims_val_has_trailing_comma as _claims_val_has_trailing_comma,
    _clean_tally_cell as _clean_tally_cell,
    _comment_state_after_line as _comment_state_after_line,
    _extract_scope_focus_claims as _extract_scope_focus_claims,
    _has_unbalanced_backtick as _has_unbalanced_backtick,
    _header_dispatched_subagents as _header_dispatched_subagents,
    _iter_metadata_fields as _iter_metadata_fields,
    _leading_columns as _leading_columns,
    _mark_blockquote_lines as _mark_blockquote_lines,
    _mark_excluded_code_and_comment_lines as _mark_excluded_code_and_comment_lines,
    _mark_markdown_table_lines as _mark_markdown_table_lines,
    _normalize_ledger_tag_key as _normalize_ledger_tag_key,
    _normalize_repo_relpath as _normalize_repo_relpath,
    _paragraph_code_span_map as _paragraph_code_span_map,
    _parse_blocking_value as _parse_blocking_value,
    _parse_declared_claims as _parse_declared_claims,
    _parse_declared_claims_detailed as _parse_declared_claims_detailed,
    _parse_review_report_with_meta as _parse_review_report_with_meta,
    _parse_snapshot_value as _parse_snapshot_value,
    _scan_inline_code_spans as _scan_inline_code_spans,
    _scope_targets_ledger_analysis as _scope_targets_ledger_analysis,
    _shift_spans as _shift_spans,
    _sidecar_analysis_matches as _sidecar_analysis_matches,
    _split_unquoted as _split_unquoted,
    _transitive_claim_artifacts as _transitive_claim_artifacts,
    parse_bind_specs as parse_bind_specs,
    parse_review_report as parse_review_report,
)


def _hash_or_unreadable(
    path: Path, rel: str, file_cache: dict[Path, str] | None, missing: list[str]
) -> str | None:
    """Hash `path`; if it cannot be read, record `unreadable:` in `missing` and return None."""
    return _model._hash_or_unreadable(path, rel, file_cache, missing, sha256_file_fn=_sha256_file)


def save_ledger(ledger: ClaimLedger, path: Path, repo_root: Path) -> None:
    """Save `ledger` atomically under a durable path lock."""
    _model.save_ledger(
        ledger,
        path,
        repo_root,
        _durable_path_lock_fn=durable_path_lock,
        _atomic_write_text_fn=atomic_write_text,
    )


def mutate_ledger(
    path: Path,
    repo_root: Path,
    mutator: Callable[[ClaimLedger], T],
    *,
    write: bool = True,
) -> tuple[ClaimLedger, T]:
    """Run a ledger read-modify-write transaction under a single durable lock."""
    return _model.mutate_ledger(
        path,
        repo_root,
        mutator,
        write=write,
        _load_ledger_fn=load_ledger,
        _durable_path_lock_fn=durable_path_lock,
        _atomic_write_text_fn=atomic_write_text,
    )


def compute_claim_hash(
    claim: Claim,
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    upstream_states: dict[str, str],
    upstream_hashes: dict[str, str],
    upstream_evidence_hashes: dict[str, str] | None = None,
    upstream_non_prose_hashes: dict[str, str] | None = None,
    file_cache: dict[Path, str] | None = None,
    report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
    resolved_line_out: dict[str, int] | None = None,
    check_hashes_out: dict[str, dict[str, str | None]] | None = None,
    value_file_hashes_out: dict[str, dict[str, str | None]] | None = None,
    non_prose_hashes_out: dict[str, str] | None = None,
) -> tuple[str, str, list[str], str | None]:
    """Compute `(current_hash, evidence_hash, missing, anchor_method)` for `claim`."""
    return _dag_eval.compute_claim_hash(
        claim,
        ledger,
        repo_root,
        upstream_states=upstream_states,
        upstream_hashes=upstream_hashes,
        upstream_evidence_hashes=upstream_evidence_hashes,
        upstream_non_prose_hashes=upstream_non_prose_hashes,
        file_cache=file_cache,
        report_cache=report_cache,
        resolved_line_out=resolved_line_out,
        check_hashes_out=check_hashes_out,
        value_file_hashes_out=value_file_hashes_out,
        non_prose_hashes_out=non_prose_hashes_out,
        _sha256_file_fn=_sha256_file,
    )


def evaluate_ledger(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    _file_cache: dict[Path, str] | None = None,
    _report_cache: dict[Path, list[tuple[str, bool]]] | None = None,
    _include_advisories: bool = True,
    _include_provenance: bool = True,
    _provenance_result: dict[str, Any] | None = None,
    _value_file_hashes_out: dict[str, dict[str, str | None]] | None = None,
) -> EvaluationResult:
    """Deterministically evaluate claim states, hashes, DAG propagation, and report coverage."""
    return _dag_eval.evaluate_ledger(
        ledger,
        repo_root,
        _file_cache=_file_cache,
        _report_cache=_report_cache,
        _include_advisories=_include_advisories,
        _include_provenance=_include_provenance,
        _provenance_result=_provenance_result,
        _value_file_hashes_out=_value_file_hashes_out,
        _sha256_file_fn=_sha256_file,
        _run_provenance_fn=_run_provenance_verification,
        _compute_claim_hash_fn=compute_claim_hash,
    )


def gate_crystallize(
    ledger: ClaimLedger,
    repo_root: Path,
    claim_ids: list[str],
) -> dict[str, Any]:
    """Check whether `claim_ids` are eligible to crystallize into `.living/findings/`."""
    return _dag_eval.gate_crystallize(
        ledger,
        repo_root,
        claim_ids,
        _evaluate_ledger_fn=evaluate_ledger,
    )


def plan_review(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    analysis_dir: str | None = None,
    full_pass_threshold: float = 0.70,
) -> dict[str, Any]:
    """Compute dirty blast radius and emit the recommended `/mycelium:review` command."""
    return _dag_eval.plan_review(
        ledger,
        repo_root,
        analysis_dir=analysis_dir,
        full_pass_threshold=full_pass_threshold,
        _evaluate_ledger_fn=evaluate_ledger,
    )


def verify_ledger(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    provenance_mode: str | None = None,
    check_mode: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only verification of check receipts + mechanical table/value provenance."""
    return _dag_eval.verify_ledger(
        ledger,
        repo_root,
        claim_ids=claim_ids,
        provenance_mode=provenance_mode,
        check_mode=check_mode,
        state_dir=state_dir,
        _sha256_file_fn=_sha256_file,
        _run_provenance_fn=_run_provenance_verification,
        _compute_claim_hash_fn=compute_claim_hash,
    )


def persist_check_receipts(
    ledger_path: Path,
    repo_root: Path,
    receipts: dict[str, dict[str, Any]],
    *,
    expected_checks_by_claim: dict[str, set[str]],
    pre_receipts_by_claim: dict[str, dict[str, Any] | None],
) -> ClaimLedger:
    """Atomically publish check receipts under lock, rejecting stale/overtaking writes."""
    return _dag_eval.persist_check_receipts(
        ledger_path,
        repo_root,
        receipts,
        expected_checks_by_claim=expected_checks_by_claim,
        pre_receipts_by_claim=pre_receipts_by_claim,
        _evaluate_ledger_fn=evaluate_ledger,
        _mutate_ledger_fn=mutate_ledger,
    )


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
) -> dict[str, Any]:
    """Validate and bind findings from a Mycelium `/review` report and stamp cleared hashes."""
    return _review_ingest.ingest_review(
        ledger,
        review_path,
        repo_root,
        bindings=bindings,
        clear_claims=clear_claims,
        is_full_review=is_full_review,
        reviewed_at=reviewed_at,
        expected_snapshot=expected_snapshot,
        hygiene_waived_by=hygiene_waived_by,
        require_sidecar=require_sidecar,
        _evaluate_ledger_fn=evaluate_ledger,
        _run_provenance_fn=_run_provenance_verification,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _resolve_root_and_path(args: argparse.Namespace) -> tuple[Path, Path]:
    root = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    claims_arg = getattr(args, "claims", None)
    path = Path(claims_arg) if claims_arg else (root / DEFAULT_LEDGER_REL)
    if not path.is_absolute():
        path = root / path
    return root, path


def _print_dry_run_note(args: argparse.Namespace) -> None:
    """Say that nothing was saved; on stderr under --json so stdout stays valid JSON."""
    if not args.write:
        note = "  (dry-run; nothing was saved; pass --write to persist updates)"
        print(note, file=sys.stderr if getattr(args, "json", False) else sys.stdout)


def _cmd_init(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    target = Path(os.path.abspath(path))
    root_abs = Path(os.path.abspath(root))
    try:
        rel = target.relative_to(root_abs)
    except ValueError as exc:
        raise ClaimLedgerError(f"claim ledger path escapes repository root: {path}") from exc
    cur = root_abs
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink() or (cur.exists() and not cur.is_dir()):
            raise ClaimLedgerError(f"unsafe non-directory ancestor for claim ledger: {cur}")
    if target.is_symlink():
        raise ClaimLedgerError(f"unsafe symlink target for claim ledger: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with durable_path_lock(target, root=root_abs):
            if target.exists() and not args.force:
                print(
                    f"error: claim ledger already exists at {target} (use --force to overwrite)",
                    file=sys.stderr,
                )
                return 1
            atomic_write_text(
                target,
                _serialize_ledger(ClaimLedger(analysis=args.analysis or "")),
                root=root_abs,
            )
    except (LockError, OSError) as exc:
        raise ClaimLedgerError(str(exc)) from exc
    print(f"initialized {target}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    ev = evaluate_ledger(ledger, root)
    if args.json:
        print(json.dumps(ev.to_dict(), indent=2))
    else:
        print(f"claim_ledger check  analysis={ev.analysis or '(unnamed)'}  graph_hash={ev.graph_hash[:19]}")
        for cid in ev.topo_order:
            c = ev.claims[cid]
            inh = f"  (+{len(c.inherited_assumptions)} inherited)" if c.inherited_assumptions else ""
            deps = f"  [desc={c.descendant_count}]" if c.descendant_count else ""
            print(f"  {cid:<8} {c.effective_state:<11} ({c.declared_state}){deps}{inh}  {c.title}")
            for r in c.reasons:
                print(f"             ! {r}")
        for cw in ev.coverage_warnings:
            print(f"  [coverage] {cw['report']}: untracked conclusion(s) {cw['untracked_conclusions']}")
        for dw in ev.dependency_warnings[:10]:
            print(f"  [dep-warning] {dw['claim_id']}: {dw['message']}")
        if len(ev.dependency_warnings) > 10:
            print(f"  [dep-warning] ... and {len(ev.dependency_warnings) - 10} more (use --json for full list)")
        for lw in ev.lineage_warnings[:5]:
            print(f"  [lineage] {lw['message']}")
        if len(ev.lineage_warnings) > 5:
            print(f"  [lineage] ... and {len(ev.lineage_warnings) - 5} more (use --json for full list)")
        for cw in ev.check_warnings[:5]:
            print(f"  [check] {cw['claim_id']}: {cw['message']}")
        if len(ev.check_warnings) > 5:
            print(f"  [check] ... and {len(ev.check_warnings) - 5} more (use --json for full list)")
        for pc in ev.provenance_contradictions[:5]:
            print(f"  [provenance] {pc['claim_id']}: {pc.get('message', pc.get('code', 'contradiction'))}")
        if len(ev.provenance_contradictions) > 5:
            print(
                f"  [provenance] ... and {len(ev.provenance_contradictions) - 5} more "
                "(use --json or `verify` for full list)"
            )
        nc_prov_warns = [w for w in ev.provenance_warnings if w.get("mode") == "no-contradictions"]
        for pw in nc_prov_warns[:5]:
            print(f"  [provenance-unverified] {pw['claim_id']}: {pw['message']}")
        if len(nc_prov_warns) > 5:
            print(
                f"  [provenance-unverified] ... and {len(nc_prov_warns) - 5} more "
                "(use --json or `verify` for full list)"
            )
        if ev.hygiene_todos:
            print(f"  [hygiene] {len(ev.hygiene_todos)} non-blocking todo item(s)")
        for u in ev.unmapped_findings:
            print(
                f"  [unmapped Major] {u['review_report']}#{u['id']}: {u.get('summary', '')} "
                "(blocks clearing and crystallization until bound or triaged as hygiene)"
            )
        for u in ev.unwaived_hygiene_majors:
            print(
                f"  [unwaived Major] {u.get('review_report', '?')}#{u.get('id', '?')}: "
                f"{u.get('summary', '')} (Major {u.get('category', '')} requires epistemic resolution "
                "or human --waive-hygiene-by sign-off)"
            )
    has_open = any(c.effective_state == "open" for c in ev.claims.values())
    return 1 if has_open or ev.unmapped_findings or ev.unwaived_hygiene_majors else 0


def _cmd_gate_crystallize(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    res = gate_crystallize(ledger, root, args.claim_ids)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for item in res["allowed"]:
            print(f"  ALLOW  {item['claim_id']} ({item['effective_state']})")
            for cav in item["required_caveats"]:
                print(
                    f"           caveat [{cav['origin_claim']}/{cav['id']}, {cav['kind']}, "
                    f"accepted by {cav['accepted_by']}]: {cav['text']}"
                )
        for item in res["blocked"]:
            print(f"  BLOCK  {item['claim_id']} ({item['effective_state']}): {'; '.join(item['reasons'])}")
        for dw in res.get("dependency_warnings", [])[:5]:
            print(f"  [dep-warning] {dw['claim_id']}: {dw['message']}")
        if len(res.get("dependency_warnings", [])) > 5:
            print(f"  [dep-warning] ... and {len(res['dependency_warnings']) - 5} more")
        for lw in res.get("lineage_warnings", [])[:5]:
            print(f"  [lineage] {lw['message']}")
        if len(res.get("lineage_warnings", [])) > 5:
            print(f"  [lineage] ... and {len(res['lineage_warnings']) - 5} more")
        for cw in res.get("check_warnings", [])[:5]:
            print(f"  [check] {cw['claim_id']}: {cw['message']}")
        if len(res.get("check_warnings", [])) > 5:
            print(f"  [check] ... and {len(res['check_warnings']) - 5} more")
        for pc in res.get("provenance_contradictions", [])[:5]:
            print(f"  [provenance] {pc['claim_id']}: {pc.get('message', pc.get('code', 'contradiction'))}")
        if len(res.get("provenance_contradictions", [])) > 5:
            print(f"  [provenance] ... and {len(res['provenance_contradictions']) - 5} more")
        nc_prov_warns = [
            w for w in res.get("provenance_warnings", []) if w.get("mode") == "no-contradictions"
        ]
        for pw in nc_prov_warns[:5]:
            print(f"  [provenance-unverified] {pw['claim_id']}: {pw['message']}")
        if len(nc_prov_warns) > 5:
            print(f"  [provenance-unverified] ... and {len(nc_prov_warns) - 5} more")
    return 0 if res["eligible"] else 1


class _PlanReviewConflict(Exception):
    """Internal signal that ledger or artifact state changed before snapshot commit."""


def _planning_state(ledger: ClaimLedger) -> dict[str, Any]:
    """Return planning-relevant ledger state, excluding content-addressed review_snapshots."""
    state = ledger.to_dict()
    state.pop("review_snapshots", None)
    return state


def _cmd_plan_review(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    if not args.write:
        try:
            ledger = load_ledger(path, root)
            plan = plan_review(
                ledger,
                root,
                analysis_dir=args.analysis_dir,
                full_pass_threshold=args.full_threshold,
            )
        except (LockError, OSError) as exc:
            raise ClaimLedgerError(str(exc)) from exc
    else:
        max_attempts = 3
        plan = None
        for attempt in range(max_attempts):
            try:
                ledger = load_ledger(path, root)
                expected_state = _planning_state(ledger)
                plan = plan_review(
                    ledger,
                    root,
                    analysis_dir=args.analysis_dir,
                    full_pass_threshold=args.full_threshold,
                )
                ev = evaluate_ledger(
                    ledger,
                    root,
                    _include_advisories=False,
                    _include_provenance=False,
                )
            except (LockError, OSError) as exc:
                raise ClaimLedgerError(str(exc)) from exc

            snap_hash = ev.full_snapshot_hash
            if snap_hash != plan["full_snapshot_hash"]:
                if attempt + 1 < max_attempts:
                    continue
                raise ClaimLedgerError(
                    "artifacts changed concurrently while planning review "
                    f"(plan={plan['full_snapshot_hash']}, snapshot={snap_hash}); re-run plan-review"
                )

            snap_entry = {
                "created_at": utc_now_iso(),
                "evidence_hashes": {cid: ev.claims[cid].evidence_hash for cid in ev.topo_order},
                "non_prose_hashes": {cid: ev.claims[cid].non_prose_hash for cid in ev.topo_order},
                "full_snapshot_hash": snap_hash,
            }

            def _record_snapshot(fresh_ledger: ClaimLedger) -> None:
                if _planning_state(fresh_ledger) != expected_state:
                    raise _PlanReviewConflict(
                        "claim ledger changed concurrently while planning review"
                    )
                fresh_ev = evaluate_ledger(
                    fresh_ledger,
                    root,
                    _include_advisories=False,
                    _include_provenance=False,
                )
                if (
                    fresh_ev.full_snapshot_hash != snap_hash
                    or {
                        cid: fresh_ev.claims[cid].non_prose_hash for cid in fresh_ev.topo_order
                    }
                    != snap_entry["non_prose_hashes"]
                ):
                    raise _PlanReviewConflict(
                        "artifacts changed concurrently while planning review "
                        f"(plan={snap_hash}, current={fresh_ev.full_snapshot_hash})"
                    )
                existing = fresh_ledger.review_snapshots.get(snap_hash)
                existing_created = (
                    existing.get("created_at") if isinstance(existing, dict) else None
                )
                if (
                    isinstance(existing, dict)
                    and isinstance(existing_created, str)
                    and bool(existing_created.strip())
                    and existing.get("evidence_hashes") == snap_entry["evidence_hashes"]
                    and existing.get("non_prose_hashes") == snap_entry["non_prose_hashes"]
                    and existing.get("full_snapshot_hash") == snap_entry["full_snapshot_hash"]
                ):
                    return
                fresh_ledger.review_snapshots[snap_hash] = snap_entry

            try:
                mutate_ledger(path, root, _record_snapshot, write=True)
                break
            except _PlanReviewConflict as conflict:
                if attempt + 1 < max_attempts:
                    continue
                raise ClaimLedgerError(f"{conflict}; re-run plan-review") from None
        assert plan is not None
    if args.json:
        print(json.dumps(plan, indent=2))
    else:
        print(f"mode: {plan['mode']}  (skip_fraction={plan['skip_fraction']:.0%}, full_pass_due={plan['full_pass_due']})")
        print(f"  snapshot: {plan['full_snapshot_hash']}")
        print(f"  dirty ({len(plan['dirty_claims'])}):   {', '.join(plan['dirty_claims']) or '(none)'}")
        print(f"  cleared ({len(plan['cleared_claims'])}): {', '.join(plan['cleared_claims']) or '(none)'}")
        if plan["recommended_command"]:
            print(f"  command: {plan['recommended_command']}")
        if plan.get("recommended_dispatch"):
            dispatch = plan["recommended_dispatch"]
            if dispatch == "subagents" and plan.get("unreviewed_dirty_claims"):
                unrev = ", ".join(plan["unreviewed_dirty_claims"])
                print(f"  dispatch: {dispatch} (independent cold-read required for unreviewed claim(s): {unrev})")
            elif dispatch == "verification_re_review":
                print(
                    f"  dispatch: {dispatch} (prior review exists; in-line allowed for prose-only/small fixes, "
                    "sub-agents for substantive code/table edits)"
                )
            else:
                print(f"  dispatch: {dispatch}")
        for u in plan["unmapped_findings"]:
            print(f"  [unmapped Major] {u['review_report']}#{u['id']}: {u.get('summary', '')}")
        for u in plan.get("unwaived_hygiene_majors", []):
            print(f"  [unwaived Major] {u.get('review_report', '?')}#{u.get('id', '?')}: {u.get('summary', '')}")
        for dw in plan.get("dependency_warnings", [])[:5]:
            print(f"  [dep-warning] {dw['claim_id']}: {dw['message']}")
        if len(plan.get("dependency_warnings", [])) > 5:
            print(f"  [dep-warning] ... and {len(plan['dependency_warnings']) - 5} more (use --json for full list)")
        for lw in plan.get("lineage_warnings", [])[:5]:
            print(f"  [lineage] {lw['message']}")
        if len(plan.get("lineage_warnings", [])) > 5:
            print(f"  [lineage] ... and {len(plan['lineage_warnings']) - 5} more (use --json for full list)")
        for cw in plan.get("check_warnings", [])[:5]:
            print(f"  [check] {cw['claim_id']}: {cw['message']}")
        if len(plan.get("check_warnings", [])) > 5:
            print(f"  [check] ... and {len(plan['check_warnings']) - 5} more (use --json for full list)")
        for pc in plan.get("provenance_contradictions", [])[:5]:
            print(f"  [provenance] {pc['claim_id']}: {pc.get('message', pc.get('code', 'contradiction'))}")
        if len(plan.get("provenance_contradictions", [])) > 5:
            print(
                f"  [provenance] ... and {len(plan['provenance_contradictions']) - 5} more "
                "(use --json or `verify` for full list)"
            )
        nc_prov_warns = [
            w for w in plan.get("provenance_warnings", []) if w.get("mode") == "no-contradictions"
        ]
        for pw in nc_prov_warns[:5]:
            print(f"  [provenance-unverified] {pw['claim_id']}: {pw['message']}")
        if len(nc_prov_warns) > 5:
            print(
                f"  [provenance-unverified] ... and {len(nc_prov_warns) - 5} more "
                "(use --json or `verify` for full list)"
            )
    _print_dry_run_note(args)
    return 0


def _cmd_ingest_review(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    rev_path = Path(args.review)
    if not rev_path.is_absolute():
        rev_path = root / rev_path
    bindings = parse_bind_specs(args.bind)
    clear_list = [c.strip() for chunk in args.clear for c in chunk.split(",") if c.strip()]

    def _op(ledger: ClaimLedger) -> dict[str, Any]:
        return ingest_review(
            ledger,
            rev_path,
            root,
            bindings=bindings,
            clear_claims=clear_list,
            is_full_review=args.full,
            expected_snapshot=args.snapshot,
            hygiene_waived_by=args.waive_hygiene_by,
            require_sidecar=args.require_sidecar,
        )

    _, summary = mutate_ledger(path, root, _op, write=args.write)
    if args.json:
        print(json.dumps(summary, indent=2))
        _print_dry_run_note(args)
    else:
        print(
            f"ingested {summary['parsed_findings']} findings from {summary['review_report']}: "
            f"{len(summary['attached'])} bound, {len(summary['hygiene_added'])} hygiene, "
            f"{len(summary['unmapped_majors'])} unmapped Major, {len(summary['cleared_claims'])} cleared"
        )
        for um in summary["unmapped_majors"]:
            print(f"  [unmapped Major] {um['id']} ({um['category']}): {um['title']}")
            print(
                f"    hint: bind with --bind {um['id']}=<CLAIM_ID>:epistemic "
                "(or add '**Claims**: <CLAIM_ID>' to the finding body)"
            )
        for sk in summary["clear_skipped"]:
            print(f"  [not cleared] {sk['claim_id']}: {sk['reason']}")
        if summary["full_review_skipped"]:
            print(f"  [full review not recorded] {summary['full_review_skipped']}")
        _print_dry_run_note(args)
    return 0


def _cmd_accept_assumption(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    _, a = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.accept_assumption(args.claim, args.assumption, accepted_by=args.by),
        write=args.write,
    )
    print(f"accepted {args.claim}/{a.id} as contingent (by {a.accepted_by} at {a.accepted_at})")
    _print_dry_run_note(args)
    return 0



def _cmd_flag_asset(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    updated_ledger, asset = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.flag_data_asset(args.asset, caveat=args.caveat, flagged_by=args.by),
        write=args.write,
    )
    br: dict[str, Any] | None = None
    br_error: str | None = None
    try:
        br = blast_radius(updated_ledger, root, [asset.id])
    except ClaimLedgerError as exc:
        br_error = str(exc)
    if getattr(args, "json", False):
        payload: dict[str, Any] = {"asset": asset.to_dict(), "blast_radius": br}
        if br_error is not None:
            payload["blast_radius_error"] = br_error
        print(json.dumps(payload, indent=2))
        _print_dry_run_note(args)
        return 0
    print(f"flagged data_asset {asset.id}: {asset.caveat} (by {asset.flagged_by})")
    if br_error is not None:
        print(f"  [warning] blast radius unavailable: {br_error}")
    elif br is not None:
        if br["affected_claims"] or br["affected_steps"]:
            claims_str = ", ".join(br["affected_claims"]) or "(none)"
            print(
                f"  blast radius: {len(br['affected_steps'])} declared step(s), "
                f"{len(br['affected_outputs'])} output(s), "
                f"{len(br['affected_claims'])} claim(s) [{claims_str}]"
            )
        if br.get("truncated"):
            print("  [warning] declared-workflow blast radius was truncated; downstream impact list is incomplete")
    _print_dry_run_note(args)
    return 0


def _cmd_sync_declared_deps(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    claim_ids = _parse_claim_id_args(args.claim)

    def _op(ledger: ClaimLedger) -> dict[str, Any]:
        return sync_declared_deps(
            ledger,
            root,
            claim_ids=claim_ids,
            include_scripts=not args.no_scripts,
            include_assets=not args.no_assets,
            include_claims=not args.no_claims,
        )

    _, res = mutate_ledger(path, root, _op, write=args.write)
    if args.json:
        print(json.dumps(res, indent=2))
        _print_dry_run_note(args)
        return 0
    if not res["has_declared_steps"]:
        print("sync-declared-deps: no declared steps found in .living/log/declared-steps/")
        return 0
    if not res["updated_claims"]:
        print("sync-declared-deps: all selected claims already declare discovered upstream edges")
        for g in res.get("gaps") or []:
            print(f"  [gap] {g.get('message', g.get('kind', 'declared-steps gap'))}")
        return 0
    print(
        f"sync-declared-deps: {res['total_edges_added']} edge(s) across "
        f"{len(res['updated_claims'])} claim(s)"
    )
    for cid in res["updated_claims"]:
        ch = res["changes"][cid]
        parts: list[str] = []
        if ch.get("claims"):
            parts.append("claims+=" + ",".join(ch["claims"]))
        if ch.get("scripts"):
            parts.append("scripts+=" + ",".join(ch["scripts"]))
        if ch.get("data_assets"):
            parts.append("data_assets+=" + ",".join(ch["data_assets"]))
        print(f"  {cid}: {'; '.join(parts)}")
    for sk in res.get("skipped") or []:
        print(f"  [skipped] {sk['message']}")
    for g in res.get("gaps") or []:
        print(f"  [gap] {g.get('message', g.get('kind', 'declared-steps gap'))}")
    _print_dry_run_note(args)
    return 0


def _cmd_blast_radius(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    param_keys = [
        tok.strip()
        for chunk in (args.param or [])
        for tok in chunk.split(",")
        if tok.strip()
    ]
    res = blast_radius(ledger, root, args.targets, param_keys=param_keys or None)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(claim_declared_dag.format_blast_radius_report(res))
    return 0


def _cmd_unflag_asset(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    _, asset = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.unflag_data_asset(args.asset, unflagged_by=args.by, note=args.note),
        write=args.write,
    )
    print(f"unflagged data_asset {asset.id} (by {args.by.strip()}): {args.note.strip()}")
    _print_dry_run_note(args)
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    _, f = mutate_ledger(
        path,
        root,
        lambda ledger: ledger.resolve_finding(
            args.claim,
            args.finding,
            status=args.status,
            note=args.note,
            assumption_id=args.assumption,
            review_report=args.review,
        ),
        write=args.write,
    )
    print(f"marked {args.claim}/{f.id} -> {f.status}")
    _print_dry_run_note(args)
    return 0


def _parse_claim_id_args(raw_list: list[str]) -> list[str] | None:
    if not raw_list:
        return None
    out: list[str] = []
    for chunk in raw_list:
        for tok in chunk.split(","):
            s = tok.strip()
            if s:
                out.append(s)
    if not out:
        raise ClaimLedgerError("--claim requires at least one non-empty claim ID")
    return out


def _cmd_run_checks(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    claim_ids = _parse_claim_id_args(args.claim)
    order = topological_order(ledger)
    cmap = ledger.claim_map()
    if claim_ids is not None:
        preview_targets = [cid for cid in claim_ids if cid in cmap]
    else:
        preview_targets = [cid for cid in order if cmap[cid].checks]
    pre_checks = {cid: set(cmap[cid].checks) for cid in preview_targets}
    pre_receipts = {cid: copy.deepcopy(ledger.check_receipts.get(cid)) for cid in preview_targets}

    res = run_ledger_checks(
        ledger,
        root,
        claim_ids=claim_ids,
        runner=args.runner,
        python_exe=args.python,
        rscript_exe=args.rscript,
        timeout_s=args.timeout,
        ledger_path=path,
    )
    if args.write and res["receipts"]:
        persist_check_receipts(
            path,
            root,
            res["receipts"],
            expected_checks_by_claim=pre_checks,
            pre_receipts_by_claim=pre_receipts,
        )

    if args.json:
        print(json.dumps(res, indent=2))
        if res["receipts"]:
            _print_dry_run_note(args)
    else:
        if not res["ran_claims"]:
            print("claim_ledger run-checks: no claims declare depends_on.checks")
        else:
            print(
                f"claim_ledger run-checks  analysis={res['analysis'] or '(unnamed)'}  "
                f"claims={len(res['ran_claims'])}"
            )
            for cid in res["ran_claims"]:
                rec = res["receipts"][cid]
                print(
                    f"  {cid:<8} {rec['status']:<9} "
                    f"({len(rec['checks'])} check(s), {rec['duration_ms']}ms, "
                    f"evidence={rec['evidence_hash'][:19]})"
                )
                for entry in rec["checks"]:
                    counts = []
                    if entry.get("passed_count") is not None:
                        counts.append(f"{entry['passed_count']} passed")
                    if entry.get("failed_count"):
                        counts.append(f"{entry['failed_count']} failed")
                    if entry.get("skipped_count"):
                        counts.append(f"{entry['skipped_count']} skipped")
                    extra = f" [{', '.join(counts)}]" if counts else ""
                    reason = f" ({entry['failure_reason']})" if entry.get("failure_reason") else ""
                    print(
                        f"             - {entry['path']} [{entry['runner']}]: "
                        f"{entry['status']} (exit={entry['exit_code']}){extra}{reason}"
                    )
                if rec.get("mutated_artifacts"):
                    print(f"             ! mutated artifacts: {', '.join(rec['mutated_artifacts'])}")
            _print_dry_run_note(args)
    return 0 if res["all_passed"] else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    root, path = _resolve_root_and_path(args)
    ledger = load_ledger(path, root)
    claim_ids = _parse_claim_id_args(args.claim)
    res = verify_ledger(
        ledger,
        root,
        claim_ids=claim_ids,
        provenance_mode=args.provenance_mode,
        check_mode=args.check_mode,
        state_dir=args.state_dir,
    )
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"claim_ledger verify  analysis={res['analysis'] or '(unnamed)'}  passed={res['passed']}")
        any_checks = any(
            res["checks"][cid]["status"] != "not_applicable" for cid in res["selected_claims"]
        )
        if any_checks:
            print("Check receipts:")
            for cid in res["selected_claims"]:
                chk = res["checks"][cid]
                if chk["status"] == "not_applicable":
                    continue
                print(f"  {cid:<8} [{chk['status']}] (mode={chk['mode']})")
                for r in chk.get("blocking_reasons") or []:
                    print(f"             ! {r}")
                for w in chk.get("advisory_warnings") or []:
                    print(f"             ~ {w['message']}")
        print(claim_provenance_verifier.format_provenance_report(res["provenance"]))
    return 0 if res["passed"] else 1


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--repo", help="repository root (default: current working directory)")
    p.add_argument("--claims", help="path to claims.json (default: .living/claims.json)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="initialize an empty .living/claims.json ledger")
    _add_common_flags(p_init)
    p_init.add_argument("--analysis", default="")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_check = sub.add_parser("check", help="evaluate claim DAG, hashes, coverage, and effective states")
    _add_common_flags(p_check)
    p_check.add_argument("--json", action="store_true")
    p_check.set_defaults(func=_cmd_check)

    p_gate = sub.add_parser("gate-crystallize", help="block crystallization of open/retracted claims and surface contingent caveats")
    p_gate.add_argument("claim_ids", nargs="+", help="claim ID(s) to check before crystallizing into .living/findings/")
    _add_common_flags(p_gate)
    p_gate.add_argument("--json", action="store_true")
    p_gate.set_defaults(func=_cmd_gate_crystallize)

    p_plan = sub.add_parser("plan-review", help="compute dirty claims and emit `/mycelium:review --focus` command")
    _add_common_flags(p_plan)
    p_plan.add_argument("--analysis-dir", help="analysis directory for the recommended review command")
    p_plan.add_argument("--full-threshold", type=float, default=0.70)
    p_plan.add_argument("--write", action="store_true", help="persist pre-review evidence snapshot for ingest-review --snapshot")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=_cmd_plan_review)

    p_ing = sub.add_parser("ingest-review", help="validate and bind findings from a `/mycelium:review` report and stamp cleared hashes")
    p_ing.add_argument("review", help="repo-relative path to validated Mycelium review report")
    _add_common_flags(p_ing)
    p_ing.add_argument("--bind", action="append", default=[], help="F_ID=C1,C2:epistemic|hygiene[:refutes=ASSUMP_ID]")
    p_ing.add_argument("--clear", action="append", default=[], help="comma-separated claim ID(s) to clear if unblocked")
    p_ing.add_argument("--snapshot", help="review-time evidence snapshot sha256 from plan-review")
    p_ing.add_argument(
        "--waive-hygiene-by",
        help="human reviewer name required to triage a Major epistemic-category finding as :hygiene",
    )
    p_ing.add_argument("--full", action="store_true", help="record as a full top-down report-time review pass")
    p_ing.add_argument(
        "--require-sidecar",
        action="store_true",
        help="fail if the companion <report>.meta.json structured sidecar is missing",
    )
    p_ing.add_argument("--write", action="store_true", help="persist updated ledger atomically")
    p_ing.add_argument("--json", action="store_true")
    p_ing.set_defaults(func=_cmd_ingest_review)

    p_acc = sub.add_parser("accept-assumption", help="human-only sign-off for a claim's contingent assumption")
    p_acc.add_argument("claim")
    p_acc.add_argument("assumption")
    p_acc.add_argument("--by", required=True, help="human reviewer name (automated/agent identities rejected)")
    _add_common_flags(p_acc)
    p_acc.add_argument("--write", action="store_true")
    p_acc.set_defaults(func=_cmd_accept_assumption)

    p_flag = sub.add_parser("flag-asset", help="flag a shared data asset so dependent claims become stale")
    p_flag.add_argument("asset")
    p_flag.add_argument("--caveat", required=True)
    p_flag.add_argument("--by", required=True)
    _add_common_flags(p_flag)
    p_flag.add_argument("--write", action="store_true")
    p_flag.add_argument("--json", action="store_true")
    p_flag.set_defaults(func=_cmd_flag_asset)

    p_unflag = sub.add_parser(
        "unflag-asset",
        help="human-only release of a flagged data asset (keeps the old caveat in unflag_history)",
    )
    p_unflag.add_argument("asset")
    p_unflag.add_argument("--by", required=True, help="human reviewer name (automated/agent identities rejected)")
    p_unflag.add_argument("--note", required=True, help="why the flag no longer applies")
    _add_common_flags(p_unflag)
    p_unflag.add_argument("--write", action="store_true")
    p_unflag.set_defaults(func=_cmd_unflag_asset)

    p_res = sub.add_parser("resolve", help="mark an attached finding resolved or accepted_contingent")
    p_res.add_argument("claim")
    p_res.add_argument("finding", help="finding ID (e.g. F1) or '<review_report>::F1'")
    p_res.add_argument("--status", default="resolved", choices=("resolved", "accepted_contingent"))
    p_res.add_argument("--assumption", help="human-accepted assumption ID (required for accepted_contingent)")
    p_res.add_argument("--review", help="repo-relative review report path to disambiguate duplicate finding IDs")
    p_res.add_argument("--note")
    _add_common_flags(p_res)
    p_res.add_argument("--write", action="store_true")
    p_res.set_defaults(func=_cmd_resolve)

    p_run = sub.add_parser(
        "run-checks",
        help="execute declared depends_on.checks and record snapshot-bound receipts",
    )
    p_run.add_argument(
        "--claim",
        action="append",
        default=[],
        help="comma-separated claim ID(s) to run checks for (default: all claims declaring depends_on.checks)",
    )
    p_run.add_argument(
        "--runner",
        default="auto",
        choices=claim_check_runner.RUNNERS,
        help="check runner mode (default: auto)",
    )
    p_run.add_argument("--python", help="explicit Python executable to run .py checks")
    p_run.add_argument("--rscript", help="explicit Rscript executable to run .R checks")
    p_run.add_argument(
        "--timeout",
        type=float,
        default=claim_check_runner.DEFAULT_CHECK_TIMEOUT_S,
        help="per-check timeout in seconds",
    )
    _add_common_flags(p_run)
    p_run.add_argument("--write", action="store_true", help="persist receipts atomically into claims.json")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run_checks)

    p_ver = sub.add_parser(
        "verify",
        help="read-only check-receipt and mechanical table/value provenance verification",
    )
    p_ver.add_argument(
        "--claim",
        action="append",
        default=[],
        help="comma-separated claim ID(s) to verify (default: all claims)",
    )
    p_ver.add_argument(
        "--provenance-mode",
        choices=PROVENANCE_MODES,
        default=None,
        help="override provenance enforcement mode for this verification run",
    )
    p_ver.add_argument(
        "--check-mode",
        choices=CHECK_RECEIPT_MODES,
        default=None,
        help="override check-receipt enforcement mode for this verification run",
    )
    p_ver.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="override Mycelium state directory for read-only lineage lookup",
    )
    _add_common_flags(p_ver)
    p_ver.add_argument("--json", action="store_true")
    p_ver.set_defaults(func=_cmd_verify)

    p_sync = sub.add_parser(
        "sync-declared-deps",
        help="walk .living/log/declared-steps/ backward to auto-populate missing depends_on edges",
    )
    p_sync.add_argument(
        "--claim",
        action="append",
        default=[],
        help="comma-separated claim ID(s) to sync (default: all claims)",
    )
    p_sync.add_argument(
        "--no-scripts",
        action="store_true",
        help="do not add discovered upstream scripts/workflow files to depends_on.scripts",
    )
    p_sync.add_argument(
        "--no-assets",
        action="store_true",
        help="do not add discovered upstream registered data_assets to depends_on.data_assets",
    )
    p_sync.add_argument(
        "--no-claims",
        action="store_true",
        help="do not add discovered upstream claims (from intermediate tables) to depends_on.claims",
    )
    _add_common_flags(p_sync)
    p_sync.add_argument("--write", action="store_true", help="persist updated ledger atomically")
    p_sync.add_argument("--json", action="store_true")
    p_sync.set_defaults(func=_cmd_sync_declared_deps)

    p_br = sub.add_parser(
        "blast-radius",
        help="walk .living/log/declared-steps/ forward to compute affected steps, outputs, and claims",
    )
    p_br.add_argument(
        "targets",
        nargs="+",
        help="data_asset ID(s), repo-relative file path(s), or '<params_file>:<dotted.key>' selector(s)",
    )
    p_br.add_argument(
        "--param",
        action="append",
        default=[],
        help="optional comma-separated DVC dotted parameter key(s) to filter stages reading params.yaml",
    )
    _add_common_flags(p_br)
    p_br.add_argument("--json", action="store_true")
    p_br.set_defaults(func=_cmd_blast_radius)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ClaimLedgerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
