"""Antigravity CLI (`agy`) profile: its own native root, step store, state, and shared-hook host.

The CLI dispatches the same hook events with the same payload fields and tool names
as the Antigravity App, and keeps the same conversation-store schema, under its own
data root ``~/.gemini/antigravity-cli`` (agy 1.5.16). Fixtures are synthetic rows in
the App's observed wire shape, written to the CLI's own store; identifiers are
synthetic, not native IDs.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import antigravity_app_store as store
import antigravity_hooks as ag
import io_observer as io
from test_antigravity_app import (APP_ROOT, CID, IDE_ROOT, USER, doubles, home, native_payload,  # noqa: F401
                                  post, run_shell, shell_host, stop, tree)
from test_antigravity_app_native import COMMAND, DATA_HOOKS, Store, command_payload, data_calls, edit_args, \
    edit_payload
from test_antigravity_pre_tool_use import ALLOW, append, index_status, project, run_analysis, run_wrapper  # noqa: F401

pytestmark = pytest.mark.platform

CLI_ROOT = (".gemini", "antigravity-cli", "brain")
CLI_STORE = (".gemini", "antigravity-cli", "conversations")


def cli_host(event, payload, **kw):
    return ag.dispatch(event, payload, host=ag.CLI_HOST, **kw)


class CliStore(Store):
    """The synthetic writer, at the CLI's own conversation store."""

    def __init__(self, home, cid=CID):
        original = store.STORE_ROOT
        store.STORE_ROOT = CLI_STORE
        try:
            super().__init__(home, cid)
        finally:
            store.STORE_ROOT = original


def cli_state(repo):
    return json.loads((repo / ".mycelium" / ag.CLI_HOST / CID / "native-state.json").read_text())["turns"]["0"]


@pytest.fixture
def native(home, doubles):
    home, repo = home
    (repo / "sub").mkdir()
    payload = native_payload(home, repo, CLI_ROOT)
    cli_host("PreInvocation", payload)
    doubles.clear()
    db = CliStore(home)
    yield home, repo, payload, doubles, db
    db.close()


def cmd(payload, step=5, command=COMMAND):
    return post(payload, step, "run_command",
                {"CommandLine": command, "WaitMsBeforeAsync": 5000, "toolSummary": "synthetic"})


# ---- Profile contract ---------------------------------------------------------------------------

def test_cli_profile_has_its_own_roots_lock_and_label():
    spec = ag.profile(ag.CLI_HOST)
    assert ag.CLI_HOST == "antigravity-cli"
    assert spec["label"] == "Antigravity CLI"
    assert spec["native_root"] == CLI_ROOT and spec["store_root"] == CLI_STORE
    # Only the transcript the CLI's hook payload names; the CLI also writes
    # transcript.jsonl, which no payload has pointed at.
    assert spec["transcripts"] == frozenset({"transcript_full.jsonl"})
    locks = [ag.profile(h)["lock"] for h in ag.PROFILES]
    assert len(set(locks)) == len(locks) == 3
    assert ag.profile(ag.APP_HOST)["store_root"] == store.STORE_ROOT
    assert ag.profile(ag.HOST)["store_root"] is None


def test_cli_exact_native_conversation_is_admitted(home, doubles):
    home, repo = home
    response = cli_host("PreInvocation", native_payload(home, repo, CLI_ROOT))
    message = response["injectSteps"][0]["ephemeralMessage"]
    assert "MYCELIUM — Antigravity CLI" in message
    assert [(h, n) for h, n, _ in doubles] == [(ag.CLI_HOST, "mycelium-health.sh")]
    assert (repo / ".mycelium/antigravity-cli" / CID / "native-state.json").is_file()
    assert not (repo / ".mycelium/antigravity-app").exists() and not (repo / ".mycelium/antigravity-ide").exists()


@pytest.mark.parametrize("host,parts,name", [
    ("antigravity-cli", APP_ROOT, "transcript_full.jsonl"),
    ("antigravity-cli", IDE_ROOT, "transcript_full.jsonl"),
    ("antigravity-cli", CLI_ROOT, "transcript.jsonl"),
    ("antigravity-cli", (".gemini", "antigravity-cli", "conversations"), "transcript_full.jsonl"),
    ("antigravity-cli", ("elsewhere", ".gemini", "antigravity-cli", "brain"), "transcript_full.jsonl"),
    ("antigravity-app", CLI_ROOT, "transcript_full.jsonl"),
    ("antigravity-ide", CLI_ROOT, "transcript_full.jsonl"),
])
@pytest.mark.parametrize("event", ["PreInvocation", "PreToolUse", "PostToolUse", "Stop"])
def test_foreign_native_root_is_refused_before_any_workspace_probe(home, doubles, monkeypatch, host, parts, name,
                                                                    event):
    home, repo = home
    payload = native_payload(home, repo, parts, name=name)
    payload = dict(stop(payload), stepIdx=2, toolCall={"name": "run_command", "args": {"CommandLine": "true"}})
    before_repo, before_home = tree(repo), tree(home)
    probes = []
    for probe in ("roots_for", "read_state", "durable_lock"):
        monkeypatch.setattr(ag, probe, lambda *a, _probe=probe, **k: probes.append(_probe))
    with pytest.raises(ValueError):
        if event == "PreToolUse":
            ag.pre_tool_use(payload, host=host)
        else:
            ag.dispatch(event, payload, host=host)
    # Host proof comes first: no workspace probe, state read or lock, and nothing written.
    assert probes == []
    assert tree(repo) == before_repo and tree(home) == before_home and doubles == []


def test_same_uuid_in_app_and_cli_keeps_separate_state_locks_and_receipts(home, doubles, monkeypatch):
    home, repo = home
    locks = []
    real_lock = ag.durable_lock

    def recording(root, name, *a, **k):
        locks.append(name)
        return real_lock(root, name, *a, **k)

    monkeypatch.setattr(ag, "durable_lock", recording)
    ag.dispatch("PreInvocation", native_payload(home, repo, APP_ROOT), host=ag.APP_HOST)
    app_state = repo / ".mycelium/antigravity-app" / CID / "native-state.json"
    app_bytes = app_state.read_bytes()
    cli_host("PreInvocation", native_payload(home, repo, CLI_ROOT))
    assert app_state.read_bytes() == app_bytes
    assert (repo / ".mycelium/antigravity-cli" / CID / "native-state.json").is_file()
    assert locks == [f"antigravity-app-{CID}.lock", f"antigravity-cli-{CID}.lock"]
    session = f"{CID}-turn-0"
    for host in (ag.APP_HOST, ag.CLI_HOST):
        (repo / ".mycelium/run" / host / session).mkdir(parents=True, exist_ok=True)
    ag.record_accepted_stop(repo, session, ag.CLI_HOST)
    assert ag.accepted_stop(repo, session, ag.CLI_HOST)
    assert not ag.accepted_stop(repo, session, ag.APP_HOST)


# ---- Native evidence comes from the CLI's own store, never the App's ------------------------------

def test_verified_cli_command_maps_to_data_hooks_with_real_exit(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo / "sub"), exit_code=7))
    assert cli_host("PostToolUse", cmd(payload)) == {}
    expected = (str(repo / "sub"), {"command": COMMAND}, {"exit_code": 7})
    assert data_calls(calls) == [(hook, *expected) for hook in DATA_HOOKS]
    turn = cli_state(repo)
    assert turn.get("unresolved_commands", {}) == {} and turn["app_bindings"] == {"5": "call-synthetic-1"}
    assert cli_host("Stop", stop(payload)) == {}
    assert cli_state(repo)["status"] == "accepted"


def test_cli_command_recorded_only_in_the_app_store_is_unresolved(native):
    home, repo, payload, calls, db = native
    app_db = Store(home)  # the App's store holds a matching row; the CLI's has none
    try:
        app_db.put(5, command_payload(str(repo / "sub")))
        cli_host("PostToolUse", cmd(payload))
    finally:
        app_db.close()
    assert data_calls(calls) == []
    unresolved = cli_state(repo)["unresolved_commands"]
    assert list(unresolved) == ["5"] and "Antigravity CLI" in unresolved["5"]
    assert "Antigravity App" not in unresolved["5"]


def test_malformed_cli_pending_binding_is_refused_and_retained(native):
    home, repo, payload, calls, db = native
    path = repo / ".mycelium/antigravity-cli" / CID / "native-state.json"
    value = json.loads(path.read_text())
    value["turns"]["0"]["app_pending"] = {"5": {"command": COMMAND}}  # no call_id
    path.write_text(json.dumps(value))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="pending App command"):
        cli_host("Stop", stop(payload))
    assert path.read_bytes() == before


def test_app_never_reads_the_cli_store(home, doubles):
    home, repo = home
    payload = native_payload(home, repo, APP_ROOT)
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    doubles.clear()
    db = CliStore(home)
    try:
        db.put(5, command_payload(str(repo)))
        ag.dispatch("PostToolUse", cmd(payload), host=ag.APP_HOST)
    finally:
        db.close()
    assert data_calls(doubles) == []


@pytest.mark.parametrize("name,kind,args", [
    ("write_file", store.EDIT_CREATE, None),
    ("edit_file", store.EDIT_EDIT, "replace"),
])
def test_verified_cli_edit_is_tracked(native, name, kind, args):
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    args = {"Path": target, "Replacement": "new", "Target": "old"} if args == "replace" else edit_args(target)
    db.put(7, edit_payload(target, name=name, kind=kind, args=args))
    cli_host("PostToolUse", post(payload, 7, name, args))
    assert [(n, d["tool_input"]) for _, n, d in calls] == [
        ("mycelium-activity-tracker.sh", {"file_path": target}), ("mycelium-io-observer.sh", {"file_path": target})]


@pytest.mark.parametrize("name,kind,args", [
    ("write_file", store.EDIT_CREATE, None),
    ("edit_file", store.EDIT_EDIT, "replace"),
])
def test_cli_edit_recorded_only_in_the_app_store_is_not_tracked(native, name, kind, args):
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    args = {"Path": target, "Replacement": "new", "Target": "old"} if args == "replace" else edit_args(target)
    app_db = Store(home)  # the App's store holds a matching edit row; the CLI's has none
    try:
        app_db.put(7, edit_payload(target, name=name, kind=kind, args=args))
        cli_host("PostToolUse", post(payload, 7, name, args))
        assert "mycelium-activity-tracker.sh" not in [n for _, n, _ in calls]
        calls.clear()
        # The transcript reaches step 7, so Stop recovery scans it; it must not use the App's store.
        append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
        cli_host("Stop", stop(payload))
    finally:
        app_db.close()
    assert "mycelium-activity-tracker.sh" not in [n for _, n, _ in calls]


def test_cli_edit_shape_warning_names_the_cli_profile(native):
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    db.put(7, edit_payload(target, type_url="type.googleapis.com/x.FileWrite"))
    cli_host("PostToolUse", post(payload, 7, "write_file", edit_args(target)))
    (warning,) = [c for c in cli_state(repo)["context"] if "not tracked" in c]
    assert "Antigravity CLI" in warning and "--profile cli" in warning
    assert "--profile app" not in warning


def test_store_reader_takes_an_explicit_root(home):
    home, repo = home
    db = CliStore(home)
    try:
        db.put(5, command_payload(str(repo)))
        found = store.command(CID, 5, COMMAND, root=CLI_STORE)
        with pytest.raises(store.Unverified):
            store.command(CID, 5, COMMAND)  # the App's store has no such conversation
        assert store.edit_shape_report(root=CLI_STORE)["status"] == "no-evidence"
    finally:
        db.close()
    assert found["cwd"] == str(repo) and found["exit_code"] == 0
    assert store.store_path(CID, root=CLI_STORE) == home.joinpath(*CLI_STORE, f"{CID}.db")


# ---- Shared hooks accept the CLI host, with the App's store-backed semantics -----------------------

def test_shared_hooks_recognize_the_cli_host():
    assert shell_host("antigravity-cli") == "antigravity-cli"


def test_cli_strict_capture_and_accepted_stop_receipt(home, tmp_path):
    home, repo = home
    session = f"{CID}-turn-0"
    env = dict(os.environ, MYCELIUM_HOOK_HOST=ag.CLI_HOST, MYCELIUM_PLUGIN_ROOT=str(ag.PLUGIN),
               MYCELIUM_STRICT_CAPTURE="1", MYCELIUM_DATA_HELPER=str(tmp_path / "missing-extractor.py"))
    start = subprocess.run(["bash", str(ag.PLUGIN / "skills/core/hooks/mycelium-health.sh")], input=json.dumps(
        {"cwd": str(repo), "session_id": session, "source": "startup"}), text=True, capture_output=True,
        cwd=repo, env=env, timeout=60)
    assert start.returncode == 0, start.stderr
    assert (repo / ".mycelium/run/antigravity-cli" / session / "active-session-log.tmp").is_file()
    assert not (repo / ".mycelium/run/claude").exists()
    data = {"cwd": str(repo), "session_id": session, "tool_name": "Bash",
            "tool_input": {"command": "python3 analysis.py"}, "tool_response": {}}
    result = run_shell("mycelium-data-tracker.sh", data, repo, ag.CLI_HOST, MYCELIUM_STRICT_CAPTURE="1",
                       MYCELIUM_DATA_HELPER=str(tmp_path / "missing-extractor.py"))
    assert result.returncode == 70 and "extractor not found" in result.stderr
    receipt = subprocess.run([sys.executable, str(Path(ag.__file__)), "--record-accepted-stop", str(repo),
                              session, ag.CLI_HOST], capture_output=True, text=True, timeout=60)
    assert receipt.returncode == 0, receipt.stderr
    assert json.loads((repo / ".mycelium/run/antigravity-cli" / session / "accepted-stop.json").read_text()
                      )["host"] == ag.CLI_HOST


def test_flat_legacy_transaction_is_never_adopted_by_the_cli(home):
    home, repo = home
    session = f"{CID}-turn-0"
    state = repo / ".mycelium"
    (repo / ".living/log").mkdir(parents=True)
    state.mkdir()
    log = repo / ".living/log/2026-01-01-legacy.md"
    log.write_text("# legacy\n")
    (state / "active-session-log.tmp").write_text(f"{log}\n1700000000\nowner-id-v1\n")
    (state / "active-session-owner-id.tmp").write_text(session + "\n")
    data = {"cwd": str(repo), "session_id": session, "tool_name": "Read",
            "tool_input": {"file_path": str(log)}, "tool_response": {}}
    result = run_shell("mycelium-read-tracker.sh", data, repo, ag.CLI_HOST)
    assert result.returncode == 0, result.stderr
    assert not (state / "mycelium-read-access.log").exists()


@pytest.mark.parametrize("module", ["generate_index", "concept_labeler"])
def test_cli_host_never_launches_an_external_agent_cli(monkeypatch, module):
    import importlib
    monkeypatch.syspath_prepend(str(Path(__file__).with_name("knowledge_map")))
    monkeypatch.setenv("MYCELIUM_HOOK_HOST", ag.CLI_HOST)
    monkeypatch.setenv("MYCELIUM_AGENT_CLI", "claude")
    mod = importlib.import_module(module)
    if module == "generate_index":
        with pytest.raises(FileNotFoundError, match="Antigravity"):
            mod._agent_cli_command()
    else:
        assert mod._resolve_agent_cli() is None


# ---- Real shared hooks end to end: observation, lineage, Stop-time recovery -----------------------

@pytest.fixture
def cli_project(project):
    home, repo = project
    payload = native_payload(home, repo, CLI_ROOT)
    cli_host("PreInvocation", payload)
    db = CliStore(home)
    yield home, repo, payload, db, f"{CID}-turn-0"
    db.close()


def test_cli_pre_and_post_produce_an_observed_sole_write(cli_project):
    home, repo, payload, db, session = cli_project
    call = {"stepIdx": 5, "toolCall": {"name": "run_command", "args": {
        "CommandLine": "python3 analysis.py", "WaitMsBeforeAsync": 5000, "toolSummary": "synthetic"}}}
    result, _ = run_wrapper(json.dumps(dict(payload, **call)), host=ag.CLI_HOST, env={"HOME": str(home)})
    assert result.stdout == ALLOW
    run_analysis(repo)
    db.put(5, command_payload(str(repo), step=5, command="python3 analysis.py"))
    cli_host("PostToolUse", dict(payload, error="", **call))
    (obs,) = io._read_lines(io.observations_path(repo / ".mycelium", ag.CLI_HOST, session))
    assert obs["observation_id"] == f"{ag.CLI_HOST}:{ag.observer_call_id(5)}"
    assert obs["status"] == "no-known-overlap", obs
    write = index_status(repo, "out.csv")
    assert write["attribution"] == "sole" and write["record"]["status"] == "current-in-record", write


def test_cli_edit_credited_by_stop_recovery_uses_the_cli_store_and_batch(cli_project):
    home, repo, payload, db, session = cli_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.CLI_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7), status=2)  # still running at the callback
    cli_host("PostToolUse", dict(payload, error="", **call))
    observations = io.observations_path(repo / ".mycelium", ag.CLI_HOST, session)
    assert io._read_lines(observations) == []
    target.write_text("synthetic content")
    db.put(7, edit_payload(str(target), step=7))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    cli_host("Stop", stop(payload))  # the real Stop check may still ask for the session log
    (obs,) = io._read_lines(observations)
    assert (obs["status"], obs["outcome"]) == ("edit", "success"), obs
    assert [c["path"] for c in obs["changes"]["edited"]] == ["notes.txt"]
    assert cli_state(repo)["edit_recovery"]["status"] == "complete"


def test_cli_stop_recovery_never_credits_an_edit_completed_only_in_the_app_store(cli_project):
    home, repo, payload, db, session = cli_project
    target = repo / "notes.txt"
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": edit_args(str(target))}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.CLI_HOST, env={"HOME": str(home)})
    db.put(7, edit_payload(str(target), step=7), status=2)  # the CLI's own row never completes
    cli_host("PostToolUse", dict(payload, error="", **call))
    target.write_text("synthetic content")
    app_db = Store(home)  # the App's store holds the same conversation and step, completed
    try:
        app_db.put(7, edit_payload(str(target), step=7))
        append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
        cli_host("Stop", stop(payload))
    finally:
        app_db.close()
    observations = io.observations_path(repo / ".mycelium", ag.CLI_HOST, session)
    assert [o for o in io._read_lines(observations) if o.get("status") == "edit"] == []


def test_cli_stop_recovery_observes_an_edit_file_with_its_bytes_unknown(cli_project):
    """The adapter's recovery fields (bytes unknown) reach the observer for the CLI host too."""
    from test_antigravity_app_native import replace_args
    home, repo, payload, db, session = cli_project
    target = repo / "MANIFEST.md"
    target.write_text("old text\n")
    args = replace_args(str(target))
    call = {"stepIdx": 7, "toolCall": {"name": "edit_file", "args": args}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.CLI_HOST, env={"HOME": str(home)})
    row = dict(name="edit_file", args=args, kind=store.EDIT_EDIT)
    db.put(7, edit_payload(str(target), step=7, call_id="call-edit", **row), status=2)
    cli_host("PostToolUse", dict(payload, error="", **call))
    target.write_text("new text\n")
    db.put(7, edit_payload(str(target), step=7, call_id="call-edit", **row))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    cli_host("Stop", stop(payload))
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.CLI_HOST, session))
    (edit,) = [o for o in observations if o["observation_id"] == f"{ag.CLI_HOST}:{ag.observer_call_id(7)}"]
    (written,) = edit["changes"]["edited"]
    assert written["path"] == "MANIFEST.md"
    assert written["after"]["sha256"] is None and "identity" not in written["after"], written


# ---- write_file with Append (agy 1.5.20) ----------------------------------------------------------
# Captured shape: args {Path, Content, Append: true}, a FileEdit of kind OVERWRITE whose path field
# is the Path argument. Content is only the appended text, so it never proves the file's bytes.

def append_args(path, **extra):
    return dict({"Path": path, "Content": "appended line\n", "Append": True}, **extra)


def test_cli_async_command_holds_stop_with_the_cli_label(native):
    home, repo, payload, calls, db = native
    db.put(5, command_payload(str(repo / "sub"), status=2, completed=False, typed=False, block=False))
    cli_host("PostToolUse", cmd(payload))
    blocked = cli_host("Stop", stop(payload))
    assert blocked["decision"] == "continue"
    assert blocked["reason"].startswith("Antigravity CLI command steps 5 are still running")
    assert "App" not in blocked["reason"]
    assert data_calls(calls) == []


def test_cli_append_write_is_tracked_at_its_callback(native):
    home, repo, payload, calls, db = native
    target = str(repo / "sub/notes.md")
    args = append_args(target)
    db.put(7, edit_payload(target, kind=store.EDIT_OVERWRITE, args=args))
    cli_host("PostToolUse", post(payload, 7, "write_file", args))
    assert [(n, d["tool_input"]) for _, n, d in calls] == [
        ("mycelium-activity-tracker.sh", {"file_path": target}), ("mycelium-io-observer.sh", {"file_path": target})]
    assert not [c for c in cli_state(repo)["context"] if "does not recognise" in c]


def test_cli_append_recovered_at_stop_has_its_bytes_unknown(cli_project):
    home, repo, payload, db, session = cli_project
    target = repo / "notes.txt"
    target.write_text("first line\n")
    args = append_args(str(target))
    call = {"stepIdx": 7, "toolCall": {"name": "write_file", "args": args}}
    run_wrapper(json.dumps(dict(payload, **call)), host=ag.CLI_HOST, env={"HOME": str(home)})
    row = dict(args=args, kind=store.EDIT_OVERWRITE)
    db.put(7, edit_payload(str(target), step=7, **row), status=2)  # still running at the callback
    cli_host("PostToolUse", dict(payload, error="", **call))
    target.write_text("first line\nappended line\n")
    db.put(7, edit_payload(str(target), step=7, **row))
    append(Path(payload["transcriptPath"]), step_index=7, source="MODEL", type="GENERIC", status="DONE")
    cli_host("Stop", stop(payload))
    observations = io._read_lines(io.observations_path(repo / ".mycelium", ag.CLI_HOST, session))
    (edit,) = [o for o in observations if o["observation_id"] == f"{ag.CLI_HOST}:{ag.observer_call_id(7)}"]
    (written,) = edit["changes"]["edited"]
    assert written["path"] == "notes.txt"
    assert written["after"]["sha256"] is None, written  # the appended text alone proves nothing
    assert cli_state(repo)["edit_recovery"]["rejected"] == {}


def test_store_reads_an_append_without_a_content_digest(home):
    home, repo = home
    db = CliStore(home)
    target = str(repo / "notes.md")
    try:
        db.put(7, edit_payload(target, kind=store.EDIT_OVERWRITE, args=append_args(target)))
        found = store.edit(CID, 7, "write_file", target, root=CLI_STORE)
        assert found["kind"] == store.EDIT_OVERWRITE and found["content_sha256"] is None
        db.put(8, edit_payload(target, step=8, kind=store.EDIT_OVERWRITE, args=append_args(target, Append=False)))
        assert store.edit(CID, 8, "write_file", target, root=CLI_STORE)["content_sha256"] is not None
        assert store.edit_shape_report(root=CLI_STORE)["status"] == "recognized"
    finally:
        db.close()


@pytest.mark.parametrize("case", ["append-as-create", "append-as-edit-kind", "append-and-overwrite",
                                  "append-and-overwrite-false", "append-not-boolean", "append-without-content",
                                  "append-with-non-text-content"])
def test_store_refuses_unobserved_append_shapes(home, case):
    home, repo = home
    db = CliStore(home)
    target = str(repo / "notes.md")
    args = {"append-and-overwrite": append_args(target, Overwrite=True),
            "append-and-overwrite-false": append_args(target, Overwrite=False),
            "append-not-boolean": append_args(target, Append="yes"),
            "append-without-content": {"Path": target, "Append": True},
            "append-with-non-text-content": append_args(target, Content=7)}.get(case, append_args(target))
    kind = {"append-as-create": store.EDIT_CREATE, "append-as-edit-kind": store.EDIT_EDIT}.get(case, store.EDIT_OVERWRITE)
    try:
        db.put(7, edit_payload(target, kind=kind, args=args))
        with pytest.raises(store.UnrecognizedShape):
            store.edit(CID, 7, "write_file", target, root=CLI_STORE)
    finally:
        db.close()


def test_app_store_reads_the_same_append_shape(home):
    # The App's own store holds the same captured append record as agy's.
    home, repo = home
    db = Store(home)
    target = str(repo / "notes.md")
    try:
        db.put(7, edit_payload(target, kind=store.EDIT_OVERWRITE, args=append_args(target)))
        assert store.edit(CID, 7, "write_file", target)["content_sha256"] is None
        assert store.edit_shape_report()["status"] == "recognized"
        db.put(8, edit_payload(target, step=8, kind=store.EDIT_OVERWRITE, args=append_args(target, Overwrite=True)))
        with pytest.raises(store.UnrecognizedShape, match="captured append"):
            store.edit(CID, 8, "write_file", target)
    finally:
        db.close()


def test_real_cli_verified_command_reaches_lineage_and_one_accepted_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "research"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    for name in ("learnings", "decisions", "conventions"):
        (repo / f".living/{name}.md").write_text(f"# {name}\n")
    (repo / ".gitignore").write_text(".mycelium/\n")
    (repo / "data.csv").write_text("x\n1\n")
    (repo / "analysis.py").write_text("rows = open('data.csv').read().splitlines()\n"
                                      "open('out.csv', 'w').write('n\\n%d\\n' % len(rows))\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "-qm", "fixture"], check=True)
    payload = native_payload(home, repo, CLI_ROOT)
    cli_host("PreInvocation", payload)
    run = repo / ".mycelium/run" / ag.CLI_HOST / f"{CID}-turn-0"
    db = CliStore(home)
    try:
        db.put(5, command_payload(str(repo), command="python3 analysis.py"))
        subprocess.run([sys.executable, "analysis.py"], cwd=repo, check=True)
        append(Path(payload["transcriptPath"]), step_index=5, source="MODEL", type="GENERIC", status="DONE")
        cli_host("PostToolUse", cmd(payload, command="python3 analysis.py"))
    finally:
        db.close()
    events = [json.loads(line) for line in (run / "mycelium-data-events.tmp").read_text().splitlines()]
    assert len(events) == 1 and events[0]["bash_exit"] == 0
    message = cli_host("PreInvocation", dict(payload, initialNumSteps=6))["injectSteps"][0]["ephemeralMessage"]
    append(Path(payload["transcriptPath"]), step_index=6, source="SYSTEM_SDK", type="EPHEMERAL_MESSAGE",
           status="DONE", content=message)
    (repo / ".living/learnings.md").write_text("# learnings\n\n- Synthetic analysis recorded.\n")
    assert cli_host("Stop", stop(payload)) == {}
    receipt = json.loads((run / "accepted-stop.json").read_text())
    assert receipt["host"] == ag.CLI_HOST and receipt["status"] == "accepted"
    assert len(list((repo / ".living/log/data-lineage").glob("*.json"))) == 1
    assert cli_host("Stop", stop(payload, executionNum=1)) == {}


def test_real_cli_stuck_living_loop_ends_accepted_on_the_last_allowed_stop(tmp_path, monkeypatch):
    """An agent that will not update .living/ (the user said not to) is blocked on
    every Stop the adapter allows, and the last allowed Stop is accepted with the
    skip recorded instead of leaving the turn incomplete."""
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.delenv(ag.NO_CONTINUATION_ENV, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "research"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    for name in ("learnings", "decisions", "conventions"):
        (repo / f".living/{name}.md").write_text(f"# {name}\n")
    (repo / ".gitignore").write_text(".mycelium/\n")
    (repo / "data.csv").write_text("x\n1\n")
    (repo / "analysis.py").write_text("rows = open('data.csv').read().splitlines()\n"
                                      "open('out.csv', 'w').write('n\\n%d\\n' % len(rows))\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "-qm", "fixture"], check=True)
    payload = native_payload(home, repo, CLI_ROOT)
    cli_host("PreInvocation", payload)
    run = repo / ".mycelium/run" / ag.CLI_HOST / f"{CID}-turn-0"
    db = CliStore(home)
    try:
        db.put(5, command_payload(str(repo), command="python3 analysis.py"))
        subprocess.run([sys.executable, "analysis.py"], cwd=repo, check=True)
        append(Path(payload["transcriptPath"]), step_index=5, source="MODEL", type="GENERIC", status="DONE")
        cli_host("PostToolUse", cmd(payload, command="python3 analysis.py"))
    finally:
        db.close()
    message = cli_host("PreInvocation", dict(payload, initialNumSteps=6))["injectSteps"][0]["ephemeralMessage"]
    append(Path(payload["transcriptPath"]), step_index=6, source="SYSTEM_SDK", type="EPHEMERAL_MESSAGE",
           status="DONE", content=message)
    for attempt in range(ag.MAX_STOP_RETRIES):
        result = cli_host("Stop", stop(payload, executionNum=attempt))
        assert result.get("decision") == "continue", result
        assert ".living/ not updated" in result["reason"] and "out.csv" in result["reason"]
    assert cli_host("Stop", stop(payload, executionNum=ag.MAX_STOP_RETRIES)) == {}
    assert cli_state(repo)["status"] == "accepted"
    assert json.loads((run / "accepted-stop.json").read_text())["status"] == "accepted"
    assert "out.csv" in (repo / ".mycelium/living-update-skipped.json").read_text()
    assert (repo / ".living/learnings.md").read_text() == "# learnings\n"
    # Antigravity's Stop shows the user nothing on acceptance (the adapter
    # answers `{}`; its only other answer asks for another continuation), so
    # the skip reaches the agent at the next user turn, to tell the user.
    append(Path(payload["transcriptPath"]), step_index=20, source="USER_EXPLICIT", type="USER_INPUT",
           status="DONE")
    shown = cli_host("PreInvocation", dict(payload, initialNumSteps=21))["injectSteps"][0]["ephemeralMessage"]
    assert "LIVING UPDATE SKIPPED" in shown and "out.csv" in shown
    assert not (repo / ".mycelium/living-update-skipped.json").exists()
