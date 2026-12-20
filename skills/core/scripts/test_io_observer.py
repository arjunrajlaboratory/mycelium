"""Core of the observed-I/O recorder: scope walk, snapshot diff, stable hashing."""

from __future__ import annotations

import os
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


def _far_future(seconds: float = 30.0) -> float:
    return time.monotonic() + seconds


class _WallClock:
    """Stands in for the observer's ``time`` module with a wall clock the
    test sets, so "how long ago was this written" is decided by the test and
    not by how loaded the machine is. Everything else is the real module."""

    def __init__(self, now_ns: int) -> None:
        self.now_ns = now_ns

    def time_ns(self) -> int:
        return self.now_ns

    def __getattr__(self, name: str):
        return getattr(time, name)


# ---------- walk ----------


def test_walk_lists_files_including_gitignored_data(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / ".gitignore").write_text("data/\n")
    snap = io.walk(root)
    assert {"data/raw/a.csv", "analysis/fit.py", ".gitignore"} <= set(snap.entries)
    assert not snap.truncated and not snap.timed_out


@pytest.mark.parametrize(
    "excluded",
    [
        ".git/HEAD",
        ".mycelium/io/calls.ndjson",
        ".living/learnings.md",
        ".claude/worktrees/x/file.csv",
        ".codex/hooks.json",
        "node_modules/p/index.js",
        "analysis/__pycache__/fit.pyc",
        "analysis/.ipynb_checkpoints/n.ipynb",
        ".snakemake/log/x.log",
        "data/.DS_Store",
        "data/._a.csv",
    ],
)
def test_walk_skips_runtime_and_tooling_paths(tmp_path: Path, excluded: str) -> None:
    root = _repo(tmp_path)
    target = root / excluded
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x")
    assert excluded not in io.walk(root).entries


@pytest.mark.parametrize("marker", ["pyvenv.cfg", "conda-meta", ".git"])
def test_walk_skips_environments_and_nested_repositories(tmp_path: Path, marker: str) -> None:
    root = _repo(tmp_path)
    env = root / "envs" / "e"
    env.mkdir(parents=True)
    (env / marker).mkdir() if marker != "pyvenv.cfg" else (env / marker).write_text("")
    (env / "lib.py").write_text("x")
    entries = io.walk(root).entries
    assert "envs/e/lib.py" not in entries


def test_walk_does_not_follow_symlinked_directory_and_reports_it(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    outside = tmp_path / "volume"
    outside.mkdir()
    (outside / "big.bam").write_text("x")
    os.symlink(outside, root / "data" / "linked")
    snap = io.walk(root)
    assert not any(path.startswith("data/linked/") for path in snap.entries)
    assert {"path": "data/linked", "why": "symlink", "target": str(outside)} in snap.unwatched


def test_walk_entry_cap_marks_truncated(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    for index in range(20):
        (root / "data" / f"f{index}.txt").write_text("x")
    snap = io.walk(root, entry_cap=5)
    assert snap.truncated
    assert len(snap.entries) == 5


def test_whole_second_mtimes_do_not_make_a_device_coarse(tmp_path: Path) -> None:
    # Data copied with `cp -p` / `rsync -a` / `tar x` keeps whole-second
    # mtimes on a fine-grained filesystem; that must not widen the racy
    # window to two seconds.
    root = _repo(tmp_path)
    for path in root.rglob("*"):
        if path.is_file():
            os.utime(path, (1_700_000_000, 1_700_000_000))
    assert io.walk(root).coarse_devices == frozenset()


def test_walk_time_bound_marks_timed_out(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    snap = io.walk(root, seconds=-1)
    assert snap.timed_out


def test_scope_file_adds_excludes_and_ignores_escapes(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "scratch").mkdir()
    (root / "scratch" / "tmp.csv").write_text("x")
    (root / ".mycelium" / "io").mkdir(parents=True)
    (root / ".mycelium" / "io" / "scope").write_text("exclude scratch\nexclude ../etc\nbogus line\n")
    entries = io.walk(root).entries
    assert "scratch/tmp.csv" not in entries
    assert "data/raw/a.csv" in entries


# ---------- diff ----------


def test_diff_reports_created_modified_deleted_and_rename_candidate(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "data" / "old.csv").write_text("o\n")
    pre = io.walk(root).entries
    (root / "out.csv").write_text("new\n")
    (root / "data" / "raw" / "a.csv").write_text("a\n2\n3\n")
    (root / "analysis" / "fit.py").unlink()
    os.rename(root / "data" / "old.csv", root / "data" / "moved.csv")
    post = io.walk(root).entries
    result = io.diff(pre, post)
    assert "out.csv" in result.created
    assert result.modified == ["data/raw/a.csv"]
    assert "analysis/fit.py" in result.deleted
    assert ("data/old.csv", "data/moved.csv") in result.rename_candidates


def test_diff_between_identical_snapshots_is_empty(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    snap = io.walk(root).entries
    assert io.diff(snap, dict(snap)) == io.Diff([], [], [], [])


# ---------- snapshot round trip ----------


def test_snapshot_round_trip(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    snap = io.walk(root)
    (tmp_path / "state").mkdir()
    path = io.snapshot_path(tmp_path / "state", "claude", "sess-1", "toolu_1")
    io.write_snapshot(path, snap, {"call_id": "toolu_1"}, io_root=tmp_path / "state" / "io")
    loaded = io.read_snapshot(path)
    assert loaded is not None
    assert loaded[0].entries == snap.entries
    assert loaded[1] == {"call_id": "toolu_1"}


@pytest.mark.parametrize("bad", [".", "..", "a/b", "x" * 300, "é"])
def test_snapshot_path_components_never_escape(tmp_path: Path, bad: str) -> None:
    path = io.snapshot_path(tmp_path / "state", bad, bad, bad)
    assert path.resolve().is_relative_to((tmp_path / "state" / "io" / "pre").resolve())
    assert len(path.relative_to(tmp_path / "state" / "io" / "pre").parts) == 3


def test_corrupt_snapshot_reads_as_missing(tmp_path: Path) -> None:
    path = tmp_path / "x.snap"
    path.write_bytes(b"not marshal")
    assert io.read_snapshot(path) is None


def test_symlinked_snapshot_is_not_read(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (tmp_path / "state").mkdir()
    real = io.snapshot_path(tmp_path / "state", "claude", "s", "real")
    io.write_snapshot(real, io.walk(root), {}, io_root=tmp_path / "state" / "io")
    link = real.with_name("link.snap")
    os.symlink(real, link)
    assert io.read_snapshot(link) is None


# ---------- stable hashing ----------


def test_stable_hash_hashes_and_caches_a_settled_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a.csv"
    path.write_bytes(b"abc")
    written = os.lstat(path)
    write_ns = max(written.st_mtime_ns, written.st_ctime_ns)
    # Hashed inside the 10 ms racy window after the write: correct, but racy,
    # so the result is not cached. The clock is pinned 9 ms after the write
    # (inside the window, not at its edge, so a shrunken window fails): a
    # real clock read on a loaded machine can already be past the window.
    clock = _WallClock(write_ns + 9_000_000)
    monkeypatch.setattr(io, "time", clock)
    racy_cache: dict[str, str] = {}
    result, ident = io.stable_hash(
        path, None, deadline=_far_future(), cache={}, new_cache=racy_cache
    )
    assert result.status == "hashed"
    assert result.sha256 == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert racy_cache == {}
    clock.now_ns = write_ns + 1_000_000_000  # well past the fine-grained window
    settled_cache: dict[str, str] = {}
    again, _ = io.stable_hash(
        path, ident, deadline=_far_future(), cache={}, new_cache=settled_cache
    )
    assert again.sha256 == result.sha256
    assert settled_cache == {io._cache_key(ident): result.sha256}


def test_stable_hash_reuses_cache_for_same_identity(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_bytes(b"abc")
    ident = io.identity_of(os.lstat(path))
    cache = {io._cache_key(ident): "f" * 64}
    result, _ = io.stable_hash(path, ident, deadline=_far_future(), cache=cache, new_cache={})
    assert result == io.HashResult("f" * 64, "cached")


def test_stable_hash_refuses_a_file_changed_since_the_expected_identity(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_bytes(b"abc")
    ident = io.identity_of(os.lstat(path))
    path.write_bytes(b"abcd")
    result, _ = io.stable_hash(path, ident, deadline=_far_future(), cache={}, new_cache={})
    assert result.status == "unstable" and result.sha256 is None


def test_stable_hash_past_budget_is_pending_not_guessed(tmp_path: Path) -> None:
    path = tmp_path / "a.csv"
    path.write_bytes(b"abc")
    result, ident = io.stable_hash(
        path, None, deadline=time.monotonic() - 1, cache={}, new_cache={}
    )
    assert result == io.HashResult(None, "pending")
    assert ident is not None


@pytest.mark.parametrize("kind", ["symlink", "fifo", "missing"])
def test_stable_hash_never_reads_non_regular_paths(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "x"
    if kind == "symlink":
        (tmp_path / "t").write_text("x")
        os.symlink(tmp_path / "t", path)
    elif kind == "fifo":
        os.mkfifo(path)
    result, _ = io.stable_hash(path, None, deadline=_far_future(), cache={}, new_cache={})
    assert result.status == "unavailable"


def test_cache_round_trip(tmp_path: Path) -> None:
    io.flush_cache(tmp_path, {"1:2:3:4:5": "a" * 64})
    io.flush_cache(tmp_path, {"6:7:8:9:10": "b" * 64})
    assert io.load_cache(tmp_path) == {"1:2:3:4:5": "a" * 64, "6:7:8:9:10": "b" * 64}


# ---------- call journal ----------


def _pre(state: Path, call: str, **kw):
    return io.journal_event(state, "pre", call, host="claude", session="s1", tool="Bash", **kw)


def _post(state: Path, call: str, **kw):
    return io.journal_event(state, "post", call, host="claude", session="s1", tool="Bash", **kw)


def test_overlap_survives_the_other_call_finishing_first(tmp_path: Path) -> None:
    # A and B overlap; A finishes before B's Post. B must still list A.
    _pre(tmp_path, "A")
    _pre(tmp_path, "B")
    _post(tmp_path, "A")
    _, intervals, _ = _post(tmp_path, "B")
    assert [o["call"] for o in io.overlapping(intervals, "B")] == ["A"]
    assert [o["call"] for o in io.overlapping(intervals, "A")] == ["B"]


def test_sequential_calls_do_not_overlap(tmp_path: Path) -> None:
    _pre(tmp_path, "A")
    _post(tmp_path, "A")
    _pre(tmp_path, "B")
    _, intervals, _ = _post(tmp_path, "B")
    assert io.overlapping(intervals, "B") == []


def test_open_interval_overlaps_every_later_call(tmp_path: Path) -> None:
    _pre(tmp_path, "bg", background=True)
    _pre(tmp_path, "C")
    _, intervals, _ = _post(tmp_path, "C")
    (only,) = io.overlapping(intervals, "C")
    assert only["call"] == "bg" and only["open"] and only["background"]


def test_long_running_call_stays_open_past_two_hours(tmp_path: Path) -> None:
    # A Codex command that became a background terminal is never flagged at
    # Pre; closing it early would let its writes pass as another call's.
    start = time.time_ns()
    _pre(tmp_path, "long", now_ns=start)
    three_hours = start + 3 * 3600 * 1_000_000_000
    _, _, expired = _pre(tmp_path, "D", now_ns=three_hours)
    assert expired == []
    _, intervals, _ = _post(tmp_path, "D", now_ns=three_hours)
    assert [o["call"] for o in io.overlapping(intervals, "D")] == ["long"]


def test_open_call_expires_after_a_day_with_a_closed_end(tmp_path: Path) -> None:
    start = time.time_ns()
    _pre(tmp_path, "lost", now_ns=start)
    later = start + (io.OPEN_INTERVAL_MAX_SECONDS + 1) * 1_000_000_000
    _, _, expired = _pre(tmp_path, "D", now_ns=later)
    assert [i.call for i in expired] == ["lost"]
    _, intervals, _ = _post(tmp_path, "D", now_ns=later)
    assert io.overlapping(intervals, "D") == []


def test_turn_end_closes_this_sessions_foreground_calls_only(tmp_path: Path) -> None:
    _pre(tmp_path, "denied")
    _pre(tmp_path, "bg", background=True)
    io.journal_event(tmp_path, "pre", "other", host="claude", session="s2", tool="Bash")
    assert io.turn_end(tmp_path, host="claude", session="s1") == 1
    _pre(tmp_path, "next")
    _, intervals, _ = _post(tmp_path, "next")
    assert sorted(o["call"] for o in io.overlapping(intervals, "next")) == ["bg", "other"]


def test_compaction_keeps_open_intervals_and_a_monotonic_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 10)
    _pre(tmp_path, "keep-open")
    last = 0
    for index in range(20):
        seq, _, _ = _pre(tmp_path, f"c{index}")
        assert seq > last
        last = seq
        seq, _, _ = _post(tmp_path, f"c{index}")
        assert seq > last
        last = seq
    records = io._journal_records(io.journal_path(tmp_path))
    assert any(r["call"] == "keep-open" for r in records)
    # Everything closed after the open call started is still needed.
    assert len(records) >= 2


def test_compaction_drops_intervals_no_open_call_can_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 10)
    for index in range(30):
        _pre(tmp_path, f"c{index}")
        _post(tmp_path, f"c{index}")
    records = io._journal_records(io.journal_path(tmp_path))
    assert len(records) <= 11


def test_concurrent_journal_appends_lose_nothing(tmp_path: Path) -> None:
    import multiprocessing

    with multiprocessing.get_context("spawn").Pool(8) as pool:
        pool.starmap(_pre_only, [(str(tmp_path), f"p{i}") for i in range(64)])
    records = io._journal_records(io.journal_path(tmp_path))
    assert sorted(r["call"] for r in records) == sorted(f"p{i}" for i in range(64))
    assert len({r["seq"] for r in records}) == 64


def _pre_only(state: str, call: str) -> None:
    io.journal_event(Path(state), "pre", call, host="h", session="s", tool="Bash")


def test_symlinked_io_directory_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    os.symlink(outside, state / "io")
    with pytest.raises(OSError):
        _pre(state, "A")
    assert list(outside.iterdir()) == []


def test_racy_identity_detection() -> None:
    now = 10_000_000_000_000
    fresh = io.Identity(1, 2, 3, now - 1_000, now - 1_000, 0o100644)
    settled = io.Identity(1, 2, 3, now - 5_000_000_000, now - 5_000_000_000, 0o100644)
    assert io.is_racy(fresh, now, coarse=False)
    assert not io.is_racy(settled, now, coarse=False)
    one_second_ago = io.Identity(1, 2, 3, now - 1_000_000_000, now - 1_000_000_000, 0o100644)
    assert io.is_racy(one_second_ago, now, coarse=True)


def test_scope_checks_are_not_quadratic() -> None:
    unwatched = [{"path": f"ex{i}/sub", "why": "scope-exclude"} for i in range(3000)]
    prefixes = io.unwatched_prefixes(unwatched)
    paths = [f"keep{i}/a/b/file.csv" for i in range(3000)]
    lookups = {"contains": 0, "iterated": 0}

    class CountingPrefixes(frozenset):
        def __contains__(self, item: object) -> bool:
            lookups["contains"] += 1
            return frozenset.__contains__(self, item)

        def __iter__(self):
            lookups["iterated"] += 1
            return frozenset.__iter__(self)

    counted = CountingPrefixes(prefixes)
    statuses = [io.watch_status(p, counted) for p in paths]
    # Counted, not timed: each path costs one set lookup per ancestor (its
    # depth, 4 here) and never a scan of the 3000 unwatched entries.
    assert lookups["iterated"] == 0
    assert lookups["contains"] <= 4 * len(paths)
    assert set(statuses) == {"watched"}
    assert io.watch_status("ex7/sub/f.csv", prefixes) == "unwatched"
    assert io.watch_status("ex7/subway.csv", unwatched) == "watched"


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "out").mkdir()
    return root


def bash(project: Path, call: str, action=None, *, background: bool = False) -> dict:
    """One real Bash call through the observer's Pre and Post."""
    state = project / ".mycelium"
    io.pre(state, host="claude", session="s1", call_id=call, tool="Bash",
           repo_root=project, snapshot=True, background=background)
    if action:
        action()
    return io.post(state, host="claude", session="s1", call_id=call, tool="Bash",
                   repo_root=project, outcome="success", bash_exit=0, background=background)


def write_x(project: Path, content: str):
    return lambda: (project / "out" / "x").write_text(content)


def test_every_new_observation_records_identity(project: Path) -> None:
    observation = bash(project, "c1", write_x(project, "A"))
    (created,) = observation["changes"]["created"]
    assert set(created["after"]["identity"]) == {"dev", "ino", "size", "mtime_ns", "ctime_ns"}
    assert created["after"]["identity"]["ino"] == os.lstat(project / "out" / "x").st_ino


def test_an_unreadable_root_claims_no_deletions(project: Path, monkeypatch) -> None:
    state = project / ".mycelium"
    (project / "out" / "x").write_text("A")
    io.pre(state, host="claude", session="s1", call_id="c1", tool="Bash",
           repo_root=project, snapshot=True)
    real_scandir = os.scandir
    root = os.path.realpath(project)

    def failing(path="."):
        if os.path.realpath(path) == root:
            raise PermissionError("listing denied")
        return real_scandir(path)

    monkeypatch.setattr(io.os, "scandir", failing)
    observation = io.post(state, host="claude", session="s1", call_id="c1", tool="Bash",
                          repo_root=project, outcome="success", bash_exit=0)
    assert observation["status"] == "unavailable"
    assert observation["reason"] == "post-root-unreadable"


@pytest.fixture()
def project_2(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium" / "io").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "out").mkdir()
    return root


@pytest.mark.parametrize("spelling", ["./data", "data/.", "data//", "./data/"])
def test_a_scope_root_has_one_spelling(project_2: Path, spelling: str) -> None:
    (project_2 / "data" / "result.csv").write_text("r")
    (project_2 / ".mycelium" / "io" / "scope").write_text(f"root {spelling}\n")
    _, roots = io._scope_overrides(project_2)
    assert roots == ["data"]
    snap = io.walk(project_2)
    assert [p for p in snap.entries if p.endswith("result.csv")] == ["data/result.csv"]


@pytest.fixture()
def project_3(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium" / "io").mkdir(parents=True)
    (root / "skills" / "core").mkdir(parents=True)
    return root


def test_a_scope_root_in_another_case_walks_the_listed_spelling(project_3: Path) -> None:
    (project_3 / "skills" / "core" / "a.txt").write_text("a")
    if not io._case_insensitive(str(project_3.resolve())):
        pytest.skip("case-sensitive volume")
    (project_3 / ".mycelium" / "io" / "scope").write_text("root SKILLS/core\n")
    entries = io.walk(project_3).entries
    assert "skills/core/a.txt" in entries
    assert not any(p.startswith("SKILLS/") for p in entries)


def test_a_scope_root_through_a_link_is_not_walked(project_3: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "b.txt").write_text("b")
    os.symlink(outside, project_3 / "linked")
    (project_3 / ".mycelium" / "io" / "scope").write_text("root linked\n")
    assert not any(p.startswith("linked/") for p in io.walk(project_3).entries)


def test_an_uninspectable_entry_is_unwatched(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True)
    (root / "data" / "out.csv").write_text("x")
    real = os.DirEntry.stat if hasattr(os.DirEntry, "stat") else None
    assert real is not None
    original_scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self._e = entry
            self.name = entry.name
            self.path = entry.path

        def stat(self, follow_symlinks=True):
            if self.name == "out.csv":
                raise PermissionError("search denied")
            return self._e.stat(follow_symlinks=follow_symlinks)

    class Wrapper:
        def __init__(self, it):
            self._it = it

        def __iter__(self):
            return (Entry(e) for e in self._it)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._it.close()

    monkeypatch.setattr(io.os, "scandir", lambda p: Wrapper(original_scandir(p)))
    snap = io.walk(root)
    assert "data/out.csv" not in snap.entries
    assert io.watch_status("data/out.csv", snap.unwatched) == "unwatched"


def test_a_digit_named_checkout_is_probed_through_its_parent(tmp_path: Path) -> None:
    parent = tmp_path / "Projects"
    (parent / "12345").mkdir(parents=True)
    io._CASE_PROBES.clear()
    expected = (tmp_path / "projects").exists()
    assert io._case_insensitive(str((parent / "12345").resolve())) == expected


def test_a_scope_change_is_not_a_deletion(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "data" / "processed").mkdir(parents=True)
    (repo / "data" / "processed" / "x.csv").write_text("x")
    state = repo / ".mycelium"
    state.mkdir()
    io.pre(state, host="claude", session="s", call_id="c", tool="Bash", repo_root=repo,
           snapshot=True)
    scope = state / "io" / "scope"
    scope.parent.mkdir(parents=True, exist_ok=True)
    scope.write_text("exclude data/processed\n")
    observation = io.post(state, host="claude", session="s", call_id="c", tool="Bash",
                          repo_root=repo, bash_cmd="true")
    changes = observation["changes"]
    if changes is None:  # the scope file itself made the walk unavailable: also no deletion
        return
    assert not any(e["path"] == "data/processed/x.csv" for e in changes["deleted"])
    assert "data/processed/x.csv" in changes.get("coverage_changed", [])


def test_note_evidence_is_call_scoped_sidecar_and_rejects_all_overlaps(tmp_path: Path) -> None:
    import session_file_changes as changes

    root = tmp_path / "repo"
    state = root / ".mycelium"
    notes = root / ".living"
    state.mkdir(parents=True)
    notes.mkdir(parents=True)
    key = ("codex", "session", "run-empty")

    # Empty initial .living/ ({}): creating the first reflection file earns credit.
    io.pre(
        state, host=key[0], session=key[1], call_id=key[2], tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    # Must NOT bloat calls.ndjson with inline note_hashes.
    journal_text = io.journal_path(state).read_text(encoding="utf-8")
    assert "note_hashes" not in journal_text
    assert io.note_hashes_path(state, *key).is_file()

    assert not changes.notes_during_bash(root, *key)
    (notes / "INDEX.md").write_text("machine generated", encoding="utf-8")
    assert not changes.notes_during_bash(root, *key)
    (notes / "learnings.md").write_text("first learning\n", encoding="utf-8")
    assert changes.notes_during_bash(root, *key)

    # Works even if io_observer.post() ran BEFORE post-action (parallel PostToolUse),
    # as long as no later call started after post_seq.
    io.post(state, host=key[0], session=key[1], call_id=key[2], tool="Bash", repo_root=root, bash_cmd="true")
    assert changes.notes_during_bash(root, *key)

    # Once a later call starts after own closed, fail closed (later call could have written the note).
    io.pre(
        state, host=key[0], session=key[1], call_id="run-next", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    assert not changes.notes_during_bash(root, *key)

    # Touch-only (unchanged bytes) does not earn credit; new finding file does.
    (notes / "learnings.md").touch()
    assert not changes.notes_during_bash(root, "codex", "session", "run-next")
    (notes / "findings").mkdir()
    (notes / "findings" / "study.md").write_text("a finding\n", encoding="utf-8")
    assert changes.notes_during_bash(root, "codex", "session", "run-next")
    assert not changes.notes_during_bash(root, "codex", "other", "run-next")
    assert not changes.notes_during_bash(root, "codex", "session", "other")

    # Concurrent call in the SAME session MUST fail closed (no cross-credit).
    io.pre(
        state, host="codex", session="session", call_id="concurrent-same-session", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    assert not changes.notes_during_bash(root, "codex", "session", "run-next")
    assert not changes.notes_during_bash(root, "codex", "session", "concurrent-same-session")


def test_note_evidence_rejects_foreign_overlap_symlink_and_size_caps(tmp_path: Path) -> None:
    import session_file_changes as changes

    root = tmp_path / "repo"
    state = root / ".mycelium"
    notes = root / ".living"
    state.mkdir(parents=True)
    notes.mkdir(parents=True)
    (notes / "decisions.md").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    assert changes.bash_note_hashes(root) is None
    (notes / "decisions.md").unlink()
    (notes / "decisions.md").symlink_to(__file__)
    assert changes.bash_note_hashes(root) is None
    (notes / "decisions.md").unlink()

    (notes / "learnings.md").write_text("v1\n", encoding="utf-8")
    key = ("claude", "s1", "c1")
    io.pre(
        state, host=key[0], session=key[1], call_id=key[2], tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    (notes / "learnings.md").write_text("v2\n", encoding="utf-8")
    assert changes.notes_during_bash(root, *key)

    # Tampered / symlinked sidecar fails closed.
    sidecar = io.note_hashes_path(state, *key)
    decoy = tmp_path / "decoy.json"
    decoy.write_text(sidecar.read_text(encoding="utf-8"), encoding="utf-8")
    sidecar.unlink()
    sidecar.symlink_to(decoy)
    assert not changes.notes_during_bash(root, *key)
    sidecar.unlink()
    sidecar.write_text(decoy.read_text(encoding="utf-8"), encoding="utf-8")
    assert changes.notes_during_bash(root, *key)

    # Foreign-session overlap fails closed.
    io.pre(state, host="claude", session="other", call_id="c-other", tool="Bash")
    assert not changes.notes_during_bash(root, *key)


def test_note_evidence_rejects_unjournaled_open_compaction_and_hash_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import session_file_changes as changes

    # 1. Unjournaled open-call marker (e.g. concurrent Pre journal lock timeout) fails closed.
    root1 = tmp_path / "repo-unjournaled"
    state1 = root1 / ".mycelium"
    (root1 / ".living").mkdir(parents=True)
    state1.mkdir(parents=True)
    (root1 / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")
    io.pre(
        state1, host="codex", session="s1", call_id="c1", tool="Bash",
        snapshot=True, repo_root=root1, command_checked=True,
    )
    (root1 / ".living" / "learnings.md").write_text("v2\n", encoding="utf-8")
    assert changes.notes_during_bash(root1, "codex", "s1", "c1")
    io.write_open_marker(state1, "codex", "s-other", "c-unreg", tool="Bash", background=False)
    assert not changes.notes_during_bash(root1, "codex", "s1", "c1")
    io.clear_open_marker(state1, "codex", "s-other", "c-unreg")
    assert changes.notes_during_bash(root1, "codex", "s1", "c1")

    # 2. Concurrent call starting DURING post-call note hashing is caught because
    #    markers/journal are validated AFTER hashing (matching io_observer.post()).
    real_hashes = changes.bash_note_hashes
    injected: list[bool] = []

    def _race_during_hash(repo_root: Path, *args, **kwargs):
        out = real_hashes(repo_root, *args, **kwargs)
        io.write_open_marker(state1, "codex", "s-race", "c-race", tool="Bash", background=False)
        injected.append(True)
        return out

    monkeypatch.setattr(changes, "bash_note_hashes", _race_during_hash)
    assert not changes.notes_during_bash(root1, "codex", "s1", "c1")
    assert injected == [True]
    assert io._open_marker_path(state1, "codex", "s-race", "c-race").is_file()
    monkeypatch.setattr(changes, "bash_note_hashes", real_hashes)
    io.clear_open_marker(state1, "codex", "s-race", "c-race")

    # 3. History spanning journal compaction fails closed even when the overlapping
    #    call that ended earlier was compacted away.
    root2 = tmp_path / "repo-compacted"
    state2 = root2 / ".mycelium"
    (root2 / ".living").mkdir(parents=True)
    state2.mkdir(parents=True)
    (root2 / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 2)
    io.pre(
        state2, host="codex", session="s1", call_id="cA", tool="Bash",
        snapshot=True, repo_root=root2, command_checked=True,
    )
    io.pre(
        state2, host="codex", session="s2", call_id="cB", tool="Bash",
        snapshot=True, repo_root=root2, command_checked=True,
    )
    (root2 / ".living" / "learnings.md").write_text("v2 from cB\n", encoding="utf-8")
    io.post(state2, host="codex", session="s2", call_id="cB", tool="Bash", repo_root=root2, bash_cmd="true")
    # Closing cA triggers compaction (len > 2), dropping cB and raising floor to cA.post_seq.
    io.post(state2, host="codex", session="s1", call_id="cA", tool="Bash", repo_root=root2, bash_cmd="true")
    assert not changes.notes_during_bash(root2, "codex", "s1", "cA")


def test_note_sidecar_retirement_sweep_and_custom_state_dir(tmp_path: Path) -> None:
    import session_file_changes as changes

    root = tmp_path / "repo-sweep"
    custom_state = root / "custom-state"
    (root / ".living").mkdir(parents=True)
    custom_state.mkdir(parents=True)
    (root / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")

    # Custom shared state_dir override works end-to-end.
    io.pre(
        custom_state, host="claude", session="s1", call_id="c1", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    live_sidecar = io.note_hashes_path(custom_state, "claude", "s1", "c1")
    done_sidecar = io.done_note_hashes_path(live_sidecar)
    assert live_sidecar.is_file() and not done_sidecar.exists()

    (root / ".living" / "learnings.md").write_text("v2\n", encoding="utf-8")
    assert not changes.notes_during_bash(root, "claude", "s1", "c1")  # wrong default state dir
    assert changes.notes_during_bash(root, "claude", "s1", "c1", state_dir=custom_state)

    # io.post() retires .notes.json -> .notes.json.done; parallel post-action still reads it.
    io.post(custom_state, host="claude", session="s1", call_id="c1", tool="Bash", repo_root=root, bash_cmd="true")
    assert not live_sidecar.exists() and done_sidecar.is_file()
    assert changes.notes_during_bash(root, "claude", "s1", "c1", state_dir=custom_state)

    # sweep_stale_snapshots() retires aged .notes.json.done and orphaned .notes.json.
    future = time.time() + io.DONE_SNAPSHOT_MAX_AGE_SECONDS + 10
    io.sweep_stale_snapshots(custom_state, now=future)
    assert not done_sidecar.exists()

    io.pre(
        custom_state, host="claude", session="s1", call_id="c-orphan", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    orphan_sidecar = io.note_hashes_path(custom_state, "claude", "s1", "c-orphan")
    assert orphan_sidecar.is_file()
    # Not swept before SNAPSHOT_MAX_AGE_SECONDS; swept once past SNAPSHOT_MAX_AGE_SECONDS.
    io.sweep_stale_snapshots(custom_state, now=time.time() + io.DONE_SNAPSHOT_MAX_AGE_SECONDS + 10)
    assert orphan_sidecar.is_file()
    io.sweep_stale_snapshots(custom_state, now=time.time() + io.SNAPSHOT_MAX_AGE_SECONDS + 10)
    assert not orphan_sidecar.exists()


def test_antigravity_pre_tool_use_withholds_note_recovery_and_skips_unused_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Antigravity excludes `.living/` edits from observed_edit_roots(), so Bash note
    recovery stays withheld (command_checked=False) and Pre skips writing an unused sidecar."""
    import json

    import antigravity_hooks as ag
    import session_file_changes as changes

    root = tmp_path / "ag-repo"
    (root / ".living").mkdir(parents=True)
    (root / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")
    cid = "11111111-1111-1111-1111-111111111111"
    state_dir = root / ".mycelium" / "antigravity-ide" / cid
    state_dir.mkdir(parents=True)
    (state_dir / "native-state.json").write_text(
        json.dumps(
            {
                "schema": ag.STATE_SCHEMA,
                "conversationId": cid,
                "turns": {
                    "1": {
                        "status": "active",
                        "actions": {},
                        "retries": 0,
                        "context": [],
                        "uncertain": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ag, "resolve_host", lambda _p, h: h)
    monkeypatch.setattr(ag, "identity", lambda _p: cid)
    monkeypatch.setattr(ag, "native_transcript", lambda _p, _c, _h: None)
    monkeypatch.setattr(ag, "transcript_records", lambda _t: [])
    monkeypatch.setattr(ag, "roots_for", lambda _p: [root])
    monkeypatch.setattr(ag, "preflight", lambda _r, _c: state_dir)
    monkeypatch.setattr(ag, "observer_state_dir", lambda r: r / ".mycelium")

    payload = {
        "stepIdx": 2,
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "python3 fit.py", "Cwd": str(root)},
        },
    }
    observed = ag.pre_tool_use(payload, "antigravity-ide")
    assert observed == [(root, f"{cid}-turn-1", ag.observer_call_id(2))]
    # No unused note sidecar created when command_checked is False.
    assert not io.note_hashes_path(
        root / ".mycelium", "antigravity-ide", f"{cid}-turn-1", ag.observer_call_id(2)
    ).exists()
    (root / ".living" / "learnings.md").write_text("v2\n", encoding="utf-8")
    assert not changes.notes_during_bash(
        root, "antigravity-ide", f"{cid}-turn-1", ag.observer_call_id(2)
    )

    # Close the Antigravity command interval so the cross-host checks below
    # isolate the Antigravity native-state.json gate rather than call overlap.
    io.post(
        root / ".mycelium", host="antigravity-ide", session=f"{cid}-turn-1",
        call_id=ag.observer_call_id(2), tool="Bash", repo_root=root, outcome="success",
    )

    # Cross-host safety: while an Antigravity turn is active in `.mycelium/antigravity-ide/`,
    # a concurrent Claude Bash call in the same checkout must not credit `.living/` changes
    # (Antigravity's edit observer excludes `.living/` from `calls.ndjson`).
    io.pre(
        root / ".mycelium", host="claude", session="s-cross-active", call_id="c-cross-active", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    (root / ".living" / "learnings.md").write_text("v3 during active ag turn\n", encoding="utf-8")
    assert not changes.notes_during_bash(root, "claude", "s-cross-active", "c-cross-active")
    io.post(
        root / ".mycelium", host="claude", session="s-cross-active", call_id="c-cross-active",
        tool="Bash", repo_root=root, outcome="success",
    )

    # Even if Antigravity closes its turn during the Claude call (updating native-state.json
    # mtime inside the call's window), Claude must still fail closed.
    io.pre(
        root / ".mycelium", host="claude", session="s-cross-recent", call_id="c-cross-recent", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    ns_file = state_dir / "native-state.json"
    ns_file.write_text(
        json.dumps(
            {
                "schema": ag.STATE_SCHEMA,
                "conversationId": cid,
                "turns": {
                    "1": {
                        "status": "accepted",
                        "actions": {},
                        "retries": 0,
                        "context": [],
                        "uncertain": False,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (root / ".living" / "learnings.md").write_text("v4 closed mid-call\n", encoding="utf-8")
    assert not changes.notes_during_bash(root, "claude", "s-cross-recent", "c-cross-recent")
    io.post(
        root / ".mycelium", host="claude", session="s-cross-recent", call_id="c-cross-recent",
        tool="Bash", repo_root=root, outcome="success",
    )

    # Once the accepted Antigravity turn's native-state.json is strictly older than
    # the new Claude call's start window, clean non-overlapping recovery succeeds again.
    old_ts = time.time() - 30.0
    os.utime(ns_file, (old_ts, old_ts))
    io.pre(
        root / ".mycelium", host="claude", session="s-cross-after", call_id="c-cross-after", tool="Bash",
        snapshot=True, repo_root=root, command_checked=True,
    )
    (root / ".living" / "learnings.md").write_text("v5 after ag finished\n", encoding="utf-8")
    assert changes.notes_during_bash(root, "claude", "s-cross-after", "c-cross-after")


def test_note_evidence_rejects_detached_writers_and_tracks_eligible_subproject_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import session_file_changes as changes

    # 1. Potentially active detached background writer (`bash notes.sh &`) fails closed
    #    even after its shell Post closed its journal interval — AND even after journal
    #    compaction drops that closed interval and raises floor to the foreground Pre!
    root_bg = tmp_path / "repo-detached"
    state_bg = root_bg / ".mycelium"
    (root_bg / ".living").mkdir(parents=True)
    state_bg.mkdir(parents=True)
    (root_bg / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 2)
    io.pre(
        state_bg, host="codex", session="s1", call_id="c-bg", tool="Bash",
        snapshot=True, repo_root=root_bg, background=True, detached=True, command_checked=True,
    )
    io.post(
        state_bg, host="codex", session="s1", call_id="c-bg", tool="Bash",
        repo_root=root_bg, background=True, bash_cmd="bash notes.sh &",
    )
    # This Pre triggers compaction (len > 2), dropping c-bg while preserving detached_wall_ns on floor.
    io.pre(
        state_bg, host="codex", session="s1", call_id="c-fg", tool="Bash",
        snapshot=True, repo_root=root_bg, command_checked=True,
    )
    records, _ = io._read_journal_strict(io.journal_path(state_bg))
    assert not any(r.get("call") == "c-bg" for r in records)
    assert any(r.get("ev") == "floor" and isinstance(r.get("unconfirmed_bg_wall_ns"), int) for r in records)
    (root_bg / ".living" / "learnings.md").write_text("from detached job\n", encoding="utf-8")
    assert not changes.notes_during_bash(root_bg, "codex", "s1", "c-fg")

    # 1b. Non-detached background call without a host task_id (`background=True, detached=False,
    #     task=None`) is ALSO blocked, while an aged (>OPEN_INTERVAL_MAX_SECONDS) retained
    #     detached record expires cleanly rather than disabling recovery forever.
    root_age = tmp_path / "repo-bg-age"
    state_age = root_age / ".mycelium"
    (root_age / ".living").mkdir(parents=True)
    state_age.mkdir(parents=True)
    (root_age / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 4000)
    io.pre(
        state_age, host="claude", session="s1", call_id="c-bg-notask", tool="Bash",
        snapshot=True, repo_root=root_age, background=True, detached=False, command_checked=True,
    )
    io.post(
        state_age, host="claude", session="s1", call_id="c-bg-notask", tool="Bash",
        repo_root=root_age, background=True, bash_cmd="python3 train.py",
    )
    io.pre(
        state_age, host="claude", session="s1", call_id="c-fg-after-bg", tool="Bash",
        snapshot=True, repo_root=root_age, command_checked=True,
    )
    (root_age / ".living" / "learnings.md").write_text("v2\n", encoding="utf-8")
    assert not changes.notes_during_bash(root_age, "claude", "s1", "c-fg-after-bg")

    # Backdate the closed background record by 48h: retained record expires at OPEN_INTERVAL_MAX_SECONDS.
    jpath = io.journal_path(state_age)
    import json as _json
    aged_lines = []
    old_ns = time.time_ns() - (io.OPEN_INTERVAL_MAX_SECONDS + 3600) * 10**9
    for line in jpath.read_text(encoding="utf-8").splitlines():
        rec = _json.loads(line)
        if rec.get("call") == "c-bg-notask":
            rec["wall_ns"] = old_ns
        aged_lines.append(_json.dumps(rec, sort_keys=True) + "\n")
    jpath.write_text("".join(aged_lines), encoding="utf-8")
    assert changes.notes_during_bash(root_age, "claude", "s1", "c-fg-after-bg")

    # 2. Eligible subproject notes on the session's path earn credit ONLY when also tracked
    #    by the active baseline Stop reads; sibling projects and root-only baselines do not.
    root_sub = tmp_path / "repo-sub"
    state_sub = root_sub / ".mycelium"
    (root_sub / ".living").mkdir(parents=True)
    (root_sub / "proj_a" / ".living").mkdir(parents=True)
    (root_sub / "proj_b" / ".living").mkdir(parents=True)
    state_sub.mkdir(parents=True)
    (root_sub / "proj_a" / ".living" / "learnings.md").write_text("a1\n", encoding="utf-8")
    (root_sub / "proj_b" / ".living" / "learnings.md").write_text("b1\n", encoding="utf-8")
    proj_a_dir = str(root_sub / "proj_a")
    root_only_bl = state_sub / "root-baseline.json"
    proj_a_bl = state_sub / "proj-a-baseline.json"
    changes.write_living_snapshot(root_sub, root_only_bl, session_dirs=())
    changes.write_living_snapshot(root_sub, proj_a_bl, session_dirs=(proj_a_dir,))
    io.pre(
        state_sub, host="claude", session="s1", call_id="c-sub", tool="Bash",
        snapshot=True, repo_root=root_sub, command_checked=True, session_dir=proj_a_dir,
    )
    # Updating sibling proj_b must NOT credit a proj_a session.
    (root_sub / "proj_b" / ".living" / "learnings.md").write_text("b2\n", encoding="utf-8")
    assert not changes.notes_during_bash(
        root_sub, "claude", "s1", "c-sub", session_dirs=(proj_a_dir,), session_baseline_path=proj_a_bl
    )
    # Updating proj_a when Stop's baseline started at repo root (root-only) must NOT credit.
    (root_sub / "proj_a" / ".living" / "learnings.md").write_text("a2\n", encoding="utf-8")
    assert not changes.notes_during_bash(
        root_sub, "claude", "s1", "c-sub", session_dirs=(proj_a_dir,), session_baseline_path=root_only_bl
    )
    # Updating eligible proj_a when Stop's baseline tracks proj_a DOES earn credit.
    assert changes.notes_during_bash(
        root_sub, "claude", "s1", "c-sub", session_dirs=(proj_a_dir,), session_baseline_path=proj_a_bl
    )

    # 3. A retained background interval that triggers journal compaction must NOT be baked
    #    into `floor.unconfirmed_bg_wall_ns`; once denied, later foreground recovery succeeds.
    root_ret = tmp_path / "repo-bg-retained"
    state_ret = root_ret / ".mycelium"
    (root_ret / ".living").mkdir(parents=True)
    state_ret.mkdir(parents=True)
    (root_ret / ".living" / "learnings.md").write_text("v1\n", encoding="utf-8")
    monkeypatch.setattr(io, "JOURNAL_COMPACT_LINES", 4)
    for i in range(4):
        io.pre(state_ret, host="claude", session="s1", call_id=f"c-pad-{i}", tool="Bash", snapshot=True, repo_root=root_ret, command_checked=True)
        io.post(state_ret, host="claude", session="s1", call_id=f"c-pad-{i}", tool="Bash", repo_root=root_ret, outcome="success")
    # Background Pre triggers compaction while itself being retained (`open`).
    io.pre(
        state_ret, host="claude", session="s1", call_id="c-bg-ret", tool="Bash",
        snapshot=True, repo_root=root_ret, background=True, detached=False, command_checked=True,
    )
    recs_ret, _ = io._read_journal_strict(io.journal_path(state_ret))
    floors_ret = [r for r in recs_ret if r.get("ev") == "floor"]
    assert floors_ret and all("unconfirmed_bg_wall_ns" not in r for r in floors_ret), floors_ret
    # Deny that retained background call: it never ran, so subsequent foreground recovery succeeds.
    refusal_tx = tmp_path / "refusal-tx.jsonl"
    refusal_tx.write_text(
        _json.dumps(
            {
                "type": "user",
                "sessionId": "s1",
                "isSidechain": False,
                "permissionDecision": {"decision": "reject", "source": "config"},
                "toolDenialKind": "user-rejected",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "c-bg-ret",
                            "is_error": True,
                            "content": "The user doesn't want to proceed with this tool use.",
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert io.close_denied(state_ret, host="claude", session="s1", transcript=str(refusal_tx)) == ["c-bg-ret"]
    io.pre(
        state_ret, host="claude", session="s1", call_id="c-fg-ok", tool="Bash",
        snapshot=True, repo_root=root_ret, command_checked=True,
    )
    (root_ret / ".living" / "learnings.md").write_text("v2 after denied bg\n", encoding="utf-8")
    assert changes.notes_during_bash(root_ret, "claude", "s1", "c-fg-ok")

    # 4. Special baseline files (e.g. a stale FIFO with no writer) must never block recovery:
    #    skipped completely when no nested roots apply, and rejected non-blockingly when nested.
    fifo_bl = state_ret / "fifo-baseline.json"
    os.mkfifo(fifo_bl)
    assert changes.notes_during_bash(
        root_ret, "claude", "s1", "c-fg-ok", baseline_path=fifo_bl
    )
    # With an eligible nested root, the FIFO baseline fails closed without blocking.
    assert not changes.notes_during_bash(
        root_sub, "claude", "s1", "c-sub", session_dirs=(proj_a_dir,), baseline_path=fifo_bl
    )

    # 5. Nested root matching uses filesystem identity (same_file) while keeping Pre spelling.
    sidecar_sub = io.note_hashes_path(state_sub, "claude", "s1", "c-sub")
    sc_data = _json.loads(sidecar_sub.read_text(encoding="utf-8"))
    # Rewrite baseline's nested_living_roots spelling to upper-case alias & confirm same_file match.
    alias_bl = state_sub / "alias-baseline.json"
    bl_data = _json.loads(proj_a_bl.read_text(encoding="utf-8"))
    bl_data["nested_living_roots"] = ["PROJ_A_ALIAS"]
    alias_bl.write_text(_json.dumps(bl_data), encoding="utf-8")
    import mycelium_guards as _mg
    real_same = _mg.same_file
    monkeypatch.setattr(
        _mg,
        "same_file",
        lambda a, b: True
        if {Path(a).name, Path(b).name} == {"proj_a", "PROJ_A_ALIAS"}
        else real_same(a, b),
    )
    assert changes.notes_during_bash(
        root_sub, "claude", "s1", "c-sub", session_dirs=(proj_a_dir,), baseline_path=alias_bl
    )
    monkeypatch.setattr(_mg, "same_file", real_same)
    assert sc_data["nested_roots"] == ["proj_a"]

    # 6. Bounded note-sidecar sweep respects max_entries instead of scanning unbounded files.
    state_sweep = tmp_path / "repo-sweep" / ".mycelium"
    notes_sess = state_sweep / "io" / "notes" / "claude" / "s-many"
    notes_sess.mkdir(parents=True, exist_ok=True)
    stale_t = time.time() - io.DONE_SNAPSHOT_MAX_AGE_SECONDS - 600
    for i in range(15):
        p = notes_sess / f"c-{i}.json.done"
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (stale_t, stale_t))
    io._sweep_stale_note_hashes(state_sweep, max_entries=5)
    remaining = list(notes_sess.glob("*.json.done"))
    # Host dir (1) + session dir (1) + 3 files = 5 scanned -> 12 remain untouched.
    assert len(remaining) == 12, len(remaining)
