"""Tests for export_declared_steps — Mycelium's record of declared workflow steps.

The DVC and Snakemake inputs below copy the formats DVC 3.67 and Snakemake
9.27 wrote for a two-step example (see docs/plans/declared-workflows.md).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export_declared_steps as eds  # noqa: E402

# File modes, symlinks, mtimes and the stat-keyed hash cache differ by OS.
pytestmark = pytest.mark.platform

needs_yaml = pytest.mark.skipif(eds._yaml_loader() is None,
                                reason="no YAML library (DVC installs one)")

RECORDS = Path(".living") / "log" / "declared-steps"


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".living").mkdir()
    return tmp_path


def put(root: Path, rel: str, data: bytes | str) -> bytes:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode() if isinstance(data, str) else data
    path.write_bytes(raw)
    return raw


def run(root: Path, tool: str) -> int:
    return eds.main(["--root", str(root), tool])


def record(root: Path, tool: str, source: str) -> dict:
    return json.loads((root / eds.record_path(tool, source)).read_text())


def all_records(root: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((root / RECORDS).rglob("*.json"))]


def steps_by_name(root: Path, analysis: str | None = None) -> dict:
    """Every recorded step by name, from every record (step names in these
    tests are unique), optionally only those of one analysis."""
    return {s["step"]: s for doc in all_records(root) for s in doc["steps"]
            if analysis is None or s["analysis"] == analysis}


def files(step: dict, direction: str) -> dict:
    return {f["path"]: f for f in step[direction]}


# --------------------------------------------------------------------------
# DVC


def lock_entry(path: str, raw: bytes, *, legacy: bool = False) -> str:
    hash_line = "" if legacy else "      hash: md5\n"
    return (f"    - path: {path}\n{hash_line}      md5: {md5(raw)}\n"
            f"      size: {len(raw)}\n")


def two_stage_dvc(root: Path, *, wdir: str | None = "../..") -> dict[str, bytes]:
    """The guide's example: prepare then fit, written as DVC wrote it."""
    raw = {
        "data/raw/counts.csv": put(root, "data/raw/counts.csv", "g,v\na,1\n"),
        "analysis/ef/scripts/prepare.py": put(root, "analysis/ef/scripts/prepare.py", "p\n"),
        "analysis/ef/scripts/fit.py": put(root, "analysis/ef/scripts/fit.py", "f\n"),
        "analysis/ef/outputs/clean.csv": put(root, "analysis/ef/outputs/clean.csv", "G,V\n"),
        "analysis/ef/outputs/summary.json": put(root, "analysis/ef/outputs/summary.json", "{}"),
    }
    prefix = "" if wdir == "../.." else "../../"
    wdir_line = f"    wdir: {wdir}\n" if wdir else ""

    def p(rel: str) -> str:
        return rel if wdir == "../.." else rel.removeprefix("analysis/ef/") \
            if rel.startswith("analysis/ef/") else prefix + rel

    put(root, "analysis/ef/dvc.yaml", (
        "stages:\n"
        f"  prepare:\n{wdir_line}"
        f"    cmd: python3 {p('analysis/ef/scripts/prepare.py')}\n"
        f"    deps: [{p('data/raw/counts.csv')}, {p('analysis/ef/scripts/prepare.py')}]\n"
        f"    outs:\n      - {p('analysis/ef/outputs/clean.csv')}:\n          cache: false\n"
        f"  fit:\n{wdir_line}"
        f"    cmd: python3 {p('analysis/ef/scripts/fit.py')}\n"
        f"    deps: [{p('analysis/ef/outputs/clean.csv')}, {p('analysis/ef/scripts/fit.py')}]\n"
        f"    outs:\n      - {p('analysis/ef/outputs/summary.json')}:\n          cache: false\n"))
    put(root, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n"
        "  prepare:\n"
        # DVC folds a long command across lines, leaving a trailing space.
        f"    cmd: python3 {p('analysis/ef/scripts/prepare.py')} \n"
        f"      {p('data/raw/counts.csv')}\n"
        "    deps:\n"
        + lock_entry(p("analysis/ef/scripts/prepare.py"), raw["analysis/ef/scripts/prepare.py"])
        + lock_entry(p("data/raw/counts.csv"), raw["data/raw/counts.csv"])
        + "    outs:\n"
        + lock_entry(p("analysis/ef/outputs/clean.csv"), raw["analysis/ef/outputs/clean.csv"])
        + "  fit:\n"
        f"    cmd: python3 {p('analysis/ef/scripts/fit.py')}\n"
        "    deps:\n"
        + lock_entry(p("analysis/ef/outputs/clean.csv"), raw["analysis/ef/outputs/clean.csv"])
        + lock_entry(p("analysis/ef/scripts/fit.py"), raw["analysis/ef/scripts/fit.py"])
        + "    outs:\n"
        + lock_entry(p("analysis/ef/outputs/summary.json"),
                     raw["analysis/ef/outputs/summary.json"])))
    return raw


@needs_yaml
def test_dvc_steps_are_recorded_with_the_content_each_step_used(repo):
    raw = two_stage_dvc(repo)
    assert run(repo, "dvc") == 0
    # One record per workflow file, named by it.
    doc = record(repo, "dvc", "analysis/ef/dvc.yaml")
    assert (doc["schema"], doc["tool"], doc["source"]) == (eds.SCHEMA, "dvc",
                                                           "analysis/ef/dvc.yaml")
    assert eds.record_path("dvc", "analysis/ef/dvc.yaml").as_posix() == \
        ".living/log/declared-steps/dvc/analysis%2Fef%2Fdvc.yaml.json"
    steps = steps_by_name(repo, "ef")
    assert set(steps) == {"prepare", "fit"}
    prepare = steps["prepare"]
    assert prepare["tool"] == "dvc" and prepare["analysis"] == "ef"
    assert prepare["workflow_file"] == "analysis/ef/dvc.yaml"
    assert prepare["step_id"] == "dvc:analysis/ef/dvc.yaml:prepare"
    # No command text: a committed record keeps none unredacted.
    assert "cmd" not in prepare and "params" not in prepare
    data = files(prepare, "inputs")["data/raw/counts.csv"]
    assert data == {"path": "data/raw/counts.csv", "sha256": sha(raw["data/raw/counts.csv"]),
                    "size_bytes": len(raw["data/raw/counts.csv"]),
                    "hash_status": "matches-run",
                    "tool_hash": {"md5": md5(raw["data/raw/counts.csv"])}}
    out = files(steps["fit"], "outputs")["analysis/ef/outputs/summary.json"]
    assert out["hash_status"] == "matches-run"
    assert out["sha256"] == sha(raw["analysis/ef/outputs/summary.json"])


@needs_yaml
def test_dvc_lock_paths_are_relative_to_the_stage_wdir(repo):
    # Without `wdir`, DVC runs the stage in the dvc.yaml folder and the lock
    # names paths from there; the record always names them from the root.
    two_stage_dvc(repo, wdir=None)
    assert run(repo, "dvc") == 0
    prepare = steps_by_name(repo, "ef")["prepare"]
    assert set(files(prepare, "inputs")) == {"data/raw/counts.csv",
                                             "analysis/ef/scripts/prepare.py"}
    assert all(f["hash_status"] == "matches-run" for f in prepare["inputs"])


@needs_yaml
def test_an_input_edited_after_the_run_is_changed_since_run(repo):
    two_stage_dvc(repo)
    edited = put(repo, "data/raw/counts.csv", "g,v\na,999\n")
    assert run(repo, "dvc") == 0
    data = files(steps_by_name(repo, "ef")["prepare"], "inputs")["data/raw/counts.csv"]
    assert data["hash_status"] == "changed-since-run"
    assert data["sha256"] == sha(edited)  # the file now, not what the step used


@needs_yaml
def test_missing_folder_external_and_escaping_paths_are_not_hashed(repo):
    put(repo, "analysis/ef/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
    put(repo, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
        "    - path: data/gone.csv\n      hash: md5\n      md5: " + "0" * 32 + "\n      size: 1\n"
        "    - path: s3://bucket/key.csv\n      hash: md5\n      md5: " + "1" * 32 + "\n"
        "    - path: ../outside.csv\n      hash: md5\n      md5: " + "2" * 32 + "\n"
        "    outs:\n"
        "    - path: analysis/ef/outputs/tables\n      hash: md5\n"
        "      md5: " + "3" * 32 + ".dir\n      size: 10\n      nfiles: 2\n"))
    (repo / "analysis/ef/outputs/tables").mkdir(parents=True)
    (repo.parent / "outside.csv").write_text("secret")
    assert run(repo, "dvc") == 0
    step = steps_by_name(repo, "ef")["s"]
    inputs = files(step, "inputs")
    assert inputs["data/gone.csv"]["hash_status"] == "missing"
    assert inputs["s3://bucket/key.csv"]["hash_status"] == "external"
    assert inputs["../outside.csv"]["hash_status"] == "outside-repository"
    assert all(inputs[p].get("sha256") is None for p in inputs)
    assert files(step, "outputs")["analysis/ef/outputs/tables"]["hash_status"] == "directory"


@needs_yaml
def test_legacy_dvc2_hash_mismatch_is_not_called_a_change(repo):
    # DVC 2 hashed text with line endings normalised and wrote no `hash:`
    # key, so a different md5 there does not show the file changed.
    put(repo, "data/raw/a.csv", "x\r\n")
    put(repo, "analysis/ef/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
    put(repo, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
        "    - path: data/raw/a.csv\n      md5: " + md5(b"x\n") + "\n      size: 2\n"))
    assert run(repo, "dvc") == 0
    entry = files(steps_by_name(repo, "ef")["s"], "inputs")["data/raw/a.csv"]
    assert entry["hash_status"] == "at-export"


@needs_yaml
def test_templated_and_foreach_stages(repo):
    put(repo, "data/a.csv", "a")
    put(repo, "analysis/ef/dvc.yaml", (
        "stages:\n"
        "  per:\n    foreach: [a]\n    do:\n      wdir: ../..\n      cmd: x ${item}\n"
        "  tpl:\n    wdir: ${root}\n    cmd: y\n"))
    put(repo, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n"
        "  per@a:\n    cmd: x a\n    deps:\n" + lock_entry("data/a.csv", b"a")
        + "  tpl:\n    cmd: y\n    deps:\n" + lock_entry("data/a.csv", b"a")))
    assert run(repo, "dvc") == 0
    steps = steps_by_name(repo, "ef")
    assert files(steps["per@a"], "inputs")["data/a.csv"]["hash_status"] == "matches-run"
    # A templated wdir is not resolved here; the paths are kept unhashed.
    assert files(steps["tpl"], "inputs")["data/a.csv"]["hash_status"] == "unresolved"
    assert "wdir-unresolved" in steps["tpl"]["warnings"]


@needs_yaml
def test_only_stages_that_ran_are_recorded(repo):
    two_stage_dvc(repo)
    text = (repo / "analysis/ef/dvc.yaml").read_text()
    (repo / "analysis/ef/dvc.yaml").write_text(text + "  never:\n    cmd: z\n")
    assert run(repo, "dvc") == 0
    assert set(steps_by_name(repo, "ef")) == {"prepare", "fit"}


@needs_yaml
def test_rerunning_without_a_new_run_leaves_the_record_untouched(repo):
    two_stage_dvc(repo)
    assert run(repo, "dvc") == 0
    path = repo / eds.record_path("dvc", "analysis/ef/dvc.yaml")
    before = path.read_bytes()
    os.utime(path, ns=(1, 1))
    assert run(repo, "dvc") == 0
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == 1  # not rewritten


@needs_yaml
def test_a_dvc_record_is_kept_when_its_workflow_is_not_here(repo, capsys):
    # A sparse checkout, or a pipeline being removed: the export cannot tell
    # them apart, so the record stays and the export says so.
    two_stage_dvc(repo)
    assert run(repo, "dvc") == 0
    (repo / "analysis/ef/dvc.yaml").unlink()
    (repo / "analysis/ef/dvc.lock").unlink()
    assert run(repo, "dvc") == 0
    assert set(steps_by_name(repo)) == {"prepare", "fit"}
    assert "not in this checkout" in capsys.readouterr().out


@needs_yaml
def test_root_dvc_yaml_outputs_outside_an_analysis_belong_to_the_repository(repo):
    put(repo, "data/raw/a.csv", "a")
    put(repo, "data/processed/b.csv", "b")
    put(repo, "dvc.yaml", "stages:\n  clean:\n    cmd: c\n")
    put(repo, "dvc.lock", ("schema: '2.0'\nstages:\n  clean:\n    cmd: c\n    deps:\n"
                           + lock_entry("data/raw/a.csv", b"a") + "    outs:\n"
                           + lock_entry("data/processed/b.csv", b"b")))
    assert run(repo, "dvc") == 0
    step = steps_by_name(repo, "_repository")["clean"]
    assert step["workflow_file"] == "dvc.yaml"
    assert record(repo, "dvc", "dvc.yaml")["steps"] == [step]


def test_without_a_yaml_library_dvc_export_fails_clearly(repo, monkeypatch, capsys):
    put(repo, "dvc.yaml", "stages: {}\n")
    monkeypatch.setattr(eds, "_yaml_loader", lambda: None)
    assert run(repo, "dvc") == eds.EXIT_ERROR
    assert "YAML" in capsys.readouterr().err
    assert not (repo / RECORDS).exists()


# --------------------------------------------------------------------------
# Snakemake


def smk_record(root: Path, output: str, *, rule: str, inputs: dict[str, bytes | None],
               job_hash: int, incomplete: bool = False, name_max: int | None = None) -> None:
    """Write one `.snakemake/metadata` record as Snakemake 9 does, for a job
    that has just finished (its files are already written)."""
    now = time.time()
    out_path = Path(output) if Path(output).is_absolute() else root / output
    end = out_path.stat().st_mtime if out_path.exists() else now
    body = {
        "rule": rule, "input": sorted(inputs), "log": [], "params": [],
        "shellcmd": f"python3 run_{rule}.py", "code": "python3 {input}",
        "record_format_version": 6, "conda_env": None, "container_img_url": None,
        "software_stack_hash": "d41d8cd98f00b204e9800998ecf8427e", "job_hash": job_hash,
        "starttime": now, "endtime": end, "incomplete": incomplete,
        "external_jobid": None,
        "input_checksums": {p: f"sha256:{sha(raw)}" for p, raw in inputs.items()
                            if raw is not None},
    }
    b64 = base64.urlsafe_b64encode(output.encode()).decode()
    parts = [b64]
    if name_max:
        parts = [b64[i:i + name_max - 1] for i in range(0, len(b64), name_max - 1)]
        parts = ["@" + s for s in parts[:-1]] + [parts[-1]]
    path = root / ".snakemake" / "metadata" / Path(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


def two_rule_snakemake(root: Path) -> dict[str, bytes]:
    raw = {
        "data/raw/counts.csv": put(root, "data/raw/counts.csv", "g,v\n"),
        "analysis/ef/scripts/fit.py": put(root, "analysis/ef/scripts/fit.py", "f\n"),
        "analysis/ef/outputs/clean.csv": put(root, "analysis/ef/outputs/clean.csv", "G\n"),
        "analysis/ef/outputs/summary.json": put(root, "analysis/ef/outputs/summary.json", "{}"),
        "analysis/ef/outputs/ok.txt": put(root, "analysis/ef/outputs/ok.txt", "ok\n"),
    }
    smk_record(root, "analysis/ef/outputs/clean.csv", rule="ef_prepare", job_hash=1,
               inputs={"data/raw/counts.csv": raw["data/raw/counts.csv"]})
    for out in ("analysis/ef/outputs/summary.json", "analysis/ef/outputs/ok.txt"):
        smk_record(root, out, rule="ef_fit", job_hash=2,
                   inputs={"analysis/ef/outputs/clean.csv": raw["analysis/ef/outputs/clean.csv"],
                           # Above Snakemake's checksum size limit: no checksum.
                           "analysis/ef/scripts/fit.py": None})
    return raw


def test_snakemake_outputs_of_one_job_are_one_step(repo):
    raw = two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    steps = steps_by_name(repo, "ef")
    assert set(steps) == {"ef_prepare", "ef_fit"}
    fit = steps["ef_fit"]
    assert fit["tool"] == "snakemake" and "cmd" not in fit
    assert set(files(fit, "outputs")) == {"analysis/ef/outputs/summary.json",
                                          "analysis/ef/outputs/ok.txt"}
    # One output names the step; several add a short hash of them all, so
    # two jobs of a rule that share a first output stay distinct.
    assert fit["step_id"].startswith("snakemake:ef_fit:analysis/ef/outputs/ok.txt#")
    assert steps["ef_prepare"]["step_id"] == \
        "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    inputs = files(fit, "inputs")
    assert inputs["analysis/ef/outputs/clean.csv"]["hash_status"] == "matches-run"
    assert inputs["analysis/ef/outputs/clean.csv"]["tool_hash"] == {
        "sha256": sha(raw["analysis/ef/outputs/clean.csv"])}
    # No checksum from Snakemake: hashed now, and labelled as such.
    assert inputs["analysis/ef/scripts/fit.py"]["hash_status"] == "at-export"
    # Snakemake never hashes outputs.
    assert all(o["hash_status"] == "at-export" for o in fit["outputs"])


def test_incomplete_and_vanished_snakemake_outputs_are_skipped(repo):
    put(repo, "data/a.csv", "a")
    put(repo, "analysis/ef/outputs/half.csv", "h")
    smk_record(repo, "analysis/ef/outputs/half.csv", rule="r1", job_hash=1,
               inputs={"data/a.csv": b"a"}, incomplete=True)
    smk_record(repo, "analysis/ef/outputs/gone.csv", rule="r2", job_hash=2,
               inputs={"data/a.csv": b"a"})
    assert run(repo, "snakemake") == 0
    assert not (repo / RECORDS / "ef.json").exists()


def test_long_snakemake_output_names_are_decoded(repo):
    out = "analysis/ef/outputs/" + "/".join(["d" * 60] * 4) + "/x.csv"
    put(repo, out, "x")
    put(repo, "data/a.csv", "a")
    smk_record(repo, out, rule="long", job_hash=3, inputs={"data/a.csv": b"a"}, name_max=64)
    assert run(repo, "snakemake") == 0
    assert set(files(steps_by_name(repo, "ef")["long"], "outputs")) == {out}


def test_snakemake_export_keeps_steps_this_checkout_did_not_run(repo):
    # Metadata is local: a rule recorded from a collaborator's clone stays.
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    other_raw = put(repo, "analysis/ef/outputs/other.csv", "o\n")
    other = {"step_id": "snakemake:ef_other:analysis/ef/outputs/other.csv",
             "tool": "snakemake", "step": "ef_other", "workflow_file": None,
             "analysis": "ef", "inputs": [],
             "outputs": [{"path": "analysis/ef/outputs/other.csv", "sha256": sha(other_raw),
                          "size_bytes": len(other_raw), "hash_status": "at-export"}]}
    path = repo / eds.record_path("snakemake", "ef_other")
    path.write_text(eds._render("snakemake", "ef_other", [other]))
    assert run(repo, "snakemake") == 0
    assert set(steps_by_name(repo, "ef")) == {"ef_prepare", "ef_fit", "ef_other"}


def test_a_rule_run_again_replaces_its_own_job(repo):
    # The same rule writing the same outputs anew replaces its recorded job;
    # another rule writing the same file is a different record and stays.
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    time.sleep(0.01)
    new = put(repo, "analysis/ef/outputs/clean.csv", "G2\n")
    smk_record(repo, "analysis/ef/outputs/clean.csv", rule="ef_prepare", job_hash=7,
               inputs={"data/raw/counts.csv": b"g,v\n"})
    assert run(repo, "snakemake") == 0
    (job,) = record(repo, "snakemake", "ef_prepare")["steps"]
    assert files(job, "outputs")["analysis/ef/outputs/clean.csv"]["sha256"] == sha(new)


@needs_yaml
def test_dvc_export_leaves_snakemake_steps_alone(repo):
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    put(repo, "data/raw/z.csv", "z")
    put(repo, "analysis/zz/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
    put(repo, "analysis/zz/dvc.lock", ("schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
                                       + lock_entry("data/raw/z.csv", b"z")))
    assert run(repo, "dvc") == 0
    assert set(steps_by_name(repo, "ef")) == {"ef_prepare", "ef_fit"}
    assert set(steps_by_name(repo, "zz")) == {"s"}


def later(root: Path, rel: str, data: str) -> None:
    """Change a file well after the run, as a hand edit would."""
    put(root, rel, data)
    future = time.time() + 30
    os.utime(root / rel, (future, future))


def test_a_snakemake_file_edited_after_the_run_is_not_credited_to_the_rule(repo):
    # Snakemake keeps no hash of outputs or of large inputs: a file newer
    # than the job is not what the job wrote or read.
    two_rule_snakemake(repo)
    later(repo, "analysis/ef/outputs/ok.txt", "HANDEDIT\n")
    later(repo, "analysis/ef/scripts/fit.py", "edited\n")
    assert run(repo, "snakemake") == 0
    fit = steps_by_name(repo, "ef")["ef_fit"]
    assert files(fit, "outputs")["analysis/ef/outputs/ok.txt"]["hash_status"] == \
        "changed-since-run"
    assert files(fit, "outputs")["analysis/ef/outputs/summary.json"]["hash_status"] == \
        "at-export"
    assert files(fit, "inputs")["analysis/ef/scripts/fit.py"]["hash_status"] == \
        "changed-since-run"


def test_a_kept_step_is_checked_against_the_files(repo):
    # A recorded step is never dropped for files this checkout lacks (they
    # may be a collaborator's), but its hashes stop vouching for them.
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    for out in ("analysis/ef/outputs/summary.json", "analysis/ef/outputs/ok.txt"):
        (repo / out).unlink()
    assert run(repo, "snakemake") == 0
    fit = steps_by_name(repo, "ef")["ef_fit"]
    assert {o["hash_status"] for o in fit["outputs"]} == {"missing"}
    assert all(o["sha256"] is None for o in fit["outputs"])
    # A kept step whose output changed since it was recorded says so.
    shutil_meta = repo / ".snakemake" / "metadata"
    for path in shutil_meta.iterdir():
        path.unlink()
    later(repo, "analysis/ef/outputs/clean.csv", "changed\n")
    assert run(repo, "snakemake") == 0
    prepare = steps_by_name(repo, "ef")["ef_prepare"]
    assert files(prepare, "outputs")["analysis/ef/outputs/clean.csv"]["hash_status"] == \
        "changed-since-run"


def test_absolute_snakemake_paths_inside_the_repository_are_made_relative(repo):
    put(repo, "data/a.csv", "a")
    put(repo, "analysis/ef/outputs/x.csv", "x")
    smk_record(repo, str(repo / "analysis/ef/outputs/x.csv"), rule="abs", job_hash=4,
               inputs={str(repo / "data/a.csv"): b"a"})
    assert run(repo, "snakemake") == 0
    step = steps_by_name(repo, "ef")["abs"]
    assert set(files(step, "outputs")) == {"analysis/ef/outputs/x.csv"}
    assert files(step, "inputs")["data/a.csv"]["hash_status"] == "matches-run"


def test_without_snakemake_metadata_the_export_says_why(repo, capsys):
    put(repo, "Snakefile", "rule all:\n    input: []\n")
    assert run(repo, "snakemake") == 0
    assert "no .snakemake/metadata" in capsys.readouterr().out


@needs_yaml
def test_one_tools_export_never_drops_the_other_tools_step_for_a_shared_output(repo):
    put(repo, "data/raw/z.csv", "z")
    out = put(repo, "analysis/ef/outputs/clean.csv", "G\n")
    put(repo, "analysis/ef/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
    put(repo, "analysis/ef/dvc.lock", ("schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
                                       + lock_entry("data/raw/z.csv", b"z") + "    outs:\n"
                                       + lock_entry("analysis/ef/outputs/clean.csv", out)))
    assert run(repo, "dvc") == 0
    smk_record(repo, "analysis/ef/outputs/clean.csv", rule="p", job_hash=1,
               inputs={"data/raw/z.csv": b"z"})
    assert run(repo, "snakemake") == 0
    assert set(steps_by_name(repo, "ef")) == {"s", "p"}
    assert run(repo, "dvc") == 0
    assert set(steps_by_name(repo, "ef")) == {"s", "p"}


@needs_yaml
def test_dvc_params_files_are_inputs(repo):
    put(repo, "params.yaml", "lr: 0.1\n")
    put(repo, "dvc.yaml", "stages:\n  s:\n    cmd: x\n    params: [lr]\n")
    put(repo, "dvc.lock", ("schema: '2.0'\nstages:\n  s:\n    cmd: x\n"
                           "    params:\n      params.yaml:\n        lr: 0.1\n"))
    assert run(repo, "dvc") == 0
    step = steps_by_name(repo, "_repository")["s"]
    entry = files(step, "inputs")["params.yaml"]
    # DVC tracks chosen keys, not the bytes: the file gets no hash, only
    # whether the tracked values still match (plus a privacy-preserving
    # canonical fingerprint of the tracked keys/values).
    assert entry["hash_status"] == "params-match" and entry["sha256"] is None
    assert entry["params_sha256"] == eds.params_fingerprint({"lr": 0.1})
    assert "params" not in step  # values are not copied


@needs_yaml
def test_a_shared_params_file_never_vouches_for_bytes_a_stage_did_not_read(repo):
    # Two pipelines track different keys of one params.yaml; editing one
    # key and rerunning the other pipeline must not credit the new bytes to
    # the stage that still ran with the old value.
    put(repo, "params.yaml", "alpha: 1\nbeta: 1\n")
    for name, key in (("a", "alpha"), ("b", "beta")):
        put(repo, f"analysis/{name}/dvc.yaml",
            f"stages:\n  s{name}:\n    wdir: ../..\n    cmd: x\n    params: [{key}]\n")
        put(repo, f"analysis/{name}/dvc.lock",
            f"schema: '2.0'\nstages:\n  s{name}:\n    cmd: x\n"
            f"    params:\n      params.yaml:\n        {key}: 1\n")
    put(repo, "params.yaml", "alpha: 1\nbeta: 3\n")
    assert run(repo, "dvc") == 0
    steps = steps_by_name(repo)
    assert files(steps["sa"], "inputs")["params.yaml"]["hash_status"] == "params-match"
    assert files(steps["sb"], "inputs")["params.yaml"]["hash_status"] == "params-changed"
    assert all(files(s, "inputs")["params.yaml"]["sha256"] is None for s in steps.values())


def test_stale_local_metadata_never_replaces_a_collaborators_newer_step(repo):
    # Checkout A ran an older `fit` (one output); B's record has the newer
    # `fit` (two outputs) and A pulled B's files, newer than A's old job.
    put(repo, "data/a.csv", "a")
    put(repo, "analysis/ef/outputs/fit.csv", "old\n")
    smk_record(repo, "analysis/ef/outputs/fit.csv", rule="fit", job_hash=1,
               inputs={"data/a.csv": b"a"})
    stats = put(repo, "analysis/ef/outputs/stats.json", "{}")
    fit_b = put(repo, "analysis/ef/outputs/fit.csv", "from B\n")
    future = time.time() + 30
    os.utime(repo / "analysis/ef/outputs/fit.csv", (future, future))
    theirs = {"step_id": "snakemake:fit:analysis/ef/outputs/fit.csv#b", "tool": "snakemake",
              "step": "fit", "workflow_file": None, "analysis": "ef", "inputs": [],
              "outputs": [{"path": "analysis/ef/outputs/fit.csv", "sha256": sha(fit_b),
                           "size_bytes": len(fit_b), "hash_status": "at-export"},
                          {"path": "analysis/ef/outputs/stats.json", "sha256": sha(stats),
                           "size_bytes": len(stats), "hash_status": "at-export"}]}
    path = repo / eds.record_path("snakemake", "fit")
    path.parent.mkdir(parents=True)
    path.write_text(eds._render("snakemake", "fit", [theirs]))
    assert run(repo, "snakemake") == 0
    steps = record(repo, "snakemake", "fit")["steps"]
    kept = [s for s in steps if s["step_id"] == theirs["step_id"]]
    assert kept and {o["hash_status"] for o in kept[0]["outputs"]} == {"at-export"}
    # A's own old job is recorded beside it only with what it can show.
    for step in steps:
        if step is not kept[0]:
            assert files(step, "outputs")["analysis/ef/outputs/fit.csv"]["hash_status"] == \
                "changed-since-run"


def test_snakemake_incomplete_markers_are_honoured(repo):
    # Snakemake 9 marks an interrupted job under .snakemake/incomplete/,
    # leaving the earlier completed metadata in place.
    two_rule_snakemake(repo)
    marker = repo / ".snakemake" / "incomplete" / base64.urlsafe_b64encode(
        b"analysis/ef/outputs/clean.csv").decode()
    marker.parent.mkdir(parents=True)
    marker.write_text("{}")
    assert run(repo, "snakemake") == 0
    assert set(steps_by_name(repo, "ef")) == {"ef_fit"}


@needs_yaml
def test_a_workflow_without_its_lock_keeps_its_recorded_steps(repo):
    two_stage_dvc(repo)
    assert run(repo, "dvc") == 0
    (repo / "analysis/ef/dvc.lock").unlink()
    assert run(repo, "dvc") == 0
    assert set(steps_by_name(repo, "ef")) == {"prepare", "fit"}


@needs_yaml
def test_files_outside_or_behind_links_are_never_read(repo, tmp_path_factory, monkeypatch):
    outside = tmp_path_factory.mktemp("shared")
    (outside / "big.csv").write_text("shared")
    (repo / "data").mkdir()
    (repo / "data" / "shared").symlink_to(outside, target_is_directory=True)
    put(repo, "analysis/ef/dvc.yaml", "stages:\n  s:\n    wdir: /abs/work\n    cmd: x\n"
        "  t:\n    wdir: ../..\n    cmd: y\n")
    put(repo, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
        + lock_entry("input.csv", b"x")
        + "  t:\n    cmd: y\n    deps:\n" + lock_entry("data/shared/big.csv", b"shared")))
    read: list[str] = []
    real = eds._hash_file
    monkeypatch.setattr(eds, "_hash_file", lambda p: read.append(str(p)) or real(p))
    assert run(repo, "dvc") == 0
    steps = steps_by_name(repo, "ef")
    assert files(steps["s"], "inputs")["input.csv"]["hash_status"] == "outside-repository"
    assert "wdir-outside-repository" in steps["s"]["warnings"]
    assert files(steps["t"], "inputs")["data/shared/big.csv"]["hash_status"] == "linked"
    assert read == []


@needs_yaml
def test_the_hash_cache_is_never_written_through_a_link(repo, tmp_path_factory):
    two_stage_dvc(repo)
    shared = tmp_path_factory.mktemp("shared-dvc")
    (shared / "tmp").mkdir()
    (repo / ".dvc").symlink_to(shared, target_is_directory=True)
    assert run(repo, "dvc") == 0
    assert list((shared / "tmp").iterdir()) == []


@needs_yaml
def test_a_same_size_rewrite_with_its_mtime_restored_is_still_seen(repo):
    raw = two_stage_dvc(repo)
    (repo / ".dvc" / "tmp").mkdir(parents=True)
    assert run(repo, "dvc") == 0
    path = repo / "data/raw/counts.csv"
    before = path.stat()
    time.sleep(0.01)
    path.write_bytes(raw["data/raw/counts.csv"].replace(b"a", b"b"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert run(repo, "dvc") == 0
    data = files(steps_by_name(repo, "ef")["prepare"], "inputs")["data/raw/counts.csv"]
    assert data["hash_status"] == "changed-since-run"


@needs_yaml
def test_a_legacy_hash_never_certifies_bytes(repo):
    # A DVC 2 md5 normalised line endings: a match proves no exact bytes.
    raw = put(repo, "data/raw/a.csv", "x\n")
    put(repo, "analysis/ef/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
    put(repo, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
        "    - path: data/raw/a.csv\n      md5: " + md5(raw) + "\n      size: 2\n"))
    assert run(repo, "dvc") == 0
    entry = files(steps_by_name(repo, "ef")["s"], "inputs")["data/raw/a.csv"]
    assert entry["hash_status"] == "at-export"


@needs_yaml
def test_a_failed_write_leaves_every_other_record_whole(repo, monkeypatch):
    # Records are independent: one that cannot be written leaves the others
    # as they were or fully updated, never part of a step.
    two_stage_dvc(repo)
    put(repo, "data/raw/z.csv", "z")
    put(repo, "analysis/zz/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
    put(repo, "analysis/zz/dvc.lock", ("schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
                                       + lock_entry("data/raw/z.csv", b"z")))
    real = eds._atomic_write

    def failing(path, text):
        if "zz" in path.name:
            raise OSError(28, "No space left on device")
        return real(path, text)

    monkeypatch.setattr(eds, "_atomic_write", failing)
    assert run(repo, "dvc") == eds.EXIT_ERROR
    assert set(steps_by_name(repo)) == {"prepare", "fit"}
    assert not (repo / eds.record_path("dvc", "analysis/zz/dvc.yaml")).exists()


def test_not_a_mycelium_repository(tmp_path):
    assert run(tmp_path, "snakemake") == eds.EXIT_ERROR


@pytest.mark.parametrize("linked", [".living", ".living/log", ".living/log/declared-steps"])
def test_linked_record_folders_are_refused(repo, tmp_path_factory, linked):
    two_rule_snakemake(repo)
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    if linked == ".living":
        (repo / ".living").rmdir()
    else:
        (repo / linked).parent.mkdir(parents=True, exist_ok=True)
    (repo / linked).symlink_to(elsewhere, target_is_directory=True)
    assert run(repo, "snakemake") == eds.EXIT_ERROR
    assert list(elsewhere.rglob("*")) == []


def test_a_linked_record_file_is_refused(repo, tmp_path_factory):
    two_rule_snakemake(repo)
    target = tmp_path_factory.mktemp("t") / "elsewhere.json"
    path = repo / eds.record_path("snakemake", "ef_fit")
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    assert run(repo, "snakemake") == eds.EXIT_ERROR
    assert not target.exists()


def test_an_unreadable_record_is_reported_and_left_alone(repo):
    two_rule_snakemake(repo)
    path = repo / eds.record_path("snakemake", "ef_fit")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert run(repo, "snakemake") == eds.EXIT_ERROR
    assert path.read_text() == "{not json"
    # A record whose name does not match its source is refused too.
    path.write_text(eds._render("snakemake", "other_rule", []))
    assert run(repo, "snakemake") == eds.EXIT_ERROR


def test_unchanged_files_are_not_hashed_twice(repo, monkeypatch):
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    calls: list[str] = []
    real = eds._hash_file
    monkeypatch.setattr(eds, "_hash_file", lambda p: calls.append(str(p)) or real(p))
    assert run(repo, "snakemake") == 0
    assert calls == []
    put(repo, "analysis/ef/outputs/ok.txt", "changed\n")
    assert run(repo, "snakemake") == 0
    assert [Path(c).name for c in calls] == ["ok.txt"]


def test_the_record_is_valid_json_with_sorted_steps_and_files(repo):
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    for doc in all_records(repo):
        ids = [s["step_id"] for s in doc["steps"]]
        assert ids == sorted(ids)
        for step in doc["steps"]:
            for direction in ("inputs", "outputs"):
                paths = [f["path"] for f in step[direction]]
                assert paths == sorted(paths)


def test_exports_of_one_checkout_take_turns(repo):
    # Snakemake's handler and a DVC export can overlap; each reads, merges
    # and writes under one lock, so neither loses the other's update.
    import fcntl
    import threading

    two_rule_snakemake(repo)
    (repo / ".mycelium").mkdir()
    with open(repo / ".mycelium" / eds._LOCK_NAME, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        worker = threading.Thread(target=run, args=(repo, "snakemake"))
        worker.start()
        worker.join(0.3)
        assert worker.is_alive()  # waiting for the lock
        assert not (repo / RECORDS).exists()
        fcntl.flock(held, fcntl.LOCK_UN)
    worker.join(5)
    assert not worker.is_alive()
    assert (repo / eds.record_path("snakemake", "ef_fit")).exists()


def test_each_snakemake_output_is_checked_against_its_own_time(repo):
    # Snakemake records each output's own mtime as its end time: a job may
    # write one output long after another, and an edit a moment later is
    # still an edit.
    put(repo, "data/a.csv", "a")
    put(repo, "analysis/ef/outputs/first.csv", "1")
    put(repo, "analysis/ef/outputs/second.csv", "2")
    late = time.time() + 10
    os.utime(repo / "analysis/ef/outputs/second.csv", (late, late))
    for out in ("analysis/ef/outputs/first.csv", "analysis/ef/outputs/second.csv"):
        smk_record(repo, out, rule="two", job_hash=5, inputs={"data/a.csv": b"a"})
    edited = repo / "analysis/ef/outputs/first.csv"
    time.sleep(0.02)
    edited.write_text("1 edited")
    assert run(repo, "snakemake") == 0
    outputs = files(steps_by_name(repo, "ef")["two"], "outputs")
    assert outputs["analysis/ef/outputs/second.csv"]["hash_status"] == "at-export"
    assert outputs["analysis/ef/outputs/first.csv"]["hash_status"] == "changed-since-run"


def test_a_partly_overlapping_step_never_erases_a_collaborators_outputs(repo):
    # This checkout's run wrote fit.csv as it is now; the recorded `fit`
    # (a collaborator's) also wrote stats.json, which must stay recorded.
    put(repo, "data/a.csv", "a")
    fit = put(repo, "analysis/ef/outputs/fit.csv", "mine\n")
    smk_record(repo, "analysis/ef/outputs/fit.csv", rule="fit", job_hash=1,
               inputs={"data/a.csv": b"a"})
    theirs = {"step_id": "snakemake:fit:analysis/ef/outputs/fit.csv#b", "tool": "snakemake",
              "step": "fit", "workflow_file": None, "analysis": "ef", "inputs": [],
              "outputs": [{"path": "analysis/ef/outputs/fit.csv", "sha256": sha(b"theirs\n"),
                           "size_bytes": 7, "hash_status": "at-export"},
                          {"path": "analysis/ef/outputs/stats.json", "sha256": sha(b"{}"),
                           "size_bytes": 2, "hash_status": "at-export"}]}
    path = repo / eds.record_path("snakemake", "fit")
    path.parent.mkdir(parents=True)
    path.write_text(eds._render("snakemake", "fit", [theirs]))
    assert run(repo, "snakemake") == 0
    steps = record(repo, "snakemake", "fit")["steps"]
    assert "analysis/ef/outputs/stats.json" in {o["path"] for s in steps for o in s["outputs"]}
    assert any(files(s, "outputs").get("analysis/ef/outputs/fit.csv", {}).get("sha256")
               == sha(fit) and files(s, "outputs")["analysis/ef/outputs/fit.csv"]["hash_status"]
               == "at-export" for s in steps)


def test_a_restored_file_is_vouched_for_again(repo):
    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    original = (repo / "analysis/ef/outputs/ok.txt").read_bytes()
    for path in (repo / ".snakemake" / "metadata").iterdir():
        path.unlink()
    (repo / "analysis/ef/outputs/ok.txt").unlink()
    assert run(repo, "snakemake") == 0
    gone = files(steps_by_name(repo, "ef")["ef_fit"], "outputs")["analysis/ef/outputs/ok.txt"]
    assert gone["hash_status"] == "missing"
    put(repo, "analysis/ef/outputs/ok.txt", original)
    assert run(repo, "snakemake") == 0
    ok = files(steps_by_name(repo, "ef")["ef_fit"], "outputs")["analysis/ef/outputs/ok.txt"]
    assert ok["hash_status"] == "at-export" and ok["sha256"] == sha(original)


def test_recorded_paths_are_checked_before_they_are_read(repo, monkeypatch, tmp_path_factory):
    # A committed record is data: its paths get the same checks as the
    # tool's, and a linked metadata file is never opened.
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.csv").write_text("s")
    (repo / "data").mkdir()
    (repo / "data" / "link").symlink_to(outside, target_is_directory=True)
    put(repo, "data/plain.csv", "p")
    bad = {"step_id": "snakemake:r:x", "tool": "snakemake", "step": "r", "workflow_file": None,
           "analysis": "_repository",
           "inputs": [{"path": str(outside / "secret.csv"), "sha256": sha(b"s"),
                       "size_bytes": 1, "hash_status": "at-export"},
                      {"path": "../outside/secret.csv", "sha256": sha(b"s"),
                       "size_bytes": 1, "hash_status": "at-export"},
                      {"path": "data/link/../plain.csv", "sha256": sha(b"p"),
                       "size_bytes": 1, "hash_status": "at-export"}],
           "outputs": []}
    path = repo / eds.record_path("snakemake", "r")
    path.parent.mkdir(parents=True)
    path.write_text(eds._render("snakemake", "r", [bad]))
    meta = repo / ".snakemake" / "metadata"
    meta.mkdir(parents=True)
    (outside / "rec").write_text(json.dumps({"rule": "x", "input": [], "incomplete": False}))
    (meta / base64.urlsafe_b64encode(b"data/plain.csv").decode()).symlink_to(outside / "rec")
    read: list[str] = []
    real = eds._hash_file
    monkeypatch.setattr(eds, "_hash_file", lambda p: read.append(str(p)) or real(p))
    assert run(repo, "snakemake") == 0
    assert read == []
    (step,) = record(repo, "snakemake", "r")["steps"]
    statuses = [i["hash_status"] for i in step["inputs"]]
    assert statuses.count("outside-repository") == 2 and "linked" in statuses


def test_a_path_climbing_out_of_a_link_is_not_another_file(repo):
    put(repo, "data/plain.csv", "p")
    (repo / "data" / "link").symlink_to(repo / "elsewhere", target_is_directory=True)
    assert eds._repo_path(repo, "", "data/link/../plain.csv") == (None, "linked")
    assert eds._repo_path(repo, "", "data/x/../plain.csv") == ("data/plain.csv", None)


def test_an_older_file_put_in_an_outputs_place_is_not_the_jobs(repo):
    # `cp -p` from a backup leaves an mtime older than the job's: Snakemake
    # recorded the output's own mtime, and it no longer matches.
    two_rule_snakemake(repo)
    out = repo / "analysis/ef/outputs/summary.json"
    out.write_text('{"from": "backup"}')
    os.utime(out, (1_000_000, 1_000_000))
    assert run(repo, "snakemake") == 0
    fit = steps_by_name(repo, "ef")["ef_fit"]
    assert files(fit, "outputs")["analysis/ef/outputs/summary.json"]["hash_status"] == \
        "changed-since-run"


def test_an_input_edited_during_the_job_is_not_certified_by_a_late_checksum(repo):
    # Snakemake may checksum an input when the job ends; an input newer than
    # the job's start is not the one the job read, whatever that hash says.
    put(repo, "data/config.yaml", "k: 1\n")
    put(repo, "analysis/ef/outputs/fit.csv", "f")
    smk_record(repo, "analysis/ef/outputs/fit.csv", rule="fit", job_hash=1,
               inputs={"data/config.yaml": b"k: 2\n"})
    edited = put(repo, "data/config.yaml", "k: 2\n")
    later_t = time.time() + 5
    os.utime(repo / "data/config.yaml", (later_t, later_t))
    assert run(repo, "snakemake") == 0
    entry = files(steps_by_name(repo, "ef")["fit"], "inputs")["data/config.yaml"]
    assert entry["sha256"] == sha(edited) and entry["hash_status"] == "changed-since-run"


def test_a_deleted_temp_output_keeps_the_job_whole(repo):
    # Snakemake deletes a temp() output but keeps its metadata. The job is
    # still known by both outputs, so it never stands in for a recorded
    # one-output job of the same rule, and still updates its own record.
    put(repo, "data/a.csv", "a")
    bobs = put(repo, "analysis/ef/outputs/fit.csv", "bob\n")
    theirs = {"step_id": "snakemake:fit:analysis/ef/outputs/fit.csv", "tool": "snakemake",
              "step": "fit", "workflow_file": None, "analysis": "ef", "inputs": [],
              "outputs": [{"path": "analysis/ef/outputs/fit.csv", "sha256": sha(bobs),
                           "size_bytes": len(bobs), "hash_status": "at-export"}]}
    path = repo / eds.record_path("snakemake", "fit")
    path.parent.mkdir(parents=True)
    path.write_text(eds._render("snakemake", "fit", [theirs]))
    time.sleep(0.01)
    put(repo, "analysis/ef/outputs/fit.csv", "alice\n")
    put(repo, "analysis/ef/outputs/diag.tmp", "t")
    for out in ("analysis/ef/outputs/fit.csv", "analysis/ef/outputs/diag.tmp"):
        smk_record(repo, out, rule="fit", job_hash=2, inputs={"data/a.csv": b"a"})
    (repo / "analysis/ef/outputs/diag.tmp").unlink()
    assert run(repo, "snakemake") == 0
    steps = {s["step_id"]: s for s in record(repo, "snakemake", "fit")["steps"]}
    assert theirs["step_id"] in steps  # Bob's job stays, checked against the file
    assert files(steps[theirs["step_id"]], "outputs")[
        "analysis/ef/outputs/fit.csv"]["hash_status"] == "changed-since-run"
    (alices,) = [s for s in steps.values() if s["step_id"] != theirs["step_id"]]
    outs = files(alices, "outputs")
    assert outs["analysis/ef/outputs/diag.tmp"]["hash_status"] == "missing"
    assert outs["analysis/ef/outputs/fit.csv"]["hash_status"] == "at-export"
    # Run again: Alice's job replaces its own record despite the gone temp.
    time.sleep(0.01)
    newer = put(repo, "analysis/ef/outputs/fit.csv", "alice 2\n")
    put(repo, "analysis/ef/outputs/diag.tmp", "t")
    for out in ("analysis/ef/outputs/fit.csv", "analysis/ef/outputs/diag.tmp"):
        smk_record(repo, out, rule="fit", job_hash=3, inputs={"data/a.csv": b"a"})
    (repo / "analysis/ef/outputs/diag.tmp").unlink()
    assert run(repo, "snakemake") == 0
    jobs = [s for s in record(repo, "snakemake", "fit")["steps"]
            if s["step_id"] == alices["step_id"]]
    assert len(jobs) == 1
    fit = files(jobs[0], "outputs")["analysis/ef/outputs/fit.csv"]
    assert (fit["sha256"], fit["hash_status"]) == (sha(newer), "at-export")


@needs_yaml
def test_a_stage_missing_from_the_lock_keeps_its_recorded_step(repo, capsys):
    # An older lock restored, then one stage run: the lock lacks `fit`, but
    # the recorded `fit` is still a step that ran.
    two_stage_dvc(repo)
    assert run(repo, "dvc") == 0
    lock = repo / "analysis/ef/dvc.lock"
    lock.write_text(lock.read_text().split("  fit:\n")[0])
    assert run(repo, "dvc") == 0
    assert set(steps_by_name(repo)) == {"prepare", "fit"}
    assert "recorded stage fit is not in its dvc.lock" in capsys.readouterr().out


def test_a_tracked_record_left_out_of_a_sparse_checkout_is_not_replaced(repo, capsys):
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    two_rule_snakemake(repo)
    assert run(repo, "snakemake") == 0
    git("init", "-q")
    git("add", ".living")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "r")
    path = repo / eds.record_path("snakemake", "ef_fit")
    committed = path.read_text()
    git("update-index", "--skip-worktree", eds.record_path("snakemake", "ef_fit").as_posix())
    path.unlink()  # what a sparse checkout leaves
    capsys.readouterr()
    assert run(repo, "snakemake") == 0
    assert not path.exists()
    assert "tracked by git but not in this checkout" in capsys.readouterr().out
    assert committed


def test_a_file_changed_while_it_is_read_gets_no_hash(repo, monkeypatch):
    two_rule_snakemake(repo)
    real = eds._hash_file

    def racing(path):
        digest = real(path)
        if path.name == "ok.txt":
            path.write_text("rewritten meanwhile\n")
        return digest

    monkeypatch.setattr(eds, "_hash_file", racing)
    assert run(repo, "snakemake") == 0
    out = files(steps_by_name(repo)["ef_fit"], "outputs")["analysis/ef/outputs/ok.txt"]
    assert out["hash_status"] == "unreadable" and out["sha256"] is None


def test_a_conflicted_record_resolves_to_both_sides_steps(repo, capsys):
    # Two clones each add a job to one rule's record: git cannot merge the
    # JSON, and `resolve` keeps every step either side recorded.
    import subprocess

    def git(*args, cwd=repo):
        return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t",
                               "-c", "user.email=t@example.invalid", *args],
                              capture_output=True, text=True)

    rel = eds.record_path("snakemake", "fit")
    path = repo / rel
    path.parent.mkdir(parents=True)

    def job(out: str) -> dict:
        return {"step_id": f"snakemake:fit:{out}", "tool": "snakemake", "step": "fit",
                "workflow_file": None, "analysis": "ef", "inputs": [],
                "outputs": [{"path": out, "sha256": None, "size_bytes": None,
                             "hash_status": "missing"}]}

    base = [job("analysis/ef/outputs/a.csv")]
    path.write_text(eds._render("snakemake", "fit", base))
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "other")
    path.write_text(eds._render("snakemake", "fit", base + [job("analysis/ef/outputs/d.csv")]))
    git("commit", "-qam", "theirs")
    git("checkout", "-q", "main")
    path.write_text(eds._render("snakemake", "fit", base + [job("analysis/ef/outputs/b.csv")]))
    git("commit", "-qam", "ours")
    assert git("merge", "-q", "other").returncode != 0  # the conflict
    assert run(repo, "snakemake") == eds.EXIT_ERROR  # an export refuses it
    assert eds.main(["--root", str(repo), "resolve", rel.as_posix()]) == 0
    ids = {s["step_id"].rsplit("/", 1)[1] for s in record(repo, "snakemake", "fit")["steps"]}
    assert ids == {"a.csv", "b.csv", "d.csv"}
    assert "git add" in capsys.readouterr().out


def test_r10_p3_1_deeply_nested_snakemake_metadata_skips_with_warning(repo, monkeypatch):
    """[R10-P3-1 + R11-P3-1] Deeply nested (RecursionError) or huge-int (ValueError) Snakemake
    metadata JSON must produce the existing skip warning independent of `PYTHONINTMAXSTRDIGITS`."""
    import base64
    meta = repo / ".snakemake" / "metadata"
    meta.mkdir(parents=True)
    name_rec = base64.urlsafe_b64encode(b"analysis/ef/outputs/bad_rec.csv").decode().rstrip("=")
    (meta / name_rec).write_text("[" * 2500 + "]" * 2500, encoding="utf-8")
    name_int = base64.urlsafe_b64encode(b"analysis/ef/outputs/bad_int.csv").decode().rstrip("=")
    (meta / name_int).write_text('{"x": ' + ("9" * 5000) + "}", encoding="utf-8")

    orig_loads = eds.json.loads

    def _raising_loads(text, *args, **kwargs):
        if text.startswith("[[[["):
            raise RecursionError("maximum recursion depth exceeded")
        return orig_loads(text, *args, **kwargs)

    prev_limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
    if prev_limit is not None:
        sys.set_int_max_str_digits(4300)
    try:
        monkeypatch.setattr(eds.json, "loads", _raising_loads)
        out = eds.export(repo, "snakemake")
        assert any("bad_rec.csv" in line and "unreadable Snakemake record" in line for line in out), out
        assert any("bad_int.csv" in line and "unreadable Snakemake record" in line for line in out), out
    finally:
        if prev_limit is not None:
            sys.set_int_max_str_digits(prev_limit)


@needs_yaml
def test_r11_p3_2_reverify_sets_and_clears_drift_reason_hash_mismatch(repo):
    """[R11-P3-2] Retained steps checked by `_reverify` must set `drift_reason='hash-mismatch'`
    when bytes change and clear it when bytes are restored."""
    raw = two_stage_dvc(repo)
    assert run(repo, "dvc") == 0
    # Drop `fit` from dvc.lock so `_reverify` retains it on re-export, then edit its output.
    lock_path = repo / "analysis/ef/dvc.lock"
    lock_text = lock_path.read_text(encoding="utf-8")
    lock_path.write_text(lock_text.split("  fit:\n", 1)[0], encoding="utf-8")
    put(repo, "analysis/ef/outputs/summary.json", '{"changed": true}\n')
    assert run(repo, "dvc") == 0
    out_drifted = files(steps_by_name(repo, "ef")["fit"], "outputs")["analysis/ef/outputs/summary.json"]
    assert out_drifted["hash_status"] == "changed-since-run"
    assert out_drifted["drift_reason"] == "hash-mismatch"

    # Restoring original bytes clears `drift_reason` and restores `matches-run`.
    (repo / "analysis/ef/outputs/summary.json").write_bytes(raw["analysis/ef/outputs/summary.json"])
    assert run(repo, "dvc") == 0
    out_restored = files(steps_by_name(repo, "ef")["fit"], "outputs")["analysis/ef/outputs/summary.json"]
    assert out_restored["hash_status"] == "matches-run"
    assert "drift_reason" not in out_restored


def _dvc_dir_manifest(members: dict[str, bytes]) -> tuple[bytes, str]:
    """Serialize a DVC .dir manifest JSON and return (raw_bytes, '<md5>.dir')."""
    entries = [{"md5": md5(data), "relpath": rel} for rel, data in sorted(members.items())]
    raw = json.dumps(entries, sort_keys=True).encode("utf-8")
    return raw, f"{md5(raw)}.dir"


def _dvc_dir_pipeline(
    repo: Path,
    members: dict[str, bytes],
    *,
    legacy: bool = False,
    write_cache: bool = False,
    nfiles: int | None = None,
) -> tuple[bytes, str]:
    manifest_bytes, dir_md5 = _dvc_dir_manifest(members)
    for rel, data in members.items():
        put(repo, f"analysis/ef/outputs/{rel}", data)
    put(repo, "data/raw/a.csv", "a\n")
    put(repo, "analysis/ef/dvc.yaml", (
        "stages:\n"
        "  build:\n"
        "    wdir: ../..\n"
        "    cmd: python3 analysis/ef/scripts/build.py\n"
        "    deps: [data/raw/a.csv]\n"
        "    outs:\n"
        "      - analysis/ef/outputs:\n"
        f"          cache: {'true' if write_cache else 'false'}\n"
    ))
    hash_line = "" if legacy else "      hash: md5\n"
    count = len(members) if nfiles is None else nfiles
    put(repo, "analysis/ef/dvc.lock", (
        "schema: '2.0'\nstages:\n  build:\n    cmd: python3 analysis/ef/scripts/build.py\n"
        "    deps:\n" + lock_entry("data/raw/a.csv", b"a\n", legacy=legacy)
        + "    outs:\n"
        + f"    - path: analysis/ef/outputs\n{hash_line}      md5: {dir_md5}\n"
        + f"      size: {sum(len(v) for v in members.values())}\n"
        + f"      nfiles: {count}\n"
    ))
    if write_cache:
        digest = dir_md5[:-4]
        put(repo, f".dvc/cache/files/md5/{digest[:2]}/{digest[2:]}.dir", manifest_bytes)
    return manifest_bytes, dir_md5


@needs_yaml
def test_dvc_uncached_dir_output_verifies_and_exports_members(repo):
    members = {
        "pair_atlas.csv": b"a,b\n1,2\n",
        "sub/metrics.json": b'{"n": 42}\n',
        "sub-extra/note.txt": b"hi\n",
    }
    _, dir_md5 = _dvc_dir_pipeline(repo, members, write_cache=False)
    assert run(repo, "dvc") == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out["hash_status"] == "directory"
    assert out["sha256"] is None
    assert out["tool_hash"] == {"md5": dir_md5}
    exported = {m["path"]: m for m in out["members"]}
    assert set(exported) == {
        "analysis/ef/outputs/pair_atlas.csv",
        "analysis/ef/outputs/sub/metrics.json",
        "analysis/ef/outputs/sub-extra/note.txt",
    }
    for rel, raw in members.items():
        m = exported[f"analysis/ef/outputs/{rel}"]
        assert m["hash_status"] == "matches-run"
        assert m["sha256"] == sha(raw)
        assert m["size_bytes"] == len(raw)
        assert m["tool_hash"] == {"md5": md5(raw)}


@needs_yaml
def test_dvc_cached_dir_output_tracks_member_drift_and_deletion(repo):
    members = {
        "clean.csv": b"ok\n",
        "edited.csv": b"orig\n",
        "gone.csv": b"bye\n",
    }
    _dvc_dir_pipeline(repo, members, write_cache=True)
    put(repo, "analysis/ef/outputs/edited.csv", b"changed\n")
    (repo / "analysis/ef/outputs/gone.csv").unlink()
    assert run(repo, "dvc") == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    exported = {m["path"]: m for m in out["members"]}
    assert exported["analysis/ef/outputs/clean.csv"]["hash_status"] == "matches-run"
    assert exported["analysis/ef/outputs/clean.csv"]["sha256"] == sha(b"ok\n")
    assert exported["analysis/ef/outputs/edited.csv"]["hash_status"] == "changed-since-run"
    assert exported["analysis/ef/outputs/edited.csv"]["drift_reason"] == "hash-mismatch"
    assert exported["analysis/ef/outputs/gone.csv"]["hash_status"] == "missing"
    assert exported["analysis/ef/outputs/gone.csv"]["sha256"] is None


@needs_yaml
def test_dvc_uncached_dir_modified_after_run_omits_members(repo):
    members = {"a.csv": b"1\n", "b.csv": b"2\n"}
    _dvc_dir_pipeline(repo, members, write_cache=False)
    put(repo, "analysis/ef/outputs/a.csv", b"tampered\n")
    assert run(repo, "dvc") == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out["hash_status"] == "directory"
    assert "members" not in out


@needs_yaml
def test_dvc_tampered_cache_dir_manifest_is_rejected(repo):
    members = {"a.csv": b"1\n"}
    _, dir_md5 = _dvc_dir_pipeline(repo, members, write_cache=True)
    digest = dir_md5[:-4]
    # Tamper both cache manifest and live file so neither matches lock md5.
    put(repo, f".dvc/cache/files/md5/{digest[:2]}/{digest[2:]}.dir",
        json.dumps([{"md5": md5(b"fake\n"), "relpath": "a.csv"}]))
    put(repo, "analysis/ef/outputs/a.csv", b"fake\n")
    assert run(repo, "dvc") == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out["hash_status"] == "directory"
    assert "members" not in out


@needs_yaml
def test_dvc_dir_output_with_symlink_member_or_legacy_dvc2_omits_members(repo, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.csv").write_text("secret\n")
    members = {"a.csv": b"1\n"}
    _dvc_dir_pipeline(repo, members, write_cache=False)
    (repo / "analysis/ef/outputs/link.csv").symlink_to(outside / "secret.csv")
    assert run(repo, "dvc") == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out["hash_status"] == "directory"
    assert "members" not in out

    # Legacy DVC 2 (.dir without `hash: md5`) never emits verified members.
    (repo / "analysis/ef/outputs/link.csv").unlink()
    _dvc_dir_pipeline(repo, members, legacy=True, write_cache=False)
    assert run(repo, "dvc") == 0
    out_legacy = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out_legacy["hash_status"] == "directory"
    assert "members" not in out_legacy


@needs_yaml
def test_reverify_updates_and_restores_dvc_dir_members(repo):
    members = {"a.csv": b"orig\n"}
    _dvc_dir_pipeline(repo, members, write_cache=False)
    assert run(repo, "dvc") == 0
    # Remove `build` from lock so re-export retains and reverifies it.
    put(repo, "analysis/ef/dvc.lock", "schema: '2.0'\nstages: {}\n")
    put(repo, "analysis/ef/outputs/a.csv", b"edited\n")
    assert run(repo, "dvc") == 0
    m = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]["members"][0]
    assert m["hash_status"] == "changed-since-run"
    assert m["drift_reason"] == "hash-mismatch"
    put(repo, "analysis/ef/outputs/a.csv", b"orig\n")
    assert run(repo, "dvc") == 0
    m2 = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]["members"][0]
    assert m2["hash_status"] == "matches-run"
    assert "drift_reason" not in m2


@needs_yaml
def test_dvc_live_dir_walk_bounds_empty_subdirectory_count(repo, monkeypatch):
    members = {"a.csv": b"1\n"}
    _dvc_dir_pipeline(repo, members, write_cache=False)
    for i in range(6):
        (repo / f"analysis/ef/outputs/empty_{i}").mkdir()
    monkeypatch.setattr(eds, "_MAX_DIR_MEMBERS", 3)
    assert run(repo, "dvc") == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out["hash_status"] == "directory"
    assert "members" not in out


def test_export_record_budget_keeps_multi_dir_5000_members_under_4mib(repo):
    import claim_declared_dag as cdd

    def fake_members(prefix: str, count: int) -> list[dict]:
        digest = "a" * 64
        md5_hex = "b" * 32
        return [
            {
                "path": f"{prefix}/item_{i:04d}.csv",
                "sha256": digest,
                "size_bytes": 12,
                "hash_status": "matches-run",
                "tool_hash": {"md5": md5_hex},
            }
            for i in range(count)
        ]

    step_rec = {
        "step_id": "dvc:analysis/ef/dvc.yaml:big",
        "tool": "dvc",
        "step": "big",
        "workflow_file": "analysis/ef/dvc.yaml",
        "analysis": "ef",
        "inputs": [
            {
                "path": "data/in_a",
                "sha256": None,
                "size_bytes": None,
                "hash_status": "directory",
                "tool_hash": {"md5": "1" * 32 + ".dir"},
                "members": fake_members("data/in_a", 5000),
            },
            {
                "path": "data/in_b",
                "sha256": None,
                "size_bytes": None,
                "hash_status": "directory",
                "tool_hash": {"md5": "2" * 32 + ".dir"},
                "members": fake_members("data/in_b", 5000),
            },
        ],
        "outputs": [
            {
                "path": "analysis/ef/outputs",
                "sha256": None,
                "size_bytes": None,
                "hash_status": "directory",
                "tool_hash": {"md5": "3" * 32 + ".dir"},
                "members": fake_members("analysis/ef/outputs", 5000),
            },
        ],
    }
    rendered = eds._render("dvc", "analysis/ef/dvc.yaml", [step_rec])
    assert len(rendered.encode("utf-8")) < 4 * 1024 * 1024
    doc = json.loads(rendered)
    for direction in ("inputs", "outputs"):
        for item in doc["steps"][0][direction]:
            if "members" in item:
                assert len(item["members"]) == 5000  # never truncated to empty []
    rec_path = repo / eds.record_path("dvc", "analysis/ef/dvc.yaml")
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    rec_path.write_text(rendered, encoding="utf-8")
    graph = cdd.load_declared_step_graph(repo)
    assert not graph.gaps
    assert "declared:dvc:analysis/ef/dvc.yaml:big" in graph.steps


@needs_yaml
def test_dvc_live_dir_walk_enforces_dir_cap_before_lstat_immediate_subdirs(repo, monkeypatch):
    members = {"a.csv": b"1\n"}
    _dvc_dir_pipeline(repo, members, write_cache=False)
    for i in range(100):
        (repo / f"analysis/ef/outputs/sub_{i:03d}").mkdir()
    monkeypatch.setattr(eds, "_MAX_DIR_MEMBERS", 3)
    real_lstat = os.lstat
    subdir_lstats = 0

    def counting_lstat(p, *args, **kwargs):
        nonlocal subdir_lstats
        if "sub_" in str(p):
            subdir_lstats += 1
        return real_lstat(p, *args, **kwargs)

    monkeypatch.setattr(eds.os, "lstat", counting_lstat)
    assert run(repo, "dvc") == 0
    assert subdir_lstats == 0
    out = files(steps_by_name(repo, "ef")["build"], "outputs")["analysis/ef/outputs"]
    assert out["hash_status"] == "directory"
    assert "members" not in out
