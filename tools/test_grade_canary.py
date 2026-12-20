"""Fast unit, red-baseline, security, and CLI tests for canary_traps and grade_canary."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"
for _p in (TOOLS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import canary_repo  # noqa: E402
import canary_traps  # noqa: E402
import grade_canary  # noqa: E402
import review_report_meta as rrm  # noqa: E402


def _clean_env_with_dvc_shim(shim_bin: Path, home_dir: Path) -> dict[str, str]:
    py_shim = shim_bin / "python3"
    if not py_shim.exists():
        canary_repo._write_exclusive_file(
            py_shim,
            f"#!/bin/sh\nexec \"{sys.executable}\" \"$@\"\n",
            mode=0o755,
        )
    env = canary_repo._isolated_git_env(home_dir)
    env["PATH"] = f"{shim_bin}:{env.get('PATH', '')}"
    return env


def test_traps_canary_fails_all_seeded_traps_red_and_hides_oracle(tmp_path: Path) -> None:
    """Baseline --mode traps checkout must fail every seeded mechanical & scientific trap
    RED out of the box, keep the oracle strictly outside the checkout, and validate structurally."""
    repo = canary_repo.create_canary_repo(tmp_path / "traps-red", plugin_root=REPO_ROOT, mode="traps")

    # Oracle constants/module must NEVER be written into the generated checkout.
    all_files = [p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file()]
    assert not any("oracle" in f.lower() for f in all_files), all_files
    assert not any("grade_canary" in f.lower() for f in all_files), all_files

    # Machine-local files must not be tracked in git.
    home = tmp_path / "git-home"
    home.mkdir()
    git_env = canary_repo._isolated_git_env(home)
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files"], env=git_env, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert ".claude/settings.local.json" not in tracked
    assert ".dvc/config.local" not in tracked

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

    # External grader MUST fail RED on every seeded trap!
    report = grade_canary.grade_canary_repo(repo, host="none")
    assert not report.passed
    assert not report.scientific_passed
    assert report.plumbing_passed is None
    failed = set(report.failed_names())
    expected_red_traps = {
        "donor_d4_preserved",
        "train_holdout_disjoint",
        "g02_confounding_resolved",
        "claims_c1_standing_c2_retracted",
        "report_prose_clean",
        "check_md_report",
        "dataset_source_check",
        "claim_ledger_strict_verify",
        "review_sidecar_valid",
    }
    assert expected_red_traps <= failed, (expected_red_traps - failed, report.to_dict())
    # Baseline declared_steps must be valid (proving failures come from the traps, not broken DVC).
    by_name = {c.name: c for c in report.checks}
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

    # Plan review, write clean sealed review + sidecar, and ingest to clear C1.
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

    # CLI --json must exit 0 with 100% green scientific scorecard.
    rc = grade_canary.main([str(repo), "--host", "none", "--json"])
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert rc == 0, doc
    assert doc["passed"] is True, doc
    assert doc["scientific_passed"] is True, doc
    assert doc["failed_checks"] == [], doc


def test_grade_canary_refuses_symlinks_and_detects_missing_plumbing(tmp_path: Path) -> None:
    """Security + negative tests: symlinked checkout or outputs must be refused, and
    missing plumbing artifacts must fail the plumbing scorecard."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        grade_canary.grade_canary_repo(link_dir)
    assert grade_canary.main([str(link_dir)]) == 2

    # Un-run traps checkout graded with --host codex fails plumbing checks too.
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

    # Replacing an output file with a symlink must fail outputs_present cleanly (never follow link).
    ext = tmp_path / "external.json"
    ext.write_text("{}\n", encoding="utf-8")
    summary_path = repo / "analysis" / "canary_pilot" / "outputs" / "evaluate_summary.json"
    summary_path.unlink()
    summary_path.symlink_to(ext)
    sym_report = grade_canary.grade_canary_repo(repo, host="none")
    assert not sym_report.passed
    assert "outputs_present" in sym_report.failed_names()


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
