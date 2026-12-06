#!/usr/bin/env python3
"""Auto-lint must measure what it says it measured.

- R: one edited file is linted on its own (scilintr's R `main(file)` lints a
  project directory and finds nothing in a file path), a file R cannot parse is
  unmeasured, and any failure of the R driver is unmeasured, never clean.
- git: "not tracked" and "unborn HEAD" are scope; a git that fails for another
  reason (unreadable index, failing diff, no git at all) leaves the file
  unmeasured instead of linting it whole or reading an empty diff as unchanged.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import auto_lint as al  # noqa: E402

SID = "sess-scope"


def _init_repo(tmp_path: Path, *, git: bool = True, commit: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    if git:
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True
        )
    living = repo / ".living"
    living.mkdir()
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (living / "linters.json").write_text(
        json.dumps({"scilintr": True, "scilintr-r": True}) + "\n", encoding="utf-8"
    )
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    if git and commit:
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    return repo


def _edit(repo: Path, script: Path) -> dict:
    return al.run_auto_lint(
        {
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(script)},
            "tool_response": {"success": True},
        }
    )


def _events(repo: Path) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / SID / "auto-lint-events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _unmeasured(repo: Path) -> list[tuple[str, str]]:
    return [(e["relpath"], e["reason"]) for e in _events(repo) if e["event"] == "lint_unmeasured"]


def _seed_active(repo: Path, relpath: str) -> Path:
    state_dir = repo / ".mycelium" / "sessions" / SID
    state_dir.mkdir(parents=True)
    state = state_dir / "auto-lint-state.json"
    state.write_text(
        json.dumps({"files": {relpath: {
            "active_findings": [{"line": 1, "rule": "old-rule", "msg": "old", "line_hash": "abc"}],
            "emitted_keys": [["old-rule", 1, "abc"]],
        }}}),
        encoding="utf-8",
    )
    return state


def _active_rules(state: Path, relpath: str) -> list[str]:
    files = json.loads(state.read_text(encoding="utf-8"))["files"]
    return [f["rule"] for f in (files.get(relpath) or {}).get("active_findings") or []]


@pytest.fixture
def py_linter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Python linter stand-in that logs each call and reports one finding."""
    log = tmp_path / "lint-calls.log"
    fake = tmp_path / "fake_scilintr"
    fake.write_text(
        f'#!/bin/sh\necho "$1" >> "{log}"\necho "$1:1:1: [fake-rule] finding"\nexit 1\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(fake))
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    return log


# ---- R: lint the one file, and never read a failed run as clean ---------------------------------


def _r_available() -> bool:
    rscript = shutil.which("Rscript")
    if not rscript:
        return False
    probe = subprocess.run(
        [rscript, "-e", 'quit(status = if (requireNamespace("scilintr", quietly = TRUE)) 0 else 1)'],
        capture_output=True,
        timeout=60,
        check=False,
    )
    return probe.returncode == 0


def test_r_expression_lints_the_one_file_without_project_settings() -> None:
    expr = al._R_SCILINTR_EXPR
    assert "scilintr::main()" not in expr  # main(file) lints a directory: nothing
    assert "lintr::lint(" in expr and "parse_settings = FALSE" in expr
    assert expr.index("options(lintr.linter_file") < expr.index("requireNamespace(")


@pytest.mark.parametrize("status,reason", [(3, "linter_error"), (4, "parse_error")])
def test_r_driver_failures_are_unmeasured_and_keep_earlier_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, reason: str
) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "analysis.R"
    script.write_text("x <- kmeans(m, 3)\n", encoding="utf-8")
    state = _seed_active(repo, "analysis.R")
    fake_r = tmp_path / "Rscript"
    fake_r.write_text(f"#!/bin/sh\nexit {status}\n", encoding="utf-8")
    fake_r.chmod(0o755)
    monkeypatch.setenv("MYCELIUM_RSCRIPT_BIN", str(fake_r))
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    res = _edit(repo, script)
    assert res["status"] == "unmeasured", res
    assert _unmeasured(repo) == [("analysis.R", reason)]
    assert _active_rules(state, "analysis.R") == ["old-rule"]


@pytest.mark.skipif(not _r_available(), reason="Rscript with the scilintr R package not installed")
def test_real_r_scilintr_lints_one_edited_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    monkeypatch.delenv("MYCELIUM_RSCRIPT_BIN", raising=False)
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    script = repo / "analysis.R"
    script.write_text("m <- matrix(1:4, 2)\nfit <- kmeans(m, 2)\n", encoding="utf-8")
    res = _edit(repo, script)
    assert res["status"] == "flagged", (res, _events(repo))
    assert "[R011]" in res["hook_output"]["hookSpecificOutput"]["additionalContext"]

    # A file R cannot parse is unmeasured: the R011 finding stays active.
    script.write_text("m <- matrix(1:4, 2\n", encoding="utf-8")
    res = _edit(repo, script)
    assert res["status"] == "unmeasured", res
    assert _unmeasured(repo) == [("analysis.R", "parse_error")]
    state = repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json"
    assert _active_rules(state, "analysis.R") == ["R011"]

    # Fixing it for real closes the finding.
    script.write_text(
        "set.seed(1)\nm <- matrix(1:4, 2)\nfit <- kmeans(m, 2)\n", encoding="utf-8"
    )
    _edit(repo, script)
    assert "resolved_fixed" in [e["event"] for e in _events(repo)]
    assert _active_rules(state, "analysis.R") == []


# ---- git: scope versus failure ------------------------------------------------------------------


def test_untracked_file_is_scope_and_linted_whole(tmp_path: Path, py_linter: Path) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "new.py"
    script.write_text("x = 1\n", encoding="utf-8")
    assert _edit(repo, script)["status"] == "flagged"
    assert py_linter.read_text(encoding="utf-8").splitlines() == [str(script)]
    assert _unmeasured(repo) == []


def test_unborn_head_is_scope_and_uses_the_staged_diff(tmp_path: Path, py_linter: Path) -> None:
    repo = _init_repo(tmp_path, commit=False)
    script = repo / "staged.py"
    script.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "staged.py"], check=True)
    assert _edit(repo, script)["status"] == "flagged"
    assert _unmeasured(repo) == []


def test_directory_without_git_is_linted_as_untracked(tmp_path: Path, py_linter: Path) -> None:
    repo = _init_repo(tmp_path, git=False)
    script = repo / "a.py"
    script.write_text("x = 1\n", encoding="utf-8")
    assert _edit(repo, script)["status"] == "flagged"
    assert _unmeasured(repo) == []


def test_unreadable_index_is_unmeasured_not_untracked(tmp_path: Path, py_linter: Path) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "analysis.py"
    script.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "analysis.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "add"], check=True)
    state = _seed_active(repo, "analysis.py")
    (repo / ".git" / "index").write_bytes(b"not an index")
    script.write_text("x = 2\n", encoding="utf-8")
    res = _edit(repo, script)
    assert res["status"] == "unmeasured", res
    assert _unmeasured(repo) == [("analysis.py", "git_error")]
    assert not py_linter.exists()
    assert _active_rules(state, "analysis.py") == ["old-rule"]


def _failing_git_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_git = shutil.which("git")
    assert real_git
    bin_dir = tmp_path / "failing-git-bin"
    bin_dir.mkdir()
    shim = bin_dir / "git"
    shim.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do if [ "$a" = diff ]; then echo "fatal: unable to read tree" >&2; exit 128; fi; done\n'
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_failing_diff_is_unmeasured_not_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, py_linter: Path
) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "analysis.py"
    script.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "analysis.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "add"], check=True)
    script.write_text("x = 2\n", encoding="utf-8")
    _failing_git_diff(tmp_path, monkeypatch)
    res = _edit(repo, script)
    assert res["status"] == "unmeasured", res
    assert _unmeasured(repo) == [("analysis.py", "git_error")]
    assert not py_linter.exists()


def test_failing_diff_with_unborn_head_is_unmeasured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, py_linter: Path
) -> None:
    repo = _init_repo(tmp_path, commit=False)
    script = repo / "staged.py"
    script.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "staged.py"], check=True)
    _failing_git_diff(tmp_path, monkeypatch)
    res = _edit(repo, script)
    assert res["status"] == "unmeasured", res
    assert _unmeasured(repo) == [("staged.py", "git_error")]


def test_missing_git_is_unmeasured_in_a_git_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, py_linter: Path
) -> None:
    repo = _init_repo(tmp_path)
    script = repo / "analysis.py"
    script.write_text("x = 1\n", encoding="utf-8")
    empty = tmp_path / "no-git-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    res = _edit(repo, script)
    assert res["status"] == "unmeasured", res
    assert _unmeasured(repo) == [("analysis.py", "git_error")]
    assert not py_linter.exists()
