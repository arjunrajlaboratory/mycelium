"""Fast unit, negative, and CLI tests for tools/session_trace_replay.py.

Note: The full curated multi-event trace corpus under
``skills/core/scripts/testdata/traces/`` is executed in parallel by
``skills/core/scripts/test_e2e_full_lifecycle.py`` (``pytest.mark.platform``,
xdist + 2-way macOS sharding) so sequential ``pytest -q tools`` stays fast.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import session_trace_replay as replay  # noqa: E402


TRACE_FILES = replay.discover_traces([replay.TRACES_DIR])


def test_curated_traces_exist_and_validate() -> None:
    assert len(TRACE_FILES) >= 4, f"Expected >= 4 curated trace fixtures under {replay.TRACES_DIR}"
    for path in TRACE_FILES:
        doc = json.loads(path.read_text(encoding="utf-8"))
        replay.validate_trace(doc)


def test_replay_detects_violated_stop_and_codex_apply_patch_edit_work(tmp_path: Path) -> None:
    """Negative + P1-3 test: Codex apply_patch edit of a project code file earns edit-work
    credit in mycelium-activity-tracker.sh and blocks Stop when .living/ is untouched."""
    bad_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "codex-apply-patch-edit-work",
        "host": "codex",
        "repo_files": {
            "analysis/demo/mod.py": "VALUE = 1\n",
        },
        "events": [
            {"type": "session_start", "session_id": "edit-work-1", "source": "startup"},
            {
                "type": "edit",
                "session_id": "edit-work-1",
                "path": "analysis/demo/mod.py",
                "content": "VALUE = 2\n",
            },
            {"type": "stop", "session_id": "edit-work-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "edit-work-1", "index": 0, "decision": "accept"}],
        },
    }
    res = replay.replay_trace_dict(bad_doc, work_dir=tmp_path / "edit-work")
    assert not res.passed
    assert any("expected 'accept', got 'block'" in f for f in res.failures), res.failures


def test_forbid_helper_skips_fails_on_redacted_helper_skip(tmp_path: Path) -> None:
    """Negative test (P1-1): forbid_helper_skips must catch a skipped .mycelium/helper.py
    command even after allowlist-v1 redacts bash_cmd in the committed manifest."""
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "helper-skip-negative",
        "host": "codex",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "hskip-1", "source": "startup"},
            {
                "type": "bash",
                "session_id": "hskip-1",
                "command": "python3 \"$UNSET_HELPER_ROOT/.mycelium/helper.py\" --version",
                "expect_exit": None,
            },
            {
                "type": "edit",
                "session_id": "hskip-1",
                "path": ".living/learnings.md",
                "append": "\n### [2026-12-20] Helper skip probe\n- **Rule**: ok\n",
            },
            {"type": "write_handoff", "session_id": "hskip-1"},
            {"type": "stop", "session_id": "hskip-1", "retry": False},
        ],
        "expectations": {
            "expected_manifest_count": 1,
            "forbid_helper_skips": True,
        },
    }
    # Force an unreadable-variable skip on a helper-referencing command with exit 0 by wrapping
    # a fallback `|| true` after an unresolved helper path.
    doc["events"][1]["command"] = "python3 \"$UNSET_HELPER_ROOT/.mycelium/helper.py\" || true"
    res = replay.replay_trace_dict(doc, work_dir=tmp_path / "hskip")
    assert not res.passed
    assert any("unexpected skips on .mycelium/helper.py" in f for f in res.failures), res.failures


def test_replay_handles_relative_work_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-5 test: passing a relative work_dir resolves paths cleanly before invoking hooks."""
    monkeypatch.chdir(tmp_path)
    doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "relative-work-dir",
        "host": "claude",
        "repo_files": {},
        "events": [
            {"type": "session_start", "session_id": "rel-1", "source": "startup"},
            {"type": "read", "session_id": "rel-1", "path": ".living/INDEX.md"},
            {"type": "stop", "session_id": "rel-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "rel-1", "index": 0, "decision": "accept"}],
            "require_io_notes_empty": True,
        },
    }
    res = replay.replay_trace_dict(doc, work_dir=Path("nested/rel-replay"))
    assert res.passed, res.failures


@pytest.mark.parametrize(
    "mutator,match",
    [
        (lambda d: d.update({"schema_version": "wrong/0"}), "Unsupported schema_version"),
        (lambda d: d.update({"host": "unknown-host"}), "Unsupported host"),
        (lambda d: d["repo_files"].update({"../escape.py": "x"}), "path traversal"),
        (lambda d: d["repo_files"].update({"/abs.py": "x"}), "safe relative path"),
        (lambda d: d["events"][0].update({"session_id": "../escape"}), "invalid session_id"),
        (lambda d: d["events"][0].update({"session_id": "/abs/sid"}), "invalid session_id"),
        (lambda d: d["events"].append({"type": "edit", "session_id": "s1", "path": "a.py", "content": 123}), "must be a string"),
        (lambda d: d["events"].append({"type": "write_handoff", "session_id": "s1", "content": 123}), "must be a string"),
        (lambda d: d["expectations"].update({"bogus_key": True}), "Unknown expectation key"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": -1, "decision": "accept"}]}), "non-negative int"),
        (lambda d: d["expectations"].update({"stop_decisions": [{"session_id": "s1", "index": 0, "decision": "maybe"}]}), "accept.*block"),
        (lambda d: d["events"].append({"type": "bogus", "session_id": "s1"}), "unsupported"),
    ],
)
def test_validate_trace_rejects_malformed_specs(mutator, match: str) -> None:
    base = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "valid",
        "host": "codex",
        "repo_files": {},
        "events": [{"type": "session_start", "session_id": "s1"}],
        "expectations": {},
    }
    mutator(base)
    with pytest.raises(replay.TraceValidationError, match=match):
        replay.validate_trace(base)


def test_cli_json_output_on_single_trace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mini = tmp_path / "mini_trace.json"
    mini.write_text(
        json.dumps(
            {
                "schema_version": replay.SCHEMA_VERSION,
                "name": "mini-cli-trace",
                "host": "claude",
                "repo_files": {},
                "events": [
                    {"type": "session_start", "session_id": "cli-1", "source": "startup"},
                    {"type": "read", "session_id": "cli-1", "path": ".living/INDEX.md"},
                    {"type": "stop", "session_id": "cli-1", "retry": False},
                ],
                "expectations": {
                    "stop_decisions": [{"session_id": "cli-1", "index": 0, "decision": "accept"}],
                    "require_io_notes_empty": True,
                },
            }
        ),
        encoding="utf-8",
    )
    rc = replay.main(["--json", str(mini)])
    assert rc == 0
    captured = capsys.readouterr()
    rows = json.loads(captured.out)
    assert len(rows) == 1
    assert rows[0]["passed"] is True
    assert rows[0]["name"] == "mini-cli-trace"
