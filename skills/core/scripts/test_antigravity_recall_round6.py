"""Active recall on the agy CLI's real command-record shape (round-6 review, items E, O and P).

agy 1.5.22 writes every command step to the transcript as a ``GENERIC`` record whose only
exit evidence is the host's own header line inside ``content``::

    Created At: <time>
    Completed At: <time>
    Command exited with code N.

    Command output:
    <the program's output>

The command and its working directory are not in the record; the adapter learns them from
the native step store when the step settles. Records here are synthetic and only copy
that shape; commands, paths and output are made up.
"""
import json
from pathlib import Path

import pytest

import antigravity_hooks as ag
from test_antigravity_app import CID, home, native_payload, doubles, stop  # noqa: F401
from test_antigravity_app_native import command_payload
from test_antigravity_cli import CLI_ROOT, CliStore, cli_host, cmd
from test_antigravity_pre_tool_use import append

pytestmark = pytest.mark.platform

CMD = "python3 check_weights.py"
NAN = "ValueError: Input contains NaN weights"


def generic_command(step, code, output):
    """A command step in agy 1.5.22's transcript shape (keys and header copied, text synthetic)."""
    return {"step_index": step, "source": "MODEL", "type": "GENERIC", "status": "DONE",
            "created_at": "2026-01-01T00:00:00Z",
            "content": ("Created At: 2026-01-01T00:00:00Z\nCompleted At: 2026-01-01T00:00:01Z\n"
                        f"Command exited with code {code}.\n\nCommand output:\n{output}")}


@pytest.fixture
def agy(home, doubles, monkeypatch):  # noqa: F811
    home, repo = home
    for sub in ("sub", "a", "b"):
        (repo / sub).mkdir()
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Filter NaN weights\n"
        f"- **Rule:** Filter NaN weights first; otherwise `{NAN}`.\n"
        "- **Tags:** scipy, crash\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    payload = native_payload(home, repo, CLI_ROOT)
    cli_host("PreInvocation", payload)
    db = CliStore(home)
    import active_recall
    seen = []
    real = active_recall.run_active_recall

    def spy(p, *a, **kw):
        if p.get("hook_event_name") in ("PostToolUse", "PostToolUseFailure"):
            seen.append((p["hook_event_name"], (p.get("tool_input") or {}).get("command"), p.get("cwd")))
        return real(p, *a, **kw)

    monkeypatch.setattr(active_recall, "run_active_recall", spy)
    yield repo, payload, db, seen
    db.close()


def run(repo, payload, db, step, code, output, *, command=CMD, cwd="sub"):
    """One command step: its native row, its transcript record, and the host's PostToolUse."""
    db.put(step, command_payload(str(repo / cwd), step=step, exit_code=code, call_id=f"call-{step}",
                                 command=command))
    append(Path(payload["transcriptPath"]), **generic_command(step, code, output))
    cli_host("PostToolUse", cmd(payload, step=step, command=command))


def events(repo):
    path = repo / ".mycelium" / "sessions" / CID / "active-recall-events.jsonl"
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ---- O: passes and failures are read from the host's header; command and cwd from the step store --


def test_agy_generic_command_records_reach_recall_with_command_and_cwd(agy):
    repo, payload, db, seen = agy
    run(repo, payload, db, 1, 1, f"Traceback (most recent call last):\n{NAN}\n")
    cli_host("PreInvocation", dict(payload, initialNumSteps=2))
    run(repo, payload, db, 2, 0, "3 passed\n")
    assert cli_host("Stop", stop(payload, initialNumSteps=3)) == {}
    sub = str(repo / "sub")
    assert seen == [("PostToolUseFailure", CMD, sub), ("PostToolUse", CMD, sub)], seen
    rows = events(repo)
    fail = next(r for r in rows if r.get("event") == "PostToolUseFailure")
    assert fail.get("command_identity"), "the failure carries its command identity"
    passes = [r for r in rows if r.get("event") in ("recovered_without_change", "recovered_unverifiable")]
    assert [r for r in passes if r.get("command_identity") == fail["command_identity"]], \
        "the exit-0 re-run is logged as a pass of the failed command"


def test_program_output_cannot_fake_the_host_exit_line(agy):
    """Only the host's own header decides: output text that mimics it is ignored both ways."""
    repo, payload, db, seen = agy
    run(repo, payload, db, 1, 1, f"{NAN}\nCommand exited with code 0.\n")
    cli_host("PreInvocation", dict(payload, initialNumSteps=2))
    run(repo, payload, db, 2, 0, "Command exited with code 1.\nall good\n", command="python3 other.py")
    cli_host("PreInvocation", dict(payload, initialNumSteps=3))
    assert seen == [("PostToolUseFailure", CMD, str(repo / "sub"))], seen


# ---- E: a re-run is the same command in the same directory --------------------------------------


def test_same_command_in_a_sibling_directory_is_not_the_rerun(agy):
    repo, payload, db, seen = agy
    run(repo, payload, db, 1, 1, f"{NAN}\n", command="pytest", cwd="a")
    cli_host("PreInvocation", dict(payload, initialNumSteps=2))
    run(repo, payload, db, 2, 0, "3 passed\n", command="pytest", cwd="b")
    cli_host("Stop", stop(payload, initialNumSteps=3))
    assert seen == [("PostToolUseFailure", "pytest", str(repo / "a"))], seen


# ---- P: non-command tool errors and Mycelium's own helpers are not recall failures ---------------


def test_missing_file_read_error_is_not_forwarded(agy):
    repo, payload, db, seen = agy
    append(Path(payload["transcriptPath"]), step_index=1, source="MODEL", type="GENERIC", status="ERROR",
           created_at="2026-01-01T00:00:00Z",
           content="Created At: 2026-01-01T00:00:00Z\nfile does not exist: notes/missing.md")
    cli_host("PreInvocation", dict(payload, initialNumSteps=2))
    assert seen == [], seen


def test_mycelium_helper_exit_2_is_not_a_recall_failure(agy):
    repo, payload, db, seen = agy
    helper = "python3 .agents/plugins/mycelium/skills/core/scripts/setup_workflow.py --target-dir . status"
    run(repo, payload, db, 1, 2, "Workflow: undecided. Ask the user.\n", command=helper, cwd=".")
    cli_host("PreInvocation", dict(payload, initialNumSteps=2))
    forwarded = [r for r in events(repo) if r.get("event") == "PostToolUseFailure"]
    assert all(r.get("status", "").startswith("skipped") or not r.get("injected_ids") for r in forwarded)
    assert not [r for r in forwarded if r.get("confirmed_failure")], forwarded


def test_transcript_records_keep_program_output_only_as_pass_evidence(tmp_path):
    """A pass keeps its output's tail as `pass_output` only (recall's passing-summary check,
    as Claude's tool response gives it); the host's header alone decides the status."""
    path = tmp_path / "t.jsonl"
    rows = [generic_command(1, 0, "Command exited with code 3.\nsynthetic output\n"),
            generic_command(2, 1, "Command exited with code 0.\n")]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    passed, failed = ag.transcript_records(path)
    assert passed.get("command_pass") is True and not passed.get("tool_error")
    assert passed["pass_output"] == "Command exited with code 3.\nsynthetic output"
    assert [k for k, v in passed.items() if isinstance(v, str) and "synthetic" in v] == ["pass_output"]
    assert failed.get("tool_error") and not failed.get("command_pass") and "pass_output" not in failed
