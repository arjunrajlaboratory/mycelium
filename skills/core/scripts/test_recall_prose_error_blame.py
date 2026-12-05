"""A lesson that names a Python error mid-sentence is blamed when that error repeats.

Two gaps kept error-text blame from firing on tracebacks unless the lesson put the error in
backticks:
- the failure's signature was the traceback header ("traceback (most recent call last):"),
  never the final exception line, so the title/rule fallback could not match it;
- an error anchor taken from lesson prose ran to the end of the line ("keyerror: 'umi_count'
  from analysis/qc/run_qc.py ..."), so it was never a substring of the real error.

Repeated identical failures were then recorded as injected-but-unresolved instead of a
post-injection error, and never escalated. Lessons, paths and errors here are synthetic.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import memory_index as mi  # noqa: E402
import recall_attribution as ra  # noqa: E402

pytestmark = pytest.mark.platform

QC = "python3 analysis/qc/run_qc.py"


def traceback(key: str, *, qualified: str = "") -> str:
    return ("Traceback (most recent call last):\n"
            '  File "analysis/qc/run_qc.py", line 4, in <module>\n'
            "    counts = frame['umi_count']\n"
            f"{qualified}KeyError: '{key}'")


# --- Unit: the signature and the anchors -------------------------------------------------


def test_a_traceback_signature_is_its_final_exception_line() -> None:
    assert ar.extract_error_signature("Exit code 1\n" + traceback("umi_count")) == "keyerror: 'umi_count'"


def test_a_qualified_or_chained_traceback_keeps_the_last_exception_unqualified() -> None:
    chained = (traceback("a") + "\n\nDuring handling of the above exception, another exception occurred:\n\n"
               "Traceback (most recent call last):\n  File \"x.py\", line 2, in <module>\n"
               "pandas.errors.ParserError: Error tokenizing data. C error: Expected 3 fields")
    assert ar.extract_error_signature(chained) == "parsererror: error tokenizing data. c error: expected 3 fields"
    assert ar.extract_error_signature(traceback("b", qualified="builtins.")) == "keyerror: 'b'"


def test_a_traceback_without_a_final_exception_line_keeps_the_old_signature() -> None:
    assert ar.extract_error_signature("Traceback (most recent call last):\n  File \"x.py\", line 1") == \
        "traceback (most recent call last):"


@pytest.mark.parametrize("header", ["Exit code 1\n", "Exit code: 1\nWall time: 0.2 seconds\nOutput:\n",
                                    "Command exited with code 1.\nCommand output:\n"])
def test_a_host_status_line_is_never_the_signature(header: str) -> None:
    """Antigravity's GENERIC record text (and Claude's or Codex's) starts with the host's own
    status line, which every failure shares; the signature comes from the output."""
    assert ar.extract_error_signature(header + "segmentation failed on tile 4\n") == "segmentation failed on tile 4"
    assert ar.extract_error_signature(header) == ""
    assert ar.extract_error_signature(header + traceback("umi_count")) == "keyerror: 'umi_count'"


def errors(text: str) -> list[str]:
    return [norm for kind, norm, _ in mi.extract_anchors(text) if kind == "error"]


@pytest.mark.parametrize("prose", [
    "A KeyError: 'umi_count' from analysis/qc/run_qc.py means the reader used the wrong column.",
    "A KeyError: 'umi_count' in run_qc.py means the column is umi_count",
    "KeyError: 'umi_count' because data/raw/cells.csv has the column umi_count.",
    "KeyError: 'umi_count' from analysis/qc/run_qc.py: read the umi column as umi_count (uppercase); the",
    "Running it raises `KeyError: 'umi_count'` until the column is renamed.",
])
def test_a_prose_anchor_ends_with_the_exception_message(prose: str) -> None:
    assert errors(prose) == ["keyerror: 'umi_count'"]


@pytest.mark.parametrize("prose,anchor", [
    ("It fails with ValueError: could not convert string to float when the column has NA.",
     "valueerror: could not convert string to float"),
    ("ModuleNotFoundError: No module named scanpy in the base env", "modulenotfounderror: no module named scanpy"),
    ("ERROR: sample sheet is missing lane 3. Re-export it.", "error: sample sheet is missing lane 3"),
])
def test_an_unquoted_message_stops_at_a_prose_boundary(prose: str, anchor: str) -> None:
    assert errors(prose) == [anchor]


def test_a_bare_exception_name_is_never_an_error_anchor() -> None:
    """With the message cut away nothing specific is left; it would match every KeyError."""
    assert errors("A KeyError: in run_qc.py") == []


# --- Through recall: blame for the repeated failure -----------------------------------------

PROSE_RULE = ("- **Rule:** A KeyError: 'umi_count' from analysis/qc/run_qc.py means the reader used the "
              "wrong column name; read the column as umi_count.\n")
PROSE_BODY = ("- **Rule:** Read the counts column under its exported name.\n"
              "- **What happened:** The run died with KeyError: 'umi_count' from analysis/qc/run_qc.py "
              "after the export renamed the column.\n")
BACKTICKED = ("- **Rule:** Read the column as umi_count; otherwise `KeyError: 'umi_count'` from "
              "analysis/qc/run_qc.py.\n")


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")

    def make(lesson_fields: str) -> Path:
        r = tmp_path / "repo"
        (r / ".living").mkdir(parents=True)
        (r / "analysis/qc").mkdir(parents=True)
        (r / "analysis/qc/run_qc.py").write_text("# synthetic\n", encoding="utf-8")
        (r / ".living/learnings.md").write_text(
            "# Learnings\n\n"
            "### [2026-11-20] QC reader and the counts column\n"
            "- **Category:** failure\n" + lesson_fields + "- **Tags:** qc\n", encoding="utf-8")
        (r / ".living/decisions.md").write_text("# Decisions\n", encoding="utf-8")
        (r / ".living/conventions.md").write_text("# Conventions\n", encoding="utf-8")
        return r

    return make


def fail_twice(repo: Path, sid: str, key: str) -> dict:
    for _ in range(2):
        ar.run_active_recall({"cwd": str(repo), "hook_event_name": "PostToolUseFailure", "session_id": sid,
                              "tool_name": "Bash", "tool_input": {"command": QC},
                              "error": "Exit code 1\n" + traceback(key)})
    res = ra.evaluate_session(repo, sid, update_ledger=False)
    return {e["entry_id"]: e["outcome"] for e in res["evaluated"]}


@pytest.mark.parametrize("fields", [PROSE_RULE, PROSE_BODY, BACKTICKED], ids=["rule", "body", "backticked"])
def test_a_repeated_traceback_named_by_the_lesson_is_blamed(repo, fields: str) -> None:
    assert fail_twice(repo(fields), "s-blame", "umi_count").get("L-1") == "post_injection_error"


@pytest.mark.parametrize("key", ["gene_id", "umi_count_raw"])
@pytest.mark.parametrize("fields", [PROSE_RULE, PROSE_BODY, BACKTICKED], ids=["rule", "body", "backticked"])
def test_a_different_key_is_never_blamed_on_the_lesson(repo, fields: str, key: str) -> None:
    """Another key, even one that starts with the lesson's key, is another error."""
    assert fail_twice(repo(fields), "s-other", key).get("L-1") != "post_injection_error"
