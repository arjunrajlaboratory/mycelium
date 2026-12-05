"""Contracts retained from Antigravity IDE 2.5.5's automatic hook dispatch."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

pytestmark = pytest.mark.platform

SPEC = importlib.util.spec_from_file_location(
    "antigravity_hooks", Path(__file__).with_name("antigravity_hooks.py")
)
ag = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ag)
CID = "a0000000-0000-4000-8000-000000000001"


@pytest.fixture
def native(tmp_path, monkeypatch):
    repo = tmp_path / "research α"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    # Exact IDE native root under an isolated home: the adapter refuses any other root.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    brain = tmp_path / "home/.gemini/antigravity-ide/brain" / CID
    logs = brain / ".system_generated/logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    transcript.write_text(json.dumps({"step_index": 0, "source": "USER_EXPLICIT",
                                      "type": "USER_INPUT", "status": "DONE"}) + "\n")
    payload = {"conversationId": CID, "workspacePaths": [str(repo)],
               "artifactDirectoryPath": str(brain), "transcriptPath": str(transcript),
               "invocationNum": 0, "initialNumSteps": 1, "modelName": "gemini-3.8-flash-high"}
    calls = []

    def hook(name, data, root, plugin, **_kw):
        calls.append((name, data))
        if name == "mycelium-health.sh":
            return {"hookSpecificOutput": {"additionalContext": "NATIVE-START"}}
        return {}

    monkeypatch.setattr(ag, "run_hook", hook)
    return repo, transcript, payload, calls


def append(transcript, **record):
    with transcript.open("a") as stream:
        stream.write(json.dumps(record) + "\n")


def test_legacy_singleton_reminder_migrates_without_loss(native):
    repo, transcript, payload, calls = native
    ag.dispatch("PreInvocation", payload)
    path = next((repo / ".mycelium").rglob("native-state.json"))
    state = json.loads(path.read_text())
    token = CID + "-turn-0-step-3"
    message = f"[Mycelium reminder {token}] Retain this undelivered guidance."
    turn = state["turns"]["0"]
    turn.pop("reminders", None)
    turn.update(reminder_id=token, reminder=message)
    path.write_text(json.dumps(state))
    response = ag.dispatch("PreInvocation", payload)
    assert message in response["injectSteps"][0]["ephemeralMessage"]
    retained = json.loads(path.read_text())["turns"]["0"]
    assert retained["reminders"] == {token: message}
    assert "reminder" not in retained and "reminder_id" not in retained
    append(transcript, step_index=3, source="SYSTEM_SDK", type="EPHEMERAL_MESSAGE", status="DONE", content=message)
    assert message not in ag.dispatch("PreInvocation", dict(payload, initialNumSteps=4))["injectSteps"][0]["ephemeralMessage"]


@pytest.mark.parametrize("reminders", [[], {"wrong-turn-step-3": "message"}, {CID + "-turn-0-step-3": 42}])
def test_malformed_pending_reminders_preserve_state(native, reminders):
    repo, transcript, payload, calls = native
    ag.dispatch("PreInvocation", payload)
    path = next((repo / ".mycelium").rglob("native-state.json"))
    state = json.loads(path.read_text())
    state["turns"]["0"]["reminders"] = reminders
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="pending native reminders"):
        ag.dispatch("PreInvocation", payload)
    assert path.read_bytes() == before


def test_captured_ide_event_sequence_preserves_native_execution_outcomes(native):
    repo, transcript, p, calls = native
    fixture = Path(__file__).with_name("testdata") / "antigravity-ide-2.5.5.json"
    captured = json.loads(fixture.read_text().replace("@ROOT@", str(repo)).replace(
        "@ARTIFACT@", p["artifactDirectoryPath"]))
    for event in captured["events"]:
        transcript.write_text("".join(json.dumps(r) + "\n" for r in event["transcript"]))
        ag.dispatch(event["event"], event["payload"])
    executions = [data for name, data in calls if name == "mycelium-data-tracker.sh"]
    assert [data["tool_response"]["exit_code"] for data in executions] == [0, 7]
    starts = [data["session_id"] for name, data in calls if name == "mycelium-health.sh"]
    assert starts == [CID + "-turn-0", CID + "-turn-10"]
    state = json.loads(next((repo / ".mycelium").rglob("native-state.json")).read_text())
    assert state["turns"]["0"]["status"] == "accepted"
    assert state["turns"]["10"]["status"] == "incomplete"


def test_host_does_not_follow_model_and_invocation_reset_is_not_new_turn(native):
    repo, transcript, p, calls = native
    for model in ["gemini-3.8-flash-high", "claude-4.6-sonnet", "gpt-oss-120b"]:
        response = ag.dispatch("PreInvocation", dict(p, modelName=model))
        assert "NATIVE-START" in json.dumps(response)
    assert len(calls) == 1
    assert calls[0][1]["session_id"] == CID + "-turn-0"
    append(transcript, step_index=10, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=11))
    assert len(calls) == 2
    assert calls[-1][1]["session_id"] == CID + "-turn-10"


def test_native_empty_error_does_not_overwrite_exit_seven_and_replay_is_silent(native):
    repo, transcript, p, calls = native
    ag.dispatch("PreInvocation", p)
    append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=7)
    post = dict(p, stepIdx=3, error="", toolCall={"name": "run_command", "args": {
        "CommandLine": "python3 analysis.py", "Cwd": str(repo)}})
    assert ag.dispatch("PostToolUse", post) == {}
    ag.dispatch("PostToolUse", post)
    executions = [data for name, data in calls if name == "mycelium-data-tracker.sh"]
    assert len(executions) == 1
    assert executions[0]["tool_response"]["exit_code"] == 7


def test_async_post_stays_pending_and_nonidle_stop_does_not_finalize(native):
    repo, transcript, p, calls = native
    ag.dispatch("PreInvocation", p)
    append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="RUNNING")
    ag.dispatch("PostToolUse", dict(p, stepIdx=3, error="", toolCall={"name": "run_command",
        "args": {"CommandLine": "python3 analysis.py", "Cwd": str(repo), "WaitMsBeforeAsync": 0}}))
    assert not any(name == "mycelium-data-tracker.sh" for name, _ in calls)
    state = json.loads(next((repo / ".mycelium").rglob("native-state.json")).read_text())
    assert state["turns"]["0"]["pending_commands"]["3"]["command"] == "python3 analysis.py"
    ag.dispatch("Stop", dict(p, fullyIdle=False, terminationReason="NO_TOOL_CALL", executionNum=0))
    assert not any(name == "mycelium-stop-check.sh" for name, _ in calls)


def test_done_command_without_exit_retains_unknown_status(native):
    repo, transcript, p, calls = native
    ag.dispatch("PreInvocation", p)
    append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="DONE")
    ag.dispatch("PostToolUse", dict(p, stepIdx=3, error="", toolCall={"name": "run_command",
        "args": {"CommandLine": "python3 analysis.py", "Cwd": str(repo)}}))
    data = next(data for name, data in calls if name == "mycelium-data-tracker.sh")
    assert data["tool_response"]["exit_code"] is None


def test_active_legacy_preview_is_retained_as_uncertain(native):
    repo, transcript, p, calls = native
    ag.dispatch("PreInvocation", p)
    path = next((repo / ".mycelium").rglob("native-state.json"))
    state = json.loads(path.read_text())
    state["schema"] = 1
    del state["turns"]["0"]["pending_commands"]
    path.write_text(json.dumps(state))
    assert ag.dispatch("Stop", dict(p, fullyIdle=True, terminationReason="NO_TOOL_CALL"))["decision"] == "continue"
    retained = json.loads(path.read_text())
    assert retained["schema"] == 2
    assert retained["turns"]["0"]["uncertain"] is True
    assert not any(name == "mycelium-stop-check.sh" for name, _ in calls)


def test_stop_retry_is_bounded_and_does_not_reset_transaction(native, monkeypatch):
    repo, transcript, p, calls = native
    original = ag.run_hook
    def blocked(name, data, root, plugin, **_kw):
        if name == "mycelium-stop-check.sh":
            return {"decision": "block", "reason": "Update the living layer"}
        return original(name, data, root, plugin)
    monkeypatch.setattr(ag, "run_hook", blocked)
    ag.dispatch("PreInvocation", p)
    stop = dict(p, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0)
    for i in range(ag.MAX_STOP_RETRIES):
        assert ag.dispatch("Stop", dict(stop, executionNum=i))["decision"] == "continue"
        ag.dispatch("PreInvocation", p)
    assert ag.dispatch("Stop", dict(stop, executionNum=ag.MAX_STOP_RETRIES)) == {}
    assert len([name for name, _ in calls if name == "mycelium-health.sh"]) == 1
    assert "incomplete" in next((repo / ".mycelium").rglob("native-state.json")).read_text()


@pytest.mark.parametrize("bad", [None, 5, "..", "../escape"])
def test_invalid_identity_has_no_side_effect(native, bad):
    repo, _, p, calls = native
    with pytest.raises(ValueError):
        ag.dispatch("PreInvocation", dict(p, conversationId=bad))
    assert not (repo / ".mycelium").exists()
    assert not calls


def test_plain_repo_and_scratch_are_silent_and_mixed_roots_remain_isolated(native, tmp_path):
    repo, _, p, calls = native
    plain = tmp_path / "plain"
    plain.mkdir()
    subprocess.run(["git", "init", "-q", str(plain)], check=True)
    assert ag.dispatch("PreInvocation", dict(p, workspacePaths=[str(plain)])) == {}
    assert ag.dispatch("PreInvocation", dict(p, workspacePaths=[])) == {}
    ag.dispatch("PreInvocation", dict(p, workspacePaths=[str(repo), str(plain)]))
    assert not (plain / ".mycelium").exists()
    assert not (plain / ".living").exists()
    assert len(calls) == 1


def test_unsafe_late_root_preflights_all_roots(native, tmp_path):
    repo, _, p, calls = native
    second = tmp_path / "second"
    second.mkdir()
    subprocess.run(["git", "init", "-q", str(second)], check=True)
    (second / ".living").mkdir()
    (second / ".mycelium").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        ag.dispatch("PreInvocation", dict(p, workspacePaths=[str(repo), str(second)]))
    assert not (repo / ".mycelium").exists()
    assert not calls


def test_foreign_transcript_and_failed_edits_do_not_create_activity(native, tmp_path):
    repo, transcript, p, calls = native
    with pytest.raises(ValueError):
        ag.dispatch("PreInvocation", dict(p, transcriptPath=str(tmp_path / "secret")))
    ag.dispatch("PreInvocation", p)
    append(transcript, step_index=3, source="MODEL", type="WRITE_TO_FILE", status="ERROR")
    ag.dispatch("PostToolUse", dict(p, stepIdx=3, error="permission denied",
        toolCall={"name": "write_to_file", "args": {"TargetFile": str(repo / "a.py")}}))
    assert not any(name == "mycelium-activity-tracker.sh" for name, _ in calls)


def test_accepted_stop_ignores_late_event_and_next_user_turn_still_starts(native):
    repo, transcript, p, calls = native
    ag.dispatch("PreInvocation", p)
    ag.dispatch("Stop", dict(p, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0))
    count = len(calls)
    ag.dispatch("PreInvocation", p)
    assert len(calls) == count
    append(transcript, step_index=20, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=21))
    assert calls[-1][1]["session_id"].endswith("-turn-20")


def test_shared_stop_parses_with_system_bash():
    script = Path(__file__).parents[1] / "hooks/mycelium-stop-check.sh"
    result = subprocess.run(["/bin/bash", "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_denied_command_is_not_attributed_as_executed(native):
    repo, transcript, p, calls = native
    ag.dispatch("PreInvocation", p)
    append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="ERROR")
    ag.dispatch("PostToolUse", dict(p, stepIdx=3, error="Permission denied",
        toolCall={"name": "run_command", "args": {"Cwd": str(repo), "CommandLine": "python3 analysis.py"}}))
    assert not any(name == "mycelium-data-tracker.sh" for name, _ in calls)


def test_concurrent_duplicate_start_has_one_core_transaction(native):
    from concurrent.futures import ThreadPoolExecutor
    _, _, p, calls = native
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: ag.dispatch("PreInvocation", p), range(2)))
    assert all("NATIVE-START" in json.dumps(r) for r in results)
    assert len(calls) == 1


def test_post_action_context_is_acknowledged_before_the_negative_neighbor(native, monkeypatch):
    repo, transcript, p, calls = native
    original = ag.run_hook
    def hook(name, data, root, plugin, **_kw):
        result = original(name, data, root, plugin)
        if name == "mycelium-post-action.sh" and data["tool_input"]["command"] == "python3 analysis.py":
            return {"hookSpecificOutput": {"additionalContext": "POST-ACTION-MARKER"}}
        return result
    monkeypatch.setattr(ag, "run_hook", hook)
    ag.dispatch("PreInvocation", p)
    append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0)
    post = dict(p, stepIdx=3, error="", toolCall={"name": "run_command", "args": {
        "CommandLine": "python3 analysis.py", "Cwd": str(repo)}})
    ag.dispatch("PostToolUse", post)
    response = ag.dispatch("PreInvocation", dict(p, initialNumSteps=4))
    delivered = response["injectSteps"][0]["ephemeralMessage"]
    assert "POST-ACTION-MARKER" in delivered
    append(transcript, step_index=4, source="SYSTEM_SDK", type="EPHEMERAL_MESSAGE", status="DONE", content=delivered)
    append(transcript, step_index=6, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0)
    post["stepIdx"] = 6
    post["toolCall"]["args"]["CommandLine"] = 'env -S "echo prefix" python3 analysis.py'
    ag.dispatch("PostToolUse", post)
    assert "POST-ACTION-MARKER" not in json.dumps(ag.dispatch("PreInvocation", dict(p, initialNumSteps=7)))


def test_antigravity_active_recall_uses_conversation_id_and_bounded_errors(native, monkeypatch):
    repo, transcript, p, _calls = native
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Check pandas NaN weights\n"
        "- **Rule:** Validate `nan_weights.py` with pytest.\n"
        "- **Applies when:** ValueError: Input contains NaN weights\n",
        encoding="utf-8",
    )
    (repo / "nan_weights.py").write_text("# mod\n", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    import active_recall as ar
    seen_sids: list[str] = []
    orig_run = ar.run_active_recall

    def _spy(payload_in, *args, **kwargs):
        if payload_in.get("session_id"):
            seen_sids.append(payload_in["session_id"])
        return orig_run(payload_in, *args, **kwargs)

    monkeypatch.setattr(ar, "run_active_recall", _spy)
    r1 = ag.dispatch("PreInvocation", dict(p, lastUserInput="Check nan_weights.py with pytest"))
    assert "MYCELIUM RECALL PILLS" in json.dumps(r1)
    append(transcript, step_index=2, source="MODEL", type="RUN_COMMAND", status="ERROR",
           exit_code=1, error="ValueError: Input contains NaN weights", command="pytest nan_weights.py")
    # Future step 99 beyond initialNumSteps=3 MUST NOT leak into turn 1 error recall
    append(transcript, step_index=99, source="MODEL", type="RUN_COMMAND", status="ERROR",
           exit_code=1, error="KeyError: 'future_leak'")
    append(transcript, step_index=3, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    r2 = ag.dispatch("PreInvocation", dict(p, initialNumSteps=4, lastUserInput="Fix failure"))
    txt2 = json.dumps(r2)
    assert "future_leak" not in txt2
    assert all(sid == CID for sid in seen_sids)


def test_startup_hook_uses_bounded_startup_timeout_and_kill_group(native, monkeypatch):
    repo, _transcript, payload, _calls = native
    recorded: list[dict] = []

    def spy_run_hook(name, data, root, plugin, **kwargs):
        recorded.append({"name": name, **kwargs})
        if name == "mycelium-health.sh":
            return {"hookSpecificOutput": {"additionalContext": "NATIVE-START"}}
        return {}

    monkeypatch.setattr(ag, "run_hook", spy_run_hook)
    ag.dispatch("PreInvocation", payload)
    health_calls = [c for c in recorded if c["name"] == "mycelium-health.sh"]
    assert len(health_calls) == 1
    assert 12 < health_calls[0]["timeout"] <= ag.STARTUP_TIMEOUT_SECONDS
    assert health_calls[0]["kill_group"] is True


def test_antigravity_checkpoint_compaction_resets_recall_and_injects_knowledge_map(native, monkeypatch):
    repo, transcript, p, _calls = native
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Check pandas NaN weights\n"
        "- **Rule:** Validate `nan_weights.py` with pytest.\n"
        "- **Applies when:** ValueError: Input contains NaN weights\n",
        encoding="utf-8",
    )
    (repo / ".living" / "INDEX.md").write_text(
        "# Living Index\n\n"
        "<!-- BEGIN KNOWLEDGE SUMMARY -->\n"
        "- Cluster A: validate pandas NaN weights.\n"
        "<!-- END KNOWLEDGE SUMMARY -->\n",
        encoding="utf-8",
    )
    (repo / "nan_weights.py").write_text("# mod\n", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")

    r1 = ag.dispatch("PreInvocation", dict(p, lastUserInput="Check nan_weights.py with pytest"))
    txt1 = json.dumps(r1)
    assert "MYCELIUM RECALL PILLS" in txt1
    state_file = repo / ".mycelium" / "sessions" / CID / "active-recall-state.json"
    assert state_file.is_file()

    # Second PreInvocation in the same turn without compaction keeps active-recall deduped
    r2 = ag.dispatch("PreInvocation", dict(p, lastUserInput="Check nan_weights.py with pytest"))
    assert "COMPACTION" not in json.dumps(r2)

    # A non-compaction CHECKPOINT must NOT reset active recall
    append(transcript, step_index=2, source="SYSTEM", type="CHECKPOINT", status="DONE",
           content="User edited plan file.")
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=3, lastUserInput="Check nan_weights.py with pytest"))
    st_mid = json.loads(state_file.read_text(encoding="utf-8"))
    assert st_mid["compactions"] == 0

    # A compaction CHECKPOINT resets recall state, allows re-injection, and surfaces KNOWLEDGE MAP if missing
    state_obj = json.loads((repo / ".mycelium" / "antigravity-ide" / CID / "native-state.json").read_text())
    first_turn_key = next(iter(state_obj["turns"]))
    state_obj["turns"][first_turn_key]["context"] = ["STARTUP-NO-MAP"]
    (repo / ".mycelium" / "antigravity-ide" / CID / "native-state.json").write_text(json.dumps(state_obj))

    append(
        transcript,
        step_index=3,
        source="SYSTEM",
        type="CHECKPOINT",
        status="DONE",
        content="# Resuming from a compaction\n\nYou are continuing work on the task.",
    )
    r3 = ag.dispatch("PreInvocation", dict(p, initialNumSteps=4, lastUserInput="Check nan_weights.py with pytest"))
    txt3 = json.dumps(r3)
    assert "KNOWLEDGE MAP (re-injected after compaction" in txt3
    assert "Cluster A: validate pandas NaN weights." in txt3
    assert "MYCELIUM RECALL PILLS" in txt3
    st_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert st_after["compactions"] == 1
    assert st_after["injected_ids"]  # freshly re-populated on re-injection

    # Subsequent PreInvocation on the same compaction step stays idempotent (no second reset)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=4, lastUserInput="Check nan_weights.py with pytest"))
    st_again = json.loads(state_file.read_text(encoding="utf-8"))
    assert st_again["compactions"] == 1


_NO_PASS = object()


def _antigravity_fail_fix_fail(repo, transcript, p, *, command=None, rerun=_NO_PASS):
    """One conversation: the lesson's error, a fix and an exit-0 re-run, then a later-turn failure.

    ``rerun`` overrides the step-3 re-run record's extra fields; by default it is the
    captured shape (exit 0, no command). ``None`` leaves the re-run out entirely.
    """
    err = {"error": "ValueError: Input contains NaN weights"}
    if command:
        err["command"] = command
    ag.dispatch("PreInvocation", dict(p, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="ERROR", exit_code=1, **err)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=2, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=2, source="MODEL", type="CODE_ACTION", status="DONE")
    if rerun is _NO_PASS:
        rerun = {"exit_code": 0}
    if rerun is not None:
        append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="DONE", **rerun)
    else:
        append(transcript, step_index=3, source="MODEL", type="CODE_ACTION", status="DONE")
    ag.dispatch("Stop", dict(p, initialNumSteps=4, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0))
    append(transcript, step_index=4, source="USER_EXPLICIT", type="USER_INPUT", status="DONE")
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=5, lastUserInput="now add the new cohort"))
    append(transcript, step_index=5, source="MODEL", type="RUN_COMMAND", status="ERROR", exit_code=1, **err)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=6, lastUserInput="now add the new cohort"))
    ag.dispatch("Stop", dict(p, initialNumSteps=6, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0))


def test_antigravity_captured_run_command_shape_never_blames_a_helpful_lesson(native, monkeypatch):
    """Check on the captured IDE 2.5.5 record shape (no top-level `command`).

    Antigravity forwards failures only, so a pass is never seen; with the captured shape
    a failure carries no command identity, so the same-command repeat rule cannot fire
    and a lesson that helped is neither credited nor blamed.
    """
    repo, transcript, p, _calls = native
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Filter NaN weights\n"
        "- **Rule:** Filter NaN weights first; otherwise `ValueError: Input contains NaN weights`.\n"
        "- **Tags:** scipy, crash\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    _antigravity_fail_fix_fail(repo, transcript, p)

    import recall_attribution as ra
    events = [json.loads(ln) for ln in (repo / ".mycelium" / "sessions" / CID / "active-recall-events.jsonl")
              .read_text(encoding="utf-8").splitlines() if ln.strip()]
    shown = [e for e in events if e.get("event") == "PostToolUseFailure" and e.get("injected_ids")]
    assert shown, "control: the failure reached active recall and showed the lesson"
    entries = list(ra.load_ledger(repo)["entries"].values())
    assert entries, "control: Stop attribution ran and wrote the ledger"
    assert all(e.get("post_injection_error", 0) == 0 and not e.get("quarantined") for e in entries)


def _nan_lesson(repo, monkeypatch):
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Filter NaN weights\n"
        "- **Rule:** Filter NaN weights first; otherwise `ValueError: Input contains NaN weights`.\n"
        "- **Tags:** scipy, crash\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")


def _recall_events(repo):
    path = repo / ".mycelium" / "sessions" / CID / "active-recall-events.jsonl"
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


_RERUN_CMD = "pytest tests/test_nan_weights.py"


@pytest.mark.parametrize("rerun, blamed", [
    # The transcript holds the exit-0 re-run of the same command; it must reach
    # attribution as a pass so the later-turn failure is not counted as a repeat.
    pytest.param({"exit_code": 0, "command": _RERUN_CMD}, False, id="same_command_exit0_pass"),
    pytest.param({"exit_code": 0, "command": "  " + _RERUN_CMD + "  "}, False, id="same_command_padded"),
    # Controls: no re-run, a pass of another command, or a re-run with no usable exit
    # status leave the repeat-failure rule as it was.
    pytest.param(None, True, id="no_rerun_still_blamed"),
    pytest.param({"exit_code": 0, "command": "pytest tests/other.py"}, True, id="other_command_pass"),
    pytest.param({"command": _RERUN_CMD}, True, id="rerun_without_exit_code"),
    pytest.param({"exit_code": True, "command": _RERUN_CMD}, True, id="rerun_bool_exit_code"),
])
def test_antigravity_forwarded_pass_decides_repeat_blame(native, monkeypatch, rerun, blamed):
    """A lesson that helped is not blamed on Antigravity where Claude would credit it."""
    repo, transcript, p, _calls = native
    _nan_lesson(repo, monkeypatch)
    _antigravity_fail_fix_fail(repo, transcript, p, command=_RERUN_CMD, rerun=rerun)

    import recall_attribution as ra
    events = _recall_events(repo)
    assert [e for e in events if e.get("event") == "PostToolUseFailure" and e.get("injected_ids")], \
        "control: the failure reached active recall and showed the lesson"
    entries = list(ra.load_ledger(repo)["entries"].values())
    assert entries, "control: Stop attribution ran and wrote the ledger"
    errors = sum(e.get("post_injection_error", 0) for e in entries)
    assert (errors > 0) is blamed, (rerun, entries)
    assert not any(e.get("verified_crash_resolved") for e in entries), \
        "no observed change step on Antigravity, so a pass is never credited"
    if not blamed:
        assert [e for e in events if e.get("event") == "recovered_unverifiable"], "the pass was logged"
        later = [e for e in events if e.get("event") == "PostToolUseFailure"][-1]
        assert later.get("confirmed_failure") and not later.get("command_identity"), \
            "the later failure still reaches recall, without a repeat-failure identity"


def _forwarded_passes(monkeypatch):
    import active_recall
    calls = []
    real = active_recall.run_active_recall

    def spy(payload, *a, **kw):
        if payload.get("hook_event_name") == "PostToolUse":
            calls.append((payload.get("tool_input") or {}).get("command"))
        return real(payload, *a, **kw)

    monkeypatch.setattr(active_recall, "run_active_recall", spy)
    return calls


def test_antigravity_pass_is_forwarded_once(native, monkeypatch):
    """Repeated PreInvocations and the Stop forward one exit-0 re-run a single time."""
    repo, transcript, p, _calls = native
    _nan_lesson(repo, monkeypatch)
    calls = _forwarded_passes(monkeypatch)
    _antigravity_fail_fix_fail(repo, transcript, p, command=_RERUN_CMD,
                               rerun={"exit_code": 0, "command": _RERUN_CMD})
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=6, lastUserInput="now add the new cohort"))
    assert calls == [_RERUN_CMD], calls
    logged = [e for e in _recall_events(repo) if e.get("event") == "recovered_unverifiable"]
    assert len(logged) == 1, logged


def test_antigravity_only_reruns_of_failed_commands_are_forwarded(native, monkeypatch):
    """An exit-0 command that never failed is not sent to active recall."""
    repo, transcript, p, _calls = native
    _nan_lesson(repo, monkeypatch)
    calls = _forwarded_passes(monkeypatch)
    _antigravity_fail_fix_fail(repo, transcript, p, command=_RERUN_CMD,
                               rerun={"exit_code": 0, "command": "ls -la"})
    assert calls == [], calls


def test_antigravity_pass_after_two_failures_in_one_turn_cancels_blame(native, monkeypatch):
    """Fail, fail, fix, exit-0 re-run, Stop: the pass closes both failures (no blame, no credit)."""
    repo, transcript, p, _calls = native
    _nan_lesson(repo, monkeypatch)
    err = {"error": "ValueError: Input contains NaN weights", "command": _RERUN_CMD}
    ag.dispatch("PreInvocation", dict(p, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="ERROR", exit_code=1, **err)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=2, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=2, source="MODEL", type="RUN_COMMAND", status="ERROR", exit_code=1, **err)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=3, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=3, source="MODEL", type="CODE_ACTION", status="DONE")
    append(transcript, step_index=4, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0,
           command=_RERUN_CMD)
    ag.dispatch("Stop", dict(p, initialNumSteps=5, fullyIdle=True, terminationReason="NO_TOOL_CALL", executionNum=0))

    import recall_attribution as ra
    entries = list(ra.load_ledger(repo)["entries"].values())
    assert entries, "control: Stop attribution ran and wrote the ledger"
    assert all(e.get("post_injection_error", 0) == 0 for e in entries), entries
    assert not any(e.get("verified_crash_resolved") for e in entries), entries


def test_antigravity_pass_forwarding_fails_open(native, monkeypatch):
    """A crash while matching re-runs never breaks dispatch or the lesson; Stop is still accepted."""
    repo, transcript, p, _calls = native
    _nan_lesson(repo, monkeypatch)

    def boom(*_a, **_kw):
        raise RuntimeError("matching failed")

    monkeypatch.setattr(ag, "same_recall_command", boom)
    _antigravity_fail_fix_fail(repo, transcript, p, command=_RERUN_CMD,
                               rerun={"exit_code": 0, "command": _RERUN_CMD})
    state = json.loads(next((repo / ".mycelium").rglob("native-state.json")).read_text())
    assert {t["status"] for t in state["turns"].values()} == {"accepted"}, state["turns"]
    shown = [e for e in _recall_events(repo) if e.get("event") == "PostToolUseFailure" and e.get("injected_ids")]
    assert shown, "the failure still reached active recall and showed the lesson"


def test_antigravity_pass_is_forwarded_at_preinvocation_before_the_failure(native, monkeypatch):
    """A pass and a later failure seen by one PreInvocation reach recall in transcript order."""
    repo, transcript, p, _calls = native
    _nan_lesson(repo, monkeypatch)
    import active_recall
    seen = []
    real = active_recall.run_active_recall

    def spy(payload, *a, **kw):
        if payload.get("hook_event_name") in ("PostToolUse", "PostToolUseFailure"):
            seen.append((payload["hook_event_name"], (payload.get("tool_input") or {}).get("command")))
        return real(payload, *a, **kw)

    monkeypatch.setattr(active_recall, "run_active_recall", spy)
    err = {"error": "ValueError: Input contains NaN weights", "command": _RERUN_CMD}
    ag.dispatch("PreInvocation", dict(p, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="ERROR", exit_code=1, **err)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=2, lastUserInput="run the nan weights tests"))
    append(transcript, step_index=2, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0,
           command=_RERUN_CMD)
    append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="ERROR", exit_code=1, **err)
    ag.dispatch("PreInvocation", dict(p, initialNumSteps=4, lastUserInput="run the nan weights tests"))
    assert seen == [("PostToolUseFailure", _RERUN_CMD), ("PostToolUse", _RERUN_CMD),
                    ("PostToolUseFailure", None)], seen
