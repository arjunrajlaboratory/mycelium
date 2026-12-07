"""Active recall is off by default until a controlled trial shows it helps.

The repository's choice file (`.living/active-recall.json`) and the
environment (`MYCELIUM_ACTIVE_RECALL`) decide, the same way on every path:

- no file, variable unset: off (and the shell hook starts no Python);
- no file, `MYCELIUM_ACTIVE_RECALL=1`: on;
- `{"active_recall": true}`, variable unset: on;
- `{"active_recall": true}`, `MYCELIUM_ACTIVE_RECALL=0`: off;
- `{"active_recall": false}`, `MYCELIUM_ACTIVE_RECALL=1`: off (the repository's
  recorded opt-out wins).

`install-hooks` records the opt-in when no choice exists; `uninstall-hooks`
records the opt-out. Paths covered: the shell hook, the Python router, the Codex
plugin flow and its Stop advisory check, SessionStart compaction, and
Antigravity PreInvocation.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
from mycelium_locks import LockError  # noqa: E402
from test_active_recall import PLUGIN_ROOT, _make_sample_repo, _run_hook  # noqa: E402
from test_codex_compatibility import _run_plugin_hook  # noqa: E402

pytestmark = pytest.mark.platform

HOOKS_DIR = _SCRIPT_DIR.parent / "hooks"
PROMPT = "Fix quantile_norm_zero_safe bug in analysis/spatial/score_neighborhood.py"
NAN_ERROR = "Traceback (most recent call last):\nValueError: Input contains NaN weights\n"

# (id, choice file: None = absent / True / False, MYCELIUM_ACTIVE_RECALL: None = unset, recall on)
CASES = [
    ("no-file-env-unset", None, None, False),
    ("no-file-env-1", None, "1", True),
    ("file-true-env-unset", True, None, True),
    ("file-true-env-0", True, "0", False),
    ("file-false-env-1", False, "1", False),
]
CASE_IDS = [c[0] for c in CASES]
CASE_ARGS = [c[1:] for c in CASES]


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.delenv("MYCELIUM_ACTIVE_RECALL", raising=False)
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    return _make_sample_repo(tmp_path)


def _choice_path(repo: Path) -> Path:
    return repo / ".living" / "active-recall.json"


def _set_choice(repo: Path, choice: bool | None) -> None:
    if choice is not None:
        _choice_path(repo).write_text(json.dumps({"active_recall": choice}) + "\n", encoding="utf-8")


def _set_env(monkeypatch: pytest.MonkeyPatch, env: str | None) -> None:
    if env is None:
        monkeypatch.delenv("MYCELIUM_ACTIVE_RECALL", raising=False)
    else:
        monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", env)


def _enable_flag(env: str | None) -> bool | None:
    """`_run_hook`'s spelling of the variable: None unset, True `1`, False `0`."""
    return {None: None, "1": True, "0": False}[env]


def _python_shim(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """A python3 on PATH that logs each start, then runs the real one."""
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir(exist_ok=True)
    log = tmp_path / "python-starts.log"
    real = shutil.which("python3")
    assert real
    shim = shim_dir / "python3"
    shim.write_text(f"#!/bin/sh\necho start >> '{log}'\nexec '{real}' \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    return {"PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}"}, log


def _starts(log: Path) -> int:
    return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0


def _prompt_payload(repo: Path, sid: str) -> dict:
    return {"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": str(repo), "prompt": PROMPT}


def _failure_payload(repo: Path, sid: str) -> dict:
    return {"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": str(repo),
            "tool_name": "Bash", "tool_input": {"command": "python3 run_step.py"}, "error": NAN_ERROR}


# --- the shell hook ---------------------------------------------------------------------


@pytest.mark.parametrize(("choice", "env", "on"), CASE_ARGS, ids=CASE_IDS)
@pytest.mark.parametrize(("payload", "lesson"), [(_prompt_payload, "L-1"), (_failure_payload, "L-2")],
                         ids=["prompt", "failure"])
def test_shell_hook(repo: Path, tmp_path: Path, choice, env, on, payload, lesson) -> None:
    _set_choice(repo, choice)
    shim_env, log = _python_shim(tmp_path)
    proc = _run_hook(payload(repo, "s-shell"), repo, env_extra=shim_env, enable_recall=_enable_flag(env))
    assert proc.returncode == 0, proc.stderr
    if on:
        ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        assert lesson in ctx
    else:
        assert proc.stdout == ""
        # Off is decided in bash: no Python start, nothing written.
        assert _starts(log) == 0
        assert not (repo / ".mycelium").exists()


def test_shell_hook_default_off_from_a_subdirectory_starts_no_python(repo: Path, tmp_path: Path) -> None:
    """The walk finds the nearest `.living/` from a nested cwd and decides there."""
    sub = repo / "analysis" / "spatial"
    shim_env, log = _python_shim(tmp_path)
    proc = _run_hook({**_prompt_payload(repo, "s-sub"), "cwd": str(sub)}, sub,
                     env_extra=shim_env, enable_recall=None)
    assert proc.returncode == 0 and proc.stdout == ""
    assert _starts(log) == 0


# --- the Python router --------------------------------------------------------------------


@pytest.mark.parametrize(("choice", "env", "on"), CASE_ARGS, ids=CASE_IDS)
def test_python_router(repo: Path, monkeypatch: pytest.MonkeyPatch, choice, env, on) -> None:
    _set_choice(repo, choice)
    _set_env(monkeypatch, env)
    res = ar.run_active_recall(_prompt_payload(repo, "s-router"))
    if on:
        assert res["status"] == "hit" and "L-1" in res["injected_ids"]
    else:
        assert res["hook_output"] is None
        assert res["status"] in ("disabled", "disabled_by_repo")
        assert not (repo / ".mycelium").exists()
    if env != "0":  # `0` is checked by the callers, before the repository's choice
        assert ar.repo_opted_out(repo) is (not on)


# --- Codex: the plugin flow, and the Stop advisory check -------------------------------


@pytest.mark.parametrize(("choice", "env", "on"), CASE_ARGS, ids=CASE_IDS)
def test_codex_plugin_prompt_and_stop(repo: Path, choice, env, on) -> None:
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _set_choice(repo, choice)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    extra = {} if env is None else {"MYCELIUM_ACTIVE_RECALL": env}
    sid = "codex-default-off"

    def hook(name: str, payload: dict) -> subprocess.CompletedProcess:
        res = _run_plugin_hook(name, repo, {"cwd": str(repo), "session_id": sid, **payload}, extra_env=extra)
        assert res.returncode == 0, res.stderr
        return res

    hook("mycelium-health.sh", {"source": "startup"})
    prompt = hook("mycelium-active-recall.sh", {"hook_event_name": "UserPromptSubmit", "prompt": PROMPT})
    hook("mycelium-stop-check.sh", {"hook_event_name": "Stop"})
    ledger = repo / ".mycelium" / "recall-ledger.json"
    if on:
        assert "L-1" in json.loads(prompt.stdout)["hookSpecificOutput"]["additionalContext"]
        entries = json.loads(ledger.read_text(encoding="utf-8"))["entries"]
        assert [e["times_injected"] for e in entries.values() if e.get("entry_id") == "L-1"] == [1]
    else:
        assert prompt.stdout.strip() == ""
        assert not ledger.exists()
        assert not (repo / ".mycelium" / "sessions").exists()


def _recall_enabled_helper(tmp_path: Path) -> Path:
    """mycelium-stop-check.sh's `_mycelium_ar_recall_enabled`, to call on its own."""
    text = (HOOKS_DIR / "mycelium-stop-check.sh").read_text(encoding="utf-8")
    match = re.search(r"^_mycelium_ar_recall_enabled\(\) \{\n.*?^\}\n", text, re.M | re.S)
    assert match
    lib = tmp_path / "recall-enabled.sh"
    lib.write_text(f"HERE={HOOKS_DIR}\n{match.group(0)}", encoding="utf-8")
    return lib


@pytest.mark.parametrize(("choice", "env", "on"),
                         [c[1:] for c in CASES if c[2] != "0"],
                         ids=[c[0] for c in CASES if c[2] != "0"])
def test_codex_stop_advisory_check(repo: Path, tmp_path: Path, choice, env, on) -> None:
    """Whether a kept Codex Stop advisory may be shown. (`MYCELIUM_ACTIVE_RECALL=0`
    is checked before this helper runs, by `_mycelium_codex_active_recall_stop`.)"""
    _set_choice(repo, choice)
    lib = _recall_enabled_helper(tmp_path)
    shim_env, log = _python_shim(tmp_path)
    run_env = {**os.environ, **shim_env}
    run_env.pop("MYCELIUM_ACTIVE_RECALL", None)
    if env is not None:
        run_env["MYCELIUM_ACTIVE_RECALL"] = env
    res = subprocess.run(
        ["bash", "-c", f'source "{lib}"; _mycelium_ar_recall_enabled "$1" && echo on || echo off', "_",
         str(repo)],
        capture_output=True, text=True, env=run_env, check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == ("on" if on else "off")
    if choice is None:
        assert _starts(log) == 0  # no file: decided without starting Python


# --- SessionStart compaction ----------------------------------------------------------


@pytest.mark.parametrize(("choice", "env", "on"), CASE_ARGS, ids=CASE_IDS)
def test_session_start_compact_reset(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice, env, on
) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    sid = "sess-compact-default"
    # A session that had recall on leaves state behind.
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    assert ar.run_active_recall(_prompt_payload(repo, sid))["status"] == "hit"
    state = repo / ".mycelium" / "sessions" / sid / "active-recall-state.json"
    assert json.loads(state.read_text(encoding="utf-8"))["compactions"] == 0

    _set_choice(repo, choice)
    run_env = {**os.environ, "HOME": str(tmp_path / "home"), "MYCELIUM_HOOK_HOST": "claude"}
    run_env.pop("MYCELIUM_ACTIVE_RECALL", None)
    if env is not None:
        run_env["MYCELIUM_ACTIVE_RECALL"] = env
    health = HOOKS_DIR / "mycelium-health.sh"
    for source in ("startup", "compact"):
        subprocess.run(["bash", str(health)], input=json.dumps({"cwd": str(repo), "source": source,
                                                               "session_id": sid}),
                       env=run_env, capture_output=True, text=True, check=True)
    after = json.loads(state.read_text(encoding="utf-8"))
    assert after["compactions"] == (1 if on else 0)
    assert (after["injected_ids"] == []) is on


# --- Antigravity ------------------------------------------------------------------------


@pytest.mark.parametrize(("choice", "env", "on"), CASE_ARGS, ids=CASE_IDS)
def test_antigravity_pre_invocation(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, choice, env, on
) -> None:
    import antigravity_hooks as ag

    home = tmp_path / "home"
    cid = "33333333-3333-4333-8333-333333333333"
    logs = home / ".gemini" / "antigravity-ide" / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript.jsonl"
    transcript.write_text(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                                      "status": "DONE", "content": PROMPT}) + "\n", encoding="utf-8")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _set_choice(repo, choice)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    _set_env(monkeypatch, env)

    res = ag.dispatch("PreInvocation", {
        "conversationId": cid, "initialNumSteps": 1, "artifactDirectoryPath": str(logs.parents[1]),
        "transcriptPath": str(transcript), "workspacePaths": [str(repo)],
    }, plugin_root=PLUGIN_ROOT)
    msg = "\n".join(step.get("ephemeralMessage", "") for step in res.get("injectSteps", []))
    assert ("MYCELIUM RECALL PILLS" in msg) is on
    assert (repo / ".mycelium" / "sessions" / cid / "active-recall-events.jsonl").exists() is on


# --- install-hooks and uninstall-hooks record the choice -------------------------------


def test_install_hooks_opts_in_and_uninstall_hooks_opts_out(repo: Path, tmp_path: Path) -> None:
    assert not _choice_path(repo).exists()
    assert _run_hook(_prompt_payload(repo, "s-before"), repo, enable_recall=None).stdout == ""

    res = ar.install_hooks(repo)
    assert res["recorded_choice"] == str(_choice_path(repo).resolve())
    assert json.loads(_choice_path(repo).read_text(encoding="utf-8")) == {"active_recall": True}
    assert ar.repo_opted_out(repo) is False
    assert "L-1" in _run_hook(_prompt_payload(repo, "s-on"), repo, enable_recall=None).stdout

    ar.uninstall_hooks(repo)
    assert json.loads(_choice_path(repo).read_text(encoding="utf-8")) == {"active_recall": False}
    shim_env, log = _python_shim(tmp_path)
    off = _run_hook(_prompt_payload(repo, "s-off"), repo, env_extra=shim_env, enable_recall=True)
    assert off.stdout == "" and _starts(log) == 0


def test_install_hooks_rolls_back_the_new_opt_in_when_the_settings_write_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write = ar.atomic_write_text

    def failing_write(path, *args, **kwargs):
        if Path(path).name == "settings.local.json":
            raise OSError("disk full")
        return real_write(path, *args, **kwargs)

    monkeypatch.setattr(ar, "atomic_write_text", failing_write)
    with pytest.raises(OSError):
        ar.install_hooks(repo)
    assert not _choice_path(repo).exists()  # no opt-in recorded for an install that did not happen
    assert not (repo / ".claude" / "settings.local.json").exists()


def test_install_hooks_from_a_subdirectory_refuses_instead_of_leaving_recall_off(repo: Path) -> None:
    # A folder with no .living/ of its own has nowhere to record the opt-in, so
    # registering hooks there would leave recall silently off: refuse, change nothing.
    sub = repo / "analysis"
    sub.mkdir(exist_ok=True)
    with pytest.raises(ValueError, match="No .living/ directory"):
        ar.install_hooks(sub)
    assert not (sub / ".claude").exists()
    assert not (repo / ".living" / "active-recall.json").exists()
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT_DIR / "active_recall.py"), "install-hooks", "--repo-root", str(sub)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 1 and "No .living/ directory" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_install_hooks_publishes_the_opt_in_only_after_the_settings_are_written(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Turning recall on fails closed: while the settings are being validated and
    # written, no opt-in is visible to a concurrent hook.
    seen: list[bool] = []

    def malformed(*_args, **_kwargs):
        seen.append(_choice_path(repo).exists())
        raise ValueError("Unexpected non-object JSON in settings.local.json")

    monkeypatch.setattr(ar, "_register_in_settings", malformed)
    with pytest.raises(ValueError, match="non-object JSON"):
        ar.install_hooks(repo)
    assert seen == [False]
    assert not _choice_path(repo).exists()


def test_install_hooks_with_malformed_settings_records_no_opt_in(repo: Path) -> None:
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        ar.install_hooks(repo)
    assert not _choice_path(repo).exists()
    assert settings.read_text(encoding="utf-8") == "{not json"


def test_shell_fast_path_leaves_a_dot_dot_cwd_to_the_router(repo: Path) -> None:
    # Walked literally, `analysis/sub/../work` reaches analysis/sub/.living (no
    # choice) and would skip; the router normalizes to analysis/work and uses the
    # project's recorded opt-in.
    _set_choice(repo, True)
    (repo / "analysis" / "sub" / ".living").mkdir(parents=True)
    (repo / "analysis" / "work").mkdir(parents=True)
    cwd = f"{repo}/analysis/sub/../work"
    proc = _run_hook({**_prompt_payload(repo, "s-dotdot"), "cwd": cwd}, repo / "analysis" / "work", enable_recall=None)
    assert "L-1" in proc.stdout


@pytest.mark.parametrize("env,on", [(None, False), ("1", True)], ids=["env-unset", "env-1"])
def test_codex_dispatch_of_recall_starts_no_python_when_off(repo: Path, tmp_path: Path, env, on) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    shim_env, log = _python_shim(tmp_path)
    extra = {**shim_env, **({} if env is None else {"MYCELIUM_ACTIVE_RECALL": env})}
    payload = {"cwd": str(repo), "session_id": "codex-off-starts", "hook_event_name": "UserPromptSubmit", "prompt": PROMPT}
    res = _run_plugin_hook("mycelium-active-recall.sh", repo, payload, extra_env=extra)
    assert res.returncode == 0, res.stderr
    if on:
        assert "L-1" in res.stdout and _starts(log) >= 1
    else:
        assert res.stdout.strip() == "" and _starts(log) == 0


def test_install_hooks_puts_the_settings_back_when_the_opt_in_cannot_be_written(repo: Path) -> None:
    settings = repo / ".claude" / "settings.local.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text('{"hooks": {}}\n', encoding="utf-8")
    before = settings.read_bytes()
    living = repo / ".living"
    os.chmod(living, 0o555)
    try:
        if os.access(living, os.W_OK):
            pytest.skip("running with privileges that ignore directory modes")
        with pytest.raises((OSError, LockError)):
            ar.install_hooks(repo)
    finally:
        os.chmod(living, 0o755)
    assert settings.read_bytes() == before
    assert not _choice_path(repo).exists()


def _nested_cwd_payload(repo: Path, other: Path, sid: str) -> dict:
    # A nested "cwd" (here in tool_input) comes before the top-level one.
    return {"hook_event_name": "UserPromptSubmit", "session_id": sid,
            "tool_input": {"cwd": str(other)}, "cwd": str(repo), "prompt": PROMPT}


def test_nested_cwd_does_not_steer_the_shell_fast_path(repo: Path, tmp_path: Path) -> None:
    _set_choice(repo, True)
    other = tmp_path / "other-project"
    (other / ".living").mkdir(parents=True)  # a Mycelium folder that has not opted in
    proc = _run_hook(_nested_cwd_payload(repo, other, "s-nested"), repo, enable_recall=None)
    assert "L-1" in proc.stdout


def test_nested_cwd_does_not_steer_the_codex_dispatcher(repo: Path, tmp_path: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    _set_choice(repo, True)
    other = tmp_path / "not-a-checkout"
    other.mkdir()
    res = _run_plugin_hook("mycelium-active-recall.sh", repo, _nested_cwd_payload(repo, other, "codex-nested"))
    assert res.returncode == 0, res.stderr
    assert "L-1" in res.stdout


def test_install_hooks_puts_the_choice_back_when_the_write_fails_after_replacing_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The opt-in can be visible before the write reports a failure (the
    # directory sync); a failed install must not leave it behind.
    real_record = ar.record_repo_choice

    def replaced_then_failed(repo_root, *, enabled):
        real_record(repo_root, enabled=enabled)
        raise OSError("directory sync failed")

    monkeypatch.setattr(ar, "record_repo_choice", replaced_then_failed)
    with pytest.raises(OSError, match="directory sync"):
        ar.install_hooks(repo)
    assert not _choice_path(repo).exists()
    assert not (repo / ".claude" / "settings.local.json").exists()


def test_a_nested_cwd_alone_is_not_taken_as_the_session_folder(repo: Path, tmp_path: Path) -> None:
    # No top-level cwd: the router falls back to the hook's own directory (the
    # opted-in project), so a lone nested cwd must not steer either fast path.
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    _set_choice(repo, True)
    other = tmp_path / "other-project"
    (other / ".living").mkdir(parents=True)
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s-nested-only",
               "tool_input": {"cwd": str(other)}, "prompt": PROMPT}
    assert "L-1" in _run_hook(payload, repo, enable_recall=None).stdout
    res = _run_plugin_hook("mycelium-active-recall.sh", repo, {**payload, "session_id": "codex-nested-only"})
    assert res.returncode == 0, res.stderr
    assert "L-1" in res.stdout
