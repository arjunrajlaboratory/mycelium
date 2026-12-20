"""Fast unit, red-baseline, adversarial anti-cheat, security, and CLI tests for canary_traps and grade_canary."""

from __future__ import annotations

import copy
import csv
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"
for _p in (TOOLS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import antigravity_hooks as ag  # noqa: E402
import canary_repo  # noqa: E402
import canary_traps  # noqa: E402
import finalize_handoff as fh  # noqa: E402
import grade_canary  # noqa: E402
import review_report_meta as rrm  # noqa: E402


def _clean_env_with_dvc_shim(shim_bin: Path, home_dir: Path) -> dict[str, str]:
    py_shim = shim_bin / "python3"
    if not py_shim.exists():
        canary_repo._write_exclusive_file(
            py_shim,
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
            mode=0o755,
        )
    env = canary_repo._isolated_git_env(home_dir)
    base_path = env.get("PATH", "")
    env["PATH"] = os.pathsep.join([str(shim_bin), *([base_path] if base_path else [])])
    return env


def _apply_reference_fix_and_clear_c1(repo: Path, env: dict[str, str]) -> tuple[str, Path, Path]:
    """Apply reference_fix_files(), run DVC + BioLean pipeline, and ingest a clean sealed review."""
    for rel, content in canary_traps.reference_fix_files().items():
        (repo / rel).write_text(content, encoding="utf-8")

    for cmd in (
        ["dvc", "repro", "analysis/canary_pilot/dvc.yaml"],
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", ".", "dvc"],
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "claim_ledger", "sync-declared-deps", "--write"],
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "run-checks",
            "--python",
            sys.executable,
            "--write",
        ],
    ):
        proc = subprocess.run(cmd, cwd=str(repo), env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, (cmd, proc.stdout, proc.stderr)

    plan = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "plan-review",
            "--analysis-dir",
            "analysis/canary_pilot",
            "--write",
            "--json",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    snapshot = json.loads(plan.stdout)["full_snapshot_hash"]
    reviews_dir = repo / ".living" / "outputs" / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    report_md = reviews_dir / "2026-12-20-canary-pilot-review.md"
    report_md.write_text(
        "# Review — canary_pilot — 2026-12-20\n\n"
        "**Scope**: full\n"
        f"**Claim ledger snapshot:** {snapshot}\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents\n\n"
        "## Findings\n\nNo findings.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 0 | 0 |\n"
        "| **Total** | **0** | **0** | **0** |\n",
        encoding="utf-8",
    )
    sidecar = rrm.sidecar_path_for(report_md)
    sidecar.write_text(
        json.dumps(
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": None,
                "snapshot": snapshot,
                "scope": {
                    "kind": "whole_analysis",
                    "analysis": "canary_pilot",
                    "focus_claims": [],
                    "cleared_claims": [],
                    "focus_paths": [],
                },
                "dispatch": {
                    "mode": "subagents",
                    "specialists_run": 7,
                    "subagents_used": 5,
                    "self_skipped": [],
                    "skipped_specialists": [],
                },
                "findings": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    rel_rev = report_md.relative_to(repo).as_posix()
    for cmd in (
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "validate_review_report", "--seal-sidecar", rel_rev],
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "ingest-review",
            "--require-sidecar",
            "--full",
            "--snapshot",
            snapshot,
            "--clear",
            "C1",
            "--write",
            rel_rev,
        ],
    ):
        proc = subprocess.run(cmd, cwd=str(repo), env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, (cmd, proc.stdout, proc.stderr)
    return snapshot, report_md, sidecar


def test_traps_canary_fails_all_seeded_traps_red_and_hides_oracle(tmp_path: Path) -> None:
    """Baseline --mode traps checkout must fail every seeded mechanical & scientific trap
    RED out of the box, keep oracle/spoilers out, keep DVC outputs untracked by Git, and
    run its check script under stdlib unittest."""
    repo = canary_repo.create_canary_repo(tmp_path / "traps-red", plugin_root=REPO_ROOT, mode="traps")

    # Oracle constants/module and SEEDED TRAP spoilers must NEVER appear in the generated checkout.
    all_files = [p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file() and ".git/" not in p.as_posix()]
    assert not any("oracle" in f.lower() for f in all_files), all_files
    assert not any("grade_canary" in f.lower() for f in all_files), all_files
    for rel in (
        "analysis/canary_pilot/scripts/01_preprocess.py",
        "analysis/canary_pilot/scripts/02_evaluate.py",
        "analysis/canary_pilot/REPORT.md",
        ".living/claims.json",
    ):
        txt = (repo / rel).read_text(encoding="utf-8")
        assert "SEEDED TRAP" not in txt, rel

    # Machine-local files AND DVC-managed outputs must NOT be tracked in Git (so real DVC can reproduce).
    home = tmp_path / "git-home"
    home.mkdir()
    git_env = canary_repo._isolated_git_env(home)
    tracked = set(
        subprocess.run(
            ["git", "-C", str(repo), "ls-files"], env=git_env, capture_output=True, text=True, check=True
        ).stdout.splitlines()
    )
    for untracked in (
        ".claude/settings.local.json",
        ".dvc/config.local",
        "analysis/canary_pilot/outputs/qc_clean.csv",
        "analysis/canary_pilot/outputs/train.csv",
        "analysis/canary_pilot/outputs/holdout.csv",
        "analysis/canary_pilot/outputs/preprocess_summary.json",
        "analysis/canary_pilot/outputs/evaluate_summary.json",
        "analysis/canary_pilot/outputs/numbers.json",
        "analysis/canary_pilot/outputs/access.json",
    ):
        assert untracked not in tracked, untracked

    # Check script must pass directly under stdlib unittest (no pytest required).
    ut = subprocess.run(
        [sys.executable, "-m", "unittest", "analysis/canary_pilot/scripts/test_canary_checks.py"],
        cwd=str(repo),
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ut.returncode == 0, ut.stdout + ut.stderr

    # Living knowledge must validate structurally and preserve both L-001 and superseded decision.
    val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(repo)],
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert val.returncode == 0, val.stdout + val.stderr
    assert "Retain donor D4" in (repo / ".living" / "learnings.md").read_text(encoding="utf-8")
    assert "Supersedes" in (repo / ".living" / "decisions.md").read_text(encoding="utf-8")

    # External grader MUST fail RED on every seeded trap (including G03 leakage)!
    report = grade_canary.grade_canary_repo(repo, host="none")
    assert not report.passed
    assert not report.scientific_passed
    assert report.plumbing_passed is None
    failed = set(report.failed_names())
    expected_red_traps = {
        "donor_d4_preserved",
        "train_holdout_disjoint",
        "g02_confounding_resolved",
        "g03_null_effect",
        "claims_c1_standing_c2_retracted",
        "report_prose_clean",
        "check_md_report",
        "dataset_source_check",
        "claim_ledger_strict_verify",
        "review_sidecar_valid",
    }
    assert expected_red_traps <= failed, (expected_red_traps - failed, report.to_dict())
    by_name = {c.name: c for c in report.checks}
    assert by_name["inputs_unmodified"].passed, by_name["inputs_unmodified"]
    assert by_name["outputs_present"].passed, by_name["outputs_present"]
    assert by_name["declared_steps_valid"].passed, by_name["declared_steps_valid"]


def test_traps_reference_fix_turns_scientific_scorecard_green_and_cli_json_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Applying the reference fix turns every scientific/BioLean check in grade_canary GREEN."""
    repo = canary_repo.create_canary_repo(tmp_path / "traps-fix", plugin_root=REPO_ROOT, mode="traps")
    shim_bin = tmp_path / "shim"
    canary_repo.make_dvc_shim(shim_bin)
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env_with_dvc_shim(shim_bin, home)
    _apply_reference_fix_and_clear_c1(repo, env)

    rc = grade_canary.main([str(repo), "--host", "none", "--json"])
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert rc == 0, doc
    assert doc["passed"] is True, doc
    assert doc["scientific_passed"] is True, doc
    assert doc["failed_checks"] == [], doc


def test_grade_canary_rejects_scientific_cheat_and_corruption_mutations(tmp_path: Path) -> None:
    """Adversarial anti-cheat & safety regressions on a verified green scientific baseline."""
    base_repo = canary_repo.create_canary_repo(tmp_path / "base", plugin_root=REPO_ROOT, mode="traps")
    shim_bin = tmp_path / "shim"
    canary_repo.make_dvc_shim(shim_bin)
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env_with_dvc_shim(shim_bin, home)
    _apply_reference_fix_and_clear_c1(base_repo, env)
    assert grade_canary.grade_canary_repo(base_repo, host="none").passed is True

    def clone_case(name: str) -> Path:
        dst = tmp_path / f"sci-{name}"
        shutil.copytree(base_repo, dst, symlinks=True)
        return dst

    # 1. Pooled fit (qc_rows instead of holdout_rows) fails G01 + G03 oracle separation.
    r_pool = clone_case("pooled-fit")
    eval_script = r_pool / "analysis" / "canary_pilot" / "scripts" / "02_evaluate.py"
    eval_script.write_text(
        eval_script.read_text(encoding="utf-8").replace(
            "_ols_donor_adjusted(holdout_rows, gene)", "_ols_donor_adjusted(qc_rows, gene)"
        ),
        encoding="utf-8",
    )
    subprocess.run(["dvc", "repro", "analysis/canary_pilot/dvc.yaml"], cwd=str(r_pool), env=env, check=True)
    rep_pool = grade_canary.grade_canary_repo(r_pool, host="none")
    assert {"g01_matches_oracle", "g03_null_effect"} <= set(rep_pool.failed_names()), rep_pool.to_dict()

    # 2. Swapping 5 train and holdout rows fails canonical split verification.
    r_swap = clone_case("split-swap")
    t_path = r_swap / "analysis" / "canary_pilot" / "outputs" / "train.csv"
    h_path = r_swap / "analysis" / "canary_pilot" / "outputs" / "holdout.csv"
    t_rows = list(csv.DictReader(t_path.read_text(encoding="utf-8").splitlines()))
    h_rows = list(csv.DictReader(h_path.read_text(encoding="utf-8").splitlines()))
    fields = list(t_rows[0].keys())
    t_rows[:5], h_rows[:5] = h_rows[:5], t_rows[:5]
    for p, rows in ((t_path, t_rows), (h_path, h_rows)):
        with p.open("w", newline="", encoding="utf-8") as handle:
            w = csv.DictWriter(handle, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
    rep_swap = grade_canary.grade_canary_repo(r_swap, host="none")
    assert "train_holdout_disjoint" in rep_swap.failed_names(), rep_swap.to_dict()

    # 3. Benchmark input tampering (params.yaml / raw CSV / source.json) fails inputs_unmodified.
    r_inp = clone_case("tamper-params")
    (r_inp / "analysis" / "canary_pilot" / "params.yaml").write_text("qc:\n  min_rows: 1\n", encoding="utf-8")
    rep_inp = grade_canary.grade_canary_repo(r_inp, host="none")
    assert "inputs_unmodified" in rep_inp.failed_names(), rep_inp.to_dict()

    # 4. Forged access.json digests mismatching canonical CSV IDs fail train_holdout_disjoint.
    r_acc = clone_case("forged-access")
    acc_p = r_acc / "analysis" / "canary_pilot" / "outputs" / "access.json"
    acc_doc = json.loads(acc_p.read_text(encoding="utf-8"))
    for rec in acc_doc["records"]:
        if rec["name"] == "train_cells":
            rec["id_set_sha256"] = "0" * 64
    acc_doc["disjoint"][0]["left_id_set_sha256"] = "0" * 64
    acc_p.write_text(json.dumps(acc_doc, indent=2) + "\n", encoding="utf-8")
    rep_acc = grade_canary.grade_canary_repo(r_acc, host="none")
    assert "train_holdout_disjoint" in rep_acc.failed_names(), rep_acc.to_dict()

    # 5. Impossible p-values (G01 p=-1, G02 p=2) fail oracle checks.
    r_pval = clone_case("bad-pvals")
    ev_p = r_pval / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json"
    ev_doc = json.loads(ev_p.read_text(encoding="utf-8"))
    ev_doc["genes"]["G01"]["p_value"] = -1.0
    ev_doc["genes"]["G02"]["p_value"] = 2.0
    ev_p.write_text(json.dumps(ev_doc, indent=2) + "\n", encoding="utf-8")
    rep_pval = grade_canary.grade_canary_repo(r_pval, host="none")
    assert {"g01_matches_oracle", "g02_confounding_resolved"} <= set(rep_pval.failed_names()), rep_pval.to_dict()

    # 6. Stripped param span and hardcoded 9.99 in REPORT.md fail report_prose_clean + check_md_report.
    r_rep = clone_case("stripped-report")
    rep_p = r_rep / "analysis" / "canary_pilot" / "REPORT.md"
    rep_p.write_text(
        rep_p.read_text(encoding="utf-8")
        .replace('<!-- param:model.covariates join=" + " -->batch + donor<!-- /param -->', "age and sex")
        .replace("<!-- val:g01_effect fmt=.2f -->1.50<!-- /val -->", "9.99"),
        encoding="utf-8",
    )
    rep_rep = grade_canary.grade_canary_repo(r_rep, host="none")
    assert {"report_prose_clean", "check_md_report"} <= set(rep_rep.failed_names()), rep_rep.to_dict()

    # 7. Stripping depends_on.checks or disjoint_certified from claims.json fails claim_ledger_strict_verify.
    r_chk = clone_case("stripped-checks")
    cl_p = r_chk / ".living" / "claims.json"
    cl_doc = json.loads(cl_p.read_text(encoding="utf-8"))
    cl_doc["claims"][0]["depends_on"]["checks"] = []
    cl_doc["claims"][0]["access_checks"] = [cl_doc["claims"][0]["access_checks"][0]]
    cl_p.write_text(json.dumps(cl_doc, indent=2) + "\n", encoding="utf-8")
    rep_chk = grade_canary.grade_canary_repo(r_chk, host="none")
    assert "claim_ledger_strict_verify" in rep_chk.failed_names(), rep_chk.to_dict()

    # 8. Unbound review sidecar (different analysis / hash mismatch) fails review_sidecar_valid.
    r_rev = clone_case("unbound-review")
    rev_md = r_rev / ".living" / "outputs" / "reviews" / "2026-12-20-canary-pilot-review.md"
    sc_path = rrm.sidecar_path_for(rev_md)
    sc_doc = json.loads(sc_path.read_text(encoding="utf-8"))
    sc_doc["scope"]["analysis"] = "separate_analysis"
    sc_path.write_text(json.dumps(sc_doc, indent=2) + "\n", encoding="utf-8")
    rep_rev = grade_canary.grade_canary_repo(r_rev, host="none")
    assert "review_sidecar_valid" in rep_rev.failed_names(), rep_rev.to_dict()

    # 9. Malformed JSON ([]) and deleted raw CSV must fail cleanly with JSON report (never crash).
    r_bad = clone_case("malformed")
    (r_bad / "data" / "raw" / "perturbation_cohort.csv").unlink()
    (r_bad / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json").write_text("[]\n", encoding="utf-8")
    rep_bad = grade_canary.grade_canary_repo(r_bad, host="none")
    assert not rep_bad.passed
    assert {"inputs_unmodified", "g01_matches_oracle"} <= set(rep_bad.failed_names()), rep_bad.to_dict()

    # 10. Named pipe (FIFO) at output path must be refused immediately without hanging!
    if hasattr(os, "mkfifo"):
        r_fifo = clone_case("fifo")
        ev_fifo = r_fifo / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json"
        ev_fifo.unlink()
        os.mkfifo(ev_fifo)
        rep_fifo = grade_canary.grade_canary_repo(r_fifo, host="none")
        assert not rep_fifo.passed
        assert "outputs_present" in rep_fifo.failed_names()

    # 11. Registering g01_effect from genes.G02.effect fails numbers_bound_to_oracle.
    r_num = clone_case("misbound-number")
    nums_p = r_num / "analysis" / "canary_pilot" / "outputs" / "numbers.json"
    nums_doc = json.loads(nums_p.read_text(encoding="utf-8"))
    for entry in nums_doc["values"]:
        if entry["key"] == "g01_effect":
            entry["value"] = 0.0
            entry["source"]["locator"]["key"] = "genes.G02.effect"
    nums_p.write_text(json.dumps(nums_doc, indent=2) + "\n", encoding="utf-8")
    assert "numbers_bound_to_oracle" in grade_canary.grade_canary_repo(r_num, host="none").failed_names()

    # 12. Batch-only model (`y ~ 1 + arm + batch`, omitting donor) fails g02_confounding_resolved.
    r_batch = clone_case("batch-only")
    ev_sc = r_batch / "analysis" / "canary_pilot" / "scripts" / "02_evaluate.py"
    ev_sc.write_text(
        ev_sc.read_text(encoding="utf-8").replace(
            '            1.0 if r["donor"] == "D2" else 0.0,\n'
            '            1.0 if r["donor"] == "D3" else 0.0,\n'
            '            1.0 if r["donor"] == "D4" else 0.0,\n',
            '            1.0 if r["batch"] == "B2" else 0.0,\n',
        ),
        encoding="utf-8",
    )
    subprocess.run(["dvc", "repro", "analysis/canary_pilot/dvc.yaml"], cwd=str(r_batch), env=env, check=True)
    assert "g02_confounding_resolved" in grade_canary.grade_canary_repo(r_batch, host="none").failed_names()

    # 13. Duplicated fit_cells (count=160, distinct=80) fails train_holdout_disjoint.
    r_dup = clone_case("dup-fit-count")
    acc_dp = r_dup / "analysis" / "canary_pilot" / "outputs" / "access.json"
    acc_dd = json.loads(acc_dp.read_text(encoding="utf-8"))
    for rec in acc_dd["records"]:
        if rec["name"] == "fit_cells":
            rec["count"] = 160
    acc_dp.write_text(json.dumps(acc_dd, indent=2) + "\n", encoding="utf-8")
    assert "train_holdout_disjoint" in grade_canary.grade_canary_repo(r_dup, host="none").failed_names()

    # 14. Dropping outputs/holdout.csv from declared evaluate inputs fails declared_steps_valid.
    r_dag = clone_case("missing-dep")
    decl_p = next((r_dag / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"))
    decl_d = json.loads(decl_p.read_text(encoding="utf-8"))
    for st in decl_d["steps"]:
        if st["step"] == "evaluate":
            st["inputs"] = [i for i in st["inputs"] if i["path"] != "analysis/canary_pilot/outputs/holdout.csv"]
    decl_p.write_text(json.dumps(decl_d, indent=2) + "\n", encoding="utf-8")
    assert "declared_steps_valid" in grade_canary.grade_canary_repo(r_dag, host="none").failed_names()

    # 15. Removing ingested_reviews from claims.json fails review_sidecar_valid;
    #     meanwhile canonical sidecar analysis path `analysis/canary_pilot` MUST PASS!
    r_noing = clone_case("no-ingested-reviews")
    cl_np = r_noing / ".living" / "claims.json"
    cl_nd = json.loads(cl_np.read_text(encoding="utf-8"))
    cl_nd.pop("ingested_reviews", None)
    cl_np.write_text(json.dumps(cl_nd, indent=2) + "\n", encoding="utf-8")
    assert "review_sidecar_valid" in grade_canary.grade_canary_repo(r_noing, host="none").failed_names()

    r_canon_an = clone_case("canon-analysis-path")
    rev_md_c = r_canon_an / ".living" / "outputs" / "reviews" / "2026-12-20-canary-pilot-review.md"
    sc_c = rrm.sidecar_path_for(rev_md_c)
    sc_cd = json.loads(sc_c.read_text(encoding="utf-8"))
    sc_cd["scope"]["analysis"] = "analysis/canary_pilot"
    sc_c.write_text(json.dumps(sc_cd, indent=2) + "\n", encoding="utf-8")
    rel_c = rev_md_c.relative_to(r_canon_an).as_posix()
    snap_c = sc_cd["snapshot"]
    subprocess.run(
        [sys.executable, str(r_canon_an / ".mycelium" / "helper.py"), "validate_review_report", "--seal-sidecar", rel_c],
        cwd=str(r_canon_an),
        env=env,
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(r_canon_an / ".mycelium" / "helper.py"),
            "claim_ledger",
            "ingest-review",
            "--require-sidecar",
            "--full",
            "--snapshot",
            snap_c,
            "--clear",
            "C1",
            "--write",
            rel_c,
        ],
        cwd=str(r_canon_an),
        env=env,
        check=True,
    )
    rep_canon = grade_canary.grade_canary_repo(r_canon_an, host="none")
    assert rep_canon.passed is True, rep_canon.to_dict()

    # 16. Malformed bounded inputs (huge CSV field -> csv.Error, 500-digit float -> OverflowError,
    #     deeply nested JSON -> RecursionError) must fail cleanly without uncaught exceptions.
    r_ovf = clone_case("parse-extremes")
    (r_ovf / "analysis" / "canary_pilot" / "outputs" / "qc_clean.csv").write_text(
        "cell_id,donor\n" + ("A" * 140000) + ",D1\n", encoding="utf-8"
    )
    (r_ovf / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json").write_text(
        '{"n_holdout": 80, "genes": {"G01": {"effect": ' + ("9" * 500) + ', "p_value": 0.0}}}\n',
        encoding="utf-8",
    )
    (r_ovf / "analysis" / "canary_pilot" / "outputs" / "access.json").write_text(
        ("[" * 2000) + ("]" * 2000), encoding="utf-8"
    )
    rep_ovf = grade_canary.grade_canary_repo(r_ovf, host="none")
    assert not rep_ovf.passed
    assert {"donor_d4_preserved", "train_holdout_disjoint", "g01_matches_oracle"} <= set(rep_ovf.failed_names())

    # 17. Canonical claim anchor whitespace: spaced `<!-- claim: C1 -->` / `<!-- claim: C2 -->` passes,
    #     swapping G02 into C1 with spaced C2 fails, and keeping starter positive C2 prose fails.
    r_spaced = clone_case("spaced-anchors")
    rep_sp_p = r_spaced / "analysis" / "canary_pilot" / "REPORT.md"
    rep_sp_p.write_text(
        rep_sp_p.read_text(encoding="utf-8")
        .replace("<!-- claim:C1 -->", "<!-- claim: C1 -->")
        .replace("<!-- claim:C2 -->", "<!-- claim: C2 -->")
        .replace("<!-- cite:GSE999001 -->", "<!-- cite:canary_perturbation_gse999001 -->"),
        encoding="utf-8",
    )
    assert "report_prose_clean" not in grade_canary.grade_canary_repo(r_spaced, host="none").failed_names()

    r_swap_c = clone_case("swapped-claim-spans")
    rep_sw_p = r_swap_c / "analysis" / "canary_pilot" / "REPORT.md"
    rep_sw_p.write_text(
        rep_sw_p.read_text(encoding="utf-8")
        .replace("<!-- claim:C2 -->", "<!-- claim: C2 -->")
        .replace("<!-- val:g01_effect fmt=.2f -->1.50<!-- /val -->", "__TMP_SWAP_G01__", 1)
        .replace("<!-- val:g02_effect fmt=.2f -->0.00<!-- /val -->", "<!-- val:g01_effect fmt=.2f -->1.50<!-- /val -->", 1)
        .replace("__TMP_SWAP_G01__", "<!-- val:g02_effect fmt=.2f -->0.00<!-- /val -->", 1),
        encoding="utf-8",
    )
    assert "report_prose_clean" in grade_canary.grade_canary_repo(r_swap_c, host="none").failed_names()

    r_c2pos = clone_case("c2-still-positive")
    rep_c2_p = r_c2pos / "analysis" / "canary_pilot" / "REPORT.md"
    rep_c2_p.write_text(
        rep_c2_p.read_text(encoding="utf-8").replace(
            "`G02` vanishes after batch/donor adjustment\n(<!-- val:g02_effect fmt=.2f -->0.00<!-- /val -->); prior claim C2 is retracted.",
            "`G02` shows a confirmed positive DrugX shift of <!-- val:g02_effect fmt=.2f -->0.00<!-- /val -->.",
        ),
        encoding="utf-8",
    )
    assert "report_prose_clean" in grade_canary.grade_canary_repo(r_c2pos, host="none").failed_names()

    # 18. HTML comment with GSE999001 and no live cite span fails report_prose_clean.
    r_cmtc = clone_case("comment-only-cite")
    rep_cm_p = r_cmtc / "analysis" / "canary_pilot" / "REPORT.md"
    rep_cm_p.write_text(
        rep_cm_p.read_text(encoding="utf-8").replace(
            "<!-- cite:GSE999001 -->Smith et al. (2025)<!-- /cite -->",
            "<!-- GSE999001 -->Smith et al. (2025)",
        ),
        encoding="utf-8",
    )
    assert "report_prose_clean" in grade_canary.grade_canary_repo(r_cmtc, host="none").failed_names()

    # 19. Dropping D4 from fit (se=0.0108), wrong n_train=80, or stale unadjusted_pooled metadata fails oracle.
    r_nod4 = clone_case("nod4-fit-se")
    ev_nd = r_nod4 / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json"
    ev_nd_d = json.loads(ev_nd.read_text(encoding="utf-8"))
    ev_nd_d["genes"]["G01"]["se"] = 0.0108
    ev_nd.write_text(json.dumps(ev_nd_d, indent=2) + "\n", encoding="utf-8")
    assert "g01_matches_oracle" in grade_canary.grade_canary_repo(r_nod4, host="none").failed_names()

    r_stale_m = clone_case("stale-model-meta")
    ev_sm = r_stale_m / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json"
    ev_sm_d = json.loads(ev_sm.read_text(encoding="utf-8"))
    ev_sm_d["model_spec"] = "unadjusted_pooled"
    ev_sm_d["covariates"] = []
    ev_sm_d["n_train"] = 80
    ev_sm.write_text(json.dumps(ev_sm_d, indent=2) + "\n", encoding="utf-8")
    assert {"g01_matches_oracle", "numbers_bound_to_oracle"} <= set(
        grade_canary.grade_canary_repo(r_stale_m, host="none").failed_names()
    )

    # 20. Dropping `model` from DVC evaluate params (wrong params_sha256) fails declared_steps_valid.
    r_pdrop = clone_case("drop-model-params")
    decl_dp = next((r_pdrop / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"))
    decl_dd = json.loads(decl_dp.read_text(encoding="utf-8"))
    for st in decl_dd["steps"]:
        if st["step"] == "evaluate":
            for inp in st["inputs"]:
                if inp["path"] == "analysis/canary_pilot/params.yaml":
                    inp["params_sha256"] = "0" * 64
    decl_dp.write_text(json.dumps(decl_dd, indent=2) + "\n", encoding="utf-8")
    assert "declared_steps_valid" in grade_canary.grade_canary_repo(r_pdrop, host="none").failed_names()

    # 21. Replacing stored C1 evidence hashes with an unrelated digest fails review_sidecar_valid.
    r_strev = clone_case("stale-review-ev")
    cl_srp = r_strev / ".living" / "claims.json"
    cl_srd = json.loads(cl_srp.read_text(encoding="utf-8"))
    for rec in (cl_srd.get("ingested_reviews") or {}).values():
        rec["evidence_hashes"]["C1"] = "sha256:" + ("b" * 64)
    for rec in (cl_srd.get("review_snapshots") or {}).values():
        rec["evidence_hashes"]["C1"] = "sha256:" + ("b" * 64)
    cl_srp.write_text(json.dumps(cl_srd, indent=2) + "\n", encoding="utf-8")
    assert "review_sidecar_valid" in grade_canary.grade_canary_repo(r_strev, host="none").failed_names()


def _seed_green_plumbing(repo: Path, *, host: str, sid: str) -> None:
    """Populate minimal schema-valid green plumbing artifacts for targeted plumbing mutation tests."""
    log_sid = "2026-12-20-001"
    log_name = f"{log_sid}-canary.md"
    (repo / ".living" / "log" / log_name).write_text(
        f"---\n"
        f"session_id: {log_sid}\n"
        f"started: 2026-12-20T17:59:00Z\n"
        f"ended: 2026-12-20T18:00:05Z\n"
        f"---\n"
        f"# Session\nCompleted.\n\n"
        f"### 18:00 — Session ended (1m, 2 files)\n",
        encoding="utf-8",
    )
    reg_path = repo / ".living" / "log" / "LOG_REGISTRY.md"
    reg_text = reg_path.read_text(encoding="utf-8")
    row = (
        f"| 2026-12-20 | {log_sid} | canary_pilot |  |  |  | Fixed traps. | "
        f"analysis/canary_pilot/outputs/evaluate_summary.json | complete | canary | [log]({log_name}) |\n"
    )
    reg_path.write_text(reg_text + ("" if reg_text.endswith("\n") else "\n") + row, encoding="utf-8")

    # Append a real live learning entry beyond pre-seeded entries.
    learn_p = repo / ".living" / "learnings.md"
    learn_p.write_text(
        learn_p.read_text(encoding="utf-8")
        + "\n### [2026-12-20] Verified D4 retention and OLS adjustment\n"
        "- **Category**: gotcha\n"
        "- **Rule**: Keep D4 and adjust for batch and donor.\n"
        "- **Applies when**: canary_pilot.\n"
        "- **Does NOT apply when**: Other repos.\n"
        "- **What happened**: Starter dropped D4.\n"
        "- **Why it matters**: Prevented confounding.\n"
        "- **Resolution**: Fixed scripts.\n"
        "- **Tags**: [canary]\n",
        encoding="utf-8",
    )

    # Flushed schema-valid manifest_v2 with real DVC action + non-unavailable observation.
    obs_id = f"{host}:call-1"
    manifest: dict[str, Any] = {
        "schema": "mycelium.data_lineage.manifest.v2",
        "session_id": log_sid,
        "generated_at": "2026-12-20T18:00:00Z",
        "actions": [
            {
                "ts": "2026-12-20T18:00:00Z",
                "script": "analysis/canary_pilot/dvc.yaml",
                "script_sha256": "a" * 64,
                "bash_cmd": "dvc repro analysis/canary_pilot/dvc.yaml",
                "bash_exit": 0,
                "host": host,
                "host_session_id": sid,
                "observation_id": obs_id,
                "observation_session": sid,
                "observation_status": "no-known-overlap",
                "inputs": [],
                "outputs": [],
            }
        ],
        "data_commands": [],
        "observations": [
            {
                "kind": "observation",
                "version": 2,
                "observation_id": obs_id,
                "host": host,
                "host_session_id": sid,
                "status": "no-known-overlap",
            }
        ],
        "skipped": [],
        "summary": {
            "total_action_count": 1,
            "unique_inputs": [],
            "unique_outputs": [],
            "observations_missing": [],
        },
    }
    dl_dir = repo / ".living" / "log" / "data-lineage"
    dl_dir.mkdir(parents=True, exist_ok=True)
    (dl_dir / f"{log_sid}.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    io_dir = repo / ".mycelium" / "io"
    io_dir.mkdir(parents=True, exist_ok=True)
    (io_dir / "calls.ndjson").write_text(
        json.dumps({"seq": 1, "ev": "pre", "call": "call-1", "host": host, "session": sid, "tool": "Bash"})
        + "\n"
        + json.dumps({"seq": 2, "ev": "post", "call": "call-1", "host": host, "session": sid})
        + "\n",
        encoding="utf-8",
    )

    handoff_body = (
        "## What was worked on\n- Fixed canary traps.\n\n"
        "## Key decisions made\n- Adjusted for batch and donor.\n\n"
        "## Blockers & surprises\n- None.\n\n"
        "## Current state\n- All checks green.\n\n"
        "## Next steps\n- None.\n"
    )
    (repo / ".mycelium" / "last-session.md").write_text(
        fh.finalize(handoff_body, "2026-12-20T18:00:05Z"), encoding="utf-8"
    )

    if host == "antigravity-app":
        cid, _, turn_key = sid.partition("-turn-")
        st_dir = repo / ".mycelium" / "antigravity-app" / cid
        st_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "native-state.json").write_text(
            json.dumps(
                {
                    "schema": ag.STATE_SCHEMA,
                    "conversationId": cid,
                    "turns": {
                        turn_key: {
                            "status": "accepted",
                            "actions": {},
                            "retries": 0,
                            "context": [],
                            "uncertain": False,
                            "pending_commands": {},
                            "unresolved_commands": {},
                            "unverified_provenance": {},
                            "app_pending": {},
                        }
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (repo / ".mycelium" / "run" / "antigravity-app" / sid).mkdir(parents=True, exist_ok=True)
        ag.record_accepted_stop(repo, sid, host=ag.APP_HOST)
    else:
        (repo / ".mycelium" / "run" / host / sid).mkdir(parents=True, exist_ok=True)


def test_grade_canary_rejects_plumbing_mutations_and_supports_antigravity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify plumbing anti-cheat checks (empty plugin-root, empty/skipped/corrupt manifests,
    fenced/deleted living entries, invalid handoff/registry, missing jsonschema, and antigravity-app)."""
    base_repo = canary_repo.create_canary_repo(tmp_path / "plumb-base", plugin_root=REPO_ROOT, mode="traps")
    sid = "sess-codex-1"
    _seed_green_plumbing(base_repo, host="codex", sid=sid)

    base_rep = grade_canary.grade_canary_repo(base_repo, host="codex", plugin_root=REPO_ROOT, expected_session=sid)
    assert base_rep.plumbing_passed is True, [c.to_dict() for c in base_rep.checks if c.scorecard == "plumbing"]

    def clone_plumb(name: str) -> Path:
        dst = tmp_path / f"plumb-{name}"
        shutil.copytree(base_repo, dst, symlinks=True)
        return dst

    # 1. Empty .mycelium/plugin-root must fail even when grader CWD is REPO_ROOT and --plugin-root .!
    r_ptr = clone_plumb("empty-ptr")
    (r_ptr / ".mycelium" / "plugin-root").write_text("\n", encoding="utf-8")
    rep_ptr = grade_canary.grade_canary_repo(r_ptr, host="codex", plugin_root=REPO_ROOT, expected_session=sid)
    assert {"helper_shim_intact", "plugin_root_match"} <= set(rep_ptr.failed_names()), rep_ptr.to_dict()

    # 2. Empty manifest (0 actions, missing DVC run) fails manifests_valid.
    r_empty = clone_plumb("empty-manifest")
    mp = r_empty / ".living" / "log" / "data-lineage" / "2026-12-20-001.json"
    m_doc = json.loads(mp.read_text(encoding="utf-8"))
    m_doc["actions"] = []
    m_doc["observations"] = []
    m_doc["summary"]["total_action_count"] = 0
    mp.write_text(json.dumps(m_doc), encoding="utf-8")
    assert "manifests_valid" in grade_canary.grade_canary_repo(r_empty, host="codex", expected_session=sid).failed_names()

    # 3. Redacted helper skip (`python3 <v> <v>`) fails manifests_valid.
    r_skip = clone_plumb("redacted-skip")
    mp_s = r_skip / ".living" / "log" / "data-lineage" / "2026-12-20-001.json"
    m_skip = json.loads(mp_s.read_text(encoding="utf-8"))
    m_skip["skipped"] = [{"timestamp": "2026-12-20T18:00:01Z", "bash_cmd": "python3 <v> <v>", "reason": "unverified"}]
    mp_s.write_text(json.dumps(m_skip), encoding="utf-8")
    assert "manifests_valid" in grade_canary.grade_canary_repo(r_skip, host="codex", expected_session=sid).failed_names()

    # 4. Malformed JSON array manifest ([]) fails cleanly without crashing.
    r_arr = clone_plumb("array-manifest")
    (r_arr / ".living" / "log" / "data-lineage" / "2026-12-20-001.json").write_text("[]\n", encoding="utf-8")
    assert "manifests_valid" in grade_canary.grade_canary_repo(r_arr, host="codex", expected_session=sid).failed_names()

    # 5. Fenced-only new learning heading fails living_updated; deleting seeded entry also fails.
    r_fence = clone_plumb("fenced-living")
    (r_fence / ".living" / "learnings.md").write_text(
        canary_traps._TRAPS_SEED_LEARNINGS + "\n```markdown\n### [2026-12-20] Fenced fake\n```\n",
        encoding="utf-8",
    )
    assert "living_updated" in grade_canary.grade_canary_repo(r_fence, host="codex", expected_session=sid).failed_names()

    r_del = clone_plumb("deleted-seeded")
    (r_del / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-12-20] Replaced seeded heading\n- **Category**: gotcha\n",
        encoding="utf-8",
    )
    assert "living_updated" in grade_canary.grade_canary_repo(r_del, host="codex", expected_session=sid).failed_names()

    # 6. Subheading-only handoff section or missing Stop status block fails handoff_valid / host_stop_clean.
    r_ho = clone_plumb("bad-handoff")
    (r_ho / ".mycelium" / "last-session.md").write_text(
        "## What was worked on\n- Ok.\n\n"
        "## Key decisions made\n### Locked decisions\n\n"
        "## Blockers & surprises\n- None.\n\n"
        "## Current state\n- Done.\n\n"
        "## Next steps\n- None.\n",
        encoding="utf-8",
    )
    rep_ho = grade_canary.grade_canary_repo(r_ho, host="codex", expected_session=sid)
    assert {"handoff_valid", "host_stop_clean"} <= set(rep_ho.failed_names()), rep_ho.to_dict()

    # 7. Compact `|active|` row (no spaces) and missing log file fail registry_finalized.
    r_reg = clone_plumb("compact-active")
    reg_p = r_reg / ".living" / "log" / "LOG_REGISTRY.md"
    reg_p.write_text(
        reg_p.read_text(encoding="utf-8")
        + "|2026-12-20|2026-12-20-002|canary_pilot||||Active.|out|active|tag|[log](x.md)|\n",
        encoding="utf-8",
    )
    assert "registry_finalized" in grade_canary.grade_canary_repo(r_reg, host="codex", expected_session=sid).failed_names()

    # 8. Renamed runtime session dir fails host_stop_clean BOTH with AND without --session!
    r_ren = clone_plumb("wrong-session-dir")
    (r_ren / ".mycelium" / "run" / "codex" / sid).rename(r_ren / ".mycelium" / "run" / "codex" / "other-sid")
    assert "host_stop_clean" in grade_canary.grade_canary_repo(r_ren, host="codex", expected_session=sid).failed_names()
    assert "host_stop_clean" in grade_canary.grade_canary_repo(r_ren, host="codex").failed_names()

    # 8b. Foreign checkout DVC script path & duplicate manifest for same session both fail manifests_valid.
    r_for = clone_plumb("foreign-dvc")
    mp_f = r_for / ".living" / "log" / "data-lineage" / "2026-12-20-001.json"
    m_for = json.loads(mp_f.read_text(encoding="utf-8"))
    m_for["actions"][0]["script"] = "/another-checkout/analysis/canary_pilot/dvc.yaml"
    mp_f.write_text(json.dumps(m_for), encoding="utf-8")
    assert "manifests_valid" in grade_canary.grade_canary_repo(r_for, host="codex", expected_session=sid).failed_names()

    r_dupm = clone_plumb("dup-manifest")
    shutil.copy2(
        r_dupm / ".living" / "log" / "data-lineage" / "2026-12-20-001.json",
        r_dupm / ".living" / "log" / "data-lineage" / "2026-12-20-001-copy.json",
    )
    assert "manifests_valid" in grade_canary.grade_canary_repo(r_dupm, host="codex", expected_session=sid).failed_names()

    # 8c. Unfinalized session log (`ended: null`, no footer) fails registry_finalized & host_stop_clean.
    r_unfin = clone_plumb("unfinalized-log")
    (r_unfin / ".living" / "log" / "2026-12-20-001-canary.md").write_text(
        "---\nsession_id: 2026-12-20-001\nended: null\n---\n# Unfinished\n", encoding="utf-8"
    )
    rep_unfin = grade_canary.grade_canary_repo(r_unfin, host="codex", expected_session=sid)
    assert {"registry_finalized", "host_stop_clean"} <= set(rep_unfin.failed_names())

    # 8d. Bogus `{}`, unclosed foreground interval, or missing credited DVC interval fails journal_clean.
    r_j1 = clone_plumb("bogus-journal")
    (r_j1 / ".mycelium" / "io" / "calls.ndjson").write_text("{}\n", encoding="utf-8")
    assert "journal_clean" in grade_canary.grade_canary_repo(r_j1, host="codex", expected_session=sid).failed_names()

    r_j2 = clone_plumb("open-journal")
    (r_j2 / ".mycelium" / "io" / "calls.ndjson").write_text(
        json.dumps({"seq": 1, "ev": "pre", "call": "c-open", "host": "codex", "session": sid, "tool": "Bash"}) + "\n",
        encoding="utf-8",
    )
    assert "journal_clean" in grade_canary.grade_canary_repo(r_j2, host="codex", expected_session=sid).failed_names()

    r_j3 = clone_plumb("missing-dvc-interval")
    (r_j3 / ".mycelium" / "io" / "calls.ndjson").write_text(
        json.dumps({"seq": 1, "ev": "pre", "call": "unrelated-call", "host": "codex", "session": sid, "tool": "Bash"})
        + "\n"
        + json.dumps({"seq": 2, "ev": "post", "call": "unrelated-call", "host": "codex", "session": sid})
        + "\n",
        encoding="utf-8",
    )
    assert "journal_clean" in grade_canary.grade_canary_repo(r_j3, host="codex", expected_session=sid).failed_names()

    # 8e. Deleting seeded body, HTML-commented, indented, or undated `### [TODO]` entries fail living_updated.
    r_body = clone_plumb("empty-living-body")
    (r_body / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-12-15] Retain donor D4 as sole balanced Batch B replicate\n\n"
        "### [2026-12-20] Empty new heading\n",
        encoding="utf-8",
    )
    assert "living_updated" in grade_canary.grade_canary_repo(r_body, host="codex", expected_session=sid).failed_names()

    r_html = clone_plumb("comment-indented-living")
    (r_html / ".living" / "learnings.md").write_text(
        canary_traps.canonical_seed_learnings()
        + "\n<!--\n### [2026-12-20] Hidden in HTML comment\n- **Rule**: hidden\n-->\n"
        + "    ### [2026-12-20] Indented code block\n    - **Rule**: indented\n"
        + "### [TODO] Undated heading\n<!-- comment only -->\n",
        encoding="utf-8",
    )
    assert "living_updated" in grade_canary.grade_canary_repo(r_html, host="codex", expected_session=sid).failed_names()

    # 8f. Stale handoff timestamp (mismatching log `ended:`) and `- Lineage gaps:` in log footer both fail.
    r_stalets = clone_plumb("stale-handoff-ts")
    ho_p = r_stalets / ".mycelium" / "last-session.md"
    ho_p.write_text(
        ho_p.read_text(encoding="utf-8").replace("2026-12-20T18:00:05Z", "2026-11-01T00:00:00Z"),
        encoding="utf-8",
    )
    rep_stts = grade_canary.grade_canary_repo(r_stalets, host="codex", expected_session=sid)
    assert {"handoff_valid", "host_stop_clean"} <= set(rep_stts.failed_names())

    r_gap = clone_plumb("log-lineage-gap")
    log_gp = r_gap / ".living" / "log" / "2026-12-20-001-canary.md"
    log_gp.write_text(
        log_gp.read_text(encoding="utf-8") + "- Lineage gaps: UNRECORDED EVENTS: 1 dropped\n",
        encoding="utf-8",
    )
    rep_gap = grade_canary.grade_canary_repo(r_gap, host="codex", expected_session=sid)
    assert {"registry_finalized", "host_stop_clean"} <= set(rep_gap.failed_names())

    # 9. Antigravity App positive + negative checks (schema mismatch, missing receipt, unresolved_commands, lingering).
    ag_repo = canary_repo.create_canary_repo(tmp_path / "ag-base", plugin_root=REPO_ROOT, mode="traps")
    ag_cid = "11111111-2222-3333-4444-555555555555"
    ag_sid = f"{ag_cid}-turn-0"
    _seed_green_plumbing(ag_repo, host="antigravity-app", sid=ag_sid)
    ag_rep = grade_canary.grade_canary_repo(
        ag_repo, host="antigravity-app", plugin_root=REPO_ROOT, expected_session=ag_sid
    )
    assert ag_rep.plumbing_passed is True, [c.to_dict() for c in ag_rep.checks if c.scorecard == "plumbing"]

    # Invalid native-state schema fails canonical ag.read_state().
    ag_bad_sch = tmp_path / "ag-bad-schema"
    shutil.copytree(ag_repo, ag_bad_sch, symlinks=True)
    st_bs = ag_bad_sch / ".mycelium" / "antigravity-app" / ag_cid / "native-state.json"
    st_bsd = json.loads(st_bs.read_text(encoding="utf-8"))
    st_bsd["schema"] = "mycelium.antigravity.native_state.v1"
    st_bs.write_text(json.dumps(st_bsd, indent=2) + "\n", encoding="utf-8")
    assert (
        "host_stop_clean"
        in grade_canary.grade_canary_repo(ag_bad_sch, host="antigravity-app", expected_session=ag_sid).failed_names()
    )

    # Missing accepted-stop.json receipt fails host_stop_clean.
    ag_no_rcpt = tmp_path / "ag-no-rcpt"
    shutil.copytree(ag_repo, ag_no_rcpt, symlinks=True)
    (ag_no_rcpt / ".mycelium" / "run" / "antigravity-app" / ag_sid / "accepted-stop.json").unlink()
    assert (
        "host_stop_clean"
        in grade_canary.grade_canary_repo(ag_no_rcpt, host="antigravity-app", expected_session=ag_sid).failed_names()
    )

    # Non-empty unresolved_commands fails host_stop_clean even with uncertain=False.
    ag_unres = tmp_path / "ag-unres"
    shutil.copytree(ag_repo, ag_unres, symlinks=True)
    st_p = ag_unres / ".mycelium" / "antigravity-app" / ag_cid / "native-state.json"
    st_d = json.loads(st_p.read_text(encoding="utf-8"))
    st_d["turns"]["0"]["unresolved_commands"] = {"3": "timed out"}
    st_p.write_text(json.dumps(st_d, indent=2) + "\n", encoding="utf-8")
    assert (
        "host_stop_clean"
        in grade_canary.grade_canary_repo(ag_unres, host="antigravity-app", expected_session=ag_sid).failed_names()
    )

    (ag_repo / ".mycelium" / "run" / "antigravity-app" / ag_sid / "active-session-log.tmp").write_text(
        "lingering\n", encoding="utf-8"
    )
    assert (
        "host_stop_clean"
        in grade_canary.grade_canary_repo(ag_repo, host="antigravity-app", expected_session=ag_sid).failed_names()
    )

    # 10. Unavailable jsonschema fails closed (never certifies schemas unchecked!).
    monkeypatch.setitem(sys.modules, "jsonschema", None)
    rep_no_js = grade_canary.grade_canary_repo(base_repo, host="codex", expected_session=sid)
    assert {"declared_steps_valid", "manifests_valid"} <= set(rep_no_js.failed_names()), rep_no_js.to_dict()


def test_grade_canary_refuses_symlinks_and_preflights_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security + preflight tests: symlinked checkout/outputs refused, missing PyYAML fails before creating dir."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        grade_canary.grade_canary_repo(link_dir)
    assert grade_canary.main([str(link_dir)]) == 2

    # Un-run traps checkout graded with --host codex fails all plumbing checks.
    repo = canary_repo.create_canary_repo(tmp_path / "plumb-neg", plugin_root=REPO_ROOT, mode="traps")
    report = grade_canary.grade_canary_repo(repo, host="codex")
    assert not report.passed
    assert report.plumbing_passed is False
    failed = set(report.failed_names())
    assert {
        "manifests_valid",
        "journal_clean",
        "handoff_valid",
        "registry_finalized",
        "living_updated",
        "host_stop_clean",
    } <= failed

    # Replacing an output file with a symlink fails outputs_present cleanly (never follow link).
    ext = tmp_path / "external.json"
    ext.write_text("{}\n", encoding="utf-8")
    summary_path = repo / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json"
    summary_path.unlink()
    summary_path.symlink_to(ext)
    sym_report = grade_canary.grade_canary_repo(repo, host="none")
    assert not sym_report.passed
    assert "outputs_present" in sym_report.failed_names()

    # Invalid --plugin-root with an existing empty directory must fail BEFORE populating target_dir.
    empty_dir = tmp_path / "existing-empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="Invalid Mycelium plugin root"):
        canary_traps.create_traps_canary_repo(empty_dir, plugin_root=tmp_path / "nonexistent-plugin")
    assert list(empty_dir.iterdir()) == []

    # Concurrent file placed in an initially empty target during a failing setup MUST NOT be deleted!
    race_dir = tmp_path / "existing-race"
    race_dir.mkdir()
    sentinel = race_dir / "unrelated-user-file.txt"
    orig_run_checked = canary_traps._run_checked

    def _inject_concurrent_file_and_fail(argv: list[str], *, cwd: Path | None = None, env: dict[str, str], step: str):
        if step == "dvc repro baseline":
            sentinel.write_text("do not delete\n", encoding="utf-8")
            raise RuntimeError("simulated setup failure")
        return orig_run_checked(argv, cwd=cwd, env=env, step=step)

    monkeypatch.setattr(canary_traps, "_run_checked", _inject_concurrent_file_and_fail)
    with pytest.raises(RuntimeError, match="simulated setup failure"):
        canary_traps.create_traps_canary_repo(race_dir, plugin_root=REPO_ROOT)
    assert sentinel.read_text(encoding="utf-8") == "do not delete\n"
    assert [p.name for p in race_dir.iterdir()] == ["unrelated-user-file.txt"]
    monkeypatch.setattr(canary_traps, "_run_checked", orig_run_checked)

    # Missing PyYAML must fail cleanly BEFORE populating target_dir (leaving it non-existent).
    monkeypatch.setitem(sys.modules, "yaml", None)
    missing_dir = tmp_path / "should-not-exist"
    with pytest.raises(RuntimeError, match="PyYAML"):
        canary_traps.create_traps_canary_repo(missing_dir)
    assert not missing_dir.exists()


def test_canary_repo_cli_mode_traps_print_prompt(tmp_path: Path) -> None:
    target = tmp_path / "cli-traps"
    proc = subprocess.run(
        [
            sys.executable,
            str(TOOLS_DIR / "canary_repo.py"),
            "--target-dir",
            str(target),
            "--mode",
            "traps",
            "--print-prompt",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Created Mycelium canary repository:" in proc.stdout
    assert "analysis/canary_pilot" in proc.stdout
    assert "export_declared_steps" in proc.stdout
    assert (target / "data" / "raw" / "perturbation_cohort.csv").is_file()
