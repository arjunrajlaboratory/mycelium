"""Unit tests for safe `.done` Pre-snapshot cleanup in extract_data_lineage_event.py."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_data_lineage_event as ev  # noqa: E402
import io_observer as io  # noqa: E402
import lineage_redact as lr  # noqa: E402


def _make_done_snapshot(state: Path, host: str = "claude", session: str = "s1", call_id: str = "c1") -> Path:
    snap = io.snapshot_path(state, host, session, call_id)
    done = io.done_snapshot_path(snap)
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_bytes(b"retired-snapshot")
    return done


def _init_repo_with_analysis(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "data").mkdir()
    (repo / "data" / "in.csv").write_text("a\n1\n", encoding="utf-8")
    (repo / "analysis.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv')\n",
        encoding="utf-8",
    )
    state = repo / ".mycelium"
    state.mkdir()
    return repo, state


def test_discard_retired_snapshot_deletes_valid_done_file(tmp_path: Path) -> None:
    state = tmp_path / ".mycelium"
    done = _make_done_snapshot(state)
    assert done.exists()

    args = argparse.Namespace(
        observation={"pre_snapshot": str(done), "state_dir": str(state)}
    )
    ev._discard_retired_snapshot(args)
    assert not done.exists()

    # Calling the path helper again on the already-deleted file returns False cleanly.
    assert ev._discard_retired_snapshot_path(str(done), str(state)) is False


def test_discard_retired_snapshot_refuses_non_done_suffix(tmp_path: Path) -> None:
    state = tmp_path / ".mycelium"
    snap = io.snapshot_path(state, "claude", "s1", "c1")
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_bytes(b"active-snap")

    assert ev._discard_retired_snapshot_path(str(snap), str(state)) is False
    assert snap.exists()

    bare_done = snap.parent / ".done"
    bare_done.write_bytes(b"bare")
    assert ev._discard_retired_snapshot_path(str(bare_done), str(state)) is False
    assert bare_done.exists()


def test_discard_retired_snapshot_refuses_outside_and_top_level_pre(tmp_path: Path) -> None:
    state = tmp_path / ".mycelium"
    (state / "io" / "pre").mkdir(parents=True)
    (state / "io" / "other").mkdir(parents=True)

    # Directly under io/pre (not strictly beneath io/pre/<host>/<session>)
    top_pre = state / "io" / "pre" / "c1.done"
    top_pre.write_bytes(b"top")
    assert ev._discard_retired_snapshot_path(str(top_pre), str(state)) is False
    assert top_pre.exists()

    # Wrong depth under io/pre (depth 1 instead of <host>/<session>)
    depth1 = state / "io" / "pre" / "claude" / "c1.done"
    depth1.parent.mkdir(parents=True)
    depth1.write_bytes(b"depth1")
    assert ev._discard_retired_snapshot_path(str(depth1), str(state)) is False
    assert depth1.exists()

    # Sibling under io/other
    other = state / "io" / "other" / "c1.done"
    other.write_bytes(b"other")
    assert ev._discard_retired_snapshot_path(str(other), str(state)) is False
    assert other.exists()

    # Completely outside state_dir
    outside = tmp_path / "outside.done"
    outside.write_bytes(b"outside")
    assert ev._discard_retired_snapshot_path(str(outside), str(state)) is False
    assert outside.exists()


def test_discard_retired_snapshot_refuses_dotdot_traversal(tmp_path: Path) -> None:
    state = tmp_path / ".mycelium"
    (state / "io" / "pre" / "claude" / "s1").mkdir(parents=True)
    victim = state / "io" / "victim.done"
    victim.write_bytes(b"keep")
    outside_victim = tmp_path / "outside.done"
    outside_victim.write_bytes(b"keep")

    trav1 = str(state / "io" / "pre" / "claude" / ".." / ".." / "victim.done")
    trav2 = str(state / "io" / "pre" / "claude" / "s1" / ".." / ".." / ".." / ".." / ".." / "outside.done")

    assert ev._discard_retired_snapshot_path(trav1, str(state)) is False
    assert ev._discard_retired_snapshot_path(trav2, str(state)) is False
    assert victim.exists()
    assert outside_victim.exists()


def test_discard_retired_snapshot_refuses_symlink_file_and_dir(tmp_path: Path) -> None:
    state = tmp_path / ".mycelium"
    session_dir = state / "io" / "pre" / "claude" / "s1"
    session_dir.mkdir(parents=True)

    victim = tmp_path / "victim.done"
    victim.write_bytes(b"do-not-delete")
    link_done = session_dir / "link.done"
    os.symlink(victim, link_done)

    assert ev._discard_retired_snapshot_path(str(link_done), str(state)) is False
    assert link_done.is_symlink()
    assert victim.exists()

    # Directory named *.done must also be refused.
    dir_done = session_dir / "dir.done"
    dir_done.mkdir()
    assert ev._discard_retired_snapshot_path(str(dir_done), str(state)) is False
    assert dir_done.is_dir()

    # FIFO named *.done must also be refused without blocking.
    fifo_done = session_dir / "fifo.done"
    os.mkfifo(fifo_done)
    assert ev._discard_retired_snapshot_path(str(fifo_done), str(state)) is False
    assert fifo_done.exists()


@pytest.mark.parametrize("link_level", ["state", "io", "pre", "host", "session"])
def test_discard_retired_snapshot_refuses_symlinked_parent_chain(
    tmp_path: Path, link_level: str
) -> None:
    outside = tmp_path / "outside_target"
    outside.mkdir()
    state = tmp_path / ".mycelium"

    if link_level == "state":
        target = outside / "io" / "pre" / "claude" / "s1"
        target.mkdir(parents=True)
        victim = target / "c1.done"
        victim.write_bytes(b"keep")
        os.symlink(outside, state)
    elif link_level == "io":
        state.mkdir()
        target = outside / "pre" / "claude" / "s1"
        target.mkdir(parents=True)
        victim = target / "c1.done"
        victim.write_bytes(b"keep")
        os.symlink(outside, state / "io")
    elif link_level == "pre":
        (state / "io").mkdir(parents=True)
        target = outside / "claude" / "s1"
        target.mkdir(parents=True)
        victim = target / "c1.done"
        victim.write_bytes(b"keep")
        os.symlink(outside, state / "io" / "pre")
    elif link_level == "host":
        (state / "io" / "pre").mkdir(parents=True)
        target = outside / "s1"
        target.mkdir(parents=True)
        victim = target / "c1.done"
        victim.write_bytes(b"keep")
        os.symlink(outside, state / "io" / "pre" / "claude")
    else:
        (state / "io" / "pre" / "claude").mkdir(parents=True)
        victim = outside / "c1.done"
        victim.write_bytes(b"keep")
        os.symlink(outside, state / "io" / "pre" / "claude" / "s1")

    candidate = state / "io" / "pre" / "claude" / "s1" / "c1.done"
    assert ev._discard_retired_snapshot_path(str(candidate), str(state)) is False
    assert victim.exists()


def test_discard_retired_snapshot_refuses_missing_or_malformed_inputs(tmp_path: Path) -> None:
    state = tmp_path / ".mycelium"
    done = _make_done_snapshot(state)

    assert ev._discard_retired_snapshot_path(str(done), None) is False
    assert ev._discard_retired_snapshot_path(str(done), "") is False
    assert ev._discard_retired_snapshot_path(None, str(state)) is False
    assert ev._discard_retired_snapshot_path("", str(state)) is False
    assert ev._discard_retired_snapshot_path(f"{done}\0", str(state)) is False
    assert ev._discard_retired_snapshot_path(str(done), f"{state}\0") is False
    assert done.exists()

    # _discard_retired_snapshot without state_dir refuses to unlink.
    args = argparse.Namespace(observation={"pre_snapshot": str(done)})
    ev._discard_retired_snapshot(args)
    assert done.exists()


def test_main_guarded_cleans_done_snapshot_on_crash_and_exits_70(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, state = _init_repo_with_analysis(tmp_path)
    io.pre(state, host="claude", session="s1", call_id="c1", tool="Bash", repo_root=repo, snapshot=True)
    io.post(
        state,
        host="claude",
        session="s1",
        call_id="c1",
        tool="Bash",
        repo_root=repo,
        bash_cmd="python3 analysis.py",
        outcome="success",
        bash_exit=0,
    )
    done = io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", "c1"))
    assert done.exists()

    summary = json.dumps(
        {
            "observation_id": "claude:c1",
            "host_session_id": "s1",
            "status": "no-known-overlap",
            "changed": False,
            "pre_snapshot": str(done),
            "state_dir": str(state),
        }
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("synthetic extractor crash")

    monkeypatch.setattr(ev, "_detect_scripts_with_cwd", _boom)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "extract_data_lineage_event.py",
            "--cwd",
            str(repo),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "python3 analysis.py",
            "--repo-root",
            str(repo),
            "--observation-json",
            summary,
        ],
    )

    rc = ev._main_guarded()
    err = capsys.readouterr().err
    assert rc == ev.EXIT_INTERNAL_ERROR == 70
    assert lr.EXTRACTOR_DIAG_PREFIX in err
    assert not done.exists()


def test_main_guarded_handles_equals_form_and_ignores_spoofed_bash_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / ".mycelium"
    done = _make_done_snapshot(state, call_id="eq1")
    summary = json.dumps({"pre_snapshot": str(done), "state_dir": str(state)})

    monkeypatch.setattr(ev, "main", lambda: (_ for _ in ()).throw(RuntimeError("crash")))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "extract_data_lineage_event.py",
            "--cwd",
            str(tmp_path),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "--observation-json",
            f"--observation-json={summary}",
        ],
    )

    assert ev._main_guarded() == ev.EXIT_INTERNAL_ERROR
    assert not done.exists()


def test_main_guarded_cleans_done_snapshot_with_abbreviated_obs_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Abbreviated `--obs` accepted by argparse must still clean up `.done` on crash."""
    repo, state = _init_repo_with_analysis(tmp_path)
    done = _make_done_snapshot(state, call_id="abbr1")
    summary = json.dumps({"pre_snapshot": str(done), "state_dir": str(state)})

    monkeypatch.setattr(
        ev,
        "_detect_scripts_with_cwd",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("abbreviated flag crash")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "extract_data_lineage_event.py",
            "--cwd",
            str(repo),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "python3 analysis.py",
            "--repo-root",
            str(repo),
            "--obs",
            summary,
        ],
    )

    rc = ev._main_guarded()
    err = capsys.readouterr().err
    assert rc == ev.EXIT_INTERNAL_ERROR == 70
    assert lr.EXTRACTOR_DIAG_PREFIX in err
    assert not done.exists()


def test_main_guarded_preserves_done_snapshot_on_check_execution_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = _init_repo_with_analysis(tmp_path)
    io.pre(state, host="claude", session="s1", call_id="c2", tool="Bash", repo_root=repo, snapshot=True)
    io.post(
        state,
        host="claude",
        session="s1",
        call_id="c2",
        tool="Bash",
        repo_root=repo,
        bash_cmd="python3 analysis.py",
        outcome="success",
        bash_exit=0,
    )
    done = io.done_snapshot_path(io.snapshot_path(state, "claude", "s1", "c2"))
    assert done.exists()

    summary = json.dumps(
        {
            "observation_id": "claude:c2",
            "host_session_id": "s1",
            "status": "no-known-overlap",
            "changed": False,
            "pre_snapshot": str(done),
            "state_dir": str(state),
        }
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "extract_data_lineage_event.py",
            "--cwd",
            str(repo),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "python3 analysis.py",
            "--check-execution",
            "--repo-root",
            str(repo),
            "--bash-exit",
            "0",
            "--observation-json",
            summary,
        ],
    )

    rc = ev._main_guarded()
    assert rc == 0
    assert done.exists()


def test_main_guarded_cleans_done_snapshot_on_check_execution_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, state = _init_repo_with_analysis(tmp_path)
    done = _make_done_snapshot(state, call_id="c3")
    summary = json.dumps({"pre_snapshot": str(done), "state_dir": str(state)})

    monkeypatch.setattr(
        ev,
        "_detect_scripts_with_cwd",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("detector boom")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "extract_data_lineage_event.py",
            "--cwd",
            str(repo),
            "--ts",
            "2026-12-13T00:00:00Z",
            "--bash-cmd",
            "python3 analysis.py",
            "--check-execution",
            "--repo-root",
            str(repo),
            "--observation-json",
            summary,
        ],
    )

    rc = ev._main_guarded()
    err = capsys.readouterr().err
    assert rc == 70
    assert lr.EXTRACTOR_DIAG_PREFIX in err
    assert not done.exists()


def test_apply_input_proofs_cleans_done_when_root_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / ".mycelium"
    done = _make_done_snapshot(state, call_id="rnone")
    monkeypatch.setattr(ev, "_record_root", lambda _args, _cwd: None)
    args = argparse.Namespace(
        observation={"pre_snapshot": str(done), "state_dir": str(state)},
        repo_root=None,
    )
    ev._apply_input_proofs([], args, tmp_path)
    assert not done.exists()


def test_apply_input_proofs_no_inputs_deletes_valid_and_refuses_unsafe(tmp_path: Path) -> None:
    repo, state = _init_repo_with_analysis(tmp_path)
    done = _make_done_snapshot(state, call_id="empty")
    args = argparse.Namespace(
        observation={"pre_snapshot": str(done), "state_dir": str(state)},
        repo_root=str(repo),
    )
    ev._apply_input_proofs([], args, repo)
    assert not done.exists()

    # Unsafe out-of-tree .done must NOT be unlinked when paths is empty.
    outside = tmp_path / "outside.done"
    outside.write_bytes(b"keep")
    unsafe_args = argparse.Namespace(
        observation={"pre_snapshot": str(outside), "state_dir": str(state)},
        repo_root=str(repo),
    )
    ev._apply_input_proofs([], unsafe_args, repo)
    assert outside.exists()


def test_apply_input_proofs_cleans_corrupt_done_and_on_prove_inputs_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = _init_repo_with_analysis(tmp_path)
    src = repo / "data" / "in.csv"

    # 1. Corrupt .done causes io_observer.prove_inputs -> read_snapshot -> None (early return).
    corrupt_done = _make_done_snapshot(state, call_id="corrupt")
    corrupt_done.write_bytes(b"not-valid-marshal")
    events = [{"inputs": [{"path": str(src), "sha256": "a" * 64}]}]
    args = argparse.Namespace(
        observation={"pre_snapshot": str(corrupt_done), "state_dir": str(state)},
        repo_root=str(repo),
    )
    ev._apply_input_proofs(events, args, repo)
    assert not corrupt_done.exists()

    # 2. Exception raised inside io_observer.prove_inputs still cleans .done and propagates.
    crash_done = _make_done_snapshot(state, call_id="prove-crash")
    monkeypatch.setattr(
        io,
        "prove_inputs",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("prove boom")),
    )
    args2 = argparse.Namespace(
        observation={"pre_snapshot": str(crash_done), "state_dir": str(state)},
        repo_root=str(repo),
    )
    with pytest.raises(RuntimeError, match="prove boom"):
        ev._apply_input_proofs([{"inputs": [{"path": str(src), "sha256": "a" * 64}]}], args2, repo)
    assert not crash_done.exists()
