"""Tests for streaming large NDJSON observation stores in extract_data_lineage.py."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_data_lineage as edl  # noqa: E402
import io_observer as io  # noqa: E402


def _make_obs(
    repo: Path,
    call_id: str,
    *,
    host: str = "codex",
    session: str = "s1",
    status: str = "no-known-overlap",
    reason: str | None = None,
    created: list[tuple[str, str]] | None = None,
    extra: dict | None = None,
) -> dict:
    cr = [
        {"path": p, "after": {"sha256": sha, "bytes": 10, "hash_status": "hashed"}}
        for p, sha in (created or [])
    ]
    rec = {
        "kind": "observation",
        "version": io.OBSERVATION_VERSION,
        "observation_id": f"{host}:{call_id}",
        "host": host,
        "host_session_id": session,
        "agent_id": None,
        "tool": "Bash",
        "repo_root": str(repo),
        "status": status,
        "reason": reason,
        "overlapping": [] if status == "no-known-overlap" else [{"call": "other"}],
        "outcome": "success",
        "bash_exit": 0,
        "journal": {"id": "j1", "pre_seq": 1, "post_seq": 2, "expired": False},
        "changes": {
            "created": cr,
            "modified": [],
            "deleted": [],
            "racy_unknown": [],
            "capped": False,
            "coverage_changed": [],
            "counts": {
                "created": len(cr),
                "modified": 0,
                "deleted": 0,
                "racy_unknown": 0,
            },
        },
        "scope": {"entries": 5, "truncated": False, "timed_out": False, "unwatched": []},
    }
    if extra:
        rec.update(extra)
    return rec


def _padding_line(idx: int, payload_bytes: int = 350_000) -> bytes:
    """One valid ~350 KB unrelated observation NDJSON line (matches large Codex stores)."""
    rec = {
        "kind": "observation",
        "version": io.OBSERVATION_VERSION,
        "observation_id": f"codex:pad_{idx}",
        "host": "codex",
        "host_session_id": "s1",
        "status": "no-known-overlap",
        "padding": "x" * payload_bytes,
    }
    return (json.dumps(rec) + "\n").encode("utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    (r / ".living" / "log" / "declared-steps" / "dvc").mkdir(parents=True)
    (r / ".mycelium" / "io" / "obs" / "codex").mkdir(parents=True)
    return r


def test_load_observations_streams_store_exceeding_32mb_without_dropping_records(
    repo: Path,
) -> None:
    """Regression for real >32 MiB Codex observation stores (e.g. 39.7 MiB):
    `_load_observations_for_skips` and `format_lineage_gap_from_stream` MUST
    stream past 32 MiB and reconcile matching skip observations cleanly."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    first_obs = _make_obs(repo, "c_start")
    mid_obs = _make_obs(repo, "c_mid")
    end_obs = _make_obs(repo, "c_end")

    pad = _padding_line(0, 350_000)
    with obs_path.open("wb") as handle:
        handle.write((json.dumps(first_obs) + "\n").encode("utf-8"))
        for idx in range(50):
            handle.write(pad.replace(b"pad_0", f"pad_a_{idx}".encode("ascii")))
        handle.write((json.dumps(mid_obs) + "\n").encode("utf-8"))
        for idx in range(50):
            handle.write(pad.replace(b"pad_0", f"pad_b_{idx}".encode("ascii")))
        handle.write((json.dumps(end_obs) + "\n").encode("utf-8"))

    assert obs_path.stat().st_size > 32 * 1024 * 1024

    skips = [
        {
            "kind": "skip",
            "skip_id": f"sk_{cid}",
            "skip_reason": "script-unreadable",
            "observation_id": f"codex:{cid}",
            "host_session_id": "s1",
        }
        for cid in ("c_start", "c_mid", "c_end")
    ]
    loaded = edl._load_observations_for_skips(skips, state_dir=repo / ".mycelium")
    assert set(loaded) == {("s1", "codex:c_start"), ("s1", "codex:c_mid"), ("s1", "codex:c_end")}

    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    events.write_text("\n".join(json.dumps(s) for s in skips) + "\n", encoding="utf-8")
    assert (
        edl.format_lineage_gap_from_stream(events, repo_root=repo, state_dir=repo / ".mycelium")
        == ""
    )


def test_join_observations_streams_large_store_and_prefers_real_over_unresolved(
    repo: Path,
) -> None:
    """`join_observations` also streams >32 MiB stores with O(1) memory, filters
    to wanted IDs, and prefers a real observation over a `call-unresolved` stub."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    unresolved = _make_obs(repo, "c_join", status="unavailable", reason="call-unresolved")
    real = _make_obs(repo, "c_join", status="no-known-overlap")
    pad = _padding_line(0, 350_000)

    with obs_path.open("wb") as handle:
        handle.write((json.dumps(unresolved) + "\n").encode("utf-8"))
        for idx in range(100):
            handle.write(pad.replace(b"pad_0", f"pad_j_{idx}".encode("ascii")))
        handle.write((json.dumps(real) + "\n").encode("utf-8"))

    assert obs_path.stat().st_size > 32 * 1024 * 1024

    warnings: list[str] = []
    obs_list, missing, unres = edl.join_observations(
        [{"observation_id": "codex:c_join", "observation_session": "s1"}],
        repo / ".mycelium" / "io" / "obs",
        str(repo),
        warnings,
    )
    assert missing == []
    assert unres == []
    assert len(obs_list) == 1
    assert obs_list[0]["status"] == "no-known-overlap"
    assert obs_list[0]["reason"] is None


def test_streaming_prefilter_handles_json_escapes_non_ascii_and_nested_decoys(
    repo: Path,
) -> None:
    """The fast byte pre-filter MUST never drop valid JSON representations:
    \\uXXXX escapes in keys or values, escaped slashes `\\/`, raw UTF-8 non-ASCII,
    and lines with earlier nested `\"observation_id\"` decoy strings."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")

    obs_val_u = _make_obs(repo, "call_u")
    line_val_u = json.dumps(obs_val_u).replace('"codex:call_u"', '"codex:\\u0063all_u"')

    obs_key_u = _make_obs(repo, "call_key_u")
    line_key_u = json.dumps(obs_key_u).replace('"observation_id"', '"\\u006fbservation_id"')

    obs_slash = _make_obs(repo, "dir/call_slash")
    line_slash = json.dumps(obs_slash).replace('"codex:dir/call_slash"', '"codex:dir\\/call_slash"')

    obs_utf8 = _make_obs(repo, "call_caf\u00e9")
    line_utf8 = json.dumps(obs_utf8, ensure_ascii=False)

    obs_decoy = _make_obs(
        repo,
        "call_after_decoy",
        extra={"aa_note": 'nested "observation_id":"codex:fake" decoy'},
    )
    line_decoy = json.dumps(obs_decoy, sort_keys=True)

    obs_path.write_bytes(
        ("\n".join([line_val_u, line_key_u, line_slash, line_utf8, line_decoy]) + "\n").encode(
            "utf-8"
        )
    )

    wanted_cids = [
        "call_u",
        "call_key_u",
        "dir/call_slash",
        "call_caf\u00e9",
        "call_after_decoy",
    ]
    skips = [
        {
            "kind": "skip",
            "skip_id": f"sk_{i}",
            "skip_reason": "script-unreadable",
            "observation_id": f"codex:{cid}",
            "host_session_id": "s1",
        }
        for i, cid in enumerate(wanted_cids)
    ]
    loaded = edl._load_observations_for_skips(skips, state_dir=repo / ".mycelium")
    assert set(loaded) == {("s1", f"codex:{cid}") for cid in wanted_cids}


def test_streaming_preserves_conflict_poisoning_across_32mb_boundary(repo: Path) -> None:
    """A conflicting duplicate observation past 32 MiB MUST poison the key to
    `_OBS_CONFLICT` so `format_lineage_gap_from_stream` fails closed."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    clean = _make_obs(repo, "c_conflict", status="no-known-overlap")
    dirty = _make_obs(
        repo,
        "c_conflict",
        status="no-known-overlap",
        created=[("out/secret.csv", hashlib.sha256(b"x").hexdigest())],
    )
    pad = _padding_line(0, 350_000)

    with obs_path.open("wb") as handle:
        handle.write((json.dumps(clean) + "\n").encode("utf-8"))
        for idx in range(100):
            handle.write(pad.replace(b"pad_0", f"pad_c_{idx}".encode("ascii")))
        handle.write((json.dumps(dirty) + "\n").encode("utf-8"))

    assert obs_path.stat().st_size > 32 * 1024 * 1024

    skip = {
        "kind": "skip",
        "skip_id": "sk_conf",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_conflict",
        "host_session_id": "s1",
    }
    loaded = edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium")
    assert loaded[("s1", "codex:c_conflict")] is edl._OBS_CONFLICT

    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    events.write_text(json.dumps(skip) + "\n", encoding="utf-8")
    msg = edl.format_lineage_gap_from_stream(events, repo_root=repo, state_dir=repo / ".mycelium")
    assert msg.startswith("LINEAGE GAP:")


def test_streaming_fails_closed_when_line_or_stream_exceeds_bounds(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a store hits either the per-line cap or the total-stream cap, the
    ENTIRE store MUST fail closed — never returning earlier partial matches
    whose later conflicting duplicate was unread."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    clean = _make_obs(repo, "c_bound")
    skip = {
        "kind": "skip",
        "skip_id": "sk_bound",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_bound",
        "host_session_id": "s1",
    }
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    events.write_text(json.dumps(skip) + "\n", encoding="utf-8")

    # 1. Oversized line after a clean first record -> fail closed on the whole store.
    monkeypatch.setattr(edl, "_MAX_OBS_LINE_BYTES", 2048)
    monkeypatch.setattr(edl, "_MAX_OBS_STORE_STREAM_BYTES", 64 * 1024)
    obs_path.write_bytes(
        (json.dumps(clean) + "\n").encode("utf-8") + _padding_line(1, 4096)
    )
    assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}
    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ).startswith("LINEAGE GAP:")

    # 2. Unterminated oversized line (no trailing newline) -> fail closed.
    obs_path.write_bytes(b"{" + b"a" * 3000)
    assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}

    # 3. Total stream exceeds `_MAX_OBS_STORE_STREAM_BYTES` even though every line fits -> fail closed.
    monkeypatch.setattr(edl, "_MAX_OBS_LINE_BYTES", 4096)
    monkeypatch.setattr(edl, "_MAX_OBS_STORE_STREAM_BYTES", 4096)
    obs_path.write_bytes(
        (json.dumps(clean) + "\n").encode("utf-8")
        + _padding_line(1, 1500)
        + _padding_line(2, 1500)
        + _padding_line(3, 1500)
    )
    assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}
    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ).startswith("LINEAGE GAP:")


def test_streaming_rejects_symlinks_fifos_and_directories(
    repo: Path, tmp_path: Path
) -> None:
    """Descriptor-pinned no-follow non-blocking open MUST reject symlinks,
    directories, and FIFOs without hanging."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    skip = {
        "kind": "skip",
        "skip_id": "sk_sec",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_sec",
        "host_session_id": "s1",
    }

    # 1. Symlink at obs_file
    outside = tmp_path / "outside.ndjson"
    outside.write_text(json.dumps(_make_obs(repo, "c_sec")) + "\n", encoding="utf-8")
    obs_path.symlink_to(outside)
    assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}
    obs_path.unlink()

    # 2. Directory at obs_file
    obs_path.mkdir()
    assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}
    obs_path.rmdir()

    # 3. FIFO at obs_file (must not block!)
    if hasattr(os, "mkfifo"):
        os.mkfifo(obs_path)
        assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}
        obs_path.unlink()


def test_streaming_skips_malformed_json_lines_and_handles_crlf(repo: Path) -> None:
    """Corrupted/partial lines (including lines that PASS the pre-filter, non-string
    observation_id, and deeply nested truncated JSON) and CRLF endings do not abort
    valid matches."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    obs1 = _make_obs(repo, "c_ok1")
    obs2 = _make_obs(repo, "c_ok2")
    obs_path.write_bytes(
        b"\r\n"
        + (json.dumps(obs1) + "\r\n").encode("utf-8")
        + b"{truncated json without closing brace\n"
        # Malformed JSON that PASSES the byte pre-filter (mentions a wanted ID)
        + b'{"kind":"observation","observation_id":"codex:c_ok1", BROKEN\n'
        # Non-string list/dict observation_id that PASSES the byte pre-filter (`\u` forces json.loads)
        + b'{"kind":"observation","observation_id":["codex:c_ok1"],"host_session_id":"s1","u":"\\u0061"}\n'
        + b'{"kind":"observation","observation_id":{"x":"codex:c_ok1"},"host_session_id":"s1","u":"\\u0061"}\n'
        + b"\xff\xfe invalid utf8\n"
        + (json.dumps(obs2) + "\r\n").encode("utf-8")
    )
    skips = [
        {
            "kind": "skip",
            "skip_id": f"sk_{cid}",
            "skip_reason": "script-unreadable",
            "observation_id": f"codex:{cid}",
            "host_session_id": "s1",
        }
        for cid in ("c_ok1", "c_ok2")
    ]
    loaded = edl._load_observations_for_skips(skips, state_dir=repo / ".mycelium")
    assert set(loaded) == {("s1", "codex:c_ok1"), ("s1", "codex:c_ok2")}


def test_r1_p1_1_manifest_and_state_dir_distinguishes_enoent_from_unsafe_dirs(
    repo: Path, tmp_path: Path
) -> None:
    """R1 P1 #1: When both `manifest_path` and `state_dir` are supplied:
    - Missing live store / missing `io` dir (strict ENOENT) preserves manifest records.
    - Non-directory `io` component, symlinked `state_dir`, or symlinked intermediate dir
      poisons matching manifest keys to `_OBS_CONFLICT` so reconciliation fails closed."""
    clean = _make_obs(repo, "c_m1")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"observations": [clean]}), encoding="utf-8")
    skip = {
        "kind": "skip",
        "skip_id": "sk_m1",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_m1",
        "host_session_id": "s1",
    }

    # 1. Missing live store (strict ENOENT) -> manifest record stands.
    empty_state = tmp_path / "empty_state"
    empty_state.mkdir()
    loaded_ok = edl._load_observations_for_skips(
        [skip], state_dir=empty_state, manifest_path=manifest
    )
    assert loaded_ok[("s1", "codex:c_m1")] == clean

    # 2. Non-directory `io` file -> poisons manifest key to `_OBS_CONFLICT`!
    bad_io_state = tmp_path / "bad_io_state"
    bad_io_state.mkdir()
    (bad_io_state / "io").write_text("not a dir\n", encoding="utf-8")
    loaded_bad_io = edl._load_observations_for_skips(
        [skip], state_dir=bad_io_state, manifest_path=manifest
    )
    assert loaded_bad_io[("s1", "codex:c_m1")] is edl._OBS_CONFLICT

    # 3. Symlinked intermediate `io/obs/codex` dir -> poisons manifest key to `_OBS_CONFLICT`!
    sym_mid_state = tmp_path / "sym_mid_state"
    (sym_mid_state / "io" / "obs").mkdir(parents=True)
    outside_dir = tmp_path / "outside_codex"
    outside_dir.mkdir()
    (sym_mid_state / "io" / "obs" / "codex").symlink_to(outside_dir)
    loaded_sym_mid = edl._load_observations_for_skips(
        [skip], state_dir=sym_mid_state, manifest_path=manifest
    )
    assert loaded_sym_mid[("s1", "codex:c_m1")] is edl._OBS_CONFLICT

    # 4. Symlinked `state_dir` -> poisons manifest key to `_OBS_CONFLICT`!
    sym_sd = tmp_path / "sym_sd"
    sym_sd.symlink_to(empty_state)
    loaded_sym_sd = edl._load_observations_for_skips(
        [skip], state_dir=sym_sd, manifest_path=manifest
    )
    assert loaded_sym_sd[("s1", "codex:c_m1")] is edl._OBS_CONFLICT


def test_r1_p1_2_repeated_matching_records_stay_bounded_in_memory(repo: Path) -> None:
    """R1 P1 #2: Repeated identical matching observations MUST deduplicate
    incrementally during streaming (O(unique keys) memory, not O(N matches))."""
    import tracemalloc

    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    big_obs = _make_obs(repo, "c_rep", extra={"blob": "z" * 4096})
    line = (json.dumps(big_obs) + "\n").encode("utf-8")
    with obs_path.open("wb") as handle:
        for _ in range(1500):  # ~6.8 MiB of matching duplicates
            handle.write(line)

    skip = {
        "kind": "skip",
        "skip_id": "sk_rep",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_rep",
        "host_session_id": "s1",
    }
    tracemalloc.start()
    try:
        loaded = edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert loaded[("s1", "codex:c_rep")] == big_obs
    # Unreduced accumulation of 1500 ~4.5 KB dicts took >10 MiB; incremental
    # reduction stays well under 2 MiB peak.
    assert peak < 2 * 1024 * 1024, f"peak memory too high: {peak}"


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_r1_p1_3_utf16_and_utf32_conflicting_records_poison_key(
    repo: Path, encoding: str
) -> None:
    """R1 P1 #3: Stripping the trailing NDJSON LF/CRLF delimiter before `json.loads`
    preserves UTF-16/UTF-32 conflict detection (matching `bytes.splitlines()`)."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    clean = _make_obs(repo, "c_enc")
    dirty = _make_obs(
        repo,
        "c_enc",
        created=[("out/secret.csv", hashlib.sha256(b"x").hexdigest())],
    )
    obs_path.write_bytes(
        (json.dumps(clean) + "\n").encode("utf-8")
        + json.dumps(dirty).encode(encoding)
        + b"\n"
    )
    skip = {
        "kind": "skip",
        "skip_id": "sk_enc",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_enc",
        "host_session_id": "s1",
    }
    loaded = edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium")
    assert loaded[("s1", "codex:c_enc")] is edl._OBS_CONFLICT


def test_r1_p2_surrogates_duplicate_keys_escaped_quotes_and_cross_session_isolation(
    repo: Path,
) -> None:
    """R1 P2 #2, #3, #5 + test coverage:
    - Unpaired surrogate in wanted ID never raises UnicodeEncodeError or leaks fd.
    - Duplicate JSON keys, actual nested `observation_id` keys, and escaped quotes
      in matching IDs all match through the pre-filter.
    - A record planted inside session `s1`'s store claiming `host_session_id == "s2"`
      cannot satisfy a skip belonging to session `s2`."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")

    obs_quote = _make_obs(repo, 'call_"quoted"')
    obs_nested = _make_obs(
        repo,
        "call_nested",
        extra={"aa_nested": {"observation_id": "codex:decoy"}},
    )
    obs_dup_key = _make_obs(repo, "call_dup_key")
    # Duplicate key where first value is decoy and second (winning) value is wanted
    raw_dup_key = (
        '{"observation_id":"codex:decoy",' + json.dumps(obs_dup_key)[1:]
    )
    obs_surrogate = _make_obs(repo, "call_\ud800surr")
    # Spoofed s2 record planted inside s1.ndjson sharing an observation_id requested by s1 AND s2
    # so `s1.ndjson` IS scanned with `codex:call_shared` in `store_wanted`, exercising `expected_session`.
    obs_spoof_s2 = _make_obs(repo, "call_shared", session="s2")
    obs_real_s1 = _make_obs(repo, "call_shared", session="s1")

    obs_path.write_bytes(
        (
            "\n".join(
                [
                    json.dumps(obs_quote),
                    json.dumps(obs_nested, sort_keys=True),
                    raw_dup_key,
                    json.dumps(obs_surrogate),  # escapes \ud800 as \\ud800
                    json.dumps(obs_spoof_s2),
                    json.dumps(obs_real_s1),
                ]
            )
            + "\n"
        ).encode("utf-8")
    )

    skips = [
        {
            "kind": "skip",
            "skip_id": "sk_q",
            "skip_reason": "script-unreadable",
            "observation_id": 'codex:call_"quoted"',
            "host_session_id": "s1",
        },
        {
            "kind": "skip",
            "skip_id": "sk_n",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_nested",
            "host_session_id": "s1",
        },
        {
            "kind": "skip",
            "skip_id": "sk_d",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_dup_key",
            "host_session_id": "s1",
        },
        {
            "kind": "skip",
            "skip_id": "sk_u",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_\ud800surr",
            "host_session_id": "s1",
        },
        {
            "kind": "skip",
            "skip_id": "sk_s1_shared",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_shared",
            "host_session_id": "s1",
        },
        {
            "kind": "skip",
            "skip_id": "sk_s2_spoof",
            "skip_reason": "script-unreadable",
            "observation_id": "codex:call_shared",
            "host_session_id": "s2",
        },
    ]
    loaded = edl._load_observations_for_skips(skips, state_dir=repo / ".mycelium")
    assert ("s1", 'codex:call_"quoted"') in loaded
    assert ("s1", "codex:call_nested") in loaded
    assert ("s1", "codex:call_dup_key") in loaded
    assert ("s1", "codex:call_\ud800surr") in loaded
    assert ("s1", "codex:call_shared") in loaded
    assert ("s2", "codex:call_shared") not in loaded


def test_r1_p2_cumulative_stream_cap_and_premature_eof_fail_closed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 P2 #1 + coverage:
    - Cumulative bytes exceeding `max_stream_bytes` (bypassing initial `fstat`
      check via simulated file growth) fails closed and discards earlier matches.
    - Premature EOF (`total_bytes < st_size`) fails closed and discards earlier matches."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    clean = _make_obs(repo, "c_eof")
    line1 = (json.dumps(clean) + "\n").encode("utf-8")
    pad = _padding_line(1, 1500)
    obs_path.write_bytes(line1 + pad + pad)
    real_size = obs_path.stat().st_size

    # 1. Premature EOF: simulated handle stops after line1 (< st_size) -> "unsafe".
    real_fdopen = os.fdopen

    class _ShortReader:
        def __init__(self, inner):
            self._inner = inner
            self._done = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._inner.close()

        def readline(self, limit: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return self._inner.readline(limit)

    monkeypatch.setattr(os, "fdopen", lambda fd, mode="rb": _ShortReader(real_fdopen(fd, mode)))
    collected: list[dict] = []
    status_short = edl._stream_obs_store(
        obs_path, on_record=collected.append, wanted_ids={"codex:c_eof"}
    )
    assert status_short == "unsafe"
    monkeypatch.setattr(os, "fdopen", real_fdopen)

    # 2. Cumulative stream cap: fstat reports small size (<= cap), actual stream exceeds cap -> "unsafe".
    real_fstat = os.fstat

    class _SmallStat:
        def __init__(self, st):
            self.st_mode = st.st_mode
            self.st_size = 100

    monkeypatch.setattr(os, "fstat", lambda fd: _SmallStat(real_fstat(fd)))
    collected2: list[dict] = []
    status_cap = edl._stream_obs_store(
        obs_path,
        on_record=collected2.append,
        wanted_ids={"codex:c_eof"},
        max_line_bytes=4096,
        max_stream_bytes=real_size - 10,
    )
    assert status_cap == "unsafe"


def test_r2_p2_recursion_error_fails_closed_and_join_enforces_session_and_io_symlink(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P2 #1, #2, #3:
    - RecursionError while parsing a store line or manifest MUST fail closed
      (never silently skip a deeply nested conflicting observation).
    - `join_observations` MUST reject observations with missing or null `host_session_id`.
    - `join_observations` MUST reject a symlinked `.mycelium/io` parent directory."""
    obs_path = io.observations_path(repo / ".mycelium", "codex", "s1")
    clean = _make_obs(repo, "c_rec")
    deep_line = (
        b'{"kind":"observation","observation_id":"codex:c_rec","host_session_id":"s1","d":'
        + (b"[" * 1200)
        + (b"]" * 1200)
        + b"}\n"
    )
    obs_path.write_bytes((json.dumps(clean) + "\n").encode("utf-8") + deep_line)
    skip = {
        "kind": "skip",
        "skip_id": "sk_rec",
        "skip_reason": "script-unreadable",
        "observation_id": "codex:c_rec",
        "host_session_id": "s1",
    }
    events = repo / ".mycelium" / "mycelium-data-events.tmp"
    events.write_text(json.dumps(skip) + "\n", encoding="utf-8")

    # Simulate RecursionError deterministically across all Python versions (3.11 and 3.14+).
    real_loads = json.loads

    def _boom_on_deep(raw, *args, **kwargs):
        if isinstance(raw, (bytes, bytearray)) and b"[[[[[" in raw:
            raise RecursionError("max recursion depth")
        if isinstance(raw, str) and "[[[[[" in raw:
            raise RecursionError("max recursion depth")
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(edl.json, "loads", _boom_on_deep)
    assert edl._load_observations_for_skips([skip], state_dir=repo / ".mycelium") == {}
    assert edl.format_lineage_gap_from_stream(
        events, repo_root=repo, state_dir=repo / ".mycelium"
    ).startswith("LINEAGE GAP:")

    # Manifest raising RecursionError also fails closed (poisons needed keys).
    bad_manifest = tmp_path / "deep_manifest.json"
    bad_manifest.write_bytes(b'{"observations":[' + deep_line.rstrip(b"\n") + b"]}\n")
    loaded_m = edl._load_observations_for_skips([skip], manifest_path=bad_manifest)
    assert loaded_m[("s1", "codex:c_rec")] is edl._OBS_CONFLICT
    monkeypatch.setattr(edl.json, "loads", real_loads)

    # R2 P2 #2: `join_observations` ignores missing/null `host_session_id` so it cannot
    # shadow a real session-scoped observation.
    no_sid = dict(_make_obs(repo, "c_join_sid"))
    del no_sid["host_session_id"]
    null_sid = dict(_make_obs(repo, "c_join_sid"), host_session_id=None)
    real_sid = _make_obs(
        repo,
        "c_join_sid",
        created=[("out/real.csv", hashlib.sha256(b"real").hexdigest())],
    )
    obs_path.write_bytes(
        ("\n".join(json.dumps(r) for r in (no_sid, null_sid, real_sid)) + "\n").encode("utf-8")
    )
    joined, missing, _ = edl.join_observations(
        [{"observation_id": "codex:c_join_sid", "observation_session": "s1"}],
        repo / ".mycelium" / "io" / "obs",
        str(repo),
        [],
    )
    assert missing == []
    assert len(joined) == 1
    assert joined[0]["host_session_id"] == "s1"
    assert len(joined[0]["changes"]["created"]) == 1

    # R2 P2 #3: `join_observations` rejects a symlinked `.mycelium/io` directory.
    sym_repo = tmp_path / "sym_io_repo"
    (sym_repo / ".mycelium").mkdir(parents=True)
    ext_io = tmp_path / "external_io"
    (ext_io / "obs" / "codex").mkdir(parents=True)
    (ext_io / "obs" / "codex" / "s1.ndjson").write_text(
        json.dumps(_make_obs(sym_repo, "c_ext")) + "\n", encoding="utf-8"
    )
    (sym_repo / ".mycelium" / "io").symlink_to(ext_io)
    joined_sym, missing_sym, _ = edl.join_observations(
        [{"observation_id": "codex:c_ext", "observation_session": "s1"}],
        sym_repo / ".mycelium" / "io" / "obs",
        str(sym_repo),
        [],
    )
    assert joined_sym == []
    assert missing_sym == ["codex:c_ext"]

