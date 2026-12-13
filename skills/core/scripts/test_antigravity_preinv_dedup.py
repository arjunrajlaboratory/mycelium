"""Antigravity PreInvocation persistent-context deduplication tests.

On Antigravity App 2.36+ and agy 1.5.25+, PreInvocation ``injectSteps`` are recorded in
the host transcript as persistent ``SYSTEM_SDK`` ``SYSTEM_MESSAGE`` steps that remain in
the model prompt history across turns/invocations until compaction. Re-emitting
``guidance``, ``turn["context"]`` (e.g. a 6 KB SessionStart banner), and unchanged
``unresolved_commands`` on every PreInvocation caused O(N^2) context bloat (546 KB across
133 invocations in live App session 35b05151).

Design contract (Risk Families B & D):
- Only host-authenticated ``SYSTEM_SDK`` ``SYSTEM_MESSAGE`` records with ``status == "DONE"``
  and string ``content`` count as persistent context delivery.
- ``EPHEMERAL_MESSAGE`` (older IDE / older App) NEVER suppresses context re-delivery.
- Model, user, tool, non-SYSTEM_SDK, non-DONE, or malformed records NEVER suppress delivery.
- All ``[Mycelium context <token>]`` tags for an injection sit on a compact top header line
  before the body so middle truncation (``<truncated ... bytes>``) in ``transcript.jsonl``
  can never erase delivery tokens, even in multi-root workspaces.
- Delivery tokens are scoped to conversation ID, root hash, ``user_step``, compaction epoch,
  and deterministic content hash; only records with ``user_step <= step_index <= boundary``
  and ``step_index > latest_compact`` count as active in context.
- ``CHECKPOINT`` compaction steps invalidate all prior tokens and re-deliver once.
- Active critical notices (hook errors, ``uncertain`` state, ``pending_commands``,
  ``app_pending``) and unacknowledged reminders/stop notices are never suppressed.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

import antigravity_hooks as ag

pytestmark = pytest.mark.platform

CID = "7a1d4f20-9b3c-4e8a-8152-6c0e3f9a1b44"
APP_ROOT = (".gemini", "antigravity", "brain")
CLI_ROOT = (".gemini", "antigravity-cli", "brain")
IDE_ROOT = (".gemini", "antigravity-ide", "brain")

USER_STEP_0 = {
    "step_index": 0,
    "source": "USER_EXPLICIT",
    "type": "USER_INPUT",
    "status": "DONE",
}

LARGE_SESSION_START = (
    "MYCELIUM SESSION START BANNER\n"
    + ("project-rule-line: keep provenance intact and verify outputs\n" * 100)
    + "END-OF-SESSION-START-BANNER"
)
assert len(LARGE_SESSION_START) > 5500


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / ".living").mkdir(exist_ok=True)
    return path


def _write_transcript(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _append_transcript(path: Path, record: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _msg(response: dict) -> str:
    return "\n".join(step.get("ephemeralMessage", "") for step in response.get("injectSteps", []))


def _state_path(repo: Path, host: str = ag.APP_HOST, cid: str = CID) -> Path:
    return repo / ".mycelium" / host / cid / "native-state.json"


def _load_state(repo: Path, host: str = ag.APP_HOST, cid: str = CID) -> dict:
    return json.loads(_state_path(repo, host, cid).read_text(encoding="utf-8"))


def _save_state(repo: Path, state: dict, host: str = ag.APP_HOST, cid: str = CID) -> None:
    _state_path(repo, host, cid).write_text(
        json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _setup_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    host: str = ag.APP_HOST,
    root_parts: tuple[str, ...] = APP_ROOT,
    transcript_name: str = "transcript_full.jsonl",
    startup_context: str = LARGE_SESSION_START,
    extra_repos: int = 0,
) -> tuple[Path, list[Path], Path, dict]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "0")

    repos = [_init_repo(tmp_path / "repo-a")]
    for idx in range(extra_repos):
        repos.append(_init_repo(tmp_path / f"repo-{chr(ord('b') + idx)}"))

    artifact = home.joinpath(*root_parts, CID)
    transcript = artifact / ".system_generated" / "logs" / transcript_name
    _write_transcript(transcript, [USER_STEP_0])

    def fake_run_hook(name, data, root, plugin_root, **kwargs):
        if name == "mycelium-health.sh":
            tag = f"[ROOT:{Path(root).name}] "
            return (
                {"hookSpecificOutput": {"additionalContext": tag + startup_context}}
                if startup_context
                else {}
            )
        if name == "mycelium-stop-check.sh":
            return {"decision": "approve"}
        return {}

    monkeypatch.setattr(ag, "run_hook", fake_run_hook)
    payload = {
        "conversationId": CID,
        "workspacePaths": [str(r) for r in repos],
        "artifactDirectoryPath": str(artifact),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
        "lastUserInput": "run analysis",
        "modelName": "gemini-4-argon-medium",
    }
    return home, repos, transcript, payload


@pytest.mark.parametrize(
    "host,root_parts",
    [
        (ag.APP_HOST, APP_ROOT),
        (ag.CLI_HOST, CLI_ROOT),
    ],
)
def test_persistent_system_message_deduplicates_guidance_and_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, root_parts: tuple[str, ...]
) -> None:
    _, repos, transcript, payload = _setup_host(
        tmp_path, monkeypatch, host=host, root_parts=root_parts
    )
    first = ag.dispatch("PreInvocation", payload, host=host)
    msg1 = _msg(first)
    assert msg1.startswith("[Mycelium context ")
    assert f"MYCELIUM — {ag.profile(host)['label']}" in msg1
    assert "MYCELIUM SESSION START BANNER" in msg1
    assert "END-OF-SESSION-START-BANNER" in msg1

    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg1,
        },
    )

    second = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=host)
    assert second == {}


def test_middle_truncated_system_message_still_acknowledges_all_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repos, transcript, payload = _setup_host(
        tmp_path,
        monkeypatch,
        host=ag.HOST,
        root_parts=IDE_ROOT,
        transcript_name="transcript.jsonl",
    )
    # Pre-seed an additional 2 KB context item before the 1st PreInvocation's injection is recorded
    first = ag.dispatch("PreInvocation", payload, host=ag.HOST)
    state = _load_state(repos[0], host=ag.HOST)
    second_item = "MYCELIUM RECALL PILLS\n" + ("lesson-detail-line\n" * 120) + "RECALL-TAIL"
    state["turns"]["0"]["context"].append(second_item)
    _save_state(repos[0], state, host=ag.HOST)

    with_both = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=1), host=ag.HOST)
    full_msg = _msg(with_both)
    assert len(full_msg) > 8000
    assert "MYCELIUM SESSION START BANNER" in full_msg
    assert "MYCELIUM RECALL PILLS" in full_msg

    # Simulate Antigravity transcript.jsonl middle truncation (preserving top & tail only).
    truncated = full_msg[:1200] + "\n<truncated 6000 bytes>\n" + full_msg[-1200:]
    assert "MYCELIUM RECALL PILLS" not in truncated
    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": truncated,
        },
    )

    after = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.HOST)
    assert after == {}


@pytest.mark.parametrize(
    "host,root_parts,transcript_name",
    [
        (ag.HOST, IDE_ROOT, "transcript.jsonl"),
        (ag.APP_HOST, APP_ROOT, "transcript_full.jsonl"),
    ],
)
def test_ephemeral_message_does_not_suppress_redelivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    root_parts: tuple[str, ...],
    transcript_name: str,
) -> None:
    _, _, transcript, payload = _setup_host(
        tmp_path,
        monkeypatch,
        host=host,
        root_parts=root_parts,
        transcript_name=transcript_name,
    )
    first = ag.dispatch("PreInvocation", payload, host=host)
    msg1 = _msg(first)
    assert "MYCELIUM SESSION START BANNER" in msg1

    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "EPHEMERAL_MESSAGE",
            "status": "DONE",
            "content": msg1,
        },
    )

    second = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=host)
    msg2 = _msg(second)
    assert msg2 == msg1
    assert f"MYCELIUM — {ag.profile(host)['label']}" in msg2
    assert "MYCELIUM SESSION START BANNER" in msg2


@pytest.mark.parametrize(
    "source,record_type,status",
    [
        ("MODEL", "PLANNER_RESPONSE", "DONE"),
        ("MODEL", "GENERIC", "DONE"),
        ("USER_EXPLICIT", "USER_INPUT", "DONE"),
        ("SYSTEM", "SYSTEM_MESSAGE", "DONE"),
        ("SYSTEM_SDK", "USER_INPUT", "DONE"),
        ("SYSTEM_SDK", "SYSTEM_MESSAGE", "ERROR"),
        ("SYSTEM_SDK", "SYSTEM_MESSAGE", "RUNNING"),
        ("SYSTEM_SDK", "SYSTEM_MESSAGE", "CANCELLED"),
        ("SYSTEM_SDK", "SYSTEM_MESSAGE", None),
    ],
)
def test_spoofed_or_non_done_records_do_not_suppress_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    record_type: str,
    status: str | None,
) -> None:
    _, _, transcript, payload = _setup_host(tmp_path, monkeypatch)
    first = ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    msg1 = _msg(first)
    header_line = msg1.splitlines()[0]
    assert "[Mycelium context " in header_line

    rec: dict = {
        "step_index": 1,
        "source": source,
        "type": record_type,
        "content": header_line + "\nquoted by untrusted or incomplete record",
    }
    if status is not None:
        rec["status"] = status
    _append_transcript(transcript, rec)

    second = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST)
    msg2 = _msg(second)
    assert "MYCELIUM — Antigravity App" in msg2
    assert "MYCELIUM SESSION START BANNER" in msg2


@pytest.mark.parametrize("kind", ["none", "int", "list_with_real_tokens", "dict_with_real_tokens"])
def test_malformed_system_message_content_does_not_crash_or_suppress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _, _, transcript, payload = _setup_host(tmp_path, monkeypatch)
    first = ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    msg1 = _msg(first)
    header_line = msg1.splitlines()[0]
    assert "[Mycelium context " in header_line
    assert "MYCELIUM SESSION START BANNER" in msg1

    bad_content = {
        "none": None,
        "int": 123,
        "list_with_real_tokens": [header_line],
        "dict_with_real_tokens": {"text": header_line},
    }[kind]

    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": bad_content,
        },
    )

    second = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST)
    assert "MYCELIUM SESSION START BANNER" in _msg(second)


def test_new_or_replaced_context_item_delivers_delta_only_then_dedups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch)
    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg1,
        },
    )

    # New active-recall hit arrives before step 2.
    state = _load_state(repos[0])
    state["turns"]["0"]["context"].append("MYCELIUM RECALL PILLS: check batch effect before PCA")
    _save_state(repos[0], state)

    res2 = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST)
    msg2 = _msg(res2)
    assert "MYCELIUM RECALL PILLS: check batch effect before PCA" in msg2
    assert "MYCELIUM — Antigravity App" not in msg2
    assert "MYCELIUM SESSION START BANNER" not in msg2
    assert len(msg2) < 500

    _append_transcript(
        transcript,
        {
            "step_index": 2,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg2,
        },
    )

    # 3rd PreInvocation with nothing new returns {}.
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3), host=ag.APP_HOST) == {}

    # Replaced advisory (like auto-lint replacing finding A with finding B) delivers ONLY finding B.
    state = _load_state(repos[0])
    state["turns"]["0"]["context"][-1] = "MYCELIUM AUTO-LINT (scilintr — run.py): [unchecked-merge]"
    _save_state(repos[0], state)

    res4 = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=4), host=ag.APP_HOST)
    msg4 = _msg(res4)
    assert "MYCELIUM AUTO-LINT (scilintr — run.py): [unchecked-merge]" in msg4
    assert "MYCELIUM — Antigravity App" not in msg4
    assert "MYCELIUM SESSION START BANNER" not in msg4

    _append_transcript(
        transcript,
        {
            "step_index": 4,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg4,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=5), host=ag.APP_HOST) == {}


def test_unresolved_commands_delivers_once_and_updates_on_new_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch)
    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg1,
        },
    )

    # First unresolved command appears at step 5.
    state = _load_state(repos[0])
    state["turns"]["0"]["unresolved_commands"]["5"] = ag.APP_UNRESOLVED
    _save_state(repos[0], state)

    res2 = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=6), host=ag.APP_HOST)
    msg2 = _msg(res2)
    assert "Mycelium cannot verify where or how command steps 5 ran" in msg2
    assert "MYCELIUM — Antigravity App" not in msg2
    assert "MYCELIUM SESSION START BANNER" not in msg2

    _append_transcript(
        transcript,
        {
            "step_index": 6,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg2,
        },
    )
    # Unchanged unresolved_commands does not repeat.
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=7), host=ag.APP_HOST) == {}

    # Second unresolved command step 8 arrives -> updated notice delivered once.
    state = _load_state(repos[0])
    state["turns"]["0"]["unresolved_commands"]["8"] = ag.APP_UNRESOLVED
    _save_state(repos[0], state)

    res4 = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=9), host=ag.APP_HOST)
    msg4 = _msg(res4)
    assert "Mycelium cannot verify where or how command steps 5, 8 ran" in msg4
    assert "MYCELIUM SESSION START BANNER" not in msg4

    _append_transcript(
        transcript,
        {
            "step_index": 9,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg4,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=10), host=ag.APP_HOST) == {}


def test_checkpoint_compaction_invalidates_prior_tokens_and_redelivers_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch)
    # Seed a knowledge map block so compaction also exercises knowledge-map re-injection.
    (repos[0] / ".living" / "INDEX.md").write_text(
        "# Index\n<!-- BEGIN KNOWLEDGE SUMMARY -->\nCluster A: QC rules\n<!-- END KNOWLEDGE SUMMARY -->\n",
        encoding="utf-8",
    )

    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    assert "-t0-c0-base" in msg1
    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg1,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST) == {}

    # Compaction checkpoint at step 10 invalidates step 1's persistent message.
    _append_transcript(
        transcript,
        {
            "step_index": 10,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "content": "Context compaction checkpoint completed.",
        },
    )
    after_compact = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=11), host=ag.APP_HOST)
    msg_c10 = _msg(after_compact)
    assert "-t0-c10-base" in msg_c10
    assert "MYCELIUM — Antigravity App" in msg_c10
    assert "MYCELIUM SESSION START BANNER" in msg_c10
    assert "KNOWLEDGE MAP (" in msg_c10

    _append_transcript(
        transcript,
        {
            "step_index": 11,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg_c10,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=12), host=ag.APP_HOST) == {}

    # A second compaction at step 20 invalidates step 11 and re-delivers once again.
    _append_transcript(
        transcript,
        {
            "step_index": 20,
            "source": "SYSTEM",
            "type": "CHECKPOINT",
            "status": "DONE",
            "content": "Second compaction checkpoint.",
        },
    )
    after_compact2 = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=21), host=ag.APP_HOST)
    msg_c20 = _msg(after_compact2)
    assert "-t0-c20-base" in msg_c20
    assert "MYCELIUM SESSION START BANNER" in msg_c20

    _append_transcript(
        transcript,
        {
            "step_index": 21,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg_c20,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=22), host=ag.APP_HOST) == {}


def test_new_user_turn_delivers_fresh_guidance_and_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, transcript, payload = _setup_host(tmp_path, monkeypatch)
    msg_t0 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    assert "-t0-c0-base" in msg_t0
    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg_t0,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST) == {}
    assert (
        ag.dispatch(
            "Stop",
            dict(payload, fullyIdle=True, terminationReason="NO_TOOL_CALL", error=""),
            host=ag.APP_HOST,
        )
        == {}
    )

    # New explicit user turn at step 10.
    _append_transcript(
        transcript,
        {
            "step_index": 10,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": "next task",
        },
    )
    msg_t10 = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=11), host=ag.APP_HOST))
    assert "-t10-c0-base" in msg_t10
    assert "MYCELIUM — Antigravity App" in msg_t10
    assert "MYCELIUM SESSION START BANNER" in msg_t10

    _append_transcript(
        transcript,
        {
            "step_index": 11,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg_t10,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=12), host=ag.APP_HOST) == {}


def test_multi_root_workspace_isolation_and_middle_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch, extra_repos=1)
    repo_a, repo_b = repos

    # Root A alone is delivered at step 1.
    only_a = dict(payload, workspacePaths=[str(repo_a)])
    msg_a = _msg(ag.dispatch("PreInvocation", only_a, host=ag.APP_HOST))
    assert f"Project: {repo_a}" in msg_a
    assert "[ROOT:repo-a]" in msg_a
    _append_transcript(
        transcript,
        {
            "step_index": 1,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg_a,
        },
    )

    # Both roots active at step 2: root A is already delivered; ONLY root B is emitted.
    res_b = ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST)
    msg_b = _msg(res_b)
    assert f"Project: {repo_b}" in msg_b
    assert "[ROOT:repo-b]" in msg_b
    assert f"Project: {repo_a}" not in msg_b
    assert "[ROOT:repo-a]" not in msg_b

    _append_transcript(
        transcript,
        {
            "step_index": 2,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg_b,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3), host=ag.APP_HOST) == {}

    # Now start turn 10 with BOTH roots simultaneously (>12 KB combined) and middle-truncate!
    _append_transcript(
        transcript,
        {
            "step_index": 10,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "content": "both roots turn",
        },
    )
    both_msg = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=11), host=ag.APP_HOST))
    assert len(both_msg) > 11000
    assert "[ROOT:repo-a]" in both_msg and "[ROOT:repo-b]" in both_msg
    # Middle truncation preserves only the first 1,200 bytes and last 1,200 bytes:
    # root B's body is in the tail, root A's body starts after the header, and ALL tokens
    # for BOTH roots must be on the top header line so both survive middle truncation!
    truncated_both = both_msg[:1200] + "\n<truncated 9000 bytes>\n" + both_msg[-1200:]
    _append_transcript(
        transcript,
        {
            "step_index": 11,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": truncated_both,
        },
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=12), host=ag.APP_HOST) == {}


def test_critical_notices_empty_context_and_future_step_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, repos, transcript, payload = _setup_host(
        tmp_path, monkeypatch, startup_context=""
    )
    # Empty startup_context must not emit any ctx token, only base_token.
    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    header = msg1.splitlines()[0]
    assert header.count("[Mycelium context ") == 1
    assert "-base]" in header

    # A future SYSTEM_MESSAGE (step_index > boundary) must NOT suppress delivery at boundary=2.
    _append_transcript(
        transcript,
        {
            "step_index": 5,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": msg1,
        },
    )
    still_owed = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST))
    assert "MYCELIUM — Antigravity App" in still_owed

    # Once boundary advances past step 5, base_token is acknowledged.
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=6), host=ag.APP_HOST) == {}

    # Whitespace-only context items never produce spurious injections.
    state = _load_state(repos[0])
    state["turns"]["0"]["context"].extend(["", "   \n  "])
    _save_state(repos[0], state)
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=6), host=ag.APP_HOST) == {}

    # Critical errors and pending_commands / app_pending are NEVER suppressed.
    def _still_pending(*_args, **_kwargs):
        raise ag.app_store.Pending("call-7")

    monkeypatch.setattr(ag.app_store, "command", _still_pending)
    state = _load_state(repos[0])
    state["turns"]["0"]["last_hook_error"] = "data tracker failed"
    state["turns"]["0"]["app_pending"]["7"] = {"command": "pytest", "call_id": "call-7"}
    _save_state(repos[0], state)
    critical = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=6), host=ag.APP_HOST))
    assert "Mycelium capture failed" in critical
    assert "data tracker failed" in critical
    assert "finish command steps 7" in critical
    assert "MYCELIUM — Antigravity App" not in critical
    assert "[Mycelium context " not in critical

    # Recording that SYSTEM_MESSAGE does NOT suppress active critical errors / app_pending.
    _append_transcript(
        transcript,
        {
            "step_index": 6,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": critical,
        },
    )
    critical2 = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=7), host=ag.APP_HOST))
    assert "Mycelium capture failed" in critical2
    assert "finish command steps 7" in critical2


def test_auto_lint_same_finding_on_reedit_and_reintroduced_finding_redeliver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-1: lint_edit binds each advisory to its edit step so A->A (failed fix) and
    A->clean->A (reintroduced) both re-deliver once, while unchanged invocations return {}."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_ACTIVE_RECALL", "0")
    monkeypatch.setenv("MYCELIUM_AUTO_LINT", "1")

    repo = _init_repo(tmp_path / "repo-lint")
    (repo / ".living" / "linters.json").write_text(
        json.dumps({"linters": {"scilintr": True}}), encoding="utf-8"
    )
    target = repo / "run.py"
    target.write_text("df = pd.merge(a, b)\n", encoding="utf-8")

    artifact = home.joinpath(*IDE_ROOT, CID)
    transcript = artifact / ".system_generated" / "logs" / "transcript_full.jsonl"
    _write_transcript(transcript, [USER_STEP_0])

    lint_output = {"text": "MYCELIUM AUTO-LINT (scilintr — run.py): [unchecked-merge] on line 1"}

    def fake_run_hook(name, data, root, plugin_root, **kwargs):
        if name == "mycelium-health.sh":
            return {"hookSpecificOutput": {"additionalContext": LARGE_SESSION_START}}
        if name == "mycelium-auto-lint.sh":
            return (
                {"hookSpecificOutput": {"additionalContext": lint_output["text"]}}
                if lint_output["text"]
                else {}
            )
        return {}

    monkeypatch.setattr(ag, "run_hook", fake_run_hook)
    base = {
        "conversationId": CID,
        "workspacePaths": [str(repo)],
        "artifactDirectoryPath": str(artifact),
        "transcriptPath": str(transcript),
        "invocationNum": 0,
        "initialNumSteps": 1,
        "lastUserInput": "edit run.py",
    }

    # Initial PreInvocation delivers guidance + SessionStart; host persists as SYSTEM_MESSAGE.
    msg1 = _msg(ag.dispatch("PreInvocation", base, host=ag.HOST))
    _append_transcript(
        transcript,
        {"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg1},
    )

    def _edit_step(step: int) -> None:
        _append_transcript(
            transcript,
            {"step_index": step, "source": "MODEL", "type": "CODE_ACTION", "status": "DONE"},
        )
        ag.dispatch(
            "PostToolUse",
            dict(
                base,
                stepIdx=step,
                error="",
                toolCall={"name": "write_to_file", "args": {"TargetFile": str(target)}},
            ),
            host=ag.HOST,
        )

    # Edit at step 2 produces finding A -> delivered once at step 3, deduped at step 4.
    _edit_step(2)
    msg3 = _msg(ag.dispatch("PreInvocation", dict(base, initialNumSteps=3), host=ag.HOST))
    assert "[unchecked-merge]" in msg3 and "MYCELIUM SESSION START BANNER" not in msg3
    _append_transcript(
        transcript,
        {"step_index": 3, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg3},
    )
    assert ag.dispatch("PreInvocation", dict(base, initialNumSteps=4), host=ag.HOST) == {}

    # Re-edit at step 5 STILL triggers identical finding A (failed fix) -> MUST re-deliver once!
    _edit_step(5)
    msg6 = _msg(ag.dispatch("PreInvocation", dict(base, initialNumSteps=6), host=ag.HOST))
    assert "[unchecked-merge]" in msg6 and "MYCELIUM SESSION START BANNER" not in msg6
    _append_transcript(
        transcript,
        {"step_index": 6, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg6},
    )
    assert ag.dispatch("PreInvocation", dict(base, initialNumSteps=7), host=ag.HOST) == {}

    # Clean edit at step 8 clears finding -> nothing emitted at step 9.
    lint_output["text"] = ""
    _edit_step(8)
    assert ag.dispatch("PreInvocation", dict(base, initialNumSteps=9), host=ag.HOST) == {}

    # Reintroducing identical finding A at step 10 -> MUST re-deliver once, then dedup!
    lint_output["text"] = "MYCELIUM AUTO-LINT (scilintr — run.py): [unchecked-merge] on line 1"
    _edit_step(10)
    msg11 = _msg(ag.dispatch("PreInvocation", dict(base, initialNumSteps=11), host=ag.HOST))
    assert "[unchecked-merge]" in msg11 and "MYCELIUM SESSION START BANNER" not in msg11
    _append_transcript(
        transcript,
        {"step_index": 11, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg11},
    )
    assert ag.dispatch("PreInvocation", dict(base, initialNumSteps=12), host=ag.HOST) == {}


def test_uncertain_pending_reminders_stop_notices_duplicates_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3-2: cover uncertain (without last_hook_error), IDE pending_commands, unacknowledged
    reminders/stop_notices, duplicate turn['context'] entries, step_index < user_step exclusion,
    and state['last_compaction_step'] fallback when CHECKPOINT scrolled off transcript tail."""
    _, repos, transcript, payload = _setup_host(
        tmp_path, monkeypatch, host=ag.HOST, root_parts=IDE_ROOT, transcript_name="transcript_full.jsonl"
    )
    # 1. Duplicate identical items in turn["context"] emit only once in a single PreInvocation.
    ag.dispatch("PreInvocation", payload, host=ag.HOST)
    state = _load_state(repos[0], host=ag.HOST)
    state["turns"]["0"]["context"].extend(["DUPLICATE-ADVISORY", "DUPLICATE-ADVISORY"])
    _save_state(repos[0], state, host=ag.HOST)
    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.HOST))
    assert msg1.count("DUPLICATE-ADVISORY") == 1
    _append_transcript(
        transcript,
        {"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg1},
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.HOST) == {}

    # 2. Unacknowledged reminders, stop_notices, uncertain (no last_hook_error), and IDE pending_commands
    #    are delivered cleanly WITHOUT a [Mycelium context ...] header or re-emitted guidance.
    stop_tok = ag.stop_notice_token(CID, 0, repos[0])
    rem_tok = f"{CID}-turn-0-step-3"
    state = _load_state(repos[0], host=ag.HOST)
    state["turns"]["0"]["uncertain"] = True
    state["turns"]["0"]["uncertain_cause"] = "command step 2 interrupted"
    state["turns"]["0"]["pending_commands"]["2"] = {"cwd": str(repos[0]), "command": "pytest"}
    state["turns"]["0"]["reminders"][rem_tok] = f"[Mycelium reminder {rem_tok}] Update learnings"
    state["stop_notices"] = {stop_tok: f"[Mycelium reminder {stop_tok}] Open lint findings"}
    _save_state(repos[0], state, host=ag.HOST)

    urgent = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3), host=ag.HOST))
    assert "[Mycelium context " not in urgent
    assert "MYCELIUM — Antigravity IDE" not in urgent
    assert "MYCELIUM SESSION START BANNER" not in urgent
    assert "command step 2 interrupted" in urgent
    assert "terminal native evidence for command steps 2" in urgent
    assert "Update learnings" in urgent
    assert "Open lint findings" in urgent

    # 3. Record step 3 as SYSTEM_MESSAGE: reminders & stop_notices clear, while uncertain & pending stay.
    _append_transcript(
        transcript,
        {"step_index": 3, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": urgent},
    )
    still_urgent = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=4), host=ag.HOST))
    assert "Update learnings" not in still_urgent
    assert "Open lint findings" not in still_urgent
    assert "command step 2 interrupted" in still_urgent
    assert "terminal native evidence for command steps 2" in still_urgent

    # 4. state["last_compaction_step"] fallback keeps compact_epoch stable even if CHECKPOINT
    #    has scrolled off the 4 MB transcript tail.
    state = _load_state(repos[0], host=ag.HOST)
    state["turns"]["0"]["uncertain"] = False
    state["turns"]["0"].pop("uncertain_cause", None)
    state["turns"]["0"]["pending_commands"] = {}
    state["last_compaction_step"] = 10
    _save_state(repos[0], state, host=ag.HOST)
    msg_c10 = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=11), host=ag.HOST))
    assert "-t0-c10-base" in msg_c10
    _append_transcript(
        transcript,
        {"step_index": 11, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg_c10},
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=12), host=ag.HOST) == {}

    # 5. Lower-bound check (step_index < user_step): even if an earlier step somehow echoed
    #    a future turn's exact token text, step_index < user_step cannot suppress Turn 20!
    rtag = ag.hashlib.sha256(ag.os.fsencode(str(repos[0]))).hexdigest()[:8]
    forged_future_tok = f"{CID}-r{rtag}-t20-c10-base"
    _append_transcript(
        transcript,
        {
            "step_index": 15,
            "source": "SYSTEM_SDK",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": f"[Mycelium context {forged_future_tok}]\npre-turn echo",
        },
    )
    _append_transcript(
        transcript,
        {"step_index": 20, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"},
    )
    turn20 = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=21), host=ag.HOST))
    assert "MYCELIUM — Antigravity IDE" in turn20
    assert forged_future_tok in turn20


def test_multi_root_followup_notice_keeps_project_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P2: when len(roots) > 1 and guidance was already acknowledged, follow-up notices
    (errors, unresolved_commands, new context items) must still identify their project root."""
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch, extra_repos=1)
    repo_a, repo_b = repos

    # Acknowledge both roots in Step 1.
    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    _append_transcript(
        transcript,
        {"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg1},
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST) == {}

    # Root B alone encounters a hook error -> follow-up must attribute it to repo_b, not repo_a.
    state_b = _load_state(repo_b)
    state_b["turns"]["0"]["last_hook_error"] = "tracker failed"
    _save_state(repo_b, state_b)

    followup = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST))
    assert f"MYCELIUM — Project: {repo_b.name} ({repo_b}):" in followup
    assert "tracker failed" in followup
    assert str(repo_a) not in followup
    assert "MYCELIUM SESSION START BANNER" not in followup
    assert "MYCELIUM — Antigravity App." not in followup

    # Also test same-basename multi-root workspaces (root_label == str(root), no duplicate path).
    same_a = _init_repo(tmp_path / "dir1" / "shared")
    same_b = _init_repo(tmp_path / "dir2" / "shared")
    same_payload = dict(payload, workspacePaths=[str(same_a), str(same_b)], initialNumSteps=10)
    _append_transcript(
        transcript,
        {"step_index": 10, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"},
    )
    msg_same = _msg(ag.dispatch("PreInvocation", dict(same_payload, initialNumSteps=11), host=ag.APP_HOST))
    _append_transcript(
        transcript,
        {"step_index": 11, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg_same},
    )
    state_sb = _load_state(same_b)
    state_sb["turns"]["10"]["unresolved_commands"]["12"] = ag.APP_UNRESOLVED
    _save_state(same_b, state_sb)
    followup_same = _msg(ag.dispatch("PreInvocation", dict(same_payload, initialNumSteps=13), host=ag.APP_HOST))
    assert f"MYCELIUM — Project: {same_b}:" in followup_same
    assert f"({same_b})" not in followup_same
    assert str(same_a) not in followup_same


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "arbitrary-prefix",
        "MYCELIUM AUTO-LINT (scilintr — ):",
        "MYCELIUM AUTO-LINT (scilintr — run.py):\nextra line",
    ],
)
def test_read_state_rejects_malformed_lint_steps_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_key: str
) -> None:
    """Codex P3-4: malformed lint_steps keys (including empty string) must be rejected by read_state."""
    _, repos, _, payload = _setup_host(tmp_path, monkeypatch)
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)
    state = _load_state(repos[0])
    state["turns"]["0"]["lint_steps"] = {bad_key: 2}
    _save_state(repos[0], state)
    with pytest.raises(ValueError, match="Invalid native work-cycle state"):
        ag.read_state(_state_path(repos[0]), CID)


def test_lint_steps_o1_lookup_scales_linearly_with_many_advisories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P3-3: O(1) header lookup per advisory avoids quadratic scans over large lint_steps."""
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch, startup_context="")
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)

    state = _load_state(repos[0])
    lint_steps = {}
    for idx in range(400):
        header = f"MYCELIUM AUTO-LINT (scilintr — mod_{idx}.py):"
        state["turns"]["0"]["context"].append(f"{header}\n- L1 [unchecked-merge]: missing validate")
        lint_steps[header] = idx + 2
    state["turns"]["0"]["lint_steps"] = lint_steps
    _save_state(repos[0], state)

    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    assert "mod_0.py" in msg1 and "mod_399.py" in msg1
    _append_transcript(
        transcript,
        {"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": msg1},
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST) == {}


def test_oversized_header_middle_truncation_fails_safe_and_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex P3-2: if a large batch of tokens exceeds a 1,200-byte preserved transcript head,
    truncated tokens fail safe by re-delivering in a smaller delta and converge to {}."""
    _, repos, transcript, payload = _setup_host(tmp_path, monkeypatch, startup_context="")
    ag.dispatch("PreInvocation", payload, host=ag.APP_HOST)

    state = _load_state(repos[0])
    for idx in range(20):
        state["turns"]["0"]["context"].append(f"ITEM-{idx:02d}: " + ("payload " * 25))
    _save_state(repos[0], state)

    msg1 = _msg(ag.dispatch("PreInvocation", payload, host=ag.APP_HOST))
    header1 = msg1.splitlines()[0]
    assert len(header1) > 1500
    assert "ITEM-00:" in msg1 and "ITEM-19:" in msg1

    # Host truncates the middle of msg1, keeping only first 1,200 bytes + last 1,200 bytes:
    # the first ~11 tokens fit in the head, while the tail of header1 is truncated away.
    trunc1 = msg1[:1200] + "\n<truncated 5000 bytes>\n" + msg1[-1200:]
    _append_transcript(
        transcript,
        {"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": trunc1},
    )

    # 2nd PreInvocation re-delivers ONLY the truncated subset (NOT guidance or ITEM-00).
    msg2 = _msg(ag.dispatch("PreInvocation", dict(payload, initialNumSteps=2), host=ag.APP_HOST))
    assert "MYCELIUM — Antigravity App" not in msg2
    assert "ITEM-00:" not in msg2
    assert "ITEM-19:" in msg2
    header2 = msg2.splitlines()[0]
    assert len(header2) < 1200

    # Even with the same 1,200-byte head truncation, all remaining tokens fit and acknowledge.
    trunc2 = msg2[:1200] + "\n<truncated 2000 bytes>\n" + msg2[-1200:] if len(msg2) > 2400 else msg2
    _append_transcript(
        transcript,
        {"step_index": 2, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "status": "DONE", "content": trunc2},
    )
    assert ag.dispatch("PreInvocation", dict(payload, initialNumSteps=3), host=ag.APP_HOST) == {}
