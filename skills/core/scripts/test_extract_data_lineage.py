"""Tests for extract_data_lineage.py — run with `python3 -m pytest test_extract_data_lineage.py -v`."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from extract_data_lineage import (  # noqa: E402
    SIZE_LIMIT_BYTES,
    build_manifest,
    enrich_file_record,
    extract,
    n_rows_if_tabular,
    normalize_event,
    sha256_file,
)


# ---------- sha256_file ----------


def test_sha256_file_matches_hashlib(tmp_path: Path) -> None:
    p = tmp_path / "x.bin"
    p.write_bytes(b"hello world")
    assert sha256_file(p) == hashlib.sha256(b"hello world").hexdigest()


def test_sha256_file_returns_none_for_missing(tmp_path: Path) -> None:
    assert sha256_file(tmp_path / "nope") is None


def test_sha256_file_returns_none_for_oversize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "big.bin"
    p.write_bytes(b"x" * 100)
    monkeypatch.setattr("extract_data_lineage.SIZE_LIMIT_BYTES", 10)
    assert sha256_file(p) is None


# ---------- n_rows_if_tabular ----------


def test_n_rows_csv(tmp_path: Path) -> None:
    p = tmp_path / "t.csv"
    p.write_text("a,b,c\n1,2,3\n4,5,6\n7,8,9\n", encoding="utf-8")
    assert n_rows_if_tabular(p) == 3


def test_n_rows_non_tabular_returns_none(tmp_path: Path) -> None:
    p = tmp_path / "x.png"
    p.write_bytes(b"\x89PNG")
    assert n_rows_if_tabular(p) is None


def test_n_rows_missing_file_returns_none(tmp_path: Path) -> None:
    assert n_rows_if_tabular(tmp_path / "nope.csv") is None


# ---------- enrich_file_record ----------


def test_enrich_computes_sha_when_missing(tmp_path: Path) -> None:
    p = tmp_path / "f.bin"
    p.write_bytes(b"data")
    rec = enrich_file_record({"path": str(p)})
    assert rec["sha256"] == hashlib.sha256(b"data").hexdigest()
    assert rec["size_bytes"] == 4


def test_enrich_preserves_existing_sha(tmp_path: Path) -> None:
    p = tmp_path / "f.bin"
    p.write_bytes(b"data")
    rec = enrich_file_record({"path": str(p), "sha256": "deadbeef"})
    assert rec["sha256"] == "deadbeef"


def test_enrich_marks_missing_files(tmp_path: Path) -> None:
    rec = enrich_file_record({"path": str(tmp_path / "ghost.bin")})
    assert rec.get("_missing") is True
    assert "sha256" not in rec


def test_enrich_marks_oversize(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "big.bin"
    p.write_bytes(b"x" * 50)
    monkeypatch.setattr("extract_data_lineage.SIZE_LIMIT_BYTES", 10)
    rec = enrich_file_record({"path": str(p)})
    assert rec.get("_skipped_too_large") is True
    assert rec.get("sha256") is None


def test_enrich_fills_n_rows_for_csv(tmp_path: Path) -> None:
    p = tmp_path / "t.csv"
    p.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    rec = enrich_file_record({"path": str(p)})
    assert rec["n_rows"] == 2


def test_enrich_no_path_returns_unchanged() -> None:
    rec = enrich_file_record({"comment": "no path"})
    assert rec == {"comment": "no path"}


# ---------- normalize_event ----------


def test_normalize_minimal_event_with_ts() -> None:
    warnings: list[str] = []
    e = normalize_event({"ts": "2026-05-26T12:00:00Z"}, warnings, 0)
    assert e is not None
    assert e["ts"] == "2026-05-26T12:00:00Z"
    assert e["inputs"] == []
    assert e["outputs"] == []
    assert "filters_detected" not in e  # v2: kept only where a record carried it
    assert e["agent_id"] is None
    assert warnings == []


def test_normalize_event_missing_ts_skipped() -> None:
    warnings: list[str] = []
    assert normalize_event({"bash_cmd": "x"}, warnings, 3) is None
    assert any("missing 'ts'" in w for w in warnings)


def test_normalize_non_dict_skipped() -> None:
    warnings: list[str] = []
    assert normalize_event("not a dict", warnings, 5) is None  # type: ignore[arg-type]
    assert any("not a JSON object" in w for w in warnings)


def test_normalize_computes_script_sha_when_missing(tmp_path: Path) -> None:
    script = tmp_path / "s.py"
    script.write_text("print('hi')\n", encoding="utf-8")
    warnings: list[str] = []
    e = normalize_event(
        {"ts": "2026-05-26T12:00:00Z", "script": str(script)},
        warnings,
        0,
    )
    assert e is not None
    assert e["script_sha256"] == hashlib.sha256(b"print('hi')\n").hexdigest()


def test_normalize_preserves_provided_script_sha() -> None:
    warnings: list[str] = []
    e = normalize_event(
        {"ts": "2026-05-26T12:00:00Z", "script": "x.py", "script_sha256": "abc"},
        warnings,
        0,
    )
    assert e is not None
    assert e["script_sha256"] == "abc"


def test_normalize_preserves_unresolved_lineage_metadata() -> None:
    warnings: list[str] = []
    e = normalize_event(
        {
            "ts": "2026-07-31T12:00:00Z",
            "script": "run.py",
            "io_detection": "unresolved",
            "lineage_warnings": ["Dynamic paths were not resolved."],
        },
        warnings,
        0,
    )

    assert e is not None
    assert e["io_detection"] == "unresolved"
    assert e["lineage_warnings"] == ["Dynamic paths were not resolved."]


def test_build_manifest_promotes_event_lineage_warnings() -> None:
    event = {
        "ts": "2026-07-31T12:00:00Z",
        "agent_id": None,
        "agent_type": None,
        "bash_cmd": "python run.py",
        "bash_exit": None,
        "bash_wall_s": None,
        "script": "run.py",
        "script_sha256": "abc",
        "script_source": None,
        "git_sha": None,
        "inputs": [],
        "outputs": [],
        "io_detection": "unresolved",
        "lineage_warnings": ["Dynamic paths were not resolved."],
        "filters_detected": [],
        "seeds_detected": [],
    }

    manifest = build_manifest([event], "sid", "/repo", [])

    assert manifest["n_actions"] == 1
    assert manifest["extraction_warnings"] == [
        "run.py: Dynamic paths were not resolved."
    ]


# ---------- build_manifest ----------


def test_build_manifest_empty_events() -> None:
    m = build_manifest([], "sid", "/repo", [])
    assert m["n_actions"] == 0
    assert m["actions"] == []
    assert m["started_at"] is None
    assert m["summary"]["unique_inputs"] == []


def test_build_manifest_orders_chronologically_and_dedupes() -> None:
    events = [
        {
            "ts": "2026-05-26T12:00:02Z",
            "agent_id": "abc",
            "agent_type": "general-purpose",
            "bash_cmd": "python b.py",
            "bash_exit": 0,
            "bash_wall_s": 3.0,
            "script": "b.py",
            "script_sha256": None,
            "script_source": None,
            "git_sha": "deadbeef",
            "inputs": [{"path": "data/x.parquet", "sha256": "aa"}],
            "outputs": [{"path": "out/y.parquet", "sha256": "bb"}],
            "filters_detected": [],
            "seeds_detected": [],
        },
        {
            "ts": "2026-05-26T12:00:01Z",
            "agent_id": None,
            "agent_type": None,
            "bash_cmd": "python a.py",
            "bash_exit": 0,
            "bash_wall_s": 1.0,
            "script": "a.py",
            "script_sha256": None,
            "script_source": None,
            "git_sha": "deadbeef",
            "inputs": [{"path": "data/x.parquet", "sha256": "aa"}],
            "outputs": [{"path": "out/z.parquet", "sha256": "cc"}],
            "filters_detected": ["df.query('a==1')"],
            "seeds_detected": [42],
        },
    ]
    m = build_manifest(events, "sid", "/repo", [])
    assert m["n_actions"] == 2
    assert m["actions"][0]["bash_cmd"] == "python a.py"
    assert m["actions"][1]["bash_cmd"] == "python b.py"
    assert m["started_at"] == "2026-05-26T12:00:01Z"
    assert m["ended_at"] == "2026-05-26T12:00:02Z"
    assert m["git_sha"] == "deadbeef"
    assert sorted(m["agents_seen"]) == ["abc", "main"]
    assert m["summary"]["total_wall_seconds"] == 4  # round(1.0 + 3.0) == 4
    assert m["summary"]["timed_action_count"] == 2
    assert m["summary"]["total_action_count"] == 2
    assert m["summary"]["known_exit_count"] == 2
    assert m["summary"]["failed_action_count"] == 0
    inputs = {r["path"] for r in m["summary"]["unique_inputs"]}
    outputs = {r["path"] for r in m["summary"]["unique_outputs"]}
    assert inputs == {"data/x.parquet"}  # deduped
    assert outputs == {"out/y.parquet", "out/z.parquet"}
    assert m["summary"]["scripts_executed"] == ["a.py", "b.py"]


def _minimal_event(ts: str, **overrides) -> dict:
    event = {
        "ts": ts,
        "agent_id": None,
        "agent_type": None,
        "bash_cmd": "python a.py",
        "bash_exit": None,
        "bash_wall_s": None,
        "script": "a.py",
        "script_sha256": None,
        "script_source": None,
        "git_sha": None,
        "inputs": [],
        "outputs": [],
        "filters_detected": [],
        "seeds_detected": [],
    }
    event.update(overrides)
    return event


def test_all_unknown_wall_times_report_null_total_not_zero() -> None:
    """Issue #69: missing host telemetry must not masquerade as a measured 0."""
    events = [
        _minimal_event("2026-08-07T12:00:00Z"),
        _minimal_event("2026-08-07T12:00:01Z"),
    ]
    m = build_manifest(events, "sid", "/repo", [])
    assert m["summary"]["total_wall_seconds"] is None
    assert m["summary"]["timed_action_count"] == 0
    assert m["summary"]["total_action_count"] == 2
    assert m["summary"]["known_exit_count"] == 0
    assert m["summary"]["failed_action_count"] == 0


def test_partial_wall_time_coverage_is_explicit() -> None:
    events = [
        _minimal_event("2026-08-07T12:00:00Z", bash_wall_s=2.4, bash_exit=0),
        _minimal_event("2026-08-07T12:00:01Z"),
        _minimal_event("2026-08-07T12:00:02Z", bash_wall_s=1.4, bash_exit=1),
    ]
    m = build_manifest(events, "sid", "/repo", [])
    assert m["summary"]["total_wall_seconds"] == 4  # round(2.4 + 1.4)
    assert m["summary"]["timed_action_count"] == 2
    assert m["summary"]["total_action_count"] == 3
    assert m["summary"]["known_exit_count"] == 2
    assert m["summary"]["failed_action_count"] == 1


def test_unknown_exit_is_not_interpreted_as_success_or_failure() -> None:
    events = [
        _minimal_event("2026-08-07T12:00:00Z", bash_exit=True),
        _minimal_event("2026-08-07T12:00:01Z", bash_wall_s=True),
    ]
    m = build_manifest(events, "sid", "/repo", [])
    assert m["summary"]["known_exit_count"] == 0
    assert m["summary"]["failed_action_count"] == 0
    assert m["summary"]["timed_action_count"] == 0
    assert m["summary"]["total_wall_seconds"] is None


def test_empty_manifest_reports_no_fabricated_telemetry() -> None:
    m = build_manifest([], "sid", "/repo", [])
    assert m["summary"]["total_wall_seconds"] is None
    assert m["summary"]["timed_action_count"] == 0
    assert m["summary"]["total_action_count"] == 0


def test_build_manifest_excludes_redacted_placeholder_from_unique_io(
    tmp_path: Path,
) -> None:
    """Missing/un-evidenced inputs and outputs are redacted to `<v>` on the
    action record by commit_event(), but must not leak into summary
    unique_inputs / unique_outputs as a bogus `<v>` path."""
    real_in = "a" * 64
    real_out = "b" * 64
    events_file = tmp_path / "events.ndjson"
    _write_events(
        events_file,
        [
            {
                "ts": "2026-12-20T14:00:00Z",
                "bash_cmd": "python3 run.py",
                "bash_exit": 0,
                "script": str(tmp_path / "run.py"),
                "script_sha256": "c" * 64,
                "inputs": [
                    {
                        "path": str(tmp_path / "data" / "real.csv"),
                        "rel_path": "data/real.csv",
                        "sha256": real_in,
                    },
                    {
                        "path": str(tmp_path / "data" / "missing_token.csv"),
                        "rel_path": "data/missing_token.csv",
                        "_missing": True,
                        "source": "inferred-static",
                    },
                ],
                "outputs": [
                    {
                        "path": str(tmp_path / "out" / "real.parquet"),
                        "rel_path": "out/real.parquet",
                        "sha256": real_out,
                    },
                    {
                        "path": str(tmp_path / "out" / "missing.parquet"),
                        "rel_path": "out/missing.parquet",
                        "_missing": True,
                        "source": "inferred-static",
                    },
                ],
            }
        ],
    )
    m = extract(events_file, "2026-12-20-001", str(tmp_path))
    action = m["actions"][0]
    assert any(r.get("path") == "<v>" for r in action["inputs"])
    assert any(r.get("path") == "<v>" for r in action["outputs"])
    assert m["summary"]["unique_inputs"] == [
        {"path": str(tmp_path / "data" / "real.csv"), "sha256": real_in}
    ]
    assert m["summary"]["unique_outputs"] == [
        {"path": str(tmp_path / "out" / "real.parquet"), "sha256": real_out}
    ]

    # Legacy `<redacted>` placeholders are excluded too, and lineage_index._frame
    # ignores both `<v>` and `<redacted>` placeholders.
    import lineage_index as li

    legacy_m = build_manifest(
        [
            _minimal_event(
                "2026-12-20T14:01:00Z",
                inputs=[{"path": "<redacted>", "sha256": None}],
                outputs=[{"path": "<redacted>", "sha256": None}],
            )
        ],
        "2026-12-20-002",
        str(tmp_path),
        [],
    )
    assert legacy_m["summary"]["unique_inputs"] == []
    assert legacy_m["summary"]["unique_outputs"] == []
    assert li._frame("<v>", "<v>", str(tmp_path), str(tmp_path)) == (None, "none")
    assert li._frame("<redacted>", "<redacted>", str(tmp_path), str(tmp_path)) == (
        None,
        "none",
    )

    # Upgrade regression: a populated v8 lineage_index cache holding `<v>` / `<redacted>`
    # entries must be invalidated by BUILDER_VERSION > 8 and rebuilt cleanly.
    import os

    repo = tmp_path / "cache_upgrade_repo"
    dl_dir = repo / ".living" / "log" / "data-lineage"
    dl_dir.mkdir(parents=True)
    state_dir = repo / ".mycelium"
    state_dir.mkdir(parents=True)
    m_repo = build_manifest(
        [
            _minimal_event(
                "2026-12-20T14:02:00Z",
                inputs=[
                    {"path": str(repo / "data" / "real.csv"), "rel_path": "data/real.csv", "sha256": real_in},
                    {"path": "<v>", "rel_path": "<v>", "sha256": None},
                ],
                outputs=[
                    {"path": str(repo / "out" / "real.parquet"), "rel_path": "out/real.parquet", "sha256": real_out},
                    {"path": "<redacted>", "rel_path": "<redacted>", "sha256": None},
                ],
            )
        ],
        "2026-12-20-003",
        str(repo),
        [],
    )
    mf_path = dl_dir / "2026-12-20-003.json"
    mf_path.write_text(json.dumps(m_repo), encoding="utf-8")
    current_sources = li.list_sources(repo, state_dir)
    assert len(current_sources) == 1
    src_name, src_key = next(iter(current_sources.items()))
    cache_path = li.cache_file(repo, state_dir)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    stale_v8_cache = {
        "builder_version": 8,
        "root": os.path.realpath(str(repo)),
        "built_at": "2026-12-20T14:00:00Z",
        "sources": {
            src_name: {
                "key": src_key,
                "contribution": {
                    "reads": [
                        {
                            "event_id": "e1",
                            "path": "<v>",
                            "frame": "repo",
                            "sha256": None,
                            "hash_origin": "none",
                        }
                    ],
                    "candidates": [
                        {
                            "event_id": "e1",
                            "path": "<redacted>",
                            "frame": "repo",
                            "sha256": None,
                            "hash_origin": "none",
                            "call": None,
                            "observed_change": None,
                            "ts": "2026-12-20T14:00:00Z",
                            "ts_ns": None,
                        }
                    ],
                    "events": [],
                    "observations": [],
                    "gaps": [],
                    "pending_gaps": [],
                },
            }
        },
    }
    cache_path.write_text(json.dumps(stale_v8_cache), encoding="utf-8")
    assert li.BUILDER_VERSION >= 9
    rebuilt = li.load(repo, state_dir)
    assert any(r.get("path") == "data/real.csv" for r in rebuilt.reads)
    assert all(r.get("path") not in ("<v>", "<redacted>") for r in rebuilt.reads)
    assert all(w.get("path") not in ("<v>", "<redacted>") for w in rebuilt.writes)
    rewritten = json.loads(cache_path.read_text(encoding="utf-8"))
    assert rewritten["builder_version"] == li.BUILDER_VERSION
    rebuilt_contrib = rewritten["sources"][src_name]["contribution"]
    assert all(r.get("path") not in ("<v>", "<redacted>") for r in rebuilt_contrib["reads"])
    assert all(c.get("path") not in ("<v>", "<redacted>") for c in rebuilt_contrib["candidates"])
    assert any(c.get("path") == "out/real.parquet" for c in rebuilt_contrib["candidates"])


# ---------- extract (end-to-end) ----------


def _write_events(path: Path, events: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


def test_extract_end_to_end(tmp_path: Path) -> None:
    script = tmp_path / "s.py"
    script.write_text("import pandas\n", encoding="utf-8")
    input_csv = tmp_path / "in.csv"
    input_csv.write_text("a,b\n1,2\n3,4\n", encoding="utf-8")

    events_file = tmp_path / "events.ndjson"
    _write_events(
        events_file,
        [
            {
                "ts": "2026-05-26T12:00:00Z",
                "bash_cmd": f"python {script}",
                "script": str(script),
                "inputs": [{"path": str(input_csv)}],
                "outputs": [],
                "bash_exit": 0,
                "bash_wall_s": 0.1,
            }
        ],
    )

    m = extract(events_file, "test-sid", str(tmp_path))
    assert m["n_actions"] == 1
    a = m["actions"][0]
    assert a["script_sha256"] is not None
    assert a["inputs"][0]["sha256"] is not None
    assert a["inputs"][0]["n_rows"] == 2
    assert m["extraction_warnings"] == []


def test_extract_handles_invalid_json_line(tmp_path: Path) -> None:
    events_file = tmp_path / "events.ndjson"
    events_file.write_text(
        '{"ts": "2026-05-26T12:00:00Z"}\nthis is not json\n{"ts": "2026-05-26T12:00:01Z"}\n',
        encoding="utf-8",
    )
    m = extract(events_file, "sid", str(tmp_path))
    assert m["n_actions"] == 2
    assert any("invalid JSON" in w for w in m["extraction_warnings"])


def test_extract_missing_events_file(tmp_path: Path) -> None:
    m = extract(tmp_path / "nope.ndjson", "sid", str(tmp_path))
    assert m["n_actions"] == 0
    assert any("events file not found" in w for w in m["extraction_warnings"])


def test_extract_handles_missing_input_file(tmp_path: Path) -> None:
    events_file = tmp_path / "events.ndjson"
    _write_events(
        events_file,
        [
            {
                "ts": "2026-05-26T12:00:00Z",
                "inputs": [{"path": str(tmp_path / "ghost.parquet")}],
            }
        ],
    )
    m = extract(events_file, "sid", str(tmp_path))
    assert m["actions"][0]["inputs"][0].get("_missing") is True


def test_constants_size_limit() -> None:
    assert SIZE_LIMIT_BYTES == 100 * 1024 * 1024


# ---------- scripts_executed handling for inline -c (issue C fix) ----------


def test_scripts_executed_includes_inline_with_sha_label() -> None:
    """Inline -c events (script=None) should still appear in scripts_executed via SHA label."""
    events = [
        {
            "ts": "2026-05-26T12:00:00Z",
            "agent_id": None,
            "agent_type": None,
            "bash_cmd": "python -c 'pd.read_csv(...)'",
            "bash_exit": 0,
            "bash_wall_s": 0.5,
            "script": None,
            "script_sha256": "ab12cd34ef56" + "0" * 52,
            "script_source": "inline source here",
            "git_sha": "abc",
            "inputs": [],
            "outputs": [],
            "filters_detected": [],
            "seeds_detected": [],
        },
    ]
    m = build_manifest(events, "sid", "/repo", [])
    assert m["summary"]["scripts_executed"] == ["(inline ab12cd34ef56)"]


def test_scripts_executed_labels_an_unresolved_r_run_by_its_candidate() -> None:
    """An R run with an uncertain script has no hash; it is listed by the
    file word the command named, and the field survives normalization."""
    raw = {
        "ts": "2026-11-13T12:00:00Z",
        "bash_cmd": "R -f first.R $OPTS",
        "script": None,
        "script_sha256": None,
        "script_source": None,
        "script_candidate": "first.R",
        "io_detection": "unresolved",
    }
    event = normalize_event(raw, [], 0)
    assert event is not None and event["script_candidate"] == "first.R"
    m = build_manifest([event], "sid", "/repo", [])
    assert m["summary"]["scripts_executed"] == ["(unresolved first.R)"]


def test_scripts_executed_mixes_named_and_inline() -> None:
    events = [
        {
            "ts": "2026-05-26T12:00:00Z",
            "agent_id": None,
            "agent_type": None,
            "bash_cmd": "python a.py",
            "bash_exit": 0,
            "bash_wall_s": 1.0,
            "script": "a.py",
            "script_sha256": "shashashasha" + "0" * 52,
            "script_source": None,
            "git_sha": "abc",
            "inputs": [],
            "outputs": [],
            "filters_detected": [],
            "seeds_detected": [],
        },
        {
            "ts": "2026-05-26T12:00:01Z",
            "agent_id": None,
            "agent_type": None,
            "bash_cmd": "python -c '...'",
            "bash_exit": 0,
            "bash_wall_s": 0.5,
            "script": None,
            "script_sha256": "ab12cd34ef56" + "0" * 52,
            "script_source": "x",
            "git_sha": "abc",
            "inputs": [],
            "outputs": [],
            "filters_detected": [],
            "seeds_detected": [],
        },
    ]
    m = build_manifest(events, "sid", "/repo", [])
    assert m["summary"]["scripts_executed"] == ["a.py", "(inline ab12cd34ef56)"]


def test_scripts_executed_dedupes_repeated_inline() -> None:
    """Two events with the same inline source SHA should appear once."""
    base = {
        "ts": "2026-05-26T12:00:00Z",
        "agent_id": None,
        "agent_type": None,
        "bash_cmd": "python -c '...'",
        "bash_exit": 0,
        "bash_wall_s": 0.1,
        "script": None,
        "script_sha256": "aa" * 32,
        "script_source": "x",
        "git_sha": "abc",
        "inputs": [],
        "outputs": [],
        "filters_detected": [],
        "seeds_detected": [],
    }
    e1 = dict(base)
    e2 = dict(base, ts="2026-05-26T12:00:01Z")
    m = build_manifest([e1, e2], "sid", "/repo", [])
    assert m["summary"]["scripts_executed"] == [f"(inline {'aa' * 6})"]


# ---------- skip-call accounting, 0-action timestamps, status tail & compact observations ----------


def test_skipped_call_count_groups_multiple_skips_per_observation(tmp_path: Path) -> None:
    """13 skip records across 10 distinct Bash calls report 10 calls, 13 records."""
    events_file = tmp_path / "events.ndjson"
    skips = []
    # 3 calls with 2 unreadable scripts each (6 skip records, 3 calls)
    for call_idx in range(1, 4):
        for script_idx in range(1, 3):
            skips.append({
                "ts": f"2026-12-12T15:0{call_idx}:0{script_idx}Z",
                "kind": "skip",
                "skip_id": f"s-{call_idx}-{script_idx}",
                "skip_reason": "script-unreadable",
                "host": "codex",
                "host_session_id": "sess-001",
                "observation_id": f"codex:call-{call_idx}",
                "detail": f"missing_{script_idx}.py",
                "bash_cmd": "python missing_1.py && python missing_2.py",
            })
    # 6 calls with 1 unreadable script each (6 skip records, 6 calls)
    for call_idx in range(4, 10):
        skips.append({
            "ts": f"2026-12-12T15:1{call_idx - 4}:00Z",
            "kind": "skip",
            "skip_id": f"s-{call_idx}",
            "skip_reason": "script-unreadable",
            "host": "codex",
            "host_session_id": "sess-001",
            "observation_id": f"codex:call-{call_idx}",
            "detail": f"missing_{call_idx}.py",
            "bash_cmd": "python missing.py",
        })
    # 1 call with extractor-failed (1 skip record, 1 call)
    skips.append({
        "ts": "2026-12-12T15:19:00Z",
        "kind": "skip",
        "skip_id": "s-10",
        "skip_reason": "extractor-failed",
        "host": "codex",
        "host_session_id": "sess-001",
        "observation_id": "codex:call-10",
        "detail": "exit 1",
        "bash_cmd": "python run.py",
    })
    _write_events(events_file, skips)

    m = extract(events_file, "2026-12-12-001", str(tmp_path))
    assert m["summary"]["skipped_count"] == 13
    assert m["summary"]["skipped_call_count"] == 10


def test_skipped_call_count_scopes_by_host_session_and_handles_malformed(tmp_path: Path) -> None:
    """Same observation_id in two host sessions counts as 2 calls; unlinked/malformed stay safe."""
    events_file = tmp_path / "events.ndjson"
    skips = [
        {
            "ts": "2026-12-12T15:00:01Z",
            "kind": "skip",
            "skip_id": "a1",
            "skip_reason": "script-unreadable",
            "host_session_id": "hs-1",
            "observation_id": "codex:c1",
        },
        {
            "ts": "2026-12-12T15:00:02Z",
            "kind": "skip",
            "skip_id": "a2",
            "skip_reason": "script-unreadable",
            "host_session_id": "hs-2",
            "observation_id": "codex:c1",
        },
        # Unlinked (absent observation_id)
        {
            "ts": "2026-12-12T15:00:03Z",
            "kind": "skip",
            "skip_id": "a3",
            "skip_reason": "extractor-failed",
        },
        # Unlinked (empty string observation_id) + malformed unhashable skip_id
        {
            "ts": "2026-12-12T15:00:04Z",
            "kind": "skip",
            "skip_id": ["not-a-string"],
            "skip_reason": "extractor-failed",
            "observation_id": "",
        },
        # Malformed non-string observation_id
        {
            "ts": "2026-12-12T15:00:05Z",
            "kind": "skip",
            "skip_id": "a5",
            "skip_reason": "extractor-failed",
            "observation_id": ["not-a-string"],
        },
        # Duplicate skip_id must still dedupe
        {
            "ts": "2026-12-12T15:00:06Z",
            "kind": "skip",
            "skip_id": "a1",
            "skip_reason": "script-unreadable",
            "host_session_id": "hs-1",
            "observation_id": "codex:c1",
        },
    ]
    _write_events(events_file, skips)

    m = extract(events_file, "sid", str(tmp_path))
    assert m["summary"]["skipped_count"] == 5
    assert m["summary"]["skipped_call_count"] == 5


def test_format_lineage_gap_from_stream_distinguishes_calls_from_records(tmp_path: Path) -> None:
    """LINEAGE GAP reports distinct calls and mentions skip record count only when they differ."""
    import extract_data_lineage as mod

    single = tmp_path / "single.ndjson"
    _write_events(
        single,
        [
            {
                "ts": "2026-12-12T15:00:01Z",
                "kind": "skip",
                "skip_id": "k1",
                "skip_reason": "extractor-failed",
                "host_session_id": "s1",
                "observation_id": "codex:c1",
            },
            # duplicate skip_id
            {
                "ts": "2026-12-12T15:00:01Z",
                "kind": "skip",
                "skip_id": "k1",
                "skip_reason": "extractor-failed",
                "host_session_id": "s1",
                "observation_id": "codex:c1",
            },
        ],
    )
    msg_single = mod.format_lineage_gap_from_stream(single)
    assert msg_single.startswith(
        "LINEAGE GAP: 1 data command(s) so far this session were not recorded "
        "(extractor-failed x1)."
    )
    assert "skip record(s)" not in msg_single

    multi = tmp_path / "multi.ndjson"
    multi.write_text(
        "\n".join([
            "{malformed json",
            json.dumps({
                "ts": "2026-12-12T15:00:01Z",
                "kind": "skip",
                "skip_id": ["unhashable"],
                "skip_reason": "script-unreadable",
                "host_session_id": "s1",
                "observation_id": "codex:c1",
            }),
            json.dumps({
                "ts": "2026-12-12T15:00:01Z",
                "kind": "skip",
                "skip_id": "k2",
                "skip_reason": "script-unreadable",
                "host_session_id": "s1",
                "observation_id": "codex:c1",
            }),
            json.dumps({
                "ts": "2026-12-12T15:00:02Z",
                "kind": "skip",
                "skip_id": "k3",
                "skip_reason": "extractor-failed",
                "host_session_id": "s1",
                "observation_id": "codex:c2",
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    msg_multi = mod.format_lineage_gap_from_stream(multi)
    assert msg_multi.startswith(
        "LINEAGE GAP: 2 data command(s) (3 skip record(s)) so far this session were not recorded "
        "(extractor-failed x1, script-unreadable x2)."
    )


def test_zero_action_manifest_derives_timestamps_from_non_action_records(tmp_path: Path) -> None:
    """When n_actions == 0, started_at/ended_at fall back to data_commands, skips & observations."""
    obs_dir = tmp_path / ".mycelium" / "io" / "obs" / "codex"
    obs_dir.mkdir(parents=True)
    (obs_dir / "s1.ndjson").write_text(
        json.dumps({
            "kind": "observation",
            "version": 1,
            "observation_id": "codex:c1",
            "host": "codex",
            "host_session_id": "s1",
            "status": "no-known-overlap",
            "observed_at": "2026-12-12T15:07:27Z",
            "changes": {
                "created": [{"path": "out/a.csv", "before": None, "after": {"sha256": "a" * 64, "hash_status": "hashed"}}],
                "modified": [],
                "deleted": [],
                "metadata_only": [],
                "rewritten": [],
                "rename_candidates": [],
                "counts": {"created": 1, "modified": 0, "deleted": 0},
                "capped": False,
            },
        }) + "\n",
        encoding="utf-8",
    )
    events_file = tmp_path / "events.ndjson"
    _write_events(
        events_file,
        [
            {
                "ts": "2026-12-12T15:10:00Z",
                "kind": "data_command",
                "event_id": "dc1",
                "bash_cmd": "head out/a.csv",
                "observation_id": "codex:c1",
                "observation_session": "s1",
                "observation_status": "no-known-overlap",
            },
            {
                "ts": "2026-12-12T15:19:28Z",
                "kind": "skip",
                "skip_id": "sk1",
                "skip_reason": "script-unreadable",
            },
        ],
    )
    m = extract(events_file, "2026-12-12-001", str(tmp_path))
    assert m["n_actions"] == 0
    assert m["started_at"] == "2026-12-12T15:07:27Z"
    assert m["ended_at"] == "2026-12-12T15:19:28Z"
    assert m["summary"]["observed_change_count"] == 1


def test_cli_status_tail_reports_skipped_calls_and_observed_changes(tmp_path: Path) -> None:
    """CLI stdout distinguishes skipped calls vs records and includes observed changes."""
    import subprocess

    obs_dir = tmp_path / ".mycelium" / "io" / "obs" / "codex"
    obs_dir.mkdir(parents=True)
    obs1 = {
        "kind": "observation",
        "version": 1,
        "observation_id": "codex:c1",
        "host": "codex",
        "host_session_id": "s1",
        "status": "no-known-overlap",
        "observed_at": "2026-12-12T15:08:00Z",
        "changes": {
            "created": [{"path": "out/a.csv"}, {"path": "out/b.csv"}],
            "modified": [{"path": "out/shared.csv"}],
            "deleted": [],
            "metadata_only": [],
            "rewritten": [],
            "rename_candidates": [],
            "counts": {"created": 2, "modified": 1, "deleted": 0},
            "capped": False,
        },
    }
    obs2 = {
        "kind": "observation",
        "version": 1,
        "observation_id": "codex:c2",
        "host": "codex",
        "host_session_id": "s1",
        "status": "overlap",
        "observed_at": "2026-12-12T15:09:00Z",
        "changes": {
            "created": [],
            "modified": [{"path": "out/shared.csv"}],
            "deleted": [],
            "metadata_only": [],
            "rewritten": [],
            "rename_candidates": [],
            "counts": {"created": 0, "modified": 1, "deleted": 0},
            "capped": False,
        },
    }
    (obs_dir / "s1.ndjson").write_text(
        json.dumps(obs1) + "\n" + json.dumps(obs2) + "\n", encoding="utf-8"
    )
    events_file = tmp_path / "events.ndjson"
    _write_events(
        events_file,
        [
            {
                "ts": "2026-12-12T15:08:00Z",
                "kind": "data_command",
                "event_id": "dc1",
                "bash_cmd": "cat out/a.csv",
                "observation_id": "codex:c1",
                "observation_session": "s1",
                "observation_status": "no-known-overlap",
            },
            {
                "ts": "2026-12-12T15:09:00Z",
                "kind": "data_command",
                "event_id": "dc2",
                "bash_cmd": "cat out/b.csv",
                "observation_id": "codex:c2",
                "observation_session": "s1",
                "observation_status": "overlap",
            },
            {
                "ts": "2026-12-12T15:09:01Z",
                "kind": "skip",
                "skip_id": "s1",
                "skip_reason": "script-unreadable",
                "host_session_id": "s1",
                "observation_id": "codex:c1",
            },
            {
                "ts": "2026-12-12T15:09:01Z",
                "kind": "skip",
                "skip_id": "s2",
                "skip_reason": "script-unreadable",
                "host_session_id": "s1",
                "observation_id": "codex:c1",
            },
            {
                "ts": "2026-12-12T15:09:02Z",
                "kind": "skip",
                "skip_id": "s3",
                "skip_reason": "extractor-failed",
                "host_session_id": "s1",
                "observation_id": "codex:c2",
            },
        ],
    )
    out_file = tmp_path / "manifest.json"
    script = Path(__file__).parent / "extract_data_lineage.py"
    run = subprocess.run(
        [
            sys.executable,
            str(script),
            "--events-file",
            str(events_file),
            "--output",
            str(out_file),
            "--session-id",
            "2026-12-12-001",
            "--repo-root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "2 skipped calls (3 records)" in run.stdout
    assert "2 observations (3 changed paths)" in run.stdout
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["summary"]["skipped_count"] == 3
    assert written["summary"]["skipped_call_count"] == 2
    assert written["summary"]["observed_change_count"] == 3


def test_write_manifest_atomic_compacts_observations_losslessly(tmp_path: Path) -> None:
    """Compact one-line observation entries drastically shrink line count & bytes losslessly."""
    import extract_data_lineage as mod

    entry = {
        "path": "analysis/step/out.csv",
        "before": {
            "sha256": "a" * 64,
            "hash_status": "hashed",
            "identity": {
                "size": 100,
                "mtime_ns": 1765555555000000000,
                "ctime_ns": 1765555555000000000,
                "ino": 12345,
                "dev": 99,
            },
        },
        "after": {
            "sha256": "b" * 64,
            "hash_status": "hashed",
            "identity": {
                "size": 101,
                "mtime_ns": 1765555556000000000,
                "ctime_ns": 1765555556000000000,
                "ino": 12346,
                "dev": 99,
            },
        },
    }
    observations = [
        {
            "kind": "observation",
            "version": 1,
            "observation_id": f"codex:c{i}",
            "status": "overlap",
            "observed_at": "2026-12-12T15:10:00Z",
            "changes": {
                "created": [],
                "modified": [dict(entry, path=f"out/f_{j}.csv") for j in range(15)],
                "deleted": [],
                "metadata_only": [],
                "rewritten": [],
                "rename_candidates": [],
                "counts": {"created": 0, "modified": 15, "deleted": 0},
                "capped": False,
            },
        }
        for i in range(20)
    ]
    manifest = {
        "schema": mod.MANIFEST_SCHEMA,
        "text_policy": mod.TEXT_POLICY,
        "session_id": "2026-12-12-002",
        "actions": [],
        "summary": {"skipped_count": 0},
        "observations": observations,
    }
    out = tmp_path / "2026-12-12-002.json"
    mod.write_manifest_atomic(out, manifest)
    raw = out.read_text(encoding="utf-8")
    pretty = json.dumps(manifest, indent=2) + "\n"

    assert json.loads(raw) == manifest
    assert raw.count("\n") < 100
    assert pretty.count("\n") > 5000
    assert len(raw) < len(pretty) * 0.65


def test_zero_action_timestamps_parse_compact_offset_and_lowercase_z() -> None:
    """Compact %z offsets (-0500) and lowercase z compare chronologically on Python 3.9+."""
    # 10:00:00-0500 == 15:00:00Z (earlier than 15:05:00z)
    m = build_manifest(
        [],
        "sid",
        "/repo",
        [],
        skipped=[{"ts": "2026-12-12T10:00:00-0500", "skip_reason": "extractor-failed"}],
        data_commands=[{"ts": "2026-12-12T15:05:00z", "bash_cmd": "head data/x.csv"}],
    )
    assert m["started_at"] == "2026-12-12T10:00:00-0500"
    assert m["ended_at"] == "2026-12-12T15:05:00z"


def test_write_manifest_atomic_handles_non_string_keys_safely(tmp_path: Path) -> None:
    """Non-string dict keys fall back to json.dumps instead of emitting invalid JSON."""
    import extract_data_lineage as mod

    out = tmp_path / "weird.json"
    mod.write_manifest_atomic(out, {1: "a", "observations": [{"k": "v"}]})  # type: ignore[dict-item]
    parsed = json.loads(out.read_text(encoding="utf-8"))
    assert parsed == {"1": "a", "observations": [{"k": "v"}]}


def test_malformed_skip_and_data_command_ids_are_coerced_with_warnings(tmp_path: Path) -> None:
    """Malformed skip_id / event_id are sanitized to schema-valid types and reported in warnings."""
    events_file = tmp_path / "events.ndjson"
    _write_events(
        events_file,
        [
            {"kind": "skip", "skip_id": ["bad"], "skip_reason": "script-unreadable"},
            {"kind": "data_command", "event_id": {"bad": 1}, "signals": ["data-path"]},
            {"kind": "data_command", "event_id": "", "signals": ["shell-io"]},
            {"kind": "data_command", "signals": ["data-path"]},
            {
                "ts": "2026-12-12T15:00:00Z",
                "event_id": "",
                "script": "run.py",
                "inputs": [],
                "outputs": [],
            },
        ],
    )

    m = extract(events_file, "sid-malformed", str(tmp_path))
    assert len(m["skipped"]) == 1
    assert m["skipped"][0]["skip_id"] is None
    assert m["skipped"][0]["skip_reason"] == "script-unreadable"

    assert len(m["data_commands"]) == 3
    ids = [dc["event_id"] for dc in m["data_commands"]]
    assert all(isinstance(eid, str) and len(eid) > 0 for eid in ids)
    assert len(set(ids)) == 3
    assert [dc["signals"] for dc in m["data_commands"]] == [
        ["data-path"],
        ["shell-io"],
        ["data-path"],
    ]

    # Empty event_id on analysis_event is omitted rather than written as ""
    assert len(m["actions"]) == 1
    assert "event_id" not in m["actions"][0]

    # Extraction warnings surface every malformed identifier
    warnings = m["extraction_warnings"]
    assert any("skip_id" in w for w in warnings), warnings
    assert sum("event_id" in w for w in warnings) >= 3, warnings


def test_cli_status_tail_qualifies_capped_and_incomplete_observations(tmp_path: Path) -> None:
    """Capped or unavailable observations are qualified as lower bounds or incomplete, never exact counts."""
    import subprocess

    # Case 1: capped observation (2500 creations, 1000 listed, capped=True)
    case1 = tmp_path / "case1"
    obs_dir1 = case1 / ".mycelium" / "io" / "obs" / "codex"
    obs_dir1.mkdir(parents=True)
    listed = [{"path": f"out/f_{i}.csv"} for i in range(1000)]
    (obs_dir1 / "s1.ndjson").write_text(
        json.dumps({
            "kind": "observation",
            "version": 1,
            "observation_id": "codex:cap1",
            "host": "codex",
            "host_session_id": "s1",
            "status": "no-known-overlap",
            "observed_at": "2026-12-12T15:08:00Z",
            "changes": {
                "created": listed,
                "modified": [],
                "deleted": [],
                "metadata_only": [],
                "rewritten": [],
                "rename_candidates": [],
                "counts": {"created": 2500, "modified": 0, "deleted": 0},
                "capped": True,
            },
        }) + "\n",
        encoding="utf-8",
    )
    events1 = case1 / "events.ndjson"
    _write_events(events1, [{
        "ts": "2026-12-12T15:08:01Z",
        "kind": "data_command",
        "event_id": "dc-cap",
        "signals": ["observed-change"],
        "observation_id": "codex:cap1",
        "observation_session": "s1",
        "observation_status": "no-known-overlap",
    }])
    out1 = case1 / "m1.json"
    proc1 = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent / "extract_data_lineage.py"),
            "--events-file", str(events1),
            "--output", str(out1),
            "--session-id", "s-cap",
            "--repo-root", str(case1),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "1 observations (>=1000 changed paths, capped)" in proc1.stdout, proc1.stdout
    m1 = json.loads(out1.read_text(encoding="utf-8"))
    assert m1["summary"]["observed_change_count"] == 1000
    assert m1["summary"]["observed_changes_capped"] is True
    assert m1["summary"]["observed_changes_incomplete"] is True

    # Case 2: unavailable observation with changes=None
    case2 = tmp_path / "case2"
    obs_dir2 = case2 / ".mycelium" / "io" / "obs" / "codex"
    obs_dir2.mkdir(parents=True)
    (obs_dir2 / "s2.ndjson").write_text(
        json.dumps({
            "kind": "observation",
            "version": 1,
            "observation_id": "codex:unavail",
            "host": "codex",
            "host_session_id": "s2",
            "status": "unavailable",
            "reason": "deadline",
            "observed_at": "2026-12-12T15:09:00Z",
            "changes": None,
        }) + "\n",
        encoding="utf-8",
    )
    events2 = case2 / "events.ndjson"
    _write_events(events2, [{
        "ts": "2026-12-12T15:09:01Z",
        "kind": "data_command",
        "event_id": "dc-unavail",
        "signals": ["observation-unavailable"],
        "observation_id": "codex:unavail",
        "observation_session": "s2",
        "observation_status": "unavailable",
    }])
    out2 = case2 / "m2.json"
    proc2 = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent / "extract_data_lineage.py"),
            "--events-file", str(events2),
            "--output", str(out2),
            "--session-id", "s-unavail",
            "--repo-root", str(case2),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "1 observations (changed paths incomplete)" in proc2.stdout, proc2.stdout
    m2 = json.loads(out2.read_text(encoding="utf-8"))
    assert m2["summary"]["observed_change_count"] == 0
    assert m2["summary"]["observed_changes_capped"] is False
    assert m2["summary"]["observed_changes_incomplete"] is True

    # Case 3: mix of one complete observation (2 paths) + one unavailable observation
    case3 = tmp_path / "case3"
    obs_dir3 = case3 / ".mycelium" / "io" / "obs" / "codex"
    obs_dir3.mkdir(parents=True)
    (obs_dir3 / "s3.ndjson").write_text(
        "\n".join([
            json.dumps({
                "kind": "observation",
                "version": 1,
                "observation_id": "codex:ok",
                "host": "codex",
                "host_session_id": "s3",
                "status": "no-known-overlap",
                "observed_at": "2026-12-12T15:10:00Z",
                "changes": {
                    "created": [{"path": "out/a.csv"}, {"path": "out/b.csv"}],
                    "modified": [],
                    "deleted": [],
                    "capped": False,
                },
            }),
            json.dumps({
                "kind": "observation",
                "version": 1,
                "observation_id": "codex:miss",
                "host": "codex",
                "host_session_id": "s3",
                "status": "unavailable",
                "observed_at": "2026-12-12T15:11:00Z",
                "changes": None,
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    events3 = case3 / "events.ndjson"
    _write_events(events3, [
        {
            "ts": "2026-12-12T15:10:01Z",
            "kind": "data_command",
            "event_id": "dc-ok",
            "signals": ["observed-change"],
            "observation_id": "codex:ok",
            "observation_session": "s3",
            "observation_status": "no-known-overlap",
        },
        {
            "ts": "2026-12-12T15:11:01Z",
            "kind": "data_command",
            "event_id": "dc-miss",
            "signals": ["observation-unavailable"],
            "observation_id": "codex:miss",
            "observation_session": "s3",
            "observation_status": "unavailable",
        },
    ])
    out3 = case3 / "m3.json"
    proc3 = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parent / "extract_data_lineage.py"),
            "--events-file", str(events3),
            "--output", str(out3),
            "--session-id", "s-mix",
            "--repo-root", str(case3),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "2 observations (>=2 changed paths, incomplete)" in proc3.stdout, proc3.stdout
