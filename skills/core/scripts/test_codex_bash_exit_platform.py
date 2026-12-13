"""Tests for resolving Codex Bash PostToolUse exit codes from transcript_path.

Codex's Bash PostToolUse sends only raw stdout/stderr in `tool_response`, while
the session rollout at `transcript_path` already contains the `event_msg` /
`item_completed` / `CommandExecution` record with `item.id == tool_use_id` and
an integer `item.exit_code`. These tests cover both the hook library helpers
(`mycelium_bash_exit`, `mycelium_payload_preload`, `mycelium_post_tool_bash_exit`)
and end-to-end `mycelium-post-action.sh` / `mycelium-data-tracker.sh` runs under
`/bin/bash`.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
LIB = HOOKS_DIR / "mycelium-hook-lib.sh"
FIXTURE = json.loads(
    (HERE / "testdata" / "codex-0.171-posttooluse-bash.json").read_text(encoding="utf-8")
)

SID = "019b9999-2222-3333-4444-555555555555"
SUBAGENT_ID = "019b9999-aaaa-bbbb-cccc-dddddddddddd"


def _item_event(
    call_id: str,
    *,
    event_type: str = "item_completed",
    thread_id: str = SID,
    status: object = "completed",
    exit_code: object = 0,
    include_exit_code: bool = True,
) -> dict:
    item: dict[str, object] = {
        "type": "CommandExecution",
        "id": call_id,
        "status": status,
    }
    if include_exit_code:
        item["exit_code"] = exit_code
    return {
        "type": "event_msg",
        "payload": {
            "type": event_type,
            "thread_id": thread_id,
            "item": item,
        },
    }


def _write_transcript(path: Path, *records: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for rec in records:
            if isinstance(rec, str):
                handle.write(rec)
                if not rec.endswith("\n"):
                    handle.write("\n")
            else:
                handle.write(json.dumps(rec) + "\n")
    return path


def _make_codex_home(tmp_path: Path) -> tuple[Path, Path]:
    codex_home = tmp_path / "codex_home"
    transcript = codex_home / "sessions" / "2026" / "12" / "01" / "rollout-main.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("", encoding="utf-8")
    return codex_home, transcript


def _run_bash_exit(
    payload: dict,
    *,
    host: str = "codex",
    codex_home: Path | str | None = None,
    home: Path | None = None,
    mode: str = "both",
    export_host: bool = True,
    python_dir: Path | None = None,
) -> tuple[str, str]:
    """Run `mycelium_post_tool_bash_exit` via preload and/or direct `mycelium_bash_exit`.

    Returns `(preloaded_exit, direct_exit)`.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    if export_host and host:
        env["MYCELIUM_HOOK_HOST"] = host
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)
    else:
        env.pop("CODEX_HOME", None)
    if home is not None:
        env["HOME"] = str(home)
    if python_dir is not None:
        env["PATH"] = f"{python_dir}:{env.get('PATH', '')}"

    host_setup = "" if export_host else f"MYCELIUM_HOOK_HOST={shlex.quote(host)}\n"
    script = (
        "set -euo pipefail\n"
        f"{host_setup}"
        f"source {shlex.quote(str(LIB))}\n"
        "INPUT=$(cat)\n"
        "PRELOAD_EXIT=''\n"
        "DIRECT_EXIT=''\n"
    )
    if mode in ("both", "preload"):
        script += (
            "mycelium_payload_preload INPUT 'opt:hook_event_name' "
            "'get:tool_input.run_in_background' 'get:tool_response.backgroundTaskId' "
            "'opt:error' 'exit:'\n"
            "mycelium_post_tool_bash_exit INPUT\n"
            "PRELOAD_EXIT=\"$MYCELIUM_BASH_EXIT\"\n"
        )
    if mode in ("both", "direct"):
        script += (
            "MYCELIUM__PC_READY=false\n"
            "DIRECT_EXIT=$(mycelium_bash_exit INPUT || true)\n"
        )
    script += "printf '%s\\t%s\\n' \"$PRELOAD_EXIT\" \"$DIRECT_EXIT\"\n"

    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    parts = proc.stdout.rstrip("\n").split("\t")
    assert len(parts) == 2, repr(proc.stdout)
    return parts[0], parts[1]


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    living = repo / ".living"
    living.mkdir()
    for name in ("learnings.md", "decisions.md", "conventions.md"):
        (living / name).write_text(f"# {name.split('.')[0].title()}\n", encoding="utf-8")
    (repo / "analysis").mkdir()
    (repo / "analysis" / "run.py").write_text(
        "from pathlib import Path\nPath('out.txt').write_text('ok\\n')\n",
        encoding="utf-8",
    )
    git = ["git", "-C", str(repo), "-c", "user.email=t@e.invalid", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "baseline"], check=True)
    return repo.resolve()


def _run_hook(
    hook_name: str,
    repo: Path,
    payload: dict,
    *,
    codex_home: Path,
    host: str = "codex",
) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env["MYCELIUM_HOOK_HOST"] = host
    env["CODEX_HOME"] = str(codex_home)
    env["MYCELIUM_KNOWLEDGE_DIR"] = str(repo.parent / "knowledge")
    env["MYCELIUM_KNOWLEDGE_AUDIT_WAIT"] = "1"
    return subprocess.run(
        ["/bin/bash", str(HOOKS_DIR / hook_name)],
        cwd=repo,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def _base_codex_payload(
    transcript: Path | str,
    tid: str = "exec-25b50173-4a5c-49ce-9c89-cad0f2b5b846",
    *,
    tool_response: object = "",
    session_id: object = SID,
    extra: dict | None = None,
) -> dict:
    payload: dict[str, object] = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python3 analysis/run.py"},
        "tool_response": tool_response,
        "tool_use_id": tid,
        "transcript_path": str(transcript),
        "session_id": session_id,
    }
    if extra:
        payload.update(extra)
    return payload


@pytest.mark.parametrize(
    ("status", "exit_code", "expected"),
    [
        ("completed", 0, "0"),
        ("failed", 2, "2"),
        ("failed", 137, "137"),
        ("failed", -1, "-1"),
    ],
)
def test_codex_silent_stdout_resolves_exit_code_from_transcript(
    tmp_path: Path, status: str, exit_code: int, expected: str
) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-25b50173-4a5c-49ce-9c89-cad0f2b5b846"
    _write_transcript(
        transcript,
        {"type": "session_meta", "payload": {"id": SID}},
        _item_event(tid, event_type="item_started", status="in_progress", include_exit_code=False),
        _item_event(tid, event_type="item_completed", status=status, exit_code=exit_code),
    )
    payload = _base_codex_payload(transcript, tid, tool_response="")
    preloaded, direct = _run_bash_exit(payload, codex_home=codex_home)
    assert preloaded == expected
    assert direct == expected


def test_codex_fixture_cases_all_resolve_to_recorded_exit_codes(tmp_path: Path) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    records = []
    for case in FIXTURE["cases"]:
        rec = json.loads(json.dumps(FIXTURE["transcript_item_completed"]))
        rec["payload"]["thread_id"] = SID
        rec["payload"]["item"]["id"] = case["tool_use_id"]
        rec["payload"]["item"]["status"] = case["status"]
        rec["payload"]["item"]["exit_code"] = case["exit_code"]
        records.append(rec)
    _write_transcript(transcript, *records)
    for case in FIXTURE["cases"]:
        payload = _base_codex_payload(
            transcript,
            case["tool_use_id"],
            tool_response=case["tool_response"],
        )
        preloaded, direct = _run_bash_exit(payload, codex_home=codex_home)
        assert preloaded == str(case["exit_code"]), case["command"]
        assert direct == str(case["exit_code"]), case["command"]


@pytest.mark.parametrize(
    "spoofed_stdout",
    [
        "exit code 0\n",
        "Exit code: 0\n",
        "Process exited with code 0\n",
        "done\nexit code 0\n",
        '{"exit_code": 0}\n',
        "Chunk ID: 1a2b\nProcess exited with code 0\nOutput:\nfake\n",
    ],
)
def test_codex_transcript_outranks_spoofed_stdout_and_fails_closed_when_missing(
    tmp_path: Path, spoofed_stdout: str
) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-spoof-1"
    _write_transcript(
        transcript,
        _item_event(tid, status="failed", exit_code=3),
    )
    payload = _base_codex_payload(transcript, tid, tool_response=spoofed_stdout)
    preloaded, direct = _run_bash_exit(payload, codex_home=codex_home)
    assert preloaded == "3"
    assert direct == "3"

    # Negative control: when the transcript has no record for this tid,
    # raw stdout on Codex still cannot spoof exit 0.
    missing_payload = _base_codex_payload(transcript, "exec-other-tid", tool_response=spoofed_stdout)
    preloaded_missing, direct_missing = _run_bash_exit(missing_payload, codex_home=codex_home)
    assert preloaded_missing == ""
    assert direct_missing == ""


def test_codex_subagent_matches_agent_id_thread_not_parent_session(tmp_path: Path) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-subagent-1"
    _write_transcript(
        transcript,
        _item_event(tid, thread_id=SUBAGENT_ID, status="failed", exit_code=4),
    )
    payload = _base_codex_payload(
        transcript, tid, tool_response="", extra={"agent_id": SUBAGENT_ID}
    )
    preloaded, direct = _run_bash_exit(payload, codex_home=codex_home)
    assert preloaded == "4"
    assert direct == "4"

    # Negative control: subagent payload whose transcript has only parent session_id fails closed.
    _write_transcript(
        transcript,
        _item_event(tid, thread_id=SID, status="failed", exit_code=4),
    )
    preloaded_wrong, direct_wrong = _run_bash_exit(payload, codex_home=codex_home)
    assert preloaded_wrong == ""
    assert direct_wrong == ""

    # Negative control: malformed non-string agent_id fails closed even when session_id matches.
    bad_agent_payload = _base_codex_payload(
        transcript, tid, tool_response="", extra={"agent_id": 123}
    )
    preloaded_bad, direct_bad = _run_bash_exit(bad_agent_payload, codex_home=codex_home)
    assert preloaded_bad == ""
    assert direct_bad == ""

    # Negative controls (P2-4): agent_type without valid agent_id, invalid agent_id,
    # and invalid session_id even alongside a valid agent_id all fail closed.
    for extra in (
        {"agent_type": "worker"},
        {"agent_type": "worker", "agent_id": None},
        {"agent_type": "worker", "agent_id": ""},
        {"agent_id": ""},
        {"agent_id": ".."},
    ):
        p = _base_codex_payload(transcript, tid, tool_response="", extra=extra)
        assert _run_bash_exit(p, codex_home=codex_home) == ("", ""), extra

    _write_transcript(
        transcript,
        _item_event(tid, thread_id=SUBAGENT_ID, status="failed", exit_code=4),
    )
    for bad_sid in (123, "..", "", "bad/sid"):
        p = _base_codex_payload(
            transcript, tid, tool_response="", session_id=bad_sid, extra={"agent_id": SUBAGENT_ID}
        )
        assert _run_bash_exit(p, codex_home=codex_home) == ("", ""), bad_sid


@pytest.mark.parametrize(
    ("name", "records_fn", "payload_overrides"),
    [
        (
            "wrong-thread-id",
            lambda tid: [_item_event(tid, thread_id="other-thread", status="completed", exit_code=0)],
            {},
        ),
        (
            "missing-session-and-agent-id",
            lambda tid: [_item_event(tid, status="completed", exit_code=0)],
            {"session_id": None},
        ),
        (
            "missing-exit-code",
            lambda tid: [_item_event(tid, status="completed", include_exit_code=False)],
            {},
        ),
        (
            "bool-exit-code-true",
            lambda tid: [_item_event(tid, status="completed", exit_code=True)],
            {},
        ),
        (
            "bool-exit-code-false",
            lambda tid: [_item_event(tid, status="completed", exit_code=False)],
            {},
        ),
        (
            "string-exit-code",
            lambda tid: [_item_event(tid, status="completed", exit_code="0")],
            {},
        ),
        (
            "in-progress-status",
            lambda tid: [_item_event(tid, status="in_progress", exit_code=0)],
            {},
        ),
        (
            "contradictory-status-failed-exit-zero",
            lambda tid: [_item_event(tid, status="failed", exit_code=0)],
            {},
        ),
        (
            "contradictory-status-completed-exit-nonzero",
            lambda tid: [_item_event(tid, status="completed", exit_code=1)],
            {},
        ),
        (
            "huge-exit-code-out-of-range",
            lambda tid: [_item_event(tid, status="failed", exit_code=10**7)],
            {},
        ),
        (
            "hundred-thousand-digit-exit-code",
            lambda tid: [
                '{"type":"event_msg","payload":{"type":"item_completed",'
                f'"thread_id":"{SID}","item":{{"type":"CommandExecution",'
                f'"id":"{tid}","status":"failed","exit_code":1{"0" * 100000}}}}}'
            ],
            {},
        ),
        (
            "started-wrong-thread-before-completed",
            lambda tid: [
                _item_event(
                    tid,
                    event_type="item_started",
                    thread_id="other-thread",
                    status="in_progress",
                    include_exit_code=False,
                ),
                _item_event(tid, event_type="item_completed", status="completed", exit_code=0),
            ],
            {},
        ),
        (
            "started-after-completed",
            lambda tid: [
                _item_event(tid, event_type="item_completed", status="completed", exit_code=0),
                _item_event(tid, event_type="item_started", status="in_progress", include_exit_code=False),
            ],
            {},
        ),
        (
            "conflicting-duplicate-exit-codes",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                _item_event(tid, status="failed", exit_code=1),
            ],
            {},
        ),
        (
            "torn-lifecycle-json-line",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                '{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution"',
            ],
            {},
        ),
        (
            "torn-non-object-line-naming-tid",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                f'not-json-prefix {tid} truncated',
            ],
            {},
        ),
        (
            "torn-braced-line-naming-tid",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                f'{{"type":"event_msg","payload":{{"id":"{tid}","nested":{{"a":1}}}}',
            ],
            {},
        ),
        (
            "json-escaped-conflicting-lifecycle-keywords",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                (
                    '{"type":"event_msg","payload":{"type":"item_\\u0063ompleted",'
                    f'"thread_id":"{SID}","item":{{"type":"Command\\u0045xecution",'
                    f'"id":"{tid}","status":"failed","exit_code":1}}}}}}'
                ),
            ],
            {},
        ),
        (
            "json-escaped-conflicting-keywords-and-id",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                (
                    '{"type":"event_msg","payload":{"type":"item_\\u0063ompleted",'
                    f'"thread_id":"{SID}","item":{{"type":"Command\\u0045xecution",'
                    f'"id":"\\u0065{tid[1:]}","status":"failed","exit_code":1}}}}}}'
                ),
            ],
            {},
        ),
        (
            "json-escaped-started-after-completed",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                (
                    '{"type":"event_msg","payload":{"type":"item_\\u0073tarted",'
                    f'"thread_id":"{SID}","item":{{"type":"Command\\u0045xecution",'
                    f'"id":"{tid}","status":"in_progress"}}}}}}'
                ),
            ],
            {},
        ),
        (
            "torn-unicode-escaped-line",
            lambda tid: [
                _item_event(tid, status="completed", exit_code=0),
                '{"type":"event_msg","payload":{"type":"item_\\u0063ompleted"',
            ],
            {},
        ),
        (
            "invalid-tid-dotdot",
            lambda _tid: [_item_event("..", status="completed", exit_code=0)],
            {"tool_use_id": ".."},
        ),
        (
            "invalid-tid-slash",
            lambda _tid: [_item_event("exec/1", status="completed", exit_code=0)],
            {"tool_use_id": "exec/1"},
        ),
        (
            "invalid-tid-newline",
            lambda _tid: [_item_event("exec-1\n", status="completed", exit_code=0)],
            {"tool_use_id": "exec-1\n"},
        ),
        (
            "missing-transcript-path",
            lambda tid: [_item_event(tid, status="completed", exit_code=0)],
            {"transcript_path": None},
        ),
    ],
)
def test_codex_malformed_or_contradictory_evidence_fails_closed(
    tmp_path: Path, name: str, records_fn, payload_overrides: dict
) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-failclosed-1"
    records = records_fn(tid)
    if name.startswith("json-escaped-"):
        # Prove the escaped-keyword fixtures are valid JSON (testing semantic
        # contradiction rather than a JSON syntax error).
        for rec in records:
            if isinstance(rec, str):
                assert isinstance(json.loads(rec), dict), name
    _write_transcript(transcript, *records)
    payload = _base_codex_payload(transcript, tid, tool_response="", extra=payload_overrides)
    if payload.get("transcript_path") is None:
        payload.pop("transcript_path", None)
    if payload.get("session_id") is None:
        payload.pop("session_id", None)
    preloaded, direct = _run_bash_exit(payload, codex_home=codex_home)
    assert preloaded == "", name
    assert direct == "", name


def test_codex_json_escaped_id_standalone_and_duplicate_identical_succeed(tmp_path: Path) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)

    # 1. Standalone escaped-ID record (no unescaped duplicate) + unrelated \u line & huge int.
    tid_esc = "exec-esc-1"
    escaped_record = json.dumps(_item_event(tid_esc, status="failed", exit_code=5)).replace(
        '"exec-esc-1"', '"\\u0065xec-esc-1"'
    )
    assert json.loads(escaped_record)["payload"]["item"]["id"] == tid_esc
    _write_transcript(
        transcript,
        '{"type":"note","text":"em dash \\u2014 ok","big":1' + "0" * 50000 + "}",
        escaped_record,
    )
    payload_esc = _base_codex_payload(transcript, tid_esc, tool_response="")
    assert _run_bash_exit(payload_esc, codex_home=codex_home) == ("5", "5")

    # 2. Duplicate identical records succeed cleanly.
    tid_dup = "exec-dup-1"
    _write_transcript(
        transcript,
        _item_event(tid_dup, status="failed", exit_code=5),
        _item_event(tid_dup, status="failed", exit_code=5),
    )
    payload_dup = _base_codex_payload(transcript, tid_dup, tool_response="")
    assert _run_bash_exit(payload_dup, codex_home=codex_home) == ("5", "5")


def test_codex_transcript_containment_rejects_symlinks_outside_traversal_and_fifo(
    tmp_path: Path,
) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-path-1"
    record = _item_event(tid, status="completed", exit_code=0)

    # Positive control: regular file strictly inside $CODEX_HOME/sessions.
    _write_transcript(transcript, record)
    pre, direct = _run_bash_exit(_base_codex_payload(transcript, tid), codex_home=codex_home)
    assert pre == "0" and direct == "0"

    # 1. File outside $CODEX_HOME/sessions.
    outside = tmp_path / "elsewhere" / "rollout.jsonl"
    _write_transcript(outside, record)
    assert _run_bash_exit(_base_codex_payload(outside, tid), codex_home=codex_home) == ("", "")

    # 2. Symlinked transcript file inside sessions pointing outside.
    link_file = transcript.parent / "link-rollout.jsonl"
    link_file.symlink_to(outside)
    assert _run_bash_exit(_base_codex_payload(link_file, tid), codex_home=codex_home) == ("", "")

    # 3. Symlinked ancestor directory inside sessions pointing outside.
    link_dir = codex_home / "sessions" / "linked_day"
    link_dir.symlink_to(outside.parent)
    assert _run_bash_exit(
        _base_codex_payload(link_dir / "rollout.jsonl", tid), codex_home=codex_home
    ) == ("", "")

    # 4. Path traversal (`..`) inside transcript_path.
    traversal = str(codex_home / "sessions" / "2026" / ".." / ".." / "elsewhere" / "rollout.jsonl")
    assert _run_bash_exit(_base_codex_payload(traversal, tid), codex_home=codex_home) == ("", "")

    # 5. Relative CODEX_HOME fails closed instead of falling back to ~/.codex.
    assert _run_bash_exit(
        _base_codex_payload(transcript, tid), codex_home="relative/codex_home"
    ) == ("", "")

    # 6. Symlinked $CODEX_HOME/sessions directory itself fails closed.
    linked_home = tmp_path / "linked_codex_home"
    linked_home.mkdir()
    (linked_home / "sessions").symlink_to(codex_home / "sessions")
    assert _run_bash_exit(
        _base_codex_payload(linked_home / "sessions" / "2026" / "12" / "01" / "rollout-main.jsonl", tid),
        codex_home=linked_home,
    ) == ("", "")

    # 7. Non-.jsonl suffix fails closed.
    wrong_ext = transcript.with_suffix(".txt")
    _write_transcript(wrong_ext, record)
    assert _run_bash_exit(_base_codex_payload(wrong_ext, tid), codex_home=codex_home) == ("", "")

    # 8. Directory named *.jsonl fails closed.
    dir_jsonl = transcript.parent / "dir.jsonl"
    dir_jsonl.mkdir()
    assert _run_bash_exit(_base_codex_payload(dir_jsonl, tid), codex_home=codex_home) == ("", "")

    # 9. FIFO named *.jsonl fails closed without hanging (O_NONBLOCK + S_ISREG).
    fifo_jsonl = transcript.parent / "pipe.jsonl"
    os.mkfifo(fifo_jsonl)
    assert _run_bash_exit(_base_codex_payload(fifo_jsonl, tid), codex_home=codex_home) == ("", "")


def test_codex_transcript_default_home_and_bounded_tail_read(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    transcript = fake_home / ".codex" / "sessions" / "2026" / "rollout.jsonl"
    tid_old = "exec-old-beyond-tail"
    tid_new = "exec-new-in-tail"
    pad_line = json.dumps({"type": "event_msg", "payload": {"type": "note", "blob": "x" * 65536}})
    transcript.parent.mkdir(parents=True)
    with transcript.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(_item_event(tid_old, status="completed", exit_code=0)) + "\n")
        for _ in range(36):  # > 2 MiB padding
            handle.write(pad_line + "\n")
        handle.write(json.dumps(_item_event(tid_new, status="failed", exit_code=9)) + "\n")

    # Within tail (using default ~/.codex/sessions via HOME, no CODEX_HOME).
    assert _run_bash_exit(
        _base_codex_payload(transcript, tid_new), codex_home=None, home=fake_home
    ) == ("9", "9")
    # Older than 2 MiB tail -> fails closed.
    assert _run_bash_exit(
        _base_codex_payload(transcript, tid_old), codex_home=None, home=fake_home
    ) == ("", "")


def test_codex_dict_stdout_and_list_spoofing_and_non_utf8_lines(tmp_path: Path) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-dict-spoof-1"
    _write_transcript(transcript, _item_event(tid, status="failed", exit_code=3))

    # Dict with JSON inside stdout/stderr or list envelope: transcript 3 wins.
    for spoof in (
        {"stdout": '{"exit_code": 0}', "stderr": ""},
        ['{"exit_code": 0}'],
    ):
        payload = _base_codex_payload(transcript, tid, tool_response=spoof)
        assert _run_bash_exit(payload, codex_home=codex_home) == ("3", "3")

    # Missing transcript record: stdout/output/bare-list JSON must never spoof exit 0.
    for spoof in (
        {"stdout": '{"exit_code": 0}', "stderr": ""},
        {"output": '{"exit_code": 0}'},
        {"aggregated_output": '{"exit_code": 0}'},
        {"formatted_output": '{"exit_code": 0}'},
        ['{"exit_code": 0}'],
    ):
        spoof_missing = _base_codex_payload(transcript, "exec-missing-tid", tool_response=spoof)
        assert _run_bash_exit(spoof_missing, codex_home=codex_home) == ("", ""), spoof

    # Program-output string under `output` must not shadow real `metadata.exit_code` (both key orders),
    # and bare string list elements are not decoded unless inside `{"type": "input_text", "text": ...}`.
    for resp in (
        {"output": '{"exit_code": 0}', "metadata": {"exit_code": 5}},
        {"metadata": {"exit_code": 5}, "output": '{"exit_code": 0}'},
        [{"type": "input_text", "text": '{"exit_code": 5}'}],
    ):
        no_tpath = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_response": resp}
        assert _run_bash_exit(no_tpath, host="codex", codex_home=codex_home) == ("5", "5"), resp
        _, direct_claude = _run_bash_exit(no_tpath, host="claude", codex_home=codex_home, mode="direct")
        assert direct_claude == "5", resp

    bare_list_no_tpath = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_response": ['{"exit_code": 0}'],
    }
    assert _run_bash_exit(bare_list_no_tpath, host="codex", codex_home=codex_home) == ("", "")

    # Torn transcript + list envelope: doubtful transcript fails closed even over list.
    _write_transcript(
        transcript,
        _item_event(tid, status="failed", exit_code=3),
        '{"type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution"',
    )
    assert _run_bash_exit(
        _base_codex_payload(transcript, tid, tool_response=['{"exit_code": 0}']),
        codex_home=codex_home,
    ) == ("", "")

    # Non-UTF-8 bytes in unrelated line do not break valid tid, but in a line naming tid fail closed.
    with transcript.open("wb") as handle:
        handle.write(b"non-utf8 unrelated \xff\xfe\n")
        handle.write(json.dumps(_item_event(tid, status="failed", exit_code=7)).encode("utf-8") + b"\n")
    assert _run_bash_exit(_base_codex_payload(transcript, tid), codex_home=codex_home) == ("7", "7")

    with transcript.open("ab") as handle:
        handle.write(f"bad utf8 {tid} ".encode("utf-8") + b"\xff\xfe\n")
    assert _run_bash_exit(_base_codex_payload(transcript, tid), codex_home=codex_home) == ("", "")


def test_codex_symlinked_ancestor_above_sessions_root_is_allowed(tmp_path: Path) -> None:
    """Symlinks above `$CODEX_HOME/sessions` (e.g. macOS `/var` -> `/private/var`) work."""
    real_base = tmp_path / "real_parent"
    codex_home = real_base / "codex_home"
    transcript = codex_home / "sessions" / "2026" / "rollout.jsonl"
    tid = "exec-above-link-1"
    _write_transcript(transcript, _item_event(tid, status="failed", exit_code=11))

    linked_base = tmp_path / "linked_parent"
    linked_base.symlink_to(real_base)
    linked_codex_home = linked_base / "codex_home"
    linked_transcript = linked_codex_home / "sessions" / "2026" / "rollout.jsonl"

    assert _run_bash_exit(
        _base_codex_payload(transcript, tid), codex_home=linked_codex_home
    ) == ("11", "11")
    assert _run_bash_exit(
        _base_codex_payload(linked_transcript, tid), codex_home=codex_home
    ) == ("11", "11")
    assert _run_bash_exit(
        _base_codex_payload(linked_transcript, tid), codex_home=linked_codex_home
    ) == ("11", "11")


def test_claude_host_and_background_launches_do_not_use_codex_transcript(tmp_path: Path) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-claude-bg-1"
    _write_transcript(transcript, _item_event(tid, status="failed", exit_code=3))

    # Claude PostToolUse -> 0 (not 3 from Codex transcript); direct mycelium_bash_exit -> "".
    claude_payload = _base_codex_payload(transcript, tid, tool_response="")
    pre, direct = _run_bash_exit(claude_payload, host="claude", codex_home=codex_home)
    assert pre == "0"
    assert direct == ""

    # Unset MYCELIUM_HOOK_HOST (defaults to claude) and antigravity-cli never read Codex transcript.
    pre_unset, direct_unset = _run_bash_exit(claude_payload, host="", codex_home=codex_home)
    assert pre_unset == "0"
    assert direct_unset == ""
    pre_agy, direct_agy = _run_bash_exit(claude_payload, host="antigravity-cli", codex_home=codex_home)
    assert pre_agy == ""
    assert direct_agy == ""

    # Claude PostToolUseFailure -> error header, never Codex transcript.
    claude_fail = _base_codex_payload(
        transcript,
        tid,
        tool_response="",
        extra={"hook_event_name": "PostToolUseFailure", "error": "Exit code 7\nboom"},
    )
    pre_fail, _ = _run_bash_exit(claude_fail, host="claude", codex_home=codex_home, mode="preload")
    assert pre_fail == "7"

    # Codex background launches (run_in_background or backgroundTaskId) -> MYCELIUM_BASH_EXIT stays "".
    bg_payload = _base_codex_payload(
        transcript,
        tid,
        tool_response="",
        extra={"tool_input": {"command": "python3 run.py", "run_in_background": True}},
    )
    pre_bg, _ = _run_bash_exit(bg_payload, host="codex", codex_home=codex_home, mode="preload")
    assert pre_bg == ""

    bg_task_payload = _base_codex_payload(
        transcript,
        tid,
        tool_response={"backgroundTaskId": "bg-1"},
    )
    pre_bg_task, _ = _run_bash_exit(bg_task_payload, host="codex", codex_home=codex_home, mode="preload")
    assert pre_bg_task == ""


def test_unexported_host_var_and_host_flip_cache_isolation(tmp_path: Path) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-unexported-1"
    _write_transcript(transcript, _item_event(tid, status="failed", exit_code=6))
    payload = _base_codex_payload(transcript, tid, tool_response="")

    # Unexported shell variable MYCELIUM_HOOK_HOST=codex works for both preload and direct.
    pre, direct = _run_bash_exit(payload, host="codex", codex_home=codex_home, export_host=False)
    assert pre == "6"
    assert direct == "6"

    # Flipping MYCELIUM_HOOK_HOST, CODEX_HOME, or HOME after preload must invalidate the `exit:` cache,
    # and enabling nocasematch with MYCELIUM_HOOK_HOST=CODEX must not falsely match cached codex.
    other_codex_home = tmp_path / "other_codex_home"
    (other_codex_home / "sessions").mkdir(parents=True)
    fake_home = tmp_path / "fake_home"
    home_transcript = fake_home / ".codex" / "sessions" / "2026" / "rollout-home.jsonl"
    _write_transcript(home_transcript, _item_event(tid, status="failed", exit_code=8))
    home_payload = _base_codex_payload(home_transcript, tid, tool_response="")

    env = {k: v for k, v in os.environ.items() if not k.startswith("MYCELIUM_")}
    env["CODEX_HOME"] = str(codex_home)
    script = (
        "set -euo pipefail\n"
        f"source {shlex.quote(str(LIB))}\n"
        "INPUT=$(cat)\n"
        "MYCELIUM_HOOK_HOST=claude\n"
        "mycelium_payload_preload INPUT 'exit:'\n"
        "CLAUDE_OUT=$(mycelium_bash_exit INPUT || true)\n"
        "MYCELIUM_HOOK_HOST=codex\n"
        "CODEX_OUT=$(mycelium_bash_exit INPUT || true)\n"
        "mycelium_payload_preload INPUT 'exit:'\n"
        f"export CODEX_HOME={shlex.quote(str(other_codex_home))}\n"
        "OTHER_CH_OUT=$(mycelium_bash_exit INPUT || true)\n"
        f"export CODEX_HOME={shlex.quote(str(codex_home))}\n"
        "mycelium_payload_preload INPUT 'exit:'\n"
        "shopt -s nocasematch\n"
        "MYCELIUM_HOOK_HOST=CODEX\n"
        "NOCASE_OUT=$(mycelium_bash_exit INPUT || true)\n"
        "shopt -u nocasematch\n"
        "MYCELIUM_HOOK_HOST=codex\n"
        "unset CODEX_HOME\n"
        f"HOME_INPUT={shlex.quote(json.dumps(home_payload))}\n"
        f"export HOME={shlex.quote(str(tmp_path / 'empty_home'))}\n"
        "mycelium_payload_preload HOME_INPUT 'exit:'\n"
        "EMPTY_HOME_OUT=$(mycelium_bash_exit HOME_INPUT || true)\n"
        f"export HOME={shlex.quote(str(fake_home))}\n"
        "REAL_HOME_OUT=$(mycelium_bash_exit HOME_INPUT || true)\n"
        "printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "
        "\"$CLAUDE_OUT\" \"$CODEX_OUT\" \"$OTHER_CH_OUT\" \"$NOCASE_OUT\" \"$EMPTY_HOME_OUT\" \"$REAL_HOME_OUT\"\n"
    )
    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    assert proc.stdout.rstrip("\n").split("\t") == ["", "6", "", "", "", "8"]


def test_codex_legacy_responses_without_transcript_and_structured_dict_still_decode(
    tmp_path: Path,
) -> None:
    codex_home, transcript = _make_codex_home(tmp_path)
    # Structured dict still wins even when transcript has no matching record.
    structured = _base_codex_payload(transcript, "exec-unlisted", tool_response={"exit_code": 2})
    assert _run_bash_exit(structured, codex_home=codex_home) == ("2", "2")

    # Legacy unified-exec header without transcript_path still decodes.
    legacy = {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "python3 run.py"},
        "tool_response": (
            "Chunk ID: 1a2b\nWall time: 0.4 seconds\nProcess exited with code 3\n"
            "Original token count: 5\nOutput:\nboom\n"
        ),
    }
    assert _run_bash_exit(legacy, codex_home=codex_home) == ("3", "3")


def test_codex_transcript_exit_works_under_system_python39_when_present(tmp_path: Path) -> None:
    sys_py = Path("/usr/bin/python3")
    if not sys_py.exists():
        pytest.skip("no /usr/bin/python3 on this machine")
    bin_dir = tmp_path / "py39bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys_py)

    codex_home, transcript = _make_codex_home(tmp_path)
    tid = "exec-py39-1"
    _write_transcript(transcript, _item_event(tid, status="failed", exit_code=42))
    payload = _base_codex_payload(transcript, tid, tool_response="")
    pre, direct = _run_bash_exit(payload, codex_home=codex_home, python_dir=bin_dir)
    assert pre == "42"
    assert direct == "42"


def test_post_action_hook_logs_real_codex_exit_codes_and_guards_failed_and_chains(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    codex_home, transcript = _make_codex_home(tmp_path)

    # Start session so active session log exists.
    start = _run_hook(
        "mycelium-health.sh",
        repo,
        {"cwd": str(repo), "hook_event_name": "SessionStart", "source": "startup", "session_id": SID},
        codex_home=codex_home,
    )
    assert start.returncode == 0, start.stderr

    # 1. Single command exiting 0 -> logs `- Exit: 0`.
    tid_ok = "exec-post-ok"
    _write_transcript(transcript, _item_event(tid_ok, status="completed", exit_code=0))
    ok = _run_hook(
        "mycelium-post-action.sh",
        repo,
        {
            "cwd": str(repo),
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_use_id": tid_ok,
            "transcript_path": str(transcript),
            "tool_input": {"command": "python3 analysis/run.py"},
            "tool_response": "",
        },
        codex_home=codex_home,
    )
    assert ok.returncode == 0, ok.stderr

    # 2. Single command exiting 1 -> still proven executed and logs `- Exit: 1`.
    tid_fail = "exec-post-fail"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_item_event(tid_fail, status="failed", exit_code=1)) + "\n")
    fail = _run_hook(
        "mycelium-post-action.sh",
        repo,
        {
            "cwd": str(repo),
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_use_id": tid_fail,
            "transcript_path": str(transcript),
            "tool_input": {"command": "python3 analysis/run.py"},
            "tool_response": "",
        },
        codex_home=codex_home,
    )
    assert fail.returncode == 0, fail.stderr

    # 3. Failing AND-chain (`false && python3 analysis/run.py`) with exit 1 -> NOT logged!
    tid_chain = "exec-post-chain-fail"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_item_event(tid_chain, status="failed", exit_code=1)) + "\n")
    chain_fail = _run_hook(
        "mycelium-post-action.sh",
        repo,
        {
            "cwd": str(repo),
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_use_id": tid_chain,
            "transcript_path": str(transcript),
            "tool_input": {"command": "some_check && python3 analysis/run.py"},
            "tool_response": "",
        },
        codex_home=codex_home,
    )
    assert chain_fail.returncode == 0, chain_fail.stderr

    # 4. Succeeding AND-chain (`some_check && python3 analysis/run.py`) with exit 0 -> proven!
    tid_chain_ok = "exec-post-chain-ok"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_item_event(tid_chain_ok, status="completed", exit_code=0)) + "\n")
    chain_ok = _run_hook(
        "mycelium-post-action.sh",
        repo,
        {
            "cwd": str(repo),
            "hook_event_name": "PostToolUse",
            "session_id": SID,
            "tool_name": "Bash",
            "tool_use_id": tid_chain_ok,
            "transcript_path": str(transcript),
            "tool_input": {"command": "some_check && python3 analysis/run.py"},
            "tool_response": "",
        },
        codex_home=codex_home,
    )
    assert chain_ok.returncode == 0, chain_ok.stderr

    logs = [p for p in (repo / ".living" / "log").glob("*.md") if p.name != "LOG_REGISTRY.md"]
    assert len(logs) == 1, logs
    log_text = logs[0].read_text(encoding="utf-8")
    assert "- Exit: 0\n" in log_text, log_text
    assert "- Exit: 1\n" in log_text, log_text
    assert "- Exit: unknown" not in log_text, log_text
    # Exactly three runs logged (single exit 0, single exit 1, AND-chain exit 0; NOT AND-chain exit 1).
    assert log_text.count("- Exit:") == 3, log_text
    assert log_text.count("- Exit: 0\n") == 2, log_text
    assert log_text.count("- Exit: 1\n") == 1, log_text


def test_data_tracker_hook_records_real_codex_exit_and_outcome(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    codex_home, transcript = _make_codex_home(tmp_path)

    start = _run_hook(
        "mycelium-health.sh",
        repo,
        {"cwd": str(repo), "hook_event_name": "SessionStart", "source": "startup", "session_id": SID},
        codex_home=codex_home,
    )
    assert start.returncode == 0, start.stderr

    cases = [
        ("exec-dt-ok", "completed", 0, "success"),
        ("exec-dt-fail", "failed", 2, "failure"),
    ]
    for tid, status, code, _expected_outcome in cases:
        pre = _run_hook(
            "mycelium-io-observer.sh",
            repo,
            {
                "cwd": str(repo),
                "hook_event_name": "PreToolUse",
                "session_id": SID,
                "tool_name": "Bash",
                "tool_use_id": tid,
                "tool_input": {"command": "python3 analysis/run.py"},
            },
            codex_home=codex_home,
        )
        assert pre.returncode == 0, pre.stderr
        (repo / "out.txt").write_text(f"run {tid}\n", encoding="utf-8")
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_item_event(tid, status=status, exit_code=code)) + "\n")
        post = _run_hook(
            "mycelium-data-tracker.sh",
            repo,
            {
                "cwd": str(repo),
                "hook_event_name": "PostToolUse",
                "session_id": SID,
                "tool_name": "Bash",
                "tool_use_id": tid,
                "transcript_path": str(transcript),
                "tool_input": {"command": "python3 analysis/run.py"},
                "tool_response": "",
            },
            codex_home=codex_home,
        )
        assert post.returncode == 0, post.stderr

    events_file = repo / ".mycelium" / "run" / "codex" / SID / "mycelium-data-events.tmp"
    events = [json.loads(ln) for ln in events_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    by_exit = {ev.get("bash_exit"): ev for ev in events}
    assert 0 in by_exit and by_exit[0]["tool_outcome"] == "success", events
    assert 2 in by_exit and by_exit[2]["tool_outcome"] == "failure", events

    obs_file = repo / ".mycelium" / "io" / "obs" / "codex" / f"{SID}.ndjson"
    obs = {
        rec["observation_id"]: rec
        for rec in (json.loads(ln) for ln in obs_file.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    assert obs["codex:exec-dt-ok"]["outcome"] == "success", obs
    assert obs["codex:exec-dt-fail"]["outcome"] == "failure", obs
