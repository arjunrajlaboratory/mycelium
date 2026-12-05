"""The declared-steps note: files this session's commands wrote that no
declared step lists, in a repository that chose Snakemake or DVC.

The helper reads the lineage manifest's observations (what each observed
command created, modified or rewrote, with the bytes' sha256) and the
committed declared-step records. It says nothing whenever it cannot tell.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import declared_note  # noqa: E402

pytestmark = pytest.mark.platform


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _repo(tmp_path: Path, tool: str | None = "dvc") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    if tool is not None:
        (repo / ".living" / "workflow.json").write_text(
            json.dumps({"workflow": {"tool": tool}}) + "\n")
    return repo


def _write(repo: Path, rel: str, data: bytes) -> dict:
    """Write a file and return the observation change entry for it."""
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    info = path.stat()
    return {"path": rel, "before": None, "after": {
        "hash_origin": "observed", "hash_status": "hashed", "sha256": _sha(data),
        "size_bytes": len(data), "identity": {
            "size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns, "ino": info.st_ino, "dev": info.st_dev}}}


def _manifest(repo: Path, *observations: dict) -> Path:
    path = repo / ".mycelium-test-manifest.json"
    path.write_text(json.dumps({"schema": "x", "actions": [], "observations": list(observations)}))
    return path


def _obs(n: int, created=(), modified=(), rewritten=(), deleted=(), **extra) -> dict:
    return {"kind": "observation", "observation_id": f"claude:call_{n}",
            "observed_at": f"2026-12-04T10:00:{n:02d}Z", "status": "no-known-overlap",
            "outcome": "success", "bash_exit": 0,
            "changes": {"capped": False, "created": list(created), "modified": list(modified),
                        "rewritten": list(rewritten), "deleted": list(deleted),
                        "metadata_only": [], "rename_candidates": []}, **extra}


def _record(repo: Path, tool: str, name: str, outputs=(), inputs=()) -> None:
    folder = repo / ".living" / "log" / "declared-steps" / tool
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps({
        "schema": "mycelium.declared_steps.v1", "tool": tool, "source": name,
        "steps": [{"step_id": f"{tool}:{name}", "tool": tool, "step": name,
                   "analysis": "x", "workflow_file": "dvc.yaml",
                   "inputs": list(inputs), "outputs": list(outputs)}]}))


def _entry(rel: str, sha: str | None, status: str = "matches-run", recorded: str | None = None):
    entry = {"path": rel, "hash_status": status}
    if sha is not None:
        entry["sha256"] = sha
    if recorded is not None:
        entry["recorded"] = {"sha256": recorded, "hash_status": "matches-run"}
    return entry


def _note(repo: Path, manifest: Path, seen: Path | None = None) -> list[str]:
    return declared_note.note_lines(manifest, repo, seen)


def test_undeclared_write_is_named(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"gene,mean\nA,1\n")
    lines = _note(repo, _manifest(repo, _obs(1, created=[change])))
    assert lines and lines[0].startswith("DECLARED STEPS NOTE: ")
    assert "analysis/fit/outputs/means.csv" in lines[0]
    assert lines[1:] == [f"key\tanalysis/fit/outputs/means.csv\t{change['after']['sha256']}"]


def test_declared_output_with_the_same_bytes_is_covered(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"gene,mean\nA,1\n")
    _record(repo, "dvc", "fit", outputs=[
        _entry("analysis/fit/outputs/means.csv", change["after"]["sha256"])])
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_declared_input_with_the_same_bytes_is_covered(tmp_path):
    # A helper copied in with `cp` and then used by a step.
    repo = _repo(tmp_path, "snakemake")
    change = _write(repo, "analysis/_lib/register_value.py", b"print(1)\n")
    _record(repo, "snakemake", "fit", inputs=[
        _entry("analysis/_lib/register_value.py", change["after"]["sha256"])])
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_declared_path_with_other_bytes_is_named(tmp_path):
    # The script was run directly after the declared run: different bytes.
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"gene,mean\nA,2\n")
    _record(repo, "dvc", "fit", outputs=[
        _entry("analysis/fit/outputs/means.csv", _sha(b"gene,mean\nA,1\n"))])
    lines = _note(repo, _manifest(repo, _obs(1, modified=[change])))
    assert lines and "analysis/fit/outputs/means.csv" in lines[0]


def test_changed_since_run_hash_does_not_vouch_for_the_bytes(tmp_path):
    # After a hand edit the record's sha256 is the new bytes; only
    # `recorded` holds what the step produced.
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"edited\n")
    _record(repo, "dvc", "fit", outputs=[_entry(
        "analysis/fit/outputs/means.csv", change["after"]["sha256"],
        status="changed-since-run", recorded=_sha(b"original\n"))])
    assert _note(repo, _manifest(repo, _obs(1, modified=[change])))
    # ...while the recorded bytes, restored, are covered.
    restored = _write(repo, "analysis/fit/outputs/means.csv", b"original\n")
    assert _note(repo, _manifest(repo, _obs(2, modified=[restored]))) == []


def test_hashless_declared_entry_covers_its_path(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/big.h5ad", b"x" * 10)
    _record(repo, "dvc", "fit", outputs=[
        _entry("analysis/fit/outputs/big.h5ad", None, status="unreadable")])
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_file_inside_a_declared_folder_is_covered(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/plots/a.png", b"png")
    _record(repo, "dvc", "fit", outputs=[
        _entry("analysis/fit/outputs/plots", None, status="directory")])
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_ignored_files_and_bookkeeping_are_skipped(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("scratch/\n")
    changes = [_write(repo, rel, b"z") for rel in (
        "scratch/tmp.csv", ".living/log/x.md", ".mycelium/run/a", ".dvc/tmp/x",
        ".snakemake/metadata/x", "analysis/fit/dvc.lock", "analysis/fit/dvc.yaml",
        "data/raw.csv.dvc", "workflow/rules/fit.smk", "Snakefile", "analysis/fit/.gitignore")]
    assert _note(repo, _manifest(repo, _obs(1, created=changes))) == []


def test_tracked_file_matching_an_ignore_rule_still_counts(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("*.csv\n")
    kept = repo / "analysis" / "fit" / "outputs" / "keep.csv"
    kept.parent.mkdir(parents=True)
    kept.write_text("old\n")
    subprocess.run(["git", "-C", str(repo), "add", "-f", str(kept)], check=True)
    change = _write(repo, "analysis/fit/outputs/keep.csv", b"new\n")
    assert _note(repo, _manifest(repo, _obs(1, modified=[change])))


def test_file_changed_after_its_observation_is_unknown(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"one\n")
    (repo / "analysis/fit/outputs/means.csv").write_bytes(b"two, longer\n")
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_deleted_after_writing_is_skipped(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/tmp.csv", b"x\n")
    (repo / "analysis/fit/outputs/tmp.csv").unlink()
    gone = {"path": "analysis/fit/outputs/tmp.csv", "before": change["after"], "after": None}
    assert _note(repo, _manifest(repo, _obs(1, created=[change]), _obs(2, deleted=[gone]))) == []


def test_no_workflow_tool_means_no_note(tmp_path):
    for index, tool in enumerate((None, "none")):
        repo = _repo(tmp_path / f"case{index}", tool)
        change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
        assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_unreadable_declared_record_means_no_note(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    folder = repo / ".living" / "log" / "declared-steps" / "dvc"
    folder.mkdir(parents=True)
    (folder / "broken.json").write_text("{not json")
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_linked_path_is_skipped(tmp_path):
    repo = _repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "analysis").mkdir()
    os.symlink(outside, repo / "analysis" / "linked")
    change = _write(repo, "analysis/linked/means.csv", b"x\n")
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_seen_keys_are_not_named_again(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    manifest = _manifest(repo, _obs(1, created=[change]))
    seen = tmp_path / "seen.tsv"
    lines = _note(repo, manifest, seen)
    keys = [line.split("\t", 1)[1] for line in lines[1:]]
    declared_note.remember(seen, keys)
    assert _note(repo, manifest, seen) == []
    # New bytes at the same path are news again.
    again = _write(repo, "analysis/fit/outputs/means.csv", b"y\n")
    assert _note(repo, _manifest(repo, _obs(2, modified=[again])), seen)


def test_note_names_a_few_and_counts_the_rest(tmp_path):
    repo = _repo(tmp_path)
    changes = [_write(repo, f"analysis/fit/outputs/t{i}.csv", b"%d" % i) for i in range(7)]
    lines = _note(repo, _manifest(repo, _obs(1, created=changes)))
    assert "7 file(s)" in lines[0] and "more" in lines[0]
    assert len(lines[0].encode()) <= declared_note.MAX_NOTE_BYTES
    assert len(lines) - 1 == declared_note.MAX_LISTED  # only named files are remembered


def test_main_fails_open(tmp_path):
    script = str(HERE / "declared_note.py")
    for args in (["--manifest", str(tmp_path / "missing.json"), "--repo-root", str(tmp_path)],
                 ["--bogus"]):
        run = subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                             timeout=30)
        assert run.returncode == 0 and run.stdout == ""


def test_main_in_process_leaves_no_alarm_armed(tmp_path):
    # In a child: if the alarm stayed armed it would end the child silently.
    code = (f"import sys, time; sys.path.insert(0, {str(HERE)!r}); import declared_note; "
            f"declared_note.main(['--manifest', {str(tmp_path / 'm.json')!r}, "
            f"'--repo-root', {str(tmp_path)!r}]); "
            "time.sleep(declared_note.HARD_DEADLINE_SECONDS + 0.5); print('survived')")
    run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         timeout=60)
    assert run.stdout.strip() == "survived"


def test_same_bytes_change_is_not_a_write(tmp_path):
    # `chmod +x` shows as a change whose bytes did not move.
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/scripts/run.sh", b"echo hi\n")
    change["before"] = dict(change["after"])
    assert _note(repo, _manifest(repo, _obs(1, modified=[change]))) == []


def test_record_in_an_unresolved_merge_means_no_note(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    _record(repo, "dvc", "fit", outputs=[])
    rel = ".living/log/declared-steps/dvc/fit.json"
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", rel],
                          capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"], check=True,
                   input=f"100644 {blob} 2\t{rel}\n100644 {blob} 3\t{rel}\n", text=True)
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_step_without_an_outputs_list_means_no_note(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    folder = repo / ".living/log/declared-steps/dvc"
    folder.mkdir(parents=True)
    (folder / "fit.JSON").write_text(json.dumps({"steps": [{"inputs": []}]}))
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


@pytest.mark.parametrize("sha", [None, "", "pending"])
def test_write_without_a_usable_hash_is_unknown(tmp_path, sha):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    change["after"]["sha256"] = sha
    change["after"]["hash_status"] = "pending"
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_same_size_replacement_with_restored_mtime_is_unknown(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"one\n")
    path = repo / "analysis/fit/outputs/means.csv"
    info = path.stat()
    other = path.with_name("swap.tmp")
    other.write_bytes(b"two\n")
    os.replace(other, path)  # same size, new inode
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_overlapping_observation_is_not_attributed(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    assert _note(repo, _manifest(repo, _obs(1, created=[change], status="overlap"))) == []
    # ...and a later overlapping write takes back an earlier attributable one.
    later = _write(repo, "analysis/fit/outputs/means.csv", b"y\n")
    assert _note(repo, _manifest(repo, _obs(1, created=[change]),
                                 _obs(2, modified=[later], status="background"))) == []


def test_renamed_file_is_not_named(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/moved.csv", b"x\n")
    observation = _obs(1, created=[change])
    observation["changes"]["rename_candidates"] = [
        {"from": "analysis/fit/outputs/old.csv", "to": "analysis/fit/outputs/moved.csv"}]
    assert _note(repo, _manifest(repo, observation)) == []


def test_case_alias_of_a_declared_path_is_covered(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "Out/Report.csv", b"r\n")
    _record(repo, "dvc", "fit", outputs=[_entry("out/report.csv", change["after"]["sha256"])])
    _record(repo, "dvc", "plots", outputs=[_entry("figs", None, status="directory")])
    plot = _write(repo, "Figs/a.png", b"p")
    assert _note(repo, _manifest(repo, _obs(1, created=[change, plot]))) == []


def test_tracked_record_left_out_of_the_checkout_means_no_note(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    _record(repo, "dvc", "fit", outputs=[_entry("analysis/fit/outputs/means.csv",
                                                change["after"]["sha256"])])
    record = repo / ".living/log/declared-steps/dvc/fit.json"
    subprocess.run(["git", "-C", str(repo), "add", str(record)], check=True)
    subprocess.run(["git", "-C", str(repo), "update-index", "--skip-worktree", str(record)],
                   check=True)
    record.unlink()
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_record_in_a_deeper_folder_still_covers(tmp_path):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    folder = repo / ".living/log/declared-steps/dvc/nested"
    folder.mkdir(parents=True)
    (folder / "fit.json").write_text(json.dumps({"steps": [{"inputs": [], "outputs": [
        _entry("analysis/fit/outputs/means.csv", change["after"]["sha256"])]}]}))
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


@pytest.mark.parametrize("bad", [{"outputs": {"path": "x"}}, {"outputs": ["x"]},
                                 {"outputs": [{"sha256": "0" * 64}]}])
def test_malformed_step_lists_mean_no_note(tmp_path, bad):
    repo = _repo(tmp_path)
    change = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    folder = repo / ".living/log/declared-steps/dvc"
    folder.mkdir(parents=True)
    (folder / "fit.json").write_text(json.dumps({"steps": [{"inputs": [], **bad}]}))
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []


def test_snakefile_in_any_spelling_is_bookkeeping(tmp_path):
    repo = _repo(tmp_path, "snakemake")
    changes = [_write(repo, rel, b"rule all:\n") for rel in
               ("workflow/snakefile", "pipelines/SNAKEFILE")]
    assert _note(repo, _manifest(repo, _obs(1, created=changes))) == []


def test_environment_lockfiles_are_not_named(tmp_path):
    repo = _repo(tmp_path, "snakemake")
    changes = [_write(repo, rel, b"lock\n") for rel in
               ("uv.lock", "envs/pixi.lock", "analysis/fit/renv.lock")]
    kept = _write(repo, "analysis/fit/outputs/means.csv", b"x\n")
    lines = _note(repo, _manifest(repo, _obs(1, created=changes + [kept])))
    assert lines and "1 file(s)" in lines[0] and "means.csv" in lines[0]
    assert not any(".lock" in line for line in lines)


def test_ignored_name_with_a_carriage_return_stays_ignored(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("scratch*\n")
    change = _write(repo, "scratch\rnotes.csv", b"x\n")
    assert _note(repo, _manifest(repo, _obs(1, created=[change]))) == []
