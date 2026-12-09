"""Tests for unified --host auto detection and portable Python 3.11+ launchers."""
from __future__ import annotations

import json
import os
from pathlib import Path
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
