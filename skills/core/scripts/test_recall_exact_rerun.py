"""Exact re-run crash credit, same-command failure evidence, and reactive-only quarantine.

Every negative case here has a positive control in the same file: the identical
flow with an observed change credits the lesson, so a "no credit" result cannot
come from the harness failing to resolve anything at all.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import active_recall as ar  # noqa: E402
import memory_index as mi  # noqa: E402
import recall_attribution as ra  # noqa: E402
from test_active_recall import _make_sample_repo, _run_hook  # noqa: E402

# Drives the real shell hook (bash 3.2 on macOS), so it runs in the macOS CI job too.
pytestmark = pytest.mark.platform

NAN_ERR = "ValueError: Input contains NaN weights"
CLAUDE_OK = {"stderr": "", "interrupted": False, "isImage": False, "noOutputExpected": False}


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "1")
    monkeypatch.setenv("MYCELIUM_FEDERATED_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_GLOBAL_RECALL", "0")
    return _make_sample_repo(tmp_path)


def _fail(repo: Path, sid: str, cmd: str, err: str = NAN_ERR) -> dict:
    return ar.run_active_recall({
        "hook_event_name": "PostToolUseFailure",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "error": f"Exit code 1\n{err}",
    })


def _pass(repo: Path, sid: str, cmd: str, stdout: str = "3 passed in 0.12s\n") -> dict:
    return ar.run_active_recall({
        "hook_event_name": "PostToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "tool_response": {"stdout": stdout, **CLAUDE_OK},
    })


def _edit(repo: Path, sid: str, path: str = "src/fix.py", *, apply: bool = True) -> dict:
    """PreToolUse for an Edit, then (like the real tool) change the file unless it fails."""
    res = ar.run_active_recall({
        "hook_event_name": "PreToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Edit",
        "tool_input": {"file_path": path, "old_string": "a", "new_string": "b"},
    })
    if apply:
        target = Path(path) if Path(path).is_absolute() else repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        old = target.read_text(encoding="utf-8") if target.exists() else ""
        target.write_text(old + "# fixed\n", encoding="utf-8")
    return res


def _bash_post(repo: Path, sid: str, cmd: str, stdout: str = "") -> dict:
    return _pass(repo, sid, cmd, stdout=stdout)


def _bash_pre(repo: Path, sid: str, cmd: str) -> dict:
    return ar.run_active_recall({
        "hook_event_name": "PreToolUse",
        "session_id": sid,
        "cwd": str(repo),
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
    })


def _pending(repo: Path, sid: str) -> dict:
    p = repo / ".mycelium" / "sessions" / sid / "pending-error-recovery.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


def _sentinel(repo: Path) -> Path:
    return repo / ".mycelium" / ".pending-recovery"


def _l2_record(repo: Path) -> dict:
    ledger = ra.load_ledger(repo)
    return next(v for v in ledger["entries"].values() if v.get("entry_id") == "L-2")


# --- positive control and the flaky-retry negative ---------------------------------


def test_positive_control_fail_edit_exact_pass_is_credited(repo: Path) -> None:
    sid = "s-pos"
    cmd = "pytest tests/test_quant.py"
    assert _fail(repo, sid, cmd)["status"] == "hit"
    assert _sentinel(repo).is_file()
    _edit(repo, sid)
    recs = _pending(repo, sid)["pending_by_cmd"].values()
    assert recs and all(r["snapshots"] for r in recs)
    res = _pass(repo, sid, cmd)
    assert res["status"] == "verified_crash_resolved"
    assert res["resolved_ids"] == ["L-2"]
    assert not _sentinel(repo).exists()
    ar.run_active_recall({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)})
    rec = _l2_record(repo)
    assert rec["verified_crash_resolved"] == 1
    assert rec["post_injection_error"] == 0
    # Stored pending state carries a hash, never the command text.
    assert "test_quant" not in json.dumps(_pending(repo, sid))


def test_flaky_retry_without_change_closes_with_no_credit(repo: Path) -> None:
    sid = "s-flaky"
    cmd = "pytest tests/test_quant.py"
    assert _fail(repo, sid, cmd)["status"] == "hit"
    res = _pass(repo, sid, cmd)
    assert res["status"] == "recovered_without_change"
    assert res["resolved_ids"] == []
    assert _pending(repo, sid)["status"] == "closed"
    assert not _sentinel(repo).exists()
    ar.run_active_recall({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)})
    rec = _l2_record(repo)
    assert rec["verified_crash_resolved"] == 0
    assert rec["post_injection_error"] == 0


def test_repeat_failure_after_change_resets_change_seen(repo: Path) -> None:
    sid = "s-reset"
    cmd = "pytest tests/test_quant.py"
    _fail(repo, sid, cmd)
    _edit(repo, sid)
    _fail(repo, sid, cmd)  # the edit did not fix it
    assert not any(r["change_seen"] or r["snapshots"] for r in _pending(repo, sid)["pending_by_cmd"].values())
    assert _pass(repo, sid, cmd)["status"] == "recovered_without_change"


def _changed(repo: Path, sid: str) -> bool:
    return any(ar._observed_change(repo, r) for r in _pending(repo, sid)["pending_by_cmd"].values())


def test_shell_writes_count_only_when_file_content_changes(repo: Path) -> None:
    sid = "s-shell"
    cmd = "pytest tests/test_quant.py"
    target = repo / "src" / "fix.py"
    target.parent.mkdir(exist_ok=True)
    target.write_text("a = 1\n", encoding="utf-8")
    _fail(repo, sid, cmd)
    for ro in ("cat src/fix.py", "grep -n nan src/fix.py", "echo 'do not rm the cache'", "git stash list"):
        _bash_pre(repo, sid, ro)
        _bash_post(repo, sid, ro)
    # Failed, hidden-failure and no-op writes leave the files as they were: no change.
    for noop in (
        "sed -i '' 's/zzz/b/' src/fix.py",
        "sed -i '' s/1/2/ scripts/missing.py 2>/dev/null || true",
        "touch src/fix.py",
        "mkdir -p src",
    ):
        _bash_pre(repo, sid, noop)
        if noop.startswith("touch"):
            st = target.stat()
            os.utime(target, ns=(st.st_atime_ns + 10**10, st.st_mtime_ns + 10**10))  # what touch did
        _bash_post(repo, sid, noop)
    assert not _changed(repo, sid)
    _bash_pre(repo, sid, "sed -i '' 's/1/2/' src/fix.py")
    target.write_text("a = 2\n", encoding="utf-8")  # what the sed did
    _bash_post(repo, sid, "sed -i '' 's/1/2/' src/fix.py")
    assert _changed(repo, sid)
    assert _pass(repo, sid, cmd)["status"] == "verified_crash_resolved"


def test_chmod_counts_as_a_change(repo: Path) -> None:
    sid = "s-chmod"
    cmd = "python3 scripts/run_quant.py"
    script = repo / "scripts" / "helper.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text("echo hi\n", encoding="utf-8")
    script.chmod(0o644)
    _fail(repo, sid, cmd)
    _bash_pre(repo, sid, "chmod +x scripts/helper.sh")
    script.chmod(0o755)
    _bash_post(repo, sid, "chmod +x scripts/helper.sh")
    assert _pass(repo, sid, cmd, stdout="ok\n")["status"] == "verified_crash_resolved"


@pytest.mark.parametrize(
    ("step", "out", "counts"),
    [
        ("pip install scipy==1.14.1", "Successfully installed scipy-1.14.1\n", True),
        ("make deps && pip install scipy==1.14.1", "Successfully installed scipy-1.14.1\n", True),
        ("pip install scipy", "Requirement already satisfied: scipy in ./venv\n", False),
        ("pip install nosuchpkg >/dev/null 2>&1 || true", "", False),
        ("pip install scipy; true", "Successfully installed scipy-1.14.1\n", False),
        ("git stash", "No local changes to save\n", False),
        ("git stash", "Saved working directory and index state WIP on main\n", True),
        ("uv sync", "Resolved 12 packages in 3ms\nAudited 12 packages in 1ms\n", False),
        ("uv sync", "Resolved 12 packages in 3ms\nInstalled 1 package in 4ms\n + scipy==1.14.1\n", True),
    ],
)
def test_package_and_git_steps_count_only_when_visible_and_effective(
    repo: Path, step: str, out: str, counts: bool
) -> None:
    sid = "s-pkg-" + str(abs(hash((step, out))) % 10**8)
    cmd = "python3 scripts/run_quant.py"
    _fail(repo, sid, cmd)
    _bash_pre(repo, sid, step)
    _bash_post(repo, sid, step, stdout=out)
    expected = "verified_crash_resolved" if counts else "recovered_without_change"
    assert _pass(repo, sid, cmd, stdout="ok\n")["status"] == expected


@pytest.mark.parametrize("real_edit", [False, True])
def test_rerun_rewriting_a_snapshotted_file_is_not_its_own_fix(repo: Path, real_edit: bool) -> None:
    sid = f"s-snapself-{real_edit}"
    cmd = "python3 scripts/run_quant.py"
    out_file = repo / "results" / "summary.csv"
    out_file.parent.mkdir(exist_ok=True)
    out_file.write_text("old\n", encoding="utf-8")
    _fail(repo, sid, cmd)
    _edit(repo, sid, "results/summary.csv", apply=real_edit)  # a failed edit when not real
    _bash_pre(repo, sid, cmd)  # the re-run starts: change state is fixed here
    out_file.write_text("rewritten by the run\n", encoding="utf-8")
    expected = "verified_crash_resolved" if real_edit else "recovered_without_change"
    assert _pass(repo, sid, cmd, stdout="ok\n")["status"] == expected


@pytest.mark.parametrize(
    ("tool", "tool_input", "expected"),
    [
        ("Edit", {"file_path": "src/a.py"}, True),
        ("Write", {"file_path": "src/a.py", "content": "x"}, True),
        ("MultiEdit", {"file_path": "src/a.py", "edits": []}, True),
        ("NotebookEdit", {"notebook_path": "nb/a.ipynb"}, True),
        ("apply_patch", {"command": "*** Begin Patch\n*** Update File: src/x.py\n@@\n-a\n+b\n*** End Patch\n"}, True),
        ("Edit", {"file_path": ".living/learnings.md"}, False),
        ("Write", {"file_path": ".mycelium/notes.json"}, False),
        ("Write", {"file_path": "/private/tmp/elsewhere/notes.md", "content": "x"}, False),
        ("Bash", {"command": "sed -i 's/a/b/' src/a.py"}, True),
        ("Bash", {"command": "git checkout -- src/a.py"}, True),
        ("Bash", {"command": "pip install numpy==2.1"}, True),
        ("Bash", {"command": "uv pip install scipy"}, True),
        ("Bash", {"command": "uv sync"}, True),
        ("Bash", {"command": "python3 -m pip install scipy==1.14.1"}, True),
        ("Bash", {"command": "rm -rf build/cache"}, True),
        ("Bash", {"command": "echo fixed > src/flag.txt"}, True),
        ("Bash", {"command": "python3 run.py > results/out.csv"}, True),
        ("Bash", {"command": "python3 run.py > /dev/null 2>&1"}, False),
        ("Bash", {"command": "python3 run.py 2> err.log"}, False),
        ("Bash", {"command": "echo 'do not rm the cache'"}, False),
        ("Bash", {"command": "git stash list"}, False),
        ("Bash", {"command": "mkdir -p .mycelium/run/tmp"}, False),
        ("Bash", {"command": "touch /private/tmp/elsewhere/x"}, False),
        ("Bash", {"command": "cat src/a.py"}, False),
        ("Bash", {"command": "git status && git diff"}, False),
        ("Bash", {"command": "pytest tests/test_a.py 2>&1 | tail -5"}, False),
        ("Read", {"file_path": "src/a.py"}, False),
    ],
)
def test_is_mutating_tool_event(repo: Path, tool: str, tool_input: dict, expected: bool) -> None:
    assert ar.is_mutating_tool_event(tool, tool_input, repo) is expected


# --- exact identity: a different command never resolves the pending record ---------


@pytest.mark.parametrize(
    "other",
    [
        "pytest tests/test_quant.py --deselect tests/test_quant.py::test_nan",
        "pytest --help tests/test_quant.py",
        "pytest --co tests/test_quant.py",
        "pytest -k 'not nan' tests/test_quant.py",
        "python3 -m pytest tests/test_quant.py -x",
        "pytest tests/",
    ],
)
def test_different_command_after_change_is_not_credited(repo: Path, other: str) -> None:
    sid = "s-other"
    cmd = "pytest tests/test_quant.py"
    _fail(repo, sid, cmd)
    _edit(repo, sid)
    res = _pass(repo, sid, other)
    assert res["status"] != "verified_crash_resolved"
    assert _pending(repo, sid)["status"] == "pending"
    # Positive control in the same session: the exact command still credits.
    assert _pass(repo, sid, cmd)["status"] == "verified_crash_resolved"


def test_same_text_in_another_directory_is_a_different_command(repo: Path) -> None:
    (repo / "sub").mkdir()
    a = ar.command_identity("pytest", repo, repo)
    b = ar.command_identity("pytest", repo, repo / "sub")
    assert a and b and a != b


# --- observable-success shapes -------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd", "shape"),
    [
        ("pytest tests/test_a.py", "single"),
        ("PYTHONDONTWRITEBYTECODE=1 pytest tests/test_a.py -q", "single"),
        ("cd sub && pytest tests/test_a.py", "single"),
        ("python3 scripts/run.py --in data.csv > out.log 2>&1", "single"),
        ("python3 - <<'EOF'\nimport x\nraise SystemExit(1)\nEOF", "single"),
        ("python3 scripts/run.py \\\n  --fast", "single"),
        ("pytest tests/test_a.py 2>&1 | tail -20", "test_pipe"),
        ("python3 -m pytest tests -q | tail -n 5", "test_pipe"),
        ("uv run pytest tests | head -40", "test_pipe"),
        ('python3 scripts/run.py; echo "exit=$?"', "exit_echo"),
        ("python3 scripts/run.py; echo $?", "exit_echo"),
        ("python3 x.py |& tail -20", "ineligible"),
        ("python3 x.py ||\necho fallback", "ineligible"),
        ("python3 x.py;\necho done", "ineligible"),
        ("bash -c 'python3 x.py || true'", "ineligible"),
        ("bash -lc 'python3 x.py || true'", "ineligible"),
        ("bash -ec 'python3 x.py'", "ineligible"),
        ("uv run bash -lc 'python3 x.py'", "ineligible"),
        ("bash -o pipefail -c 'python3 x.py'", "ineligible"),
        ("bash scripts/run.sh", "single"),
        ("python3 - <<'EOF' || true\nimport x\nEOF", "ineligible"),
        ("python3 - <<'EOF' | tail -3\nimport x\nEOF", "ineligible"),
        ("python3 - <<'EOF' 2>&1\nimport x\nEOF", "single"),
        ("pytest tests/test_a.py | grep passed", "ineligible"),
        ("python3 scripts/run.py | tail -5", "ineligible"),
        ("python3 a.py; python3 b.py", "ineligible"),
        ("python3 a.py && python3 b.py", "ineligible"),
        ("python3 a.py || true", "ineligible"),
        ("python3 a.py &", "ineligible"),
        ("cd sub && cd deeper && pytest", "ineligible"),
        ("cat scripts/run.py", "ineligible"),
        ("git status", "ineligible"),
        ("ls -la", "ineligible"),
        ("", "ineligible"),
    ],
)
def test_credit_shape(cmd: str, shape: str) -> None:
    assert ar.credit_shape(cmd) == shape


@pytest.mark.parametrize(
    ("cmd", "shape", "out", "ok"),
    [
        ("pytest t.py", "single", "3 passed in 0.1s", True),
        ("pytest t.py", "single", "", False),
        ("pytest t.py", "single", "5 passed, 1 failed in 0.3s", False),
        ("pytest t.py", "single", "no tests ran in 0.01s", False),
        ("pytest --co t.py", "single", "collected 0 items", False),
        ("pytest t.py", "single", "0 passed", False),
        ("pytest t.py | tail -3", "test_pipe", "2 passed, 1 deselected in 0.2s", True),
        ("pytest t.py | tail -3", "test_pipe", "", False),
        ("python3 run.py", "single", "", True),
        ('python3 run.py; echo "exit=$?"', "exit_echo", "OK\nexit=0\n", True),
        ('python3 run.py; echo "exit=$?"', "exit_echo", "exit=1\n", False),
        ('python3 run.py; echo "exit=$?"', "exit_echo", "OK\n", False),
        ('python3 run.py; echo "exit=$?"', "exit_echo", "exit=0\nexit=1\n", False),
        ("python3 run.py; echo $?", "exit_echo", "qc status: 0 warnings\n1\n", False),
        ("python3 run.py; echo $?", "exit_echo", "done\n0\n", True),
        ('python3 run.py; echo "exit code: $?"', "exit_echo", "exit code: 1\n", False),
        ('python3 run.py; echo "exit code: $?"', "exit_echo", "exit code: 0\n", True),
    ],
)
def test_passing_output_ok(cmd: str, shape: str, out: str, ok: bool) -> None:
    assert ar.passing_output_ok(cmd, shape, out) is ok


def test_piped_test_runner_credit_requires_visible_passing_summary(repo: Path) -> None:
    cmd = "pytest tests/test_quant.py 2>&1 | tail -5"
    # Claude reports a failing piped pytest as PostToolUse (the pipe exits 0).
    for sid, out, expected in (
        ("s-pipe-ok", "2 passed in 0.1s\n", "verified_crash_resolved"),
        ("s-pipe-blind", "\n", "recovered_unverifiable"),
    ):
        hit = ar.run_active_recall({
            "hook_event_name": "PostToolUse",
            "session_id": sid,
            "cwd": str(repo),
            "tool_name": "Bash",
            "tool_input": {"command": cmd},
            "tool_response": {"stdout": f"E   {NAN_ERR}\n1 failed in 0.2s\n", **CLAUDE_OK},
        })
        assert hit["status"] == "hit"
        _edit(repo, sid)
        assert _pass(repo, sid, cmd, stdout=out)["status"] == expected


def test_compound_command_closes_as_unverifiable(repo: Path) -> None:
    sid = "s-compound"
    cmd = "python3 scripts/prep.py && pytest tests/test_quant.py"
    assert _fail(repo, sid, cmd)["status"] == "hit"
    _edit(repo, sid)
    assert _pass(repo, sid, cmd)["status"] == "recovered_unverifiable"
    assert not _sentinel(repo).exists()


def test_silent_clean_pass_counts_as_response_evidence(repo: Path) -> None:
    sid = "s-silent"
    cmd = "python3 scripts/run_quant.py"
    assert _fail(repo, sid, cmd)["status"] == "hit"
    _edit(repo, sid)
    assert _pass(repo, sid, cmd, stdout="")["status"] == "verified_crash_resolved"


def test_line_continuations_join_into_one_command() -> None:
    cmd = "python3 scripts/run.py \\\n  --in data.csv \\\n  --fast"
    segs = ar._split_shell_segments(cmd)
    assert len(segs) == 1
    assert ar.command_identity(cmd) == ar.command_identity("python3 scripts/run.py --in data.csv --fast")
    # An escaped backslash before a newline is not a continuation.
    assert len(ar._split_shell_segments("echo a\\\\\npython3 b.py")) == 2


# --- stale pending state -------------------------------------------------------------


def test_old_format_and_expired_pending_records_are_dropped(repo: Path) -> None:
    sid = "s-stale"
    sdir = repo / ".mycelium" / "sessions" / sid
    sdir.mkdir(parents=True)
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    cmd = "pytest tests/test_quant.py"
    ident = ar.command_identity(cmd, repo, repo)
    (sdir / "pending-error-recovery.json").write_text(json.dumps({
        "status": "pending",
        "entry_ids": ["L-2"],
        "pending_by_fp": {"pytest|tests/test_quant.py": {"entry_ids": ["L-2"]}},
        "pending_by_cmd": {ident: {"entry_ids": ["L-2"], "canonical_keys": [], "change_seen": True,
                                   "credit_shape": "single", "updated_at": old_ts}},
    }), encoding="utf-8")
    _sentinel(repo).write_text(sid + "\n", encoding="utf-8")
    assert ar._has_unresolved_pending(repo, sid) is False
    res = _pass(repo, sid, cmd)
    assert res["status"] != "verified_crash_resolved"
    assert _pending(repo, sid)["status"] == "closed"
    assert not _sentinel(repo).exists()


# --- same-command failure evidence (quarantine input) --------------------------------


def _write_events(repo: Path, sid: str, events: list[dict]) -> None:
    sdir = repo / ".mycelium" / "sessions" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "active-recall-events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )


def _hit(eid: str = "L-9", sid_: str = "z9") -> dict:
    return {"entry_id": eid, "canonical_key": f"local:sample_repo:{sid_}", "stable_id": sid_,
            "tier": "local", "store": "sample_repo", "source_file": "learnings",
            "title": "Rule Z", "mitigation_type": "ambient-awareness"}


def _err(ident: str, *, injected: bool) -> dict:
    ev = {"event": "PostToolUseFailure", "hook_event": "PostToolUseFailure", "status": "hit",
          "confirmed_failure": True, "command_identity": ident,
          "error_matched_keys": ["local:sample_repo:z9"]}  # the lesson matched the error text
    if injected:
        ev["injected_hits"] = [_hit()]
    else:
        ev["deduped_keys"] = ["local:sample_repo:z9"]
    return ev


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        # Unrelated command failing with the same error class does not count.
        ([_err("cmd:A", injected=True), _err("cmd:B", injected=False)], False),
        # The same command failing again after the lesson was shown counts.
        ([_err("cmd:A", injected=True), _err("cmd:A", injected=False)], True),
        # ... unless that command passed later (credited or not).
        ([_err("cmd:A", injected=True), _err("cmd:A", injected=False),
          {"event": "recovered_without_change", "command_identity": "cmd:A"}], False),
        # A prompt-time warning followed by some failure does not count.
        ([{"event": "UserPromptSubmit", "hook_event": "UserPromptSubmit", "injected_hits": [_hit()]},
          _err("cmd:A", injected=False)], False),
        # A warning right before exactly this command, which then failed, counts.
        ([{"event": "PreToolUse", "hook_event": "PreToolUse", "command_identity": "cmd:A",
           "injected_hits": [_hit()]}, _err("cmd:A", injected=False)], True),
        # A warning before a different command does not.
        ([{"event": "PreToolUse", "hook_event": "PreToolUse", "command_identity": "cmd:B",
           "injected_hits": [_hit()]}, _err("cmd:A", injected=False)], False),
    ],
)
def test_post_injection_error_counts_only_the_same_command(repo: Path, events: list, expected: bool) -> None:
    _write_events(repo, "s-ev", events)
    res = ra.evaluate_session(repo, session_id="s-ev", update_ledger=False)
    by_key = {e["canonical_key"]: e for e in res["evaluated"]}
    got = by_key["local:sample_repo:z9"]["outcome"] == "post_injection_error"
    assert got is expected


def test_credit_events_without_command_identity_are_ignored(repo: Path) -> None:
    # Telemetry written by the older, looser oracle has no command identity.
    _write_events(repo, "s-legacy", [
        _err("cmd:A", injected=True),
        {"event": "verified_crash_resolved", "canonical_keys": ["local:sample_repo:z9"]},
    ])
    res = ra.evaluate_session(repo, session_id="s-legacy", update_ledger=False)
    by_key = {e["canonical_key"]: e for e in res["evaluated"]}
    assert by_key["local:sample_repo:z9"]["outcome"] != "verified_crash_resolved"


# --- quarantine rule, reactive-only consumption, release ---------------------------


@pytest.mark.parametrize(
    ("post_err", "crash_res", "proactive", "quarantined"),
    [
        (2, 0, 0, True),
        (3, 1, 0, True),
        (2, 1, 0, False),
        (5, 5, 0, False),
        (1, 0, 8, True),
        (1, 1, 8, False),
        (1, 0, 7, False),
    ],
)
def test_net_evidence_quarantine_rule(post_err: int, crash_res: int, proactive: int, quarantined: bool) -> None:
    outcomes = {
        "post_injection_error": post_err,
        "verified_crash_resolved": crash_res,
        "injected_proactive": proactive,
        "injected_reactive_unresolved": 0,
    }
    _esc, q = ra.compute_escalation_and_quarantine(
        outcomes, tier="local", mitigation_type="ambient-awareness", source_file="learnings"
    )
    assert q is quarantined


def _write_v3_ledger(repo: Path, entries: dict) -> None:
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps({"schema_version": "3", "entries": entries}), encoding="utf-8"
    )


def _l2_key(repo: Path) -> str:
    return next(e for e in mi.parse_living_entries(repo / ".living") if e["entry_id"] == "L-2")["canonical_key"]


def test_quarantine_pauses_proactive_push_but_not_error_recall(repo: Path) -> None:
    ck = _l2_key(repo)
    _write_v3_ledger(repo, {ck: {"entry_id": "L-2", "canonical_key": ck, "tier": "local",
                                 "quarantined": True, "outcomes": {"post_injection_error": 2}}})
    living = repo / ".living"
    proactive = mi.query_index(living, mode="error", error=NAN_ERR, include_quarantined=False)
    reactive = mi.query_index(living, mode="error", error=NAN_ERR, include_quarantined=True)
    assert "L-2" not in [m["entry_id"] for m in proactive["matches"]]
    assert "L-2" in [m["entry_id"] for m in reactive["matches"]]
    # End to end: a matching failure still shows the paused lesson.
    assert "L-2" in _fail(repo, "s-q", "pytest tests/test_quant.py")["injected_ids"]


def test_release_clears_quarantine_and_refuses_ambiguous_display_ids(repo: Path) -> None:
    ck = _l2_key(repo)
    _write_v3_ledger(repo, {
        ck: {"entry_id": "L-2", "canonical_key": ck, "tier": "local", "quarantined": True,
             "post_injection_error": 2, "outcomes": {"post_injection_error": 2, "verified_crash_resolved": 0}},
        "local:sample_repo:aaa": {"entry_id": "L-7", "tier": "local", "quarantined": True, "outcomes": {}},
        "parent:umbrella:bbb": {"entry_id": "L-7", "tier": "parent", "quarantined": True, "outcomes": {}},
    })
    amb = ra.release_entry(repo, "L-7")
    assert amb["ok"] is False and amb["reason"] == "ambiguous_display_id"
    assert ra.main(["release", "L-2", "--repo", str(repo)]) == 0
    rec = ra.load_ledger(repo)["entries"][ck]
    assert rec["quarantined"] is False
    assert rec["outcomes"]["post_injection_error"] == 0
    assert rec["released_post_injection_error"] == 2
    assert ck.lower() not in mi._load_quarantined_keys(repo)


def test_pre_v3_ledger_is_ignored_and_archived_once(repo: Path) -> None:
    ck = _l2_key(repo)
    old = {"schema_version": "2", "entries": {ck: {"entry_id": "L-2", "quarantined": True,
                                                   "verified_crash_resolved": 4}}}
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium" / "recall-ledger.json").write_text(json.dumps(old), encoding="utf-8")
    assert ra.load_ledger(repo)["entries"] == {}
    assert mi._load_quarantined_keys(repo) == set()
    sid = "s-arch"
    _fail(repo, sid, "pytest tests/test_quant.py")
    ar.run_active_recall({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)})
    new = json.loads((repo / ".mycelium" / "recall-ledger.json").read_text(encoding="utf-8"))
    assert new["schema_version"] == "3"
    assert new["entries"][ck].get("verified_crash_resolved", 0) == 0
    archive = repo / ".mycelium" / "recall-ledger.pre-v3.json"
    assert json.loads(archive.read_text(encoding="utf-8")) == old


def test_stop_advisory_ids_are_tier_qualified() -> None:
    assert ar._qualified_entry_id({"entry_id": "L-3", "tier": "local"}) == "L-3"
    assert ar._qualified_entry_id(
        {"entry_id": "L-3", "tier": "parent", "canonical_key": "parent:umbrella:abc"}
    ) == "parent:umbrella/L-3"


# --- through the real shell hook (fast path + sentinel) -----------------------------


def test_shell_hook_positive_control_and_flaky_negative(repo: Path) -> None:
    def hook(payload: dict) -> None:
        proc = _run_hook(payload, repo, env_extra={"MYCELIUM_FEDERATED_RECALL": "0"})
        assert proc.returncode == 0, proc.stderr

    cmd = "pytest tests/test_quant.py"
    for sid, with_edit, expected in (("s-sh-pos", True, "verified_crash_resolved"),
                                     ("s-sh-flaky", False, "recovered_without_change")):
        hook({"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": str(repo),
              "tool_name": "Bash", "tool_input": {"command": cmd}, "error": f"Exit code 1\n{NAN_ERR}"})
        assert _sentinel(repo).is_file()
        if with_edit:
            hook({"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(repo),
                  "tool_name": "Edit", "tool_input": {"file_path": str(repo / "src" / "fix.py")}})
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "fix.py").write_text(f"# fixed for {sid}\n", encoding="utf-8")
        hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo),
              "tool_name": "Bash", "tool_input": {"command": cmd},
              "tool_response": {"stdout": "3 passed in 0.1s\n", **CLAUDE_OK}})
        events = [
            json.loads(ln)
            for ln in (repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl").read_text().splitlines()
            if ln.strip()
        ]
        assert events[-1]["event"] == expected
        assert not _sentinel(repo).exists()


# --- regressions from the adversarial verification round -----------------------------


def test_rerun_with_side_effects_is_not_its_own_change(repo: Path) -> None:
    for i, cmd in enumerate((
        "python3 scripts/run_quant.py > results/summary.csv",
        "python3 -m pip install scipy==1.14.1",
        "uv sync",
    )):
        sid = f"s-self-{i}"
        _fail(repo, sid, cmd)
        _bash_pre(repo, sid, cmd)
        assert _pass(repo, sid, cmd, stdout="ok\n")["status"] == "recovered_without_change", cmd


@pytest.mark.parametrize("kind", ["failed_edit", "outside_write", "internal_mkdir", "reverted"])
def test_non_changes_earn_no_credit(repo: Path, kind: str) -> None:
    sid = f"s-nc-{kind}"
    cmd = "python3 scripts/run_quant.py"
    _fail(repo, sid, cmd)
    if kind == "failed_edit":
        _edit(repo, sid, "src/fix.py", apply=False)  # "String to replace not found"
    elif kind == "outside_write":
        _edit(repo, sid, "/private/tmp/outside-repo/notes.md", apply=False)
    elif kind == "internal_mkdir":
        _bash_pre(repo, sid, "mkdir -p .mycelium/run/tmp")
        _bash_post(repo, sid, "mkdir -p .mycelium/run/tmp")
    else:
        target = repo / "analysis" / "spatial" / "score_neighborhood.py"
        original = target.read_text(encoding="utf-8")
        _edit(repo, sid, str(target))
        target.write_text(original, encoding="utf-8")  # edited, then reverted
    assert _pass(repo, sid, cmd, stdout="")["status"] == "recovered_without_change"


def test_background_and_interrupted_runs_do_not_resolve(repo: Path) -> None:
    sid = "s-bg"
    cmd = "pytest tests/test_quant.py"
    _fail(repo, sid, cmd)
    _edit(repo, sid)
    bg = ar.run_active_recall({
        "hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo), "tool_name": "Bash",
        "tool_input": {"command": cmd, "run_in_background": True},
        "tool_response": {"stdout": "", **CLAUDE_OK, "backgroundTaskId": "b1"},
    })
    intr = ar.run_active_recall({
        "hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo), "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "tool_response": {"stdout": "3 passed\n", **{**CLAUDE_OK, "interrupted": True}},
    })
    assert bg["status"] != "verified_crash_resolved" and intr["status"] != "verified_crash_resolved"
    assert _pending(repo, sid)["status"] == "pending"
    assert _pass(repo, sid, cmd)["status"] == "verified_crash_resolved"  # positive control


@pytest.mark.parametrize(("code", "credited"), [(1, False), (0, True)])
def test_string_response_exit_code_decides(repo: Path, code: int, credited: bool) -> None:
    """A text response that states a non-zero exit is a failure even with quiet output."""
    sid = f"s-str-{code}"
    cmd = "python3 scripts/run_quant.py"
    _fail(repo, sid, cmd)
    _edit(repo, sid)
    res = ar.run_active_recall({
        "hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo), "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "tool_response": f"Exit code: {code}\nOutput:\nqc checked 120 rows\n",
    })
    assert (res["status"] == "verified_crash_resolved") is credited


def test_helpful_lesson_is_not_blamed_after_a_second_fix(repo: Path) -> None:
    """fail, fix, pass, fail again (lesson already shown), fix, pass: credit, never blame."""
    cmd = "pytest tests/test_quant.py"

    def hook(payload: dict) -> None:
        proc = _run_hook(payload, repo, env_extra={"MYCELIUM_FEDERATED_RECALL": "0"})
        assert proc.returncode == 0, proc.stderr

    for sid in ("s-twice-1", "s-twice-2"):
        for round_ in range(2):
            hook({"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": str(repo),
                  "tool_name": "Bash", "tool_input": {"command": cmd}, "error": f"Exit code 1\n{NAN_ERR}"})
            hook({"hook_event_name": "PreToolUse", "session_id": sid, "cwd": str(repo),
                  "tool_name": "Edit", "tool_input": {"file_path": str(repo / "src" / "fix.py")}})
            (repo / "src").mkdir(exist_ok=True)
            (repo / "src" / "fix.py").write_text(f"# {sid} {round_}\n", encoding="utf-8")
            hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo),
                  "tool_name": "Bash", "tool_input": {"command": cmd},
                  "tool_response": {"stdout": "3 passed\n", **CLAUDE_OK}})
        hook({"hook_event_name": "Stop", "session_id": sid, "cwd": str(repo)})
    rec = _l2_record(repo)
    assert rec["post_injection_error"] == 0
    assert rec["verified_crash_resolved"] == 2
    assert rec["quarantined"] is False


def test_fix_then_single_later_failure_is_not_blame(repo: Path) -> None:
    _write_events(repo, "s-later", [
        _err("cmd:A", injected=True),
        {"event": "verified_crash_resolved", "command_identity": "cmd:A",
         "canonical_keys": ["local:sample_repo:z9"]},
        _err("cmd:A", injected=False),
    ])
    res = ra.evaluate_session(repo, session_id="s-later", update_ledger=False)
    by_key = {e["canonical_key"]: e for e in res["evaluated"]}
    assert by_key["local:sample_repo:z9"]["outcome"] == "verified_crash_resolved"


def test_repeat_failure_after_budget_is_spent_still_counts(repo: Path) -> None:
    sid = "s-budget"
    cmd = "pytest tests/test_quant.py"
    assert _fail(repo, sid, cmd)["status"] == "hit"
    # Spend the whole session budget, reactive reserve included.
    st = repo / ".mycelium" / "sessions" / sid / "active-recall-state.json"
    state = json.loads(st.read_text(encoding="utf-8"))
    state["total_chars_injected"] = 10_000_000
    st.write_text(json.dumps(state), encoding="utf-8")
    second = _fail(repo, sid, cmd)
    assert second["status"] == "budget_exhausted"
    assert second.get("hook_output") is None  # nothing shown
    ev = ra.evaluate_session(repo, session_id=sid, update_ledger=False)
    l2 = next(e for e in ev["evaluated"] if e["entry_id"] == "L-2")
    assert l2["outcome"] == "post_injection_error"


def test_release_accepts_the_advisory_display_id(repo: Path) -> None:
    _write_v3_ledger(repo, {
        "parent:umbrella:abc": {"entry_id": "L-3", "tier": "parent", "quarantined": True,
                                "outcomes": {"post_injection_error": 2}},
        "local:sample_repo:def": {"entry_id": "L-3", "tier": "local", "quarantined": True, "outcomes": {}},
    })
    shown = ar._qualified_entry_id({"entry_id": "L-3", "tier": "parent", "canonical_key": "parent:umbrella:abc"})
    res = ra.release_entry(repo, shown)
    assert res["ok"] is True and res["canonical_key"] == "parent:umbrella:abc"


@pytest.mark.parametrize("paused", [False, True])
def test_paused_lesson_needs_a_confirmed_failure(repo: Path, paused: bool) -> None:
    """Error text in a successful command's output is not a confirmed failure."""
    if paused:
        ck = _l2_key(repo)
        _write_v3_ledger(repo, {ck: {"entry_id": "L-2", "canonical_key": ck, "tier": "local",
                                     "quarantined": True, "outcomes": {"post_injection_error": 2}}})
    res = ar.run_active_recall({
        "hook_event_name": "PostToolUse", "session_id": f"s-unconf-{paused}", "cwd": str(repo),
        "tool_name": "Bash", "tool_input": {"command": "python3 scripts/run_quant.py"},
        "tool_response": {"stdout": f"{NAN_ERR}\n", **CLAUDE_OK},
    })
    shown = "L-2" in (res.get("injected_ids") or [])
    assert shown is (not paused)  # control: the unpaused lesson is shown for the same output


@pytest.mark.parametrize(
    ("response", "credited"),
    [
        ("Chunk ID: 7\nWall time: 0.4 seconds\nProcess exited with code 1\nOutput:\nqc checked 120 rows\n", False),
        ("Command: python3 scripts/run_quant.py\nExit code: 1\nOutput:\nqc checked 120 rows\n", False),
        ('{"output": "qc checked 120 rows", "metadata": {"exit_code": 1}}', False),
        ({"output": "Exit code: 1\nOutput:\nqc checked 120 rows\n"}, False),
        ("Chunk ID: 7\nWall time: 0.4 seconds\nProcess exited with code 0\nOutput:\nqc checked 120 rows\n", True),
        # No exit header: the status is unknown, so the record stays pending (never credit).
        ("done\nqc checked 120 rows\nExit code: 1 rows flagged for review\n", False),
    ],
)
def test_codex_text_formats_carry_the_exit_status(repo: Path, response: object, credited: bool) -> None:
    sid = "s-cx-" + str(abs(hash(str(response))) % 10**8)
    cmd = "python3 scripts/run_quant.py"
    _fail(repo, sid, cmd)
    _edit(repo, sid)
    res = ar.run_active_recall({
        "hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(repo), "tool_name": "Bash",
        "tool_input": {"command": cmd}, "tool_response": response,
    })
    assert (res["status"] == "verified_crash_resolved") is credited


def test_lucky_retry_does_not_erase_repeat_failures(repo: Path) -> None:
    _write_events(repo, "s-lucky", [
        _err("cmd:A", injected=True),
        _err("cmd:A", injected=False),
        {"event": "recovered_without_change", "command_identity": "cmd:A",
         "canonical_keys": ["local:sample_repo:z9"]},
        _err("cmd:A", injected=False),
    ])
    res = ra.evaluate_session(repo, session_id="s-lucky", update_ledger=False)
    by_key = {e["canonical_key"]: e for e in res["evaluated"]}
    assert by_key["local:sample_repo:z9"]["outcome"] == "post_injection_error"


@pytest.mark.parametrize("step", ["sed -i '' 's/1/2/' src/only.py", "sed -i 's/1/2/' src/only.py", "cp src/fixed.py src/only.py"])
def test_shell_made_fix_is_credited(repo: Path, step: str) -> None:
    """A fix made by a shell step (no Edit tool, nothing else snapshotted) earns credit."""
    sid = "s-shellfix-" + str(abs(hash(step)) % 10**8)
    cmd = "python3 scripts/run_quant.py"
    target = repo / "src" / "only.py"
    target.parent.mkdir(exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    (repo / "src" / "fixed.py").write_text("x = 2\n", encoding="utf-8")
    _fail(repo, sid, cmd)
    _bash_pre(repo, sid, step)
    target.write_text("x = 2\n", encoding="utf-8")  # what the step did
    _bash_post(repo, sid, step)
    _bash_pre(repo, sid, cmd)
    assert _pass(repo, sid, cmd, stdout="ok\n")["status"] == "verified_crash_resolved"
