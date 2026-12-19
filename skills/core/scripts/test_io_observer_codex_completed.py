"""Reconcile completed-without-Post Codex yielded Bash calls at Stop.

When Codex's `exec_command` yields a PTY (`yield_time_ms`) and the agent never
polls the exited session before the turn ends, Codex fires `PreToolUse` (`Bash`)
and never fires `PostToolUse`, but writes an `event_msg` (`item_completed` /
`CommandExecution`) to its rollout transcript when the process exits.

Because a yielded command may write `item_completed` mid-turn before the agent
polls it and triggers a real `PostToolUse`, reconciliation runs ONLY at `Stop`
(`turn-end`), never mid-turn.
"""

from __future__ import annotations

import hashlib
import io as stdio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import extract_data_lineage as stop  # noqa: E402
import io_observer as io  # noqa: E402
import lineage_index as li  # noqa: E402

SID = "019b1111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "codex_home"
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


def _item_completed(
    call: str,
    *,
    thread_id: str = SID,
    status: object = "completed",
    exit_code: object = 0,
    item_type: str = "CommandExecution",
    payload_type: str = "item_completed",
    event_type: str = "event_msg",
) -> dict:
    item: dict = {"type": item_type, "id": call}
    if status is not None:
        item["status"] = status
    if exit_code is not ...:
        item["exit_code"] = exit_code
    return {
        "type": event_type,
        "payload": {
            "type": payload_type,
            "thread_id": thread_id,
            "item": item,
        },
    }


def _item_started(call: str, *, thread_id: str = SID) -> dict:
    return {
        "type": "event_msg",
        "payload": {
            "type": "item_started",
            "thread_id": thread_id,
            "item": {"type": "CommandExecution", "id": call},
        },
    }


def _transcript(tmp_path: Path, *lines: dict | str, name: str = "2026/rollout.jsonl") -> Path:
    path = tmp_path / "codex_home" / "sessions" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write((line if isinstance(line, str) else json.dumps(line)) + "\n")
    return path


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "out").mkdir()
    return root


def _state(project: Path) -> Path:
    return project / ".mycelium"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _pre(
    project: Path,
    call: str,
    *,
    host: str = "codex",
    session: str = SID,
    tool: str = "Bash",
    agent: str | None = None,
    background: bool = False,
    detached: bool = False,
    command_checked: bool | None = None,
    snapshot: bool = True,
) -> None:
    if command_checked is None:
        command_checked = tool == "Bash"
    io.pre(
        _state(project),
        host=host,
        session=session,
        call_id=call,
        tool=tool,
        agent=agent,
        repo_root=project if snapshot else None,
        snapshot=snapshot,
        background=background,
        detached=detached,
        command_checked=command_checked,
    )


def _post(project: Path, call: str, *, host: str = "codex", session: str = SID, **extra) -> dict:
    obs = io.post(
        _state(project),
        host=host,
        session=session,
        call_id=call,
        tool="Bash",
        repo_root=project,
        outcome="success",
        bash_exit=0,
        **extra,
    )
    assert obs is not None
    return obs


# ---------- codex_transcript_completed unit tests ----------


def test_codex_transcript_completed_accepts_completed_and_failed_with_int_exit(
    tmp_path: Path,
) -> None:
    transcript = _transcript(
        tmp_path,
        _item_started("call_ok"),
        _item_completed("call_ok", status="completed", exit_code=0),
        _item_completed("call_fail", status="failed", exit_code=2),
        _item_completed("call_neg", status="failed", exit_code=-9),
    )
    found = io.codex_transcript_completed(
        str(transcript), SID, {"call_ok", "call_fail", "call_neg", "call_running"}
    )
    assert found == {"call_ok", "call_fail", "call_neg"}


def test_codex_transcript_completed_decodes_json_escaped_call_ids(tmp_path: Path) -> None:
    raw_ok = (
        '{"type":"event_msg","payload":{"type":"item_completed","thread_id":"'
        + SID
        + '","item":{"type":"CommandExecution","id":"\\u0063all_A","status":"completed","exit_code":0}}}'
    )
    transcript = _transcript(tmp_path, raw_ok)
    assert io.codex_transcript_completed(str(transcript), SID, {"call_A"}) == {"call_A"}

    # Contradicting JSON-escaped item_started after completion must fail closed.
    raw_contradict = (
        '{"type":"event_msg","payload":{"type":"item_started","thread_id":"'
        + SID
        + '","item":{"type":"CommandExecution","id":"\\u0063all_A"}}}'
    )
    _transcript(tmp_path, raw_contradict)
    assert io.codex_transcript_completed(str(transcript), SID, {"call_A"}) == set()


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param([], id="no-record"),
        pytest.param([_item_completed("call_A", thread_id="other-thread")], id="wrong-thread"),
        pytest.param([_item_completed("call_A", exit_code=None)], id="null-exit-code"),
        pytest.param([_item_completed("call_A", exit_code=...)], id="missing-exit-code"),
        pytest.param([_item_completed("call_A", exit_code=True)], id="bool-true-exit-code"),
        pytest.param([_item_completed("call_A", exit_code=False)], id="bool-false-exit-code"),
        pytest.param([_item_completed("call_A", exit_code="0")], id="string-exit-code"),
        pytest.param([_item_completed("call_A", status="in_progress", exit_code=0)], id="in-progress"),
        pytest.param([_item_completed("call_A", status="declined", exit_code=0)], id="declined"),
        pytest.param([_item_completed("call_A", status=None, exit_code=0)], id="missing-status"),
        pytest.param([_item_completed("call_A", status=["completed"], exit_code=0)], id="list-status"),
        pytest.param([_item_completed("call_A", status={"s": "completed"}, exit_code=0)], id="dict-status"),
        pytest.param([_item_completed("call_A", item_type="FileChange")], id="wrong-item-type"),
        pytest.param([_item_completed("call_A", payload_type="item_started")], id="wrong-payload-type"),
        pytest.param([_item_completed("call_A", event_type="response_item")], id="wrong-event-type"),
        pytest.param([json.dumps(_item_completed("call_A"))[:-8]], id="torn-json-line"),
        pytest.param(
            [
                _item_completed("call_A", status="completed", exit_code=0),
                _item_completed("call_A", status="in_progress", exit_code=None),
            ],
            id="contradicting-later-record",
        ),
        pytest.param(
            [
                _item_completed("call_A", status="completed", exit_code=0),
                _item_completed("call_A", status="failed", exit_code=1),
            ],
            id="contradicting-exit-code",
        ),
        pytest.param(
            [
                _item_completed("call_A", status="completed", exit_code=0),
                _item_started("call_A"),
            ],
            id="started-after-completed",
        ),
        pytest.param(
            [
                _item_completed("call_A", status="completed", exit_code=0),
                json.dumps(_item_completed("call_A"))[:-5],
            ],
            id="valid-then-torn-line",
        ),
        pytest.param(
            [
                _item_completed("call_A", status="completed", exit_code=0),
                '{"note": "call_A"',
            ],
            id="valid-then-torn-non-lifecycle-line",
        ),
    ],
)
def test_codex_transcript_completed_fails_closed(tmp_path: Path, lines: list) -> None:
    transcript = _transcript(tmp_path, *lines)
    assert io.codex_transcript_completed(str(transcript), SID, {"call_A"}) == set()


@pytest.mark.parametrize(
    "transcript_value",
    [None, "", "relative/rollout.jsonl", 42, "/nonexistent/rollout.jsonl", "/tmp/bad\x00.jsonl"],
)
def test_codex_transcript_completed_rejects_unusable_paths(transcript_value) -> None:
    assert io.codex_transcript_completed(transcript_value, SID, {"call_A"}) == set()


def test_codex_transcript_completed_enforces_sessions_root_containment_and_no_links(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / "codex_home" / "sessions"
    real = _transcript(tmp_path, _item_completed("call_A"))

    # Outside CODEX_HOME/sessions -> rejected
    outside = tmp_path / "outside.jsonl"
    outside.write_text(json.dumps(_item_completed("call_A")) + "\n")
    assert io.codex_transcript_completed(str(outside), SID, {"call_A"}) == set()

    # Non-.jsonl extension inside sessions -> rejected
    wrong_ext = sessions / "rollout.txt"
    wrong_ext.write_text(json.dumps(_item_completed("call_A")) + "\n")
    assert io.codex_transcript_completed(str(wrong_ext), SID, {"call_A"}) == set()

    # Symlinked transcript inside sessions -> rejected
    link = sessions / "link.jsonl"
    link.symlink_to(real)
    assert io.codex_transcript_completed(str(link), SID, {"call_A"}) == set()

    # Symlinked ancestor dir inside sessions -> rejected
    linked_dir = sessions / "linked_dir"
    linked_dir.symlink_to(real.parent)
    assert io.codex_transcript_completed(str(linked_dir / real.name), SID, {"call_A"}) == set()

    # FIFO inside sessions -> rejected
    fifo = sessions / "pipe.jsonl"
    os.mkfifo(fifo)
    assert io.codex_transcript_completed(str(fifo), SID, {"call_A"}) == set()


def test_codex_transcript_completed_tail_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(io, "TRANSCRIPT_TAIL_BYTES", 256)
    early = json.dumps(_item_completed("call_early"))
    filler = json.dumps({"type": "event_msg", "payload": {"pad": "x" * 400}})
    late = json.dumps(_item_completed("call_late"))
    transcript = _transcript(tmp_path, early, filler, late)
    found = io.codex_transcript_completed(str(transcript), SID, {"call_early", "call_late"})
    assert found == {"call_late"}


def test_codex_transcript_completed_scales_linearly_with_256_candidates(tmp_path: Path) -> None:
    calls = {f"exec-shared-prefix-{i:04d}" for i in range(256)}
    filler = [
        json.dumps(
            {
                "type": "response_item",
                "payload": {"id": "exec-shared-prefix-999999", "text": "x" * 200},
            }
        )
    ] * 4_000
    done_lines = [_item_completed(f"exec-shared-prefix-{i:04d}") for i in range(0, 256, 2)]
    transcript = _transcript(tmp_path, *filler, *done_lines)
    start = time.process_time()
    found = io.codex_transcript_completed(str(transcript), SID, calls)
    elapsed = time.process_time() - start
    assert found == {f"exec-shared-prefix-{i:04d}" for i in range(0, 256, 2)}
    assert elapsed < 1.0


def test_intervals_guards_non_string_expire_reason() -> None:
    records = [
        {"seq": 1, "ev": "pre", "call": "c1", "host": "codex", "session": SID, "tool": "Bash"},
        {"seq": 2, "ev": "expire", "call": "c1", "host": "codex", "session": SID,
         "reason": ["host-completed"]},
        {"seq": 3, "ev": "pre", "call": "c2", "host": "codex", "session": SID, "tool": "Bash"},
        {"seq": 4, "ev": "expire", "call": "c2", "host": "codex", "session": SID,
         "reason": {"r": "turn-ended"}},
    ]
    intervals = io._intervals(records)
    assert intervals[io.interval_key("codex", SID, "c1")].end_reason == "age"
    assert intervals[io.interval_key("codex", SID, "c2")].end_reason == "age"


# ---------- close_codex_completed unit tests ----------


def test_close_codex_completed_closes_bounded_unresolved_and_stand_in(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_A")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_A")
    marker = io._open_marker_path(_state(project), "codex", SID, "call_A")
    assert snap.exists() and marker.exists()

    transcript = _transcript(tmp_path, _item_completed("call_A", status="completed", exit_code=0))
    closed = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert closed == ["call_A"]
    assert not marker.exists()
    assert not snap.exists()
    stand_in = snap.with_name("call_A.unresolved")
    assert stand_in.exists()
    stand_in_data = json.loads(stand_in.read_text())
    assert stand_in_data["call"] == "call_A"
    assert stand_in_data["reason"] == "host-completed"
    assert stand_in_data["published"] is True

    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    interval = intervals[io.interval_key("codex", SID, "call_A")]
    assert interval.post_seq is not None
    assert interval.expired is True
    assert interval.end_reason == "host-completed"

    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    obs = obs_records[0]
    assert obs["observation_id"] == "codex:call_A"
    assert obs["status"] == "unavailable"
    assert obs["reason"] == "call-unresolved"
    assert obs["changes"] is None
    assert obs["journal"]["end_reason"] == "host-completed"
    assert obs["journal"]["post_seq"] == interval.post_seq
    assert obs["repo_root"] == os.path.realpath(project)


def test_close_codex_completed_retries_idempotently_across_compaction(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_A")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_A")
    stand_in = snap.with_name("call_A.unresolved")
    marker = io._open_marker_path(_state(project), "codex", SID, "call_A")
    transcript = _transcript(tmp_path, _item_completed("call_A"))

    real_append = io.append_line
    calls_seen = {"n": 0}

    def flaky_append(*args, **kwargs):
        calls_seen["n"] += 1
        if calls_seen["n"] == 1:
            raise OSError("transient disk error")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(io, "append_line", flaky_append)

    # Stop #1: journal expires, .snap is immediately unlinked and replaced by
    # `.unresolved` (`published: False`), while `append_line` fails -> marker stays.
    io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert not snap.exists()
    assert marker.exists()
    assert stand_in.exists()
    assert json.loads(stand_in.read_text())["published"] is False
    assert io._read_lines(io.observations_path(_state(project), "codex", SID)) == []

    # Trigger journal compaction so `call_A` is dropped from calls.ndjson before Stop #2!
    _pre(project, "call_stale_other")
    later_ns = time.time_ns() + (io.OPEN_INTERVAL_MAX_SECONDS + 10) * 1_000_000_000
    io.journal_event(
        _state(project), "pre", "call_trigger", host="codex", session=SID, tool="Bash",
        now_ns=later_ns,
    )
    io.journal_event(
        _state(project), "post", "call_trigger", host="codex", session=SID, tool="Bash",
        now_ns=later_ns,
    )
    assert io.interval_key("codex", SID, "call_A") not in io._intervals(
        io._journal_records(io.journal_path(_state(project)))
    )

    # Stop #2: retries publication from `.unresolved` despite compaction!
    retried = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert retried == ["call_A"]
    assert not marker.exists()
    assert json.loads(stand_in.read_text())["published"] is True
    obs_records = [
        r for r in io._read_lines(io.observations_path(_state(project), "codex", SID))
        if r.get("observation_id") == "codex:call_A"
    ]
    assert len(obs_records) == 1
    assert obs_records[0]["journal"]["end_reason"] == "host-completed"
    assert obs_records[0]["repo_root"] == os.path.realpath(project)

    # Stop #3: idempotent no-op once `published: True` (no duplicate observation).
    assert (
        io.close_codex_completed(
            _state(project), host="codex", session=SID, transcript=str(transcript)
        )
        == []
    )
    obs_after = [
        r for r in io._read_lines(io.observations_path(_state(project), "codex", SID))
        if r.get("observation_id") == "codex:call_A"
    ]
    assert len(obs_after) == 1


def test_close_codex_completed_retries_without_snapshot_after_append_failure(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_nosnap_retry", snapshot=False)
    snap = io.snapshot_path(_state(project), "codex", SID, "call_nosnap_retry")
    stand_in = snap.with_name("call_nosnap_retry.unresolved")
    marker = io._open_marker_path(_state(project), "codex", SID, "call_nosnap_retry")
    transcript = _transcript(tmp_path, _item_completed("call_nosnap_retry"))

    real_append = io.append_line
    calls_seen = {"n": 0}

    def flaky_append(*args, **kwargs):
        calls_seen["n"] += 1
        if calls_seen["n"] == 1:
            raise OSError("transient disk error")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(io, "append_line", flaky_append)
    io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert stand_in.exists()
    assert json.loads(stand_in.read_text())["published"] is False
    assert marker.exists()

    retried = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert retried == ["call_nosnap_retry"]
    assert json.loads(stand_in.read_text())["published"] is True
    assert not marker.exists()
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["repo_root"] is None


def test_late_post_after_host_completed_never_diffs_surviving_snapshot(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_A")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_A")
    saved_snap = snap.read_bytes()
    transcript = _transcript(tmp_path, _item_completed("call_A"))
    io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    # Synthesize a surviving `.snap` (e.g. crash between Step 1 and Step 2).
    snap.write_bytes(saved_snap)

    (project / "out" / "later.csv").write_text("from-later-turn\n")
    late = _post(project, "call_A")
    assert late["status"] == "unavailable"
    assert late["reason"] == "own-interval-expired"
    assert late["changes"] is None
    assert not snap.exists()
    assert not io.done_snapshot_path(snap).exists()


def test_late_background_launch_after_host_completed_never_diffs_and_reopens_background(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_Y")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_Y")
    saved_snap = snap.read_bytes()
    transcript = _transcript(tmp_path, _item_completed("call_Y"))
    assert io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    ) == ["call_Y"]
    # Synthesize a surviving `.snap` to test late background `launch` Post.
    snap.write_bytes(saved_snap)
    (project / "out" / "leaked.csv").write_text("from-later-turn\n")

    late = _post(project, "call_Y", background=True, task_id="b_late")
    assert late["status"] == "unavailable"
    assert late["reason"] == "own-interval-expired"
    assert late["changes"] is None
    assert not snap.exists()
    assert not io.done_snapshot_path(snap).exists()

    # The journal `launch` for a host-managed `task_id` still reopened `call_Y`.
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    interval = intervals[io.interval_key("codex", SID, "call_Y")]
    assert interval.post_seq is None
    assert interval.expired is False
    assert interval.end_reason is None
    assert interval.background is True

    _pre(project, "call_W2")
    (project / "out" / "after_late_bg.txt").write_text("AFTER_LATE_BG")
    _post(project, "call_W2")
    index = li.load(project, write=False)
    rec = li.query_hash(index, _sha("AFTER_LATE_BG"), disk=False)["paths"][0]["writes"][0]["record"]
    assert rec["status"] == "unknown"


def test_lineage_index_guards_non_string_end_reason(project: Path) -> None:
    _pre(project, "call_W1")
    (project / "out" / "a.txt").write_text("A")
    _post(project, "call_W1")
    # Inject a corrupted observation record with list-valued `end_reason`.
    io.append_line(
        io.observations_path(_state(project), "codex", SID),
        {
            "kind": "observation",
            "version": io.OBSERVATION_VERSION,
            "observation_id": "codex:call_bad_reason",
            "host": "codex",
            "host_session_id": SID,
            "tool": "Bash",
            "status": "background",
            "observed_at": "2026-12-13T00:00:00Z",
            "changes": {"created": [], "modified": [], "deleted": [], "counts": {}},
            "journal": {
                "id": "j1",
                "pre_seq": 1,
                "post_seq": 2,
                "expired": True,
                "end_reason": ["host-completed"],
            },
            "repo_root": os.path.realpath(project),
        },
        io_root=_state(project) / "io",
    )
    index = li.load(project, write=False)
    res = li.query_hash(index, _sha("A"), disk=False)
    assert res["paths"][0]["writes"][0]["record"]["status"] == "unknown"


def test_stand_in_replacement_is_atomic_and_preserves_preexisting_hard_link(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_A")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_A")
    stand_in = snap.with_name("call_A.unresolved")
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL-BYTES")
    os.link(victim, stand_in)

    transcript = _transcript(tmp_path, _item_completed("call_A"))
    assert (
        io.close_codex_completed(
            _state(project), host="codex", session=SID, transcript=str(transcript)
        )
        == ["call_A"]
    )
    # Atomic os.replace must NOT overwrite the hard-linked victim inode.
    assert victim.read_text() == "ORIGINAL-BYTES"
    stand_in_data = json.loads(stand_in.read_text())
    assert stand_in_data["call"] == "call_A"
    assert stand_in_data["reason"] == "host-completed"
    assert stand_in_data["published"] is True


def test_close_codex_completed_without_snapshot_still_writes_bounded_observation(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_nosnap", snapshot=False)
    transcript = _transcript(tmp_path, _item_completed("call_nosnap"))
    closed = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert closed == ["call_nosnap"]
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["status"] == "unavailable"
    assert obs_records[0]["reason"] == "call-unresolved"
    assert obs_records[0]["repo_root"] is None
    assert obs_records[0]["journal"]["end_reason"] == "host-completed"


def test_close_codex_completed_requires_affirmatively_checked_command(
    project: Path, tmp_path: Path
) -> None:
    # Malformed / missing / whitespace-only command via hook -> command_checked=False
    for call_id, tool_input in (
        ("call_missing", {}),
        ("call_empty", {"command": "   "}),
        ("call_non_str", {"command": ["python", "a.py"]}),
    ):
        payload = {
            "session_id": SID,
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_use_id": call_id,
            "cwd": str(project),
            "tool_input": tool_input,
        }
        io.hook(_state(project), project, "codex", json.dumps(payload))
    # Legacy pre record with command_checked=False
    _pre(project, "call_legacy", command_checked=False)

    transcript = _transcript(
        tmp_path,
        _item_completed("call_missing"),
        _item_completed("call_empty"),
        _item_completed("call_non_str"),
        _item_completed("call_legacy"),
    )
    assert (
        io.close_codex_completed(
            _state(project), host="codex", session=SID, transcript=str(transcript)
        )
        == []
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    for cid in ("call_missing", "call_empty", "call_non_str", "call_legacy"):
        assert intervals[io.interval_key("codex", SID, cid)].post_seq is None


def test_close_codex_completed_closes_untracked_bg_and_skips_host_task_subagent_running_non_codex_and_already_closed(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_detached", background=True, detached=True)
    _pre(project, "call_bg_only", background=True, detached=False)
    _pre(project, "call_host_task", background=True, detached=True)
    io.post(
        _state(project),
        host="codex",
        session=SID,
        call_id="call_host_task",
        tool="Bash",
        repo_root=project,
        background=True,
        task_id="task-1",
        bash_cmd="python train.py &",
    )
    _pre(project, "call_subagent", agent="sub-1")
    _pre(project, "call_edit", tool="apply_patch", snapshot=False)
    _pre(project, "call_running")
    _pre(project, "call_already_posted")
    _post(project, "call_already_posted")
    _pre(project, "call_claude", host="claude")
    _pre(project, "call_ok")

    transcript = _transcript(
        tmp_path,
        _item_completed("call_detached"),
        _item_completed("call_bg_only"),
        _item_completed("call_host_task"),
        _item_completed("call_subagent"),
        _item_completed("call_edit"),
        _item_completed("call_already_posted"),
        _item_completed("call_claude"),
        _item_completed("call_ok"),
    )
    # Non-codex host is a no-op
    assert (
        io.close_codex_completed(
            _state(project), host="claude", session=SID, transcript=str(transcript)
        )
        == []
    )

    closed = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert sorted(closed) == ["call_bg_only", "call_detached", "call_ok"]

    # Calling a second time does not double-close already reconciled calls
    assert (
        io.close_codex_completed(
            _state(project), host="codex", session=SID, transcript=str(transcript)
        )
        == []
    )

    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    for still_open in ("call_host_task", "call_subagent", "call_edit", "call_running"):
        assert intervals[io.interval_key("codex", SID, still_open)].post_seq is None
    for closed_cid in ("call_bg_only", "call_detached", "call_ok"):
        iv = intervals[io.interval_key("codex", SID, closed_cid)]
        assert iv.post_seq is not None and iv.end_reason == "host-completed"
    assert intervals[io.interval_key("claude", SID, "call_claude")].post_seq is None
    posted = intervals[io.interval_key("codex", SID, "call_already_posted")]
    assert posted.expired is False and posted.end_reason is None


def test_close_codex_completed_refuses_symlinked_snap_parent(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_A")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_A")
    real_dir = snap.parent
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_snap = outside / "call_A.snap"
    outside_snap.write_bytes(snap.read_bytes())
    snap.unlink()
    real_dir.rmdir()
    real_dir.symlink_to(outside)

    transcript = _transcript(tmp_path, _item_completed("call_A"))
    closed = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert closed == ["call_A"]
    # Outside target must be completely untouched
    assert outside_snap.exists()
    assert not (outside / "call_A.unresolved").exists()
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert obs_records[0]["repo_root"] is None


def test_turn_end_cli_codex_only_closes_transcript_completed_never_blind_turn_end(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_done")
    _pre(project, "call_still_running")
    transcript = _transcript(tmp_path, _item_completed("call_done"))

    # Wrong session_id in stop payload -> closes nothing
    wrong_payload = {"session_id": "other-session", "transcript_path": str(transcript)}
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(wrong_payload)))
    assert (
        io.main(
            [
                "turn-end",
                "--state-dir",
                str(_state(project)),
                "--host",
                "codex",
                "--session",
                SID,
                "--stop-payload-stdin",
            ]
        )
        == 0
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_done")].post_seq is None

    # Matching session_id -> closes call_done, leaves call_still_running OPEN
    stop_payload = {"session_id": SID, "transcript_path": str(transcript)}
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(stop_payload)))
    assert (
        io.main(
            [
                "turn-end",
                "--state-dir",
                str(_state(project)),
                "--host",
                "codex",
                "--session",
                SID,
                "--stop-payload-stdin",
            ]
        )
        == 0
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_done")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "call_still_running")].post_seq is None


# ---------- lineage_index integration ----------


def test_lineage_index_write_before_yielded_is_unknown_and_write_after_is_current(
    project: Path, tmp_path: Path
) -> None:
    # W1 happens BEFORE yielded call Y
    _pre(project, "call_W1")
    (project / "out" / "before.txt").write_text("BEFORE")
    obs_w1 = _post(project, "call_W1")
    assert obs_w1["status"] == "no-known-overlap"

    # Y starts, writes nothing we observe, never gets Post, closes at Stop via transcript
    _pre(project, "call_Y")
    transcript = _transcript(tmp_path, _item_completed("call_Y"))
    assert io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    ) == ["call_Y"]

    # W2 happens AFTER Y closed as host-completed
    _pre(project, "call_W2")
    (project / "out" / "after.txt").write_text("AFTER")
    obs_w2 = _post(project, "call_W2")
    assert obs_w2["status"] == "no-known-overlap"
    assert obs_w2["overlapping"] == []

    index = li.load(project, write=False)
    rec_before = li.query_hash(index, _sha("BEFORE"), disk=False)["paths"][0]["writes"][0]["record"]
    assert rec_before["status"] == "unknown"
    assert "coverage-unproven" in rec_before["reasons"]

    rec_after = li.query_hash(index, _sha("AFTER"), disk=False)["paths"][0]["writes"][0]["record"]
    assert rec_after["status"] == "current-in-record"
    assert "open_calls" not in rec_after


def test_later_launch_invalidates_host_completed_bound_for_lineage_index(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_Y")
    transcript = _transcript(tmp_path, _item_completed("call_Y"))
    assert io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    ) == ["call_Y"]

    # Later Post arrives revealing call_Y launched a background job -> launch reopens interval!
    io.journal_event(
        _state(project),
        "launch",
        "call_Y",
        host="codex",
        session=SID,
        tool="Bash",
        background=True,
        observe=True,
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    interval = intervals[io.interval_key("codex", SID, "call_Y")]
    assert interval.post_seq is None
    assert interval.expired is False
    assert interval.end_reason is None
    assert interval.background is True

    # A write after the reopened launch must NOT be current-in-record.
    _pre(project, "call_W2")
    (project / "out" / "after_bg.txt").write_text("AFTER_BG")
    _post(project, "call_W2")

    index = li.load(project, write=False)
    rec = li.query_hash(index, _sha("AFTER_BG"), disk=False)["paths"][0]["writes"][0]["record"]
    assert rec["status"] == "unknown"


# ---------- extract_data_lineage manifest claiming ----------


def test_extract_data_lineage_claims_host_completed_stand_in_once(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_Y")
    transcript = _transcript(tmp_path, _item_completed("call_Y"))
    assert io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    ) == ["call_Y"]

    _pre(project, "call_c1")
    (project / "out" / "a.csv").write_text("1\n")
    summary = _post(project, "call_c1")

    def run_extract(session_id: str, out_name: str) -> dict:
        events = tmp_path / f"events-{session_id}.ndjson"
        events.write_text(
            json.dumps(
                {
                    "ts": "2026-12-13T00:00:00Z",
                    "kind": "data_command",
                    "event_id": f"e-{session_id}",
                    "bash_cmd": "echo 1 > out/a.csv",
                    "signals": ["observed-change"],
                    "observation_id": summary["observation_id"],
                    "observation_status": summary["status"],
                    "observation_session": SID,
                }
            )
            + "\n"
        )
        out = tmp_path / out_name
        subprocess.run(
            [
                sys.executable,
                str(Path(stop.__file__)),
                "--events-file",
                str(events),
                "--output",
                str(out),
                "--session-id",
                session_id,
                "--repo-root",
                str(project),
                "--observations-dir",
                str(_state(project) / "io" / "obs"),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
        return json.loads(out.read_text())

    first = run_extract("2026-12-13-001", "m1.json")
    assert first["summary"]["unresolved_calls"] == ["codex:call_Y"]

    second = run_extract("2026-12-13-002", "m2.json")
    assert second["summary"].get("unresolved_calls", []) == []


def test_claim_stand_ins_preserves_unpublished_retry_metadata(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_retry_claimed")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_retry_claimed")
    stand_in = snap.with_name("call_retry_claimed.unresolved")
    transcript = _transcript(tmp_path, _item_completed("call_retry_claimed"))

    real_append = io.append_line
    calls_seen = {"n": 0}

    def flaky_append(*args, **kwargs):
        calls_seen["n"] += 1
        if calls_seen["n"] == 1:
            raise OSError("transient error")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(io, "append_line", flaky_append)
    io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert json.loads(stand_in.read_text())["published"] is False

    # Manifest claims the stand-in before the next Stop retries publication.
    stop.claim_stand_ins([stand_in], "2026-12-13-001")
    claimed_data = json.loads(stand_in.read_text())
    assert claimed_data["claimed_by"] == "2026-12-13-001"
    assert claimed_data["published"] is False
    assert isinstance(claimed_data["journal"], dict)
    assert claimed_data["repo_root"] == os.path.realpath(project)

    # Next Stop still retries publication and preserves `claimed_by`.
    retried = io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    )
    assert retried == ["call_retry_claimed"]
    final_data = json.loads(stand_in.read_text())
    assert final_data["published"] is True
    assert final_data["claimed_by"] == "2026-12-13-001"
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["journal"]["end_reason"] == "host-completed"


def test_late_background_launch_blocked_by_unresolved_stand_in_even_after_compaction(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_Y")
    snap = io.snapshot_path(_state(project), "codex", SID, "call_Y")
    saved_snap = snap.read_bytes()
    transcript = _transcript(tmp_path, _item_completed("call_Y"))
    assert io.close_codex_completed(
        _state(project), host="codex", session=SID, transcript=str(transcript)
    ) == ["call_Y"]

    # Trigger journal compaction so `call_Y` is completely dropped from calls.ndjson.
    _pre(project, "call_stale_other")
    later_ns = time.time_ns() + (io.OPEN_INTERVAL_MAX_SECONDS + 10) * 1_000_000_000
    io.journal_event(
        _state(project), "pre", "call_trigger", host="codex", session=SID, tool="Bash",
        now_ns=later_ns,
    )
    io.journal_event(
        _state(project), "post", "call_trigger", host="codex", session=SID, tool="Bash",
        now_ns=later_ns,
    )
    assert io.interval_key("codex", SID, "call_Y") not in io._intervals(
        io._journal_records(io.journal_path(_state(project)))
    )

    # Synthesize a surviving `.snap` alongside `.unresolved` and run a late background Post.
    snap.write_bytes(saved_snap)
    (project / "out" / "after_compaction.csv").write_text("later\n")
    late = _post(project, "call_Y", background=True)
    assert late["status"] == "unavailable"
    assert late["reason"] == "own-interval-expired"
    assert late["changes"] is None
    assert not snap.exists()
    assert not io.done_snapshot_path(snap).exists()


# ---------- Codex subagent Stop reconciliation ----------

SUB1 = "019b1111-aaaa-3333-4444-555555555555"
SUB2 = "019b1111-bbbb-3333-4444-555555555555"


def test_close_codex_completed_subagent_closes_only_own_calls_and_records_agent_id(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_parent")
    _pre(project, "call_sub1", agent=SUB1)
    _pre(project, "call_sub2", agent=SUB2)

    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub1", thread_id=SUB1),
        _item_completed("call_parent", thread_id=SUB1),
        _item_completed("call_sub2", thread_id=SUB1),
        name="2026/rollout-sub1.jsonl",
    )
    closed = io.close_codex_completed(
        _state(project),
        host="codex",
        session=SID,
        transcript=str(sub1_transcript),
        agent=SUB1,
    )
    assert closed == ["call_sub1"]

    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_sub1")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "call_parent")].post_seq is None
    assert intervals[io.interval_key("codex", SID, "call_sub2")].post_seq is None

    snap_sub1 = io.snapshot_path(_state(project), "codex", SID, "call_sub1")
    stand_in_sub1 = snap_sub1.with_name("call_sub1.unresolved")
    assert not snap_sub1.exists()
    assert not io._open_marker_path(_state(project), "codex", SID, "call_sub1").exists()
    stand_in_data = json.loads(stand_in_sub1.read_text())
    assert stand_in_data["agent"] == SUB1
    assert stand_in_data["published"] is True

    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["observation_id"] == "codex:call_sub1"
    assert obs_records[0]["agent_id"] == SUB1
    assert obs_records[0]["status"] == "unavailable"
    assert obs_records[0]["reason"] == "call-unresolved"
    assert obs_records[0]["journal"]["end_reason"] == "host-completed"


def test_close_codex_completed_subagent_wrong_thread_id_fails_closed(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    # Transcript records parent's SID or sibling SUB2 instead of SUB1 -> fail closed.
    bad_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub1", thread_id=SID),
        _item_completed("call_sub1", thread_id=SUB2),
        name="2026/rollout-bad-thread.jsonl",
    )
    assert (
        io.close_codex_completed(
            _state(project),
            host="codex",
            session=SID,
            transcript=str(bad_transcript),
            agent=SUB1,
        )
        == []
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_sub1")].post_seq is None


def test_close_codex_completed_subagent_next_turn_has_no_overlap(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub1", thread_id=SUB1),
        name="2026/rollout-sub1-next.jsonl",
    )
    assert io.close_codex_completed(
        _state(project),
        host="codex",
        session=SID,
        transcript=str(sub1_transcript),
        agent=SUB1,
    ) == ["call_sub1"]

    _pre(project, "call_next")
    (project / "out" / "after_sub.txt").write_text("AFTER_SUB")
    obs = _post(project, "call_next")
    assert obs["status"] == "no-known-overlap"
    assert obs["overlapping"] == []


def test_lineage_index_bounds_reconciled_subagent_yielded_call(
    project: Path, tmp_path: Path
) -> None:
    # Write W1 before subagent yielded call; write W2 after subagent Stop reconciles it.
    _pre(project, "call_W1")
    (project / "out" / "before_sub.txt").write_text("BEFORE_SUB")
    assert _post(project, "call_W1")["status"] == "no-known-overlap"

    _pre(project, "call_sub_Y", agent=SUB1)
    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub_Y", thread_id=SUB1),
        name="2026/rollout-sub1-lineage.jsonl",
    )
    assert io.close_codex_completed(
        _state(project),
        host="codex",
        session=SID,
        transcript=str(sub1_transcript),
        agent=SUB1,
    ) == ["call_sub_Y"]

    _pre(project, "call_W2")
    (project / "out" / "after_sub_lineage.txt").write_text("AFTER_SUB_LINEAGE")
    obs_w2 = _post(project, "call_W2")
    assert obs_w2["status"] == "no-known-overlap"
    assert obs_w2["overlapping"] == []

    index = li.load(project, write=False)
    rec_before = li.query_hash(index, _sha("BEFORE_SUB"), disk=False)["paths"][0]["writes"][0]["record"]
    assert rec_before["status"] == "unknown"
    assert "coverage-unproven" in rec_before["reasons"]

    rec_after = li.query_hash(index, _sha("AFTER_SUB_LINEAGE"), disk=False)["paths"][0]["writes"][0]["record"]
    assert rec_after["status"] == "current-in-record"
    assert "open_calls" not in rec_after


@pytest.mark.parametrize(
    "bad_agent",
    [
        pytest.param("", id="empty-string"),
        pytest.param(["sub1"], id="list"),
        pytest.param({"id": "sub1"}, id="dict"),
        pytest.param(123, id="int"),
        pytest.param(True, id="bool"),
        pytest.param("sub\x001", id="nul-byte"),
    ],
)
def test_turn_end_cli_and_helper_fail_closed_on_malformed_agent_id(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_agent: object
) -> None:
    _pre(project, "call_main")
    _pre(project, "call_sub1", agent=SUB1)
    transcript = _transcript(
        tmp_path,
        _item_completed("call_main", thread_id=SID),
        _item_completed("call_sub1", thread_id=SUB1),
        name="2026/rollout-malformed.jsonl",
    )

    # Direct helper must never downgrade a malformed agent to main-agent (None).
    assert (
        io.close_codex_completed(
            _state(project),
            host="codex",
            session=SID,
            transcript=str(transcript),
            agent=bad_agent,  # type: ignore[arg-type]
        )
        == []
    )

    # CLI turn-end must fail closed and never treat malformed agent_id as main-agent.
    stop_payload = {
        "session_id": SID,
        "agent_id": bad_agent,
        "transcript_path": str(transcript),
    }
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(stop_payload)))
    assert (
        io.main(
            [
                "turn-end",
                "--state-dir",
                str(_state(project)),
                "--host",
                "codex",
                "--session",
                SID,
                "--stop-payload-stdin",
            ]
        )
        == 0
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_main")].post_seq is None
    assert intervals[io.interval_key("codex", SID, "call_sub1")].post_seq is None


def test_turn_end_cli_reconciles_subagent_stop_isolated_from_parent_and_sibling(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_main")
    _pre(project, "call_sub1", agent=SUB1)
    _pre(project, "call_sub2", agent=SUB2)
    main_transcript = _transcript(
        tmp_path,
        _item_completed("call_main", thread_id=SID),
        name="2026/rollout-main.jsonl",
    )
    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub1", thread_id=SUB1),
        name="2026/rollout-sub1-cli.jsonl",
    )

    # Subagent Stop closes only SUB1's call.
    sub1_payload = {
        "session_id": SID,
        "agent_id": SUB1,
        "transcript_path": str(sub1_transcript),
    }
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(sub1_payload)))
    assert (
        io.main(
            [
                "turn-end",
                "--state-dir",
                str(_state(project)),
                "--host",
                "codex",
                "--session",
                SID,
                "--stop-payload-stdin",
            ]
        )
        == 0
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_sub1")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "call_main")].post_seq is None
    assert intervals[io.interval_key("codex", SID, "call_sub2")].post_seq is None

    # Main-agent Stop (agent_id absent) closes only main's call; SUB2 stays open.
    main_payload = {
        "session_id": SID,
        "transcript_path": str(main_transcript),
    }
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(main_payload)))
    assert (
        io.main(
            [
                "turn-end",
                "--state-dir",
                str(_state(project)),
                "--host",
                "codex",
                "--session",
                SID,
                "--stop-payload-stdin",
            ]
        )
        == 0
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_main")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "call_sub2")].post_seq is None

    obs_by_id = {
        r["observation_id"]: r
        for r in io._read_lines(io.observations_path(_state(project), "codex", SID))
    }
    assert obs_by_id["codex:call_sub1"]["agent_id"] == SUB1
    assert obs_by_id["codex:call_main"]["agent_id"] is None


def test_parent_stop_recovers_stranded_unpublished_subagent_stand_in(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    snap = io.snapshot_path(_state(project), "codex", SID, "call_sub1")
    stand_in = snap.with_name("call_sub1.unresolved")
    marker = io._open_marker_path(_state(project), "codex", SID, "call_sub1")
    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub1", thread_id=SUB1),
        name="2026/rollout-sub1-retry.jsonl",
    )
    empty_transcript = _transcript(tmp_path, name="2026/rollout-empty.jsonl")

    real_append = io.append_line
    calls_seen = {"n": 0}

    def flaky_append(*args, **kwargs):
        calls_seen["n"] += 1
        if calls_seen["n"] == 1:
            raise OSError("transient disk error")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(io, "append_line", flaky_append)

    # Subagent Stop fails during append_line -> leaves published: False + agent: SUB1.
    io.close_codex_completed(
        _state(project),
        host="codex",
        session=SID,
        transcript=str(sub1_transcript),
        agent=SUB1,
    )
    assert not snap.exists()
    assert marker.exists()
    stand_in_data = json.loads(stand_in.read_text())
    assert stand_in_data["published"] is False
    assert stand_in_data["agent"] == SUB1
    assert io._read_lines(io.observations_path(_state(project), "codex", SID)) == []

    # Sibling subagent SUB2 Stop must NOT steal/race SUB1's pending stand-in.
    assert (
        io.close_codex_completed(
            _state(project),
            host="codex",
            session=SID,
            transcript=str(empty_transcript),
            agent=SUB2,
        )
        == []
    )
    assert json.loads(stand_in.read_text())["published"] is False
    assert marker.exists()

    # Parent (main-agent) Stop recovers SUB1's stranded stand-in with agent_id=SUB1!
    retried = io.close_codex_completed(
        _state(project),
        host="codex",
        session=SID,
        transcript=str(empty_transcript),
        agent=None,
    )
    assert retried == ["call_sub1"]
    assert not marker.exists()
    final_data = json.loads(stand_in.read_text())
    assert final_data["published"] is True
    assert final_data["agent"] == SUB1
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["observation_id"] == "codex:call_sub1"
    assert obs_records[0]["agent_id"] == SUB1
    assert obs_records[0]["journal"]["end_reason"] == "host-completed"


def test_pending_stand_in_with_corrupt_agent_field_fails_closed(
    project: Path, tmp_path: Path
) -> None:
    _pre(project, "call_corrupt", agent=SUB1)
    snap = io.snapshot_path(_state(project), "codex", SID, "call_corrupt")
    stand_in = snap.with_name("call_corrupt.unresolved")
    stand_in.write_text(
        json.dumps(
            {
                "call": "call_corrupt",
                "reason": "host-completed",
                "agent": ["bad"],
                "published": False,
                "journal": None,
                "repo_root": os.path.realpath(project),
            }
        )
    )
    empty_transcript = _transcript(tmp_path, name="2026/rollout-empty-corrupt.jsonl")
    assert (
        io.close_codex_completed(
            _state(project),
            host="codex",
            session=SID,
            transcript=str(empty_transcript),
            agent=None,
        )
        == []
    )
    assert io._read_lines(io.observations_path(_state(project), "codex", SID)) == []


def test_turn_end_cli_treats_explicit_json_null_agent_id_as_main_agent(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_main")
    _pre(project, "call_sub1", agent=SUB1)
    transcript = _transcript(
        tmp_path,
        _item_completed("call_main", thread_id=SID),
        _item_completed("call_sub1", thread_id=SUB1),
        name="2026/rollout-null-agent.jsonl",
    )
    stop_payload = {
        "session_id": SID,
        "agent_id": None,
        "transcript_path": str(transcript),
    }
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(stop_payload)))
    assert (
        io.main(
            [
                "turn-end",
                "--state-dir",
                str(_state(project)),
                "--host",
                "codex",
                "--session",
                SID,
                "--stop-payload-stdin",
            ]
        )
        == 0
    )
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    assert intervals[io.interval_key("codex", SID, "call_main")].end_reason == "host-completed"
    assert intervals[io.interval_key("codex", SID, "call_sub1")].post_seq is None
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    assert obs_records[0]["observation_id"] == "codex:call_main"
    assert obs_records[0]["agent_id"] is None


def test_reconcile_lock_serializes_stand_in_publication_without_duplicates(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    _pre(project, "call_race", agent=SUB1)
    snap = io.snapshot_path(_state(project), "codex", SID, "call_race")
    stand_in = snap.with_name("call_race.unresolved")
    marker = io._open_marker_path(_state(project), "codex", SID, "call_race")
    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_race", thread_id=SUB1),
        name="2026/rollout-race-sub1.jsonl",
    )
    empty_transcript = _transcript(tmp_path, name="2026/rollout-race-empty.jsonl")

    obs_path = io.observations_path(_state(project), "codex", SID)
    expected_reconcile_lock = io._reconcile_lock_path(obs_path)

    real_locked = io._locked
    real_append = io.append_line
    held_locks: list[Path] = []
    lock_events: list[str] = []

    @contextlib.contextmanager
    def tracking_locked(lock_path: Path):
        with real_locked(lock_path):
            held_locks.append(lock_path)
            if lock_path == expected_reconcile_lock:
                lock_events.append("enter-reconcile")
            try:
                yield
            finally:
                if lock_path == expected_reconcile_lock:
                    lock_events.append("exit-reconcile")
                held_locks.pop()

    def verifying_append(*args, **kwargs):
        assert expected_reconcile_lock in held_locks
        lock_events.append("append")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(io, "_locked", tracking_locked)
    monkeypatch.setattr(io, "append_line", verifying_append)

    # First Stop publishes under the reconcile lock and marks `published: True`.
    assert (
        io.close_codex_completed(
            _state(project),
            host="codex",
            session=SID,
            transcript=str(sub1_transcript),
            agent=SUB1,
        )
        == ["call_race"]
    )
    assert lock_events == ["enter-reconcile", "append", "exit-reconcile"]
    assert json.loads(stand_in.read_text())["published"] is True
    assert not marker.exists()

    # Simulate a racing parent Stop that had already scanned `pending_stand_ins()`
    # before `published: True` landed and now enters Steps 3–4 after the lock opens:
    # force it through the re-read-under-lock check by stubbing `_read_unresolved_stand_in`
    # to report `published: False` on the lock-free scan only, then the real `published: True`
    # inside the reconcile lock.
    real_read = io._read_unresolved_stand_in
    reads = {"n": 0}

    def stale_scan_read(path: Path):
        reads["n"] += 1
        data = real_read(path)
        if reads["n"] == 1 and data is not None:
            return {**data, "published": False}
        return data

    lock_events.clear()
    monkeypatch.setattr(io, "_read_unresolved_stand_in", stale_scan_read)
    assert (
        io.close_codex_completed(
            _state(project),
            host="codex",
            session=SID,
            transcript=str(empty_transcript),
            agent=None,
        )
        == []
    )
    assert lock_events == ["enter-reconcile", "exit-reconcile"]
    obs_records = io._read_lines(obs_path)
    assert len(obs_records) == 1
    assert obs_records[0]["observation_id"] == "codex:call_race"
    assert obs_records[0]["agent_id"] == SUB1


def test_sweep_stale_snapshots_publishes_unpublished_host_completed_stand_in_before_unlink(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_sub_stranded", agent=SUB1)
    snap = io.snapshot_path(_state(project), "codex", SID, "call_sub_stranded")
    stand_in = snap.with_name("call_sub_stranded.unresolved")
    marker = io._open_marker_path(_state(project), "codex", SID, "call_sub_stranded")
    sub1_transcript = _transcript(
        tmp_path,
        _item_completed("call_sub_stranded", thread_id=SUB1),
        name="2026/rollout-sweep-sub1.jsonl",
    )

    real_append = io.append_line
    should_fail = {"on": True}

    def flaky_append(*args, **kwargs):
        if should_fail["on"]:
            raise OSError("transient disk error")
        return real_append(*args, **kwargs)

    monkeypatch.setattr(io, "append_line", flaky_append)

    # Subagent Stop fails during Step 3 -> unpublished stand-in remains.
    io.close_codex_completed(
        _state(project),
        host="codex",
        session=SID,
        transcript=str(sub1_transcript),
        agent=SUB1,
    )
    assert not snap.exists()
    assert stand_in.exists()
    assert json.loads(stand_in.read_text())["published"] is False
    assert marker.exists()

    future = time.time() + io.SNAPSHOT_MAX_AGE_SECONDS + 60

    # If append_line fails during 24h sweep, stand-in and open marker must NOT be deleted!
    assert io.sweep_stale_snapshots(_state(project), now=future) == 0
    assert stand_in.exists()
    assert marker.exists()
    assert io._read_lines(io.observations_path(_state(project), "codex", SID)) == []

    # Once append_line succeeds, 24h sweep publishes the observation with agent_id,
    # clears the open marker, and unlinks the expired stand-in.
    should_fail["on"] = False
    assert io.sweep_stale_snapshots(_state(project), now=future) == 1
    assert not stand_in.exists()
    assert not marker.exists()
    obs_records = io._read_lines(io.observations_path(_state(project), "codex", SID))
    assert len(obs_records) == 1
    obs = obs_records[0]
    assert obs["observation_id"] == "codex:call_sub_stranded"
    assert obs["agent_id"] == SUB1
    assert obs["status"] == "unavailable"
    assert obs["reason"] == "call-unresolved"
    assert obs["journal"]["end_reason"] == "host-completed"
    assert obs["repo_root"] == os.path.realpath(project)


# ---------- main-agent Stop closes subagent calls from their own rollouts ----------
# Codex 0.177.3 sends no Stop for a subagent (live, 2026-12-14): only the main
# agent's Stop arrives, with no agent_id. The main Stop therefore finds each open
# subagent's own rollout (`rollout-*-<thread id>.jsonl`, whose first line is
# `session_meta` naming that thread and this session) and closes the calls that
# rollout shows exited.

DAY = "2026/12/14"


def _session_meta(thread: str, session: str = SID, **extra) -> dict:
    payload = {"id": thread, "session_id": session, "parent_thread_id": session,
               "thread_source": "subagent", **extra}
    return {"type": "session_meta", "payload": payload}


def _turn(kind: str, thread: str) -> dict:
    return {"type": "event_msg", "payload": {"type": kind, "turn_id": f"turn-{thread}"}}


def _main_stop(project: Path, monkeypatch: pytest.MonkeyPatch, transcript: Path) -> None:
    payload = {"session_id": SID, "transcript_path": str(transcript)}
    monkeypatch.setattr(sys, "stdin", stdio.StringIO(json.dumps(payload)))
    assert io.main(["turn-end", "--state-dir", str(_state(project)), "--host", "codex",
                    "--session", SID, "--stop-payload-stdin"]) == 0


def _end_reason(project: Path, call: str):
    intervals = io._intervals(io._journal_records(io.journal_path(_state(project))))
    interval = intervals[io.interval_key("codex", SID, call)]
    return interval.end_reason if interval.post_seq is not None else None


def test_main_stop_closes_completed_subagent_call_from_its_own_rollout(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pre(project, "call_main")
    _pre(project, "call_sub1", agent=SUB1)
    _pre(project, "call_sub1_running", agent=SUB1)
    _pre(project, "call_sub2", agent=SUB2)
    main = _transcript(tmp_path, {"type": "session_meta", "payload": {"id": SID, "session_id": SID}},
                       name=f"{DAY}/rollout-2026-12-14T01-43-34-{SID}.jsonl")
    _transcript(tmp_path, _session_meta(SUB1), _turn("task_started", SUB1),
                _item_completed("call_sub1", thread_id=SUB1),
                _item_started("call_sub1_running", thread_id=SUB1), _turn("task_complete", SUB1),
                name=f"{DAY}/rollout-2026-12-14T01-43-43-{SUB1}.jsonl")
    _main_stop(project, monkeypatch, main)
    assert _end_reason(project, "call_sub1") == "host-completed"
    # Still running in the subagent, no subagent rollout, or no completion: stay open.
    assert _end_reason(project, "call_sub1_running") is None
    assert _end_reason(project, "call_sub2") is None
    assert _end_reason(project, "call_main") is None
    obs = {r["observation_id"]: r for r in io._read_lines(io.observations_path(_state(project), "codex", SID))}
    assert obs["codex:call_sub1"]["agent_id"] == SUB1
    assert "codex:call_main" not in obs and "codex:call_sub2" not in obs


@pytest.mark.parametrize("case", ["other-session", "other-thread", "not-session-meta", "no-newline",
                                  "symlink", "other-directory"])
def test_main_stop_subagent_rollout_lookup_fails_closed(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    main = _transcript(tmp_path, {"type": "session_meta", "payload": {"id": SID, "session_id": SID}},
                       name=f"{DAY}/rollout-2026-12-14T01-43-34-{SID}.jsonl")
    meta = {"other-session": _session_meta(SUB1, session="019b9999-2222-3333-4444-555555555555"),
            "other-thread": _session_meta(SUB2),
            "not-session-meta": {"type": "turn_context", "payload": {"id": SUB1, "session_id": SID}},
            }.get(case, _session_meta(SUB1))
    name = f"rollout-2026-12-14T01-43-43-{SUB1}.jsonl"
    completed = _item_completed("call_sub1", thread_id=SUB1)
    ended = _turn("task_complete", SUB1)
    if case == "no-newline":
        path = tmp_path / "codex_home" / "sessions" / DAY / name
        path.write_text(json.dumps(meta)[:-5], encoding="utf-8")
    elif case == "symlink":
        real = _transcript(tmp_path, meta, completed, ended, name=f"elsewhere/{name}")
        (tmp_path / "codex_home" / "sessions" / DAY / name).symlink_to(real)
    elif case == "other-directory":
        _transcript(tmp_path, meta, completed, ended, name=f"2020/01/01/{name}")
    else:
        _transcript(tmp_path, meta, completed, ended, name=f"{DAY}/{name}")
    _main_stop(project, monkeypatch, main)
    assert _end_reason(project, "call_sub1") is None


def test_main_stop_ignores_unsafe_subagent_ids(tmp_path: Path) -> None:
    main = _transcript(tmp_path, {"type": "session_meta", "payload": {"id": SID, "session_id": SID}},
                       name=f"{DAY}/rollout-x-{SID}.jsonl")
    for agent in ("", "../x", "a*b", "a/b", "x" * 200, None, 7):
        assert io.codex_subagent_transcript(str(main), SID, agent) is None


def _main(tmp_path: Path) -> Path:
    return _transcript(tmp_path, {"type": "session_meta", "payload": {"id": SID, "session_id": SID}},
                       name=f"{DAY}/rollout-2026-12-14T01-43-34-{SID}.jsonl")


def test_main_stop_waits_while_the_subagent_is_mid_turn_and_its_real_post_still_lands(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A yielded command can exit before its agent polls it. While the subagent is still in
    its turn, the main Stop must not close the call, or the poll's real Post is lost."""
    _pre(project, "call_sub1", agent=SUB1)
    rollout = _transcript(tmp_path, _session_meta(SUB1), _turn("task_complete", SUB1),
                          _turn("task_started", SUB1), _item_completed("call_sub1", thread_id=SUB1),
                          name=f"{DAY}/rollout-2026-12-14T01-43-43-{SUB1}.jsonl")
    _main_stop(project, monkeypatch, _main(tmp_path))
    assert _end_reason(project, "call_sub1") is None
    (project / "out" / "made.txt").write_text("x", encoding="utf-8")
    obs = _post(project, "call_sub1", agent=SUB1)
    assert obs["status"] != "unavailable", obs
    assert io.codex_rollout_idle(str(rollout)) is False


@pytest.mark.parametrize("end", ["task_complete", "turn_aborted"])
def test_codex_rollout_idle_reads_the_last_turn_event(tmp_path: Path, end: str) -> None:
    idle = _transcript(tmp_path, _turn("task_started", SUB1), _turn(end, SUB1), name="2026/idle.jsonl")
    busy = _transcript(tmp_path, _turn(end, SUB1), _turn("task_started", SUB1), name="2026/busy.jsonl")
    none = _transcript(tmp_path, _item_completed("c", thread_id=SUB1), name="2026/none.jsonl")
    torn = _transcript(tmp_path, _turn(end, SUB1), '{"type":"event_msg","payload":{"type":"task_started"',
                       name="2026/torn.jsonl")
    assert io.codex_rollout_idle(str(idle)) is True
    assert [io.codex_rollout_idle(str(p)) for p in (busy, none, torn)] == [False, False, False]


@pytest.mark.parametrize("header", ["[]", "null", "7", '"x"'])
def test_malformed_subagent_header_does_not_stop_a_valid_sibling(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    _pre(project, "call_sub2", agent=SUB2)
    _transcript(tmp_path, header, _item_completed("call_sub1", thread_id=SUB1), _turn("task_complete", SUB1),
                name=f"{DAY}/rollout-2026-12-14T01-43-43-{SUB1}.jsonl")
    _transcript(tmp_path, _session_meta(SUB2), _item_completed("call_sub2", thread_id=SUB2),
                _turn("task_complete", SUB2), name=f"{DAY}/rollout-2026-12-14T01-43-44-{SUB2}.jsonl")
    _main_stop(project, monkeypatch, _main(tmp_path))
    assert _end_reason(project, "call_sub1") is None
    assert _end_reason(project, "call_sub2") == "host-completed"


def test_main_stop_finds_a_subagent_rollout_in_the_folder_of_its_calls_start_day(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed session: the subagent started on an earlier day than both the parent's
    rollout folder and today."""
    then_ns = 1_578_000_000 * 1_000_000_000  # early January 2020
    real_time_ns = io.time.time_ns
    monkeypatch.setattr(io.time, "time_ns", lambda: then_ns)
    _pre(project, "call_sub1", agent=SUB1)
    monkeypatch.setattr(io.time, "time_ns", real_time_ns)
    day = time.strftime("%Y/%m/%d", time.localtime(then_ns // 1_000_000_000))
    _transcript(tmp_path, _session_meta(SUB1), _item_completed("call_sub1", thread_id=SUB1),
                _turn("task_complete", SUB1), name=f"{day}/rollout-2020-01-02T00-00-00-{SUB1}.jsonl")
    _main_stop(project, monkeypatch, _main(tmp_path))
    assert _end_reason(project, "call_sub1") == "host-completed"


def test_require_idle_decides_from_the_same_read_as_the_completion(
    project: Path, tmp_path: Path
) -> None:
    """Codex review round 2: idleness and completion must come from one snapshot, so a
    subagent turn that starts between two reads cannot be judged idle."""
    _pre(project, "call_sub1", agent=SUB1)
    busy = _transcript(tmp_path, _session_meta(SUB1), _turn("task_complete", SUB1),
                       _turn("task_started", SUB1), _item_completed("call_sub1", thread_id=SUB1),
                       name=f"{DAY}/rollout-busy-{SUB1}.jsonl")
    assert io.codex_transcript_completed(str(busy), SUB1, {"call_sub1"}, require_idle=True) == set()
    assert io.codex_transcript_completed(str(busy), SUB1, {"call_sub1"}) == {"call_sub1"}
    assert io.close_codex_completed(_state(project), host="codex", session=SID, transcript=str(busy),
                                    agent=SUB1, require_idle=True) == []
    with busy.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_turn("task_complete", SUB1)) + "\n")
    assert io.close_codex_completed(_state(project), host="codex", session=SID, transcript=str(busy),
                                    agent=SUB1, require_idle=True) == ["call_sub1"]


@pytest.mark.parametrize("record", ['["task_started"]', '"task_complete"'])
def test_non_object_turn_record_fails_closed_without_stopping_a_sibling(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    _pre(project, "call_sub2", agent=SUB2)
    _transcript(tmp_path, _session_meta(SUB1), _item_completed("call_sub1", thread_id=SUB1),
                _turn("task_complete", SUB1), record,
                name=f"{DAY}/rollout-2026-12-14T01-43-43-{SUB1}.jsonl")
    _transcript(tmp_path, _session_meta(SUB2), _item_completed("call_sub2", thread_id=SUB2),
                _turn("task_complete", SUB2), name=f"{DAY}/rollout-2026-12-14T01-43-44-{SUB2}.jsonl")
    _main_stop(project, monkeypatch, _main(tmp_path))
    assert _end_reason(project, "call_sub1") is None
    assert _end_reason(project, "call_sub2") == "host-completed"


@pytest.mark.parametrize("millis,closed", [(0, "call_sub1"), (1, "call_sub2")])
def test_subagent_sweep_rotates_its_start_so_none_is_starved(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, millis: int, closed: str
) -> None:
    _pre(project, "call_sub1", agent=SUB1)
    _pre(project, "call_sub2", agent=SUB2)
    for agent, call in ((SUB1, "call_sub1"), (SUB2, "call_sub2")):
        _transcript(tmp_path, _session_meta(agent), _item_completed(call, thread_id=agent),
                    _turn("task_complete", agent), name=f"{DAY}/rollout-x-{agent}.jsonl")
    monkeypatch.setattr(io, "MAX_CODEX_SUBAGENTS_PER_STOP", 1)
    base = 1_797_000_000_000  # milliseconds, divisible by 2
    monkeypatch.setattr(io.time, "time_ns", lambda: (base + millis) * 1_000_000)
    io.close_codex_subagents_completed(_state(project), host="codex", session=SID,
                                       transcript=str(_main(tmp_path)))
    other = {"call_sub1", "call_sub2"} - {closed}
    assert _end_reason(project, closed) == "host-completed"
    assert _end_reason(project, other.pop()) is None


def test_partial_last_rollout_line_is_not_idle(tmp_path: Path) -> None:
    """Codex review round 3: a record still being written may be a new task_started cut
    before its name, so a rollout not ending in a newline is not idle."""
    path = _transcript(tmp_path, _turn("task_complete", SUB1), name="2026/partial.jsonl")
    assert io.codex_rollout_idle(str(path)) is True
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"event_msg","payload":{"type":"task_star')
    assert io.codex_rollout_idle(str(path)) is False
