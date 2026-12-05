#!/usr/bin/env python3
"""Auto-lint must never read "the linter could not measure" as "the finding was fixed".

scilintr exits 0 with no output on a file it cannot parse, a crash can exit 1 with
nothing parseable, and a missing linter or a timeout produces no result at all.
Each of these is recorded as a `lint_unmeasured` event and leaves earlier findings
active, instead of closing them as `resolved_fixed` or logging a `clean_edit`.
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

SID = "sess-unmeasured"

FLAGGED_SRC = "import pandas as pd\ndf = pd.merge(a, b)\n"
SYNTAX_ERROR_SRC = "import pandas as pd\ndf = pd.merge(a, b)\ndef broken(:\n    pass\n"

# Behaves like scilintr: one finding (exit 1) for an unvalidated merge, and exit 0 with
# no output on a file it cannot parse.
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


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True
    )
    living = repo / ".living"
    living.mkdir()
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (living / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True, "scilintr-r": True}}) + "\n", encoding="utf-8"
    )
    (repo / ".gitignore").write_text(".mycelium/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    return repo


def _fake_bin(tmp_path: Path, body: str, name: str = "fake_scilintr") -> Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    p.chmod(0o755)
    return p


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


def _active(repo: Path, relpath: str) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / SID / "auto-lint-state.json"
    state = json.loads(p.read_text(encoding="utf-8"))
    return (state["files"].get(relpath) or {}).get("active_findings") or []


@pytest.fixture
def flagged_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    repo = _init_repo(tmp_path)
    fake = _fake_bin(tmp_path, _FAKE_SCILINTR.format(py=sys.executable))
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(fake))
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")
    script = repo / "analysis.py"
    script.write_text(FLAGGED_SRC, encoding="utf-8")
    res = _edit(repo, script)
    assert res["status"] == "flagged"
    assert [e["event"] for e in _events(repo)] == ["flagged"]
    return repo, script


def _assert_unmeasured_only(repo: Path, reason: str) -> None:
    events = _events(repo)
    kinds = [e["event"] for e in events]
    assert "resolved_fixed" not in kinds and "clean_edit" not in kinds, events
    rows = [e for e in events if e["event"] == "lint_unmeasured"]
    assert len(rows) == 1, events
    assert rows[0]["reason"] == reason
    assert rows[0]["phase"] == "edit"
    assert rows[0]["relpath"] == "analysis.py"
    assert rows[0]["pending"] == 1
    assert len(_active(repo, "analysis.py")) == 1


def test_syntax_error_is_unmeasured_not_a_fix(flagged_repo: tuple[Path, Path]) -> None:
    repo, script = flagged_repo
    script.write_text(SYNTAX_ERROR_SRC, encoding="utf-8")
    res = _edit(repo, script)
    assert res["status"] == "unmeasured"
    assert res["hook_output"] is None
    _assert_unmeasured_only(repo, "parse_error")

    # Once the syntax is repaired with the finding still there, it is neither
    # re-flagged nor closed: it simply stays active.
    script.write_text(FLAGGED_SRC, encoding="utf-8")
    _edit(repo, script)
    kinds = [e["event"] for e in _events(repo)]
    assert kinds.count("flagged") == 1
    assert "resolved_fixed" not in kinds
    assert len(_active(repo, "analysis.py")) == 1


def test_crash_with_exit_1_and_no_findings_is_unmeasured(
    flagged_repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, script = flagged_repo
    crash = _fake_bin(
        tmp_path, "#!/bin/sh\necho 'Traceback (most recent call last):' >&2\nexit 1\n", "crash"
    )
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(crash))
    script.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='1:1')\n", encoding="utf-8")
    assert _edit(repo, script)["status"] == "unmeasured"
    _assert_unmeasured_only(repo, "linter_error")


def test_timeout_is_unmeasured(
    flagged_repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, script = flagged_repo
    slow = _fake_bin(tmp_path, "#!/bin/sh\nsleep 5\nexit 0\n", "slow")
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(slow))
    monkeypatch.setattr(al, "SCILINTR_TIMEOUT_SECONDS", 0.3)
    script.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='1:1')\n", encoding="utf-8")
    assert _edit(repo, script)["status"] == "unmeasured"
    _assert_unmeasured_only(repo, "timeout")


def test_missing_linter_is_recorded(
    flagged_repo: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, script = flagged_repo
    monkeypatch.setenv("MYCELIUM_SCILINTR_BIN", str(tmp_path / "no-such-scilintr"))
    script.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='1:1')\n", encoding="utf-8")
    assert _edit(repo, script)["status"] == "unmeasured"
    _assert_unmeasured_only(repo, "linter_missing")


def test_real_fix_still_closes_the_finding(flagged_repo: tuple[Path, Path]) -> None:
    repo, script = flagged_repo
    script.write_text("import pandas as pd\ndf = pd.merge(a, b, validate='1:1')\n", encoding="utf-8")
    _edit(repo, script)
    kinds = [e["event"] for e in _events(repo)]
    assert "resolved_fixed" in kinds
    assert "lint_unmeasured" not in kinds
    assert _active(repo, "analysis.py") == []


def test_lint_file_contract(tmp_path: Path) -> None:
    fake = _fake_bin(tmp_path, _FAKE_SCILINTR.format(py=sys.executable))
    good = tmp_path / "good.py"
    good.write_text("x = 1\n", encoding="utf-8")
    assert al._lint_file([str(fake)], good, ["x = 1"]) == ([], "")

    bad = tmp_path / "bad.py"
    bad.write_text("def f(:\n", encoding="utf-8")
    assert al._lint_file([str(fake)], bad, ["def f(:"]) == (None, "parse_error")
    assert al._run_scilintr([str(fake)], bad, ["def f(:"]) is None

    flagged = tmp_path / "flagged.py"
    flagged.write_text(FLAGGED_SRC, encoding="utf-8")
    findings, reason = al._lint_file([str(fake)], flagged, FLAGGED_SRC.splitlines())
    assert reason == "" and [f["rule"] for f in findings] == ["unchecked-merge"]


@pytest.mark.skipif(
    subprocess.run(["which", "scilintr"], capture_output=True).returncode != 0,
    reason="scilintr CLI not installed",
)
def test_real_scilintr_syntax_error_is_unmeasured(tmp_path: Path) -> None:
    """The real linter exits 0 with no output on a file it cannot parse."""
    import shutil

    real = shutil.which("scilintr")
    bad = tmp_path / "bad.py"
    bad.write_text("try:\n    pass\nexcept Exception\n    pass\n", encoding="utf-8")
    assert al._lint_file([real], bad, bad.read_text().splitlines()) == (None, "parse_error")


def test_undecodable_file_is_unmeasured_not_a_fix(flagged_repo: tuple[Path, Path]) -> None:
    """scilintr skips a file it cannot decode, exiting 0 with no output."""
    repo, script = flagged_repo
    script.write_bytes("import pandas as pd\n# café\ndf = pd.merge(a, b)\n".encode("latin-1"))
    res = _edit(repo, script)
    assert res["status"] == "unmeasured"
    _assert_unmeasured_only(repo, "decode_error")


def _python_named_launcher(tmp_path: Path, exit_code: int) -> Path:
    """A stand-in for scilintr's interpreter: named python*, exits with `exit_code`."""
    d = tmp_path / f"interp{exit_code}"
    d.mkdir()
    p = d / "python3.99"
    p.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
    p.chmod(0o755)
    return p


def test_parse_check_uses_the_linters_interpreter(tmp_path: Path) -> None:
    """Syntax one Python accepts another rejects: ask the interpreter scilintr runs under."""
    # The linter's interpreter accepts the file although this process cannot parse it
    # (a newer Python than the hook's): measured clean. The fake linters below are only
    # read for their #! line, not run.
    accepts = _python_named_launcher(tmp_path, 0)
    lint_ok = _fake_bin(tmp_path, f"#!{accepts}\n", "scilintr_new")
    newer_syntax = tmp_path / "newer.py"
    newer_syntax.write_text("def f(:\n", encoding="utf-8")
    assert al._linter_python([str(lint_ok)]) == [str(accepts)]
    assert al._python_parse_status([str(lint_ok)], newer_syntax) == ""

    # The linter's interpreter rejects a file this process parses (an older Python
    # than the hook's): not measured.
    rejects = _python_named_launcher(tmp_path, 4)
    lint_old = _fake_bin(tmp_path, f"#!{rejects}\n", "scilintr_old")
    fine_here = tmp_path / "fine.py"
    fine_here.write_text("x = 1\n", encoding="utf-8")
    assert al._python_parse_status([str(lint_old)], fine_here) == "parse_error"
    # Without a known interpreter the check runs in this process.
    sh_lint = _fake_bin(tmp_path, "#!/bin/sh\n", "scilintr_plain")
    assert al._python_parse_status([str(sh_lint)], fine_here) == ""
    assert al._python_parse_status([str(sh_lint)], newer_syntax) == "parse_error"


def test_linter_python_launcher_forms(tmp_path: Path) -> None:
    assert al._linter_python([sys.executable, "-m", "scilintr"]) == [sys.executable]
    env_form = _fake_bin(tmp_path, "#!/usr/bin/env python3\n", "scilintr_env")
    found = al._linter_python([str(env_form)])
    assert found is not None and Path(found[0]).name.startswith("python")
    assert al._linter_python([str(_fake_bin(tmp_path, "#!/bin/sh\n", "scilintr_sh"))]) is None
    assert al._linter_python([str(tmp_path / "missing")]) is None


@pytest.mark.skipif(
    subprocess.run(["which", "scilintr"], capture_output=True).returncode != 0,
    reason="scilintr CLI not installed",
)
def test_real_scilintr_undecodable_and_clean(tmp_path: Path) -> None:
    import shutil

    real = shutil.which("scilintr")
    bad = tmp_path / "latin1.py"
    bad.write_bytes("# café\nx = 1\n".encode("latin-1"))
    assert al._lint_file([real], bad, ["# caf?", "x = 1"]) == (None, "decode_error")
    good = tmp_path / "good.py"
    good.write_text("match 1:\n    case _:\n        pass\n", encoding="utf-8")
    assert al._lint_file([real], good, good.read_text().splitlines()) == ([], "")
