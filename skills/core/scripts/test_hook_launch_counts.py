"""Pin how many Python interpreters each lifecycle hook starts.

Every hook used to start `python3` ten to twenty times, about 25 ms each, for
payload decoding, state and ownership checks, lock attempts, and output
encoding. A python3 shim on PATH logs each start through one ordinary
session: SessionStart, an edit, an analysis command, the data and read
trackers, a command that is not analysis, a blocked Stop, then an accepted
Stop. The pins are exact so that a new interpreter in a hook is a deliberate
change to this file.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HOOKS_DIR = Path(__file__).resolve().parents[1] / "hooks"
STATE_MODULE = "mycelium_hook_state.py"

# hook label -> (total interpreters, state-runner interpreters)
EXPECTED = {
    # payload preload, state runner, then generate_index, the session
    # baseline snapshot, the fence-aware entry counts, and the launcher of
    # the detached knowledge worker (the worker itself runs after the hook).
    "SessionStart": (6, 1),
    # payload preload, state runner, edited-path resolution, living snapshot.
    "activity tracker (Edit)": (4, 1),
    # payload preload, analysis detector, state runner, living-changed check.
    "post-action (analysis)": (4, 1),
    # payload preload, state runner, lineage event extractor.
    "data tracker": (3, 1),
    # payload preload, state runner, and the path classifier (path_class.py),
    # asked only about a path that may lie in a notes folder; any other read
    # stops at the preload.
    "read tracker": (3, 1),
    # payload preload, analysis detector; not analysis, so no state at all.
    "post-action (not analysis)": (2, 0),
    # Stop preload and state runner, the lineage phase's own preload and state
    # runner, its extractor and status writer, session changes, and
    # living-changed.
    "Stop (blocked)": (8, 2),
    # The accepted Stop repeats the lineage phase and the change checks, then
    # decodes the branch, encodes the summary cell (it holds a space), and
    # runs the registry upsert, both finalizers, a last living-changed, and
    # the hardening-queue refresh.
    # A turn with work then snapshots the baseline the next turn of the same
    # host session starts from (hosts run Stop after every turn).
    "Stop (accepted)": (16, 2),
}


def _shim(tmp_path: Path) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "shim-bin"
    bin_dir.mkdir()
    log = tmp_path / "python-launches.log"
    real = shutil.which("python3")
    assert real
    shim = bin_dir / "python3"
    shim.write_text(
        "#!/bin/sh\n"
        f'{{ printf "launch"; for arg in "$@"; do case "$arg" in '
        f'*{STATE_MODULE}) printf " state";; esac; done; printf "\\n"; }} >> "{log}"\n'
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["MYCELIUM_HOOK_HOST"] = "claude"
    # An ordinary session: the global store exists and its daily audit ran
    # recently. The hook launches the knowledge worker either way; the
    # store's state only changes what the detached worker does.
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / ".last-audit").write_text(f"{int(time.time())} daily-audit\n")
    env["MYCELIUM_KNOWLEDGE_DIR"] = str(knowledge)
    for name in ("MYCELIUM_STATE_DIR", "MYCELIUM_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR"):
        env.pop(name, None)
    return env, log


def _run(hook: str, payload: dict, env: dict[str, str], repo: Path, log: Path):
    log.unlink(missing_ok=True)
    result = subprocess.run(
        [str(HOOKS_DIR / hook)],
        cwd=repo,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=120,
    )
    lines = log.read_text().splitlines() if log.exists() else []
    return result, (len(lines), sum(1 for line in lines if line.endswith(" state")))


def test_each_hook_starts_the_pinned_number_of_interpreters(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    # Backdated, so Stop's commit-subject summary never sees it and the
    # registry summary is always the changed-file list.
    dated = {**os.environ, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
             "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c",
         "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
        env=dated,
    )
    (repo / ".living").mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (repo / ".living" / name).write_text(f"# {name}\n")
    (repo / "a.py").write_text("import pandas as pd\npd.read_csv('data/x.csv')\n")
    env, log = _shim(tmp_path)
    base = {"session_id": "s1", "cwd": str(repo)}
    bash = {"tool_name": "Bash", "tool_response": {"exit_code": 0}}
    steps = [
        ("SessionStart", "mycelium-health.sh",
         {**base, "hook_event_name": "SessionStart", "source": "startup"}),
        ("activity tracker (Edit)", "mycelium-activity-tracker.sh",
         {**base, "hook_event_name": "PostToolUse", "tool_name": "Edit",
          "tool_input": {"file_path": str(repo / "a.py")},
          "tool_response": {"success": True}}),
        ("post-action (analysis)", "mycelium-post-action.sh",
         {**base, **bash, "hook_event_name": "PostToolUse",
          "tool_input": {"command": "python a.py"}}),
        ("data tracker", "mycelium-data-tracker.sh",
         {**base, **bash, "hook_event_name": "PostToolUse",
          "tool_input": {"command": "python a.py"}}),
        ("read tracker", "mycelium-read-tracker.sh",
         {**base, "hook_event_name": "PostToolUse", "tool_name": "Read",
          "tool_input": {"file_path": str(repo / ".living" / "learnings.md")}}),
        ("post-action (not analysis)", "mycelium-post-action.sh",
         {**base, **bash, "hook_event_name": "PostToolUse",
          "tool_input": {"command": "ls"}}),
        ("Stop (blocked)", "mycelium-stop-check.sh",
         {**base, "hook_event_name": "Stop"}),
    ]
    observed: dict[str, tuple[int, int]] = {}
    outputs: dict[str, str] = {}
    for label, hook, payload in steps:
        result, counts = _run(hook, payload, env, repo, log)
        assert result.returncode == 0, (label, result.stderr)
        observed[label] = counts
        outputs[label] = result.stdout

    with (repo / ".living" / "learnings.md").open("a") as handle:
        handle.write("\n### [2026-11-14] Read paths as data\nbody\n")
    result, counts = _run(
        "mycelium-stop-check.sh", {**base, "hook_event_name": "Stop"}, env, repo, log
    )
    assert result.returncode == 0, result.stderr
    observed["Stop (accepted)"] = counts
    outputs["Stop (accepted)"] = result.stdout

    # The hooks still did their jobs.
    assert json.loads(outputs["SessionStart"])["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "MYCELIUM POST-ACTION PROTOCOL" in json.loads(outputs["post-action (analysis)"])[
        "hookSpecificOutput"]["additionalContext"]
    assert json.loads(outputs["Stop (blocked)"])["decision"] == "block"
    assert "decision" not in json.loads(outputs["Stop (accepted)"])
    assert outputs["read tracker"] == outputs["data tracker"] == ""
    assert not (repo / ".mycelium" / "run" / "claude" / "s1" / "active-session-log.tmp").exists()

    assert observed == EXPECTED


# The same pin for a session where observation is active (payloads carry
# `tool_use_id`, as Claude Code and Codex send them).
EXPECTED_OBSERVED: dict[str, tuple[int, int]] = {
    "SessionStart": (6, 1),
    # payload preload, state runner (shared-state check), the observer.
    "observer Pre (Bash)": (3, 1),
    "observer Pre (Edit)": (3, 1),
    "observer Post (Edit)": (3, 1),
    # The unobserved tracker's three, plus the shared-state check and the
    # observer's Post (walk, diff, hashing) before session gating.
    "data tracker (observed)": (5, 2),
    # A Stop with lineage to consolidate, plus the shared-state check,
    # the observer's turn-end (Claude only, and only once `io/` exists),
    # and the hardening-queue refresh.
    "Stop (observed)": (14, 3),
}


def test_observation_hooks_start_the_pinned_number_of_interpreters(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (repo / ".living" / name).write_text(f"# {name}\n")
    (repo / "a.py").write_text("import pandas as pd\npd.read_csv('data/x.csv')\n")
    env, log = _shim(tmp_path)
    base = {"session_id": "s1", "cwd": str(repo)}
    steps = [
        ("SessionStart", "mycelium-health.sh",
         {**base, "hook_event_name": "SessionStart", "source": "startup"}),
        ("observer Pre (Bash)", "mycelium-io-observer.sh",
         {**base, "hook_event_name": "PreToolUse", "tool_name": "Bash",
          "tool_use_id": "t1", "tool_input": {"command": "python a.py"}}),
        ("data tracker (observed)", "mycelium-data-tracker.sh",
         {**base, "hook_event_name": "PostToolUse", "tool_name": "Bash",
          "tool_use_id": "t1", "tool_input": {"command": "python a.py"},
          "tool_response": {"exit_code": 0}}),
        ("observer Pre (Edit)", "mycelium-io-observer.sh",
         {**base, "hook_event_name": "PreToolUse", "tool_name": "Edit",
          "tool_use_id": "t2", "tool_input": {"file_path": str(repo / "a.py")}}),
        ("observer Post (Edit)", "mycelium-io-observer.sh",
         {**base, "hook_event_name": "PostToolUse", "tool_name": "Edit",
          "tool_use_id": "t2", "tool_input": {"file_path": str(repo / "a.py")}}),
        ("Stop (observed)", "mycelium-stop-check.sh",
         {**base, "hook_event_name": "Stop"}),
    ]
    observed: dict[str, tuple[int, int]] = {}
    for label, hook, payload in steps:
        result, counts = _run(hook, payload, env, repo, log)
        assert result.returncode == 0, (label, result.stderr)
        observed[label] = counts
    assert observed == EXPECTED_OBSERVED, observed


# Auto-lint runs in every repository a Codex or Antigravity user opens. A
# repository that has not opted in through `.living/linters.json` must not pay
# for a Python start on each .py or .R edit; when in doubt the shell defers to
# Python, which makes the final decision.
AUTO_LINT_CASES: list[tuple[str, str | None, str, int]] = [
    # label, linters.json text (None: absent), edited file, expected launches
    ("no linters.json", None, "a.py", 0),
    ("linters disabled", '{"linters": {"scilintr": false, "scilintr-r": false}}', "a.py", 0),
    ("undecided top-level", "{}", "b.R", 0),
    # Opted in: a bounded bare start (a python3 that never starts must not
    # hold the edit), then the linter's own interpreter.
    ("opted in (py)", '{"linters": {"scilintr": true}}', "a.py", 2),
    ("opted in (R, top-level)", '{"scilintr-r" :\n true}', "b.R", 2),
    # An escape the shell does not decode: Python decides.
    ("escaped key", '{"scil\\u0069ntr": true}', "a.py", 2),
]


@pytest.mark.parametrize("label,linters,edited,expected", AUTO_LINT_CASES,
                         ids=[c[0] for c in AUTO_LINT_CASES])
def test_auto_lint_starts_no_python_unless_the_repository_opted_in(
    tmp_path, label, linters, edited, expected
):
    repo = tmp_path / "repo"
    (repo / "analysis").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    if linters is not None:
        (repo / ".living" / "linters.json").write_text(linters)
    target = repo / "analysis" / edited
    target.write_text("x = 1\n")
    env, log = _shim(tmp_path)
    env["MYCELIUM_AUTO_LINT"] = "1"
    env["MYCELIUM_SCILINTR_BIN"] = ""  # never run a real linter here
    env["MYCELIUM_RSCRIPT_BIN"] = ""
    payload = {"session_id": "s1", "cwd": str(repo / "analysis"),
               "hook_event_name": "PostToolUse", "tool_name": "Edit",
               "tool_input": {"file_path": str(target)},
               "tool_response": {"success": True}}
    result, (launches, _) = _run("mycelium-auto-lint.sh", payload, env, repo, log)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert launches == expected, label


def test_auto_lint_reads_the_opt_in_of_the_payload_cwd(tmp_path):
    """The process directory is another, opted-in repository; the payload's is not."""
    other = tmp_path / "other"
    (other / ".living").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / ".living" / "linters.json").write_text('{"scilintr": true}')
    repo = tmp_path / "repo"
    (repo / ".living").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.py").write_text("x = 1\n")
    env, log = _shim(tmp_path)
    env["MYCELIUM_AUTO_LINT"] = "1"
    env["MYCELIUM_SCILINTR_BIN"] = ""
    payload = {"session_id": "s1", "cwd": str(repo), "hook_event_name": "PostToolUse",
               "tool_name": "Edit", "tool_input": {"file_path": str(repo / "a.py")},
               "tool_response": {"success": True}}
    result, (launches, _) = _run("mycelium-auto-lint.sh", payload, env, other, log)
    assert result.returncode == 0, result.stderr
    assert launches == 0
    # And the reverse: payload in the opted-in repository, process elsewhere.
    (other / "a.py").write_text("x = 1\n")
    payload = dict(payload, cwd=str(other), tool_input={"file_path": str(other / "a.py")})
    result, (launches, _) = _run("mycelium-auto-lint.sh", payload, env, repo, log)
    assert result.returncode == 0, result.stderr
    assert launches == 2  # the bounded bare start, then the linter
