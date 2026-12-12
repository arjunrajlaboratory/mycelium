"""Claude Code and Codex hooks do not stall on a `python3` that never starts.

Every lifecycle hook runs `python3` from PATH. A python3 that hangs (a
blocking version-manager shim, an interpreter on a stalled network mount)
used to hold each hook for two or three of its calls in a row, or until the
host killed it: Claude Code and Codex allow a command hook ten minutes. The
hooks now bound the first `python3` they start (the payload decoder, or a
bare start when nothing is decoded first): when it does not answer within
MYCELIUM__PYTHON_START_SECONDS, the hook exits 0 at once, before any state
is written. Later calls are not bounded, so real work is never killed half
way. The timer is the bounded runner in mycelium-python.sh.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
PLUGIN_ROOT = Path(__file__).resolve().parents[3]
DISPATCH = PLUGIN_ROOT / "hooks" / "mycelium-codex-dispatch.sh"
# Two seconds, not one: on a loaded machine (or with an endpoint scanner
# inspecting each new executable) a fake interpreter can take over a second
# just to start.
LIMIT = 2
# What a bounded hook may take beyond the limit: bash, git and the timer.
SLACK = 4
SHELLS = sorted({os.path.realpath(p) for p in ("/bin/bash", shutil.which("bash") or "/bin/bash")})
WARNING = "python3 did not start within"


def _hanging_python(directory: Path, log: Path) -> Path:
    """A python3 that never answers, through a child that holds stdout open."""
    directory.mkdir(parents=True, exist_ok=True)
    fake = directory / "python3"
    fake.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = --warm ] && exit 0\n"
        "/bin/sleep 30 &\n"
        f"echo \"$$ $!\" >> '{log}'\n"
        "wait\n"
    )
    fake.chmod(0o755)
    # An endpoint scanner may hold a new executable on its first exec.
    subprocess.run([str(fake), "--warm"], capture_output=True, timeout=30)
    return fake


def _launches(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def _assert_no_strays(log: Path, grace: float = 2.0) -> None:
    pids = [int(tok) for tok in log.read_text().split()] if log.exists() else []
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.05)
    strays = [p for p in pids if _alive(p)]
    for p in strays:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    assert not strays, f"left python3 processes running: {strays}"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True,
    )
    (repo / ".living").mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (repo / ".living" / name).write_text(f"# {name}\n")
    (repo / ".living" / "linters.json").write_text('{"linters": {"scilintr": true}}')
    (repo / ".living" / "active-recall.json").write_text('{"active_recall": true}')
    (repo / "a.py").write_text("x = 1\n")
    return repo


def _env(tmp_path: Path, python3: Path) -> dict[str, str]:
    """The test environment, with `python3` (a file, or a directory without one) first on PATH."""
    first = python3.parent if python3.name == "python3" else python3
    env = os.environ.copy()
    for name in ("MYCELIUM_STATE_DIR", "MYCELIUM_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR",
                 "MYCELIUM_HOOK_HOST", "PLUGIN_ROOT", "MYCELIUM__PYTHON_STATE"):
        env.pop(name, None)
    env["PATH"] = f"{first}{os.pathsep}{env['PATH']}"
    env["MYCELIUM__PYTHON_START_SECONDS"] = str(LIMIT)
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir(exist_ok=True)
    (knowledge / ".last-audit").write_text(f"{int(time.time())} daily-audit\n")
    env["MYCELIUM_KNOWLEDGE_DIR"] = str(knowledge)
    env["MYCELIUM_ACTIVE_RECALL"] = "1"
    env["MYCELIUM_AUTO_LINT"] = "1"
    env["MYCELIUM_SCILINTR_BIN"] = ""
    env["MYCELIUM_RSCRIPT_BIN"] = ""
    return env


def _payloads(repo: Path) -> dict[str, tuple[str, dict]]:
    base = {"session_id": "s1", "cwd": str(repo)}
    bash = {**base, "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "t1",
            "tool_input": {"command": "python a.py"}, "tool_response": {"exit_code": 0}}
    edit = {**base, "hook_event_name": "PostToolUse", "tool_name": "Edit", "tool_use_id": "t2",
            "tool_input": {"file_path": str(repo / "a.py")}, "tool_response": {"success": True}}
    return {
        "SessionStart": ("mycelium-health.sh",
                         {**base, "hook_event_name": "SessionStart", "source": "startup"}),
        "post-action": ("mycelium-post-action.sh", bash),
        "data tracker": ("mycelium-data-tracker.sh", bash),
        "activity tracker": ("mycelium-activity-tracker.sh", edit),
        "read tracker": ("mycelium-read-tracker.sh",
                         {**base, "hook_event_name": "PostToolUse", "tool_name": "Read",
                          "tool_input": {"file_path": str(repo / ".living" / "learnings.md")}}),
        "io observer": ("mycelium-io-observer.sh", {**bash, "hook_event_name": "PreToolUse"}),
        "Stop": ("mycelium-stop-check.sh", {**base, "hook_event_name": "Stop"}),
        "lineage Stop": ("mycelium-data-lineage-stop.sh", {**base, "hook_event_name": "Stop"}),
        "active recall": ("mycelium-active-recall.sh",
                          {**base, "hook_event_name": "UserPromptSubmit", "prompt": "hi"}),
        "auto-lint": ("mycelium-auto-lint.sh", edit),
    }


def _state_files(repo: Path) -> list[str]:
    root = repo / ".mycelium"
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def _run(argv: list[str], payload: dict | str, env: dict, cwd: Path, timeout: float = LIMIT + SLACK + 20):
    data = payload if isinstance(payload, str) else json.dumps(payload)
    t0 = time.monotonic()
    result = subprocess.run(argv, cwd=cwd, input=data, text=True, capture_output=True, env=env,
                            timeout=timeout)
    return result, time.monotonic() - t0


CASES = list(_payloads(Path("/r")))


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("label", CASES)
def test_hook_gives_up_on_a_python3_that_never_starts(tmp_path, shell, label):
    repo = _repo(tmp_path)
    log = tmp_path / "launches"
    env = _env(tmp_path, _hanging_python(tmp_path / "hang", log))
    hook, payload = _payloads(repo)[label]
    if label == "active recall":
        # On Claude Code its registration's 15 s timeout bounds it instead.
        env["MYCELIUM_HOOK_HOST"] = "codex"
    before = _state_files(repo)
    result, elapsed = _run([shell, str(HOOKS / hook)], payload, env, repo)
    assert elapsed < LIMIT + SLACK, (label, elapsed, result.stderr)
    # The lineage phase fails instead, so the Stop that runs it blocks and
    # keeps the raw events (test_stalled_lineage_phase_blocks_stop_...).
    assert result.returncode == (1 if label == "lineage Stop" else 0), (label, result.stderr)
    # One bounded start, never a second try.
    assert _launches(log) == 1, label
    _assert_no_strays(log)
    assert _state_files(repo) == before, label
    if label == "SessionStart":
        out = json.loads(result.stdout)
        assert WARNING in out["systemMessage"]
        assert WARNING in out["hookSpecificOutput"]["additionalContext"]
    else:
        assert result.stdout == "", label


@pytest.mark.parametrize("shell", SHELLS)
def test_payload_too_large_to_preload_is_still_bounded(tmp_path, shell):
    # Payloads over the preload cap skip the shared decoder, so a bare start
    # is bounded instead.
    repo = _repo(tmp_path)
    log = tmp_path / "launches"
    env = _env(tmp_path, _hanging_python(tmp_path / "hang", log))
    payload = {"session_id": "s1", "cwd": str(repo), "hook_event_name": "PostToolUse",
               "tool_name": "Bash", "tool_input": {"command": "python a.py"},
               "tool_response": {"exit_code": 0, "stdout": "x" * 70000}}
    result, elapsed = _run([shell, str(HOOKS / "mycelium-post-action.sh")], payload, env, repo)
    assert elapsed < LIMIT + SLACK, (elapsed, result.stderr)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert _launches(log) == 1
    _assert_no_strays(log)


def _dispatch_env(env: dict) -> dict:
    return {**env, "PLUGIN_ROOT": str(PLUGIN_ROOT)}


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("label", ["SessionStart", "post-action", "Stop", "auto-lint"])
def test_codex_dispatcher_gives_up_once_for_the_hook_it_runs(tmp_path, shell, label):
    # The dispatcher decodes the payload's cwd first. When that start stalls,
    # the hook it runs knows and does not try again.
    repo = _repo(tmp_path)
    log = tmp_path / "launches"
    env = _dispatch_env(_env(tmp_path, _hanging_python(tmp_path / "hang", log)))
    hook, payload = _payloads(repo)[label]
    result, elapsed = _run([shell, str(DISPATCH), hook], payload, env, repo)
    assert elapsed < LIMIT + SLACK, (elapsed, result.stderr)
    assert result.returncode == 0, result.stderr
    assert _launches(log) == 1
    _assert_no_strays(log)
    if label == "SessionStart":
        assert WARNING in json.loads(result.stdout)["systemMessage"]
    else:
        assert result.stdout == ""


@pytest.mark.parametrize("shell", SHELLS)
def test_codex_dispatcher_outside_mycelium_is_bounded_and_silent(tmp_path, shell):
    # Codex runs the plugin's hooks in every project once it is enabled.
    plain = tmp_path / "plain"
    plain.mkdir()
    subprocess.run(["git", "init", "-q", str(plain)], check=True)
    log = tmp_path / "launches"
    env = _dispatch_env(_env(tmp_path, _hanging_python(tmp_path / "hang", log)))
    payload = {"session_id": "s1", "cwd": str(plain), "hook_event_name": "SessionStart",
               "source": "startup"}
    result, elapsed = _run([shell, str(DISPATCH), "mycelium-health.sh"], payload, env, plain)
    assert elapsed < LIMIT + SLACK, (elapsed, result.stderr)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert _launches(log) == 1
    _assert_no_strays(log)


def test_python3_that_fails_fast_is_not_reported_as_stalled(tmp_path):
    # A missing or broken python3 that exits at once keeps its old outcome:
    # the hooks fail open as before, with no stall warning.
    repo = _repo(tmp_path)
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "python3").write_text("#!/bin/sh\nexit 1\n")
    (broken / "python3").chmod(0o755)
    env = _env(tmp_path, broken / "python3")
    hook, payload = _payloads(repo)["SessionStart"]
    result, elapsed = _run([str(HOOKS / hook)], payload, env, repo)
    assert elapsed < LIMIT + SLACK
    assert WARNING not in result.stdout + result.stderr


def test_healthy_python3_session_start_is_unchanged(tmp_path):
    repo = _repo(tmp_path)
    env = _env(tmp_path, tmp_path / "empty")
    hook, payload = _payloads(repo)["SessionStart"]
    result, _ = _run([str(HOOKS / hook)], payload, env, repo)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert WARNING not in result.stdout + result.stderr


def _stall_check(env: dict, tmp_path: Path, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f'source "$1"; {script}', "x", str(HOOKS / "mycelium-python.sh")],
        env=env, capture_output=True, text=True, timeout=LIMIT + SLACK + 20, cwd=tmp_path,
    )


def test_stall_check_trusts_the_antigravity_adapter(tmp_path):
    # The Antigravity adapter pins the interpreter and bounds each base hook
    # itself, and a hook that exits 0 there would read as a success.
    log = tmp_path / "launches"
    env = _env(tmp_path, _hanging_python(tmp_path / "hang", log))
    env["MYCELIUM_HOOK_HOST"] = "antigravity-cli"
    res = _stall_check(env, tmp_path, "mycelium_python_stalled && echo stalled || echo fine")
    assert res.stdout.strip() == "fine"
    assert _launches(log) == 0


def test_stall_check_runs_once_per_hook(tmp_path):
    log = tmp_path / "launches"
    env = _env(tmp_path, _hanging_python(tmp_path / "hang", log))
    t0 = time.monotonic()
    res = _stall_check(
        env, tmp_path,
        "mycelium_python_stalled && mycelium_python_stalled && echo stalled; "
        'printf "%s\\n" "$MYCELIUM__PYTHON_STATE"',
    )
    assert time.monotonic() - t0 < LIMIT + SLACK
    assert res.stdout.split() == ["stalled", "stalled"]
    assert _launches(log) == 1
    _assert_no_strays(log)


def test_stall_check_passes_a_responsive_python3(tmp_path):
    env = _env(tmp_path, tmp_path / "empty")
    res = _stall_check(env, tmp_path,
                       'mycelium_python_stalled && echo stalled || echo "fine $MYCELIUM__PYTHON_STATE"')
    assert res.stdout.strip() == "fine ok"


@pytest.mark.parametrize("value", ["0", "-1", "100", "1.5", "x", ""])
def test_stall_check_ignores_invalid_limits(tmp_path, value):
    # Anything but a whole number of seconds from 1 to 99 means the default (10).
    log = tmp_path / "launches"
    env = _env(tmp_path, _hanging_python(tmp_path / "hang", log))
    env["MYCELIUM__PYTHON_START_SECONDS"] = value
    t0 = time.monotonic()
    res = _stall_check(env, tmp_path, "mycelium_python_stalled && echo stalled")
    elapsed = time.monotonic() - t0
    assert res.stdout.strip() == "stalled"
    assert 9 <= elapsed < 10 + SLACK
    _assert_no_strays(log)


def test_active_recall_on_claude_starts_no_extra_python(tmp_path):
    # Claude Code bounds the recall hook with its registration timeout, so the
    # hot path keeps its single interpreter there.
    repo = _repo(tmp_path)
    log = tmp_path / "launches"
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python3").write_text(
        f"#!/bin/sh\necho launch >> '{log}'\nexec {sys.executable!r} \"$@\"\n")
    (shim / "python3").chmod(0o755)
    env = _env(tmp_path, shim / "python3")
    hook, payload = _payloads(repo)["active recall"]
    result, _ = _run([str(HOOKS / hook)], payload, env, repo)
    assert result.returncode == 0, result.stderr
    assert _launches(log) == 1


def _lineage_session(tmp_path: Path, shim_body: str):
    """A session with recorded lineage and a new learning, ready for Stop.

    `shim_body` is the start of a python3 shim that then runs the real one.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".living").mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (repo / ".living" / name).write_text(f"# {name}\n")
    (repo / "analysis.py").write_text("import pandas as pd\npd.read_csv('input.csv')\n")
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python3").write_text(f"#!/bin/sh\n{shim_body}exec {sys.executable!r} \"$@\"\n")
    (shim / "python3").chmod(0o755)
    env = _env(tmp_path, shim / "python3")
    env["MYCELIUM_HOOK_HOST"] = "claude"
    base = {"cwd": str(repo), "session_id": "s1"}
    for hook in ("mycelium-health.sh", "mycelium-data-tracker.sh", "mycelium-post-action.sh"):
        payload = ({**base, "source": "startup", "hook_event_name": "SessionStart"}
                   if hook == "mycelium-health.sh" else
                   {**base, "tool_name": "Bash", "hook_event_name": "PostToolUse",
                    "tool_input": {"command": "python3 analysis.py"},
                    "tool_response": {"exit_code": 0}})
        result, _ = _run([str(HOOKS / hook)], payload, env, repo, timeout=180)
        assert result.returncode == 0, (hook, result.stderr)
    events = repo / ".mycelium" / "run" / "claude" / "s1" / "mycelium-data-events.tmp"
    assert events.read_text().strip()
    with open(repo / ".living" / "learnings.md", "a") as handle:
        handle.write("\n### [2026-12-11] pandas read needs input.csv\nbody\n")
    stop = {**base, "hook_event_name": "Stop", "stop_hook_active": False}
    return repo, env, events, stop


def _consolidated(repo: Path) -> list[Path]:
    return sorted((repo / ".living" / "log").glob("data-lineage/*.json"))


def test_slow_lineage_phase_is_not_bounded_and_consolidates(tmp_path):
    # Stop's own start answered, so the lineage phase it runs starts python3
    # unbounded: an interpreter that is slow there (longer than the limit)
    # just takes longer. Stop neither blocks nor loses the events.
    # -ww: procps on Linux can cut piped ps output to 80 columns, which would
    # drop "lineage-stop" from a long checkout path and skip the slow start;
    # the marker file proves the slow start happened.
    repo, env, events, stop = _lineage_session(
        tmp_path,
        "if [ -n \"$SLOW_LINEAGE\" ] && ps -ww -o command= -p $PPID | grep -q lineage-stop; then\n"
        "  : > \"$SLOW_LINEAGE\"\n"
        f"  /bin/sleep {LIMIT + 2}\n"
        "fi\n",
    )
    slow_start = tmp_path / "slow-lineage-start"
    result, _ = _run([str(HOOKS / "mycelium-stop-check.sh")], stop,
                     {**env, "SLOW_LINEAGE": str(slow_start)}, repo, timeout=180)
    assert slow_start.exists(), "the lineage phase's python3 start was not slowed"
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert "decision" not in out, out
    assert not events.exists()
    assert _consolidated(repo)


def test_python3_slower_than_the_limit_at_stop_loses_nothing(tmp_path):
    # Every start takes longer than the limit, then works. Stop gives up
    # before reading or writing anything, so the raw events wait, and the
    # next Stop with a quicker start consolidates them.
    repo, env, events, stop = _lineage_session(
        tmp_path, f"[ -n \"$SLOW_ALL\" ] && /bin/sleep {LIMIT + 1}\n")
    recorded = events.read_text()
    result, elapsed = _run([str(HOOKS / "mycelium-stop-check.sh")], stop,
                           {**env, "SLOW_ALL": "1"}, repo)
    assert elapsed < LIMIT + SLACK, elapsed
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert events.read_text() == recorded
    assert not _consolidated(repo)
    result, _ = _run([str(HOOKS / "mycelium-stop-check.sh")], stop, env, repo, timeout=180)
    assert result.returncode == 0, result.stderr
    assert "decision" not in json.loads(result.stdout)
    assert not events.exists()
    assert _consolidated(repo)


def test_child_of_a_hook_whose_start_answered_starts_python3_unbounded(tmp_path):
    # An inherited `ok` (a parent hook's start answered) only restores the
    # old, unbounded behaviour.
    repo = _repo(tmp_path)
    slow = tmp_path / "slow"
    slow.mkdir()
    (slow / "python3").write_text(
        f"#!/bin/sh\n/bin/sleep {LIMIT + 1}\nexec {sys.executable!r} \"$@\"\n")
    (slow / "python3").chmod(0o755)
    env = _env(tmp_path, slow / "python3")
    env["MYCELIUM__PYTHON_STATE"] = "ok"
    hook, payload = _payloads(repo)["read tracker"]
    payload = {**payload, "tool_input": {"file_path": str(repo / "a.py")}}
    script = ('source "$1"; INPUT=$2; mycelium_payload_preload INPUT get:cwd; '
              'mycelium_python_stalled && echo stalled; '
              'mycelium__payload_cached get:cwd INPUT && printf "cwd=%s" "$MYCELIUM__PC_OUT"')
    res = subprocess.run(["bash", "-c", script, "x", str(HOOKS / "mycelium-hook-lib.sh"),
                          json.dumps(payload)],
                         env=env, capture_output=True, text=True, timeout=60, cwd=repo)
    assert "stalled" not in res.stdout
    assert res.stdout.strip() == f"cwd={repo}"


def test_preload_cut_short_keeps_nothing_and_the_hook_still_gives_up(tmp_path):
    # A decoder killed part way through its output: nothing it wrote is used
    # (no slot value ending in the stall marker), and the bare start check
    # then finds python3 stalled.
    partial = tmp_path / "partial"
    partial.mkdir()
    (partial / "python3").write_text(
        "#!/bin/bash\n"
        "printf 'env:\\0000\\000utf-8\\000get:cwd\\0000\\000/Users/someone/rep'\n"
        "exec /bin/sleep 30\n"
    )
    (partial / "python3").chmod(0o755)
    env = _env(tmp_path, partial / "python3")
    env["MYCELIUM__PYTHON_START_SECONDS"] = "1"
    script = (
        'source "$1"; INPUT=\'{"cwd": "/tmp"}\'; mycelium_payload_preload INPUT get:cwd; '
        'printf "state=%s\\n" "${MYCELIUM__PYTHON_STATE:-}"; '
        'if mycelium__payload_cached get:cwd INPUT; then printf "cached=%s\\n" "$MYCELIUM__PC_OUT"; fi; '
        'mycelium_python_stalled && echo stalled'
    )
    for shell in SHELLS:
        res = subprocess.run([shell, "-c", f"set -euo pipefail; {script}", "x",
                              str(HOOKS / "mycelium-hook-lib.sh")],
                             env=env, capture_output=True, text=True, timeout=30, cwd=tmp_path)
        lines = res.stdout.split()
        assert lines[0] == "state=", (shell, res.stdout)
        assert not any(line.startswith("cached=") for line in lines), (shell, res.stdout)
        assert lines[-1] == "stalled", (shell, res.stdout)


def test_claude_hook_ignores_an_inherited_stall_verdict(tmp_path):
    # Only the Codex dispatcher hands a verdict to a hook.
    repo = _repo(tmp_path)
    env = _env(tmp_path, tmp_path / "empty")
    env["MYCELIUM__PYTHON_STATE"] = "stalled"
    hook, payload = _payloads(repo)["post-action"]
    result, _ = _run([str(HOOKS / hook)], payload, env, repo)
    assert result.returncode == 0, result.stderr
    assert WARNING not in result.stderr
    assert "MYCELIUM POST-ACTION PROTOCOL" in result.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_decoders_start_no_python3_once_it_stalled(tmp_path, shell):
    # Code that keeps going after the Codex dispatcher's decode stalled (a
    # cleanup that sources the library and reads the session id) must not
    # start python3 again: each decoder fails at once, as when python3 fails.
    log = tmp_path / "launches"
    env = _env(tmp_path, _hanging_python(tmp_path / "hang", log))
    env["MYCELIUM_HOOK_HOST"] = "codex"
    env["MYCELIUM__PYTHON_STATE"] = "stalled"
    script = (
        'set -euo pipefail; source "$1"; INPUT=\'{"session_id": "s1", "cwd": "/tmp"}\'; '
        'mycelium_json_get_optional_string session_id INPUT || echo opt-failed; '
        'mycelium_json_get cwd INPUT || echo get-failed; '
        'mycelium_bash_exit INPUT || echo exit-failed; '
        'mycelium_edit_status INPUT || echo edit-failed; '
        'printf "cwd=[%s]\\n" "$(mycelium_session_start_cwd INPUT)"'
    )
    t0 = time.monotonic()
    res = subprocess.run([shell, "-c", script, "x", str(HOOKS / "mycelium-hook-lib.sh")],
                         env=env, capture_output=True, text=True, timeout=60, cwd=tmp_path)
    assert time.monotonic() - t0 < SLACK
    assert res.stdout.split() == ["opt-failed", "get-failed", "exit-failed", "edit-failed", "cwd=[]"]
    assert _launches(log) == 0
