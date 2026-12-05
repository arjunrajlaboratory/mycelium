"""A tool call that edits project files and .living/ together updates .living/.

A live Codex turn applied one `apply_patch` that changed a project file and
`.living/conventions.md`. Its PostToolUse saw .living/ changed since the
work cycle began, so it started a new cycle and fingerprinted .living/ after
the patch. Stop then said ".living/ not updated" and listed conventions.md
among the changed files. The call's own .living/ change must count.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
HOST = "codex"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n")
    qc = repo / "analysis" / "qc"
    qc.mkdir(parents=True)
    (qc / "run_qc.py").write_text("print('qc ok')\n")
    (repo / "analysis" / "ANALYSIS_MANIFEST.md").write_text("# Analyses\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _hook(name: str, repo: Path, payload: dict) -> dict:
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = HOST
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _start(repo: Path, sid: str) -> None:
    _hook("mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"})


def _run(repo: Path, sid: str, step: int) -> None:
    command = f"{shlex.quote(sys.executable)} analysis/qc/run_qc.py"
    subprocess.run(command, shell=True, cwd=repo, check=True, capture_output=True)
    _hook("mycelium-post-action.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
           "tool_use_id": f"call-{step}", "tool_input": {"command": command},
           "tool_response": {"exit_code": 0}})


def _patch(repo: Path, sid: str, edits: dict[str, str]) -> None:
    """One apply_patch call appending a line to each named file."""
    lines = ["*** Begin Patch"]
    for rel, added in edits.items():
        path = repo / rel
        path.write_text(path.read_text() + added + "\n")
        lines += [f"*** Update File: {rel}", "@@", f"+{added}"]
    lines.append("*** End Patch")
    _hook("mycelium-activity-tracker.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "apply_patch",
           "tool_input": {"command": "\n".join(lines)}, "tool_response": {"success": True}})


def _stop(repo: Path, sid: str) -> dict:
    return _hook("mycelium-stop-check.sh", repo,
                 {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": False})


COMBINED = {
    "analysis/ANALYSIS_MANIFEST.md": "- qc: active",
    ".living/conventions.md": "- 2026-12-05: compare row counts after every QC rerun.",
}


def test_combined_patch_after_a_run_satisfies_stop(tmp_path):
    repo = _repo(tmp_path)
    sid = "combined-after-run"
    _start(repo, sid)
    _run(repo, sid, 1)
    _patch(repo, sid, COMBINED)
    res = _stop(repo, sid)
    assert res.get("decision") is None, res


def test_combined_patch_that_opens_the_cycle_satisfies_stop(tmp_path):
    repo = _repo(tmp_path)
    sid = "combined-first"
    _start(repo, sid)
    _patch(repo, sid, COMBINED)
    res = _stop(repo, sid)
    assert res.get("decision") is None, res


def test_project_patch_after_a_recorded_cycle_still_needs_an_update(tmp_path):
    """Only the call's own .living/ change counts: a later project-only patch
    starts a new cycle that an earlier update does not satisfy."""
    repo = _repo(tmp_path)
    sid = "later-project-patch"
    _start(repo, sid)
    _run(repo, sid, 1)
    _patch(repo, sid, COMBINED)
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('rows checked')"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res
    assert "run_qc.py" in res["reason"]


def test_index_only_living_touch_does_not_count(tmp_path):
    """A generated .living/ file (INDEX.md) is not a reflection: a patch that
    touches it with project files is still owed one."""
    repo = _repo(tmp_path)
    (repo / ".living" / "INDEX.md").write_text("# Index\n")
    sid = "index-touch"
    _start(repo, sid)
    _run(repo, sid, 1)
    _patch(repo, sid, {".living/conventions.md": "- first update"})
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')", ".living/INDEX.md": "- regenerated"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res

