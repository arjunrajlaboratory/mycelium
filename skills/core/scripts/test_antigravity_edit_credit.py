"""Active recall credit on Antigravity: verified native edit steps reach recall as changes.

On the App and agy every tool step is a ``GENERIC`` transcript record (keys ``content,
created_at, source, status, step_index, type``). A command's exit status is only the host's
header line (``Command exited with code N.``); an edit's record carries only the host's own
summary (``Made N replacement in <path> ...`` for edit_file, ``Created file.`` for a new
write_file). Neither proves the edit: the adapter verifies it in the native step store (a
typed FileEdit), and only such a verified edit is forwarded to recall, in step order with
the failures and passes. Everything here is synthetic and only copies those shapes.
"""
import json
from pathlib import Path

import pytest

import antigravity_app_store as store
import recall_attribution as ra
from test_antigravity_app import CID, home, native_payload, doubles, stop, post  # noqa: F401
from test_antigravity_app_native import command_payload, edit_payload
from test_antigravity_cli import CLI_ROOT, CliStore, cli_host, cmd
from test_antigravity_pre_tool_use import append

pytestmark = pytest.mark.platform

CMD = "python3 check_weights.py"
NAN = "ValueError: Input contains NaN weights"
T0 = "Created At: 2026-01-01T00:00:00Z\nCompleted At: 2026-01-01T00:00:01Z\n"


def generic(step, content, status="DONE"):
    return {"step_index": step, "source": "MODEL", "type": "GENERIC", "status": status,
            "created_at": "2026-01-01T00:00:00Z", "content": T0 + content}


@pytest.fixture
def agy(home, doubles, monkeypatch):  # noqa: F811
    home, repo = home
    (repo / "sub").mkdir()
    (repo / "sub" / "weights.py").write_text("w = load()\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Filter NaN weights\n"
        f"- **Rule:** Filter NaN weights first; otherwise `{NAN}`.\n"
        "- **Tags:** scipy, crash\n",
        encoding="utf-8",
    )
    for key, value in (("MYCELIUM_ACTIVE_RECALL", "1"), ("MYCELIUM_FEDERATED_RECALL", "0"),
                       ("MYCELIUM_GLOBAL_RECALL", "0"), ("MYCELIUM_HARDENING_QUEUE", "0")):
        monkeypatch.setenv(key, value)
    payload = native_payload(home, repo, CLI_ROOT)
    db = CliStore(home)
    import active_recall
    seen = []
    real = active_recall.run_active_recall

    def spy(p, *a, **kw):
        if p.get("hook_event_name") in ("PostToolUse", "PostToolUseFailure"):
            ti = p.get("tool_input") or {}
            seen.append((p["hook_event_name"], p.get("tool_name"), ti.get("command") or ti.get("file_path")))
        return real(p, *a, **kw)

    monkeypatch.setattr(active_recall, "run_active_recall", spy)
    import antigravity_hooks as ag
    doubled = ag.run_hook

    def acknowledging(name, data, *a, **kw):
        # Stop recovery's activity batch needs the tracker's exact acknowledgement.
        result = doubled(name, data, *a, **kw)
        if kw.get("batch"):
            return {"mycelium_activity_batch": dict(data["mycelium_activity_batch"], status="recorded")}
        return result

    monkeypatch.setattr(ag, "run_hook", acknowledging)
    yield repo, payload, db, seen
    db.close()


SECOND = 10**9
T = 1_800_000_000 * SECOND  # synthetic native clock


def clock(step):
    """(started_ns, completed_ns) of a step that ran alone: steps run in order, 1 s each."""
    return T + step * 10 * SECOND, T + (step * 10 + 1) * SECOND


def run(repo, payload, db, step, code, output="", *, command=CMD, times=None):
    db.put(step, command_payload(str(repo / "sub"), step=step, exit_code=code, call_id=f"call-{step}",
                                 times=times or clock(step),
                                 command=command))
    append(Path(payload["transcriptPath"]),
           **generic(step, f"Command exited with code {code}.\n\nCommand output:\n{output}"))
    cli_host("PostToolUse", cmd(payload, step=step, command=command))


def edit(repo, payload, db, step, rel="sub/weights.py", *, ok=True, times=None):
    """An edit_file step: its native row (a typed FileEdit when it succeeded) and its record."""
    target = repo / rel
    args = {"Path": str(target), "Replacement": "w = load().dropna()", "Target": "w = load()"}
    if ok:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("w = load().dropna()\n", encoding="utf-8")
        db.put(step, edit_payload(str(target), step=step, name="edit_file", kind=store.EDIT_EDIT, args=args,
                                  call_id=f"call-{step}", times=times or clock(step)))
        append(Path(payload["transcriptPath"]),
               **generic(step, f"Made 1 replacement in {target} starting at line 1 (+1/-1 lines)."))
        cli_host("PostToolUse", post(payload, step, "edit_file", args))
    else:
        db.put(step, edit_payload(str(target), step=step, name="edit_file", kind=store.EDIT_EDIT, args=args,
                                  call_id=f"call-{step}", status=4, result=False))
        append(Path(payload["transcriptPath"]),
               **generic(step, "target content not found in file", status="ERROR"))
        cli_host("PostToolUse", post(payload, step, "edit_file", args, error="target content not found"))


def running_edit(repo, payload, db, step, rel="sub/weights.py", *, times=None):
    """An edit_file whose PostToolUse arrives while its native row is still RUNNING (as on agy
    1.5.22 and App 2.36.0): the callback can verify nothing. Returns `commit()`, which later
    commits the row (DONE, a typed FileEdit) with no further callback."""
    target = repo / rel
    args = {"Path": str(target), "Replacement": "w = load().dropna()", "Target": "w = load()"}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("w = load().dropna()\n", encoding="utf-8")
    row = dict(step=step, name="edit_file", kind=store.EDIT_EDIT, args=args, call_id=f"call-{step}")
    started, completed = times or clock(step)
    db.put(step, edit_payload(str(target), status=store.STATUS_RUNNING, times=(started, None), **row))
    cli_host("PostToolUse", post(payload, step, "edit_file", args))

    def commit():
        db.put(step, edit_payload(str(target), times=(started, completed), **row))
        append(Path(payload["transcriptPath"]),
               **generic(step, f"Made 1 replacement in {target} starting at line 1 (+1/-1 lines)."))
    return commit


def write(repo, payload, db, step, rel):
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("synthetic,1\n", encoding="utf-8")
    db.put(step, edit_payload(str(target), step=step, name="write_file", call_id=f"call-{step}",
                              times=clock(step)))
    append(Path(payload["transcriptPath"]), **generic(step, "Created file."))
    cli_host("PostToolUse", post(payload, step, "write_file",
                                 {"Path": str(target), "Content": "synthetic content", "Overwrite": False}))


def pre(payload, n):
    cli_host("PreInvocation", dict(payload, initialNumSteps=n))


def events(repo):
    rows = []
    for path in sorted((repo / ".mycelium" / "sessions").glob("*/active-recall-events.jsonl")):
        rows += [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return rows


def outcomes(repo):
    return [r["event"] for r in events(repo) if str(r.get("event", "")).startswith(("recovered_", "verified_"))]


def lesson(repo):
    return next(iter(ra.load_ledger(repo)["entries"].values()), {})


def fail_edit_pass(agy, *, one_batch=False):
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"Traceback (most recent call last):\n{NAN}\n")
    if not one_batch:
        pre(payload, 2)
    edit(repo, payload, db, 2)
    if not one_batch:
        pre(payload, 3)
    run(repo, payload, db, 3, 0, "3 passed\n")
    pre(payload, 4)
    assert cli_host("Stop", stop(payload, initialNumSteps=4)) == {}
    return repo, seen


@pytest.mark.parametrize("one_batch", [False, True])
def test_fail_edit_identical_pass_earns_credit(agy, one_batch):
    repo, seen = fail_edit_pass(agy, one_batch=one_batch)
    target = str(repo / "sub" / "weights.py")
    assert [s for s in seen if s[0] != "Stop"] == [
        ("PostToolUseFailure", "Bash", CMD), ("PostToolUse", "Edit", target), ("PostToolUse", "Bash", CMD)], seen
    assert outcomes(repo) == ["verified_crash_resolved"], events(repo)
    rec = lesson(repo)
    assert rec.get("outcomes", {}).get("verified_crash_resolved") == 1, rec


def test_no_step_is_forwarded_twice(agy):
    repo, seen = fail_edit_pass(agy)
    payload = agy[1]
    pre(payload, 4)  # hook re-entry after the turn: nothing new
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert len([s for s in seen if s[1] == "Edit"]) == 1
    assert len([s for s in seen if s[0] == "PostToolUse" and s[1] == "Bash"]) == 1


@pytest.mark.parametrize("rel,credited", [
    (".living/log/2026-01-01-session.md", False),
    (f".mycelium/run/antigravity-cli/{CID}-turn-0/last-session.md", False),
    (".living/learnings.md", False),
    ("sub/weights.py", True),  # control: a project file is a fix
])
def test_a_mycelium_state_write_alone_earns_no_credit(agy, rel, credited):
    """Live agy: recall_edits also lists Mycelium's own writes (the session log, the private
    handoff). Recall may see them, but an edit of Mycelium state is never a fix: a failure,
    such a write and an identical passing re-run is not verified_crash_resolved."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"Traceback (most recent call last):\n{NAN}\n")
    pre(payload, 2)
    edit(repo, payload, db, 2, rel)
    pre(payload, 3)
    run(repo, payload, db, 3, 0, "3 passed\n")
    pre(payload, 4)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    state = json.loads((repo / ".mycelium/antigravity-cli" / CID / "native-state.json").read_text())
    noted = [e["path"] for e in state.get("recall_edits", {}).values()]
    assert str(repo / rel) in noted  # as live: the write is noted for recall, and recall judges it
    got = outcomes(repo)
    assert ("verified_crash_resolved" in got) is credited, events(repo)
    if not credited:
        assert got == ["recovered_without_change"], events(repo)


def test_fail_then_pass_without_an_edit_earns_no_credit(agy):
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    run(repo, payload, db, 2, 0, "3 passed\n")
    cli_host("Stop", stop(payload, initialNumSteps=3))
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


def test_edit_before_the_failure_earns_no_credit(agy):
    repo, payload, db, seen = agy
    pre(payload, 1)
    edit(repo, payload, db, 1)
    run(repo, payload, db, 2, 1, f"{NAN}\n")
    pre(payload, 3)
    run(repo, payload, db, 3, 0, "3 passed\n")
    cli_host("Stop", stop(payload, initialNumSteps=4))
    order = [s[1] for s in seen]
    assert order.index("Edit") < order.index("Bash"), seen
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


@pytest.mark.parametrize("pre_between", [False, True], ids=["same_response", "next_response"])
def test_edit_made_after_the_passing_rerun_earns_no_credit(agy, pre_between):
    """Antigravity reports a pass late (the next PreInvocation or Stop), after the model may
    have edited again. An edit after the pass, in the same response or a later one, is
    forwarded after it in step order: the re-run started before it, so it is no fix."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    run(repo, payload, db, 2, 0, "3 passed\n")
    if pre_between:
        pre(payload, 3)
    edit(repo, payload, db, 3)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == ["recovered_without_change"], events(repo)
    assert lesson(repo).get("outcomes", {}).get("verified_crash_resolved", 0) == 0


def test_failed_edit_earns_no_credit(agy):
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    edit(repo, payload, db, 2, ok=False)
    pre(payload, 3)
    run(repo, payload, db, 3, 0, "3 passed\n")
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert not [s for s in seen if s[1] == "Edit"], seen
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


@pytest.mark.parametrize(("rel", "expected"), [
    # As on Claude, where an Edit of results/summary.csv is a change
    # (test_rerun_rewriting_a_snapshotted_file_is_not_its_own_fix): the "program output
    # earns no credit" rule covers shell redirects and pipes only.
    ("results/x.csv", "verified_crash_resolved"),
    ("sub/clean_weights.py", "verified_crash_resolved"),
    # Mycelium's own files are never a fix.
    (".mycelium/scratch.json", "recovered_without_change"),
])
def test_written_file_is_a_change_like_a_claude_edit(agy, rel, expected):
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    write(repo, payload, db, 2, rel)
    pre(payload, 3)
    run(repo, payload, db, 3, 0, "3 passed\n")
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == [expected], events(repo)


def test_edit_found_late_never_lands_between_a_failure_and_its_rerun(agy):
    """Edit 1 is verified only at Stop; failure 2 was already forwarded; pass 3 is first seen
    at Stop. The edit came before the failure, so it is never forwarded after it."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    commit = running_edit(repo, payload, db, 1)
    run(repo, payload, db, 2, 1, f"{NAN}\n")
    pre(payload, 3)  # forwards failure 2; edit 1's row is still running
    commit()
    run(repo, payload, db, 3, 0, "ok\n")
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert not [s for s in seen if s[1] == "Edit"], seen
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


@pytest.mark.parametrize("pre_tool_use", [False, True])
def test_edit_committed_after_its_callback_still_earns_credit(agy, pre_tool_use):
    """agy's real order: the edit's callback sees its row RUNNING, the row commits later, and
    the next hook (the re-run's PreToolUse, then a PreInvocation) comes before Stop. The
    re-run is forwarded at that PreInvocation, so the edit must be recovered before it."""
    import antigravity_hooks as ag
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    commit = running_edit(repo, payload, db, 2)
    commit()
    if pre_tool_use:  # read-only on native state: its early close records nothing for recall
        ag.pre_tool_use(cmd(payload, step=3, command=CMD), host=ag.CLI_HOST)
    run(repo, payload, db, 3, 0, "ok\n")
    pre(payload, 4)  # forwards the pass
    assert outcomes(repo) == ["verified_crash_resolved"], events(repo)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == ["verified_crash_resolved"], events(repo)
    assert len([s for s in seen if s[1] == "Edit"]) == 1, seen


def test_edit_still_running_when_the_pass_is_forwarded_earns_no_credit(agy):
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    commit = running_edit(repo, payload, db, 2)
    run(repo, payload, db, 3, 0, "ok\n")
    pre(payload, 4)
    commit()
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


def test_recovery_before_a_pass_never_forwards_an_edit_before_the_failure(agy):
    repo, payload, db, seen = agy
    pre(payload, 1)
    commit = running_edit(repo, payload, db, 1)
    run(repo, payload, db, 2, 1, f"{NAN}\n")
    pre(payload, 3)
    commit()
    run(repo, payload, db, 3, 0, "ok\n")
    pre(payload, 4)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert not [s for s in seen if s[1] == "Edit"], seen
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


def test_edit_finishing_after_the_rerun_started_earns_no_credit(agy):
    """A higher step number is no proof: the App can start a later-numbered command while an
    edit still runs. The edit's completed_at must precede the re-run's start, by the store."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    commit = running_edit(repo, payload, db, 2, times=(clock(2)[0], clock(3)[0] + 5 * SECOND))
    run(repo, payload, db, 3, 0, "ok\n")  # started at clock(3), before the edit finished
    commit()
    pre(payload, 4)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


@pytest.mark.parametrize(("edit_times", "rerun_times", "expected"), [
    (None, None, "verified_crash_resolved"),  # finished 9 s before the re-run started
    (None, (None, clock(3)[1]), "recovered_without_change"),  # the re-run's start is unknown
    ((clock(2)[0], clock(3)[0]), None, "recovered_without_change"),  # same instant: not before
])
def test_one_invocation_needs_native_times_to_order_an_edit(agy, edit_times, rerun_times, expected):
    """Edit and re-run in one invocation: only the native times can show the order. (Across
    invocations the order is shown already: an edit forwarded at a PreInvocation was verified
    done before any later step existed.)"""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    edit(repo, payload, db, 2, times=edit_times)
    run(repo, payload, db, 3, 0, "ok\n", times=rerun_times)
    pre(payload, 4)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == [expected], events(repo)


def test_an_edit_too_late_for_one_rerun_still_counts_for_a_later_one(agy):
    """A and B pending; the edit finishes after A's re-run started but before B's: A gets no
    credit, B does (the edit reaches recall after A's pass, before B's)."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    run(repo, payload, db, 2, 1, f"{NAN}\n", command=OTHER)
    pre(payload, 3)
    commit = running_edit(repo, payload, db, 3, times=(clock(3)[0], clock(4)[0] + 5 * SECOND))
    run(repo, payload, db, 4, 0, "ok\n")
    commit()
    run(repo, payload, db, 5, 0, "ok\n", command=OTHER)
    pre(payload, 6)
    cli_host("Stop", stop(payload, initialNumSteps=6))
    assert outcomes(repo) == ["recovered_without_change", "verified_crash_resolved"], events(repo)
    order = [s[2] for s in seen if s[0] == "PostToolUse"]
    assert order == [CMD, str(repo / "sub" / "weights.py"), OTHER], seen


def test_store_reads_a_steps_start_and_completion_times():
    started, completed = T + 1_500_000_000, T + 2 * SECOND + 7
    row = command_payload("/synthetic", step=3, times=(started, completed))
    assert store._step_time_ns(row, store.STEP_STARTED_AT) == started
    assert store._step_time_ns(row, store.STEP_COMPLETED_AT) == completed
    assert store._step_time_ns(command_payload("/synthetic", step=3), store.STEP_STARTED_AT) is None
    assert store._step_time_ns(b"\xff", store.STEP_STARTED_AT) is None  # malformed: no time, no error


def run_async(repo, payload, db, step, *, command=CMD):
    """A command whose callback finds its row RUNNING (an async run). Returns `finish(code,
    output)`, which later completes the row and adds its transcript record."""
    started = clock(step)[0]
    db.put(step, command_payload(str(repo / "sub"), step=step, status=store.STATUS_RUNNING, call_id=f"call-{step}",
                                 command=command, times=(started, None)))
    cli_host("PostToolUse", cmd(payload, step=step, command=command))

    def finish(code, output, done=None):
        db.put(step, command_payload(str(repo / "sub"), step=step, exit_code=code, call_id=f"call-{step}",
                                     command=command, times=(started, done or T + 100 * SECOND)))
        append(Path(payload["transcriptPath"]),
               **generic(step, f"Command exited with code {code}.\n\nCommand output:\n{output}"))
    return finish


@pytest.mark.parametrize("new_edit", [True, False])
def test_async_failure_after_a_later_edit_is_still_looked_up(agy, new_edit):
    """A is pending; A runs again (still running) and edit 3 reaches recall; then A's step 2
    fails. That failure is past the mark of what was offered, but it is A's own final result:
    it is looked up and resets A, so edit 3 (before it) is never A's fix."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    finish = run_async(repo, payload, db, 2)
    edit(repo, payload, db, 3)
    pre(payload, 4)  # edit 3 is offered: a change for A's pending record
    finish(1, f"{NAN}\n")
    pre(payload, 5)
    assert [s for s in seen if s[0] == "PostToolUseFailure"] == [("PostToolUseFailure", "Bash", CMD)] * 2, seen
    rerun = 5
    if new_edit:
        edit(repo, payload, db, 5)
        pre(payload, 6)
        rerun = 6
    run(repo, payload, db, rerun, 0, "ok\n")
    cli_host("Stop", stop(payload, initialNumSteps=rerun + 1))
    assert outcomes(repo) == ["verified_crash_resolved" if new_edit else "recovered_without_change"], events(repo)


def test_async_pass_after_a_later_edit_earns_no_credit(agy):
    """A's re-run started before edit 3 and passed after it reached recall: never its fix."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    finish = run_async(repo, payload, db, 2)
    edit(repo, payload, db, 3)
    pre(payload, 4)
    finish(0, "ok\n")
    pre(payload, 5)
    cli_host("Stop", stop(payload, initialNumSteps=5))
    assert "verified_crash_resolved" not in outcomes(repo), events(repo)


def test_the_first_offered_failure_does_not_close_an_earlier_running_command(agy):
    """A (step 1) is still running when B (step 2) gives the work cycle's first failure; A's
    later failure must still be looked up."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    finish = run_async(repo, payload, db, 1)
    run(repo, payload, db, 2, 1, f"{NAN}\n", command=OTHER)
    pre(payload, 3)
    finish(1, f"{NAN}\n")
    pre(payload, 4)
    assert [s[2] for s in seen if s[0] == "PostToolUseFailure"] == [OTHER, CMD], seen


@pytest.mark.parametrize("new_edit", [True, False])
def test_an_older_async_pass_never_closes_a_newer_failure(agy, new_edit):
    """A fails (1), starts an async retry (2), fails again (3) before the retry ends. The
    retry's exit 0 ran before failure 3, so it never resolves 3's pending record."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    finish = run_async(repo, payload, db, 2)
    pre(payload, 3)
    run(repo, payload, db, 3, 1, f"{NAN}\n")
    pre(payload, 4)
    finish(0, "ok\n")
    pre(payload, 5)
    assert outcomes(repo) == [], events(repo)  # A is still pending on failure 3
    rerun = 5
    if new_edit:
        edit(repo, payload, db, 5)
        pre(payload, 6)
        rerun = 6
    run(repo, payload, db, rerun, 0, "ok\n")
    cli_host("Stop", stop(payload, initialNumSteps=rerun + 1))
    assert outcomes(repo) == ["verified_crash_resolved" if new_edit else "recovered_without_change"], events(repo)


OTHER = "python3 other_check.py"


def test_every_repeat_failure_resets_the_change_seen_before_it(agy):
    """A pending; one invocation holds an edit, A failing again, and B failing. Only B is
    shown to the agent, but A's repeat failure still forgets the edit before it."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    edit(repo, payload, db, 2)
    run(repo, payload, db, 3, 1, f"{NAN}\n")
    run(repo, payload, db, 4, 1, "KeyError: 'synthetic_column'\n", command=OTHER)
    pre(payload, 5)
    run(repo, payload, db, 5, 0, "ok\n")
    cli_host("Stop", stop(payload, initialNumSteps=6))
    assert outcomes(repo) == ["recovered_without_change"], events(repo)
    shown = [s for s in seen if s[0] == "PostToolUseFailure"]
    assert shown == [("PostToolUseFailure", "Bash", CMD), ("PostToolUseFailure", "Bash", OTHER)], seen


def test_a_repeat_failure_after_the_last_invocation_still_resets_credit(agy):
    """A fails, is edited, fails again and passes, all after the last PreInvocation: Stop
    applies the repeat failure in step order before the pass."""
    repo, payload, db, seen = agy
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n")
    pre(payload, 2)
    edit(repo, payload, db, 2)
    run(repo, payload, db, 3, 1, f"{NAN}\n")
    run(repo, payload, db, 4, 0, "ok\n")
    cli_host("Stop", stop(payload, initialNumSteps=5))
    assert outcomes(repo) == ["recovered_without_change"], events(repo)


PYTEST = "python3 -m pytest tests/test_weights.py"


def forwarded_responses(monkeypatch):
    """Every Bash PostToolUse tool_response the adapter hands to recall, in order."""
    import active_recall
    responses = []
    inner = active_recall.run_active_recall

    def spy(p, *a, **kw):
        if p.get("hook_event_name") == "PostToolUse" and p.get("tool_name") == "Bash":
            responses.append(p.get("tool_response"))
        return inner(p, *a, **kw)

    monkeypatch.setattr(active_recall, "run_active_recall", spy)
    return responses


def test_pytest_retry_gets_credit_from_its_own_passing_summary(agy, monkeypatch):
    """A test runner's pass needs its visible summary (passing_output_ok), as on Claude."""
    repo, payload, db, seen = agy
    responses = forwarded_responses(monkeypatch)
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"FAILED tests/test_weights.py::test_load - {NAN}\n1 failed in 0.12s\n",
        command=PYTEST)
    pre(payload, 2)
    edit(repo, payload, db, 2)
    pre(payload, 3)
    # The program prints a line shaped like the host's exit header: output never decides status.
    run(repo, payload, db, 3, 0, "Command exited with code 2.\n3 passed in 0.20s\n", command=PYTEST)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert outcomes(repo) == ["verified_crash_resolved"], events(repo)
    assert len(responses) == 1 and responses[0]["exit_code"] == 0, responses
    assert responses[0]["stdout"].endswith("3 passed in 0.20s"), responses


def test_forwarded_output_is_bounded_to_its_tail(agy, monkeypatch):
    import antigravity_hooks as ag
    repo, payload, db, seen = agy
    responses = forwarded_responses(monkeypatch)
    pre(payload, 1)
    run(repo, payload, db, 1, 1, f"{NAN}\n1 failed\n", command=PYTEST)
    pre(payload, 2)
    edit(repo, payload, db, 2)
    pre(payload, 3)
    run(repo, payload, db, 3, 0, "x" * (3 * ag.RECALL_OUTPUT_MAX_CHARS) + "\n3 passed\n", command=PYTEST)
    cli_host("Stop", stop(payload, initialNumSteps=4))
    assert len(responses[0]["stdout"]) == ag.RECALL_OUTPUT_MAX_CHARS
    assert responses[0]["stdout"].endswith("3 passed")
    assert outcomes(repo) == ["verified_crash_resolved"], events(repo)


def test_nothing_is_forwarded_when_the_repository_opted_out(agy):
    repo, payload, db, seen = agy
    (repo / ".living" / "active-recall.json").write_text('{"active_recall": false}\n', encoding="utf-8")
    fail_edit_pass(agy)
    assert seen == [], seen
    state = json.loads((repo / ".mycelium" / "antigravity-cli" / CID / "native-state.json").read_text())
    assert not state.get("recall_edits"), state.get("recall_edits")
    assert not state.get("recall_commands"), state.get("recall_commands")


def test_nothing_is_forwarded_when_recall_is_off(agy, monkeypatch):
    repo, payload, db, seen = agy
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    fail_edit_pass(agy)
    assert seen == [], seen


def test_edit_table_is_bounded(agy):
    import antigravity_hooks as ag
    state = {}
    for step in range(ag.RECALL_COMMANDS_MAX + 20):
        ag.note_recall_edit(state, step, f"/tmp/p{step}.py")
    assert len(state["recall_edits"]) == ag.RECALL_COMMANDS_MAX
    assert min(map(int, state["recall_edits"])) == 20
    assert not ag.note_recall_edit(state, 999, "/" + "x" * ag.RECALL_COMMAND_MAX_CHARS)
    assert not ag.note_recall_edit(state, 1000, "relative/path.py")
    state["recall_edits"] = {"1": "not a dict"}
    assert ag.recall_edits(state) == {}


def test_recall_ignores_an_unverified_post_edit(tmp_path, monkeypatch):
    """Recall's own rule: only an edit the adapter verified (and that succeeded) is a change."""
    import active_recall as ar
    from test_active_recall import _make_sample_repo

    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    repo = _make_sample_repo(tmp_path)
    (repo / "fix.py").write_text("x = 1\n", encoding="utf-8")
    base = {"cwd": str(repo), "session_id": "s-post-edit"}
    score = "python3 analysis/spatial/score_neighborhood.py"
    for response, expect in (({"success": True}, "recovered_without_change"),
                             ({"success": False, "mycelium_verified_edit": True}, "recovered_without_change"),
                             ({"success": True, "mycelium_verified_edit": True}, "verified_crash_resolved")):
        sid = f"s-{len(response)}-{response['success']}"
        b = dict(base, session_id=sid)
        ar.run_active_recall(dict(b, hook_event_name="PostToolUseFailure", tool_name="Bash",
                                  tool_input={"command": score}, error=f"Exit code 1\n{NAN}"))
        ar.run_active_recall(dict(b, hook_event_name="PostToolUse", tool_name="Edit",
                                  tool_input={"file_path": str(repo / "fix.py")}, tool_response=response))
        res = ar.run_active_recall(dict(b, hook_event_name="PostToolUse", tool_name="Bash",
                                        tool_input={"command": score}, tool_response={"exit_code": 0}))
        assert res["status"] == expect, (response, res)


def test_repeat_failure_bookkeeping_resets_change_and_shows_nothing(tmp_path, monkeypatch):
    import active_recall as ar
    from test_active_recall import _make_sample_repo

    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    repo = _make_sample_repo(tmp_path)
    (repo / "fix.py").write_text("x = 1\n", encoding="utf-8")
    b = {"cwd": str(repo), "session_id": "s-bookkeeping"}
    score = "python3 analysis/spatial/score_neighborhood.py"
    failure = dict(b, hook_event_name="PostToolUseFailure", tool_name="Bash", tool_input={"command": score},
                   error=f"Exit code 1\n{NAN}")
    ar.run_active_recall(failure)
    ar.run_active_recall(dict(b, hook_event_name="PostToolUse", tool_name="Edit",
                              tool_input={"file_path": str(repo / "fix.py")},
                              tool_response={"success": True, "mycelium_verified_edit": True}))
    logged = len(events(repo))
    assert ar.note_repeat_failure(failure) is True
    assert len(events(repo)) == logged  # bookkeeping only: nothing shown or logged
    res = ar.run_active_recall(dict(b, hook_event_name="PostToolUse", tool_name="Bash",
                                    tool_input={"command": score}, tool_response={"exit_code": 0}))
    assert res["status"] == "recovered_without_change", res
    assert ar.note_repeat_failure(dict(failure, tool_input={})) is False  # no command, nothing to reset


# ---- IDE: a finished edit call is the verified edit -------------------------------------------


def ide_fail_edit_pass(tmp_path, monkeypatch):
    from test_antigravity_hooks import ag as ide, append as ide_append, native as ide_native

    repo, transcript, p, _calls = ide_native.__wrapped__(tmp_path, monkeypatch)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-20] Filter NaN weights\n"
        f"- **Rule:** Filter NaN weights first; otherwise `{NAN}`.\n- **Tags:** scipy\n", encoding="utf-8")
    (repo / "weights.py").write_text("w = load()\n", encoding="utf-8")
    for key, value in (("MYCELIUM_ACTIVE_RECALL", "1"), ("MYCELIUM_FEDERATED_RECALL", "0"),
                       ("MYCELIUM_GLOBAL_RECALL", "0"), ("MYCELIUM_HARDENING_QUEUE", "0")):
        monkeypatch.setenv(key, value)
    run_cmd = {"name": "run_command", "args": {"CommandLine": CMD, "Cwd": str(repo)}}
    ide.dispatch("PreInvocation", p)
    ide_append(transcript, step_index=1, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=1,
               output=NAN, command=CMD, cwd=str(repo))
    ide.dispatch("PostToolUse", dict(p, stepIdx=1, error="", toolCall=run_cmd))
    ide.dispatch("PreInvocation", dict(p, initialNumSteps=2))
    (repo / "weights.py").write_text("w = load().dropna()\n", encoding="utf-8")
    ide_append(transcript, step_index=2, source="MODEL", type="REPLACE_FILE_CONTENT", status="DONE")
    ide.dispatch("PostToolUse", dict(p, stepIdx=2, error="", toolCall={
        "name": "replace_file_content", "args": {"TargetFile": str(repo / "weights.py")}}))
    ide_append(transcript, step_index=3, source="MODEL", type="RUN_COMMAND", status="DONE", exit_code=0,
               command=CMD, cwd=str(repo))
    ide.dispatch("PostToolUse", dict(p, stepIdx=3, error="", toolCall=run_cmd))
    ide.dispatch("PreInvocation", dict(p, initialNumSteps=4))
    return repo


def test_ide_fail_edit_pass_earns_credit(tmp_path, monkeypatch):
    repo = ide_fail_edit_pass(tmp_path, monkeypatch)
    assert outcomes(repo).count("verified_crash_resolved") == 1, events(repo)


def test_ide_records_no_recall_commands_when_opted_out(tmp_path, monkeypatch):
    from test_antigravity_hooks import ag as ide
    real = ide.dispatch

    def opted_out_first(event, payload, *a, **kw):
        living = Path(payload["workspacePaths"][0]) / ".living"
        (living / "active-recall.json").write_text('{"active_recall": false}\n', encoding="utf-8")
        return real(event, payload, *a, **kw)

    monkeypatch.setattr(ide, "dispatch", opted_out_first)
    repo = ide_fail_edit_pass(tmp_path, monkeypatch)
    state = json.loads(next((repo / ".mycelium").glob("antigravity*/*/native-state.json")).read_text())
    assert not state.get("recall_commands") and not state.get("recall_edits"), state
