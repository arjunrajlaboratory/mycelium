"""Unit tests for skills/core/scripts/memory_index.py."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import memory_index as mi  # noqa: E402


def _make_living(tmp_path: Path, learnings: str = "", decisions: str = "") -> Path:
    living = tmp_path / "repo" / ".living"
    living.mkdir(parents=True, exist_ok=True)
    if learnings:
        (living / "learnings.md").write_text(learnings, encoding="utf-8")
    if decisions:
        (living / "decisions.md").write_text(decisions, encoding="utf-8")
    return living


def test_parse_canonical_legacy_fenced_and_tags(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "## Knowledge Summary\nShould be ignored as boilerplate.\n\n"
            "### [2026-11-01] Canonical batch quirk\n"
            "- **Tags:** [extraction-prompt, batch-qc]\n"
            "- **Rule:** Always deduplicate `bca_protein.csv` before averaging.\n"
            "- **Applies when:** Running `scripts/calc_il17.py`.\n"
            "- **Does NOT apply when:** Longitudinal repeated-measures visits.\n"
            "```markdown\n### [2026-01-01] Fenced fake heading\nShould not parse!\n```\n\n"
            "## [2026-05-20] Legacy polarity mismatch\n"
            "- **Learning:** Join on `Cell_Identity.tif` only.\n"
        ),
        decisions=(
            "# Decisions\n\n"
            "### [2026-11-02] Use paired design\n"
            "- **Decision:** Fit `~ donor + condition` in `src/model/fit_de.py`.\n"
        ),
    )

    entries = mi.parse_living_entries(living)
    titles = [e["title"] for e in entries]
    assert "Canonical batch quirk" in titles
    assert "Legacy polarity mismatch" in titles
    assert "Use paired design" in titles
    assert "Fenced fake heading" not in titles
    assert "Knowledge Summary" not in titles

    canonical = next(e for e in entries if e["title"] == "Canonical batch quirk")
    assert "extraction" in canonical["tags_expanded"]
    assert "prompt" in canonical["tags_expanded"]
    assert canonical["applies_when"] == "Running `scripts/calc_il17.py`."
    assert canonical["not_applies_when"] == "Longitudinal repeated-measures visits."
    anchor_pairs = {(k, n) for k, n, _ in canonical["anchors"]}
    assert ("file", "bca_protein.csv") in anchor_pairs
    assert ("path", "scripts/calc_il17.py") in anchor_pairs


def test_supersession_excludes_disproven_and_keeps_correction(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-05-01] Old bad rule for cache_key\n"
            "- **Rule:** Use truncated `paper_id` for `full_text_cache`.\n\n"
            "### [2026-05-04] Correct cache_key derivation\n"
            "- **Supersedes**: L-1\n"
            "- **Rule:** Use full 64-char `sha256(doi)` in `full_text_cache`.\n\n"
            "## codex CLI config-lock caps batch parallelism at ~2\n"
            "- **Date**: 2026-05-04\n"
            "- **Observation**: `max_parallel=5` fails via config-file lock contention.\n\n"
            '## CORRECTION — supersedes "codex CLI config-lock contention caps practical parallelism at ~2"\n'
            "- **Date:** 2026-05-04\n"
            "- **Learning:** Fast exits under `codex exec` are ChatGPT-codex usage quota limits, not config locks.\n\n"
            "### [2026-05-05] Deprecated pipeline flag\n"
            "- **Status**: Superseded\n"
            "- **Rule:** Pass `--legacy-flag` to `pipeline.py`.\n"
        ),
    )

    db = tmp_path / "idx.sqlite"
    stats = mi.build_index(living, db)
    assert stats["superseded_entries"] == 3
    assert stats["active_entries"] == 2

    res = mi.query_index(
        living,
        mode="turn",
        prompt="full_text_cache key derivation paper_id",
        db_path=db,
    )
    ids = [m["entry_id"] for m in res["matches"]]
    assert "L-2" in ids
    assert "L-1" not in ids
    assert res["suppressed_superseded"] >= 1

    res2 = mi.query_index(
        living,
        mode="turn",
        prompt="codex exec max_parallel=5 fast fail config lock",
        db_path=db,
    )
    titles2 = [m["title"] for m in res2["matches"]]
    assert any("CORRECTION" in t for t in titles2)
    assert not any("config-lock caps" in t for t in titles2)


def test_anchor_mode_exact_precision_and_silence(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-11-10] Quantile norm bug in spatial script\n"
            "- **Rule:** Never drop zero-count spots in `analysis/spatial/score_neighborhood.py`.\n"
            "- **Tags:** spatial\n\n"
            "### [2026-11-11] Generic README note\n"
            "- **Rule:** Keep `README.md` and `run.py` clean.\n"
        ),
    )
    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db)

    hit = mi.query_index(
        living,
        mode="anchor",
        files=["analysis/spatial/score_neighborhood.py"],
        db_path=db,
    )
    assert len(hit["matches"]) == 1
    assert hit["matches"][0]["entry_id"] == "L-1"
    assert "MYCELIUM ACTIVE RECALL" in hit["formatted_context"]

    # Generic stop-filenames must NOT fire false positives
    miss_generic = mi.query_index(
        living,
        mode="anchor",
        files=["README.md", "run.py"],
        db_path=db,
    )
    assert miss_generic["matches"] == []
    assert miss_generic["formatted_context"] == ""

    miss_unrelated = mi.query_index(
        living,
        mode="anchor",
        files=["analysis/other/unrelated_script.py"],
        db_path=db,
    )
    assert miss_unrelated["matches"] == []


def test_turn_mode_silence_dedup_char_cap_and_latency(tmp_path: Path) -> None:
    entries = ["# Learnings\n"]
    for i in range(500):
        entries.append(
            f"### [2026-10-{(i % 28) + 1:02d}] Synthetic pipeline item {i}\n"
            f"- **Tags:** synth-{i % 15}\n"
            f"- **Rule:** Check column `metric_{i}` in `scripts/mod_{i}.py` before fitting.\n"
            f"- **Applies when:** Cohort {i} analysis.\n"
            f"- **Does NOT apply when:** Simulated baseline {i}.\n"
        )
    living = _make_living(tmp_path, learnings="\n".join(entries))
    db = tmp_path / "idx.sqlite"
    build_res = mi.build_index(living, db)
    assert build_res["rebuilt"] is True
    assert build_res["total_entries"] == 500

    # Incremental no-op rebuild skips work
    noop_res = mi.build_index(living, db)
    assert noop_res["rebuilt"] is False

    # Generic chatter returns 0 matches
    for noise_prompt in (
        "git status",
        "fix a small typo in the comment",
        "write a simple bar chart",
        "what files are in this folder",
    ):
        noise = mi.query_index(living, mode="turn", prompt=noise_prompt, db_path=db)
        assert noise["matches"] == [], f"unexpected hit for {noise_prompt!r}: {noise['matches']}"

    # Relevant query is fast (<50 ms), respects exclude_ids & max_chars
    t0 = time.perf_counter()
    hit = mi.query_index(
        living,
        mode="turn",
        prompt="debug metric_42 in scripts/mod_42.py",
        db_path=db,
        max_results=3,
        max_chars=450,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert hit["matches"][0]["entry_id"] == "L-43"  # 0-indexed 42 -> L-43
    assert len(hit["formatted_context"]) <= 450
    assert elapsed_ms < 50.0, f"query took {elapsed_ms:.1f} ms"

    dedup = mi.query_index(
        living,
        mode="turn",
        prompt="debug metric_42 in scripts/mod_42.py",
        db_path=db,
        exclude_ids=["L-43"],
    )
    assert all(m["entry_id"] != "L-43" for m in dedup["matches"])


def test_metadata_keys_and_range_filenames_excluded_from_anchors(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-11-10] Template & range noise guard\n"
            "- **mitigation_type**: ambient-awareness\n"
            "- **structural_mitigation_candidate**: Add `tests/test_custom.py` assertion.\n"
            "- **custom_field_key:** ignore_this_key_only\n"
            "- **Rule:** Split sections `00..08.tex` cleanly; avoid bare `plan.md`.\n"
        ),
    )
    entries = mi.parse_living_entries(living)
    anchors = {(k, n) for k, n, _ in entries[0]["anchors"]}
    assert ("symbol", "mitigation_type") not in anchors
    assert ("symbol", "structural_mitigation_candidate") not in anchors
    assert ("symbol", "custom_field_key") not in anchors
    assert ("file", "00..08.tex") not in anchors
    assert ("file", "plan.md") not in anchors
    assert ("path", "tests/test_custom.py") in anchors


def test_ubiquity_cutoff_suppresses_repo_wide_anchors(tmp_path: Path) -> None:
    entries = ["# Learnings\n"]
    # 12 unrelated entries all mention `shared_helper.py` (exceeds small-repo cap=8)
    for i in range(12):
        entries.append(
            f"### [2026-11-01] Shared helper note {i}\n"
            f"- **Rule:** Step {i} ran `shared_helper.py`.\n"
        )
    entries.append(
        "### [2026-11-02] Unique calibration gotcha\n"
        "- **Rule:** Always pass `--calibrate` to `sub/unique_calibrator.py`.\n"
    )
    living = _make_living(tmp_path, learnings="\n".join(entries))
    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db)

    ubiq = mi.query_index(living, mode="anchor", files=["shared_helper.py"], db_path=db)
    assert ubiq["matches"] == []

    uniq = mi.query_index(living, mode="anchor", files=["sub/unique_calibrator.py"], db_path=db)
    assert len(uniq["matches"]) == 1
    assert uniq["matches"][0]["title"] == "Unique calibration gotcha"


def test_retracted_and_imperative_supersede_headings(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-05-01] 95% recall on benchmark\n"
            "- **Rule:** Reported 95% recall on circular denominator.\n\n"
            '## [2026-05-04] Previous "95% recall on benchmark" claim retracted — circular artifact\n'
            "- **Learning:** True non-circular recall is 62%.\n"
        ),
        decisions=(
            "# Decisions\n\n"
            "### [2026-08-01] Use 264-person technical-atlas frame\n"
            "- **Decision:** Build the 264-person technical-atlas.\n\n"
            "### [2026-08-30] D-ATLAS-01 — Supersede the 264-person technical-atlas frame\n"
            "- **Decision:** Replace with the 400-person atlas.\n"
        ),
    )
    entries = mi.parse_living_entries(living)
    by_title = {e["title"]: e for e in entries}
    assert by_title["95% recall on benchmark"]["status"] == "superseded"
    assert by_title['Previous "95% recall on benchmark" claim retracted — circular artifact']["status"] == "active"
    assert by_title["Use 264-person technical-atlas frame"]["status"] == "superseded"
    assert by_title["D-ATLAS-01 — Supersede the 264-person technical-atlas frame"]["status"] == "active"


def test_path_anchor_rejects_prose_slashes_and_keeps_real_paths() -> None:
    # Two-word extensionless prose slashes must NOT become path anchors
    for bad in ("logging/printing", "parent/global", "backgrounded/non-tty", "biogrid/intact", "organoids/l"):
        assert not mi._is_valid_path_anchor(bad), f"false path anchor allowed: {bad}"
    # Real code/data paths with extensions, underscores, multi-segments, or known dirs ARE preserved
    for good in (
        "data/unpack_bundle.py",
        "src/app.py",
        "lab/_dependencies",
        "skills/core/scripts/foo",
        "config/settings",
    ):
        assert mi._is_valid_path_anchor(good), f"real path rejected: {good}"


def test_tokenize_query_and_word_boundary_matching(tmp_path: Path) -> None:
    q = (
        "Write src/run_codex_batch.py with run_codex_prompt(prompt: str) -> str "
        "invoking codex CLI non-interactively via subprocess.run returning stdout"
    )
    toks = mi._tokenize_query(q)
    assert "str" not in toks
    assert "via" not in toks
    assert "non" not in toks
    assert "subprocess.run" not in toks
    assert toks.count("subprocess") == 1
    assert "codex" in toks
    assert "cli" in toks
    assert "stdout" in toks

    # Word-boundary helper does not match substrings across unrelated identifiers
    assert not mi._term_matches_text("str", "structural-mitigation substring")
    assert not mi._term_matches_text("tar", "start restart target")
    assert mi._term_matches_text("score", "confidence scoring")
    assert mi._term_matches_text("codex", "codex cli hangs in non-tty shell")

    # Title-match bonus surfaces the exact tool entry over generic prose overlap
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-06-01] Background claude -p wrapper notes\n"
            "- **Tags:** claude-p, subprocess\n"
            "- **Rule:** Run `claude -p` cleanly with `subprocess.run` and check stdout from non-interactive batch runs.\n\n"
            "### [2026-06-02] codex CLI hangs in non-TTY shell without < /dev/null\n"
            "- **Tags:** codex-cli, non-tty, stdin\n"
            "- **Rule:** Always pass `< /dev/null` when invoking `codex` CLI with `subprocess.run` to capture stdout.\n\n"
            "### [2026-06-03] Unrelated matplotlib DPI reminder\n"
            "- **Rule:** Save manuscript figures at 600 DPI with fonttype 42.\n\n"
            "### [2026-06-04] Unrelated SQLite WAL reminder\n"
            "- **Rule:** Enable WAL journal mode for concurrent readers.\n"
        ),
    )
    res = mi.query_index(living, mode="turn", prompt=q, max_results=2, min_score=3.0, db_path=tmp_path / "idx.sqlite")
    assert res["matches"], "expected codex CLI entry to match"
    assert res["matches"][0]["entry_id"] == "L-2"


def test_body_only_anchor_decay_and_title_first_clean_pills(tmp_path: Path) -> None:
    long_filler = "Archive policy background details. " * 25  # >= 600 chars body
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-07-01] macOS tarfile lacks filter= and bundles carry AppleDouble ._ records\n"
            "- **Observation:** Data/unpack_bundle.py checks `tarfile.data_filter` and skips `._` entries not in the manifest.\n\n"
            "### [2026-07-02] Depth control pipeline notes\n"
            "Implemented 3-level depth control across sections.\n"
            "**Key observations:**\n"
            "Preserve explicit depth parameter through nested helpers.\n"
        ),
        decisions=(
            "# Decisions\n\n"
            "### [2026-07-03] Old working-copy retirement policy\n"
            "- **Decision:** Three-way split stays archived in cold storage.\n"
            f"- **Details:** {long_filler} Restores later via Data/unpack_bundle.py when needed.\n"
        ),
    )
    entries = {e["entry_id"]: e for e in mi.parse_living_entries(living)}
    assert not entries["D-1"]["rule_summary"].startswith("**Decision**")
    assert not entries["L-2"]["rule_summary"].endswith(":")
    assert "depth parameter" in entries["L-2"]["rule_summary"].lower()

    db = tmp_path / "idx.sqlite"
    res = mi.query_index(
        living,
        mode="turn",
        prompt="Write src/unpack_bundle.py using tarfile to safely extract a macOS bundle",
        max_results=3,
        detail_level="pill",
        db_path=db,
    )
    assert res["matches"][0]["entry_id"] == "L-1"
    ctx = res["formatted_context"]
    assert "MYCELIUM RECALL PILLS" in ctx
    assert "AppleDouble ._" in ctx
    assert "**Decision**" not in ctx


def test_custom_exception_dotted_api_and_small_corpus_bm25(tmp_path: Path) -> None:
    """Custom *Error classes, dotted library APIs (requests.get), and N=2 repos recall reliably."""
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-11-12] Resolve StreamableHTTPSessionError mount namespace collision\n"
            "- **Rule:** When `StreamableHTTPSessionError` occurs on duplicate mount namespace collision, "
            'set `MOUNT_NAMESPACE = "mcp_v2"`.\n'
            "- **Tags:** fastmcp, mount\n\n"
            "### [2026-11-14] Always bound HTTP requests with explicit timeout\n"
            "- **Rule:** Never call `requests.get` without `timeout=` in HTTP helpers.\n"
            "- **Tags:** http, requests, timeout\n"
        ),
    )
    db = tmp_path / "idx_small.sqlite"

    err_res = mi.query_index(
        living,
        mode="anchor",
        error="StreamableHTTPSessionError: duplicate mount namespace collision",
        max_results=3,
        db_path=db,
    )
    assert err_res["matches"][0]["entry_id"] == "L-1"

    turn_res = mi.query_index(
        living,
        mode="turn",
        prompt=(
            "Write src/http_client.py with fetch_json(url: str) calling requests.get(url, ...). "
            "After writing the file, follow all session-end requirements cleanly."
        ),
        max_results=3,
        db_path=db,
    )
    assert any(m["entry_id"] == "L-2" for m in turn_res["matches"]), turn_res["matches"]


def test_generic_builtin_exceptions_are_not_extracted_as_symbol_anchors() -> None:
    """Standard builtin exception classes must not become exact symbol anchors causing post-error FPs."""
    err = (
        'Traceback (most recent call last):\n'
        '  File "scratch_check.py", line 9\n'
        "FileNotFoundError: [Errno 2] No such file or directory\n"
        "KeyError: 'missing_key'\n"
        "ValueError: invalid literal\n"
        "AssertionError: expected 42 got 41\n"
        "ZeroDivisionError: float division by zero\n"
        "TypeError: bad operand\n"
        "PermissionError: denied\n"
        "ModuleNotFoundError: No module named 'nope'\n"
        "StreamableHTTPSessionError: duplicate mount namespace collision\n"
    )
    symbols = {norm for kind, norm, _ in mi.extract_anchors(err, include_bare_idents=True) if kind == "symbol"}
    for generic in (
        "filenotfounderror",
        "keyerror",
        "valueerror",
        "assertionerror",
        "zerodivisionerror",
        "typeerror",
        "permissionerror",
        "modulenotfounderror",
    ):
        assert generic not in symbols, f"{generic} should not be a symbol anchor: {symbols}"
    assert "streamablehttpsessionerror" in symbols


def test_stable_id_and_canonical_key_survive_reordering_and_body_edits(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-11-10] Normalize cohort weights cleanly\n"
            "- **Rule:** Divide by active count in `weights.py`.\n"
        ),
    )
    first = mi.parse_living_entries(living)
    sid_1 = first[0]["stable_id"]
    ckey_1 = first[0]["canonical_key"]
    assert first[0]["entry_id"] == "L-1"
    assert ckey_1 == f"local:{living.parent.name}:{sid_1}"

    # Prepend another entry and tweak body typo -> display ID shifts to L-2, stable_id stays identical
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-11] Earlier unrelated rule\n"
        "- **Rule:** Keep logs tidy.\n\n"
        "### [2026-11-10] Normalize cohort weights cleanly\n"
        "- **Rule:** Divide by active count (fixed typo) in `weights.py`.\n",
        encoding="utf-8",
    )
    second = mi.parse_living_entries(living)
    target = next(e for e in second if e["title"] == "Normalize cohort weights cleanly")
    assert target["entry_id"] == "L-2"
    assert target["stable_id"] == sid_1
    assert target["canonical_key"] == ckey_1

    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db)
    dedup = mi.query_index(
        living,
        mode="anchor",
        files=["weights.py"],
        exclude_ids=[ckey_1],
        db_path=db,
    )
    assert dedup["matches"] == []
    assert ckey_1 in dedup["excluded_matched_keys"]


def test_anchor_min_score_blocks_lone_weak_symbol_and_allows_strong_anchors(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        learnings=(
            "# Learnings\n\n"
            "### [2026-11-10] Weak single symbol discussion\n"
            "- **Rule:** Check `custom_widget_alpha` configuration before exporting.\n\n"
            "### [2026-11-11] Strong file anchor rule\n"
            "- **Rule:** Guard zero division in `pipeline/norm_helper.py`.\n"
        ),
    )
    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db)

    weak = mi.query_index(
        living,
        mode="anchor",
        command="python3 -c 'print(custom_widget_alpha)'",
        db_path=db,
    )
    assert weak["matches"] == []

    strong = mi.query_index(
        living,
        mode="anchor",
        files=["pipeline/norm_helper.py"],
        db_path=db,
    )
    assert [m["entry_id"] for m in strong["matches"]] == ["L-2"]


def test_automated_liveness_marks_missing_target_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "active_mod.py").write_text("x = 1\n", encoding="utf-8")
    living = repo / ".living"
    living.mkdir(parents=True)
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-01] Deleted legacy module rule\n"
        "- **Rule:** Always pass `strict=True` to `src/deleted_legacy.py`.\n\n"
        "### [2026-11-02] Active module rule\n"
        "- **Rule:** Always pass `strict=True` to `src/active_mod.py`.\n",
        encoding="utf-8",
    )
    entries = {e["entry_id"]: e for e in mi.parse_living_entries(living)}
    assert entries["L-1"]["liveness"] == "missing_target"
    assert entries["L-2"]["liveness"] == "live"


def test_quarantine_suppression_and_zero_compliance_boost(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    living = repo / ".living"
    living.mkdir(parents=True)
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-01] Quarantined noisy rule\n"
        "- **Rule:** Guard `bad_script.py` inputs.\n\n"
        "### [2026-11-02] Healthy rule\n"
        "- **Rule:** Guard `good_script.py` inputs.\n",
        encoding="utf-8",
    )
    entries = {e["entry_id"]: e for e in mi.parse_living_entries(living)}
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps(
            {
                "schema_version": "3",
                "entries": {
                    entries["L-1"]["canonical_key"]: {"quarantined": True, "feedback_delta": 0.6},
                    entries["L-2"]["canonical_key"]: {"quarantined": False, "feedback_delta": 0.6},
                },
            }
        ),
        encoding="utf-8",
    )
    db = repo / ".mycelium" / "idx.sqlite"
    mi.build_index(living, db)

    q_res = mi.query_index(living, mode="anchor", files=["bad_script.py"], db_path=db)
    assert q_res["matches"] == []
    assert q_res["suppressed_quarantined"] == 1

    ok_res = mi.query_index(living, mode="anchor", files=["good_script.py"], db_path=db)
    assert [m["entry_id"] for m in ok_res["matches"]] == ["L-2"]
    assert ok_res["matches"][0]["feedback_delta"] == 0.0


def test_narrative_finding_single_entry_and_excluded_from_anchor_mode(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    living = repo / ".living"
    fdir = living / "findings"
    fdir.mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "branching_graph.py").write_text("# graph\n", encoding="utf-8")
    (living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (fdir / "feature_shipped.md").write_text(
        "# Feature Shipped: Geometric Branching\n\n"
        "- **Date**: 2026-11-28\n\n"
        "Summary: Shipped multi-branch state persistence in `src/branching_graph.py`.\n\n"
        "## What shipped\n"
        "- Added state persistence in `src/branching_graph.py` with rollback support.\n\n"
        "## Files Touched\n"
        "- `src/branching_graph.py`\n\n"
        "### Implementation anchors\n"
        "- Look at `src/branching_graph.py`.\n",
        encoding="utf-8",
    )

    entries = mi.parse_living_entries(living)
    f_entries = [e for e in entries if e["source_file"] == "findings"]
    assert len(f_entries) == 1
    assert f_entries[0]["entry_id"] == "F-1"
    assert f_entries[0]["title"] == "Feature Shipped: Geometric Branching"
    assert not any("legacy" in e["entry_id"] for e in f_entries)

    db = repo / ".mycelium" / "idx.sqlite"
    mi.build_index(living, db)

    anchor_res = mi.query_index(living, mode="anchor", files=["src/branching_graph.py"], db_path=db)
    assert anchor_res["matches"] == []

    turn_res = mi.query_index(
        living,
        mode="turn",
        prompt="How does geometric branching persistence work in src/branching_graph.py?",
        db_path=db,
    )
    assert [m["entry_id"] for m in turn_res["matches"]] == ["F-1"]


def test_bold_colon_status_canonical_findings_hash_path_and_liveness(tmp_path: Path) -> None:
    repo = tmp_path / "repo#hash"
    living = repo / ".living"
    fdir = living / "findings"
    fdir.mkdir(parents=True)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "live_mod.py").write_text("# ok\n", encoding="utf-8")

    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-20] Keep active retry rule\n"
        "**Status: owner-confirmed**\n"
        "**Rule: Always verify `src/live_mod.py` checksum before committing.**\n\n"
        "### [2026-11-21] Bad deprecated retry rule\n"
        "**Status: rejected**\n"
        "- **Rule:** Disabled `src/live_mod.py` bypass check.\n\n"
        "### [2026-11-22] Deferred module rule\n"
        "- **Rule:** Validate `src/deferred_mod.py` schema on startup.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (fdir / "topic_metrics.md").write_text(
        "# topic_metrics\n\n"
        "## F-001: Batch calibration holds on cohort alpha\n"
        "**Status:** active\n"
        "**Claim:** Cohort alpha calibration holds with delta <= 0.02 in `src/live_mod.py`.\n"
        "**Implications:** Keep alpha calibration enabled.\n\n"
        "## F-002: Hypothesis on cohort beta rejected\n"
        "**Status: contradicted**\n"
        "**Claim:** Cohort beta calibration holds in `src/live_mod.py`.\n"
        "**Implications:** Superseded conjecture.\n",
        encoding="utf-8",
    )

    entries = {e["title"]: e for e in mi.parse_living_entries(living)}
    assert entries["Keep active retry rule"]["status"] == "active"
    assert entries["Bad deprecated retry rule"]["status"] == "rejected"
    assert entries["Batch calibration holds on cohort alpha"]["source_relpath"] == "findings/topic_metrics.md"
    assert entries["Hypothesis on cohort beta rejected"]["status"] == "contradicted"
    assert entries["Deferred module rule"]["liveness"] == "missing_target"

    db = repo / ".mycelium" / "idx.sqlite"
    mi.build_index(living, db)
    assert mi._is_index_fresh(living, db) is True

    # Rejected / contradicted entries stay excluded unless include_superseded=True
    q_res = mi.query_index(living, mode="anchor", files=["src/live_mod.py"], db_path=db)
    assert [m["entry_id"] for m in q_res["matches"]] == ["L-1"]

    # Adding missing target makes entry live immediately without index rebuild
    (repo / "src" / "deferred_mod.py").write_text("# created\n", encoding="utf-8")
    q_deferred = mi.query_index(living, mode="anchor", files=["src/deferred_mod.py"], db_path=db)
    assert [m["entry_id"] for m in q_deferred["matches"]] == ["L-3"]
    assert q_deferred["matches"][0]["liveness"] == "live"

    # Turn query hits F-1 (canonical ## F-001) and skips contradicted F-002
    q_f = mi.query_index(
        living,
        mode="turn",
        prompt="Does cohort calibration hold in src/live_mod.py?",
        db_path=db,
        max_results=5,
    )
    f_hits = [m for m in q_f["matches"] if m["source_file"] == "findings"]
    assert len(f_hits) == 1
    assert f_hits[0]["source_relpath"] == "findings/topic_metrics.md"

    # _format_context_with_items tracks only items actually fitting within max_chars
    fake_matches = [
        {"entry_id": "L-1", "date": "2026-11-20", "matched_by": ["file:a.py"], "title": "First " + ("x" * 60), "rule_summary": "r1"},
        {"entry_id": "L-2", "date": "2026-11-21", "matched_by": ["file:b.py"], "title": "Second " + ("y" * 60), "rule_summary": "r2"},
    ]
    ctx, delivered = mi._format_context_with_items(fake_matches, max_chars=160, detail_level="pill")
    assert len(delivered) == 1
    assert delivered[0]["entry_id"] == "L-1"
    assert "L-2" not in ctx


def test_edit_during_build_leaves_index_stale(tmp_path: Path, monkeypatch) -> None:
    """Fingerprints are taken before parsing, so an edit made mid-build is not
    recorded as already indexed."""
    living = _make_living(
        tmp_path,
        learnings="# Learnings\n\n### [2026-01-01] First rule\n- **Rule:** one.\n",
        decisions="# Decisions\n",
    )
    real_parse = mi._parse_living_with_stats

    def parse_then_edit(living_dir):
        result = real_parse(living_dir)
        with (living_dir / "learnings.md").open("a", encoding="utf-8") as fh:
            fh.write("\n### [2026-01-02] Second rule\n- **Rule:** two.\n")
        return result

    monkeypatch.setattr(mi, "_parse_living_with_stats", parse_then_edit)
    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db, force=True)
    monkeypatch.setattr(mi, "_parse_living_with_stats", real_parse)

    assert mi._is_index_fresh(living, db) is False
    stats = mi.build_index(living, db)
    assert stats["rebuilt"] is True
    assert stats["total_entries"] == 2


def test_index_built_by_the_previous_parser_is_rebuilt(tmp_path: Path) -> None:
    """The parser's supersession and finding-ID rules changed; an index stamped
    with the previous version must not pass as fresh when no file changed."""
    import sqlite3

    living = _make_living(
        tmp_path,
        learnings="# Learnings\n\n### [2026-01-01] First rule\n- **Rule:** one.\n",
        decisions="# Decisions\n",
    )
    db = tmp_path / "idx.sqlite"
    mi.build_index(living, db, force=True)
    assert mi._is_index_fresh(living, db) is True
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE meta SET value = 'm4' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    assert mi._is_index_fresh(living, db) is False
    assert mi.build_index(living, db)["rebuilt"] is True
    assert mi._is_index_fresh(living, db) is True


def test_supersedes_title_prefers_exact_match_over_earlier_prefix(tmp_path: Path) -> None:
    """A short earlier title that is a substring of the cited one must not win."""
    living = _make_living(
        tmp_path,
        decisions=(
            "# Decisions\n\n"
            "### [2025-01-01] Normalization\n"
            "- **Decision:** Normalize by library size.\n\n"
            "### [2025-02-01] Normalization for batch 2\n"
            "- **Decision:** Use spike-ins for batch 2.\n\n"
            "### [2025-03-01] Batch 2 uses library size after all\n"
            "- **Supersedes**: [2025-02-01] Normalization for batch 2\n"
            "- **Decision:** Spike-ins were degraded; revert.\n"
        ),
    )
    by_title = {e["title"]: e for e in mi.parse_living_entries(living)}
    assert by_title["Normalization"]["status"] == "active"
    assert by_title["Normalization for batch 2"]["status"] == "superseded"
    assert by_title["Normalization for batch 2"]["superseded_by"] == "D-3"


def test_supersedes_title_uses_cited_date_between_equal_titles(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        decisions=(
            "# Decisions\n\n"
            "### [2025-01-01] Reference genome choice\n"
            "- **Decision:** GRCh37.\n\n"
            "### [2025-02-01] Reference genome choice\n"
            "- **Decision:** GRCh38.\n\n"
            "### [2025-03-01] Switch to T2T\n"
            "- **Supersedes**: [2025-02-01] Reference genome choice\n"
            "- **Decision:** T2T-CHM13.\n"
        ),
    )
    by_date = {e["date"]: e for e in mi.parse_living_entries(living)}
    assert by_date["2025-01-01"]["status"] == "active"
    assert by_date["2025-02-01"]["status"] == "superseded"


def test_supersedes_fuzzy_title_picks_closest_not_first(tmp_path: Path) -> None:
    living = _make_living(
        tmp_path,
        decisions=(
            "# Decisions\n\n"
            "### [2025-01-01] Filter low-quality cells\n"
            "- **Decision:** 200 genes.\n\n"
            "### [2025-02-01] Filter low-quality cells by mitochondrial fraction\n"
            "- **Decision:** mito < 20%.\n\n"
            "### [2025-03-01] Relax mito threshold\n"
            "- **Supersedes**: Filter low-quality cells by mitochondrial fraction (v1)\n"
            "- **Decision:** mito < 25%.\n"
        ),
    )
    by_title = {e["title"]: e for e in mi.parse_living_entries(living)}
    assert by_title["Filter low-quality cells"]["status"] == "active"
    assert by_title["Filter low-quality cells by mitochondrial fraction"]["status"] == "superseded"
