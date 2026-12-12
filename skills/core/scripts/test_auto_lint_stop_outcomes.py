#!/usr/bin/env python3
"""Stop-time auto-lint outcomes must come from a measurement, and no finding may vanish.

- A linter that is unavailable at Stop records `lint_unmeasured`, not `unresolved_at_stop`
  from the stale stored result.
- A file committed mid-session with its finding still in it is re-linted and reported
  as unresolved; it is not dropped as if the edit had been reverted.
- An edit really reverted, so the file is back to the committed content its findings were
  raised against, is recorded as `withdrawn_reverted`, whatever else was committed.
- A deleted file is recorded as `lint_unmeasured` (`file_missing`), not dropped.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint as al  # noqa: E402

SID = "sess-stop-outcomes"
BASE_SRC = "import pandas as pd\n"
FLAGGED_SRC = "import pandas as pd\ndf = pd.merge(a, b)\n"
FIXED_SRC = "import pandas as pd\ndf = pd.merge(a, b, validate='1:1')\n"

_FAKE_SCILINTR = """#!/bin/sh
f="$1"
"{py}" -c "import ast,sys; ast.parse(open(sys.argv[1]).read())" "$f" 2>/dev/null || exit 0
n=$(grep -n 'pd.merge(a, b)$' "$f" | head -1 | cut -d: -f1)
if [ -n "$n" ]; then
  echo "$f:$n:5: [unchecked-merge] merge without validate"
  exit 1
fi
exit 0
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _bin(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    p.chmod(0o755)
    return p


@pytest.fixture
def flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".living").mkdir()
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}) + "\n", encoding="utf-8"
    )
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    script = repo / "analysis.py"
    script.write_text(BASE_SRC, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")

    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv(
        "MYCELIUM_SCILINTR_BIN",
        str(_bin(tmp_path, "fake_scilintr", _FAKE_SCILINTR.format(py=sys.executable))),
    )
    script.write_text(FLAGGED_SRC, encoding="utf-8")
    res = al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        }
    )
    assert res["status"] == "flagged"
    return repo, script


def _events(repo: Path) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / SID / "auto-lint-events.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _stop_kinds(repo: Path) -> list[str]:
    """Outcome and gap rows, without the per-edit `flagged` / `clean_edit` rows."""
    return [e["event"] for e in _events(repo) if e["event"] not in ("flagged", "clean_edit")]


def _active(repo: Path) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json"
    return json.loads(p.read_text(encoding="utf-8"))["files"]["analysis.py"]["active_findings"]


def test_linter_crash_at_stop_is_unmeasured_not_unresolved(
    flagged: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, script = flagged
    # Fixed by a write the PostToolUse hook never saw, then the linter breaks.
    script.write_text(FIXED_SRC, encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(_bin(tmp_path, "crash", "#!/bin/sh\nexit 1\n")))
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0 and res["summary_line"] == ""
    rows = [e for e in _events(repo) if e["event"] == "lint_unmeasured"]
    assert [(r["phase"], r["reason"], r["pending"]) for r in rows] == [("stop", "linter_error", 1)]
    assert "unresolved_at_stop" not in _stop_kinds(repo)
    assert len(_active(repo)) == 1

    # A second Stop in the same session does not add a second gap row.
    al.record_stop_summary(repo, SID)
    assert _stop_kinds(repo) == ["lint_unmeasured"]


def test_missing_linter_at_stop_is_unmeasured(
    flagged: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = flagged
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(tmp_path / "no-such-scilintr"))
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    rows = [e for e in _events(repo) if e["event"] == "lint_unmeasured"]
    assert [(r["phase"], r["reason"]) for r in rows] == [("stop", "linter_missing")]


def test_committed_finding_is_reported_unresolved(flagged: tuple[Path, Path]) -> None:
    repo, _ = flagged
    _git(repo, "commit", "-qam", "commit with the finding still in it")
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 1
    assert _stop_kinds(repo) == ["unresolved_at_stop"]
    assert len(_active(repo)) == 1


def test_committed_fix_is_reported_fixed(flagged: tuple[Path, Path]) -> None:
    repo, script = flagged
    script.write_text(FIXED_SRC, encoding="utf-8")
    _git(repo, "commit", "-qam", "fixed and committed without a lint pass")
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    assert _stop_kinds(repo) == ["resolved_fixed"]
    assert _active(repo) == []


def test_reverted_edit_is_recorded_as_withdrawn(flagged: tuple[Path, Path]) -> None:
    repo, _ = flagged
    _git(repo, "checkout", "--", "analysis.py")
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    rows = [e for e in _events(repo) if e["event"] != "flagged"]
    assert [(r["event"], r["rule"]) for r in rows] == [("withdrawn_reverted", "unchecked-merge")]
    assert _active(repo) == []


def test_revert_after_an_earlier_stop_replaces_the_unresolved_outcome(
    flagged: tuple[Path, Path],
) -> None:
    """Stop reports the finding, the agent then reverts: one outcome, withdrawn."""
    import adaptive_health as ah

    repo, _ = flagged
    first = al.record_stop_summary(repo, SID)
    assert first["unresolved_count"] == 1
    _git(repo, "checkout", "--", "analysis.py")
    al.record_stop_summary(repo, SID)
    rows = [e for e in _events(repo) if e["event"] == "withdrawn_reverted"]
    assert len(rows) == 1 and rows[0].get("supersedes_stop") is True

    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"]["unchecked-merge"]
    assert r["withdrawn_reverted"] == 1
    assert r["unresolved_at_stop"] == 0
    assert r["total_outcomes"] == 1


def _head_blob(repo: Path, rel: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"HEAD:{rel}"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _state(repo: Path) -> dict:
    return json.loads(
        (repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json").read_text(encoding="utf-8")
    )


def _lint_edit(repo: Path, path: Path) -> dict:
    return al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(path)},
            "tool_response": {"success": True},
        }
    )


def test_flagging_records_the_files_committed_content(flagged: tuple[Path, Path]) -> None:
    repo, _ = flagged
    assert _state(repo)["files"]["analysis.py"]["base_blob"] == _head_blob(repo, "analysis.py")


def test_revert_after_an_unrelated_commit_is_withdrawn_not_fixed(flagged: tuple[Path, Path]) -> None:
    repo, _ = flagged
    (repo / "notes.txt").write_text("unrelated\n", encoding="utf-8")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-qm", "unrelated commit")
    _git(repo, "checkout", "--", "analysis.py")
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    assert _stop_kinds(repo) == ["withdrawn_reverted"]


def test_finding_recorded_before_the_first_commit_is_not_called_reverted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unborn HEAD when flagged: no baseline, so Stop re-lints the committed file."""
    repo = tmp_path / "fresh"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".living").mkdir()
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}) + "\n", encoding="utf-8"
    )
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    monkeypatch.setenv(
        "MYCELIUM_SCILINTR_BIN",
        str(_bin(tmp_path, "fake_scilintr", _FAKE_SCILINTR.format(py=sys.executable))),
    )
    script = repo / "analysis.py"
    script.write_text(FLAGGED_SRC, encoding="utf-8")
    assert _lint_edit(repo, script)["status"] == "flagged"
    assert _state(repo)["files"]["analysis.py"]["base_blob"] == ""
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "first commit, finding included")
    other = repo / "other.py"
    other.write_text("x = 1\n", encoding="utf-8")
    _lint_edit(repo, other)
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 1
    assert _stop_kinds(repo) == ["unresolved_at_stop"]


def test_state_without_a_baseline_relints_after_a_commit(flagged: tuple[Path, Path]) -> None:
    """State from an older version (no base_blob), then a commit and another edit."""
    repo, _ = flagged
    state_path = repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json"
    state = _state(repo)
    state["files"]["analysis.py"].pop("base_blob")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    _git(repo, "commit", "-qam", "commit with the finding")
    other = repo / "other.py"
    other.write_text("x = 1\n", encoding="utf-8")
    _lint_edit(repo, other)
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 1
    assert _stop_kinds(repo) == ["unresolved_at_stop"]


def test_baseline_is_taken_when_the_first_open_finding_appears(
    flagged: tuple[Path, Path],
) -> None:
    """Fixed, committed, a new finding added, then reverted to that commit: withdrawn."""
    repo, script = flagged
    script.write_text(FIXED_SRC, encoding="utf-8")
    _lint_edit(repo, script)
    assert "base_blob" not in _state(repo)["files"]["analysis.py"]
    _git(repo, "commit", "-qam", "fix committed")
    script.write_text(FIXED_SRC + "df2 = pd.merge(a, b)\n", encoding="utf-8")
    assert _lint_edit(repo, script)["status"] == "flagged"
    assert _state(repo)["files"]["analysis.py"]["base_blob"] == _head_blob(repo, "analysis.py")
    _git(repo, "checkout", "--", "analysis.py")
    al.record_stop_summary(repo, SID)
    assert _stop_kinds(repo) == ["resolved_fixed", "withdrawn_reverted"]


def test_deleted_file_is_recorded_not_dropped(flagged: tuple[Path, Path]) -> None:
    repo, script = flagged
    script.unlink()
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 0
    rows = [e for e in _events(repo) if e["event"] == "lint_unmeasured"]
    assert [(r["phase"], r["reason"], r["pending"]) for r in rows] == [("stop", "file_missing", 1)]
    al.record_stop_summary(repo, SID)
    assert _stop_kinds(repo) == ["lint_unmeasured"]
    assert len(_active(repo)) == 1


def test_unknown_worktree_content_relints_instead_of_guessing(
    flagged: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = flagged
    monkeypatch.setattr(al, "_git_blob_of_worktree", lambda root, rel, **_k: None)
    res = al.record_stop_summary(repo, SID)
    assert res["unresolved_count"] == 1
    assert _stop_kinds(repo) == ["unresolved_at_stop"]


def test_edit_that_restores_the_committed_content_is_a_revert_not_a_fix(
    flagged: tuple[Path, Path],
) -> None:
    """The agent writes the file back (the hook fires on that edit): withdrawn, not fixed."""
    repo, script = flagged
    script.write_text(BASE_SRC, encoding="utf-8")
    assert _lint_edit(repo, script)["hook_output"] is None
    assert _stop_kinds(repo) == ["withdrawn_reverted"]
    assert _active(repo) == []
    al.record_stop_summary(repo, SID)
    assert _stop_kinds(repo) == ["withdrawn_reverted"]


def test_edit_revert_after_a_stop_replaces_the_unresolved_outcome(flagged: tuple[Path, Path]) -> None:
    import adaptive_health as ah

    repo, script = flagged
    assert al.record_stop_summary(repo, SID)["unresolved_count"] == 1
    script.write_text(BASE_SRC, encoding="utf-8")
    _lint_edit(repo, script)
    rows = [e for e in _events(repo) if e["event"] == "withdrawn_reverted"]
    assert len(rows) == 1 and rows[0].get("supersedes_stop") is True
    r = ah.build_adaptive_health(repo)["auto_lint"]["per_rule"]["unchecked-merge"]
    assert (r["withdrawn_reverted"], r["unresolved_at_stop"], r["fixed"]) == (1, 0, 0)


def test_edit_that_fixes_the_finding_is_still_a_fix(flagged: tuple[Path, Path]) -> None:
    repo, script = flagged
    script.write_text(FIXED_SRC, encoding="utf-8")
    _lint_edit(repo, script)
    assert _stop_kinds(repo) == ["resolved_fixed"]


def test_stop_never_runs_the_linter_in_a_repository_that_opted_out(
    flagged: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As at edit time, Stop lints only file types `.living/linters.json` still opts in to."""
    repo, script = flagged
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": False}}) + "\n", encoding="utf-8"
    )
    ran = tmp_path / "linter-ran"
    monkeypatch.setenv(
        "MYCELIUM_SCILINTR_BIN", str(_bin(tmp_path, "spy", f"#!/bin/sh\ntouch '{ran}'\nexit 0\n"))
    )
    res = al.record_stop_summary(repo, SID)
    assert not ran.exists()
    assert res["unresolved_count"] == 0 and res["summary_line"] == ""
    assert _stop_kinds(repo) == []
    assert len(_active(repo)) == 1  # kept, never ruled on without a measurement
