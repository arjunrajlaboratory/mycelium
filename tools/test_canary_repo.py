"""Tests for tools/canary_repo.py — the tiny scientific canary generator & offline DVC shim."""

from __future__ import annotations

import json
import os
import shlex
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


def _clean_env_with_shims(shim_bin: Path) -> dict[str, str]:
    shim_bin.mkdir(parents=True, exist_ok=True)
    py_shim = shim_bin / "python3"
    py_shim.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n", encoding="utf-8")
    py_shim.chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "MYCELIUM_PLUGIN_ROOT",
            "MYCELIUM_STATE_DIR",
            "MYCELIUM_SHARED_STATE_DIR",
            "MYCELIUM__INHERITED_SHARED_STATE_DIR",
            "MYCELIUM_GLOBAL_KNOWLEDGE_DIR",
        )
    }
    env["PATH"] = f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    return env


def test_canary_repo_creates_valid_project_and_runs_end_to_end(tmp_path: Path) -> None:
    repo = canary_repo.create_canary_repo(tmp_path / "canary", plugin_root=REPO_ROOT)

    # Passes structural validation cleanly and includes real DVC repo marker.
    res_val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_val.returncode == 0, res_val.stdout + res_val.stderr
    assert (repo / ".mycelium" / "helper.py").is_file()
    assert (repo / ".dvc" / "config").is_file()
    assert (repo / ".dvc" / ".gitignore").is_file()
    assert (repo / "data" / "metadata" / "synthetic_cohort" / "source.json").is_file()

    # Refuses populating a non-empty directory, regular file, or symlink.
    with pytest.raises(ValueError, match="non-empty"):
        canary_repo.create_canary_repo(repo)

    regular_file = tmp_path / "regular-file"
    regular_file.write_text("x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-directory"):
        canary_repo.create_canary_repo(regular_file)

    link_dir = tmp_path / "link-target"
    real_empty = tmp_path / "real-empty"
    real_empty.mkdir()
    link_dir.symlink_to(real_empty)
    with pytest.raises(ValueError, match="symlink"):
        canary_repo.create_canary_repo(link_dir)

    # Offline DVC shim executes both stages and produces real matches-run + params-match records.
    shim_bin = tmp_path / "shim-bin"
    canary_repo.make_dvc_shim(shim_bin)
    env = _clean_env_with_shims(shim_bin)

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
    step_names = sorted(step["step"] for step in rec_doc["steps"])
    assert step_names == ["fit", "qc"], step_names
    out_statuses = [item["hash_status"] for step in rec_doc["steps"] for item in step["outputs"]]
    assert out_statuses and all(s == "matches-run" for s in out_statuses), out_statuses
    param_statuses = [
        item["hash_status"]
        for step in rec_doc["steps"]
        for item in step["inputs"]
        if str(item.get("path") or "").endswith("params.yaml")
    ]
    assert len(param_statuses) == 2 and all(s == "params-match" for s in param_statuses), param_statuses

    # check_md_report (--check-sources --json) verifies all 4 spans with 0 findings.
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
    md_payload = json.loads(md_chk.stdout)
    assert md_payload["summary"]["checked_spans"] == 4, md_payload
    assert md_payload["findings"] == [], md_payload

    # dataset_source_check (--strict --json) discovers source.json and checks REPORT.md cleanly.
    src_chk = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "dataset_source_check",
            "check",
            "--repo",
            str(repo),
            "--strict",
            "--json",
            "analysis/canary/REPORT.md",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert src_chk.returncode == 0, src_chk.stdout + src_chk.stderr
    src_payload = json.loads(src_chk.stdout)
    assert src_payload["passed"] is True, src_payload
    assert src_payload["source_files"] == ["data/metadata/synthetic_cohort/source.json"], src_payload
    assert src_payload["checked_markdown"] == ["analysis/canary/REPORT.md"], src_payload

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


def test_dvc_shim_dotted_params_repeated_file_dry_and_unknown_stage(tmp_path: Path) -> None:
    """Verify flat dotted param locking, repeated p_file merging, --dry, and unknown stage error."""
    repo = canary_repo.create_canary_repo(tmp_path / "dotted", plugin_root=REPO_ROOT)
    wf_dir = repo / "analysis" / "dotted"
    wf_dir.mkdir(parents=True)
    (wf_dir / "params.yaml").write_text("qc:\n  min_rows: 50\n  alpha: 0.05\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n"
        "  one:\n"
        "    cmd: python3 -c \"from pathlib import Path; Path('out.txt').write_text('ok\\n')\"\n"
        "    params:\n"
        "      - params.yaml:\n"
        "          - qc.min_rows\n"
        "      - params.yaml:\n"
        "          - qc.alpha\n"
        "    outs:\n"
        "      - out.txt\n",
        encoding="utf-8",
    )
    shim_bin = tmp_path / "shim"
    canary_repo.make_dvc_shim(shim_bin)
    env = _clean_env_with_shims(shim_bin)

    # --dry exits 0 without executing or creating out.txt.
    dry = subprocess.run(
        ["dvc", "repro", "--dry", "analysis/dotted/dvc.yaml"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, dry.stderr
    assert not (wf_dir / "out.txt").exists()

    # Unknown stage filter fails nonzero.
    bad = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml:nonexistent"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0

    # Real repro writes flat dotted keys merged across repeated p_file entries, yielding params-match.
    repro = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert repro.returncode == 0, repro.stdout + repro.stderr
    lock_text = (wf_dir / "dvc.lock").read_text(encoding="utf-8")
    assert "qc.min_rows: 50" in lock_text and "qc.alpha: 0.05" in lock_text, lock_text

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
    dotted_recs = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in rec_files
        if any(s["step"] == "one" for s in json.loads(p.read_text(encoding="utf-8")).get("steps", []))
    ]
    assert len(dotted_recs) == 1
    p_in = [i for i in dotted_recs[0]["steps"][0]["inputs"] if str(i.get("path") or "").endswith("params.yaml")]
    assert len(p_in) == 1 and p_in[0]["hash_status"] == "params-match", p_in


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
