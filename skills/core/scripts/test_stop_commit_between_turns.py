"""Stop judges what a turn changed by content, and never counts notes as work.

In a live Codex session (round 2, turn A4) the previous turn had left
`.living/conventions.md`, `.living/learnings.md` and README.md modified but
uncommitted, and the tester committed them between turns with no change to
their bytes. The next Stop said "3 files changed (conventions.md,
learnings.md, README.md)": a status change read as work, and `.living/` notes
listed as project changes.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_combined_living_patch_stop import (  # noqa: E402
    COMBINED, _patch, _repo, _run, _start, _stop,
)

pytestmark = pytest.mark.platform


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@e.invalid",
                    "-c", "user.name=t", *args], check=True, capture_output=True)


def _named(reason: str) -> tuple[int, list[str]]:
    match = re.search(r"(\d+) files changed \(([^)]*)\)", reason)
    assert match, reason
    return int(match.group(1)), [n.strip() for n in match.group(2).split(",")]


def _first_turn(repo: Path, sid: str) -> None:
    """A turn that leaves a project file and a note modified, uncommitted."""
    _start(repo, sid)
    _patch(repo, sid, COMBINED)
    assert _stop(repo, sid).get("decision") is None


def test_commit_between_turns_is_not_work(tmp_path):
    repo = _repo(tmp_path)
    sid = "commit-between-turns"
    _first_turn(repo, sid)
    _git(repo, "commit", "-q", "-am", "the user commits the turn's work")
    res = _stop(repo, sid)
    assert res.get("decision") is None, res


def test_staging_between_turns_is_not_work(tmp_path):
    repo = _repo(tmp_path)
    sid = "stage-between-turns"
    _first_turn(repo, sid)
    _git(repo, "add", "-A")
    res = _stop(repo, sid)
    assert res.get("decision") is None, res


def test_work_after_a_commit_between_turns_names_only_project_files(tmp_path):
    repo = _repo(tmp_path)
    sid = "commit-then-work"
    _first_turn(repo, sid)
    _git(repo, "commit", "-q", "-am", "the user commits the turn's work")
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res
    assert _named(res["reason"]) == (1, ["run_qc.py"])


def test_notes_written_before_the_cycle_are_not_listed_as_work(tmp_path):
    """A note written early in the turn, then code: the block owes a note for
    the code, and names the code alone."""
    repo = _repo(tmp_path)
    sid = "note-then-code"
    _start(repo, sid)
    _run(repo, sid, 1)
    _patch(repo, sid, {".living/learnings.md": "- 2026-12-05: QC row counts match."})
    _patch(repo, sid, {"analysis/qc/run_qc.py": "print('v2')"})
    res = _stop(repo, sid)
    assert res.get("decision") == "block", res
    assert _named(res["reason"]) == (1, ["run_qc.py"])
