"""The declared-steps note through the real hooks, on both hosts.

In a repository that chose DVC or Snakemake, a command that writes a file no
declared step lists gets an advisory DECLARED STEPS NOTE when Stop accepts:
never in a block reason, and only once per file at the same content. A file
whose bytes a declared record vouches for gets none, and neither does a
repository that chose no workflow tool. The note never changes Stop's
decision, and nothing about it can fail Stop.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
HOSTS = ["claude", "codex"]
COMMAND = "python3 analysis/fit/scripts/fit.py"
OUTPUT = "analysis/fit/outputs/summary.json"
PREFIX = "DECLARED STEPS NOTE:"


def _repo(tmp_path: Path, *, tool: str | None = "dvc") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name}\n")
    if tool is not None:
        (living / "workflow.json").write_text(json.dumps({"workflow": {"tool": tool}}) + "\n")
    scripts = repo / "analysis" / "fit" / "scripts"
    scripts.mkdir(parents=True)
    (repo / "analysis" / "fit" / "outputs").mkdir()
    (scripts / "fit.py").write_text(
        "import json\n"
        f"open({OUTPUT!r}, 'w').write(json.dumps({{'slope': 2}}) + '\\n')\n")
    old = 1_700_000_000
    os.utime(scripts / "fit.py", (old, old))
    return repo


def _declare_output(repo: Path) -> None:
    """A committed DVC record whose output bytes match what fit.py writes."""
    data = (json.dumps({"slope": 2}) + "\n").encode()
    folder = repo / ".living" / "log" / "declared-steps" / "dvc"
    folder.mkdir(parents=True)
    (folder / "fit.json").write_text(json.dumps({
        "schema": "mycelium.declared_steps.v1", "tool": "dvc", "source": "fit",
        "steps": [{"step_id": "dvc:fit", "tool": "dvc", "step": "fit", "analysis": "fit",
                   "workflow_file": "analysis/fit/dvc.yaml", "inputs": [],
                   "outputs": [{"path": OUTPUT, "sha256": hashlib.sha256(data).hexdigest(),
                                "hash_status": "matches-run"}]}]}))


def _run(host: str, name: str, repo: Path, payload: dict, env_extra=None):
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = host
    env.update(env_extra or {})
    return subprocess.run([str(HOOKS_DIR / name)], cwd=repo, input=json.dumps(payload),
                          text=True, capture_output=True, env=env, check=False, timeout=120)


def _call(host: str, repo: Path, sid: str, call: str) -> None:
    pre = _run(host, "mycelium-io-observer.sh", repo,
               {"cwd": str(repo), "session_id": sid, "hook_event_name": "PreToolUse",
                "tool_name": "Bash", "tool_use_id": call,
                "tool_input": {"command": COMMAND}})
    assert pre.returncode == 0, pre.stderr
    ran = subprocess.run([sys.executable, "analysis/fit/scripts/fit.py"], cwd=repo,
                         capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr
    post = _run(host, "mycelium-data-tracker.sh", repo,
                {"cwd": str(repo), "session_id": sid, "hook_event_name": "PostToolUse",
                 "tool_name": "Bash", "tool_use_id": call,
                 "tool_input": {"command": COMMAND},
                 "tool_response": {"exit_code": 0} if host == "claude" else ""})
    assert post.returncode == 0, post.stderr


def _stop(host, repo, sid, env_extra=None, *, retry=False) -> subprocess.CompletedProcess:
    stop = _run(host, "mycelium-stop-check.sh", repo,
                {"cwd": str(repo), "session_id": sid, "hook_event_name": "Stop",
                 "stop_hook_active": retry}, env_extra)
    assert stop.returncode == 0, stop.stderr
    return stop


def _turn(host: str, repo: Path, sid: str, env_extra=None) -> subprocess.CompletedProcess:
    start = _run(host, "mycelium-health.sh", repo,
                 {"cwd": str(repo), "source": "startup", "session_id": sid,
                  "hook_event_name": "SessionStart"})
    assert start.returncode == 0, start.stderr
    _call(host, repo, sid, "call_1")
    return _stop(host, repo, sid, env_extra)


def _accept(host: str, repo: Path, sid: str, env_extra=None) -> subprocess.CompletedProcess:
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(learnings.read_text() + f"- learned {time.time_ns()}\n")
    return _stop(host, repo, sid, env_extra, retry=True)


def _out(stop: subprocess.CompletedProcess) -> dict:
    return json.loads(stop.stdout) if stop.stdout.strip() else {}


def _silent_helper(tmp_path: Path) -> dict:
    helper = tmp_path / "silent_note.py"
    helper.write_text("")
    return {"MYCELIUM_DECLARED_NOTE_HELPER": str(helper)}


def _without_note(text: str) -> str:
    return "\n".join(p for p in text.splitlines() if p and not p.startswith(PREFIX))


@pytest.mark.parametrize("host", HOSTS)
def test_note_appears_only_when_stop_accepts(tmp_path, host):
    repo = _repo(tmp_path)
    blocked = _turn(host, repo, "s1")
    assert _out(blocked).get("decision") == "block"
    assert PREFIX not in blocked.stdout
    accepted = _accept(host, repo, "s1")
    out = _out(accepted)
    assert out.get("decision") is None
    assert set(out) == {"systemMessage"}
    assert f"{PREFIX} 1 file(s) this session wrote" in out["systemMessage"]
    assert OUTPUT in out["systemMessage"]
    assert not list((repo / ".mycelium").rglob("declared-note.tmp"))


@pytest.mark.parametrize("host", HOSTS)
def test_same_file_at_the_same_content_is_named_once(tmp_path, host):
    repo = _repo(tmp_path)
    _turn(host, repo, "s1")
    assert PREFIX in _accept(host, repo, "s1").stdout
    _call(host, repo, "s1", "call_2")
    _stop(host, repo, "s1")
    assert PREFIX not in _accept(host, repo, "s1").stdout


@pytest.mark.parametrize("host", HOSTS)
def test_declared_output_with_the_same_bytes_gets_no_note(tmp_path, host):
    repo = _repo(tmp_path)
    _declare_output(repo)
    _turn(host, repo, "s1")
    assert PREFIX not in _accept(host, repo, "s1").stdout


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("tool", [None, "none"])
def test_repository_without_a_workflow_tool_gets_no_note(tmp_path, host, tool):
    repo = _repo(tmp_path, tool=tool)
    _turn(host, repo, "s1")
    assert PREFIX not in _accept(host, repo, "s1").stdout


@pytest.mark.parametrize("host", HOSTS)
def test_note_never_changes_the_stop_decision(tmp_path, host):
    noted_repo = _repo(tmp_path / "a")
    silent_repo = _repo(tmp_path / "b")
    silent_env = _silent_helper(tmp_path)
    blocked_noted = _turn(host, noted_repo, "s1")
    blocked_silent = _turn(host, silent_repo, "s1", silent_env)
    assert (blocked_noted.stdout.replace(str(noted_repo), "<repo>")
            == blocked_silent.stdout.replace(str(silent_repo), "<repo>"))
    noted = _accept(host, noted_repo, "s1")
    silent = _accept(host, silent_repo, "s1", silent_env)
    assert PREFIX in noted.stdout and PREFIX not in silent.stdout
    assert _out(noted).get("decision") == _out(silent).get("decision")
    noted_text = _out(noted).get("systemMessage", "")
    silent_text = _out(silent).get("systemMessage", "")
    assert (_without_note(noted_text).replace(str(noted_repo), "<repo>")
            == silent_text.replace(str(silent_repo), "<repo>"))
    assert _out(noted).get("hookSpecificOutput") == _out(silent).get("hookSpecificOutput")


@pytest.mark.parametrize("host", HOSTS)
def test_failing_helper_fails_open(tmp_path, host):
    broken = tmp_path / "broken_note.py"
    broken.write_text("import sys\nprint('garbage {')\nsys.exit(3)\n")
    broken_env = {"MYCELIUM_DECLARED_NOTE_HELPER": str(broken)}
    failed_repo = _repo(tmp_path / "a")
    silent_repo = _repo(tmp_path / "b")
    silent_env = _silent_helper(tmp_path)
    for step in (_turn, _accept):
        failed = step(host, failed_repo, "s1", broken_env)
        silent = step(host, silent_repo, "s1", silent_env)
        assert "garbage" not in failed.stdout and PREFIX not in failed.stdout
        assert (failed.stdout.replace(str(failed_repo), "<repo>")
                == silent.stdout.replace(str(silent_repo), "<repo>"))


@pytest.mark.parametrize("host", HOSTS)
def test_directory_squatting_on_the_note_file_cannot_fail_stop(tmp_path, host):
    repo = _repo(tmp_path)
    _turn(host, repo, "s1")
    for state in {p.parent for p in (repo / ".mycelium").rglob("*.tmp")}:
        (state / "declared-note.tmp").mkdir(exist_ok=True)
    blocked = _stop(host, repo, "s1", retry=True)
    assert "consolidation failed" not in blocked.stdout
    accepted = _accept(host, repo, "s1")
    assert "consolidation failed" not in accepted.stdout
    assert _out(accepted).get("decision") is None


@pytest.mark.parametrize("host", HOSTS)
def test_fifo_at_the_workflow_choice_cannot_stall_stop(tmp_path, host):
    repo = _repo(tmp_path)
    _turn(host, repo, "s1")
    (repo / ".living" / "workflow.json").unlink()
    os.mkfifo(repo / ".living" / "workflow.json")
    started = time.monotonic()
    accepted = _accept(host, repo, "s1")
    assert time.monotonic() - started < 60
    assert _out(accepted).get("decision") is None
    assert PREFIX not in accepted.stdout
