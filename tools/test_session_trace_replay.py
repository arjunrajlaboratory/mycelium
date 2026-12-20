"""Tests for tools/session_trace_replay.py and curated session trace fixtures."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import session_trace_replay as replay  # noqa: E402


TRACE_FILES = replay.discover_traces([replay.TRACES_DIR])


def test_curated_traces_exist() -> None:
    assert len(TRACE_FILES) >= 4, f"Expected >= 4 curated trace fixtures under {replay.TRACES_DIR}"


@pytest.mark.parametrize("trace_path", TRACE_FILES, ids=[p.stem for p in TRACE_FILES])
def test_curated_session_trace_replay(trace_path: Path, tmp_path: Path) -> None:
    res = replay.replay_trace_file(trace_path, work_dir=tmp_path / trace_path.stem)
    assert res.passed, f"{trace_path.name} failed:\n" + "\n".join(res.failures)


def test_replay_detects_violated_expectation(tmp_path: Path) -> None:
    """Negative test: replay harness must fail when a trace expectation is violated."""
    bad_doc = {
        "schema_version": replay.SCHEMA_VERSION,
        "name": "negative-post-note-expectation",
        "host": "codex",
        "repo_files": {
            "data/raw/s.csv": "id,v\n1,2\n",
            "analysis/demo/check.py": "from pathlib import Path\nPath('analysis/demo/out.txt').write_text(Path('data/raw/s.csv').read_text(encoding='utf-8'), encoding='utf-8')\n",
        },
        "events": [
            {"type": "session_start", "session_id": "neg-1", "source": "startup"},
            {"type": "edit", "session_id": "neg-1", "path": ".living/decisions.md", "append": "\n### [2026-12-20] Note\n- **Decision**: ok\n"},
            {"type": "bash", "session_id": "neg-1", "command": "python3 analysis/demo/check.py"},
            {"type": "stop", "session_id": "neg-1", "retry": False},
        ],
        "expectations": {
            "stop_decisions": [{"session_id": "neg-1", "index": 0, "decision": "accept"}],
        },
    }
    res = replay.replay_trace_dict(bad_doc, work_dir=tmp_path / "neg")
    assert not res.passed
    assert any("expected 'accept', got 'block'" in f for f in res.failures), res.failures


@pytest.mark.parametrize(
    "mutator,match",
    [
        (lambda d: d.update({"schema_version": "wrong/0"}), "Unsupported schema_version"),
        (lambda d: d.update({"host": "unknown-host"}), "Unsupported host"),
        (lambda d: d["repo_files"].update({"../escape.py": "x"}), "path traversal"),
        (lambda d: d["repo_files"].update({"/abs.py": "x"}), "safe relative path"),
        (lambda d: d["expectations"].update({"bogus_key": True}), "Unknown expectation key"),
        (lambda d: d["events"].append({"type": "bogus", "session_id": "s"}), "unsupported"),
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
