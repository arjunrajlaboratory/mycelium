#!/usr/bin/env python3
"""The git blob probes behind revert detection are bounded by the hook's overall deadline.

Stop and the edit hook compare a file with the committed content its findings were
raised against (`git hash-object`, `git rev-parse HEAD:<path>`). Each probe used to have
its own 2 s timeout, run whatever budget was left, so several open files could hold a
hook for seconds after its deadline. Now every probe takes the shared deadline, no file
is started after it, and a file not reached is `lint_unmeasured` with reason `timeout`,
its findings kept open.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint as al  # noqa: E402

SID = "sess-blob-deadline"
NAMES = ["a.py", "b.py", "c.py", "d.py"]
BASE = "import pandas as pd\nx = 1\n"
FLAGGED = "import pandas as pd\ndf = pd.merge(a, b)\nx = 1\n"

_FAKE_SCILINTR = """#!/bin/sh
grep -n 'pd.merge(a, b)$' "$1" | while IFS=: read n rest; do
  echo "$1:$n:5: [unchecked-merge] merge without validate"
done
grep -q 'pd.merge(a, b)$' "$1" && exit 1
exit 0
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    (root / ".living").mkdir()
    (root / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (root / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}) + "\n", encoding="utf-8"
    )
    (root / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    for n in NAMES:
        (root / n).write_text(BASE, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    fake = tmp_path / "fake_scilintr"
    fake.write_text(_FAKE_SCILINTR, encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(fake))
    return root


def _patch_payload(repo: Path, names: list[str]) -> dict:
    patch = "*** Begin Patch\n" + "".join(f"*** Update File: {n}\n" for n in names) + "*** End Patch\n"
    return {
        "hook_event_name": "PostToolUse",
        "session_id": SID,
        "cwd": str(repo),
        "tool_name": "apply_patch",
        "tool_input": {"command": patch},
        "tool_response": {"exit_code": 0},
    }


def _events(repo: Path) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / SID / "auto-lint-events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _state(repo: Path) -> dict:
    p = repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json"
    return json.loads(p.read_text(encoding="utf-8"))


def _slow_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, match: str, seconds: float) -> Path:
    """`git` whose calls with an argument starting `match` sleep first, and are logged."""
    real_git = shutil.which("git")
    assert real_git
    bin_dir = tmp_path / "slow-git-bin"
    bin_dir.mkdir()
    log = tmp_path / "slow-git.log"
    shim = bin_dir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        f'  case "$a" in {match}*) echo "$a" >> "{log}"; sleep {seconds};; esac\n'
        "done\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


def _flag_all(repo: Path) -> None:
    for n in NAMES:
        (repo / n).write_text(FLAGGED, encoding="utf-8")
    res = al.run_auto_lint(_patch_payload(repo, NAMES))
    assert res["flagged_count"] == len(NAMES), res
    assert all(_state(repo)["files"][n]["base_blob"] for n in NAMES)


def _timeouts(repo: Path, phase: str) -> list[str]:
    return sorted(
        e["relpath"]
        for e in _events(repo)
        if e["event"] == "lint_unmeasured" and e["phase"] == phase and e["reason"] == "timeout"
    )


def test_stop_does_not_probe_file_after_file_past_its_deadline(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flag_all(repo)
    log = _slow_git(tmp_path, monkeypatch, "hash-object", 5)
    monkeypatch.setattr(al, "GIT_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(al, "LINT_BUDGET_SECONDS", 0.5)
    started = time.monotonic()
    res = al.record_stop_summary(repo, SID)
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    assert res["unresolved_count"] == 0
    assert _timeouts(repo, "stop") == NAMES
    assert len(log.read_text(encoding="utf-8").splitlines()) <= 1
    # Unmeasured, so still open.
    assert all(_state(repo)["files"][n]["active_findings"] for n in NAMES)


def test_edit_revert_probes_are_bounded_by_the_deadline(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flag_all(repo)
    names = NAMES[:3]
    for n in names:
        (repo / n).write_text(FLAGGED + "y = 2\n", encoding="utf-8")
    _slow_git(tmp_path, monkeypatch, "hash-object", 5)
    monkeypatch.setattr(al, "GIT_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(al, "LINT_BUDGET_SECONDS", 1.0)
    started = time.monotonic()
    res = al.run_auto_lint(_patch_payload(repo, names))
    elapsed = time.monotonic() - started
    assert elapsed < 2.5, elapsed
    assert res["status"] == "unmeasured", res
    assert _timeouts(repo, "edit") == names
    assert all(_state(repo)["files"][n]["active_findings"] for n in names)


def test_edit_baseline_probe_is_bounded_by_the_deadline(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new finding's baseline (`rev-parse HEAD:<path>`) is not probed past the deadline."""
    (repo / "a.py").write_text(FLAGGED, encoding="utf-8")
    _slow_git(tmp_path, monkeypatch, "HEAD:", 5)
    monkeypatch.setattr(al, "GIT_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(al, "LINT_BUDGET_SECONDS", 0.5)
    started = time.monotonic()
    res = al.run_auto_lint(_patch_payload(repo, ["a.py"]))
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    assert res["status"] == "unmeasured", res
    assert _timeouts(repo, "edit") == ["a.py"]


# ---- A caller's own deadline (the Antigravity adapter's shared Stop budget) ---------------------


def test_stop_with_its_callers_deadline_already_past_measures_nothing(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _flag_all(repo)
    state_before = _state(repo)
    rows_before = _events(repo)
    calls = tmp_path / "linter-calls.log"
    linter = tmp_path / "logging_linter"
    linter.write_text(f'#!/bin/sh\necho "$1" >> "{calls}"\nexit 0\n', encoding="utf-8")
    linter.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(linter))
    res = al.record_stop_summary(repo, SID, deadline=time.monotonic() - 1.0)
    assert res["status"] == "out_of_time"
    assert res["unresolved_count"] == 0 and res["summary_line"] == ""
    assert not calls.exists()
    assert _events(repo) == rows_before  # not even `lint_unmeasured`: it never started
    assert _state(repo) == state_before  # the findings stay open


def test_stop_probes_are_bounded_by_its_callers_deadline(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller's deadline wins over the longer budget of the Stop pass itself."""
    _flag_all(repo)
    _slow_git(tmp_path, monkeypatch, "hash-object", 5)
    monkeypatch.setattr(al, "GIT_TIMEOUT_SECONDS", 2.0)
    started = time.monotonic()
    al.record_stop_summary(repo, SID, deadline=started + 0.5)
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    assert _timeouts(repo, "stop") == NAMES


def test_stop_summaries_share_one_deadline_across_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session with open findings in the Git root and a nested `.living` project gets one
    Stop budget, not a fresh one per root."""
    repo = tmp_path / "repo"
    (repo / ".living").mkdir(parents=True)
    (repo / "sub" / ".living").mkdir(parents=True)
    seen: list[tuple[Path, float | None]] = []

    def fake(root, session_id="", *, max_chars=350, deadline=None):
        seen.append((Path(root).resolve(), deadline))
        return {"status": "clean", "unresolved_count": 0, "summary_line": ""}

    monkeypatch.setattr(al, "record_stop_summary", fake)
    al.record_stop_summaries(repo, "s1", cwd=repo / "sub")
    assert [r for r, _ in seen] == [(repo / "sub").resolve(), repo.resolve()]
    deadlines = {d for _, d in seen}
    assert len(deadlines) == 1 and None not in deadlines
