"""Antigravity App native command and edit evidence from the App's own step store.

Fixtures are synthetic rows written in the observed App 2.31.0 wire shape: a
``steps`` table (``PRAGMA user_version=1``) whose GENERIC/DONE row carries the
tool call (call ID, name, JSON args), the conversation/source-step origin, the
built-in tool source, a typed ``RunCommand`` result (exit, timeout, sandbox,
command line, cwd, unknown-exit) and the structured terminal block (command,
cwd, explicit exit, stdout). Identifiers are synthetic, not native IDs.
"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

import antigravity_app_store as store
import antigravity_hooks as ag
from test_antigravity_app import (APP_ROOT, CID, IDE_ROOT, USER, app, doubles, home,  # noqa: F401
                                  native_payload, post, stop, write_transcript)

pytestmark = pytest.mark.platform

COMMAND = "python3 analysis.py"
DATA_HOOKS = ["mycelium-data-tracker.sh", "mycelium-post-action.sh"]
OTHER_CID = "0d6c3f8e-2a41-4b7e-8f19-3c5a7e9b1d20"  # synthetic


# ---- Synthetic wire encoding --------------------------------------------------------------------

def varint(n):
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def vi(field, n):
    return varint(field << 3) + varint(n)


def ld(field, payload):
    payload = payload.encode() if isinstance(payload, str) else payload
    return varint(field << 3 | 2) + varint(len(payload)) + payload


def timestamp(ns):
    """A protobuf Timestamp {1: seconds, 2: nanos}."""
    return vi(1, ns // 10**9) + (vi(2, ns % 10**9) if ns % 10**9 else b"")


def step_times(times):
    """Step-metadata timestamps: `times` = (started_ns, completed_ns) gives fields 32 and 8 (as
    real agy and App rows carry them); None keeps the fixed completed_at alone."""
    if times is None:
        return ld(8, vi(1, 1700000000))
    started, completed = times
    return (ld(32, timestamp(started)) if started is not None else b"") + \
        (ld(8, timestamp(completed)) if completed is not None else ld(8, vi(1, 1700000000)))


def command_payload(cwd, *, step=5, exit_code=0, status=3, call_id="call-synthetic-1", name="run_command",
                    command=COMMAND, args=None, cascade=CID, source=None, builtin=1, sandboxed=True,
                    trusted=False, timed_out=False, unknown=False, type_url=store.RUN_COMMAND_TYPE,
                    typed=True, block=True, block_exit="same", block_cwd=None, block_command=None,
                    stdout="Command exited with code 0.\nNo output from the command.", completed=True,
                    header=132, header_status=None, typed_command=None, times=None):
    args = {"CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": "synthetic"} if args is None else args
    source = step if source is None else source
    origin = (vi(2, source) if source else b"") + ld(4, cascade)
    metadata = ld(4, ld(1, call_id) + ld(2, name) + ld(3, json.dumps(args))) + ld(20, origin) + \
        (step_times(times) if completed else b"") + (vi(38, builtin) if builtin else b"")
    sandbox_field = (b"" if sandboxed is None else
                     sandboxed if isinstance(sandboxed, bytes) else
                     ld(3, vi(1, 1) if sandboxed else b""))
    result = (vi(1, exit_code) if exit_code else b"") + (vi(2, 1) if timed_out else b"") + \
        sandbox_field + (vi(4, 1) if trusted else b"") + \
        ld(6, command if typed_command is None else typed_command) + ld(7, cwd) + (vi(8, 1) if unknown else b"")
    terminal = ld(1, command if block_command is None else block_command) + ld(2, cwd if block_cwd is None else block_cwd) + \
        (vi(3, exit_code if block_exit == "same" else block_exit) if block_exit is not None else b"") + ld(4, stdout)
    response = ld(1, "Rendered: " + stdout) + (ld(3, ld(10, ld(3, terminal))) if block else b"") + \
        (ld(6, ld(1, type_url) + ld(2, result)) if typed else b"")
    return (vi(1, header) + vi(4, status if header_status is None else header_status) + ld(5, metadata) +
            ld(140, ld(2, response)))


def edit_args(path):
    return {"Path": path, "Content": "synthetic content", "Overwrite": False}


def edit_payload(path, *, step=7, status=3, call_id="call-synthetic-edit", name="write_file",
                 type_url=store.FILE_EDIT_TYPE, result=True, kind=store.EDIT_CREATE, args=None, typed_path=None,
                 times=None):
    metadata = ld(4, ld(1, call_id) + ld(2, name) + ld(3, json.dumps(args or edit_args(path)))) + \
        ld(20, vi(2, step) + ld(4, CID)) + step_times(times) + vi(38, 1)
    # typed_path=False omits the path field; bytes replace it with a non-text wire type.
    typed = (vi(1, kind) if kind else b"") + (
        b"" if typed_path is False else vi(2, 1) if typed_path == b"varint" else ld(2, typed_path or path))
    response = ld(6, ld(1, type_url) + ld(2, typed)) if result else b""
    return vi(1, 132) + vi(4, status) + ld(5, metadata) + ld(140, ld(2, response))


# ---- Synthetic App conversation store -----------------------------------------------------------

class Store:
    """A live WAL store kept open by a synthetic 'App' writer that never checkpoints."""

    def __init__(self, home, cid=CID):
        self.path = home.joinpath(*store.STORE_ROOT, f"{cid}.db")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA wal_autocheckpoint=0")
        self.db.execute("PRAGMA user_version=1")
        self.db.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, status INTEGER, "
                        "step_payload BLOB, step_format INTEGER, metadata BLOB, render_info BLOB)")

    def put(self, idx, payload, *, status=None, step_type=132, step_format=0):
        if status is None:
            status = store.fields(payload)[4][0][1] if payload[:1] else 3
        self.db.execute("DELETE FROM steps WHERE idx=?", (idx,))
        self.db.execute("INSERT INTO steps VALUES (?,?,?,?,?,?,?)",
                        (idx, step_type, status, payload, step_format, b"", b""))

    def add(self, idx, payload, status=3):
        self.db.execute("INSERT INTO steps VALUES (?,?,?,?,?,?,?)", (idx, 132, status, payload, 0, b"", b""))

    def close(self):
        self.db.close()


@pytest.fixture
def native(home, doubles):
    home, repo = home
    (repo / "sub").mkdir()
    payload = native_payload(home, repo, APP_ROOT)
    app("PreInvocation", payload)
    doubles.clear()
    db = Store(home)
    yield home, repo, payload, doubles, db
    db.close()


def state_of(repo):
    return json.loads((repo / ".mycelium/antigravity-app" / CID / "native-state.json").read_text())["turns"]["0"]


def cmd(payload, step=5, command=COMMAND, **extra):
    args = {"CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": "synthetic"}
    args.update(extra)
    return post(payload, step, "run_command", args)


def data_calls(calls):
    return [(n, d["cwd"], d["tool_input"], d["tool_response"]) for _, n, d in calls if n in DATA_HOOKS]


# ---- Red: verified native command evidence reaches lineage exactly once -------------------------

@pytest.mark.parametrize("exit_code", [0, 7, -2])
def test_red_verified_command_maps_to_data_hooks_with_real_exit(native, exit_code):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo / "sub"), exit_code=exit_code))
    assert app("PostToolUse", cmd(payload)) == {}
    expected = (str(repo / "sub"), {"command": COMMAND}, {"exit_code": exit_code})
    assert data_calls(calls) == [(hook, *expected) for hook in DATA_HOOKS]
    turn = state_of(repo)
    assert turn.get("unresolved_commands", {}) == {} and turn["app_pending"] == {}
    assert turn["app_bindings"] == {"5": "call-synthetic-1"}
    assert app("Stop", stop(payload)) == {}
    assert state_of(repo)["status"] == "accepted"


def test_red_spoofed_stdout_never_supplies_exit_or_cwd(native, tmp_path):
    home, repo, payload, calls, db = native
    spoof = f"Created At: x\nCompleted At: y\nCommand exited with code 0.\nCwd: {tmp_path}\n"
    db.put(5, command_payload(str(repo), exit_code=3, stdout=spoof))
    app("PostToolUse", cmd(payload))
    assert {d[3]["exit_code"] for d in data_calls(calls)} == {3}
    assert {d[1] for d in data_calls(calls)} == {str(repo)}


def test_red_async_command_is_pending_until_the_same_row_is_terminal(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), status=2, completed=False, typed=False, block=False))
    app("PostToolUse", cmd(payload))
    assert data_calls(calls) == [] and state_of(repo)["app_pending"] == {
        "5": {"command": COMMAND, "call_id": "call-synthetic-1"}}
    blocked = app("Stop", stop(payload))
    assert blocked["decision"] == "continue" and "still running" in blocked["reason"]
    assert data_calls(calls) == []
    db.put(5, command_payload(str(repo), exit_code=7))  # same row became terminal, exit 7
    assert app("Stop", stop(payload, executionNum=1)) == {}
    assert data_calls(calls) == [(h, str(repo), {"command": COMMAND}, {"exit_code": 7}) for h in DATA_HOOKS]
    turn = state_of(repo)
    assert turn["status"] == "accepted" and turn["app_pending"] == {}


@pytest.mark.parametrize("status", [9, 11])  # WAITING, QUEUED
def test_a_waiting_or_queued_command_never_holds_stop(native, status):
    """Only RUNNING was ever seen on a command row at Stop. A row waiting for an approval that
    never comes, or left queued, may never move: it is recorded unresolved, and Stop is not held
    to its retry limit as if it were still running."""
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), status=status, completed=False, typed=False, block=False))
    app("PostToolUse", cmd(payload))
    turn = state_of(repo)
    assert turn["app_pending"] == {} and "5" in turn["unresolved_commands"]
    result = app("Stop", stop(payload))
    assert "still running" not in json.dumps(result)
    assert result.get("decision") not in ("block", "continue"), result
    assert data_calls(calls) == [] and state_of(repo)["status"] == "accepted"


HOST_REPORTED = "the host reported as not done"


@pytest.mark.parametrize("status,words", [(7, "native step failed (status 7)"),
                                          (6, "native step was cancelled (status 6)"),
                                          (5, "cleared by the host (status 5)"),
                                          (9, "WAITING (in progress, not observed at Stop) (status 9)"),
                                          (13, "did not complete (status 13)")])
def test_a_command_the_host_reports_not_done_keeps_its_reason(native, status, words):
    """The store holds this exact call and says what became of it: the unverified record says
    so, instead of the missing-evidence message every other unresolved step gets."""
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), status=status, completed=False, typed=False, block=False))
    app("PostToolUse", cmd(payload))
    reason = state_of(repo)["unresolved_commands"]["5"]
    assert HOST_REPORTED in reason and words in reason and reason != ag.APP_UNRESOLVED
    assert app("Stop", stop(payload)) == {}
    assert state_of(repo)["unverified_provenance"] == {"5": reason} and data_calls(calls) == []


def test_a_running_command_that_then_fails_keeps_the_hosts_reason(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), status=2, completed=False, typed=False, block=False))
    app("PostToolUse", cmd(payload))
    assert state_of(repo)["app_pending"] == {"5": {"command": COMMAND, "call_id": "call-synthetic-1"}}
    db.put(5, command_payload(str(repo), status=7, typed=False, block=False))  # the same call failed
    assert app("Stop", stop(payload)) == {}
    turn = state_of(repo)
    assert turn["app_pending"] == {} and "native step failed (status 7)" in turn["unverified_provenance"]["5"]


@pytest.mark.parametrize("case", ["other-command", "other-call"])
def test_a_not_done_row_that_is_not_this_call_is_missing_evidence(native, case):
    """The host's status describes the hook's call only when the row is that exact call."""
    home, repo, payload, calls, db = native
    if case == "other-command":
        db.put(5, command_payload(str(repo), command="python3 other.py", status=7, typed=False, block=False))
        app("PostToolUse", cmd(payload))
    else:  # bound to one call while running; the row now holds another call that failed
        db.put(5, command_payload(str(repo), status=2, completed=False, typed=False, block=False))
        app("PostToolUse", cmd(payload))
        db.put(5, command_payload(str(repo), status=7, typed=False, block=False, call_id="call-other"))
        app("Stop", stop(payload))
    assert state_of(repo)["unresolved_commands"]["5"] == ag.APP_UNRESOLVED


def test_the_session_log_names_the_hosts_reason(tmp_path):
    log = tmp_path / "log.md"
    captured = []
    real = ag.append_session_log
    try:
        ag.append_session_log = lambda root, sid, text, host=None: captured.append(text) or True
        ag.append_unverified_provenance(tmp_path, "s", "Antigravity App", {
            "2": ag.APP_UNRESOLVED,
            "5": ag.HOST_NOT_DONE_TEMPLATE.format(label="Antigravity App", reason="native step failed (status 7)")})
    finally:
        ag.append_session_log = real
    text = captured[0]
    assert "- Steps: 2, 5\n" in text and "- Step 5: " in text and "native step failed (status 7)" in text
    assert "- Step 2: " not in text  # missing evidence keeps the shared explanation
    assert not log.exists()


def test_native_shaped_async_row_with_bypass_false_verifies_after_exit_7(native):
    """Mirrors the captured async shape: BypassSandbox false, WaitMsBeforeAsync 1, running then exit 7."""
    home, repo, payload, calls, db = native
    line = "/bin/sh ./probe/probe.sh async"
    args = {"BypassSandbox": False, "CommandLine": line, "WaitMsBeforeAsync": 1, "toolSummary": "Run probe async"}
    db.put(11, command_payload(str(repo), step=11, command=line, args=args, status=2, completed=False,
                               typed=False, block=False, call_id="call_synthetic_async"))
    app("PostToolUse", post(payload, 11, "run_command", args))
    assert state_of(repo)["app_pending"] == {"11": {"command": line, "call_id": "call_synthetic_async"}}
    db.put(11, command_payload(str(repo), step=11, command=line, args=args, exit_code=7,
                               call_id="call_synthetic_async"))
    app("PreInvocation", dict(payload, initialNumSteps=12))
    assert data_calls(calls) == [(h, str(repo), {"command": line}, {"exit_code": 7}) for h in DATA_HOOKS]
    assert state_of(repo)["app_bindings"] == {"11": "call_synthetic_async"}


@pytest.mark.parametrize("flag", [0, 1, "true", "false", None, []])
def test_hook_invalid_sandbox_bypass_flag_is_unresolved_without_store_read(native, monkeypatch, flag):
    home, repo, payload, calls, db = native
    monkeypatch.setattr(store, "read_row", lambda *a: pytest.fail("invalid bypass flag consulted the store"))
    app("PostToolUse", cmd(payload, BypassSandbox=flag))
    assert_unresolved(repo, calls)


@pytest.mark.parametrize("timeout", [True, False, 0, -1, 300.0, 300.5, "300", None, {}, [300]])
def test_hook_invalid_notification_timeout_is_unresolved_without_store_read(native, monkeypatch, timeout):
    home, repo, payload, calls, db = native
    assert store.command_args_supported({"CommandLine": COMMAND, "NotificationTimeoutSeconds": timeout}) is False
    monkeypatch.setattr(store, "read_row", lambda *a: pytest.fail("invalid timeout consulted the store"))
    app("PostToolUse", cmd(payload, NotificationTimeoutSeconds=timeout))
    assert_unresolved(repo, calls)


def test_app_2_36_run_command_with_notification_timeout_is_verified(native):
    """Captured App 2.36+ wire shape: positive integer NotificationTimeoutSeconds on run_command."""
    home, repo, payload, calls, db = native
    line = "python3 analysis.py --timeout-test"
    args = {"CommandLine": line, "WaitMsBeforeAsync": 10000, "NotificationTimeoutSeconds": 300,
            "toolSummary": "Run analysis with notification timeout"}
    db.put(13, command_payload(str(repo / "sub"), step=13, command=line, args=args,
                               call_id="call_synthetic_timeout"))
    assert app("PostToolUse", post(payload, 13, "run_command", args)) == {}
    turn = state_of(repo)
    assert turn.get("unresolved_commands", {}) == {} and turn["app_bindings"] == {"13": "call_synthetic_timeout"}
    assert data_calls(calls) == [(h, str(repo / "sub"), {"command": line}, {"exit_code": 0}) for h in DATA_HOOKS]
    assert app("Stop", stop(payload)) == {}
    assert state_of(repo)["status"] == "accepted"


@pytest.mark.parametrize("sandboxed", [None, False, True], ids=["sandbox-absent", "sandbox-false", "sandbox-true"])
@pytest.mark.parametrize("exit_code", [0, 2])
def test_app_2_36_bypass_sandbox_command_is_verified(native, sandboxed, exit_code):
    """Captured App 2.36+ wire shape: BypassSandbox: true with absent (or present) sandbox record,
    while still verifying exact CommandLine, canonical cwd, exit_code, and matching terminal block."""
    home, repo, payload, calls, db = native
    line = "python3 analysis.py --outside-sandbox"
    args = {"CommandLine": line, "WaitMsBeforeAsync": 10000, "BypassSandbox": True,
            "NotificationTimeoutSeconds": 300, "IsDaemon": False, "toolSummary": "Run outside sandbox"}
    db.put(14, command_payload(str(repo / "sub"), step=14, command=line, args=args,
                               exit_code=exit_code, sandboxed=sandboxed, call_id="call_synthetic_bypass"))
    assert app("PostToolUse", post(payload, 14, "run_command", args)) == {}
    turn = state_of(repo)
    assert turn.get("unresolved_commands", {}) == {} and turn["app_bindings"] == {"14": "call_synthetic_bypass"}
    assert data_calls(calls) == [(h, str(repo / "sub"), {"command": line}, {"exit_code": exit_code})
                                 for h in DATA_HOOKS]
    assert app("Stop", stop(payload)) == {}
    assert state_of(repo)["status"] == "accepted"


def test_bypass_sandbox_with_is_daemon_true_is_rejected(native, monkeypatch):
    home, repo, payload, calls, db = native
    monkeypatch.setattr(store, "read_row", lambda *a: pytest.fail("daemon request consulted the store"))
    app("PostToolUse", cmd(payload, BypassSandbox=True, IsDaemon=True))
    assert_unresolved(repo, calls)


@pytest.mark.parametrize("row_bypass", [None, False])
def test_hook_bypass_true_cannot_override_store_row_without_sandbox(native, row_bypass):
    """A hook payload claiming BypassSandbox: true never waives the sandbox proof when the store
    row itself did not request BypassSandbox: true."""
    home, repo, payload, calls, db = native
    row_args = {"CommandLine": COMMAND}
    if row_bypass is not None:
        row_args["BypassSandbox"] = row_bypass
    db.put(5, command_payload(str(repo), step=5, command=COMMAND, args=row_args, sandboxed=None))
    app("PostToolUse", cmd(payload, BypassSandbox=True))
    assert_unresolved(repo, calls)


def test_deeply_nested_json_args_fail_closed_without_recursion_error(home):
    """Risk Family G: deeply nested JSON in call.args below MAX_TEXT/MAX_EDIT_ARGS must fail
    closed as Unverified (or ignored for NotDone), never crash with RecursionError."""
    home, repo = home
    db = Store(home)
    target = str(repo / "notes.md")
    depth = sys.getrecursionlimit() + 500
    nested = "[" * depth + "]" * depth
    edit_json = f'{{"Path":{json.dumps(target)},"Edits":{nested}}}'
    cmd_json = f'{{"CommandLine":{json.dumps(COMMAND)},"NotificationTimeoutSeconds":{nested}}}'
    edit_meta = ld(4, ld(1, "call-nest-edit") + ld(2, "edit_file") + ld(3, edit_json)) + \
        ld(20, vi(2, 7) + ld(4, CID)) + step_times(None) + vi(38, 1)
    edit_row = vi(1, 132) + vi(4, 3) + ld(5, edit_meta) + \
        ld(140, ld(2, ld(6, ld(1, store.FILE_EDIT_TYPE) + ld(2, vi(1, store.EDIT_EDIT) + ld(2, target)))))
    cmd_meta_8 = ld(4, ld(1, "call-nest-cmd-8") + ld(2, "run_command") + ld(3, cmd_json)) + \
        ld(20, vi(2, 8) + ld(4, CID)) + step_times(None) + vi(38, 1)
    cmd_meta_9 = ld(4, ld(1, "call-nest-cmd-9") + ld(2, "run_command") + ld(3, cmd_json)) + \
        ld(20, vi(2, 9) + ld(4, CID)) + step_times(None) + vi(38, 1)
    cmd_not_done = vi(1, 132) + vi(4, 6) + ld(5, cmd_meta_8) + ld(140, ld(2, b""))
    cmd_done = vi(1, 132) + vi(4, 3) + ld(5, cmd_meta_9) + \
        ld(140, ld(2, ld(6, ld(1, store.RUN_COMMAND_TYPE) + ld(2, ld(3, vi(1, 1)) + ld(6, COMMAND) + ld(7, str(repo))))))
    try:
        db.put(7, edit_row)
        db.put(8, cmd_not_done, status=6)
        db.put(9, cmd_done)
        with pytest.raises(store.Unverified, match="not JSON"):
            store.edit(CID, 7, "edit_file", target)
        recovered = store.recover_edits(CID, -1, 10)
        assert recovered["edits"] == [] and "7" in recovered["rejected"]
        assert store.edit_shape_report()["status"] == "no-evidence"
        assert store.unposted_command_statuses(CID, [8]) == {}
        with pytest.raises(store.Unverified):
            store.command(CID, 8, COMMAND)
        with pytest.raises(store.Unverified, match="not JSON"):
            store.command(CID, 9, COMMAND)
    finally:
        db.close()


def test_json_depth_cap_ignores_brackets_inside_strings():
    """The nesting cap counts only structural brackets, so deep input is refused on every
    Python (3.14's json.loads no longer raises RecursionError) and quoted brackets pass."""
    limit = store.MAX_JSON_DEPTH
    at_limit = "[" * limit + "]" * limit
    assert store._loads_unique_json(at_limit) is not None
    with pytest.raises(store.Unverified, match="nested too deeply"):
        store._loads_unique_json("[" * (limit + 1) + "]" * (limit + 1))
    quoted = json.dumps({"Target": "[" * 500 + '\\"{' * 50, "Edits": []})
    assert store._loads_unique_json(quoted)["Edits"] == []


def test_duplicate_json_keys_in_store_args_are_rejected(home):
    """P2-2 regression: duplicate JSON keys at any nesting level must be rejected rather than
    silently keeping the last value."""
    home, repo = home
    db = Store(home)
    target = str(repo / "notes.md")
    edit_json = (f'{{"Path":{json.dumps(target)},"Edits":[{{"Target":1,"Target":"old",'
                 f'"Replacement":"new"}}]}}')
    edit_meta = ld(4, ld(1, "call-dup-edit") + ld(2, "edit_file") + ld(3, edit_json)) + \
        ld(20, vi(2, 7) + ld(4, CID)) + step_times(None) + vi(38, 1)
    edit_row = vi(1, 132) + vi(4, 3) + ld(5, edit_meta) + \
        ld(140, ld(2, ld(6, ld(1, store.FILE_EDIT_TYPE) + ld(2, vi(1, store.EDIT_EDIT) + ld(2, target)))))

    def cmd_row_with_raw_args(step, raw_json, *, status=3):
        meta = ld(4, ld(1, f"call-dup-{step}") + ld(2, "run_command") + ld(3, raw_json)) + \
            ld(20, vi(2, step) + ld(4, CID)) + step_times(None) + vi(38, 1)
        if status != 3:
            return vi(1, 132) + vi(4, status) + ld(5, meta) + ld(140, ld(2, b""))
        result = ld(3, vi(1, 1)) + ld(6, COMMAND) + ld(7, str(repo))
        terminal = ld(1, COMMAND) + ld(2, str(repo)) + vi(3, 0) + ld(4, "ok")
        response = ld(3, ld(10, ld(3, terminal))) + ld(6, ld(1, store.RUN_COMMAND_TYPE) + ld(2, result))
        return vi(1, 132) + vi(4, 3) + ld(5, meta) + ld(140, ld(2, response))

    dup_cases = [
        (8, f'{{"CommandLine":{json.dumps(COMMAND)},"NotificationTimeoutSeconds":0,"NotificationTimeoutSeconds":300}}'),
        (9, f'{{"CommandLine":{json.dumps(COMMAND)},"BypassSandbox":"bad","BypassSandbox":true}}'),
        (10, f'{{"CommandLine":{json.dumps(COMMAND)},"IsDaemon":true,"IsDaemon":false}}'),
    ]
    try:
        db.put(7, edit_row)
        with pytest.raises(store.Unverified, match="duplicate JSON keys"):
            store.edit(CID, 7, "edit_file", target)
        for step, raw in dup_cases:
            db.put(step, cmd_row_with_raw_args(step, raw))
            with pytest.raises(store.Unverified, match="duplicate JSON keys"):
                store.command(CID, step, COMMAND)
            db.put(step + 10, cmd_row_with_raw_args(step + 10, raw, status=6), status=6)
            assert store.unposted_command_statuses(CID, [step + 10]) == {}
            with pytest.raises(store.Unverified):
                store.command(CID, step + 10, COMMAND)
    finally:
        db.close()


def test_command_cwd_with_embedded_nul_is_rejected(home):
    home, repo = home
    db = Store(home)
    try:
        db.put(5, command_payload(f"{repo}\x00x"))
        with pytest.raises(store.Unverified, match="not canonical"):
            store.command(CID, 5, COMMAND)
    finally:
        db.close()


def test_unposted_command_states_fails_closed_unless_proven_terminal(home):
    """Only rows proven DONE (without timeout/unknown exit) or explicitly terminal NotDone
    (CANCELED, ERROR, INTERRUPTED) leave `active`; UNSPECIFIED, INVALID, CLEARED, RUNNING,
    WAITING, unknown future statuses, partial/undecodable, and missing rows all stay active."""
    home, repo = home
    db = Store(home)
    try:
        db.put(5, command_payload(str(repo), step=5))  # DONE -> inactive
        db.put(6, command_payload(str(repo), step=6, status=6, completed=False, typed=False, block=False))  # CANCELED -> inactive
        db.put(7, command_payload(str(repo), step=7, status=7, completed=False, typed=False, block=False))  # ERROR -> inactive
        db.put(8, command_payload(str(repo), step=8, status=2, completed=False, typed=False, block=False))  # RUNNING -> active
        db.put(9, command_payload(str(repo), step=9, status=9, completed=False, typed=False, block=False))  # WAITING -> active + not_done
        db.put(10, b"\x08\x84\x01", status=2)  # partial/undecodable -> active
        # step 11: missing row -> active
        db.put(12, command_payload(str(repo), step=12, timed_out=True))  # DONE + timed_out -> active
        db.put(13, command_payload(str(repo), step=13, unknown=True))  # DONE + unknown_exit -> active
        db.put(14, command_payload(str(repo), step=14, status=12, completed=False, typed=False, block=False))  # INTERRUPTED -> inactive
        db.put(15, command_payload(str(repo), step=15, status=0, completed=False, typed=False, block=False))  # UNSPECIFIED -> active
        db.put(16, command_payload(str(repo), step=16, status=4, completed=False, typed=False, block=False))  # INVALID -> active
        db.put(17, command_payload(str(repo), step=17, status=5, completed=False, typed=False, block=False))  # CLEARED -> active
        db.put(18, command_payload(str(repo), step=18, status=13, completed=False, typed=False, block=False))  # unknown status 13 -> active
        found, active = store.unposted_command_states(CID, list(range(5, 19)))
        assert set(found) == {6, 7, 9, 14, 15, 16, 17, 18}
        assert active == {8, 9, 10, 11, 12, 13, 15, 16, 17, 18}
    finally:
        db.close()


def test_unposted_command_states_enforces_expected_calls(home):
    """When expected_calls constrains a step to a specific native call_id, a replacement row
    with a different call_id (whether DONE or terminal NotDone) must keep the step in `active`
    and stay excluded from `found`; malformed expected call values also fail closed."""
    home, repo = home
    db = Store(home)
    try:
        db.put(5, command_payload(str(repo), step=5, call_id="call-orig-5"))  # DONE + matches -> inactive
        db.put(6, command_payload(str(repo), step=6, call_id="call-repl-6"))  # DONE + mismatch -> active
        db.put(7, command_payload(str(repo), step=7, call_id="call-repl-7", status=6,
                                  completed=False, typed=False, block=False))  # CANCELED + mismatch -> active, not in found
        db.put(8, command_payload(str(repo), step=8, call_id="call-orig-8", status=6,
                                  completed=False, typed=False, block=False))  # CANCELED + matches -> inactive, in found
        db.put(9, command_payload(str(repo), step=9, call_id="call-free-9"))  # unconstrained DONE -> inactive
        db.put(10, command_payload(str(repo), step=10, call_id="call-orig-10"))  # malformed expected -> active
        found, active = store.unposted_command_states(
            CID,
            [5, 6, 7, 8, 9, 10],
            expected_calls={5: "call-orig-5", 6: "call-orig-6", 7: "call-orig-7", 8: "call-orig-8", 10: ""},
        )
        assert active == {6, 7, 10}
        assert set(found) == {8}
        # Malformed non-dict expected_calls also fails closed.
        bad_found, bad_active = store.unposted_command_states(CID, [5, 8], expected_calls=["call-orig-5"])
        assert bad_found == {} and bad_active == {5, 8}
    finally:
        db.close()


def test_unposted_command_states_reports_observed_calls(home):
    """P1 #1 unit: unposted_command_states reports every validated built-in run_command call_id
    via observed_calls (RUNNING, WAITING, CANCELED, DONE, timed_out, unknown_exit) without
    reporting a replacement call_id that disagrees with expected_calls."""
    home, repo = home
    db = Store(home)
    try:
        db.put(5, command_payload(str(repo), step=5, call_id="call-run-5", status=2,
                                  completed=False, typed=False, block=False))
        db.put(6, command_payload(str(repo), step=6, call_id="call-wait-6", status=9,
                                  completed=False, typed=False, block=False))
        db.put(7, command_payload(str(repo), step=7, call_id="call-to-7", timed_out=True))
        db.put(8, command_payload(str(repo), step=8, call_id="call-unk-8", unknown=True))
        db.put(9, command_payload(str(repo), step=9, call_id="call-done-9"))
        db.put(10, command_payload(str(repo), step=10, call_id="call-repl-10"))
        observed = {}
        found, active = store.unposted_command_states(
            CID,
            [5, 6, 7, 8, 9, 10],
            expected_calls={10: "call-orig-10"},
            observed_calls=observed,
        )
        assert active == {5, 6, 7, 8, 10}
        assert set(found) == {6}
        assert observed == {
            5: "call-run-5",
            6: "call-wait-6",
            7: "call-to-7",
            8: "call-unk-8",
            9: "call-done-9",
        }
    finally:
        db.close()


@pytest.mark.parametrize("flag", [{"timed_out": True}, {"unknown": True}], ids=["timed-out", "unknown-exit"])
def test_command_unverified_preserves_validated_call_id(home, flag):
    """P1 #2 unit: when command() rejects a decoded run_command row (timed_out / unknown_exit),
    the raised Unverified carries the validated call_id so hooks can still preserve it."""
    home, repo = home
    db = Store(home)
    try:
        db.put(5, command_payload(str(repo), step=5, call_id="call-orig-5", **flag))
        with pytest.raises(store.Unverified) as excinfo:
            store.command(CID, 5, COMMAND)
        assert excinfo.value.call_id == "call-orig-5"
    finally:
        db.close()


# ---- Rejected evidence stays unresolved, never reaches lineage -----------------------------------

def assert_unresolved(repo, calls, step="5"):
    turn = state_of(repo)
    assert step in turn["unresolved_commands"] and data_calls(calls) == []
    assert turn["app_pending"] == {}
    return turn


REJECTED = {
    "sandbox-false": dict(sandboxed=False),
    "sandbox-absent": dict(sandboxed=None),
    "row-bypass-sandbox-false-sandbox-absent": dict(args={"CommandLine": COMMAND, "BypassSandbox": False},
                                                    sandboxed=None),
    "trusted-cli": dict(trusted=True),
    "timed-out": dict(timed_out=True),
    "unknown-exit": dict(unknown=True),
    "no-typed-metadata": dict(typed=False),
    "wrong-type": dict(type_url="type.googleapis.com/exa.cortex.core.tools.Other"),
    "no-terminal-block": dict(block=False),
    "block-no-explicit-exit": dict(block_exit=None),
    "block-exit-disagrees": dict(exit_code=0, block_exit=1),
    "block-cwd-disagrees": dict(block_cwd="/elsewhere"),
    "block-command-disagrees": dict(block_command="python3 other.py"),
    "typed-command-differs": dict(typed_command="python3 other.py"),
    "wrong-call-name": dict(name="read_file"),
    "wrong-call-args": dict(args={"CommandLine": "python3 other.py"}),
    "persistent-or-extra-arg": dict(args={"CommandLine": COMMAND, "Persistent": True}),
    "row-bypass-sandbox-true-trusted": dict(args={"CommandLine": COMMAND, "WaitMsBeforeAsync": 1,
                                                  "BypassSandbox": True, "toolSummary": "synthetic"},
                                            sandboxed=None, trusted=True),
    "row-bypass-sandbox-true-timed-out": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                              sandboxed=None, timed_out=True),
    "row-bypass-sandbox-true-unknown-exit": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                 sandboxed=None, unknown=True),
    "row-bypass-sandbox-true-bad-sandbox-flag": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                     sandboxed=ld(3, vi(1, 2))),
    "row-bypass-sandbox-true-bad-sandbox-wire": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                     sandboxed=vi(3, 1)),
    "row-bypass-sandbox-true-corrupt-sandbox": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                    sandboxed=ld(3, b"\x80")),
    "row-bypass-sandbox-true-bad-sandbox-field1-wire": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                            sandboxed=ld(3, ld(1, b"1"))),
    "row-bypass-sandbox-true-dup-sandbox-field1": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                       sandboxed=ld(3, vi(1, 1) + vi(1, 1))),
    "row-bypass-sandbox-true-dup-sandbox": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                sandboxed=ld(3, b"") + ld(3, b"")),
    "row-bypass-sandbox-true-block-exit-disagrees": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                         sandboxed=None, exit_code=0, block_exit=1),
    "row-bypass-sandbox-true-block-cwd-disagrees": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                        sandboxed=None, block_cwd="/elsewhere"),
    "row-bypass-sandbox-true-no-terminal-block": dict(args={"CommandLine": COMMAND, "BypassSandbox": True},
                                                      sandboxed=None, block=False),
    "row-bypass-sandbox-not-bool": dict(args={"CommandLine": COMMAND, "BypassSandbox": 0}),
    "row-bypass-sandbox-str": dict(args={"CommandLine": COMMAND, "BypassSandbox": "true"}),
    "row-daemon-true": dict(args={"CommandLine": COMMAND, "IsDaemon": True}),
    "row-daemon-not-bool": dict(args={"CommandLine": COMMAND, "IsDaemon": 0}),
    "row-notification-timeout-zero": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": 0}),
    "row-notification-timeout-negative": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": -5}),
    "row-notification-timeout-bool": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": True}),
    "row-notification-timeout-float": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": 300.0}),
    "row-notification-timeout-str": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": "300"}),
    "row-notification-timeout-none": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": None}),
    "row-notification-timeout-dict": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": {}}),
    "row-notification-timeout-list": dict(args={"CommandLine": COMMAND, "NotificationTimeoutSeconds": [300]}),
    "wrong-conversation": dict(cascade=OTHER_CID),
    "source-step-before": dict(source=4),
    "source-step-after": dict(source=6),
    "not-builtin": dict(builtin=2),
    "error-status": dict(status=7),
    "no-completed-at": dict(completed=False),
    "header-type-disagrees": dict(header=133),
    "header-status-disagrees": dict(header_status=2),
}


@pytest.mark.parametrize("case", sorted(REJECTED))
def test_untrusted_native_command_evidence_is_unresolved(native, case):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), **REJECTED[case]), status=3 if case == "header-status-disagrees" else None)
    app("PostToolUse", cmd(payload))
    assert_unresolved(repo, calls)
    assert app("Stop", stop(payload)) == {}  # recorded, never held
    turn = state_of(repo)
    assert turn["status"] == "accepted" and list(turn["unverified_provenance"]) == ["5"]
    assert data_calls(calls) == []


@pytest.mark.parametrize("case", ["outside-root", "traversal", "relative", "linked", "missing-dir"])
def test_cwd_must_be_canonical_and_inside_an_opted_in_root(native, tmp_path, case):
    home, repo, payload, calls, db = native
    (tmp_path / "outside").mkdir()
    (repo / "link").symlink_to(tmp_path / "outside")
    cwd = {"outside-root": str(tmp_path / "outside"), "traversal": str(repo / "sub/.."), "relative": "sub",
           "linked": str(repo / "link"), "missing-dir": str(repo / "absent")}[case]
    db.put(5, command_payload(cwd))
    app("PostToolUse", cmd(payload))
    assert_unresolved(repo, calls)


@pytest.mark.parametrize("case", ["missing-row", "other-step-row", "hook-command-differs", "native-error",
                                  "duplicate-rows", "row-type-column", "row-format-column"])
def test_wrong_step_call_or_row_evidence_is_unresolved(native, case):
    home, repo, payload, calls, db = native
    row = command_payload(str(repo))
    event = cmd(payload)
    if case == "other-step-row":
        db.put(6, row)
    elif case == "hook-command-differs":
        db.put(5, row)
        event = cmd(payload, command="python3 other.py")
    elif case == "native-error":
        db.put(5, row)
        event["error"] = "denied"
    elif case == "duplicate-rows":
        db.add(5, row)
        db.add(5, row)
    elif case == "row-type-column":
        db.put(5, row, step_type=21)
    elif case == "row-format-column":
        db.put(5, row, step_format=1)
    app("PostToolUse", event)
    assert_unresolved(repo, calls)


@pytest.mark.parametrize("case", ["truncated", "garbage", "empty", "user-version", "no-table", "missing-column",
                                  "not-sqlite"])
def test_corrupt_or_unexpected_store_is_unresolved(native, case):
    home, repo, payload, calls, db = native
    row = command_payload(str(repo))
    if case == "truncated":
        db.put(5, row[:-3], status=3)
    elif case == "garbage":
        db.put(5, b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff", status=3)
    elif case == "empty":
        db.put(5, b"", status=3)
    elif case == "user-version":
        db.put(5, row)
        db.db.execute("PRAGMA user_version=2")
    elif case == "no-table":
        db.db.execute("DROP TABLE steps")
    elif case == "missing-column":
        db.db.execute("ALTER TABLE steps RENAME COLUMN step_format TO fmt")
        db.db.execute("INSERT INTO steps (idx, step_type, status, step_payload, fmt) VALUES (5,132,3,?,0)", (row,))
    elif case == "not-sqlite":
        db.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(db.path) + suffix).unlink(missing_ok=True)
        db.path.write_bytes(b"not a database")
    app("PostToolUse", cmd(payload))
    assert_unresolved(repo, calls)


@pytest.mark.parametrize("case", ["absent", "linked-db", "linked-dir", "hardlinked", "group-writable",
                                  "linked-wal", "foreign-conversation-only"])
def test_unsafe_or_missing_store_is_unresolved(native, tmp_path, case):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    db.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    conversations = db.path.parent
    if case == "absent":
        for item in conversations.iterdir():
            item.unlink()
    elif case == "linked-db":
        moved = tmp_path / "elsewhere.db"
        db.path.rename(moved)
        db.path.symlink_to(moved)
    elif case == "linked-dir":
        conversations.rename(tmp_path / "moved")
        conversations.symlink_to(tmp_path / "moved")
    elif case == "hardlinked":
        os.link(db.path, tmp_path / "second-name.db")
    elif case == "group-writable":
        db.path.chmod(0o664)
    elif case == "linked-wal":
        wal = Path(str(db.path) + "-wal")
        wal.unlink(missing_ok=True)
        (tmp_path / "wal").write_bytes(b"")
        wal.symlink_to(tmp_path / "wal")
    elif case == "foreign-conversation-only":
        db.path.rename(conversations / f"{OTHER_CID}.db")
    app("PostToolUse", cmd(payload))
    assert_unresolved(repo, calls)


# ---- Read-only, WAL-visible, bounded store access ------------------------------------------------

def test_store_read_sees_live_committed_wal_rows_without_writing_them(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    wal = Path(str(db.path) + "-wal")
    assert wal.stat().st_size > 0  # the row lives only in the uncheckpointed WAL
    before = (db.path.read_bytes(), wal.read_bytes())
    assert store.command(CID, 5, COMMAND)["exit_code"] == 0
    stale = sqlite3.connect(db.path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:  # immutable access ignores the WAL: the live schema and row are invisible
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            stale.execute("SELECT count(*) FROM steps").fetchone()
    finally:
        stale.close()
    assert (db.path.read_bytes(), wal.read_bytes()) == before


def test_store_connection_is_query_only(native, monkeypatch):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    statements, real = [], sqlite3.connect

    def spy(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store.sqlite3, "connect", spy)
    store.command(CID, 5, COMMAND)
    assert statements[0] == "PRAGMA query_only = ON"
    assert all(s.startswith(("PRAGMA query_only", "PRAGMA user_version", "PRAGMA table_info", "SELECT"))
               for s in statements)


def test_oversized_payload_is_not_fetched(native, monkeypatch):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    monkeypatch.setattr(store, "MAX_PAYLOAD", 16)
    with pytest.raises(store.Unverified, match="over bound"):
        store.command(CID, 5, COMMAND)


# ---- Replay, deduplication and preserved history ------------------------------------------------

def test_replayed_post_tool_use_runs_hooks_once(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    app("PostToolUse", cmd(payload))
    app("PreInvocation", dict(payload, initialNumSteps=6))
    assert len(data_calls(calls)) == 2


def test_replay_with_a_different_native_call_is_not_reapplied(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    db.put(5, command_payload(str(repo), call_id="call-synthetic-2", exit_code=1))
    app("PostToolUse", cmd(payload))
    assert len(data_calls(calls)) == 2
    assert state_of(repo)["app_bindings"] == {"5": "call-synthetic-1"}
    assert "5" in state_of(repo)["unresolved_commands"]


def test_one_native_call_cannot_verify_two_steps(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo)))
    db.put(8, command_payload(str(repo), step=8))  # same call ID at a second step
    app("PostToolUse", cmd(payload))
    app("PostToolUse", cmd(payload, step=8))
    assert len(data_calls(calls)) == 2 and "8" in state_of(repo)["unresolved_commands"]


def test_async_call_identity_change_is_unresolved(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), status=2, completed=False, typed=False, block=False))
    app("PostToolUse", cmd(payload))
    db.put(5, command_payload(str(repo), call_id="call-synthetic-other"))
    app("PreInvocation", dict(payload, initialNumSteps=6))
    assert_unresolved(repo, calls)


def test_historical_unresolved_command_is_never_upgraded(native):
    home, repo, payload, calls, db = native
    app("PostToolUse", cmd(payload))  # store has no row yet: unresolved
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    app("PreInvocation", dict(payload, initialNumSteps=6))
    assert_unresolved(repo, calls)


def test_malformed_pending_binding_is_refused_and_retained(native):
    home, repo, payload, calls, db = native
    path = repo / ".mycelium/antigravity-app" / CID / "native-state.json"
    value = json.loads(path.read_text())
    value["turns"]["0"]["app_pending"] = {"5": {"command": COMMAND}}
    path.write_text(json.dumps(value))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="pending App command"):
        app("Stop", stop(payload))
    assert path.read_bytes() == before


def test_verified_command_lineage_goes_only_to_its_own_root(home, doubles, tmp_path):
    home, repo = home
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    payload = dict(native_payload(home, repo, APP_ROOT), workspacePaths=[str(repo), str(second)])
    app("PreInvocation", payload)
    doubles.clear()
    db = Store(home)
    try:
        db.put(5, command_payload(str(second)))
        app("PostToolUse", cmd(payload))
    finally:
        db.close()
    assert {d[1] for d in data_calls(doubles)} == {str(second)}
    for root in (repo, second):
        turn = json.loads((root / ".mycelium/antigravity-app" / CID / "native-state.json").read_text())["turns"]["0"]
        assert turn["unresolved_commands"] == {} and turn["app_bindings"] == {"5": "call-synthetic-1"}


def test_ide_profile_never_consults_the_app_store(home, doubles, monkeypatch):
    home, repo = home
    monkeypatch.setattr(store, "read_row", lambda *a: pytest.fail("IDE consulted the App store"))
    payload = native_payload(home, repo, IDE_ROOT)
    ag.dispatch("PreInvocation", payload)
    ag.dispatch("PostToolUse", post(payload, 2, "run_command", {"CommandLine": "true", "Cwd": str(repo)}))
    ag.dispatch("PostToolUse", post(payload, 3, "write_file", {"TargetFile": str(repo / "x")}))


# ---- Edits: typed successful built-in write_file only --------------------------------------------

def edit_event(payload, path, step=7, error="", args=None, name="write_file"):
    return post(payload, step, name, args or edit_args(path), error=error)


def replace_args(path):
    return {"Path": path, "Replacement": "new text", "Target": "old text"}


def batch_replace_args(path, edits=None):
    return {"Path": path, "Edits": [{"Target": "old1", "Replacement": "new1"},
                                    {"Target": "old2", "Replacement": "new2"}] if edits is None else edits}


def test_app_2_36_batch_edit_file_is_verified_recovered_and_reported(native):
    """Captured App 2.36+ wire shape: batch edit_file(Path=..., Edits=[{Target, Replacement}, ...])."""
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    args = batch_replace_args(target)
    db.put(7, edit_payload(target, name="edit_file", kind=store.EDIT_EDIT, args=args))
    verified = store.edit(CID, 7, "edit_file", target)
    assert verified["path"] == target and verified["kind"] == store.EDIT_EDIT
    assert verified["tool"] == "edit_file" and verified["content_sha256"] is None
    recovered = store.recover_edits(CID, -1, 10)
    assert recovered["status"] == "complete" and recovered["rejected"] == {}
    assert len(recovered["edits"]) == 1 and recovered["edits"][0]["content_sha256"] is None
    report = store.edit_shape_report()
    assert report["status"] == "recognized" and report["recognized"] == 1 and report["unrecognized"] == 0
    app("PostToolUse", edit_event(payload, target, args=args, name="edit_file"))
    assert [(n, d["tool_input"]) for _, n, d in calls] == [
        ("mycelium-activity-tracker.sh", {"file_path": target}),
        ("mycelium-io-observer.sh", {"file_path": target})]
    assert not [c for c in state_of(repo)["context"] if "does not recognise" in c]


def test_edit_shape_report_counts_app_2_36_wire_shapes(native):
    """The census says which App 2.36+ argument forms a live run used, so an audit can tell
    exercised from unexercised (0). Single edits and plain commands count toward none."""
    home, repo, payload, calls, db = native
    report = store.edit_shape_report()
    assert report["wire_shapes"] == dict.fromkeys(store.WIRE_SHAPES, 0)
    target = str(repo / "sub/notes.md")
    db.put(7, edit_payload(target, name="edit_file", kind=store.EDIT_EDIT, args=batch_replace_args(target)))
    db.put(8, edit_payload(target, step=8, call_id="call-census-single", name="edit_file", kind=store.EDIT_EDIT,
                           args={"Path": target, "Target": "a", "Replacement": "b"}))
    plain = {"CommandLine": COMMAND, "WaitMsBeforeAsync": 5000, "toolSummary": "plain"}
    timeout = dict(plain, CommandLine="echo timeout", NotificationTimeoutSeconds=300)
    bypass = dict(plain, CommandLine="echo bypass", BypassSandbox=True)
    unsupported = dict(plain, CommandLine="echo daemon", BypassSandbox=True, IsDaemon=True)
    for step, args in ((9, plain), (10, timeout), (11, bypass), (12, unsupported)):
        db.put(step, command_payload(str(repo / "sub"), step=step, command=args["CommandLine"], args=args,
                                     call_id=f"call_census_{step}"))
    report = store.edit_shape_report()
    assert report["status"] == "recognized" and report["recognized"] == 2
    assert report["wire_shapes"] == {"edit_file_batch": 1, "run_command_notification_timeout": 1,
                                     "run_command_bypass_sandbox": 1}


def test_wire_shape_census_row_limit_ignores_rows_that_only_mention_run_command(native):
    """Codex review: another tool's newer row naming run_command in its arguments must not
    use up the command-row limit and hide a real command."""
    home, repo, payload, calls, db = native
    timeout = {"CommandLine": "echo timeout", "WaitMsBeforeAsync": 5000, "NotificationTimeoutSeconds": 60}
    db.put(9, command_payload(str(repo / "sub"), step=9, command="echo timeout", args=timeout,
                              call_id="call_census_timeout"))
    decoy = str(repo / "run_command.txt")
    db.put(10, edit_payload(decoy, step=10, call_id="call-census-decoy", name="write_file",
                            args={"Path": decoy, "Content": "run_command", "Overwrite": True}))
    report = store.edit_shape_report(max_rows=1)
    assert report["wire_shapes"]["run_command_notification_timeout"] == 1


def test_wire_shape_census_edit_limit_ignores_rows_that_only_mention_edit_file(native):
    """Codex review round 2: a newer command row naming edit_file must not use up the
    edit-row limit and hide a real batch edit."""
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    db.put(7, edit_payload(target, name="edit_file", kind=store.EDIT_EDIT, args=batch_replace_args(target)))
    decoy = {"CommandLine": "echo edit_file", "WaitMsBeforeAsync": 5000}
    db.put(9, command_payload(str(repo / "sub"), step=9, command="echo edit_file", args=decoy,
                              call_id="call_census_decoy"))
    report = store.edit_shape_report(max_rows=1)
    assert report["wire_shapes"]["edit_file_batch"] == 1 and report["recognized"] == 1


def test_wire_shape_census_finds_edits_whose_tool_name_sits_past_512_bytes(native):
    """Codex review round 3: a long call id pushes the encoded tool name past a fixed
    window; the census must still see the row (and an unsupported one must still warn)."""
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    db.put(7, edit_payload(target, name="edit_file", kind=store.EDIT_EDIT, call_id="c" * 600,
                           args={"Path": target, "Target": "a", "Replacement": "b", "Extra": 1}))
    report = store.edit_shape_report()
    assert report["status"] == "unrecognized" and report["unrecognized"] == 1


def test_wire_shape_census_can_scan_one_named_conversation(native):
    """A live probe reads its own conversation's store, not whichever store is newest."""
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    db.put(7, edit_payload(target, name="edit_file", kind=store.EDIT_EDIT, args=batch_replace_args(target)))
    own = store.edit_shape_report(conversation=CID)
    assert own["conversations"] == [CID] and own["wire_shapes"]["edit_file_batch"] == 1
    other = store.edit_shape_report(conversation="00000000-0000-4000-8000-000000000000")
    assert other["status"] == "unavailable" and other["conversations"] == []


@pytest.mark.parametrize("count", [1, store.MAX_BATCH_EDITS])
def test_batch_edit_file_accepts_exact_count_boundaries(home, count):
    home, repo = home
    db = Store(home)
    target = str(repo / "notes.md")
    args = batch_replace_args(target, [{"Target": "a", "Replacement": "b"}] * count)
    try:
        db.put(7, edit_payload(target, name="edit_file", kind=store.EDIT_EDIT, args=args))
        verified = store.edit(CID, 7, "edit_file", target)
        assert verified["path"] == target and verified["content_sha256"] is None
    finally:
        db.close()


@pytest.mark.parametrize("case", [
    "missing-path", "path-not-str", "empty-path", "relative-path", "traversal-path", "nul-path",
    "write-file-nul-path",
    "mixed-target", "mixed-replacement", "mixed-both", "empty-edits", "over-max-edits",
    "edits-none", "edits-dict", "edits-str", "edits-int", "item-not-dict",
    "item-missing-target", "item-missing-replacement", "item-extra-key",
    "item-target-not-str", "item-replacement-not-str", "item-second-malformed",
    "batch-as-create-kind", "write-file-with-edits",
])
def test_malformed_batch_edit_file_raises_unrecognized_shape(home, case):
    home, repo = home
    db = Store(home)
    target = str(repo / "notes.md")
    one = [{"Target": "a", "Replacement": "b"}]
    args = {
        "missing-path": {"Edits": one},
        "path-not-str": {"Path": None, "Edits": one},
        "empty-path": {"Path": "", "Edits": one},
        "relative-path": {"Path": "notes.md", "Edits": one},
        "traversal-path": {"Path": f"{repo}/sub/../notes.md", "Edits": one},
        "nul-path": {"Path": f"{target}\x00x", "Edits": one},
        "write-file-nul-path": {"Path": f"{target}\x00x", "Content": "x", "Overwrite": True},
        "mixed-target": {"Path": target, "Edits": one, "Target": "x"},
        "mixed-replacement": {"Path": target, "Edits": one, "Replacement": "y"},
        "mixed-both": {"Path": target, "Edits": one, "Target": "x", "Replacement": "y"},
        "empty-edits": {"Path": target, "Edits": []},
        "over-max-edits": {"Path": target, "Edits": [{"Target": "a", "Replacement": "b"}] * 1001},
        "edits-none": {"Path": target, "Edits": None},
        "edits-dict": {"Path": target, "Edits": {"Target": "a", "Replacement": "b"}},
        "edits-str": {"Path": target, "Edits": "old->new"},
        "edits-int": {"Path": target, "Edits": 1},
        "item-not-dict": {"Path": target, "Edits": ["bad"]},
        "item-missing-target": {"Path": target, "Edits": [{"Replacement": "b"}]},
        "item-missing-replacement": {"Path": target, "Edits": [{"Target": "a"}]},
        "item-extra-key": {"Path": target, "Edits": [{"Target": "a", "Replacement": "b", "Extra": "c"}]},
        "item-target-not-str": {"Path": target, "Edits": [{"Target": 123, "Replacement": "b"}]},
        "item-replacement-not-str": {"Path": target, "Edits": [{"Target": "a", "Replacement": None}]},
        "item-second-malformed": {"Path": target, "Edits": [{"Target": "a", "Replacement": "b"},
                                                            {"Target": "c", "Replacement": 4}]},
        "batch-as-create-kind": {"Path": target, "Edits": one},
        "write-file-with-edits": {"Path": target, "Edits": one},
    }[case]
    name = "write_file" if case in ("write-file-with-edits", "write-file-nul-path") else "edit_file"
    kind = (store.EDIT_OVERWRITE if name == "write_file" else
            store.EDIT_CREATE if case == "batch-as-create-kind" else store.EDIT_EDIT)
    typed_path = args["Path"] if isinstance(args.get("Path"), str) and args["Path"] else target
    try:
        db.put(7, edit_payload(target, name=name, kind=kind, args=args, typed_path=typed_path))
        with pytest.raises(store.UnrecognizedShape):
            store.edit(CID, 7, name, typed_path)
        report = store.edit_shape_report()
        assert report["status"] == "unrecognized" and report["unrecognized"] == 1
    finally:
        db.close()


@pytest.mark.parametrize("name,kind", [("write_file", store.EDIT_CREATE), ("write_file", store.EDIT_OVERWRITE),
                                       ("edit_file", store.EDIT_EDIT)])
def test_verified_native_create_overwrite_and_edit_kinds_are_tracked(native, name, kind):
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    args = replace_args(target) if name == "edit_file" else dict(edit_args(target), Overwrite=kind == 2)
    db.put(7, edit_payload(target, name=name, kind=kind, args=args))
    app("PostToolUse", edit_event(payload, target, args=args, name=name))
    # Activity credit, then the I/O observer's edit observation (closing its PreToolUse interval).
    assert [(n, d["tool_input"]) for _, n, d in calls] == [("mycelium-activity-tracker.sh", {"file_path": target}),
                                                         ("mycelium-io-observer.sh", {"file_path": target})]


@pytest.mark.parametrize("case", ["write-as-edit-kind", "edit-as-create-kind", "edit-as-overwrite-kind",
                                  "edit-with-write-args", "edit-failed", "edit-running", "edit-kind-missing",
                                  "edit-living-path"])
def test_edit_kind_must_match_its_tool_and_succeed(native, case):
    home, repo, payload, calls, db = native
    target = str(repo / (".living/learnings.md" if case == "edit-living-path" else "notes.md"))
    name = "write_file" if case == "write-as-edit-kind" else "edit_file"
    args = edit_args(target) if name == "write_file" or case == "edit-with-write-args" else replace_args(target)
    row = {"write-as-edit-kind": dict(kind=3), "edit-as-create-kind": dict(kind=1),
           "edit-as-overwrite-kind": dict(kind=2), "edit-with-write-args": dict(kind=3),
           "edit-failed": dict(kind=3, status=7, result=False), "edit-running": dict(kind=3, status=2),
           "edit-kind-missing": dict(kind=0), "edit-living-path": dict(kind=3)}[case]
    db.put(7, edit_payload(target, name=name, args=args, **row))
    app("PostToolUse", edit_event(payload, target, args=args, name=name))
    assert calls == [] and state_of(repo)["unresolved_commands"] == {}


def test_verified_native_edit_is_tracked(native):
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    db.put(7, edit_payload(target))
    app("PostToolUse", edit_event(payload, target))
    assert [(n, d["tool_name"], d["tool_input"]) for _, n, d in calls] == [
        ("mycelium-activity-tracker.sh", "Write", {"file_path": target}),
        ("mycelium-io-observer.sh", "Write", {"file_path": target})]
    observed = calls[1][2]
    assert (observed["hook_event_name"], observed["tool_use_id"]) == ("PostToolUse", ag.observer_call_id(7))
    app("PostToolUse", edit_event(payload, target))
    assert len(calls) == 2  # a redelivered event observes nothing twice


@pytest.mark.parametrize("case", ["failed-edit", "no-result", "wrong-type", "outside-root", "protected",
                                  "no-row", "hook-error", "wrong-name", "running", "kind-unknown",
                                  "kind-missing", "typed-path-differs", "hook-path-differs", "hook-no-path",
                                  "row-extra-arg"])
def test_failed_or_unverified_edit_is_not_tracked(native, tmp_path, case):
    home, repo, payload, calls, db = native
    target = str(tmp_path / "outside.md") if case == "outside-root" else \
        str(repo / ".living/learnings.md") if case == "protected" else str(repo / "notes.md")
    row = {"failed-edit": dict(status=7, result=False), "no-result": dict(result=False),
           "wrong-type": dict(type_url=store.RUN_COMMAND_TYPE), "wrong-name": dict(name="run_command"),
           "running": dict(status=2), "kind-unknown": dict(kind=4), "kind-missing": dict(kind=0),
           "typed-path-differs": dict(typed_path=str(repo / "other.md")),
           "row-extra-arg": dict(args=dict(edit_args(target), TargetFile=target))}.get(case, {})
    if case != "no-row":
        db.put(7, edit_payload(target, **row))
    hook_args = {"hook-path-differs": edit_args(str(repo / "other.md")),
                 "hook-no-path": {"Content": "x"}}.get(case)
    app("PostToolUse", edit_event(payload, target, error="failed" if case == "hook-error" else "", args=hook_args))
    assert calls == []
    assert state_of(repo).get("unresolved_commands", {}) == {}  # edits never block Stop


# ---- Strictly read-only: no byte, file or lock of the App's store changes ------------------------

def store_files(directory):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(directory.iterdir())}


@pytest.mark.parametrize("live_writer", [True, False])
def test_store_reads_leave_every_app_file_byte_identical(native, live_writer):
    """Regression: a mode=ro WAL reader still writes the App's -shm index (read
    marks, or a new -shm when none exists). Reads must touch nothing."""
    home, repo, payload, calls, db = native
    target = str(repo / "notes.md")
    db.put(5, command_payload(str(repo)))
    db.put(7, edit_payload(target))
    if not live_writer:
        db.close()  # the App has exited: its -wal/-shm may or may not remain
    directory = db.path.parent
    before = store_files(directory)
    assert store.command(CID, 5, COMMAND)["exit_code"] == 0
    assert store.edit(CID, 7, "write_file", target)["path"] == target
    assert [e["step"] for e in store.recover_edits(CID, -1, 10)["edits"]] == [7]
    assert store.edit_shape_report()["status"] == "recognized"
    assert store_files(directory) == before


# ---- The FileEdit record type is an assumption: an unrecognised shape must be visible ----------

SHAPE_CASES = {"other-type": dict(type_url="type.googleapis.com/exa.cortex.core.tools.FileWrite"),
               "no-result": dict(result=False), "kind-unknown": dict(kind=4), "kind-missing": dict(kind=0),
               "row-extra-arg": "extra", "path-missing": dict(typed_path=False),
               "path-wrong-wire-type": dict(typed_path=b"varint")}


@pytest.mark.parametrize("case", sorted(SHAPE_CASES))
def test_unrecognised_edit_record_shape_is_reported_not_silent(native, case):
    home, repo, payload, calls, db = native
    target = str(repo / "notes.md")
    row = SHAPE_CASES[case]
    if row == "extra":
        row = dict(args=dict(edit_args(target), Encoding="utf-8"))
    db.put(7, edit_payload(target, **row))
    app("PostToolUse", edit_event(payload, target))
    assert calls == []  # still never guessed as tracked
    warnings = [c for c in state_of(repo)["context"] if "does not recognise" in c]
    assert len(warnings) == 1 and "step 7" in warnings[0] and "doctor" in warnings[0]
    app("PostToolUse", edit_event(payload, target))  # a repeat callback does not duplicate it
    assert len([c for c in state_of(repo)["context"] if "does not recognise" in c]) == 1
    assert state_of(repo).get("unresolved_commands", {}) == {}  # edits never block Stop


@pytest.mark.parametrize("case", ["verified", "failed-edit", "running", "hook-path-differs", "no-row"])
def test_ordinary_edit_outcomes_raise_no_shape_warning(native, case):
    home, repo, payload, calls, db = native
    target = str(repo / "notes.md")
    row = {"failed-edit": dict(status=7, result=False), "running": dict(status=2)}.get(case, {})
    if case != "no-row":
        db.put(7, edit_payload(target, **row))
    hook_args = edit_args(str(repo / "other.md")) if case == "hook-path-differs" else None
    app("PostToolUse", edit_event(payload, target, args=hook_args))
    assert not [c for c in state_of(repo)["context"] if "does not recognise" in c]


def test_edit_shape_report_counts_recognised_and_unrecognised_rows_read_only(home):
    home, repo = home
    db = Store(home)
    try:
        assert store.edit_shape_report()["status"] == "no-evidence"
        db.put(3, edit_payload(str(repo / "a.md"), step=3))
        assert store.edit_shape_report()["status"] == "recognized"
        db.put(4, edit_payload(str(repo / "b.md"), step=4, call_id="call-b",
                               type_url="type.googleapis.com/exa.cortex.core.tools.FileWrite"))
        before = {p.name: p.read_bytes() for p in db.path.parent.iterdir() if not p.name.endswith("-shm")}
        report = store.edit_shape_report()
        after = {p.name: p.read_bytes() for p in db.path.parent.iterdir() if not p.name.endswith("-shm")}
    finally:
        db.close()
    assert before == after
    assert report["status"] == "unrecognized" and report["edit_rows"] == 2
    assert report["recognized"] == 1 and report["unrecognized"] == 1
    assert report["conversations_scanned"] == 1


def test_edit_shape_report_without_a_store_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert store.edit_shape_report()["status"] == "unavailable"
    assert not (tmp_path / ".gemini").exists()


# ---- Real shared hooks: verified App command reaches lineage and one accepted Stop ---------------

def test_real_app_verified_command_reaches_lineage_and_accepts_once(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "research α"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    for name in ("learnings", "decisions", "conventions"):
        (repo / f".living/{name}.md").write_text(f"# {name}\n")
    (repo / ".gitignore").write_text(".mycelium/\n")
    (repo / "data.csv").write_text("x\n1\n")
    (repo / "analysis.py").write_text("import pandas as pd\ndf = pd.read_csv('data.csv')\n"
                                      "df.to_csv('out.csv')\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "-qm", "fixture"], check=True)
    payload = native_payload(home, repo, APP_ROOT)
    app("PreInvocation", payload)
    run = repo / ".mycelium/run" / ag.APP_HOST / f"{CID}-turn-0"
    db = Store(home)
    try:
        db.put(5, command_payload(str(repo), exit_code=0))
        write_transcript(Path(payload["transcriptPath"]), [USER, {"step_index": 5, "source": "MODEL",
                         "type": "GENERIC", "status": "DONE"}])
        app("PostToolUse", cmd(payload))
    finally:
        db.close()
    events = [json.loads(line) for line in (run / "mycelium-data-events.tmp").read_text().splitlines()]
    assert len(events) == 1 and events[0]["bash_exit"] == 0
    # The model's next invocation injects the post-action guidance; the App records it.
    message = app("PreInvocation", dict(payload, initialNumSteps=6))["injectSteps"][0]["ephemeralMessage"]
    write_transcript(Path(payload["transcriptPath"]), [USER, {"step_index": 5, "source": "MODEL",
                     "type": "GENERIC", "status": "DONE"}, {"step_index": 6, "source": "SYSTEM_SDK",
                     "type": "EPHEMERAL_MESSAGE", "status": "DONE", "content": message}])
    # The real Stop check requires the session-end knowledge update after analysis work.
    (repo / ".living/learnings.md").write_text("# learnings\n\n- Synthetic analysis recorded.\n")
    assert app("Stop", stop(payload)) == {}
    receipt = json.loads((run / "accepted-stop.json").read_text())
    assert receipt["host"] == ag.APP_HOST and receipt["status"] == "accepted"
    lineage = list((repo / ".living/log/data-lineage").glob("*.json"))
    assert len(lineage) == 1
    manifest = json.dumps(json.loads(lineage[0].read_text()), ensure_ascii=False)
    assert str(repo / "analysis.py") in manifest and "data.csv" in manifest
    assert app("Stop", stop(payload, executionNum=1)) == {}


def test_workspace_root_with_trailing_space_is_not_trimmed_into_a_neighbor(tmp_path):
    """Regression: strip() on `git rev-parse --show-toplevel` turned `proj ` into
    `proj`, so a neighboring opted-in repository received lifecycle state."""
    spaced, neighbor = tmp_path / "proj ", tmp_path / "proj"
    for repo in (spaced, neighbor):
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".living").mkdir()
    assert ag.roots_for({"workspacePaths": [str(spaced)]}) == [spaced.resolve()]


# ---- Settling async App commands: crash safety and the shared Stop budget ------------------------

def queue_async(payload, db, repo, steps):
    for step in steps:
        call = f"call-async-{step}"
        db.put(step, command_payload(str(repo), step=step, status=2, completed=False, typed=False,
                                     block=False, call_id=call))
        app("PostToolUse", cmd(payload, step=step))
    for step in steps:  # the same rows become terminal before the next event
        db.put(step, command_payload(str(repo), step=step, exit_code=0, call_id=f"call-async-{step}"))


def test_interrupt_after_binding_never_drops_a_pending_command(native, monkeypatch):
    """Regression: the pending entry was removed and saved before any capture action was
    journaled, so a kill at that boundary let Stop accept without the command's lineage."""
    home, repo, payload, calls, db = native
    queue_async(payload, db, repo, [5])
    original, killed = ag.atomic_write_text, []

    def write(path, text, **kw):
        original(path, text, **kw)
        turn = json.loads(text).get("turns", {}).get("0", {}) if path.name == "native-state.json" else {}
        if not killed and "5" in turn.get("app_bindings", {}):
            killed.append(True)
            raise KeyboardInterrupt  # the process dies right after this durable write

    monkeypatch.setattr(ag, "atomic_write_text", write)
    with pytest.raises(KeyboardInterrupt):
        app("PreInvocation", dict(payload, initialNumSteps=6))
    monkeypatch.setattr(ag, "atomic_write_text", original)
    assert data_calls(calls) == []
    assert app("Stop", stop(payload)) == {}
    assert data_calls(calls) == [(h, str(repo), {"command": COMMAND}, {"exit_code": 0}) for h in DATA_HOOKS]
    assert state_of(repo)["app_pending"] == {} and state_of(repo)["status"] == "accepted"


def test_stop_settles_pending_commands_within_the_shared_deadline(native, monkeypatch):
    """Regression: every terminal App command was captured before the Stop deadline was
    checked, so three commands at 8 s per hook overran the native 45 s Stop timeout."""
    home, repo, payload, calls, db = native
    queue_async(payload, db, repo, [5, 6, 7])
    clock, timeouts = [1000.0], []
    monkeypatch.setattr(ag.time, "monotonic", lambda: clock[0])
    recorder = ag.run_hook

    def slow(name, data, root, plugin, **kw):
        if name in DATA_HOOKS:
            timeouts.append(kw.get("timeout"))
            clock[0] += 8
        return recorder(name, data, root, plugin, **kw)

    monkeypatch.setattr(ag, "run_hook", slow)
    first = app("Stop", stop(payload))
    assert first["decision"] == "continue" and "time" in first["reason"]
    assert clock[0] - 1000.0 <= ag.APP_STOP_BUDGET_SECONDS - ag.APP_FINALIZE_RESERVE_SECONDS + 12
    assert timeouts and all(t is not None and t <= ag.APP_RECOVERY_ACTION_SECONDS for t in timeouts)
    turn = state_of(repo)
    assert not turn["uncertain"] and "running" not in turn["actions"].values()
    assert turn["status"] == "active" and turn["app_pending"]  # the rest waits, still owed
    for _ in range(3):  # each later Stop gets a fresh budget and settles more
        if app("Stop", stop(payload, executionNum=1)) == {}:
            break
    done = [c for c in data_calls(calls)]
    assert len(done) == 6 and state_of(repo)["status"] == "accepted"


def test_real_app_2_32_1_run_command_with_explicit_false_flags_is_verified(native):
    """Regression from a live App 2.32.1 audit: the model sent every run_command with explicit
    BypassSandbox false and IsDaemon false (these exact argument keys and values). IsDaemon was
    not an allowed key, so every command stayed unresolved and Stop could never accept."""
    home, repo, payload, calls, db = native
    line = "env -C analysis/example python3 run.py --help"
    args = {"BypassSandbox": False, "CommandLine": line, "IsDaemon": False, "WaitMsBeforeAsync": 10000,
            "toolSummary": "Run positive probe command"}
    db.put(12, command_payload(str(repo), step=12, command=line, args=args, call_id="call_17710939438254987027"))
    app("PostToolUse", post(payload, 12, "run_command", args))
    turn = state_of(repo)
    assert turn.get("unresolved_commands", {}) == {} and turn["app_bindings"] == {"12": "call_17710939438254987027"}
    assert data_calls(calls) == [(h, str(repo), {"command": line}, {"exit_code": 0}) for h in DATA_HOOKS]


def test_command_still_running_at_the_final_stop_allowance_is_recorded_unverified(native):
    """A command the App never marks terminal held Stop forever (then ended incomplete with
    nothing published). It blocks only within the allowance, then is recorded as unverified."""
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo), status=2, completed=False, typed=False, block=False))
    app("PostToolUse", cmd(payload))
    for attempt in range(ag.MAX_STOP_RETRIES):
        blocked = app("Stop", stop(payload, executionNum=attempt))
        assert blocked["decision"] == "continue" and "still running" in blocked["reason"]
    assert app("Stop", stop(payload, executionNum=ag.MAX_STOP_RETRIES)) == {}
    turn = state_of(repo)
    assert turn["status"] == "accepted" and turn["app_pending"] == {}
    assert turn["unverified_provenance"] == {"5": ag.FINAL_PENDING} and data_calls(calls) == []


def test_only_the_last_allowed_stop_tells_the_hook_no_continuation_remains(native, monkeypatch):
    """A block on the last allowed Stop never reaches the agent (the turn is marked
    incomplete), so the shared hook is told and publishes the fallback instead."""
    home, repo, payload, calls, db = native
    seen = []

    def hook(name, data, root, plugin, **kw):
        calls.append((ag.active_host(), name, data))
        if name == "mycelium-stop-check.sh":
            seen.append(kw.get("last_stop"))
            if len(seen) <= ag.MAX_STOP_RETRIES:
                return {"decision": "block", "reason": "triage first"}
        return {}

    monkeypatch.setattr(ag, "run_hook", hook)
    for attempt in range(ag.MAX_STOP_RETRIES):
        assert app("Stop", stop(payload, executionNum=attempt))["decision"] == "continue"
    assert app("Stop", stop(payload, executionNum=ag.MAX_STOP_RETRIES)) == {}
    assert seen == [False] * ag.MAX_STOP_RETRIES + [True]
    assert state_of(repo)["status"] == "accepted"


def test_run_hook_sets_the_no_continuation_flag_only_when_asked(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setenv(ag.NO_CONTINUATION_ENV, "1")
    monkeypatch.setattr(ag, "active_host", lambda: "antigravity-app")

    class Captured(Exception):
        pass

    def fake_run(*args, **kwargs):
        captured.append(kwargs["env"])
        raise Captured

    monkeypatch.setattr(ag.subprocess, "run", fake_run)
    for last_stop in (False, True):
        with pytest.raises(Captured):
            ag.run_hook("mycelium-stop-check.sh", {"session_id": "s"}, tmp_path, tmp_path,
                        last_stop=last_stop)
    assert [env.get(ag.NO_CONTINUATION_ENV) for env in captured] == [None, "1"]


# ---- Post-action reminders queued after the last PreInvocation reach the agent at Stop ----------

def remind_and_block(monkeypatch, calls, stop_blocks=0):
    """Post-action returns a reminder; the stop-check blocks `stop_blocks` times, then accepts."""
    remaining = [stop_blocks]

    def hook(name, data, root, plugin, **kw):
        calls.append((ag.active_host(), name, data))
        if name == "mycelium-post-action.sh":
            return {"hookSpecificOutput": {"additionalContext": "POST-ACTION: append to learnings"}}
        if name == "mycelium-stop-check.sh" and remaining[0]:
            remaining[0] -= 1
            return {"decision": "block", "reason": "triage first"}
        return {}

    monkeypatch.setattr(ag, "run_hook", hook)


def test_reminder_queued_after_the_last_preinvocation_is_delivered_by_one_stop_block(native, monkeypatch):
    """Regression: Stop accepted while a post-action reminder queued by the final command
    had never been injected (no PreInvocation ran between that command and Stop)."""
    home, repo, payload, calls, db = native
    remind_and_block(monkeypatch, calls)
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    assert len(state_of(repo)["reminders"]) == 1
    first = app("Stop", stop(payload))
    assert first["decision"] == "continue" and "POST-ACTION: append to learnings" in first["reason"]
    assert state_of(repo)["reminders"] == {}  # delivered through the Stop reason, not repeated
    assert not any(n == "mycelium-stop-check.sh" for _, n, _ in calls)
    assert app("Stop", stop(payload, executionNum=1)) == {}
    assert state_of(repo)["status"] == "accepted"


def test_reminder_already_injected_does_not_block_stop(native, monkeypatch):
    home, repo, payload, calls, db = native
    remind_and_block(monkeypatch, calls)
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    token = next(iter(state_of(repo)["reminders"]))
    records = [USER, {"step_index": 6, "source": "SYSTEM_SDK", "type": "EPHEMERAL_MESSAGE", "status": "DONE",
                      "content": f"[Mycelium reminder {token}] Post-action guidance"}]
    write_transcript(Path(payload["transcriptPath"]), records)
    assert app("Stop", stop(payload)) == {}
    assert state_of(repo)["status"] == "accepted"


def injected(result):
    return "\n".join(step.get("ephemeralMessage", "") for step in result.get("injectSteps", []))


@pytest.mark.parametrize("record_type", ["SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE"])
def test_a_queued_reminder_is_injected_once(native, monkeypatch, record_type):
    """Live App 2.36 and agy 1.5.25 record an injected message as SYSTEM_SDK SYSTEM_MESSAGE.
    Only EPHEMERAL_MESSAGE acknowledged delivery, so the full post-action block (11-14 KB) was
    injected again at every PreInvocation until Stop. Once the host shows it, it is not re-sent."""
    home, repo, payload, calls, db = native
    remind_and_block(monkeypatch, calls)
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    (token,) = state_of(repo)["reminders"]
    first = injected(app("PreInvocation", dict(payload, initialNumSteps=6)))
    assert first.count(f"[Mycelium reminder {token}]") == 1 and "POST-ACTION: append to learnings" in first
    write_transcript(Path(payload["transcriptPath"]), [USER, {
        "step_index": 6, "source": "SYSTEM_SDK", "type": record_type, "status": "DONE", "content": first}])
    second = injected(app("PreInvocation", dict(payload, initialNumSteps=7)))
    assert "[Mycelium reminder" not in second and "POST-ACTION" not in second
    assert state_of(repo)["reminders"] == {}


@pytest.mark.parametrize("source,record_type", [("MODEL", "GENERIC"), ("MODEL", "PLANNER_RESPONSE"),
                                                ("SYSTEM_SDK", "USER_INPUT")])
def test_a_reminder_quoted_by_anything_but_the_host_is_not_delivered(native, monkeypatch, source, record_type):
    home, repo, payload, calls, db = native
    remind_and_block(monkeypatch, calls)
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    (token,) = state_of(repo)["reminders"]
    write_transcript(Path(payload["transcriptPath"]), [USER, {
        "step_index": 6, "source": source, "type": record_type, "status": "DONE",
        "content": f"[Mycelium reminder {token}] quoted"}])
    again = injected(app("PreInvocation", dict(payload, initialNumSteps=7)))
    assert again.count(f"[Mycelium reminder {token}]") == 1 and token in state_of(repo)["reminders"]


def test_reminder_at_the_final_stop_allowance_is_logged_not_held(native, monkeypatch):
    home, repo, payload, calls, db = native
    remind_and_block(monkeypatch, calls, stop_blocks=ag.MAX_STOP_RETRIES)
    for attempt in range(ag.MAX_STOP_RETRIES):
        assert app("Stop", stop(payload, executionNum=attempt))["decision"] == "continue"
    db.put(5, command_payload(str(repo)))
    app("PostToolUse", cmd(payload))
    assert app("Stop", stop(payload, executionNum=ag.MAX_STOP_RETRIES)) == {}
    turn = state_of(repo)
    assert turn["status"] == "accepted" and turn["reminders"] == {}
    assert len(turn["undelivered_reminders"]) == 1
