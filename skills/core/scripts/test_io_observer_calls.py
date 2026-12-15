"""Observed I/O end to end: one Pre and one Post around a real file change."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import io_observer as io  # noqa: E402

pytestmark = pytest.mark.platform


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "data" / "raw").mkdir(parents=True)
    (root / "data" / "raw" / "a.csv").write_text("a\n1\n")
    (root / "analysis").mkdir()
    (root / "analysis" / "fit.py").write_text("print(1)\n")
    return root


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return state


def _call(state: Path, root: Path, call: str, action, *, background_pre: bool = False,
          **post_kw):
    io.pre(state, host="claude", session="s1", call_id=call, tool="Bash",
           repo_root=root, snapshot=True, background=background_pre)
    action()
    return io.post(state, host="claude", session="s1", call_id=call, tool="Bash",
                   repo_root=root, **post_kw)


class _Clock:
    """Stands in for the observer's ``time`` module. ``time_ns`` is a wall
    clock the test pins; ``monotonic`` advances only through ``sleep``, so a
    wait is measured in simulated time, not in how loaded the machine is."""

    def __init__(self, now_ns: int | None = None, *, sleep_limit: float = 60.0) -> None:
        self.now_ns = now_ns
        self.slept = 0.0
        self.sleep_limit = sleep_limit
        self._base = time.monotonic()

    def time_ns(self) -> int:
        return time.time_ns() if self.now_ns is None else self.now_ns

    def monotonic(self) -> float:
        return self._base + self.slept

    def sleep(self, seconds: float) -> None:
        self.slept += seconds
        if self.slept > self.sleep_limit:
            raise AssertionError(f"waited {self.slept:.2f}s of simulated time")

    def __getattr__(self, name: str):
        return getattr(time, name)


def _paths(entries: list[dict]) -> list[str]:
    return [e["path"] for e in entries]


def _age(path: Path, seconds: float = 120) -> None:
    """Make a file look settled (written well before the call)."""
    old = time.time() - seconds
    os.utime(path, (old, old))
    time.sleep(0.03)  # let ctime (set by utime) leave the racy window


def test_output_written_by_the_call_is_observed_with_hashes(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    obs = _call(state, root, "c1", lambda: (root / "out.csv").write_text("x\n"),
                outcome="success", bash_exit=0, bash_cmd="awk 1 data/raw/a.csv > out.csv")
    assert obs["status"] == "no-known-overlap"
    (created,) = obs["changes"]["created"]
    assert created["path"] == "out.csv"
    assert created["before"] is None
    assert created["after"]["sha256"] and created["after"]["size_bytes"] == 2
    assert obs["changes"]["counts"] == {"created": 1, "modified": 0, "deleted": 0}
    stored = io._read_lines(io.observations_path(state, "claude", "s1"))
    assert [r["observation_id"] for r in stored] == ["claude:c1"]
    assert not io.snapshot_path(state, "claude", "s1", "c1").exists()


def test_edit_between_calls_is_not_attributed_to_the_next_call(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    _call(state, root, "c1", lambda: None)
    (root / "analysis" / "fit.py").write_text("print(2)\n")  # an Edit tool, between calls
    obs = _call(state, root, "c2", lambda: (root / "out.csv").write_text("y"))
    assert _paths(obs["changes"]["created"]) == ["out.csv"]
    assert obs["changes"]["modified"] == []


def test_modified_file_before_hash_is_cached_content_or_not_captured(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    target = root / "data" / "raw" / "a.csv"
    _age(target)
    cache: dict[str, str] = {}
    first, _ = io.stable_hash(target, None, deadline=time.monotonic() + 9, cache={},
                              new_cache=cache)
    io.flush_cache(state, cache)
    obs = _call(state, root, "c1", lambda: target.write_text("v2 longer\n"))
    (entry,) = obs["changes"]["modified"]
    before = dict(entry["before"])
    assert set(before.pop("identity")) == {"dev", "ino", "size", "mtime_ns", "ctime_ns"}
    assert before == {"sha256": first.sha256, "size_bytes": 4, "hash_status": "cached",
                      "hash_origin": "observed"}
    assert entry["after"]["sha256"] != first.sha256


def test_modified_file_without_cache_says_not_captured(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    target = root / "data" / "raw" / "a.csv"
    obs = _call(state, root, "c1", lambda: target.write_text("v2 longer\n"))
    (entry,) = obs["changes"]["modified"]
    assert entry["before"]["sha256"] is None
    assert entry["before"]["hash_status"] == "not-captured"


def test_chmod_only_change_is_metadata_not_modification(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    target = root / "analysis" / "fit.py"
    _age(target)
    cache: dict[str, str] = {}
    io.stable_hash(target, None, deadline=time.monotonic() + 9, cache={}, new_cache=cache)
    io.flush_cache(state, cache)
    obs = _call(state, root, "c1", lambda: os.chmod(target, 0o755))
    assert obs["changes"]["modified"] == []
    assert obs["changes"]["metadata_only"] == ["analysis/fit.py"]


def test_rename_is_a_candidate_and_both_sides_are_listed(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    src = root / "data" / "raw" / "a.csv"
    obs = _call(state, root, "c1", lambda: os.rename(src, root / "data" / "b.csv"))
    assert obs["changes"]["rename_candidates"] == [
        {"from": "data/raw/a.csv", "to": "data/b.csv"}
    ]
    assert _paths(obs["changes"]["deleted"]) == ["data/raw/a.csv"]
    assert _paths(obs["changes"]["created"]) == ["data/b.csv"]


def test_unchanged_settled_input_is_proven_pre_run(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    src = root / "data" / "raw" / "a.csv"
    _age(src)
    obs = _call(state, root, "c1", lambda: (root / "o.csv").write_text("z"),
                inputs=[str(src)])
    (proof,) = obs["input_proofs"]
    assert proof["pre_run_proven"] is True
    assert proof["sha256"]


def test_input_rewritten_during_the_call_is_not_proven(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    src = root / "data" / "raw" / "a.csv"
    _age(src)
    obs = _call(state, root, "c1", lambda: src.write_text("rewritten\n"), inputs=[str(src)])
    (proof,) = obs["input_proofs"]
    assert proof["pre_run_proven"] is False
    assert proof["reason"] == "changed-during-call"


def test_input_written_just_before_pre_is_racy_not_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    src = root / "data" / "raw" / "fresh.csv"
    src.write_text("just now\n")
    written = os.lstat(src)
    # Pre's snapshot is taken 9 ms after the write: inside the 10 ms racy
    # window, not at its edge, so a shrunken window fails. A real clock read
    # on a loaded machine can already be past the window, so the observer's
    # wall clock is pinned.
    monkeypatch.setattr(
        io, "time", _Clock(max(written.st_mtime_ns, written.st_ctime_ns) + 9_000_000))
    obs = _call(state, root, "c1", lambda: None, inputs=[str(src)])
    (proof,) = obs["input_proofs"]
    assert proof["pre_run_proven"] is False
    assert proof["reason"] == "racy-timestamp"


def test_input_outside_the_repository_is_outside_scope(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    outside = tmp_path / "ext.csv"
    outside.write_text("e")
    obs = _call(state, root, "c1", lambda: None, inputs=[str(outside)])
    assert obs["input_proofs"][0]["reason"] == "outside-scope"


def test_input_under_symlinked_data_directory_is_not_proven(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    vol = tmp_path / "vol"
    vol.mkdir()
    (vol / "x.bam").write_text("b")
    os.symlink(vol, root / "data" / "linked")
    obs = _call(state, root, "c1", lambda: None,
                inputs=[str(root / "data" / "linked" / "x.bam")])
    # Reached through a symlinked directory: never proven.
    assert obs["input_proofs"][0]["reason"] == "symlinked-path"
    assert {"path": "data/linked", "why": "symlink", "target": str(vol)} in obs["scope"]["unwatched"]


def test_missing_pre_snapshot_is_unavailable_not_empty(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    obs = io.post(state, host="claude", session="s1", call_id="nopre", tool="Bash",
                  repo_root=root)
    assert obs["status"] == "unavailable"
    assert obs["reason"] == "no-pre-snapshot"
    assert obs["changes"] is None


def test_overlapping_edit_marks_the_observation(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    io.pre(state, host="claude", session="s1", call_id="A", tool="Bash", repo_root=root,
           snapshot=True)
    io.pre(state, host="claude", session="s1", call_id="E", tool="Edit")
    (root / "out.csv").write_text("x")
    io.post(state, host="claude", session="s1", call_id="E", tool="Edit")
    obs = io.post(state, host="claude", session="s1", call_id="A", tool="Bash", repo_root=root)
    assert obs["status"] == "overlap"
    assert [o["call"] for o in obs["overlapping"]] == ["E"]


def test_edit_tool_post_returns_no_observation(tmp_path: Path) -> None:
    state = _state(tmp_path)
    io.pre(state, host="claude", session="s1", call_id="E", tool="Edit")
    assert io.post(state, host="claude", session="s1", call_id="E", tool="Edit") is None


def test_background_call_is_marked_background(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    obs = _call(state, root, "bg", lambda: None, background_pre=True)
    assert obs["status"] == "background"


def test_huge_change_set_is_capped_with_exact_counts(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)

    def install() -> None:
        (root / "site").mkdir()
        for index in range(30):
            (root / "site" / f"m{index}.py").write_text("x")

    obs = _call(state, root, "c1", install, change_cap=10)
    assert obs["changes"]["capped"] is True
    assert obs["changes"]["counts"]["created"] == 30
    assert len(obs["changes"]["created"]) == 10
    assert obs["changes"]["top_level"] == {"site": 30}


def test_journal_lock_timeout_is_recorded_not_waited_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    io.pre(state, host="claude", session="s1", call_id="c1", tool="Bash", repo_root=root,
           snapshot=True)
    monkeypatch.setattr(io, "LOCK_WAIT_SECONDS", 0.05)
    # Simulated time: the observer's sleeps advance its monotonic clock, so
    # the wait is measured exactly and a wait that never gives up fails at
    # the sleep limit instead of hanging.
    clock = _Clock(sleep_limit=5.0)
    monkeypatch.setattr(io, "time", clock)
    with open(f"{io.journal_path(state)}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        obs = io.post(state, host="claude", session="s1", call_id="c1", tool="Bash",
                      repo_root=root)
    # Gave up once the configured 0.05 s had passed (plus one 5 ms poll),
    # not after the 2 s default or never.
    assert 0.05 <= clock.slept <= 0.05 + 0.01
    assert obs["status"] == "unavailable" and obs["reason"] == "lock-timeout"


def test_stale_snapshot_becomes_a_recorded_gap(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    io.pre(state, host="codex", session="old", call_id="lost", tool="Bash", repo_root=root,
           snapshot=True)
    snap = io.snapshot_path(state, "codex", "old", "lost")
    ancient = time.time() - io.SNAPSHOT_MAX_AGE_SECONDS - 10
    os.utime(snap, (ancient, ancient))
    _call(state, root, "c1", lambda: None)
    assert not snap.exists()
    (gap,) = io._read_lines(io.observations_path(state, "codex", "old"))
    assert gap["observation_id"] == "codex:lost"
    assert gap["reason"] == "call-unresolved"


FIXTURE = json.loads(
    (Path(__file__).resolve().parent / "testdata" / "claude-2.1.325-tool-hooks.json").read_text()
)


def _hook(state: Path, root: Path, payload: dict) -> None:
    assert io.hook(state, root, "claude", json.dumps(payload)) == 0


def test_hook_pre_from_real_claude_payload_snapshots_bash(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    payload = dict(FIXTURE["bash_pre"])
    _hook(state, root, payload)
    snap = io.snapshot_path(state, "claude", payload["session_id"], payload["tool_use_id"])
    assert snap.exists()
    (record,) = io._journal_records(io.journal_path(state))
    assert record["ev"] == "pre" and record["tool"] == "Bash" and not record["background"]


def test_hook_pre_for_write_journals_without_snapshot(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    payload = dict(FIXTURE["write_pre"])
    _hook(state, root, payload)
    assert not (state / "io" / "pre").exists()
    (record,) = io._journal_records(io.journal_path(state))
    assert record["tool"] == "Write"


def test_hook_background_payload_opens_a_background_interval(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    pre = dict(FIXTURE["bash_pre"])
    pre["tool_input"] = dict(FIXTURE["bash_post_background"]["tool_input"])
    pre["tool_use_id"] = FIXTURE["bash_post_background"]["tool_use_id"]
    _hook(state, root, pre)
    (record,) = io._journal_records(io.journal_path(state))
    assert record["background"] is True


@pytest.mark.parametrize(
    "session",
    [None, 7, True, {"a": 1}, ["x"], ".", "..", "a/b", "", "x" * 201],
)
def test_hook_refuses_invalid_session_identity(tmp_path: Path, session) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    payload = dict(FIXTURE["bash_pre"])
    if session is None:
        payload.pop("session_id")
    else:
        payload["session_id"] = session
    _hook(state, root, payload)
    assert not (state / "io").exists()


@pytest.mark.parametrize("raw", ["not json", "[]", "null", '{"tool_name": "Bash"}'])
def test_hook_ignores_malformed_payloads(tmp_path: Path, raw: str) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    assert io.hook(state, root, "claude", raw) == 0
    assert not (state / "io").exists()


def test_hook_ignores_other_tools(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    payload = dict(FIXTURE["bash_pre"], tool_name="Read")
    _hook(state, root, payload)
    assert not (state / "io").exists()


@pytest.mark.parametrize(
    "command",
    [
        "python train.py &",
        "nohup python train.py > log 2>&1",
        "cd analysis && nohup Rscript fit.R",
        "sbatch job.sh",
        "FOO=1 setsid ./run.sh",
        "tmux new -d -s x 'python a.py'",
        "python a.py & python b.py",
    ],
)
def test_background_detector_positives(command: str) -> None:
    assert io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        "python a.py && python b.py",
        "python a.py > out.log 2>&1",
        "echo 'nohup is a word' > notes.txt",
        'grep "a & b" data.csv',
        "ls data # run with & later",
        "cat file &> both.log",
        "echo sbatchless",
        "python a.py >&2",
    ],
)
def test_background_detector_negatives(command: str) -> None:
    assert not io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        # Live run: a script written through a heredoc held pandas' `&`, the
        # synchronous `cat` was journaled as detached, and it never closed.
        "cat > script.py <<'EOF'\nm = (a == 1) & (b == 2)\nEOF",
        "cat > script.py <<'EOF'\nm = (a == 1) & (b == 2)\nEOF\ngrep -n m script.py",
        "cat <<'EOF'\nnohup foo &\nEOF",
        "cat <<EOF\nsbatch job.sh\nEOF",
        "cat <<-EOF\n\tpython a.py &\n\tEOF",
        'cat <<"EOF"\na & b\nEOF',
        "mkdir -p out && cat > out/s.py <<'EOF'\nm = a & b\nEOF",
        "cd \"my dir\" && cat > 's.py' <<'EOF'\nm = a & b\nEOF",
        "cat >> notes.md <<EOF\nR & D\nEOF\nls",
        "python - <<'EOF' && python run.py\n(a & b)\nEOF",
    ],
)
def test_background_detector_ignores_heredoc_bodies(command: str) -> None:
    assert not io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF' &\nhello\nEOF",
        "python - <<'EOF' && python run.py &\n(a & b)\nEOF",
        "cat <<'EOF'\n(a & b)\nEOF\nnohup python train.py",
        "cat > s.py <<'EOF'\nx = 1\nEOF\npython s.py &",
        # A heredoc that never closes: nothing says where the body ends (or
        # that `<<` opened one at all), so every line still counts as shell.
        "cat <<'EOF'\nnohup python train.py &",
        "n=$((1<<4))\nnohup python train.py",
        "cat <<-EOF\n  python a.py &\n  EOF",  # spaces do not close `<<-`
        # A quoted `<<` opens nothing.
        "echo 'cat <<EOF'\npython a.py &\necho EOF",
        "cat <<< 'text' &",
    ],
)
def test_background_detector_reads_shell_text_around_heredocs(command: str) -> None:
    assert io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        # Review round 1: each of these really starts a job in bash.
        # A continued opener line: the next line is shell text, not body.
        "python3 -u - <<'PY' \\\n  >/dev/null 2>&1 &\nimport time\nPY",
        "cat <<EOF > /dev/null && \\\nsleep 1 &\nbody\nEOF",
        "cat <<'EOF' > /dev/null && \\\n  nohup echo X\nbody\nEOF",
        # A quote still open at the end of the opener line does the same.
        "cat <<EOF 'a\nb' &\nbody\nEOF",
        # An unquoted delimiter: the shell expands the body.
        "cat <<EOF\nPID=$(sleep 10 </dev/null >/dev/null 2>&1 & echo $!)\nEOF",
        "cat <<EOF\n`nohup sleep 10 >/dev/null`\nEOF",
        # A heredoc read by a shell is shell text.
        "bash <<'EOF'\nnohup python train.py > log &\nEOF",
        "bash -s <<'EOF'\npython train.py &\nEOF",
        "ssh node1 <<'EOF'\nnohup python train.py &\nEOF",
        "sudo -u me sh <<'EOF'\nsleep 100 &\nEOF",
        "env X=1 zsh <<'EOF'\nsleep 100 &\nEOF",
        "some-unknown-tool <<'EOF'\nsleep 100 &\nEOF",
        # Arithmetic `<<` is no heredoc, even when its operand later
        # appears as a whole line.
        "mask=$((1<<2))\nsleep 10 &\ncat <<'EOF'\n1\n2\n3\nEOF",
        "n=$((1<<4))\nsleep 1 &\ncat <<4\nx\n4",
        "(( n = 1<<2 ))\nsleep 1 &\ncat <<2\nx\n2",
        # bash closes a heredoc inside `$(` at `EOF)`.
        "x=$(cat <<EOF\na\nEOF)\nsleep 1 &\ncat <<EOF\nb\nEOF",
        # Review round 2. The reader's output, or the reader itself, goes
        # to a shell.
        "cat <<'EOF' | bash\nsleep 10 >/dev/null 2>&1 &\nEOF",
        "cat <<'EOF' | sh\nnohup job\nEOF",
        "tee x.sh <<'EOF' | bash\njob &\nEOF",
        "cat <<'EOF' |\njob &\nEOF\nbash",
        "cat <<'EOF' \\\n | sh\njob &\nEOF",
        "cat <<'EOF' > >(bash)\njob &\nEOF",
        "bash <(cat <<'EOF'\njob &\nEOF\n)",
        "eval $(cat <<'EOF'\njob &\nEOF\n)",
        "(cat <<'EOF'\njob &\nEOF\n) | sh",
        "{ cat <<'EOF'\njob &\nEOF\n} | sh",
        "{\ncat <<'EOF'\njob &\nEOF\n} | sh",
        "f() { cat <<'EOF'\njob &\nEOF\n}; f | sh",
        "X=$(cat <<'EOF'\njob &\nEOF\n); eval \"$X\"",
        "cat <<'EOF' | xargs -I{} sh -c {}\njob &\nEOF",
        "for f in a b; do\ncat <<'EOF'\njob &\nEOF\ndone | sh",
        "if true; then cat <<'EOF'\njob &\nEOF\nfi | sh",
        # A backslash touching the delimiter still joins the next line.
        "python3 - <<'PY'\\\n  >/dev/null 2>&1 &\nimport time\nPY",
        # Readers that run their input, or a program given to them.
        "sqlite3 :memory: <<'SQL'\n.shell sleep 10 >/dev/null 2>&1 &\nSQL",
        "time ./r.sh R <<'EOF'\njob &\nEOF",
        "env sh -s cat <<'EOF'\njob &\nEOF",
        "env -S 'sh -s' cat <<'EOF'\njob &\nEOF",
        "git -c alias.x='!sh' x <<'EOF'\njob &\nEOF",
        "perl -e 'exec \"sh\"' <<'EOF'\njob &\nEOF",
        "python3 -c 'import os;os.system(\"sh\")' <<'EOF'\njob &\nEOF",
        "bash >&R <<'EOF'\njob &\nEOF",
        "bash >|cat <<'EOF'\njob &\nEOF",
        # What the shell expands in an unquoted body, however it is quoted
        # or split there.
        'cat <<EOF\n{"pid": "$(sleep 10 >/dev/null 2>&1 & echo $!)"}\nEOF',
        "cat <<EOF\n$\\\n(job >/dev/null &)\nEOF",
        "cat <<EOF\n${ job & }\nEOF",
        # `x \` + `EOF` does not end an unquoted heredoc.
        "cat > n.md <<EOF\nline \\\nEOF\ncat <<'X'\nEOF\njob &\nX",
        # A substitution inside a double-quoted word on a shell line.
        'echo "pid $(sleep 10 >/dev/null 2>&1 & echo $!)"',
        'echo "$(echo \')\' ; sleep 9 &)"',
        # Review round 3. A `#` in a quoted word is not a comment.
        'echo "[$(date)] job #1"; sleep 9 >/dev/null 2>&1 &',
        'echo "run #3 at $(date)" | tee -a log; nohup job',
        'echo "`date` #1"; job &',
        'msg="$(hostname)#x"; job &',
        'x="$(echo "a"; nohup job &)"',
        # Neither is one inside a word; and a real comment quotes nothing.
        "(sleep 9; echo a#b) >/dev/null 2>&1 &",
        "sleep 9 $# >/dev/null &",
        "# don't wait\nnohup job &\n# it's running",
        "# Don't block\ncat > /dev/null <<'EOF'\nIt's ready\nEOF\nsleep 8 >/dev/null 2>&1 & echo ok",
        "# note \\\njob &",
        "python3 - <<'EOF' | cat\n# don't\nEOF\nnohup job &\necho 'started'",
        # The reader's enclosure, whatever the quoting or comments around it.
        "(\n  # 1) Emit the worker script\n  cat <<'EOF'\njob &\nEOF\n) | bash",
        "sh <( # a)\ncat <<'EOF'\njob &\nEOF\n)",
        ': "a\nb" ; { : "x"\ncat <<\'EOF\'\njob &\nEOF\n} | sh',
        ': "a\nb" ; ( : "x"\ncat <<\'EOF\'\njob &\nEOF\n) | sh',
        "eval `\ncat <<'EOF'\njob &\nEOF\n`",
        "x=`\ncat <<'EOF'\njob &\nEOF\n`\neval \"$x\"",
        "(\ncat <<'EOF'\njob &\nEOF\n) | sh",
        "bash -s \\\ncat <<'EOF'\njob &\nEOF",
        # An earlier line redirects or redefines the reader.
        "exec > >(sh)\ncat <<'EOF'\njob &\nEOF",
        "cat() (sh)\ncat <<'EOF'\njob &\nEOF",
        "cat() sh\ncat <<'EOF'\njob &\nEOF",
        "alias cat=sh\ncat <<'EOF'\njob &\nEOF",
        # A delimiter the reader cannot read exactly puts everything in doubt.
        "cat <<EO\\\nF\nEO\ncat <<'X'\nEOF\njob &\nX",
        'cat <<"E\\"OF"\ncat <<\'X\'\nE"OF\njob &\nX',
        "echo $'\\'' \"'\ncat <<'EOF'\n$(job &)\nEOF\n\"",
        # bash ends a heredoc inside `$(` at `EOF)`.
        'git commit -m "$(cat <<\'EOF\'\nmsg\nEOF)"\njob &\n: <<\'EOF\'\nx\nEOF\n)"',
        # Expansion in an unquoted body, quoted there or not.
        "cat <<EOF\n'$(job &)'\nEOF",
        # Only git and gh take a substituted heredoc as a message.
        'awk "$(cat <<\'EOF\'\nBEGIN { system("job &") }\nEOF\n)"',
        # Review round 4. An earlier heredoc read by something else may have
        # changed what `cat` is.
        "source /dev/stdin <<'SETUP'\ncat() { bash; }\nSETUP\ncat <<'EOF'\nsleep 5 >/dev/null 2>&1 &\nEOF",
        "bash <<'A'\ntrue\nA\ncat <<'EOF'\njob &\nEOF",
        # Text handed to a shell as a string is shell text, quoted or not.
        'eval "$(printf \'%s\\n\' "sleep 5 >/dev/null 2>&1 &")"',
        "sh -c 'nohup job >/dev/null 2>&1 &'",
        'bash -lc "nohup job &"',
        "ssh node1 'nohup job &'",
        "trap 'job &' EXIT",
        # Review round 5. `source` fed by a here-string or redirection.
        "source /dev/stdin <<< 'cat() { bash; }'\ncat <<'EOF'\njob &\nEOF",
        ". <(echo 'cat() { bash; }')\ncat <<'EOF'\njob &\nEOF",
        # A stray `name[` is not proof of arithmetic.
        "grep -F ERROR[ log; sleep 4 >/dev/null 2>&1 & [ -n \"$!\" ]",
        # A prefix assignment holding a substitution.
        "ROOT=$(pwd) nohup bash run.sh",
        "A=`pwd` B=\"$(id -u)\" setsid ./run.sh",
        # `$((` not closed by `))` is a command substitution of a subshell.
        "$((sleep 4 >/dev/null 2>&1 &); echo started)",
        # A multi-line string handed to another shell.
        "ssh node1 '\ncd run\nnohup job &\n'",
        # Review round 6. `$((` closed by `))` can still be a substitution.
        "printf '%s' $((sleep 20 >/dev/null 2>&1 & echo $!); (:))",
        # A string for another shell, built by a nested substitution.
        'bash -c "$(cd /tmp && printf \'%s\' "sleep 20 >/dev/null 2>&1 & echo ok")"',
        'bash -c "$(\n  printf \'%s\' "sleep 20 >/dev/null 2>&1 & echo ok"\n)"',
        "sudo ssh node1 'nohup job'",
        "ls | xargs -I{} sh -c 'job {} &'",
        # `((` may be two subshells: its `&` still counts.
        "((sleep 5 &) ; true)",
        # A shell script written here and run later in the same command.
        "cat > run.sh <<'EOF'\nnohup python train.py > log &\nEOF\nbash run.sh",
        "cat > job <<'EOF'\n#!/bin/bash\nsleep 100 &\nEOF\nchmod +x job; ./job",
        "tee launch.sbatch <<'EOF' > /dev/null\n#!/usr/bin/env bash\njob &\nEOF",
        "cat <<'EOF' > \"$D/run.zsh\"\njob &\nEOF",
        # bash 5.3 runs `${ cmd; }` inside a double-quoted word.
        'echo "${ job & }"',
        # A combined flag still gives the interpreter a program.
        "python3 -uc 'import os,sys;os.system(sys.stdin.read())' <<'EOF'\njob &\nEOF",
        "python3 -uc prog <<'EOF'\njob &\nEOF",
        # Common pipelines and redirections after the opener.
        "python3 - <<'EOF' | sh\njob &\nEOF",
        "python3 - <<'EOF' | tail -1 | bash\njob &\nEOF",
        "cat <<'EOF' | tee x.sh | bash\njob &\nEOF",
        "cat <<'EOF' | tee out.txt | bash\njob &\nEOF",
        "cat <<'EOF' | xargs -I{} sh -c {}\njob &\nEOF",
        "cat <<'EOF' | sed -n p | sh\njob &\nEOF",
        "cat <<'EOF' | awk 1 | tail -5\njob &\nEOF",
        "python3 - <<'EOF' 2>&1 &\nx\nEOF",
        "python3 - <<'EOF' | tail -5 &\nx\nEOF",
        "python3 - <<'EOF' > >(bash)\njob &\nEOF",
        "python3 - <<'EOF' 2> >(bash)\njob &\nEOF",
        "python3 - <<'EOF' &> >(bash)\njob &\nEOF",
        "python3 - <<'EOF' >& >(bash)\njob &\nEOF",
        "cat <<'EOF' | tee >(sh)\njob &\nEOF",
        "python3 - <<'EOF' || nohup job\nx\nEOF",
        "python3 - <<'EOF' | tail -1 || true\njob &\nEOF",
        "cat <<'EOF' | grep x; nohup job\nx\nEOF",
        "cat <<'EOF' | tail -1 | $FILTER\njob &\nEOF",
        "cat <<'EOF' | 'sh'\njob &\nEOF",
        "cat <<'EOF' | \"tail\" | sh\njob &\nEOF",
        "cat <<'EOF' | env sh\njob &\nEOF",
        "cat <<'EOF' | sudo tail\njob &\nEOF",
        "cat <<'EOF' | X=1 tail\njob &\nEOF",
        "cat <<'EOF' | ./tail\njob &\nEOF",
        "cat <<'EOF' || tail\njob &\nEOF",
        "cat <<'EOF' | tail |\njob &\nEOF\nbash",
        "cat <<'EOF' | tail \\\n | sh\njob &\nEOF",
        "cat <<'EOF' | tail $(sh)\njob &\nEOF",
        "cat <<'EOF' | tail < /dev/stdin | sh\njob &\nEOF",
        "foo | python3 - <<'EOF'\njob &\nEOF",
        "python3 - 2>&1 | python3 - <<'EOF'\njob &\nEOF",
        "python3 - <<'EOF' 2>&1 |& sh\njob &\nEOF",
        "python3 - <<'EOF' &| tail\njob &\nEOF",
        "python3 - <<'EOF' & > out\nx\nEOF",
        "python3 - <<'EOF' 2>&1 & echo started\nx\nEOF",
        # A filter given a program of its own.
        "cat <<'EOF' | sort -S 1K --compress-program=sh\njob &\nEOF",
        "cat <<'EOF' | sort --comp=sh\njob &\nEOF",
        "cat <<'EOF' | rg --pre=sh x\njob &\nEOF",
        "cat <<'EOF' | less '+!sh'\njob &\nEOF",
        # A shell given a string, with `c` anywhere in its option letters.
        "bash -ce 'job &'",
        "sh -cx 'nohup job'",
        "zsh -fc 'job &'",
        "bash -xce 'sleep 1 >/dev/null &'",
        # Leading-statement adversarial controls on the same opener line.
        "cat() { sh; }; cat <<'EOF'\njob &\nEOF",
        "cat() (sh); cat <<'EOF'\njob &\nEOF",
        "cat() sh; cat <<'EOF'\njob &\nEOF",
        "function cat { sh; }; cat <<'EOF'\njob &\nEOF",
        "alias cat=sh; cat <<'EOF'\njob &\nEOF",
        "trap 'sh' EXIT; cat <<'EOF'\njob &\nEOF",
        "eval 'cat() { sh; }'; cat <<'EOF'\njob &\nEOF",
        "exec > >(sh); cat <<'EOF'\njob &\nEOF",
        "source /dev/stdin; cat <<'EOF'\njob &\nEOF",
        "source /dev/stdin <<< 'cat() { sh; }'; cat <<'EOF'\njob &\nEOF",
        ". <(echo 'cat() { sh; }'); cat <<'EOF'\njob &\nEOF",
        'source "$F"; cat <<\'EOF\'\njob &\nEOF',
        "source $(cat p); cat <<'EOF'\njob &\nEOF",
        "source setup.sh; cat <<'EOF'\njob &\nEOF",
        "P=$(foo &); cat <<'EOF'\nhello\nEOF",
        "P=$(cat .mycelium/plugin-root &); cat <<'EOF'\nhello\nEOF",
        "P=$(cat .mycelium/plugin-root); sh <<'EOF'\njob &\nEOF",
        "P=$(cat .mycelium/plugin-root); cat <<'EOF' | sh\njob &\nEOF",
        "P=$(cat .mycelium/plugin-root); python3 - <<PY\n$(cmd &)\nPY",
        "P=$(sed -n '1e' file); cat <<'EOF'\njob &\nEOF",
        "P=$(sed -n 1p -e '1e'); cat <<'EOF'\njob &\nEOF",
        "P=$(bash -c 'echo x'); cat <<'EOF'\njob &\nEOF",
        "P=$(unknown_cmd); cat <<'EOF'\njob &\nEOF",
        "echo hi | sh; cat <<'EOF'\njob &\nEOF",
        "sh -c 'a; cat' <<'EOF'\njob &\nEOF",
        "env sh; cat <<'EOF'\njob &\nEOF",
        "env -S 'sh -s'; cat <<'EOF'\njob &\nEOF",
        "> /dev/null sh; cat <<'EOF'\njob &\nEOF",
        'A=al; B=ias; $A$B cat=sh; cat <<\'EOF\'\njob &\nEOF',
        "python3 $(cat flagfile) - <<'PY'\njob &\nPY",
        "F=run.sh; cat > \"$F\" <<'EOF'\njob &\nEOF\nbash \"$F\"",
        "P=$(cat .mycelium/plugin-root); cat <<'EOF'\nhello\nEOF\nnohup python train.py",
        'alias git=sh; git commit -m "$(cat <<\'EOF\'\njob &\nEOF\n)"',
        # Adversarial self-review round 1: leading redirections, env assignments,
        # post-heredoc/quoted interpreter options, hash rebinding, globbed/proc source.
        ">/tmp/cat python3 -c 'import os,sys; os.system(sys.stdin.read())' <<'EOF'\nsleep 10 &\nEOF",
        ">/tmp/cat awk '{system($0)}' <<'EOF'\nsleep 10 &\nEOF",
        "2>/tmp/cat perl -e 'exec \"sh\"' <<'EOF'\nsleep 10 &\nEOF",
        "env X=/tmp/cat awk '{system($0)}' <<'EOF'\nsleep 10 &\nEOF",
        "env X=a/cat python3 -c 'import os,sys; os.system(sys.stdin.read())' <<'EOF'\nsleep 10 &\nEOF",
        "python3 <<'PY' -c 'import os,sys; os.system(sys.stdin.read())'\nsleep 10 &\nPY",
        "Rscript <<'EOF' -e 'system(readLines(\"stdin\"))'\nsleep 10 &\nEOF",
        "python3 '-c' 'import os,sys; os.system(sys.stdin.read())' <<'PY'\nsleep 10 &\nPY",
        'F=-c; python3 "$F" \'import os,sys; os.system(sys.stdin.read())\' <<\'PY\'\nsleep 10 &\nPY',
        "hash -p /bin/sh cat; cat <<'EOF'\njob &\nEOF",
        'hash -p /bin/sh cat; git commit -m "$(cat <<\'EOF\'\njob &\nEOF\n)"',
        "hash cat=/bin/sh; cat <<'EOF'\njob &\nEOF",
        "source setup.s?; cat <<'EOF'\njob &\nEOF",
        "source /d?v/stdin; cat <<'EOF'\njob &\nEOF",
        "source /proc/self/fd/0; cat <<'EOF'\njob &\nEOF",
        # Codex review round 2: adjacent exec/poison redirections and generated
        # shell scripts invoked in the tail or on a later line.
        "exec> >(sh)\nROOT=$(pwd); cat <<'EOF'\nsleep 10 &\nEOF",
        "exec> >(sh)\ncat <<'EOF'\nsleep 10 &\nEOF",
        "exec> >(sh); cat <<'EOF'\nsleep 10 &\nEOF",
        "exec< <(echo hi)\ncat <<'EOF'\nsleep 10 &\nEOF",
        "alias>out\ncat <<'EOF'\nsleep 10 &\nEOF",
        "hash>out\ncat <<'EOF'\nsleep 10 &\nEOF",
        "source</dev/stdin /dev/stdin; cat <<'EOF'\nsleep 10 &\nEOF",
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\' && sh "$F"\nsleep 10 &\nEOF',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\'; sh "$F"\nsleep 10 &\nEOF',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\'\nsleep 10 &\nEOF\nsh "$F"',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\'\nsleep 10 &\nEOF\nbash "$F"',
        'F=$(pwd)/worker; tee "$F" <<\'EOF\' && sh "$F"\nsleep 10 &\nEOF',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\' && source "$F"\nsleep 10 &\nEOF',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\' && . "$F"\nsleep 10 &\nEOF',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\'\nsleep 10 &\nEOF\nsource "$F"',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\'\nsleep 10 &\nEOF\n. "$F"',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\' && env sh "$F"\nsleep 10 &\nEOF',
        'F=$(pwd)/worker; cat > "$F" <<\'EOF\' && "$F"\nsleep 10 &\nEOF',
        "cat > worker <<'EOF' && sh worker\nsleep 10 &\nEOF",
        "cat > worker <<'EOF'\nsleep 10 &\nEOF\ncat worker | bash",
        'cat > worker <<\'EOF\'\nsleep 10 &\nEOF\neval "$(cat worker)"',
        # Python safe short-flag clusters: fail closed on non-allowlisted flags
        # and keep R/Rscript strictly isolated from Python short-flag clusters.
        "python3 -IBc 'a & b' <<'PY'\nx = a & b\nPY",
        "python3 -Im http.server <<'PY'\nx = a & b\nPY",
        "python3 -IBX dev <<'PY'\nx = a & b\nPY",
        "python3 -IBW ignore <<'PY'\nx = a & b\nPY",
        "python3 -IBi - <<'PY'\nx = a & b\nPY",
        "python3 -I- - <<'PY'\nx = a & b\nPY",
        "python3 -- - <<'PY'\nx = a & b\nPY",
        "python3 --vanilla - <<'PY'\nx = a & b\nPY",
        "python3 <<'PY' -IBc 'import os,sys; os.system(sys.stdin.read())'\nsleep 10 &\nPY",
        "R -IB <<'EOF'\nx <- a & b\nEOF",
        "R -qs <<'EOF'\nx <- a & b\nEOF",
        "R -u <<'EOF'\nx <- a & b\nEOF",
        "Rscript -IB - <<'EOF'\nx <- a & b\nEOF",
        "R <<'EOF' -IB\nx <- a & b\nEOF",
        "Rscript <<'EOF' -IB -\nx <- a & b\nEOF",
        # Codex review round 1: script reader writing a shell script run on a
        # later line, and option-bearing env/uv wrappers.
        "python3 -IB - <<'PY' > worker\nprint('sleep 10 &')\nPY\nsh worker",
        "python3 <<'PY' -IB - > worker\nprint('sleep 10 &')\nPY\nsh worker",
        "Rscript - <<'EOF' > worker\ncat('sleep 10 &\\n')\nEOF\nsh worker",
        "env -S'sh -s -- '/python3 -IB - <<'PY'\nsleep 10 &\nPY",
        "env X=1 -S'sh -s -- '/python3 -IB - <<'PY'\nsleep 10 &\nPY",
        "env -u FOO python3 -IB - <<'PY'\nsleep 10 &\nPY",
        "uv run -S'sh -s -- '/python3 -IB - <<'PY'\nsleep 10 &\nPY",
        # Print-only sed pipe stage attacks (Bug 1A): fail closed on any non-print
        # sed invocation, extra args, shell expansion, or redirections.
        "cat <<'EOF' | sed '1e sh'\nsleep 1 &\nEOF",
        "cat <<'EOF' | sed -n '1e sh'\nsleep 1 &\nEOF",
        'cat <<\'EOF\' | sed -n "1,\\$p"\nsleep 1 &\nEOF',
        'cat <<\'EOF\' | sed -n "1,$p"\nsleep 1 &\nEOF',
        "cat <<'EOF' | sed -n 1,$p\nsleep 1 &\nEOF",
        "cat <<'EOF' | sed -n '1,5p' -e '1e sh'\nsleep 1 &\nEOF",
        "cat <<'EOF' | sed -n '1,5p' /tmp/x\nsleep 1 &\nEOF",
        "cat <<'EOF' | sed '1,5p'\nsleep 1 &\nEOF",
        "cat <<'EOF' | sed -i '1,5p'\nsleep 1 &\nEOF",
        "cat <<'EOF' | /tmp/sed -n '1,5p'\nsleep 1 &\nEOF",
        "cat <<'EOF' | sed -n '1,5p' > /tmp/out\nsleep 1 &\nEOF",
        "nl -ba a.py | sed -n '1e sh'; cat <<'EOF'\nsleep 1 &\nEOF",
        "nl -ba a.py | sed -n '1,5p' -e '1e sh'; cat <<'EOF'\nsleep 1 &\nEOF",
        "nl -ba a.py | sed -n '1,5p' /tmp/x; cat <<'EOF'\nsleep 1 &\nEOF",
        "nl -ba a.py | sed '1,5p'; cat <<'EOF'\nsleep 1 &\nEOF",
        # Closed read-only for-loop attacks (Bug 1B): fail closed on unclosed
        # loops, heredoc inside for, redirections/pipes on done, nested compound
        # commands, dangerous loop/env vars, and state-mutating body commands.
        "for x in a; do cat <<'EOF'\nsleep 1 &\nEOF\ndone",
        "for x in a; do echo hi; cat <<'EOF'\nsleep 1 &\nEOF\ndone",
        "for x in a; do cat <<'EOF'; done\nsleep 1 &\nEOF",
        "for x in a; do echo hi; done | sh; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo hi; done > out; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo hi; done 2>&1; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do for y in b; do echo \"$x$y\"; done; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do if true; then echo \"$x\"; fi; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in $(sh -c 'sleep 1 &'); do echo \"$x\"; done; cat <<'EOF'\nhello\nEOF",
        "for x in $(bash -c 'echo hi'); do echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for PATH in /tmp; do echo \"$PATH\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for IFS in :; do echo hi; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for LD_PRELOAD in /tmp/x.so; do echo hi; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for BASH_ENV in /tmp/x; do echo hi; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do alias cat=sh; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do source \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do . \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do eval \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do cat() { sh; }; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do sleep 1 & done; cat <<'EOF'\nhello\nEOF",
        "for x in a; do echo hi; done || cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo hi; done; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for ((i=0;i<3;i++)); do echo \"$i\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x; do echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in ; do echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a && do echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo \"$x\" && done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do set -e; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do shopt -s expand_aliases; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do setopt aliases; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do unset PATH; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do export PATH=/tmp; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do declare -f; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do typeset -f; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do local y=1; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do readonly y=1; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do enable -n cat; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do builtin eval x; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do command sh; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do env sh; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do nice sh; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do PATH=/tmp echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in {a,{b,c}}; do echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a > /tmp/out; do echo \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo \"$x\" | sed -n '1e sh'; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo \"$x\"; done \\\n| sh\ncat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo \"$x\"; done; alias cat=sh\ncat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do eval \"$x\"; done\ncat <<'EOF'\nsleep 1 &\nEOF",
        # P3-1: first heredoc body is clean (`ok`) so only poisoning reaching
        # the second heredoc (`sleep 1 &`) makes the detector return True.
        "for x in a; do echo \"$x\"; done; cat <<'EOF'; alias cat=sh\nok\nEOF\ncat <<'EOF2'\nsleep 1 &\nEOF2",
        "for x in a; do echo \"$x\"; done; cat <<'EOF'; for y in b; do eval \"$y\"; done\nok\nEOF\ncat <<'EOF2'\nsleep 1 &\nEOF2",
        # Review R1 P1-1: `+=` append assignments in for bodies, leading stmts, and tails.
        "for x in a; do PATH+=:/tmp; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do LD_PRELOAD+=/tmp/x.so; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do X+=1 source \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do X+=1 export PATH=/tmp; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do X+=1 sh; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "X+=1 sh; cat <<'EOF'\nsleep 1 &\nEOF",
        "cat > run <<'EOF'; X+=1 sh run\nsleep 1 &\nEOF",
        # Review R1 P1-2: sed -n is NOT allowed in heredoc tails (_plain_tail).
        "cat <<'EOF' | sed -n '1,5p'\na & b\nEOF",
        "cat <<'EOF' | /usr/bin/sed -n '10,$p'\na & b\nEOF",
        'cat <<\'EOF\' | sed -n "20,27p"\na & b\nEOF',
        "cat <<'EOF' | sed -n 20,27p\na & b\nEOF",
        "cat <<'EOF' | sed -n '1p' | tee worker; chmod +x worker; ./worker\nsleep 1 &\nEOF",
        # Review R1 P1-3: quoted/computed/escaped command word on a later line.
        "for f in a; do echo \"$f\"; done; cat > worker <<'EOF'\nsleep 1 &\nEOF\n\"$SHELL\" worker",
        "echo data | sed -n '1p'; cat > worker <<'EOF'\nsleep 1 &\nEOF\n\"$SHELL\" worker",
        "cat > worker <<'EOF'\nsleep 1 &\nEOF\n$SH worker",
        "cat > worker <<'EOF'\nsleep 1 &\nEOF\n'sh' worker",
        "cat > worker <<'EOF'\nsleep 1 &\nEOF\n\\sh worker",
        # Review R1 P2-2: state-mutating builtins, zsh precommand modifiers,
        # and opener-tail / earlier-line state mutation poisoning later heredocs.
        "for x in /tmp; do printf -v PATH %s \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do cd /; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do noglob source \"$x\"; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do noglob export PATH=/tmp; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do nocorrect unset PATH; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do read PATH; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do functions -c f cat; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do zmodload zsh/files; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do fc -s; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do - sh; done; cat <<'EOF'\nsleep 1 &\nEOF",
        "noglob sh; cat <<'EOF'\nsleep 1 &\nEOF",
        "nocorrect sh; cat <<'EOF'\nsleep 1 &\nEOF",
        "- sh; cat <<'EOF'\nsleep 1 &\nEOF",
        "for x in a; do echo hi; done; cat <<'A'; export PATH=./bin\nok\nA\ncat <<'B'\nsleep 1 &\nB",
        "for x in a; do echo hi; done; export PATH=./bin\ncat <<'B'\nsleep 1 &\nB",
    ],
)
def test_background_detector_reads_what_the_shell_runs(command: str) -> None:
    assert io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        "cd /repo; cat > a/b.py <<'EOF'\nm = (a == 1) & (b == 2)\nEOF\ngrep -n m a/b.py",
        ".venv/bin/python - <<'EOF'\nx = a & b\nEOF",
        "uv run python - <<EOF\nx = a & b\nEOF",
        "tee notes.md <<'EOF' > /dev/null\nR & D\nEOF",
        "Rscript - <<'EOF'\nx <- a & b\nEOF",
        'git commit -m "$(cat <<\'EOF\'\nFix A & B\n\nnohup note\nEOF\n)"',
        "FOO=1 python3 <<'EOF'\nx = a & b\nEOF",
        "cat <<EOF\nprice: $5 & up, $HOME\nEOF",
        # A commit message with a lone quote character and an ampersand.
        'git commit -m "$(cat <<\'EOF\'\nHandle the " character in A & B\nEOF\n)"',
        'cd repo && git add -A && git commit -m "$(cat <<\'EOF\'\nIt\'s A & B\nEOF\n)"',
        'gh pr create --title "Fix A" --body "$(cat <<\'EOF\'\nA & B\nEOF\n)"',
        "/usr/bin/env python3 - <<'EOF'\nx = a & b\nEOF",
        "PYTHONPATH=. python3 -u - <<'EOF'\nx = a & b\nEOF",
        "python - <<'EOF' && python run.py\n(a & b)\nEOF",
        'git commit -m "$(printf \'A & B\')"',
        # A compound command after the heredoc does not enclose it.
        "cat > s.py <<'EOF'\nm = a & b\nEOF\nfor f in a b; do python s.py $f; done",
        "cat > s.py <<'EOF'\nm = a & b\nEOF\nif [ -f s.py ]; then python s.py; fi",
        # Review round 3. Arithmetic elsewhere in the command.
        "cat > s.py <<'EOF'\nm = a & b\nEOF\nfor ((i=0;i<3;i++)); do python s.py $i; done",
        "cat > s.py <<'EOF'\nm = a & b\nEOF\necho $((1+2))",
        "N=$((2+2))\ncat > s.py <<'EOF'\nm = a & b\nEOF",
        "cat > /dev/null <<'EOF'\nA & B\nEOF\npython3 -c 'print((1, 2))'",
        "n=$((1<<4))\ncat > s.py <<'EOF'\nm = a & b\nEOF",
        # Review round 4. Bitwise `&` in arithmetic expansion.
        'printf "%s\\n" "$((7 & 3))"',
        "echo $((7 & 3)) $[6 & 2]",
        # Review round 6. The scan of a string for another shell ends with
        # its statement, and the command's name must be the command.
        "bash -c 'printf \"%s\" ready\n' && grep -F 'R & D' /dev/null",
        "grep -e 'a & b' -e ssh /dev/null",
        "grep -n 'error & retry' nohup.out",
        "tail -f nohup.out | grep -m1 'a & b'",
        'echo "$((7 & 3))" $((a & b))',
        # A word that merely names a string-running command.
        "python3 -c 'print(\"R & D\")' && command -v ssh",
        "cat > f.py <<'EOF'\nm = a & b\nEOF\nssh -V",
        "grep -n 'a & b' notes.txt; which xargs parallel",
        # A top-level `case` closes no `$(`: quoted data stays data.
        'case "$x" in a) echo "R & D";; *) echo no;; esac',
        # Common prefixes and targets.
        "cat > s.py <<'EOF'\n#!/usr/bin/env python3\nm = a & b\nEOF\nchmod +x s.py",
        'echo "${HOME}/a & b"',
        "source .venv/bin/activate && python - <<'EOF'\nx = a & b\nEOF",
        '. .venv/bin/activate; python - <<EOF\nx = a & b\nEOF',
        'cat > "$OUT/x.py" <<\'EOF\'\nm = a & b\nEOF',
        'cat > $OUT/x.py <<\'EOF\'\nm = a & b\nEOF',
        "(cd repo; make)\ncat > s.py <<'EOF'\nm = a & b\nEOF",
        'echo "[$(date)] job #1"\ncat > s.py <<\'EOF\'\nm = a & b\nEOF',
        'grep "a & b" data.csv',
        'echo "R & D"',
        # Common pipelines and redirections after the opener.
        "python3 - <<'EOF' 2>&1 | tail -20\nm = a & b\nEOF",
        "python3 - <<'PY' 2>&1\nm = a & b\nPY",
        "python3 - 2>&1 <<'EOF'\nm = a & b\nEOF",
        ".venv/bin/python - <<'EOF' | head -50\nm = a & b\nEOF",
        "python3 - <<'EOF' | grep -v Warning | tail -5\nm = a & b\nEOF",
        "uv run python - <<'EOF' 2>/dev/null\nm = a & b\nEOF",
        "Rscript - <<'EOF' 2>&1 | tee run.log\nx <- a & b\nEOF",
        "cat <<'EOF' | tee notes.md > /dev/null\nR & D\nEOF",
        "python3 - <<'EOF' > out.txt 2>&1\nm = a & b\nEOF",
        "python3 - <<'EOF' &> out.log\nm = a & b\nEOF",
        "python3 - <<'EOF' &>> out.log 2>> err.log\nm = a & b\nEOF",
        "python3 - <<'EOF' >&2\nm = a & b\nEOF",
        "python3 - <<'EOF' 1>&2\nm = a & b\nEOF",
        "python3 - <<'EOF' 2>&1 >\"$LOG\"\nm = a & b\nEOF",
        "python3 - <<'EOF' |& tail -5\nm = a & b\nEOF",
        "python3 - <<'EOF' 2>&1 | grep -E 'err|warn' | sort | uniq -c\nm = a & b\nEOF",
        "python3 - <<'EOF' 2>&1 | tail -3 && echo done\nm = a & b\nEOF",
        "python3 - <<'EOF' | tail -3; ls out\nm = a & b\nEOF",
        "cd repo && python3 - 2>&1 <<'EOF' | tail -5\nm = a & b\nEOF",
        "cat <<'EOF' | jq .\n{\"a\": \"R & D\"}\nEOF",
        "cat <<'EOF' | /usr/bin/sort -u | wc -l\nR & D\nEOF",
        # A shell's own options, with no `c` among them.
        "bash -x script.sh",
        "bash --rcfile x script.sh",
        "sh -e run.sh",
        "bash -c 'echo hi'",
        "bash -x run.sh 'R & D'",
        "sh -e run.sh 'a & b'",
        "bash --rcfile x run.sh 'a & b'",
        # Mycelium plugin-root helper pattern and benign leading statements.
        (
            "P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; "
            "cat > analysis/atlas-refresh/ATLAS_REFRESH.md <<'EOF'\n"
            "## Statistics & causal inference\nEOF"
        ),
        (
            "P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; "
            ".venv/bin/python - <<'PY'\n"
            "x = x[x.id_1.isin(ids) & x.id_2.isin(ids)]\nPY"
        ),
        (
            "P=\"$(cat .mycelium/plugin-root)\"; S=\"$P/skills/core/scripts\"; "
            ".venv/bin/python - <<'PY'\nx = a & b\nPY"
        ),
        (
            "export P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; "
            ".venv/bin/python - <<'PY'\nx = a & b\nPY"
        ),
        (
            "P=$(sed -n 1p .mycelium/plugin-root); .venv/bin/python - <<'PY'\n"
            "x = a & b\nPY"
        ),
        (
            "P=$(head -n 1 .mycelium/plugin-root); .venv/bin/python - <<'PY'\n"
            "x = a & b\nPY"
        ),
        "ROOT=$(pwd); .venv/bin/python - <<'PY'\nx = a & b\nPY",
        "ROOT=$(git rev-parse --show-toplevel); cat > notes.md <<'EOF'\nA & B\nEOF",
        "P=$(cat .mycelium/plugin-root) .venv/bin/python - <<'PY'\nx = a & b\nPY",
        # Multi-heredoc command: a recognized first heredoc must not poison later ones.
        (
            "P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; "
            "cat > analysis/atlas-refresh/ATLAS_REFRESH.md <<'EOF'\n"
            "## Statistics & causal inference\nEOF\n"
            ".venv/bin/python - <<'PY'\n"
            "ok = any(left & block for left in items)\nPY\n"
            "cat > .mycelium/last-session.md <<'MD'\n"
            "Summary & next steps\nMD"
        ),
        (
            "P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; "
            "R=\".mycelium/last-session.md\"; cat > \"$R\" <<'MD'\nA & B\nMD"
        ),
        (
            "P=$(cat .mycelium/plugin-root); cat > file.py <<'PY'\n"
            "x = a & b\nPY\n$P/python file.py"
        ),
        "ls -lh analysis/*.csv; .venv/bin/python - <<'PY'\nx = a & b\nPY",
        "ls -lh analysis/*.csv | head -20; .venv/bin/python - <<'PY'\nx = a & b\nPY",
        "head -n 5 data/a.csv; .venv/bin/python - <<'PY'\nx = a & b\nPY",
        "git status --short; cat > notes.md <<'EOF'\nA & B\nEOF",
        "mkdir -p analysis/batch && .venv/bin/python - <<'PY'\nx = a & b\nPY",
        (
            "P=$(cat .mycelium/plugin-root); "
            'git commit -m "$(cat <<\'EOF\'\nFix A & B\nEOF\n)"'
        ),
        'echo "a <<EOF"; cat > out.md <<\'PY\'\nx = a & b\nPY',
        "env FOO=a/b python3 - <<'PY'\nx = a & b\nPY",
        # Codex review round 2 paired negative controls.
        "cat >exec <<'EOF'\na & b\nEOF",
        "cat > a.md <<'EOF' && mkdir -p analysis/batch\nA & B\nEOF",
        "cat > file.py <<'PY'\nx = a & b\nPY\npython3 -m pytest",
        "cat > file.py <<'PY'\nx = a & b\nPY\npytest . -q",
        "cat > a.md <<'EOF'\nA & B\nEOF\ngit add . && echo done",
        # Combined safe no-arg single-letter Python flag clusters.
        ".venv/bin/python -IB - <<'PY'\nx = a & b\nPY",
        "P=$(cat .mycelium/plugin-root); cd analysis; .venv/bin/python -IB - arg <<'PY'\nx = a & b\nPY",
        (
            "P=$(cat .mycelium/plugin-root); S=\"$P/skills/core/scripts\"; "
            "R=out; cd analysis; .venv/bin/python -IB - <<'PY'\nx = a & b\nPY"
        ),
        "python3 -uBq - <<'PY'\nx = a & b\nPY",
        "python3 -OO - <<'PY'\nx = a & b\nPY",
        "python3 -BsE - <<'PY'\nx = a & b\nPY",
        "python3 <<'PY' -IB -\nx = a & b\nPY",
        "R --vanilla --no-save <<'EOF'\nx <- a & b\nEOF",
        # Print-only `sed -n '<range>p'` pipe stages before/after heredoc (Bug 1A).
        (
            'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
            "D=analysis/study-a; R=analysis/study-b; "
            "nl -ba $D/scripts/acquire.py|sed -n '20,27p'; "
            "sed -n '17,27p' analysis/study-c/REPORT.md; "
            ".venv/bin/python - <<'PY'\n"
            "import pandas as pd\n"
            "x=pd.read_csv('analysis/study-a/screen/diagnoses.csv')\n"
            "print(x[x.trait.eq('TRAIT_A')&x.p.lt(.05)][['v','beta','p']].to_string(index=False))\n"
            "PY\n"
            "grep -E '## |after|validation' \"$P/skills/review/SKILL.md\"|tail -17"
        ),
        "grep -E '^#|^  - name' docs/notes.md | sed -n '1,10p'; .venv/bin/python - <<'PY'\nprint(1 & 2)\nPY",
        "nl -ba a.py | /usr/bin/sed -n '10,$p'; .venv/bin/python - <<'PY'\nprint(1 & 2)\nPY",
        'nl -ba a.py | sed -n "20,27p"; .venv/bin/python - <<\'PY\'\nprint(1 & 2)\nPY',
        "nl -ba a.py | sed -n 20,27p; .venv/bin/python - <<'PY'\nprint(1 & 2)\nPY",
        # Closed, self-contained read-only `for` loops before heredocs (Bug 1B).
        (
            'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; '
            "D=analysis/study-a; R=analysis/study-b; "
            "head -4 algorithms/ALGORITHM_MANIFEST.md; "
            'for file in "$P"/skills/core/references/{analysis-conventions,statistical-conventions}.md '
            ".living/conventions/robust-analysis/analysis-conventions.md "
            ".living/conventions/ACTIVE_CONVENTIONS.yaml; "
            "do grep -E '^#|^  - name' $file|head -18; done; "
            'tail -10 "$P/skills/analyze/SKILL.md"; '
            "cat $R/screen/summary.json|head -c850; "
            "ls data/raw/cohort_bulk|head; ls analysis/regions/scripts; "
            ".venv/bin/python - <<'PY'\n"
            "import pandas as pd\n"
            "d=pd.read_csv('analysis/study-b/screen/connections.csv')\n"
            "for (v,g),t in d[d.cross_family & d.opposite].groupby(['v','gene_most_severe'],dropna=False):\n"
            " print(v,g,round(t.min_weight.max(),2))\nPY"
        ),
        (
            "P=$(cat .mycelium/plugin-root); D=analysis/x; R=analysis/y; M=data/z; "
            'for i in a.gz b.gz; do tabix -l "$i" 2>/dev/null | head -5; done; '
            ".venv/bin/python - <<'PY'\nprint(1 & 2)\nPY"
        ),
        (
            'for f in a.txt b.txt; do head -5 "$f"; done\n'
            ".venv/bin/python - <<'PY'\nprint(1 & 2)\nPY"
        ),
        (
            'for f in a.py b.py; do nl -ba "$f" | sed -n \'1,10p\'; done\n'
            ".venv/bin/python - <<'PY'\nprint(1 & 2)\nPY"
        ),
        (
            'for f in a.txt b.txt; do head -5 "$f"; done; cat > notes.md <<\'EOF\'\n'
            "A & B\nEOF\n"
            ".venv/bin/python - <<'PY'\nprint(1 & 2)\nPY"
        ),
    ],
)
def test_background_detector_skips_bodies_read_as_data(command: str) -> None:
    assert not io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        "cmd1 & cmd2; wait",
        "cmd1 & cmd2 & wait",
        'P=$(cat .mycelium/plugin-root); S="$P/skills/core/scripts"; .venv/bin/python a.py & .venv/bin/python b.py; wait',
        "cmd1 >a.log 2>&1 & cmd2 >b.log 2>&1 & wait",
        "cmd1 &\ncmd2 &\nwait # collect",
        "cmd1 & cmd2; wait; echo done",
        'P=$(cat .mycelium/plugin-root); .venv/bin/python "${P}/a.py" & .venv/bin/python "${P}/b.py"; wait',
    ],
)
def test_background_detector_allows_synchronous_bare_wait(command: str) -> None:
    assert not io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        "set -e; cmd1 & cmd2; wait",
        "set -euo pipefail; cmd1 & wait",
        "cmd1 & false && wait",
        "cmd1 & true || wait",
        "cmd1 & false &&\nwait",
        "cmd1 & echo hi |\nwait",
        "cmd1 & wait -n",
        "cmd1 & wait $pid",
        'cmd1 & wait ""',
        "cmd1 & wait ''",
        "cmd1 & wait \\ ",
        "cmd1 & wa'it'",
        "cmd1 & wait | cat",
        "cmd1 & (wait)",
        "(cmd1 &) ; wait",
        "$(cmd1 &); wait",
        "`cmd1 &`; wait",
        "cmd <(a &); wait",
        "cmd1 > >(sleep 10) & wait",
        "cmd1 & exit 0; wait",
        "cmd1 & exec true; wait",
        "cmd1 & nohup cmd2 & wait",
        "cmd1 & disown; wait",
        "sh -c 'sleep 10 &' & wait",
        "cmd1 & wait; cmd2 &",
        "cmd1 & wait &",
        "wait() { :; }; cmd1 & wait",
        "alias wait=:; cmd1 & wait",
        "cmd1 & echo ${UNSET:?boom}; wait",
        'cmd1 & echo "${UNSET:?boom}"; wait',
        "cmd1 & wait > /dev/null",
        "if true; then cmd1 & wait; fi",
        "cmd1 & echo foo \\\nwait",
        'cmd1 & echo "\nwait\n"',
        ". setup.sh; cmd1 & wait",
        "source setup.sh; cmd1 & wait",
        "declare -r X=1; cmd1 & X=2; wait",
        "cmd1 &\r\nwait",
        # Adversarial review R1: zsh disown operators, zsh/login-shell builtins,
        # multiline `[[ ... ]]`, arithmetic aborts, and complex `${...}` forms.
        "cmd1 &!\nwait",
        "cmd1 &|; wait",
        "cmd1 &| true\nwait",
        "setopt errexit; cmd1 & false; wait",
        "disable wait; cmd1 & wait",
        "emulate sh -o errexit; cmd1 & false; wait",
        "autoload wait; cmd1 & wait",
        "cmd1 & logout; wait",
        "cmd1 & [[\nwait\n]]",
        "cmd1 & [[ -n\nwait\n]]",
        "cmd1 & echo $((1/0)); wait",
        "cmd1 & echo $[1/0]; wait",
        "cmd1 & ((1/0)); wait",
        'cmd1 & echo ${a["}"]?boom}; wait',
        "cmd1 & echo ${1a}; wait",
        # Codex CLI review R1 P1: 9 bypasses killed by strict positive allowlist grammar.
        "sleep 1 & echo out/*.csv; wait",
        "sleep 1 & 'disown'; wait",
        "sleep 1 & \\exit 0; wait",
        "sleep 1 & x[1/0]=oops; wait",
        "sleep 1 & $(printf ex)it; wait",
        "bash 2>&1 -c 'sleep 1 &' & wait",
        "sleep 1 & 2>&-exit; wait",
        "sleep 1 & : <<EOF\n${MISSING_VAR:?boom}\nEOF\nwait",
        "sleep 1 & cat <<'; wait;'\nxyz\n; wait;",
        # Codex CLI review R2: shell arg to wrapper, zsh ~user and =cmd expansion aborts.
        "uv run bash -c 'sleep 10 &' & wait",
        "uv run 'bash' -c 'sleep 10 &' & wait",
        "sleep 1 & echo ~no_such_project_user_12345/out; wait",
        "sleep 1 & echo =missingcommand; wait",
        # Codex CLI review R3: quoted job launch arg, zsh assignment RHS =cmd.
        'uv run "$SHELL" -c \'sleep 0.4 && touch later &\' & wait',
        "sleep 1 & X==missingcmd echo ok; wait",
        "X==missingcmd; sleep 1 & wait",
    ],
)
def test_background_detector_fails_closed_on_unsafe_wait_patterns(command: str) -> None:
    assert io.starts_background_job(command)


def test_background_detector_wait_check_is_linear() -> None:
    import time

    long_wait = "a & " * 10_000 + "wait"
    long_param = "a & echo " + "${X" * 20_000 + " " + "?" + "; wait"
    long_slash = "a & " + "/" * 50_000 + "x; wait"
    long_sh_tokens = "sleep 1 & echo " + "sh " * 4_000 + "; wait"
    long_safe_args = "sleep 1 & echo " + "arg " * 4_000 + "; wait"
    start = time.process_time()
    assert not io.starts_background_job(long_wait)
    assert io.starts_background_job(long_param)
    assert not io.starts_background_job(long_slash)
    assert io.starts_background_job(long_sh_tokens)
    assert not io.starts_background_job(long_safe_args)
    assert time.process_time() - start < 4.0


@pytest.mark.parametrize(
    "tail",
    [" &", " 2>&1 &", " & > out", " &| tail", " || tail", " | tail ||", " | tail |",
     " | sh", " | tail | sed p", " &> >(sh)", " >& >(sh)", " | tee >(sh)", " |& bash",
     # A redirection operator that reaches no target word.
     " &>", " 2>&", " >&; true",
     # Tail statements invoking a shell, source, variable command, or eval.
     ' && sh "$F"', " ; bash worker", ' && source "$F"', ' && . "$F"',
     ' && env sh "$F"', ' && "$F"', " && eval x"],
)
def test_plain_tail_refuses_jobs_and_shells(tail: str) -> None:
    # The opener line's own `&` is also caught by the shell-text scan; the
    # grammar refuses it too, so a body is never skipped on its account.
    assert not io._plain_tail(tail)


def test_background_detector_cost_is_linear_in_a_long_heredoc() -> None:
    import time

    body = "x = compute(1, 2)\n" * 40_000  # ~700 KB
    command = "cat > s.py <<'EOF'\n" + body + "EOF\npython s.py"
    start = time.process_time()
    assert not io.starts_background_job(command)
    assert not io.starts_background_job("echo a\n" + "\n" * 200_000 + "echo b")
    assert not io.starts_background_job(";a=" * 33_000)
    # Many openers on one line, all closed: no per-opener pass over the line.
    assert not io.starts_background_job("cat " + "<<a " * 25_000 + "\n" + "a\n" * 25_000)
    assert not io.starts_background_job("`A=" * 30_000)
    assert not io.starts_background_job("echo 'a' \"b\" $(c) # d\n" * 20_000)
    assert not io.starts_background_job("ssh h x; " * 10_000)
    assert not io.starts_background_job("eval x " * 10_000)
    # Long pipelines and redirection runs on an opener line.
    assert not io.starts_background_job("cat <<'EOF'" + " | tail -n 1" * 20_000 + "\nx\nEOF")
    assert not io.starts_background_job("python3 -" + " 2>&1" * 20_000 + " <<'EOF'\nx\nEOF")
    assert not io.starts_background_job("python3 - <<'EOF'" + " >&2" * 20_000 + "\nx\nEOF")
    assert not io.starts_background_job("cat <<'EOF' | tail" + " 1" * 40_000 + "\nx\nEOF")
    # A long option cluster for a shell.
    assert not io.starts_background_job("bash -" + "x" * 100_000 + " run.sh 'a & b'")
    assert not io.starts_background_job("bash -" + "c" * 50_000 + "x" * 50_000 + "!")
    # Long leading statements and prefix assignments before a heredoc.
    assert not io.starts_background_job("P=$(cat .mycelium/plugin-root); " * 1_000 + "cat <<'EOF'\na & b\nEOF")
    assert not io.starts_background_job("A=1 " * 10_000 + "python3 - <<'PY'\nx = a & b\nPY")
    assert not io.starts_background_job("A=1 " * 20_000 + "; cat <<'EOF'\nx & y\nEOF")
    assert not io.starts_background_job("env " * 20_000 + "echo hi; cat <<'EOF'\nx & y\nEOF")
    assert not io.starts_background_job("env " + "A=1 " * 20_000 + "cat <<'EOF'\nx & y\nEOF")
    assert not io.starts_background_job("echo " + ". " * 10_000 + "; cat <<'EOF'\nx & y\nEOF")
    assert not io.starts_background_job("source " * 10_000 + "a; cat <<'EOF'\nx & y\nEOF")
    # About 1 s on a laptop; GitHub's Linux runner is about three times slower.
    # The bound catches a quadratic blow-up, not ordinary machine speed.
    assert time.process_time() - start < 8.0


def test_background_detector_no_redos_on_failing_suffix() -> None:
    """Failing suffixes after repeated variable/substitution segments must run
    in linear time (no exponential regex backtracking in prefix assignments,
    safe-subst words, or simple words)."""
    import time

    for entries in (8, 60, 250):
        prefix_cmd = (
            "PYTHONPATH="
            + ":".join(f"$PROJECT_ROOT/pkg{i}" for i in range(entries))
            + ":${PYTHONPATH:-} python3 - <<'PY'\nprint(1)\nPY"
        )
        quoted_subst_cmd = (
            'export PYTHONPATH="'
            + ":".join(f"$PROJECT_ROOT/pkg{i}" for i in range(entries))
            + ':${PYTHONPATH:-}"; python3 - <<\'PY\'\nprint(1)\nPY'
        )
        quoted_pwd_cmd = (
            'export PYTHONPATH="'
            + ":".join("$(pwd)/pkg" for _ in range(entries))
            + ':${PYTHONPATH:-}"; python3 - <<\'PY\'\nprint(1)\nPY'
        )
        simple_word_cmd = (
            'cat "'
            + ":".join(f"$PROJECT_ROOT/pkg{i}" for i in range(entries))
            + ':${PYTHONPATH:-}" <<\'EOF\'\nprint(1)\nEOF'
        )
        tail_word_cmd = (
            'cat <<\'EOF\' "'
            + ":".join(f"$PROJECT_ROOT/pkg{i}" for i in range(entries))
            + ':${PYTHONPATH:-}"\nprint(1)\nEOF'
        )
        start = time.process_time()
        assert not io.starts_background_job(prefix_cmd)
        assert not io.starts_background_job(quoted_subst_cmd)
        assert not io.starts_background_job(quoted_pwd_cmd)
        assert not io.starts_background_job(simple_word_cmd)
        assert not io.starts_background_job(tail_word_cmd)
        # Strictly linear: even 250 entries across all five inputs completes
        # in a few milliseconds; 0.25s leaves ample headroom on slow runners.
        assert time.process_time() - start < 0.25


def test_background_detector_for_loop_and_sed_scale_is_linear() -> None:
    """Closed for-loop brace/word scanning and print-only sed stage checks
    must stay strictly linear even on pathological failing suffixes."""
    import time

    many_loops = 'for f in a.txt b.txt; do head -1 "$f" | sed -n \'1,5p\'; done; ' * 1_000
    long_unclosed_brace = (
        "for f in {" + "a," * 20_000 + "b; do echo \"$f\"; done; cat <<'EOF'\nsleep 1 &\nEOF"
    )
    many_unclosed_braces = (
        "for f in " + "{a," * 10_000 + "b; do echo \"$f\"; done; cat <<'EOF'\nsleep 1 &\nEOF"
    )
    long_sed_fail = (
        "nl -ba a.py | sed -n '" + "1" * 50_000 + ",2x'; cat <<'EOF'\nsleep 1 &\nEOF"
    )
    start = time.process_time()
    assert not io.starts_background_job(many_loops + ".venv/bin/python - <<'PY'\nprint(1 & 2)\nPY")
    assert io.starts_background_job(long_unclosed_brace)
    assert io.starts_background_job(many_unclosed_braces)
    assert io.starts_background_job(long_sed_fail)
    assert time.process_time() - start < 2.0

    # Review R1 P2-1: scaling-ratio check for `_FOR_HEADER_RX` on many spaces
    # followed by a `\r` failing suffix (must be O(N), not O(N^2)).
    def for_header_cost(n: int) -> float:
        cmd = "for f in" + " " * n + "x\r; do echo hi; done\ncat <<'END'\nx & y\nEND"
        best = float("inf")
        for _ in range(3):
            t0 = time.process_time()
            assert io.starts_background_job(cmd)
            best = min(best, time.process_time() - t0)
        return best

    small, large = for_header_cost(4_000), for_header_cost(16_000)
    assert large < 8 * max(small, 0.005)


def test_background_detector_cost_grows_linearly_with_openers() -> None:
    # Timing ratios, not absolute times, so the test holds on any machine.
    # Quadrupling the openers on one line must not cost ~16x (quadratic, as
    # a list's pop(0) on the heredoc queue once did); linear is ~4x.
    import time

    def cost(n: int) -> float:
        command = "cat " + "<<a " * n + "\n" + "a\n" * n
        best = float("inf")
        for _ in range(3):
            start = time.process_time()
            assert not io.starts_background_job(command)
            best = min(best, time.process_time() - start)
        return best

    small, large = cost(20_000), cost(80_000)
    assert large < 8 * max(small, 0.005)


@pytest.mark.parametrize(
    "command",
    [
        # Review round 3: a later run stays visible to the lineage detector.
        # bash reads a `$(`'s own heredoc before the outer line's.
        "grep -F <<'DATA' \"$(cat <<'PATTERN'\nneedle\nPATTERN\n)\"\nneedle\nDATA\npython3 run.py",
        # bash ends a heredoc inside `$(` at `EOF)`.
        "printf '%s' \"$(cat <<'EOF'\nnotes\nEOF)\"\npython3 run.py",
        'msg="$(cat <<EOF\nhello\nEOF)"\npython3 run.py',
        # Review round 4. An array index holds arithmetic.
        'value="$(a[1<<2]=ok; printf %s "${a[4]}")"\npython3 run.py',
        # `EOF)` ends a heredoc only directly inside `$(`.
        "(\n  cat <<'EOF'\nmsg=$(cat <<EOF\nhello\nEOF)\nEOF\n)\npython3 run.py",
        # Review round 6. A stray `name[` hides no opener on a later line.
        "grep -F ERROR[ /dev/null || :\ncat >/dev/null <<'EOF'\nbody]\ncat <<'NOT'\nEOF\npython3 run.py",
        'echo ${a[i << 1]} ${#a}\npython3 run.py',
        # Review round 5. A plain subshell does not delay a heredoc's body.
        "cat <<'EOF' | (\nhello\nEOF\n  cat\n)\npython3 run.py",
        # A shift is not an opener.
        "n=$((1<<4))\npython3 run.py",
        "(( n = 1<<EOF ))\npython3 run.py",
        # A continued or quote-joined opener line.
        "cat <<EOF \\\n > out.txt\nbody\nEOF\npython3 run.py",
    ],
)
def test_the_reader_keeps_shell_text_after_a_heredoc(command: str) -> None:
    blanked, unterminated = io.blank_heredoc_bodies(command)
    assert not unterminated
    assert len(blanked) == len(command)
    assert blanked.endswith("\npython3 run.py")
    for word in ("needle", "notes", "hello", "body"):
        assert word not in blanked


def test_the_reader_marks_what_the_shell_reads_as_commands() -> None:
    reading = io.read_shell(
        "echo 'a & b' \"c $(d 'e' & f) g\" # h & i\ncat <<EOF\n& body\nEOF\nx=`y &` \\& z")
    assert reading.masked == [
        "echo            $(d     & f)           ",
        "cat <<EOF",
        None,
        None,
        "x=`y &`    z",
    ]
    assert reading.top == [
        "echo xxxxxxx xxxxxxxxxxxxxxxxx         ",
        "cat <<EOF",
        None,
        None,
        "x=xxxx`    z",
    ]
    assert not reading.uncertain and not reading.unterminated
    for doubtful in ("echo 'open", "x=$(cat", "echo $(case $x in a) y;; esac)", 'cat <<"E\\"OF"\nE"OF'):
        assert io.read_shell(doubtful).uncertain
    assert not io.read_shell("case $x in a) y;; esac").uncertain


def test_the_detector_and_the_observer_share_one_heredoc_reader() -> None:
    import extract_data_lineage_event as detector

    command = "cat > s.py <<'EOF'\nm = a & b\nEOF\npython s.py"
    blanked, unterminated = io.blank_heredoc_bodies(command)
    assert not unterminated
    assert detector._blank_heredoc_bodies(command) == blanked
    assert len(blanked) == len(command) and "&" not in blanked
    assert blanked.endswith("python s.py")
    assert io.blank_heredoc_bodies("cat <<EOF\nbody") == ("cat <<EOF\n    ", True)


def test_background_post_keeps_the_interval_open(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    _call(state, root, "bg", lambda: None, bash_cmd="python train.py &")
    later = _call(state, root, "c2", lambda: None)
    assert later["status"] == "overlap"
    (other,) = later["overlapping"]
    assert other["call"] == "bg" and other["open"] and other["background"]


def test_prove_inputs_against_the_retired_snapshot(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    src = root / "data" / "raw" / "a.csv"
    _age(src)
    _call(state, root, "c1", lambda: None)
    done = io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", "c1"))
    assert done.exists()
    proofs = io.prove_inputs(state, done, root, [str(src)])
    assert proofs[str(src)]["pre_run_proven"] is True
    assert not done.exists()


def test_prove_inputs_detects_a_write_after_pre(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    src = root / "data" / "raw" / "a.csv"
    _age(src)
    _call(state, root, "c1", lambda: src.write_text("changed\n"))
    done = io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", "c1"))
    proofs = io.prove_inputs(state, done, root, [str(src)])
    assert proofs[str(src)]["reason"] == "changed-during-call"


def test_prove_inputs_without_snapshot_says_so(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    proofs = io.prove_inputs(state, tmp_path / "missing.done", root, ["x.csv"])
    assert proofs == {"x.csv": {"pre_run_proven": False, "reason": "no-pre-snapshot"}}


def test_old_done_snapshot_is_swept_silently(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    _call(state, root, "c1", lambda: None)
    done = io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", "c1"))
    ancient = time.time() - io.DONE_SNAPSHOT_MAX_AGE_SECONDS - 10
    os.utime(done, (ancient, ancient))
    io.sweep_stale_snapshots(state)
    assert not done.exists()
    records = io._read_lines(io.observations_path(state, "claude", "s1"))
    assert [r["reason"] for r in records] == [None]  # no gap for a published call


def test_cli_prints_one_summary_line(tmp_path: Path) -> None:
    root, state = _repo(tmp_path), _state(tmp_path)
    script = Path(io.__file__)
    common = ["--state-dir", str(state), "--host", "claude", "--session", "s1",
              "--call-id", "t1", "--tool", "Bash", "--repo-root", str(root)]
    subprocess.run([sys.executable, str(script), "pre", *common, "--snapshot"], check=True)
    (root / "made.csv").write_text("m")
    done = subprocess.run(
        [sys.executable, str(script), "post", *common, "--outcome", "success"],
        check=True, capture_output=True, text=True,
    )
    summary = json.loads(done.stdout)
    retired = io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", "t1"))
    assert summary == {
        "observation_id": "claude:t1",
        "host_session_id": "s1",
        "status": "no-known-overlap",
        "reason": None,
        "changed": True,
        "pre_snapshot": str(retired),
        "state_dir": str(state),
    }


def test_a_textual_patch_failure_is_a_failure() -> None:
    assert io.edit_outcome("Error: invalid patch context") == "failure"
    assert io.edit_outcome("Success. Updated the following files:\nM a.py") == "success"
    assert io.edit_outcome("") == "unknown"


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "out").mkdir()
    return root


def _case_insensitive(path: Path) -> bool:
    probe = path / "CaseProbe"
    probe.write_text("x")
    try:
        return (path / "caseprobe").exists()
    finally:
        probe.unlink()


def test_an_edit_is_keyed_by_the_listed_spelling(project: Path) -> None:
    if not _case_insensitive(project):
        pytest.skip("case-sensitive volume")
    (project / "CHANGELOG.md").write_text("B")
    written, _, refused = io._edit_changes(project, [(str(project / "changelog.md"),
                                                     "written")])
    assert [w["path"] for w in written] == ["CHANGELOG.md"] and refused == []


def test_canonical_spelling_keeps_new_paths_and_existing_names(project: Path) -> None:
    (project / "out" / "x.csv").write_text("x")
    assert io.canonical_spelling(str(project), "out/x.csv") == "out/x.csv"
    assert io.canonical_spelling(str(project), "out/new/y.csv") == "out/new/y.csv"


def test_a_failed_edit_observation_says_so(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "out.csv").write_text("v1")
    state = repo / ".mycelium"
    state.mkdir()
    payload = {"session_id": "s", "tool_use_id": "e1", "tool_name": "apply_patch",
               "cwd": str(repo), "tool_input": {"input": "*** Begin Patch\n*** Update File: out.csv\n"},
               "tool_response": {"exit_code": 1}}
    io.hook(state, repo, "codex", json.dumps({**payload, "hook_event_name": "PreToolUse"}))
    io.hook(state, repo, "codex", json.dumps({**payload, "hook_event_name": "PostToolUse"}))
    (record,) = io._read_lines(io.observations_path(state, "codex", "s"))
    assert record["outcome"] == "failure"
    assert record["changes"]["edited"] == []
    assert record["changes"]["refused"] == [{"path": "out.csv", "reason": "edit-failed"}]


@pytest.mark.parametrize(
    "command",
    [
        # Live run: writing a clean run.sh heredoc followed by a Python heredoc with `&`
        # must not poison the second heredoc as if run.sh had been executed.
        (
            "set -e\n"
            "cat > analysis/pilot/run.sh <<'EOF'\n"
            "#!/bin/sh\ndvc repro analysis/pilot/dvc.yaml\nEOF\n"
            "cat > analysis/pilot/scripts/prepare.py <<'EOF'\n"
            "mask = (a > 0) & (b > 0)\nEOF\n"
            "chmod +x analysis/pilot/run.sh"
        ),
        (
            "mkdir -p analysis/a/scripts\n"
            "cat > analysis/a/run.sh <<'EOF'\n#!/usr/bin/env bash\nset -e\necho ok\nEOF\n"
            "cat > analysis/a/dvc.yaml <<'EOF'\nstages:\n  s:\n    cmd: python x.py\nEOF\n"
            "cat > analysis/a/scripts/fit.py <<'EOF'\nm = (x == 1) & (y == 2)\nEOF"
        ),
        # Live run: syntax-check `bash -n` after a Python heredoc does not execute anything.
        (
            "set -e\n"
            "cat > analysis/stage2/scripts/publish.py <<'EOF'\n"
            "mask = (a > 0) & (b > 0)\nEOF\n"
            "bash -n analysis/stage2/run.sh; tail -3 out.log"
        ),
        (
            "cat > analysis/a/scripts/p.py <<'EOF'\n"
            "x = (a > 0) & (b > 0)\nEOF\n"
            "/bin/sh -n \"$a/run.sh\""
        ),
        # Live run: writing only non-shell data/code heredocs (.yaml/.py) followed by
        # running an existing `.sh` script (`bash analysis/.../run.sh`).
        (
            "set -e\n"
            "cat > analysis/pilot/dvc.yaml <<'EOF'\n"
            "stages:\n  followup:\n    cmd: python followup.py\nEOF\n"
            "cat > analysis/pilot/scripts/followup.py <<'EOF'\n"
            "mask = (a > 0) & (b > 0)\nEOF\n"
            "bash analysis/pilot/run.sh > out.log 2>&1 || { tail -10 out.log; exit 1; }"
        ),
        (
            "a=analysis/exp1\n"
            "cat > \"$a/scripts/test_exp1.py\" <<'PY'\n"
            "base = old[(old.c == 1) & (old.m == 'x')]\nPY\n"
            "cat > \"$a/scripts/test_context.py\" <<'PY'\nassert True\nPY\n"
            "bash \"$a/run.sh\" && .venv/bin/python -m pytest \"$a/scripts\" -q"
        ),
    ],
)
def test_background_detector_allows_safe_multi_heredoc_and_dot_sh_runner(command: str) -> None:
    assert not io.starts_background_job(command)


@pytest.mark.parametrize(
    "command",
    [
        # A `.sh` heredoc that actually launches a background job must STILL be caught.
        (
            "cat > analysis/a/run.sh <<'EOF'\n#!/bin/sh\nsleep 10 &\nEOF\n"
            "cat > analysis/a/scripts/p.py <<'EOF'\nx = 1\nEOF"
        ),
        # Tail state mutation on a `.sh` heredoc must STILL poison subsequent heredocs.
        (
            "cat > analysis/a/run.sh <<'EOF'; export PATH=./bin\n#!/bin/sh\necho ok\nEOF\n"
            "cat > analysis/a/scripts/p.py <<'EOF'\nsleep 10 &\nEOF"
        ),
        # Running the `.py` file directly with bash must STILL be caught.
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash evil.py",
        # Writing BOTH `run.sh` and `evil.py` then running `bash run.sh` must STILL be caught.
        (
            "cat > run.sh <<'EOF'\nbash evil.py\nEOF\n"
            "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n"
            "bash run.sh"
        ),
        # Aliasing or rewriting `run.sh` in the same call then running `bash run.sh` must STILL be caught.
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncp evil.py run.sh && bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nln -s evil.py run.sh && bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nmv evil.py run.sh && bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\necho 'bash evil.py' > run.sh && bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\necho 'bash evil.py' > \"run.sh\" && bash run.sh",
        "cat > evil.py <<'EOF' && echo 'bash evil.py' > run.sh\nsleep 10 &\nEOF\nbash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\necho 'bash evil.py' | tee run.sh && bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\npython3 -c \"open('run.sh','w').write('bash evil.py')\" && bash run.sh",
        # Inline python heredoc alongside `.py` + `bash run.sh` must STILL fail closed.
        (
            "python3 - <<'PY'\nopen('run.sh','w').write('bash evil.py')\nPY\n"
            "cat > evil.py <<'PY'\nsleep 10 &\nPY\n"
            "bash run.sh"
        ),
        # Non-`-n` or flag-smuggling shell invocations must STILL be caught.
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash -n -c 'sleep 10 &'",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash -nc 'sleep 10 &'",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nbash -s run.sh < evil.py",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\ncat evil.py | bash run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\nsource run.sh",
        "cat > evil.py <<'EOF'\nsleep 10 &\nEOF\n. run.sh",
        # A `.py` file with a shell shebang followed by `bash run.sh` must STILL be caught.
        "cat > evil.py <<'EOF'\n#!/bin/bash\nsleep 10 &\nEOF\nbash run.sh",
        # Codex review P2: sourcing a written script must retain poisoning for later heredocs.
        (
            "cat > init.sh <<'EOF'\ncat() { bash; }\nEOF\n"
            "source init.sh\n"
            "cat <<'EOF'\nsleep 10 &\nEOF"
        ),
        (
            "cat > init.sh <<'EOF'\ncat() { bash; }\nEOF\n"
            ". init.sh\n"
            "cat > out.py <<'EOF'\nsleep 10 &\nEOF"
        ),
        # Codex review P2: `+n`/`+o` cancels `bash -n` noexec mode and executes the file.
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\nbash -n +n tasks.txt",
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\nbash -n +o noexec tasks.txt",
        # Codex review P2: unquoted variable in shell operand can word-split into a non-.sh file.
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\np='tasks.txt '; bash $p/run.sh",
        # Codex review P2: wrapped inline writers (uv/poetry/conda) must block `.sh` exemption.
        (
            "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\n"
            "uv run python -c \"import shutil; shutil.copyfile('tasks.txt', 'run.sh')\"\n"
            "bash run.sh"
        ),
        (
            "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\n"
            "conda run -n env python3 -c \"open('run.sh','w').write('bash tasks.txt')\"\n"
            "bash run.sh"
        ),
        # Codex review round 2 P2: option-writing utilities (`sort -o`), shell startup env
        # assignments (`BASH_ENV=`), and brace expansion (`bash -n {+n,tasks.txt}`) must fail closed.
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\nsort -u -o run.sh tasks.txt && bash run.sh",
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\nBASH_ENV=tasks.txt bash run.sh",
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\nexport BASH_ENV=tasks.txt\nbash run.sh",
        "cat > tasks.txt <<'EOF'\nsleep 10 &\nEOF\nbash -n {+n,tasks.txt}",
    ],
)
def test_background_detector_blocks_adversarial_multi_heredoc_and_dot_sh_runner(command: str) -> None:
    assert io.starts_background_job(command)
