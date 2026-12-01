"""The lineage index reads declared-step records as a third source.

A declared input is a read with `source: "declared"`. A declared output
whose hash matches an observed write at its path is joined to that write,
which keeps its observed evidence. One with no matching observation is a
`declared` write that, like an inferred one, never supersedes anything.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import export_declared_steps as eds  # noqa: E402
import lineage_index as li  # noqa: E402
import test_export_declared_steps as texp  # noqa: E402

from test_lineage_index import action, observation, sha, write_manifest, write_store  # noqa: E402

pytestmark = pytest.mark.platform

STEP = "dvc:analysis/ef/dvc.yaml:prepare"
EVENT = f"declared:{STEP}"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    for folder in ("data", "analysis/ef/outputs"):
        (root / folder).mkdir(parents=True)
    return root


def entry(path: str, content: str | None, status: str = "matches-run") -> dict:
    return {"path": path, "sha256": sha(content) if content is not None else None,
            "size_bytes": len(content) if content is not None else None,
            "hash_status": status}


def write_record(repo: Path, steps: list[dict],
                 source: str = "analysis/ef/dvc.yaml") -> Path:
    path = repo / eds.record_path("dvc", source)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render("dvc", source, steps))
    return path


def step(inputs: list[dict], outputs: list[dict], step_id: str = STEP) -> dict:
    tool, workflow, name = step_id.split(":")
    return {"step_id": step_id, "tool": tool, "step": name, "workflow_file": workflow,
            "inputs": inputs, "outputs": outputs}


OUT = "analysis/ef/outputs/clean.csv"


def tool_ran(repo: Path, call: str, script: str = "analysis/ef/dvc.yaml") -> None:
    """Record that observed call ``call`` ran the workflow tool on ``script``
    (the event the detector writes for `dvc repro` or `snakemake`)."""
    write_manifest(repo, f"m-{call}", actions=[
        action(repo, f"e-{call}", call, script=str(repo / script))])


def test_a_declared_output_joins_the_observed_write_with_its_hash(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    (repo / "data" / "a.csv").write_text("g\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    tool_ran(repo, "c1")
    write_record(repo, [step([entry("data/a.csv", "g\n")], [entry(OUT, "G\n")])])
    result = li.query_path(li.load(repo), OUT)
    (write,) = result["writes"]
    assert write["evidence"] == "observed"
    assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]
    assert write["status"] == "current"  # the declaration clouds nothing
    readers = li.query_path(li.load(repo), "data/a.csv")["readers"]
    (read,) = readers
    assert read["source"] == "declared"
    assert read["hash_origin"] == "declared-tool-verified"
    assert read["sha256"] == sha("g\n")
    assert read["event"]["kind"] == "declared_step"
    assert read["event"]["workflow"] == {"tool": "dvc", "step": "prepare",
                                         "file": "analysis/ef/dvc.yaml"}


def test_a_declared_output_with_no_observation_is_a_declared_write(repo: Path) -> None:
    # A cluster job, or a run in another clone: no observation saw it.
    (repo / OUT).write_text("G\n")
    write_record(repo, [step([], [entry(OUT, "G\n", "at-export")])])
    index = li.load(repo)
    (write,) = li.query_path(index, OUT)["writes"]
    assert write["evidence"] == "declared" and write["attribution"] == "declared"
    assert write["hash_origin"] == "declared-at-export"
    assert write["record"] == {"status": "unknown", "reasons": ["declared-write"]}
    found = li.query_hash(index, sha("G\n"))
    assert found["producers"] == 1


def test_a_mismatched_declared_output_does_not_join(repo: Path) -> None:
    (repo / OUT).write_text("new\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("new\n"))], pre=1, post=2)])
    write_record(repo, [step([], [entry(OUT, "old\n", "at-export")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    observed = [w for w in writes if w["evidence"] == "observed"]
    assert observed and "declared_steps" not in observed[0]
    assert any(w["evidence"] == "declared" for w in writes)


def test_files_changed_since_the_run_carry_no_hash_into_the_index(repo: Path) -> None:
    # The sha256 in the record is the file now, not what the step used.
    (repo / OUT).write_text("later\n")
    write_record(repo, [step([entry("data/a.csv", "edited\n", "changed-since-run")],
                             [entry(OUT, "later\n", "changed-since-run"),
                              entry("analysis/ef/outputs/x.csv", None, "missing")])])
    index = li.load(repo)
    assert li.query_path(index, OUT)["writes"] == []
    (read,) = li.query_path(index, "data/a.csv")["readers"]
    assert read["sha256"] is None and read["hash_origin"] == "unknown"


def test_the_event_query_finds_a_steps_reads_and_writes(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    tool_ran(repo, "c1")
    write_record(repo, [step([entry("data/a.csv", "g\n")],
                             [entry(OUT, "G\n"), entry("analysis/ef/outputs/y.csv", "y")])])
    result = li.query_event(li.load(repo), EVENT)
    assert result["found"] and result["event"]["kind"] == "declared_step"
    assert [r["path"] for r in result["reads"]] == ["data/a.csv"]
    # The step's own writes are what it declared; an observed call that left
    # the same bytes is a content match, listed apart: nothing ties that
    # call to the step's run (a copy of a collaborator's file matches too).
    assert [(w["path"], w["evidence"]) for w in result["writes"]] == [
        ("analysis/ef/outputs/y.csv", "declared")]
    assert [(w["path"], w["evidence"]) for w in result["matching_writes"]] == [
        (OUT, "observed")]


def test_an_unreadable_record_is_a_gap_not_a_crash(repo: Path) -> None:
    folder = repo / eds.RECORD_DIR / "dvc"
    folder.mkdir(parents=True)
    (folder / "ef.json").write_text("{broken")
    (folder / "other.json").write_text(json.dumps({"schema": "something-else"}))
    coverage = li.query_path(li.load(repo), OUT)["coverage"]
    assert coverage["gaps"].get("declared-record-unreadable") == 1
    assert coverage["gaps"].get("declared-record-invalid") == 1
    assert coverage["declared_records"] == 2


def test_a_changed_record_is_reread(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    path = write_record(repo, [step([], [entry(OUT, "G\n")])])
    assert len(li.query_path(li.load(repo), OUT)["writes"]) == 1
    path.write_text(json.dumps({"schema": eds.SCHEMA, "analysis": "ef", "steps": []}))
    assert li.query_path(li.load(repo), OUT)["writes"] == []


def test_paths_that_leave_the_repository_are_ignored(repo: Path) -> None:
    write_record(repo, [step([entry("../outside.csv", "x"), entry("/etc/hosts", "x"),
                              entry("s3://b/k", None, "external")], [])])
    assert li.load(repo).reads == []


def test_exporter_output_reaches_the_index(repo: Path) -> None:
    # End to end: Snakemake metadata, the real exporter, then a query.
    raw = texp.two_rule_snakemake(repo)
    assert eds.main(["--root", str(repo), "snakemake"]) == 0
    index = li.load(repo)
    result = li.query_path(index, "analysis/ef/outputs/clean.csv")
    readers = [r for r in result["readers"] if r["source"] == "declared"]
    assert [r["event"]["workflow"]["step"] for r in readers] == ["ef_fit"]
    assert readers[0]["sha256"] == texp.sha(raw["analysis/ef/outputs/clean.csv"])
    (write,) = result["writes"]
    assert write["evidence"] == "declared"
    assert [e["event_id"] for e in write["events"]] == [
        "declared:snakemake:ef_prepare:analysis/ef/outputs/clean.csv"]


def test_a_declared_write_with_other_bytes_leaves_the_observed_order_unproven(repo: Path) -> None:
    # Either may be the later write: no journal orders a declared one.
    (repo / OUT).write_text("new\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("new\n"))], pre=1, post=2)])
    write_record(repo, [step([], [entry(OUT, "old\n", "at-export")])])
    observed = [w for w in li.query_path(li.load(repo), OUT)["writes"]
                if w["evidence"] == "observed"]
    assert observed[0]["record"]["status"] == "unknown"
    assert "order-unproven" in observed[0]["record"]["reasons"]


def test_entries_without_a_repository_path_add_no_reads(repo: Path) -> None:
    # A templated wdir leaves the lock's spelling, which is no root path.
    write_record(repo, [step([entry("data.csv", None, "unresolved"),
                              entry("data/x.csv", None, "linked")], [])])
    assert li.load(repo).reads == [] or all(
        r["path"] != "data.csv" for r in li.load(repo).reads)
    assert [r["path"] for r in li.load(repo).reads] == ["data/x.csv"]


def test_a_malformed_entry_is_skipped_not_a_crash(repo: Path) -> None:
    bad = entry(OUT, "G\n")
    bad["hash_status"] = []
    path = write_record(repo, [])
    path.write_text(json.dumps({"schema": eds.SCHEMA, "tool": "dvc",
                                "source": "analysis/ef/dvc.yaml",
                                "steps": [step([{"path": ["x"]}, "junk"],
                                               [bad, {"hash_status": "at-export"}])]}))
    index = li.load(repo)
    assert index.writes == []


def test_a_linked_record_folder_is_not_followed(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "dvc").mkdir()
    (other / "dvc" / "ef.json").write_text(eds._render(
        "dvc", "analysis/ef/dvc.yaml", [step([entry("data/a.csv", "g\n")], [])]))
    (repo / ".living" / "log" / "declared-steps").symlink_to(other, target_is_directory=True)
    index = li.load(repo)
    assert index.reads == []
    assert li.query_path(index, OUT)["coverage"]["gaps"].get("declared-records-linked") == 1
    # A linked tool folder inside a real record folder is not followed either.
    (repo / ".living" / "log" / "declared-steps").unlink()
    (repo / ".living" / "log" / "declared-steps").mkdir()
    (repo / ".living" / "log" / "declared-steps" / "dvc").symlink_to(
        other / "dvc", target_is_directory=True)
    index = li.load(repo)
    assert index.reads == []
    assert li.query_path(index, OUT)["coverage"]["gaps"].get("declared-records-linked") == 1


def test_a_joined_step_keeps_how_far_its_hash_is_trusted(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    tool_ran(repo, "c1")
    write_record(repo, [step([], [entry(OUT, "G\n", "at-export")])])
    (write,) = li.query_path(li.load(repo), OUT)["writes"]
    (joined,) = write["declared_steps"]
    assert joined["event_id"] == EVENT
    assert joined["declared_hash_origin"] == "declared-at-export"


def test_outputs_without_a_hash_stay_on_the_steps_event(repo: Path) -> None:
    write_record(repo, [step([], [entry("analysis/ef/outputs/tables", None, "directory")])])
    event = li.query_event(li.load(repo), EVENT)["event"]
    assert event["declared_outputs"] == [{"path": "analysis/ef/outputs/tables",
                                          "hash_status": "directory"}]


def test_the_text_answer_names_the_declared_step(repo: Path, capsys) -> None:
    (repo / OUT).write_text("G\n")
    write_record(repo, [step([entry("data/a.csv", "g\n")], [entry(OUT, "G\n", "at-export")])])
    assert li.main(["--root", str(repo), "query", "--path", OUT]) == 0
    out = capsys.readouterr().out
    assert "declared step dvc prepare (analysis/ef/dvc.yaml)" in out


def test_identical_bytes_from_two_calls_are_credited_to_neither(repo: Path) -> None:
    # Matching bytes cannot say which of two observed calls was the step's
    # run, so the declaration stays a write of its own.
    (repo / OUT).write_text("G\n")
    write_store(repo, [
        observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2),
        observation(repo, "c2", modified=[(OUT, sha("G\n"))], pre=3, post=4),
    ])
    write_record(repo, [step([], [entry(OUT, "G\n", "at-export")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes if w["evidence"] == "observed")
    assert [w["evidence"] for w in writes].count("declared") == 1


def test_a_malformed_digest_is_no_hash(repo: Path) -> None:
    bad = entry(OUT, "G\n")
    bad["sha256"] = "z" * 64
    write_record(repo, [step([entry("data/a.csv", "g\n") | {"sha256": "Q" * 64}], [bad])])
    index = li.load(repo)
    assert index.writes == []
    assert [r["sha256"] for r in index.reads] == [None]


def test_a_path_query_shows_outputs_declared_without_a_hash(repo: Path, capsys) -> None:
    folder = "analysis/ef/outputs/tables"
    write_record(repo, [step([], [entry(folder, None, "directory")])])
    result = li.query_path(li.load(repo), folder)
    assert result["found"]
    (declared,) = result["declared_outputs"]
    assert declared["event"]["event_id"] == EVENT and declared["hash_status"] == "directory"
    assert li.main(["--root", str(repo), "query", "--path", folder]) == 0
    assert "declared by declared step dvc prepare" in capsys.readouterr().out


def test_the_text_answer_says_how_far_a_declared_write_is_trusted(repo: Path, capsys) -> None:
    (repo / OUT).write_text("G\n")
    write_record(repo, [step([], [entry(OUT, "G\n", "at-export")])])
    assert li.main(["--root", str(repo), "query", "--path", OUT]) == 0
    assert "[declared-at-export]" in capsys.readouterr().out



def test_a_copy_of_the_steps_bytes_is_not_its_run(repo: Path) -> None:
    # A collaborator's declared run produced A; here a `cp` installed A and a
    # later call wrote B. Without a tool run to tie A's write to the step,
    # the declaration stays apart, and B's order against it stays unproven.
    (repo / OUT).write_text("B\n")
    write_store(repo, [
        observation(repo, "c1", created=[(OUT, sha("A\n"))], pre=1, post=2),
        observation(repo, "c2", modified=[(OUT, sha("B\n"))], pre=3, post=4),
    ])
    write_record(repo, [step([], [entry(OUT, "A\n", "at-export")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)
    latest = [w for w in writes if w.get("sha256") == sha("B\n")][0]
    assert latest["record"]["status"] == "unknown"
    assert "order-unproven" in latest["record"]["reasons"]
