"""Codex Bash PostToolUse carries no exit status; the session transcript does.

Captured record (codex-cli 0.171.0, testdata/codex-0.171-posttooluse-bash.json):
`tool_response` is the output text only, so a silent exit 3 and a silent exit 0 are
identical, but `transcript_path` already holds an `item_completed` CommandExecution
with the hook's `tool_use_id` and the real `exit_code` when the hook runs. Recall reads
that status, so a real Codex fix earns credit and a silent failing re-run stays a
failure. Every negative case is paired with a positive control in the same flow.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import recall_attribution as ra  # noqa: E402
from test_active_recall import _make_sample_repo  # noqa: E402

# One test replays through the real dispatcher and shell hook (spawns bash).
pytestmark = pytest.mark.platform

FIXTURE = json.loads((_SCRIPT_DIR / "testdata" / "codex-0.171-posttooluse-bash.json").read_text(encoding="utf-8"))
NAN_ERR = "ValueError: Input contains NaN weights"
CMD = "python3 scripts/run_quant.py"
PATCH = "*** Begin Patch\n*** Update File: src/fix.py\n@@\n-x = 1\n+x = 2\n*** End Patch\n"
PLUGIN_ROOT = _SCRIPT_DIR.parents[2]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    home = tmp_path / "home"
    codex_home = home / ".codex"
    sessions = codex_home / "sessions" / "2026" / "12" / "01"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.delenv("MYCELIUM_STOP_ACCEPTED", raising=False)
    repo = _make_sample_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "fix.py").write_text("x = 1\n", encoding="utf-8")
    transcript = sessions / "rollout-2026-12-01T16-41-35-01a2338e-511b-7b80-9649-ad5d21616861.jsonl"
    transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": "s"}}) + "\n", encoding="utf-8")
    return {"repo": repo, "transcript": transcript, "home": home, "n": 0}


def _record(env: dict, cmd: str, code: int | None, *, tid: str | None = None, path: Path | None = None) -> str:
    env["n"] += 1
    tid = tid or f"exec-0000000{env['n']}-4a5c-49ce-9c89-cad0f2b5b846"
    rec = json.loads(json.dumps(FIXTURE["transcript_item_completed"]))
    item = rec["payload"]["item"]
    item.update({"id": tid, "command": ["/bin/zsh", "-lc", cmd], "parsed_cmd": [{"type": "unknown", "cmd": cmd}],
                 "status": "completed" if code == 0 else "failed", "exit_code": code})
    with (path or env["transcript"]).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return tid


def _codex_post(env: dict, sid: str, out: str, tid: str, *, cmd: str = CMD, transcript: Path | None = None) -> dict:
    return ar.run_active_recall({
        "cwd": str(env["repo"]), "hook_event_name": "PostToolUse", "session_id": sid, "turn_id": "t-1",
        "model": "gpt-test", "permission_mode": "default", "tool_name": "Bash", "tool_input": {"command": cmd},
        "tool_response": out, "tool_use_id": tid, "transcript_path": str(transcript or env["transcript"]),
    })


def _codex_run(env: dict, sid: str, out: str, code: int | None, **kw) -> dict:
    """A Codex shell call: PreToolUse, the transcript record, then PostToolUse."""
    ar.run_active_recall({"cwd": str(env["repo"]), "hook_event_name": "PreToolUse", "session_id": sid,
                          "tool_name": "Bash", "tool_input": {"command": CMD}})
    tid = _record(env, CMD, code) if code is not None else "exec-missing-0000"
    return _codex_post(env, sid, out, tid, **kw)


def _fix(env: dict, sid: str) -> None:
    ar.run_active_recall({"cwd": str(env["repo"]), "hook_event_name": "PreToolUse", "session_id": sid,
                          "tool_name": "apply_patch", "tool_input": {"command": PATCH}})
    (env["repo"] / "src" / "fix.py").write_text("x = 2\n", encoding="utf-8")


def _stop(env: dict, sid: str) -> None:
    ar.run_active_recall({"cwd": str(env["repo"]), "hook_event_name": "Stop", "session_id": sid})


def _l2(env: dict) -> dict:
    led = ra.load_ledger(env["repo"])
    return next((v for v in led["entries"].values() if v.get("entry_id") == "L-2"), {})


FAIL = f"Traceback (most recent call last):\n{NAN_ERR}\n"


def test_codex_fix_with_transcript_exit_zero_is_credited(env: dict) -> None:
    sid = "s-cx-credit"
    assert _codex_run(env, sid, FAIL, 1)["status"] == "hit"
    _fix(env, sid)
    res = _codex_run(env, sid, "qc ok\n", 0)
    assert res["status"] == "verified_crash_resolved"
    _stop(env, sid)
    rec = _l2(env)
    assert rec.get("verified_crash_resolved") == 1
    assert rec.get("post_injection_error", 0) == 0


def test_codex_silent_nonzero_rerun_is_a_failure_not_a_pass(env: dict) -> None:
    """Exit 3 with no output looks exactly like a pass in tool_response; the transcript says 3."""
    sid = "s-cx-silent"
    for _ in range(2):
        _codex_run(env, sid, FAIL, 1)
    _fix(env, sid)
    res = _codex_run(env, sid, "", 3)
    assert res["status"] != "verified_crash_resolved"
    assert res["status"] != "recovered_unverifiable"
    _stop(env, sid)
    assert _l2(env).get("post_injection_error", 0) >= 1
    # Positive control: the same flow whose re-run exits 0 is credited.
    sid2 = "s-cx-silent-ctl"
    _codex_run(env, sid2, FAIL, 1)
    _fix(env, sid2)
    (env["repo"] / "src" / "fix.py").write_text("x = 3\n", encoding="utf-8")
    assert _codex_run(env, sid2, "", 0)["status"] == "verified_crash_resolved"


def test_codex_without_a_transcript_record_falls_back_to_a_logged_pass(env: dict) -> None:
    sid = "s-cx-missing"
    _codex_run(env, sid, FAIL, 1)
    _fix(env, sid)
    assert _codex_run(env, sid, "qc ok\n", None)["status"] == "recovered_unverifiable"


@pytest.mark.parametrize("where", ["outside_codex_sessions", "symlink"])
def test_transcript_outside_codex_sessions_or_linked_is_ignored(env: dict, tmp_path: Path, where: str) -> None:
    sid = f"s-cx-{where}"
    _codex_run(env, sid, FAIL, 1)
    _fix(env, sid)
    if where == "outside_codex_sessions":
        other = tmp_path / "elsewhere" / "rollout-x.jsonl"
        other.parent.mkdir()
    else:
        real = tmp_path / "elsewhere2" / "rollout-y.jsonl"
        real.parent.mkdir()
        real.write_text("", encoding="utf-8")
        other = env["transcript"].parent / "rollout-link.jsonl"
        other.symlink_to(real)
    tid = _record(env, CMD, 0, path=other.resolve() if where == "symlink" else other)
    res = _codex_post(env, sid, "qc ok\n", tid, transcript=other)
    assert res["status"] == "recovered_unverifiable"  # read nothing: no credit
    # Positive control: the same record in the real transcript is read.
    _record(env, CMD, 0, tid=tid)
    sid2 = sid + "-ctl"
    _codex_run(env, sid2, FAIL, 1)
    _fix(env, sid2)
    (env["repo"] / "src" / "fix.py").write_text("x = 4\n", encoding="utf-8")
    assert _codex_post(env, sid2, "qc ok\n", tid)["status"] == "verified_crash_resolved"


def test_codex_home_env_sets_the_sessions_root(env: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    alt = tmp_path / "alt_codex"
    t = alt / "sessions" / "2026" / "12" / "01" / "rollout-z.jsonl"
    t.parent.mkdir(parents=True)
    t.write_text("", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(alt))
    sid = "s-cx-codexhome"
    ar.run_active_recall({"cwd": str(env["repo"]), "hook_event_name": "PreToolUse", "session_id": sid,
                          "tool_name": "Bash", "tool_input": {"command": CMD}})
    assert _codex_post(env, sid, FAIL, _record(env, CMD, 1, path=t), transcript=t)["status"] == "hit"
    _fix(env, sid)
    assert _codex_post(env, sid, "qc ok\n", _record(env, CMD, 0, path=t), transcript=t)["status"] == "verified_crash_resolved"


def test_status_is_read_from_the_live_capture_shapes(env: dict) -> None:
    """Each captured case decodes to its recorded exit code (and only with the transcript)."""
    for case in FIXTURE["cases"]:
        tid = _record(env, case["command"], case["exit_code"], tid=case["tool_use_id"])
        payload = {"cwd": str(env["repo"]), "hook_event_name": "PostToolUse", "session_id": "s-shapes",
                   "turn_id": "t", "tool_name": "Bash", "tool_input": {"command": case["command"]},
                   "tool_response": case["tool_response"], "tool_use_id": tid,
                   "transcript_path": str(env["transcript"])}
        _, code, _, _, status = ar._extract_error_info(payload, "PostToolUse")
        assert code == case["exit_code"], case["command"]
        assert status == ("pass" if case["exit_code"] == 0 else "fail")
        payload.pop("transcript_path")
        _, code2, _, _, status2 = ar._extract_error_info(payload, "PostToolUse")
        assert code2 is None and status2 == "unknown"


def test_codex_credit_through_the_real_dispatcher_and_hooks(env: dict) -> None:
    repo, sid = env["repo"], "s-cx-dispatch"
    run_env = {**os.environ, "PLUGIN_ROOT": str(PLUGIN_ROOT), "HOME": str(env["home"]),
               "MYCELIUM_ACTIVE_RECALL": "1", "MYCELIUM_FEDERATED_RECALL": "0", "MYCELIUM_GLOBAL_RECALL": "0",
               "PYTHONDONTWRITEBYTECODE": "1"}
    for k in ("CLAUDE_PROJECT_DIR", "CODEX_HOME", "MYCELIUM_STOP_ACCEPTED"):
        run_env.pop(k, None)
    disp = PLUGIN_ROOT / "hooks" / "mycelium-codex-dispatch.sh"
    # The dispatcher acts only inside a git repository.
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=repo, check=True)

    def hook(payload: dict) -> None:
        p = subprocess.run([str(disp), "mycelium-active-recall.sh"],
                           input=json.dumps({"session_id": sid, "cwd": str(repo), "turn_id": "t-1", **payload}),
                           text=True, capture_output=True, cwd=repo, env=run_env, timeout=60)
        assert p.returncode == 0, p.stderr

    hook({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": CMD}})
    hook({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": CMD},
          "tool_response": FAIL, "tool_use_id": _record(env, CMD, 1), "transcript_path": str(env["transcript"])})
    hook({"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": PATCH}})
    (repo / "src" / "fix.py").write_text("x = 2\n", encoding="utf-8")
    hook({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": CMD}})
    hook({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": CMD},
          "tool_response": "qc ok\n", "tool_use_id": _record(env, CMD, 0), "transcript_path": str(env["transcript"])})
    ev = repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl"
    events = [json.loads(ln).get("event") for ln in ev.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert "verified_crash_resolved" in events, events

def test_codex_pass_that_prints_error_words_is_a_pass(env: dict) -> None:
    """Captured case: output says "error:" but Codex recorded exit 0. Without the transcript
    this re-run stays open and is blamed at Stop; with it, the fix is a verified pass."""
    sid = "s-cx-errwords"
    _codex_run(env, sid, FAIL, 1)
    _fix(env, sid)
    res = _codex_run(env, sid, "error: 0 problems left in the QC table\nqc ok\n", 0)
    assert res["status"] == "verified_crash_resolved"
    _stop(env, sid)
    assert _l2(env).get("post_injection_error", 0) == 0
    # Negative control: the same output with no readable status is not credited.
    sid2 = "s-cx-errwords-ctl"
    _codex_run(env, sid2, FAIL, 1)
    _fix(env, sid2)
    (env["repo"] / "src" / "fix.py").write_text("x = 5\n", encoding="utf-8")
    assert _codex_run(env, sid2, "error: 0 problems left in the QC table\nqc ok\n", None)["status"] != "verified_crash_resolved"


def test_large_transcript_reads_the_tail_and_fails_closed_beyond_it(env: dict) -> None:
    """Real Codex transcripts are 10-26 MB, so the bounded tail read is the production path."""
    filler = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "pad": "x" * 2000}}) + "\n"
    with env["transcript"].open("a", encoding="utf-8") as f:
        f.write(filler * 1500)  # about 3 MB before the record
    assert env["transcript"].stat().st_size > ar._CODEX_TRANSCRIPT_TAIL_BYTES
    tid = _record(env, CMD, 3)
    payload = {"tool_use_id": tid, "transcript_path": str(env["transcript"])}
    assert ar._codex_transcript_exit_code(payload) == 3
    # A record pushed out of the tail window (later output over the bound) reads as unknown.
    with env["transcript"].open("a", encoding="utf-8") as f:
        f.write(filler * 1500)
    assert ar._codex_transcript_exit_code(payload) is None
    # A line cut in half at the window start is skipped, not misread.
    big = json.loads(json.dumps(FIXTURE["transcript_item_completed"]))
    big["payload"]["item"].update({"id": "exec-big-1", "exit_code": 0, "aggregated_output": "y" * (ar._CODEX_TRANSCRIPT_TAIL_BYTES + 10)})
    with env["transcript"].open("a", encoding="utf-8") as f:
        f.write(json.dumps(big) + "\n")
    assert ar._codex_transcript_exit_code({"tool_use_id": "exec-big-1", "transcript_path": str(env["transcript"])}) is None
