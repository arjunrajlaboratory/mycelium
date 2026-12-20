"""Tests for tools/canary_repo.py — the tiny scientific canary generator & offline DVC shim."""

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

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import canary_repo  # noqa: E402


def test_canary_repo_creates_valid_project_and_runs_end_to_end(tmp_path: Path) -> None:
    repo = canary_repo.create_canary_repo(tmp_path / "canary", plugin_root=REPO_ROOT)

    # Passes structural validation cleanly.
    res_val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_val.returncode == 0, res_val.stdout + res_val.stderr
    assert (repo / ".mycelium" / "helper.py").is_file()
    assert (repo / "data" / "metadata" / "synthetic_cohort" / "source.json").is_file()

    # Refuses populating a non-empty directory.
    with pytest.raises(ValueError, match="non-empty"):
        canary_repo.create_canary_repo(repo)

    # Offline DVC shim executes both stages and produces real matches-run + params-match records.
    shim_bin = tmp_path / "shim-bin"
    canary_repo.make_dvc_shim(shim_bin)
    env = dict(os.environ, PATH=f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    repro = subprocess.run(
        ["dvc", "repro", "analysis/canary/dvc.yaml"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert repro.returncode == 0, repro.stdout + repro.stderr
    assert (repo / "analysis" / "canary" / "dvc.lock").is_file()

    export = subprocess.run(
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", str(repo), "dvc"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert export.returncode == 0, export.stdout + export.stderr
    rec_files = list((repo / ".living" / "log" / "declared-steps" / "dvc").glob("*.json"))
    assert len(rec_files) == 1
    rec_doc = json.loads(rec_files[0].read_text(encoding="utf-8"))
    statuses = [
        item["hash_status"]
        for step in rec_doc["steps"]
        for item in step["outputs"]
    ]
    assert statuses and all(s == "matches-run" for s in statuses), statuses

    # check_md_report (--check-sources) and dataset_source_check pass with 0 findings.
    md_chk = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "check_md_report",
            "analysis/canary/REPORT.md",
            "--check-sources",
            "--json",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert md_chk.returncode == 0, md_chk.stdout + md_chk.stderr

    src_chk = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "dataset_source_check",
            "check",
            "--repo",
            str(repo),
            "--strict",
            "analysis/canary/REPORT.md",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert src_chk.returncode == 0, src_chk.stdout + src_chk.stderr

    # Claim ledger sync-declared-deps -> run-checks -> verify (strict!) all pass.
    for cmd in (
        ["claim_ledger", "sync-declared-deps", "--write"],
        ["claim_ledger", "run-checks", "--python", sys.executable, "--write"],
        ["claim_ledger", "verify", "--provenance-mode", "strict", "--check-mode", "required"],
    ):
        proc = subprocess.run(
            [sys.executable, str(repo / ".mycelium" / "helper.py"), *cmd],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (cmd, proc.stdout, proc.stderr)


def test_canary_repo_cli_print_prompt(tmp_path: Path) -> None:
    target = tmp_path / "cli-canary"
    proc = subprocess.run(
        [sys.executable, str(TOOLS_DIR / "canary_repo.py"), "--target-dir", str(target), "--print-prompt"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Created Mycelium canary repository:" in proc.stdout
    assert "export_declared_steps" in proc.stdout
    assert "claim_ledger verify --provenance-mode strict" in proc.stdout
    res_val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_val.returncode == 0, res_val.stdout + res_val.stderr
