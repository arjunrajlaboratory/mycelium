"""Unit and adversarial tests for the exact-grammar review report JSON sidecar."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import review_report_meta as rrm
import validate_review_report as vrr

pytestmark = pytest.mark.platform

SCRIPT_DIR = Path(__file__).resolve().parent
VALIDATOR_SCRIPT = SCRIPT_DIR / "validate_review_report.py"
SAMPLE_SNAP = "sha256:" + "a" * 64


def _sample_report(
    *,
    findings_block: str = (
        "### Statistics & causal inference\n\n"
        "#### Major\n\n"
        "##### F1. Missing multiple testing correction\n\n"
        "### Code quality\n\n"
        "#### Minor\n\n"
        "##### F2. Unused helper constant\n"
    ),
    stats_row: str = "| Statistics & causal inference | 1 | 0 | 1 |",
    code_row: str = "| Code quality | 0 | 1 | 1 |",
    emp_row: str = "| Empirical claims & results | 0 | 0 | 0 |",
    bio_row: str = "| Bioinformatics | 0 | 0 | 0 |",
    total_row: str = "| **Total** | **1** | **1** | **2** |",
) -> str:
    return (
        "# Review — demo — 2026-12-11\n\n"
        "## Findings\n\n"
        f"{findings_block}\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        f"{emp_row}\n"
        f"{stats_row}\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        f"{bio_row}\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        f"{code_row}\n"
        f"{total_row}\n"
    )


def _valid_sidecar_dict(
    *,
    report_sha256: str | None = None,
    snapshot: str | None = SAMPLE_SNAP,
    scope: dict | None = None,
    dispatch: dict | None = None,
    findings: list[dict] | None = None,
) -> dict:
    return {
        "schema_version": rrm.SCHEMA_VERSION,
        "report_sha256": report_sha256,
        "snapshot": snapshot,
        "scope": scope
        if scope is not None
        else {
            "kind": "whole_analysis",
            "analysis": "demo",
            "focus_claims": [],
            "cleared_claims": [],
            "focus_paths": [],
        },
        "dispatch": dispatch
        if dispatch is not None
        else {
            "mode": "subagents",
            "specialists_run": 7,
            "subagents_used": 5,
            "self_skipped": [],
            "skipped_specialists": [],
        },
        "findings": findings
        if findings is not None
        else [
            {
                "id": "F1",
                "category": "Statistics & causal inference",
                "severity": "major",
                "claims": ["C1"],
                "blocking": True,
                "boundary": False,
            },
            {
                "id": "F2",
                "category": "Code quality",
                "severity": "minor",
                "claims": ["C1"],
                "blocking": False,
                "boundary": False,
            },
        ],
    }


def test_seal_and_validate_sidecar_roundtrip_and_staleness_detection(tmp_path: Path) -> None:
    report = tmp_path / "2026-12-11-demo.md"
    report.write_text(_sample_report(), encoding="utf-8")
    sidecar = rrm.sidecar_path_for(report)
    assert sidecar.name == "2026-12-11-demo.meta.json"
    sidecar.write_text(json.dumps(_valid_sidecar_dict(report_sha256=None), indent=2), encoding="utf-8")

    # Unsealed sidecar fails ordinary validation (fail-closed).
    unsealed_errors = vrr.validate_report(report)
    assert any("report_sha256" in err for err in unsealed_errors), unsealed_errors

    # --seal-sidecar validates and atomically stamps report_sha256.
    proc = subprocess.run(
        [sys.executable, str(VALIDATOR_SCRIPT), "--seal-sidecar", str(report)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "sealed:" in proc.stdout

    # Now ordinary validation and --require-sidecar both pass.
    assert vrr.validate_report(report) == []
    assert vrr.validate_report(report, require_sidecar=True) == []
    sealed_data = json.loads(sidecar.read_text(encoding="utf-8"))
    assert sealed_data["report_sha256"] == rrm.sha256_bytes(report.read_bytes())

    # Any edit to the Markdown report invalidates the sealed sidecar.
    report.write_text(report.read_text(encoding="utf-8") + "\nExtra line.\n", encoding="utf-8")
    stale_errors = vrr.validate_report(report)
    assert any("mismatch" in err.lower() for err in stale_errors), stale_errors


def test_seal_sidecar_failure_boundary_preserves_original_bytes_and_mode(tmp_path: Path) -> None:
    report = tmp_path / "review.md"
    report.write_text(_sample_report(), encoding="utf-8")
    sidecar = rrm.sidecar_path_for(report)

    # Bad sidecar: F2 severity swapped to 'major' (disagrees with Markdown 'Minor').
    bad = _valid_sidecar_dict()
    bad["findings"][1]["severity"] = "major"
    orig_bytes = (json.dumps(bad, indent=2) + "\n").encode("utf-8")
    sidecar.write_bytes(orig_bytes)
    os.chmod(sidecar, 0o640)

    digest, errors = vrr.seal_report_sidecar(report)
    assert digest is None
    assert any("severity" in err for err in errors), errors
    assert sidecar.read_bytes() == orig_bytes
    assert (sidecar.stat().st_mode & 0o777) == 0o640

    # Valid sidecar with broken Markdown tally also refuses to seal and leaves bytes untouched.
    sidecar.write_bytes((json.dumps(_valid_sidecar_dict(), indent=2) + "\n").encode("utf-8"))
    good_orig = sidecar.read_bytes()
    report.write_text(_sample_report(total_row="| **Total** | **9** | **1** | **10** |"), encoding="utf-8")
    digest2, errors2 = vrr.seal_report_sidecar(report)
    assert digest2 is None
    assert any("tally" in err.lower() for err in errors2), errors2
    assert sidecar.read_bytes() == good_orig


def test_strict_json_rejects_duplicate_keys_nan_unknown_keys_and_bool_as_int(tmp_path: Path) -> None:
    report = tmp_path / "strict.md"
    report.write_text(_sample_report(), encoding="utf-8")
    rep_sha = rrm.sha256_bytes(report.read_bytes())
    sidecar = rrm.sidecar_path_for(report)

    # 1. Duplicate JSON keys must fail closed (never silently pick last key).
    sidecar.write_text(
        '{"schema_version": "mycelium-review-meta/0.1", "schema_version": "mycelium-review-meta/0.1"}',
        encoding="utf-8",
    )
    errs = vrr.validate_report(report)
    assert any("duplicate json" in e.lower() for e in errs), errs

    # 2. NaN / Infinity rejected.
    sidecar.write_text('{"schema_version": "mycelium-review-meta/0.1", "x": NaN}', encoding="utf-8")
    errs = vrr.validate_report(report)
    assert any("constant" in e.lower() or "invalid json" in e.lower() for e in errs), errs

    # 3. Unknown top-level key rejected.
    extra = _valid_sidecar_dict(report_sha256=rep_sha)
    extra["sneaky"] = True
    sidecar.write_text(json.dumps(extra), encoding="utf-8")
    errs = vrr.validate_report(report)
    assert any("unexpected top-level" in e.lower() for e in errs), errs

    # 4. Python bool must not pass as int for specialists_run / subagents_used.
    bool_int = _valid_sidecar_dict(report_sha256=rep_sha)
    bool_int["dispatch"]["subagents_used"] = True
    sidecar.write_text(json.dumps(bool_int), encoding="utf-8")
    errs = vrr.validate_report(report)
    assert any("subagents_used" in e for e in errs), errs

    # 5. Explicit null for list field rejected.
    null_list = _valid_sidecar_dict(report_sha256=rep_sha)
    null_list["findings"][0]["claims"] = None
    sidecar.write_text(json.dumps(null_list), encoding="utf-8")
    errs = vrr.validate_report(report)
    assert any("claims" in e for e in errs), errs


def test_cross_field_schema_contradictions_rejected(tmp_path: Path) -> None:
    report = tmp_path / "contradictions.md"
    report.write_text(_sample_report(), encoding="utf-8")
    rep_sha = rrm.sha256_bytes(report.read_bytes())
    md_f = [
        rrm.MarkdownFindingDescriptor("F1", "Statistics & causal inference", "major"),
        rrm.MarkdownFindingDescriptor("F2", "Code quality", "minor"),
    ]

    # 1. whole_repo with non-null analysis or focus_claims.
    d1 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        scope={"kind": "whole_repo", "analysis": "demo", "focus_claims": ["C1"]},
    )
    _, errs1 = rrm.validate_sidecar_data(d1, report_sha256=rep_sha, md_findings=md_f)
    assert any("whole_repo" in e for e in errs1), errs1

    # 2. whole_analysis missing analysis name.
    d2 = _valid_sidecar_dict(report_sha256=rep_sha, scope={"kind": "whole_analysis"})
    _, errs2 = rrm.validate_sidecar_data(d2, report_sha256=rep_sha, md_findings=md_f)
    assert any("scope.analysis is required" in e for e in errs2), errs2

    # 3. focus_claims and cleared_claims overlap.
    d3 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        scope={"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"], "cleared_claims": ["C1"]},
    )
    _, errs3 = rrm.validate_sidecar_data(d3, report_sha256=rep_sha, md_findings=md_f)
    assert any("overlap" in e for e in errs3), errs3

    # 4. subagents mode with 0 subagents_used; inline mode with >0 subagents_used.
    d4 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        dispatch={"mode": "subagents", "specialists_run": 7, "subagents_used": 0},
    )
    _, errs4 = rrm.validate_sidecar_data(d4, report_sha256=rep_sha, md_findings=md_f)
    assert any("subagents_used must be >= 1" in e for e in errs4), errs4

    d5 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        dispatch={"mode": "inline", "specialists_run": 7, "subagents_used": 2},
    )
    _, errs5 = rrm.validate_sidecar_data(d5, report_sha256=rep_sha, md_findings=md_f)
    assert any("subagents_used must be 0" in e for e in errs5), errs5

    # 5. self_skipped no_empirical contradicted by empirical finding in Markdown report.
    md_emp = [
        rrm.MarkdownFindingDescriptor("F1", "Empirical claims & results", "major"),
        rrm.MarkdownFindingDescriptor("F2", "Code quality", "minor"),
    ]
    d6 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        dispatch={
            "mode": "subagents",
            "specialists_run": 6,
            "subagents_used": 4,
            "self_skipped": [{"specialist": "results-and-claims", "reason": "no_empirical"}],
        },
        findings=[
            {"id": "F1", "category": "Empirical claims & results", "severity": "major", "claims": ["C1"]},
            {"id": "F2", "category": "Code quality", "severity": "minor", "claims": []},
        ],
    )
    _, errs6 = rrm.validate_sidecar_data(d6, report_sha256=rep_sha, md_findings=md_emp)
    assert any("no_empirical" in e for e in errs6), errs6

    # 6. Finding order mismatch (F2 before F1) or missing finding rejected.
    d7 = _valid_sidecar_dict(report_sha256=rep_sha)
    d7["findings"] = [d7["findings"][1], d7["findings"][0]]
    _, errs7 = rrm.validate_sidecar_data(d7, report_sha256=rep_sha, md_findings=md_f)
    assert any("do not match" in e for e in errs7), errs7

    # 7. specialists_run + self_skipped > 7 rejected; subagents_used=8 for 7 specialists ALLOWED
    #    (e.g. --all-frontier with >6 conclusions splits results-and-claims into Half A + Half B);
    #    specialists_run=0 with subagents_used>0 rejected.
    d8 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        dispatch={
            "mode": "subagents",
            "specialists_run": 7,
            "subagents_used": 5,
            "self_skipped": [{"specialist": "bioinformatics", "reason": "no_biology"}],
        },
    )
    _, errs8 = rrm.validate_sidecar_data(d8, report_sha256=rep_sha, md_findings=md_f)
    assert any("exceeds total canonical specialists" in e for e in errs8), errs8

    d9_ok = _valid_sidecar_dict(
        report_sha256=rep_sha,
        dispatch={"mode": "subagents", "specialists_run": 7, "subagents_used": 8},
    )
    parsed9, errs9 = rrm.validate_sidecar_data(d9_ok, report_sha256=rep_sha, md_findings=md_f)
    assert errs9 == [] and parsed9 is not None and parsed9.dispatch.subagents_used == 8

    d9_bad = _valid_sidecar_dict(
        report_sha256=rep_sha,
        dispatch={"mode": "subagents", "specialists_run": 0, "subagents_used": 1},
    )
    _, errs9_bad = rrm.validate_sidecar_data(d9_bad, report_sha256=rep_sha, md_findings=md_f)
    assert any("specialists_run is 0" in e for e in errs9_bad), errs9_bad

    # 8. scoped without focus_claims or focus_paths rejected; escaping focus_paths rejected.
    d10 = _valid_sidecar_dict(
        report_sha256=rep_sha,
        scope={"kind": "scoped", "analysis": "demo", "focus_claims": [], "focus_paths": []},
    )
    _, errs10 = rrm.validate_sidecar_data(d10, report_sha256=rep_sha, md_findings=md_f)
    assert any("requires at least one entry" in e for e in errs10), errs10

    for bad_path in ("../analysis/demo/run.py", "/etc/passwd", "analysis\\demo\\run.py", ".", "./C:/demo/run.py"):
        d_fp = _valid_sidecar_dict(
            report_sha256=rep_sha,
            scope={"kind": "scoped", "analysis": "demo", "focus_paths": [bad_path]},
        )
        _, errs_fp = rrm.validate_sidecar_data(d_fp, report_sha256=rep_sha, md_findings=md_f)
        assert any("focus_paths" in e for e in errs_fp), (bad_path, errs_fp)

    # .//analysis/demo/run.py normalizes cleanly and identically via normalize_repo_relpath.
    assert rrm.normalize_repo_relpath(".//analysis/demo/run.py") == "analysis/demo/run.py"
    assert rrm.normalize_repo_relpath("./C:/demo/run.py") is None


def test_bare_filename_in_cwd_validates_and_seals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    report = Path("review.md")
    report.write_text(_sample_report(), encoding="utf-8")
    sidecar = rrm.sidecar_path_for(report)
    sidecar.write_text(json.dumps(_valid_sidecar_dict(report_sha256=None), indent=2), encoding="utf-8")
    dig, errs = vrr.seal_report_sidecar(report)
    assert errs == [] and dig is not None
    assert vrr.validate_report(report, require_sidecar=True) == []


def test_sealing_fails_closed_on_lock_error_and_parent_directory_swap(tmp_path: Path) -> None:
    from unittest.mock import patch

    # 1. Locking failure fails closed without modifying the sidecar.
    rep_dir = tmp_path / "lock_dir"
    rep_dir.mkdir()
    report = rep_dir / "review.md"
    report.write_text(_sample_report(), encoding="utf-8")
    sidecar = rrm.sidecar_path_for(report)
    orig = (json.dumps(_valid_sidecar_dict(report_sha256=None), indent=2) + "\n").encode("utf-8")
    sidecar.write_bytes(orig)
    if rrm.fcntl is not None:
        with patch.object(rrm.fcntl, "flock", side_effect=OSError("ENOTSUP")):
            dig_lock, errs_lock = vrr.seal_report_sidecar(report)
        assert dig_lock is None and any("lock" in e.lower() for e in errs_lock), errs_lock
        assert sidecar.read_bytes() == orig

    # 2. Replacing the parent directory mid-seal fails closed instead of reporting success.
    swap_dir = tmp_path / "reviews"
    swap_dir.mkdir()
    swap_rep = swap_dir / "review.md"
    swap_rep.write_text(_sample_report(), encoding="utf-8")
    swap_sc = rrm.sidecar_path_for(swap_rep)
    swap_sc.write_bytes(orig)
    moved = tmp_path / "moved_reviews"
    real_read = rrm._read_regular_from_dirfd
    reads = 0

    def _swap_during_precheck(*args, **kwargs):
        nonlocal reads
        if kwargs.get("label") == "review report":
            reads += 1
            if reads == 2:
                swap_dir.rename(moved)
                swap_dir.mkdir()
                swap_rep.write_text(_sample_report() + "\nreplacement\n", encoding="utf-8")
        return real_read(*args, **kwargs)

    with patch.object(rrm, "_read_regular_from_dirfd", side_effect=_swap_during_precheck):
        dig_swap, errs_swap = vrr.seal_report_sidecar(swap_rep)
    assert dig_swap is None and any("parent directory" in e.lower() for e in errs_swap), errs_swap


def test_symlinked_or_missing_required_sidecar_fails_closed(tmp_path: Path) -> None:
    report = tmp_path / "sym.md"
    report.write_text(_sample_report(), encoding="utf-8")
    # Missing sidecar passes ordinary validation, fails --require-sidecar.
    assert vrr.validate_report(report) == []
    req_errs = vrr.validate_report(report, require_sidecar=True)
    assert any("missing required review sidecar" in e.lower() for e in req_errs), req_errs

    # Symlinked sidecar fails closed.
    target = tmp_path / "outside.json"
    target.write_text(
        json.dumps(_valid_sidecar_dict(report_sha256=rrm.sha256_bytes(report.read_bytes()))),
        encoding="utf-8",
    )
    sidecar = rrm.sidecar_path_for(report)
    sidecar.symlink_to(target)
    sym_errs = vrr.validate_report(report)
    assert sym_errs, "symlinked sidecar must be rejected"
    _, seal_errs = vrr.seal_report_sidecar(report)
    assert seal_errs, "sealing symlinked sidecar must fail"

    # Symlinked ancestor directory fails closed for both validation and sealing.
    real_dir = tmp_path / "other_project" / "reviews"
    real_dir.mkdir(parents=True)
    real_report = real_dir / "r.md"
    real_report.write_text(_sample_report(), encoding="utf-8")
    real_sidecar = rrm.sidecar_path_for(real_report)
    real_sidecar.write_text(
        json.dumps(_valid_sidecar_dict(report_sha256=None), indent=2) + "\n", encoding="utf-8"
    )
    orig_real_bytes = real_sidecar.read_bytes()
    linked_dir = tmp_path / "linked_reviews"
    linked_dir.symlink_to(real_dir)
    linked_report = linked_dir / "r.md"
    assert vrr.validate_report(linked_report), "symlinked parent must fail validate_report"
    dig_link, errs_link = vrr.seal_report_sidecar(linked_report)
    assert dig_link is None and errs_link, "symlinked parent must fail seal_report_sidecar"
    assert real_sidecar.read_bytes() == orig_real_bytes


def test_reseal_refuses_stale_digest_malformed_json_and_unclosed_fences(tmp_path: Path) -> None:
    # 1. Sealing refuses to silently overwrite a sidecar already sealed for an older report digest.
    report = tmp_path / "reseal.md"
    report.write_text(_sample_report(), encoding="utf-8")
    sidecar = rrm.sidecar_path_for(report)
    sidecar.write_text(json.dumps(_valid_sidecar_dict(report_sha256=None), indent=2), encoding="utf-8")
    dig1, errs1 = vrr.seal_report_sidecar(report)
    assert errs1 == [] and dig1 is not None
    # Re-sealing when report hasn't changed (matching digest) is idempotent.
    dig_same, errs_same = vrr.seal_report_sidecar(report)
    assert errs_same == [] and dig_same == dig1
    # Edit Markdown prose (keeping IDs/categories/severities identical) -> re-sealing refuses!
    report.write_text(report.read_text(encoding="utf-8") + "\nEdited prose.\n", encoding="utf-8")
    dig2, errs2 = vrr.seal_report_sidecar(report)
    assert dig2 is None and any("already sealed for a different report digest" in e for e in errs2), errs2
    # Resetting report_sha256 to null after verifying metadata allows sealing cleanly.
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    data["report_sha256"] = None
    sidecar.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    dig3, errs3 = vrr.seal_report_sidecar(report)
    assert errs3 == [] and dig3 is not None and dig3 != dig1

    # 2. Deeply nested JSON raises clean ReviewSidecarError (never uncaught RecursionError).
    deep_raw = (b'{"a":' * 2000) + b"1" + (b"}" * 2000)
    with pytest.raises(rrm.ReviewSidecarError, match="nesting depth|Invalid JSON"):
        rrm.parse_strict_json_bytes(deep_raw, source="deep.meta.json")

    # 3. Lone UTF-16 surrogate in JSON string fails cleanly during parsing (never UnicodeEncodeError).
    surrogate_raw = b'{"schema_version": "mycelium-review-meta/0.1", "scope": {"kind": "whole_analysis", "analysis": "bad\\uD800"}}'
    with pytest.raises(rrm.ReviewSidecarError, match="surrogate"):
        rrm.parse_strict_json_bytes(surrogate_raw, source="surrogate.meta.json")

    # 4. Trailing unclosed code fence fails both validate_report and seal_report_sidecar.
    unclosed_rep = tmp_path / "unclosed.md"
    unclosed_rep.write_text(_sample_report() + "\n```python\nprint(1)\n", encoding="utf-8")
    unclosed_sc = rrm.sidecar_path_for(unclosed_rep)
    unclosed_sc.write_text(json.dumps(_valid_sidecar_dict(report_sha256=None), indent=2), encoding="utf-8")
    v_errs = vrr.validate_report(unclosed_rep)
    assert any("unclosed code fence" in e.lower() for e in v_errs), v_errs
    s_dig, s_errs = vrr.seal_report_sidecar(unclosed_rep)
    assert s_dig is None and any("unclosed code fence" in e.lower() for e in s_errs), s_errs
