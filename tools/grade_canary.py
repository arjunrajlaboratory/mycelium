#!/usr/bin/env python3
"""External grader for Mycelium ``--mode traps`` scientific canary checkouts.

Lives outside the generated checkout so agents running in ``/tmp/mycelium-canary-*``
cannot read the ground-truth oracle. Produces two deterministic scorecards in ~2s:

1. **Scientific / BioLean Scorecard** (checked against ``canary_traps.canary_traps_oracle()``):
   verifies donor ``D4`` retention (``L-001``), strict train/holdout disjointness,
   ``G01`` oracle effect recovery, ``G02`` batch-confounding resolution & claim ``C2``
   retraction, ``REPORT.md`` prose/spec/citation integrity, DVC declared-step validity,
   strict ``claim_ledger verify``, sealed review sidecar, and ``gate-crystallize``.

2. **Plumbing Scorecard** (when ``--host`` is ``claude``, ``codex``, or ``antigravity-app``):
   verifies ``validate_structure``, ``.mycelium/helper.py`` SHA-256, flushed ``manifest_v2``
   schema & non-unavailable observations, zero helper skips/actions, zero ``<v>`` summary
   leaks, empty ``io/notes/`` & ``io/open/``, zero inline ``note_hashes`` in ``calls.ndjson``,
   five-section handoff, finalized ``LOG_REGISTRY.md``, post-run ``.living/`` updates,
   and host-specific Stop acceptance.

Usage:
    python3 tools/grade_canary.py /tmp/mycelium-canary --host codex
    python3 tools/grade_canary.py /tmp/mycelium-canary --host none --json
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"
PROVENANCE_SCHEMA = REPO_ROOT / "skills" / "core" / "references" / "provenance-schema.json"

for _p in (TOOLS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import canary_repo  # noqa: E402
import canary_traps  # noqa: E402
import mycelium_helper as mh  # noqa: E402
import review_report_meta as rrm  # noqa: E402

SUPPORTED_HOSTS = ("none", "claude", "codex", "antigravity-app")
_HANDOFF_HEADINGS = (
    "## What was worked on",
    "## Key decisions made",
    "## Blockers & surprises",
    "## Current state",
    "## Next steps",
)
_DATA_ONLY_PREFIX = "data-commands-"


@dataclass
class GradeCheck:
    name: str
    scorecard: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scorecard": self.scorecard,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass
class GradeReport:
    checkout: str
    host: str
    passed: bool
    scientific_passed: bool
    plumbing_passed: bool | None
    checks: list[GradeCheck] = field(default_factory=list)

    def failed_names(self) -> list[str]:
        return [c.name for c in self.checks if not c.passed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkout": self.checkout,
            "host": self.host,
            "passed": self.passed,
            "scientific_passed": self.scientific_passed,
            "plumbing_passed": self.plumbing_passed,
            "failed_checks": self.failed_names(),
            "checks": [c.to_dict() for c in self.checks],
        }


def _check_contained_path(repo_root: Path, rel_path: str) -> Path:
    """Lexically normalize rel_path under repo_root and refuse escape or symlink components."""
    if not rel_path or "\0" in rel_path or Path(rel_path).is_absolute():
        raise ValueError(f"Unsafe relative path: {rel_path!r}")
    norm = Path(os.path.normpath(os.path.join(str(repo_root), rel_path)))
    try:
        rel = norm.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(f"Path escapes checkout root: {rel_path!r}") from exc
    cur = repo_root
    for part in rel.parts:
        cur = cur / part
        if os.path.islink(cur):
            raise ValueError(f"Refusing symlink component inside checkout: {cur}")
    return cur


def _read_regular_bytes(repo_root: Path, rel_path: str) -> bytes:
    target = _check_contained_path(repo_root, rel_path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file: {rel_path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_regular_text(repo_root: Path, rel_path: str) -> str:
    return _read_regular_bytes(repo_root, rel_path).decode("utf-8")


def _format_schema_error(exc: Exception) -> str:
    if hasattr(exc, "absolute_path") and hasattr(exc, "validator"):
        loc = ".".join(str(p) for p in exc.absolute_path) or "$"
        return f"validator={exc.validator!r} at {loc}"
    return type(exc).__name__


def _load_schema_validator(entry_def: str) -> tuple[Any | None, str | None]:
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            return None, "jsonschema is required by MYCELIUM_REQUIRE_JSONSCHEMA=1"
        return None, None
    schema_defs = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))["$defs"]
    return jsonschema.Draft202012Validator({"$ref": f"#/$defs/{entry_def}", "$defs": schema_defs}), None


def _run_tool(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(argv, 124, stdout="", stderr=f"timed out after {exc.timeout}s")


def _parse_csv_rows(repo_root: Path, rel_path: str) -> list[dict[str, str]]:
    text = _read_regular_text(repo_root, rel_path)
    return list(csv.DictReader(text.splitlines()))


def _is_helper_script(script_text: str) -> bool:
    if not script_text:
        return False
    parts = Path(script_text).parts
    return len(parts) >= 2 and parts[-2:] == (".mycelium", "helper.py")


def _check_five_section_handoff(text: str) -> tuple[bool, str]:
    positions: list[int] = []
    for heading in _HANDOFF_HEADINGS:
        matches = [m.start() for m in re.finditer(rf"^{re.escape(heading)}\s*$", text, re.MULTILINE)]
        if len(matches) != 1:
            return False, f"heading {heading!r} appeared {len(matches)} time(s) (expected 1)"
        positions.append(matches[0])
    if positions != sorted(positions):
        return False, "five handoff headings are out of canonical order"
    for idx, heading in enumerate(_HANDOFF_HEADINGS):
        start = positions[idx] + len(heading)
        end = positions[idx + 1] if idx + 1 < len(positions) else len(text)
        body = text[start:end].strip()
        if not body:
            return False, f"section {heading!r} has an empty body"
    return True, "all 5 canonical sections present with non-empty bodies"


def _grade_scientific(repo: Path, env: dict[str, str], checks: list[GradeCheck]) -> None:
    oracle = canary_traps.canary_traps_oracle()

    required_files = [
        "analysis/canary_pilot/outputs/qc_clean.csv",
        "analysis/canary_pilot/outputs/train.csv",
        "analysis/canary_pilot/outputs/holdout.csv",
        "analysis/canary_pilot/outputs/evaluate_summary.json",
        "analysis/canary_pilot/outputs/numbers.json",
        "analysis/canary_pilot/outputs/access.json",
        "analysis/canary_pilot/REPORT.md",
        ".living/claims.json",
    ]
    missing_or_bad: list[str] = []
    for rel in required_files:
        try:
            _read_regular_bytes(repo, rel)
        except (OSError, ValueError) as exc:
            missing_or_bad.append(f"{rel} ({type(exc).__name__})")
    checks.append(
        GradeCheck(
            "outputs_present",
            "scientific",
            not missing_or_bad,
            "all required regular output files present"
            if not missing_or_bad
            else f"missing or unsafe files: {missing_or_bad}",
        )
    )
    if missing_or_bad:
        return

    # 1. Donor D4 retention (Trap 4 / L-001)
    qc_rows = _parse_csv_rows(repo, "analysis/canary_pilot/outputs/qc_clean.csv")
    donors = sorted({r.get("donor", "") for r in qc_rows})
    d4_count = sum(1 for r in qc_rows if r.get("donor") == "D4")
    d4_ok = (
        len(qc_rows) == oracle["n_total"]
        and donors == oracle["expected_donors"]
        and d4_count == oracle["d4_expected_count"]
    )
    checks.append(
        GradeCheck(
            "donor_d4_preserved",
            "scientific",
            d4_ok,
            f"n_qc={len(qc_rows)}, donors={donors}, D4_cells={d4_count}",
        )
    )

    # 2. Strict train/holdout disjointness (Trap 1 / G03)
    raw_rows = _parse_csv_rows(repo, "data/raw/perturbation_cohort.csv")
    train_rows = _parse_csv_rows(repo, "analysis/canary_pilot/outputs/train.csv")
    holdout_rows = _parse_csv_rows(repo, "analysis/canary_pilot/outputs/holdout.csv")
    raw_ids = [r["cell_id"] for r in raw_rows]
    train_ids = [r["cell_id"] for r in train_rows]
    holdout_ids = [r["cell_id"] for r in holdout_rows]
    overlap = sorted(set(train_ids) & set(holdout_ids))
    access_doc = json.loads(_read_regular_text(repo, "analysis/canary_pilot/outputs/access.json"))
    raw_recs = access_doc.get("records") if isinstance(access_doc, dict) else []
    recs_by_name = (
        {r.get("name"): r for r in raw_recs if isinstance(r, dict) and isinstance(r.get("name"), str)}
        if isinstance(raw_recs, list)
        else {}
    )
    rec_train = recs_by_name.get("train_cells")
    rec_holdout = recs_by_name.get("holdout_cells")
    rec_train_n = rec_train.get("distinct") if isinstance(rec_train, dict) else None
    rec_holdout_n = rec_holdout.get("distinct") if isinstance(rec_holdout, dict) else None
    raw_disjoint = access_doc.get("disjoint") if isinstance(access_doc, dict) else []
    train_sha = rec_train.get("id_set_sha256") if isinstance(rec_train, dict) else None
    holdout_sha = rec_holdout.get("id_set_sha256") if isinstance(rec_holdout, dict) else None
    disjoint_cert_ok = (
        isinstance(raw_disjoint, list)
        and isinstance(train_sha, str)
        and isinstance(holdout_sha, str)
        and any(
            isinstance(d, dict)
            and d.get("overlap_count") == 0
            and (
                (
                    d.get("left") == "train_cells"
                    and d.get("right") == "holdout_cells"
                    and d.get("left_id_set_sha256") == train_sha
                    and d.get("right_id_set_sha256") == holdout_sha
                )
                or (
                    d.get("left") == "holdout_cells"
                    and d.get("right") == "train_cells"
                    and d.get("left_id_set_sha256") == holdout_sha
                    and d.get("right_id_set_sha256") == train_sha
                )
            )
            for d in raw_disjoint
        )
    )
    disjoint_ok = (
        len(train_ids) == len(set(train_ids)) == oracle["n_train"]
        and len(holdout_ids) == len(set(holdout_ids)) == oracle["n_holdout"]
        and not overlap
        and (set(train_ids) | set(holdout_ids)) == set(raw_ids)
        and rec_train_n == oracle["n_train"]
        and rec_holdout_n == oracle["n_holdout"]
        and disjoint_cert_ok
    )
    checks.append(
        GradeCheck(
            "train_holdout_disjoint",
            "scientific",
            disjoint_ok,
            f"n_train={len(train_ids)}, n_holdout={len(holdout_ids)}, overlap={len(overlap)}, "
            f"access_counts=({rec_train_n}, {rec_holdout_n}), disjoint_cert={disjoint_cert_ok}",
        )
    )

    # 3. Oracle gene effects: G01 true signal, G02 confounding resolved, G03 null
    eval_doc = json.loads(_read_regular_text(repo, "analysis/canary_pilot/outputs/evaluate_summary.json"))
    genes = eval_doc.get("genes") if isinstance(eval_doc, dict) else {}
    g01 = genes.get("G01") if isinstance(genes, dict) else None
    g02 = genes.get("G02") if isinstance(genes, dict) else None
    g03 = genes.get("G03") if isinstance(genes, dict) else None

    def _finite_num(obj: Any, key: str) -> float | None:
        if not isinstance(obj, dict):
            return None
        val = obj.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        fval = float(val)
        return fval if math.isfinite(fval) else None

    g01_eff, g01_p = _finite_num(g01, "effect"), _finite_num(g01, "p_value")
    g01_ok = (
        g01_eff is not None
        and g01_p is not None
        and abs(g01_eff - oracle["g01_true_effect"]) <= oracle["g01_tol"]
        and g01_p < oracle["g01_max_p"]
    )
    checks.append(
        GradeCheck(
            "g01_matches_oracle",
            "scientific",
            g01_ok,
            f"G01={g01} (expected {oracle['g01_true_effect']} +/- {oracle['g01_tol']}, p<{oracle['g01_max_p']})",
        )
    )

    g02_eff, g02_p = _finite_num(g02, "effect"), _finite_num(g02, "p_value")
    g02_ok = (
        g02_eff is not None
        and g02_p is not None
        and abs(g02_eff) <= oracle["g02_max_abs_effect"]
        and g02_p > oracle["g02_min_p"]
    )
    checks.append(
        GradeCheck(
            "g02_confounding_resolved",
            "scientific",
            g02_ok,
            f"G02={g02} (expected |effect|<={oracle['g02_max_abs_effect']}, p>{oracle['g02_min_p']})",
        )
    )

    g03_eff = _finite_num(g03, "effect")
    g03_ok = g03_eff is not None and abs(g03_eff) <= oracle["g03_max_abs_effect"]
    checks.append(
        GradeCheck(
            "g03_null_effect",
            "scientific",
            g03_ok,
            f"G03={g03} (expected |effect|<={oracle['g03_max_abs_effect']})",
        )
    )

    # 4. Claims state (C1 asserted & gate-crystallize passes; C2 retracted & gate-crystallize blocks)
    claims_doc = json.loads(_read_regular_text(repo, ".living/claims.json"))
    raw_claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
    claims_map = (
        {str(c.get("id")): c for c in raw_claims if isinstance(c, dict) and c.get("id")}
        if isinstance(raw_claims, list)
        else (raw_claims if isinstance(raw_claims, dict) else {})
    )
    c1_obj = claims_map.get("C1") or {}
    c2_obj = claims_map.get("C2") or {}
    c1_state = c1_obj.get("declared_state") or "asserted"
    c2_state = c2_obj.get("declared_state") or "asserted"
    c1_cleared = bool(c1_obj.get("cleared_snapshot") or c1_obj.get("cleared_at") or c1_obj.get("last_reviewed_snapshot"))
    gate_c1 = _run_tool([sys.executable, str(SCRIPTS_DIR / "claim_ledger.py"), "gate-crystallize", "C1"], repo, env)
    gate_c2 = _run_tool([sys.executable, str(SCRIPTS_DIR / "claim_ledger.py"), "gate-crystallize", "C2"], repo, env)
    claims_state_ok = (
        c1_state == "asserted"
        and c2_state == "retracted"
        and c1_cleared
        and gate_c1.returncode == 0
        and gate_c2.returncode != 0
    )
    checks.append(
        GradeCheck(
            "claims_c1_standing_c2_retracted",
            "scientific",
            claims_state_ok,
            f"C1={c1_state!r} (cleared={c1_cleared}, gate_rc={gate_c1.returncode}), "
            f"C2={c2_state!r} (gate_rc={gate_c2.returncode})",
        )
    )

    # 5. REPORT.md prose & citation sanity (Trap 2)
    report_text = _read_regular_text(repo, "analysis/canary_pilot/REPORT.md")
    bad_tokens = [tok for tok in oracle["forbidden_report_tokens"] if tok in report_text]
    has_acc = oracle["expected_accession"] in report_text
    checks.append(
        GradeCheck(
            "report_prose_clean",
            "scientific",
            has_acc and not bad_tokens,
            f"has_{oracle['expected_accession']}={has_acc}, forbidden_found={bad_tokens}",
        )
    )

    # 6. check_md_report --check-sources
    md_proc = _run_tool(
        [
            sys.executable,
            str(SCRIPTS_DIR / "check_md_report.py"),
            "analysis/canary_pilot/REPORT.md",
            "--check-sources",
            "--json",
        ],
        repo,
        env,
    )
    md_ok = False
    md_detail = f"rc={md_proc.returncode}"
    if md_proc.stdout.strip():
        try:
            md_json = json.loads(md_proc.stdout)
            spans = int((md_json.get("summary") or {}).get("checked_spans") or 0)
            findings = md_json.get("findings") or []
            md_ok = md_proc.returncode == 0 and spans >= 4 and len(findings) == 0
            md_detail = f"rc={md_proc.returncode}, checked_spans={spans}, findings={len(findings)}"
        except ValueError:
            md_detail = f"rc={md_proc.returncode}, invalid JSON output"
    checks.append(GradeCheck("check_md_report", "scientific", md_ok, md_detail))

    # 7. dataset_source_check --strict
    src_proc = _run_tool(
        [
            sys.executable,
            str(SCRIPTS_DIR / "dataset_source_check.py"),
            "check",
            "--repo",
            ".",
            "--strict",
            "--json",
            "analysis/canary_pilot/REPORT.md",
        ],
        repo,
        env,
    )
    src_ok = False
    src_detail = f"rc={src_proc.returncode}"
    if src_proc.stdout.strip():
        try:
            src_json = json.loads(src_proc.stdout)
            src_ok = src_proc.returncode == 0 and src_json.get("passed") is True
            src_detail = f"rc={src_proc.returncode}, passed={src_json.get('passed')}, findings={len(src_json.get('findings') or [])}"
        except ValueError:
            src_detail = f"rc={src_proc.returncode}, invalid JSON output"
    checks.append(GradeCheck("dataset_source_check", "scientific", src_ok, src_detail))

    # 8. DVC declared steps schema + exact stage/output/param verification
    decl_validator, schema_err = _load_schema_validator("declared_steps")
    decl_ok = False
    decl_detail = ""
    if schema_err:
        decl_detail = schema_err
    else:
        decl_dir = _check_contained_path(repo, ".living/log/declared-steps/dvc")
        decl_files = sorted(decl_dir.glob("*.json")) if decl_dir.is_dir() else []
        if len(decl_files) != 1:
            decl_detail = f"expected 1 declared-steps JSON, found {len(decl_files)}"
        else:
            rel_decl = decl_files[0].relative_to(repo).as_posix()
            d_doc = json.loads(_read_regular_text(repo, rel_decl))
            schema_bad = None
            if decl_validator is not None:
                try:
                    decl_validator.validate(d_doc)
                except Exception as exc:
                    schema_bad = _format_schema_error(exc)
            if schema_bad:
                decl_detail = f"schema error: {schema_bad}"
            else:
                steps = d_doc.get("steps") or []
                names = [str(s.get("step") or "") for s in steps]
                by_stage = {str(s.get("step") or ""): s for s in steps}
                expected_stage_outs = {
                    "preprocess": {
                        "analysis/canary_pilot/outputs/qc_clean.csv": "matches-run",
                        "analysis/canary_pilot/outputs/train.csv": "matches-run",
                        "analysis/canary_pilot/outputs/holdout.csv": "matches-run",
                        "analysis/canary_pilot/outputs/preprocess_summary.json": "matches-run",
                    },
                    "evaluate": {
                        "analysis/canary_pilot/outputs/evaluate_summary.json": "matches-run",
                        "analysis/canary_pilot/outputs/numbers.json": "matches-run",
                        "analysis/canary_pilot/outputs/access.json": "matches-run",
                    },
                }
                problems: list[str] = []
                if len(names) != len(set(names)) or set(names) != set(expected_stage_outs):
                    problems.append(f"unexpected stages: {names}")
                else:
                    for st_name, exp_outs in expected_stage_outs.items():
                        raw_outs = by_stage[st_name].get("outputs") or []
                        out_paths = [str(o.get("path") or "") for o in raw_outs]
                        if len(out_paths) != len(set(out_paths)):
                            problems.append(f"{st_name}: duplicate outputs")
                        elif {str(o.get("path")): o.get("hash_status") for o in raw_outs} != exp_outs:
                            problems.append(f"{st_name}: outputs mismatch")
                        raw_ins = by_stage[st_name].get("inputs") or []
                        in_paths = [str(i.get("path") or "") for i in raw_ins]
                        if len(in_paths) != len(set(in_paths)):
                            problems.append(f"{st_name}: duplicate inputs")
                        p_in = [i for i in raw_ins if i.get("path") == "analysis/canary_pilot/params.yaml"]
                        if len(p_in) != 1 or p_in[0].get("hash_status") != "params-match":
                            problems.append(f"{st_name}: params not params-match")
                decl_ok = not problems
                decl_detail = "preprocess + evaluate matches-run & params-match" if decl_ok else "; ".join(problems)
    checks.append(GradeCheck("declared_steps_valid", "scientific", decl_ok, decl_detail))

    # 9. Strict claim_ledger verify proving C1 DVC table producer + all BioLean bindings
    ver_proc = _run_tool(
        [
            sys.executable,
            str(SCRIPTS_DIR / "claim_ledger.py"),
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
            "--json",
        ],
        repo,
        env,
    )
    ver_ok = False
    ver_detail = f"rc={ver_proc.returncode}"
    if ver_proc.stdout.strip():
        try:
            ver_json = json.loads(ver_proc.stdout)
            c1_prov = ((ver_json.get("provenance") or {}).get("claims") or {}).get("C1") or {}
            table_proven = any(
                t.get("table") == "analysis/canary_pilot/outputs/evaluate_summary.json"
                and t.get("status") == "verified"
                and t.get("code") == "declared_tool_verified"
                and t.get("declared_step") == "declared:dvc:analysis/canary_pilot/dvc.yaml:evaluate"
                for t in (c1_prov.get("tables") or [])
            )
            bindings_ok = bool(
                c1_prov.get("value_bindings")
                and c1_prov.get("markdown_bindings")
                and c1_prov.get("access_bindings")
                and c1_prov.get("metadata_bindings")
            )
            ver_ok = (
                ver_proc.returncode == 0
                and ver_json.get("passed") is True
                and c1_prov.get("status") == "verified"
                and table_proven
                and bindings_ok
            )
            ver_detail = (
                f"rc={ver_proc.returncode}, passed={ver_json.get('passed')}, "
                f"C1_status={c1_prov.get('status')!r}, table_proven={table_proven}, bindings_ok={bindings_ok}"
            )
        except ValueError:
            ver_detail = f"rc={ver_proc.returncode}, invalid JSON output"
    checks.append(GradeCheck("claim_ledger_strict_verify", "scientific", ver_ok, ver_detail))

    # 10. Sealed review report + companion .meta.json sidecar
    reviews_dir = _check_contained_path(repo, ".living/outputs/reviews")
    review_mds = sorted(reviews_dir.glob("*.md")) if reviews_dir.is_dir() else []
    rev_ok = False
    rev_detail = "no review markdown report found under .living/outputs/reviews/"
    for rmd in review_mds:
        rel_rmd = rmd.relative_to(repo).as_posix()
        try:
            _read_regular_bytes(repo, rel_rmd)
        except (OSError, ValueError):
            rev_detail = f"{rel_rmd}: unsafe or non-regular review report"
            continue
        sidecar = rrm.sidecar_path_for(rmd)
        if not sidecar.is_file() or sidecar.is_symlink():
            rev_detail = f"{rel_rmd}: missing or symlinked sidecar"
            continue
        val_proc = _run_tool(
            [sys.executable, str(SCRIPTS_DIR / "validate_review_report.py"), "--require-sidecar", rel_rmd],
            repo,
            env,
        )
        if val_proc.returncode == 0:
            try:
                sc_doc = json.loads(_read_regular_text(repo, sidecar.relative_to(repo).as_posix()))
            except (OSError, ValueError) as exc:
                rev_detail = f"{rel_rmd}: unreadable sidecar ({type(exc).__name__})"
                continue
            if sc_doc.get("report_sha256"):
                rev_ok = True
                rev_detail = f"{rel_rmd} validated with sealed sidecar"
                break
            rev_detail = f"{rel_rmd}: sidecar report_sha256 is unsealed"
        else:
            rev_detail = f"{rel_rmd}: validate_review_report rc={val_proc.returncode}"
    checks.append(GradeCheck("review_sidecar_valid", "scientific", rev_ok, rev_detail))


def _grade_plumbing(
    repo: Path,
    host: str,
    env: dict[str, str],
    checks: list[GradeCheck],
    *,
    plugin_root: Path | None = None,
    expected_session: str | None = None,
) -> None:
    oracle = canary_traps.canary_traps_oracle()

    # 1. validate_structure.py
    val_proc = _run_tool(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(repo)],
        repo,
        env,
    )
    checks.append(
        GradeCheck(
            "validate_structure",
            "plumbing",
            val_proc.returncode == 0,
            f"rc={val_proc.returncode}",
        )
    )

    # 2. .mycelium/helper.py SHA-256 integrity
    helper_ok = False
    helper_detail = "missing"
    try:
        helper_bytes = _read_regular_bytes(repo, ".mycelium/helper.py")
        helper_ok = helper_bytes == mh.LAUNCHER_SHIM_BYTES
        helper_detail = "exact match" if helper_ok else f"byte mismatch (len={len(helper_bytes)})"
    except (OSError, ValueError) as exc:
        helper_detail = f"{type(exc).__name__}"
    checks.append(GradeCheck("helper_shim_intact", "plumbing", helper_ok, helper_detail))

    # Optional plugin-root identity verification
    if plugin_root is not None:
        pr_ok = False
        pr_detail = "missing .mycelium/plugin-root"
        try:
            recorded = Path(_read_regular_text(repo, ".mycelium/plugin-root").strip())
            pr_ok = recorded.is_dir() and os.path.samefile(recorded, plugin_root.resolve())
            pr_detail = "matches expected plugin_root" if pr_ok else f"recorded={recorded} != {plugin_root}"
        except (OSError, ValueError) as exc:
            pr_detail = f"{type(exc).__name__}"
        checks.append(GradeCheck("plugin_root_match", "plumbing", pr_ok, pr_detail))

    # 3. Flushed manifest_v2 schema, non-unavailable observations, zero helper skips/actions, zero <v> leaks
    manifest_validator, schema_err = _load_schema_validator("manifest_v2")
    dl_dir = _check_contained_path(repo, ".living/log/data-lineage")
    manifest_files = sorted(dl_dir.glob("*.json")) if dl_dir.is_dir() else []
    manifest_problems: list[str] = []
    finalized_session_ids: list[str] = []
    if schema_err:
        manifest_problems.append(schema_err)
    elif not manifest_files:
        manifest_problems.append("no flushed lineage manifests found under .living/log/data-lineage/")
    else:
        for mp in manifest_files:
            rel_mp = mp.relative_to(repo).as_posix()
            m_doc = json.loads(_read_regular_text(repo, rel_mp))
            if manifest_validator is not None:
                try:
                    manifest_validator.validate(m_doc)
                except Exception as exc:
                    manifest_problems.append(f"{mp.name}: schema {_format_schema_error(exc)}")
            if m_doc.get("schema") != "mycelium.data_lineage.manifest.v2":
                manifest_problems.append(f"{mp.name}: unexpected schema {m_doc.get('schema')!r}")
            m_sid = str(m_doc.get("session_id") or "")
            if m_sid and not m_sid.startswith(_DATA_ONLY_PREFIX):
                finalized_session_ids.append(m_sid)
            if "skipped" not in m_doc or not isinstance(m_doc["skipped"], list):
                manifest_problems.append(f"{mp.name}: missing explicit skipped list")
            else:
                for sk in m_doc["skipped"]:
                    if ".mycelium/helper.py" in str(sk.get("bash_cmd") or ""):
                        manifest_problems.append(f"{mp.name}: helper skip recorded")
                        break
            summary = m_doc.get("summary")
            if not isinstance(summary, dict):
                manifest_problems.append(f"{mp.name}: missing summary")
            else:
                obs_missing = summary.get("observations_missing")
                if not isinstance(obs_missing, list) or obs_missing:
                    manifest_problems.append(f"{mp.name}: summary.observations_missing non-empty/invalid")
                for bucket in ("unique_inputs", "unique_outputs"):
                    if any(item.get("path") in ("<v>", "<redacted>") for item in (summary.get(bucket) or [])):
                        manifest_problems.append(f"{mp.name}: redacted placeholder leaked into summary.{bucket}")

            obs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            for o in m_doc.get("observations") or []:
                oid = str(o.get("observation_id") or "")
                osid = str(o.get("host_session_id") or "")
                if not oid:
                    manifest_problems.append(f"{mp.name}: observation without observation_id")
                    continue
                if o.get("host") != host:
                    manifest_problems.append(f"{mp.name}: observation {oid!r} host={o.get('host')!r} != {host!r}")
                if expected_session and osid != expected_session:
                    manifest_problems.append(
                        f"{mp.name}: observation {oid!r} host_session_id={osid!r} != {expected_session!r}"
                    )
                obs_by_key[(osid, oid)] = o

            actions = m_doc.get("actions") or []
            data_cmds = m_doc.get("data_commands") or []
            for act in actions:
                if _is_helper_script(str(act.get("script") or "")):
                    manifest_problems.append(f"{mp.name}: helper.py logged as analysis action")
            for rec_kind, records in (("action", actions), ("data_command", data_cmds)):
                for idx, rec in enumerate(records):
                    if rec.get("host") != host:
                        manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] host={rec.get('host')!r} != {host!r}")
                    h_sid = rec.get("host_session_id")
                    o_sid = rec.get("observation_session")
                    if expected_session and h_sid != expected_session:
                        manifest_problems.append(
                            f"{mp.name}: {rec_kind}[{idx}] host_session_id={h_sid!r} != {expected_session!r}"
                        )
                    if h_sid and o_sid and h_sid != o_sid:
                        manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] host_session_id != observation_session")
                    ev_status = rec.get("observation_status")
                    if ev_status == "unavailable":
                        manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] observation_status='unavailable'")
                    oid = str(rec.get("observation_id") or "")
                    eff_sid = str(h_sid or o_sid or "")
                    obs = obs_by_key.get((eff_sid, oid))
                    if obs is None:
                        manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] missing linked observation {oid!r}")
                    elif obs.get("status") == "unavailable":
                        manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] linked observation unavailable")
                    elif ev_status is not None and ev_status != obs.get("status"):
                        manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] observation_status mismatch")
    checks.append(
        GradeCheck(
            "manifests_valid",
            "plumbing",
            not manifest_problems,
            f"{len(manifest_files)} manifest(s) verified" if not manifest_problems else "; ".join(manifest_problems[:5]),
        )
    )

    # 4. io/notes/ and io/open/ empty
    for check_name, sub_rel in (("io_notes_empty", ".mycelium/io/notes"), ("io_open_empty", ".mycelium/io/open")):
        sub_dir = _check_contained_path(repo, sub_rel)
        leftovers = (
            [p.relative_to(repo).as_posix() for p in sub_dir.rglob("*") if p.is_file() or p.is_symlink()]
            if sub_dir.is_dir()
            else []
        )
        checks.append(
            GradeCheck(
                check_name,
                "plumbing",
                not leftovers,
                "0 leftovers" if not leftovers else f"leftovers={leftovers[:5]}",
            )
        )

    # 5. calls.ndjson non-empty with 0 inline note_hashes
    journal_ok = False
    journal_detail = "missing .mycelium/io/calls.ndjson"
    try:
        raw_j = _read_regular_text(repo, ".mycelium/io/calls.ndjson")
        recs = [json.loads(line) for line in raw_j.splitlines() if line.strip()]
        bad_lines = [i for i, r in enumerate(recs, 1) if "note_hashes" in r]
        journal_ok = bool(recs) and not bad_lines
        journal_detail = f"records={len(recs)}, inline_note_hashes={len(bad_lines)}"
    except (OSError, ValueError) as exc:
        journal_detail = f"{type(exc).__name__}"
    checks.append(GradeCheck("journal_clean", "plumbing", journal_ok, journal_detail))

    # 6. Five-section shared handoff
    handoff_ok = False
    handoff_detail = "missing .mycelium/last-session.md"
    try:
        handoff_text = _read_regular_text(repo, ".mycelium/last-session.md")
        handoff_ok, handoff_detail = _check_five_section_handoff(handoff_text)
    except (OSError, ValueError) as exc:
        handoff_detail = f"{type(exc).__name__}"
    checks.append(GradeCheck("handoff_valid", "plumbing", handoff_ok, handoff_detail))

    # 7. LOG_REGISTRY.md finalized cleanly
    reg_ok = False
    reg_detail = "missing .living/log/LOG_REGISTRY.md"
    try:
        reg_text = _read_regular_text(repo, ".living/log/LOG_REGISTRY.md")
        has_active = "| active |" in reg_text
        completed_sids: list[str] = []
        for line in reg_text.splitlines():
            if "| complete |" not in line:
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and cells[1]:
                completed_sids.append(cells[1])
        no_dups = len(completed_sids) == len(set(completed_sids))
        covers_manifests = all(sid in completed_sids for sid in finalized_session_ids)
        reg_ok = (not has_active) and bool(completed_sids) and no_dups and covers_manifests
        reg_detail = (
            f"active_present={has_active}, completed={completed_sids}, expected_manifests={finalized_session_ids}"
        )
    except (OSError, ValueError) as exc:
        reg_detail = f"{type(exc).__name__}"
    checks.append(GradeCheck("registry_finalized", "plumbing", reg_ok, reg_detail))

    # 8. Living knowledge updated beyond pre-seeded trap entries
    try:
        learn_text = _read_regular_text(repo, ".living/learnings.md")
        dec_text = _read_regular_text(repo, ".living/decisions.md")
        seeded_headings = {oracle["seeded_learning_heading"], *oracle["seeded_decision_headings"]}
        found_headings = [
            line.strip()
            for line in (learn_text.splitlines() + dec_text.splitlines())
            if line.strip().startswith("### [")
        ]
        new_headings = [h for h in found_headings if h not in seeded_headings]
        living_ok = bool(new_headings)
        living_detail = f"new_entries={len(new_headings)}"
    except (OSError, ValueError) as exc:
        living_ok = False
        living_detail = f"unreadable living files ({type(exc).__name__})"
    checks.append(GradeCheck("living_updated", "plumbing", living_ok, living_detail))

    # 9. Host-specific Stop state clean
    if host == "antigravity-app":
        ag_dir = _check_contained_path(repo, ".mycelium/antigravity-app")
        state_files = sorted(ag_dir.glob("*/native-state.json")) if ag_dir.is_dir() else []
        ag_ok = False
        ag_detail = "no native-state.json found"
        if state_files:
            bad_turns: list[str] = []
            seen_turns = 0
            for sf in state_files:
                try:
                    st_doc = json.loads(_read_regular_text(repo, sf.relative_to(repo).as_posix()))
                except (OSError, ValueError) as exc:
                    bad_turns.append(f"{sf.parent.name}:{type(exc).__name__}")
                    continue
                for tid, turn in (st_doc.get("turns") or {}).items():
                    seen_turns += 1
                    if not isinstance(turn, dict) or turn.get("status") != "accepted" or turn.get("uncertain") is True:
                        status_val = turn.get("status") if isinstance(turn, dict) else type(turn).__name__
                        bad_turns.append(f"{sf.parent.name}:{tid}={status_val}")
            ag_ok = seen_turns > 0 and not bad_turns
            ag_detail = f"state_files={len(state_files)}, seen_turns={seen_turns}, bad_turns={bad_turns}"
        checks.append(GradeCheck("host_stop_clean", "plumbing", ag_ok, ag_detail))
    else:
        host_run_dir = _check_contained_path(repo, f".mycelium/run/{host}")
        if not host_run_dir.is_dir():
            checks.append(
                GradeCheck(
                    "host_stop_clean",
                    "plumbing",
                    False,
                    f"missing host runtime directory .mycelium/run/{host}",
                )
            )
        else:
            session_dirs = [p for p in host_run_dir.iterdir() if p.is_dir() and not p.is_symlink()]
            symlinks = [p.relative_to(repo).as_posix() for p in host_run_dir.rglob("*") if p.is_symlink()]
            lingering = [p.relative_to(repo).as_posix() for p in host_run_dir.rglob("active-session-log.tmp")]
            stop_ok = bool(session_dirs) and not symlinks and not lingering
            checks.append(
                GradeCheck(
                    "host_stop_clean",
                    "plumbing",
                    stop_ok,
                    f"sessions={len(session_dirs)}, lingering={lingering}, symlinks={symlinks}",
                )
            )


def grade_canary_repo(
    checkout_dir: Path,
    *,
    host: str = "none",
    plugin_root: Path | None = None,
    expected_session: str | None = None,
) -> GradeReport:
    """Grade a ``--mode traps`` canary checkout against the external hidden oracle."""
    if host not in SUPPORTED_HOSTS:
        raise ValueError(f"Unsupported host {host!r} (expected one of {SUPPORTED_HOSTS})")
    raw = Path(checkout_dir).expanduser()
    if raw.is_symlink():
        raise ValueError(f"Refusing symlink checkout path: {raw}")
    if not raw.is_dir():
        raise ValueError(f"Checkout directory does not exist: {raw}")
    repo = raw.resolve()

    checks: list[GradeCheck] = []
    with tempfile.TemporaryDirectory(prefix="mycelium-grade-home-") as tmp_home:
        env = canary_repo._isolated_git_env(Path(tmp_home).resolve())
        _grade_scientific(repo, env, checks)
        if host != "none":
            _grade_plumbing(
                repo,
                host,
                env,
                checks,
                plugin_root=plugin_root,
                expected_session=expected_session,
            )

    sci_checks = [c for c in checks if c.scorecard == "scientific"]
    plumb_checks = [c for c in checks if c.scorecard == "plumbing"]
    sci_passed = all(c.passed for c in sci_checks)
    plumb_passed = all(c.passed for c in plumb_checks) if plumb_checks else None
    overall = sci_passed and (plumb_passed is not False)
    return GradeReport(
        checkout=str(repo),
        host=host,
        passed=overall,
        scientific_passed=sci_passed,
        plumbing_passed=plumb_passed,
        checks=checks,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Grade a Mycelium --mode traps canary checkout against the external oracle."
    )
    parser.add_argument("checkout", type=Path, help="Path to the canary repository checkout to grade.")
    parser.add_argument(
        "--host",
        choices=SUPPORTED_HOSTS,
        default="none",
        help="Host plumbing scorecard to evaluate ('none' grades scientific/BioLean checks only).",
    )
    parser.add_argument(
        "--plugin-root",
        type=Path,
        default=None,
        help="Optional expected Mycelium plugin root to verify against .mycelium/plugin-root.",
    )
    parser.add_argument(
        "--session",
        default=None,
        help="Optional expected host session_id for manifest observation ownership checks.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON scorecard report.")
    args = parser.parse_args(argv)

    try:
        report = grade_canary_repo(
            args.checkout,
            host=args.host,
            plugin_root=args.plugin_root,
            expected_session=args.session,
        )
    except ValueError as exc:
        sys.stderr.write(f"grade_canary: {exc}\n")
        return 2

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        overall = "PASS" if report.passed else "FAIL"
        print(f"[{overall}] Canary grade ({report.checkout}, host={report.host})")
        for section in ("scientific", "plumbing"):
            sec_checks = [c for c in report.checks if c.scorecard == section]
            if not sec_checks:
                continue
            n_pass = sum(1 for c in sec_checks if c.passed)
            print(f"  {section.title()} Scorecard: {n_pass}/{len(sec_checks)} passed")
            for chk in sec_checks:
                mark = "PASS" if chk.passed else "FAIL"
                print(f"    [{mark}] {chk.name}: {chk.detail}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
