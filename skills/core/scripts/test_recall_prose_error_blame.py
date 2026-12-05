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


# --- Precision: details that are part of the message tell errors apart -------------------

IMPORT_ALPHA = "ImportError: cannot import name 'Widget' from 'alpha'"
IMPORT_BETA = "ImportError: cannot import name 'Widget' from 'beta'"


@pytest.mark.parametrize("prose,anchor", [
    (f"Running it raises {IMPORT_ALPHA} when the old alpha package is installed.",
     "importerror: cannot import name 'widget' from 'alpha'"),
    (f"{IMPORT_ALPHA} (/opt/alpha/__init__.py) means alpha is too old.",
     "importerror: cannot import name 'widget' from 'alpha' (/opt/alpha/__init__.py) means alpha is too old"),
    ("ModuleNotFoundError: No module named 'alpha.widgets' in the base env",
     "modulenotfounderror: no module named 'alpha.widgets'"),
    ("FileNotFoundError: [Errno 2] No such file or directory: 'data/raw/a.csv' when the export is skipped.",
     "filenotfounderror: [errno 2] no such file or directory: 'data/raw/a.csv'"),
    ("FileNotFoundError: No such file or directory: 'my data. v2.csv' in the run",
     "filenotfounderror: no such file or directory: 'my data. v2.csv'"),
])
def test_a_prose_anchor_keeps_what_is_part_of_the_message(prose: str, anchor: str) -> None:
    assert errors(prose) == [anchor]


@pytest.mark.parametrize("anchor_prose,error,match", [
    (f"It raises {IMPORT_ALPHA} when alpha is old.", IMPORT_ALPHA, True),
    (f"It raises {IMPORT_ALPHA} when alpha is old.", IMPORT_BETA, False),
    ("ModuleNotFoundError: No module named 'alpha' in the base env",
     "ModuleNotFoundError: No module named 'alpha'", True),
    ("ModuleNotFoundError: No module named 'alpha' in the base env",
     "ModuleNotFoundError: No module named 'alphabet'", False),
    ("ModuleNotFoundError: No module named 'alpha' in the base env",
     "ModuleNotFoundError: No module named 'alpha.widgets'", False),
    ("FileNotFoundError: [Errno 2] No such file or directory: 'data/raw/a.csv' when the export is skipped.",
     "FileNotFoundError: [Errno 2] No such file or directory: 'data/raw/a.csv'", True),
    ("FileNotFoundError: [Errno 2] No such file or directory: 'data/raw/a.csv' when the export is skipped.",
     "FileNotFoundError: [Errno 2] No such file or directory: 'data/raw/b.csv'", False),
    ("FileNotFoundError: data/raw/a.csv in the QC step", "FileNotFoundError: data/raw/a.csv.gz", False),
    ("FileNotFoundError: data/raw/a.csv in the QC step", "FileNotFoundError: data/raw/a.csv\n", True),
])
def test_an_anchor_matches_only_its_own_error(anchor_prose: str, error: str, match: bool) -> None:
    (anchor,) = errors(anchor_prose)
    assert mi.error_text_contains(error.lower(), anchor) is match


def test_an_error_anchor_never_matches_inside_another_word() -> None:
    assert not mi.error_text_contains("valueerror: sample sheet is missing lane 3.",
                                      "error: sample sheet is missing lane 3")
    assert mi.error_text_contains("error: sample sheet is missing lane 3.\n", "error: sample sheet is missing lane 3")


IMPORT_RULE = (f"- **Rule:** Pin alpha to 2.x; with alpha 1.x the run raises {IMPORT_ALPHA} "
               "when it starts.\n")


def import_traceback(module: str) -> str:
    return ("Traceback (most recent call last):\n"
            '  File "analysis/qc/run_qc.py", line 1, in <module>\n'
            f"    from {module} import Widget\n"
            f"ImportError: cannot import name 'Widget' from '{module}' (/opt/{module}/__init__.py)")


def fail_twice_with(repo: Path, sid: str, error: str) -> dict:
    for _ in range(2):
        ar.run_active_recall({"cwd": str(repo), "hook_event_name": "PostToolUseFailure", "session_id": sid,
                              "tool_name": "Bash", "tool_input": {"command": QC}, "error": "Exit code 1\n" + error})
    res = ra.evaluate_session(repo, sid, update_ledger=False)
    return {e["entry_id"]: e["outcome"] for e in res["evaluated"]}


def test_an_import_failure_from_another_module_is_never_blamed(repo) -> None:
    r = repo(IMPORT_RULE)
    assert fail_twice_with(r, "s-alpha", import_traceback("alpha")).get("L-1") == "post_injection_error"
    assert fail_twice_with(r, "s-beta", import_traceback("beta")).get("L-1") != "post_injection_error"


# --- A message that is a single quoted value ends at its closing quote ----------------------

BATCH_RULE = "- **Rule:** A KeyError: 'batch' means the manifest skipped that column; re-export it.\n"


def batch_traceback(key: str = "batch") -> str:
    return ("Traceback (most recent call last):\n"
            '  File "analysis/qc/run_qc.py", line 4, in <module>\n'
            f"    frame['{key}']\nKeyError: '{key}'")


@pytest.mark.parametrize("prose,anchor", [
    ("A KeyError: 'batch' means the manifest skipped that column.", "keyerror: 'batch'"),
    ("KeyError: 'batch' is raised until the manifest is re-exported", "keyerror: 'batch'"),
    ('KeyError: "batch" shows up when the manifest skipped it', 'keyerror: "batch"'),
    ("TypeError: 'NoneType' object is not subscriptable when the frame is empty",
     "typeerror: 'nonetype' object is not subscriptable"),
    ("AttributeError: 'DataFrame' object has no attribute 'umi' means the column was renamed",
     "attributeerror: 'dataframe' object has no attribute 'umi'"),
    ("KeyError: ['sample_column'] means the sheet uses the old header",
     "keyerror: ['sample_column']"),
    ("The loader raises `KeyError: ['sample_column']` when the sheet uses the old header.",
     "keyerror: ['sample_column']"),
])
def test_a_quoted_value_ends_where_the_message_grammar_ends(prose: str, anchor: str) -> None:
    assert errors(prose) == [anchor]


def test_a_lesson_naming_a_quoted_key_is_found_for_its_traceback(tmp_path: Path) -> None:
    living = tmp_path / "repo/.living"
    living.mkdir(parents=True)
    (living / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-21] Manifest columns\n- **Category:** failure\n" + BATCH_RULE +
        "- **Tags:** manifest\n", encoding="utf-8")
    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db)
    res = mi.query_index(living, mode="anchor", error=batch_traceback(), db_path=db)
    hit = next((m for m in res["matches"] if m["entry_id"] == "L-1"), None)
    assert hit is not None, res["matches"]
    assert any(str(r).startswith("error:keyerror: 'batch'") for r in hit["matched_by"]), hit["matched_by"]
    other = mi.query_index(living, mode="anchor", error=batch_traceback("batch_id"), db_path=db)
    assert not any(str(r).startswith("error:") for m in other["matches"] for r in m["matched_by"])


def test_a_repeated_quoted_key_traceback_is_blamed_on_the_lesson_that_explains_it(repo) -> None:
    r = repo(BATCH_RULE)
    assert fail_twice_with(r, "s-batch", batch_traceback()).get("L-1") == "post_injection_error"
    assert fail_twice_with(r, "s-batch-id", batch_traceback("batch_id")).get("L-1") != "post_injection_error"


def test_the_import_pair_still_never_cross_matches() -> None:
    (alpha,) = errors(f"It raises {IMPORT_ALPHA} means alpha is too old.")
    assert alpha == "importerror: cannot import name 'widget' from 'alpha'"
    assert mi.error_text_contains(IMPORT_ALPHA.lower() + " (/opt/alpha/__init__.py)", alpha)
    assert not mi.error_text_contains(IMPORT_BETA.lower() + " (/opt/beta/__init__.py)", alpha)


LABEL_ASSIGNED = "SyntaxError: name 'label' is assigned to before global declaration"
LABEL_USED = "SyntaxError: name 'label' is used prior to global declaration"


def label_traceback(message: str) -> str:
    return ('  File "analysis/qc/run_qc.py", line 9\n    global label\n    ^^^^^^^^^^^^\n' + message)


@pytest.mark.parametrize("lesson", [
    f"- **Rule:** Python stops with `{LABEL_ASSIGNED}`; move the global line up.\n",
    f"- **Rule:** Python stops with {LABEL_ASSIGNED} when the global line comes late.\n",
])
def test_the_text_after_a_quoted_name_tells_two_errors_apart(repo, lesson: str) -> None:
    """Cut at 'label', both lessons' anchors also matched the different error 'is used prior to'."""
    assert errors(lesson) == [LABEL_ASSIGNED.lower()]
    r = repo(lesson)
    assert fail_twice_with(r, "s-assigned", label_traceback(LABEL_ASSIGNED)).get("L-1") == "post_injection_error"
    assert fail_twice_with(r, "s-used", label_traceback(LABEL_USED)).get("L-1") != "post_injection_error"


def test_a_conjunction_before_another_quoted_value_is_part_of_the_message() -> None:
    """Cut at 'batch', the anchor also matched the error about 'schema'."""
    mode = "ValueError: invalid 'batch' when 'mode' is strict"
    schema = "ValueError: invalid 'batch' when 'schema' is strict"
    (anchor,) = errors(f"The loader raises {mode}. Set the mode first.")
    assert anchor == mode.lower()
    assert mi.error_text_contains(mode.lower(), anchor)
    assert not mi.error_text_contains(schema.lower(), anchor)


@pytest.mark.parametrize("lesson,anchor", [
    # A code span is the lesson's own copy of the error: kept whole, prose words and all.
    ("Python stops with `KeyError: 'batch' if missing` here.", "keyerror: 'batch' if missing"),
    # In prose, words that may be more of the message keep the anchor whole.
    ("A KeyError: 'batch' was not found here", "keyerror: 'batch' was not found here"),
    ("A KeyError: 'batch', which means the manifest is old", "keyerror: 'batch'"),
    # A comma and advice after the value is the lesson talking.
    ("The loader hit KeyError: 'batch', so regenerate the manifest.", "keyerror: 'batch'"),
    ("The loader hit KeyError: 'batch', then stopped.", "keyerror: 'batch'"),
    ("The loader hit KeyError: 'batch', because the manifest is old.", "keyerror: 'batch'"),
    # A conjunction with no quoted value after it is the lesson too.
    ("A KeyError: 'batch' if the manifest is old", "keyerror: 'batch'"),
])
def test_only_clear_explanation_ends_an_anchor_at_a_quoted_value(lesson: str, anchor: str) -> None:
    assert errors(lesson) == [anchor]


# --- Diagnostic codes are not bare exceptions ------------------------------------------------

@pytest.mark.parametrize("signature,lesson,blamed", [
    ("out_of_memory", "The job wrapper reports OUT_OF_MEMORY when the batch is too large.", True),
    ("node_fail", "A NODE_FAIL means the scheduler lost the node.", True),
    ("assertionerror", "An AssertionError here means counts are empty.", False),
    ("keyboardinterrupt", "KeyboardInterrupt means someone stopped it.", False),
    ("systemexit", "A SystemExit from the CLI wrapper.", False),
    ("stopiteration", "StopIteration from an empty reader.", False),
    ("userwarning", "UserWarning about dtypes.", False),
    ("exception", "A bare Exception from the plugin loader.", False),
    ("builtins.exception", "A bare Exception from the plugin loader.", False),
])
def test_only_a_message_less_exception_name_is_a_bare_exception(signature: str, lesson: str, blamed: bool) -> None:
    assert ar._matched_error({"title": "x", "rule_summary": lesson}, signature) is blamed


# --- A traceback ending in a bare exception ------------------------------------------------

BARE = ("Traceback (most recent call last):\n"
        '  File "analysis/qc/run_qc.py", line 2, in <module>\n'
        "    assert counts.sum() > 0\n"
        "AssertionError")


def test_a_bare_exception_signature_is_its_name() -> None:
    assert ar.extract_error_signature("Exit code 1\n" + BARE) == "assertionerror"
    assert ar.extract_error_signature(BARE + "\n") == "assertionerror"


def test_a_bare_exception_names_no_lesson() -> None:
    """Every lesson mentioning AssertionError would otherwise be blamed for any assertion."""
    lesson = {"title": "QC counts", "rule_summary": "An AssertionError here means counts are empty."}
    assert not ar._matched_error(lesson, "assertionerror")
    assert ar._matched_error({"title": "x", "rule_summary": "raises keyerror: 'umi_count' early"},
                             "keyerror: 'umi_count'")
    assert not ar._matched_error({"title": "x", "rule_summary": "raises keyerror: 'umi_count_raw' early"},
                                 "keyerror: 'umi_count'")


def test_a_signature_cut_at_its_limit_still_matches_the_lesson_that_quotes_it_whole() -> None:
    message = "ValueError: " + "the sample sheet lists lanes that the flow cell does not have " * 3
    signature = ar.extract_error_signature("Traceback (most recent call last):\n" + message)
    assert len(signature) == ar._SIGNATURE_MAX
    assert ar._matched_error({"title": "x", "rule_summary": message}, signature)


@pytest.mark.parametrize("prints_traceback,outcome", [(True, "recovered_unverifiable"),
                                                       (False, "verified_crash_resolved")])
def test_a_pass_that_still_prints_the_bare_traceback_earns_no_credit(repo, prints_traceback, outcome) -> None:
    r = repo(PROSE_RULE)
    sid = "s-bare"
    run = {"cwd": str(r), "session_id": sid, "tool_name": "Bash", "tool_input": {"command": QC}}
    ar.run_active_recall({**run, "hook_event_name": "PostToolUseFailure", "error": "Exit code 1\n" + BARE})
    target = r / "analysis/qc/run_qc.py"
    ar.run_active_recall({"cwd": str(r), "session_id": sid, "hook_event_name": "PreToolUse", "tool_name": "Edit",
                          "tool_input": {"file_path": str(target), "old_string": "a", "new_string": "b"}})
    target.write_text("# fixed\n", encoding="utf-8")
    stdout = ("warning: retried after\n" + BARE + "\n" if prints_traceback else "") + "qc ok\n"
    ar.run_active_recall({**run, "hook_event_name": "PostToolUse",
                          "tool_response": {"stdout": stdout, "stderr": "", "interrupted": False,
                                            "isImage": False, "noOutputExpected": False}})
    events = (r / ".mycelium/sessions" / sid / "active-recall-events.jsonl").read_text(encoding="utf-8")
    assert f'"event": "{outcome}"' in events, events[-600:]
