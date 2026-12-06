"""Regressions from the review of the active-recall stack.

- A command longer than the stored query text closes its own pending record.
- A file a command writes as its output (a log, a tee copy, a new directory) is
  not a fix to another failing command; content written from the command line is.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from test_active_recall import _run_hook  # noqa: E402
from test_recall_exact_rerun import (  # noqa: E402,F401
    CLAUDE_OK,
    NAN_ERR,
    _bash_post,
    _bash_pre,
    _fail,
    _l2_record,
    _pass,
    _pending,
    _sentinel,
    repo,
)

# Drives the real shell hook (bash 3.2 on macOS), so it runs in the macOS CI job too.
pytestmark = pytest.mark.platform


# --- a long command closes its own pending record --------------------------------


def _hook_ok(repo: Path, payload: dict) -> subprocess.CompletedProcess:
    proc = _run_hook({"cwd": str(repo), **payload}, repo,
                     env_extra={"MYCELIUM_FEDERATED_RECALL": "0", "MYCELIUM_GLOBAL_RECALL": "0"})
    assert proc.returncode == 0, proc.stderr
    return proc


def _heredoc_command(body_len: int) -> str:
    lines: list[str] = []
    while sum(len(ln) + 1 for ln in lines) < body_len:
        lines.append(f"# step {len(lines):04d}: filter NaN weights before quantile_transform")
    return "python3 - <<'EOF'\n" + "\n".join(lines) + "\nimport scripts.run_quant\nEOF"


@pytest.mark.parametrize("body_len", [100, 1600])
def test_long_command_fail_fail_edit_pass_is_credited(repo: Path, body_len: int) -> None:
    """The pending record must be keyed by the identity of the whole command. A
    command longer than the stored query text (1500 characters) was keyed by its
    truncated text, so its passing re-run never found it: the lesson was blamed
    and the fast-path sentinel stayed behind."""
    sid = f"s-long-{body_len}"
    cmd = _heredoc_command(body_len)
    assert len(cmd) > body_len
    hit = _hook_ok(repo, {"hook_event_name": "UserPromptSubmit", "session_id": sid,
                          "prompt": "quantile_transform crashes on NaN weights; filter them first"})
    assert "L-2" in hit.stdout
    for _ in range(2):
        _hook_ok(repo, {"hook_event_name": "PostToolUseFailure", "session_id": sid, "tool_name": "Bash",
                        "tool_input": {"command": cmd}, "error": f"Exit code 1\n{NAN_ERR}"})
    assert _sentinel(repo).is_file()
    _hook_ok(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Edit",
                    "tool_input": {"file_path": str(repo / "src" / "fix.py")}})
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "fix.py").write_text("x = 2  # fixed\n", encoding="utf-8")
    _hook_ok(repo, {"hook_event_name": "PreToolUse", "session_id": sid, "tool_name": "Bash",
                    "tool_input": {"command": cmd}})
    _hook_ok(repo, {"hook_event_name": "PostToolUse", "session_id": sid, "tool_name": "Bash",
                    "tool_input": {"command": cmd}, "tool_response": {"stdout": "ok\n", **CLAUDE_OK}})
    _hook_ok(repo, {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": False})
    events = [
        json.loads(ln)
        for ln in (repo / ".mycelium" / "sessions" / sid / "active-recall-events.jsonl").read_text().splitlines()
        if ln.strip()
    ]
    assert [e["event"] for e in events if e.get("mode") == "recovery"] == ["verified_crash_resolved"]
    assert not _sentinel(repo).exists()
    assert _pending(repo, sid)["status"] != "pending"
    rec = _l2_record(repo)
    assert rec["verified_crash_resolved"] == 1
    assert rec["post_injection_error"] == 0


# --- a command's output file is not a fix ------------------------------------------


@pytest.mark.parametrize(
    "step",
    [
        "pytest tests/test_quant.py -x > pytest-output.log 2>&1",
        "pytest tests/test_quant.py -x >> logs/pytest.log",
        "pytest tests/test_quant.py -x 2>&1 | tee pytest-output.log",
        "pytest tests/test_quant.py -x | cat > pytest-output.log",
        "python3 scripts/run_quant.py --debug > results/debug.txt",
        "mkdir -p logs/run1",
    ],
)
def test_output_artifact_of_another_command_is_not_a_fix(repo: Path, step: str) -> None:
    """Flaky test: it fails, a logging run writes its output to a file, then the
    unchanged command passes. The log is that run's output, not a fix."""
    sid = "s-artifact-" + str(abs(hash(step)) % 10**8)
    cmd = "pytest tests/test_quant.py"
    (repo / "logs").mkdir(exist_ok=True)
    (repo / "logs" / "pytest.log").write_text("old run\n", encoding="utf-8")
    _fail(repo, sid, cmd)
    _bash_pre(repo, sid, step)
    if step.startswith("mkdir"):
        (repo / "logs" / "run1").mkdir(parents=True)
    else:
        target = next(t for t in ("pytest-output.log", "logs/pytest.log", "results/debug.txt") if t in step)
        (repo / target).parent.mkdir(parents=True, exist_ok=True)
        with (repo / target).open("a", encoding="utf-8") as fh:
            fh.write("F\nFAILED tests/test_quant.py::test_q\n")
    _fail(repo, sid, step, err="")
    _bash_pre(repo, sid, cmd)
    assert _pass(repo, sid, cmd)["status"] == "recovered_without_change"


@pytest.mark.parametrize(
    ("step", "snapshotted"),
    [
        ("pytest -x > out.log 2>&1", []),
        ("python3 run.py 2> err.log", []),
        ("echo oops >&2", []),
        ("mkdir -p results/new", []),
        ("python3 run.py | tee out.txt", []),
        ("cat data.csv | python3 clean.py > clean.csv", []),
        ("echo x > a.txt\npytest > b.log", ["a.txt"]),
        ("echo x | tee -a a.txt b.txt", ["a.txt", "b.txt"]),
        ("cat a.py b.py > c.py", ["c.py"]),
        ("cat <<'EOF' | tee src/x.py\nbody > not_a_target.py\nEOF", ["src/x.py"]),
        ("patch -p1 < missing.diff", []),
        ("git checkout -- src/x.py > co.log", ["src/x.py"]),
        ("mv build/new.py src/x.py", ["build/new.py", "src/x.py"]),
    ],
)
def test_snapshot_paths_follow_the_authored_content_rule(repo: Path, step: str, snapshotted: list) -> None:
    import active_recall as ar

    assert sorted(ar.bash_snapshot_paths(step, repo, repo)) == sorted(snapshotted)


@pytest.mark.parametrize(
    "step",
    [
        "cat > src/fix.py <<'EOF'\nx = 2\nEOF",
        "cat <<'EOF' > src/fix.py\nx = 2\nEOF",
        "printf 'x = 2\\n' > src/fix.py",
        "echo 'x = 2' | tee src/fix.py",
        "tee src/fix.py <<'EOF'\nx = 2\nEOF",
        "cp src/fixed.py src/fix.py",
    ],
)
def test_content_written_from_the_command_line_is_a_fix(repo: Path, step: str) -> None:
    """Positive control: a file the agent writes with echo, printf, cat or tee from
    text on the command line (or copies into place) is an authored change and still
    earns credit."""
    sid = "s-authored-" + str(abs(hash(step)) % 10**8)
    cmd = "python3 scripts/run_quant.py"
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "fix.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "src" / "fixed.py").write_text("x = 2\n", encoding="utf-8")
    _fail(repo, sid, cmd)
    _bash_pre(repo, sid, step)
    (repo / "src" / "fix.py").write_text("x = 2\n", encoding="utf-8")  # what the step did
    _bash_post(repo, sid, step)
    _bash_pre(repo, sid, cmd)
    assert _pass(repo, sid, cmd, stdout="ok\n")["status"] == "verified_crash_resolved"
