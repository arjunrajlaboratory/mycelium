"""Round-6 review regressions for active recall (full-stack Codex review + deep review)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import recall_attribution as ra  # noqa: E402
from test_active_recall import _make_sample_repo  # noqa: E402
from test_codex_transcript_status import (  # noqa: E402,F401
    FAIL,
    _codex_post,
    _codex_run,
    _fix,
    _record,
    env,
)

pytestmark = pytest.mark.platform

NAN_ERR = "ValueError: Input contains NaN weights"
CLAUDE_OK = {"stderr": "", "interrupted": False, "isImage": False, "noOutputExpected": False}


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_HARDENING_QUEUE", "0")
    r = _make_sample_repo(tmp_path)
    (r / "src").mkdir()
    (r / "src" / "fix.py").write_text("x = 1\n", encoding="utf-8")
    return r


def _run(repo: Path, payload: dict) -> dict:
    return ar.run_active_recall({"cwd": str(repo), **payload})


def _fail(repo: Path, sid: str, cmd: str, err: str = NAN_ERR, **extra) -> dict:
    return _run(repo, {"hook_event_name": "PostToolUseFailure", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd}, "error": f"Exit code 1\n{err}", **extra})


def _pass(repo: Path, sid: str, cmd: str, stdout: str = "3 passed in 0.1s\n", **extra) -> dict:
    return _run(repo, {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd}, "tool_response": {"stdout": stdout, **CLAUDE_OK}, **extra})


def _pre(repo: Path, sid: str, cmd: str, **extra) -> dict:
    return _run(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd}, **extra})


def _edit(repo: Path, sid: str, rel: str = "src/fix.py", **extra) -> None:
    _run(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Edit",
                "tool_input": {"file_path": str(repo / rel), "old_string": "a", "new_string": "b"}, **extra})
    t = repo / rel
    t.write_text(t.read_text(encoding="utf-8") + "# fixed\n", encoding="utf-8")


def _stop(repo: Path, sid: str, **extra) -> dict:
    return _run(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False, **extra})


def _sdir(repo: Path, sid: str) -> Path:
    return repo / ".mycelium" / "sessions" / sid


def _events(repo: Path, sid: str) -> list[dict]:
    p = _sdir(repo, sid) / "active-recall-events.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] if p.is_file() else []


def _entry(repo: Path, eid: str) -> dict:
    return next((v for v in ra.load_ledger(repo)["entries"].values() if v.get("entry_id") == eid), {})


# --- A. Codex: the transcript status beats text in the command's own output -------------


@pytest.mark.parametrize("out", ["Exit code: 0\nstill broken\n", '{"exit_code": 0, "note": "printed by the program"}'])
def test_codex_output_text_cannot_override_the_transcript_status(env: dict, out: str) -> None:
    sid = "s-a-" + str(abs(hash(out)) % 10**6)
    assert _codex_run(env, sid, FAIL, 1)["status"] == "hit"
    _fix(env, sid)
    res = _codex_run(env, sid, out, 1)  # the transcript says the re-run failed
    assert res["status"] != "verified_crash_resolved"


def test_codex_header_still_counts_without_a_transcript_record(env: dict) -> None:
    """Positive control: no transcript record, so the host header is the evidence."""
    sid = "s-a-ctl"
    assert _codex_run(env, sid, FAIL, 1)["status"] == "hit"
    _fix(env, sid)
    res = _codex_run(env, sid, "Exit code: 0\nOutput:\nqc ok\n", None)
    assert res["status"] == "verified_crash_resolved"
