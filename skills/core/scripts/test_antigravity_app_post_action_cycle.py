"""Through the Antigravity adapter: the post-action protocol reaches the App's queued reminder
once per work cycle.

The shell-level test (test_post_action_protocol_once_per_cycle.py) runs the hooks with
MYCELIUM_HOOK_HOST set. This one drives antigravity_hooks.dispatch with the real shared hooks
(no doubles): an App edit opens the work cycle (Stop recovery's batch, which calls
mycelium_note_recovered_work; or the direct edit callback), a verified analysis command is
settled, and its queued reminder carries the protocol. The next analysis command of the same
cycle does not repeat it. Store rows and paths are synthetic.
"""
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

import antigravity_app_store as store
from test_antigravity_app import APP_ROOT, CID, USER, app, home, native_payload, post, stop, write_transcript  # noqa: F401
from test_antigravity_app_native import Store, command_payload, edit_args, edit_payload, state_of

pytestmark = pytest.mark.platform

PROTOCOL = "MYCELIUM POST-ACTION PROTOCOL"
RUN = f"{shlex.quote(sys.executable)} analysis/qc/mito_qc.py"


@pytest.fixture
def app_repo(home):  # noqa: F811
    home, repo = home
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (repo / ".living" / name).write_text(f"# {name.split('.')[0].title()}\n")
    script = repo / "analysis/qc/mito_qc.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('mito ok')\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    payload = native_payload(home, repo, APP_ROOT)
    app("PreInvocation", payload)  # real health hook: the session and its marker
    db = Store(home)
    yield repo, payload, db, script
    db.close()


def state_dir(repo):
    return repo / ".mycelium/run/antigravity-app" / f"{CID}-turn-0"


def run_command(payload, db, repo, step):
    """One verified analysis command, settled at its PostToolUse; returns the reminder it queued."""
    db.put(step, command_payload(str(repo), step=step, command=RUN, call_id=f"call-run-{step}"))
    before = dict(state_of(repo)["reminders"])
    assert app("PostToolUse", post(payload, step, "run_command",
                                   {"CommandLine": RUN, "WaitMsBeforeAsync": 5000, "toolSummary": "synthetic"})) == {}
    turn = state_of(repo)
    assert turn["app_bindings"].get(str(step)) == f"call-run-{step}"
    assert turn["actions"].get(f"{step}:mycelium-post-action.sh") == "done"
    return "\n".join(v for k, v in turn["reminders"].items() if k not in before)


@pytest.mark.parametrize("opened_by", ["stop-recovery", "edit-callback"])
def test_the_protocol_reaches_the_queued_reminder_once_per_work_cycle(app_repo, opened_by):
    repo, payload, db, script = app_repo
    script.write_text("print('mito ok, threshold 0.2')\n")
    args = dict(edit_args(str(script)), Overwrite=True)
    db.put(3, edit_payload(str(script), step=3, kind=store.EDIT_OVERWRITE, args=args))
    if opened_by == "stop-recovery":
        # No edit callback: Stop recovers the committed edit as a batch, which opens the work
        # cycle through mycelium_note_recovered_work. The shared Stop check then holds the
        # turn (the edit is not yet documented), so the agent goes on in the same turn.
        write_transcript(Path(payload["transcriptPath"]), [USER, {
            "step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"}])
        held = app("Stop", stop(payload))
        assert held.get("decision") == "continue", held
        assert state_of(repo)["edit_recovery"]["credited"] == [3]
    else:
        assert app("PostToolUse", post(payload, 3, "write_file", args)) == {}
        assert state_of(repo)["actions"].get("3:mycelium-activity-tracker.sh") == "done"
    assert (state_dir(repo) / "mycelium-reminded.tmp").is_file()  # the edit opened the cycle
    assert not (state_dir(repo) / "post-action-protocol-shown.tmp").exists()

    first = run_command(payload, db, repo, 5)
    assert first.count(PROTOCOL) == 1, first[:300]
    second = run_command(payload, db, repo, 6)
    assert second == "" and PROTOCOL not in second  # neither protocol nor workflow prompt repeated
