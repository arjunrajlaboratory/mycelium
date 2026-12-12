"""A tool call that edits project files and .living/ together updates .living/.

A live Codex turn applied one `apply_patch` that changed a project file and
`.living/conventions.md`. Its PostToolUse saw .living/ changed since the
work cycle began, so it started a new cycle and fingerprinted .living/ after
the patch. Stop then said ".living/ not updated" and listed conventions.md
among the changed files. The call's own .living/ change must count.

It counts only for that call's own edits, and only when the notes are ones
Stop reads (the root's .living/, or a subproject's on the session's path):
another project's notes are no reflection, and a later project-only edit
needs a new one.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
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
    _backdate_notes(repo)
    return repo.resolve()


def _backdate_notes(repo: Path) -> None:
    """Age every notes file by an hour. A cycle with no fingerprint can fall
    back to whole-second mtimes, and notes written in the session's first
    second would then read as an update made during the session."""
    old = time.time() - 3600
    for path in repo.rglob(".living/*"):
        os.utime(path, (old, old))


def _projects(repo: Path) -> tuple[Path, Path]:
    """Two subprojects with their own notes: ``sub`` (the session's) and ``other``."""
    folders = (repo / "sub", repo / "other")
    for folder in folders:
        living = folder / ".living"
        living.mkdir(parents=True)
        for name in ("learnings.md", "decisions.md", "conventions.md"):
            (living / name).write_text(f"# {name.split('.')[0].title()}\n")
        (folder / "work.py").write_text("x = 0\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "projects"], check=True)
    _backdate_notes(repo)
    return folders


def _hook(name: str, repo: Path, payload: dict, cwd: Path | None = None) -> dict:
    """Run a hook as the Codex dispatcher does: from the repository root, with
    the session's folder (``cwd``, by default the root) in the payload."""
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = HOST
    env.pop("CLAUDE_PROJECT_DIR", None)
    res = subprocess.run([str(HOOKS_DIR / name)], cwd=repo,
                         input=json.dumps({"cwd": str(cwd or repo), **payload}),
                         text=True, capture_output=True, env=env, check=False, timeout=120)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout) if res.stdout.strip() else {}


def _start(repo: Path, sid: str, cwd: Path | None = None) -> None:
    _hook("mycelium-health.sh", repo,
          {"source": "startup", "session_id": sid, "hook_event_name": "SessionStart"}, cwd)


def _run(repo: Path, sid: str, step: int, cwd: Path | None = None,
         script: str = "analysis/qc/run_qc.py") -> None:
    command = f"{shlex.quote(sys.executable)} {script}"
    subprocess.run(command, shell=True, cwd=cwd or repo, check=True, capture_output=True)
    _hook("mycelium-post-action.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Bash",
           "tool_use_id": f"call-{step}", "tool_input": {"command": command},
           "tool_response": {"exit_code": 0}}, cwd)


def _patch(repo: Path, sid: str, edits: dict[str, str], cwd: Path | None = None) -> None:
    """One apply_patch call appending a line to each named file. Paths are
    relative to the session's folder, as Codex writes them."""
    lines = ["*** Begin Patch"]
    for rel, added in edits.items():
        path = (cwd or repo) / rel
        path.write_text(path.read_text() + added + "\n")
        lines += [f"*** Update File: {rel}", "@@", f"+{added}"]
    lines.append("*** End Patch")
    _hook("mycelium-activity-tracker.sh", repo,
          {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "apply_patch",
           "tool_input": {"command": "\n".join(lines)}, "tool_response": {"success": True}},
          cwd)


def _stop(repo: Path, sid: str, cwd: Path | None = None) -> dict:
    return _hook("mycelium-stop-check.sh", repo,
                 {"session_id": sid, "hook_event_name": "Stop", "stop_hook_active": False},
                 cwd)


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


def test_project_patch_after_a_combined_patch_opened_the_cycle_needs_an_update(tmp_path):
    """A combined patch with no open cycle opens one without a fingerprint;
    the next project-only patch still needs its own reflection."""
    repo = _repo(tmp_path)
    sid = "combined-first-then-code"
    _start(repo, sid)
    _patch(repo, sid, COMBINED)
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('rows checked')"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res
    assert "run_qc.py" in res["reason"]


# --- Notes folders: only the ones Stop reads count -------------------------


def test_another_projects_notes_do_not_stand_in_after_a_recorded_cycle(tmp_path):
    """A patch that edits code and notes Stop never reads (another subproject's
    .living/) is not its own reflection. After a documented cycle it must start
    a new one, not keep the old baseline and borrow the earlier update."""
    repo = _repo(tmp_path)
    _projects(repo)
    sid = "sibling-notes"
    _start(repo, sid)
    _run(repo, sid, 1)
    _patch(repo, sid, {".living/learnings.md": "- 2026-12-05: QC row counts match."})
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')",
                       "other/.living/learnings.md": "- an unrelated project's note"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res
    assert "run_qc.py" in res["reason"]


def test_another_projects_notes_do_not_satisfy_a_new_cycle(tmp_path):
    repo = _repo(tmp_path)
    _projects(repo)
    sid = "sibling-notes-first"
    _start(repo, sid)
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')",
                       "other/.living/learnings.md": "- an unrelated project's note"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res


def test_subproject_combined_patch_satisfies_stop(tmp_path):
    """The session's own subproject notes are in Stop's scope: a patch that
    edits that project's code and its .living/ is its own reflection."""
    repo = _repo(tmp_path)
    sub, _ = _projects(repo)
    sid = "sub-combined"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1",
                       ".living/learnings.md": "- 2026-12-05: x starts at 1."}, sub)
    res = _stop(repo, sid, sub)
    assert res.get("decision") is None, res


def test_combined_patch_in_a_subproject_named_with_a_backslash_satisfies_stop(tmp_path):
    """The tracker passes paths line-encoded; on-disk checks need the real name."""
    repo = _repo(tmp_path)
    lab = repo / "lab\\group"
    living = lab / ".living"
    living.mkdir(parents=True)
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n")
    (lab / "work.py").write_text("x = 0\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "lab"], check=True)
    _backdate_notes(repo)
    sid = "backslash-combined"
    _start(repo, sid, lab)
    _patch(repo, sid, {"work.py": "x = 1",
                       ".living/learnings.md": "- 2026-12-05: x starts at 1."}, lab)
    res = _stop(repo, sid, lab)
    assert res.get("decision") is None, res


def test_subproject_combined_patch_after_a_recorded_cycle_satisfies_stop(tmp_path):
    repo = _repo(tmp_path)
    sub, _ = _projects(repo)
    sid = "sub-combined-later"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1"}, sub)
    _patch(repo, sid, {".living/learnings.md": "- 2026-12-05: x starts at 1."}, sub)
    _patch(repo, sid, {"work.py": "x = 2",
                       ".living/decisions.md": "- 2026-12-05: x moves to 2."}, sub)
    res = _stop(repo, sid, sub)
    assert res.get("decision") is None, res


def test_project_patch_after_a_subproject_combined_patch_needs_an_update(tmp_path):
    """The combined patch opens a cycle with no fingerprint. The next
    project-only patch must see the subproject's notes changed, as Stop does
    from the turn's baseline, and start a new cycle."""
    repo = _repo(tmp_path)
    sub, _ = _projects(repo)
    sid = "sub-combined-then-code"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1",
                       ".living/learnings.md": "- 2026-12-05: x starts at 1."}, sub)
    _patch(repo, sid, {"work.py": "x = 2"}, sub)
    res = _stop(repo, sid, sub)
    assert res.get("decision") == "block", res
    assert "work.py" in res["reason"]


def test_run_after_a_subproject_combined_patch_needs_an_update(tmp_path):
    """The same holds when the next work is an analysis run (post-action)."""
    repo = _repo(tmp_path)
    sub, _ = _projects(repo)
    sid = "sub-combined-then-run"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1",
                       ".living/learnings.md": "- 2026-12-05: x starts at 1."}, sub)
    _run(repo, sid, 1, sub, script="work.py")
    res = _stop(repo, sid, sub)
    assert res.get("decision") == "block", res


# --- Notes folders are matched by identity, not spelling -------------------


def _case_insensitive(folder: Path) -> bool:
    probe = folder / "case-probe"
    probe.write_text("")
    try:
        return (folder / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def test_subproject_notes_spelled_in_another_case_count(tmp_path):
    """On a case-insensitive volume, ``Sub/.living/`` is the session's own
    ``sub/.living/``: the baseline records one spelling, the patch may use the
    other, and realpath keeps whichever spelling it was given."""
    if not _case_insensitive(tmp_path):
        pytest.skip("the temporary filesystem is case-sensitive")
    repo = _repo(tmp_path)
    sub, _ = _projects(repo)
    sid = "sub-other-case"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1",
                       str(repo / "Sub" / ".living" / "learnings.md"):
                           "- 2026-12-05: x starts at 1."}, sub)
    res = _stop(repo, sid, sub)
    assert res.get("decision") is None, res


def test_sibling_differing_only_in_case_does_not_count(tmp_path):
    """On a case-sensitive volume, ``Sub`` beside ``sub`` is another project:
    its notes are no reflection for the session's work."""
    if _case_insensitive(tmp_path):
        pytest.skip("the temporary filesystem is case-insensitive")
    repo = _repo(tmp_path)
    sub, _ = _projects(repo)
    sibling = repo / "Sub" / ".living"
    sibling.mkdir(parents=True)
    (sibling / "learnings.md").write_text("# Learnings\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "case sibling"], check=True)
    _backdate_notes(repo)
    sid = "case-sibling"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1",
                       str(sibling / "learnings.md"): "- an unrelated project's note"}, sub)
    res = _stop(repo, sid, sub)
    assert res.get("decision") == "block", res


def test_linked_subproject_notes_folder_does_not_count(tmp_path):
    """The session's recorded ``sub/.living`` is replaced by a link to a
    sibling's notes. Stop ignores a linked notes folder, so a patch that
    writes through it is no reflection: identity must not follow the link and
    keep the old cycle, which the earlier root update would then satisfy."""
    repo = _repo(tmp_path)
    sub, other = _projects(repo)
    sid = "linked-notes"
    _start(repo, sid, sub)
    _patch(repo, sid, {"work.py": "x = 1"}, sub)
    _patch(repo, sid, {str(repo / ".living" / "learnings.md"):
                       "- 2026-12-05: x starts at 1."}, sub)
    (sub / ".living").rename(sub / "living-moved")
    (sub / ".living").symlink_to(Path("..") / "other" / ".living")
    _patch(repo, sid, {"work.py": "x = 2",
                       ".living/learnings.md": "- a note in the sibling's file"}, sub)
    assert "a note in the sibling" in (other / ".living" / "learnings.md").read_text()
    res = _stop(repo, sid, sub)
    assert res.get("decision") == "block", res
    assert "work.py" in res["reason"]
