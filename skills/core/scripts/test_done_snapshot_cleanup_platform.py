"""Platform hook tests for `.done` Pre-snapshot cleanup in mycelium-data-tracker.sh.

Exercises real `/bin/bash` execution of `mycelium-data-tracker.sh` across every
early-exit, crash, strict-capture, normal, and symlink-safety path.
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

SCRIPTS_DIR = Path(__file__).resolve().parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import io_observer as io  # noqa: E402


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n", encoding="utf-8")
    (repo / "data").mkdir()
    (repo / "data" / "in.csv").write_text("a\n1\n", encoding="utf-8")
    (repo / "analysis.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv')\n",
        encoding="utf-8",
    )
    return repo


def _run_hook(
    hook_name: str,
    repo: Path,
    payload: dict,
    *,
    host: str = "claude",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["/bin/bash", str(HOOKS_DIR / hook_name)],
        cwd=repo,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def _start_session(repo: Path, sid: str, *, host: str = "claude") -> None:
    res = _run_hook(
        "mycelium-health.sh",
        repo,
        {
            "cwd": str(repo),
            "source": "startup",
            "session_id": sid,
            "hook_event_name": "SessionStart",
        },
        host=host,
    )
    assert res.returncode == 0, res.stderr


def _pre_snapshot(repo: Path, *, host: str, sid: str, call_id: str) -> tuple[Path, Path]:
    state = repo / ".mycelium"
    state.mkdir(exist_ok=True)
    io.pre(
        state,
        host=host,
        session=sid,
        call_id=call_id,
        tool="Bash",
        repo_root=repo,
        snapshot=True,
    )
    snap = io.snapshot_path(state, host, sid, call_id)
    done = io.done_snapshot_path(snap)
    assert snap.exists()
    return snap, done


def _bash_payload(repo: Path, sid: str, call_id: str, command: str) -> dict:
    return {
        "cwd": str(repo),
        "session_id": sid,
        "tool_use_id": call_id,
        "tool_name": "Bash",
        "hook_event_name": "PostToolUse",
        "tool_input": {"command": command},
        "tool_response": {"exit_code": 0},
    }


def _read_ndjson(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_crashing_helper(tmp_path: Path, exit_code: int = 70) -> Path:
    helper = tmp_path / "crashing_helper.py"
    helper.write_text(
        "import sys\n"
        "sys.stderr.write('synthetic helper failure\\n')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    return helper


def test_owned_extractor_crash_records_skip_and_deletes_done(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-owned-crash", "c-owned-crash"
    _start_session(repo, sid)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)
    crashing = _write_crashing_helper(tmp_path, 70)

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(crashing)},
    )
    assert res.returncode == 0, res.stderr
    events = _read_ndjson(repo / ".mycelium" / "run" / "claude" / sid / "mycelium-data-events.tmp")
    assert any(e.get("kind") == "skip" and e.get("skip_reason") == "extractor-failed" for e in events)
    assert not snap.exists()
    assert not done.exists()


def test_owned_extractor_missing_records_skip_and_deletes_done(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-owned-missing", "c-owned-missing"
    _start_session(repo, sid)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(tmp_path / "nonexistent_extractor.py")},
    )
    assert res.returncode == 0, res.stderr
    events = _read_ndjson(repo / ".mycelium" / "run" / "claude" / sid / "mycelium-data-events.tmp")
    assert any(e.get("kind") == "skip" and e.get("skip_reason") == "extractor-missing" for e in events)
    assert not snap.exists()
    assert not done.exists()


def test_unowned_detector_crash_records_skip_and_deletes_done(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-unowned-crash", "c-unowned-crash"
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)
    crashing = _write_crashing_helper(tmp_path, 70)

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(crashing)},
    )
    assert res.returncode == 0, res.stderr
    skips = _read_ndjson(repo / ".mycelium" / "lineage-skips-unowned.ndjson")
    assert any(s.get("kind") == "skip" and s.get("skip_reason") == "detector-failed" for s in skips)
    assert not snap.exists()
    assert not done.exists()


def test_unowned_helper_missing_records_skip_and_deletes_done(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-unowned-missing", "c-unowned-missing"
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(tmp_path / "missing_helper.py")},
    )
    assert res.returncode == 0, res.stderr
    skips = _read_ndjson(repo / ".mycelium" / "lineage-skips-unowned.ndjson")
    assert any(s.get("kind") == "skip" and s.get("skip_reason") == "extractor-missing" for s in skips)
    assert not snap.exists()
    assert not done.exists()


def test_unowned_reopen_refused_and_lock_busy_deletes_done(tmp_path: Path) -> None:
    # 1. Reopen refused (corrupt active marker under run_dir -> no-transaction skip).
    repo1 = _init_repo(tmp_path / "case_reopen")
    sid1, call1 = "s-reopen-refused", "c-reopen-refused"
    run_dir1 = repo1 / ".mycelium" / "run" / "claude" / sid1
    run_dir1.mkdir(parents=True)
    (run_dir1 / "active-session-log.tmp").write_bytes(b"not a marker\n")
    snap1, done1 = _pre_snapshot(repo1, host="claude", sid=sid1, call_id=call1)

    res1 = _run_hook(
        "mycelium-data-tracker.sh",
        repo1,
        _bash_payload(repo1, sid1, call1, "python3 analysis.py"),
    )
    assert res1.returncode == 0, res1.stderr
    skips = _read_ndjson(repo1 / ".mycelium" / "lineage-skips-unowned.ndjson")
    assert any(s.get("skip_reason") == "no-transaction" for s in skips)
    assert not snap1.exists()
    assert not done1.exists()

    # 2. Lock-busy early exit (MYCELIUM_POST_TOOL_UNRECORDED == 1).
    repo2 = _init_repo(tmp_path / "case_lock")
    sid2, call2 = "s-lock-busy", "c-lock-busy"
    _start_session(repo2, sid2)
    run_dir2 = repo2 / ".mycelium" / "run" / "claude" / sid2
    lock_dir = run_dir2 / "mycelium-session.lock"
    lock_dir.mkdir(parents=True)
    (lock_dir / "owner").write_text(f"{os.getpid()}\n", encoding="utf-8")
    snap2, done2 = _pre_snapshot(repo2, host="claude", sid=sid2, call_id=call2)

    res2 = _run_hook(
        "mycelium-data-tracker.sh",
        repo2,
        _bash_payload(repo2, sid2, call2, "python3 analysis.py"),
        extra_env={"MYCELIUM_SESSION_LOCK_MAX_ATTEMPTS": "2"},
    )
    assert res2.returncode == 0, res2.stderr
    unrecorded = _read_ndjson(run_dir2 / "mycelium-unrecorded-events.tmp")
    assert unrecorded, "expected lock-busy unrecorded event"
    assert not snap2.exists()
    assert not done2.exists()


def test_strict_capture_crash_and_missing_preserve_exit_70_and_delete_done(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid = "s-strict"
    host = "antigravity-cli"
    _start_session(repo, sid, host=host)
    crashing = _write_crashing_helper(tmp_path, 70)

    # 1. Crashing extractor under strict capture.
    snap1, done1 = _pre_snapshot(repo, host=host, sid=sid, call_id="c-strict-crash")
    res1 = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, "c-strict-crash", "python3 analysis.py"),
        host=host,
        extra_env={
            "MYCELIUM_STRICT_CAPTURE": "1",
            "MYCELIUM_DATA_HELPER": str(crashing),
        },
    )
    assert res1.returncode == 70, res1.stderr
    assert "Mycelium data capture failed: extractor exited 70" in res1.stderr
    assert not snap1.exists()
    assert not done1.exists()

    # 2. Missing extractor under strict capture.
    snap2, done2 = _pre_snapshot(repo, host=host, sid=sid, call_id="c-strict-missing")
    res2 = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, "c-strict-missing", "python3 analysis.py"),
        host=host,
        extra_env={
            "MYCELIUM_STRICT_CAPTURE": "1",
            "MYCELIUM_DATA_HELPER": str(tmp_path / "missing_strict.py"),
        },
    )
    assert res2.returncode == 70, res2.stderr
    assert "Mycelium data capture failed: extractor not found" in res2.stderr
    assert not snap2.exists()
    assert not done2.exists()


def test_normal_owned_analysis_proves_inputs_and_deletes_done(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-normal", "c-normal"
    _start_session(repo, sid)
    # Wait past racy timestamp granularity so pre_run_proven can succeed.
    time.sleep(0.05)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
    )
    assert res.returncode == 0, res.stderr
    events = _read_ndjson(repo / ".mycelium" / "run" / "claude" / sid / "mycelium-data-events.tmp")
    assert len(events) == 1
    inputs = events[0].get("inputs") or []
    assert len(inputs) == 1
    assert inputs[0].get("pre_run_proven") is True
    assert not snap.exists()
    assert not done.exists()


def test_symlinked_done_or_io_pre_fails_closed_without_unlinking_target(tmp_path: Path) -> None:
    """Plant symlinks *after* mycelium__checked_shared_state_dir and io_observer post
    succeed (inside the failing helper), so OBS_POST_RAN=1 and the EXIT trap
    actually executes `_mycelium_cleanup_retired_done_snapshot` against the symlinks."""
    # 1. Symlinked `.done` file pointing outside `.mycelium/io/pre`.
    repo1 = _init_repo(tmp_path / "sym_file")
    sid1, call1 = "s-sym-file", "c-sym-file"
    _start_session(repo1, sid1)
    _snap1, done1 = _pre_snapshot(repo1, host="claude", sid=sid1, call_id=call1)
    victim1 = tmp_path / "victim1.done"
    victim1.write_bytes(b"precious-target")
    marker1 = tmp_path / "helper1.ran"
    swap_file_helper = tmp_path / "swap_file_helper.py"
    swap_file_helper.write_text(
        "import os, pathlib, sys\n"
        f"done = pathlib.Path({str(done1)!r})\n"
        "assert done.exists(), 'expected real .done before swap'\n"
        "done.unlink()\n"
        f"os.symlink({str(victim1)!r}, done)\n"
        f"pathlib.Path({str(marker1)!r}).write_text('ran')\n"
        "sys.exit(70)\n",
        encoding="utf-8",
    )

    res1 = _run_hook(
        "mycelium-data-tracker.sh",
        repo1,
        _bash_payload(repo1, sid1, call1, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(swap_file_helper)},
    )
    assert res1.returncode == 0, res1.stderr
    assert marker1.exists(), "helper must have run so EXIT trap exercised cleanup"
    assert done1.is_symlink()
    assert victim1.exists()

    # 2. Symlinked `io/pre` directory pointing outside `.mycelium/io/pre`.
    repo2 = _init_repo(tmp_path / "sym_dir")
    sid2, call2 = "s-sym-dir", "c-sym-dir"
    _start_session(repo2, sid2)
    _snap2, done2 = _pre_snapshot(repo2, host="claude", sid=sid2, call_id=call2)
    state2 = repo2 / ".mycelium"
    outside_pre = tmp_path / "outside_pre"
    victim2 = outside_pre / "claude" / sid2 / f"{call2}.done"
    victim2.parent.mkdir(parents=True, exist_ok=True)
    victim2.write_bytes(b"precious-dir-target")
    marker2 = tmp_path / "helper2.ran"
    swap_dir_helper = tmp_path / "swap_dir_helper.py"
    swap_dir_helper.write_text(
        "import os, pathlib, shutil, sys\n"
        f"pre_dir = pathlib.Path({str(state2 / 'io' / 'pre')!r})\n"
        f"assert pathlib.Path({str(done2)!r}).exists(), 'expected real .done before swap'\n"
        "shutil.rmtree(pre_dir)\n"
        f"os.symlink({str(outside_pre)!r}, pre_dir)\n"
        f"pathlib.Path({str(marker2)!r}).write_text('ran')\n"
        "sys.exit(70)\n",
        encoding="utf-8",
    )

    res2 = _run_hook(
        "mycelium-data-tracker.sh",
        repo2,
        _bash_payload(repo2, sid2, call2, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(swap_dir_helper)},
    )
    assert res2.returncode == 0, res2.stderr
    assert marker2.exists(), "helper must have run so EXIT trap exercised cleanup"
    assert (state2 / "io" / "pre").is_symlink()
    assert victim2.exists()


def test_sigterm_during_extractor_cleans_done_and_releases_lock(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-sigterm", "c-sigterm"
    _start_session(repo, sid)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)
    ready = tmp_path / "helper.ready"
    slow_helper = tmp_path / "slow_helper.py"
    slow_helper.write_text(
        "import pathlib, time\n"
        f"pathlib.Path({str(ready)!r}).write_text('ready')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = "claude"
    env["MYCELIUM_DATA_HELPER"] = str(slow_helper)
    proc = subprocess.Popen(
        ["/bin/bash", str(HOOKS_DIR / "mycelium-data-tracker.sh")],
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(_bash_payload(repo, sid, call_id, "python3 analysis.py")))
        proc.stdin.close()

        deadline = time.monotonic() + 10.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists(), "slow helper never started"
        assert done.exists(), "expected .done snapshot while helper is running"

        # Signal the hook's process group (as hosts do on hook timeout/cancel),
        # so the foreground child exits and bash executes its TERM -> EXIT traps.
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    assert proc.returncode == 143
    assert not snap.exists()
    assert not done.exists()
    assert not (repo / ".mycelium" / "run" / "claude" / sid / "mycelium-session.lock").exists()


def test_normal_paths_spawn_zero_extra_cleanup_python(tmp_path: Path) -> None:
    """On normal CHECK_STATUS==1 and EXTRACTOR_STATUS==0 paths, OBS_DONE_CONSUMED=1
    so zero extra `python3 -I` cleanup process is spawned; on crash, one is."""
    real_py3 = shutil.which("python3")
    assert real_py3 is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    invocations_log = tmp_path / "py_calls.log"
    wrapper = bin_dir / "python3"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{invocations_log}"\n'
        f'exec "{real_py3}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    wrapped_env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    # 1. Normal owned analysis (EXTRACTOR_STATUS == 0): zero `-I` cleanup spawns.
    repo1 = _init_repo(tmp_path / "owned")
    sid1, call1 = "s-hot-owned", "c-hot-owned"
    _start_session(repo1, sid1)
    _snap1, done1 = _pre_snapshot(repo1, host="claude", sid=sid1, call_id=call1)
    invocations_log.write_text("", encoding="utf-8")
    res1 = _run_hook(
        "mycelium-data-tracker.sh",
        repo1,
        _bash_payload(repo1, sid1, call1, "python3 analysis.py"),
        extra_env=wrapped_env,
    )
    assert res1.returncode == 0, res1.stderr
    assert not done1.exists()
    calls1 = invocations_log.read_text(encoding="utf-8").splitlines()
    assert not any(c.startswith("-I -c") for c in calls1), calls1

    # 2. Normal unowned non-analysis (CHECK_STATUS == 1): zero `-I` cleanup spawns.
    repo2 = _init_repo(tmp_path / "unowned")
    sid2, call2 = "s-hot-unowned", "c-hot-unowned"
    _snap2, done2 = _pre_snapshot(repo2, host="claude", sid=sid2, call_id=call2)
    invocations_log.write_text("", encoding="utf-8")
    res2 = _run_hook(
        "mycelium-data-tracker.sh",
        repo2,
        _bash_payload(repo2, sid2, call2, "git status"),
        extra_env=wrapped_env,
    )
    assert res2.returncode == 0, res2.stderr
    assert not done2.exists()
    calls2 = invocations_log.read_text(encoding="utf-8").splitlines()
    assert not any(c.startswith("-I -c") for c in calls2), calls2

    # 3. Crashing helper (EXTRACTOR_STATUS == 70): cleanup `-I` spawn DOES run.
    crashing = _write_crashing_helper(tmp_path, 70)
    _snap3, done3 = _pre_snapshot(repo1, host="claude", sid=sid1, call_id="c-crash-count")
    invocations_log.write_text("", encoding="utf-8")
    res3 = _run_hook(
        "mycelium-data-tracker.sh",
        repo1,
        _bash_payload(repo1, sid1, "c-crash-count", "python3 analysis.py"),
        extra_env={**wrapped_env, "MYCELIUM_DATA_HELPER": str(crashing)},
    )
    assert res3.returncode == 0, res3.stderr
    assert not done3.exists()
    calls3 = invocations_log.read_text(encoding="utf-8").splitlines()
    assert sum(1 for c in calls3 if c.startswith("-I -c")) == 1, calls3


def test_unowned_non_analysis_discards_done_cleanly(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sid, call_id = "s-non-analysis", "c-non-analysis"
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "git status"),
    )
    assert res.returncode == 0, res.stderr
    assert not snap.exists()
    assert not done.exists()


def test_observer_failure_after_rename_still_cleans_done(tmp_path: Path) -> None:
    """If io_observer post fails after renaming .snap -> .done, OBS_SUMMARY lacks
    pre_snapshot, so the extractor cannot unlink it; the tracker's EXIT trap must."""
    repo = _init_repo(tmp_path)
    sid, call_id = "s-obs-fail", "c-obs-fail"
    _start_session(repo, sid)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)

    failing_observer = tmp_path / "failing_observer.py"
    failing_observer.write_text(
        "import os, sys\n"
        f"os.replace({str(snap)!r}, {str(done)!r})\n"
        "sys.exit(70)\n",
        encoding="utf-8",
    )

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_IO_OBSERVER": str(failing_observer)},
    )
    assert res.returncode == 0, res.stderr
    assert not snap.exists()
    assert not done.exists()


def test_sigterm_during_cleanup_does_not_strand_session_lock(tmp_path: Path) -> None:
    """A SIGTERM arriving while fallback `.done` cleanup is running must not strand
    the session lock (lock is released before cleanup and re-entrant signals are ignored)."""
    repo = _init_repo(tmp_path)
    sid, call_id = "s-term-cleanup", "c-term-cleanup"
    _start_session(repo, sid)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)
    crashing = _write_crashing_helper(tmp_path, 70)

    real_py3 = shutil.which("python3")
    assert real_py3 is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cleanup_ready = tmp_path / "cleanup.ready"
    wrapper = bin_dir / "python3"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-I" ] && [ "$2" = "-c" ]; then\n'
        f'  printf "ready\\n" > "{cleanup_ready}"\n'
        "  sleep 1\n"
        "fi\n"
        f'exec "{real_py3}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = "claude"
    env["MYCELIUM_DATA_HELPER"] = str(crashing)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    proc = subprocess.Popen(
        ["/bin/bash", str(HOOKS_DIR / "mycelium-data-tracker.sh")],
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    lock_dir = repo / ".mycelium" / "run" / "claude" / sid / "mycelium-session.lock"
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(_bash_payload(repo, sid, call_id, "python3 analysis.py")))
        proc.stdin.close()

        deadline = time.monotonic() + 10.0
        while not cleanup_ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert cleanup_ready.exists(), "fallback cleanup python3 -I never started"
        # Session lock must ALREADY be released before fallback cleanup runs.
        assert not lock_dir.exists(), "session lock was still held during fallback cleanup"

        # Deliver SIGTERM to the bash hook process while cleanup is in flight.
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    assert not lock_dir.exists(), "session lock was stranded after SIGTERM during cleanup"
    assert not snap.exists()
    assert not done.exists()


@pytest.mark.parametrize("case", ["empty_json", "stray_line", "hashed_call_empty_json"])
def test_observer_malformed_or_multiline_output_after_rename_still_cleans_done(
    tmp_path: Path, case: str
) -> None:
    """When io_observer post exits 0 after renaming .snap -> .done but prints `{}`
    or extra lines before JSON, the extractor cannot unlink `.done`; the tracker must."""
    repo = _init_repo(tmp_path / case)
    sid = f"s-{case}"
    call_id = "call:with:colons" if case == "hashed_call_empty_json" else f"c-{case}"
    _start_session(repo, sid)
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)
    state = repo / ".mycelium"

    if case in ("empty_json", "hashed_call_empty_json"):
        payload_print = "print('{}')\n"
    else:
        valid_summary = json.dumps(
            {
                "observation_id": f"claude:{call_id}",
                "host_session_id": sid,
                "status": "no-known-overlap",
                "changed": False,
                "pre_snapshot": str(done),
                "state_dir": str(state),
            }
        )
        payload_print = f"print('stray observer notice')\nprint({valid_summary!r})\n"

    quirky_observer = tmp_path / f"observer_{case}.py"
    quirky_observer.write_text(
        "import os, sys\n"
        f"os.replace({str(snap)!r}, {str(done)!r})\n"
        f"{payload_print}"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_IO_OBSERVER": str(quirky_observer)},
    )
    assert res.returncode == 0, res.stderr
    assert not snap.exists()
    assert not done.exists()


def test_unowned_extractor_import_crash_exit_1_still_cleans_done(tmp_path: Path) -> None:
    """If `$HELPER` fails at module import/startup during `--check-execution`, Python
    exits 1 before `_main_guarded()` runs; the tracker must still clean up `.done`."""
    repo = _init_repo(tmp_path)
    sid, call_id = "s-import-crash", "c-import-crash"
    snap, done = _pre_snapshot(repo, host="claude", sid=sid, call_id=call_id)

    broken_helper = tmp_path / "broken_import_helper.py"
    broken_helper.write_text(
        "import nonexistent_mycelium_module_xyz\n",
        encoding="utf-8",
    )

    res = _run_hook(
        "mycelium-data-tracker.sh",
        repo,
        _bash_payload(repo, sid, call_id, "python3 analysis.py"),
        extra_env={"MYCELIUM_DATA_HELPER": str(broken_helper)},
    )
    assert res.returncode == 0, res.stderr
    assert not snap.exists()
    assert not done.exists()
