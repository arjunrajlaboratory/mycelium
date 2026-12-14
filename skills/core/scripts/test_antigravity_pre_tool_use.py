"""Antigravity PreToolUse: an observation-only I/O pre-snapshot that never touches approvals.

Antigravity requires a `decision` from every PreToolUse hook. `allow` defers to
the next hook or the default policy, so the handler must print exactly
`{"decision": "allow"}` and exit 0 on every path (a crash, a hang, a malformed
payload, an unsupported tool) and nothing else, within a hard time bound.
The observation itself must correlate with the adapter's PostToolUse so the
lineage index gets the same positive proof as on Claude and Codex.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

import antigravity_hooks as ag
import io_observer as io
import lineage_index as li

pytestmark = pytest.mark.platform

HOOKS = ag.PLUGIN / "skills/core/hooks"
WRAPPER = HOOKS / "mycelium-antigravity-pre.sh"
ALLOW = '{"decision": "allow"}\n'
CID = "a0000000-0000-4000-8000-0000000000a1"
IDE_ROOT = (".gemini", "antigravity-ide", "brain")
APP_ROOT = (".gemini", "antigravity", "brain")
USER = {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"}
# The wrapper's hard bound plus generous process and CI scheduling slack.
HARD_BOUND = 2.0 + 1.0


def tree(path):
    if not path.exists():
        return None
    return {item.relative_to(path).as_posix(): (item.read_bytes() if item.is_file() and not item.is_symlink()
                                                 else "link" if item.is_symlink() else "dir")
            for item in sorted(path.rglob("*"))}


def run_wrapper(stdin, *, wrapper=WRAPPER, host=None, env=None, cwd=None):
    args = ["/bin/bash", str(wrapper), sys.executable] + (["--host", host] if host else [])
    started = time.monotonic()
    result = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=30,
                            cwd=cwd or ag.PLUGIN, env=dict(os.environ, **(env or {})))
    return result, time.monotonic() - started


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "research α"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n")
    (repo / "data").mkdir()
    (repo / "data/x.csv").write_text("a\n1\n")
    (repo / "analysis.py").write_text("import csv\nrows = list(csv.reader(open('data/x.csv')))\n"
                                      "open('out.csv', 'w').write('n\\n%d\\n' % len(rows))\n")
    old = 1_700_000_000
    for path in (repo / "data/x.csv", repo / "analysis.py"):
        os.utime(path, (old, old))
    return home, repo


def native(home, repo, parts=IDE_ROOT, cid=CID):
    artifact = home.joinpath(*parts, cid)
    transcript = artifact / ".system_generated/logs/transcript_full.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(json.dumps(USER) + "\n")
    return transcript, {"conversationId": cid, "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": str(artifact), "transcriptPath": str(transcript),
                        "invocationNum": 0, "initialNumSteps": 1}


def append(transcript, **record):
    with transcript.open("a") as stream:
        stream.write(json.dumps(record) + "\n")


def command_call(repo, step, command="python3 analysis.py", app=False):
    args = {"CommandLine": command} if app else {"CommandLine": command, "Cwd": str(repo)}
    return {"stepIdx": step, "toolCall": {"name": "run_command", "args": args}}


# ---- Always allow, on every input class, through the packaged wrapper --------------------------

@pytest.mark.parametrize("stdin", ["", "not json", "[]", "null", '{"toolCall": 7}',
                                   json.dumps({"conversationId": "not-a-uuid"}),
                                   json.dumps({"conversationId": CID, "stepIdx": 1,
                                               "toolCall": {"name": "run_command", "args": {}}})])
def test_malformed_payloads_get_exactly_allow(stdin):
    result, elapsed = run_wrapper(stdin)
    assert (result.returncode, result.stdout) == (0, ALLOW)
    assert json.loads(result.stdout) == {"decision": "allow"}
    assert elapsed < HARD_BOUND


@pytest.mark.parametrize("body", [
    "raise RuntimeError('observer crashed')\n",
    "this is not python\n",
    "import os\nos._exit(3)\n",
    "print('{\"decision\": \"auto_approve\"}')\n",
    "print('{\"decision\": \"deny\"}'); raise SystemExit(2)\n",
    # Ignores the soft deadline entirely: only the wrapper's watchdog ends it.
    "import signal, time\nsignal.signal(signal.SIGALRM, signal.SIG_IGN)\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\ntime.sleep(60)\n",
    None,  # the adapter script is missing
])
def test_wrapper_prints_allow_whatever_the_helper_does(tmp_path, body):
    package = tmp_path / "pkg"
    (package / "skills/core/hooks").mkdir(parents=True)
    (package / "skills/core/scripts").mkdir(parents=True)
    wrapper = package / "skills/core/hooks" / WRAPPER.name
    shutil.copy2(WRAPPER, wrapper)
    if body is not None:
        (package / "skills/core/scripts/antigravity_hooks.py").write_text(body)
    result, elapsed = run_wrapper('{"conversationId": "x"}', wrapper=wrapper, cwd=package)
    assert (result.returncode, result.stdout) == (0, ALLOW)
    assert elapsed < HARD_BOUND


def test_wrapper_allows_when_the_interpreter_is_missing(tmp_path):
    result = subprocess.run(["/bin/bash", str(WRAPPER), str(tmp_path / "no-python")], input="{}",
                            text=True, capture_output=True, timeout=30, cwd=ag.PLUGIN)
    assert (result.returncode, result.stdout) == (0, ALLOW)


def test_python_entry_point_alone_also_prints_only_allow(project):
    home, repo = project
    _, payload = native(home, repo)
    for stdin in ("", "garbage", json.dumps(dict(payload, **command_call(repo, 1)))):
        result = subprocess.run([sys.executable, str(ag.PLUGIN / "skills/core/scripts/antigravity_hooks.py"),
                                 "PreToolUse"], input=stdin, text=True, capture_output=True, timeout=30,
                                env=dict(os.environ, HOME=str(home)))
        assert (result.returncode, result.stdout) == (0, ALLOW)


@pytest.mark.parametrize("fault", ["crash", "slow", "hang", "exit"])
@pytest.mark.parametrize("via", ["file", "env"])
def test_forced_observer_faults_still_allow_within_the_bound(project, fault, via):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    env = {"HOME": str(home)}
    if via == "file":
        (repo / ".mycelium/antigravity-pre-fault").write_text(fault + "\n")
    else:
        env[ag.PRE_FAULT_ENV] = fault
    result, elapsed = run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env=env)
    assert (result.returncode, result.stdout) == (0, ALLOW)
    assert elapsed < HARD_BOUND


def test_unsupported_tools_and_foreign_roots_write_nothing(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    before = tree(repo / ".mycelium")
    for call in ({"name": "view_file", "args": {"AbsolutePath": str(repo / "analysis.py")}},
                 {"name": "write_to_file", "args": {"TargetFile": str(repo / ".living/x.md")}},
                 {"name": "write_to_file", "args": {"TargetFile": "/elsewhere/x.md"}}):
        result, _ = run_wrapper(json.dumps(dict(payload, stepIdx=1, toolCall=call)), env={"HOME": str(home)})
        assert (result.returncode, result.stdout) == (0, ALLOW)
    assert tree(repo / ".mycelium") == before


def test_app_profile_refuses_ide_native_root_and_writes_nothing(project):
    home, repo = project
    _, payload = native(home, repo, parts=IDE_ROOT)
    ag.dispatch("PreInvocation", payload)
    before = tree(repo / ".mycelium")
    result, _ = run_wrapper(json.dumps(dict(payload, **command_call(repo, 1, app=True))),
                            host=ag.APP_HOST, env={"HOME": str(home)})
    assert (result.returncode, result.stdout) == (0, ALLOW)
    assert tree(repo / ".mycelium") == before


def test_no_transaction_and_late_events_take_no_snapshot(project):
    home, repo = project
    transcript, payload = native(home, repo)
    (repo / ".mycelium").mkdir()
    # No PreInvocation yet: no active work cycle, so nothing is observed.
    assert ag.pre_tool_use(dict(payload, **command_call(repo, 1))) == []
    assert not (repo / ".mycelium/io").exists()


def test_pre_snapshot_budget_is_bounded(project, monkeypatch):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    seen = {}
    real_walk = io.walk

    def spy(root, **kw):
        seen.update(kw, lock_wait=io.LOCK_WAIT_SECONDS)
        return real_walk(root, **kw)

    monkeypatch.setattr(io, "walk", spy)
    ag.pre_tool_use(dict(payload, **command_call(repo, 1)), deadline=time.monotonic() + 1.0)
    assert 0 < seen["seconds"] <= 1.0
    assert seen["lock_wait"] <= ag.PRE_LOCK_SECONDS < ag.PRE_TOOL_SECONDS
    assert io.LOCK_WAIT_SECONDS == 2.0  # restored for anything else in this process


# ---- Registration ------------------------------------------------------------------------------

@pytest.mark.parametrize("profile,tools", [
    ("ide", {"run_command", "write_to_file", "replace_file_content", "multi_replace_file_content"}),
    ("app", {"run_command", "write_file", "edit_file"}),
])
def test_package_registers_pre_tool_use_for_commands_and_edits_only(tmp_path, profile, tools):
    sys.path.insert(0, str(ag.PLUGIN / "tools"))
    import antigravity as installer
    files = installer.candidate_files(ag.PLUGIN, Path(sys.executable), profile)
    hooks = json.loads(files["hooks.json"][0])["mycelium"]
    (entry,) = hooks["PreToolUse"]
    assert set(entry["matcher"].split("|")) == tools
    (handler,) = entry["hooks"]
    assert "mycelium-antigravity-pre.sh" in handler["command"]
    assert handler["timeout"] <= 10
    assert files["skills/core/hooks/mycelium-antigravity-pre.sh"][1] & 0o111


# ---- Correlation: Pre + Post produce a positive-proof observation ------------------------------

def run_analysis(repo):
    subprocess.run([sys.executable, "analysis.py"], cwd=repo, check=True)


def index_status(repo, path):
    result = li.query_path(li.load(repo, write=False), path)
    (write,) = result["writes"]
    return write


def test_ide_pre_and_post_produce_an_observed_sole_write(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    result, _ = run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    assert result.stdout == ALLOW
    run_analysis(repo)
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0)
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    session = f"{CID}-turn-0"
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, session))
    assert obs["observation_id"] == f"{ag.HOST}:{ag.observer_call_id(1)}"
    assert obs["status"] == "no-known-overlap", obs
    assert [c["path"] for c in obs["changes"]["created"]] == ["out.csv"]
    write = index_status(repo, "out.csv")
    assert write["attribution"] == "sole"
    assert write["record"]["status"] == "current-in-record", write


def test_ide_async_command_correlates_when_it_completes(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    session = f"{CID}-turn-0"
    assert not io.observations_path(repo / ".mycelium", ag.HOST, session).exists()
    run_analysis(repo)
    transcript.write_text(json.dumps(USER) + "\n" + json.dumps(
        {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE", "exit_code": 0}) + "\n")
    ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2))
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, session))
    assert obs["observation_id"] == f"{ag.HOST}:{ag.observer_call_id(1)}"
    assert [c["path"] for c in obs["changes"]["created"]] == ["out.csv"]


def test_ide_edit_pre_and_post_close_the_interval_with_an_edit_observation(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    target = repo / "notes.txt"
    call = {"stepIdx": 1, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **call)), env={"HOME": str(home)})
    target.write_text("hello\n")
    append(transcript, step_index=1, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **call))
    session = f"{CID}-turn-0"
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, session))
    assert obs["status"] == "edit" and obs["outcome"] == "success"
    assert obs["observation_id"] == f"{ag.HOST}:{ag.observer_call_id(1)}"
    # Its interval is closed: a later command is not marked as overlapping it.
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 2))), env={"HOME": str(home)})
    run_analysis(repo)
    append(transcript, step_index=2, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0)
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 2)))
    command_obs = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, session))[-1]
    assert command_obs["status"] == "no-known-overlap", command_obs


def test_post_without_pre_is_unavailable_not_silent(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    run_analysis(repo)
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0)
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, f"{CID}-turn-0"))
    assert (obs["status"], obs["reason"]) == ("unavailable", "no-pre-snapshot")


def test_denied_call_interval_is_closed_at_stop(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    # Pre ran, but the user denied the call: no PostToolUse ever arrives.
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    session = f"{CID}-turn-0"
    assert list((repo / ".mycelium/io/open").rglob("*"))
    ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""))
    markers = [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]
    assert markers == [], markers
    journal = (repo / ".mycelium/io/calls.ndjson").read_text()
    assert "turn-ended" in journal and session in journal


# ---- App profile: the command is settled from the App's own step record ------------------------

def app_command_call(step, command="python3 analysis.py"):
    return {"stepIdx": step, "toolCall": {"name": "run_command", "args": {
        "CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": "synthetic"}}}


@pytest.fixture
def app_project(project):
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store
    home, repo = project
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    yield home, repo, payload, db, f"{APP_CID}-turn-0"
    db.close()


def test_app_pre_and_post_produce_an_observed_sole_write(app_project):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    call = app_command_call(5)
    result, _ = run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert result.stdout == ALLOW
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(5)}"
    assert obs["status"] == "no-known-overlap", obs
    write = index_status(repo, "out.csv")
    assert write["attribution"] == "sole"
    assert write["record"]["status"] == "current-in-record", write


def test_app_bypass_sandbox_and_notification_timeout_produce_an_observed_sole_write(app_project):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    call = app_command_call(5)
    call["toolCall"]["args"].update({"BypassSandbox": True, "NotificationTimeoutSeconds": 300})
    result, _ = run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert result.stdout == ALLOW
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              args=call["toolCall"]["args"], sandboxed=None))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(5)}"
    assert obs["status"] == "no-known-overlap", obs
    write = index_status(repo, "out.csv")
    assert write["attribution"] == "sole"
    assert write["record"]["status"] == "current-in-record", write


def test_app_unsupported_or_daemon_command_takes_no_snapshot_but_is_journaled_background(app_project):
    home, repo, payload, db, session = app_project
    for step, extra in ((5, {"BypassSandbox": 0}), (6, {"IsDaemon": True}),
                        (7, {"NotificationTimeoutSeconds": 0})):
        call = app_command_call(step)
        call["toolCall"]["args"].update(extra)
        assert ag.pre_tool_use(dict(payload, **call), ag.APP_HOST) == []
    assert not list((repo / ".mycelium/io").rglob("*.snap"))
    pres = [r for r in io._read_lines(repo / ".mycelium/io/calls.ndjson") if r.get("ev") == "pre"]
    assert [(r["call"], r["background"]) for r in pres] == [
        (ag.observer_call_id(5), True), (ag.observer_call_id(6), True), (ag.observer_call_id(7), True)]


def test_app_edit_pre_and_post_record_a_successful_edit(app_project):
    from test_antigravity_app_native import edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    target.write_text("synthetic content")
    db.put(7, edit_payload(str(target), step=7))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert (obs["status"], obs["outcome"]) == ("edit", "success")
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(7)}"
    assert not [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]


# ---- A command that got its PreToolUse and never a PostToolUse -------------------------------------

def app_turn(repo):
    from test_antigravity_app import CID as APP_CID
    state = repo / ".mycelium/antigravity-app" / APP_CID / "native-state.json"
    return json.loads(state.read_text())["turns"]["0"]


def app_stop(payload):
    return ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""),
                       host=ag.APP_HOST)


@pytest.mark.parametrize("status,words", [(6, "native step was cancelled (status 6)"),
                                          (7, "native step failed (status 7)"),
                                          (9, "WAITING (in progress, not observed at Stop) (status 9)")])
def test_app_command_with_a_pre_and_no_post_keeps_the_hosts_reason(app_project, status, words):
    """Live agy: a command sent to the background and killed got a Pre and no Post. Its own
    native row said CANCELED, yet nothing recorded why; Stop now records the host's reason."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    command = "sleep 120"
    ag.pre_tool_use(dict(payload, **app_command_call(5, command)), ag.APP_HOST)
    db.put(5, command_payload(str(repo), step=5, command=command, status=status, completed=False,
                              typed=False, block=False))
    result = app_stop(payload)
    assert "still running" not in json.dumps(result)  # never held as if it might finish
    turn = app_turn(repo)
    reason = turn["unresolved_commands"]["5"]
    assert "the host reported as not done" in reason and words in reason
    assert turn["app_pending"] == {}
    if turn["status"] == "accepted":
        assert turn["unverified_provenance"]["5"] == reason


def _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5):
    """Run a second turn's `echo hi` while step `expected_call` writes out.csv; prove `echo hi`
    sees the overlap and never gets sole / current-in-record attribution for out.csv."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import command_payload
    append(Path(payload["transcriptPath"]), step_index=10, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    turn1 = dict(payload, initialNumSteps=11)
    ag.dispatch("PreInvocation", turn1, host=ag.APP_HOST)
    fg = app_command_call(11, command="echo hi")
    run_wrapper(json.dumps(dict(turn1, **fg)), host=ag.APP_HOST, env={"HOME": str(home)})
    run_analysis(repo)  # step 5 writes out.csv while step 11 runs
    db.put(11, command_payload(str(repo), step=11, command="echo hi", call_id="call-fg-11"))
    ag.dispatch("PostToolUse", dict(turn1, error="", **fg), host=ag.APP_HOST)
    obs = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, f"{APP_CID}-turn-10"))[-1]
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(11)}"
    assert ag.observer_call_id(expected_call) in [o["call"] for o in obs["overlapping"]], obs
    assert_not_sole(repo)


@pytest.mark.parametrize("extra", [{"BypassSandbox": True}, {"NotificationTimeoutSeconds": 300}])
@pytest.mark.parametrize("path_case", ["running", "unresolved-then-running", "missing-row", "partial-row"])
def test_app_unposted_running_command_keeps_interval_open_across_stop(app_project, extra, path_case):
    """P1 regression: a foreground command (BypassSandbox: true or NotificationTimeoutSeconds) whose
    observer interval is still open at Stop must keep that interval open whenever its native row is
    not proven terminal (STATUS_RUNNING, unresolved-at-Post then STATUS_RUNNING, missing row, or
    partial/undecodable row), so a later turn's foreground command cannot steal sole attribution."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    bg = app_command_call(5)
    bg["toolCall"]["args"].update(extra)
    result, elapsed = run_wrapper(json.dumps(dict(payload, **bg)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert (result.stdout, result.returncode) == (ALLOW, 0) and elapsed < HARD_BOUND
    if path_case == "unresolved-then-running":
        # PostToolUse arrives before the native row commits -> step 5 goes into unresolved_commands
        # without closing its observer interval; then the native row commits as STATUS_RUNNING.
        ag.dispatch("PostToolUse", dict(payload, error="", **bg), host=ag.APP_HOST)
        assert "5" in app_turn(repo)["unresolved_commands"]
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  args=bg["toolCall"]["args"], status=2, completed=False, typed=False, block=False))
    elif path_case == "running":
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  args=bg["toolCall"]["args"], status=2, completed=False, typed=False, block=False))
    elif path_case == "partial-row":
        raw = command_payload(str(repo), step=5, command="python3 analysis.py",
                              args=bg["toolCall"]["args"], status=2, completed=False, typed=False, block=False)
        db.put(5, raw[:12], status=2)  # truncated/undecodable RUNNING row
    # path_case == "missing-row": no row written to SQLite yet
    stop_result = app_stop(payload)
    assert "still running" not in json.dumps(stop_result)
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


@pytest.mark.parametrize("extra", [{"BypassSandbox": True}, {"NotificationTimeoutSeconds": 300}])
@pytest.mark.parametrize("row_state", ["running", "missing-row", "partial-row"])
def test_app_open_marker_from_lock_timeout_survives_stop_when_unproven_terminal(app_project, extra, row_state):
    """P1 regression (Path 3): when PreToolUse hits a journal lock timeout it leaves only an
    `io/open/<host>/<session>/` marker (no journal record). Stop must inspect open markers and
    skip `observer_turn_end()` when the step is not proven terminal, so the marker survives and
    prevents later turns from stealing sole attribution."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    bg = app_command_call(5)
    bg["toolCall"]["args"].update(extra)
    # Simulate PreToolUse hitting a journal lock timeout: write only the fallback open marker.
    io.write_open_marker(repo / ".mycelium", ag.APP_HOST, session, ag.observer_call_id(5),
                         tool="Bash", background=False)
    marker = repo / ".mycelium/io/open" / io._safe_component(ag.APP_HOST) / io._safe_component(session) / ag.observer_call_id(5)
    assert marker.is_file()
    if row_state == "running":
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  args=bg["toolCall"]["args"], status=2, completed=False, typed=False, block=False))
    elif row_state == "partial-row":
        db.put(5, b"\x08\x84\x01", status=2)
    stop_result = app_stop(payload)
    assert "still running" not in json.dumps(stop_result)
    assert marker.is_file(), "Stop deleted open marker for unproven-terminal command"
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


def test_app_unidentifiable_open_marker_fails_closed_at_stop(app_project):
    """A corrupt/unidentifiable non-background open marker that turn_end would unlink keeps
    Stop from calling observer_turn_end()."""
    home, repo, payload, db, session = app_project
    marker_dir = repo / ".mycelium/io/open" / io._safe_component(ag.APP_HOST) / io._safe_component(session)
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker = marker_dir / "corrupt-marker"
    marker.write_text("{not valid json", encoding="utf-8")
    app_stop(payload)
    assert marker.is_file()


def test_app_open_marker_same_step_index_in_second_conversation_is_not_self_excluded(app_project):
    """Codex round-3 P1: Antigravity reuses `ag-step-5` across conversations. When Conversation 1
    step 5 leaves only an `io/open/` fallback marker (surviving Stop), Conversation 2 running its
    own step 5 (`ag-step-5`) must NOT self-exclude Conversation 1's marker as its own call."""
    from test_antigravity_app_native import OTHER_CID, Store, command_payload
    home, repo, payload, db, session = app_project
    bg = app_command_call(5)
    bg["toolCall"]["args"].update({"BypassSandbox": True})
    io.write_open_marker(repo / ".mycelium", ag.APP_HOST, session, ag.observer_call_id(5),
                         tool="Bash", background=False)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              args=bg["toolCall"]["args"], status=2, completed=False, typed=False, block=False))
    app_stop(payload)
    # Start a second conversation in the same repo that ALSO runs step 5 (`ag-step-5`).
    _, payload2 = native(home, repo, parts=APP_ROOT, cid=OTHER_CID)
    ag.dispatch("PreInvocation", payload2, host=ag.APP_HOST)
    db2 = Store(home, cid=OTHER_CID)
    try:
        fg = app_command_call(5, command="echo hi")
        run_wrapper(json.dumps(dict(payload2, **fg)), host=ag.APP_HOST, env={"HOME": str(home)})
        run_analysis(repo)  # Conversation 1's step 5 writes out.csv while Conversation 2's step 5 runs
        db2.put(5, command_payload(str(repo), step=5, command="echo hi", cascade=OTHER_CID, call_id="call-c2-5"))
        ag.dispatch("PostToolUse", dict(payload2, error="", **fg), host=ag.APP_HOST)
    finally:
        db2.close()
    obs = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, f"{OTHER_CID}-turn-0"))[-1]
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(5)}"
    assert any(o["call"] == ag.observer_call_id(5) and o["session"] == session for o in obs["overlapping"]), obs
    assert_not_sole(repo)


def test_unjournaled_open_calls_excludes_only_matching_host_session_and_call(tmp_path):
    state = tmp_path / ".mycelium"
    state.mkdir()
    io.write_open_marker(state, "antigravity-app", "sess-1", "ag-step-5", tool="Bash", background=False)
    io.write_open_marker(state, "antigravity-app", "sess-2", "ag-step-5", tool="Bash", background=False)
    io.write_open_marker(state, "antigravity-cli", "sess-1", "ag-step-5", tool="Bash", background=False)
    found = io.unjournaled_open_calls(state, {}, "ag-step-5", own_host="antigravity-app", own_session="sess-1")
    assert {(m["host"], m["session"], m["call"]) for m in found} == {
        ("antigravity-app", "sess-2", "ag-step-5"),
        ("antigravity-cli", "sess-1", "ag-step-5"),
    }


@pytest.mark.parametrize("row_state", ["done", "canceled", "error"])
def test_app_proven_terminal_unposted_command_closes_interval_at_stop(app_project, row_state):
    """A command proven DONE or terminal NotDone (CANCELED/ERROR) still closes cleanly at Stop."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    call = app_command_call(5)
    call["toolCall"]["args"].update({"BypassSandbox": True, "NotificationTimeoutSeconds": 300})
    ag.pre_tool_use(dict(payload, **call), ag.APP_HOST)
    if row_state == "done":
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  args=call["toolCall"]["args"], sandboxed=None))
    else:
        status = 6 if row_state == "canceled" else 7
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  args=call["toolCall"]["args"], status=status,
                                  completed=False, typed=False, block=False))
    app_stop(payload)
    assert "turn-ended" in (repo / ".mycelium/io/calls.ndjson").read_text()
    assert not [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]


@pytest.mark.parametrize("initial_status", [2, 9], ids=["pending-running", "not-done-waiting"])
@pytest.mark.parametrize("replacement_status", [3, 6], ids=["replacement-done", "replacement-canceled"])
def test_app_replacement_call_id_at_same_step_keeps_original_observer_interval_open_across_stop(
    app_project, initial_status, replacement_status
):
    """When step 5 initially binds call_id='call-orig' and its native row is later replaced by
    call_id='call-replacement' (even with DONE or CANCELED status), Stop must remember
    'call-orig' and keep step 5's observer interval open so a later turn cannot steal sole
    attribution while 'call-orig' may still be writing."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    cmd = app_command_call(5)
    result, elapsed = run_wrapper(json.dumps(dict(payload, **cmd)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert (result.stdout, result.returncode) == (ALLOW, 0) and elapsed < HARD_BOUND
    # Original row at step 5 is RUNNING (2) or WAITING (9) with call_id='call-orig'.
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-orig", status=initial_status,
                              completed=False, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd), host=ag.APP_HOST)
    # Row at step 5 is replaced by a different call_id with terminal status (DONE or CANCELED).
    if replacement_status == 3:
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-replacement", status=3))
    else:
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-replacement", status=6,
                                  completed=False, typed=False, block=False))
    stop_result = app_stop(payload)
    assert "still running" not in json.dumps(stop_result)
    turn = app_turn(repo)
    assert "5" in turn["unresolved_commands"]
    assert turn["app_pending"] == {}
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


def test_app_unjournaled_marker_turn_end_still_overlaps_concurrent_conversation(app_project):
    """End-to-end: Conversation 1 step 5 left only a fallback io/open marker (Pre hit lock
    timeout), Conversation 2 starts step 5 while Conversation 1 is open, and Conversation 1
    finishes DONE and runs Stop BEFORE Conversation 2 finishes. Conversation 2 must still see
    Conversation 1 as overlapping, while a later step 6 starting after Conversation 1's Stop
    does not overlap it."""
    from test_antigravity_app_native import OTHER_CID, Store, command_payload
    home, repo, payload, db, session = app_project
    # Conversation 1 step 5: simulate Pre hitting journal lock timeout (fallback marker only).
    io.write_open_marker(repo / ".mycelium", ag.APP_HOST, session, ag.observer_call_id(5),
                         tool="Bash", background=False)
    # Conversation 2 starts its own step 5 while Conversation 1 step 5 is open.
    _, payload2 = native(home, repo, parts=APP_ROOT, cid=OTHER_CID)
    ag.dispatch("PreInvocation", payload2, host=ag.APP_HOST)
    db2 = Store(home, cid=OTHER_CID)
    try:
        fg5 = app_command_call(5, command="echo hi")
        run_wrapper(json.dumps(dict(payload2, **fg5)), host=ag.APP_HOST, env={"HOME": str(home)})
        # Conversation 1 writes out.csv, commits DONE, and finishes Stop BEFORE Conversation 2 posts.
        run_analysis(repo)
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py", call_id="call-c1-5"))
        app_stop(payload)
        # Conversation 2 finishes step 5: MUST see Conversation 1's ag-step-5 as overlapping.
        db2.put(5, command_payload(str(repo), step=5, command="echo hi", cascade=OTHER_CID, call_id="call-c2-5"))
        ag.dispatch("PostToolUse", dict(payload2, error="", **fg5), host=ag.APP_HOST)
        obs5 = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, f"{OTHER_CID}-turn-0"))[-1]
        assert obs5["status"] == "overlap"
        assert any(o["call"] == ag.observer_call_id(5) and o["session"] == session
                   for o in obs5["overlapping"]), obs5
        assert_not_sole(repo)
        # Conversation 2 runs a LATER step 6 strictly AFTER Conversation 1's Stop: no overlap.
        fg6 = app_command_call(6, command="echo later")
        run_wrapper(json.dumps(dict(payload2, **fg6)), host=ag.APP_HOST, env={"HOME": str(home)})
        (repo / "later.csv").write_text("from step 6\n")
        db2.put(6, command_payload(str(repo), step=6, command="echo later", cascade=OTHER_CID, call_id="call-c2-6"))
        ag.dispatch("PostToolUse", dict(payload2, error="", **fg6), host=ag.APP_HOST)
        obs6 = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, f"{OTHER_CID}-turn-0"))[-1]
        assert obs6["status"] == "no-known-overlap" and obs6["overlapping"] == [], obs6
        write6 = index_status(repo, "later.csv")
        assert (write6["attribution"], write6["record"]["status"]) == ("sole", "current-in-record"), write6
    finally:
        db2.close()


@pytest.mark.parametrize("initial_status", [2, 9], ids=["running", "waiting"])
def test_app_blocked_stop_persists_unposted_call_id_against_later_replacement(
    app_project, initial_status
):
    """P1 #1: an unposted step 5 observed at Stop #1 (which blocks on another pending step 6)
    must persist its validated call_id into app_command_calls before Stop #1 returns, so if
    step 5's row is replaced by DONE under another call_id before Stop #2, Stop #2 still keeps
    step 5's observer interval open."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    # Step 5: PreToolUse only (no PostToolUse), native row RUNNING or WAITING with call-orig-5.
    cmd5 = app_command_call(5)
    result, elapsed = run_wrapper(json.dumps(dict(payload, **cmd5)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert (result.stdout, result.returncode) == (ALLOW, 0) and elapsed < HARD_BOUND
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-orig-5", status=initial_status,
                              completed=False, typed=False, block=False))
    # Step 6: pending RUNNING command that makes Stop #1 block.
    cmd6 = app_command_call(6, command="echo wait")
    run_wrapper(json.dumps(dict(payload, **cmd6)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(6, command_payload(str(repo), step=6, command="echo wait",
                              call_id="call-step-6", status=2,
                              completed=False, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd6), host=ag.APP_HOST)
    # Stop #1 blocks on step 6, and must persist step 5's call-orig-5.
    blocked = app_stop(payload)
    assert blocked.get("decision") == "continue"
    assert app_turn(repo).get("app_command_calls", {}).get("5") == "call-orig-5"
    # Step 6 finishes normally; step 5 is replaced by DONE under call-replacement-5.
    db.put(6, command_payload(str(repo), step=6, command="echo wait", call_id="call-step-6"))
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-replacement-5", status=3))
    stop2 = ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL",
                                     error="", executionNum=1), host=ag.APP_HOST)
    assert "still running" not in json.dumps(stop2)
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


def test_app_replayed_post_after_early_unresolved_persists_call_id_against_replacement(app_project):
    """P1 #2a: Post arrives before SQLite commits step 5 (marking it unresolved), then a
    replayed Post sees RUNNING call-orig-5. Even though step 5 stays unresolved, its call_id
    must be recorded so a replacement DONE row cannot close step 5's interval at Stop."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    cmd = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **cmd)), host=ag.APP_HOST, env={"HOME": str(home)})
    # First Post before row exists -> unresolved without call_id.
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd), host=ag.APP_HOST)
    assert "5" in app_turn(repo)["unresolved_commands"]
    # SQLite commits RUNNING call-orig-5, and Post is replayed.
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-orig-5", status=2,
                              completed=False, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd), host=ag.APP_HOST)
    assert app_turn(repo).get("app_command_calls", {}).get("5") == "call-orig-5"
    # Row is replaced by DONE call-replacement-5 before Stop.
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-replacement-5", status=3))
    app_stop(payload)
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


@pytest.mark.parametrize("flag", [{"timed_out": True}, {"unknown": True}], ids=["timed-out", "unknown-exit"])
def test_app_timed_out_post_persists_call_id_against_replacement(app_project, flag):
    """P1 #2b: Post decodes a timed_out/unknown_exit row (Unverified for execution provenance)
    and must still preserve its validated call_id against a later replacement DONE row."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    cmd = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **cmd)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-orig-5", **flag))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd), host=ag.APP_HOST)
    assert "5" in app_turn(repo)["unresolved_commands"]
    assert app_turn(repo).get("app_command_calls", {}).get("5") == "call-orig-5"
    # Replacement row is a clean DONE under call-replacement-5.
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-replacement-5", status=3))
    app_stop(payload)
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


def test_app_multi_root_stop_shares_original_call_id_across_roots(project, tmp_path):
    """P1 #3a: when Pre opens step 5 in two mounted roots and only root 1 recorded call-orig-5,
    a replacement DONE call-replacement-5 at Stop must keep step 5's observer interval open in
    BOTH roots."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store, command_payload
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    try:
        cmd = app_command_call(5)
        ag.pre_tool_use(dict(payload, **cmd), ag.APP_HOST)
        # Simulate RUNNING call-orig-5 Post reaching only root 1 (repo), not root 2 (second).
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-orig-5", status=2,
                                  completed=False, typed=False, block=False))
        single_root_payload = dict(payload, workspacePaths=[str(repo)])
        ag.dispatch("PostToolUse", dict(single_root_payload, error="", **cmd), host=ag.APP_HOST)
        # Replacement DONE call-replacement-5 lands before multi-root Stop.
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-replacement-5", status=3))
        append(transcript, step_index=5, source="MODEL", type="GENERIC", status="DONE")
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    finally:
        db.close()
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    assert "turn-ended" not in (second / ".mycelium/io/calls.ndjson").read_text()


def test_app_multi_root_stop_conflicting_call_ids_fails_closed_in_both_roots(project, tmp_path):
    """P1 #3b: if two mounted roots recorded conflicting call_ids for the same step, Stop
    must fail closed and keep the observer interval open in BOTH roots even when the store row
    matches one root's call_id."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store, command_payload
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    try:
        cmd = app_command_call(5)
        ag.pre_tool_use(dict(payload, **cmd), ag.APP_HOST)
        # Seed conflicting call_ids in the two roots' native-state.json files.
        for r, cid_val in ((repo, "call-root-1"), (second, "call-root-2")):
            sp = r / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json"
            st = json.loads(sp.read_text())
            st["turns"]["0"].setdefault("app_command_calls", {})["5"] = cid_val
            sp.write_text(json.dumps(st))
        # Store row is DONE matching root 1 only.
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-root-1", status=3))
        append(transcript, step_index=5, source="MODEL", type="GENERIC", status="DONE")
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    finally:
        db.close()
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    assert "turn-ended" not in (second / ".mycelium/io/calls.ndjson").read_text()


def test_app_delayed_post_with_replacement_call_id_after_blocked_stop_refuses_tracker_and_keeps_interval_open(
    app_project,
):
    """Round 2 P1 #1: Stop #1 (blocked on step 6) records step 5's original call-orig-5 in
    app_command_calls. A delayed PostToolUse for step 5 arriving after SQLite replaced step 5
    with DONE call-replacement-5 must see call != bound, refuse to dispatch the data tracker
    (so no normal `post` closes ag-step-5), mark step 5 unresolved, and keep step 5's observer
    interval open across Stop #2."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    cmd5 = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **cmd5)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-orig-5", status=2,
                              completed=False, typed=False, block=False))
    cmd6 = app_command_call(6, command="echo wait")
    run_wrapper(json.dumps(dict(payload, **cmd6)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(6, command_payload(str(repo), step=6, command="echo wait",
                              call_id="call-step-6", status=2,
                              completed=False, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd6), host=ag.APP_HOST)
    blocked = app_stop(payload)
    assert blocked.get("decision") == "continue"
    assert app_turn(repo).get("app_command_calls", {}).get("5") == "call-orig-5"
    # Step 5 is replaced by DONE call-replacement-5, then a delayed PostToolUse arrives for step 5.
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-replacement-5", status=3))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd5), host=ag.APP_HOST)
    turn = app_turn(repo)
    assert "5" in turn["unresolved_commands"]
    assert "5:mycelium-data-tracker.sh" not in turn["actions"]
    assert "5" not in turn["app_bindings"]
    # Step 6 completes and Stop #2 runs: step 5 must stay open (no post, no turn-ended).
    db.put(6, command_payload(str(repo), step=6, command="echo wait", call_id="call-step-6"))
    ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL",
                             error="", executionNum=1), host=ag.APP_HOST)
    events5 = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
               if r.get("call") == ag.observer_call_id(5)]
    assert events5 == ["pre"], events5
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


def test_app_multi_root_conflicting_pending_call_ids_never_settle_or_close_at_stop(project, tmp_path):
    """Round 2 P1 #2: if root 1 holds app_pending['5'] with call-root-1 and root 2 holds
    app_pending['5'] with call-root-2, and SQLite now holds DONE call-root-2, Stop must detect
    the cross-root conflict BEFORE settling pending commands so NEITHER root dispatches a normal
    `post` or closes step 5 with `turn-ended`."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store, command_payload
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    try:
        cmd = app_command_call(5)
        ag.pre_tool_use(dict(payload, **cmd), ag.APP_HOST)
        # Root 1 saw RUNNING call-root-1; root 2 saw RUNNING call-root-2.
        for r, cid_val in ((repo, "call-root-1"), (second, "call-root-2")):
            sp = r / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json"
            st = json.loads(sp.read_text())
            st["turns"]["0"]["app_pending"]["5"] = {"command": "python3 analysis.py", "call_id": cid_val}
            st["turns"]["0"]["app_command_calls"]["5"] = cid_val
            sp.write_text(json.dumps(st))
        # SQLite holds DONE matching root 2's call_id, running in `second`.
        db.put(5, command_payload(str(second), step=5, command="python3 analysis.py",
                                  call_id="call-root-2", status=3))
        append(transcript, step_index=5, source="MODEL", type="GENERIC", status="DONE")
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    finally:
        db.close()
    for r in (repo, second):
        events = [rec["ev"] for rec in io._read_lines(r / ".mycelium/io/calls.ndjson")
                  if rec.get("call") == ag.observer_call_id(5)]
        assert events == ["pre"], (r, events)
        st = json.loads((r / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json").read_text())
        assert "5" in st["turns"]["0"]["unresolved_commands"]
        assert "5:mycelium-data-tracker.sh" not in st["turns"]["0"]["actions"]


def test_app_error_bearing_run_command_post_persists_call_id_against_replacement(app_project):
    """Round 2 P1 #3: an error-bearing run_command PostToolUse (e.g. error='timed out') must
    still extract and persist the existing native call_id before saving unresolved, so a later
    replacement DONE call_id cannot close step 5's observer interval at Stop."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    cmd = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **cmd)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-orig-5", status=2,
                              completed=False, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="timed out", **cmd), host=ag.APP_HOST)
    turn = app_turn(repo)
    assert "5" in turn["unresolved_commands"]
    assert turn.get("app_command_calls", {}).get("5") == "call-orig-5"
    # Row is replaced by DONE call-replacement-5 before Stop.
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                              call_id="call-replacement-5", status=3))
    app_stop(payload)
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text()
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=5)


def test_app_reused_call_id_marks_step_conflicted_against_later_replacement(app_project):
    """Round 2 P2 #4: when step 6 observes a reused call_id (already bound at step 5), step 6
    must be recorded as conflicted so a later replacement DONE row with a fresh call_id at
    step 6 still cannot close step 6's observer interval at Stop."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    # Step 5 settles normally with call-shared-5.
    cmd5 = app_command_call(5, command="echo first")
    run_wrapper(json.dumps(dict(payload, **cmd5)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(5, command_payload(str(repo), step=5, command="echo first", call_id="call-shared-5"))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd5), host=ag.APP_HOST)
    assert app_turn(repo)["app_bindings"].get("5") == "call-shared-5"
    # Step 6 opens its observer interval, and PostToolUse sees the reused call-shared-5.
    cmd6 = app_command_call(6, command="python3 analysis.py")
    run_wrapper(json.dumps(dict(payload, **cmd6)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(6, command_payload(str(repo), step=6, command="python3 analysis.py", call_id="call-shared-5"))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd6), host=ag.APP_HOST)
    assert "6" in app_turn(repo)["unresolved_commands"]
    # Later, step 6's row is replaced by a fresh DONE call-fresh-6 before Stop.
    db.put(6, command_payload(str(repo), step=6, command="python3 analysis.py", call_id="call-fresh-6"))
    app_stop(payload)
    events6 = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
               if r.get("call") == ag.observer_call_id(6)]
    assert events6 == ["pre"], events6
    _assert_turn1_overlap_prevents_sole(home, repo, payload, db, expected_call=6)


def test_app_multi_root_delayed_post_sees_cross_root_binding_and_refuses_replacement(project, tmp_path):
    """Round 3 P1: step 5 opens in roots A & B, RUNNING call-orig-5 Post reaches only root A,
    SQLite replaces step 5 with DONE call-replacement-5 (cwd in root B), and a delayed Post
    reaches both roots. Cross-root reconciliation on PostToolUse must make root B see
    call-orig-5, refuse tracker dispatch, and keep step 5's observer interval open."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store, command_payload
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    try:
        cmd = app_command_call(5)
        ag.pre_tool_use(dict(payload, **cmd), ag.APP_HOST)
        # RUNNING call-orig-5 Post reaches only root A (`repo`).
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-orig-5", status=2,
                                  completed=False, typed=False, block=False))
        only_a = dict(payload, workspacePaths=[str(repo)])
        ag.dispatch("PostToolUse", dict(only_a, error="", **cmd), host=ag.APP_HOST)
        # SQLite replaces step 5 with DONE call-replacement-5 running in root B (`second`).
        db.put(5, command_payload(str(second), step=5, command="python3 analysis.py",
                                  call_id="call-replacement-5", status=3))
        # Delayed PostToolUse reaches both roots (with root B first or second).
        ag.dispatch("PostToolUse", dict(payload, error="", **cmd), host=ag.APP_HOST)
        # Verify root B refused tracker dispatch and kept interval open.
        st_b = json.loads((second / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json").read_text())
        assert "5" in st_b["turns"]["0"]["unresolved_commands"]
        assert "5:mycelium-data-tracker.sh" not in st_b["turns"]["0"]["actions"]
        assert st_b["turns"]["0"].get("app_command_calls", {}).get("5") == "call-orig-5"
        append(transcript, step_index=5, source="MODEL", type="GENERIC", status="DONE")
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    finally:
        db.close()
    for r in (repo, second):
        events = [rec["ev"] for rec in io._read_lines(r / ".mycelium/io/calls.ndjson")
                  if rec.get("call") == ag.observer_call_id(5)]
        assert events == ["pre"], (r, events)


def test_app_reused_call_id_from_pending_step_refuses_tracker_and_marks_conflict(app_project):
    """Round 3 P2: step 5 is RUNNING in app_pending/app_command_calls with call-shared-5
    (not yet in app_bindings). Step 6 receives DONE with the same call-shared-5: is_call_reused
    must detect reuse against pending/observed calls, refuse tracker dispatch, and mark step 6
    conflicted so a later replacement DONE call-fresh-6 cannot close step 6 at Stop."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    cmd5 = app_command_call(5, command="echo first")
    run_wrapper(json.dumps(dict(payload, **cmd5)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(5, command_payload(str(repo), step=5, command="echo first", call_id="call-shared-5",
                              status=2, completed=False, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd5), host=ag.APP_HOST)
    assert app_turn(repo)["app_pending"]["5"]["call_id"] == "call-shared-5"
    assert "5" not in app_turn(repo)["app_bindings"]
    # Step 6 opens and PostToolUse sees DONE with the SAME call-shared-5.
    cmd6 = app_command_call(6, command="python3 analysis.py")
    run_wrapper(json.dumps(dict(payload, **cmd6)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(6, command_payload(str(repo), step=6, command="python3 analysis.py", call_id="call-shared-5"))
    ag.dispatch("PostToolUse", dict(payload, error="", **cmd6), host=ag.APP_HOST)
    turn = app_turn(repo)
    assert "6" in turn["unresolved_commands"]
    assert "6:mycelium-data-tracker.sh" not in turn["actions"]
    assert "6" in turn.get("app_command_conflicts", [])
    # Step 5 finishes normally; step 6 is replaced with DONE call-fresh-6 before Stop.
    db.put(5, command_payload(str(repo), step=5, command="echo first", call_id="call-shared-5"))
    db.put(6, command_payload(str(repo), step=6, command="python3 analysis.py", call_id="call-fresh-6"))
    app_stop(payload)
    events6 = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
               if r.get("call") == ag.observer_call_id(6)]
    assert events6 == ["pre"], events6


def test_app_multi_root_error_post_persists_cross_root_bound_when_store_unreadable(project, tmp_path):
    """Round 4 #1: root A recorded call-orig-5; an error-bearing PostToolUse reaches both
    roots while SQLite is missing/unreadable. Root B must still persist call-orig-5 from
    cross-root shared_command_calls into its own native-state.json."""
    from test_antigravity_app import CID as APP_CID
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    _, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    # Seed call-orig-5 in root A only; no SQLite store exists on disk.
    sp_a = repo / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json"
    st_a = json.loads(sp_a.read_text())
    st_a["turns"]["0"]["app_command_calls"]["5"] = "call-orig-5"
    sp_a.write_text(json.dumps(st_a))
    cmd = app_command_call(5)
    ag.dispatch("PostToolUse", dict(payload, error="timed out", **cmd), host=ag.APP_HOST)
    st_b = json.loads((second / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json").read_text())
    assert st_b["turns"]["0"].get("app_command_calls", {}).get("5") == "call-orig-5"


def test_app_multi_root_stop_reuses_unposted_snapshot_cache_after_discovering_call_id(
    project, tmp_path, monkeypatch
):
    """Round 4 #3: when root 1 looks up unposted step 5 with expected_call=None and discovers
    call-orig-5, root 2 in the same Stop dispatch must hit the evidence cache under
    ('unposted', 5, 'call-orig-5') instead of taking a second SQLite store snapshot."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store, command_payload
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    try:
        cmd = app_command_call(5)
        ag.pre_tool_use(dict(payload, **cmd), ag.APP_HOST)
        db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py",
                                  call_id="call-orig-5", status=6,
                                  completed=False, typed=False, block=False))
        snapshots = count_snapshots(monkeypatch)
        cancelled_stop(payload)
        assert len(snapshots) == 1, f"expected 1 store snapshot across 2 roots, got {len(snapshots)}"
    finally:
        db.close()
    for r in (repo, second):
        st = json.loads((r / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json").read_text())
        assert st["turns"]["0"].get("app_command_calls", {}).get("5") == "call-orig-5"


def test_app_bypass_sandbox_command_with_pre_and_no_post_keeps_hosts_reason(app_project):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    call = app_command_call(5, "sleep 120")
    call["toolCall"]["args"].update({"BypassSandbox": True, "NotificationTimeoutSeconds": 300})
    ag.pre_tool_use(dict(payload, **call), ag.APP_HOST)
    db.put(5, command_payload(str(repo), step=5, command="sleep 120", args=call["toolCall"]["args"],
                              status=6, completed=False, typed=False, block=False))
    result = app_stop(payload)
    assert "still running" not in json.dumps(result)
    turn = app_turn(repo)
    reason = turn["unresolved_commands"]["5"]
    assert "the host reported as not done" in reason and "native step was cancelled (status 6)" in reason


@pytest.mark.parametrize("case", ["running", "done", "another-tool", "daemon", "bad-timeout", "no-row"])
def test_app_command_with_a_pre_and_no_post_records_nothing_without_a_definite_host_status(app_project, case):
    """RUNNING may be a background job (Stop never waits on it); DONE, another tool's row, a row
    whose own command is unsupported, or no row at all say nothing about why no Post came."""
    from test_antigravity_app_native import command_payload, edit_payload
    home, repo, payload, db, session = app_project
    ag.pre_tool_use(dict(payload, **app_command_call(5)), ag.APP_HOST)
    row = {"running": lambda: command_payload(str(repo), step=5, status=2, completed=False, typed=False,
                                              block=False),
           "done": lambda: command_payload(str(repo), step=5),
           "another-tool": lambda: edit_payload(str(repo / "a.md"), step=5, name="read_file", status=6),
           "daemon": lambda: command_payload(str(repo), step=5, status=6, typed=False, block=False, args={
               "CommandLine": "python3 analysis.py", "IsDaemon": True}),
           "bad-timeout": lambda: command_payload(str(repo), step=5, status=6, typed=False, block=False, args={
               "CommandLine": "python3 analysis.py", "NotificationTimeoutSeconds": 0}),
           "no-row": None}[case]
    if row:
        db.put(5, row())
    result = app_stop(payload)
    assert "still running" not in json.dumps(result)
    turn = app_turn(repo)
    assert "5" not in turn["unresolved_commands"] and turn["app_pending"] == {}


def test_app_command_settled_at_its_post_is_not_recorded_again_at_stop(app_project):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    call = app_command_call(5)
    ag.pre_tool_use(dict(payload, **call), ag.APP_HOST)
    db.put(5, command_payload(str(repo), step=5, status=7, typed=False, block=False))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    first = app_turn(repo)["unresolved_commands"]["5"]
    app_stop(payload)
    assert app_turn(repo)["unresolved_commands"] == {"5": first}


def cancelled_stop(payload):
    return ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="CANCELLED", error=""),
                       host=ag.APP_HOST)


def count_snapshots(monkeypatch):
    calls = []
    real = ag.app_store._snapshot

    def counted(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(ag.app_store, "_snapshot", counted)
    return calls


def put_unposted_commands(payload, db, repo, steps):
    from test_antigravity_app_native import command_payload
    for step in steps:
        command = f"sleep {step}"
        ag.pre_tool_use(dict(payload, **app_command_call(step, command)), ag.APP_HOST)
        db.put(step, command_payload(str(repo), step=step, command=command, status=6, completed=False,
                                     typed=False, block=False, call_id=f"call-synthetic-{step}"))


def test_many_commands_with_a_pre_and_no_post_are_read_from_one_store_snapshot(app_project, monkeypatch):
    """Each lookup copied the whole native store and WAL again (up to 512 MiB a copy)."""
    home, repo, payload, db, session = app_project
    steps = range(5, 13)
    put_unposted_commands(payload, db, repo, steps)
    snapshots = count_snapshots(monkeypatch)
    cancelled_stop(payload)  # no edit recovery follows a cancelled Stop: only the lookups snapshot
    assert len(snapshots) == 1
    unresolved = app_turn(repo)["unresolved_commands"]
    assert sorted(unresolved, key=int) == [str(step) for step in steps]
    assert all("native step was cancelled (status 6)" in reason for reason in unresolved.values())


def test_commands_with_a_pre_and_no_post_are_not_read_without_time_for_finalization(app_project, monkeypatch):
    """The lookups ran before edit recovery and ignored the shared Stop deadline. Without time for
    the edit scan, a recovery batch and finalization after them, they are skipped and each step
    keeps its generic record."""
    home, repo, payload, db, session = app_project
    put_unposted_commands(payload, db, repo, range(5, 9))
    monkeypatch.setattr(ag, "APP_STOP_BUDGET_SECONDS", ag.APP_FINALIZE_RESERVE_SECONDS
                        + ag.app_store.SCAN_SECONDS + ag.APP_RECOVERY_BATCH_MIN_SECONDS)
    snapshots = count_snapshots(monkeypatch)
    cancelled_stop(payload)
    assert snapshots == []
    assert app_turn(repo)["unresolved_commands"] == {}


def test_unposted_lookup_gives_up_at_its_deadline(app_project, monkeypatch):
    home, repo, payload, db, session = app_project
    put_unposted_commands(payload, db, repo, [5])
    snapshots = count_snapshots(monkeypatch)
    assert ag.app_store.unposted_command_statuses(ag.identity(payload), [5], root=ag.app_store.STORE_ROOT,
                                                  deadline=time.monotonic() - 1) == {}
    assert snapshots == []
    found = ag.app_store.unposted_command_statuses(ag.identity(payload), [5], root=ag.app_store.STORE_ROOT,
                                                   deadline=time.monotonic() + 30)
    assert list(found) == [5] and len(snapshots) == 1


def count_payload_bytes(monkeypatch):
    """Payload bytes the store queries hand back to Python, however they are fetched."""
    read = []
    real = ag.app_store._session

    def blob_bytes(row):
        n = sum(len(v) for v in row if isinstance(v, (bytes, bytearray)))
        read.append(n)
        return row

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def __iter__(self):
            return (blob_bytes(row) for row in self.cursor)

        def fetchall(self):
            return [blob_bytes(row) for row in self.cursor.fetchall()]

        def fetchmany(self, *args):
            return [blob_bytes(row) for row in self.cursor.fetchmany(*args)]

        def fetchone(self):
            row = self.cursor.fetchone()
            return row if row is None else blob_bytes(row)

    class Connection:
        def __init__(self, connection):
            self.connection = connection

        def execute(self, *args):
            return Cursor(self.connection.execute(*args))

        def __getattr__(self, name):
            return getattr(self.connection, name)

    monkeypatch.setattr(ag.app_store, "_session", lambda cid, work, root=None, deadline=None: real(
        cid, lambda connection: work(Connection(connection)), root, deadline))
    return read


def test_unposted_lookup_rejects_a_duplicated_step_without_reading_its_payloads(app_project, monkeypatch):
    """The batch query fetched every row at each index: duplicates loaded all their payloads."""
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    put_unposted_commands(payload, db, repo, [6])
    copy = command_payload(str(repo), step=5, command="sleep 5", status=6, completed=False, typed=False,
                           block=False)
    for _ in range(20):
        db.add(5, copy, status=6)
    read = count_payload_bytes(monkeypatch)
    found = ag.app_store.unposted_command_statuses(ag.identity(payload), [5, 6], root=ag.app_store.STORE_ROOT)
    assert list(found) == [6]
    assert sum(read) < 2 * len(copy)  # step 6's payload only, never step 5's copies


def test_unposted_lookup_stops_at_its_byte_bound(app_project, monkeypatch):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    put_unposted_commands(payload, db, repo, range(5, 11))
    size = len(command_payload(str(repo), step=5, command="sleep 5", status=6, completed=False, typed=False,
                               block=False))
    monkeypatch.setattr(ag.app_store, "MAX_UNPOSTED_BYTES", 2 * size + size // 2)
    read = count_payload_bytes(monkeypatch)
    found = ag.app_store.unposted_command_statuses(ag.identity(payload), range(5, 11), root=ag.app_store.STORE_ROOT)
    assert sorted(found) == [5, 6]
    assert sum(read) <= ag.app_store.MAX_UNPOSTED_BYTES


def test_unposted_lookup_stops_decoding_at_its_deadline(app_project, monkeypatch):
    home, repo, payload, db, session = app_project
    put_unposted_commands(payload, db, repo, range(5, 9))
    decoded = []
    real = ag.app_store._decode_tool

    def slow(*args, **kwargs):
        decoded.append(args[1])
        if len(decoded) == 1:
            time.sleep(1.2)
        return real(*args, **kwargs)

    monkeypatch.setattr(ag.app_store, "_decode_tool", slow)
    found = ag.app_store.unposted_command_statuses(ag.identity(payload), range(5, 9), root=ag.app_store.STORE_ROOT,
                                                   deadline=time.monotonic() + 1.0)
    assert decoded == [5] and list(found) == [5]


def test_a_cancelled_stop_records_the_hosts_reason_for_an_interrupted_command(app_project):
    """The App or agy interrupts a command before its Post and reports a fully idle CANCELLED
    Stop. The turn stays incomplete (not finalized), but the host's reason reaches unverified
    provenance and the session log, as the CHANGELOG says."""
    home, repo, payload, db, session = app_project
    put_unposted_commands(payload, db, repo, [5])
    result = cancelled_stop(payload)
    assert "decision" not in result
    turn = app_turn(repo)
    assert turn["status"] == "incomplete"
    reason = turn["unresolved_commands"]["5"]
    assert "the host reported as not done" in reason
    assert turn["unverified_provenance"] == {"5": reason}
    marker = repo / ".mycelium/run" / ag.APP_HOST / session / "active-session-log.tmp"
    log = Path(marker.read_text().splitlines()[0]).read_text()
    assert log.count("Unverified command provenance") == 1 and f"- Step 5: {reason}\n" in log
    cancelled_stop(payload)  # recorded once
    assert Path(marker.read_text().splitlines()[0]).read_text().count("Unverified command provenance") == 1


@pytest.mark.parametrize("profile", ["ide", "app"])
def test_installed_package_doctors_and_its_pre_command_answers_allow(tmp_path, profile):
    sys.path.insert(0, str(ag.PLUGIN / "tools"))
    import antigravity as installer
    workspace = tmp_path / "ws"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    target = workspace / ".agents/plugins/mycelium"
    installer.install(target, python=Path(sys.executable), profile=profile)
    assert installer.doctor(target, profile=profile)["ok"]
    (entry,) = json.loads((target / "hooks.json").read_text())["mycelium"]["PreToolUse"]
    command = entry["hooks"][0]["command"]
    for stdin in ("", "{}", "garbage"):
        started = time.monotonic()
        result = subprocess.run(command, shell=True, cwd=target, input=stdin, text=True,
                                capture_output=True, timeout=30)
        assert (result.returncode, result.stdout) == (0, ALLOW)
        assert time.monotonic() - started < HARD_BOUND
    # Running the hook leaves the package byte-identical (no __pycache__ drift breaks doctor).
    assert installer.doctor(target, profile=profile)["ok"]


# ---- A call the Pre does not snapshot but that can still run stays visible ---------------------

def assert_not_sole(repo, path="out.csv"):
    """The write happened while an unobserved call may have been running: never sole/current."""
    write = index_status(repo, path)
    assert not (write["attribution"] == "sole" and write["record"]["status"] == "current-in-record"), write
    return write


@pytest.mark.parametrize("extra", [{"IsDaemon": True}, {"BypassSandbox": 0}, {"UnknownArg": 1}])
def test_app_unobserved_command_writes_are_not_credited_to_the_next_call(app_project, extra):
    # Review of #173: a daemon (or sandbox-bypassing) command left no interval, so its later
    # write was credited, sole and current-in-record, to the next foreground call.
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    daemon = app_command_call(5)
    daemon["toolCall"]["args"].update(extra)
    result, elapsed = run_wrapper(json.dumps(dict(payload, **daemon)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert (result.stdout, result.returncode) == (ALLOW, 0) and elapsed < HARD_BOUND
    ag.dispatch("PostToolUse", dict(payload, error="", **daemon), host=ag.APP_HOST)
    foreground = app_command_call(6, command="echo hi")
    run_wrapper(json.dumps(dict(payload, **foreground)), host=ag.APP_HOST, env={"HOME": str(home)})
    run_analysis(repo)  # the daemon writes out.csv while step 6 runs
    db.put(6, command_payload(str(repo), step=6, command="echo hi"))
    ag.dispatch("PostToolUse", dict(payload, error="", **foreground), host=ag.APP_HOST)
    obs = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))[-1]
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(6)}"
    assert [o["call"] for o in obs["overlapping"]] == [ag.observer_call_id(5)], obs
    assert_not_sole(repo)
    # Turn end never claims a possibly still-running unobserved call has finished.
    ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""),
                host=ag.APP_HOST)
    assert "turn-ended" not in (repo / ".mycelium/io/calls.ndjson").read_text().split(
        ag.observer_call_id(5))[-1].split("\n")[0]
    assert_not_sole(repo)


def test_ide_command_outside_the_project_writes_are_not_credited_to_the_next_call(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    outside = command_call(repo, 1, command=f"sleep 2; cd '{repo}' && python3 analysis.py")
    outside["toolCall"]["args"]["Cwd"] = str(home)
    result, elapsed = run_wrapper(json.dumps(dict(payload, **outside)), env={"HOME": str(home)})
    assert (result.stdout, result.returncode) == (ALLOW, 0) and elapsed < HARD_BOUND
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(payload, error="", **outside))
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 2, command="echo hi"))), env={"HOME": str(home)})
    run_analysis(repo)
    append(transcript, step_index=2, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0)
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 2, command="echo hi")))
    obs = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, f"{CID}-turn-0"))[-1]
    assert [o["call"] for o in obs["overlapping"]] == [ag.observer_call_id(1)], obs
    assert_not_sole(repo)


# ---- Protected agent folders: no activity credit, but still observed ---------------------------
#
# The adapter gives no activity credit for edits under PROTECTED, but the command observer walks
# `.agents`, `_agents` and `.agent`. An edit there with no observer interval let a command running
# beside it claim the edit's bytes as its own, sole and current-in-record.

AGENT_FILE = ".agents/scripts/config.py"


def test_only_protected_folders_the_observer_never_walks_go_unobserved():
    assert ag.UNOBSERVED_EDIT_DIRS == ag.PROTECTED & io.EXCLUDED_DIR_NAMES
    for name in ag.PROTECTED - ag.UNOBSERVED_EDIT_DIRS:
        assert io.watch_status(f"{name}/x.py", frozenset()) == "watched"


def command_writes(repo, path, call):
    """The index's writes of ``path`` made by one observed call."""
    writes = li.query_path(li.load(repo, write=False), path)["writes"]
    found = [w for w in writes if w.get("observation_id", "").endswith(":" + ag.observer_call_id(call))]
    assert found, writes
    return found


def assert_command_shared(repo, call, path=AGENT_FILE):
    """The command ran beside the protected edit: never the sole writer of the edit's file."""
    (write,) = command_writes(repo, path, call)
    assert write["attribution"] == "shared", write
    assert write["record"]["status"] != "current-in-record", write


def turn_actions(repo, host):
    return json.loads(next((repo / ".mycelium" / host).glob("*/native-state.json")).read_text())[
        "turns"]["0"]["actions"]


def test_ide_protected_edit_beside_a_command_leaves_the_command_shared(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    # While the async command runs, the agent edits a file in a protected folder.
    target = repo / AGENT_FILE
    edit = {"stepIdx": 2, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **edit)), env={"HOME": str(home)})
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n")
    append(transcript, step_index=2, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **edit))
    run_analysis(repo)
    transcript.write_text("\n".join(json.dumps(r) for r in (
        USER, {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE", "exit_code": 0},
        {"step_index": 2, "source": "MODEL", "type": "CODE_ACTION", "status": "DONE"})) + "\n")
    ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3))
    assert_command_shared(repo, 1)
    (write,) = command_writes(repo, "out.csv", 1)
    assert write["attribution"] == "shared", write  # the overlap is in time, not per path
    assert f"2:{ag.ACTIVITY_HOOK}" not in turn_actions(repo, ag.HOST)  # still no activity credit


@pytest.mark.parametrize("recovered", [False, True], ids=["callback", "stop-recovery"])
def test_app_protected_edit_beside_a_command_leaves_the_command_shared(app_project, recovered):
    from test_antigravity_app_native import command_payload, edit_args, edit_payload
    home, repo, payload, db, session = app_project
    command = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **command)), host=ag.APP_HOST, env={"HOME": str(home)})
    (repo / AGENT_FILE).parent.mkdir(parents=True)
    if recovered:  # the callback arrives while the step row is still running
        _running_edit(app_project, path=AGENT_FILE)
    else:
        target = repo / AGENT_FILE
        call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
        run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
        target.write_text("synthetic content")
        db.put(7, edit_payload(str(target), step=7))
        ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    ag.dispatch("PostToolUse", dict(payload, error="", **command), host=ag.APP_HOST)
    if recovered:
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    assert_command_shared(repo, 5)
    edits = [o for o in io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
             if o["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(7)}"]
    assert [(o["status"], o["outcome"]) for o in edits] == [("edit", "success")], edits
    # The overlap is in time, so the command's other write is shared too, but a verified
    # single-path App edit still accounts for that path: it stays current-in-record.
    (write,) = command_writes(repo, "out.csv", 5)
    assert (write["attribution"], write["record"]["status"]) == ("shared", "current-in-record"), write
    assert f"7:{ag.ACTIVITY_HOOK}" not in turn_actions(repo, ag.APP_HOST)
    assert not [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]


# ---- A protected name spelled differently from the directory on disk ----------------------------
#
# The command observer skips only the exact names in EXCLUDED_DIR_NAMES, as listed on disk. On a
# case-insensitive volume whose directory is stored as `.Living`, an edit spelled
# `.living/notes.md` lands in a directory the observer walks, so it must be observed: with no
# interval, a command running beside it claimed the edit's bytes as sole and current-in-record.

ALIAS_SPELLING = ".living/case-alias.md"  # how the edit names it
ALIAS_ON_DISK = ".Living/case-alias.md"  # how the observer's walk lists it


def store_living_as_capitalized(repo):
    """Rename the project's `.living` to `.Living` on disk, or skip on a case-sensitive volume,
    where `.living/...` cannot reach `.Living`."""
    if not _case_insensitive(repo):
        pytest.skip("`.living` reaches `.Living` only on a case-insensitive volume")
    (repo / ".living").rename(repo / ".living-renaming")
    (repo / ".living-renaming").rename(repo / ".Living")
    assert ".Living" in os.listdir(repo) and ".living" not in os.listdir(repo)


def test_ide_edit_spelled_as_living_into_a_capitalized_directory_leaves_the_command_shared(project):
    home, repo = project
    store_living_as_capitalized(repo)
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    target = repo / ALIAS_SPELLING
    edit = {"stepIdx": 2, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **edit)), env={"HOME": str(home)})
    target.write_text("x = 1\n")
    append(transcript, step_index=2, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **edit))
    run_analysis(repo)
    transcript.write_text("\n".join(json.dumps(r) for r in (
        USER, {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE", "exit_code": 0},
        {"step_index": 2, "source": "MODEL", "type": "CODE_ACTION", "status": "DONE"})) + "\n")
    ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3))
    assert_command_shared(repo, 1, ALIAS_ON_DISK)
    assert f"2:{ag.ACTIVITY_HOOK}" not in turn_actions(repo, ag.HOST)  # credit still by spelling


@pytest.mark.parametrize("recovered", [False, True], ids=["callback", "stop-recovery"])
def test_app_edit_spelled_as_living_into_a_capitalized_directory_leaves_the_command_shared(
        app_project, recovered):
    from test_antigravity_app_native import command_payload, edit_args, edit_payload
    home, repo, payload, db, session = app_project
    store_living_as_capitalized(repo)
    command = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **command)), host=ag.APP_HOST, env={"HOME": str(home)})
    if recovered:  # the callback arrives while the step row is still running
        _running_edit(app_project, path=ALIAS_SPELLING)
    else:
        target = repo / ALIAS_SPELLING
        call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
        run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
        target.write_text("synthetic content")
        db.put(7, edit_payload(str(target), step=7))
        ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    ag.dispatch("PostToolUse", dict(payload, error="", **command), host=ag.APP_HOST)
    if recovered:
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    assert_command_shared(repo, 5, ALIAS_ON_DISK)
    edits = [o for o in io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
             if o["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(7)}"]
    assert [(o["status"], o["outcome"]) for o in edits] == [("edit", "success")], edits
    assert not [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]
    assert f"7:{ag.ACTIVITY_HOOK}" not in turn_actions(repo, ag.APP_HOST)  # credit still by spelling


def test_edit_unobserved_agrees_with_the_observer_walk_on_every_spelling(tmp_path):
    """An edit goes unobserved exactly when the root-level directory it lands in is listed on disk
    under a name the observer's walk skips (or does not exist yet and will be created under one)."""
    root = tmp_path / "root"
    root.mkdir()
    # Nothing on disk yet: the edit creates the directory under the spelling it uses.
    assert ag.edit_unobserved(root, Path(".living/notes.md"))
    assert not ag.edit_unobserved(root, Path(".Living/notes.md"))
    (root / ".Living").mkdir()
    (root / ".Agents").mkdir()
    walked = {entry.name for entry in os.scandir(root)
              if entry.is_dir(follow_symlinks=False) and entry.name not in io.EXCLUDED_DIR_NAMES}
    assert walked == {".Living", ".Agents"}
    assert not ag.edit_unobserved(root, Path(".Living/notes.md"))
    if _case_insensitive(root):
        # `.living/notes.md` lands in `.Living`, which the walk lists and enters.
        assert not ag.edit_unobserved(root, Path(".living/notes.md"))
        # Activity credit still follows the spelling, as the shared activity tracker does.
        assert ag.protected_part(root, Path(".living/notes.md"))
        assert ag.protected_part(root, Path(".agents/x.json"))
    else:
        assert ag.edit_unobserved(root, Path(".living/notes.md"))  # creates a separate `.living`
        (root / ".living").mkdir()  # a second, distinct directory, which the walk skips
        assert ag.edit_unobserved(root, Path(".living/notes.md"))
        assert not ag.edit_unobserved(root, Path(".Living/notes.md"))


def test_edit_whose_directory_name_on_disk_is_unproven_is_observed(tmp_path, monkeypatch):
    """When the root cannot be listed, the name `.living/...` reaches on disk is unknown, and the
    observer may walk it once listing works again: the edit keeps its interval. Credit is
    unchanged, by spelling."""
    root = tmp_path / "root"
    (root / ".living").mkdir(parents=True)
    assert ag.edit_unobserved(root, Path(".living/notes.md"))

    def unlistable(_path):
        raise PermissionError("root")
    monkeypatch.setattr(ag.os, "listdir", unlistable)
    assert not ag.edit_unobserved(root, Path(".living/notes.md"))
    assert ag.protected_part(root, Path(".living/notes.md"))


def test_app_edit_spelled_as_living_into_a_capitalized_directory_is_closed_early(app_project):
    """The early close at the next call's PreToolUse applies the same on-disk rule: the edit
    opened an interval, so a settled edit there is closed, not left open until Stop."""
    from test_antigravity_app import CID
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    store_living_as_capitalized(repo)
    target = repo / ALIAS_SPELLING
    args = {"Path": str(target), "Content": "x = 1\n", "Overwrite": True}
    ag.pre_tool_use(dict(payload, stepIdx=7, toolCall={"name": "write_file", "args": args}), ag.APP_HOST)
    target.write_text("x = 1\n")
    db.put(7, edit_payload(str(target), step=7, args=args))
    (root,) = ag.roots_for(payload)
    assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, time.monotonic() + 1.5) == [7]


def test_edit_unobserved_observes_a_file_or_link_named_like_a_protected_folder(tmp_path):
    """The walk excludes `.living` and `.mycelium` only as directories: a file of that name is
    listed, and a link of that name is listed but never followed, so whatever it points at in
    the project is walked under its own name. An edit of either keeps its interval. Credit is
    unchanged, by spelling."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    assert not ag.edit_unobserved(root, Path(".mycelium"))  # would create a file of that name
    (root / ".mycelium").write_text("not a directory")
    assert not ag.edit_unobserved(root, Path(".mycelium"))
    (root / ".living").symlink_to("data", target_is_directory=True)
    assert not ag.edit_unobserved(root, Path(".living/notes.md"))
    assert ag.protected_part(root, Path(".living/notes.md"))
    (root / "data" / "notes.md").write_text("x")
    entries = io.walk(root).entries
    assert {".mycelium", ".living", "data/notes.md"} <= set(entries), entries
    (root / ".living").unlink()
    (root / ".living").mkdir()
    assert ag.edit_unobserved(root, Path(".living/notes.md"))


def test_ide_living_edit_beside_a_command_is_never_claimed_through_a_scope_root(project):
    """A `root .living` line in `.mycelium/io/scope` makes the walk list `.living`, where an edit
    opens no interval, but the observer judges each change by `watch_status`, which never
    watches `.living`: the change is a coverage change, never a write the command can claim."""
    home, repo = project
    (repo / ".mycelium" / "io").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium" / "io" / "scope").write_text("root .living\n")
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    target = repo / ".living" / "scope-seed.md"
    edit = {"stepIdx": 2, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **edit)), env={"HOME": str(home)})
    target.write_text("notes\n")
    append(transcript, step_index=2, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **edit))
    run_analysis(repo)
    transcript.write_text("\n".join(json.dumps(r) for r in (
        USER, {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE", "exit_code": 0},
        {"step_index": 2, "source": "MODEL", "type": "CODE_ACTION", "status": "DONE"})) + "\n")
    ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3))
    assert command_writes(repo, "out.csv", 1)  # the command was observed
    writes = li.query_path(li.load(repo, write=False), ".living/scope-seed.md")["writes"]
    assert writes == [], writes


def test_command_after_its_work_cycle_ended_is_journaled_unobserved(project):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    state_path = next((repo / ".mycelium").rglob("native-state.json"))
    state = json.loads(state_path.read_text())
    state["turns"]["0"]["status"] = "accepted"
    state_path.write_text(json.dumps(state))
    assert ag.pre_tool_use(dict(payload, **command_call(repo, 1))) == []  # no snapshot
    journal = io._read_lines(repo / ".mycelium/io/calls.ndjson")
    (pre,) = [r for r in journal if r.get("ev") == "pre"]
    assert pre["call"] == ag.observer_call_id(1) and pre["background"] is True
    assert not list((repo / ".mycelium/io").rglob("*.snap"))


@pytest.mark.parametrize("name", ["notes.txt", "deps.lock"])
def test_app_edit_credited_by_stop_recovery_closes_its_interval_with_an_edit_observation(app_project, name):
    """Live App 2.34: the edit's PostToolUse arrived while its step row was still running,
    so only Stop-time recovery credited it. The Pre interval must still end in an edit
    observation, not `expire(turn-ended)`. A tracker-ignored path gets one too, as on
    the direct callback."""
    from test_antigravity_app_native import edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = repo / name
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7), status=2)  # still running at the callback
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    store = io.observations_path(repo / ".mycelium", ag.APP_HOST, session)
    assert io._read_lines(store) == []
    target.write_text("synthetic content")
    db.put(7, edit_payload(str(target), step=7))
    stop = dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="", executionNum=0)
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    ag.dispatch("Stop", stop, host=ag.APP_HOST)
    (obs,) = io._read_lines(store)
    assert (obs["status"], obs["outcome"]) == ("edit", "success"), obs
    assert obs["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(7)}"
    assert [c["path"] for c in obs["changes"]["edited"]] == [name]
    assert not [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]
    events = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
              if r.get("call") == ag.observer_call_id(7)]
    assert "expire" not in events, events
    ag.dispatch("Stop", dict(stop, executionNum=1), host=ag.APP_HOST)
    assert len(io._read_lines(store)) == 1  # at most once per step


@pytest.mark.parametrize("case", ["failed-edit", "no-stop-time-left"])
def test_stop_recovery_observes_no_edit_it_cannot_prove_or_has_no_time_for(app_project, monkeypatch, case):
    from test_antigravity_app_native import edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7), status=2)
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    if case == "failed-edit":
        db.put(7, edit_payload(str(target), step=7, status=7, result=False))
    else:
        target.write_text("synthetic content")
        db.put(7, edit_payload(str(target), step=7))
        monkeypatch.setattr(ag, "APP_RECOVERY_OBSERVE_MIN_SECONDS", ag.APP_STOP_BUDGET_SECONDS)
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="",
                             executionNum=0), host=ag.APP_HOST)
    assert io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session)) == []
    turn = json.loads(next((repo / ".mycelium" / ag.APP_HOST).glob("*/native-state.json")).read_text())
    actions = turn["turns"]["0"]["actions"]
    assert "7:io-observer" not in actions
    # The no-time case is not vacuous: recovery did credit the edit's activity.
    assert actions.get(f"7:{ag.ACTIVITY_HOOK}") == (None if case == "failed-edit" else "done")


def test_stop_retry_never_observes_an_edit_whose_interval_an_earlier_stop_ended(app_project, monkeypatch):
    """Review P2: Stop 1 credits the edit but has no time to observe it, closes the
    interval as turn-ended, and is blocked. Stop 2 must not observe it: the file may
    since hold another call's bytes, and the expired interval records no overlap."""
    from test_antigravity_app_native import edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7), status=2)
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    target.write_text("synthetic content")
    db.put(7, edit_payload(str(target), step=7))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    stop = dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="", executionNum=0)
    with monkeypatch.context() as patch:
        patch.setattr(ag, "APP_RECOVERY_OBSERVE_MIN_SECONDS", ag.APP_STOP_BUDGET_SECONDS)
        assert ag.dispatch("Stop", stop, host=ag.APP_HOST)["decision"] == "continue"
    events = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
              if r.get("call") == ag.observer_call_id(7)]
    assert events[-1] == "expire", events
    target.write_text("bytes from a later call")
    ag.dispatch("Stop", dict(stop, executionNum=1), host=ag.APP_HOST)
    assert io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session)) == []


def test_optional_edit_observations_never_defer_another_roots_recovery(project, tmp_path, monkeypatch):
    """Observations are best effort; a later root's recovery batch is required. Slow
    observations in the first root must leave the second root its batch minimum."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import Store, edit_args, edit_payload
    home, repo = project
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    transcript, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
    payload["workspacePaths"] = [str(repo), str(second)]
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    db = Store(home)
    try:
        for step, root in ((5, repo), (6, repo), (7, second)):
            target = root / f"f{step}.txt"
            call = {"stepIdx": step, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
            ag.pre_tool_use(dict(payload, **call), ag.APP_HOST)
            target.write_text("synthetic content")
            db.put(step, edit_payload(str(target), step=step, call_id=f"call-{step}"))
        append(transcript, step_index=8, source="MODEL", type="GENERIC", status="DONE")
        clock = [1000.0]
        monkeypatch.setattr(ag.time, "monotonic", lambda: clock[0])
        original = ag.run_hook

        def slow(name, data, root, plugin, **kwargs):
            if name == "mycelium-io-observer.sh":
                clock[0] += kwargs.get("timeout", 12)  # each observation uses its whole allowance
            return original(name, data, root, plugin, **kwargs)
        monkeypatch.setattr(ag, "run_hook", slow)
        ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="",
                                 executionNum=0), host=ag.APP_HOST)
    finally:
        db.close()
    state = json.loads((second / ".mycelium" / ag.APP_HOST / APP_CID / "native-state.json").read_text())
    assert state["turns"]["0"]["edit_recovery"]["credited"] == [7], state["turns"]["0"]["edit_recovery"]


@pytest.mark.parametrize("case", ["edit-file", "overwritten-later"])
def test_stop_recovery_observes_unprovable_bytes_as_unknown_and_still_proves_other_writes(app_project, case):
    """Live App run ag-observer-7 (step 26): a recovered edit_file got no edit
    observation, so its expired interval left `coverage-unproven` on every earlier
    write in the turn. Stop recovery must observe it, with its bytes unknown (a
    Stop-time hash is never the step's), so other paths keep their proof and its
    own path never reaches current-in-record. The same holds for a write_file whose
    file no longer holds its Content."""
    from test_antigravity_app_native import command_payload, edit_args, edit_payload, replace_args
    from antigravity_app_store import EDIT_EDIT
    home, repo, payload, db, session = app_project
    # An earlier command's write elsewhere, observed directly (step 5).
    command = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **command)), host=ag.APP_HOST, env={"HOME": str(home)})
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    ag.dispatch("PostToolUse", dict(payload, error="", **command), host=ag.APP_HOST)
    # The edit (step 7): its callback arrives while the row is still running.
    target = repo / "MANIFEST.md"
    target.write_text("old text\n")
    name, args = ("edit_file", replace_args(str(target))) if case == "edit-file" else (
        "write_file", edit_args(str(target)))
    call = {"stepIdx": 7, "toolCall": {"name": name, "args": args}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    row = dict(name=name, args=args, **({"kind": EDIT_EDIT} if case == "edit-file" else {}))
    db.put(7, edit_payload(str(target), step=7, call_id="call-edit", **row), status=2)
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    target.write_text("new text\n" if case == "edit-file" else "bytes from a later call")
    db.put(7, edit_payload(str(target), step=7, call_id="call-edit", **row))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="",
                             executionNum=0), host=ag.APP_HOST)
    turn = json.loads(next((repo / ".mycelium" / ag.APP_HOST).glob("*/native-state.json")).read_text())
    assert turn["turns"]["0"]["actions"].get(f"7:{ag.ACTIVITY_HOOK}") == "done"  # recovery credited it
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    (edit,) = [o for o in observations if o["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(7)}"]
    assert (edit["status"], edit["outcome"]) == ("edit", "success"), edit
    (written,) = edit["changes"]["edited"]
    assert written["path"] == "MANIFEST.md"
    assert written["after"]["sha256"] is None and "identity" not in written["after"], written
    events = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
              if r.get("call") == ag.observer_call_id(7)]
    assert "expire" not in events, events
    # 2. The earlier command's write elsewhere keeps its positive proof.
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), (write["record"], edit.get("single_path"))
    # 3. The edited path itself is never current-in-record.
    answer = li.query_path(li.load(repo, write=False), "MANIFEST.md")
    statuses = [w["record"]["status"] for w in answer["writes"]]
    assert statuses and "current-in-record" not in statuses, answer


def test_run_hook_kill_group_reaps_a_child_left_running_at_timeout(tmp_path):
    """Codex review P2: a timed-out observer hook must not leave its Python child
    writing after the adapter has moved on."""
    plugin = tmp_path / "plugin"
    hooks = plugin / "skills/core/hooks"
    hooks.mkdir(parents=True)
    marker = tmp_path / "late-write"
    (hooks / "slow.sh").write_text(
        f'"{sys.executable}" -c "import time; time.sleep(1.5); open({str(marker)!r}, \'w\').write(\'late\')"\n')
    root = tmp_path / "repo"
    root.mkdir()
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        ag.run_hook("slow.sh", {"session_id": "s"}, root, plugin, timeout=0.3, kill_group=True)
    assert time.monotonic() - started < 1.5
    time.sleep(2.0)
    assert not marker.exists()


def _recovered_write(app_project, content_on_disk):
    from test_antigravity_app_native import edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7), status=2)
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    content_on_disk(target)
    db.put(7, edit_payload(str(target), step=7))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    started = time.monotonic()
    ag.dispatch("Stop", dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="",
                             executionNum=0), host=ag.APP_HOST)
    return io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session)), \
        time.monotonic() - started


def test_stop_recovery_digest_check_never_blocks_on_a_fifo(app_project):
    """Codex review P2: the digest check runs in the Stop process; a FIFO swapped in
    for the written file must not block it on open."""
    import signal

    def hung(*_):
        raise TimeoutError("Stop blocked on the FIFO")
    previous = signal.signal(signal.SIGALRM, hung)
    signal.setitimer(signal.ITIMER_REAL, 30)  # a regression fails here instead of hanging the worker
    try:
        observations, elapsed = _recovered_write(app_project, lambda t: os.mkfifo(t))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert elapsed < 20, elapsed
    # Unprovable bytes: observed as an edit of the path, with no hash.
    assert all(w["after"]["sha256"] is None for o in observations for w in o["changes"]["edited"])


def test_observer_publishes_no_hash_when_the_file_changed_after_the_digest_check(app_project, monkeypatch):
    """Codex review P2: a rewrite between the adapter's digest check and the
    observer's own hash must not publish the rewriter's bytes as the step's."""
    import hashlib
    expected = hashlib.sha256(b"synthetic content").hexdigest()
    monkeypatch.setattr(ag, "file_sha256", lambda path, **_: expected)  # the check saw the step's bytes
    (obs,), _ = _recovered_write(app_project, lambda t: t.write_text("bytes from a later call"))
    (written,) = obs["changes"]["edited"]
    assert written["path"] == "notes.txt"
    assert written["after"]["sha256"] is None and written["after"]["hash_status"] == "unavailable"


def test_observer_publishes_the_hash_when_it_matches_the_expected_digest(app_project):
    import hashlib
    (obs,), _ = _recovered_write(app_project, lambda t: t.write_text("synthetic content"))
    (written,) = obs["changes"]["edited"]
    assert written["after"]["sha256"] == hashlib.sha256(b"synthetic content").hexdigest()


def test_expected_digest_is_honoured_only_on_the_antigravity_app_host(tmp_path):
    """Codex review P3: a native (Claude) edit response carrying the adapter's key
    must not change what the shared observer records."""
    import hashlib
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "f.txt").write_text("real bytes")
    (repo / ".mycelium/io").mkdir(parents=True)
    for host in ("claude", "antigravity-app"):
        payload = {"hook_event_name": "PostToolUse", "session_id": f"s-{host}", "tool_name": "Write",
                   "tool_use_id": "t1", "cwd": str(repo), "tool_input": {"file_path": str(repo / "f.txt")},
                   "tool_response": {"success": True, "exit_code": 0, "mycelium_expected_sha256": "0" * 64,
                                     "mycelium_bytes_unknown": True}}
        io.hook(repo / ".mycelium", repo, host, json.dumps(dict(payload, hook_event_name="PreToolUse")))
        io.hook(repo / ".mycelium", repo, host, json.dumps(payload))
    real = hashlib.sha256(b"real bytes").hexdigest()
    hashes = {}
    for host in ("claude", "antigravity-app"):
        for obs in io._read_lines(io.observations_path(repo / ".mycelium", host, f"s-{host}")):
            hashes[host] = obs["changes"]["edited"][0]["after"]["sha256"]
    assert hashes == {"claude": real, "antigravity-app": None}, hashes


def test_slow_digest_check_leaves_finalization_its_reserve(app_project, monkeypatch):
    """Codex review P2: the observer's allowance is recomputed after the digest
    check; a check that used the spare time skips the optional observation."""
    clock = [1000.0]
    monkeypatch.setattr(ag.time, "monotonic", lambda: clock[0])
    original = ag.file_sha256

    def slow(path, **kwargs):
        clock[0] += ag.APP_STOP_BUDGET_SECONDS - ag.APP_FINALIZE_RESERVE_SECONDS
        return original(path, **kwargs)
    monkeypatch.setattr(ag, "file_sha256", slow)
    observations, _ = _recovered_write(app_project, lambda t: t.write_text("synthetic content"))
    assert observations == []


# ---- PR #173 follow-ups ------------------------------------------------------------------------

class _Killed(BaseException):
    """The adapter killed mid-Stop: escapes every `except Exception`."""


def _stop(payload):
    return dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error="", executionNum=0)


def _native_state(repo):
    return json.loads(next((repo / ".mycelium" / ag.APP_HOST).glob("*/native-state.json")).read_text())


def _running_edit(app_project, *, pre=True, name="write_file", path="notes.txt"):
    """A verified App edit (step 7) whose callback arrives while its row is still
    running, so only Stop recovery credits it."""
    from test_antigravity_app_native import edit_args, edit_payload, replace_args
    from antigravity_app_store import EDIT_EDIT
    home, repo, payload, db, session = app_project
    target = repo / path
    args = replace_args(str(target)) if name == "edit_file" else edit_args(str(target))
    row = dict(name=name, args=args, **({"kind": EDIT_EDIT} if name == "edit_file" else {}))
    call = {"stepIdx": 7, "toolCall": {"name": name, "args": args}}
    if pre:
        run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7, **row), status=2)
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    target.write_text("synthetic content" if name == "write_file" else "new text\n")
    db.put(7, edit_payload(str(target), step=7, **row))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    return target


def test_recovery_acknowledgement_is_durable_before_the_optional_observation(app_project, monkeypatch):
    """Follow-up 1: the batch's `done` must reach disk before the optional digest
    check; a kill during that check must not leave the steps `running`."""
    home, repo, payload, db, session = app_project
    _running_edit(app_project)

    def killed(*_a, **_k):
        raise _Killed()
    monkeypatch.setattr(ag, "file_sha256", killed)
    with pytest.raises(_Killed):
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    assert _native_state(repo)["turns"]["0"]["actions"].get(f"7:{ag.ACTIVITY_HOOK}") == "done"


def test_digest_probe_bounds_the_bytes_it_reads(tmp_path, monkeypatch):
    """Follow-up 2: a file that keeps growing past its stat size is never read past the limit."""
    import signal
    target = tmp_path / "growing"
    target.write_bytes(b"x" * 10)
    real_read, reads = os.read, []

    def endless(fd, size):
        reads.append(size)
        return b"y" * min(size, 1 << 16)  # the file keeps growing
    previous = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("unbounded read")))
    signal.setitimer(signal.ITIMER_REAL, 10)
    try:
        monkeypatch.setattr(ag.os, "read", endless)
        result = ag.file_sha256(str(target), limit=1 << 20)
    finally:
        monkeypatch.setattr(ag.os, "read", real_read)
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert result is None
    assert sum(min(s, 1 << 16) for s in reads) <= (1 << 20) + (1 << 16)


def test_digest_probe_stops_at_its_deadline(tmp_path, monkeypatch):
    """Follow-up 2: a slow read gives up at the deadline instead of eating the reserve."""
    target = tmp_path / "slow"
    target.write_bytes(b"x" * (4 << 20))
    clock = [100.0]
    monkeypatch.setattr(ag.time, "monotonic", lambda: clock[0])
    real_read = os.read

    def slow(fd, size):
        clock[0] += 1.0
        return real_read(fd, min(size, 1 << 16))
    monkeypatch.setattr(ag.os, "read", slow)
    try:
        assert ag.file_sha256(str(target), deadline=103.0) is None
        assert clock[0] <= 105.0
    finally:
        monkeypatch.setattr(ag.os, "read", real_read)
    assert ag.file_sha256(str(target), deadline=float("inf")) is not None


def test_stop_recovery_digest_probe_is_given_a_deadline_inside_the_budget(app_project, monkeypatch):
    home, repo, payload, db, session = app_project
    _running_edit(app_project)
    seen = []
    original = ag.file_sha256

    def spy(path, **kwargs):
        seen.append((kwargs.get("deadline"), ag.time.monotonic()))
        return original(path, **kwargs)
    monkeypatch.setattr(ag, "file_sha256", spy)
    ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    (deadline, now), = seen
    assert deadline is not None
    # Never past the point where finalization's reserve and one observation begin.
    assert deadline - now <= ag.APP_STOP_BUDGET_SECONDS - ag.APP_FINALIZE_RESERVE_SECONDS \
        - 2 * ag.APP_RECOVERY_OBSERVE_MIN_SECONDS


def test_failed_turn_end_does_not_suppress_a_later_edit_observation(app_project, monkeypatch):
    """Follow-up 3: Stop 1 credits the edit, has no time to observe it, and its
    turn end fails on the journal lock, so the interval stays open. Stop 2 must
    still close it with the edit observation."""
    home, repo, payload, db, session = app_project
    _running_edit(app_project)

    def lock_timeout(*_a, **_k):
        raise io.LockTimeout("lock busy")
    with monkeypatch.context() as patch:
        patch.setattr(ag, "APP_RECOVERY_OBSERVE_MIN_SECONDS", ag.APP_STOP_BUDGET_SECONDS)
        patch.setattr(io, "turn_end", lock_timeout)
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    events = [r["ev"] for r in io._read_lines(repo / ".mycelium/io/calls.ndjson")
              if r.get("call") == ag.observer_call_id(7)]
    assert "expire" not in events, events
    assert "observer_ended_through" not in _native_state(repo)["turns"]["0"]
    ag.dispatch("Stop", dict(_stop(payload), executionNum=1), host=ag.APP_HOST)
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert [o["observation_id"] for o in observations] == [f"{ag.APP_HOST}:{ag.observer_call_id(7)}"]


def test_confirmed_turn_end_still_suppresses_a_later_edit_observation(app_project, monkeypatch):
    home, repo, payload, db, session = app_project
    _running_edit(app_project)
    with monkeypatch.context() as patch:
        patch.setattr(ag, "APP_RECOVERY_OBSERVE_MIN_SECONDS", ag.APP_STOP_BUDGET_SECONDS)
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    assert _native_state(repo)["turns"]["0"]["observer_ended_through"] >= 7


def _command_write(app_project):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    command = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **command)), host=ag.APP_HOST, env={"HOME": str(home)})
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    ag.dispatch("PostToolUse", dict(payload, error="", **command), host=ag.APP_HOST)


@pytest.mark.parametrize("name", ["write_file", "edit_file"])
def test_edit_with_a_missed_pre_still_vouches_for_other_paths(app_project, name):
    """Follow-up 4: the edit's PreToolUse never ran, so its interval's start is
    unknown. A verified single-path App edit still accounts for every other path."""
    home, repo, payload, db, session = app_project
    _command_write(app_project)
    if name == "edit_file":
        (repo / "notes.txt").write_text("old text\n")
    _running_edit(app_project, pre=False, name=name)
    ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    (edit,) = [o for o in observations if o["observation_id"] == f"{ag.APP_HOST}:{ag.observer_call_id(7)}"]
    assert edit["journal"]["pre_seq"] == 0, edit  # the start really is unknown
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), (write["record"], edit.get("single_path"))


@pytest.mark.parametrize("spelling", ["out.csv", "OUT.CSV"])
def test_edit_with_a_missed_pre_never_vouches_for_its_own_path(app_project, spelling):
    """Follow-up 4, negative: the same edit, at the earlier write's own path (or a
    case alias of it), proves nothing about that path."""
    home, repo, payload, db, session = app_project
    _command_write(app_project)
    if spelling != "out.csv" and not io._case_insensitive(os.path.realpath(repo)):
        pytest.skip("case alias needs a case-insensitive volume")
    _running_edit(app_project, pre=False, path=spelling)
    ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    answer = li.query_path(li.load(repo, write=False), "out.csv")
    statuses = [w["record"]["status"] for w in answer["writes"]]
    assert statuses and "current-in-record" not in statuses, answer


def test_unknown_bytes_edit_of_a_vanished_case_alias_is_uncertain_under_every_spelling(tmp_path):
    """Follow-up 5: on a case-insensitive volume, an App edit named `OUT.CSV` whose
    file (`out.csv`) is gone by Stop records only `OUT.CSV`. Every spelling of the
    name must become uncertain, as for a deletion."""
    root = tmp_path / "Repo"
    root.mkdir()
    real = os.path.realpath(root)
    if not io._case_insensitive(real):
        pytest.skip("needs a case-insensitive volume")
    for bytes_unknown in (True, False):
        written, deleted, refused = io._edit_changes(
            root, [(str(root / "OUT.CSV"), "written")], bytes_unknown=bytes_unknown)
        assert [w["path"] for w in written] == ["OUT.CSV"]
        assert any(r.get("casefold") and r.get("path") == "OUT.CSV" for r in refused), refused
        record = {"status": "edit", "outcome": "success",
                  "changes": {"edited": written, "deleted": deleted, "refused": refused}}
        assert li.Index._observation_gap_at(None, record, "out.csv", {}) == "path-uncertain"


@pytest.mark.parametrize("target,path,vouches", [
    ("notes.txt", "out.csv", True),
    ("sub/notes.txt", "sub/out.csv", True),
    ("out.csv", "out.csv", False),          # never its own path
    ("OUT.CSV", "out.csv", False),          # nor a case alias of it
    ("Café.txt", "Café.txt", False),  # nor a Unicode-normalization alias
    ("sub", "sub/out.csv", False),          # nor anything beneath it
    ("sub/out.csv", "sub", False),          # nor an ancestor of it
    ("/abs/out.csv", "x.csv", False),
    ("../x.csv", "y.csv", False),
])
def test_single_path_edit_vouches_only_for_provably_disjoint_paths(target, path, vouches):
    record = {"single_path": True, "status": "edit", "outcome": "success",
              "changes": {"edited": [{"path": target, "after": {"sha256": None}}], "deleted": [], "refused": []}}
    assert li.Index._single_path_elsewhere(None, record, path) is vouches


@pytest.mark.parametrize("change", [
    {"single_path": None}, {"status": "no-known-overlap"}, {"outcome": "unknown"},
    {"changes": {"edited": [{"path": "a"}, {"path": "b"}], "deleted": [], "refused": []}},
    {"changes": {"edited": [{"path": "a"}], "deleted": [{"path": "c"}], "refused": []}},
    {"changes": {"edited": [{"path": "a"}], "deleted": [], "refused": [{"path": "a", "reason": "x"}]}},
])
def test_only_a_clean_single_path_edit_record_vouches(change):
    record = dict({"single_path": True, "status": "edit", "outcome": "success",
                   "changes": {"edited": [{"path": "a"}], "deleted": [], "refused": []}}, **change)
    assert li.Index._single_path_elsewhere(None, record, "out.csv") is False


def test_single_path_mark_is_honoured_only_on_the_antigravity_app_host(tmp_path):
    """Only the App adapter may assert a single-path edit; a native response
    carrying the key changes nothing."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "f.txt").write_text("real bytes")
    (repo / ".mycelium/io").mkdir(parents=True)
    marks = {}
    for host in ("claude", "codex", "antigravity", "antigravity-app"):
        payload = {"hook_event_name": "PostToolUse", "session_id": f"s-{host}", "tool_name": "Write",
                   "tool_use_id": "t1", "cwd": str(repo), "tool_input": {"file_path": str(repo / "f.txt")},
                   "tool_response": {"success": True, "exit_code": 0, "mycelium_single_path_edit": True}}
        io.hook(repo / ".mycelium", repo, host, json.dumps(dict(payload, hook_event_name="PreToolUse")))
        io.hook(repo / ".mycelium", repo, host, json.dumps(payload))
        (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", host, f"s-{host}"))
        marks[host] = obs.get("single_path")
    assert marks == {"claude": None, "codex": None, "antigravity": None, "antigravity-app": True}, marks


def test_ide_edits_are_not_marked_single_path(project):
    """The IDE adapter's edit observations keep the ordinary overlap rule."""
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    target = repo / "notes.txt"
    call = {"stepIdx": 1, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **call)), env={"HOME": str(home)})
    target.write_text("x")
    append(transcript, step_index=1, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **call))
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.HOST, f"{CID}-turn-0"))
    assert obs["status"] == "edit" and "single_path" not in obs, obs


def test_direct_app_edit_callback_is_marked_single_path(app_project):
    from test_antigravity_app_native import edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    target.write_text("synthetic content")
    db.put(7, edit_payload(str(target), step=7))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert obs.get("single_path") is True, obs


@pytest.mark.parametrize("case", ["vanished-alias", "hard-link"])
def test_single_path_mark_needs_a_present_singly_linked_target(tmp_path, monkeypatch, case):
    """Review P2 (Codex) and P3: an edit observed at Stop through a directory alias
    that is gone by then, or of a file hard-linked elsewhere, may have changed
    another path's bytes, so it is not marked single-path."""
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".mycelium/io").mkdir(parents=True)
    (repo / "data/out.csv").write_text("x")
    target = repo / "alias/out.csv"
    # As on a case-sensitive volume, where no casefold refusal stands in.
    monkeypatch.setattr(io, "_case_insensitive", lambda _root: False)
    if case == "hard-link":
        target = repo / "copy.csv"
        os.link(repo / "data/out.csv", target)
    payload = {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Write",
               "tool_use_id": "t1", "cwd": str(repo), "tool_input": {"file_path": str(target)},
               "tool_response": {"success": True, "exit_code": 0, "mycelium_bytes_unknown": True,
                                 "mycelium_single_path_edit": True}}
    io.hook(repo / ".mycelium", repo, "antigravity-app", json.dumps(dict(payload, hook_event_name="PreToolUse")))
    io.hook(repo / ".mycelium", repo, "antigravity-app", json.dumps(payload))
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", "antigravity-app", "s"))
    assert obs["status"] == "edit" and "single_path" not in obs, obs


def test_digest_probe_timeout_still_leaves_time_for_the_unknown_bytes_observation(app_project, monkeypatch):
    """Review P2 (Codex): a probe that runs to its deadline must leave the edit
    observation its minimum, so the edit is still observed with unknown bytes."""
    home, repo, payload, db, session = app_project
    _running_edit(app_project)
    clock = [1000.0]
    monkeypatch.setattr(ag.time, "monotonic", lambda: clock[0])

    def to_deadline(path, deadline=None, **_):
        clock[0] = max(clock[0], deadline) + 0.01  # a real probe overshoots a little
        return None
    monkeypatch.setattr(ag, "file_sha256", to_deadline)
    ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    (edit,) = observations
    assert edit["changes"]["edited"][0]["after"]["sha256"] is None, edit


def test_edit_post_after_its_interval_expired_claims_no_bytes(tmp_path):
    """Review P2 (Codex): after a partial turn-end failure, the adapter's suppression
    may not have advanced although this call's interval was expired. A late edit
    Post must not hash bytes a later call may have written, nor be marked single-path."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".mycelium/io").mkdir(parents=True)
    target = repo / "notes.txt"
    payload = {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Write",
               "tool_use_id": "t1", "cwd": str(repo), "tool_input": {"file_path": str(target)},
               "tool_response": {"success": True, "exit_code": 0, "mycelium_single_path_edit": True}}
    io.hook(repo / ".mycelium", repo, "antigravity-app", json.dumps(dict(payload, hook_event_name="PreToolUse")))
    io.turn_end(repo / ".mycelium", host="antigravity-app", session="s")
    target.write_text("bytes from a later call")
    io.hook(repo / ".mycelium", repo, "antigravity-app", json.dumps(payload))
    edits = [o for o in io._read_lines(io.observations_path(repo / ".mycelium", "antigravity-app", "s"))
             if o.get("status") == "edit"]
    for obs in edits:
        assert all(w["after"]["sha256"] is None for w in obs["changes"]["edited"]), obs
        assert "single_path" not in obs, obs


# ---- Write a script, then run it: the App's edit callback always finds its row running ---------
#
# Live App 2.36.0 (audits ag-0.11.0-1 and -2): every write_file/edit_file PostToolUse found its
# step row still RUNNING, so the edit's interval stayed open until Stop recovery. The command that
# ran the script next was therefore journaled beside the edit, and its output got `shared`
# attribution. The App's store showed each edit DONE before that command's PreToolUse.

SCRIPT = ("import csv\nrows = list(csv.reader(open('data/x.csv')))\n"
          "open('out.csv', 'w').write('rows\\n%d\\n' % len(rows))\n")


def _write_script(app_project, *, step=7, name="write_file", done=True, row=None, on_disk=SCRIPT,
                  host=ag.APP_HOST, args=None):
    """Step STEP edits analysis.py; its callback finds the row RUNNING (as in every live App run).
    With DONE the row is then committed (before the next call's Pre), else it stays RUNNING."""
    from test_antigravity_app_native import edit_payload, replace_args
    from antigravity_app_store import EDIT_EDIT, EDIT_OVERWRITE
    home, repo, payload, db, session = app_project
    script = repo / "analysis.py"
    if args is None:
        args = (replace_args(str(script)) if name == "edit_file" else
                {"Path": str(script), "Content": SCRIPT, "Overwrite": True})
    shape = dict(name=name, args=args, call_id=f"call-edit-{step}",
                 kind=EDIT_EDIT if name == "edit_file" else EDIT_OVERWRITE)
    call = {"stepIdx": step, "toolCall": {"name": name, "args": args}}
    ag.pre_tool_use(dict(payload, **call), host)
    db.put(step, edit_payload(str(script), step=step, status=2, **shape))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=host)
    script.write_text(on_disk)
    if done:
        db.put(step, row if row is not None else edit_payload(str(script), step=step, **shape))
    return call


def _run_script(app_project, *, step=9, between=None, host=ag.APP_HOST):
    from test_antigravity_app_native import command_payload
    home, repo, payload, db, session = app_project
    call = app_command_call(step)
    ag.pre_tool_use(dict(payload, **call), host)
    if between:
        between()
    run_analysis(repo)
    db.put(step, command_payload(str(repo), step=step, command="python3 analysis.py", call_id=f"call-{step}"))
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=host)
    observations = io._read_lines(io.observations_path(repo / ".mycelium", host, session))
    (command,) = [o for o in observations if o["observation_id"] == f"{host}:{ag.observer_call_id(step)}"]
    return command, observations


def _edit_observations(observations, step=7, host=ag.APP_HOST):
    return [o for o in observations if o["observation_id"] == f"{host}:{ag.observer_call_id(step)}"]


def test_app_script_written_then_run_gives_its_output_a_sole_certain_producer(app_project):
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    command, observations = _run_script(app_project)
    assert (command["status"], command["overlapping"]) == ("no-known-overlap", []), command
    (edit,) = _edit_observations(observations)
    assert (edit["status"], edit["outcome"], edit.get("single_path")) == ("edit", "success", True), edit
    (written,) = edit["changes"]["edited"]
    assert written["path"] == "analysis.py"
    import hashlib
    assert written["after"]["sha256"] == hashlib.sha256(SCRIPT.encode()).hexdigest()  # Content, proven
    # The edit closed before the command's interval opened, in the journal's own order.
    assert edit["journal"]["post_seq"] < command["journal"]["pre_seq"], (edit["journal"], command["journal"])
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), write
    # Stop recovery credits the edit's activity but never observes it a second time.
    append(Path(payload["transcriptPath"]), step_index=9, source="MODEL", type="GENERIC", status="DONE")
    ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert len(_edit_observations(observations)) == 1
    assert _native_state(repo)["turns"]["0"]["actions"].get(f"7:{ag.ACTIVITY_HOOK}") == "done"
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), write


def test_app_edit_file_closed_at_the_next_pre_records_its_bytes_unknown(app_project):
    """No Content digest ties an edit_file to bytes: its path is recorded as written, unhashed,
    as Stop recovery would. The command's output still gets its sole producer."""
    home, repo, payload, db, session = app_project
    _write_script(app_project, name="edit_file")
    command, observations = _run_script(app_project)
    assert command["status"] == "no-known-overlap", command
    (edit,) = _edit_observations(observations)
    assert edit["changes"]["edited"] == [{"path": "analysis.py", "after": {"sha256": None,
                                                                           "hash_status": "unavailable"}}]
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), write


def test_app_write_file_whose_file_no_longer_holds_its_content_is_closed_with_bytes_unknown(app_project):
    home, repo, payload, db, session = app_project
    _write_script(app_project, on_disk=SCRIPT + "# changed by something else\n")
    command, observations = _run_script(app_project)
    (edit,) = _edit_observations(observations)
    assert edit["changes"]["edited"][0]["after"]["sha256"] is None, edit
    assert command["status"] == "no-known-overlap", command


@pytest.mark.parametrize("case", ["still-running", "failed", "outside-root", "protected", "other-step",
                                  "unrecognised-shape", "no-time", "protected-case-alias"])
def test_app_edit_not_proven_done_before_the_next_pre_keeps_the_command_shared(app_project, monkeypatch, case):
    """Only the App's own record of a completed, verified edit of this root closes it early (the
    store's Path is authoritative, as for Stop recovery). Anything else leaves the interval
    open, and the command that ran beside it stays `shared`."""
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    script = repo / "analysis.py"
    args = {"Path": str(script), "Content": SCRIPT, "Overwrite": True}
    outside, protected = str(home / "elsewhere.py"), str(repo / ".living/notes.md")
    alias = str(repo / ".Living/notes.md")  # `.living` on a case-insensitive volume
    rows = {"failed": edit_payload(str(script), step=7, status=7, result=False, args=args),
            "protected-case-alias": edit_payload(alias, step=7, args=dict(args, Path=alias)),
            "outside-root": edit_payload(outside, step=7, args=dict(args, Path=outside)),
            "protected": edit_payload(protected, step=7, args=dict(args, Path=protected)),
            "other-step": edit_payload(str(script), step=6, args=args),
            "unrecognised-shape": edit_payload(str(script), step=7, args=dict(args, Mode="x"))}
    if case == "no-time":
        monkeypatch.setattr(ag, "APP_PRE_EDIT_CLOSE_RESERVE_SECONDS", ag.PRE_TOOL_SECONDS)
    if case == "protected-case-alias" and not _case_insensitive(repo):
        pytest.skip("`.Living` aliases `.living` only on a case-insensitive volume")
    _write_script(app_project, done=case != "still-running", row=rows.get(case))
    command, observations = _run_script(app_project)
    assert [o["call"] for o in command["overlapping"]] == [ag.observer_call_id(7)], command
    assert _edit_observations(observations) == []
    assert index_status(repo, "out.csv")["attribution"] == "shared"


def test_app_edit_closed_only_in_its_own_work_cycle_and_root(app_project):
    """An open edit of another session (an earlier work cycle) is never closed by this one's Pre."""
    home, repo, payload, db, session = app_project
    state_dir = repo / ".mycelium"
    io.pre(state_dir, host=ag.APP_HOST, session="a-different-session", call_id=ag.observer_call_id(7),
           tool="Write", repo_root=repo)
    from test_antigravity_app_native import edit_payload
    db.put(7, edit_payload(str(repo / "analysis.py"), step=7))
    command, observations = _run_script(app_project)
    assert [o["call"] for o in command["overlapping"]] == [ag.observer_call_id(7)], command
    assert _edit_observations(observations) == []  # nor closed under this session's name


def test_ide_pre_never_reads_an_app_store(project, monkeypatch):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    monkeypatch.setattr(ag.app_store, "recover_edits", lambda *a, **k: pytest.fail("IDE read the App store"))
    ag.pre_tool_use(dict(payload, stepIdx=1, toolCall={"name": "write_to_file", "args": {
        "TargetFile": str(repo / "analysis.py")}}))
    ag.pre_tool_use(dict(payload, **command_call(repo, 2)))


def test_app_late_edit_callback_after_an_early_close_credits_activity_without_a_second_observation(app_project):
    from test_antigravity_app_native import edit_payload
    from antigravity_app_store import EDIT_OVERWRITE
    home, repo, payload, db, session = app_project
    call = _write_script(app_project)
    _run_script(app_project)
    (repo / "analysis.py").write_text("bytes from a later call\n")
    # The callback is redelivered once the row is committed: activity credit only.
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    assert _native_state(repo)["turns"]["0"]["actions"].get(f"7:{ag.ACTIVITY_HOOK}") == "done"
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    (edit,) = _edit_observations(observations)
    import hashlib
    assert edit["changes"]["edited"][0]["after"]["sha256"] == hashlib.sha256(SCRIPT.encode()).hexdigest()


def test_app_sequential_edits_are_each_closed_by_the_next_calls_pre(app_project):
    """Live run ag-0.11.0-2, turn 135: three edit_file steps, then the command that ran them."""
    from test_antigravity_app_native import edit_payload, replace_args
    from antigravity_app_store import EDIT_EDIT
    home, repo, payload, db, session = app_project
    for step in (5, 6, 7):
        target = repo / f"part{step}.py"
        args = replace_args(str(target))
        call = {"stepIdx": step, "toolCall": {"name": "edit_file", "args": args}}
        ag.pre_tool_use(dict(payload, **call), ag.APP_HOST)
        row = dict(name="edit_file", args=args, kind=EDIT_EDIT, call_id=f"call-edit-{step}")
        db.put(step, edit_payload(str(target), step=step, status=2, **row))
        ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
        target.write_text("new text\n")
        db.put(step, edit_payload(str(target), step=step, **row))
    command, observations = _run_script(app_project, step=9)
    assert command["status"] == "no-known-overlap", command
    edits = {o["observation_id"]: o for o in observations if o["status"] == "edit"}
    assert sorted(edits) == [f"{ag.APP_HOST}:{ag.observer_call_id(s)}" for s in (5, 6, 7)]
    # Each was closed by the next call's Pre, so the edits do not overlap one another either.
    assert all(o["overlapping"] == [] for o in edits.values()), edits
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), write


def test_app_wrapper_closes_the_settled_edit_within_its_bound_and_still_answers_allow(app_project):
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    call = app_command_call(9)
    result, elapsed = run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    assert (result.returncode, result.stdout) == (0, ALLOW) and elapsed < HARD_BOUND
    journal = io._read_lines(repo / ".mycelium/io/calls.ndjson")
    order = [(r["ev"], r["call"]) for r in journal if r.get("ev") in ("pre", "post")]
    assert order[-2:] == [("post", ag.observer_call_id(7)), ("pre", ag.observer_call_id(9))], order
    assert list((repo / ".mycelium/io/pre").rglob("*.snap")), "the command's own snapshot was still taken"


def test_app_append_closed_at_the_next_pre_records_its_bytes_unknown(app_project):
    """#192's exact append shape: Content is only the appended text, so it proves no bytes."""
    home, repo, payload, db, session = app_project
    script = repo / "analysis.py"
    _write_script(app_project, args={"Path": str(script), "Content": "# appended\n", "Append": True},
                  on_disk=SCRIPT + "# appended\n")
    command, observations = _run_script(app_project)
    assert command["status"] == "no-known-overlap", command
    (edit,) = _edit_observations(observations)
    assert edit["changes"]["edited"][0]["after"]["sha256"] is None, edit
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), write


@pytest.fixture
def cli_project(project):
    from test_antigravity_cli import CLI_ROOT, CliStore
    from test_antigravity_app import CID as CLI_CID
    home, repo = project
    transcript, payload = native(home, repo, parts=CLI_ROOT, cid=CLI_CID)
    ag.dispatch("PreInvocation", payload, host=ag.CLI_HOST)
    db = CliStore(home, cid=CLI_CID)
    yield home, repo, payload, db, f"{CLI_CID}-turn-0"
    db.close()


def test_cli_script_written_then_run_reads_the_cli_store_only(cli_project):
    """The CLI host closes a settled edit from its own store, never the App's."""
    home, repo, payload, db, session = cli_project
    _write_script(cli_project, host=ag.CLI_HOST)
    command, observations = _run_script(cli_project, host=ag.CLI_HOST)
    assert command["status"] == "no-known-overlap", command
    assert len(_edit_observations(observations, host=ag.CLI_HOST)) == 1
    write = index_status(repo, "out.csv")
    assert (write["attribution"], write["record"]["status"]) == ("sole", "current-in-record"), write


# ---- Review round: bounds, exact steps, publish-once ----------------------------------------


def test_app_append_whose_file_holds_only_the_appended_text_still_records_its_bytes_unknown(app_project):
    """An append to an empty file leaves exactly its Content on disk; that is still no proof."""
    home, repo, payload, db, session = app_project
    script = repo / "analysis.py"
    _write_script(app_project, args={"Path": str(script), "Content": "# appended\n", "Append": True},
                  on_disk="# appended\n")
    ag.pre_tool_use(dict(payload, **app_command_call(9)), ag.APP_HOST)
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    (edit,) = _edit_observations(observations)
    assert edit["changes"]["edited"][0]["after"]["sha256"] is None, edit


def test_app_edit_under_a_nested_root_is_not_closed_for_the_outer_root(app_project):
    from test_antigravity_app import CID
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    (root,) = ag.roots_for(payload)
    inner = root / "sub"
    inner.mkdir()
    target = inner / "analysis.py"
    args = {"Path": str(target), "Content": SCRIPT, "Overwrite": True}
    ag.pre_tool_use(dict(payload, stepIdx=7, toolCall={"name": "write_file", "args": args}), ag.APP_HOST)
    target.write_text(SCRIPT)
    db.put(7, edit_payload(str(target), step=7, args=args))
    deadline = time.monotonic() + ag.PRE_TOOL_SECONDS
    assert ag.close_settled_app_edits(CID, root, [root, inner], session, 0, 9, deadline) == []
    assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, deadline) == [7]


def test_app_late_callback_after_an_early_close_whose_observation_was_lost_adds_none(app_project, monkeypatch):
    """The early close reached the journal but its observation append failed. The late callback
    must not close the edit again: it would hash the file now, after the command rewrote it, and
    reuse the early journal end (first post wins), claiming the command's bytes as the edit's."""
    home, repo, payload, db, session = app_project
    call = _write_script(app_project, name="edit_file")
    real = io.append_line

    def lose_edit_observations(path, record, **kwargs):
        if record.get("status") == "edit":
            raise OSError("disk full")
        return real(path, record, **kwargs)

    monkeypatch.setattr(io, "append_line", lose_edit_observations)
    ag.pre_tool_use(dict(payload, **app_command_call(9)), ag.APP_HOST)
    monkeypatch.setattr(io, "append_line", real)
    (repo / "analysis.py").write_text("bytes the command wrote\n")
    ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    assert _native_state(repo)["turns"]["0"]["actions"].get(f"7:{ag.ACTIVITY_HOOK}") == "done"
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    assert _edit_observations(observations) == []
    journal = io._read_lines(repo / ".mycelium/io/calls.ndjson")
    assert [r["ev"] for r in journal if r.get("call") == ag.observer_call_id(7)] == ["pre", "post"]


def test_app_two_closers_racing_for_one_edit_publish_once(app_project, monkeypatch):
    """A parallel PreToolUse (or the late callback) closes the edit between this close's check
    and its post: the journal's `once` makes the second post a no-op."""
    from test_antigravity_app import CID
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    (root,) = ag.roots_for(payload)
    real = io.post

    def racing(*args, **kwargs):
        monkeypatch.setattr(io, "post", real)
        real(*args, **dict(kwargs, expected_sha256=None, bytes_unknown=True))  # the other closer
        return real(*args, **kwargs)

    monkeypatch.setattr(io, "post", racing)
    deadline = time.monotonic() + ag.PRE_TOOL_SECONDS
    assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, deadline) == []
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.APP_HOST, session))
    (edit,) = _edit_observations(observations)
    assert edit["changes"]["edited"][0]["after"]["sha256"] is None  # the first closer's record
    journal = io._read_lines(repo / ".mycelium/io/calls.ndjson")
    assert [r["ev"] for r in journal if r.get("call") == ag.observer_call_id(7)] == ["pre", "post"]


def test_app_early_close_bounds_its_store_copy_by_the_spare_time(app_project, monkeypatch):
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    seen = []
    real = ag.app_store._copy
    monkeypatch.setattr(ag.app_store, "_copy", lambda s, t, d: (seen.append(d), real(s, t, d))[1])
    deadline = time.monotonic() + ag.PRE_TOOL_SECONDS
    ag.pre_tool_use(dict(payload, **app_command_call(9)), ag.APP_HOST, deadline=deadline)
    # The test store never checkpoints: the database and its WAL are each copied, both bounded.
    assert len(seen) == 2 and all(d is not None and d <= deadline - 0.5 for d in seen), (seen, deadline)


def test_store_snapshot_past_its_deadline_gives_up_and_leaves_no_copy(app_project, monkeypatch, tmp_path):
    import tempfile
    from test_antigravity_app import CID
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(ag.app_store.Unverified, match="no time left"):
        ag.app_store.recover_edits(CID, 6, 7, seconds=0, bound_snapshot=True)
    assert not list(tmp_path.glob("mycelium-app-store-*"))


def test_app_close_reads_only_the_open_edit_steps(app_project, monkeypatch):
    """Rows nobody asked about (edits already closed) cannot use up the scan's row bound and
    hide the edit that is ready to close."""
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    stuck = repo / "stuck.py"
    stuck_args = {"Path": str(stuck), "Content": "x = 1\n", "Overwrite": True}
    ag.pre_tool_use(dict(payload, stepIdx=3, toolCall={"name": "write_file", "args": stuck_args}),
                    ag.APP_HOST)
    db.put(3, edit_payload(str(stuck), step=3, status=2, args=stuck_args))  # never completes
    for step in (4, 5, 6):  # completed edits of this conversation that are not open
        other = repo / f"other{step}.py"
        db.put(step, edit_payload(str(other), step=step, args={"Path": str(other), "Content": "y\n",
                                                                "Overwrite": True}))
    monkeypatch.setattr(ag.app_store, "MAX_SCAN_ROWS", 1)
    _write_script(app_project)
    command, observations = _run_script(app_project)
    assert len(_edit_observations(observations)) == 1
    assert [o["call"] for o in command["overlapping"]] == [ag.observer_call_id(3)], command


def test_app_edit_left_open_is_looked_up_at_only_a_few_later_calls(app_project, monkeypatch):
    """Each lookup copies the whole store: a failed or never-completing edit must not make every
    later call of the turn pay for it."""
    home, repo, payload, db, session = app_project
    _write_script(app_project, done=False)
    calls = []
    real = ag.app_store.recover_edits
    monkeypatch.setattr(ag.app_store, "recover_edits", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
    for step in range(9, 14):
        ag.pre_tool_use(dict(payload, **app_command_call(step)), ag.APP_HOST)
    assert len(calls) == 3


def test_store_copy_stops_mid_file_at_its_deadline():
    import io as stdio

    class Slow(stdio.BytesIO):
        def read(self, size=-1):
            time.sleep(0.05)
            return super().read(size)

    chunk = ag.app_store.SNAPSHOT_CHUNK
    sink = stdio.BytesIO()
    with pytest.raises(ag.app_store.Unverified, match="no time left"):
        ag.app_store._copy(Slow(b"x" * chunk * 20), sink, time.monotonic() + 0.2)
    assert 0 < len(sink.getvalue()) < chunk * 20


def _case_insensitive(directory):
    """Whether `directory` (holding `.living`) is on a case-insensitive volume."""
    return (Path(directory) / ".LIVING").exists()


def test_protected_part_follows_the_directory_on_disk(tmp_path):
    """A case variant of a protected name is protected only as an alias of that directory on
    disk. A directory actually named `.Agents` or `.Living` is project data, watched by the
    command observer like any other, so the adapter must observe edits there too."""
    root = tmp_path / "root"
    (root / ".living").mkdir(parents=True)
    for relative in ("", ".living/notes.md", ".agents/x.py", ".mycelium/io/calls.ndjson"):
        assert ag.protected_part(root, Path(relative)), relative
    assert not ag.protected_part(root, Path("analysis.py"))
    assert not ag.protected_part(root, Path(".Agents/x.py"))  # nothing there yet: a new directory
    (root / ".Agents").mkdir()
    assert not ag.protected_part(root, Path(".Agents/x.py"))  # `.agents` does not exist
    if _case_insensitive(root):
        assert ag.protected_part(root, Path(".Living/notes.md"))  # the same directory as `.living`
    else:
        (root / ".Living").mkdir()  # a second, distinct directory
        assert not ag.protected_part(root, Path(".Living/notes.md"))


def test_app_edit_in_a_directory_only_named_like_a_protected_one_is_closed_early(app_project):
    """`.Agents` here is not `.agents`: the edit's interval opens at its Pre and closes at the
    next call's, so the command after it is not left `shared` with it."""
    from test_antigravity_app import CID
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    target = repo / ".Agents" / "tool.py"
    target.parent.mkdir()
    args = {"Path": str(target), "Content": "x = 1\n", "Overwrite": True}
    ag.pre_tool_use(dict(payload, stepIdx=7, toolCall={"name": "write_file", "args": args}), ag.APP_HOST)
    target.write_text("x = 1\n")
    db.put(7, edit_payload(str(target), step=7, args=args))
    (root,) = ag.roots_for(payload)
    assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, time.monotonic() + 1.5) == [7]


def test_edit_unobserved_follows_the_directory_on_disk(tmp_path):
    """Only the root itself and `.living`/`.mycelium` (or an on-disk alias of them) go
    unobserved; the other protected folders are observed, though they earn no credit."""
    root = tmp_path / "root"
    (root / ".living").mkdir(parents=True)
    for relative in ("", ".living/notes.md", ".mycelium/io/calls.ndjson"):
        assert ag.edit_unobserved(root, Path(relative)), relative
    for relative in (".agents/x.py", "_agents/x.py", ".agent/x.py", "analysis.py"):
        assert not ag.edit_unobserved(root, Path(relative)), relative
    if _case_insensitive(root):
        assert ag.edit_unobserved(root, Path(".Living/notes.md"))


def test_app_edit_in_a_protected_folder_the_observer_walks_is_closed_early(app_project):
    """`.agents` earns no credit but is observed, so a settled edit there is closed at the next
    call's PreToolUse like any other, not left open (and `shared`) until Stop."""
    from test_antigravity_app import CID
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    target = repo / AGENT_FILE
    target.parent.mkdir(parents=True)
    args = {"Path": str(target), "Content": "x = 1\n", "Overwrite": True}
    ag.pre_tool_use(dict(payload, stepIdx=7, toolCall={"name": "write_file", "args": args}), ag.APP_HOST)
    target.write_text("x = 1\n")
    db.put(7, edit_payload(str(target), step=7, args=args))
    (root,) = ag.roots_for(payload)
    assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, time.monotonic() + 1.5) == [7]


def test_app_edit_through_a_case_alias_of_living_opens_no_interval_and_earns_no_credit(app_project):
    """`.Living/notes.md` on a case-insensitive volume is `.living/notes.md`: neither the edit's
    PreToolUse nor its callback or Stop recovery treats it as project work."""
    home, repo, payload, db, session = app_project
    if not _case_insensitive(repo):
        pytest.skip("needs a case-insensitive volume")
    _running_edit(app_project, path=".Living/notes.md")
    journal = io._read_lines(repo / ".mycelium/io/calls.ndjson") if (repo / ".mycelium/io/calls.ndjson").exists() else []
    assert not [r for r in journal if r.get("call") == ag.observer_call_id(7)]
    ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    assert _native_state(repo)["turns"]["0"]["actions"].get(f"7:{ag.ACTIVITY_HOOK}") is None


def test_app_close_reads_no_journal_through_a_linked_io_directory(app_project, monkeypatch):
    from test_antigravity_app import CID
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    io_dir = repo / ".mycelium" / "io"
    moved = repo.parent / "io-elsewhere"
    io_dir.rename(moved)
    io_dir.symlink_to(moved, target_is_directory=True)
    monkeypatch.setattr(ag.app_store, "recover_edits", lambda *a, **k: pytest.fail("read through a link"))
    (root,) = ag.roots_for(payload)
    assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, time.monotonic() + 1.5) == []


def test_edit_observation_behind_a_linked_directory_is_not_trusted(app_project):
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    _run_script(app_project)  # closes the edit early, with its observation
    assert ag.edit_observation_recorded(repo, ag.APP_HOST, session, 7)
    obs_dir = io.observations_path(repo / ".mycelium", ag.APP_HOST, session).parent
    moved = repo.parent / "obs-elsewhere"
    obs_dir.rename(moved)
    obs_dir.symlink_to(moved, target_is_directory=True)
    assert not ag.edit_observation_recorded(repo, ag.APP_HOST, session, 7)


def test_lookups_counted_are_only_later_steps_own_pre_tool_use(app_project, monkeypatch):
    """A `start_unknown` pre (written by a Post whose Pre never reached the journal) and a
    late Pre of an earlier step looked nothing up, so they do not use up the edit's tries."""
    home, repo, payload, db, session = app_project
    _write_script(app_project, done=False)
    state_dir = repo / ".mycelium"
    for step in (5, 6):  # earlier steps whose Pre arrives after the edit's
        io.pre(state_dir, host=ag.APP_HOST, session=session, call_id=ag.observer_call_id(step),
               tool="Bash", repo_root=None, snapshot=False)
    io.post(state_dir, host=ag.APP_HOST, session=session, call_id=ag.observer_call_id(8), tool="Bash")
    calls = []
    real = ag.app_store.recover_edits
    monkeypatch.setattr(ag.app_store, "recover_edits", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
    for step in range(9, 14):
        ag.pre_tool_use(dict(payload, **app_command_call(step)), ag.APP_HOST)
    assert len(calls) == 3


def test_once_post_that_cannot_reach_the_journal_publishes_nothing(app_project, monkeypatch):
    """Unable to check for an earlier close, a `once` post leaves the call open for a later
    closer instead of publishing bytes hashed now (a plain post still publishes, unbounded)."""
    import fcntl
    home, repo, payload, db, session = app_project
    state_dir = repo / ".mycelium"
    (repo / "notes.txt").write_text("x\n")
    for step in (7, 8):
        io.pre(state_dir, host=ag.APP_HOST, session=session, call_id=ag.observer_call_id(step),
               tool="Write", repo_root=repo, snapshot=False)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.05)
    fd = os.open(f"{io.journal_path(state_dir)}.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        kwargs = dict(host=ag.APP_HOST, session=session, tool="Write", repo_root=repo,
                      edited=[(str(repo / "notes.txt"), "written")], bytes_unknown=True, single_path=True)
        assert io.post(state_dir, call_id=ag.observer_call_id(7), once=True, **kwargs) is None
        assert io.post(state_dir, call_id=ag.observer_call_id(8), **kwargs) is not None
    finally:
        os.close(fd)
    observations = io._read_lines(io.observations_path(state_dir, ag.APP_HOST, session))
    assert [o["observation_id"] for o in observations] == [f"{ag.APP_HOST}:{ag.observer_call_id(8)}"]


def test_early_close_lock_waits_stop_where_the_reserve_starts(app_project, monkeypatch):
    """A busy journal cannot make the close eat the reserve kept for the call's own interval."""
    import fcntl
    from test_antigravity_app import CID
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    (root,) = ag.roots_for(payload)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 2.0)
    fd = os.open(f"{io.journal_path(repo / '.mycelium')}.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        start = time.monotonic()
        deadline = start + ag.PRE_TOOL_SECONDS
        assert ag.close_settled_app_edits(CID, root, [root], session, 0, 9, deadline) == []
        assert time.monotonic() < deadline - ag.APP_PRE_EDIT_CLOSE_RESERVE_SECONDS + 0.2
    finally:
        os.close(fd)
    assert io._LOCK_DEADLINE is None


def test_store_snapshot_whose_last_read_ran_past_its_deadline_gives_up(app_project, monkeypatch, tmp_path):
    from test_antigravity_app import CID
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    real = ag.app_store._copy

    def slow_last_read(source, target, deadline):
        real(source, target, None)
        time.sleep(max(0.0, deadline - time.monotonic()) + 0.01)

    monkeypatch.setattr(ag.app_store, "_copy", slow_last_read)
    with pytest.raises(ag.app_store.Unverified, match="no time left"):
        ag.app_store.recover_edits(CID, 6, 7, seconds=0.2, bound_snapshot=True)


def test_store_snapshot_in_use_is_registered_for_the_deadline_handler(app_project):
    """The PreToolUse deadline handler exits without unwinding; it removes the live copies."""
    from test_antigravity_app import CID
    home, repo, payload, db, session = app_project
    _write_script(app_project)
    seen = []

    def work(connection):
        seen.extend(ag.app_store._LIVE_SNAPSHOTS)
        ag.app_store.discard_snapshots()
        return None

    ag.app_store._session(CID, work)
    assert len(seen) == 1 and not Path(seen[0]).exists()
    assert not ag.app_store._LIVE_SNAPSHOTS


@pytest.mark.parametrize("folder", [".Living", ".Agents"])
def test_ide_edit_pre_and_post_agree_on_a_case_variant_of_a_protected_folder(project, folder):
    """The IDE's Pre and Post apply one rule: an alias of `.living` (a case-insensitive volume)
    is neither journaled nor observed; a folder only named like `.agents` is both."""
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    if folder == ".Living" and not _case_insensitive(repo):
        pytest.skip("`.Living` aliases `.living` only on a case-insensitive volume")
    target = repo / folder / "notes.md"
    target.parent.mkdir(exist_ok=True)
    call = {"stepIdx": 1, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **call)), env={"HOME": str(home)})
    target.write_text("x\n")
    append(transcript, step_index=1, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **call))
    store = io.observations_path(repo / ".mycelium", ag.HOST, f"{CID}-turn-0")
    observations = io._read_lines(store) if store.exists() else []
    journal = repo / ".mycelium/io/calls.ndjson"
    events = [r["ev"] for r in (io._read_lines(journal) if journal.exists() else [])
              if r.get("call") == ag.observer_call_id(1)]
    if folder == ".Living":
        assert (observations, events) == ([], [])
    else:
        assert [o["status"] for o in observations] == ["edit"] and events == ["pre", "post"], events


# ---- Edits whose path reaches a watched file indirectly ----------------------------------------
#
# The command observer walks `data/x.csv` under its own name. An edit that reaches that file by
# another path (the root spelled through a case alias, a symbolic link inside or outside the
# checkout, or a hard link from `.living` or from outside) opened no observer interval: exact
# containment failed, or the path named `.living`, which the walk skips. A command running beside
# the edit then recorded the edit's bytes as its own sole, current-in-record write.

WATCHED = "data/x.csv"
INDIRECT_SHAPES = ["root-alias", "dir-link", "living-link", "living-hard-link", "outside-link",
                   "outside-hard-link"]


def indirect_edit_path(repo, shape):
    """The path an edit names for ``shape``: each one writes `data/x.csv`'s bytes."""
    watched = repo / WATCHED
    outside = repo.parent / "elsewhere"
    outside.mkdir(exist_ok=True)
    if shape == "root-alias":
        alias = repo.parent / (repo.name[0].swapcase() + repo.name[1:])
        if not (alias / WATCHED).exists():
            pytest.skip("the root's case alias reaches it only on a case-insensitive volume")
        return alias / WATCHED
    if shape == "dir-link":
        (repo / "link").symlink_to("data", target_is_directory=True)
        return repo / "link" / "x.csv"
    if shape == "living-link":
        (repo / ".living" / "x.csv").symlink_to(os.path.join("..", WATCHED))
        return repo / ".living" / "x.csv"
    if shape == "living-hard-link":
        os.link(watched, repo / ".living" / "x.csv")
        return repo / ".living" / "x.csv"
    if shape == "outside-link":
        (outside / "x.csv").symlink_to(watched)
        return outside / "x.csv"
    if shape == "outside-hard-link":
        os.link(watched, outside / "x.csv")
        return outside / "x.csv"
    raise AssertionError(shape)


def write_in_place(path, text):
    """Rewrite a file's bytes through ``path`` without replacing its inode (or link)."""
    with open(path, "r+") as stream:
        stream.truncate(0)
        stream.write(text)


def assert_command_shared_with_indirect_edit(repo, call, shape):
    """The command ran beside the edit: never the sole writer of the bytes the edit wrote."""
    (write,) = command_writes(repo, WATCHED, call)
    assert write["attribution"] == "shared", write
    if "hard-link" not in shape and shape != "living-link":
        # The edit observation names the watched file, so the command's write of it is not
        # proven current either. A hard-linked edit names its own link, so the index cannot see
        # the watched name change under it, and a `.living` link's edit is still open (its Post
        # was refused): only the overlap marks the command's write.
        assert write["record"]["status"] != "current-in-record", write


def unlink_living_link(target, shape):
    """Any link in `.living` turns every base hook off, the command observer's Post included, so
    a link there can let a command claim the edit's bytes only once it is gone again."""
    if shape == "living-link":
        target.unlink()


def assert_edit_observed_without_bytes(repo, host, session, step):
    """The edit's interval closed with an edit observation that claims no bytes and vouches for no
    other path, and no open marker is left behind."""
    edits = [o for o in io._read_lines(io.observations_path(repo / ".mycelium", host, session))
             if o["observation_id"] == f"{host}:{ag.observer_call_id(step)}"]
    assert [(o["status"], o["outcome"]) for o in edits] == [("edit", "success")], edits
    assert not edits[0].get("single_path"), edits
    assert all(w["after"]["sha256"] is None for w in edits[0]["changes"]["edited"]), edits
    assert not [p for p in (repo / ".mycelium/io/open").rglob("*") if p.is_file()]
    return edits[0]


@pytest.mark.parametrize("shape", INDIRECT_SHAPES)
def test_ide_edit_reaching_a_watched_file_indirectly_leaves_the_command_shared(project, shape):
    home, repo = project
    transcript, payload = native(home, repo)
    ag.dispatch("PreInvocation", payload)
    # Made during the work cycle: a link in `.living` turns lifecycle tracking off at startup.
    target = indirect_edit_path(repo, shape)
    run_wrapper(json.dumps(dict(payload, **command_call(repo, 1))), env={"HOME": str(home)})
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(payload, error="", **command_call(repo, 1)))
    edit = {"stepIdx": 2, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(target)}}}
    run_wrapper(json.dumps(dict(payload, **edit)), env={"HOME": str(home)})
    write_in_place(target, "a\n2\n3\n")
    append(transcript, step_index=2, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("PostToolUse", dict(payload, error="", **edit))
    unlink_living_link(target, shape)
    run_analysis(repo)
    transcript.write_text("\n".join(json.dumps(r) for r in (
        USER, {"step_index": 1, "source": "MODEL", "type": "RUN_COMMAND", "status": "DONE", "exit_code": 0},
        {"step_index": 2, "source": "MODEL", "type": "CODE_ACTION", "status": "DONE"})) + "\n")
    ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3))
    assert_command_shared_with_indirect_edit(repo, 1, shape)
    if shape != "living-link":  # its Post was refused with every base hook: still open, shared
        assert_edit_observed_without_bytes(repo, ag.HOST, f"{CID}-turn-0", 2)
    assert f"2:{ag.ACTIVITY_HOOK}" not in turn_actions(repo, ag.HOST)  # never credited through it


@pytest.mark.parametrize("recovered", [False, True], ids=["callback", "stop-recovery"])
@pytest.mark.parametrize("shape", INDIRECT_SHAPES)
def test_app_edit_reaching_a_watched_file_indirectly_leaves_the_command_shared(app_project, shape, recovered):
    from test_antigravity_app_native import command_payload, edit_args, edit_payload
    home, repo, payload, db, session = app_project
    target = indirect_edit_path(repo, shape)
    command = app_command_call(5)
    run_wrapper(json.dumps(dict(payload, **command)), host=ag.APP_HOST, env={"HOME": str(home)})
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.APP_HOST, env={"HOME": str(home)})
    if recovered:  # the callback arrives while the step row is still running
        db.put(7, edit_payload(str(target), step=7), status=2)
        ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    write_in_place(target, "synthetic content")
    db.put(7, edit_payload(str(target), step=7))
    if not recovered:
        ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
    else:
        append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    unlink_living_link(target, shape)
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    ag.dispatch("PostToolUse", dict(payload, error="", **command), host=ag.APP_HOST)
    if recovered:
        ag.dispatch("Stop", _stop(payload), host=ag.APP_HOST)
    assert_command_shared_with_indirect_edit(repo, 5, shape)
    if shape != "living-link":  # its callback was refused with every base hook: closed at Stop
        assert_edit_observed_without_bytes(repo, ag.APP_HOST, session, 7)
    assert f"7:{ag.ACTIVITY_HOOK}" not in turn_actions(repo, ag.APP_HOST)


@pytest.mark.parametrize("shape", INDIRECT_SHAPES)
def test_app_edit_reaching_a_watched_file_indirectly_is_closed_early(app_project, shape):
    """The early close at the next call's PreToolUse places the edit as its PreToolUse did, so the
    interval it opened is closed then (bytes unknown), not left open until Stop."""
    from test_antigravity_app import CID as APP_CID
    from test_antigravity_app_native import edit_payload
    home, repo, payload, db, session = app_project
    target = indirect_edit_path(repo, shape)
    args = {"Path": str(target), "Content": "x = 1\n", "Overwrite": True}
    assert ag.pre_tool_use(dict(payload, stepIdx=7, toolCall={"name": "write_file", "args": args}),
                           ag.APP_HOST)
    write_in_place(target, "x = 1\n")
    db.put(7, edit_payload(str(target), step=7, args=args))
    (root,) = ag.roots_for(payload)
    assert ag.close_settled_app_edits(APP_CID, root, [root], session, 0, 9, time.monotonic() + 1.5) == [7]
    assert_edit_observed_without_bytes(repo, ag.APP_HOST, session, 7)


def test_edit_placement_follows_the_file_the_path_reaches(tmp_path):
    """Which opted-in roots observe an edit, and whether it is named as spelled: only an exact,
    link-free path is (it alone may be credited or hashed); any other path that reaches a root's
    walked files is observed there under the walk's name, and one that may reach any root's
    walked files (a hard-linked file outside every root) is observed in every root."""
    root, other = tmp_path / "proj", tmp_path / "other"
    for directory in (root / "data", root / ".living", other / ".living"):
        directory.mkdir(parents=True)
    for name in ("x.csv", "h.csv", "o.csv"):
        (root / "data" / name).write_text(name)
    (root / ".living/notes.md").write_text("n")
    (tmp_path / "plain.txt").write_text("p")
    (root / "link").symlink_to("data", target_is_directory=True)
    (root / "to-living").symlink_to(".living", target_is_directory=True)
    (root / ".living/x.csv").symlink_to("../data/x.csv")
    os.link(root / "data/h.csv", root / ".living/h.csv")
    os.link(root / "data/o.csv", tmp_path / "outside-h.csv")
    roots = [root, other]

    def observed(raw):
        return {r: (path, direct) for r, (path, direct) in ag.observed_edit_roots(str(raw), roots).items()}

    assert observed(root / "data/x.csv") == {root: (str(root / "data/x.csv"), True)}
    assert observed(root / "data/new.csv") == {root: (str(root / "data/new.csv"), True)}
    assert observed(root / "link/x.csv") == {root: (str(root / "data/x.csv"), False)}
    assert observed(root / "link/new.csv") == {root: (str(root / "data/new.csv"), False)}
    assert observed(root / ".living/x.csv") == {root: (str(root / "data/x.csv"), False)}
    assert observed(root / "data/../data/x.csv") == {root: (str(root / "data/x.csv"), False)}
    # A hard-linked file may be any root's walked file under another name: never hashed.
    assert observed(root / ".living/h.csv") == {r: (str(root / ".living/h.csv"), False) for r in roots}
    assert observed(root / "data/h.csv") == {r: (str(root / "data/h.csv"), False) for r in roots}
    assert observed(tmp_path / "outside-h.csv") == {r: (str(tmp_path / "outside-h.csv"), False) for r in roots}
    (root / "data/y.csv").write_text("y")
    os.link(root / "data/y.csv", other / ".living/x-link.csv")
    # PreToolUse opens intervals in this order: the root the edit lands in first.
    assert list(ag.observed_edit_roots(str(other / ".living/x-link.csv"), roots)) == [other, root]
    # Nothing the walk lists: no interval.
    for raw in (root / ".living/notes.md", root / ".living/new.md", root / "to-living/notes.md",
                tmp_path / "plain.txt", tmp_path / "new.txt", root, "relative/x.csv", 7, None):
        assert observed(raw) == {}, raw
    if (tmp_path / "PROJ").exists():  # a case-insensitive volume
        assert observed(tmp_path / "PROJ/data/x.csv") == {root: (str(root / "data/x.csv"), False)}
        assert observed(tmp_path / "PROJ/.living/notes.md") == {}


def test_edit_placement_follows_a_unicode_normalization_alias_of_the_root(tmp_path):
    import unicodedata
    composed = unicodedata.normalize("NFC", "café")
    root = tmp_path / composed
    (root / "data").mkdir(parents=True)
    decomposed = tmp_path / unicodedata.normalize("NFD", composed)
    if not (decomposed / "data").exists():
        pytest.skip("the decomposed spelling reaches the root only on a normalization-insensitive volume")
    assert ag.observed_edit_roots(str(decomposed / "data/x.csv"), [root]) == {
        root: (str(root / "data/x.csv"), False)}


def test_edit_placement_through_a_link_prefers_the_nested_root(tmp_path):
    outer = tmp_path / "outer"
    inner = outer / "inner"
    (inner / "data").mkdir(parents=True)
    (outer / "to-inner").symlink_to("inner/data", target_is_directory=True)
    assert ag.observed_edit_roots(str(outer / "to-inner/x.csv"), [outer, inner]) == {
        inner: (str(inner / "data/x.csv"), False)}


def test_edit_spelled_under_an_outer_root_through_an_alias_of_a_nested_root_lands_in_it(tmp_path):
    """`/outer/model/x.csv` is spelled exactly under `/outer`, but on a case-insensitive volume it
    is the nested root `/outer/Model`'s file, which only that root's observer walks."""
    outer = tmp_path / "outer"
    inner = outer / "Model"
    (inner / "data").mkdir(parents=True)
    if not (outer / "model").exists():
        pytest.skip("`model` reaches `Model` only on a case-insensitive volume")
    assert ag.observed_edit_roots(str(outer / "model/data/x.csv"), [outer, inner]) == {
        inner: (str(inner / "data/x.csv"), False)}
    assert ag.observed_edit_roots(str(inner / "data/x.csv"), [outer, inner]) == {
        inner: (str(inner / "data/x.csv"), True)}


def test_edit_in_living_whose_links_cannot_be_counted_is_observed(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / ".living").mkdir(parents=True)
    (root / ".living/notes.md").write_text("n")
    target = root / ".living/notes.md"
    assert ag.observed_edit_roots(str(target), [root]) == {}
    real_lstat = os.lstat

    def unreadable(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError(path)
        return real_lstat(path, *args, **kwargs)
    monkeypatch.setattr(ag.os, "lstat", unreadable)
    assert ag.observed_edit_roots(str(target), [root]) == {root: (str(target), False)}


def test_edit_in_a_nested_root_is_also_observed_by_an_outer_root_whose_scope_walks_it(tmp_path):
    """An outer root's `.mycelium/io/scope` `root Model/data` line brings the nested checkout's
    files into the outer walk, so an edit there opens an interval in both roots: its own root
    first, and the outer one with its bytes unknown."""
    outer = tmp_path / "outer"
    inner = outer / "Model"
    for name in ("data", "database", "other", ".git", ".living"):
        (inner / name).mkdir(parents=True)
    (outer / ".mycelium/io").mkdir(parents=True)
    roots = [outer, inner]

    def observed(raw):
        return ag.observed_edit_roots(str(raw), roots)

    target = str(inner / "data/x.csv")
    # Without a scope line the outer walk skips the nested checkout.
    assert observed(target) == {inner: (target, True)}
    (outer / ".mycelium/io/scope").write_text("root Model/data\n")
    assert observed(target) == {inner: (target, True), outer: (target, False)}
    assert list(observed(target)) == [inner, outer]
    for elsewhere in (inner / "other/x.csv", inner / "database/x.csv"):
        assert outer not in observed(elsewhere), elsewhere
    (outer / ".mycelium/io/scope").write_text("root Model\n")
    assert observed(inner / "other/x.csv") == {
        inner: (str(inner / "other/x.csv"), True), outer: (str(inner / "other/x.csv"), False)}
    # Neither walk lists the nested root's own `.living`...
    assert observed(inner / ".living/notes.md") == {}
    # ...unless the outer line starts inside it: the walk starts there.
    (outer / ".mycelium/io/scope").write_text("root Model/.living\n")
    assert observed(inner / ".living/notes.md") == {outer: (str(inner / ".living/notes.md"), False)}
    if (outer / "model").exists():  # a case-insensitive volume
        (outer / ".mycelium/io/scope").write_text("root model/DATA\n")
        assert observed(outer / "model/data/x.csv") == {inner: (target, False), outer: (target, False)}


def test_edit_placement_survives_a_symlink_chain_realpath_cannot_resolve(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    (root / "link").symlink_to("data", target_is_directory=True)

    def too_deep(path, *args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")
    monkeypatch.setattr(ag.os.path, "realpath", too_deep)
    raw = str(root / "link/x.csv")
    assert ag.observed_edit_roots(raw, [root]) == {root: (raw, False)}


@pytest.mark.parametrize("app", [False, True], ids=["ide", "app-callback"])
def test_edit_lint_follows_the_exact_spelling_as_before(project, monkeypatch, app):
    """Auto-lint keeps main's eligibility: an exact, link-free spelling under the root is linted
    even when the file has other names (`edit_target` lints it so at the next PreInvocation
    too); a path through a link is never linted."""
    import auto_lint
    home, repo = project
    monkeypatch.setattr(auto_lint, "linter_opted_in", lambda *args, **kwargs: True)
    linted = []
    real_run_hook = ag.run_hook

    def recording(name, data, *args, **kwargs):
        if name == "mycelium-auto-lint.sh":
            linted.append(data["tool_input"]["file_path"])
            return {}
        return real_run_hook(name, data, *args, **kwargs)
    monkeypatch.setattr(ag, "run_hook", recording)
    (repo / "code").mkdir()
    (repo / "code/fit.py").write_text("x = 1\n")
    os.link(repo / "code/fit.py", home / "fit-elsewhere.py")
    (repo / "link").symlink_to("code", target_is_directory=True)
    edits = {2: repo / "code/fit.py", 3: repo / "link/fit.py"}
    if app:
        from test_antigravity_app import CID as APP_CID
        from test_antigravity_app_native import Store, edit_args, edit_payload
        _, payload = native(home, repo, parts=APP_ROOT, cid=APP_CID)
        ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
        db = Store(home)
        try:
            for step, path in edits.items():
                call = {"stepIdx": step, "toolCall": {"name": "write_file", "args": edit_args(str(path))}}
                db.put(step, edit_payload(str(path), step=step))
                ag.dispatch("PostToolUse", dict(payload, error="", **call), host=ag.APP_HOST)
        finally:
            db.close()
    else:
        transcript, payload = native(home, repo)
        ag.dispatch("PreInvocation", payload)
        for step, path in edits.items():
            append(transcript, step_index=step, source="MODEL", type="CODE_ACTION", status="DONE")
            edit = {"stepIdx": step, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(path)}}}
            ag.dispatch("PostToolUse", dict(payload, error="", **edit))
    assert linted == [str(repo / "code/fit.py")]


def test_edit_referent_survives_a_symlink_chain_realpath_cannot_resolve(monkeypatch, tmp_path):
    def too_deep(path, *args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")
    monkeypatch.setattr(io.os.path, "realpath", too_deep)
    assert io._edit_referent(str(tmp_path / "link/x.csv"), str(tmp_path)) == {
        "path": None, "reason": "edit-target-unknown"}
