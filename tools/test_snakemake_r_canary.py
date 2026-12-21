"""Fast unit, real-R + Snakemake shim, security, and CLI tests for snakemake_r_canary."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "core" / "scripts"
PROVENANCE_SCHEMA = REPO_ROOT / "skills" / "core" / "references" / "provenance-schema.json"
for _p in (TOOLS_DIR, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import canary_repo  # noqa: E402
import snakemake_r_canary  # noqa: E402

_HAS_RSCRIPT = shutil.which("Rscript") is not None


def _clean_env_with_snakemake_shim(shim_bin: Path, home_dir: Path) -> dict[str, str]:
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
    env["MYCELIUM_PYTHON"] = sys.executable
    return env


@pytest.mark.skipif(not _HAS_RSCRIPT, reason="R is not installed")
def test_snakemake_r_canary_runs_real_r_exports_steps_and_detects_tamper(tmp_path: Path) -> None:
    """Real Rscript + offline Snakemake shim must run 01_qc.R & 02_fit.R (calling real
    record_access.R), export schema-valid Snakemake declared steps, pass BioLean checks,
    and surface upstream QC tampering cleanly."""
    repo = snakemake_r_canary.create_snakemake_r_canary_repo(tmp_path / "canary-r", plugin_root=REPO_ROOT)
    shim_bin = tmp_path / "shim"
    snakemake_r_canary.make_snakemake_shim(shim_bin)
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env_with_snakemake_shim(shim_bin, home)

    # Verify structural validity and workflow.json == snakemake.
    val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(repo)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert val.returncode == 0, val.stdout + val.stderr
    wf = json.loads((repo / ".living" / "workflow.json").read_text(encoding="utf-8"))
    assert (wf.get("workflow") or {}).get("tool") == "snakemake", wf

    # Run Snakemake shim executing real Rscript rules + export declared steps.
    for cmd in (
        ["snakemake", "--cores", "1"],
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", ".", "snakemake"],
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "check_md_report",
            "analysis/canary_r/REPORT.md",
            "--check-sources",
            "--json",
        ],
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "dataset_source_check",
            "check",
            "--repo",
            ".",
            "--strict",
            "--json",
            "analysis/canary_r/REPORT.md",
        ],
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

    # Validate exported Snakemake declared-steps records against provenance-schema.json.
    decl_dir = repo / ".living" / "log" / "declared-steps" / "snakemake"
    decl_files = sorted(decl_dir.glob("*.json"))
    assert {p.stem for p in decl_files} == {"canary_r_qc", "canary_r_fit"}, decl_files
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            raise
        validator = None
    else:
        schema = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator({"$ref": "#/$defs/declared_steps", "$defs": schema["$defs"]})

    for dp in decl_files:
        doc = json.loads(dp.read_text(encoding="utf-8"))
        if validator is not None:
            validator.validate(doc)
        assert doc["tool"] == "snakemake"
        assert len(doc["steps"]) == 1
        step = doc["steps"][0]
        assert step["workflow_file"] == "Snakefile"
        assert all(inp["hash_status"] == "matches-run" for inp in step["inputs"]), step["inputs"]

    # Confirm real record_access.R wrote canonical access.json with disjoint train/test attestation.
    acc = json.loads((repo / "analysis" / "canary_r" / "outputs" / "access.json").read_text(encoding="utf-8"))
    rec_names = {r["name"]: r for r in acc["records"]}
    assert rec_names["qc_cells"]["distinct"] == 60
    assert rec_names["train_cells"]["distinct"] == 40
    assert rec_names["test_cells"]["distinct"] == 20
    assert acc["disjoint"][0]["overlap_count"] == 0

    # Verify standalone 03_postcheck.R runs cleanly under real Rscript.
    pc = subprocess.run(
        ["Rscript", "analysis/canary_r/scripts/03_postcheck.R"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pc.returncode == 0, pc.stdout + pc.stderr
    pc_text = (repo / "analysis" / "canary_r" / "outputs" / "postcheck.csv").read_text(encoding="utf-8")
    assert "TRUE,20,1.5,TRUE" in pc_text, pc_text

    # Tampering upstream qc_clean.csv after the Snakemake run MUST trigger contradiction in claim_ledger verify!
    qc_csv = repo / "analysis" / "canary_r" / "outputs" / "qc_clean.csv"
    qc_csv.write_text(qc_csv.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", ".", "snakemake"],
        cwd=str(repo),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    fit_decl = json.loads((decl_dir / "canary_r_fit.json").read_text(encoding="utf-8"))
    qc_in = next(i for i in fit_decl["steps"][0]["inputs"] if i["path"] == "analysis/canary_r/outputs/qc_clean.csv")
    assert qc_in["hash_status"] == "changed-since-run", qc_in


def test_snakemake_shim_containment_stale_outputs_cycles_and_staging_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure-Python security and failure-boundary tests for the Snakemake shim and repo generator."""
    shim_bin = tmp_path / "shim"
    shim = snakemake_r_canary.make_snakemake_shim(shim_bin)
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env_with_snakemake_shim(shim_bin, home)

    # Refuses overwriting existing shim path.
    with pytest.raises(ValueError, match="existing snakemake shim"):
        snakemake_r_canary.make_snakemake_shim(shim_bin)

    # 1. Dependency order + stale output removal on rule failure.
    work = tmp_path / "work"
    work.mkdir()
    (work / "in.txt").write_text("hello\n", encoding="utf-8")
    (work / "b.txt").write_text("stale\n", encoding="utf-8")
    (work / "Snakefile").write_text(
        'rule all:\n    input:\n        "b.txt",\n\n'
        'rule second:\n    input:\n        "a.txt",\n    output:\n        "b.txt",\n'
        '    shell:\n        "exit 1"\n\n'
        'rule first:\n    input:\n        "in.txt",\n    output:\n        "a.txt",\n'
        '    shell:\n        "cp in.txt a.txt"\n',
        encoding="utf-8",
    )
    proc = subprocess.run([str(shim), "--cores", "1"], cwd=str(work), env=env, capture_output=True, text=True)
    assert proc.returncode == 1
    assert (work / "a.txt").read_text(encoding="utf-8") == "hello\n"
    assert not (work / "b.txt").exists(), "Stale output must be unlinked before failed rule"

    # 2. Cycle detection fails cleanly before executing any rule.
    cyc = tmp_path / "cyc"
    cyc.mkdir()
    (cyc / "Snakefile").write_text(
        'rule r1:\n    input:\n        "b.txt",\n    output:\n        "a.txt",\n    shell:\n        "touch a.txt"\n'
        'rule r2:\n    input:\n        "a.txt",\n    output:\n        "b.txt",\n    shell:\n        "touch b.txt"\n',
        encoding="utf-8",
    )
    p_cyc = subprocess.run([str(shim), "r1"], cwd=str(cyc), env=env, capture_output=True, text=True)
    assert p_cyc.returncode != 0 and "cycle" in p_cyc.stderr.lower()

    # 3. Escaping output path, symlinked output, and directory output are all refused before unlinking.
    esc = tmp_path / "esc"
    esc.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    (esc / "Snakefile").write_text(
        'rule bad:\n    output:\n        "../outside.txt",\n    shell:\n        "echo x > ../outside.txt"\n',
        encoding="utf-8",
    )
    p_esc = subprocess.run([str(shim), "bad"], cwd=str(esc), env=env, capture_output=True, text=True)
    assert p_esc.returncode != 0 and outside.read_text(encoding="utf-8") == "keep\n"

    sym = tmp_path / "sym"
    sym.mkdir()
    (sym / "link.txt").symlink_to(outside)
    (sym / "Snakefile").write_text(
        'rule bad:\n    output:\n        "link.txt",\n    shell:\n        "echo x > link.txt"\n',
        encoding="utf-8",
    )
    p_sym = subprocess.run([str(shim), "bad"], cwd=str(sym), env=env, capture_output=True, text=True)
    assert p_sym.returncode != 0 and outside.read_text(encoding="utf-8") == "keep\n"

    dir_out = tmp_path / "dirout"
    (dir_out / "adir").mkdir(parents=True)
    (dir_out / "Snakefile").write_text(
        'rule bad:\n    output:\n        "adir",\n    shell:\n        "true"\n',
        encoding="utf-8",
    )
    p_dir = subprocess.run([str(shim), "bad"], cwd=str(dir_out), env=env, capture_output=True, text=True)
    assert p_dir.returncode != 0 and "Directory outputs" in p_dir.stderr

    # 4. Generator preflight & staging-directory failure boundary: never touch unrelated concurrent files!
    empty_dir = tmp_path / "existing-empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="Invalid Mycelium plugin root"):
        snakemake_r_canary.create_snakemake_r_canary_repo(empty_dir, plugin_root=tmp_path / "missing-plugin")
    assert list(empty_dir.iterdir()) == []

    race_dir = tmp_path / "race-dir"
    race_dir.mkdir()
    sentinel = race_dir / "keep-me.txt"
    orig_rc = snakemake_r_canary._run_checked

    def _fail_mid_setup(argv: list[str], *, cwd: Path | None = None, env: dict[str, str], step: str) -> None:
        if step == "setup_workflow choose snakemake":
            sentinel.write_text("safe\n", encoding="utf-8")
            raise RuntimeError("simulated setup error")
        orig_rc(argv, cwd=cwd, env=env, step=step)

    monkeypatch.setattr(snakemake_r_canary, "_run_checked", _fail_mid_setup)
    with pytest.raises(RuntimeError, match="simulated setup error"):
        snakemake_r_canary.create_snakemake_r_canary_repo(race_dir, plugin_root=REPO_ROOT)
    assert sentinel.read_text(encoding="utf-8") == "safe\n"
    assert [p.name for p in race_dir.iterdir()] == ["keep-me.txt"]


def test_snakemake_r_canary_cli_print_prompt(tmp_path: Path) -> None:
    target = tmp_path / "cli-r"
    proc = subprocess.run(
        [
            sys.executable,
            str(TOOLS_DIR / "snakemake_r_canary.py"),
            "--target-dir",
            str(target),
            "--print-prompt",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Created Mycelium R + Snakemake canary repository:" in proc.stdout
    assert "export_declared_steps --root . snakemake" in proc.stdout
    assert (target / "Snakefile").is_file()
    assert (target / "analysis" / "canary_r" / "scripts" / "02_fit.R").is_file()
