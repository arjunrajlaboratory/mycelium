"""TDD tests for PR 1: OS process-liveness expiry for orphaned in-process edits
and Codex prior-turn host-completed reconciliation at PreToolUse/PostToolUse.

Covers:
- Dead owner process expires an open in-process Edit interval (`owner-dead`)
  with a real `post_seq`, clears its open marker, publishes a bounded
  `call-unresolved` gap, and lets subsequent Bash/Edit calls observe
  `no-known-overlap` + `sole` attribution instead of 24h `overlap`.
- Timezone-invariant UTC `ps` tokens, strict token-format validation and
  comparability, PID namespace / boot-session domain isolation, PID reuse
  protection, zombie detection (`Z` state -> dead), fail-closed behavior on
  `EPERM` / unreadable start token / malformed PID overflow (`2**50`), and
  PID <= 1 rejection.
- Soundness negative controls (seeded both through API and raw journal records):
  `Bash` intervals and `background=True` / `detached=True` intervals are NEVER
  expired by `owner-dead`.
- Probe budget, O(1) same-owner fast-path, rotated probe order (no starvation
  of owner #17), batched observation publication, durable retry on held
  observation lock, and torn-journal-tail safety.
- Host-specific ancestor auto-detection ignores transient `node`/`bun`/`deno`/
  shell/python wrappers and Electron helper processes.
- Codex prior-turn reconciliation (`only_prior_turn` + `max_pre_seq` +
  `payload.turn_id` binding) closes completed prior-turn non-detached
  `command_checked` Bash calls before the new turn's call opens its interval,
  while never letting a delayed prior-turn Post close a newer turn's call, and
  handling NUL / leading-dash `turn_id` safely in `mycelium-data-tracker.sh`.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

HERE = Path(__file__).resolve().parent
HOOKS_DIR = HERE.parent / "hooks"
sys.path.insert(0, str(HERE))

import io_observer as io  # noqa: E402
import lineage_index as li  # noqa: E402

SID = "019b1111-2222-3333-4444-666666666666"
DOMAIN_A = "darwin:515677EA-4EB0-4A66-990B-6BF52FBF6CFD"
DOMAIN_B = "darwin:99999999-4EB0-4A66-990B-6BF52FBF6CFD"
TOK_1 = "ps-utc:Thu Dec 17 16:40:40 2026"
TOK_2 = "ps-utc:Thu Dec 17 16:45:00 2026"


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


def _codex_item_completed(
    call: str,
    *,
    thread_id: str = SID,
    turn_id: str | None = "turn-1",
    exit_code: int = 0,
) -> dict:
    payload: dict = {
        "type": "item_completed",
        "thread_id": thread_id,
        "item": {
            "type": "CommandExecution",
            "id": call,
            "status": "completed" if exit_code == 0 else "failed",
            "exit_code": exit_code,
        },
    }
    if turn_id is not None:
        payload["turn_id"] = turn_id
    return {"type": "event_msg", "payload": payload}


def _codex_transcript(codex_home: Path, *lines: dict, name: str = "2026/rollout.jsonl") -> Path:
    path = codex_home / "sessions" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(json.dumps(line) + "\n")
    return path


def _spawn_exited_pid() -> int:
    """Spawn a real child process, wait for it to exit, and return its now-dead PID."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=5)
    assert proc.pid > 1
    return proc.pid


# ---------------------------------------------------------------------------
# 1. Process-liveness primitives, UTC normalization, domain & fail-closed checks
# ---------------------------------------------------------------------------


def test_owner_dead_is_in_confirmed_expire_reasons() -> None:
    assert "owner-dead" in io.CONFIRMED_EXPIRE_REASONS


def test_owner_process_dead_detects_real_exited_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    assert io._owner_process_dead(dead_pid, TOK_1, DOMAIN_A) is True


def test_owner_process_dead_fails_closed_across_domains_or_pid_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #3: different PID namespace or machine boot domain MUST fail closed (False),
    even when `os.kill(pid, 0)` raises ESRCH in the local namespace."""
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_B)
    assert io._owner_process_dead(dead_pid, TOK_1, DOMAIN_A) is False
    # Unreadable local domain also fails closed.
    monkeypatch.setattr(io, "_process_domain", lambda: None)
    assert io._owner_process_dead(dead_pid, TOK_1, DOMAIN_A) is False


def test_owner_process_dead_rejects_invalid_pid_overflow_and_uncomparable_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    assert io._owner_process_dead(0, TOK_1, DOMAIN_A) is False
    assert io._owner_process_dead(1, TOK_1, DOMAIN_A) is False
    assert io._owner_process_dead(-5, TOK_1, DOMAIN_A) is False
    assert io._owner_process_dead(2**50, TOK_1, DOMAIN_A) is False
    assert io._owner_process_dead(os.getpid(), "", DOMAIN_A) is False
    assert io._owner_process_dead(os.getpid(), "arbitrary-non-canonical", DOMAIN_A) is False
    # Cross-scheme mismatch (e.g., linux token vs ps-utc token) fails closed (False, not reuse!).
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", TOK_1))
    assert io._owner_process_dead(os.getpid(), "linux:boot-12345678:999", DOMAIN_A) is False


def test_ps_start_token_is_invariant_to_tz_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1: `ps lstart` MUST be normalized to UTC regardless of inherited `TZ`."""
    if sys.platform.startswith("linux"):
        return
    monkeypatch.setenv("TZ", "UTC")
    info_utc = io._process_info(os.getpid())
    monkeypatch.setenv("TZ", "America/New_York")
    info_ny = io._process_info(os.getpid())
    if info_utc is None or info_ny is None:
        # Strict sandbox blocking `ps` fails closed cleanly; nothing to compare.
        return
    assert info_utc[3] == info_ny[3]
    assert info_utc[3].startswith("ps-utc:")


def test_owner_process_dead_live_same_start_token_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = os.getpid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", TOK_1))
    assert io._owner_process_dead(pid, TOK_1, DOMAIN_A) is False


def test_owner_process_dead_live_reused_pid_with_different_start_token_returns_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = os.getpid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", TOK_2))
    assert io._owner_process_dead(pid, TOK_1, DOMAIN_A) is True


def test_owner_process_dead_zombie_process_returns_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = os.getpid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "Z+", "claude", TOK_1))
    assert io._owner_process_dead(pid, TOK_1, DOMAIN_A) is True


def test_owner_process_dead_unreadable_process_info_and_eperm_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pid = os.getpid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: None)
    assert io._owner_process_dead(pid, TOK_1, DOMAIN_A) is False

    def raise_eperm(p: int, sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "kill", raise_eperm)
    assert io._owner_process_dead(424242, TOK_1, DOMAIN_A) is False


def test_detect_host_owner_is_host_specific_and_skips_transient_node_and_electron_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #2: Generic `node`/`bun`/`deno` wrappers and Electron helpers MUST NEVER
    be mistaken for persistent host owners."""
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    # claude (200) -> transient node launcher (300) -> bash (400) -> hook python3 (500)
    chain_claude = {
        500: (400, "S", "python3", TOK_1),
        400: (300, "S", "/bin/bash", TOK_1),
        300: (200, "S", "/usr/local/bin/node", TOK_1),
        200: (1, "S", "/Users/u/.local/bin/claude", TOK_1),
    }
    monkeypatch.setattr(io, "_process_info", lambda pid, timeout=0.2: chain_claude.get(pid))
    assert io._detect_host_owner(host="claude", start_pid=500) == (200, TOK_1, DOMAIN_A)
    # Wrong host must fail closed.
    assert io._detect_host_owner(host="codex", start_pid=500) is None

    # Bare node launcher without enclosing claude -> MUST return None.
    chain_node_only = {
        500: (300, "S", "python3", TOK_1),
        300: (1, "S", "/usr/local/bin/node", TOK_1),
    }
    monkeypatch.setattr(io, "_process_info", lambda pid, timeout=0.2: chain_node_only.get(pid))
    assert io._detect_host_owner(host="claude", start_pid=500) is None

    # Electron Helper (Renderer) must NOT match antigravity-ide.
    chain_helper = {
        500: (300, "S", "python3", TOK_1),
        300: (1, "S", "/Applications/Antigravity.app/Contents/MacOS/Electron Helper (Renderer)", TOK_1),
    }
    monkeypatch.setattr(io, "_process_info", lambda pid, timeout=0.2: chain_helper.get(pid))
    assert io._detect_host_owner(host="antigravity-ide", start_pid=500) is None

    # P1 #2 (R2): Suffix helper binaries like `codex-helper` / `claude-wrapper` must NEVER match!
    for host, helper_name in (
        ("codex", "/tmp/codex-helper"),
        ("claude", "/tmp/claude-wrapper"),
        ("antigravity-cli", "/tmp/agy-launcher"),
    ):
        chain_suf = {
            500: (300, "S", "python3", TOK_1),
            300: (1, "S", helper_name, TOK_1),
        }
        monkeypatch.setattr(io, "_process_info", lambda pid, timeout=0.2: chain_suf.get(pid))
        assert io._detect_host_owner(host=host, start_pid=500) is None


def test_malformed_calendar_ps_token_and_mismatched_linux_boot_id_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #6 (R2): Calendar-invalid `ps-utc:` tokens (like `Bad Foo 99 99:99:99 2026`)
    and Linux tokens whose boot_id disagrees with the domain/current token fail closed."""
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", TOK_1))
    assert io._valid_owner_start("ps-utc:Bad Foo 99 99:99:99 2026") is None
    assert io._owner_process_dead(os.getpid(), "ps-utc:Bad Foo 99 99:99:99 2026", DOMAIN_A) is False

    # Linux boot_id mismatch between recorded and current token must NOT be treated as PID reuse!
    linux_dom = "linux:boot-aaaa1111:pid:[4026531836]"
    monkeypatch.setattr(io, "_process_domain", lambda: linux_dom)
    monkeypatch.setattr(
        io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", "linux:boot-bbbb2222:12345")
    )
    assert io._owner_process_dead(os.getpid(), "linux:boot-aaaa1111:12345", linux_dom) is False


def test_age_expired_publication_is_not_dropped_when_another_session_is_locked(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1 (R2): Holding one session's observation lock must NEVER cause a second
    session's age-expired observation to be skipped under a shared deadline."""
    state = _state(project)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.25)
    old = time.time_ns() - (io.OPEN_INTERVAL_MAX_SECONDS + 120) * 1_000_000_000
    io.journal_event(state, "pre", "old-a", host="claude", session="s-a", tool="Bash", now_ns=old)
    io.journal_event(state, "pre", "old-b", host="claude", session="s-b", tool="Bash", now_ns=old)

    obs_a = io.observations_path(state, "claude", "s-a")
    obs_b = io.observations_path(state, "claude", "s-b")
    obs_a.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(obs_a.with_name(obs_a.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        io.journal_event(state, "pre", "fresh", host="claude", session="s-fresh", tool="Bash")
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # s-b was unlocked -> its age-expired call MUST be published durably!
    assert obs_b.exists()
    b_lines = [json.loads(line) for line in obs_b.read_text().splitlines() if line.strip()]
    assert any(r.get("observation_id") == "claude:old-b" and r.get("reason") == "call-expired" for r in b_lines)


def test_late_edit_post_after_compaction_cannot_claim_replacement_bytes(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #7 (R2): Even after journal compaction drops an `owner-dead` Edit interval,
    its `.unresolved` stand-in ensures a late Edit Post marks `own-interval-expired`
    and withholds hashes instead of claiming a later call's bytes."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 1)

    target = project / "out" / "shared.csv"
    target.write_text("v1\n")
    io.pre(
        state, host="claude", session="s-dead", call_id="edit-late", tool="Edit",
        repo_root=project, snapshot=False, owner_pid=dead_pid, owner_start=TOK_1,
        owner_domain=DOMAIN_A,
    )
    # Next Bash call expires edit-late AND triggers compaction (JOURNAL_COMPACT_LINES=1),
    # then writes v2 to shared.csv.
    io.pre(state, host="claude", session="s-good", call_id="bash-v2", tool="Bash",
           repo_root=project, snapshot=True)
    target.write_text("v2\n")
    io.post(state, host="claude", session="s-good", call_id="bash-v2", tool="Bash",
            repo_root=project, outcome="success", bash_exit=0)

    # Now deliver a delayed Post for edit-late -> MUST NOT claim v2's sha256!
    late_obs = io.post(
        state, host="claude", session="s-dead", call_id="edit-late", tool="Edit",
        repo_root=project, edited=[(str(target), "written")], outcome="success", single_path=True,
    )
    assert late_obs is not None
    assert late_obs["reason"] == "own-interval-expired"
    assert late_obs.get("single_path") is not True
    assert late_obs["changes"]["edited"][0]["after"]["sha256"] is None


def test_pending_owner_dead_retries_do_not_starve_unlocked_sessions_or_choke_on_temp_files(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #9 (R2): Holding one pending session's obs lock and scattering abandoned
    `.pending.*` temp files must NOT starve another unlocked pending session."""
    state = _state(project)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.25)
    pdir = io._pending_owner_dead_dir(state)
    pdir.mkdir(parents=True, exist_ok=True)
    # Scatter 20 abandoned temp files that sort before valid .json files.
    for idx in range(20):
        (pdir / f".pending.abandoned.{idx:02d}").write_text("junk")

    rec_locked = {
        "kind": "observation", "version": 2, "observation_id": "claude:e-locked",
        "host": "claude", "host_session_id": "s-aaa", "tool": "Edit",
        "status": "unavailable", "reason": "call-unresolved", "changes": None,
        "journal": {"id": "j1", "pre_seq": 1, "post_seq": 2, "expired": True, "end_reason": "owner-dead"},
        "repo_root": None,
    }
    rec_free = {
        "kind": "observation", "version": 2, "observation_id": "claude:e-free",
        "host": "claude", "host_session_id": "s-zzz", "tool": "Edit",
        "status": "unavailable", "reason": "call-unresolved", "changes": None,
        "journal": {"id": "j1", "pre_seq": 3, "post_seq": 4, "expired": True, "end_reason": "owner-dead"},
        "repo_root": None,
    }
    io._write_pending_owner_dead(state, host="claude", session="s-aaa", call="e-locked", record=rec_locked)
    io._write_pending_owner_dead(state, host="claude", session="s-zzz", call="e-free", record=rec_free)

    obs_locked = io.observations_path(state, "claude", "s-aaa")
    obs_free = io.observations_path(state, "claude", "s-zzz")
    obs_locked.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(obs_locked.with_name(obs_locked.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        io._retry_pending_owner_dead(state)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert obs_free.exists(), "unlocked pending session was starved by locked session or temp files"
    free_lines = [json.loads(line) for line in obs_free.read_text().splitlines() if line.strip()]
    assert any(r.get("observation_id") == "claude:e-free" for r in free_lines)


def test_replayed_prior_turn_pre_and_mismatched_post_turn_id_cannot_close_newer_turn_and_newline_turn_id_rejected(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #3, P2 #4, P2 #5 (R2):
    - A Post claiming turn_id=T1 for a call recorded under T2 must not close a T2 sibling.
    - A replayed Pre for T1 after T2 opened must not close T2's completed call.
    - A JSON turn_id with trailing newline (`"T2\\n"`) must not be stripped by Bash
      and cause same-turn expiry."""
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    state = _state(project)
    tr = _codex_transcript(
        codex_home,
        _codex_item_completed("call_t2_a", turn_id="T2"),
        _codex_item_completed("call_nl_a", turn_id="T2\n"),
    )

    # Open T1 call, then T2 calls A and B.
    io.pre(state, host="codex", session=SID, call_id="call_t1_orig", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T1")
    io.pre(state, host="codex", session=SID, call_id="call_t2_a", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")
    io.pre(state, host="codex", session=SID, call_id="call_t2_b", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")

    # 1. Replayed T1 Pre must NOT close T2 call A.
    io.hook(state, project, "codex", json.dumps({
        "session_id": SID, "turn_id": "T1", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_t1_replay", "cwd": str(project),
        "transcript_path": str(tr), "tool_input": {"command": "echo replay"},
    }))
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_t2_a")].post_seq is None

    # 2. Submitting B's Post with mismatched turn_id=T1 (B was opened under T2) must NOT close A.
    io.post(state, host="codex", session=SID, call_id="call_t2_b", tool="Bash",
            repo_root=project, outcome="success", bash_exit=0,
            transcript=str(tr), turn_id="T1")
    intervals2 = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals2[io.interval_key("codex", SID, "call_t2_a")].post_seq is None

    # 3. Trailing-newline turn_id="T2\n" through Bash hook must NOT strip \n and expire sibling!
    io.pre(state, host="codex", session=SID, call_id="call_nl_a", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2\n")
    io.pre(state, host="codex", session=SID, call_id="call_nl_b", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2\n")
    env = {**os.environ, "CODEX_HOME": str(codex_home), "MYCELIUM_HOOK_HOST": "codex"}
    res = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-data-tracker.sh")],
        input=json.dumps({
            "session_id": SID, "turn_id": "T2\n", "hook_event_name": "PostToolUse",
            "tool_name": "Bash", "tool_use_id": "call_nl_b", "cwd": str(project),
            "transcript_path": str(tr),
            "tool_input": {"command": "echo nl"}, "tool_response": "nl\n",
        }),
        text=True, capture_output=True, env=env, timeout=15, check=False,
    )
    assert res.returncode == 0, res.stderr
    intervals3 = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals3[io.interval_key("codex", SID, "call_nl_a")].post_seq is None


def test_parse_ps_info_line_handles_spaces_in_comm_and_emits_ps_utc_token() -> None:
    line = " 12345  6789 S+   Thu Dec 17 16:40:40 2026 /Applications/Antigravity.app/Contents/MacOS/Electron Helper (Renderer)"
    parsed = io._parse_ps_info_line(line, expected_pid=12345)
    assert parsed is not None
    ppid, state, comm, start_token = parsed
    assert ppid == 6789
    assert state == "S+"
    assert comm.endswith("Electron Helper (Renderer)")
    assert start_token == TOK_1


def test_parse_proc_stat_requires_boot_id_and_handles_parens_in_comm() -> None:
    stat_text = (
        "999 (antigravity (gpu)) S 444 999 999 0 -1 4194304 100 0 0 0 5 2 0 0 20 0 4 0 88776655 12345 100"
    )
    # Without boot_id, fails closed (returns None) so formats never mix.
    assert io._parse_proc_stat(stat_text, expected_pid=999, boot_id=None) is None
    parsed = io._parse_proc_stat(stat_text, expected_pid=999, boot_id="boot-abc12345")
    assert parsed is not None
    ppid, state, comm, start_token = parsed
    assert ppid == 444
    assert state == "S"
    assert comm == "antigravity (gpu)"
    assert start_token == "linux:boot-abc12345:88776655"


# ---------------------------------------------------------------------------
# 2. Journal expiry (`owner-dead`), durability, bounds & negative controls
# ---------------------------------------------------------------------------


def test_dead_owner_expires_orphaned_edit_and_unblocks_subsequent_bash_and_lineage(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)

    io.pre(
        state,
        host="claude",
        session="s-crashed",
        call_id="edit-orphan",
        tool="Edit",
        repo_root=project,
        snapshot=False,
        owner_pid=dead_pid,
        owner_start=TOK_1,
        owner_domain=DOMAIN_A,
    )
    marker = io._open_marker_path(state, "claude", "s-crashed", "edit-orphan")
    assert marker.exists()

    io.pre(
        state,
        host="claude",
        session="s-fresh",
        call_id="bash-ok",
        tool="Bash",
        repo_root=project,
        snapshot=True,
    )
    assert not marker.exists(), "open marker for owner-dead Edit must be cleared"

    (project / "out" / "result.csv").write_text("x\n1\n")
    obs = io.post(
        state,
        host="claude",
        session="s-fresh",
        call_id="bash-ok",
        tool="Bash",
        repo_root=project,
        outcome="success",
        bash_exit=0,
        bash_cmd="python run.py",
    )
    assert obs is not None
    assert obs["status"] == "no-known-overlap"
    assert obs["overlapping"] == []

    orphan_obs_lines = [
        json.loads(line)
        for line in io.observations_path(state, "claude", "s-crashed").read_text().splitlines()
        if line.strip()
    ]
    assert len(orphan_obs_lines) == 1
    orphan_obs = orphan_obs_lines[0]
    assert orphan_obs["status"] == "unavailable"
    assert orphan_obs["reason"] == "call-unresolved"
    assert orphan_obs["journal"]["expired"] is True
    assert orphan_obs["journal"]["end_reason"] == "owner-dead"
    assert isinstance(orphan_obs["journal"]["post_seq"], int)
    assert orphan_obs["journal"]["post_seq"] < obs["journal"]["pre_seq"]

    idx = li.load(project)
    ans = li.query_hash(idx, _sha("x\n1\n"), disk=False)
    writes = ans["paths"][0]["writes"]
    assert len(writes) == 1
    assert writes[0]["attribution"] == "sole"
    assert writes[0]["record"]["status"] == "current-in-record"


def test_owner_dead_does_not_force_compaction_past_earlier_healthy_writes(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)

    io.pre(state, host="claude", session="s1", call_id="bash-a", tool="Bash",
           repo_root=project, snapshot=True)
    (project / "out" / "a.csv").write_text("alpha\n")
    obs_a = io.post(state, host="claude", session="s1", call_id="bash-a", tool="Bash",
                    repo_root=project, outcome="success", bash_exit=0, bash_cmd="python a.py")
    assert obs_a is not None and obs_a["status"] == "no-known-overlap"

    io.pre(state, host="claude", session="s-dead", call_id="edit-dead", tool="Edit",
           repo_root=project, snapshot=False, owner_pid=dead_pid, owner_start=TOK_1,
           owner_domain=DOMAIN_A)

    io.pre(state, host="claude", session="s2", call_id="bash-b", tool="Bash",
           repo_root=project, snapshot=True)
    (project / "out" / "b.csv").write_text("beta\n")
    obs_b = io.post(state, host="claude", session="s2", call_id="bash-b", tool="Bash",
                    repo_root=project, outcome="success", bash_exit=0, bash_cmd="python b.py")
    assert obs_b is not None and obs_b["status"] == "no-known-overlap"

    idx = li.load(project)
    assert idx.journal_floor == 0


def test_dead_owner_never_expires_bash_background_detached_or_cross_domain_even_if_raw_journal_has_owner(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3 #11 + P1 #3: Seed raw `calls.ndjson` records directly with owner metadata
    so reader-side expiry guards are exercised directly."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)

    jpath = io.journal_path(state)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    raw_records = [
        {"seq": 1, "ev": "pre", "call": "bash-raw", "host": "codex", "session": "s1",
         "tool": "Bash", "background": False, "detached": False, "wall_ns": time.time_ns(),
         "jid": "jid-raw", "owner_pid": dead_pid, "owner_start": TOK_1, "owner_domain": DOMAIN_A},
        {"seq": 2, "ev": "pre", "call": "edit-bg-raw", "host": "claude", "session": "s1",
         "tool": "Edit", "background": True, "detached": False, "wall_ns": time.time_ns(),
         "jid": "jid-raw", "owner_pid": dead_pid, "owner_start": TOK_1, "owner_domain": DOMAIN_A},
        {"seq": 3, "ev": "pre", "call": "edit-det-raw", "host": "claude", "session": "s1",
         "tool": "Edit", "background": False, "detached": True, "wall_ns": time.time_ns(),
         "jid": "jid-raw", "owner_pid": dead_pid, "owner_start": TOK_1, "owner_domain": DOMAIN_A},
        {"seq": 4, "ev": "pre", "call": "edit-other-ns", "host": "claude", "session": "s1",
         "tool": "Edit", "background": False, "detached": False, "wall_ns": time.time_ns(),
         "jid": "jid-raw", "owner_pid": dead_pid, "owner_start": TOK_1, "owner_domain": DOMAIN_B},
        {"seq": 5, "ev": "pre", "call": "edit-overflow", "host": "claude", "session": "s1",
         "tool": "Edit", "background": False, "detached": False, "wall_ns": time.time_ns(),
         "jid": "jid-raw", "owner_pid": 2**50, "owner_start": TOK_1, "owner_domain": DOMAIN_A},
    ]
    jpath.write_text("\n".join(json.dumps(r) for r in raw_records) + "\n", encoding="utf-8")

    _, intervals, expired = io.journal_event(
        state, "pre", "next-call", host="claude", session="s2", tool="Bash",
    )
    assert expired == []
    for host, call in (
        ("codex", "bash-raw"),
        ("claude", "edit-bg-raw"),
        ("claude", "edit-det-raw"),
        ("claude", "edit-other-ns"),
        ("claude", "edit-overflow"),
    ):
        iv = intervals[io.interval_key(host, "s1", call)]
        assert iv.post_seq is None
        assert iv.expired is False


def test_live_owner_keeps_edit_interval_open_and_records_overlap(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _state(project)
    live_pid = os.getpid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", TOK_1))

    io.pre(state, host="claude", session="s1", call_id="edit-live", tool="Edit",
           repo_root=project, snapshot=False, owner_pid=live_pid, owner_start=TOK_1,
           owner_domain=DOMAIN_A)
    io.pre(state, host="claude", session="s2", call_id="bash-concurrent", tool="Bash",
           repo_root=project, snapshot=True)
    (project / "out" / "x.csv").write_text("1\n")
    obs = io.post(state, host="claude", session="s2", call_id="bash-concurrent", tool="Bash",
                  repo_root=project, outcome="success", bash_exit=0)
    assert obs is not None
    assert obs["status"] == "overlap"
    assert [o["call"] for o in obs["overlapping"]] == ["edit-live"]


def test_liveness_probe_cap_same_owner_fast_path_and_rotated_progress(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #8 + P3 #11: cap holds exactly (`== cap`), same-owner fast-path skips
    OS probes, and rotated probe order prevents starvation of owner #17."""
    state = _state(project)
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    probed: list[tuple[int, str, str]] = []
    dead_pids: set[int] = set()

    def fake_dead(pid: int, start: str, domain: str, *, timeout: float = 0.2) -> bool:
        probed.append((pid, start, domain))
        return pid in dead_pids

    monkeypatch.setattr(io, "_owner_process_dead", fake_dead)

    # 1) Same owner as current_owner -> zero OS probes.
    io.journal_event(
        state, "pre", "edit-same", host="claude", session="s1", tool="Edit",
        owner_pid=7777, owner_start=TOK_1, owner_domain=DOMAIN_A,
    )
    io.journal_event(
        state, "pre", "other", host="claude", session="s1", tool="Bash",
        current_owner=(7777, TOK_1, DOMAIN_A),
    )
    assert probed == []

    # 2) More than MAX_LIVENESS_PROBES distinct open Edit owners -> capped at exact cap.
    cap = io.MAX_LIVENESS_PROBES
    for idx in range(cap + 3):
        io.journal_event(
            state, "pre", f"edit-{idx:02d}", host="claude", session="s-many", tool="Edit",
            owner_pid=20_000 + idx, owner_start=TOK_1, owner_domain=DOMAIN_A,
        )
    probed.clear()
    io.journal_event(state, "pre", "probe-trigger", host="claude", session="s2", tool="Bash")
    assert len(probed) == cap

    # 3) Make the LAST owner dead -> rotated order MUST eventually reach and expire it!
    target_pid = 20_000 + cap + 2
    dead_pids.add(target_pid)
    expired_target = False
    for step in range(20):
        _, _, exp = io.journal_event(
            state, "pre", f"rot-{step}", host="claude", session="s2", tool="Bash",
            now_ns=time.time_ns() + step * 5_000_000,
        )
        if any(i.call == f"edit-{cap + 2:02d}" for i in exp):
            expired_target = True
            break
    assert expired_target, "owner #17+ was starved by fixed probe ordering"


def test_owner_dead_publication_retries_durably_after_obs_lock_contention_and_stays_within_budget(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #5 + P2 #6: When the crashed session's observation lock is held during
    owner-dead expiry, publication stays within the shared budget, keeps the open
    marker intact, and publishes durably once the lock is released."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.25)

    for idx in range(3):
        io.pre(
            state, host="claude", session="s-locked", call_id=f"edit-{idx}", tool="Edit",
            repo_root=project, snapshot=False, owner_pid=dead_pid, owner_start=TOK_1,
            owner_domain=DOMAIN_A,
        )

    obs_path = io.observations_path(state, "claude", "s-locked")
    obs_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = obs_path.with_name(obs_path.name + ".lock")
    # Drive io._locked and the shared expiry budget with a simulated clock (as
    # in test_io_observer_calls._Clock) so scheduler pauses never cause
    # _publish_expired to skip the lock or inflate wall-clock wait measurements.
    import contextlib

    class _Clock:
        def __init__(self, *, sleep_limit: float = 1.0) -> None:
            self.slept = 0.0
            self.sleep_limit = sleep_limit
            self._base = time.monotonic()

        def monotonic(self) -> float:
            return self._base + self.slept

        def sleep(self, seconds: float) -> None:
            self.slept += seconds
            if self.slept > self.sleep_limit:
                raise AssertionError(f"waited {self.slept:.2f}s of simulated time")

        def __getattr__(self, name: str):
            return getattr(time, name)

    clock = _Clock(sleep_limit=1.0)
    monkeypatch.setattr(io, "time", clock)

    orig_locked = io._locked
    obs_lock_attempts = 0

    @contextlib.contextmanager
    def _counting_locked(path: Path, *args, **kwargs):
        nonlocal obs_lock_attempts
        if path == obs_path:
            obs_lock_attempts += 1
        with orig_locked(path, *args, **kwargs):
            yield

    monkeypatch.setattr(io, "_locked", _counting_locked)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        _, _, expired = io.journal_event(
            state, "pre", "trigger-contended", host="claude", session="s-other", tool="Bash",
        )
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    assert len(expired) == 3
    # Shared deadline + per-store batching must make ONE wait within the 0.25s budget
    # (never 3 separate waits, and never skipped due to scheduling pauses).
    assert obs_lock_attempts == 1, f"expected 1 batched obs lock attempt, got {obs_lock_attempts}"
    assert 0.25 <= clock.slept < 0.35, f"expected one ~0.25s budgeted wait, slept {clock.slept:.3f}s"
    # Markers MUST still exist because observation publication has not succeeded yet!
    for idx in range(3):
        assert io._open_marker_path(state, "claude", "s-locked", f"edit-{idx}").exists()

    # Now lock is free -> next journal_event retries and publishes all 3 durably and clears markers!
    slept_before_retry = clock.slept
    io.journal_event(state, "pre", "trigger-retry", host="claude", session="s-other", tool="Bash")
    assert clock.slept == slept_before_retry
    records = [json.loads(line) for line in obs_path.read_text().splitlines() if line.strip()]
    assert sorted(r["observation_id"] for r in records) == [
        "claude:edit-0", "claude:edit-1", "claude:edit-2"
    ]
    for idx in range(3):
        assert not io._open_marker_path(state, "claude", "s-locked", f"edit-{idx}").exists()


def test_torn_journal_tail_does_not_swallow_owner_dead_or_codex_expiry(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #9: A torn trailing line without newline in `calls.ndjson` must NOT swallow
    the appended `expire` line for either `owner-dead` or Codex reconciliation."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)

    io.pre(state, host="claude", session="s1", call_id="edit-torn", tool="Edit",
           repo_root=project, snapshot=False, owner_pid=dead_pid, owner_start=TOK_1,
           owner_domain=DOMAIN_A)
    # Append a torn line without trailing newline.
    with io.journal_path(state).open("ab") as handle:
        handle.write(b'{"seq":')

    io.journal_event(state, "pre", "after-torn", host="claude", session="s2", tool="Bash")
    reread = io._intervals(io._journal_records(io.journal_path(state)))
    iv = reread[io.interval_key("claude", "s1", "edit-torn")]
    assert iv.expired is True
    assert iv.end_reason == "owner-dead"
    assert isinstance(iv.post_seq, int)

    # Same check for Codex close_codex_completed with torn tail.
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    tr = _codex_transcript(codex_home, _codex_item_completed("call_torn_codex", turn_id="t1"))
    io.pre(state, host="codex", session=SID, call_id="call_torn_codex", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="t1")
    with io.journal_path(state).open("ab") as handle:
        handle.write(b'{"seq":')

    closed = io.close_codex_completed(
        state, host="codex", session=SID, transcript=str(tr), only_prior_turn="t2"
    )
    assert closed == ["call_torn_codex"]
    reread2 = io._intervals(io._journal_records(io.journal_path(state)))
    iv2 = reread2[io.interval_key("codex", SID, "call_torn_codex")]
    assert iv2.expired is True
    assert iv2.end_reason == "host-completed"
    assert isinstance(iv2.post_seq, int)


# ---------------------------------------------------------------------------
# 3. Codex prior-turn host-completed reconciliation at PreToolUse / PostToolUse
# ---------------------------------------------------------------------------


def test_apply_patch_never_expires_as_owner_dead(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1 (R3): Codex `apply_patch` can delegate file writes to a separate
    sandboxed helper subprocess; host death MUST NOT expire `apply_patch`."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)

    # Even if raw calls.ndjson carries owner metadata on apply_patch, reader guard skips it.
    jpath = io.journal_path(state)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text(
        json.dumps({
            "seq": 1, "ev": "pre", "call": "patch-1", "host": "codex", "session": "s1",
            "tool": "apply_patch", "background": False, "detached": False,
            "wall_ns": time.time_ns(), "jid": "jid-ap",
            "owner_pid": dead_pid, "owner_start": TOK_1, "owner_domain": DOMAIN_A,
        }) + "\n",
        encoding="utf-8",
    )
    _, intervals, expired = io.journal_event(
        state, "pre", "next-bash", host="claude", session="s2", tool="Bash"
    )
    assert expired == []
    assert intervals[io.interval_key("codex", "s1", "patch-1")].post_seq is None


def test_ps_utc_equivalent_day_padding_and_inconsistent_weekday_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #6 (R3): `Tue Dec 1` and `Tue Dec 01` are the same instant (NOT PID reuse);
    calendar-inconsistent weekday (`Fri Dec 1 2026` when Dec 1 2026 is Tuesday) fails closed."""
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(
        io, "_process_info", lambda p, timeout=0.2: (os.getppid(), "S", "claude", "ps-utc:Tue Dec 1 18:38:01 2026")
    )
    assert io._owner_process_dead(os.getpid(), "ps-utc:Tue Dec 01 18:38:01 2026", DOMAIN_A) is False
    assert io._valid_owner_start("ps-utc:Fri Dec 1 18:38:01 2026") is None
    assert io._owner_process_dead(os.getpid(), "ps-utc:Fri Dec 1 18:38:01 2026", DOMAIN_A) is False


def test_turn_end_after_compaction_preserves_pending_owner_dead_marker(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #4 (R3): When compaction discards an `owner-dead` interval while its
    observation append is still pending (obs lock held), `turn_end()` must NOT
    synthesize a `start_unknown` interval or delete the pending marker."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 1)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.2)

    io.pre(
        state, host="claude", session="s-dead", call_id="edit-compact", tool="Edit",
        repo_root=project, snapshot=False, owner_pid=dead_pid, owner_start=TOK_1,
        owner_domain=DOMAIN_A,
    )
    obs_path = io.observations_path(state, "claude", "s-dead")
    obs_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(obs_path.with_name(obs_path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        io.pre(state, host="claude", session="s-other", call_id="bash-c", tool="Bash",
               repo_root=project, snapshot=True)
        # Call turn_end while lock is held and interval is already compacted away!
        io.turn_end(state, host="claude", session="s-dead")
        assert io._open_marker_path(state, "claude", "s-dead", "edit-compact").exists()
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # Unrelated bash-c must NOT suffer synthesized start_unknown overlap!
    (project / "out" / "clean.csv").write_text("1\n")
    obs = io.post(state, host="claude", session="s-other", call_id="bash-c", tool="Bash",
                  repo_root=project, outcome="success", bash_exit=0)
    assert obs is not None and obs["status"] == "no-known-overlap"


def test_late_edit_post_after_compaction_and_missing_stand_in_still_withholds_bytes(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #5 (R3): Even if the `.unresolved` stand-in was swept (>24h) or couldn't
    be written, a late Edit Post after compaction STILL detects the published
    `owner-dead` observation and withholds hashes/`single_path`."""
    state = _state(project)
    dead_pid = _spawn_exited_pid()
    monkeypatch.setattr(io, "_process_domain", lambda: DOMAIN_A)
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 1)

    target = project / "out" / "after_sweep.csv"
    target.write_text("v1\n")
    io.pre(
        state, host="claude", session="s-dead", call_id="edit-swept", tool="Edit",
        repo_root=project, snapshot=False, owner_pid=dead_pid, owner_start=TOK_1,
        owner_domain=DOMAIN_A,
    )
    io.pre(state, host="claude", session="s-good", call_id="bash-v2", tool="Bash",
           repo_root=project, snapshot=True)
    target.write_text("v2\n")
    io.post(state, host="claude", session="s-good", call_id="bash-v2", tool="Bash",
            repo_root=project, outcome="success", bash_exit=0)

    # Remove the `.unresolved` stand-in (simulating 24h sweep or read-only pre dir).
    snap = io.snapshot_path(state, "claude", "s-dead", "edit-swept")
    stand_in = snap.with_name(snap.name[: -len(".snap")] + ".unresolved")
    if stand_in.exists():
        stand_in.unlink()

    late_obs = io.post(
        state, host="claude", session="s-dead", call_id="edit-swept", tool="Edit",
        repo_root=project, edited=[(str(target), "written")], outcome="success", single_path=True,
    )
    assert late_obs is not None
    assert late_obs["reason"] == "own-interval-expired"
    assert late_obs.get("single_path") is not True
    assert late_obs["changes"]["edited"][0]["after"]["sha256"] is None


def test_retry_queue_rotates_before_slicing_so_17th_entry_is_not_starved(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #3 (R3): With 16 locked entries + 1 unlocked entry sorting last,
    rotation BEFORE slicing ensures the unlocked entry gets published."""
    state = _state(project)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.2)
    for idx in range(io.MAX_EXPIRE_PER_CALL):
        rec = {
            "kind": "observation", "version": 2, "observation_id": f"claude:lk-{idx}",
            "host": "claude", "host_session_id": "s-locked", "tool": "Edit",
            "status": "unavailable", "reason": "call-unresolved", "changes": None,
            "journal": {"id": "j1", "pre_seq": 1, "post_seq": 2, "expired": True, "end_reason": "owner-dead"},
            "repo_root": None,
        }
        io._write_pending_owner_dead(state, host="claude", session="s-locked", call=f"lk-{idx}", record=rec)
    last_locked = max(
        io._pending_owner_dead_path(state, "claude", "s-locked", f"lk-{idx}").name
        for idx in range(io.MAX_EXPIRE_PER_CALL)
    )
    free_call = next(
        f"free-{k}" for k in range(2000)
        if io._pending_owner_dead_path(state, "claude", "s-free", f"free-{k}").name > last_locked
    )
    io._write_pending_owner_dead(
        state, host="claude", session="s-free", call=free_call,
        record={
            "kind": "observation", "version": 2, "observation_id": f"claude:{free_call}",
            "host": "claude", "host_session_id": "s-free", "tool": "Edit",
            "status": "unavailable", "reason": "call-unresolved", "changes": None,
            "journal": {"id": "j1", "pre_seq": 3, "post_seq": 4, "expired": True, "end_reason": "owner-dead"},
            "repo_root": None,
        },
    )
    obs_locked = io.observations_path(state, "claude", "s-locked")
    obs_free = io.observations_path(state, "claude", "s-free")
    obs_locked.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(obs_locked.with_name(obs_locked.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        for step in range(25):
            # Advance rotation offset deterministically across calls.
            monkeypatch.setattr(time, "time_ns", lambda s=step: (s + 1) * 1_000_000)
            io._retry_pending_owner_dead(state)
            if obs_free.exists():
                break
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    assert obs_free.exists(), "17th pending entry was starved by pre-rotation slicing"


def test_replayed_same_call_id_pre_and_post_cannot_close_newer_turn(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #2 (R3): Replaying Pre for the SAME `T1/a` call ID and then delivering
    its Post must NOT expire newer `T2/b` even though `a`'s latest Pre seq > `b`."""
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    state = _state(project)
    tr = _codex_transcript(codex_home, _codex_item_completed("b", turn_id="T2"))

    io.pre(state, host="codex", session=SID, call_id="a", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T1")
    io.pre(state, host="codex", session=SID, call_id="b", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")
    # Replay Pre for the SAME call ID `a` under `T1`, then deliver `a`'s Post.
    io.pre(state, host="codex", session=SID, call_id="a", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T1")
    io.post(state, host="codex", session=SID, call_id="a", tool="Bash",
            repo_root=project, outcome="success", bash_exit=0,
            transcript=str(tr), turn_id="T1")

    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "b")].post_seq is None


def test_codex_prior_turn_completed_call_closes_at_next_turn_pretooluse(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    state = _state(project)
    transcript = _codex_transcript(
        codex_home, _codex_item_completed("call_turn1", turn_id="turn-1")
    )

    pre_turn1 = {
        "session_id": SID,
        "turn_id": "turn-1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "call_turn1",
        "cwd": str(project),
        "transcript_path": str(transcript),
        "tool_input": {"command": "python step1.py"},
    }
    assert io.hook(state, project, "codex", json.dumps(pre_turn1)) == 0
    assert io._open_marker_path(state, "codex", SID, "call_turn1").exists()

    pre_turn2 = {
        "session_id": SID,
        "turn_id": "turn-2",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "call_turn2",
        "cwd": str(project),
        "transcript_path": str(transcript),
        "tool_input": {"command": "python step2.py"},
    }
    assert io.hook(state, project, "codex", json.dumps(pre_turn2)) == 0
    assert not io._open_marker_path(state, "codex", SID, "call_turn1").exists()

    (project / "out" / "turn2.csv").write_text("ok\n")
    obs = io.post(
        state,
        host="codex",
        session=SID,
        call_id="call_turn2",
        tool="Bash",
        repo_root=project,
        outcome="success",
        bash_exit=0,
        bash_cmd="python step2.py",
        transcript=str(transcript),
        turn_id="turn-2",
    )
    assert obs is not None
    assert obs["status"] == "no-known-overlap"
    assert obs["overlapping"] == []

    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    iv1 = intervals[io.interval_key("codex", SID, "call_turn1")]
    iv2 = intervals[io.interval_key("codex", SID, "call_turn2")]
    assert iv1.expired is True
    assert iv1.end_reason == "host-completed"
    assert isinstance(iv1.post_seq, int) and iv1.post_seq < iv2.pre_seq


def test_delayed_codex_prior_turn_post_cannot_close_newer_turn_call(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #4: A delayed T1 Post MUST NOT close a newer T2 command even if T2's
    `item_completed` is already in the rollout transcript."""
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    state = _state(project)
    transcript = _codex_transcript(
        codex_home,
        _codex_item_completed("call_b_t2", turn_id="T2"),
    )

    io.pre(state, host="codex", session=SID, call_id="call_a_t1", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T1")
    io.pre(state, host="codex", session=SID, call_id="call_b_t2", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")

    # Delayed Post for T1 arrives while T2's real Post is still pending.
    io.post(state, host="codex", session=SID, call_id="call_a_t1", tool="Bash",
            repo_root=project, outcome="success", bash_exit=0,
            transcript=str(transcript), turn_id="T1")

    # T2 must STILL be open so its own real Post lands cleanly (not own-interval-expired!).
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_b_t2")].post_seq is None

    (project / "out" / "b.csv").write_text("ok\n")
    obs_b = io.post(state, host="codex", session=SID, call_id="call_b_t2", tool="Bash",
                    repo_root=project, outcome="success", bash_exit=0,
                    transcript=str(transcript), turn_id="T2")
    assert obs_b is not None
    assert obs_b["reason"] != "own-interval-expired"
    assert obs_b["status"] != "unavailable"


def test_codex_mismatched_payload_turn_id_fails_closed(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 #4: If `item_completed` carries a `payload.turn_id` that disagrees with
    the interval's recorded `turn_id`, mid-turn reconciliation fails closed."""
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    state = _state(project)
    transcript = _codex_transcript(
        codex_home,
        _codex_item_completed("call_mismatch", turn_id="turn-OTHER"),
    )
    io.pre(state, host="codex", session=SID, call_id="call_mismatch", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="turn-1")

    closed = io.close_codex_completed(
        state, host="codex", session=SID, transcript=str(transcript), only_prior_turn="turn-2"
    )
    assert closed == []


def test_codex_same_turn_and_unturned_and_host_task_calls_are_not_closed_mid_turn(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    state = _state(project)
    transcript = _codex_transcript(
        codex_home,
        _codex_item_completed("call_same_turn", turn_id="turn-2"),
        _codex_item_completed("call_no_turn", turn_id="turn-1"),
        _codex_item_completed("call_detached_t1", turn_id="turn-1"),
        _codex_item_completed("call_host_task_t1", turn_id="turn-1"),
    )

    io.hook(state, project, "codex", json.dumps({
        "session_id": SID, "turn_id": "turn-1", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_detached_t1", "cwd": str(project),
        "transcript_path": str(transcript),
        "tool_input": {"command": "nohup python daemon.py >/dev/null 2>&1 &"},
    }))
    io.pre(state, host="codex", session=SID, call_id="call_host_task_t1", tool="Bash",
           repo_root=project, snapshot=True, background=True, detached=True,
           command_checked=True, turn_id="turn-1")
    io.post(state, host="codex", session=SID, call_id="call_host_task_t1", tool="Bash",
            repo_root=project, background=True, task_id="host-task-1",
            bash_cmd="python daemon.py &")
    io.pre(state, host="codex", session=SID, call_id="call_no_turn", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True)
    io.hook(state, project, "codex", json.dumps({
        "session_id": SID, "turn_id": "turn-2", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_same_turn", "cwd": str(project),
        "transcript_path": str(transcript), "tool_input": {"command": "python long_step.py"},
    }))
    io.hook(state, project, "codex", json.dumps({
        "session_id": SID, "turn_id": "turn-2", "hook_event_name": "PreToolUse",
        "tool_name": "Bash", "tool_use_id": "call_probe_t2", "cwd": str(project),
        "transcript_path": str(transcript), "tool_input": {"command": "echo hi"},
    }))

    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    for cid in ("call_same_turn", "call_no_turn", "call_host_task_t1"):
        assert intervals[io.interval_key("codex", SID, cid)].post_seq is None
    # Untracked (`task=None`) prior-turn detached call closes on item_completed so it never poisons 24h overlap!
    assert intervals[io.interval_key("codex", SID, "call_detached_t1")].end_reason == "host-completed"


def test_codex_data_tracker_hook_passes_transcript_and_turn_id_and_handles_nul_and_dash(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end hook test + P2 #10:
    1. Valid `turn_id` reconciles prior-turn completed call cleanly.
    2. Embedded NUL (`"T\\u0000X"`) is rejected before Bash strips the NUL (never
       closes a same-turn call!).
    3. Leading-dash `turn_id` (`"-invalid"`) never breaks argparse / current Post."""
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    state = _state(project)
    transcript = _codex_transcript(
        codex_home,
        _codex_item_completed("call_t1", turn_id="turn-1"),
        _codex_item_completed("call_same_t2", turn_id="T2"),
    )

    # 1. Valid turn-2 Post closes turn-1 completed call.
    io.pre(state, host="codex", session=SID, call_id="call_t1", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="turn-1")
    io.pre(state, host="codex", session=SID, call_id="call_t2", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="turn-2")
    env = {**os.environ, "CODEX_HOME": str(codex_home), "MYCELIUM_HOOK_HOST": "codex"}
    res = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-data-tracker.sh")],
        input=json.dumps({
            "session_id": SID, "turn_id": "turn-2", "hook_event_name": "PostToolUse",
            "tool_name": "Bash", "tool_use_id": "call_t2", "cwd": str(project),
            "transcript_path": str(transcript),
            "tool_input": {"command": "echo done"}, "tool_response": "done\n",
        }),
        text=True, capture_output=True, env=env, timeout=15, check=False,
    )
    assert res.returncode == 0, res.stderr
    intervals = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals[io.interval_key("codex", SID, "call_t1")].end_reason == "host-completed"

    # 2. Embedded NUL in turn_id (`"T\0X"`) must NOT expire `call_same_t2` (turn_id="T2").
    io.pre(state, host="codex", session=SID, call_id="call_same_t2", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")
    io.pre(state, host="codex", session=SID, call_id="call_nul_post", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")
    res_nul = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-data-tracker.sh")],
        input=json.dumps({
            "session_id": SID, "turn_id": "T\0X", "hook_event_name": "PostToolUse",
            "tool_name": "Bash", "tool_use_id": "call_nul_post", "cwd": str(project),
            "transcript_path": str(transcript),
            "tool_input": {"command": "echo done"}, "tool_response": "done\n",
        }),
        text=True, capture_output=True, env=env, timeout=15, check=False,
    )
    assert res_nul.returncode == 0, res_nul.stderr
    intervals2 = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals2[io.interval_key("codex", SID, "call_same_t2")].post_seq is None
    assert intervals2[io.interval_key("codex", SID, "call_nul_post")].post_seq is not None

    # 3. Leading-dash turn_id (`"-invalid"`) must NOT break argparse / current Post.
    io.pre(state, host="codex", session=SID, call_id="call_dash_post", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="-invalid")
    res_dash = subprocess.run(
        ["bash", str(HOOKS_DIR / "mycelium-data-tracker.sh")],
        input=json.dumps({
            "session_id": SID, "turn_id": "-invalid", "hook_event_name": "PostToolUse",
            "tool_name": "Bash", "tool_use_id": "call_dash_post", "cwd": str(project),
            "transcript_path": str(transcript),
            "tool_input": {"command": "echo dash"}, "tool_response": "dash\n",
        }),
        text=True, capture_output=True, env=env, timeout=15, check=False,
    )
    assert res_dash.returncode == 0, res_dash.stderr
    intervals3 = io._intervals(io._journal_records(io.journal_path(state)))
    assert intervals3[io.interval_key("codex", SID, "call_dash_post")].post_seq is not None


def test_replayed_codex_post_after_compaction_cannot_close_newer_unterminated_turn(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 P2-1: when journal compaction advanced `floor > 0`, a replayed
    prior-turn Pre+Post repopulating `cur_seqs` MUST NOT close a newer
    unterminated turn's open call."""
    codex_home = tmp_path / "codex_home"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 2)

    state = _state(project)
    transcript = _codex_transcript(
        codex_home,
        _codex_item_completed("b", turn_id="T2"),
    )

    io.pre(state, host="codex", session=SID, call_id="a", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T1")
    io.post(state, host="codex", session=SID, call_id="a", tool="Bash",
            repo_root=project, outcome="success", bash_cmd="echo a",
            transcript=str(transcript), turn_id="T1")

    # Open T2/b (triggers compaction, advancing floor > 0 and dropping T1/a).
    io.pre(state, host="codex", session=SID, call_id="b", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T2")

    # Replay T1/a Pre + Post while T2 has NO task_complete/turn_aborted.
    io.pre(state, host="codex", session=SID, call_id="a", tool="Bash",
           repo_root=project, snapshot=True, command_checked=True, turn_id="T1")
    io.post(state, host="codex", session=SID, call_id="a", tool="Bash",
            repo_root=project, outcome="success", bash_cmd="echo a",
            transcript=str(transcript), turn_id="T1")

    # Genuine T2/b Post must NOT be expired.
    obs_b = io.post(state, host="codex", session=SID, call_id="b", tool="Bash",
                    repo_root=project, outcome="success", bash_cmd="echo b",
                    transcript=str(transcript), turn_id="T2")
    assert obs_b["reason"] != "own-interval-expired", obs_b
    assert obs_b["status"] != "unavailable", obs_b


def test_pending_owner_dead_withholds_late_edit_bytes_and_preserves_unpublished_stand_in_during_sweep(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 P2-2:
    1. `sweep_stale_snapshots` (> 24h) MUST preserve an unpublished `owner-dead`
       `.unresolved` stand-in instead of unlinking it.
    2. Even if `.unresolved` is absent while a matching pending `owner-dead`
       record exists and obs retries fail, a late Edit Post MUST still withhold
       replacement bytes (`sha256 is None`, `single_path` absent/False,
       `reason == 'own-interval-expired'`)."""
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 1)
    dead_pid = _spawn_exited_pid()
    domain = io._process_domain()
    assert domain is not None
    state = _state(project)
    target = project / "out" / "f.csv"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("v1\n", encoding="utf-8")

    io.pre(state, host="claude", session="s-dead", call_id="edit_p", tool="Edit",
           repo_root=project, snapshot=False,
           owner_pid=dead_pid, owner_start="ps-utc:Thu Dec 17 00:00:01 2026",
           owner_domain=domain)

    # Hold s-dead's observation lock while triggering owner-dead expiry + compaction.
    obs_dead = io.observations_path(state, "claude", "s-dead")
    obs_dead.parent.mkdir(parents=True, exist_ok=True)
    lock_dead = obs_dead.with_name(obs_dead.name + ".lock")
    lock_fd = os.open(lock_dead, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        io.pre(state, host="codex", session=SID, call_id="b1", tool="Bash",
               repo_root=project, snapshot=True)
        io.post(state, host="codex", session=SID, call_id="b1", tool="Bash",
                repo_root=project, outcome="success", bash_cmd="echo ok")

        snap = io.snapshot_path(state, "claude", "s-dead", "edit_p")
        stand_in = snap.with_name(snap.name[: -len(".snap")] + ".unresolved")
        pending = io._pending_owner_dead_path(state, "claude", "s-dead", "edit_p")
        assert stand_in.is_file()
        assert pending.is_file()

        # 1. Backdate `.unresolved` past 24h and sweep while obs lock is held -> MUST survive!
        old_t = time.time() - io.SNAPSHOT_MAX_AGE_SECONDS - 120
        os.utime(stand_in, (old_t, old_t))
        io.sweep_stale_snapshots(state)
        assert stand_in.is_file(), "unpublished owner-dead stand-in was swept before publication"
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # 2. Even if stand-in is removed while pending record still exists and retry
    #    is skipped (e.g. lock contention during retry, then released for append),
    #    late Edit Post MUST still detect pending record and withhold replacement bytes!
    stand_in.unlink()
    target.write_text("v2-replaced\n", encoding="utf-8")
    monkeypatch.setattr(io, "_retry_pending_owner_dead", lambda *a, **kw: 0)
    obs = io.post(
        state, host="claude", session="s-dead", call_id="edit_p", tool="Edit",
        repo_root=project, edited=[(str(target), "written")], outcome="success", single_path=True,
    )
    assert obs.get("single_path") is not True, obs
    assert obs["reason"] == "own-interval-expired", obs
    assert obs["changes"]["edited"][0]["after"]["sha256"] is None, obs


def test_pre_writes_open_marker_before_owner_detection_probe(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 P2-3: `pre()` MUST write the lock-free open-call marker BEFORE
    calling `_resolve_owner`, so a hook alarm during `ps`/`sysctl` still leaves
    overlap visibility."""
    state = _state(project)
    marker = io._open_marker_path(state, "claude", "s-alarm", "edit_alarm")

    def _alarm_during_owner_probe(**kwargs):
        assert marker.is_file(), "open marker must exist before owner probe starts"
        raise SystemExit(124)

    monkeypatch.setattr(io, "_resolve_owner", _alarm_during_owner_probe)
    with pytest.raises(SystemExit):
        io.pre(state, host="claude", session="s-alarm", call_id="edit_alarm",
               tool="Edit", repo_root=project, snapshot=False)
    assert marker.is_file()


def test_pending_owner_dead_cleanup_never_unlinks_through_symlinked_pending_dir(
    project: Path, tmp_path: Path,
) -> None:
    """Round 4 P2-4: replacing `io/pending-owner-dead` with a symlink MUST NEVER
    let successful owner-dead publication unlink a file inside the symlink target."""
    dead_pid = _spawn_exited_pid()
    domain = io._process_domain()
    assert domain is not None
    state = _state(project)

    io.pre(state, host="claude", session="s-sym", call_id="edit_sym", tool="Edit",
           repo_root=project, snapshot=False,
           owner_pid=dead_pid, owner_start="ps-utc:Thu Dec 17 00:00:01 2026",
           owner_domain=domain)

    pending_dir = io._pending_owner_dead_dir(state)
    pending_file = io._pending_owner_dead_path(state, "claude", "s-sym", "edit_sym")
    ext_dir = tmp_path / "external_queue"
    ext_dir.mkdir()
    decoy = ext_dir / pending_file.name
    decoy.write_text('{"keep": true}\n', encoding="utf-8")
    pending_dir.parent.mkdir(parents=True, exist_ok=True)
    pending_dir.symlink_to(ext_dir)

    # Trigger owner-dead expiry + successful observation publication.
    io.pre(state, host="codex", session=SID, call_id="b_trigger", tool="Bash",
           repo_root=project, snapshot=True)
    assert decoy.is_file(), "cleanup unlinked a file through symlinked pending-owner-dead dir!"
