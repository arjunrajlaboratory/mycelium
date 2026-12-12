"""Tests for unified --host auto detection and portable Python 3.11+ launchers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import shlex
import signal
import subprocess
import sys
import time
import uuid
import venv

import pytest

import antigravity_hooks as ag

pytestmark = pytest.mark.platform

HOOKS = ag.PLUGIN / "skills/core/hooks"
PYTHON_RESOLVER = HOOKS / "mycelium-python.sh"
PORTABLE_HOOK = HOOKS / "mycelium-antigravity-hook.sh"
PORTABLE_PRE = HOOKS / "mycelium-antigravity-pre-portable.sh"


def _make_workspace(tmp_path: Path) -> Path:
    repo = tmp_path / "project"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n", encoding="utf-8")
    (living / "log").mkdir()
    (living / "log" / "LOG_REGISTRY.md").write_text(
        "# Log Registry\n\n| Session ID | Date | Branch | Duration | Files | Summary | Key Outputs | Tags | Log |\n"
        "|---|---|---|---|---|---|---|---|---|\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return repo


def _native_payload(home: Path, host_key: str, repo: Path, cid: str | None = None, **extra) -> tuple[str, dict]:
    cid = cid or str(uuid.uuid4())
    spec = ag.PROFILES[host_key]
    artifact = home.joinpath(*spec["native_root"], cid)
    logs = artifact / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    transcript = logs / "transcript_full.jsonl"
    transcript.write_text(
        json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Run check"}) + "\n",
        encoding="utf-8",
    )
    payload = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(artifact),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
    }
    payload.update(extra)
    return cid, payload


@pytest.mark.parametrize("host_key", [ag.HOST, ag.APP_HOST, ag.CLI_HOST])
def test_auto_host_resolves_each_supported_surface_and_isolates_state(tmp_path, monkeypatch, host_key):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _make_workspace(tmp_path)
    cid, payload = _native_payload(home, host_key, repo)

    resolved = ag.resolve_host(payload, ag.AUTO_HOST)
    assert resolved == host_key

    result = ag.dispatch("PreInvocation", payload, host=ag.AUTO_HOST)
    assert "injectSteps" in result
    assert (repo / ".mycelium" / host_key / cid / "native-state.json").is_file()
    assert (repo / ".mycelium" / "run" / host_key / f"{cid}-turn-0" / "active-session-log.tmp").is_file()
    for other in set(ag.PROFILES) - {host_key}:
        assert not (repo / ".mycelium" / other).exists()
        assert not (repo / ".mycelium" / "run" / other).exists()
    assert not (repo / ".mycelium" / "auto").exists()
    assert not (repo / ".mycelium" / "run" / "auto").exists()


def test_auto_host_rejects_foreign_symlinked_or_missing_roots(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _make_workspace(tmp_path)
    cid = str(uuid.uuid4())

    foreign = home / ".gemini" / "antigravity-unknown" / "brain" / cid
    (foreign / ".system_generated" / "logs").mkdir(parents=True)
    transcript = foreign / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.write_text('{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT"}\n')
    bad_payload = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(foreign),
        "transcriptPath": str(transcript),
    }
    with pytest.raises(ValueError, match="native root"):
        ag.dispatch("PreInvocation", bad_payload, host=ag.AUTO_HOST)
    assert not (repo / ".mycelium").exists()

    # Symlinked native root must also be refused before any state write.
    real_dir = tmp_path / "real_brain" / cid
    (real_dir / ".system_generated" / "logs").mkdir(parents=True)
    (real_dir / ".system_generated" / "logs" / "transcript_full.jsonl").write_text(
        '{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT"}\n'
    )
    link_parent = home / ".gemini" / "antigravity" / "brain"
    link_parent.mkdir(parents=True)
    link_artifact = link_parent / cid
    link_artifact.symlink_to(real_dir, target_is_directory=True)
    link_payload = {
        "conversationId": cid,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(link_artifact),
        "transcriptPath": str(link_artifact / ".system_generated/logs/transcript_full.jsonl"),
    }
    with pytest.raises(ValueError, match="linked"):
        ag.dispatch("PreInvocation", link_payload, host=ag.AUTO_HOST)
    assert not (repo / ".mycelium").exists()


def test_auto_is_never_a_concrete_host_and_explicit_host_stays_strict(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _make_workspace(tmp_path)
    _, app_payload = _native_payload(home, ag.APP_HOST, repo)

    assert ag.AUTO_HOST not in ag.PROFILES
    with pytest.raises(ValueError):
        ag.profile(ag.AUTO_HOST)
    with pytest.raises(ValueError):
        ag.active_host(ag.AUTO_HOST)
    # Explicit IDE host must still reject an App payload (no fallback to auto).
    with pytest.raises(ValueError, match="Antigravity IDE"):
        ag.dispatch("PreInvocation", app_payload, host=ag.HOST)
    assert not (repo / ".mycelium").exists()


def test_auto_host_enforces_per_surface_tool_allowlists(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _make_workspace(tmp_path)
    cid, ide_start = _native_payload(home, ag.HOST, repo)
    ag.dispatch("PreInvocation", ide_start, host=ag.AUTO_HOST)

    # An IDE conversation receiving an App-only tool name (`write_file`) must not observe it.
    wrong_tool = dict(
        ide_start,
        stepIdx=2,
        toolCall={"name": "write_file", "args": {"Path": str(repo / "a.py"), "Content": "x = 1\n"}},
    )
    assert ag.pre_tool_use(wrong_tool, host=ag.AUTO_HOST) == []

    # A valid IDE tool (`write_to_file`) IS observed under antigravity-ide.
    right_tool = dict(
        ide_start,
        stepIdx=3,
        toolCall={"name": "write_to_file", "args": {"TargetFile": str(repo / "a.py")}},
    )
    observed = ag.pre_tool_use(right_tool, host=ag.AUTO_HOST)
    assert observed == [(repo, f"{cid}-turn-0", "ag-step-3")]


def test_portable_python_resolver_honors_override_and_rejects_invalid(tmp_path):
    # Valid override with a venv preserves the venv symlink spelling.
    selected = tmp_path / "my venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(selected)
    venv_py = selected / "bin" / "python3"
    res = subprocess.run(
        ["/bin/bash", str(PYTHON_RESOLVER)],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(venv_py)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(venv_py)

    # Invalid overrides must fail rather than falling back to another Python.
    old_py = tmp_path / "old_python"
    old_py.write_text("#!/bin/sh\nexit 1\n")
    old_py.chmod(0o755)
    for bad in (str(old_py), "python3", f"{tmp_path}/../bin/python3", str(tmp_path / "missing")):
        bad_res = subprocess.run(
            ["/bin/bash", str(PYTHON_RESOLVER)],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "MYCELIUM_PYTHON": bad},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert bad_res.returncode != 0, bad
        assert bad_res.stdout.strip() == ""


def test_portable_python_resolver_skips_old_and_relative_path_entries(tmp_path):
    # A fake old python3 earlier on PATH must be skipped; a relative PATH entry
    # must never be executed even if it exists in cwd.
    rel_dir = tmp_path / "cwd_trap"
    rel_dir.mkdir()
    marker = tmp_path / "trap_ran"
    trap_py = rel_dir / "python3"
    trap_py.write_text(f"#!/bin/sh\ntouch {marker}\necho /trap/python3\nexit 0\n")
    trap_py.chmod(0o755)

    old_bin = tmp_path / "old_bin"
    old_bin.mkdir()
    old_py = old_bin / "python3"
    old_py.write_text("#!/bin/sh\nexit 1\n")
    old_py.chmod(0o755)

    good_bin = tmp_path / "good_bin"
    good_bin.mkdir()
    good_py = good_bin / "python3.11"
    good_py.write_text(f"#!/bin/sh\nexec {sys.executable!r} \"$@\"\n")
    good_py.chmod(0o755)
    _warm(good_py, "-I", "-S", "-c", "pass")  # timed probe: skip a first-exec scan

    # Use a fixture-only PATH (no /usr/bin) so this test does not depend on
    # whether the runner's system /usr/bin/python3 is >= 3.11 (e.g. Ubuntu CI).
    res = subprocess.run(
        ["/bin/bash", str(PYTHON_RESOLVER)],
        cwd=rel_dir,
        env={"PATH": f".:{old_bin}:{good_bin}", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(Path(sys.executable))
    assert not marker.exists()


def test_portable_wrappers_missing_and_hanging_python_invariants(tmp_path):
    # Missing Python 3.11+: hook fails open cleanly with {}; PreToolUse still allows.
    bad_py = tmp_path / "no_py"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(bad_py)}

    hook_res = subprocess.run(
        ["/bin/bash", str(PORTABLE_HOOK), "PreInvocation"],
        input="{}",
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert hook_res.returncode != 0
    assert json.loads(hook_res.stdout) == {}
    assert "Python 3.11" in hook_res.stderr

    pre_res = subprocess.run(
        ["/bin/bash", str(PORTABLE_PRE)],
        input="{}",
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert pre_res.returncode == 0
    assert pre_res.stdout == '{"decision": "allow"}\n'

    # Hanging Python binary: PreToolUse watchdog must still end within ~3s with allow.
    hang_py = tmp_path / "hang_py"
    hang_py.write_text("#!/bin/sh\nsleep 30\n")
    hang_py.chmod(0o755)
    t0 = time.monotonic()
    hang_res = subprocess.run(
        ["/bin/bash", str(PORTABLE_PRE)],
        input="{}",
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(hang_py)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed = time.monotonic() - t0
    assert hang_res.returncode == 0
    assert hang_res.stdout == '{"decision": "allow"}\n'
    assert elapsed < 5.0


def test_hook_environment_pins_running_interpreter_not_pyenv_shim(tmp_path, monkeypatch):
    # A pyenv-style shim passes the probe from / but fails inside a project
    # holding a .python-version file. hook_environment() must pin child hooks
    # to sys.executable (preserving venv spelling), never retaining the shim.
    shim_dir = tmp_path / "pyenv_shims"
    shim_dir.mkdir()
    mock_shim = shim_dir / "python3"
    mock_shim.write_text(
        f"#!/bin/sh\n"
        f"if [ -e .python-version ]; then echo 'pyenv mismatch' >&2; exit 1; fi\n"
        f"exec {sys.executable!r} \"$@\"\n"
    )
    mock_shim.chmod(0o755)
    _warm(mock_shim, "-I", "-S", "-c", "pass")  # timed probe: skip a first-exec scan

    pkg = tmp_path / "pkg"
    (pkg / "scripts" / "shim").mkdir(parents=True)
    portable_shim = pkg / "scripts" / "shim" / "python3"
    portable_shim.write_text(
        '#!/bin/sh\n'
        'if [ -n "${MYCELIUM_RESOLVED_PYTHON:-}" ] && [ -x "$MYCELIUM_RESOLVED_PYTHON" ]; then\n'
        '  exec "$MYCELIUM_RESOLVED_PYTHON" "$@"\n'
        'fi\n'
        'exec python3 "$@"\n'
    )
    portable_shim.chmod(0o755)

    project = tmp_path / "proj"
    project.mkdir()
    (project / ".python-version").write_text("3.9.0\n")

    # The resolver itself must also return the actual probed interpreter (not
    # the pyenv shim) so callers like antigravity-init.md are not diverted by
    # a project's .python-version file.
    resolved_py = subprocess.check_output(
        ["/bin/bash", str(PYTHON_RESOLVER)],
        cwd=project,
        env={"PATH": str(shim_dir), "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(mock_shim)},
        text=True,
        timeout=10,
    ).strip()
    assert resolved_py == sys.executable
    assert subprocess.run([resolved_py, "--version"], cwd=project, capture_output=True).returncode == 0

    monkeypatch.setenv("MYCELIUM_RESOLVED_PYTHON", str(mock_shim))
    env = ag.hook_environment(ag.APP_HOST, pkg)
    assert env["MYCELIUM_RESOLVED_PYTHON"] == sys.executable
    res = subprocess.run(["python3", "--version"], cwd=project, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_portable_python_resolver_handles_glob_chars_and_spaces_in_path(tmp_path):
    # PATH entries containing spaces or glob characters (*, ?) must not expand.
    good_dir = tmp_path / "my python [1]"
    good_dir.mkdir()
    good_py = good_dir / "python3"
    good_py.write_text(f"#!/bin/sh\nexec {sys.executable!r} \"$@\"\n")
    good_py.chmod(0o755)
    _warm(good_py, "-I", "-S", "-c", "pass")  # timed probe: skip a first-exec scan

    res = subprocess.run(
        ["/bin/bash", str(PYTHON_RESOLVER)],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}/*:{good_dir}", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == sys.executable


# Python discovery is time-bounded: a candidate that hangs (a blocking
# version-manager shim, an interpreter on a stalled mount, the macOS
# /usr/bin/python3 stub) is killed after a per-candidate limit, together with
# anything it started, and discovery as a whole stops at an overall budget.
# These knobs are internal (double underscore); the tests shrink them.
# Two seconds, not one: on a loaded machine (or with an endpoint scanner
# inspecting each new executable) a fresh fake interpreter can take over a
# second just to start.
PROBE_KNOBS = {"MYCELIUM__PYTHON_PROBE_SECONDS": "2", "MYCELIUM__PYTHON_SEARCH_SECONDS": "4"}
RESOLVER_SHELLS = sorted({os.path.realpath(p) for p in ("/bin/bash", shutil.which("bash") or "/bin/bash")})


def _hanging_python(directory: Path, pid_log: Path, name: str = "python3") -> Path:
    """A fake interpreter that never answers, through a child process.

    The child holds the probe's stdout open, so killing only the candidate's
    own PID would still leave the probe waiting on the pipe.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fake = directory / name
    fake.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = --warm ] && exit 0\n"
        "/bin/sleep 30 &\n"
        f"echo \"$$ $!\" >> '{pid_log}'\n"
        "wait\n"
    )
    fake.chmod(0o755)
    _warm(fake, "--warm")
    return fake


def _warm(executable: Path, *args: str) -> None:
    # Run a new executable once before timing it: an endpoint scanner may
    # inspect a file on its first exec, which can take longer than a test limit.
    subprocess.run([str(executable), *args], capture_output=True, timeout=30)


def _good_python(directory: Path, name: str = "python3.11") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    good = directory / name
    good.write_text(f"#!/bin/sh\nexec {sys.executable!r} \"$@\"\n")
    good.chmod(0o755)
    _warm(good, "-I", "-S", "-c", "pass")
    return good


def _logged_pids(pid_log: Path) -> list[int]:
    if not pid_log.exists():
        return []
    return [int(tok) for tok in pid_log.read_text().split()]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie (dead, not yet reaped where PID 1 does not reap) is not running.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def _assert_no_strays(pid_log: Path, grace: float = 2.0) -> None:
    pids = _logged_pids(pid_log)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.05)
    strays = [p for p in pids if _alive(p)]
    for p in strays:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    assert not strays, f"probe left processes running: {strays}"


def _processes_mentioning(text: str) -> list[tuple[int, int, str]]:
    """Live processes (pid, pgid, command) whose command line contains text."""
    # -ww: without it, Linux procps cuts each line to 80 columns when the
    # output is a pipe, so a long tmp_path never appears and nothing is found.
    # Other users' processes may have command lines that are not UTF-8.
    out = subprocess.run(["ps", "-ww", "-A", "-o", "pid=,pgid=,stat=,command="],
                         capture_output=True, text=True, errors="replace").stdout
    found = []
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4 or text not in parts[3] or parts[2].startswith("Z"):
            continue
        pid, pgid = int(parts[0]), int(parts[1])
        if pid != os.getpid():
            found.append((pid, pgid, parts[3]))
    return found


def _reap_processes_mentioning(text: str) -> list[str]:
    """Kill every process whose command line contains text, with its group.

    A probe group can be stopped (SIGTTIN/SIGTTOU), so each group gets
    SIGCONT and then SIGKILL. A process in pytest's own group is killed alone.
    Returns a description of what was found.
    """
    own_pgid = os.getpgid(0)
    found = _processes_mentioning(text)
    for pid, pgid, _ in found:
        for sig in (signal.SIGCONT, signal.SIGKILL):
            try:
                if pgid > 1 and pgid != own_pgid:
                    os.killpg(pgid, sig)
                else:
                    os.kill(pid, sig)
            except OSError:
                pass
    return [f"{pid} (group {pgid}): {command[:160]}" for pid, pgid, command in found]


@pytest.fixture(autouse=True)
def _no_processes_left_in_tmp_path(request):
    """Fail, and clean up, if a test leaves a process that names its tmp_path.

    subprocess.run's timeout kills only the shell it started, so a resolver
    that hangs used to leave its probe group behind, stopped, for hours.
    Processes that end on their own within a few seconds (the PreToolUse
    wrapper's orphaned probe lives up to its limit) are given that time.
    """
    yield
    tmp_path = request.node.funcargs.get("tmp_path")
    if tmp_path is None:
        return
    marker = str(tmp_path)
    deadline = time.monotonic() + 5.0
    while _processes_mentioning(marker) and time.monotonic() < deadline:
        time.sleep(0.1)
    leftovers = _reap_processes_mentioning(marker)
    if leftovers:
        pytest.fail("test left processes running (now killed):\n" + "\n".join(leftovers))


def test_leftover_process_reaper_kills_a_stopped_group(tmp_path):
    # The reaper must reach a stopped process group of its own (as a hung
    # probe leaves one) and never pytest's own group.
    script = tmp_path / "stopped.sh"
    script.write_text("#!/bin/sh\n/bin/sleep 30 &\nkill -STOP 0\nwait\n")
    script.chmod(0o755)
    proc = subprocess.Popen([str(script)], start_new_session=True)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(proc.pid)],
                               capture_output=True, text=True).stdout.strip()
        if state.startswith("T"):
            break
        time.sleep(0.05)
    assert state.startswith("T"), state
    found = _reap_processes_mentioning(str(tmp_path))
    assert any(str(proc.pid) in item for item in found), found
    proc.wait(timeout=5)
    assert not _processes_mentioning(str(tmp_path))


def _run_resolver(shell: str, env: dict, timeout: float = 20) -> tuple[subprocess.CompletedProcess, float]:
    t0 = time.monotonic()
    res = subprocess.run(
        [shell, str(PYTHON_RESOLVER)], env=env, capture_output=True, text=True, timeout=timeout
    )
    return res, time.monotonic() - t0


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_skips_hanging_candidate_within_probe_limit(tmp_path, shell):
    pid_log = tmp_path / "pids"
    hang_dir = tmp_path / "hang_bin"
    _hanging_python(hang_dir, pid_log)
    good_dir = tmp_path / "good_bin"
    _good_python(good_dir)
    env = {"PATH": f"{hang_dir}:{good_dir}", "HOME": str(tmp_path), **PROBE_KNOBS}
    env["MYCELIUM__PYTHON_SEARCH_SECONDS"] = "10"
    res, elapsed = _run_resolver(shell, env)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(Path(sys.executable))
    assert _logged_pids(pid_log), "the hanging candidate was never probed"
    assert elapsed < 6.0, elapsed
    _assert_no_strays(pid_log)


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_fails_within_budget_when_every_candidate_hangs(tmp_path, shell):
    # More hanging candidates than the budget allows: discovery must stop at
    # the budget, never reach the real fallback directories, fail like "not
    # found", and leave nothing running.
    pid_log = tmp_path / "pids"
    dirs = []
    for i in range(6):
        d = tmp_path / f"hang_{i}"
        _hanging_python(d, pid_log)
        dirs.append(str(d))
    env = {"PATH": ":".join(dirs), "HOME": str(tmp_path), **PROBE_KNOBS}
    res, elapsed = _run_resolver(shell, env)
    assert res.returncode != 0
    assert res.stdout == ""
    assert "Python 3.11 or newer is required" in res.stderr
    assert elapsed < 8.0, elapsed
    _assert_no_strays(pid_log)


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_bounds_hanging_override_without_fallback(tmp_path, shell):
    pid_log = tmp_path / "pids"
    hang = _hanging_python(tmp_path / "override_bin", pid_log)
    good_dir = tmp_path / "good_bin"
    _good_python(good_dir, "python3")
    env = {"PATH": str(good_dir), "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(hang), **PROBE_KNOBS}
    res, elapsed = _run_resolver(shell, env)
    assert res.returncode != 0
    assert res.stdout == ""  # never a silent fallback to the valid PATH python
    assert "MYCELIUM_PYTHON" in res.stderr
    assert elapsed < 5.0, elapsed
    _assert_no_strays(pid_log)


def test_portable_python_resolver_default_limits_are_bounded(tmp_path):
    # Without the test knobs a hanging override still fails, within the
    # default per-candidate limit (a few seconds, far below the hosts'
    # 45 s hook timeout).
    pid_log = tmp_path / "pids"
    hang = _hanging_python(tmp_path / "override_bin", pid_log)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(hang)}
    res, elapsed = _run_resolver("/bin/bash", env)
    assert res.returncode != 0
    assert elapsed < 8.0, elapsed
    _assert_no_strays(pid_log)


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5", "999", ""])
def test_portable_python_resolver_ignores_invalid_limit_knobs(tmp_path, value):
    # A malformed knob falls back to the default instead of disabling the bound.
    pid_log = tmp_path / "pids"
    hang = _hanging_python(tmp_path / "override_bin", pid_log)
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "MYCELIUM_PYTHON": str(hang),
        "MYCELIUM__PYTHON_PROBE_SECONDS": value,
        "MYCELIUM__PYTHON_SEARCH_SECONDS": value,
    }
    res, elapsed = _run_resolver("/bin/bash", env)
    assert res.returncode != 0
    assert elapsed < 8.0, elapsed
    _assert_no_strays(pid_log)


def test_portable_hook_falls_back_within_budget_when_every_candidate_hangs(tmp_path):
    # The full hook keeps its fail-open shape ({} and a non-zero exit) and
    # ends within the discovery budget instead of the host's hook timeout.
    pid_log = tmp_path / "pids"
    dirs = []
    for i in range(4):
        d = tmp_path / f"hang_{i}"
        _hanging_python(d, pid_log)
        dirs.append(str(d))
    env = {"PATH": ":".join(dirs), "HOME": str(tmp_path), **PROBE_KNOBS}
    t0 = time.monotonic()
    res = subprocess.run(
        ["/bin/bash", str(PORTABLE_HOOK), "PreInvocation"],
        input="{}", env=env, capture_output=True, text=True, timeout=20,
    )
    elapsed = time.monotonic() - t0
    assert res.returncode != 0
    assert json.loads(res.stdout) == {}
    assert "Python 3.11" in res.stderr
    assert elapsed < 8.0, elapsed
    _assert_no_strays(pid_log)


def test_portable_pre_watchdog_kill_leaves_no_lasting_probe_processes(tmp_path):
    # The PreToolUse wrapper SIGKILLs its worker group at ~1.8 s. A probe
    # running then must not outlive its own limit as an orphan.
    pid_log = tmp_path / "pids"
    hang = _hanging_python(tmp_path / "override_bin", pid_log)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(hang)}
    # Under heavy load the wrapper's fixed 1.8 s watchdog can fire before the
    # probe starts; retry so the test always checks a probe that ran.
    for _ in range(3):
        res = subprocess.run(
            ["/bin/bash", str(PORTABLE_PRE)], input="{}", env=env, capture_output=True, text=True, timeout=10,
        )
        assert res.returncode == 0
        assert res.stdout == '{"decision": "allow"}\n'
        if _logged_pids(pid_log):
            break
    assert len(_logged_pids(pid_log)) >= 2, "the wrapper never started the probe"
    _assert_no_strays(pid_log, grace=5.0)


def _relative_trap(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """A project directory holding an executable that records that it ran."""
    project = tmp_path / "project_dir"
    project.mkdir(exist_ok=True)
    marker = tmp_path / f"{name}_ran"
    trap = project / name
    # A shell builtin writes the marker, so it works with any PATH.
    trap.write_text(f"#!/bin/sh\n: > '{marker}'\nexit 0\n")
    trap.chmod(0o755)
    return project, marker


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_never_runs_a_timer_from_path(tmp_path, shell):
    # The watchdog's timer is a system binary. A `sleep` in a PATH directory
    # (here the project, listed first by absolute path; the probe runs from
    # /, so a relative entry would not reach it) must never run: it would
    # execute project code, and a timer that returns at once would kill a
    # valid pinned interpreter.
    project, marker = _relative_trap(tmp_path, "sleep")
    # A valid interpreter that takes half a second, so a planted timer has
    # time to run (and, returning at once, to kill the probe) before the
    # probe's group is cleaned up.
    good_dir = tmp_path / "good_bin"
    good_dir.mkdir()
    good = good_dir / "python3"
    good.write_text(f"#!/bin/sh\n/bin/sleep 0.5\nexec {sys.executable!r} \"$@\"\n")
    good.chmod(0o755)
    _warm(good, "-I", "-S", "-c", "pass")
    res = subprocess.run(
        [shell, str(PYTHON_RESOLVER)],
        cwd=project,
        env={"PATH": f"{project}:{good.parent}", "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(good)},
        capture_output=True, text=True, timeout=20,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(Path(sys.executable))
    assert not marker.exists()


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_successful_probe_leaves_no_watchdog(tmp_path, shell):
    # A probe that answers at once must not leave its watchdog timer behind.
    # The timer is recognised by an unusual limit, one per shell parameter so
    # parallel runs of this test cannot see each other's; timers already
    # running before this call (another checkout's test) are not ours.
    limit = str(97 - RESOLVER_SHELLS.index(shell))

    def timers() -> set[str]:
        out = subprocess.run(["pgrep", "-f", f"sleep {limit}$"], capture_output=True, text=True).stdout
        return set(out.split())

    before = timers()
    good = _good_python(tmp_path / "good_bin", "python3")
    env = {"PATH": str(good.parent), "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(good),
           "MYCELIUM__PYTHON_PROBE_SECONDS": limit}
    res, _ = _run_resolver(shell, env)
    assert res.returncode == 0, res.stderr
    deadline = time.monotonic() + 2.0
    while (left := timers() - before) and time.monotonic() < deadline:
        time.sleep(0.05)
    for p in left:
        try:
            os.kill(int(p), signal.SIGKILL)
        except OSError:
            pass
    assert not left, f"watchdog timers left running: {left}"


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_works_when_launched_with_signals_ignored(tmp_path, shell):
    # A host may start hooks with SIGTERM (or other signals) ignored, which a
    # non-interactive bash cannot trap again. Cancelling the watchdog must not
    # depend on a trap, or every valid probe would wait out the limit and fail.
    good = _good_python(tmp_path / "good_bin", "python3")
    env = {"PATH": str(good.parent), "HOME": str(tmp_path), "MYCELIUM_PYTHON": str(good),
           "MYCELIUM__PYTHON_PROBE_SECONDS": "5"}

    def ignore_signals():
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
            signal.signal(sig, signal.SIG_IGN)

    t0 = time.monotonic()
    res = subprocess.run(
        [shell, str(PYTHON_RESOLVER)], env=env, capture_output=True, text=True, timeout=20,
        preexec_fn=ignore_signals,
    )
    elapsed = time.monotonic() - t0
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(Path(sys.executable))
    assert elapsed < 3.0, elapsed


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_bounds_candidate_that_stops_its_group(tmp_path, shell):
    # A shim's child that stops the whole probe group by a terminal signal
    # (here sent directly, so no terminal is needed) must not stop the
    # watchdog: the probe still ends at its limit and the next candidate wins.
    stop_dir = tmp_path / "stop_bin"
    stop_dir.mkdir()
    pid_log = tmp_path / "pids"
    stopper = stop_dir / "python3"
    stopper.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = --warm ] && exit 0\n"
        "/bin/sleep 30 &\n"
        f"echo \"$$ $!\" >> '{pid_log}'\n"
        "kill -TTIN 0\n"
        "kill -TTOU 0\n"
        "wait\n"
    )
    stopper.chmod(0o755)
    _warm(stopper, "--warm")
    good = _good_python(tmp_path / "good_bin", "python3.11")
    env = {"PATH": f"{stop_dir}:{good.parent}", "HOME": str(tmp_path), **PROBE_KNOBS,
           "MYCELIUM__PYTHON_SEARCH_SECONDS": "10"}
    res, elapsed = _run_resolver(shell, env)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(Path(sys.executable))
    assert _logged_pids(pid_log), "the stopping candidate was never probed"
    assert elapsed < 6.0, elapsed
    _assert_no_strays(pid_log)


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_timer_cannot_be_stopped_while_it_starts(tmp_path, shell):
    # Bash gives every child it forks the default action for TSTP, TTIN and
    # TTOU, and puts back an ignore set with `trap ''` only just before the
    # exec. A candidate whose stop signal reached the watchdog's timer in that
    # gap stopped it for good, so the probe was never killed (the test above
    # hung this way on the Linux CI job about one run in ten). The gap is
    # normally well under a millisecond, so this test holds the timer's child
    # in it: bash expands PS4 inside the gap, and this PS4 sleeps on the line
    # that starts the timer. The candidate must not start before the timer
    # is safe.
    source = PYTHON_RESOLVER.read_text().splitlines()
    timer_lines = [n for n, line in enumerate(source, 1) if line.strip().startswith('"$timer" "$limit"')]
    assert len(timer_lines) == 1, timer_lines
    held = tmp_path / "timer_held"
    stop_dir = tmp_path / "stop_bin"
    stop_dir.mkdir()
    pid_log = tmp_path / "pids"
    stopper = stop_dir / "python3"
    stopper.write_text(
        "#!/bin/sh\n"
        "[ \"$1\" = --warm ] && exit 0\n"
        "/bin/sleep 30 &\n"
        f"echo \"$$ $!\" >> '{pid_log}'\n"
        "kill -TTIN 0\n"
        "kill -TTOU 0\n"
        "kill -TSTP 0\n"
        "wait\n"
    )
    stopper.chmod(0o755)
    _warm(stopper, "--warm")
    good = _good_python(tmp_path / "good_bin", "python3.11")
    env = {"PATH": f"{stop_dir}:{good.parent}", "HOME": str(tmp_path), **PROBE_KNOBS,
           "MYCELIUM__PYTHON_SEARCH_SECONDS": "10",
           "HOLD_LINE": str(timer_lines[0]), "HOLD_MARK": str(held)}
    # PS4 is set in the script: bash does not take it from the environment
    # when it runs as root.
    script = (
        "PS4='$((_hold = (LINENO == HOLD_LINE)))"
        "$(if ((_hold)); then : > \"$HOLD_MARK\"; /bin/sleep 1; fi)+ '\n"
        "set -x\n"
        "source \"$1\"\n"
        "mycelium_resolve_python\n"
    )
    t0 = time.monotonic()
    res = subprocess.run([shell, "-c", script, "bash", str(PYTHON_RESOLVER)],
                         env=env, capture_output=True, text=True, timeout=20)
    elapsed = time.monotonic() - t0
    assert res.returncode == 0, res.stderr[-2000:]
    assert res.stdout.strip() == str(Path(sys.executable))
    assert held.exists(), "the timer's start line was never traced, so nothing was held"
    assert _logged_pids(pid_log), "the stopping candidate was never probed"
    # One held second for each of the two probes, and the first probe's limit.
    assert elapsed < 9.0, elapsed
    _assert_no_strays(pid_log)


def _bounded_script(tmp_path, body: str) -> Path:
    script = tmp_path / "bounded.sh"
    script.write_text(f"source {shlex.quote(str(PYTHON_RESOLVER))}\n{body}\n")
    return script


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_bounded_runner_waits_for_the_timer_even_with_an_inherited_read_timeout(tmp_path, shell):
    # The command starts only once the timer is past its fork gap, which the
    # runner learns from a read that ends at end of file. TMOUT in the
    # environment gives every `read` a timeout: it must not cut that read
    # short, or the command starts while the timer can still be stopped.
    source = PYTHON_RESOLVER.read_text().splitlines()
    timer_lines = [n for n, line in enumerate(source, 1) if line.strip().startswith('"$timer" "$limit"')]
    assert len(timer_lines) == 1, timer_lines
    held = tmp_path / "timer_held"
    script = tmp_path / "held.sh"
    script.write_text(
        "PS4='$((_hold = (LINENO == HOLD_LINE)))"
        "$(if ((_hold)); then : > \"$HOLD_MARK\"; /bin/sleep 1.5; fi)+ '\n"
        "set -x\n"
        f"source {shlex.quote(str(PYTHON_RESOLVER))}\n"
        "mycelium__run_bounded 1 /bin/sh -c 'echo started; kill -TSTP 0; kill -TTIN 0; /bin/sleep 5' 2>/dev/null\n"
        "echo \"status=$?\"\n"
    )
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TMOUT": "1",
           "HOLD_LINE": str(timer_lines[0]), "HOLD_MARK": str(held)}
    t0 = time.monotonic()
    res = subprocess.run([shell, str(script)], env=env, capture_output=True, text=True, timeout=20)
    elapsed = time.monotonic() - t0
    assert held.exists(), "the timer's start line was never traced, so nothing was held"
    # The command must have run (a handshake that refused it would also give 137).
    assert "started\nstatus=137" in res.stdout, (res.stdout, res.stderr[-2000:])
    # The held 1.5 s plus the 1 s limit; an unbounded command takes 5 s.
    assert elapsed < 4.5, elapsed


ZOMBIE_COUNTER = r"""
import ctypes, os, subprocess, sys, time
# Become the subreaper, so orphans come to this process and stay zombies
# (as under a container's PID 1 that never reaps) instead of being reaped.
if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
    sys.exit("prctl(PR_SET_CHILD_SUBREAPER) failed")
res = subprocess.run(sys.argv[1:], capture_output=True, text=True)
time.sleep(0.5)
me, zombies = str(os.getpid()), []
for name in os.listdir("/proc"):
    if name.isdigit():
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                fields = f.read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if fields[0] == b"Z" and fields[1] == me.encode():
            zombies.append(name)
print(f"rc={res.returncode} out={res.stdout.strip()} zombies={len(zombies)}")
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs PR_SET_CHILD_SUBREAPER")
@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
@pytest.mark.parametrize("options", ["", "shopt -s lastpipe"])
def test_bounded_runner_leaves_no_zombie_when_the_command_finishes(tmp_path, shell, options):
    # A command that finishes in time leaves no zombie, even where PID 1 never
    # reaps: each process is waited for by its parent. With lastpipe on, the
    # pipeline's last part runs in the group's leader itself, and an `exit`
    # there would leave the watcher unwaited.
    script = _bounded_script(
        tmp_path, f"{options}\nmycelium__run_bounded 5 /bin/echo done 2>/dev/null\necho status=$?")
    res = subprocess.run([sys.executable, "-I", "-c", ZOMBIE_COUNTER, shell, str(script)],
                         capture_output=True, text=True, timeout=30)
    assert "rc=0 out=done\nstatus=0 zombies=0" in res.stdout, (res.stdout, res.stderr[-2000:])


@pytest.mark.parametrize("shell", RESOLVER_SHELLS)
def test_portable_python_resolver_bounds_candidate_that_reads_the_terminal(tmp_path, shell):
    # When the hook has a controlling terminal, a candidate in its own
    # (background) process group that reads /dev/tty is stopped by SIGTTIN,
    # and the kernel stops every member of that group. The watchdog must
    # still fire, so the candidate is skipped and the next one chosen.
    import pty
    import select

    tty_dir = tmp_path / "tty_bin"
    tty_dir.mkdir()
    pid_log = tmp_path / "pids"
    reader = tty_dir / "python3"
    reader.write_text(
        f"#!/bin/sh\n[ \"$1\" = --warm ] && exit 0\necho \"$$\" >> '{pid_log}'\nread x < /dev/tty\n"
    )
    reader.chmod(0o755)
    _warm(reader, "--warm")
    good = _good_python(tmp_path / "good_bin", "python3.11")
    env = {"PATH": f"{tty_dir}:{good.parent}", "HOME": str(tmp_path), **PROBE_KNOBS,
           "MYCELIUM__PYTHON_SEARCH_SECONDS": "10"}

    t0 = time.monotonic()
    child, fd = pty.fork()
    if child == 0:  # pragma: no cover - runs in the forked child
        os.execve(shell, [shell, str(PYTHON_RESOLVER)], env)
    output = b""
    status = None
    try:
        # Poll for the child's exit, not for EOF: the pty can report EOF or
        # EIO before the child is reaped.
        while time.monotonic() - t0 < 15:
            ready, _, _ = select.select([fd], [], [], 0.1)
            if ready:
                try:
                    output += os.read(fd, 4096)
                except OSError:
                    pass
            done, raw = os.waitpid(child, os.WNOHANG)
            if done:
                status = raw
                break
    finally:
        elapsed = time.monotonic() - t0
        if status is None:
            try:
                os.killpg(child, signal.SIGKILL)
            except OSError:
                pass
            os.waitpid(child, 0)
        while True:
            ready, _, _ = select.select([fd], [], [], 0)
            if not ready:
                break
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
        os.close(fd)
    assert status is not None and os.WIFEXITED(status), f"resolver hung for {elapsed:.1f}s"
    assert os.WEXITSTATUS(status) == 0, output
    assert str(Path(sys.executable)) in output.decode(errors="replace")
    assert elapsed < 6.0, elapsed
    _assert_no_strays(pid_log)
