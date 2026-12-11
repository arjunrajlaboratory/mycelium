"""Tests for the corpus flip check. Synthetic repositories only."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("corpus_flip_check.py")
SPEC = importlib.util.spec_from_file_location("corpus_flip_check", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
flip = importlib.util.module_from_spec(SPEC)
sys.modules["corpus_flip_check"] = flip
SPEC.loader.exec_module(flip)

BASE_MODULE = """\
import os
import sys
import time

import helper


def crashy(cmd):
    if cmd == "exit":
        sys.exit(3)
    if cmd == "die":
        os._exit(4)
    return cmd.startswith("python")


def chatty(cmd):
    print('{"value": true}')
    print("debug")
    sys.stderr.write("x" * 200_000)
    return cmd == "zz"


def reads(cmd):
    return sys.stdin.read()


def helped(cmd):
    return helper.is_python(cmd)

def classify(cmd):
    if cmd == "hang":
        time.sleep(60)
    return cmd.startswith("python")

def where(path):
    return path.replace("@", "at")
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _write_corpus(repo: Path, name: str, cases: list[dict]) -> None:
    corpora = repo / flip.CORPORA_REL
    corpora.mkdir(parents=True, exist_ok=True)
    (corpora / name).write_text("".join(json.dumps(case) + "\n" for case in cases))


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    scripts = root / flip.SCRIPTS_REL
    scripts.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "flip@example.invalid")
    _git(root, "config", "user.name", "Flip Test")
    _git(root, "config", "commit.gpgsign", "false")
    (scripts / "mod.py").write_text(BASE_MODULE)
    (scripts / "other.py").write_text("def f(x):\n    return x\n")
    (scripts / "helper.py").write_text(
        "def is_python(cmd):\n    return cmd.startswith('python')\n")
    _write_corpus(root, "mod.classify.jsonl", [
        {"args": ["python run.py"], "expect": True, "note": "pinned"},
        {"args": ["pythonic run.py"], "note": "word boundary"},
        {"args": ["ls"], "expect": False},
    ])
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "feature")
    return root


def _answers(report) -> list[str]:
    """Changed answers, leaving out inputs a test deliberately removed."""
    return [line for line in report.changes if not line.startswith("REMOVED")]


def _change(repo: Path, old: str, new: str) -> None:
    path = repo / flip.SCRIPTS_REL / "mod.py"
    path.write_text(path.read_text().replace(old, new))


def _reports(repo: Path, base: str = "main", **kwargs) -> list:
    return flip.run(repo, base, all_corpora=kwargs.pop("all_corpora", False),
                    python=sys.executable, **kwargs)


def test_unchanged_module_is_skipped_unless_all(repo: Path) -> None:
    assert _reports(repo) == []
    (report,) = _reports(repo, all_corpora=True)
    assert report.clean and report.inputs == 3


def test_a_helper_change_checks_every_corpus(repo: Path) -> None:
    _write_corpus(repo, "mod.helped.jsonl", [{"args": ["python a.py"]}])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "corpus")
    helper = repo / flip.SCRIPTS_REL / "helper.py"
    helper.write_text("def is_python(cmd):\n    return False\n")
    reports = {r.name: r for r in _reports(repo)}
    assert reports["mod.helped.jsonl"].changes == [
        'LOST ["python a.py"]: {"value": true} -> {"value": false}']


def test_one_crashing_input_does_not_hide_the_others(repo: Path) -> None:
    _write_corpus(repo, "mod.crashy.jsonl", [
        {"args": ["exit"]}, {"args": ["die"]}, {"args": ["python a.py"]},
    ])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "corpus")
    _change(repo, 'return cmd.startswith("python")\n\n\ndef chatty',
            'return False\n\n\ndef chatty')
    reports = {r.name: r for r in _reports(repo)}
    report = reports["mod.crashy.jsonl"]
    assert report.note == ""
    assert report.changes == ['LOST ["python a.py"]: {"value": true} -> {"value": false}']
    assert flip.main(["--repo", str(repo), "--base", "main"]) == 1


def test_crash_answers_are_recorded(repo: Path) -> None:
    _write_corpus(repo, "mod.crashy.jsonl", [
        {"args": ["exit"], "expect": "never"}, {"args": ["die"], "expect": "never"},
        {"args": ["python a.py"], "expect": True},
    ])
    failures = {r.name: r for r in _reports(repo, all_corpora=True)}["mod.crashy.jsonl"]
    assert failures.expect_failures[0].endswith('got {"error": "SystemExit"}')
    assert failures.expect_failures[1].endswith('got {"error": "Exit 4"}')
    assert len(failures.expect_failures) == 2


def test_printed_output_cannot_shift_answers(repo: Path) -> None:
    _write_corpus(repo, "mod.chatty.jsonl", [{"args": ["a"]}, {"args": ["zz"]}])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "corpus")
    _change(repo, 'return cmd == "zz"', 'return cmd == "a"')
    reports = {r.name: r for r in _reports(repo, case_timeout=5.0)}
    assert sorted(reports["mod.chatty.jsonl"].changes) == [
        'GAINED ["a"]: {"value": false} -> {"value": true}',
        'LOST ["zz"]: {"value": true} -> {"value": false}',
    ]


def test_the_function_sees_an_empty_stdin(repo: Path) -> None:
    _write_corpus(repo, "mod.reads.jsonl", [{"args": ["x"], "expect": ""}])
    reports = {r.name: r for r in _reports(repo, all_corpora=True, case_timeout=5.0)}
    assert reports["mod.reads.jsonl"].clean


def test_lost_and_gained_answers_are_reported(repo: Path) -> None:
    _change(repo, 'return cmd.startswith("python")',
            'return cmd.startswith("python ") or cmd == "ls"')
    (report,) = _reports(repo)
    tags = sorted(line.split()[0] for line in report.changes)
    assert tags == ["GAINED", "LOST"]
    assert any("word boundary" in line for line in report.changes)
    # The pinned answer for "ls" no longer holds either.
    assert len(report.expect_failures) == 1 and '"ls"' in report.expect_failures[0]
    assert flip.main(["--repo", str(repo), "--base", "main"]) == 1


def test_exceptions_are_answers_too(repo: Path) -> None:
    _change(repo, 'return cmd.startswith("python")', 'return cmd.startswith(None)')
    (report,) = _reports(repo)
    assert all('"TypeError"' in line for line in report.changes)
    assert len(report.changes) == 3


def test_a_hang_is_recorded_and_later_inputs_still_run(repo: Path) -> None:
    _write_corpus(repo, "mod.classify.jsonl", [
        {"args": ["hang"]},
        {"args": ["python x.py"], "expect": True},
    ])
    _change(repo, "time.sleep(60)", "return False")
    (report,) = _reports(repo, case_timeout=1.0)
    assert _answers(report) == ['CHANGED ["hang"]: {"error": "Timeout"} -> {"value": false}']
    assert report.expect_failures == []


def test_tmpdir_placeholder_is_the_same_path_for_both_versions(repo: Path) -> None:
    _write_corpus(repo, "mod.where.jsonl", [{"args": ["@TMPDIR@/a"]}])
    path = repo / flip.SCRIPTS_REL / "mod.py"
    path.write_text(path.read_text() + "\n# touched\n")
    reports = {r.name: r for r in _reports(repo)}
    assert reports["mod.where.jsonl"].clean


def test_new_module_has_no_base_to_compare(repo: Path) -> None:
    scripts = repo / flip.SCRIPTS_REL
    (scripts / "fresh.py").write_text("def g(x):\n    return x * 2\n")
    _write_corpus(repo, "fresh.g.jsonl", [{"args": [2], "expect": 4}])
    reports = {r.name: r for r in _reports(repo)}
    assert reports["fresh.g.jsonl"].clean
    assert "no base version" in reports["fresh.g.jsonl"].note


def test_missing_function_is_a_setup_error(repo: Path) -> None:
    _write_corpus(repo, "mod.nothing.jsonl", [{"args": [1]}])
    _change(repo, "import time", "import time  # touched")
    with pytest.raises(flip.SetupError):
        _reports(repo)
    assert flip.main(["--repo", str(repo), "--base", "main"]) == 2


def test_neither_version_writes_bytecode_into_the_tree(repo: Path) -> None:
    _change(repo, "import time", "import time  # touched")
    _reports(repo)
    assert not list((repo / flip.SCRIPTS_REL).rglob("__pycache__"))


def test_a_base_that_exists_but_cannot_run_is_an_error(repo: Path) -> None:
    scripts = repo / flip.SCRIPTS_REL
    (scripts / "broken.py").write_text("import not_installed_anywhere\n\ndef g(x):\n    return x\n")
    _write_corpus(repo, "broken.g.jsonl", [{"args": [1], "expect": 1}])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "broken base")
    (scripts / "broken.py").write_text("def g(x):\n    return x\n")
    # HEAD holds the broken base; main (the merge base) has no broken.py.
    with pytest.raises(flip.SetupError, match="base version could not run"):
        _reports(repo, base="HEAD")
    assert flip.main(["--repo", str(repo), "--base", "HEAD"]) == 2


def test_a_function_added_to_an_existing_module_has_no_base(repo: Path) -> None:
    _change(repo, "def where(path):", "def added(x):\n    return x\n\n\ndef where(path):")
    _write_corpus(repo, "mod.added.jsonl", [{"args": [3], "expect": 3}])
    reports = {r.name: r for r in _reports(repo)}
    assert reports["mod.added.jsonl"].clean
    assert "no base version" in reports["mod.added.jsonl"].note


def test_answers_are_compared_with_their_json_types(repo: Path) -> None:
    _write_corpus(repo, "mod.classify.jsonl", [{"args": ["python a.py"], "expect": True}])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "corpus")
    _change(repo, 'return cmd.startswith("python")\n\ndef where',
            'return int(cmd.startswith("python"))\n\ndef where')
    (report,) = [r for r in _reports(repo) if r.name == "mod.classify.jsonl"]
    assert _answers(report) == ['LOST ["python a.py"]: {"value": true} -> {"value": 1}']
    assert len(report.expect_failures) == 1


def test_an_empty_corpus_is_an_error(repo: Path) -> None:
    _write_corpus(repo, "mod.classify.jsonl", [])
    with pytest.raises(flip.SetupError, match="no inputs"):
        _reports(repo)


def test_the_case_budget_starts_at_readiness_not_after_the_startup_allowance(repo: Path) -> None:
    _change(repo, 'if cmd == "hang":\n        time.sleep(60)',
            'if cmd == "hang":\n        time.sleep(60)\n    if cmd == "slow":\n        time.sleep(1.5)')
    _write_corpus(repo, "mod.classify.jsonl", [{"args": ["slow"]}, {"args": ["python a.py"]}])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "slow base")
    _change(repo, "time.sleep(1.5)", "time.sleep(1.5)  # touched")
    (report,) = [r for r in _reports(repo, base="HEAD", case_timeout=0.5)
                 if r.name == "mod.classify.jsonl"]
    # Both versions time out on the slow first input; the next input still runs.
    assert report.clean
    head = flip._run(repo / flip.SCRIPTS_REL, "mod", "classify",
                     repo / flip.CORPORA_REL / "mod.classify.jsonl",
                     repo, sys.executable, 2, 0.5)
    assert head == [{"error": "Timeout"}, {"value": True}]


def test_inputs_deleted_from_a_corpus_are_reported(repo: Path) -> None:
    _write_corpus(repo, "mod.classify.jsonl", [{"args": ["python run.py"], "expect": True}])
    reports = {r.name: r for r in _reports(repo)}
    removed = reports["mod.classify.jsonl"].changes
    assert sorted(removed) == [
        'REMOVED ["ls"]: no longer in the corpus',
        'REMOVED ["pythonic run.py"] (word boundary): no longer in the corpus',
    ]


def test_a_deleted_corpus_is_reported(repo: Path) -> None:
    (repo / flip.CORPORA_REL / "mod.classify.jsonl").unlink()
    (report,) = _reports(repo)
    assert report.changes == [
        "REMOVED corpus mod.classify.jsonl: every earlier input is gone"]
    assert flip.main(["--repo", str(repo), "--base", "main"]) == 1


@pytest.mark.parametrize("row, message", [
    ({"args": None}, "args must be a list"),
    ({"args": [], "kwargs": []}, "kwargs must be an object"),
    ({"args": [], "typo": 1}, "a row is an object"),
    (["not", "an", "object"], "a row is an object"),
])
def test_malformed_rows_are_rejected_before_anything_runs(
        repo: Path, row: object, message: str) -> None:
    corpora = repo / flip.CORPORA_REL
    (corpora / "mod.classify.jsonl").write_text(json.dumps(row) + "\n")
    with pytest.raises(flip.SetupError, match=message):
        _reports(repo, all_corpora=True)


def test_dotted_module_names_are_rejected(repo: Path) -> None:
    _write_corpus(repo, "pkg.mod.f.jsonl", [{"args": [1]}])
    with pytest.raises(flip.SetupError, match="top-level module"):
        _reports(repo, all_corpora=True)


def test_line_separators_inside_json_strings_are_one_record(repo: Path) -> None:
    _write_corpus(repo, "mod.classify.jsonl", [
        {"args": ["python a b.py"], "expect": True},
        {"args": ["x y"], "expect": False},
    ])
    raw = (repo / flip.CORPORA_REL / "mod.classify.jsonl").read_text(encoding="utf-8")
    assert " " in raw or "\\u2028" in raw
    # Write the separators literally, as a JSON encoder may leave them.
    (repo / flip.CORPORA_REL / "mod.classify.jsonl").write_text(
        raw.replace("\\u2028", " ").replace("\\u2029", " "), encoding="utf-8")
    (report,) = _reports(repo, all_corpora=True)
    assert report.inputs == 2
    assert _answers(report) == [] and report.expect_failures == []
