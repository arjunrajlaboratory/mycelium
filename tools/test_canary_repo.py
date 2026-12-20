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
PROVENANCE_SCHEMA = REPO_ROOT / "skills" / "core" / "references" / "provenance-schema.json"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import canary_repo  # noqa: E402
import setup_workflow  # noqa: E402


def _clean_env_with_shims(shim_bin: Path, home_dir: Path) -> dict[str, str]:
    shim_bin.mkdir(parents=True, exist_ok=True)
    py_shim = shim_bin / "python3"
    if not py_shim.exists():
        canary_repo._write_exclusive_file(
            py_shim,
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
            mode=0o755,
        )
    env = canary_repo._isolated_git_env(home_dir)
    env["PATH"] = f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    return env


def test_canary_repo_creates_valid_project_and_verifies_strict_dvc_provenance(tmp_path: Path) -> None:
    repo = canary_repo.create_canary_repo(tmp_path / "canary", plugin_root=REPO_ROOT)

    # Passes structural validation cleanly, configures repo-local DVC site cache, and keeps local files untracked.
    res_val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_val.returncode == 0, res_val.stdout + res_val.stderr
    assert (repo / ".mycelium" / "helper.py").is_file()
    assert (repo / ".dvc" / "config").is_file()
    assert (repo / ".dvc" / "config.local").is_file()
    assert (repo / ".dvc" / ".gitignore").is_file()
    assert setup_workflow._inspect_dvc_site_cache(repo) == "configured"
    assert (repo / "data" / "metadata" / "synthetic_cohort" / "source.json").is_file()
    tracked = subprocess.run(
        ["git", "-C", str(repo), "ls-files"],
        env=canary_repo._isolated_git_env(tmp_path / "home-ls"),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert ".claude/settings.local.json" not in tracked, tracked
    assert ".dvc/config.local" not in tracked, tracked

    # setup_workflow status recognizes canonical workflow.json cleanly.
    wf_status = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "setup_workflow.py"), "--target-dir", str(repo), "status"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert wf_status.returncode == 0, wf_status.stdout + wf_status.stderr
    assert "dvc" in wf_status.stdout.lower(), wf_status.stdout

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

    # Offline DVC shim executes both stages and produces real schema-valid declared steps.
    shim_bin = tmp_path / "shim-bin"
    canary_repo.make_dvc_shim(shim_bin)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    env = _clean_env_with_shims(shim_bin, home_dir)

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

    # Verify Student-t p-value (~7.64e-23 for df=17) and 20-cell fitted access record.
    fit_summary = json.loads((repo / "analysis" / "canary" / "outputs" / "fit_summary.json").read_text(encoding="utf-8"))
    assert fit_summary["df"] == 17
    assert abs(fit_summary["p_value"] - 7.64e-23) / 7.64e-23 < 0.05, fit_summary["p_value"]
    access_doc = json.loads((repo / "analysis" / "canary" / "outputs" / "access.json").read_text(encoding="utf-8"))
    access_by_name = {r["name"]: r for r in access_doc.get("records", [])}
    assert access_by_name["cohort_cells"]["distinct"] == 60
    assert access_by_name["fit_cells"]["distinct"] == 20
    assert access_by_name["fit_cells"]["id_set_sha256"] == access_by_name["test_cells"]["id_set_sha256"]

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
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
            raise
    else:
        schema = json.loads(PROVENANCE_SCHEMA.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(
            {"$ref": "#/$defs/declared_steps", "$defs": schema["$defs"]}
        ).validate(rec_doc)

    # P3-16: Verify unique stage names and unique output paths (no silent dict-comp shadowing).
    step_list = rec_doc["steps"]
    step_names = [s["step"] for s in step_list]
    assert len(step_names) == len(set(step_names)) == 2, step_names
    steps_by_name = {step["step"]: step for step in step_list}
    assert set(steps_by_name) == {"qc", "fit"}
    for stage_name, expected_outs in (
        (
            "qc",
            {
                "analysis/canary/outputs/qc_clean.csv": "matches-run",
                "analysis/canary/outputs/qc_summary.json": "matches-run",
            },
        ),
        (
            "fit",
            {
                "analysis/canary/outputs/fit_summary.json": "matches-run",
                "analysis/canary/outputs/numbers.json": "matches-run",
                "analysis/canary/outputs/access.json": "matches-run",
            },
        ),
    ):
        outs = steps_by_name[stage_name]["outputs"]
        out_paths = [o["path"] for o in outs]
        assert len(out_paths) == len(set(out_paths)), (stage_name, out_paths)
        assert {o["path"]: o["hash_status"] for o in outs} == expected_outs
        p_in = [i for i in steps_by_name[stage_name]["inputs"] if i["path"] == "analysis/canary/params.yaml"]
        assert len(p_in) == 1 and p_in[0]["hash_status"] == "params-match", (stage_name, p_in)

    # check_md_report (--check-sources --json) verifies all 5 spans with 0 findings.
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
    assert md_payload["summary"]["checked_spans"] == 5 and md_payload["findings"] == [], md_payload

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

    # Claim ledger sync-declared-deps -> run-checks -> verify (strict!) proves DVC table producers.
    for cmd in (
        ["claim_ledger", "sync-declared-deps", "--write"],
        ["claim_ledger", "run-checks", "--python", sys.executable, "--write"],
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

    ver = subprocess.run(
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
    assert ver.returncode == 0, ver.stdout + ver.stderr
    ver_doc = json.loads(ver.stdout)
    assert ver_doc["passed"] is True, ver_doc
    c1 = ver_doc["provenance"]["claims"]["C1"]
    assert c1["status"] == "verified", c1
    assert any(
        t.get("table") == "analysis/canary/outputs/fit_summary.json"
        and t.get("status") == "verified"
        and t.get("code") == "declared_tool_verified"
        and t.get("declared_step") == "declared:dvc:analysis/canary/dvc.yaml:fit"
        for t in c1["tables"]
    ), c1["tables"]
    assert c1["value_bindings"] and c1["markdown_bindings"] and c1["access_bindings"] and c1["metadata_bindings"], c1

    # Negative provenance regression (P2-3 + P2-8): tampering with upstream QC output must
    # specifically flag fit_summary.json with contradiction + declared_input_drifted naming qc_clean.csv.
    qc_clean = repo / "analysis" / "canary" / "outputs" / "qc_clean.csv"
    qc_clean.write_text(qc_clean.read_text(encoding="utf-8") + "C999,treated,B1,test,99.0\n", encoding="utf-8")
    ver_tampered = subprocess.run(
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
    assert ver_tampered.returncode != 0, ver_tampered.stdout
    tampered_doc = json.loads(ver_tampered.stdout)
    c1_bad = tampered_doc["provenance"]["claims"]["C1"]
    fit_table_rec = next(
        (t for t in c1_bad["tables"] if t.get("table") == "analysis/canary/outputs/fit_summary.json"),
        None,
    )
    assert fit_table_rec is not None, c1_bad["tables"]
    assert fit_table_rec.get("status") == "contradiction", fit_table_rec
    assert fit_table_rec.get("code") == "declared_input_drifted", fit_table_rec
    assert "qc_clean.csv" in json.dumps(fit_table_rec), fit_table_rec


def test_canary_repo_git_isolation_does_not_touch_caller_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1 regression: inherited GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE must never touch a caller repo."""
    sentinel = tmp_path / "sentinel"
    sentinel.mkdir()
    clean_env = canary_repo._isolated_git_env(tmp_path / "sentinel-home")
    subprocess.run(["git", "init", "-q", "-b", "main", str(sentinel)], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "config", "user.email", "orig@example.invalid"], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "config", "user.name", "Original User"], env=clean_env, check=True)
    (sentinel / "keep.txt").write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sentinel), "add", "keep.txt"], env=clean_env, check=True)
    subprocess.run(["git", "-C", str(sentinel), "commit", "-q", "-m", "initial"], env=clean_env, check=True)
    head_before = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()

    monkeypatch.setenv("GIT_DIR", str(sentinel / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sentinel))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sentinel / ".git" / "index"))

    canary = canary_repo.create_canary_repo(tmp_path / "canary-under-git-env", plugin_root=REPO_ROOT)
    assert (canary / ".git").is_dir()

    head_after = subprocess.run(
        ["git", "-C", str(sentinel), "rev-parse", "HEAD"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()
    user_after = subprocess.run(
        ["git", "-C", str(sentinel), "config", "user.name"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()
    status_after = subprocess.run(
        ["git", "-C", str(sentinel), "status", "--porcelain"], env=clean_env, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert head_after == head_before
    assert user_after == "Original User"
    assert status_after == ""


def test_dvc_shim_dependency_order_stale_output_rejection_and_containment_safety(tmp_path: Path) -> None:
    """P1-2, P1-4, & P2-11 regression: topological ordering on :consume, stale-output removal,
    unsupported command/flag rejection, dotted params, symlink refusal, and refusal to delete
    directories or paths escaping the repository."""
    repo = canary_repo.create_canary_repo(tmp_path / "dotted", plugin_root=REPO_ROOT)
    wf_dir = repo / "analysis" / "dotted"
    wf_dir.mkdir(parents=True)
    (wf_dir / "params.yaml").write_text("qc:\n  min_rows: 50\n  alpha: 0.05\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n"
        "  prep:\n"
        "    cmd: python3 -c \"from pathlib import Path; Path('mid.txt').write_text('fresh\\n')\"\n"
        "    params:\n"
        "      - params.yaml:\n"
        "          - qc.min_rows\n"
        "      - params.yaml:\n"
        "          - qc.alpha\n"
        "    outs:\n"
        "      - mid.txt\n"
        "  consume:\n"
        "    cmd: python3 -c \"from pathlib import Path; Path('out.txt').write_text(Path('mid.txt').read_text())\"\n"
        "    deps:\n"
        "      - mid.txt\n"
        "    outs:\n"
        "      - out.txt\n",
        encoding="utf-8",
    )

    # P1-2: make_dvc_shim refuses symlinked bin_dir and existing targets.
    real_bin = tmp_path / "real-bin"
    real_bin.mkdir()
    link_bin = tmp_path / "link-bin"
    link_bin.symlink_to(real_bin)
    with pytest.raises(ValueError, match="symlink"):
        canary_repo.make_dvc_shim(link_bin)

    shim_bin = tmp_path / "shim"
    canary_repo.make_dvc_shim(shim_bin)
    with pytest.raises(ValueError, match="overwrite"):
        canary_repo.make_dvc_shim(shim_bin)

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    env = _clean_env_with_shims(shim_bin, home_dir)

    # Rejects unknown subcommand and unsupported repro flags.
    assert subprocess.run(["dvc", "status"], cwd=str(repo), env=env, capture_output=True).returncode == 2
    assert subprocess.run(["dvc", "repro", "--bogus-flag"], cwd=str(repo), env=env, capture_output=True).returncode == 2

    # --dry exits 0 without executing.
    assert subprocess.run(
        ["dvc", "repro", "--dry", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True
    ).returncode == 0
    assert not (wf_dir / "mid.txt").exists()

    # Unknown stage filter fails nonzero.
    assert subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml:nonexistent"], cwd=str(repo), env=env, capture_output=True
    ).returncode != 0

    # Targeting `:consume` automatically runs prerequisite `prep` first in dependency order.
    repro = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml:consume"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert repro.returncode == 0, repro.stdout + repro.stderr
    assert (wf_dir / "out.txt").read_text(encoding="utf-8") == "fresh\n"
    lock_text = (wf_dir / "dvc.lock").read_text(encoding="utf-8")
    assert "qc.min_rows: 50" in lock_text and "qc.alpha: 0.05" in lock_text, lock_text

    # Stale-output regression (P2-11): if a stage stops writing `out.txt`, shim unlinks the
    # pre-existing regular file before execution and fails nonzero.
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n"
        "  stale_check:\n"
        "    cmd: python3 -c \"pass\"\n"
        "    outs:\n"
        "      - out.txt\n",
        encoding="utf-8",
    )
    assert (wf_dir / "out.txt").is_file()
    stale_repro = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert stale_repro.returncode != 0
    assert "did not produce regular output" in stale_repro.stderr

    # P1-4 regression: shim refuses directory outputs and escaping paths without deleting either.
    keep_dir = wf_dir / "precious_dir"
    keep_dir.mkdir()
    (keep_dir / "keep.txt").write_text("safe\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n  bad_dir:\n    cmd: true\n    outs:\n      - precious_dir\n",
        encoding="utf-8",
    )
    dir_res = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True, text=True
    )
    assert dir_res.returncode == 2
    assert (keep_dir / "keep.txt").read_text(encoding="utf-8") == "safe\n"

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("untouched\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n  escape:\n    cmd: true\n    outs:\n      - ../../../outside.txt\n",
        encoding="utf-8",
    )
    esc_res = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True, text=True
    )
    assert esc_res.returncode == 2
    assert outside_file.read_text(encoding="utf-8") == "untouched\n"

    # Round-3 P1-1 regression: stage 1 creates `outputs` as a symlink to an external directory
    # containing `sample.csv`; stage 2 declares `outputs/sample.csv`. Shim must refuse symlink
    # component BEFORE unlinking and leave the external file completely intact.
    ext_storage = tmp_path / "external-storage"
    ext_storage.mkdir()
    ext_sample = ext_storage / "sample.csv"
    ext_sample.write_text("precious-external-data\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n"
        "  make_link:\n"
        f"    cmd: python3 -c \"import os; os.symlink({str(ext_storage)!r}, 'linked_out')\"\n"
        "    outs: []\n"
        "  touch_through_link:\n"
        "    cmd: python3 -c \"from pathlib import Path; Path('linked_out/sample.csv').write_text('pwned')\"\n"
        "    outs:\n"
        "      - linked_out/sample.csv\n",
        encoding="utf-8",
    )
    link_stage_res = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True, text=True
    )
    assert link_stage_res.returncode == 2, link_stage_res.stderr
    assert ext_sample.read_text(encoding="utf-8") == "precious-external-data\n"

    # Round-3 P1-2 regression: symlinked dvc.lock pointing outside repo must be refused without
    # executing stages or overwriting the external file.
    ext_lock = tmp_path / "external-lock.yaml"
    ext_lock.write_text("schema: '2.0'\nstages: {}\n# external-marker\n", encoding="utf-8")
    if (wf_dir / "dvc.lock").exists() or (wf_dir / "dvc.lock").is_symlink():
        (wf_dir / "dvc.lock").unlink()
    (wf_dir / "dvc.lock").symlink_to(ext_lock)
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n"
        "  ok:\n"
        "    cmd: python3 -c \"from pathlib import Path; Path('ok.txt').write_text('ok\\n')\"\n"
        "    outs:\n"
        "      - ok.txt\n",
        encoding="utf-8",
    )
    lock_sym_res = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True, text=True
    )
    assert lock_sym_res.returncode == 2, lock_sym_res.stderr
    assert "external-marker" in ext_lock.read_text(encoding="utf-8")
    assert not (wf_dir / "ok.txt").exists()

    # Round-4 P2-1 regression: invalid/escaping params file must be rejected BEFORE unlinking
    # an existing valid output file.
    (wf_dir / "dvc.lock").unlink()
    (wf_dir / "dvc.yaml").unlink()
    valid_existing_out = wf_dir / "keep_valid.txt"
    valid_existing_out.write_text("still-valid\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").write_text(
        "stages:\n"
        "  bad_params:\n"
        "    cmd: python3 -c \"from pathlib import Path; Path('keep_valid.txt').write_text('clobbered')\"\n"
        "    params:\n"
        "      - ../../../outside.txt:\n"
        "          - foo\n"
        "    outs:\n"
        "      - keep_valid.txt\n",
        encoding="utf-8",
    )
    bad_param_res = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True, text=True
    )
    assert bad_param_res.returncode == 2, bad_param_res.stderr
    assert "params" in bad_param_res.stderr, bad_param_res.stderr
    assert valid_existing_out.read_text(encoding="utf-8") == "still-valid\n"

    # Symlinked dvc.yaml target itself must also be refused before reading.
    ext_wf = tmp_path / "external-dvc.yaml"
    ext_wf.write_text("stages:\n  ext:\n    cmd: true\n", encoding="utf-8")
    (wf_dir / "dvc.yaml").unlink()
    (wf_dir / "dvc.yaml").symlink_to(ext_wf)
    wf_sym_res = subprocess.run(
        ["dvc", "repro", "analysis/dotted/dvc.yaml"], cwd=str(repo), env=env, capture_output=True, text=True
    )
    assert wf_sym_res.returncode == 2, wf_sym_res.stderr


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
    assert "skills/lifecycle-audit/SKILL.md" in proc.stdout
    res_val = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "validate_structure.py"), "--target-dir", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_val.returncode == 0, res_val.stdout + res_val.stderr
