"""Pass/fail detection for the exact re-run oracle, and when a re-run or a step counts.

Regression tests for exact re-run credit, pass detection and blame cancellation.
Each negative case is paired with a positive control in the same flow, so "no
credit" cannot come from the harness failing to resolve anything.

Status rule under test: one decision per tool response. An explicit exit status
(structured anywhere in the host envelope, or the host's own header text) wins;
the host contract (Claude routes failures to PostToolUseFailure) counts as
explicit; with neither, the status is unknown: never credit. An unknown status
with error words stays open; a quiet one is logged as a pass without credit
(Codex's transcript status is covered in test_codex_transcript_status.py).
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import recall_attribution as ra  # noqa: E402
from test_active_recall import _make_sample_repo, _run_hook  # noqa: E402

pytestmark = pytest.mark.platform

NAN_ERR = "ValueError: Input contains NaN weights"
CLAUDE_OK = {"stderr": "", "interrupted": False, "isImage": False, "noOutputExpected": False}
CMD = "python3 scripts/run_quant.py"
PATCH = "*** Begin Patch\n*** Update File: src/fix.py\n@@\n-x = 1\n+x = 2\n*** End Patch\n"


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    monkeypatch.delenv("MYCELIUM_STOP_ACCEPTED", raising=False)
    r = _make_sample_repo(tmp_path)
    (r / "src").mkdir()
    (r / "src" / "fix.py").write_text("x = 1\n", encoding="utf-8")
    return r


def _run(repo: Path, payload: dict) -> dict:
    return ar.run_active_recall({"cwd": str(repo), **payload})


def _claude_fail(repo: Path, sid: str, cmd: str = CMD) -> dict:
    return _run(repo, {"hook_event_name": "PostToolUseFailure", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd}, "error": f"Exit code 1\n{NAN_ERR}"})


def _claude_pass(repo: Path, sid: str, cmd: str = CMD, stdout: str = "ok\n", stderr: str = "") -> dict:
    return _run(repo, {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd},
                       "tool_response": {**CLAUDE_OK, "stdout": stdout, "stderr": stderr}})


def _post(repo: Path, sid: str, response: object, cmd: str = CMD) -> dict:
    return _run(repo, {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd}, "tool_response": response})


def _pre_bash(repo: Path, sid: str, cmd: str) -> dict:
    return _run(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Bash",
                       "tool_input": {"command": cmd}})


def _edit(repo: Path, sid: str, content: str = "x = 2  # fixed\n") -> None:
    _run(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Edit",
                "tool_input": {"file_path": str(repo / "src" / "fix.py"), "old_string": "a", "new_string": "b"}})
    (repo / "src" / "fix.py").write_text(content, encoding="utf-8")


def _apply_patch(repo: Path, sid: str) -> None:
    _run(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "apply_patch",
                "tool_input": {"command": PATCH}})
    (repo / "src" / "fix.py").write_text("x = 2\n", encoding="utf-8")


def _codex_text(code: int, out: str) -> str:
    return f"Chunk ID: a1\nWall time: 0.1 seconds\nProcess exited with code {code}\nOutput:\n{out}"


def _code_mode(code: int, out: str) -> list:
    return [
        {"type": "input_text", "text": "Script completed\nWall time 0.5 seconds\nOutput:\n"},
        {"type": "input_text", "text": json.dumps({"chunk_id": "abc", "wall_time_seconds": 0.5,
                                                     "exit_code": code, "output": out})},
    ]


def _pending(repo: Path, sid: str) -> dict:
    p = repo / ".mycelium" / "sessions" / sid / "pending-error-recovery.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _events(repo: Path, sid: str) -> list[dict]:
    p = repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _recoveries(repo: Path, sid: str) -> list[str]:
    return [e["event"] for e in _events(repo, sid) if e.get("mode") == "recovery"]


def _l2(repo: Path) -> dict:
    led = ra.load_ledger(repo)
    return next((v for v in led["entries"].values() if v.get("entry_id") == "L-2"), {})


def _sentinel(repo: Path) -> Path:
    return repo / ".mycelium" / ".pending-recovery"


# --- One explicit status decides; unknown never earns credit ---------------


@pytest.mark.parametrize(
    ("label", "response", "credited"),
    [
        ("dict metadata exit 1", {"output": "qc checked 120 rows", "metadata": {"exit_code": 1}}, False),
        ("dict metadata exit 0", {"output": "qc checked 120 rows", "metadata": {"exit_code": 0}}, True),
        ("code-mode exit 1", _code_mode(1, "qc checked 120 rows\n"), False),
        ("code-mode exit 0", _code_mode(0, "qc checked 120 rows\n"), True),
        ("string header exit 0", _codex_text(0, "qc checked 120 rows\n"), True),
        ("string header exit 1", _codex_text(1, "qc checked 120 rows\n"), False),
    ],
)
def test_explicit_status_in_any_codex_form_decides_credit(
    repo: Path, label: str, response: object, credited: bool
) -> None:
    sid = "s-form-" + str(abs(hash(label)) % 10**8)
    assert _post(repo, sid, _codex_text(1, f"Traceback (most recent call last):\n{NAN_ERR}\n"))["status"] == "hit"
    _apply_patch(repo, sid)
    res = _post(repo, sid, response)
    assert (res["status"] == "verified_crash_resolved") is credited, label
    if not credited:
        assert _pending(repo, sid)["status"] == "pending"
        assert _recoveries(repo, sid) == []


@pytest.mark.parametrize(
    ("label", "response"),
    [
        ("header-less text", "qc checked 120 rows\n"),
        ("exit word after the first line", "done\nqc checked 120 rows\nExit code: 1 rows flagged for review\n"),
        ("boolean exit_code", {"exit_code": True, "output": "x"}),
        ("broken JSON", "{not json Exit code: 0"),
        ("still running", "Chunk ID: 3\nWall time: 10.0 seconds\nProcess running with session ID 3\nOutput:\nqc\n"),
    ],
)
@pytest.mark.parametrize("cmd", [CMD, "python3 scripts/prep.py && python3 scripts/run_quant.py"])
def test_unknown_status_never_earns_credit(repo: Path, label: str, response: object, cmd: str) -> None:
    """An unreadable status never earns credit. With no error signal it is logged as a pass
    without credit (current Codex sends passes with no exit status, so leaving the record
    pending would blame every lesson that led to a fix); a still-running process stays pending."""
    sid = "s-unk-" + str(abs(hash((label, cmd))) % 10**8)
    _claude_fail(repo, sid, cmd)
    _apply_patch(repo, sid)
    res = _post(repo, sid, response, cmd)
    assert res["status"] != "verified_crash_resolved", label
    if label == "still running":
        assert _recoveries(repo, sid) == [], label
        assert _pending(repo, sid)["status"] == "pending"
    else:
        assert _recoveries(repo, sid) == ["recovered_unverifiable"], label
        return
    # Positive control: the same flow with an explicit exit 0 resolves.
    assert _post(repo, sid, _codex_text(0, "qc\n"), cmd)["status"] in {"verified_crash_resolved", "recovered_unverifiable"}


def test_codex_code_mode_failure_shows_and_arms_the_lesson(repo: Path) -> None:
    sid = "s-cm-fail"
    res = _post(repo, sid, _code_mode(1, f"Traceback (most recent call last):\n{NAN_ERR}\n"))
    assert "L-2" in (res.get("injected_ids") or [])
    assert _pending(repo, sid)["status"] == "pending"
    # Control: the same failure in the string-header form.
    sid2 = "s-cm-fail-ctl"
    res2 = _post(repo, sid2, _codex_text(1, f"Traceback (most recent call last):\n{NAN_ERR}\n"))
    assert "L-2" in (res2.get("injected_ids") or [])


def test_program_output_json_is_not_an_exit_status(repo: Path) -> None:
    """A Claude pass whose stdout prints {"exit_code": 1} is still a pass (stdout is never a header)."""
    sid = "s-stdout-json"
    _claude_fail(repo, sid)
    _edit(repo, sid)
    assert _claude_pass(repo, sid, stdout='{"exit_code": 1, "rows": 3}\n')["status"] == "verified_crash_resolved"


def test_failure_event_beats_an_explicit_zero(repo: Path) -> None:
    sid = "s-fail-beats-zero"
    _claude_fail(repo, sid)
    _edit(repo, sid)
    res = _run(repo, {"hook_event_name": "PostToolUseFailure", "session_id": sid, "tool_name": "Bash",
                      "tool_input": {"command": CMD}, "tool_response": {"exit_code": 0, "output": "qc"},
                      "error": "Exit code 1\nqc"})
    assert res["status"] != "verified_crash_resolved"
    assert _recoveries(repo, sid) == []


# --- A known pass is always logged as a pass, even when its text has error words ---


@pytest.mark.parametrize(
    ("label", "kind", "out", "stderr"),
    [
        ("pytest -v ids", "claude",
         "tests/test_quant.py::test_missing[FileNotFoundError] PASSED\n"
         "tests/test_quant.py::test_missing[KeyError] PASSED\n\n2 passed in 0.01s\n", ""),
        ("stderr warning", "claude", "3 passed in 0.10s\n", "UserWarning: No such file cache.pkl; recomputing\n"),
        ("codex exit 0 naming an error", "codex",
         "skipped optional input (FileNotFoundError handled)\n3 passed in 0.10s\n", ""),
    ],
)
@pytest.mark.parametrize("failures", [1, 2])
def test_pass_with_error_words_is_logged_and_not_blamed(
    repo: Path, label: str, kind: str, out: str, stderr: str, failures: int
) -> None:
    sid = f"s-wordy-{failures}-" + str(abs(hash(label)) % 10**8)
    cmd = "pytest -v tests/test_quant.py"
    for _ in range(failures):
        _pre_bash(repo, sid, cmd)
        _claude_fail(repo, sid, cmd)
    _edit(repo, sid)
    _pre_bash(repo, sid, cmd)
    if kind == "claude":
        res = _claude_pass(repo, sid, cmd, stdout=out, stderr=stderr)
    else:
        res = _post(repo, sid, _codex_text(0, out), cmd)
    assert res["status"] == "verified_crash_resolved", label
    _run(repo, {"hook_event_name": "Stop", "session_id": sid})
    rec = _l2(repo)
    assert rec.get("post_injection_error", 0) == 0
    assert rec.get("verified_crash_resolved") == 1


@pytest.mark.parametrize(
    "cmd",
    ["python3 scripts/prep.py && pytest -v tests/test_quant.py", "poetry run pytest -v tests/test_quant.py"],
)
def test_wordy_pass_of_a_chain_or_unlisted_runner_is_logged(repo: Path, cmd: str) -> None:
    """Exit 0 of a bare command or a pure `&&` chain covers every step, so it is a pass
    (logged, so no blame) even when its text names exceptions; such shapes earn no credit."""
    sid = "s-chain-" + str(abs(hash(cmd)) % 10**8)
    wordy = "tests/test_quant.py::test_missing[FileNotFoundError] PASSED\n\n1 passed in 0.01s\n"
    for _ in range(2):
        _claude_fail(repo, sid, cmd)
    _edit(repo, sid)
    _claude_pass(repo, sid, cmd, stdout=wordy)
    assert _recoveries(repo, sid) == ["recovered_unverifiable"]
    _run(repo, {"hook_event_name": "Stop", "session_id": sid})
    assert _l2(repo).get("post_injection_error", 0) == 0


@pytest.mark.parametrize(
    "cmd", ["python3 scripts/run_quant.py; echo done", "python3 scripts/run_quant.py || true"]
)
def test_exit_0_that_can_hide_a_failure_does_not_pass_on_error_words(repo: Path, cmd: str) -> None:
    sid = "s-hide-" + str(abs(hash(cmd)) % 10**8)
    _claude_fail(repo, sid, cmd)
    _edit(repo, sid)
    _claude_pass(repo, sid, cmd, stdout="skipped FileNotFoundError: cache.pkl\ndone\n")
    assert _recoveries(repo, sid) == []  # unknown: stays pending
    _claude_pass(repo, sid, cmd, stdout="done\n")  # control: clean exit 0 is logged
    assert _recoveries(repo, sid) == ["recovered_unverifiable"]


def test_codex_exit_1_with_error_words_stays_a_failure(repo: Path) -> None:
    sid = "s-wordy-neg"
    _claude_fail(repo, sid)
    _apply_patch(repo, sid)
    res = _post(repo, sid, _codex_text(1, "skipped optional input (FileNotFoundError handled)\n"))
    assert res["status"] != "verified_crash_resolved"
    assert _recoveries(repo, sid) == []


# --- A step is a change only when content changed or output proves it ----------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


@pytest.fixture()
def git_repo(repo: Path) -> Path:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "init")
    return repo


def _real_step(repo: Path, sid: str, step: str, *, prepare=None) -> None:
    """PreToolUse, run the real step, PostToolUse with its real stdout and stderr."""
    if prepare:
        prepare()
    _pre_bash(repo, sid, step)
    proc = subprocess.run(step, shell=True, cwd=repo, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (step, proc.stderr)
    _claude_pass(repo, sid, step, stdout=proc.stdout, stderr=proc.stderr)


@pytest.mark.parametrize(
    "step",
    [
        "git checkout -- src/fix.py",
        "git restore src/fix.py",
        "git checkout main",
        "git apply --check fix.patch",
    ],
)
def test_git_noop_steps_are_not_changes(git_repo: Path, step: str) -> None:
    repo = git_repo
    sid = "s-gitnoop-" + str(abs(hash(step)) % 10**8)
    (repo / "fix.patch").write_text(
        "--- a/src/fix.py\n+++ b/src/fix.py\n@@ -1 +1 @@\n-x = 1\n+x = 3\n", encoding="utf-8"
    )
    _claude_fail(repo, sid)
    _real_step(repo, sid, step)
    assert (repo / "src" / "fix.py").read_text(encoding="utf-8") == "x = 1\n"
    assert _claude_pass(repo, sid)["status"] == "recovered_without_change", step


def test_edit_reverted_by_git_restore_is_not_a_change(git_repo: Path) -> None:
    repo = git_repo
    sid = "s-revert-git"
    _claude_fail(repo, sid)
    _edit(repo, sid)
    _real_step(repo, sid, "git restore src/fix.py")
    assert (repo / "src" / "fix.py").read_text(encoding="utf-8") == "x = 1\n"
    assert _claude_pass(repo, sid)["status"] == "recovered_without_change"


def test_git_checkout_that_restores_a_modified_file_is_a_change(git_repo: Path) -> None:
    repo = git_repo
    sid = "s-git-real"
    (repo / "src" / "fix.py").write_text("x = broken\n", encoding="utf-8")
    _claude_fail(repo, sid)
    _real_step(repo, sid, "git checkout -- src/fix.py")
    assert (repo / "src" / "fix.py").read_text(encoding="utf-8") == "x = 1\n"
    assert _claude_pass(repo, sid)["status"] == "verified_crash_resolved"


@pytest.mark.parametrize(
    ("step", "counts"),
    [
        ("git apply fix.patch", True),  # silent, judged by snapshots of the patch's files
        ("patch -p1 -i fix.patch", True),
        ("patch -p1 < fix.patch", True),
        ("patch -p1 --dry-run -i fix.patch", False),
        ("git reset --hard", False),  # "HEAD is now at" on a clean tree changes nothing
    ],
)
def test_patch_steps_count_by_content(git_repo: Path, step: str, counts: bool) -> None:
    repo = git_repo
    sid = "s-patch-" + str(abs(hash(step)) % 10**8)
    (repo / "fix.patch").write_text(
        "--- a/src/fix.py\n+++ b/src/fix.py\n@@ -1 +1 @@\n-x = 1\n+x = 3\n", encoding="utf-8"
    )
    _claude_fail(repo, sid)
    _real_step(repo, sid, step)
    assert ((repo / "src" / "fix.py").read_text(encoding="utf-8") == "x = 3\n") is counts
    expected = "verified_crash_resolved" if counts else "recovered_without_change"
    assert _claude_pass(repo, sid)["status"] == expected, step


def test_git_branch_switch_counts_only_when_reported(git_repo: Path) -> None:
    repo = git_repo
    _git(repo, "branch", "feature")
    sid = "s-git-switch"
    _claude_fail(repo, sid)
    _real_step(repo, sid, "git checkout feature")  # stderr: Switched to branch 'feature'
    assert _claude_pass(repo, sid)["status"] == "verified_crash_resolved"


@pytest.mark.parametrize(
    ("stdout", "stderr", "counts"),
    [
        ("", "Resolved 3 packages in 2ms\nAudited 1 package in 0.4ms\n", False),
        ("", "Resolved 3 packages in 2ms\nInstalled 1 package in 4ms\n + scipy==1.14.1\n", True),
        ("", "Uninstalled 0 packages in 1ms\n", False),
    ],
)
def test_package_output_on_stderr_is_read(repo: Path, stdout: str, stderr: str, counts: bool) -> None:
    sid = "s-uv-" + str(abs(hash((stdout, stderr))) % 10**8)
    step = "uv pip install scipy==1.14.1"
    _claude_fail(repo, sid)
    _pre_bash(repo, sid, step)
    _claude_pass(repo, sid, step, stdout=stdout, stderr=stderr)
    expected = "verified_crash_resolved" if counts else "recovered_without_change"
    assert _claude_pass(repo, sid)["status"] == expected


# --- Heredoc with a redirect on its opener line writes that file -------------------


@pytest.mark.parametrize(
    "opener",
    [
        "cat <<'EOF' > src/fix.py",
        "cat <<EOF >src/fix.py",
        "cat << 'EOF' >> src/fix.py",
        "cat > src/fix.py <<'EOF'",
        "cat <<'EOF' | tee src/fix.py",
    ],
)
@pytest.mark.parametrize("changes", [True, False])
def test_heredoc_redirect_is_snapshotted(repo: Path, opener: str, changes: bool) -> None:
    sid = "s-hd-" + str(abs(hash((opener, changes))) % 10**8)
    body = "x = 2\n" if changes else "x = 1\n"
    step = f"{opener}\n{body}EOF"
    _claude_fail(repo, sid)
    _pre_bash(repo, sid, step)
    target = repo / "src" / "fix.py"
    if ">>" in opener:  # append form
        if changes:
            target.write_text(target.read_text(encoding="utf-8") + body, encoding="utf-8")
    else:
        target.write_text(body, encoding="utf-8")
    _claude_pass(repo, sid, step, stdout="")
    expected = "verified_crash_resolved" if changes else "recovered_without_change"
    assert _claude_pass(repo, sid)["status"] == expected, opener


def test_heredoc_opener_tail_paths() -> None:
    root = None
    assert ar.bash_snapshot_paths("cat <<'EOF' > src/fix.py\nx\nEOF", root) == []  # no repo: nothing inside
    # A heredoc body line that looks like a redirect is never a target.
    flat = ar._strip_heredoc_bodies("cat <<'EOF' > a.py\necho hi > b.py\nEOF", keep_opener_tail=True)
    assert "a.py" in flat and "b.py" not in flat


# --- Whitespace inside a heredoc body is part of the command -----------------------


def test_heredoc_body_whitespace_is_part_of_identity(repo: Path) -> None:
    fail_cmd = "python3 - <<'EOF'\nif True:\n        print(1)\nEOF"
    reindented = "python3 - <<'EOF'\nif True:\n  print(1)\nEOF"
    assert ar.command_identity(fail_cmd, repo, repo) != ar.command_identity(reindented, repo, repo)
    # Controls: identical text is the same command; spacing between shell words is not meaningful.
    assert ar.command_identity(fail_cmd, repo, repo) == ar.command_identity(fail_cmd, repo, repo)
    assert ar.command_identity("python3  scripts/run.py   --fast", repo, repo) == ar.command_identity(
        "python3 scripts/run.py --fast", repo, repo
    )
    sid = "s-heredoc-ws"
    _claude_fail(repo, sid, fail_cmd)
    _edit(repo, sid)
    _claude_pass(repo, sid, reindented)
    assert _recoveries(repo, sid) == []


# --- A pass in a later turn cancels blame recorded at an earlier Stop ---------


def _hook(repo: Path, payload: dict, **env: str) -> None:
    proc = _run_hook({"cwd": str(repo), **payload}, repo,
                     env_extra={"MYCELIUM_FEDERATED_RECALL": "0", "MYCELIUM_GLOBAL_RECALL": "0", **env})
    assert proc.returncode == 0, proc.stderr


def _turn1_two_failures_then_stop(repo: Path, sid: str, stop: str) -> None:
    cmd = "pytest tests/test_quant.py"
    for _ in range(2):
        _hook(repo, {"hook_event_name": "PostToolUseFailure", "session_id": sid, "tool_name": "Bash",
                     "tool_input": {"command": cmd}, "error": f"Exit code 1\n{NAN_ERR}"})
    if stop == "codex_accepted":
        _hook(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False},
              MYCELIUM_STOP_ACCEPTED="1")
    elif stop == "claude_retry":
        _hook(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False})
        _hook(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": True})
    else:
        _hook(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False})
    assert _l2(repo).get("post_injection_error") == 1  # correct at this point


def _turn2_fix_and_pass(repo: Path, sid: str) -> None:
    cmd = "pytest tests/test_quant.py"
    _hook(repo, {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "please fix the crash"})
    _hook(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Edit",
                 "tool_input": {"file_path": str(repo / "src" / "fix.py"), "old_string": "a", "new_string": "b"}})
    (repo / "src" / "fix.py").write_text("x = 2  # fixed\n", encoding="utf-8")
    _hook(repo, {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash",
                 "tool_input": {"command": cmd},
                 "tool_response": {**CLAUDE_OK, "stdout": "3 passed in 0.1s\n"}})
    _hook(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False},
          MYCELIUM_STOP_ACCEPTED="1")


@pytest.mark.parametrize("stop", ["codex_accepted", "claude_retry", "plain"])
def test_later_turn_pass_cancels_earlier_blame(repo: Path, stop: str) -> None:
    sid = f"s-b2-{stop}"
    _turn1_two_failures_then_stop(repo, sid, stop)
    assert _sentinel(repo).is_file()  # recovery still pending: keep the fast-path sentinel
    _turn2_fix_and_pass(repo, sid)
    assert _recoveries(repo, sid) == ["verified_crash_resolved"]
    rec = _l2(repo)
    assert rec.get("post_injection_error") == 0
    assert rec.get("verified_crash_resolved") == 1
    assert not _sentinel(repo).exists()  # nothing pending any more


def test_pass_after_pending_expiry_still_cancels_blame_without_credit(repo: Path) -> None:
    sid = "s-b2-expired"
    _turn1_two_failures_then_stop(repo, sid, "codex_accepted")
    p = repo / ".mycelium" / "sessions" / sid / "pending-error-recovery.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    old = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    for rec in raw["pending_by_cmd"].values():
        rec["created_at"] = rec["updated_at"] = old
    p.write_text(json.dumps(raw), encoding="utf-8")
    _turn2_fix_and_pass(repo, sid)
    assert _recoveries(repo, sid) == ["recovered_unverifiable"]
    rec = _l2(repo)
    assert rec.get("post_injection_error") == 0
    assert rec.get("verified_crash_resolved", 0) == 0  # too old to credit
    assert not _sentinel(repo).exists()


def test_stop_clears_sentinel_when_nothing_is_pending(repo: Path) -> None:
    sid = "s-b2-clean"
    cmd = "pytest tests/test_quant.py"
    _hook(repo, {"hook_event_name": "PostToolUseFailure", "session_id": sid, "tool_name": "Bash",
                 "tool_input": {"command": cmd}, "error": f"Exit code 1\n{NAN_ERR}"})
    _hook(repo, {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash",
                 "tool_input": {"command": cmd}, "tool_response": {**CLAUDE_OK, "stdout": "3 passed\n"}})
    assert _recoveries(repo, sid) == ["recovered_without_change"]  # plain retry: no credit
    _hook(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False},
          MYCELIUM_STOP_ACCEPTED="1")
    assert not _sentinel(repo).exists()
    rec = _l2(repo)
    assert rec.get("post_injection_error", 0) == 0 and rec.get("verified_crash_resolved", 0) == 0


# --- Codex 0.171: a passing Bash run arrives with no exit status ---


@pytest.mark.parametrize("pass_response", ["cfg ok\n", ""])
def test_codex_fix_with_statusless_pass_is_not_blamed(repo: Path, pass_response: str) -> None:
    """Codex run: the failure text armed the lesson, apply_patch fixed it, and the
    re-run's PostToolUse carried only its output, so the earlier failure became blame."""
    sid = "s-codex-live-" + str(len(pass_response))
    fail = f"Traceback (most recent call last):\n{NAN_ERR}\n"
    for _ in range(2):
        _pre_bash(repo, sid, CMD)
        assert _post(repo, sid, fail)["status"] in {"hit", "deduped"}
    _apply_patch(repo, sid)
    _pre_bash(repo, sid, CMD)
    res = _post(repo, sid, pass_response)
    assert res["status"] == "recovered_unverifiable"
    _run(repo, {"hook_event_name": "Stop", "session_id": sid})
    rec = _l2(repo)
    assert rec.get("post_injection_error", 0) == 0
    assert rec.get("verified_crash_resolved", 0) == 0


def test_codex_statusless_rerun_that_still_fails_is_blamed(repo: Path) -> None:
    """Negative control: the same flow whose re-run still prints the error stays a failure."""
    sid = "s-codex-live-neg"
    fail = f"Traceback (most recent call last):\n{NAN_ERR}\n"
    for _ in range(2):
        _pre_bash(repo, sid, CMD)
        _post(repo, sid, fail)
    _apply_patch(repo, sid)
    _pre_bash(repo, sid, CMD)
    _post(repo, sid, fail)
    _run(repo, {"hook_event_name": "Stop", "session_id": sid})
    assert _l2(repo).get("post_injection_error", 0) >= 1
