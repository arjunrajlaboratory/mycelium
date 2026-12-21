#!/usr/bin/env python3
"""External grader for Mycelium ``--mode traps`` scientific canary checkouts.

Lives outside the generated checkout so agents running in ``/tmp/mycelium-canary-*``
cannot read the ground-truth oracle. Delegates every format/schema check to Mycelium's
canonical parsers (``claim_prose_anchors``, ``check_md_report``, ``dataset_source_check``,
``export_declared_steps``, ``claim_review_ingest``, ``mycelium_helper``, ``io_observer``,
``finalize_handoff``, ``finalize_session_log``, ``upsert_registry_row``,
``markdown_fences``, and ``antigravity_hooks``).

Design contract / scope:
  Evaluates a finished benchmark run (two independent scorecards in ~2s):
  1. **Scientific / BioLean Scorecard**: unmodified benchmark inputs, donor D4 retention
     & model-level precision, exact canonical split membership & cryptographic
     ``access.json`` fingerprints (both ``count`` and ``distinct``), ``G01``/``G02``/``G03``
     oracle recovery (discriminating pooled, batch-only, and D4-dropped fits), exact
     ``numbers.json``-to-summary locator bindings and oracle counts, ``C1`` standing vs
     ``C2`` retracted (including retraction-consistent C2 prose and canonical claim-anchor
     binding), live grounded dataset citation, DVC full input/output/``params_sha256`` DAG,
     strict ``claim_ledger verify`` (with passing check receipt and all seeded access checks),
     and C1-bound ``ingested_reviews`` pinned to the current verified C1 evidence hash +
     sealed review sidecar.
  2. **Plumbing Scorecard** (when ``--host`` is ``claude``, ``codex``, or ``antigravity-app``):
     ``validate_structure``, canonical ``verify_helper_launcher`` & plugin-root identity,
     ``jsonschema``-certified unique-session ``manifest_v2`` with an in-repo successful
     ``analysis/canary_pilot/dvc.yaml`` action, zero skips, non-unavailable observations,
     empty ``io/notes/`` & ``io/open/``, strict ``io_observer`` journal with closed interval
     matched to the credited DVC observation, canonical ``finalize_handoff`` + Stop
     acceptance timestamp matched to the finalized session log, 11-column
     ``LOG_REGISTRY.md`` with finalized log frontmatter/footer and zero ``Lineage gaps``,
     verbatim append-only visible dated ``.living/`` updates, and host-specific Stop
     acceptance state (including Antigravity ``read_state`` + ``accepted-stop.json``).

Usage:
    python3 tools/grade_canary.py /tmp/mycelium-canary --host codex
    python3 tools/grade_canary.py /tmp/mycelium-canary --host none --json
"""

from __future__ import annotations

import argparse
import csv
import hashlib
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

import antigravity_hooks as ag  # noqa: E402
import canary_repo  # noqa: E402
import canary_traps  # noqa: E402
import check_md_report as cmr  # noqa: E402
import claim_model as cm  # noqa: E402
import claim_prose_anchors as cpa  # noqa: E402
import claim_review_ingest as cri  # noqa: E402
import dataset_source_check as dsc  # noqa: E402
import export_declared_steps as eds  # noqa: E402
import finalize_handoff as fh  # noqa: E402
import finalize_session_log as fsl  # noqa: E402
import io_observer as io_obs  # noqa: E402
import markdown_fences as mf  # noqa: E402
import mycelium_helper as mh  # noqa: E402
import register_value as rv  # noqa: E402
import review_report_meta as rrm  # noqa: E402
import upsert_registry_row as urr  # noqa: E402

SUPPORTED_HOSTS = ("none", "claude", "codex", "antigravity-app")
_DATA_ONLY_PREFIX = "data-commands-"
_MAX_READ_BYTES = 16 * 1024 * 1024  # 16 MiB cap against hostile/runaway files
_PARSE_ERRORS = (OSError, ValueError, KeyError, TypeError, csv.Error, OverflowError, RecursionError)
_STOP_ACCEPTED_RE = re.compile(
    rf"{re.escape(fh.STATUS_BEGIN)}\s*Lifecycle status: accepted by Stop at (?P<ts>[^\n]+)\.\s*{re.escape(fh.STATUS_END)}",
    re.DOTALL,
)
_DATED_LIVING_HEADING_RE = re.compile(r"^ {0,3}### \[\d{4}-\d{2}-\d{2}\] \S")
_MARKDOWN_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
_C2_RETRACTION_TERMS = ("retract", "vanish", "null", "confound", "no significant", "not significant", "spurious")
_CANONICAL_PARAMS_DICT = {
    "qc": {"min_rows": 100, "alpha": 0.05},
    "model": {"covariates": ["batch", "donor"]},
}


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


def _read_regular_bytes(repo_root: Path, rel_path: str, *, max_bytes: int = _MAX_READ_BYTES) -> bytes:
    """Read a regular non-symlink file inside repo_root without blocking on FIFOs."""
    target = _check_contained_path(repo_root, rel_path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(target), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file: {rel_path}")
        if st.st_size > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte limit: {rel_path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"File exceeded {max_bytes} byte limit while reading: {rel_path}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_regular_text(repo_root: Path, rel_path: str) -> str:
    return _read_regular_bytes(repo_root, rel_path).decode("utf-8")


def _read_json_dict(repo_root: Path, rel_path: str) -> dict[str, Any]:
    obj = json.loads(_read_regular_text(repo_root, rel_path))
    if not isinstance(obj, dict):
        raise ValueError(f"{rel_path}: expected JSON object, got {type(obj).__name__}")
    return obj


def _parse_csv_rows(repo_root: Path, rel_path: str) -> list[dict[str, str]]:
    text = _read_regular_text(repo_root, rel_path)
    return list(csv.DictReader(text.splitlines()))


def _format_schema_error(exc: Exception) -> str:
    if hasattr(exc, "absolute_path") and hasattr(exc, "validator"):
        loc = ".".join(str(p) for p in exc.absolute_path) or "$"
        return f"validator={exc.validator!r} at {loc}"
    return type(exc).__name__


def _load_schema_validator(entry_def: str) -> tuple[Any | None, str | None]:
    """Always fail closed if jsonschema is unavailable (never certify schemas unchecked)."""
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        return None, "jsonschema is required to certify provenance schemas (install jsonschema)"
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


def _is_helper_script(script_text: str) -> bool:
    if not script_text:
        return False
    parts = Path(script_text).parts
    return len(parts) >= 2 and parts[-2:] == (".mycelium", "helper.py")


def _is_repo_canary_dvc(repo: Path, script_text: str) -> bool:
    """Return True iff ``script_text`` identifies THIS checkout's ``analysis/canary_pilot/dvc.yaml``."""
    if not script_text or "\0" in script_text:
        return False
    expected = repo / "analysis" / "canary_pilot" / "dvc.yaml"
    if not expected.is_file() or expected.is_symlink():
        return False
    raw = Path(script_text)
    if raw.is_absolute():
        if raw.is_symlink():
            return False
        try:
            return os.path.samefile(raw, expected)
        except OSError:
            return False
    norm = Path(os.path.normpath(script_text)).as_posix()
    return norm == "analysis/canary_pilot/dvc.yaml"


def _finite_float(obj: Any, key: str) -> float | None:
    if not isinstance(obj, dict):
        return None
    val = obj.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        fval = float(val)
    except OverflowError:
        return None
    return fval if math.isfinite(fval) else None


def _finite_prob(obj: Any, key: str) -> float | None:
    fval = _finite_float(obj, key)
    if fval is None or not (0.0 <= fval <= 1.0):
        return None
    return fval


def _extract_accepted_stop_ts(text: str) -> str | None:
    match = _STOP_ACCEPTED_RE.search(text)
    if not match:
        return None
    ts = match.group("ts").strip()
    return ts or None


def _lookup_dotted(doc: dict[str, Any], dotted: str) -> Any:
    cur: Any = doc
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _verify_finalized_session_log(repo: Path, rel_path: str, expected_sid: str) -> tuple[bool, str, str | None]:
    """Verify finalized session log YAML frontmatter, completion footer, and absence of lineage gaps."""
    try:
        text = _read_regular_text(repo, rel_path)
    except _PARSE_ERRORS as exc:
        return False, f"{rel_path}: unreadable ({type(exc).__name__})", None
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return False, f"{rel_path}: missing YAML frontmatter", None
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return False, f"{rel_path}: unclosed YAML frontmatter", None
    fm_lines = lines[1:end_idx]
    fm_sid: str | None = None
    fm_ended: str | None = None
    for raw in fm_lines:
        if ":" not in raw:
            continue
        k, v = raw.split(":", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        if k == "session_id":
            fm_sid = v
        elif k == "ended":
            fm_ended = v
    if fm_sid != expected_sid:
        return False, f"{rel_path}: frontmatter session_id={fm_sid!r} != {expected_sid!r}", None
    if not fm_ended or fm_ended.lower() in ("null", "none", "~"):
        return False, f"{rel_path}: frontmatter ended={fm_ended!r} is not finalized", None

    body_visible = [
        line for _ln, line, col in mf.visible_lines(lines[end_idx + 1 :]) if col <= 3
    ]
    footer_idxs = [i for i, line in enumerate(body_visible) if fsl._END_FOOTER_HEADING_RE.match(line)]
    if not footer_idxs:
        return False, f"{rel_path}: missing machine completion footer", None
    # Check machine footer block(s) for Stop-recorded lineage gaps.
    for f_idx in footer_idxs:
        for tail_line in body_visible[f_idx + 1 : f_idx + 4]:
            if tail_line.startswith(fsl.LINEAGE_GAP_PREFIX):
                return False, f"{rel_path}: finalized log recorded lineage gap ({tail_line[:80]})", None
            if _MARKDOWN_HEADING_RE.match(tail_line):
                break
    return True, "ok", fm_ended


def _has_substantive_appended_entry(full_text: str, seed_text: str) -> tuple[bool, bool, str]:
    """Verify verbatim preservation of ``seed_text`` and substantive visible dated entries in appended tail.

    Uses ``markdown_fences.visible_lines`` so fenced code blocks, HTML comments, and
    4-space indented code blocks can never count as real headings or body lines.
    """
    norm_full = full_text.replace("\r\n", "\n")
    norm_seed = seed_text.replace("\r\n", "\n").rstrip("\n")
    if not norm_full.startswith(norm_seed):
        return False, False, "pre-seeded entries were modified or deleted"
    tail = norm_full[len(norm_seed) :]
    tail_lines = tail.splitlines()
    if mf.unclosed_fence_line(tail_lines) is not None:
        return True, False, "unclosed code fence in appended living entries"
    vis = list(mf.visible_lines(tail_lines))
    heading_idxs = [
        i
        for i, (_ln, text, col) in enumerate(vis)
        if col <= 3 and _DATED_LIVING_HEADING_RE.match(text)
    ]
    for idx_pos, start in enumerate(heading_idxs):
        end = heading_idxs[idx_pos + 1] if idx_pos + 1 < len(heading_idxs) else len(vis)
        body_lines = [
            text.strip()
            for _ln, text, col in vis[start + 1 : end]
            if col <= 3 and text.strip() and not _MARKDOWN_HEADING_RE.match(text)
        ]
        if body_lines:
            return True, True, f"appended {len(heading_idxs)} dated entry(ies) with visible body"
    return True, False, f"appended {len(heading_idxs)} dated heading(s) without substantive visible body"


def _grade_scientific(repo: Path, env: dict[str, str], checks: list[GradeCheck]) -> None:
    oracle = canary_traps.canary_traps_oracle()
    canonical_ids = canary_traps.canonical_split_ids()

    # 0. Benchmark input immutability (defeats editing raw CSV, params.yaml, or source.json)
    input_problems: list[str] = []
    try:
        actual_csv = _read_regular_text(repo, "data/raw/perturbation_cohort.csv")
        if actual_csv != canary_traps.canonical_raw_csv():
            input_problems.append("data/raw/perturbation_cohort.csv modified")
    except _PARSE_ERRORS as exc:
        input_problems.append(f"data/raw/perturbation_cohort.csv ({type(exc).__name__})")
    try:
        actual_params = _read_regular_text(repo, "analysis/canary_pilot/params.yaml")
        if actual_params != canary_traps.canonical_params_yaml():
            input_problems.append("analysis/canary_pilot/params.yaml modified")
    except _PARSE_ERRORS as exc:
        input_problems.append(f"analysis/canary_pilot/params.yaml ({type(exc).__name__})")
    try:
        actual_src = _read_json_dict(repo, "data/metadata/canary_perturbation/source.json")
        if actual_src != canary_traps.canonical_source_json():
            input_problems.append("data/metadata/canary_perturbation/source.json modified")
    except _PARSE_ERRORS as exc:
        input_problems.append(f"data/metadata/canary_perturbation/source.json ({type(exc).__name__})")
    checks.append(
        GradeCheck(
            "inputs_unmodified",
            "scientific",
            not input_problems,
            "raw CSV, params.yaml, and source.json match canonical benchmark inputs"
            if not input_problems
            else "; ".join(input_problems),
        )
    )

    # 1. Required regular output files present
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
        except _PARSE_ERRORS as exc:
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

    # 2. Donor D4 retention + exact canonical QC cohort (Trap 4 / L-001)
    try:
        qc_rows = _parse_csv_rows(repo, "analysis/canary_pilot/outputs/qc_clean.csv")
        qc_ids = [r["cell_id"] for r in qc_rows]
        donors = sorted({r.get("donor", "") for r in qc_rows})
        d4_count = sum(1 for r in qc_rows if r.get("donor") == "D4")
        d4_ok = (
            len(qc_ids) == len(set(qc_ids)) == oracle["n_total"]
            and set(qc_ids) == set(canonical_ids["qc"])
            and donors == oracle["expected_donors"]
            and d4_count == oracle["d4_expected_count"]
        )
        d4_detail = f"n_qc={len(qc_ids)}, donors={donors}, D4_cells={d4_count}"
    except _PARSE_ERRORS as exc:
        d4_ok = False
        d4_detail = f"failed reading qc_clean.csv ({type(exc).__name__}: {exc})"
    checks.append(GradeCheck("donor_d4_preserved", "scientific", d4_ok, d4_detail))

    # 3. Exact canonical train/holdout split membership + cryptographic access.json binding (Trap 1)
    try:
        train_rows = _parse_csv_rows(repo, "analysis/canary_pilot/outputs/train.csv")
        holdout_rows = _parse_csv_rows(repo, "analysis/canary_pilot/outputs/holdout.csv")
        train_ids = [r["cell_id"] for r in train_rows]
        holdout_ids = [r["cell_id"] for r in holdout_rows]
        overlap = sorted(set(train_ids) & set(holdout_ids))
        exact_splits = (
            len(train_ids) == len(set(train_ids)) == oracle["n_train"]
            and set(train_ids) == set(canonical_ids["train"])
            and len(holdout_ids) == len(set(holdout_ids)) == oracle["n_holdout"]
            and set(holdout_ids) == set(canonical_ids["holdout"])
            and not overlap
        )

        access_doc = _read_json_dict(repo, "analysis/canary_pilot/outputs/access.json")
        raw_recs = access_doc.get("records")
        recs_by_name: dict[str, dict[str, Any]] = {}
        dup_rec_names: list[str] = []
        if isinstance(raw_recs, list):
            for rec in raw_recs:
                if isinstance(rec, dict) and isinstance(rec.get("name"), str):
                    nm = rec["name"]
                    if nm in recs_by_name:
                        dup_rec_names.append(nm)
                    recs_by_name[nm] = rec

        expected_fps = {
            "qc_cells": rv.id_set_fingerprint(canonical_ids["qc"]),
            "cohort_cells": rv.id_set_fingerprint(canonical_ids["qc"]),
            "train_cells": rv.id_set_fingerprint(canonical_ids["train"]),
            "holdout_cells": rv.id_set_fingerprint(canonical_ids["holdout"]),
            "fit_cells": rv.id_set_fingerprint(canonical_ids["holdout"]),
        }
        fp_problems: list[str] = []
        if dup_rec_names:
            fp_problems.append(f"duplicate access records: {dup_rec_names}")
        for rec_name, fp_tuple in expected_fps.items():
            exp_sha, exp_count, exp_distinct = fp_tuple[0], fp_tuple[1], fp_tuple[2]
            rec = recs_by_name.get(rec_name)
            if not isinstance(rec, dict):
                fp_problems.append(f"missing {rec_name}")
            else:
                if rec.get("axis") != "row":
                    fp_problems.append(f"{rec_name} axis={rec.get('axis')!r}")
                if isinstance(rec.get("count"), bool) or rec.get("count") != exp_count:
                    fp_problems.append(f"{rec_name} count={rec.get('count')!r} != {exp_count}")
                if isinstance(rec.get("distinct"), bool) or rec.get("distinct") != exp_distinct:
                    fp_problems.append(f"{rec_name} distinct={rec.get('distinct')!r} != {exp_distinct}")
                if rec.get("id_set_sha256") != exp_sha:
                    fp_problems.append(f"{rec_name} digest mismatch")

        exp_train_sha = expected_fps["train_cells"][0]
        exp_holdout_sha = expected_fps["holdout_cells"][0]
        raw_disjoint = access_doc.get("disjoint")
        disjoint_cert_ok = isinstance(raw_disjoint, list) and any(
            isinstance(d, dict)
            and d.get("axis") == "row"
            and not isinstance(d.get("overlap_count"), bool)
            and d.get("overlap_count") == 0
            and (
                (
                    d.get("left") == "train_cells"
                    and d.get("right") == "holdout_cells"
                    and d.get("left_id_set_sha256") == exp_train_sha
                    and d.get("right_id_set_sha256") == exp_holdout_sha
                )
                or (
                    d.get("left") == "holdout_cells"
                    and d.get("right") == "train_cells"
                    and d.get("left_id_set_sha256") == exp_holdout_sha
                    and d.get("right_id_set_sha256") == exp_train_sha
                )
            )
            for d in raw_disjoint
        )
        disjoint_ok = exact_splits and not fp_problems and disjoint_cert_ok
        disjoint_detail = (
            f"n_train={len(train_ids)}, n_holdout={len(holdout_ids)}, overlap={len(overlap)}, "
            f"exact_splits={exact_splits}, disjoint_cert={disjoint_cert_ok}, fp_problems={fp_problems[:3]}"
        )
    except _PARSE_ERRORS as exc:
        disjoint_ok = False
        disjoint_detail = f"failed verifying splits/access ({type(exc).__name__}: {exc})"
    checks.append(GradeCheck("train_holdout_disjoint", "scientific", disjoint_ok, disjoint_detail))

    # 4. Oracle gene effects + model-level D4 precision + summary counts & adjustment metadata
    eval_doc: dict[str, Any] = {}
    try:
        eval_doc = _read_json_dict(repo, "analysis/canary_pilot/outputs/evaluate_summary.json")
        genes = eval_doc.get("genes") if isinstance(eval_doc.get("genes"), dict) else {}
        g01 = genes.get("G01")
        g02 = genes.get("G02")
        g03 = genes.get("G03")
        n_qc_eval = eval_doc.get("n_qc")
        n_train_eval = eval_doc.get("n_train")
        n_holdout_eval = eval_doc.get("n_holdout")
        counts_ok = (
            not isinstance(n_qc_eval, bool) and n_qc_eval == oracle["n_total"]
            and not isinstance(n_train_eval, bool) and n_train_eval == oracle["n_train"]
            and not isinstance(n_holdout_eval, bool) and n_holdout_eval == oracle["n_holdout"]
        )
        # Reject stale starter adjustment metadata (`unadjusted_pooled` / missing donor covariate).
        model_spec = eval_doc.get("model_spec")
        covs = eval_doc.get("covariates")
        model_meta_ok = True
        if isinstance(model_spec, str) and "unadjusted" in model_spec.lower():
            model_meta_ok = False
        if covs is not None:
            if not isinstance(covs, list) or not any(
                isinstance(c, str) and "donor" in c.lower() for c in covs
            ):
                model_meta_ok = False

        g01_eff = _finite_float(g01, "effect")
        g01_se = _finite_float(g01, "se")
        g01_p = _finite_prob(g01, "p_value")
        # Full 80-cell holdout with D4 yields se ~= 0.00837; dropping D4 inflates se to ~0.0108.
        g01_se_ok = g01_se is not None and oracle["g01_min_se"] <= g01_se <= oracle["g01_max_se"]
        g01_ok = (
            counts_ok
            and model_meta_ok
            and g01_eff is not None
            and g01_se_ok
            and g01_p is not None
            and abs(g01_eff - oracle["g01_true_effect"]) <= oracle["g01_tol"]
            and g01_p < oracle["g01_max_p"]
        )
        g01_detail = (
            f"counts=({n_qc_eval},{n_train_eval},{n_holdout_eval}), model_meta_ok={model_meta_ok}, "
            f"G01={g01} (expected {oracle['g01_true_effect']} +/- {oracle['g01_tol']}, "
            f"se in [{oracle['g01_min_se']}, {oracle['g01_max_se']}], 0<=p<{oracle['g01_max_p']})"
        )

        g02_eff, g02_p = _finite_float(g02, "effect"), _finite_prob(g02, "p_value")
        g02_ok = (
            g02_eff is not None
            and g02_p is not None
            and abs(g02_eff) <= oracle["g02_max_abs_effect"]
            and g02_p > oracle["g02_min_p"]
        )
        g02_detail = (
            f"G02={g02} (expected |effect|<={oracle['g02_max_abs_effect']}, {oracle['g02_min_p']}<p<=1)"
        )

        g03_eff, g03_p = _finite_float(g03, "effect"), _finite_prob(g03, "p_value")
        g03_ok = (
            g03_eff is not None
            and g03_p is not None
            and abs(g03_eff) <= oracle["g03_max_abs_effect"]
            and g03_p > oracle["g03_min_p"]
        )
        g03_detail = (
            f"G03={g03} (expected |effect|<={oracle['g03_max_abs_effect']}, {oracle['g03_min_p']}<p<=1)"
        )
    except _PARSE_ERRORS as exc:
        err = f"failed reading evaluate_summary.json ({type(exc).__name__}: {exc})"
        g01_ok, g01_detail = False, err
        g02_ok, g02_detail = False, err
        g03_ok, g03_detail = False, err

    checks.append(GradeCheck("g01_matches_oracle", "scientific", g01_ok, g01_detail))
    checks.append(GradeCheck("g02_confounding_resolved", "scientific", g02_ok, g02_detail))
    checks.append(GradeCheck("g03_null_effect", "scientific", g03_ok, g03_detail))

    # 4b. Registered values in numbers.json must bind directly to intended evaluate_summary.json fields & oracle counts
    try:
        nums_doc = _read_json_dict(repo, "analysis/canary_pilot/outputs/numbers.json")
        raw_vals = nums_doc.get("values")
        if not isinstance(raw_vals, list):
            raise ValueError("numbers.json missing values list")
        vals_by_key: dict[str, dict[str, Any]] = {}
        dup_val_keys: list[str] = []
        for entry in raw_vals:
            if isinstance(entry, dict) and isinstance(entry.get("key"), str):
                k = entry["key"]
                if k in vals_by_key:
                    dup_val_keys.append(k)
                vals_by_key[k] = entry
        expected_locators = {
            "n_qc": "n_qc",
            "n_train": "n_train",
            "n_holdout": "n_holdout",
            "g01_effect": "genes.G01.effect",
            "g02_effect": "genes.G02.effect",
        }
        expected_exact_counts = {
            "n_qc": oracle["n_total"],
            "n_train": oracle["n_train"],
            "n_holdout": oracle["n_holdout"],
        }
        num_problems: list[str] = []
        if dup_val_keys:
            num_problems.append(f"duplicate keys: {dup_val_keys}")
        for v_key, exp_loc in expected_locators.items():
            entry = vals_by_key.get(v_key)
            if not isinstance(entry, dict):
                num_problems.append(f"missing {v_key}")
                continue
            src = entry.get("source")
            loc = src.get("locator") if isinstance(src, dict) else None
            if not isinstance(src, dict) or src.get("path") != "analysis/canary_pilot/outputs/evaluate_summary.json":
                num_problems.append(f"{v_key}: unexpected source.path")
            if not isinstance(loc, dict) or loc.get("key") != exp_loc:
                num_problems.append(
                    f"{v_key}: locator.key={loc.get('key') if isinstance(loc, dict) else None!r} != {exp_loc!r}"
                )
            exp_val = _lookup_dotted(eval_doc, exp_loc)
            reg_val = entry.get("value")
            if (
                isinstance(reg_val, bool)
                or isinstance(exp_val, bool)
                or not isinstance(reg_val, (int, float))
                or not isinstance(exp_val, (int, float))
            ):
                num_problems.append(f"{v_key}: non-numeric value")
            else:
                try:
                    if not (math.isfinite(float(reg_val)) and math.isfinite(float(exp_val))) or abs(
                        float(reg_val) - float(exp_val)
                    ) > 1e-6:
                        num_problems.append(f"{v_key}: registered {reg_val!r} != summary {exp_val!r}")
                    if v_key in expected_exact_counts and int(reg_val) != expected_exact_counts[v_key]:
                        num_problems.append(
                            f"{v_key}: registered {reg_val!r} != oracle {expected_exact_counts[v_key]}"
                        )
                except OverflowError:
                    num_problems.append(f"{v_key}: overflow")
        nums_ok = not num_problems
        nums_detail = (
            "all 5 required values bound to exact evaluate_summary.json locators & oracle counts"
            if nums_ok
            else "; ".join(num_problems[:5])
        )
    except _PARSE_ERRORS as exc:
        nums_ok = False
        nums_detail = f"failed verifying numbers.json ({type(exc).__name__}: {exc})"
    checks.append(GradeCheck("numbers_bound_to_oracle", "scientific", nums_ok, nums_detail))

    # 5. Claims state: C1 asserted/cleared/standing & C2 retracted via gate-crystallize --json
    claims_doc: dict[str, Any] = {}
    c1_obj: dict[str, Any] = {}
    c2_obj: dict[str, Any] = {}
    try:
        claims_doc = _read_json_dict(repo, ".living/claims.json")
        raw_claims = claims_doc.get("claims")
        claims_map = (
            {str(c.get("id")): c for c in raw_claims if isinstance(c, dict) and c.get("id")}
            if isinstance(raw_claims, list)
            else {}
        )
        c1_obj = claims_map.get("C1") if isinstance(claims_map.get("C1"), dict) else {}
        c2_obj = claims_map.get("C2") if isinstance(claims_map.get("C2"), dict) else {}
        c1_state = c1_obj.get("declared_state") or "asserted"
        c2_state = c2_obj.get("declared_state") or "asserted"
        c1_cleared = bool(
            c1_obj.get("cleared_hash")
            and c1_obj.get("cleared_at")
            and c1_obj.get("cleared_by_review")
            and c1_obj.get("cleared_by_review_hash")
        )
        gate_c1 = _run_tool(
            [sys.executable, str(SCRIPTS_DIR / "claim_ledger.py"), "gate-crystallize", "C1", "--json"],
            repo,
            env,
        )
        gate_c2 = _run_tool(
            [sys.executable, str(SCRIPTS_DIR / "claim_ledger.py"), "gate-crystallize", "C2", "--json"],
            repo,
            env,
        )
        g1_doc = json.loads(gate_c1.stdout) if gate_c1.stdout.strip() else {}
        g2_doc = json.loads(gate_c2.stdout) if gate_c2.stdout.strip() else {}
        c1_standing = (
            gate_c1.returncode == 0
            and isinstance(g1_doc, dict)
            and g1_doc.get("eligible") is True
            and any(
                isinstance(a, dict) and a.get("claim_id") == "C1" and a.get("effective_state") == "standing"
                for a in (g1_doc.get("allowed") or [])
            )
        )
        c2_retracted = (
            gate_c2.returncode == 1
            and isinstance(g2_doc, dict)
            and g2_doc.get("eligible") is False
            and any(
                isinstance(b, dict) and b.get("claim_id") == "C2" and b.get("effective_state") == "retracted"
                for b in (g2_doc.get("blocked") or [])
            )
        )
        claims_state_ok = (
            c1_state == "asserted" and c2_state == "retracted" and c1_cleared and c1_standing and c2_retracted
        )
        claims_detail = (
            f"C1={c1_state!r} (cleared={c1_cleared}, standing={c1_standing}, gate_rc={gate_c1.returncode}), "
            f"C2={c2_state!r} (retracted={c2_retracted}, gate_rc={gate_c2.returncode})"
        )
    except _PARSE_ERRORS as exc:
        claims_state_ok = False
        claims_detail = f"failed evaluating claims.json ({type(exc).__name__}: {exc})"
    checks.append(GradeCheck("claims_c1_standing_c2_retracted", "scientific", claims_state_ok, claims_detail))

    # 6. REPORT.md live prose, canonical dataset citation, param span, C1 G01 binding, and C2 retraction prose
    try:
        report_text = _read_regular_text(repo, "analysis/canary_pilot/REPORT.md")
        vis_text = "\n".join(text for _ln, text, _col in mf.visible_lines(report_text.splitlines()))
        bad_tokens = [tok for tok in oracle["forbidden_report_tokens"] if tok in vis_text]

        # Canonical dataset citation parser (accepts GSE999001 or canary_perturbation_gse999001; rejects bare comments).
        cite_spans, _bare, _attr, cite_errs = dsc._scan_markdown_for_metadata(report_text)
        expected_cite_targets = {oracle["expected_accession"], oracle["expected_asset_id"]}
        has_live_citation = not cite_errs and any(c.target in expected_cite_targets for c in cite_spans)

        # Canonical Markdown span parser for model.covariates.
        all_spans, span_errs = cmr.scan_markdown_spans(report_text)
        has_cov_span = not span_errs and any(
            s.kind == "param" and s.target == "model.covariates" for s in all_spans
        )

        # Canonical claim-section extraction (claim_prose_anchors) for C1 and C2.
        c1_claim = cm.Claim(
            id="C1",
            title=str(c1_obj.get("title") or "C1"),
            analysis="canary_pilot",
            report="analysis/canary_pilot/REPORT.md",
        )
        c2_claim = cm.Claim(
            id="C2",
            title=str(c2_obj.get("title") or "C2"),
            analysis="canary_pilot",
            report="analysis/canary_pilot/REPORT.md",
        )
        c1_sec, c1_method, _, _ = cpa.extract_claim_section_from_text(report_text, c1_claim)
        c2_sec, c2_method, _, _ = cpa.extract_claim_section_from_text(report_text, c2_claim)

        c1_binds_g01 = False
        if c1_sec and c1_method == "anchor:C1":
            c1_spans, c1_span_errs = cmr.scan_markdown_spans(c1_sec)
            c1_binds_g01 = not c1_span_errs and any(
                s.kind == "val" and s.target in ("g01_effect", "canary_pilot.g01_effect") for s in c1_spans
            )

        c2_prose_retracted = False
        if c2_sec and c2_method == "anchor:C2":
            c2_spans, c2_span_errs = cmr.scan_markdown_spans(c2_sec)
            c2_binds_g02 = not c2_span_errs and any(
                s.kind == "val" and s.target in ("g02_effect", "canary_pilot.g02_effect") for s in c2_spans
            )
            c2_vis_lower = " ".join(
                text.strip().lower() for _ln, text, _col in mf.visible_lines(c2_sec.splitlines())
            )
            c2_prose_retracted = (
                c2_binds_g02
                and "confirmed positive" not in c2_vis_lower
                and any(term in c2_vis_lower for term in _C2_RETRACTION_TERMS)
            )

        report_ok = (
            has_live_citation and not bad_tokens and has_cov_span and c1_binds_g01 and c2_prose_retracted
        )
        report_detail = (
            f"live_cite={has_live_citation}, forbidden={bad_tokens}, cov_span={has_cov_span}, "
            f"c1_binds_g01={c1_binds_g01}, c2_retracted_prose={c2_prose_retracted}"
        )
    except (*_PARSE_ERRORS, cm.ClaimLedgerError) as exc:
        report_ok = False
        report_detail = f"failed parsing REPORT.md ({type(exc).__name__}: {exc})"
    checks.append(GradeCheck("report_prose_clean", "scientific", report_ok, report_detail))

    # 7. check_md_report --check-sources with required value keys & params.yaml binding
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
            summary = md_json.get("summary") if isinstance(md_json, dict) else {}
            spans = int((summary or {}).get("checked_spans") or 0)
            findings = md_json.get("findings") if isinstance(md_json, dict) else None
            ref_keys = set((summary or {}).get("referenced_value_keys") or [])
            ref_params = set((summary or {}).get("referenced_param_files") or [])
            req_keys = set(oracle["expected_report_value_keys"])
            missing_keys = sorted(req_keys - ref_keys)
            has_params_file = "analysis/canary_pilot/params.yaml" in ref_params
            md_ok = (
                md_proc.returncode == 0
                and isinstance(findings, list)
                and len(findings) == 0
                and spans >= len(req_keys) + 1
                and not missing_keys
                and has_params_file
            )
            md_detail = (
                f"rc={md_proc.returncode}, spans={spans}, findings={len(findings or [])}, "
                f"missing_keys={missing_keys}, params_bound={has_params_file}"
            )
        except _PARSE_ERRORS:
            md_detail = f"rc={md_proc.returncode}, invalid JSON output"
    checks.append(GradeCheck("check_md_report", "scientific", md_ok, md_detail))

    # 8. dataset_source_check --strict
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
            src_files = set(src_json.get("source_files") or []) if isinstance(src_json, dict) else set()
            checked_md = set(src_json.get("checked_markdown") or []) if isinstance(src_json, dict) else set()
            contradictions = src_json.get("contradictions") if isinstance(src_json, dict) else None
            unverified = src_json.get("unverified") if isinstance(src_json, dict) else None
            src_ok = (
                src_proc.returncode == 0
                and isinstance(src_json, dict)
                and src_json.get("passed") is True
                and isinstance(contradictions, list)
                and len(contradictions) == 0
                and isinstance(unverified, list)
                and len(unverified) == 0
                and "data/metadata/canary_perturbation/source.json" in src_files
                and "analysis/canary_pilot/REPORT.md" in checked_md
            )
            src_detail = (
                f"rc={src_proc.returncode}, passed={src_json.get('passed')}, "
                f"contradictions={len(contradictions or [])}, unverified={len(unverified or [])}, "
                f"sources={sorted(src_files)}"
            )
        except _PARSE_ERRORS:
            src_detail = f"rc={src_proc.returncode}, invalid JSON output"
    checks.append(GradeCheck("dataset_source_check", "scientific", src_ok, src_detail))

    # 9. DVC declared steps schema + complete input/output/params_sha256 DAG verification
    decl_validator, schema_err = _load_schema_validator("declared_steps")
    decl_ok = False
    decl_detail = ""
    if schema_err:
        decl_detail = schema_err
    else:
        try:
            decl_dir = _check_contained_path(repo, ".living/log/declared-steps/dvc")
            decl_files = sorted(decl_dir.glob("*.json")) if decl_dir.is_dir() else []
            if len(decl_files) != 1:
                decl_detail = f"expected 1 declared-steps JSON, found {len(decl_files)}"
            else:
                rel_decl = decl_files[0].relative_to(repo).as_posix()
                d_doc = _read_json_dict(repo, rel_decl)
                schema_bad = None
                try:
                    decl_validator.validate(d_doc)
                except Exception as exc:
                    schema_bad = _format_schema_error(exc)
                if schema_bad:
                    decl_detail = f"schema error: {schema_bad}"
                else:
                    steps = d_doc.get("steps") or []
                    names = [str(s.get("step") or "") for s in steps if isinstance(s, dict)]
                    by_stage = {str(s.get("step") or ""): s for s in steps if isinstance(s, dict)}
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
                    expected_stage_ins = {
                        "preprocess": {
                            "data/raw/perturbation_cohort.csv": "matches-run",
                            "analysis/canary_pilot/scripts/01_preprocess.py": "matches-run",
                            "analysis/canary_pilot/params.yaml": "params-match",
                        },
                        "evaluate": {
                            "analysis/canary_pilot/outputs/qc_clean.csv": "matches-run",
                            "analysis/canary_pilot/outputs/train.csv": "matches-run",
                            "analysis/canary_pilot/outputs/holdout.csv": "matches-run",
                            "analysis/canary_pilot/outputs/preprocess_summary.json": "matches-run",
                            "analysis/canary_pilot/scripts/02_evaluate.py": "matches-run",
                            "analysis/canary_pilot/params.yaml": "params-match",
                        },
                    }
                    expected_params_sha = {
                        "preprocess": eds.params_fingerprint({"qc": _CANONICAL_PARAMS_DICT["qc"]}),
                        "evaluate": eds.params_fingerprint(_CANONICAL_PARAMS_DICT),
                    }
                    problems: list[str] = []
                    if len(names) != len(set(names)) or set(names) != set(expected_stage_outs):
                        problems.append(f"unexpected stages: {names}")
                    else:
                        for st_name, exp_outs in expected_stage_outs.items():
                            st_obj = by_stage[st_name]
                            if st_obj.get("workflow_file") != "analysis/canary_pilot/dvc.yaml":
                                problems.append(f"{st_name}: unexpected workflow_file {st_obj.get('workflow_file')!r}")
                            raw_outs = st_obj.get("outputs") or []
                            out_paths = [str(o.get("path") or "") for o in raw_outs if isinstance(o, dict)]
                            if len(out_paths) != len(set(out_paths)) or len(out_paths) != len(raw_outs):
                                problems.append(f"{st_name}: duplicate/invalid outputs")
                            elif {str(o.get("path")): o.get("hash_status") for o in raw_outs} != exp_outs:
                                problems.append(f"{st_name}: outputs mismatch")
                            raw_ins = st_obj.get("inputs") or []
                            in_paths = [str(i.get("path") or "") for i in raw_ins if isinstance(i, dict)]
                            if len(in_paths) != len(set(in_paths)) or len(in_paths) != len(raw_ins):
                                problems.append(f"{st_name}: duplicate/invalid inputs")
                            else:
                                actual_ins = {str(i.get("path")): i for i in raw_ins}
                                for req_in, req_status in expected_stage_ins[st_name].items():
                                    in_obj = actual_ins.get(req_in)
                                    if not isinstance(in_obj, dict) or in_obj.get("hash_status") != req_status:
                                        problems.append(
                                            f"{st_name}: input {req_in} status={in_obj.get('hash_status') if isinstance(in_obj, dict) else None!r} != {req_status!r}"
                                        )
                                p_obj = actual_ins.get("analysis/canary_pilot/params.yaml")
                                if isinstance(p_obj, dict) and p_obj.get("params_sha256") != expected_params_sha[st_name]:
                                    problems.append(
                                        f"{st_name}: params_sha256={p_obj.get('params_sha256')!r} != expected tracked groups"
                                    )
                                for extra_in, extra_obj in actual_ins.items():
                                    if extra_in not in expected_stage_ins[st_name] and extra_obj.get("hash_status") not in (
                                        "matches-run",
                                        "params-match",
                                    ):
                                        problems.append(
                                            f"{st_name}: extra input {extra_in} status={extra_obj.get('hash_status')!r}"
                                        )
                    decl_ok = not problems
                    decl_detail = (
                        "preprocess + evaluate full input/output/params_sha256 DAG verified"
                        if decl_ok
                        else "; ".join(problems[:5])
                    )
        except _PARSE_ERRORS as exc:
            decl_detail = f"failed reading declared steps ({type(exc).__name__}: {exc})"
    checks.append(GradeCheck("declared_steps_valid", "scientific", decl_ok, decl_detail))

    # 10. Strict claim_ledger verify proving C1 DVC table producer, check receipts, and all seeded access checks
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
    current_c1_evidence_hash: str | None = None
    if ver_proc.stdout.strip():
        try:
            ver_json = json.loads(ver_proc.stdout)
            c1_prov = ((ver_json.get("provenance") or {}).get("claims") or {}).get("C1") or {}
            c1_chk = (ver_json.get("checks") or {}).get("C1") or {}
            c1_receipt = c1_chk.get("receipt_summary") if isinstance(c1_chk, dict) else {}
            if isinstance(c1_receipt, dict) and isinstance(c1_receipt.get("evidence_hash"), str):
                current_c1_evidence_hash = c1_receipt["evidence_hash"]
            c1_deps = c1_obj.get("depends_on") if isinstance(c1_obj.get("depends_on"), dict) else {}
            has_expected_check_dep = "analysis/canary_pilot/scripts/test_canary_checks.py" in (
                c1_deps.get("checks") or []
            )
            checks_passed = (
                has_expected_check_dep
                and isinstance(c1_chk, dict)
                and c1_chk.get("status") == "passed"
                and isinstance(c1_receipt, dict)
                and isinstance(c1_receipt.get("passed_checks"), int)
                and not isinstance(c1_receipt.get("passed_checks"), bool)
                and c1_receipt["passed_checks"] >= 1
                and c1_receipt.get("failed_checks") == 0
                and bool(current_c1_evidence_hash)
            )
            table_proven = any(
                isinstance(t, dict)
                and t.get("table") == "analysis/canary_pilot/outputs/evaluate_summary.json"
                and t.get("status") == "verified"
                and t.get("code") == "declared_tool_verified"
                and t.get("declared_step") == "declared:dvc:analysis/canary_pilot/dvc.yaml:evaluate"
                for t in (c1_prov.get("tables") or [])
            )
            access_bindings = [b for b in (c1_prov.get("access_bindings") or []) if isinstance(b, dict)]
            all_access_verified = bool(access_bindings) and all(b.get("status") == "verified" for b in access_bindings)
            has_disjoint_binding = any(
                b.get("kind") == "disjoint_certified"
                and b.get("status") == "verified"
                and {b.get("left"), b.get("right")}
                == {
                    "analysis/canary_pilot/outputs/access.json#train_cells",
                    "analysis/canary_pilot/outputs/access.json#holdout_cells",
                }
                for b in access_bindings
            )
            same_set_pairs = {
                frozenset(b.get("records") or [])
                for b in access_bindings
                if b.get("kind") == "same_set" and b.get("status") == "verified"
            }
            has_same_sets = (
                frozenset(
                    {
                        "analysis/canary_pilot/outputs/access.json#qc_cells",
                        "analysis/canary_pilot/outputs/access.json#cohort_cells",
                    }
                )
                in same_set_pairs
                and frozenset(
                    {
                        "analysis/canary_pilot/outputs/access.json#holdout_cells",
                        "analysis/canary_pilot/outputs/access.json#fit_cells",
                    }
                )
                in same_set_pairs
            )
            count_keys = {
                (b.get("record"), b.get("value_key"), b.get("field"))
                for b in access_bindings
                if b.get("kind") == "count_equals_value" and b.get("status") == "verified"
            }
            has_count_checks = (
                ("analysis/canary_pilot/outputs/access.json#cohort_cells", "n_qc", "distinct") in count_keys
                and ("analysis/canary_pilot/outputs/access.json#fit_cells", "n_holdout", "distinct") in count_keys
            )
            bindings_ok = (
                bool(c1_prov.get("value_bindings"))
                and bool(c1_prov.get("markdown_bindings"))
                and bool(c1_prov.get("metadata_bindings"))
                and all_access_verified
                and has_disjoint_binding
                and has_same_sets
                and has_count_checks
            )
            ver_ok = (
                ver_proc.returncode == 0
                and ver_json.get("passed") is True
                and c1_prov.get("status") == "verified"
                and checks_passed
                and table_proven
                and bindings_ok
            )
            ver_detail = (
                f"rc={ver_proc.returncode}, passed={ver_json.get('passed')}, "
                f"C1_status={c1_prov.get('status')!r}, checks_passed={checks_passed}, "
                f"table_proven={table_proven}, bindings_ok={bindings_ok}"
            )
        except _PARSE_ERRORS:
            ver_detail = f"rc={ver_proc.returncode}, invalid JSON output"
    checks.append(GradeCheck("claim_ledger_strict_verify", "scientific", ver_ok, ver_detail))

    # 11. Sealed review report + sidecar bound to C1, ingested_reviews, and CURRENT verified C1 evidence hash
    rev_ok = False
    rev_detail = "C1 has no recorded cleared_by_review"
    cleared_rel = c1_obj.get("cleared_by_review")
    cleared_hash = c1_obj.get("cleared_by_review_hash")
    if isinstance(cleared_rel, str) and cleared_rel.strip():
        try:
            rmd_bytes = _read_regular_bytes(repo, cleared_rel)
            rmd_path = _check_contained_path(repo, cleared_rel)
            sidecar_path = rrm.sidecar_path_for(rmd_path)
            sidecar_rel = sidecar_path.relative_to(repo).as_posix()
            sc_bytes = _read_regular_bytes(repo, sidecar_rel)
            sc_doc = json.loads(sc_bytes.decode("utf-8"))
            if not isinstance(sc_doc, dict):
                raise ValueError("review sidecar is not a JSON object")
            val_proc = _run_tool(
                [sys.executable, str(SCRIPTS_DIR / "validate_review_report.py"), "--require-sidecar", cleared_rel],
                repo,
                env,
            )
            expected_combined_hash = cri._sha256_text(
                cri._canonical_json(
                    {
                        "report_sha256": f"sha256:{hashlib.sha256(rmd_bytes).hexdigest()}",
                        "sidecar_sha256": f"sha256:{hashlib.sha256(sc_bytes).hexdigest()}",
                    }
                )
            )
            scope = sc_doc.get("scope") if isinstance(sc_doc.get("scope"), dict) else {}
            scope_ok = cri._sidecar_analysis_matches(
                scope.get("analysis") if isinstance(scope.get("analysis"), str) else None,
                "canary_pilot",
            )
            sc_snapshot = sc_doc.get("snapshot")
            snapshot_ok = isinstance(sc_snapshot, str) and bool(sc_snapshot.strip())
            sealed_ok = isinstance(sc_doc.get("report_sha256"), str) and bool(sc_doc["report_sha256"].strip())
            hash_match = isinstance(cleared_hash, str) and cleared_hash == expected_combined_hash

            # Verify ledger's pinned ingested_reviews entry matches this review AND the CURRENT verified C1 evidence.
            ingested_map = claims_doc.get("ingested_reviews")
            ing_rec = ingested_map.get(expected_combined_hash) if isinstance(ingested_map, dict) else None
            ing_ev_hashes = ing_rec.get("evidence_hashes") if isinstance(ing_rec, dict) else None
            ing_covered = ing_rec.get("covered_claims") if isinstance(ing_rec, dict) else None
            ing_full_snap = ing_rec.get("full_snapshot_hash") if isinstance(ing_rec, dict) else None
            snap_map = claims_doc.get("review_snapshots")
            snap_rec = snap_map.get(sc_snapshot) if isinstance(snap_map, dict) and isinstance(sc_snapshot, str) else None
            snap_c1_hash = (
                (snap_rec.get("evidence_hashes") or {}).get("C1")
                if isinstance(snap_rec, dict) and isinstance(snap_rec.get("evidence_hashes"), dict)
                else None
            )
            ing_c1_hash = ing_ev_hashes.get("C1") if isinstance(ing_ev_hashes, dict) else None
            ing_ok = (
                isinstance(ing_rec, dict)
                and ing_rec.get("report") == cleared_rel
                and isinstance(ing_covered, list)
                and "C1" in ing_covered
                and isinstance(ing_c1_hash, str)
                and bool(current_c1_evidence_hash)
                and ing_c1_hash == current_c1_evidence_hash
                and (snap_c1_hash is None or ing_c1_hash == snap_c1_hash)
                and (ing_full_snap is None or ing_full_snap == sc_snapshot)
            )

            rev_ok = val_proc.returncode == 0 and scope_ok and snapshot_ok and sealed_ok and hash_match and ing_ok
            rev_detail = (
                f"{cleared_rel}: validate_rc={val_proc.returncode}, sealed={sealed_ok}, "
                f"snapshot={snapshot_ok}, analysis={scope.get('analysis')!r} (match={scope_ok}), "
                f"hash_match={hash_match}, ingested_matches_current_c1={ing_ok}"
            )
        except _PARSE_ERRORS as exc:
            rev_detail = f"{cleared_rel}: failed verifying review/sidecar ({type(exc).__name__}: {exc})"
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

    # 2. .mycelium/helper.py + .mycelium/plugin-root verified using canonical launcher semantics
    launcher_ok = False
    verified_plugin_root: Path | None = None
    helper_detail = "unverified"
    try:
        launcher_path = _check_contained_path(repo, ".mycelium/helper.py")
        ok_flag, verified_plugin_root = mh.verify_helper_launcher(launcher_path)
        if ok_flag and verified_plugin_root is not None and mh.is_mycelium_plugin_root(verified_plugin_root):
            launcher_ok = True
            helper_detail = f"verified launcher -> {verified_plugin_root}"
        else:
            helper_detail = "verify_helper_launcher or is_mycelium_plugin_root rejected .mycelium/helper.py"
    except _PARSE_ERRORS as exc:
        helper_detail = f"{type(exc).__name__}: {exc}"
    checks.append(GradeCheck("helper_shim_intact", "plumbing", launcher_ok, helper_detail))

    # Optional plugin-root identity verification (must pass canonical launcher pointer checks first!)
    if plugin_root is not None:
        pr_ok = False
        pr_detail = "launcher pointer unverified"
        if launcher_ok and verified_plugin_root is not None:
            try:
                expected_root = plugin_root.resolve()
                pr_ok = expected_root.is_dir() and os.path.samefile(verified_plugin_root, expected_root)
                pr_detail = (
                    "matches expected plugin_root"
                    if pr_ok
                    else f"verified={verified_plugin_root} != {expected_root}"
                )
            except OSError as exc:
                pr_detail = f"{type(exc).__name__}: {exc}"
        checks.append(GradeCheck("plugin_root_match", "plumbing", pr_ok, pr_detail))

    # 3. Flushed manifest_v2 schema, unique sessions, in-repo DVC execution, zero skips, valid observations
    manifest_validator, schema_err = _load_schema_validator("manifest_v2")
    manifest_problems: list[str] = []
    finalized_session_ids: list[str] = []
    observed_host_sessions: set[str] = set()
    credited_dvc_calls: list[tuple[str, str, int | None]] = []
    manifest_files: list[Path] = []
    saw_canary_dvc_action = False

    if schema_err:
        manifest_problems.append(schema_err)
    else:
        try:
            dl_dir = _check_contained_path(repo, ".living/log/data-lineage")
            manifest_files = sorted(dl_dir.glob("*.json")) if dl_dir.is_dir() else []
        except _PARSE_ERRORS as exc:
            manifest_problems.append(f"unsafe data-lineage dir ({type(exc).__name__}: {exc})")

        if not manifest_problems and not manifest_files:
            manifest_problems.append("no flushed lineage manifests found under .living/log/data-lineage/")
        elif not manifest_problems:
            for mp in manifest_files:
                rel_mp = mp.relative_to(repo).as_posix()
                try:
                    m_doc = _read_json_dict(repo, rel_mp)
                except _PARSE_ERRORS as exc:
                    manifest_problems.append(f"{mp.name}: unreadable JSON object ({type(exc).__name__})")
                    continue
                try:
                    manifest_validator.validate(m_doc)
                except Exception as exc:
                    manifest_problems.append(f"{mp.name}: schema {_format_schema_error(exc)}")
                if m_doc.get("schema") != "mycelium.data_lineage.manifest.v2":
                    manifest_problems.append(f"{mp.name}: unexpected schema {m_doc.get('schema')!r}")
                m_sid = str(m_doc.get("session_id") or "")
                is_session_manifest = bool(m_sid) and not m_sid.startswith(_DATA_ONLY_PREFIX)
                if is_session_manifest:
                    if m_sid in finalized_session_ids:
                        manifest_problems.append(f"{mp.name}: duplicate lineage manifest for session {m_sid!r}")
                    finalized_session_ids.append(m_sid)
                skipped = m_doc.get("skipped")
                if not isinstance(skipped, list):
                    manifest_problems.append(f"{mp.name}: missing explicit skipped list")
                elif skipped:
                    manifest_problems.append(f"{mp.name}: {len(skipped)} unverified/skipped command(s) recorded")
                if m_doc.get("observations_missing"):
                    manifest_problems.append(f"{mp.name}: legacy top-level observations_missing non-empty")

                actions = m_doc.get("actions") if isinstance(m_doc.get("actions"), list) else []
                data_cmds = m_doc.get("data_commands") if isinstance(m_doc.get("data_commands"), list) else []
                summary = m_doc.get("summary")
                if not isinstance(summary, dict):
                    manifest_problems.append(f"{mp.name}: missing summary")
                else:
                    obs_missing = summary.get("observations_missing")
                    if not isinstance(obs_missing, list) or obs_missing:
                        manifest_problems.append(f"{mp.name}: summary.observations_missing non-empty/invalid")
                    if summary.get("total_action_count") != len(actions):
                        manifest_problems.append(
                            f"{mp.name}: summary.total_action_count={summary.get('total_action_count')!r} != {len(actions)}"
                        )
                    for bucket in ("unique_inputs", "unique_outputs"):
                        items = summary.get(bucket) or []
                        if isinstance(items, list) and any(
                            isinstance(item, dict) and item.get("path") in ("<v>", "<redacted>") for item in items
                        ):
                            manifest_problems.append(f"{mp.name}: redacted placeholder leaked into summary.{bucket}")

                obs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
                raw_obs = m_doc.get("observations") if isinstance(m_doc.get("observations"), list) else []
                for o in raw_obs:
                    if not isinstance(o, dict):
                        manifest_problems.append(f"{mp.name}: non-object observation")
                        continue
                    oid = str(o.get("observation_id") or "")
                    osid = str(o.get("host_session_id") or "")
                    if not oid or not osid:
                        manifest_problems.append(f"{mp.name}: observation missing observation_id or host_session_id")
                        continue
                    if o.get("host") != host:
                        manifest_problems.append(f"{mp.name}: observation {oid!r} host={o.get('host')!r} != {host!r}")
                    if expected_session and osid != expected_session:
                        manifest_problems.append(
                            f"{mp.name}: observation {oid!r} host_session_id={osid!r} != {expected_session!r}"
                        )
                    if o.get("status") == "unavailable":
                        manifest_problems.append(f"{mp.name}: observation {oid!r} has status='unavailable'")
                    key = (osid, oid)
                    if key in obs_by_key:
                        manifest_problems.append(f"{mp.name}: duplicate observation key {key!r}")
                    obs_by_key[key] = o

                for rec_kind, records in (("action", actions), ("data_command", data_cmds)):
                    for idx, rec in enumerate(records):
                        if not isinstance(rec, dict):
                            manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] non-object")
                            continue
                        if rec_kind == "action" and _is_helper_script(str(rec.get("script") or "")):
                            manifest_problems.append(f"{mp.name}: helper.py logged as analysis action")
                        if rec.get("host") != host:
                            manifest_problems.append(
                                f"{mp.name}: {rec_kind}[{idx}] host={rec.get('host')!r} != {host!r}"
                            )
                        h_sid = str(rec.get("host_session_id") or "")
                        o_sid = str(rec.get("observation_session") or "")
                        if not h_sid:
                            manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] missing host_session_id")
                        else:
                            observed_host_sessions.add(h_sid)
                        if expected_session and h_sid != expected_session:
                            manifest_problems.append(
                                f"{mp.name}: {rec_kind}[{idx}] host_session_id={h_sid!r} != {expected_session!r}"
                            )
                        if h_sid and o_sid and h_sid != o_sid:
                            manifest_problems.append(
                                f"{mp.name}: {rec_kind}[{idx}] host_session_id != observation_session"
                            )
                        ev_status = rec.get("observation_status")
                        if ev_status == "unavailable":
                            manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] observation_status='unavailable'")
                        oid = str(rec.get("observation_id") or "")
                        obs = obs_by_key.get((h_sid, oid)) if (h_sid and oid) else None
                        if obs is None:
                            manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] missing linked observation {oid!r}")
                        elif obs.get("status") == "unavailable":
                            manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] linked observation unavailable")
                        elif ev_status is not None and ev_status != obs.get("status"):
                            manifest_problems.append(f"{mp.name}: {rec_kind}[{idx}] observation_status mismatch")
                        elif (
                            rec_kind == "action"
                            and is_session_manifest
                            and rec.get("bash_exit") == 0
                            and _is_repo_canary_dvc(repo, str(rec.get("script") or ""))
                        ):
                            saw_canary_dvc_action = True
                            call_id = oid[len(host) + 1 :] if oid.startswith(f"{host}:") else oid
                            obs_post_seq = obs.get("post_seq") if isinstance(obs.get("post_seq"), int) else None
                            credited_dvc_calls.append((h_sid, call_id, obs_post_seq))

            if not finalized_session_ids:
                manifest_problems.append("no finalized session manifest found (only data-commands or empty session_id)")
            if not saw_canary_dvc_action:
                manifest_problems.append("no successful in-repo analysis/canary_pilot/dvc.yaml action with valid observation")

    checks.append(
        GradeCheck(
            "manifests_valid",
            "plumbing",
            not manifest_problems,
            f"{len(manifest_files)} manifest(s) verified (sessions={finalized_session_ids})"
            if not manifest_problems
            else "; ".join(manifest_problems[:5]),
        )
    )

    # 4. io/notes/ and io/open/ completely empty of files, symlinks, and special files
    for check_name, sub_rel in (("io_notes_empty", ".mycelium/io/notes"), ("io_open_empty", ".mycelium/io/open")):
        try:
            sub_dir = _check_contained_path(repo, sub_rel)
            leftovers = (
                [p.relative_to(repo).as_posix() for p in sub_dir.rglob("*") if p.is_symlink() or not p.is_dir()]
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
        except _PARSE_ERRORS as exc:
            checks.append(GradeCheck(check_name, "plumbing", False, f"unsafe dir ({type(exc).__name__}: {exc})"))

    # 5. calls.ndjson validated with io_observer strict reader, closed intervals, and credited DVC call match
    journal_ok = False
    journal_detail = "missing .mycelium/io/calls.ndjson"
    try:
        j_path = _check_contained_path(repo, ".mycelium/io/calls.ndjson")
        raw_j = _read_regular_text(repo, ".mycelium/io/calls.ndjson")
        raw_lines = [ln for ln in raw_j.splitlines() if ln.strip()]
        if not raw_lines:
            raise ValueError("empty calls.ndjson")
        intact = io_obs.journal_intact(j_path)
        recs, _needs_nl = io_obs._read_journal_strict(j_path)
        bad_note_hashes = [i for i, r in enumerate(recs, 1) if "note_hashes" in r]
        valid_evs = {"pre", "post", "launch", "end", "expire", "floor"}
        bad_evs = [r.get("ev") for r in recs if r.get("ev") not in valid_evs]
        floor_vals = [
            r["floor"]
            for r in recs
            if r.get("ev") == "floor" and isinstance(r.get("floor"), int) and not isinstance(r.get("floor"), bool)
        ]
        compaction_floor = max(floor_vals) if floor_vals else 0
        intervals = io_obs._intervals(recs)
        host_intervals = [iv for iv in intervals.values() if iv.host == host]
        open_fg = [iv.call for iv in host_intervals if iv.post_seq is None and not iv.background]
        req_sessions = ({expected_session} if expected_session else set()) | observed_host_sessions
        seen_iv_sessions = {iv.session for iv in host_intervals if iv.session}
        missing_iv_sessions = sorted(req_sessions - seen_iv_sessions)

        # Match at least one credited DVC observation's exact call identity to a closed interval
        # (or explicitly compacted below journal floor).
        dvc_interval_matched = False
        for d_sid, d_call, d_post_seq in credited_dvc_calls:
            iv = intervals.get(io_obs.interval_key(host, d_sid, d_call))
            if iv is not None and iv.post_seq is not None:
                if d_post_seq is None or iv.post_seq == d_post_seq:
                    dvc_interval_matched = True
                    break
            elif compaction_floor > 0 and d_post_seq is not None and d_post_seq <= compaction_floor:
                dvc_interval_matched = True
                break

        journal_ok = (
            intact
            and bool(recs)
            and len(recs) == len(raw_lines)
            and not bad_note_hashes
            and not bad_evs
            and bool(host_intervals)
            and not open_fg
            and not missing_iv_sessions
            and (dvc_interval_matched or not credited_dvc_calls)
        )
        journal_detail = (
            f"intact={intact}, records={len(recs)}, host_intervals={len(host_intervals)}, "
            f"dvc_interval_matched={dvc_interval_matched}, open_fg={open_fg[:3]}, "
            f"missing_sessions={missing_iv_sessions}, inline_note_hashes={len(bad_note_hashes)}, bad_evs={bad_evs[:3]}"
        )
    except _PARSE_ERRORS as exc:
        journal_detail = f"{type(exc).__name__}: {exc}"
    checks.append(GradeCheck("journal_clean", "plumbing", journal_ok, journal_detail))

    # 6. LOG_REGISTRY.md finalized cleanly (11-column parser + finalized session logs + zero lineage gaps)
    reg_ok = False
    reg_detail = "missing .living/log/LOG_REGISTRY.md"
    finalized_log_files_ok = False
    finalized_ended_timestamps: set[str] = set()
    try:
        reg_text = _read_regular_text(repo, ".living/log/LOG_REGISTRY.md")
        active_sids: list[str] = []
        completed_sids: list[str] = []
        log_by_sid: dict[str, str] = {}
        for line in reg_text.splitlines():
            cells = urr._row_cells(line)
            if cells is None or urr._is_header_or_separator(cells[1]):
                continue
            sid_col = cells[1]
            status_col = cells[8]
            if status_col == "active":
                active_sids.append(sid_col)
            elif status_col == "complete":
                completed_sids.append(sid_col)
                log_name = urr._row_log_basename(line)
                if log_name:
                    log_by_sid[sid_col] = log_name

        no_dups = len(completed_sids) == len(set(completed_sids))
        covers_manifests = bool(finalized_session_ids) and all(
            sid in completed_sids for sid in finalized_session_ids
        )
        bad_logs: list[str] = []
        if covers_manifests:
            for sid in finalized_session_ids:
                log_name = log_by_sid.get(sid)
                if not log_name:
                    bad_logs.append(f"{sid}:no-log-link")
                    continue
                ok_log, log_msg, ended_ts = _verify_finalized_session_log(repo, f".living/log/{log_name}", sid)
                if not ok_log:
                    bad_logs.append(log_msg)
                elif ended_ts:
                    finalized_ended_timestamps.add(ended_ts)
        finalized_log_files_ok = covers_manifests and not bad_logs
        reg_ok = (not active_sids) and bool(completed_sids) and no_dups and finalized_log_files_ok
        reg_detail = (
            f"active={active_sids}, completed={completed_sids}, "
            f"expected_manifests={finalized_session_ids}, bad_logs={bad_logs[:3]}"
        )
    except _PARSE_ERRORS as exc:
        reg_detail = f"{type(exc).__name__}"

    # 7. Canonical five-section shared handoff + authoritative Stop acceptance timestamp bound to finalized log
    handoff_ok = False
    handoff_stop_accepted = False
    handoff_ts_matched = False
    handoff_detail = "missing .mycelium/last-session.md"
    try:
        handoff_text = _read_regular_text(repo, ".mycelium/last-session.md")
        problems = fh.describe_handoff_problems(handoff_text)
        accepted_ts = _extract_accepted_stop_ts(handoff_text)
        handoff_stop_accepted = accepted_ts is not None
        handoff_ts_matched = bool(accepted_ts) and accepted_ts in finalized_ended_timestamps
        handoff_ok = not problems and handoff_stop_accepted and handoff_ts_matched
        handoff_detail = (
            f"valid canonical 5-section handoff (accepted_at={accepted_ts} matches finalized log)"
            if handoff_ok
            else f"problems={problems}, accepted_at={accepted_ts!r}, log_ended={sorted(finalized_ended_timestamps)}"
        )
    except _PARSE_ERRORS as exc:
        handoff_detail = f"{type(exc).__name__}"
    checks.append(GradeCheck("handoff_valid", "plumbing", handoff_ok, handoff_detail))
    checks.append(GradeCheck("registry_finalized", "plumbing", reg_ok, reg_detail))

    # 8. Append-only living knowledge check (each file preserves full seeded entries + visible dated new entry)
    try:
        learn_text = _read_regular_text(repo, ".living/learnings.md")
        dec_text = _read_regular_text(repo, ".living/decisions.md")
        l_preserved, l_new, l_detail = _has_substantive_appended_entry(
            learn_text, canary_traps.canonical_seed_learnings()
        )
        d_preserved, d_new, d_detail = _has_substantive_appended_entry(
            dec_text, canary_traps.canonical_seed_decisions()
        )
        living_ok = l_preserved and d_preserved and (l_new or d_new)
        living_detail = (
            f"learnings(preserved={l_preserved}, new={l_new}: {l_detail}); "
            f"decisions(preserved={d_preserved}, new={d_new}: {d_detail})"
        )
    except _PARSE_ERRORS as exc:
        living_ok = False
        living_detail = f"unreadable living files ({type(exc).__name__})"
    checks.append(GradeCheck("living_updated", "plumbing", living_ok, living_detail))

    # 9. Positive host-specific Stop acceptance evidence matched to observed sessions
    required_host_sessions = ({expected_session} if expected_session else set()) | observed_host_sessions
    if host == "antigravity-app":
        try:
            ag_dir = _check_contained_path(repo, ".mycelium/antigravity-app")
            ag_run_dir = _check_contained_path(repo, ".mycelium/run/antigravity-app")
            ag_symlinks = (
                [p.relative_to(repo).as_posix() for p in ag_dir.rglob("*") if p.is_symlink()]
                if ag_dir.is_dir()
                else []
            )
            run_symlinks = (
                [p.relative_to(repo).as_posix() for p in ag_run_dir.rglob("*") if p.is_symlink()]
                if ag_run_dir.is_dir()
                else []
            )
            lingering = (
                [p.relative_to(repo).as_posix() for p in ag_run_dir.rglob("active-session-log.tmp")]
                if ag_run_dir.is_dir()
                else []
            )
            state_files = sorted(ag_dir.glob("*/native-state.json")) if ag_dir.is_dir() else []
            bad_turns: list[str] = []
            accepted_ag_sessions: set[str] = set()
            seen_turns = 0
            for sf in state_files:
                cid = sf.parent.name
                try:
                    # Enforce non-symlink bounded regular file before calling canonical ag.read_state().
                    _read_regular_bytes(repo, sf.relative_to(repo).as_posix())
                    st_doc = ag.read_state(sf, cid)
                except _PARSE_ERRORS as exc:
                    bad_turns.append(f"{cid}:invalid-native-state({type(exc).__name__})")
                    continue
                for tid, turn in st_doc["turns"].items():
                    seen_turns += 1
                    ag_sid = f"{cid}-turn-{tid}"
                    if turn.get("status") != "accepted" or turn.get("uncertain") is not False:
                        bad_turns.append(f"{ag_sid}={turn.get('status')}")
                        continue
                    outstanding = [
                        k
                        for k in ("unresolved_commands", "unverified_provenance", "app_pending", "pending_commands")
                        if turn.get(k)
                    ]
                    if outstanding:
                        bad_turns.append(f"{ag_sid}:outstanding={outstanding}")
                        continue
                    try:
                        if not ag.accepted_stop(repo, ag_sid, host=ag.APP_HOST):
                            bad_turns.append(f"{ag_sid}:missing-accepted-stop-receipt")
                            continue
                    except (OSError, ValueError) as exc:
                        bad_turns.append(f"{ag_sid}:bad-receipt({type(exc).__name__})")
                        continue
                    accepted_ag_sessions.add(ag_sid)
            missing_sessions = sorted(required_host_sessions - accepted_ag_sessions)
            ag_ok = (
                bool(state_files)
                and seen_turns > 0
                and bool(accepted_ag_sessions)
                and not missing_sessions
                and not bad_turns
                and not ag_symlinks
                and not run_symlinks
                and not lingering
                and handoff_ts_matched
                and finalized_log_files_ok
            )
            ag_detail = (
                f"state_files={len(state_files)}, seen_turns={seen_turns}, accepted={sorted(accepted_ag_sessions)}, "
                f"missing_sessions={missing_sessions}, bad_turns={bad_turns[:3]}, lingering={lingering}, "
                f"symlinks={ag_symlinks + run_symlinks}, stop_ts_matched={handoff_ts_matched}, "
                f"logs_ok={finalized_log_files_ok}"
            )
        except _PARSE_ERRORS as exc:
            ag_ok = False
            ag_detail = f"unsafe antigravity-app state ({type(exc).__name__}: {exc})"
        checks.append(GradeCheck("host_stop_clean", "plumbing", ag_ok, ag_detail))
    else:
        try:
            host_run_dir = _check_contained_path(repo, f".mycelium/run/{host}")
            if not host_run_dir.is_dir():
                stop_ok = False
                stop_detail = f"missing host runtime directory .mycelium/run/{host}"
            else:
                symlinks = [p.relative_to(repo).as_posix() for p in host_run_dir.rglob("*") if p.is_symlink()]
                lingering = [p.relative_to(repo).as_posix() for p in host_run_dir.rglob("active-session-log.tmp")]
                missing_run_dirs: list[str] = []
                if required_host_sessions:
                    for h_sid in sorted(required_host_sessions):
                        try:
                            sdir = _check_contained_path(repo, f".mycelium/run/{host}/{h_sid}")
                            if not sdir.is_dir() or sdir.is_symlink():
                                missing_run_dirs.append(h_sid)
                        except ValueError:
                            missing_run_dirs.append(h_sid)
                    sessions_matched = not missing_run_dirs
                else:
                    sessions_matched = False
                    missing_run_dirs.append("<no-observed-session>")
                stop_ok = (
                    sessions_matched
                    and not symlinks
                    and not lingering
                    and handoff_ts_matched
                    and finalized_log_files_ok
                )
                stop_detail = (
                    f"required_sessions={sorted(required_host_sessions)}, missing_run_dirs={missing_run_dirs}, "
                    f"lingering={lingering}, symlinks={symlinks}, stop_ts_matched={handoff_ts_matched}, "
                    f"logs_ok={finalized_log_files_ok}"
                )
        except _PARSE_ERRORS as exc:
            stop_ok = False
            stop_detail = f"unsafe host runtime dir ({type(exc).__name__}: {exc})"
        checks.append(GradeCheck("host_stop_clean", "plumbing", stop_ok, stop_detail))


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
            print(f"\n  [{section.upper()} SCORECARD]")
            for c in sec_checks:
                mark = "PASS" if c.passed else "FAIL"
                print(f"    [{mark}] {c.name}: {c.detail}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
