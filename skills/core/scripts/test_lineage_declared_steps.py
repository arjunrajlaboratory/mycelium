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
    write_record(repo, [step([], [{
        "path": folder, "sha256": None, "size_bytes": None,
        "hash_status": "directory", "tool_hash": {"md5": "b" * 32 + ".dir"},
    }])])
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


# --------------------------------------------------------------------------
# Wrapper `run.sh` joins and directory-output provenance


def wrapper_ran(
    repo: Path,
    call: str,
    script_rel: str,
    body: str,
    *,
    recorded_sha: str | None = None,
    extra_action: dict | None = None,
) -> Path:
    path = repo / script_rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    digest = sha(body) if recorded_sha is None else recorded_sha
    extra: dict = {
        "script_sha256": digest,
        "script_sha256_origin": "pre-run-proven",
        "call_isolation": "single-stage",
        "step": {"script_args": []},
    }
    if extra_action:
        extra.update(extra_action)
    act = action(
        repo,
        f"e-{call}",
        call,
        script=str(path),
        **extra,
    )
    write_manifest(repo, f"m-{call}", actions=[act])
    return path


@pytest.mark.parametrize(
    "script_body",
    [
        '#!/usr/bin/env bash\nset -euo pipefail\ncd "$(dirname "$0")/../.."\ndvc repro "$@" analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\nREPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"\ncd "$REPO_ROOT"\n'
        'DVC_SITE_CACHE_DIR="$PWD/.dvc/tmp/site-cache" dvc repro "$@" analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")"\ndvc repro "$@"\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro -P\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\nuv run dvc repro analysis/ef/dvc.yaml:prepare\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef\n',
        '#!/usr/bin/env bash\ndvc --cd analysis/ef repro\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\nenv FOO=1 dvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\nset -euo pipefail\ncd "$(dirname "$0")/../.."\n'
        'dvc repro "$@" analysis/ef/dvc.yaml\n'
        'if [ -f .mycelium/plugin-root ]; then\n'
        '  python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/export_declared_steps.py" dvc\n'
        'fi\n',
        '#!/usr/bin/env bash\nset -euo pipefail\ncd "$(dirname "$0")/../.."\n'
        'dvc repro analysis/ef/dvc.yaml && '
        'python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/export_declared_steps.py" dvc\n',
    ],
)
def test_verified_run_sh_wrapper_joins_dvc_declared_step(repo: Path, script_body: str) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", script_body)
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    (write,) = li.query_path(li.load(repo), OUT)["writes"]
    assert write["evidence"] == "observed"
    assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]


def test_verified_run_sh_wrapper_joins_snakemake_declared_step(repo: Path) -> None:
    smk_step_id = "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    smk_event = f"declared:{smk_step_id}"
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\nsnakemake --cores 1 analysis/ef/outputs/clean.csv\n',
    )
    path = repo / eds.record_path("snakemake", "ef_prepare")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render("snakemake", "ef_prepare", [{
        "step_id": smk_step_id, "tool": "snakemake", "step": "ef_prepare",
        "workflow_file": "Snakefile", "inputs": [], "outputs": [entry(OUT, "G\n", "at-export")],
    }]))
    (write,) = li.query_path(li.load(repo), OUT)["writes"]
    assert write["evidence"] == "observed"
    assert [s["event_id"] for s in write["declared_steps"]] == [smk_event]


def test_modified_run_sh_after_recording_does_not_join(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    old_body = "#!/usr/bin/env bash\ncp backup.csv analysis/ef/outputs/clean.csv\n"
    new_body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef/dvc.yaml\n'
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", new_body, recorded_sha=sha(old_body))
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


def test_unhashed_or_sanitized_run_sh_does_not_join(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef/dvc.yaml\n'
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", body, recorded_sha="", extra_action={"script_sha256": None})
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    assert all("declared_steps" not in w for w in li.query_path(li.load(repo), OUT)["writes"])

    wrapper_ran(repo, "c1", "analysis/ef/run.sh", body, extra_action={"script_sha256_of": "sanitized"})
    assert all("declared_steps" not in w for w in li.query_path(li.load(repo), OUT)["writes"])


@pytest.mark.parametrize(
    "bad_body",
    [
        "#!/usr/bin/env bash\n# dvc repro analysis/ef/dvc.yaml\ncp a b\n",
        '#!/usr/bin/env bash\necho "dvc repro analysis/ef/dvc.yaml"\n',
        "#!/usr/bin/env bash\ncat <<'EOF'\ndvc repro analysis/ef/dvc.yaml\nEOF\n",
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro --dry analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro --help analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc status analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/other/dvc.yaml\n',
        '#!/usr/bin/env bash\nif false; then\n  dvc repro analysis/ef/dvc.yaml\nfi\n',
        '#!/usr/bin/env bash\nfalse || dvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ndvc() { cp x y; }\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ncp other.csv analysis/ef/outputs/clean.csv\n',
        '#!/usr/bin/env bash\ncase no in\n  yes)\n    dvc repro analysis/ef/dvc.yaml\n    ;;\nesac\n',
        '#!/usr/bin/env bash\nif [ "$1" = fake ]; then\n  cp a b\n  exit 0\nfi\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\nexit 0\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\nfalse && echo mid && dvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ndvc repro analysis/ef/dvc.yaml || true\n',
        '#!/usr/bin/env bash\ndvc repro analysis/ef/dvc.yaml | cat\n',
        '#!/usr/bin/env bash\necho hi &\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\necho `echo hi; dvc repro analysis/ef/dvc.yaml`\n',
        '#!/usr/bin/env bash\nfalse && echo $(\n# )\ndvc repro analysis/ef/dvc.yaml\n)\n',
        '#!/usr/bin/env bash\ncd /tmp\ndvc repro -P\n',
        '#!/usr/bin/env bash\ndvc --cd /tmp repro -P\n',
        '#!/usr/bin/env bash\ncommand cd /tmp\ndvc repro -P\n',
        '#!/usr/bin/env bash\nCDPATH=/tmp\ncd analysis/ef\ndvc repro\n',
        '#!/usr/bin/env bash\nR="$(cd "$(dirname "$0")" && pwd)"\nunset R\ncd "$R"\ndvc repro\n',
        '#!/usr/bin/env bash\nFOO=1 alias dvc=echo\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\necho ' + '"$(' * 1200 + 'echo hi' + ')"' * 1200 + '\n',
    ],
)
def test_non_executing_or_other_pipeline_run_sh_does_not_join(repo: Path, bad_body: str) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", bad_body)
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


@pytest.mark.parametrize(
    "bad_smk_body",
    [
        "#!/usr/bin/env bash\nsnakemake -fn --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake -fh --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake -fd analysis/other --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake -f -n --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake -T -n --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake -c -n\n",
        "#!/usr/bin/env bash\nsnakemake -j -n\n",
        "#!/usr/bin/env bash\nsnakemake -R -n --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake --dry-r --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake --hel --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake --tou --cores 1\n",
        '#!/usr/bin/env bash\nsnakemake --snakefile="$OTHER" --cores 1\n',
        '#!/usr/bin/env bash\nsnakemake --directory="$OTHER" --cores 1\n',
        "#!/usr/bin/env bash\nFLAGS=--dry-run\nsnakemake $FLAGS --cores 1\n",
        "#!/usr/bin/env bash\nsnakemake -s analysis/other/Snakefile --cores 1\n",
    ],
)
def test_non_executing_or_wrong_snakefile_wrapper_does_not_join(
    repo: Path, bad_smk_body: str
) -> None:
    smk_step_id = "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", bad_smk_body)
    path = repo / eds.record_path("snakemake", "ef_prepare")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render("snakemake", "ef_prepare", [{
        "step_id": smk_step_id, "tool": "snakemake", "step": "ef_prepare",
        "workflow_file": "Snakefile", "inputs": [], "outputs": [entry(OUT, "G\n", "at-export")],
    }]))
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


def test_python_script_with_dvc_text_does_not_join(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    wrapper_ran(repo, "c1", "analysis/ef/run.py", "dvc repro analysis/ef/dvc.yaml\n")
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    assert all("declared_steps" not in w for w in li.query_path(li.load(repo), OUT)["writes"])


def test_ambiguous_two_wrapper_calls_do_not_join(repo: Path) -> None:
    (repo / OUT).write_text("G\n")
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef/dvc.yaml\n'
    write_store(repo, [
        observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2),
        observation(repo, "c2", modified=[(OUT, sha("G\n"))], pre=3, post=4),
    ])
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", body)
    wrapper_ran(repo, "c2", "analysis/ef/run.sh", body)
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes if w["evidence"] == "observed")


@texp.needs_yaml
def test_dvc_dir_output_end_to_end_joins_wrapper_and_surfaces_member_provenance(repo: Path) -> None:
    members = {
        "pair_atlas.csv": b"pair,r\nA-B,-0.5\n",
        "sub/summary.json": b'{"ok": true}\n',
    }
    texp._dvc_dir_pipeline(repo, members, write_cache=False)
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    target = "analysis/ef/outputs/pair_atlas.csv"
    target_sha = texp.sha(members["pair_atlas.csv"])
    write_store(repo, [observation(repo, "c1", created=[(target, target_sha)], pre=1, post=2)])
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        '#!/usr/bin/env bash\nset -euo pipefail\ncd "$(dirname "$0")/../.."\ndvc repro "$@" analysis/ef/dvc.yaml\n',
    )
    index = li.load(repo)
    res = li.query_path(index, target)
    assert res["found"]
    (write,) = res["writes"]
    assert write["evidence"] == "observed"
    (joined,) = write["declared_steps"]
    assert joined["event_id"] == "declared:dvc:analysis/ef/dvc.yaml:build"
    assert joined["declared_hash_origin"] == "declared-tool-verified"
    assert joined["via_directory"] == "analysis/ef/outputs"
    # Stray file inside verified directory is NOT falsely credited to the declared step.
    stray = "analysis/ef/outputs/stray.csv"
    (repo / stray).write_text("untracked\n")
    stray_res = li.query_path(index, stray)
    assert not stray_res.get("declared_outputs")


def test_unverified_directory_output_surfaces_containment_safely(repo: Path, tmp_path: Path) -> None:
    folder = "analysis/ef/outputs/tables"
    (repo / folder).mkdir(parents=True, exist_ok=True)
    child = f"{folder}/pair_atlas.csv"
    (repo / child).write_text("a,b\n")
    sibling = "analysis/ef/outputs/tables_extra/other.csv"
    (repo / sibling).parent.mkdir(parents=True, exist_ok=True)
    (repo / sibling).write_text("x,y\n")
    outside = tmp_path / "secret.csv"
    outside.write_text("secret\n")
    linked = f"{folder}/linked.csv"
    (repo / linked).symlink_to(outside)

    write_record(repo, [step([], [{
        "path": folder, "sha256": None, "size_bytes": None,
        "hash_status": "directory", "tool_hash": {"md5": "b" * 32 + ".dir"},
    }])])
    index = li.load(repo)

    res = li.query_path(index, child)
    assert res["found"]
    assert res["writes"] == []  # never fabricates a sha256 or declared write
    (decl,) = res["declared_outputs"]
    assert decl["event"]["event_id"] == EVENT
    assert decl["hash_status"] == "directory"
    assert decl["matched_directory"] == folder

    # Sibling prefix (startswith trap!) must NOT match.
    assert not li.query_path(index, sibling)["found"]
    # Symlinked file inside directory must NOT match.
    assert not li.query_path(index, linked).get("declared_outputs")

    # FIFO inside directory must NOT match.
    import os
    fifo = repo / folder / "pipe.csv"
    os.mkfifo(fifo)
    assert not li.query_path(index, f"{folder}/pipe.csv").get("declared_outputs")

    # Regular single-file output replaced by a directory on disk must NOT credit stray children.
    file_as_dir = "analysis/ef/outputs/was_file.csv"
    (repo / file_as_dir).mkdir(parents=True, exist_ok=True)
    (repo / file_as_dir / "stray.txt").write_text("stray\n")
    write_record(repo, [step([], [{
        "path": file_as_dir, "sha256": None, "size_bytes": None,
        "hash_status": "directory", "tool_hash": {"md5": "a" * 32},
    }])])
    assert not li.query_path(li.load(repo), f"{file_as_dir}/stray.txt").get("declared_outputs")

    # Declared directory replaced on disk by a regular file must NOT credit ghost children.
    not_a_dir = "analysis/ef/outputs/now_a_file"
    (repo / not_a_dir).write_text("file\n")
    write_record(repo, [step([], [{
        "path": not_a_dir, "sha256": None, "size_bytes": None,
        "hash_status": "directory", "tool_hash": {"md5": "b" * 32 + ".dir"},
    }])])
    assert not li.query_path(li.load(repo), f"{not_a_dir}/ghost.csv").get("declared_outputs")


def test_conditional_guard_and_competing_copy_wrapper_refused_and_verifier_blocks(repo: Path) -> None:
    """[Codex P1-1] Conditional guard + competing cp wrapper must NOT join or weaken verifier."""
    import claim_ledger as cl
    import claim_provenance_verifier as cpv

    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    bad_bodies = [
        '#!/usr/bin/env bash\ntest -f .rerun && dvc repro analysis/ef/dvc.yaml\ncp backup.csv analysis/ef/outputs/clean.csv\n',
        '#!/usr/bin/env bash\ndvc repro analysis/ef/dvc.yaml\ncp backup.csv analysis/ef/outputs/clean.csv\n',
        '#!/usr/bin/env bash\ncp backup.csv analysis/ef/outputs/clean.csv\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\nFOO="$(cp backup.csv analysis/ef/outputs/clean.csv)"\ndvc repro analysis/ef/dvc.yaml\n',
        '#!/usr/bin/env bash\ndvc repro analysis/ef/dvc.yaml > analysis/ef/outputs/clean.csv\n',
    ]
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    for body in bad_bodies:
        wrapper_ran(
            repo,
            "c1",
            "analysis/ef/run.sh",
            body,
            extra_action={
                "script_sha256_origin": "pre-run-proven",
                "call_isolation": "single-stage",
                "step": {"script_args": []},
            },
        )
        writes = li.query_path(li.load(repo), OUT)["writes"]
        assert all("declared_steps" not in w for w in writes), f"unexpected join for {body!r}"

    # Verify claim_provenance_verifier still flags undeclared_observed_producer (contradiction).
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        bad_bodies[0],
        extra_action={
            "script_sha256_origin": "pre-run-proven",
            "call_isolation": "single-stage",
            "step": {"script_args": []},
        },
    )
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="Clean table",
                tables=[OUT],
                scripts=["analysis/ef/scripts/prepare.py"],
            )
        ]
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "contradiction"
    assert any(
        c["code"] == "undeclared_observed_producer"
        for c in res["claims"]["C1"]["contradictions"]
    )


@pytest.mark.parametrize("bad_origin", ["hook-post", "stop-backfill", None])
def test_non_pre_run_proven_wrapper_digest_does_not_join(repo: Path, bad_origin: str | None) -> None:
    """[Codex P1-2] Only script_sha256_origin == 'pre-run-proven' may join."""
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef/dvc.yaml\n'
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        body,
        extra_action={"script_sha256_origin": bad_origin},
    )
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


@pytest.mark.parametrize("bad_iso", ["unisolated", None])
def test_unisolated_wrapper_call_does_not_join(repo: Path, bad_iso: str | None) -> None:
    """[Codex P1-1] Only call_isolation == 'single-stage' may join."""
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef/dvc.yaml\n'
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        body,
        extra_action={"call_isolation": bad_iso},
    )
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


@pytest.mark.parametrize(
    "bad_args",
    [["--dry"], ["-n"], ["--temp"], ["--queue"], ["-h"], ["--help"], ["--version"], ["analysis/other/dvc.yaml"], None],
)
def test_forwarded_dvc_args_reject_dry_run_and_unknown_flags(repo: Path, bad_args: list[str] | None) -> None:
    """[Codex P2-3] Forwarded $@ args must be recorded and strictly safe."""
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro "$@" analysis/ef/dvc.yaml\n'
    extra: dict = {"step": {"script_args": bad_args} if bad_args is not None else {}}
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", body, extra_action=extra)
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


@pytest.mark.parametrize("safe_args", [[], ["-f"], ["--force"]])
def test_forwarded_dvc_safe_flags_still_join(repo: Path, safe_args: list[str]) -> None:
    """Safe DVC forwarded flags (`[]`, `-f`, `--force`) still join cleanly."""
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro "$@" analysis/ef/dvc.yaml\n'
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", body, extra_action={"step": {"script_args": safe_args}})
    write_record(repo, [step([], [entry(OUT, "G\n")])])
    (write,) = li.query_path(li.load(repo), OUT)["writes"]
    assert [s["event_id"] for s in write["declared_steps"]] == [EVENT]


@pytest.mark.parametrize("bad_args", [["-n"], ["--dry-run"], ["--touch"], ["-h"], ["--help"], None])
def test_forwarded_snakemake_args_reject_dry_run_and_touch(repo: Path, bad_args: list[str] | None) -> None:
    """[Codex P2-3] Snakemake $@ forwarding rejects -n/--dry-run/--touch/None."""
    smk_step_id = "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\nsnakemake "$@" --cores 1 analysis/ef/outputs/clean.csv\n'
    extra: dict = {"step": {"script_args": bad_args} if bad_args is not None else {}}
    wrapper_ran(repo, "c1", "analysis/ef/run.sh", body, extra_action=extra)
    path = repo / eds.record_path("snakemake", "ef_prepare")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render("snakemake", "ef_prepare", [{
        "step_id": smk_step_id, "tool": "snakemake", "step": "ef_prepare",
        "workflow_file": "Snakefile", "inputs": [], "outputs": [entry(OUT, "G\n", "at-export")],
    }]))
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


def test_dvc_explicit_stage_selector_only_joins_selected_stage(repo: Path) -> None:
    """[Codex P2-4] Explicit stage selector :renamed must NOT also join retained stage :build."""
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\ndvc repro analysis/ef/dvc.yaml:renamed\n'
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        body,
        extra_action={
            "script_sha256_origin": "pre-run-proven",
            "call_isolation": "single-stage",
            "step": {"script_args": []},
        },
    )
    write_record(repo, [
        step([], [entry(OUT, "G\n")], step_id="dvc:analysis/ef/dvc.yaml:build"),
        step([], [entry(OUT, "G\n")], step_id="dvc:analysis/ef/dvc.yaml:renamed"),
    ])
    writes = li.query_path(li.load(repo), OUT)["writes"]
    obs = [w for w in writes if w["evidence"] == "observed"]
    assert len(obs) == 1
    assert [s["event_id"] for s in obs[0]["declared_steps"]] == [
        "declared:dvc:analysis/ef/dvc.yaml:renamed"
    ]


def test_snakemake_null_workflow_file_never_joins_wrapper(repo: Path) -> None:
    """[Codex P2-4] A Snakemake record with workflow_file=None must NOT join an arbitrary Snakefile."""
    smk_step_id = "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    (repo / OUT).write_text("G\n")
    write_store(repo, [observation(repo, "c1", created=[(OUT, sha("G\n"))], pre=1, post=2)])
    body = '#!/usr/bin/env bash\ncd "$(dirname "$0")/../.."\nsnakemake -s analysis/other/Snakefile --cores 1\n'
    wrapper_ran(
        repo,
        "c1",
        "analysis/ef/run.sh",
        body,
        extra_action={
            "script_sha256_origin": "pre-run-proven",
            "call_isolation": "single-stage",
            "step": {"script_args": []},
        },
    )
    path = repo / eds.record_path("snakemake", "ef_prepare")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render("snakemake", "ef_prepare", [{
        "step_id": smk_step_id, "tool": "snakemake", "step": "ef_prepare",
        "workflow_file": None, "inputs": [], "outputs": [entry(OUT, "G\n", "at-export")],
    }]))
    writes = li.query_path(li.load(repo), OUT)["writes"]
    assert all("declared_steps" not in w for w in writes)


@texp.needs_yaml
def test_verified_dir_member_reader_parity_dag_and_safe_index(repo: Path) -> None:
    """[Codex P2-5] lineage_index, claim_declared_dag, and verifier safe index agree on verified dir members."""
    import claim_declared_dag as cdd
    import claim_provenance_verifier as cpv

    members = {"clean.csv": b"a,b\n1,2\n"}
    texp._dvc_dir_pipeline(repo, members, write_cache=False)
    assert eds.main(["--root", str(repo), "dvc"]) == 0
    stray = "analysis/ef/outputs/stray.csv"
    (repo / stray).write_text("stray\n")

    # 1. Declared DAG covers verified member, NOT stray file.
    graph = cdd.load_declared_step_graph(repo)
    assert graph.covers_output("analysis/ef/outputs/clean.csv")
    assert not graph.covers_output(stray)

    # 2. Verifier safe index finds verified member without observation, NOT stray file.
    safe_idx = cpv._build_safe_index_readonly(repo).index
    q_clean = li.query_path(safe_idx, "analysis/ef/outputs/clean.csv", disk=False)
    assert q_clean["found"]
    assert len(q_clean["writes"]) == 1
    assert q_clean["writes"][0]["evidence"] == "declared"
    q_stray = li.query_path(safe_idx, stray, disk=False)
    assert not q_stray["found"]


def test_query_event_is_linear_with_many_verified_dir_members(repo: Path) -> None:
    """[Codex P2-7] query_event must not embed full declared_outputs inside every write summary."""
    members = [
        {
            "path": f"analysis/ef/outputs/m_{i:03d}.csv",
            "sha256": sha(f"row-{i}\n"),
            "size_bytes": len(f"row-{i}\n"),
            "hash_status": "matches-run",
            "tool_hash": {"md5": "a" * 32},
        }
        for i in range(200)
    ]
    write_record(repo, [step([], [{
        "path": "analysis/ef/outputs",
        "sha256": None,
        "size_bytes": None,
        "hash_status": "directory",
        "tool_hash": {"md5": "b" * 32 + ".dir"},
        "members": members,
    }])])
    res = li.query_event(li.load(repo), EVENT, disk=False)
    assert res["found"]
    assert len(res["event"]["declared_outputs"]) == 201  # dir + 200 members at top level
    assert len(res["writes"]) == 200
    for w in res["writes"]:
        for ev in w["events"]:
            assert "declared_outputs" not in ev
    serialized = json.dumps(res)
    assert len(serialized) < 500_000


def test_case_alias_dir_member_resolves_on_case_insensitive_fs(repo: Path) -> None:
    """[Codex P2-8] Case alias (OUTPUTS in record vs outputs on disk) resolves on case-insensitive FS."""
    (repo / "analysis/ef/outputs/clean.csv").write_text("G\n")
    if not (repo / "analysis/ef/OUTPUTS/clean.csv").exists():
        pytest.skip("filesystem is case-sensitive")
    write_record(repo, [step([], [{
        "path": "analysis/ef/OUTPUTS",
        "sha256": None,
        "size_bytes": None,
        "hash_status": "directory",
        "tool_hash": {"md5": "b" * 32 + ".dir"},
        "members": [{
            "path": "analysis/ef/OUTPUTS/clean.csv",
            "sha256": sha("G\n"),
            "size_bytes": 2,
            "hash_status": "matches-run",
            "tool_hash": {"md5": "a" * 32},
        }],
    }])])
    idx = li.load(repo)
    assert li.query_path(idx, "analysis/ef/outputs/clean.csv")["found"]
    assert li.query_path(idx, "analysis/ef/OUTPUTS/clean.csv")["found"]


def test_snakemake_regular_output_replaced_by_dir_gets_no_containment(repo: Path) -> None:
    """[Codex P3-1] Snakemake output replaced by a dir (no recorded, no tool_hash) gets no containment."""
    fake_dir = "analysis/ef/outputs/clean.csv"
    (repo / fake_dir).mkdir(parents=True, exist_ok=True)
    (repo / fake_dir / "other.csv").write_text("x\n")
    smk_step_id = "snakemake:ef_prepare:analysis/ef/outputs/clean.csv"
    path = repo / eds.record_path("snakemake", "ef_prepare")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(eds._render("snakemake", "ef_prepare", [{
        "step_id": smk_step_id, "tool": "snakemake", "step": "ef_prepare",
        "workflow_file": "Snakefile", "inputs": [],
        "outputs": [{
            "path": fake_dir, "sha256": None, "size_bytes": None,
            "hash_status": "directory", "expected_mtime": 1700000000.0,
        }],
    }]))
    res = li.query_path(li.load(repo), f"{fake_dir}/other.csv")
    assert not res.get("declared_outputs")
