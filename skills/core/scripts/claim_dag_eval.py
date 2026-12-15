"""Claim DAG evaluation, hashing, missing-edge floor, crystallization gate, and planner.

Pure Python 3.10+ stdlib only; builds on `claim_model`, `claim_prose_anchors`,
`claim_check_runner`, `claim_declared_dag`, and `claim_provenance_verifier`.
"""

from __future__ import annotations

import ast
import copy
import json
import os
import posixpath
import stat
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import claim_check_runner
import claim_declared_dag
import claim_provenance_verifier
import dataset_source_check
from claim_model import (
    CHECK_RECEIPT_MODES,
    PROVENANCE_MODES,
    Claim,
    ClaimLedger,
    ClaimLedgerError,
    UnsafePathError,
    _LINEAGE_IGNORED_PREFIXES,
    _canonical_json,
    _hash_or_unreadable,
    _read_regular_utf8,
    _resolve_contained_path,
    _resolve_or_unsafe,
    _sha256_file,
    _sha256_text,
    _unwaived_hygiene_majors,
    _unwaived_hygiene_reasons,
    is_human_signer,
    mutate_ledger,
)
from claim_prose_anchors import (
    _extract_claim_section_located,
    _load_tagged_report,
    _mark_gfm_table_lines,
    scan_report_conclusions,
)

# ---------------------------------------------------------------------------
# DAG evaluation, hashing, crystallization gate, and scoped-review planner
# ---------------------------------------------------------------------------


def topological_order(ledger: ClaimLedger) -> list[str]:
    """Validate DAG integrity (no cycles, no dangling refs) and return roots-first order."""
    cmap = ledger.claim_map()
    indeg: dict[str, int] = {c.id: 0 for c in ledger.claims}
    children: dict[str, list[str]] = defaultdict(list)

    for c in ledger.claims:
        for aid in c.data_assets:
            if aid not in ledger.data_assets:
                raise ClaimLedgerError(f"claim {c.id}: references unknown data_asset {aid!r}")
        for up in c.depends_on_claims:
            if up not in cmap:
                raise ClaimLedgerError(f"claim {c.id}: depends on unknown claim {up!r}")
            if up == c.id:
                raise ClaimLedgerError(f"claim {c.id}: cannot depend on itself")
            children[up].append(c.id)
            indeg[c.id] += 1

    q = deque([c.id for c in ledger.claims if indeg[c.id] == 0])
    order: list[str] = []
    while q:
        nid = q.popleft()
        order.append(nid)
        for ch in children[nid]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(order) != len(ledger.claims):
        cyclic = sorted(set(cmap) - set(order))
        raise ClaimLedgerError(f"Claim DAG contains a cycle involving: {', '.join(cyclic)}")
    return order


def descendant_counts(ledger: ClaimLedger) -> dict[str, int]:
    children: dict[str, list[str]] = defaultdict(list)
    for c in ledger.claims:
        for up in c.depends_on_claims:
            children[up].append(c.id)
    counts: dict[str, int] = {}
    for c in ledger.claims:
        seen: set[str] = set()
        stack = list(children[c.id])
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(children[cur])
        counts[c.id] = len(seen)
    return counts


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
    _sha256_file_fn: Callable[[Path, dict[Path, str] | None], str] | None = None,
) -> tuple[str, str, list[str], str | None]:
    """Compute `(current_hash, evidence_hash, missing, anchor_method)` for `claim`."""
    sha256_fn = _sha256_file_fn or _sha256_file
    missing: list[str] = []
    anchor_method: str | None = None
    prose_hash: str | None = None
    embedded_tables_hash: str | None = None

    rp = _resolve_or_unsafe(claim.report, repo_root, missing) if claim.report else None
    if claim.report and rp is None:
        pass
    elif claim.report:
        try:
            sec_text, anchor_method, resolved_line = _extract_claim_section_located(
                rp, claim, report_cache=report_cache
            )
        except ClaimLedgerError as exc:
            # One unreadable or malformed report (an unclosed code fence in a draft, a file
            # the user cannot read) blocks only the claims anchored in it.
            missing.append(f"unreadable:{claim.report} ({exc})")
            sec_text, anchor_method, resolved_line = None, "unreadable", None
        if anchor_method == "unreadable":
            pass
        elif sec_text is None:
            if anchor_method and (
                anchor_method.startswith("ambiguous_") or anchor_method == "unscoped_numbered_section"
            ):
                missing.append(f"{anchor_method}:{claim.report}#{claim.section or claim.id}")
            else:
                missing.append(f"report_section:{claim.report}#{claim.section or claim.id}")
        else:
            prose_hash = _sha256_text(sec_text)
            tagged_rep = _load_tagged_report(rp, report_cache=report_cache)
            if tagged_rep is not None:
                table_idxs = _mark_gfm_table_lines(tagged_rep)
                table_lines = [
                    tagged_rep[i][0].strip() for i in sorted(table_idxs)
                ]
                if table_lines:
                    embedded_tables_hash = _sha256_text("\n".join(table_lines))
            if resolved_line_out is not None and resolved_line is not None:
                resolved_line_out[claim.id] = resolved_line
    else:
        prose_hash = _sha256_text(claim.title)

    script_hashes: dict[str, str | None] = {}
    for s in sorted(set(claim.scripts)):
        sp = _resolve_or_unsafe(s, repo_root, missing)
        if sp is None:
            script_hashes[s] = None
        elif sp.is_file():
            script_hashes[s] = _hash_or_unreadable(sp, s, file_cache, missing, sha256_file_fn=sha256_fn)
        else:
            script_hashes[s] = None
            missing.append(f"script:{s}")

    table_hashes: dict[str, str | None] = {}
    for t in sorted(set(claim.tables)):
        tp = _resolve_or_unsafe(t, repo_root, missing)
        if tp is None:
            table_hashes[t] = None
        elif tp.is_file():
            table_hashes[t] = _hash_or_unreadable(tp, t, file_cache, missing, sha256_file_fn=sha256_fn)
        else:
            table_hashes[t] = None
            missing.append(f"table:{t}")

    check_hashes: dict[str, str | None] = {}
    for chk in sorted(set(claim.checks)):
        cp = _resolve_or_unsafe(chk, repo_root, missing)
        if cp is None:
            check_hashes[chk] = None
        elif cp.is_file():
            check_hashes[chk] = _hash_or_unreadable(cp, chk, file_cache, missing, sha256_file_fn=sha256_fn)
        else:
            check_hashes[chk] = None
            missing.append(f"check:{chk}")
    if check_hashes_out is not None:
        check_hashes_out[claim.id] = dict(check_hashes)

    effective_value_files: list[str] = list(claim.value_files)
    _norm_vf = (
        claim_provenance_verifier._normalize_repo_rel_posix
        if hasattr(claim_provenance_verifier, "_normalize_repo_rel_posix")
        else None
    )
    seen_vf_norm: set[str] = set()
    for vf in effective_value_files:
        norm = _norm_vf(vf) if _norm_vf is not None else vf
        if norm:
            seen_vf_norm.add(norm)
    if ledger.provenance_mode(claim) != "advisory" and hasattr(
        claim_provenance_verifier, "discover_claim_value_files"
    ):
        for vf in claim_provenance_verifier.discover_claim_value_files(claim, ledger, repo_root):
            norm = _norm_vf(vf) if _norm_vf is not None else vf
            if vf not in effective_value_files and (norm is None or norm not in seen_vf_norm):
                effective_value_files.append(vf)
                if norm:
                    seen_vf_norm.add(norm)
    value_file_hashes: dict[str, str | None] = {}
    value_file_hashes_norm: dict[str, str | None] = {}
    for vf in sorted(set(effective_value_files)):
        vp = _resolve_or_unsafe(vf, repo_root, missing)
        if vp is None:
            vf_digest: str | None = None
        elif vp.is_file():
            vf_digest = _hash_or_unreadable(vp, vf, file_cache, missing, sha256_file_fn=sha256_fn)
        else:
            vf_digest = None
            missing.append(f"value_file:{vf}")
        value_file_hashes[vf] = vf_digest
        norm_key = (_norm_vf(vf) if _norm_vf is not None else vf) or vf
        value_file_hashes_norm[norm_key] = vf_digest
    if value_file_hashes_out is not None:
        value_file_hashes_out[claim.id] = value_file_hashes_norm

    asset_snapshot: dict[str, dict[str, Any]] = {}
    for aid in sorted(set(claim.data_assets)):
        a = ledger.data_assets[aid]
        path_hash = None
        if a.path:
            ap = _resolve_or_unsafe(a.path, repo_root, missing)
            if ap is None:
                pass
            elif ap.is_file():
                path_hash = _hash_or_unreadable(ap, a.path, file_cache, missing, sha256_file_fn=sha256_fn)
            else:
                missing.append(f"data_asset:{aid}:{a.path}")
        asset_snap: dict[str, Any] = {
            "status": a.status,
            "caveat": a.caveat,
            "path": a.path,
            "column": a.column,
            "description": a.description,
            "path_hash": path_hash,
        }
        if a.source_file:
            asset_snap["source_file"] = a.source_file
        asset_snapshot[aid] = asset_snap

    up_ev = upstream_evidence_hashes if upstream_evidence_hashes is not None else upstream_hashes
    evidence_payload: dict[str, Any] = {
        "id": claim.id,
        "declared_state": claim.declared_state,
        "prose_hash": prose_hash,
        "scripts": script_hashes,
        "tables": table_hashes,
        "data_assets": asset_snapshot,
        # Hash assumption text/kind, NOT accepted_by/accepted_at/accepted_digest, so
        # human sign-off on the reviewed wording promotes open -> contingent without
        # redundant re-review, while editing text/kind invalidates BOTH hash and sign-off.
        "assumptions": [{"id": a.id, "text": a.text, "kind": a.kind} for a in claim.assumptions],
        "upstream_evidence": {
            up: up_ev.get(up) for up in sorted(set(claim.depends_on_claims))
        },
    }
    # Omit `"checks"`, `"check_configs"`, `"value_files"`, and `"access_checks"` when empty so
    # existing ledgers without them keep byte-identical evidence_hash and cleared_hash values.
    if check_hashes:
        evidence_payload["checks"] = check_hashes
        check_cfg_hashes = (
            claim_check_runner.collect_pytest_config_hashes(claim, repo_root, file_cache=file_cache)
            if hasattr(claim_check_runner, "collect_pytest_config_hashes")
            else {}
        )
        if check_cfg_hashes:
            evidence_payload["check_configs"] = check_cfg_hashes
    if value_file_hashes:
        evidence_payload["value_files"] = value_file_hashes
    if claim.access_checks:
        evidence_payload["access_checks"] = claim.access_checks
    evidence_hash = _sha256_text(_canonical_json(evidence_payload))
    if non_prose_hashes_out is not None:
        up_np = upstream_non_prose_hashes if upstream_non_prose_hashes is not None else {}
        non_prose_payload = {
            k: v for k, v in evidence_payload.items() if k not in ("prose_hash", "upstream_evidence")
        }
        if embedded_tables_hash is not None:
            non_prose_payload["embedded_tables_hash"] = embedded_tables_hash
        non_prose_payload["upstream_non_prose"] = {
            up: up_np.get(up) for up in sorted(set(claim.depends_on_claims))
        }
        non_prose_hashes_out[claim.id] = _sha256_text(_canonical_json(non_prose_payload))
    full_payload = {
        "evidence_hash": evidence_hash,
        "upstream": {
            up: {"state": upstream_states.get(up), "hash": upstream_hashes.get(up)}
            for up in sorted(set(claim.depends_on_claims))
        },
    }
    return _sha256_text(_canonical_json(full_payload)), evidence_hash, missing, anchor_method


@dataclass
class ClaimEvaluation:
    claim_id: str
    title: str
    declared_state: str
    effective_state: str
    current_hash: str
    evidence_hash: str
    cleared_hash: str | None
    hash_synced: bool
    descendant_count: int
    anchor_method: str | None
    reasons: list[str] = field(default_factory=list)
    open_blockers: list[str] = field(default_factory=list)
    hygiene_items: list[str] = field(default_factory=list)
    own_assumptions: list[dict[str, Any]] = field(default_factory=list)
    inherited_assumptions: list[dict[str, Any]] = field(default_factory=list)
    flagged_assets: list[str] = field(default_factory=list)
    check_status: str = "not_applicable"
    provenance_status: str = "not_applicable"
    non_prose_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "title": self.title,
            "declared_state": self.declared_state,
            "effective_state": self.effective_state,
            "current_hash": self.current_hash,
            "evidence_hash": self.evidence_hash,
            "cleared_hash": self.cleared_hash,
            "hash_synced": self.hash_synced,
            "descendant_count": self.descendant_count,
            "anchor_method": self.anchor_method,
            "reasons": self.reasons,
            "open_blockers": self.open_blockers,
            "hygiene_items": self.hygiene_items,
            "own_assumptions": self.own_assumptions,
            "inherited_assumptions": self.inherited_assumptions,
            "flagged_assets": self.flagged_assets,
            "check_status": self.check_status,
            "provenance_status": self.provenance_status,
        }


@dataclass
class EvaluationResult:
    analysis: str
    graph_hash: str
    full_snapshot_hash: str
    topo_order: list[str]
    claims: dict[str, ClaimEvaluation]
    coverage_warnings: list[dict[str, Any]] = field(default_factory=list)
    hygiene_todos: list[dict[str, Any]] = field(default_factory=list)
    unmapped_findings: list[dict[str, Any]] = field(default_factory=list)
    unwaived_hygiene_majors: list[dict[str, Any]] = field(default_factory=list)
    dependency_warnings: list[dict[str, Any]] = field(default_factory=list)
    lineage_warnings: list[dict[str, Any]] = field(default_factory=list)
    check_warnings: list[dict[str, Any]] = field(default_factory=list)
    provenance_contradictions: list[dict[str, Any]] = field(default_factory=list)
    provenance_warnings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        counts: dict[str, int] = defaultdict(int)
        for ev in self.claims.values():
            counts[ev.effective_state] += 1
        return {
            "analysis": self.analysis,
            "graph_hash": self.graph_hash,
            "full_snapshot_hash": self.full_snapshot_hash,
            "state_counts": dict(counts),
            "topo_order": self.topo_order,
            "claims": {cid: self.claims[cid].to_dict() for cid in self.topo_order},
            "coverage_warnings": self.coverage_warnings,
            "hygiene_todos": self.hygiene_todos,
            "unmapped_findings": self.unmapped_findings,
            "unwaived_hygiene_majors": self.unwaived_hygiene_majors,
            "dependency_warnings": self.dependency_warnings,
            "lineage_warnings": self.lineage_warnings,
            "check_warnings": self.check_warnings,
            "provenance_contradictions": self.provenance_contradictions,
            "provenance_warnings": self.provenance_warnings,
        }


_CHECK_BLOCKING_PREFIXES = (
    "check_failed:",
    "check_mutated_artifacts:",
    "check_receipt_missing:",
    "check_receipt_stale:",
    "check_receipt_invalid:",
)
_PROVENANCE_BLOCKING_PREFIXES = (
    "provenance_contradiction:",
    "provenance_unverified:",
)

# Reasons that make a claim itself a known-bad premise for everything downstream.
_OWN_BAD_PREMISE_PREFIXES = (
    "missing:",
    "flagged_data_asset:",
    "open_blocker:",
    "stale_contingent_finding:",
    "unwaived_epistemic_hygiene:",
    "check_failed:",
    "check_mutated_artifacts:",
    "provenance_contradiction:",
)


# ---------------------------------------------------------------------------
# Non-blocking missing-edge floor: Python AST local imports + observed lineage
# ---------------------------------------------------------------------------


def _normalize_repo_rel_posix(raw: str) -> str | None:
    """Normalize a repo-relative POSIX path, returning None if absolute, empty, or escaping."""
    if not raw or "\x00" in raw or "<v>" in raw or "://" in raw:
        return None
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _is_ignored_lineage_path(rel_posix: str) -> bool:
    return any(rel_posix.startswith(prefix) for prefix in _LINEAGE_IGNORED_PREFIXES)


def _is_existing_contained_regular_file(rel_posix: str, repo_root: Path) -> Path | None:
    """Return resolved Path iff `rel_posix` is a contained non-symlink regular file."""
    try:
        target = _resolve_contained_path(rel_posix, repo_root)
    except (UnsafePathError, ClaimLedgerError):
        return None
    try:
        st = os.stat(target, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return target


def _transitive_claim_coverage(
    claim: Claim, ledger: ClaimLedger
) -> tuple[set[str], set[str]]:
    """Return `(covered_code, covered_all)` repo-relative POSIX paths across `claim` and ancestors."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim.id]
    code_paths: set[str] = set()
    all_paths: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        for raw in (*cur.scripts, *cur.checks):
            norm = _normalize_repo_rel_posix(raw)
            if norm:
                code_paths.add(norm)
                all_paths.add(norm)
        for raw in cur.tables:
            norm = _normalize_repo_rel_posix(raw)
            if norm:
                all_paths.add(norm)
        if cur.report:
            norm = _normalize_repo_rel_posix(cur.report)
            if norm:
                all_paths.add(norm)
        for aid in cur.data_assets:
            asset = ledger.data_assets.get(aid)
            if asset and asset.path:
                norm = _normalize_repo_rel_posix(asset.path)
                if norm:
                    all_paths.add(norm)
        stack.extend(cur.depends_on_claims)
    return code_paths, all_paths


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id == "typing"
    ):
        return True
    return False


def _collect_binding_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_binding_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_binding_names(target.value, out)


def _extract_python_imports(
    script_abs: Path,
    *,
    ast_cache: dict[Path, list[tuple[int, str | None, list[str], bool]]],
) -> list[tuple[int, str | None, list[str], bool]]:
    """Parse `script_abs` with `ast` (iteratively) and return `(level, module, names, is_dynamic)` tuples."""
    if script_abs in ast_cache:
        return ast_cache[script_abs]
    try:
        source = _read_regular_utf8(script_abs, "python script")
        tree = ast.parse(source, filename=str(script_abs))
    except (ClaimLedgerError, SyntaxError, ValueError, OSError, RecursionError):
        ast_cache[script_abs] = []
        return []

    imports: list[tuple[int, str | None, list[str], bool]] = []
    importlib_aliases: set[str] = set()
    import_module_aliases: set[str] = set()
    rebound_names: set[str] = set()
    dynamic_calls: list[ast.Call] = []

    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in reversed(node.orelse):
                stack.append(stmt)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((0, alias.name, [], False))
                if alias.name == "importlib":
                    importlib_aliases.add(alias.asname or "importlib")
            continue
        if isinstance(node, ast.ImportFrom):
            names = [a.name for a in node.names if a.name != "*"]
            imports.append((node.level, node.module, names, False))
            if node.level == 0 and node.module == "importlib":
                for alias in node.names:
                    if alias.name == "import_module":
                        import_module_aliases.add(alias.asname or "import_module")
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            rebound_names.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                    *([node.args.vararg] if node.args.vararg else []),
                    *([node.args.kwarg] if node.args.kwarg else []),
                ):
                    rebound_names.add(arg.arg)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                _collect_binding_names(tgt, rebound_names)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            _collect_binding_names(node.target, rebound_names)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_binding_names(node.target, rebound_names)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    _collect_binding_names(item.optional_vars, rebound_names)
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                rebound_names.add(node.name)
        elif isinstance(node, ast.NamedExpr):
            _collect_binding_names(node.target, rebound_names)
        elif isinstance(node, ast.Call):
            dynamic_calls.append(node)
        children = list(ast.iter_child_nodes(node))
        for child in reversed(children):
            stack.append(child)

    valid_importlib = importlib_aliases - rebound_names
    valid_import_module = import_module_aliases - rebound_names
    for call in dynamic_calls:
        is_target = False
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "import_module"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id in valid_importlib
        ):
            is_target = True
        elif isinstance(call.func, ast.Name) and call.func.id in valid_import_module:
            is_target = True
        if not is_target:
            continue
        if len(call.args) > 2:
            continue
        kw_map: dict[str, ast.expr] = {}
        bad_kw = False
        for kw in call.keywords:
            if kw.arg not in ("name", "package") or kw.arg in kw_map:
                bad_kw = True
                break
            kw_map[kw.arg] = kw.value
        if bad_kw:
            continue
        name_node = call.args[0] if len(call.args) >= 1 else kw_map.get("name")
        pkg_node = call.args[1] if len(call.args) >= 2 else kw_map.get("package")
        if name_node is None or not (
            isinstance(name_node, ast.Constant) and isinstance(name_node.value, str)
        ):
            continue
        raw_mod = name_node.value.strip()
        if not raw_mod:
            continue
        if not raw_mod.startswith("."):
            imports.append((0, raw_mod, [], True))
            continue
        dots = len(raw_mod) - len(raw_mod.lstrip("."))
        rem = raw_mod[dots:]
        if isinstance(pkg_node, ast.Name) and pkg_node.id == "__package__":
            imports.append((dots, rem or None, [], True))
        elif isinstance(pkg_node, ast.Constant) and isinstance(pkg_node.value, str) and pkg_node.value.strip():
            pkg_parts = pkg_node.value.strip().split(".")
            climb = dots - 1
            if climb < len(pkg_parts):
                base_parts = pkg_parts[: len(pkg_parts) - climb] if climb > 0 else pkg_parts
                full_mod = ".".join((*base_parts, *(rem.split(".") if rem else ())))
                if full_mod:
                    imports.append((0, full_mod, [], True))

    ast_cache[script_abs] = imports
    return imports


def _is_nonempty_init_file(init_abs: Path, init_cache: dict[Path, bool]) -> bool:
    """Return True if `__init__.py` contains statements beyond an optional module docstring."""
    if init_abs in init_cache:
        return init_cache[init_abs]
    try:
        source = _read_regular_utf8(init_abs, "package init")
        if not source.strip():
            init_cache[init_abs] = False
            return False
        tree = ast.parse(source, filename=str(init_abs))
    except (ClaimLedgerError, SyntaxError, ValueError, OSError, RecursionError):
        init_cache[init_abs] = False
        return False
    body = list(tree.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    res = len(body) > 0
    init_cache[init_abs] = res
    return res


def _resolve_module_files_under_root(
    search_root: Path,
    mod_name: str,
    repo_root: Path,
    init_cache: dict[Path, bool],
) -> list[str]:
    """Resolve dotted `mod_name` under `search_root` to contained repo-relative `.py` paths.

    Returns the resolved module file (or nonempty `__init__.py`) plus any nonempty
    ancestor package `__init__.py` initializers that Python executes when loading it.
    """
    parts = mod_name.split(".")
    if not parts or any(not p or p in (".", "..") or "/" in p or "\\" in p for p in parts):
        return []
    try:
        base_rel = search_root.relative_to(repo_root)
    except ValueError:
        return []

    target_norm: str | None = None
    py_rel = (base_rel / Path(*parts[:-1]) / f"{parts[-1]}.py").as_posix()
    py_norm = _normalize_repo_rel_posix(py_rel)
    if py_norm and _is_existing_contained_regular_file(py_norm, repo_root) is not None:
        target_norm = py_norm
    else:
        init_rel = (base_rel / Path(*parts) / "__init__.py").as_posix()
        init_norm = _normalize_repo_rel_posix(init_rel)
        if init_norm:
            init_abs = _is_existing_contained_regular_file(init_norm, repo_root)
            if init_abs is not None and _is_nonempty_init_file(init_abs, init_cache):
                target_norm = init_norm
    if target_norm is None:
        return []

    resolved_files: list[str] = [target_norm]
    for depth in range(1, len(parts)):
        anc_rel = (base_rel / Path(*parts[:depth]) / "__init__.py").as_posix()
        anc_norm = _normalize_repo_rel_posix(anc_rel)
        if anc_norm and anc_norm not in resolved_files:
            anc_abs = _is_existing_contained_regular_file(anc_norm, repo_root)
            if anc_abs is not None and _is_nonempty_init_file(anc_abs, init_cache):
                resolved_files.append(anc_norm)
    return resolved_files


def _python_search_roots(
    script_abs: Path,
    repo_root: Path,
    extra_dirs: list[Path],
) -> list[Path]:
    """Build deterministic, contained search roots for local Python module lookup."""
    roots: list[Path] = []
    seen: set[Path] = set()

    def _add(d: Path) -> None:
        if d in seen:
            return
        try:
            d.relative_to(repo_root)
        except ValueError:
            return
        if d.is_symlink() or not d.is_dir():
            return
        seen.add(d)
        roots.append(d)

    cur = script_abs.parent
    _add(cur)
    # Climb package directories while `__init__.py` exists, adding the enclosing parent.
    while cur != repo_root:
        init_file = cur / "__init__.py"
        if init_file.is_symlink() or not init_file.is_file():
            break
        parent = cur.parent
        _add(parent)
        cur = parent
    for d in extra_dirs:
        _add(d)
    _add(repo_root)
    src_dir = repo_root / "src"
    if not src_dir.is_symlink() and src_dir.is_dir():
        _add(src_dir)
    return roots


def _scan_python_local_imports(
    ledger: ClaimLedger,
    repo_root: Path,
    order: list[str],
) -> list[dict[str, Any]]:
    """Warn when a claim's declared `.py` scripts/checks import undeclared in-repo `.py` modules."""
    cmap = ledger.claim_map()
    ast_cache: dict[Path, list[tuple[int, str | None, list[str], bool]]] = {}
    init_cache: dict[Path, bool] = {}
    stdlib_names: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", frozenset()))
    warnings: list[dict[str, Any]] = []
    warnings_by_edge: dict[tuple[str, str], dict[str, Any]] = {}

    def _record_import_warning(cid: str, source_rel: str, target_rel: str, mod_name: str) -> None:
        key = (cid, target_rel)
        existing = warnings_by_edge.get(key)
        if existing is not None:
            if source_rel not in existing["sources"]:
                existing["sources"].append(source_rel)
                existing["message"] = (
                    f"{', '.join(existing['sources'])} import local module {target_rel} ({existing['module']}), "
                    f"which is not in {cid} depends_on.scripts"
                )
            return
        entry = {
            "claim_id": cid,
            "kind": "undeclared_local_import",
            "source": source_rel,
            "sources": [source_rel],
            "target": target_rel,
            "module": mod_name,
            "message": (
                f"{source_rel} imports local module {target_rel} ({mod_name}), "
                f"which is not in {cid} depends_on.scripts"
            ),
        }
        warnings_by_edge[key] = entry
        warnings.append(entry)

    for cid in order:
        claim = cmap[cid]
        covered_code, _ = _transitive_claim_coverage(claim, ledger)
        script_parent_dirs: list[Path] = []
        for s in claim.scripts:
            sn = _normalize_repo_rel_posix(s)
            if sn:
                sp = _is_existing_contained_regular_file(sn, repo_root)
                if sp is not None and sp.parent not in script_parent_dirs:
                    script_parent_dirs.append(sp.parent)

        code_entries: list[tuple[str, bool]] = [
            *((s, False) for s in sorted(set(claim.scripts))),
            *((chk, True) for chk in sorted(set(claim.checks))),
        ]
        for raw_rel, is_check in code_entries:
            norm_rel = _normalize_repo_rel_posix(raw_rel)
            if not norm_rel or not norm_rel.endswith(".py"):
                continue
            script_abs = _is_existing_contained_regular_file(norm_rel, repo_root)
            if script_abs is None:
                continue
            imports = _extract_python_imports(script_abs, ast_cache=ast_cache)
            if not imports:
                continue
            search_roots = _python_search_roots(
                script_abs,
                repo_root,
                script_parent_dirs if is_check else [],
            )

            for level, module, names, _is_dyn in imports:
                candidates: list[tuple[str, list[Path]]] = []
                if level > 0:
                    base = script_abs.parent
                    ok = True
                    for _ in range(level - 1):
                        if base == repo_root or base.parent == base:
                            ok = False
                            break
                        base = base.parent
                    if not ok:
                        continue
                    try:
                        base.relative_to(repo_root)
                    except ValueError:
                        continue
                    # Relative imports execute enclosing package `__init__.py` initializers
                    # from the script's package up through its enclosing package chain.
                    pkg_cur = script_abs.parent
                    while pkg_cur != repo_root:
                        try:
                            pkg_rel = (pkg_cur.relative_to(repo_root) / "__init__.py").as_posix()
                        except ValueError:
                            break
                        pkg_norm = _normalize_repo_rel_posix(pkg_rel)
                        pkg_init = (
                            _is_existing_contained_regular_file(pkg_norm, repo_root)
                            if pkg_norm
                            else None
                        )
                        if pkg_init is None:
                            break
                        if (
                            pkg_norm
                            and pkg_norm != norm_rel
                            and pkg_norm not in covered_code
                            and not _is_ignored_lineage_path(pkg_norm)
                            and _is_nonempty_init_file(pkg_init, init_cache)
                        ):
                            _record_import_warning(
                                cid, norm_rel, pkg_norm, f"{'.' * level}{module or ''}"
                            )
                        pkg_cur = pkg_cur.parent
                    if module:
                        for name in names:
                            candidates.append((f"{module}.{name}", [base]))
                        candidates.append((module, [base]))
                    else:
                        for name in names:
                            candidates.append((name, [base]))
                else:
                    if not module:
                        continue
                    top = module.split(".", 1)[0]
                    if top in stdlib_names:
                        continue
                    # For `from pkg import a, b`, resolve submodules `pkg.a`, `pkg.b` first;
                    # only also check `pkg` (`pkg/__init__.py`) if at least one name did not
                    # resolve as a submodule (or for bare `import pkg` / `from pkg import *`).
                    has_unresolved_name = not names
                    if names:
                        for name in names:
                            sub_mod = f"{module}.{name}"
                            matched_sub = False
                            for sroot in search_roots:
                                found_list = _resolve_module_files_under_root(
                                    sroot, sub_mod, repo_root, init_cache
                                )
                                if found_list:
                                    matched_sub = True
                                    for found in found_list:
                                        if found != norm_rel and found not in covered_code and not _is_ignored_lineage_path(found):
                                            _record_import_warning(cid, norm_rel, found, sub_mod)
                                    break
                            if not matched_sub:
                                has_unresolved_name = True
                    if has_unresolved_name:
                        candidates.append((module, search_roots))

                for mod_name, sroots in candidates:
                    resolved_list: list[str] = []
                    for sroot in sroots:
                        resolved_list = _resolve_module_files_under_root(
                            sroot, mod_name, repo_root, init_cache
                        )
                        if resolved_list:
                            break
                    for resolved in resolved_list:
                        if resolved == norm_rel or resolved in covered_code:
                            continue
                        if _is_ignored_lineage_path(resolved):
                            continue
                        _record_import_warning(cid, norm_rel, resolved, mod_name)
    return warnings


def _frame_lineage_path(
    raw: Any,
    rel: Any,
    manifest_root: str | None,
    repo_root: Path,
) -> str | None:
    """Convert a lineage manifest path into a normalized repo-relative POSIX path, or None."""
    if isinstance(rel, str) and rel:
        norm = _normalize_repo_rel_posix(rel)
        if norm:
            return norm
    if not isinstance(raw, str) or not raw or "<v>" in raw or "://" in raw or "\x00" in raw:
        return None
    if not os.path.isabs(raw):
        return _normalize_repo_rel_posix(raw)
    lexical = os.path.normpath(raw)
    bases: list[str] = []
    for candidate in (manifest_root, str(repo_root)):
        if not isinstance(candidate, str) or not candidate or "\x00" in candidate:
            continue
        bases.append(os.path.normpath(candidate))
        try:
            bases.append(os.path.realpath(candidate))
        except (OSError, ValueError):
            pass
    for base in bases:
        prefix = base.rstrip(os.sep) + os.sep
        if lexical.startswith(prefix):
            rel_str = lexical[len(prefix):]
            norm = _normalize_repo_rel_posix(rel_str)
            if norm:
                return norm
    return None


def _scan_observed_lineage(
    ledger: ClaimLedger,
    repo_root: Path,
    order: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Cross-check `.living/log/data-lineage/*.json` against `depends_on` and surface provenance gaps."""
    lineage_parts = (".living", "log", "data-lineage")
    cur_dir = repo_root
    for part in lineage_parts:
        cur_dir = cur_dir / part
        if cur_dir.is_symlink():
            return [], [{
                "manifest": ".living/log/data-lineage",
                "kind": "unsafe_lineage_dir",
                "message": f"{cur_dir.relative_to(repo_root).as_posix()} is a symlink; observed lineage could not be verified",
            }]
        if not cur_dir.exists():
            return [], []
        if not cur_dir.is_dir():
            return [], [{
                "manifest": ".living/log/data-lineage",
                "kind": "unsafe_lineage_dir",
                "message": f"{cur_dir.relative_to(repo_root).as_posix()} is not a directory; observed lineage could not be verified",
            }]
    lineage_dir = cur_dir

    cmap = ledger.claim_map()
    coverage_by_claim: dict[str, tuple[set[str], set[str]]] = {
        cid: _transitive_claim_coverage(cmap[cid], ledger) for cid in order
    }
    claims_by_table: dict[str, list[str]] = defaultdict(list)
    claims_by_code: dict[str, list[str]] = defaultdict(list)
    for cid in order:
        c = cmap[cid]
        for t in c.tables:
            tn = _normalize_repo_rel_posix(t)
            if tn and cid not in claims_by_table[tn]:
                claims_by_table[tn].append(cid)
        for s in (*c.scripts, *c.checks):
            sn = _normalize_repo_rel_posix(s)
            if sn and cid not in claims_by_code[sn]:
                claims_by_code[sn].append(cid)

    dep_warnings: list[dict[str, Any]] = []
    lineage_warnings: list[dict[str, Any]] = []
    seen_dep: set[tuple[str, str, str, str]] = set()
    pending_observed_inputs: dict[tuple[str, str, str], str] = {}

    try:
        entries = sorted(lineage_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return [], [{
            "manifest": ".living/log/data-lineage",
            "kind": "unreadable_lineage_dir",
            "message": f"could not list .living/log/data-lineage: {exc}",
        }]

    def _obs_call_key(rec: dict[str, Any]) -> tuple[str, str] | None:
        oid = rec.get("observation_id")
        if not isinstance(oid, str) or not oid:
            return None
        sess = rec.get("observation_session") or rec.get("host_session_id")
        return (sess if isinstance(sess, str) else "", oid)

    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".json"):
            continue
        manifest_rel = f".living/log/data-lineage/{entry.name}"
        if entry.is_symlink():
            lineage_warnings.append({
                "manifest": manifest_rel,
                "kind": "unsafe_manifest",
                "message": f"{manifest_rel} is a symlink and was skipped",
            })
            continue
        try:
            raw_text = _read_regular_utf8(entry, "lineage manifest")
            doc = json.loads(raw_text)
        except (ClaimLedgerError, ValueError, OSError, RecursionError) as exc:
            lineage_warnings.append({
                "manifest": manifest_rel,
                "kind": "unreadable_manifest",
                "message": f"{manifest_rel} could not be parsed: {exc}",
            })
            continue
        if not isinstance(doc, dict):
            lineage_warnings.append({
                "manifest": manifest_rel,
                "kind": "invalid_manifest",
                "message": f"{manifest_rel} root is not a JSON object",
            })
            continue

        malformed_fields: list[str] = []
        raw_root = doc.get("repo_root")
        if raw_root is None:
            manifest_root: str | None = None
        elif isinstance(raw_root, str) and "\x00" not in raw_root:
            manifest_root = raw_root
        else:
            manifest_root = None
            malformed_fields.append("repo_root")
        session_id = doc.get("session_id") if isinstance(doc.get("session_id"), str) else entry.stem

        raw_obs = doc.get("observations")
        obs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        obs_by_id: dict[str, dict[str, Any]] = {}
        if raw_obs is None:
            pass
        elif isinstance(raw_obs, list):
            for idx, obs in enumerate(raw_obs):
                if not isinstance(obs, dict):
                    malformed_fields.append(f"observations[{idx}]")
                    continue
                oid = obs.get("observation_id")
                if isinstance(oid, str) and oid:
                    ok = _obs_call_key(obs)
                    if ok is not None:
                        obs_by_key[ok] = obs
                    obs_by_id[oid] = obs
                changes = obs.get("changes")
                if changes is not None and not isinstance(changes, dict):
                    malformed_fields.append(f"observations[{idx}].changes")
                elif isinstance(changes, dict):
                    for ch_kind in ("created", "modified"):
                        ch_val = changes.get(ch_kind)
                        if ch_val is not None and not isinstance(ch_val, list):
                            malformed_fields.append(f"observations[{idx}].changes.{ch_kind}")
        else:
            malformed_fields.append("observations")

        raw_actions = doc.get("actions")
        actions_list: list[dict[str, Any]] = []
        if raw_actions is None:
            pass
        elif isinstance(raw_actions, list):
            for idx, act in enumerate(raw_actions):
                if isinstance(act, dict):
                    actions_list.append(act)
                else:
                    malformed_fields.append(f"actions[{idx}]")
        else:
            malformed_fields.append("actions")

        # Count how many actions share each observation call so call-wide filesystem
        # changes are never misattributed across every script in a multi-script shell call.
        actions_per_obs: Counter[tuple[str, str]] = Counter()
        observed_output_claimants: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
            lambda: defaultdict(set)
        )
        for act in actions_list:
            okey = _obs_call_key(act)
            if okey is not None:
                actions_per_obs[okey] += 1
            s_rel = _frame_lineage_path(act.get("script"), None, manifest_root, repo_root)
            raw_outs = act.get("outputs")
            if okey is not None and s_rel and isinstance(raw_outs, list):
                for rec in raw_outs:
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("observed_change") in ("created", "modified"):
                        o_rel = _frame_lineage_path(
                            rec.get("path"), rec.get("rel_path"), manifest_root, repo_root
                        )
                        if o_rel:
                            observed_output_claimants[okey][o_rel].add(s_rel)

        unavailable_obs = 0
        for idx, action in enumerate(actions_list):
            if action.get("observation_status") == "unavailable":
                unavailable_obs += 1
            raw_inputs = action.get("inputs")
            if raw_inputs is not None and not isinstance(raw_inputs, list):
                malformed_fields.append(f"actions[{idx}].inputs")
                raw_inputs = []
            raw_outputs = action.get("outputs")
            if raw_outputs is not None and not isinstance(raw_outputs, list):
                malformed_fields.append(f"actions[{idx}].outputs")
                raw_outputs = []

            script_rel = _frame_lineage_path(
                action.get("script"), None, manifest_root, repo_root
            )
            if (
                not script_rel
                or _is_ignored_lineage_path(script_rel)
                or _is_existing_contained_regular_file(script_rel, repo_root) is None
            ):
                continue

            exit_code = action.get("bash_exit")
            failed = (
                action.get("tool_outcome") == "failure"
                or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
            )

            if not failed:
                okey = _obs_call_key(action)
                obs_obj = None
                if okey is not None:
                    obs_obj = obs_by_key.get(okey) or obs_by_id.get(okey[1])
                single_action_obs = okey is not None and actions_per_obs[okey] == 1
                obs_status = obs_obj.get("status") if isinstance(obs_obj, dict) else None
                act_obs_status = action.get("observation_status")
                isolated_obs = (
                    obs_status not in ("overlap", "background", "unavailable")
                    and act_obs_status not in ("overlap", "background", "unavailable")
                )

                observed_outputs: set[str] = set()
                inferred_outputs: set[str] = set()
                for rec in raw_outputs or []:
                    if not isinstance(rec, dict):
                        continue
                    out_rel = _frame_lineage_path(
                        rec.get("path"), rec.get("rel_path"), manifest_root, repo_root
                    )
                    if not out_rel or _is_ignored_lineage_path(out_rel):
                        continue
                    obs_ch = rec.get("observed_change")
                    if obs_ch in ("created", "modified"):
                        # Only an isolated single-script call proves this script wrote the file;
                        # multi-script calls, overlaps, and background runs stay inferred.
                        if isolated_obs and (okey is None or single_action_obs):
                            observed_outputs.add(out_rel)
                        else:
                            inferred_outputs.add(out_rel)
                    elif obs_ch is None:
                        # Unobserved v1/fallback or unavailable observation: report honestly as inferred.
                        if (
                            action.get("observation_id") is None
                            or act_obs_status == "unavailable"
                            or obs_status == "unavailable"
                        ):
                            inferred_outputs.add(out_rel)

                inferred_outputs -= observed_outputs
                for out_rel in sorted(observed_outputs):
                    for cid in claims_by_table.get(out_rel, ()):
                        covered_code, _ = coverage_by_claim[cid]
                        if script_rel not in covered_code:
                            key = (cid, "lineage_undeclared_producer", out_rel, script_rel)
                            if key not in seen_dep:
                                seen_dep.add(key)
                                dep_warnings.append({
                                    "claim_id": cid,
                                    "kind": "lineage_undeclared_producer",
                                    "evidence": "observed",
                                    "source": out_rel,
                                    "target": script_rel,
                                    "manifest": manifest_rel,
                                    "message": (
                                        f"observed lineage ({manifest_rel}) shows {script_rel} wrote "
                                        f"{out_rel}, but {script_rel} is not in {cid} depends_on.scripts"
                                    ),
                                })
                for out_rel in sorted(inferred_outputs):
                    for cid in claims_by_table.get(out_rel, ()):
                        covered_code, _ = coverage_by_claim[cid]
                        if script_rel not in covered_code:
                            key = (cid, "lineage_inferred_producer", out_rel, script_rel)
                            if key not in seen_dep:
                                seen_dep.add(key)
                                dep_warnings.append({
                                    "claim_id": cid,
                                    "kind": "lineage_inferred_producer",
                                    "evidence": "inferred",
                                    "source": out_rel,
                                    "target": script_rel,
                                    "manifest": manifest_rel,
                                    "message": (
                                        f"inferred lineage ({manifest_rel}) links {script_rel} to "
                                        f"output {out_rel} (unverified by filesystem observation), "
                                        f"and {script_rel} is not in {cid} depends_on.scripts"
                                    ),
                                })

            target_claims = claims_by_code.get(script_rel, ())
            if target_claims:
                for rec in raw_inputs or []:
                    if not isinstance(rec, dict):
                        continue
                    in_rel = _frame_lineage_path(
                        rec.get("path"), rec.get("rel_path"), manifest_root, repo_root
                    )
                    if (
                        not in_rel
                        or in_rel == script_rel
                        or _is_ignored_lineage_path(in_rel)
                        or _is_existing_contained_regular_file(in_rel, repo_root) is None
                    ):
                        continue
                    for cid in target_claims:
                        _, covered_all = coverage_by_claim[cid]
                        if in_rel not in covered_all:
                            pending_observed_inputs.setdefault((cid, script_rel, in_rel), manifest_rel)

        raw_data_cmds = doc.get("data_commands")
        if raw_data_cmds is not None:
            if isinstance(raw_data_cmds, list):
                for idx, dcmd in enumerate(raw_data_cmds):
                    if not isinstance(dcmd, dict):
                        malformed_fields.append(f"data_commands[{idx}]")
                        continue
                    if dcmd.get("observation_status") == "unavailable":
                        unavailable_obs += 1
            else:
                malformed_fields.append("data_commands")

        raw_skipped = doc.get("skipped")
        if raw_skipped is not None and not isinstance(raw_skipped, list):
            malformed_fields.append("skipped")
            skipped_list: list[Any] = []
        else:
            skipped_list = raw_skipped or []

        raw_summary = doc.get("summary")
        if raw_summary is not None and not isinstance(raw_summary, dict):
            malformed_fields.append("summary")
            summary: dict[str, Any] = {}
        else:
            summary = raw_summary or {}
            if summary.get("observations_missing") is not None and not isinstance(
                summary.get("observations_missing"), list
            ):
                malformed_fields.append("summary.observations_missing")
            if summary.get("unresolved_calls") is not None and not isinstance(
                summary.get("unresolved_calls"), list
            ):
                malformed_fields.append("summary.unresolved_calls")
            if summary.get("skipped_count") is not None and (
                not isinstance(summary.get("skipped_count"), int)
                or isinstance(summary.get("skipped_count"), bool)
            ):
                malformed_fields.append("summary.skipped_count")

        if malformed_fields:
            lineage_warnings.append({
                "manifest": manifest_rel,
                "session_id": session_id,
                "kind": "invalid_manifest",
                "malformed_fields": sorted(set(malformed_fields)),
                "message": (
                    f"{manifest_rel} has malformed field(s): "
                    + ", ".join(sorted(set(malformed_fields)))
                ),
            })

        skipped_count = len(skipped_list)
        if not skipped_count and isinstance(summary.get("skipped_count"), int) and not isinstance(summary.get("skipped_count"), bool):
            skipped_count = summary["skipped_count"]
        skip_reasons = sorted({
            str(s.get("skip_reason") or "unknown")
            for s in skipped_list
            if isinstance(s, dict)
        })
        obs_missing = (
            len(summary["observations_missing"])
            if isinstance(summary.get("observations_missing"), list)
            else 0
        )
        unresolved_calls = (
            len(summary["unresolved_calls"])
            if isinstance(summary.get("unresolved_calls"), list)
            else 0
        )
        if skipped_count or unavailable_obs or obs_missing or unresolved_calls:
            parts: list[str] = []
            if skipped_count:
                reason_tag = f" ({', '.join(skip_reasons)})" if skip_reasons else ""
                parts.append(f"{skipped_count} skipped command(s){reason_tag}")
            if unavailable_obs:
                parts.append(f"{unavailable_obs} unavailable observation(s)")
            if obs_missing:
                parts.append(f"{obs_missing} missing observation(s)")
            if unresolved_calls:
                parts.append(f"{unresolved_calls} unresolved call(s)")
            lineage_warnings.append({
                "manifest": manifest_rel,
                "session_id": session_id,
                "kind": "lineage_gap",
                "skipped_count": skipped_count,
                "skip_reasons": skip_reasons,
                "unavailable_observations": unavailable_obs,
                "observations_missing": obs_missing,
                "unresolved_calls": unresolved_calls,
                "message": f"{manifest_rel}: " + "; ".join(parts),
            })

    # Collapse >=3 unique undeclared sibling inputs under one non-root directory per
    # (claim_id, script_rel) into one bounded summary warning (mirroring claim_declared_dag).
    grouped_obs: dict[tuple[str, str, str], list[tuple[str, str]]] = defaultdict(list)
    for (cid, script_rel, in_rel), first_manifest in sorted(pending_observed_inputs.items()):
        parent_dir = posixpath.dirname(in_rel)
        grouped_obs[(cid, script_rel, parent_dir)].append((in_rel, first_manifest))

    group_min = claim_declared_dag.MULTI_FILE_INPUT_GROUP_MIN
    sample_lim = claim_declared_dag.MULTI_FILE_INPUT_SAMPLE_LIMIT
    for (cid, script_rel, parent_dir), items in sorted(grouped_obs.items()):
        if parent_dir and len(items) >= group_min:
            manifests_in_group = sorted({m for _, m in items})
            first_manifest = manifests_in_group[0]
            sample_paths = [p for p, _ in items[:sample_lim]]
            sample_sources = [{"path": p, "manifest": m} for p, m in items[:sample_lim]]
            sample_names = [posixpath.basename(p) for p in sample_paths]
            ellipsis = ", ..." if len(items) > sample_lim else ""
            manifest_desc = (
                first_manifest
                if len(manifests_in_group) == 1
                else f"{len(manifests_in_group)} manifests, e.g., {first_manifest}"
            )
            dep_warnings.append({
                "claim_id": cid,
                "kind": "lineage_undeclared_input",
                "evidence": "inferred",
                "source": script_rel,
                "target": f"{parent_dir}/",
                "manifest": first_manifest,
                "manifests": manifests_in_group,
                "grouped": True,
                "directory": parent_dir,
                "count": len(items),
                "sample_paths": sample_paths,
                "sample_sources": sample_sources,
                "message": (
                    f"inferred lineage ({manifest_desc}) lists {len(items)} possible input files "
                    f"under {parent_dir}/ (e.g., {', '.join(sample_names)}{ellipsis}) for "
                    f"{script_rel}, which are not declared in {cid} depends_on"
                ),
            })
        else:
            for in_rel, first_manifest in items:
                dep_warnings.append({
                    "claim_id": cid,
                    "kind": "lineage_undeclared_input",
                    "evidence": "inferred",
                    "source": script_rel,
                    "target": in_rel,
                    "manifest": first_manifest,
                    "message": (
                        f"inferred lineage ({first_manifest}) lists {in_rel} as a possible "
                        f"input to {script_rel}, which is not declared in {cid} depends_on"
                    ),
                })

    return dep_warnings, lineage_warnings


def _run_provenance_verification(
    ledger: ClaimLedger,
    repo_root: Path,
    order: list[str],
    *,
    provenance_mode_override: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Run read-only mechanical provenance verification once across `order`."""
    if provenance_mode_override is not None:
        default_mode = provenance_mode_override
        claim_modes: dict[str, str] = {cid: provenance_mode_override for cid in order}
    else:
        default_mode = ledger.provenance_mode()
        claim_modes = {c.id: c.provenance_mode for c in ledger.claims if c.provenance_mode}
    value_files_by_claim = {c.id: list(c.value_files) for c in ledger.claims if c.value_files}
    kwargs: dict[str, Any] = {
        "order": order,
        "default_mode": default_mode,
        "claim_modes": claim_modes,
        "value_files_by_claim": value_files_by_claim,
        "state_dir": state_dir,
    }
    if provenance_mode_override is not None:
        kwargs["override_mode"] = provenance_mode_override
    return claim_provenance_verifier.verify_ledger_provenance(ledger, repo_root, **kwargs)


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
    _sha256_file_fn: Callable[[Path, dict[Path, str] | None], str] | None = None,
    _run_provenance_fn: Callable[..., dict[str, Any]] | None = None,
    _compute_claim_hash_fn: Callable[..., tuple[str, str, list[str], str | None]] | None = None,
) -> EvaluationResult:
    """Deterministically evaluate claim states, hashes, DAG propagation, and report coverage."""
    sha256_fn = _sha256_file_fn or _sha256_file
    run_prov_fn = _run_provenance_fn or _run_provenance_verification
    root = Path(os.path.abspath(repo_root))
    file_cache = _file_cache if _file_cache is not None else {}
    report_cache = _report_cache if _report_cache is not None else {}
    order = topological_order(ledger)

    # Fail-closed containment check on every declared data_asset path. On-disk hazards
    # (symlinks, special files) only block the claims that use the asset; see compute_claim_hash.
    for asset in ledger.data_assets.values():
        if asset.path:
            try:
                _resolve_contained_path(asset.path, root)
            except UnsafePathError:
                pass

    desc = descendant_counts(ledger)
    cmap = ledger.claim_map()

    prov_result: dict[str, Any] | None = _provenance_result
    if prov_result is None and _include_provenance and (
        _include_advisories or ledger.has_enforcing_provenance()
    ):
        prov_result = run_prov_fn(ledger, root, order)
    prov_claims: dict[str, dict[str, Any]] = (
        dict(prov_result.get("claims") or {}) if isinstance(prov_result, dict) else {}
    )

    has_flagged_asset_with_path = any(
        a.status == "flagged" and bool(a.path) for a in ledger.data_assets.values()
    )
    declared_graph: claim_declared_dag.DeclaredStepGraph | None = None
    workflow_cfg: claim_declared_dag.WorkflowConfig | None = None
    if _include_advisories or has_flagged_asset_with_path:
        declared_graph = claim_declared_dag.load_declared_step_graph(root)
    if _include_advisories:
        workflow_cfg = claim_declared_dag.load_workflow_config(root)
    declared_flagged_warnings: list[dict[str, Any]] = []
    declared_flagged_impacts: dict[str, list[dict[str, Any]]] = (
        claim_declared_dag.flagged_asset_declared_impacts(
            ledger,
            root,
            graph=declared_graph,
            warnings_out=declared_flagged_warnings,
        )
        if has_flagged_asset_with_path
        else {}
    )

    eff_states: dict[str, str] = {}
    cur_hashes: dict[str, str] = {}
    ev_hashes: dict[str, str] = {}
    np_hashes: dict[str, str] = {}
    resolved_lines: dict[str, int] = {}
    check_hashes_by_claim: dict[str, dict[str, str | None]] = {}
    all_assumptions_by_claim: dict[str, list[dict[str, Any]]] = {}
    # Known-bad premises (retracted claims, missing/unreadable evidence, flagged assets,
    # open epistemic findings, failed/mutating checks, provenance contradictions) anywhere
    # upstream, carried down the whole DAG.
    bad_roots: dict[str, list[str]] = {}
    evals: dict[str, ClaimEvaluation] = {}
    check_warnings: list[dict[str, Any]] = []
    provenance_contradictions: list[dict[str, Any]] = []
    provenance_warnings: list[dict[str, Any]] = []

    for cid in order:
        c = cmap[cid]
        if _compute_claim_hash_fn is not None:
            chash, ehash, missing, anchor = _compute_claim_hash_fn(
                c,
                ledger,
                root,
                upstream_states=eff_states,
                upstream_hashes=cur_hashes,
                upstream_evidence_hashes=ev_hashes,
                upstream_non_prose_hashes=np_hashes,
                file_cache=file_cache,
                report_cache=report_cache,
                resolved_line_out=resolved_lines,
                check_hashes_out=check_hashes_by_claim,
                value_file_hashes_out=_value_file_hashes_out,
                non_prose_hashes_out=np_hashes,
            )
        else:
            chash, ehash, missing, anchor = compute_claim_hash(
                c,
                ledger,
                root,
                upstream_states=eff_states,
                upstream_hashes=cur_hashes,
                upstream_evidence_hashes=ev_hashes,
                upstream_non_prose_hashes=np_hashes,
                file_cache=file_cache,
                report_cache=report_cache,
                resolved_line_out=resolved_lines,
                check_hashes_out=check_hashes_by_claim,
                value_file_hashes_out=_value_file_hashes_out,
                non_prose_hashes_out=np_hashes,
                _sha256_file_fn=sha256_fn,
            )
        cur_hashes[cid] = chash
        ev_hashes[cid] = ehash
        hash_synced = bool(c.cleared_hash and c.cleared_hash == chash)

        amap = {a.id: a for a in c.assumptions}
        open_blockers: list[str] = []
        stale_contingent_findings: list[str] = []
        unwaived_hygiene_findings: dict[str, str] = {}
        for f in c.findings:
            if f.is_blocking:
                open_blockers.append(f.id)
            elif f.is_unwaived_epistemic_hygiene:
                open_blockers.append(f.id)
                unwaived_hygiene_findings[f.id] = f.category or "epistemic"
            elif f.kind == "epistemic" and f.status == "accepted_contingent":
                linked = amap.get(f.accepted_assumption or "")
                if linked is None or not linked.is_accepted or f.refutes_assumption == linked.id:
                    open_blockers.append(f.id)
                    stale_contingent_findings.append(f.id)

        hygiene_items = [
            f.id for f in c.findings
            if f.kind == "hygiene" and f.status == "open" and f.id not in unwaived_hygiene_findings
        ]
        flagged_assets = [aid for aid in c.data_assets if ledger.data_assets[aid].status == "flagged"]
        declared_flagged = declared_flagged_impacts.get(cid, [])
        for imp in declared_flagged:
            if imp["asset_id"] not in flagged_assets:
                flagged_assets.append(imp["asset_id"])
        unaccepted = [a for a in c.assumptions if not a.is_accepted]
        accepted = [a for a in c.assumptions if a.is_accepted]

        inherited: list[dict[str, Any]] = []
        seen_inh: set[tuple[str, str]] = set()
        for up in c.depends_on_claims:
            for item in all_assumptions_by_claim.get(up, []):
                key = (item["origin_claim"], item["id"])
                if key not in seen_inh:
                    seen_inh.add(key)
                    inherited.append(item)

        own_dicts = [{"origin_claim": cid, **a.to_dict()} for a in accepted]
        all_assumptions_by_claim[cid] = own_dicts + inherited

        reasons: list[str] = []
        for m in missing:
            reasons.append(f"missing:{m}")
        declared_flagged_by_aid = {imp["asset_id"]: imp for imp in declared_flagged}
        for aid in flagged_assets:
            if aid in c.data_assets:
                reasons.append(f"flagged_data_asset:{aid} ({ledger.data_assets[aid].caveat})")
            else:
                imp = declared_flagged_by_aid.get(aid)
                target_label = (
                    (imp.get("matched_table") or imp.get("matched_target"))
                    if imp
                    else None
                )
                if imp and imp.get("truncated"):
                    via_note = (
                        f" [declared workflow walk truncated; impact on {target_label} could not be bounded]"
                        if target_label
                        else " [declared workflow walk truncated; impact could not be bounded]"
                    )
                elif target_label:
                    via_note = f" [via declared workflow -> {target_label}]"
                else:
                    via_note = " [via declared workflow]"
                reasons.append(
                    f"flagged_data_asset:{aid} ({ledger.data_assets[aid].caveat}){via_note}"
                )
        for fid in open_blockers:
            if fid in stale_contingent_findings:
                reasons.append(f"stale_contingent_finding:{fid} (requires valid human-accepted assumption)")
            elif fid in unwaived_hygiene_findings:
                reasons.append(
                    f"unwaived_epistemic_hygiene:{fid} "
                    f"(Major {unwaived_hygiene_findings[fid]} finding requires epistemic resolution "
                    "or human --waive-hygiene-by sign-off)"
                )
            else:
                reasons.append(f"open_blocker:{fid}")
        for a in unaccepted:
            if a.accepted_by and not is_human_signer(a.accepted_by):
                reasons.append(
                    f"unaccepted_assumption:{a.id} (signer {a.accepted_by!r} is not accepted as a "
                    "human reviewer; requires human --by sign-off)"
                )
            elif a.accepted_by and a.accepted_digest != a.content_digest():
                reasons.append(f"stale_assumption_signoff:{a.id} (wording changed; requires human re-sign-off)")
            else:
                reasons.append(f"unaccepted_assumption:{a.id} (requires human --by sign-off)")

        chk_eval = claim_check_runner.evaluate_check_receipt(
            c,
            ledger.check_receipts.get(cid),
            current_evidence_hash=ehash,
            check_hashes=check_hashes_by_claim.get(cid, {}),
            mode=ledger.check_receipt_mode(c),
        )
        check_status = str(chk_eval.get("status") or "not_applicable")
        for r in chk_eval.get("blocking_reasons") or []:
            reasons.append(r)
        if _include_advisories:
            for w in chk_eval.get("advisory_warnings") or []:
                check_warnings.append(dict(w))

        prov_claim = prov_claims.get(cid)
        provenance_status = (
            str(prov_claim.get("status") or "not_applicable")
            if isinstance(prov_claim, dict)
            else "not_applicable"
        )
        if isinstance(prov_claim, dict):
            for r in prov_claim.get("blocking_reasons") or []:
                reasons.append(r)
            if _include_advisories:
                for item in prov_claim.get("contradictions") or []:
                    entry = dict(item) if isinstance(item, dict) else {"detail": str(item)}
                    code = entry.get("code", "contradiction")
                    target = entry.get("target")
                    detail = entry.get("detail") or entry.get("message") or code
                    msg = f"{code}: {target} ({detail})" if target else f"{code}: {detail}"
                    provenance_contradictions.append({
                        "claim_id": cid,
                        "mode": prov_claim.get("mode", ledger.provenance_mode(c)),
                        "message": msg,
                        **entry,
                    })
                for w in prov_claim.get("advisory_warnings") or []:
                    if isinstance(w, dict):
                        provenance_warnings.append(dict(w))
                    else:
                        provenance_warnings.append({
                            "claim_id": cid,
                            "mode": prov_claim.get("mode", ledger.provenance_mode(c)),
                            "message": str(w),
                        })

        for up in c.depends_on_claims:
            up_st = eff_states[up]
            if up_st in ("open", "retracted", "conjecture"):
                reasons.append(f"upstream_{up_st}:{up}")
            if up_st != "retracted" and bad_roots.get(up):
                shown = "; ".join(bad_roots[up][:3]) + ("; ..." if len(bad_roots[up]) > 3 else "")
                reasons.append(f"upstream_compromised:{up} ({shown})")

        own_roots = [f"{cid} retracted"] if c.declared_state == "retracted" else [
            f"{cid} {r}" for r in reasons if r.startswith(_OWN_BAD_PREMISE_PREFIXES)
        ]
        roots = list(own_roots)
        for up in c.depends_on_claims:
            for r in bad_roots.get(up, []):
                if r not in roots:
                    roots.append(r)
        bad_roots[cid] = roots

        if c.declared_state == "retracted":
            eff = "retracted"
        elif c.declared_state == "conjecture":
            eff = "conjecture"
            if not hash_synced and c.cleared_hash:
                reasons.append("hash_changed_since_review")
        else:
            if not c.cleared_hash:
                reasons.append("unreviewed")
            elif not hash_synced:
                reasons.append("hash_changed_since_review")
            if reasons:
                eff = "open"
            elif own_dicts or inherited:
                eff = "contingent"
            else:
                eff = "standing"

        eff_states[cid] = eff
        evals[cid] = ClaimEvaluation(
            claim_id=cid,
            title=c.title,
            declared_state=c.declared_state,
            effective_state=eff,
            current_hash=chash,
            evidence_hash=ehash,
            cleared_hash=c.cleared_hash,
            hash_synced=hash_synced,
            descendant_count=desc[cid],
            anchor_method=anchor,
            reasons=reasons,
            open_blockers=open_blockers,
            hygiene_items=hygiene_items,
            own_assumptions=own_dicts,
            inherited_assumptions=inherited,
            flagged_assets=flagged_assets,
            check_status=check_status,
            provenance_status=provenance_status,
            non_prose_hash=np_hashes.get(cid, ""),
        )

    # Report coverage check ($0) + full-report byte hashes for full-pass invalidation.
    coverage_warnings: list[dict[str, Any]] = []
    report_hashes: dict[str, str | None] = {}
    by_report: dict[str, list[Claim]] = defaultdict(list)
    for c in ledger.claims:
        if c.report:
            by_report[c.report].append(c)
    for rep_rel, rclaims in sorted(by_report.items()):
        try:
            rp = _resolve_contained_path(rep_rel, root)
        except UnsafePathError:
            report_hashes[rep_rel] = None
            continue
        if not rp.is_file():
            report_hashes[rep_rel] = None
            continue
        try:
            report_hashes[rep_rel] = sha256_fn(rp, file_cache)
            conclusions = scan_report_conclusions(rp, report_cache=report_cache)
        except ClaimLedgerError:
            # Reported as missing:unreadable: on the claims anchored in this report.
            report_hashes.setdefault(rep_rel, None)
            continue
        if not conclusions:
            continue
        # Match coverage strictly by resolved section line locations (not bare numbers).
        covered_lines: set[int] = {
            resolved_lines[c.id] for c in rclaims if c.id in resolved_lines
        }
        missing_labels = [
            label for label, loc_lines in conclusions if not (loc_lines & covered_lines)
        ]
        if missing_labels:
            missing_sorted = sorted(
                set(missing_labels),
                key=lambda x: (int(x) if x.isdigit() else 9999, x),
            )
            coverage_warnings.append({"report": rep_rel, "untracked_conclusions": missing_sorted})

    graph_hash = _sha256_text(_canonical_json({cid: cur_hashes[cid] for cid in order}))
    full_snapshot_hash = _sha256_text(
        _canonical_json({
            "evidence_hashes": {cid: ev_hashes[cid] for cid in order},
            "report_hashes": report_hashes,
        })
    )
    dep_warnings: list[dict[str, Any]] = []
    lineage_warnings: list[dict[str, Any]] = []
    if _include_advisories:
        lineage_warnings.extend(declared_flagged_warnings)
        dep_warnings.extend(_scan_python_local_imports(ledger, root, order))
        lin_dep, lin_gaps = _scan_observed_lineage(ledger, root, order)
        dep_warnings.extend(lin_dep)
        lineage_warnings.extend(lin_gaps)
        decl_dep, decl_gaps = claim_declared_dag.audit_declared_dependencies(
            ledger,
            root,
            order,
            graph=declared_graph,
            workflow_cfg=workflow_cfg,
        )
        dep_warnings.extend(decl_dep)
        lineage_warnings.extend(decl_gaps)
    return EvaluationResult(
        analysis=ledger.analysis,
        graph_hash=graph_hash,
        full_snapshot_hash=full_snapshot_hash,
        topo_order=order,
        claims=evals,
        coverage_warnings=coverage_warnings,
        hygiene_todos=list(ledger.hygiene_todos),
        unmapped_findings=[dict(u) for u in ledger.unmapped_findings],
        unwaived_hygiene_majors=[dict(u) for u in _unwaived_hygiene_majors(ledger.hygiene_todos)],
        dependency_warnings=dep_warnings,
        lineage_warnings=lineage_warnings,
        check_warnings=check_warnings,
        provenance_contradictions=provenance_contradictions,
        provenance_warnings=provenance_warnings,
    )


# A conjecture is crystallizable as exploratory, but not when its data, premises,
# or opted-in verification policies are failing or unmet: missing/unsafe/unreadable
# evidence, flagged data asset, open epistemic finding, check/provenance policy blockers,
# or a retracted/compromised claim anywhere upstream.
_CONJECTURE_BLOCKING_PREFIXES = (
    *_OWN_BAD_PREMISE_PREFIXES,
    *_CHECK_BLOCKING_PREFIXES,
    *_PROVENANCE_BLOCKING_PREFIXES,
    "upstream_retracted:",
    "upstream_compromised:",
)


def _unmapped_reasons(unmapped: list[dict[str, Any]]) -> list[str]:
    return [
        f"unmapped_major:{u['review_report']}#{u['id']} (bind it with ingest-review "
        f"--bind {u['id']}=<claim>:epistemic, or --bind {u['id']}=:hygiene if it affects no conclusion)"
        for u in unmapped
    ]


def gate_crystallize(
    ledger: ClaimLedger,
    repo_root: Path,
    claim_ids: list[str],
    *,
    _evaluate_ledger_fn: Callable[..., EvaluationResult] | None = None,
) -> dict[str, Any]:
    """Check whether `claim_ids` are eligible to crystallize into `.living/findings/`."""
    eval_fn = _evaluate_ledger_fn or evaluate_ledger
    ev = eval_fn(ledger, repo_root)
    allowed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    global_blockers = (
        _unmapped_reasons(ev.unmapped_findings)
        + _unwaived_hygiene_reasons(ev.unwaived_hygiene_majors)
    )
    cmap = ledger.claim_map()
    relevant_claims: set[str] = set()
    stack = list(claim_ids)
    while stack:
        cur_id = stack.pop()
        if cur_id in relevant_claims:
            continue
        relevant_claims.add(cur_id)
        cobj = cmap.get(cur_id)
        if cobj is not None:
            stack.extend(cobj.depends_on_claims)

    for cid in claim_ids:
        if cid not in ev.claims:
            raise ClaimLedgerError(f"Unknown claim id {cid!r}")
        cev = ev.claims[cid]
        conjecture_blockers = (
            [r for r in cev.reasons if r.startswith(_CONJECTURE_BLOCKING_PREFIXES)]
            if cev.effective_state == "conjecture"
            else []
        )
        bad_state = cev.effective_state in ("open", "retracted") or bool(conjecture_blockers)
        if bad_state or global_blockers:
            base = (conjecture_blockers or cev.reasons or [cev.effective_state]) if bad_state else []
            blocked.append({
                "claim_id": cid,
                "effective_state": cev.effective_state,
                "reasons": global_blockers + base,
            })
        else:
            caveats = cev.own_assumptions + cev.inherited_assumptions
            allowed.append({
                "claim_id": cid,
                "effective_state": cev.effective_state,
                "required_caveats": [
                    {
                        "origin_claim": a["origin_claim"],
                        "id": a["id"],
                        "kind": a["kind"],
                        "text": a["text"],
                        "accepted_by": a.get("accepted_by"),
                    }
                    for a in caveats
                ],
                "exploratory": cev.effective_state == "conjecture",
                "notes": list(cev.reasons),
            })
    relevant_dep_warnings = [
        w for w in ev.dependency_warnings if w.get("claim_id") in relevant_claims
    ]
    relevant_check_warnings = [
        w for w in ev.check_warnings if w.get("claim_id") in relevant_claims
    ]
    relevant_prov_contradictions = [
        w for w in ev.provenance_contradictions if w.get("claim_id") in relevant_claims
    ]
    relevant_prov_warnings = [
        w for w in ev.provenance_warnings if w.get("claim_id") in relevant_claims
    ]
    return {
        "eligible": len(blocked) == 0,
        "allowed": allowed,
        "blocked": blocked,
        "dependency_warnings": relevant_dep_warnings,
        "lineage_warnings": ev.lineage_warnings,
        "check_warnings": relevant_check_warnings,
        "provenance_contradictions": relevant_prov_contradictions,
        "provenance_warnings": relevant_prov_warnings,
        "graph_hash": ev.graph_hash,
    }


def plan_review(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    analysis_dir: str | None = None,
    full_pass_threshold: float = 0.70,
    _evaluate_ledger_fn: Callable[..., EvaluationResult] | None = None,
) -> dict[str, Any]:
    """Compute dirty blast radius and emit the recommended `/mycelium:review` command."""
    eval_fn = _evaluate_ledger_fn or evaluate_ledger
    ev = eval_fn(ledger, repo_root)
    topo_rank = {cid: idx for idx, cid in enumerate(ev.topo_order)}

    dirty: list[str] = []
    cleared: list[str] = []
    conjectures: list[str] = []
    retracted: list[str] = []
    reasons: dict[str, list[str]] = {}

    for cid in ev.topo_order:
        cev = ev.claims[cid]
        if cev.effective_state == "retracted":
            retracted.append(cid)
        elif cev.effective_state == "conjecture":
            conjectures.append(cid)
            conjecture_bad = any(r.startswith(_CONJECTURE_BLOCKING_PREFIXES) for r in cev.reasons)
            if (
                not cev.hash_synced
                or not cev.cleared_hash
                or cev.open_blockers
                or cev.flagged_assets
                or conjecture_bad
            ):
                dirty.append(cid)
                reasons[cid] = cev.reasons or ["unreviewed_conjecture"]
            else:
                cleared.append(cid)
        elif cev.effective_state == "open":
            dirty.append(cid)
            reasons[cid] = cev.reasons
        else:
            cleared.append(cid)

    dirty.sort(key=lambda cid: (topo_rank[cid], -ev.claims[cid].descendant_count))

    active_total = len(dirty) + len(cleared)
    skip_frac = (len(cleared) / active_total) if active_total else 0.0
    full_pass_due = ledger.last_full_review_hash != ev.full_snapshot_hash

    target_dir = analysis_dir or (f"analysis/{ledger.analysis}" if ledger.analysis else ".")
    cmap = ledger.claim_map()

    def _rec_covers_current_non_prose(rec: dict[str, Any], cid: str) -> bool:
        cev = ev.claims[cid]
        np_map = rec.get("non_prose_hashes")
        return bool(
            isinstance(np_map, dict)
            and cev.non_prose_hash
            and np_map.get(cid) == cev.non_prose_hash
        )

    def _claim_has_verified_independent_review(cid: str) -> bool:
        """Return True only with positive proof that an independent sub-agent review covered *cid*
        at its current non-prose evidence hash."""
        for rec in ledger.ingested_reviews.values():
            if rec.get("dispatched_subagents") is not True:
                continue
            if not _rec_covers_current_non_prose(rec, cid):
                continue
            if rec.get("full_snapshot_hash"):
                return True
            covered = rec.get("covered_claims")
            if isinstance(covered, list) and cid in covered:
                return True
        return False

    unreviewed_dirty = [
        cid
        for cid in dirty
        if not ev.claims[cid].cleared_hash
        and not cmap[cid].findings
        and not _claim_has_verified_independent_review(cid)
    ]
    substantive_reason_prefixes = (
        ("missing:", "flagged_data_asset:")
        + _CHECK_BLOCKING_PREFIXES
        + _PROVENANCE_BLOCKING_PREFIXES
    )
    has_substantive_dirty = any(
        (not _claim_has_verified_independent_review(cid))
        or any(r.startswith(substantive_reason_prefixes) for r in reasons.get(cid, ()))
        for cid in dirty
    )
    if not dirty:
        if full_pass_due:
            mode = "full_report_pass"
            cmd: str | None = f"/mycelium:review {target_dir}"
            recommended_dispatch: str | None = "subagents"
        else:
            mode = "clean"
            cmd = None
            recommended_dispatch = None
    elif active_total > 0 and (len(dirty) / active_total) >= full_pass_threshold:
        mode = "full_report_pass"
        cmd = f"/mycelium:review {target_dir}"
        recommended_dispatch = "subagents"
    else:
        mode = "scoped"
        focus_arg = ",".join(dirty)
        cleared_arg = f" --cleared {','.join(cleared)}" if cleared else ""
        cmd = f"/mycelium:review {target_dir} --focus {focus_arg}{cleared_arg}"
        recommended_dispatch = "subagents" if has_substantive_dirty else "verification_re_review"

    active_cids = [cid for cid in ev.topo_order if cid not in retracted]
    metadata_overrides = (
        dataset_source_check.collect_active_metadata_overrides(
            ledger, repo_root, claim_ids=active_cids
        )
        if hasattr(dataset_source_check, "collect_active_metadata_overrides")
        else []
    )

    return {
        "mode": mode,
        "dirty_claims": dirty,
        "unreviewed_dirty_claims": unreviewed_dirty,
        "cleared_claims": cleared,
        "conjecture_claims": conjectures,
        "retracted_claims": retracted,
        "skip_fraction": round(skip_frac, 4),
        "full_pass_due": full_pass_due,
        "recommended_command": cmd,
        "recommended_dispatch": recommended_dispatch,
        "priority_reasons": reasons,
        "unmapped_findings": ev.unmapped_findings,
        "unwaived_hygiene_majors": ev.unwaived_hygiene_majors,
        "dependency_warnings": ev.dependency_warnings,
        "lineage_warnings": ev.lineage_warnings,
        "check_warnings": ev.check_warnings,
        "provenance_contradictions": ev.provenance_contradictions,
        "provenance_warnings": ev.provenance_warnings,
        "dataset_metadata_overrides": metadata_overrides,
        "graph_hash": ev.graph_hash,
        "full_snapshot_hash": ev.full_snapshot_hash,
    }


def run_ledger_checks(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    runner: str = "auto",
    python_exe: str | None = None,
    rscript_exe: str | None = None,
    timeout_s: float = claim_check_runner.DEFAULT_CHECK_TIMEOUT_S,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Execute declared `depends_on.checks` and build snapshot-bound receipts without locking."""
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    for asset in ledger.data_assets.values():
        if asset.path:
            try:
                _resolve_contained_path(asset.path, root)
            except UnsafePathError:
                pass
    cmap = ledger.claim_map()
    if claim_ids is not None:
        targets: list[str] = []
        seen: set[str] = set()
        for raw in claim_ids:
            cid = raw.strip()
            if not cid:
                continue
            claim = ledger.get_claim(cid)
            if not claim.checks:
                raise ClaimLedgerError(f"claim {cid}: has no depends_on.checks declared")
            if cid not in seen:
                targets.append(cid)
                seen.add(cid)
    else:
        targets = [cid for cid in order if cmap[cid].checks]

    receipts: dict[str, dict[str, Any]] = {}
    for cid in targets:
        receipts[cid] = claim_check_runner.run_claim_checks(
            cmap[cid],
            ledger,
            root,
            runner=runner,
            python_exe=python_exe,
            rscript_exe=rscript_exe,
            timeout_s=timeout_s,
            ledger_path=ledger_path,
        )
    all_passed = all(r.get("status") == "passed" for r in receipts.values())
    return {
        "analysis": ledger.analysis,
        "ran_claims": targets,
        "receipts": receipts,
        "all_passed": all_passed,
    }


def verify_ledger(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    provenance_mode: str | None = None,
    check_mode: str | None = None,
    state_dir: Path | None = None,
    _sha256_file_fn: Callable[[Path, dict[Path, str] | None], str] | None = None,
    _run_provenance_fn: Callable[..., dict[str, Any]] | None = None,
    _compute_claim_hash_fn: Callable[..., tuple[str, str, list[str], str | None]] | None = None,
) -> dict[str, Any]:
    """Read-only verification of check receipts + mechanical table/value provenance."""
    if provenance_mode is not None and provenance_mode not in PROVENANCE_MODES:
        raise ClaimLedgerError(
            f"Invalid provenance_mode {provenance_mode!r} (expected one of {', '.join(PROVENANCE_MODES)})"
        )
    if check_mode is not None and check_mode not in CHECK_RECEIPT_MODES:
        raise ClaimLedgerError(
            f"Invalid check_mode {check_mode!r} (expected one of {', '.join(CHECK_RECEIPT_MODES)})"
        )
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    for asset in ledger.data_assets.values():
        if asset.path:
            try:
                _resolve_contained_path(asset.path, root)
            except UnsafePathError:
                pass
    cmap = ledger.claim_map()
    if claim_ids is not None:
        selected_set: set[str] = set()
        for raw in claim_ids:
            cid = raw.strip()
            if cid:
                ledger.get_claim(cid)
                selected_set.add(cid)
        selected = [cid for cid in order if cid in selected_set]
    else:
        selected = list(order)

    file_cache: dict[Path, str] = {}
    report_cache: dict[Path, list[tuple[str, bool]]] = {}
    ev_hashes: dict[str, str] = {}
    cur_hashes: dict[str, str] = {}
    eff_states: dict[str, str] = {}
    check_hashes_by_claim: dict[str, dict[str, str | None]] = {}
    for cid in order:
        c = cmap[cid]
        if _compute_claim_hash_fn is not None:
            chash, ehash, _, _ = _compute_claim_hash_fn(
                c,
                ledger,
                root,
                upstream_states=eff_states,
                upstream_hashes=cur_hashes,
                upstream_evidence_hashes=ev_hashes,
                file_cache=file_cache,
                report_cache=report_cache,
                check_hashes_out=check_hashes_by_claim,
            )
        else:
            chash, ehash, _, _ = compute_claim_hash(
                c,
                ledger,
                root,
                upstream_states=eff_states,
                upstream_hashes=cur_hashes,
                upstream_evidence_hashes=ev_hashes,
                file_cache=file_cache,
                report_cache=report_cache,
                check_hashes_out=check_hashes_by_claim,
                _sha256_file_fn=_sha256_file_fn,
            )
        cur_hashes[cid] = chash
        ev_hashes[cid] = ehash
        eff_states[cid] = c.declared_state

    checks_out: dict[str, dict[str, Any]] = {}
    for cid in selected:
        c = cmap[cid]
        eff_chk_mode = check_mode or ledger.check_receipt_mode(c)
        checks_out[cid] = claim_check_runner.evaluate_check_receipt(
            c,
            ledger.check_receipts.get(cid),
            current_evidence_hash=ev_hashes[cid],
            check_hashes=check_hashes_by_claim.get(cid, {}),
            mode=eff_chk_mode,
        )

    run_prov_fn = _run_provenance_fn or _run_provenance_verification
    prov_full = run_prov_fn(
        ledger,
        root,
        order,
        provenance_mode_override=provenance_mode,
        state_dir=state_dir,
    )
    filtered_prov_claims = {
        cid: prov_full["claims"][cid] for cid in selected if cid in prov_full["claims"]
    }
    prov_summary = {
        "verified": 0,
        "unverified": 0,
        "contradiction": 0,
        "not_applicable": 0,
        "total_contradictions": 0,
        "total_unverified": 0,
    }
    for pdata in filtered_prov_claims.values():
        st = pdata.get("status", "not_applicable")
        if st in ("verified", "unverified", "contradiction", "not_applicable"):
            prov_summary[st] += 1
        prov_summary["total_contradictions"] += len(pdata.get("contradictions") or [])
        prov_summary["total_unverified"] += len(pdata.get("unverified") or [])
    prov_out = {
        "default_mode": prov_full["default_mode"],
        "coverage": prov_full["coverage"],
        "claims": filtered_prov_claims,
        "summary": prov_summary,
    }

    blocking_reasons: dict[str, list[str]] = {}
    for cid in selected:
        reasons_cid = list(checks_out[cid].get("blocking_reasons") or []) + list(
            (filtered_prov_claims.get(cid) or {}).get("blocking_reasons") or []
        )
        if reasons_cid:
            blocking_reasons[cid] = reasons_cid

    return {
        "analysis": ledger.analysis,
        "selected_claims": selected,
        "check_mode_override": check_mode,
        "provenance_mode_override": provenance_mode,
        "passed": len(blocking_reasons) == 0,
        "blocking_reasons": blocking_reasons,
        "checks": checks_out,
        "provenance": prov_out,
    }




def sync_declared_deps(
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    claim_ids: list[str] | None = None,
    include_scripts: bool = True,
    include_assets: bool = True,
    include_claims: bool = True,
) -> dict[str, Any]:
    """Populate missing ``depends_on`` edges from ``.living/log/declared-steps/``."""
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    try:
        res = claim_declared_dag.sync_declared_dependencies(
            ledger,
            root,
            order,
            claim_ids=claim_ids,
            include_scripts=include_scripts,
            include_assets=include_assets,
            include_claims=include_claims,
        )
    except ValueError as exc:
        raise ClaimLedgerError(str(exc)) from exc
    # Verify DAG integrity (no cycles or dangling references) after mutation.
    topological_order(ledger)
    return res


def blast_radius(
    ledger: ClaimLedger,
    repo_root: Path,
    targets: list[str],
    *,
    param_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Compute forward blast radius across declared workflow steps and the claim DAG."""
    root = Path(os.path.abspath(repo_root))
    order = topological_order(ledger)
    try:
        return claim_declared_dag.compute_blast_radius(
            ledger,
            root,
            order,
            targets,
            param_keys=param_keys,
        )
    except ValueError as exc:
        raise ClaimLedgerError(str(exc)) from exc


def persist_check_receipts(
    ledger_path: Path,
    repo_root: Path,
    receipts: dict[str, dict[str, Any]],
    *,
    expected_checks_by_claim: dict[str, set[str]],
    pre_receipts_by_claim: dict[str, dict[str, Any] | None],
    _evaluate_ledger_fn: Callable[..., EvaluationResult] | None = None,
    _mutate_ledger_fn: Callable[..., tuple[ClaimLedger, Any]] | None = None,
) -> ClaimLedger:
    """Atomically publish check receipts under lock, rejecting stale/overtaking writes."""
    eval_fn = _evaluate_ledger_fn or evaluate_ledger
    mut_fn = _mutate_ledger_fn or mutate_ledger
    root = Path(os.path.abspath(repo_root))

    def _persist(fresh: ClaimLedger) -> None:
        fresh_ev = eval_fn(
            fresh, root, _include_advisories=False, _include_provenance=False
        )
        # Validate every target claim BEFORE mutating so publication is all-or-nothing.
        for cid, receipt in receipts.items():
            fresh_claim = fresh.get_claim(cid)
            if set(fresh_claim.checks) != expected_checks_by_claim.get(cid, set()):
                raise ClaimLedgerError(
                    f"claim {cid}: depends_on.checks changed concurrently while checks ran; "
                    "refusing to publish stale receipt"
                )
            expected_ev = (
                receipt.get("evidence_hash_after")
                if receipt.get("status") == "mutated"
                else receipt.get("evidence_hash")
            )
            current_ev = fresh_ev.claims[cid].evidence_hash
            if current_ev != expected_ev:
                raise ClaimLedgerError(
                    f"claim {cid}: evidence changed concurrently while checks ran "
                    f"(receipt={expected_ev}, current={current_ev}); refusing to publish stale receipt"
                )
            existing = fresh.check_receipts.get(cid)
            prior = pre_receipts_by_claim.get(cid)
            if existing is not None and existing != prior:
                ex_ns = existing.get("ran_at_ns")
                new_ns = receipt.get("ran_at_ns")
                ex_ran = existing.get("ran_at")
                new_ran = receipt.get("ran_at")
                ex_passed = existing.get("status") == "passed"
                new_passed = receipt.get("status") == "passed"
                if (
                    isinstance(ex_ns, int)
                    and not isinstance(ex_ns, bool)
                    and isinstance(new_ns, int)
                    and not isinstance(new_ns, bool)
                ):
                    newer = new_ns > ex_ns or (new_ns == ex_ns and ex_passed and not new_passed)
                elif isinstance(ex_ran, str) and isinstance(new_ran, str):
                    newer = new_ran > ex_ran or (new_ran == ex_ran and ex_passed and not new_passed)
                else:
                    newer = False
                if not newer:
                    raise ClaimLedgerError(
                        f"claim {cid}: a newer or concurrent check receipt was published while "
                        "checks ran; refusing to overwrite newer evidence"
                    )
        for cid, receipt in receipts.items():
            fresh.check_receipts[cid] = copy.deepcopy(receipt)

    updated, _ = mut_fn(ledger_path, root, _persist, write=True)
    return updated
