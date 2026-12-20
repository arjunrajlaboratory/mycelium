"""The post-action protocol reaches the agent once per work cycle.

The protocol (record learnings and decisions with record_living_entry.py,
promote transferable lessons) used to be shown only when the analysis run
itself opened the work cycle. An edit opens the cycle too, so in the common
edit-then-run flow the run found the cycle already open and showed nothing:
live Claude Code runs never saw the protocol. It is now shown on the first
analysis run of each cycle, whatever opened the cycle, and never again in
that cycle.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
RECORD = HERE / "record_living_entry.py"
PROTOCOL = "MYCELIUM POST-ACTION PROTOCOL"
HOSTS = ["claude", "codex", "antigravity-cli"]


def _sid(host: str, name: str) -> str:
    if host.startswith("antigravity"):
        return "baf6d6f0-a6dc-4e26-adbc-3af2db710eb5-turn-0"
    return name


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n")
    qc = repo / "analysis" / "qc"
    qc.mkdir(parents=True)
    (qc / "mito_qc.py").write_text("print('mito ok')\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(host: str, name: str, repo: Path, payload: dict) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return res


def _start(host: str, repo: Path, sid: str) -> None:
    _hook(host, "mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"})


def _edit(host: str, repo: Path, sid: str, text: str) -> None:
    script = repo / "analysis" / "qc" / "mito_qc.py"
    script.write_text(text)
    _hook(host, "mycelium-activity-tracker.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Edit",
           "tool_input": {"file_path": str(script)}, "tool_response": {"success": True}})


def _run(host: str, repo: Path, sid: str, step: int, command: str | None = None) -> str:
    """An analysis command the host ran; returns its post-action hook's output."""
    command = command or f"{shlex.quote(sys.executable)} analysis/qc/mito_qc.py"
    ran = subprocess.run(command, shell=True, cwd=repo, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    return _hook(host, "mycelium-post-action.sh", repo,
                 {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
                  "tool_use_id": f"call-{step}", "tool_input": {"command": command},
                  "tool_response": {"exit_code": 0, "stdout": ran.stdout}}).stdout


def _stop(host: str, repo: Path, sid: str, *, retry: bool = False) -> dict:
    res = _hook(host, "mycelium-stop-check.sh", repo,
                {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": retry})
    return json.loads(res.stdout) if res.stdout.strip() else {}


@pytest.mark.parametrize("host", HOSTS)
def test_edit_then_run_shows_the_protocol_once(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "edit-then-run")
    _start(host, repo, sid)

    _edit(host, repo, sid, "print('mito ok v2')\n")
    first = _run(host, repo, sid, 1)
    assert PROTOCOL in first, first
    import re
    import shlex

    m_writer = re.search(r"Writer:\s*(python3 [^\n]+?) learning,", first)
    assert m_writer, first
    writer_argv = shlex.split(m_writer.group(1))
    assert writer_argv[0] == "python3"
    assert Path(writer_argv[1]).resolve() == (repo / ".mycelium" / "helper.py").resolve()
    assert writer_argv[2] == "record_living_entry"

    # Not on every command, and not again in the same cycle.
    assert PROTOCOL not in _run(host, repo, sid, 2)
    _edit(host, repo, sid, "print('mito ok v3')\n")
    assert PROTOCOL not in _run(host, repo, sid, 3)


@pytest.mark.parametrize("host", HOSTS)
def test_run_that_opens_the_cycle_still_shows_it_once(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "run-first")
    _start(host, repo, sid)
    assert PROTOCOL in _run(host, repo, sid, 1)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    assert PROTOCOL not in _run(host, repo, sid, 2)


@pytest.mark.parametrize("host", HOSTS)
def test_a_new_cycle_after_a_living_update_shows_it_again(tmp_path, host):
    repo = _repo(tmp_path)
    sid = _sid(host, "two-cycles")
    _start(host, repo, sid)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    assert PROTOCOL in _run(host, repo, sid, 1)
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + "\n- the QC script prints its status\n")

    # The .living/ update closed the cycle: the next edit opens a new one,
    # and its first run is told again.
    _edit(host, repo, sid, "print('mito ok v3')\n")
    assert PROTOCOL in _run(host, repo, sid, 2)
    assert PROTOCOL not in _run(host, repo, sid, 3)


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_showing_the_protocol_adds_no_stop_block(tmp_path, host):
    """Edit, run, record the lesson: Stop accepts on the first try, as
    before. Showing the protocol leaves no Stop-visible state behind."""
    repo = _repo(tmp_path)
    sid = _sid(host, "accepts")
    _start(host, repo, sid)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    assert PROTOCOL in _run(host, repo, sid, 1)
    _run(host, repo, sid, 2,
         f"{shlex.quote(sys.executable)} {shlex.quote(str(RECORD))} learning --living-dir .living --help >/dev/null")
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + "\n- the QC script prints its status\n")
    assert _stop(host, repo, sid).get("decision") is None


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_zero_change_waiver_is_unchanged(tmp_path, host):
    """A run that changed nothing is asked once and then accepted, whether or
    not the protocol was shown in its cycle."""
    repo = _repo(tmp_path)
    sid = _sid(host, "zero-change")
    _start(host, repo, sid)
    assert PROTOCOL in _run(host, repo, sid, 1)
    first = _stop(host, repo, sid)
    assert first.get("decision") == "block"
    assert "end your turn again" in first["reason"]
    assert _stop(host, repo, sid, retry=True).get("decision") is None


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_a_lost_emission_does_not_use_up_the_protocol(tmp_path, host):
    """The shown mark is written only after the protocol was emitted: a first
    emission that fails (here, a reader that went away) leaves the next run to show it."""
    repo = _repo(tmp_path)
    sid = _sid(host, "lost-emission")
    _start(host, repo, sid)
    _edit(host, repo, sid, "print('mito ok v2')\n")
    command = f"{shlex.quote(sys.executable)} analysis/qc/mito_qc.py"
    env = dict(os.environ, MYCELIUM_HOOK_HOST=host)
    lost = subprocess.run(
        ["bash", "-c", 'set -o pipefail; "$0" | true', str(HOOKS_DIR / "mycelium-post-action.sh")],
        cwd=repo, env=env, text=True, capture_output=True,
        input=json.dumps({"cwd": str(repo), "session_id": sid, "hook_event_name": "PostToolUse",
                          "tool_name": "Bash", "tool_use_id": "call-lost",
                          "tool_input": {"command": command},
                          "tool_response": {"exit_code": 0}}),
        check=False, timeout=120)
    assert lost.returncode != 0
    assert not (repo / ".mycelium" / "run" / host / sid / "post-action-protocol-shown.tmp").exists()
    assert PROTOCOL in _run(host, repo, sid, 2)
    assert PROTOCOL not in _run(host, repo, sid, 3)


def _session_start(host: str, repo: Path, sid: str, source: str | None) -> None:
    payload = {"session_id": sid, "hook_event_name": "SessionStart"}
    if source is not None:
        payload["source"] = source
    _hook(host, "mycelium-health.sh", repo, payload)


def _cycle_state(run: Path) -> dict:
    """The open work cycle, which a SessionStart inside it must keep."""
    names = ("mycelium-reminded.tmp", "living-reminder-baseline.json",
             "mycelium-session-activity.tmp", "active-session-log.tmp")
    return {name: (run / name).read_bytes() for name in names if (run / name).exists()}


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("source", ["compact", "resume", "clear"])
def test_lost_context_shows_the_protocol_again_in_the_same_cycle(tmp_path, host, source):
    """Compaction, resume and /clear drop the protocol from the agent's
    context while the cycle stays open: its next run is told again, and the
    cycle itself is unchanged."""
    repo = _repo(tmp_path)
    sid = _sid(host, f"lost-{source}")
    _start(host, repo, sid)
    run = repo / ".mycelium" / "run" / host / sid
    _edit(host, repo, sid, "print('mito ok v2')\n")
    assert PROTOCOL in _run(host, repo, sid, 1)
    marker = run / "post-action-protocol-shown.tmp"
    assert marker.is_file()
    cycle = _cycle_state(run)
    assert "mycelium-reminded.tmp" in cycle

    _session_start(host, repo, sid, source)
    assert not marker.exists()
    assert _cycle_state(run) == cycle

    assert PROTOCOL in _run(host, repo, sid, 2)
    assert PROTOCOL not in _run(host, repo, sid, 3)


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("source", ["startup", "reopen", "mystery", None])
def test_other_session_starts_keep_the_shown_mark(tmp_path, host, source):
    """A startup inside the open cycle (its transaction is still active, so
    it is not a fresh primary session), Mycelium's own reopen, and an
    unknown or missing source leave the mark and the cycle alone."""
    repo = _repo(tmp_path)
    sid = _sid(host, f"keeps-{source}")
    _start(host, repo, sid)
    run = repo / ".mycelium" / "run" / host / sid
    _edit(host, repo, sid, "print('mito ok v2')\n")
    assert PROTOCOL in _run(host, repo, sid, 1)
    cycle = _cycle_state(run)

    _session_start(host, repo, sid, source)
    assert (run / "post-action-protocol-shown.tmp").is_file()
    assert _cycle_state(run) == cycle
    assert PROTOCOL not in _run(host, repo, sid, 2)


@pytest.mark.parametrize("host", ["codex", "claude"])
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("data_tracker_first", [False, True])
def test_shell_writing_notes_does_not_move_baseline_past_them(
    tmp_path, host, later, data_tracker_first
):
    repo = _repo(tmp_path)
    sid = "notes-in-command"
    _start(host, repo, sid)
    _edit(host, repo, sid, "print('changed')\n")
    _run(host, repo, sid, 1)
    (repo / "review.sh").write_text("echo review\n")
    (repo / "notes.sh").write_text("echo 'new evidence' >> .living/learnings.md\n")
    command = "bash review.sh && bash notes.sh"
    payload = {
        "session_id": sid,
        "tool_name": "Bash",
        "tool_use_id": "call-2",
        "tool_input": {"command": command},
    }
    _hook(host, "mycelium-io-observer.sh", repo, {**payload, "hook_event_name": "PreToolUse"})
    # Simulate the wrapper executing: run review.sh && notes.sh
    (repo / ".living" / "learnings.md").write_text(
        (repo / ".living" / "learnings.md").read_text() + "new evidence\n"
    )
    post_payload = {**payload, "hook_event_name": "PostToolUse", "tool_response": {"exit_code": 0}}
    if data_tracker_first:
        _hook(host, "mycelium-data-tracker.sh", repo, post_payload)
        _hook(host, "mycelium-post-action.sh", repo, post_payload)
    else:
        _hook(host, "mycelium-post-action.sh", repo, post_payload)
        _hook(host, "mycelium-data-tracker.sh", repo, post_payload)
    if later:
        _run(host, repo, sid, 3)
    verdict = _stop(host, repo, sid)
    assert (verdict.get("decision") == "block") == later, verdict


@pytest.mark.parametrize("host", ["codex", "claude"])
def test_same_session_overlap_does_not_earn_bundled_note_credit(tmp_path, host):
    repo = _repo(tmp_path)
    sid = "overlap-notes"
    _start(host, repo, sid)
    _edit(host, repo, sid, "print('changed')\n")
    _run(host, repo, sid, 1)
    (repo / "review.sh").write_text("echo review\n")
    command = "bash review.sh"
    p_call = {
        "session_id": sid,
        "tool_name": "Bash",
        "tool_use_id": "call-main",
        "tool_input": {"command": command},
    }
    p_other = {
        "session_id": sid,
        "tool_name": "Bash",
        "tool_use_id": "call-concurrent",
        "tool_input": {"command": "echo concurrent"},
    }
    _hook(host, "mycelium-io-observer.sh", repo, {**p_call, "hook_event_name": "PreToolUse"})
    _hook(host, "mycelium-io-observer.sh", repo, {**p_other, "hook_event_name": "PreToolUse"})
    # Concurrent call writes a note while call-main is open: call-main must NOT skip cycle refresh.
    (repo / ".living" / "learnings.md").write_text(
        (repo / ".living" / "learnings.md").read_text() + "from concurrent call\n"
    )
    post_main = {**p_call, "hook_event_name": "PostToolUse", "tool_response": {"exit_code": 0}}
    _hook(host, "mycelium-post-action.sh", repo, post_main)
    _hook(host, "mycelium-data-tracker.sh", repo, post_main)
    verdict = _stop(host, repo, sid)
    assert verdict.get("decision") == "block", verdict


def test_host_promoted_background_job_cannot_earn_note_credit(tmp_path):
    """Claude promoting a foreground call to background via backgroundTaskId must not earn credit."""
    repo = _repo(tmp_path)
    sid = "bg-promoted"
    _start("claude", repo, sid)
    _edit("claude", repo, sid, "print('changed')\n")
    _run("claude", repo, sid, 1)
    (repo / "review.sh").write_text("echo review\n")
    payload = {
        "session_id": sid,
        "tool_name": "Bash",
        "tool_use_id": "call-bg",
        "tool_input": {"command": "bash review.sh"},
    }
    _hook("claude", "mycelium-io-observer.sh", repo, {**payload, "hook_event_name": "PreToolUse"})
    (repo / ".living" / "learnings.md").write_text(
        (repo / ".living" / "learnings.md").read_text() + "partial note\n"
    )
    # PostToolUse reports backgroundTaskId BEFORE data-tracker updates the journal.
    post_payload = {
        **payload,
        "hook_event_name": "PostToolUse",
        "tool_response": {"backgroundTaskId": "bg-task-1"},
    }
    _hook("claude", "mycelium-post-action.sh", repo, post_payload)
    _hook("claude", "mycelium-data-tracker.sh", repo, post_payload)
    verdict = _stop("claude", repo, sid)
    assert verdict.get("decision") == "block", verdict


def test_custom_state_dir_and_dvc_export_launcher_aliases(tmp_path, monkeypatch):
    """Post-action uses configured MYCELIUM_STATE_DIR for notes-during-bash and recognizes launcher export aliases."""
    repo = _repo(tmp_path)
    (repo / ".living" / "workflow.json").write_text('{"tool": "dvc"}\n')
    (repo / "dvc.yaml").write_text("stages:\n  s:\n    cmd: echo hi\n")
    monkeypatch.setenv("MYCELIUM_STATE_DIR", "custom/state")
    sid = "custom-state-sid"
    _start("claude", repo, sid)
    _edit("claude", repo, sid, "print('changed')\n")
    _run("claude", repo, sid, 1)
    (repo / "review.sh").write_text("echo review\n")
    payload = {
        "session_id": sid,
        "tool_name": "Bash",
        "tool_use_id": "call-custom",
        "tool_input": {"command": "bash review.sh"},
    }
    _hook("claude", "mycelium-io-observer.sh", repo, {**payload, "hook_event_name": "PreToolUse"})
    (repo / ".living" / "learnings.md").write_text(
        (repo / ".living" / "learnings.md").read_text() + "custom-state learning\n"
    )
    post_payload = {**payload, "hook_event_name": "PostToolUse", "tool_response": {"exit_code": 0}}
    _hook("claude", "mycelium-post-action.sh", repo, post_payload)
    _hook("claude", "mycelium-data-tracker.sh", repo, post_payload)
    verdict = _stop("claude", repo, sid)
    assert verdict.get("decision") != "block", verdict

    # Launcher spellings of export_declared_steps suppress the duplicate advisory DVC
    # export reminder, while --help / snakemake / echo mentions still show it.
    import init_repo

    init_repo.write_plugin_root_pointer(repo)
    for cmd, expect_directive in [
        ("dvc repro", True),
        ("dvc repro && python3 .mycelium/helper.py export_declared_steps dvc", False),
        ("dvc repro && python3 .mycelium/helper.py export_declared_steps dvc 2>&1", False),
        ("dvc repro && python3 .mycelium/helper.py export-declared-steps --root . dvc", False),
        ('dvc repro && python3 ".mycelium/helper.py" "export-declared-steps" dvc', False),
        ("dvc repro && python3 .mycelium/helper.py export_declared_steps --help", True),
        ("dvc repro && python3 .mycelium/helper.py export_declared_steps dvc --help", True),
        ("dvc repro && python3 .mycelium/helper.py export_declared_steps snakemake", True),
        ("dvc repro && echo python3 .mycelium/helper.py export_declared_steps dvc", True),
        ("dvc repro && echo export_declared_steps", True),
    ]:
        out = _hook(
            "claude",
            "mycelium-post-action.sh",
            repo,
            {
                "session_id": sid,
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "tool_response": {"exit_code": 0},
            },
        )
        ctx = (
            json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
            if out.stdout.strip()
            else ""
        )
        assert ("DECLARED STEPS:" in ctx) == expect_directive, (cmd, ctx)


def test_subproject_session_bundled_note_recovers_through_shell_hooks(tmp_path):
    """A session started inside a subproject with its own `.living/` recovers a bundled
    Bash note through the real shell hooks (`session-file-baseline.json` wiring)."""
    repo = _repo(tmp_path)
    sub = repo / "subproject"
    (sub / ".living").mkdir(parents=True)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (sub / ".living" / name).write_text(f"# Sub {name}\n", encoding="utf-8")
    (sub / "run.sh").write_text("echo run\n", encoding="utf-8")
    sid = "subproj-hook-sid"
    # SessionStart inside subproject writes session-file-baseline.json with nested_living_roots=["subproject"].
    _hook("claude", "mycelium-health.sh", repo, {"cwd": str(sub), "session_id": sid, "source": "startup"})
    payload = {
        "cwd": str(sub),
        "session_id": sid,
        "tool_name": "Bash",
        "tool_use_id": "call-sub-1",
        "tool_input": {"command": "bash run.sh"},
    }
    _hook("claude", "mycelium-io-observer.sh", repo, {**payload, "hook_event_name": "PreToolUse"})
    (sub / ".living" / "learnings.md").write_text("# Sub learnings\nnew subproject note\n", encoding="utf-8")
    post_payload = {**payload, "hook_event_name": "PostToolUse", "tool_response": {"exit_code": 0}}
    _hook("claude", "mycelium-post-action.sh", repo, post_payload)
    _hook("claude", "mycelium-data-tracker.sh", repo, post_payload)
    stop_out = _hook("claude", "mycelium-stop-check.sh", repo, {"cwd": str(sub), "session_id": sid, "hook_event_name": "Stop"})
    verdict = json.loads(stop_out.stdout) if stop_out.stdout.strip() else {}
    assert verdict.get("decision") != "block", verdict
