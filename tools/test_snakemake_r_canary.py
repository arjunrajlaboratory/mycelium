"""Fast unit, real-R + Snakemake shim, security, and CLI tests for snakemake_r_canary."""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import stat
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
_REQUIRE_R = os.environ.get("MYCELIUM_REQUIRE_R") == "1"

_R_ENV_STRIP_KEYS = (
    "MYCELIUM_REGISTER_VALUE",
    "R_PROFILE",
    "R_PROFILE_USER",
    "R_ENVIRON",
    "R_ENVIRON_USER",
    "R_LIBS",
    "R_LIBS_USER",
    "R_LIBS_SITE",
    "SNAKEMAKE_PROFILE",
    "XDG_CONFIG_HOME",
)


def _clean_env_with_snakemake_shim(shim_bin: Path, home_dir: Path) -> dict[str, str]:
    py_shim = shim_bin / "python3"
    if not py_shim.exists():
        canary_repo._write_exclusive_file(
            py_shim,
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
            mode=0o755,
        )
    env = canary_repo._isolated_git_env(home_dir)
    for key in _R_ENV_STRIP_KEYS:
        env.pop(key, None)
    base_path = env.get("PATH", "")
    env["PATH"] = os.pathsep.join([str(shim_bin), *([base_path] if base_path else [])])
    env["MYCELIUM_PYTHON"] = sys.executable
    return env


def _fit_table_entry(verify_doc: dict) -> dict:
    tables = verify_doc["provenance"]["claims"]["C1"]["tables"]
    matches = [t for t in tables if t.get("table") == "analysis/canary_r/outputs/fit_summary.json"]
    assert len(matches) == 1, tables
    return matches[0]


@pytest.mark.skipif(not _HAS_RSCRIPT and not _REQUIRE_R, reason="R is not installed")
def test_snakemake_r_canary_runs_real_r_exports_steps_and_detects_tamper(tmp_path: Path) -> None:
    """Real Rscript + offline Snakemake shim must run params-driven 01_qc.R & 02_fit.R
    (calling real record_access.R), export real Snakemake 9 schema-valid declared steps,
    pass BioLean checks, and detect unconfounded upstream input drift in claim_ledger verify."""
    if not _HAS_RSCRIPT:
        pytest.fail("Rscript is required when MYCELIUM_REQUIRE_R=1")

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

    # Registration lock files (*.lock) must be gitignored and never pollute git status;
    # initial commit must not track Python bytecode (__pycache__ / *.pyc).
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ".lock" not in status.stdout, status.stdout
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert not any("__pycache__" in p or p.endswith((".pyc", ".pyo")) for p in tracked), tracked
    assert "analysis/_lib/record_access.R" in tracked and "analysis/_lib/register_value.py" in tracked

    # Parse and assert check_md_report and dataset_source_check JSON outputs explicitly.
    md_proc = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "check_md_report",
            "analysis/canary_r/REPORT.md",
            "--check-sources",
            "--json",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert md_proc.returncode == 0, md_proc.stdout + md_proc.stderr
    md_json = json.loads(md_proc.stdout)
    assert md_json["summary"]["checked_spans"] == 6, md_json
    assert md_json["findings"] == [], md_json

    src_proc = subprocess.run(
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
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert src_proc.returncode == 0, src_proc.stdout + src_proc.stderr
    src_json = json.loads(src_proc.stdout)
    assert src_json["passed"] is True, src_json
    assert src_json["source_files"] == ["data/metadata/synthetic_cohort_r/source.json"], src_json

    # Validate exported Snakemake declared-steps records against provenance-schema.json (real Snakemake 9 shape:
    # workflow_file is null because real Snakemake 9 metadata does not emit a "snakefile" field).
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

    expected_inputs = {
        "canary_r_qc": {
            "data/raw/synthetic_cohort_r.csv",
            "analysis/canary_r/scripts/01_qc.R",
            "analysis/canary_r/params.yaml",
        },
        "canary_r_fit": {
            "analysis/canary_r/outputs/qc_clean.csv",
            "analysis/canary_r/outputs/train.csv",
            "analysis/canary_r/outputs/test.csv",
            "analysis/canary_r/outputs/qc_summary.json",
            "analysis/canary_r/scripts/02_fit.R",
            "analysis/canary_r/params.yaml",
            "analysis/_lib/record_access.R",
            "analysis/_lib/register_value.py",
        },
    }
    for dp in decl_files:
        doc = json.loads(dp.read_text(encoding="utf-8"))
        if validator is not None:
            validator.validate(doc)
        assert doc["tool"] == "snakemake"
        assert len(doc["steps"]) == 1
        step = doc["steps"][0]
        assert step["workflow_file"] is None, step
        assert {inp["path"] for inp in step["inputs"]} == expected_inputs[step["step"]], step["inputs"]
        assert all(inp["hash_status"] == "matches-run" for inp in step["inputs"]), step["inputs"]

    # Confirm real record_access.R wrote canonical access.json with disjoint train/test attestation.
    acc = json.loads((repo / "analysis" / "canary_r" / "outputs" / "access.json").read_text(encoding="utf-8"))
    rec_names = {r["name"]: r for r in acc["records"]}
    assert rec_names["qc_cells"]["distinct"] == 60
    assert rec_names["train_cells"]["distinct"] == 40
    assert rec_names["test_cells"]["distinct"] == 20
    assert acc["disjoint"][0]["overlap_count"] == 0

    # Clean claim_ledger verify (without session manifest): declared_at_export (no contradictions),
    # and all value/markdown/access/metadata bindings verified.
    clean_verify = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
            "--json",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_verify.returncode == 1, clean_verify.stdout + clean_verify.stderr
    clean_doc = json.loads(clean_verify.stdout)
    clean_c1 = clean_doc["provenance"]["claims"]["C1"]
    assert clean_c1["contradictions"] == [], clean_c1
    fit_entry = _fit_table_entry(clean_doc)
    assert fit_entry["status"] == "unverified" and fit_entry["code"] == "declared_at_export", fit_entry
    for bucket in ("value_bindings", "markdown_bindings", "access_bindings", "metadata_bindings"):
        assert clean_c1[bucket] and all(b.get("status") == "verified" for b in clean_c1[bucket]), (
            bucket,
            clean_c1[bucket],
        )

    # Verify 02_fit.R handles an explicitly empty MYCELIUM_PYTHON="" AND a repo-relative MYCELIUM_PYTHON.
    empty_py_env = dict(env)
    empty_py_env["MYCELIUM_PYTHON"] = ""
    empty_py_proc = subprocess.run(
        ["Rscript", "--vanilla", "analysis/canary_r/scripts/02_fit.R"],
        cwd=str(repo),
        env=empty_py_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert empty_py_proc.returncode == 0, empty_py_proc.stdout + empty_py_proc.stderr

    rel_py = repo / ".local-py"
    canary_repo._write_exclusive_file(
        rel_py,
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
        mode=0o755,
    )
    try:
        rel_py_env = dict(env)
        rel_py_env["MYCELIUM_PYTHON"] = "./.local-py"
        rel_py_proc = subprocess.run(
            ["Rscript", "--vanilla", "analysis/canary_r/scripts/02_fit.R"],
            cwd=str(repo),
            env=rel_py_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rel_py_proc.returncode == 0, rel_py_proc.stdout + rel_py_proc.stderr
    finally:
        rel_py.unlink()

    # Verify fresh git clone (without gitignored .mycelium/plugin-root) runs snakemake standalone!
    fresh_clone = tmp_path / "fresh-clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(fresh_clone)], env=env, check=True)
    assert not (fresh_clone / ".mycelium" / "plugin-root").exists()
    clone_smk = subprocess.run(
        ["snakemake", "--cores", "1"], cwd=str(fresh_clone), env=env, capture_output=True, text=True
    )
    assert clone_smk.returncode == 0, clone_smk.stdout + clone_smk.stderr
    assert (fresh_clone / "analysis" / "canary_r" / "outputs" / "fit_summary.json").is_file()

    # Verify inherited MYCELIUM_REGISTER_VALUE cannot hijack 02_fit.R away from the declared vendored helper!
    hijack_marker = tmp_path / "hijack-called.txt"
    fake_rv = tmp_path / "fake_register_value.py"
    fake_rv.write_text(
        f"from pathlib import Path\nPath({str(hijack_marker)!r}).write_text('hijacked', encoding='utf-8')\n"
        "raise SystemExit(99)\n",
        encoding="utf-8",
    )
    hijack_env = dict(env)
    hijack_env["MYCELIUM_REGISTER_VALUE"] = str(fake_rv)
    hijack_proc = subprocess.run(
        ["Rscript", "--vanilla", "analysis/canary_r/scripts/02_fit.R"],
        cwd=str(repo),
        env=hijack_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert hijack_proc.returncode == 0, hijack_proc.stdout + hijack_proc.stderr
    assert not hijack_marker.exists(), "Inherited MYCELIUM_REGISTER_VALUE hijacked vendored helper!"

    # Verify na.action = na.fail refuses NA-producing factor levels AND split-vs-QC membership mismatch fails!
    test_csv = repo / "analysis" / "canary_r" / "outputs" / "test.csv"
    orig_test_csv = test_csv.read_text(encoding="utf-8")
    try:
        test_csv.write_text(orig_test_csv.replace(",B1,", ",B3,", 1), encoding="utf-8")
        na_proc = subprocess.run(
            ["Rscript", "--vanilla", "analysis/canary_r/scripts/02_fit.R"],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert na_proc.returncode != 0, na_proc.stdout + na_proc.stderr

        # Substituting an unknown cell_id in test.csv must be rejected against qc_clean.csv!
        test_csv.write_text(orig_test_csv.replace("R041,", "R999,", 1), encoding="utf-8")
        mismatch_proc = subprocess.run(
            ["Rscript", "--vanilla", "analysis/canary_r/scripts/02_fit.R"],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert mismatch_proc.returncode != 0 and "do not match qc_clean.csv" in mismatch_proc.stderr, (
            mismatch_proc.stdout + mismatch_proc.stderr
        )
    finally:
        test_csv.write_text(orig_test_csv, encoding="utf-8")

    # Verify params.yaml genuinely drives 01_qc.R and 02_fit.R (cannot silently certify drifted config).
    params_path = repo / "analysis" / "canary_r" / "params.yaml"
    orig_params = params_path.read_text(encoding="utf-8")
    try:
        # 1) Raising min_rows above 60 must fail 01_qc.R.
        params_path.write_text(orig_params.replace("min_rows: 30", "min_rows: 100"), encoding="utf-8")
        p_min = subprocess.run(["snakemake", "--cores", "1"], cwd=str(repo), env=env, capture_output=True, text=True)
        assert p_min.returncode != 0 and "min_rows=100" in p_min.stderr, p_min.stderr

        # 2) Unsupported covariate must fail 02_fit.R.
        params_path.write_text(orig_params.replace("- batch", "- bogus_cov"), encoding="utf-8")
        p_cov = subprocess.run(["snakemake", "--cores", "1"], cwd=str(repo), env=env, capture_output=True, text=True)
        assert p_cov.returncode != 0 and "Unsupported model.covariates" in p_cov.stderr, p_cov.stderr

        # 3) Changing alpha to a high-precision value (0.01666667) must round-trip cleanly through
        #    fit_summary.json and pass test_canary_r_checks.py's 1e-12 check!
        params_path.write_text(orig_params.replace("alpha: 0.05", "alpha: 0.01666667"), encoding="utf-8")
        p_alpha = subprocess.run(["snakemake", "--cores", "1"], cwd=str(repo), env=env, capture_output=True, text=True)
        assert p_alpha.returncode == 0, p_alpha.stdout + p_alpha.stderr
        fit_alpha = json.loads((repo / "analysis" / "canary_r" / "outputs" / "fit_summary.json").read_text(encoding="utf-8"))
        assert abs(fit_alpha["alpha"] - 0.01666667) < 1e-12, fit_alpha
        chk = subprocess.run(
            [sys.executable, "analysis/canary_r/scripts/test_canary_r_checks.py"],
            cwd=str(repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk.returncode == 0, chk.stdout + chk.stderr
    finally:
        params_path.write_text(orig_params, encoding="utf-8")

    # Restore clean run and re-export declared steps + run-checks.
    for cmd in (
        ["snakemake", "--cores", "1"],
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", ".", "snakemake"],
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

    # Verify standalone 03_postcheck.R runs cleanly under real Rscript --vanilla.
    pc = subprocess.run(
        ["Rscript", "--vanilla", "analysis/canary_r/scripts/03_postcheck.R"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pc.returncode == 0, pc.stdout + pc.stderr
    pc_text = (repo / "analysis" / "canary_r" / "outputs" / "postcheck.csv").read_text(encoding="utf-8")
    assert "TRUE,20,1.5,TRUE" in pc_text, pc_text

    # Tampering upstream qc_summary.json (an input of canary_r_fit NOT in access.json) MUST trigger
    # declared_input_drifted contradiction on fit_summary.json BOTH before and after re-exporting!
    qc_summary = repo / "analysis" / "canary_r" / "outputs" / "qc_summary.json"
    qc_summary.write_text(qc_summary.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    pre_reexport_verify = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
            "--json",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pre_reexport_verify.returncode != 0, pre_reexport_verify.stdout + pre_reexport_verify.stderr
    pre_doc = json.loads(pre_reexport_verify.stdout)
    pre_c1 = pre_doc["provenance"]["claims"]["C1"]
    assert all(b.get("status") == "verified" for b in pre_c1["access_bindings"]), pre_c1["access_bindings"]
    pre_fit = _fit_table_entry(pre_doc)
    assert pre_fit["status"] == "contradiction", pre_fit
    assert pre_fit["code"] == "declared_input_drifted", pre_fit
    assert "qc_summary.json" in str(pre_fit.get("message", "")), pre_fit

    subprocess.run(
        [sys.executable, str(repo / ".mycelium" / "helper.py"), "export_declared_steps", "--root", ".", "snakemake"],
        cwd=str(repo),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    fit_decl = json.loads((decl_dir / "canary_r_fit.json").read_text(encoding="utf-8"))
    qc_in = next(
        i for i in fit_decl["steps"][0]["inputs"] if i["path"] == "analysis/canary_r/outputs/qc_summary.json"
    )
    assert qc_in["hash_status"] == "changed-since-run", qc_in

    post_reexport_verify = subprocess.run(
        [
            sys.executable,
            str(repo / ".mycelium" / "helper.py"),
            "claim_ledger",
            "verify",
            "--provenance-mode",
            "strict",
            "--check-mode",
            "required",
            "--json",
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert post_reexport_verify.returncode != 0
    post_fit = _fit_table_entry(json.loads(post_reexport_verify.stdout))
    assert post_fit["status"] == "contradiction" and post_fit["code"] == "declared_input_drifted", post_fit


def test_snakemake_shim_containment_stale_outputs_cycles_and_staging_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pure-Python security and failure-boundary tests for the Snakemake shim and repo generator."""
    shim_bin = tmp_path / "shim"
    shim = snakemake_r_canary.make_snakemake_shim(shim_bin)
    assert (shim_bin / "_snakemake_shim.py").is_file()
    assert shlex.quote(sys.executable) in shim.read_text(encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = _clean_env_with_snakemake_shim(shim_bin, home)

    # Refuses overwriting existing shim path and refuses symlinked or non-directory shim_bin.
    with pytest.raises(ValueError, match="existing snakemake shim"):
        snakemake_r_canary.make_snakemake_shim(shim_bin)
    real_dir = tmp_path / "real-bin"
    real_dir.mkdir()
    link_dir = tmp_path / "link-bin"
    link_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink directory"):
        snakemake_r_canary.make_snakemake_shim(link_dir)
    assert list(real_dir.iterdir()) == []
    file_bin = tmp_path / "file-bin"
    file_bin.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="non-directory"):
        snakemake_r_canary.make_snakemake_shim(file_bin)

    # 1. --version and --dry-run, plus malformed flag refusal BEFORE touching disk.
    ver = subprocess.run([str(shim), "--version"], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert ver.returncode == 0 and "9.0.0-canary-shim" in ver.stdout
    ver_bad = subprocess.run([str(shim), "--version", "all"], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert ver_bad.returncode == 2

    work = tmp_path / "work"
    work.mkdir()
    (work / "in.txt").write_text("hello\n", encoding="utf-8")
    (work / "b.txt").write_text("stale\n", encoding="utf-8")
    (work / "Snakefile").write_text(
        'rule all: # aggregate\n    input:\n        "b.txt", # output\n\n'
        'rule second:\n    input:\n        "a.txt",\n    output:\n        "b.txt",\n'
        '    shell:\n        "exit 1"\n\n'
        'rule first:\n    input:\n        "in.txt",\n    output:\n        "a.txt",\n'
        '    shell:\n        "cp in.txt a.txt"\n',
        encoding="utf-8",
    )
    for bad_args in (
        [],
        ["first"],
        ["--cores", "--dry-run"],
        ["-configfile"],
        ["-c0"],
        ["--cores=abc"],
        ["--snakefile="],
        ["--directory="],
    ):
        p_bad = subprocess.run([str(shim), *bad_args], cwd=str(work), env=env, capture_output=True, text=True)
        assert p_bad.returncode == 2, (bad_args, p_bad.returncode, p_bad.stderr)
        assert (work / "b.txt").read_text(encoding="utf-8") == "stale\n"
        assert not (work / "a.txt").exists()

    p_dry = subprocess.run([str(shim), "-n"], cwd=str(work), env=env, capture_output=True, text=True)
    assert p_dry.returncode == 0, p_dry.stderr
    assert (work / "b.txt").read_text(encoding="utf-8") == "stale\n"
    assert not (work / "a.txt").exists()

    # Real run executes first then fails in second, unlinking stale b.txt.
    proc = subprocess.run([str(shim), "--cores", "1"], cwd=str(work), env=env, capture_output=True, text=True)
    assert proc.returncode == 1
    assert (work / "a.txt").read_text(encoding="utf-8") == "hello\n"
    assert not (work / "b.txt").exists(), "Stale output must be unlinked before failed rule"

    # 2. Default target matches Snakemake (first declared rule only, NOT later rules or later `rule all`).
    dflt = tmp_path / "dflt"
    dflt.mkdir()
    (dflt / "Snakefile").write_text(
        'rule first:\n    output:\n        "first.txt",\n    shell:\n        "echo 1 > first.txt"\n\n'
        'rule all:\n    input:\n        "other.txt",\n\n'
        'rule other:\n    output:\n        "other.txt",\n    shell:\n        "echo 2 > other.txt"\n',
        encoding="utf-8",
    )
    p_dflt = subprocess.run([str(shim), "--cores", "1"], cwd=str(dflt), env=env, capture_output=True, text=True)
    assert p_dflt.returncode == 0, p_dflt.stderr
    assert (dflt / "first.txt").is_file()
    assert not (dflt / "other.txt").exists()

    # 2b. Shim creates missing declared output parent directories automatically (matching real Snakemake).
    mkp = tmp_path / "mkparent"
    mkp.mkdir()
    (mkp / "in.txt").write_text("nested-ok\n", encoding="utf-8")
    (mkp / "Snakefile").write_text(
        'rule nested:\n    input:\n        "in.txt",\n    output:\n        "sub/deep/out.txt",\n'
        '    shell:\n        "cp in.txt sub/deep/out.txt"\n',
        encoding="utf-8",
    )
    p_mkp = subprocess.run([str(shim), "--cores", "1"], cwd=str(mkp), env=env, capture_output=True, text=True)
    assert p_mkp.returncode == 0, p_mkp.stderr
    assert (mkp / "sub" / "deep" / "out.txt").read_text(encoding="utf-8") == "nested-ok\n"

    # 3. Missing unproduced input on shell-less aggregate rule (`rule all`) fails before execution.
    agg = tmp_path / "agg"
    agg.mkdir()
    (agg / "Snakefile").write_text(
        'rule all:\n    input:\n        "produced.txt",\n        "missing_file.txt",\n\n'
        'rule prod:\n    output:\n        "produced.txt",\n    shell:\n        "echo ok > produced.txt"\n',
        encoding="utf-8",
    )
    p_agg = subprocess.run([str(shim), "--cores", "1"], cwd=str(agg), env=env, capture_output=True, text=True)
    assert p_agg.returncode != 0 and "missing_file.txt" in p_agg.stderr
    assert not (agg / "produced.txt").exists()

    # 4. Partial multi-output rule publishes ZERO completion metadata (cannot be exported as completed step).
    partial = tmp_path / "partial"
    partial.mkdir()
    (partial / "Snakefile").write_text(
        'rule two_out:\n    output:\n        "o1.txt",\n        "o2.txt",\n'
        '    shell:\n        "echo one > o1.txt"\n',
        encoding="utf-8",
    )
    p_part = subprocess.run([str(shim), "--cores", "1"], cwd=str(partial), env=env, capture_output=True, text=True)
    assert p_part.returncode != 0 and "o2.txt" in p_part.stderr
    meta_dir = partial / ".snakemake" / "metadata"
    assert not meta_dir.exists() or list(meta_dir.iterdir()) == []

    # 5. Cycle detection fails cleanly before executing any rule.
    cyc = tmp_path / "cyc"
    cyc.mkdir()
    (cyc / "Snakefile").write_text(
        'rule r1:\n    input:\n        "b.txt",\n    output:\n        "a.txt",\n    shell:\n        "touch a.txt"\n'
        'rule r2:\n    input:\n        "a.txt",\n    output:\n        "b.txt",\n    shell:\n        "touch b.txt"\n',
        encoding="utf-8",
    )
    p_cyc = subprocess.run([str(shim), "--cores", "1", "r1"], cwd=str(cyc), env=env, capture_output=True, text=True)
    assert p_cyc.returncode != 0 and "cycle" in p_cyc.stderr.lower()

    # 6. Path security: escaping output, link/../a traversal, symlinked output, directory output, FIFO output,
    #    symlinked --directory, symlinked --snakefile, symlinked metadata file, and mid-run metadata dir symlink.
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")

    esc = tmp_path / "esc"
    esc.mkdir()
    (esc / "Snakefile").write_text(
        'rule bad:\n    output:\n        "../outside.txt",\n    shell:\n        "echo x > ../outside.txt"\n',
        encoding="utf-8",
    )
    p_esc = subprocess.run([str(shim), "--cores", "1", "bad"], cwd=str(esc), env=env, capture_output=True, text=True)
    assert p_esc.returncode != 0 and outside.read_text(encoding="utf-8") == "keep\n"

    trav = tmp_path / "trav"
    trav.mkdir()
    other_dir = tmp_path / "other-dir"
    other_dir.mkdir()
    (trav / "a.txt").write_text("local-keep\n", encoding="utf-8")
    (trav / "link").symlink_to(other_dir)
    (trav / "Snakefile").write_text(
        'rule bad:\n    output:\n        "link/../a.txt",\n    shell:\n        "echo x > a.txt"\n',
        encoding="utf-8",
    )
    p_trav = subprocess.run([str(shim), "--cores", "1", "bad"], cwd=str(trav), env=env, capture_output=True, text=True)
    assert p_trav.returncode != 0 and (trav / "a.txt").read_text(encoding="utf-8") == "local-keep\n"

    sym = tmp_path / "sym"
    sym.mkdir()
    (sym / "link.txt").symlink_to(outside)
    (sym / "Snakefile").write_text(
        'rule bad:\n    output:\n        "link.txt",\n    shell:\n        "echo x > link.txt"\n',
        encoding="utf-8",
    )
    p_sym = subprocess.run([str(shim), "--cores", "1", "bad"], cwd=str(sym), env=env, capture_output=True, text=True)
    assert p_sym.returncode != 0 and outside.read_text(encoding="utf-8") == "keep\n"

    dir_out = tmp_path / "dirout"
    (dir_out / "adir").mkdir(parents=True)
    (dir_out / "Snakefile").write_text(
        'rule bad:\n    output:\n        "adir",\n    shell:\n        "true"\n',
        encoding="utf-8",
    )
    p_dir = subprocess.run([str(shim), "--cores", "1", "bad"], cwd=str(dir_out), env=env, capture_output=True, text=True)
    assert p_dir.returncode != 0 and "Directory output" in p_dir.stderr

    fifo_dir = tmp_path / "fifodir"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "pipe.out")
    (fifo_dir / "Snakefile").write_text(
        'rule bad:\n    output:\n        "pipe.out",\n    shell:\n        "true"\n',
        encoding="utf-8",
    )
    p_fifo = subprocess.run(
        [str(shim), "--cores", "1", "bad"], cwd=str(fifo_dir), env=env, capture_output=True, text=True
    )
    assert p_fifo.returncode != 0 and "Non-regular output" in p_fifo.stderr
    assert stat.S_ISFIFO((fifo_dir / "pipe.out").lstat().st_mode)

    # Linked --directory and linked --snakefile refused before touching anything.
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "out.txt").write_text("victim-keep\n", encoding="utf-8")
    (victim / "evil.smk").write_text(
        'rule bad:\n    output:\n        "out.txt",\n    shell:\n        "echo hacked > out.txt"\n',
        encoding="utf-8",
    )
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "run").symlink_to(victim)
    (caller / "Snakefile").symlink_to(victim / "evil.smk")
    p_lsf = subprocess.run([str(shim), "--cores", "1"], cwd=str(caller), env=env, capture_output=True, text=True)
    assert p_lsf.returncode != 0 and "symlink" in p_lsf.stderr.lower()
    (caller / "Snakefile").unlink()
    (caller / "Snakefile").write_text(
        'rule bad:\n    output:\n        "out.txt",\n    shell:\n        "echo hacked > out.txt"\n',
        encoding="utf-8",
    )
    p_ldir = subprocess.run(
        [str(shim), "-d", "run", "--cores", "1"], cwd=str(caller), env=env, capture_output=True, text=True
    )
    assert p_ldir.returncode != 0 and "symlink" in p_ldir.stderr.lower()
    assert (victim / "out.txt").read_text(encoding="utf-8") == "victim-keep\n"

    # Symlink at metadata destination rejected in preflight BEFORE unlinking stale output.
    meta_link_dir = tmp_path / "metalink"
    (meta_link_dir / ".snakemake" / "metadata").mkdir(parents=True)
    (meta_link_dir / "out.txt").write_text("stale-keep\n", encoding="utf-8")
    b64_out = base64.urlsafe_b64encode(b"out.txt").decode("ascii")
    (meta_link_dir / ".snakemake" / "metadata" / b64_out).symlink_to(outside)
    (meta_link_dir / "Snakefile").write_text(
        'rule r:\n    output:\n        "out.txt",\n    shell:\n        "echo new > out.txt"\n',
        encoding="utf-8",
    )
    p_ml = subprocess.run([str(shim), "--cores", "1"], cwd=str(meta_link_dir), env=env, capture_output=True, text=True)
    assert p_ml.returncode != 0 and "symlink" in p_ml.stderr.lower()
    assert (meta_link_dir / "out.txt").read_text(encoding="utf-8") == "stale-keep\n"
    assert outside.read_text(encoding="utf-8") == "keep\n"

    # Stage 1 replacing .snakemake/metadata with a symlink dir is caught before publishing outside
    # (quote path properly even when target directory contains spaces).
    mid_link = tmp_path / "midlink"
    mid_link.mkdir()
    outside_meta = tmp_path / "outside meta"
    outside_meta.mkdir()
    mid_shell = (
        f"echo a > a.txt && rm -rf .snakemake/metadata && "
        f"ln -s {shlex.quote(str(outside_meta))} .snakemake/metadata"
    )
    (mid_link / "Snakefile").write_text(
        f'rule r1:\n    output:\n        "a.txt",\n    shell:\n        {json.dumps(mid_shell)}\n',
        encoding="utf-8",
    )
    p_mid = subprocess.run([str(shim), "--cores", "1"], cwd=str(mid_link), env=env, capture_output=True, text=True)
    assert p_mid.returncode != 0 and "symlink" in p_mid.stderr.lower()
    assert list(outside_meta.iterdir()) == []

    # Missing comma separator between consecutive output string literals is refused BEFORE unlinking a/b.
    nocomma = tmp_path / "nocomma"
    nocomma.mkdir()
    (nocomma / "a").write_text("keep-a\n", encoding="utf-8")
    (nocomma / "b").write_text("keep-b\n", encoding="utf-8")
    (nocomma / "Snakefile").write_text(
        'rule bad:\n    output:\n        "a"\n        "b"\n    shell:\n        "echo x > ab"\n',
        encoding="utf-8",
    )
    p_nc = subprocess.run([str(shim), "--cores", "1"], cwd=str(nocomma), env=env, capture_output=True, text=True)
    assert p_nc.returncode != 0 and "comma" in p_nc.stderr.lower()
    assert (nocomma / "a").read_text(encoding="utf-8") == "keep-a\n"
    assert (nocomma / "b").read_text(encoding="utf-8") == "keep-b\n"

    # Filesystem alias between input and output (hardlink, plus case-folded alias on case-insensitive FS)
    # is rejected BEFORE unlinking the input.
    alias_dir = tmp_path / "aliasdir"
    alias_dir.mkdir()
    (alias_dir / "in_file").write_text("keep-in\n", encoding="utf-8")
    os.link(alias_dir / "in_file", alias_dir / "out_alias")
    (alias_dir / "Snakefile").write_text(
        'rule bad:\n    input:\n        "in_file",\n    output:\n        "out_alias",\n'
        '    shell:\n        "cat in_file > out_alias"\n',
        encoding="utf-8",
    )
    p_al = subprocess.run([str(shim), "--cores", "1"], cwd=str(alias_dir), env=env, capture_output=True, text=True)
    assert p_al.returncode != 0 and "aliases input" in p_al.stderr
    assert (alias_dir / "in_file").read_text(encoding="utf-8") == "keep-in\n"

    # Strict Bash pipefail semantics: `false | cat > out` MUST fail and publish NO metadata.
    pipe_dir = tmp_path / "pipedir"
    pipe_dir.mkdir()
    (pipe_dir / "Snakefile").write_text(
        'rule badpipe:\n    output:\n        "out.txt",\n    shell:\n        "false | cat > out.txt"\n',
        encoding="utf-8",
    )
    p_pf = subprocess.run([str(shim), "--cores", "1"], cwd=str(pipe_dir), env=env, capture_output=True, text=True)
    assert p_pf.returncode != 0
    pipe_meta = pipe_dir / ".snakemake" / "metadata"
    assert not pipe_meta.exists() or list(pipe_meta.iterdir()) == []

    # Unsupported Snakemake shell formatting (`{input}`) is refused BEFORE any output mutation.
    fmt_dir = tmp_path / "fmtdir"
    fmt_dir.mkdir()
    (fmt_dir / "a.txt").write_text("hello\n", encoding="utf-8")
    (fmt_dir / "out.txt").write_text("keep-out\n", encoding="utf-8")
    (fmt_dir / "Snakefile").write_text(
        'rule fmt:\n    input:\n        "a.txt",\n    output:\n        "out.txt",\n'
        '    shell:\n        "echo {input} > out.txt"\n',
        encoding="utf-8",
    )
    p_fmt = subprocess.run([str(shim), "--cores", "1"], cwd=str(fmt_dir), env=env, capture_output=True, text=True)
    assert p_fmt.returncode != 0 and "formatting" in p_fmt.stderr.lower()
    assert (fmt_dir / "out.txt").read_text(encoding="utf-8") == "keep-out\n"

    # Snakefile syntax errors / unsupported directives / malformed rule ordering / unindented literals fail cleanly.
    for label, sf_body in (
        ("named_input", 'rule r:\n    input:\n        a="x.txt",\n    shell:\n        "true"\n'),
        ("dup_shell", 'rule r:\n    shell:\n        "true"\n        "true"\n'),
        ("out_after_shell", 'rule r:\n    shell:\n        "true"\n    output:\n        "x.txt",\n'),
        ("unindented_shell", 'rule r:\n    output:\n        "x.txt",\n    shell:\n"touch x.txt"\n'),
        ("out_no_shell", 'rule r:\n    output:\n        "x.txt",\n'),
        ("bad_syntax", 'rule r:\n    shell:\n        "unterminated\n'),
    ):
        bad_sf = tmp_path / f"sf-{label}"
        bad_sf.mkdir()
        (bad_sf / "Snakefile").write_text(sf_body, encoding="utf-8")
        p_sf = subprocess.run([str(shim), "--cores", "1"], cwd=str(bad_sf), env=env, capture_output=True, text=True)
        assert p_sf.returncode != 0 and "Traceback" not in p_sf.stderr, (label, p_sf.stderr)
        assert not (bad_sf / "x.txt").exists()

    # 7. Generator preflight, `--target-dir .` preservation, and staging-directory failure boundary.
    empty_dir = tmp_path / "existing-empty"
    empty_dir.mkdir(mode=0o755)
    orig_mode = stat.S_IMODE(empty_dir.stat().st_mode)
    orig_ino = empty_dir.stat().st_ino
    with pytest.raises(ValueError, match="Invalid Mycelium plugin root"):
        snakemake_r_canary.create_snakemake_r_canary_repo(empty_dir, plugin_root=tmp_path / "missing-plugin")
    assert list(empty_dir.iterdir()) == []

    # `--target-dir .` inside an existing empty directory MUST preserve inode, permissions, and caller cwd!
    dot_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                f"import os, sys; sys.path.insert(0, {str(TOOLS_DIR)!r}); "
                "import snakemake_r_canary as m; "
                "m.create_snakemake_r_canary_repo(os.curdir); "
                "assert os.getcwd(); "
                "assert os.path.isfile('Snakefile')"
            ),
        ],
        cwd=str(empty_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert dot_proc.returncode == 0, dot_proc.stdout + dot_proc.stderr
    assert empty_dir.stat().st_ino == orig_ino
    assert stat.S_IMODE(empty_dir.stat().st_mode) == orig_mode
    assert (empty_dir / "Snakefile").is_file()
    assert (
        subprocess.run(
            ["git", "-C", str(empty_dir), "config", "--get", "maintenance.auto"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == "false"
    )

    # Refuses non-empty, symlink, and file targets.
    with pytest.raises(ValueError, match="non-empty"):
        snakemake_r_canary.create_snakemake_r_canary_repo(empty_dir, plugin_root=REPO_ROOT)
    sym_target = tmp_path / "sym-target"
    sym_target.symlink_to(tmp_path / "sym-dest")
    with pytest.raises(ValueError, match="symlink target"):
        snakemake_r_canary.create_snakemake_r_canary_repo(sym_target, plugin_root=REPO_ROOT)
    file_target = tmp_path / "file-target"
    file_target.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="non-directory target"):
        snakemake_r_canary.create_snakemake_r_canary_repo(file_target, plugin_root=REPO_ROOT)

    # Publication rollback preserves concurrent additions written inside an already-moved subdir!
    rb_stage = tmp_path / "rb-stage"
    (rb_stage / "a_dir").mkdir(parents=True)
    (rb_stage / "a_dir" / "staged.txt").write_text("from-stage\n", encoding="utf-8")
    (rb_stage / "b_dir").mkdir(parents=True)
    (rb_stage / "b_dir" / "staged2.txt").write_text("from-stage-2\n", encoding="utf-8")
    rb_target = tmp_path / "rb-target"
    rb_target.mkdir()
    orig_rename = snakemake_r_canary.os.rename

    def _inject_concurrent_addition(src: Path, dst: Path) -> None:
        orig_rename(src, dst)
        if Path(dst).name == "a_dir":
            (rb_target / "a_dir" / "concurrent.txt").write_text("do-not-delete\n", encoding="utf-8")
            (rb_target / "b_dir").mkdir()

    monkeypatch.setattr(snakemake_r_canary.os, "rename", _inject_concurrent_addition)
    try:
        with pytest.raises(ValueError, match="Concurrent path appeared"):
            snakemake_r_canary._publish_staged_into_existing_dir(rb_stage, rb_target, rb_target)
    finally:
        monkeypatch.setattr(snakemake_r_canary.os, "rename", orig_rename)
    assert not (rb_target / "a_dir" / "staged.txt").exists()
    assert (rb_target / "a_dir" / "concurrent.txt").read_text(encoding="utf-8") == "do-not-delete\n"

    # Staging failure boundary: concurrent files in existing empty dir remain completely untouched!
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
    assert "XDG_CACHE_HOME=" in proc.stdout and "$PWD" not in proc.stdout
    assert f"{target.resolve() / '.snakemake' / 'cache'}" in proc.stdout
    assert "export_declared_steps --root . snakemake" in proc.stdout
    assert "plan-review" in proc.stdout
    assert "validate_review_report --seal-sidecar" in proc.stdout
    assert "Turn 2 / post-Stop check" in proc.stdout
    assert proc.stdout.index("finish Turn 1") < proc.stdout.index("ingest-review --require-sidecar")
    assert (target / "Snakefile").is_file()
    assert (target / "analysis" / "canary_r" / "scripts" / "02_fit.R").is_file()
