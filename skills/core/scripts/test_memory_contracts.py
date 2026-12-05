"""Reusable contract tests for the 5 structural failure classes in Mycelium memory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import crystallize_findings as cf  # noqa: E402
import generate_index as gi  # noqa: E402
import hook_budget as hb  # noqa: E402
import memory_index as mi  # noqa: E402
import record_living_entry as rle  # noqa: E402
from mycelium_locks import LockError  # noqa: E402
from validate_structure import ValidationResult, check_entry_heading_levels  # noqa: E402

PLUGIN_ROOT = _SCRIPT_DIR.parents[2]
HEALTH_HOOK = PLUGIN_ROOT / "skills" / "core" / "hooks" / "mycelium-health.sh"


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".living" / "log").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "findings").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "conventions").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    return repo


# ---------------------------------------------------------------------------
# Class 1: Tolerant read parsing, intent-ranked rules, relation grammar, write round-trip
# ---------------------------------------------------------------------------


def test_class1_legacy_h2_bullet_and_container_coverage(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "## Overview\n\nIntro paragraph that is document boilerplate.\n\n"
        "## Post-contradiction pickle is never saved to disk (2026-04-04)\n\n"
        "We discovered that serialize_state() skips dumping after contradictions.\n\n"
        "## L-crossproj — Negative results are scientific outputs\n\n"
        "Always archive null results identically to positive outputs in results tables.\n\n"
        "## Standalone prose learning without explicit date\n\n"
        "When exporting large Parquet tables across partitions, enforce float64 dtype explicitly so downstream merges never downcast silently.\n\n"
        "## Group Container Heading\n\n"
        "### [2026-05-01] Canonical nested entry under container\n"
        "- **Rule:** Always pass explicit schema maps to load_cohort().\n"
        "- **Tags:** schema\n\n"
        "## Quick Dated Notes\n\n"
        "- **[2026-05-07] Avoid silent NaN drop in rank_corr()** — preserves cohort denominator counts in audit_cohort.py #stats\n"
        "- 2026-05-13 — Verify checkpoint hash inside artifacts/model_state.pt before resuming sweep\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

    info = mi.build_index(living, repo / ".mycelium" / "idx.sqlite")
    assert info["canonical_entries"] == 1
    assert info["legacy_entries"] == 3
    assert info["bullet_entries"] == 2
    assert info["skipped_sections"] == 0
    assert info["total_entries"] == 6

    hit = mi.query_index(living, mode="anchor", files=["audit_cohort.py"], db_path=repo / ".mycelium" / "idx.sqlite")
    assert len(hit["matches"]) == 1
    assert hit["matches"][0]["entry_id"].startswith("L-bullet-")


def test_class1_intent_ranked_rule_summary_prefers_root_cause_and_inline_rule(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-12] [CORRECTION] Parallel worker failure was quota, not lock contention\n"
        "The earlier cross-posted learning was a misdiagnosis that blamed config-file lock contention.\n"
        "**Actual root cause:** Account usage quota exhaustion hit both workers simultaneously.\n"
        "**Parallelism guidance correction:** Parallel workers remain safe when under quota limits.\n\n"
        "### [2026-11-13] Outlier filtering threshold check\n"
        "During numeric enrichment validation across cohorts we saw tail drift. **Rule:** Compute z-scores after batch alignment, never before.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

    entries = mi.parse_living_entries(living)
    assert "quota exhaustion" in entries[0]["rule_summary"].lower()
    assert "misdiagnosis" not in entries[0]["rule_summary"].lower()
    assert "z-scores after batch alignment" in entries[1]["rule_summary"].lower()


def test_class1_supersession_relation_grammar_and_cross_file_id(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-10-01] Temporary workaround for NaN bug\n"
        "- **Rule:** Drop NaN rows manually in script_alpha.py.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text(
        "# Decisions\n\n"
        "### [2026-11-14] Generate v6.5 label-blind maps\n"
        "- **Status:** active\n"
        "- **Supersedes:** none\n\n"
        "### [2026-11-14] Extended label-blind export fields\n"
        "- **Status:** active\n"
        "- **Supersedes:** none; supplements [2026-11-14] Generate v6.5 label-blind maps\n\n"
        "### [2026-11-15] Build S2 calibration set\n"
        "- **Status:** active\n"
        "- **Supersedes:** none\n\n"
        "### [2026-11-15] Finalize S2 edge cases\n"
        "- **Status:** active\n"
        "- **Supersedes:** none; completes [2026-11-15] Build S2 calibration set\n\n"
        "### [2026-11-16] Legacy threshold v1\n"
        "- **Status:** active\n\n"
        "### [2026-11-17] Replace legacy threshold with v2 and retire L-1\n"
        "- **Status:** active\n"
        "- **Supersedes:** [2026-11-16] Legacy threshold v1; L-1\n",
        encoding="utf-8",
    )

    entries = {e["entry_id"]: e for e in mi.parse_living_entries(living)}
    # Active entries cited after 'none; supplements/completes' MUST remain active
    assert entries["D-1"]["status"] == "active"
    assert entries["D-3"]["status"] == "active"
    # True replacement + cross-file L-1 ID supersession MUST take effect
    assert entries["D-5"]["status"] == "superseded"
    assert entries["D-5"]["superseded_by"] == "D-6"
    assert entries["L-1"]["status"] == "superseded"
    assert entries["L-1"]["superseded_by"] == "D-6"


def test_class1_write_side_roundtrip_and_validator(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"

    rle.record_learning(
        living,
        title="Pin float64 before Parquet merge",
        category="gotcha",
        rule="Cast numeric keys to float64 before merge_tables.py joins.",
        what_happened="Int32 keys silently overflowed during merge.",
        why_it_matters="Drops high-index samples silently.",
        applies_when="Whenever joining Parquet shards",
        not_applies_when="Small in-memory unit fixtures",
        anchors=["pipeline/merge_tables.py"],
        tags=["parquet", "dtypes"],
        mitigation_type="ambient-awareness",
        date="2026-11-28",
    )
    rle.record_decision(
        living,
        title="Use Polars lazy scan for shards",
        context="Memory spikes during shard concat.",
        decision="Adopt pl.scan_parquet() for >1GB joins.",
        status="active",
        supersedes="none",
        scope="pipeline/merge_tables.py",
        revisit_when="Dataset shrinks below 100MB",
        tags=["parquet"],
        date="2026-11-28",
    )
    f_res = rle.record_finding(
        living,
        topic="parquet_dtypes",
        claim="Polars scan reduces peak RSS by 68% on shard joins.",
        implications="Safe on 16GB laptops.",
        tags=["parquet", "memory"],
        dataset="benchmark-v1",
        result="-68% RSS",
        date="2026-11-28",
    )
    assert f_res["finding_id"] == "F-001"

    # Reject ambiguous 'none; supplements ...' and positional D-1 at write time
    with pytest.raises(ValueError, match="Ambiguous --supersedes"):
        rle.record_decision(
            living,
            title="Bad supersession",
            context="c",
            decision="d",
            supersedes="none; supplements [2026-11-28] Use Polars lazy scan for shards",
        )
    with pytest.raises(ValueError, match="Positional ID"):
        rle.record_decision(
            living,
            title="Positional citation",
            context="c",
            decision="d",
            supersedes="D-1",
        )

    # Downstream parsers + structure validator + crystallize_findings + validate_living must agree cleanly
    res = ValidationResult()
    check_entry_heading_levels(repo, res)
    assert res.errors == [] and res.warnings == []

    assert len(gi.collect_entries(living / "learnings.md", "learnings", "L")) == 1
    assert len(gi.collect_entries(living / "decisions.md", "decisions", "D")) == 1
    parsed_topic = cf.parse_topic_file(living / "findings" / "parquet_dtypes.md")
    assert parsed_topic["finding_count"] == 1

    lint = rle.validate_living(living)
    assert lint["valid"] is True and lint["issues"] == []


# ---------------------------------------------------------------------------
# Class 2: Empirical repo-filesystem multiplicity (language-agnostic)
# ---------------------------------------------------------------------------


def test_class2_repo_multiplicity_suppresses_ambiguous_basenames(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "crates" / "pkg_a").mkdir(parents=True)
    (repo / "crates" / "pkg_b").mkdir(parents=True)
    (repo / "crates" / "pkg_c").mkdir(parents=True)
    (repo / "crates" / "pkg_a" / "widget.rs").write_text("// pkg_a\n", encoding="utf-8")
    (repo / "crates" / "pkg_b" / "widget.rs").write_text("// pkg_b\n", encoding="utf-8")
    (repo / "crates" / "pkg_c" / "unique_engine.rs").write_text("// pkg_c\n", encoding="utf-8")

    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-10] Package A widget lifetime quirk\n"
        "- **Rule:** Borrow buffer explicitly inside `crates/pkg_a/widget.rs`.\n\n"
        "### [2026-11-11] Unique engine panic guard\n"
        "- **Rule:** Check capacity inside `unique_engine.rs`.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

    db = repo / ".mycelium" / "idx.sqlite"
    mi.build_index(living, db)

    # Touching pkg_b/widget.rs MUST NOT recall pkg_a/widget.rs via bare filename collision!
    miss_other_pkg = mi.query_index(living, mode="anchor", files=["crates/pkg_b/widget.rs"], db_path=db)
    assert miss_other_pkg["matches"] == []

    # Touching pkg_a/widget.rs recalls L-1 via path match
    hit_pkg_a = mi.query_index(living, mode="anchor", files=["crates/pkg_a/widget.rs"], db_path=db)
    assert [m["entry_id"] for m in hit_pkg_a["matches"]] == ["L-1"]

    # Touching unique_engine.rs anywhere recalls L-2 via unique basename
    hit_unique = mi.query_index(living, mode="anchor", files=["crates/pkg_c/unique_engine.rs"], db_path=db)
    assert [m["entry_id"] for m in hit_unique["matches"]] == ["L-2"]


# ---------------------------------------------------------------------------
# Class 3: Canonical repo-tree grounding + path-suffix hierarchy
# ---------------------------------------------------------------------------


def test_class3_monorepo_path_prefix_and_grounding(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "services" / "sub" / "dir").mkdir(parents=True)
    target = repo / "services" / "sub" / "dir" / "calc.py"
    target.write_text("def compute(): return 1\n", encoding="utf-8")

    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-10] Rounding bug in calc\n"
        "- **Rule:** Always pass Decimal mode into `sub/dir/calc.py`.\n\n"
        "### [2026-11-11] Two-segment path invariant\n"
        "- **Rule:** Validate input shape inside `nested/two_seg_tool.py`.\n\n"
        "### [2026-11-12] Three-segment reverse lookup invariant\n"
        "- **Rule:** Guard timeout inside `deep/pkg/sub/reverse_three.py`.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

    db = repo / ".mycelium" / "idx.sqlite"
    mi.build_index(living, db)

    # Query with deeper monorepo prefix
    hit_prefixed = mi.query_index(
        living, mode="anchor", files=["services/sub/dir/calc.py"], db_path=db
    )
    assert [m["entry_id"] for m in hit_prefixed["matches"]] == ["L-1"]

    # Query with absolute path inside repo
    hit_abs = mi.query_index(living, mode="anchor", files=[str(target)], db_path=db)
    assert [m["entry_id"] for m in hit_abs["matches"]] == ["L-1"]

    # 2-segment indexed path matched from wrapped monorepo path
    hit_two = mi.query_index(
        living, mode="anchor", files=["monorepo_wrapper/nested/two_seg_tool.py"], db_path=db
    )
    assert [m["entry_id"] for m in hit_two["matches"]] == ["L-2"]

    # 4-segment indexed path matched from partial 2-segment working-dir path
    hit_rev = mi.query_index(
        living, mode="anchor", files=["sub/reverse_three.py"], db_path=db
    )
    assert [m["entry_id"] for m in hit_rev["matches"]] == ["L-3"]


# ---------------------------------------------------------------------------
# Class 4: Shared hook-envelope budget across both output channels
# ---------------------------------------------------------------------------


def test_class4_hook_budget_caps_both_session_start_channels(tmp_path: Path) -> None:
    repo = tmp_path / "huge-handoff-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".living" / "log").mkdir(parents=True)
    (repo / ".living" / "findings").mkdir(parents=True)
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-01] Sample\n- **Rule:** Check dtype.\n- **Tags:** dtype\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    state_dir = repo / ".mycelium"
    state_dir.mkdir(exist_ok=True)
    big_handoff = "# Last Session\n" + "\n".join(
        f"- Completed verification step {i} across module_{i}.py with full trace."
        for i in range(400)
    )
    (state_dir / "last-session.md").write_text(big_handoff, encoding="utf-8")

    payload = json.dumps({"cwd": str(repo), "source": "startup", "session_id": "budget-1"})
    proc = subprocess.run(
        ["bash", str(HEALTH_HOOK)],
        input=payload,
        text=True,
        capture_output=True,
        cwd=repo,
        check=True,
    )
    data = json.loads(proc.stdout)
    ctx = data["hookSpecificOutput"]["additionalContext"]
    sys_msg = data["systemMessage"]
    assert len(ctx) <= hb.DEFAULT_CONTEXT_BUDGET
    assert len(sys_msg) <= hb.DEFAULT_SYSTEM_BUDGET
    assert "SESSION RESUME" in sys_msg
    assert "[trimmed" in sys_msg


# ---------------------------------------------------------------------------
# Class 5: Symlink containment, fail-open read-only DB, fuzz & concurrency
# ---------------------------------------------------------------------------


def test_class5_symlink_refusal_and_readonly_memory_fallback(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"
    secret = tmp_path / "outside_secret.md"
    secret.write_text("# Secret\n\n### [2026-11-01] Secret leak\n- **Rule:** Exposed.\n", encoding="utf-8")
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (living / "learnings.md").symlink_to(secret)

    with pytest.raises(ValueError, match="Refusing symlinked"):
        mi.parse_living_entries(living)
    with pytest.raises(ValueError, match="Refusing symlinked"):
        mi.build_index(living, repo / ".mycelium" / "idx.sqlite")
    with pytest.raises(LockError, match="Refusing symlinked"):
        rle.record_learning(
            living,
            title="Blocked",
            category="gotcha",
            rule="Blocked",
            what_happened="w",
            why_it_matters="y",
        )
    assert rle.validate_living(living)["valid"] is False

    # Replace symlink with real file and test read-only DB directory fallback
    (living / "learnings.md").unlink()
    (living / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-10] Read-only test rule\n- **Rule:** Protect `ro_target.py`.\n",
        encoding="utf-8",
    )
    # Explicit external --db inside a symlinked external temp dir (like macOS /tmp -> /private/tmp)
    # MUST work, while symlinked .mycelium inside repo OR symlinked DB file MUST still raise ValueError.
    real_ext = tmp_path / "private_tmp_real"
    real_ext.mkdir()
    sym_ext = tmp_path / "tmp_symlink_alias"
    sym_ext.symlink_to(real_ext)
    ext_res = mi.query_index(
        living, mode="anchor", files=["ro_target.py"], db_path=sym_ext / "ext.sqlite"
    )
    assert ext_res["db_mode"] == "disk"
    assert [m["entry_id"] for m in ext_res["matches"]] == ["L-1"]

    sym_mycelium = repo / ".mycelium"
    sym_mycelium.symlink_to(real_ext)
    with pytest.raises(ValueError, match="Refusing symlinked"):
        mi.build_index(living)
    sym_mycelium.unlink()

    sym_db = tmp_path / "sym_idx.sqlite"
    sym_db.symlink_to(real_ext / "ext.sqlite")
    with pytest.raises(ValueError, match="Refusing symlinked"):
        mi.query_index(living, mode="anchor", files=["ro_target.py"], db_path=sym_db)

    ro_dir = tmp_path / "ro_db_dir"
    ro_dir.mkdir()
    os.chmod(ro_dir, 0o555)
    try:
        res = mi.query_index(
            living,
            mode="anchor",
            files=["ro_target.py"],
            db_path=ro_dir / "idx.sqlite",
        )
        assert res["db_mode"] == "memory_fallback"
        assert [m["entry_id"] for m in res["matches"]] == ["L-1"]
    finally:
        os.chmod(ro_dir, 0o755)


def test_class5_concurrency_and_adversarial_fuzz(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n### [2026-11-10] Concurrent rule\n- **Rule:** Check `worker_pool.py` timeouts.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    db = repo / ".mycelium" / "idx.sqlite"

    def _worker(idx: int) -> list[str]:
        res = mi.query_index(living, mode="anchor", files=["worker_pool.py"], db_path=db)
        return [m["entry_id"] for m in res["matches"]]

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_worker, range(10)))
    assert all(r == ["L-1"] for r in results)
    assert not list((repo / ".mycelium").glob("*.tmp"))

    for nasty in (
        "",
        "   ",
        "AND OR NOT NEAR",
        '"""(((*^:)))',
        "'; DROP TABLE entries; --",
        "token " * 3000,
        "θ — · 1·34 🚀 中文",
        "null\x00byte\x01",
    ):
        out = mi.query_index(living, mode="turn", prompt=nasty, db_path=db)
        assert isinstance(out["matches"], list)


def test_class1_bare_exception_names_filtered_while_message_errors_match(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    living = repo / ".living"
    (living / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-10] Generic KeyError discussion without concrete trace\n"
        "- **Rule:** Always handle missing dictionary keys (`KeyError`, `RuntimeError`) defensively.\n\n"
        "### [2026-11-11] Missing theta_theme key on contradiction pickle\n"
        "- **Rule:** Upgrade legacy graphs missing `theta_theme`: `KeyError: 'theta_theme'`.\n",
        encoding="utf-8",
    )
    (living / "decisions.md").write_text("# Decisions\n", encoding="utf-8")

    # Bare exception names inside L-1 MUST NOT create error:keyerror or symbol:keyerror noise
    l1_anchors = mi.parse_living_entries(living)[0]["anchors"]
    assert not any(v in {"keyerror", "runtimeerror"} for _, v, _ in l1_anchors)

    # Unrelated generic traceback MUST stay silent (including 'NoneType' type noise)
    assert not any(
        v == "nonetype"
        for _, v in mi._extract_query_anchors(repo, error="TypeError: unsupported operand type(s) for +: 'NoneType' and 'str'")
    )
    for unrelated_err in (
        "Traceback (most recent call last):\n  KeyError: 'unrelated_column'\n",
        "TypeError: unsupported operand type(s) for +: 'NoneType' and 'str' in scratch_foo_991\n",
    ):
        miss = mi.query_index(
            living,
            mode="anchor",
            error=unrelated_err,
            db_path=repo / ".mycelium" / "idx.sqlite",
        )
        assert miss["matches"] == []

    # Message-bearing traceback MUST match L-2 cleanly
    hit = mi.query_index(
        living,
        mode="anchor",
        error="Traceback (most recent call last):\n  File \"pkg/load.py\", line 12\nKeyError: 'theta_theme'\n",
        db_path=repo / ".mycelium" / "idx.sqlite",
    )
    assert [m["entry_id"] for m in hit["matches"]] == ["L-2"]


def test_concurrent_first_append_and_global_dedup_under_lock(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    living = tmp_path / "proj" / ".living"
    living.mkdir(parents=True)

    def _append_worker(idx: int) -> dict[str, object]:
        return rle.record_learning(
            living,
            title=f"Concurrent learning {idx}",
            category="gotcha",
            rule=f"Rule {idx}",
            what_happened="race",
            why_it_matters="integrity",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(_append_worker, range(4)))
    learn_text = (living / "learnings.md").read_text(encoding="utf-8")
    assert learn_text.count("# Learnings") == 1
    for idx in range(4):
        assert f"Concurrent learning {idx}" in learn_text

    gdir = tmp_path / "global_k"
    gdir.mkdir()

    def _global_worker(_idx: int) -> dict[str, object]:
        return rle.record_global_learning(
            gdir,
            domain="python",
            title="Concurrent dedup rule",
            what="Check utf-8 encoding cleanly",
            evidence="unit test",
            when_useful="reading csv files",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        g_res = list(pool.map(_global_worker, range(4)))
    recorded_cnt = sum(1 for r in g_res if r["status"] == "recorded")
    assert recorded_cnt == 1
