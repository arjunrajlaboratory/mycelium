"""Tests for Pillar A: detect_recurrence speedup and Automated Hardening Queue."""

from __future__ import annotations

from collections import defaultdict
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.platform

_SCRIPT_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPT_DIR.parents[2]
_HOOKS_DIR = _SCRIPT_DIR.parent / "hooks"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import detect_recurrence as dr  # noqa: E402
import hardening_queue as hq  # noqa: E402
import memory_index as mi  # noqa: E402
import recall_attribution as ra  # noqa: E402


def _brute_force_cluster(
    records: list[dict],
    threshold: float,
    cohesion_threshold: float = 0.4,
) -> list[tuple[list[tuple[dict, float, float, float]], float]]:
    """Reference brute-force clustering matching original detect_recurrence logic."""
    n = len(records)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        parent[find(x)] = find(y)

    sim_store: dict[tuple[int, int], tuple[float, float, float]] = {}
    for i in range(n):
        for j in range(i + 1, n):
            combined, tag_sim, term_sim = dr._combined_sim(records[i], records[j])
            if combined >= threshold:
                union(i, j)
                sim_store[(i, j)] = (combined, tag_sim, term_sim)

    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)

    clusters = []
    for members in groups.values():
        if len(members) < 2:
            continue
        rep = members[0]
        cluster = []
        for idx in members:
            if idx == rep:
                cluster.append((records[idx], 1.0, 1.0, 1.0))
            else:
                key = (min(rep, idx), max(rep, idx))
                sims = sim_store.get(key) or dr._combined_sim(records[rep], records[idx])
                cluster.append((records[idx], sims[0], sims[1], sims[2]))
        validated, avg_coh = dr._validate_cohesion(cluster, records, cohesion_threshold)
        if validated:
            clusters.append((validated, avg_coh))
    return clusters


def _cluster_signature(
    clusters: list[tuple[list[tuple[dict, float, float, float]], float]],
) -> list[tuple[list[tuple[str, float, float, float]], float]]:
    out = []
    for cluster, avg_coh in clusters:
        members = [
            (rec["id"], round(sim, 9), round(tsim, 9), round(ksim, 9))
            for rec, sim, tsim, ksim in cluster
        ]
        out.append((members, round(avg_coh, 9)))
    return out


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / ".living" / "log").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "findings").mkdir(parents=True, exist_ok=True)
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def test_detect_recurrence_single_pass_matches_slice_entry_text(tmp_path: Path) -> None:
    path = tmp_path / "learnings.md"
    path.write_text(
        "# Learnings\n\n"
        "## [2026-01-01] Legacy note\n"
        "Legacy body line 1.\n\n"
        "Legacy body line 2.\n\n"
        "### [2026-02-01] Canonical with fence\n"
        "**Tags**: [alpha, beta]\n"
        "**mitigation_type**: ambient-awareness\n\n"
        "```markdown\n"
        "### [2026-02-02] Fenced example\n"
        "Inside fence.\n"
        "```\n\n"
        "After fence.\n\n"
        "### [2026-03-01] Third entry\n"
        "**Tags**: [gamma]\n"
        "Final line.\n\n",
        encoding="utf-8",
    )
    recs = dr.collect_learning_records(path)
    assert len(recs) == 3
    for rec in recs:
        prefix = "## " if str(rec["id"]).startswith("L-legacy-") else "### "
        expected = dr._slice_entry_text(path, prefix, rec["line_no"])
        assert rec["body"] == expected


@pytest.mark.parametrize("threshold", [0.0, 0.35, 0.45, 0.5, 0.65])
def test_detect_recurrence_inverted_index_parity_with_brute_force(
    tmp_path: Path, threshold: float
) -> None:
    path = tmp_path / "learnings.md"
    path.write_text(
        "# Learnings\n\n"
        "### [2026-10-01] Barcode swap in plate three\n"
        "**Tags**: [barcodes, plate-qc]\n"
        "**mitigation_type**: ambient-awareness\n"
        "Plate three wells A1 and A2 swapped sample barcodes during demultiplexing.\n\n"
        "### [2026-10-02] Plate three barcode mismatch\n"
        "**Tags**: [barcodes, plate-qc]\n"
        "**mitigation_type**: ambient-awareness\n"
        "Plate three wells A1 and A2 had swapped sample barcodes during demultiplexing.\n\n"
        "### [2026-10-03] Term-only exact duplicate without tags\n"
        "**mitigation_type**: ambient-awareness\n"
        "Zirconium calibration drift requires recalibrating spectrometer wavelength offset.\n\n"
        "### [2026-10-04] Term-only near duplicate without tags\n"
        "**mitigation_type**: ambient-awareness\n"
        "Zirconium calibration drift requires recalibrating spectrometer wavelength offset.\n\n"
        "### [2026-10-05] Tag-only partial overlap\n"
        "**Tags**: [barcodes]\n"
        "**mitigation_type**: convention\n"
        "Unrelated text about sequencing adapter trimming.\n\n"
        "### [2026-10-06] Empty body with unique tag\n"
        "**Tags**: [singleton]\n\n"
        "### [2026-10-07] Completely disjoint entry\n"
        "**Tags**: [orthogonality]\n"
        "Covariance matrix eigenvalues must remain strictly positive.\n",
        encoding="utf-8",
    )
    recs = dr._build_tfidf(dr.collect_learning_records(path))
    fast = dr._union_find_cluster(recs, threshold, cohesion_threshold=0.4)
    brute = _brute_force_cluster(recs, threshold, cohesion_threshold=0.4)
    assert _cluster_signature(fast) == _cluster_signature(brute)


def test_detect_recurrence_dense_tag_unified_allpairs_parity(tmp_path: Path) -> None:
    """Exercise _unified_allpairs_candidates (total_tag_pairs > 50,000) and verify exact parity."""
    path = tmp_path / "learnings.md"
    blocks = ["# Learnings\n"]
    # 330 entries all sharing "common-tag" -> 330*329/2 = 54,285 > 50,000 tag pairs
    for i in range(330):
        b = i // 2  # pairs share exact text + topic tag
        blocks.append(
            f"### [2026-10-{(i % 28) + 1:02d}] Dense tag note {i}\n"
            f"**Tags**: [common-tag, group-{b}, extra-{i % 19}]\n"
            f"token-{b}-alpha token-{b}-beta token-{i}-uniq.\n"
        )
    path.write_text("\n".join(blocks), encoding="utf-8")
    recs = dr._build_tfidf(dr.collect_learning_records(path))
    fast = dr._union_find_cluster(recs, 0.45, cohesion_threshold=0.4)
    brute = _brute_force_cluster(recs, 0.45, cohesion_threshold=0.4)
    assert len(fast) > 0
    assert _cluster_signature(fast) == _cluster_signature(brute)


def test_detect_recurrence_performance_1300_entries(tmp_path: Path) -> None:
    path = tmp_path / "learnings.md"
    blocks = ["# Learnings\n"]
    for i in range(1320):
        topic = i % 110
        blocks.append(
            f"### [2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}] Entry {i} domain_{topic}\n"
            f"**Tags**: [topic-{topic}, module-{i % 65}, stage-{i % 45}]\n"
            f"**mitigation_type**: ambient-awareness\n"
            f"Observed drift_{topic} in artifact_{i % 130} during stage_{i % 45} "
            f"requiring guard_{i % 150} on column_{i % 170}.\n"
        )
    path.write_text("\n".join(blocks), encoding="utf-8")

    # CPU time, not wall-clock: the macOS job runs this beside other xdist
    # workers that spawn shells. About 0.08 s on a laptop; the macOS runner
    # has measured up to 0.7 s wall-clock. The quadratic code this replaced
    # took about 11 s here, so the bound still catches a return to it. Scaling is checked
    # separately, by ratio, in the test below.
    t0 = time.process_time()
    recs = dr.collect_learning_records(path)
    recs = dr._build_tfidf(recs)
    clusters = dr._union_find_cluster(recs, 0.45, 0.4)
    elapsed = time.process_time() - t0
    assert len(recs) == 1320
    assert isinstance(clusters, list)
    assert elapsed < 5.0, f"detect_recurrence took {elapsed:.2f} s CPU (>= 5 s)"


def _write_namespaced_learnings(path: Path, copies: int, dense: bool) -> None:
    """Write ``copies`` disjoint copies of a 330-entry learnings block.

    Each copy has its own tags and vocabulary, so near-duplicate pairs, and
    therefore the work a linear algorithm must do, grow exactly with
    ``copies``. ``dense`` adds a tag shared by every entry of a copy, which
    pushes ``_candidate_pairs`` onto its unified AllPairs path.
    """
    blocks = ["# Learnings\n"]
    for c in range(copies):
        extra = f", common-{c}" if dense else ""
        for i in range(330):
            topic = i % 28
            blocks.append(
                f"### [2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}] Entry {c} {i} domain{c}x{topic}\n"
                f"**Tags**: [topic-{c}-{topic}, module-{c}-{i % 16}, stage-{c}-{i % 11}{extra}]\n"
                f"**mitigation_type**: ambient-awareness\n"
                f"Observed drift{c}x{topic} in artifact{c}x{i % 33} during stage{c}x{i % 11} "
                f"requiring guard{c}x{i % 37} on column{c}x{i % 43}.\n"
            )
    path.write_text("\n".join(blocks), encoding="utf-8")


@pytest.mark.parametrize("dense", [False, True], ids=["tag-postings", "unified-allpairs"])
def test_detect_recurrence_cost_grows_linearly(tmp_path: Path, dense: bool) -> None:
    # A timing ratio, not an absolute time, so the test holds on a slow or
    # loaded runner. Four times the entries costs about 4.2x; the old
    # all-pairs similarity loop costs about 18x and the old per-entry file
    # re-read about 12x (both checked by reintroducing them). Runs alternate
    # sizes and keep the best CPU time of each, so a burst of load cannot
    # land on only one side.
    import gc

    paths = {}
    for copies in (1, 4):
        paths[copies] = tmp_path / f"learnings_{copies}.md"
        _write_namespaced_learnings(paths[copies], copies, dense)

    best = {1: float("inf"), 4: float("inf")}
    for _ in range(3):
        for copies, path in paths.items():
            gc.collect()
            t0 = time.process_time()
            recs = dr._build_tfidf(dr.collect_learning_records(path))
            clusters = dr._union_find_cluster(recs, 0.45, 0.4)
            best[copies] = min(best[copies], time.process_time() - t0)
            assert len(recs) == 330 * copies
            assert clusters

    small, large = max(best[1], 0.005), best[4]
    assert large < 8 * small, (
        f"4x the learnings cost {large / small:.1f}x the CPU time "
        f"({small * 1000:.0f} ms -> {large * 1000:.0f} ms); expected about 4x"
    )


def test_queue_priority_dedup_caching_and_auto_retirement(tmp_path: Path) -> None:
    repo = tmp_path / "hq_repo"
    (repo / ".living" / "log").mkdir(parents=True)
    (repo / ".mycelium").mkdir(parents=True)
    (repo / ".living" / "decisions.md").write_text("# Decisions\n", encoding="utf-8")
    (repo / ".living" / "conventions.md").write_text("# Conventions\n", encoding="utf-8")
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-01] Repeated crash in http timeout\n"
        "**Tags**: [http, timeout]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_http.py`, assert timeout=15 is passed.\n"
        "Missing timeout caused hang.\n\n"
        "### [2026-11-02] Duplicate barcode swap one\n"
        "**Tags**: [plate, barcode]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_plate.py`, assert plate3 A1 maps to BC01.\n"
        "Plate three wells A1 and A2 swapped barcodes during demultiplexing.\n\n"
        "### [2026-11-03] Duplicate barcode swap two\n"
        "**Tags**: [plate, barcode]\n"
        "**mitigation_type**: ambient-awareness\n"
        "Plate three wells A1 and A2 swapped barcodes during demultiplexing.\n\n"
        "### [2026-11-04] Standalone concrete candidate\n"
        "**Tags**: [schema]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_schema.py`, assert column `sample_id` is unique.\n"
        "Duplicate sample_id rows broke downstream join.\n\n"
        "### [2026-11-05] Vague candidate should be ignored\n"
        "**Tags**: [misc-a]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: be careful\n\n"
        "### [2026-11-06] Placeholder candidate ignored\n"
        "**Tags**: [misc-b]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: <test / schema check / none>\n\n"
        "### [2026-11-07] Already structural entry\n"
        "**Tags**: [done]\n"
        "**mitigation_type**: structural\n"
        "**structural_mitigation_candidate**: In `tests/test_done.py`, assert x == 1. Shipped: tests/test_done.py (2026-11-07).\n\n"
        "### [2026-11-08] Superseded entry ignored\n"
        "**Tags**: [old]\n"
        "**Status**: superseded\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_old.py`, assert old check.\n",
        encoding="utf-8",
    )

    entries = {e["entry_id"]: e for e in mi.parse_living_entries(repo / ".living")}
    ckey_1 = entries["L-1"]["canonical_key"]
    ledger = {
        "schema_version": ra.LEDGER_SCHEMA_VERSION,
        "updated_at": "2026-11-10T00:00:00Z",
        "sessions_seen": ["s1", "s2"],
        "session_outcomes": {},
        "entries": {
            ckey_1: {
                "canonical_key": ckey_1,
                "entry_id": "L-1",
                "tier": "local",
                "source_file": "learnings",
                "mitigation_type": "ambient-awareness",
                "status": "active",
                "title": entries["L-1"]["title"],
                "times_injected": 2,
                "post_injection_error": 2,
                "verified_crash_resolved": 0,
                "outcomes": {"post_injection_error": 2},
                "escalation": "needs_structural_hardening",
                "quarantined": True,
            }
        },
    }
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps(ledger, indent=2), encoding="utf-8"
    )

    res1 = hq.refresh_queue(repo)
    assert res1["ok"] is True
    assert res1["cached"] is False
    items = res1["items"]
    assert [it["source"] for it in items] == [
        "recall_violated",
        "recurring_cluster",
        "unshipped_candidate",
    ]
    assert [it["priority"] for it in items] == [100, 70, 40]
    assert items[0]["entry_id"] == "L-1"
    assert set(items[1]["member_ids"]) == {"L-2", "L-3"}
    assert items[2]["entry_id"] == "L-4"
    assert res1["total_pending"] == 3

    # Cache hit when unchanged
    t0 = time.perf_counter()
    res2 = hq.refresh_queue(repo)
    cache_ms = (time.perf_counter() - t0) * 1000.0
    assert res2["cached"] is True
    assert cache_ms < 50.0

    # Invalidate cache when recall-ledger.json changes
    ledger["updated_at"] = "2026-11-11T00:00:00Z"
    (repo / ".mycelium" / "recall-ledger.json").write_text(
        json.dumps(ledger, indent=2) + "\n", encoding="utf-8"
    )
    res3 = hq.refresh_queue(repo)
    assert res3["cached"] is False

    # Auto-retire L-4 via wrapped Shipped: note and L-1 via mitigation_type: structural
    text = (repo / ".living" / "learnings.md").read_text(encoding="utf-8")
    text = text.replace(
        "In `tests/test_http.py`, assert timeout=15 is passed.",
        "In `tests/test_http.py`, assert timeout=15 is passed. Shipped: tests/test_http.py (2026-12-01).",
    )
    text = text.replace(
        "**mitigation_type**: ambient-awareness\n**structural_mitigation_candidate**: In `tests/test_http.py`",
        "**mitigation_type**: structural\n**structural_mitigation_candidate**: In `tests/test_http.py`",
    )
    text = text.replace(
        "In `tests/test_schema.py`, assert column `sample_id` is unique.",
        "In `tests/test_schema.py`, assert column `sample_id` is unique.\n  Shipped: tests/test_schema.py (2026-12-01).",
    )
    (repo / ".living" / "learnings.md").write_text(text, encoding="utf-8")

    res4 = hq.refresh_queue(repo)
    assert res4["cached"] is False
    assert [it["source"] for it in res4["items"]] == ["recurring_cluster"]
    assert res4["total_pending"] == 1


def test_dismiss_undismiss_and_persistence_across_refresh(tmp_path: Path) -> None:
    repo = tmp_path / "dismiss_repo"
    (repo / ".living" / "log").mkdir(parents=True)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-10] Check missing nulls\n"
        "**Tags**: [validation]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_nulls.py`, assert df.isna().sum().sum() == 0.\n",
        encoding="utf-8",
    )

    res = hq.refresh_queue(repo)
    assert res["total_pending"] == 1
    item = res["items"][0]

    # Dismiss by entry_id ("L-1")
    dres = hq.dismiss_item(repo, "L-1", reason="covered elsewhere")
    assert dres["ok"] is True
    assert dres["dismissed_id"] == item["id"]
    assert dres["total_pending"] == 0

    listed = hq.list_items(repo)
    assert listed["items"] == []
    assert listed["total_pending"] == 0
    assert hq.format_summary_line(repo) == ""

    listed_all = hq.list_items(repo, include_dismissed=True)
    assert item["id"] in listed_all["dismissed"]

    # Survives force refresh and learnings.md addition
    with (repo / ".living" / "learnings.md").open("a", encoding="utf-8") as fh:
        fh.write(
            "\n### [2026-11-11] Second check\n"
            "**Tags**: [formatting]\n"
            "**mitigation_type**: ambient-awareness\n"
            "**structural_mitigation_candidate**: In `tests/test_second.py`, assert len(rows) > 0.\n"
        )
    res_after = hq.refresh_queue(repo)
    assert [it["entry_id"] for it in res_after["items"]] == ["L-2"]
    assert item["id"] in res_after["dismissed"]

    # Undismiss by entry_id restores L-1
    ures = hq.undismiss_item(repo, "L-1")
    assert ures["ok"] is True
    assert ures["total_pending"] == 2
    listed_after = hq.list_items(repo)
    assert {it["entry_id"] for it in listed_after["items"]} == {"L-1", "L-2"}


def test_summary_line_budget_and_empty_behavior(tmp_path: Path) -> None:
    repo = tmp_path / "budget_repo"
    (repo / ".living" / "log").mkdir(parents=True)
    # Missing queue file -> empty summary
    assert hq.format_summary_line(repo) == ""

    lines = ["# Learnings\n"]
    for i in range(6):
        lines.append(
            f"### [2026-11-{10 + i:02d}] Very long learning title number {i} about validating downstream tables\n"
            f"**Tags**: [tag-{i}]\n"
            f"**mitigation_type**: ambient-awareness\n"
            f"**structural_mitigation_candidate**: In `tests/test_item_{i}.py`, assert invariant_{i}() holds.\n"
        )
    (repo / ".living" / "learnings.md").write_text("\n".join(lines), encoding="utf-8")
    hq.refresh_queue(repo)

    summary = hq.format_summary_line(repo, limit=3, max_chars=220)
    assert summary.startswith("MYCELIUM HARDENING QUEUE (6 pending; run /mycelium:harden):")
    assert len(summary) <= 220
    assert "\n" not in summary


def test_symlink_safety_refuses_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")

    # Symlinked .living
    repo1 = tmp_path / "repo_sym_living"
    real_living = tmp_path / "real_living"
    real_living.mkdir()
    (real_living / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    repo1.mkdir()
    (repo1 / ".living").symlink_to(real_living)
    res1 = hq.refresh_queue(repo1)
    assert res1["ok"] is False
    assert res1.get("skipped_symlink") is True
    assert not (repo1 / ".mycelium" / "hardening-queue.json").exists()

    # Symlinked hardening-queue.json
    repo2 = tmp_path / "repo_sym_queue"
    (repo2 / ".living").mkdir(parents=True)
    (repo2 / ".living" / "learnings.md").write_text("# Learnings\n", encoding="utf-8")
    (repo2 / ".mycelium").mkdir(parents=True)
    (repo2 / ".mycelium" / "hardening-queue.json").symlink_to(outside)
    res2 = hq.refresh_queue(repo2)
    assert res2["ok"] is False
    assert res2.get("skipped_symlink") is True
    assert hq.format_summary_line(repo2) == ""


def test_hooks_surface_and_refresh_hardening_queue(tmp_path: Path) -> None:
    repo = tmp_path / "hook_repo"
    _init_git_repo(repo)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-11-12] Guard column names in export\n"
        "**Tags**: [export, schema]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_export.py`, assert columns match schema.\n",
        encoding="utf-8",
    )

    # Session 1 starts (opens session state), then Stop refreshes hardening-queue.json
    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = "claude"
    start1_payload = json.dumps({"cwd": str(repo), "source": "startup", "session_id": "hq-stop-1"})
    start1_proc = subprocess.run(
        ["bash", str(_HOOKS_DIR / "mycelium-health.sh")],
        input=start1_payload,
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    assert "MYCELIUM HARDENING QUEUE" not in start1_proc.stdout

    stop_payload = json.dumps({"cwd": str(repo), "session_id": "hq-stop-1", "hook_event_name": "Stop"})
    stop_proc = subprocess.run(
        ["bash", str(_HOOKS_DIR / "mycelium-stop-check.sh")],
        input=stop_payload,
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    assert stop_proc.returncode == 0
    queue_file = repo / ".mycelium" / "hardening-queue.json"
    assert queue_file.is_file()
    data = json.loads(queue_file.read_text(encoding="utf-8"))
    assert data["total_pending"] == 1
    assert data["items"][0]["entry_id"] == "L-1"

    # Session 2 SessionStart -> surfaces MYCELIUM HARDENING QUEUE
    start2_payload = json.dumps({"cwd": str(repo), "source": "startup", "session_id": "hq-start-2"})
    health_proc = subprocess.run(
        ["bash", str(_HOOKS_DIR / "mycelium-health.sh")],
        input=start2_payload,
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    out = json.loads(health_proc.stdout)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM HARDENING QUEUE (1 pending; run /mycelium:harden):" in ctx
    assert "Guard column names in export" in ctx


def test_bulleted_mitigation_and_tags_are_recognized(tmp_path: Path) -> None:
    repo = tmp_path / "bullet_repo"
    _init_git_repo(repo)
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-12-01] Bulleted dropna hides patient attrition\n"
        "- **Tags**: pandas, missingness\n"
        "- **mitigation_type**: ambient-awareness\n"
        "- **structural_mitigation_candidate**: Assert row count conservation in tests/test_cohort.py\n"
        "Using dropna silently dropped 12 patient samples.\n\n"
        "### [2026-12-02] Bulleted dropna removes control cohort rows\n"
        "- **Tags**: pandas, missingness\n"
        "- **mitigation_type**: ambient-awareness\n"
        "- **structural_mitigation_candidate**: Assert row count conservation in tests/test_cohort.py\n"
        "Using dropna again dropped control cohort samples.\n\n"
        "### [2026-12-02] Bulleted single UTC candidate\n"
        "- **Tags**: timestamps, utc\n"
        "- **mitigation_type**: ambient-awareness\n"
        "- **structural_mitigation_candidate**: Check UTC timezone normalization in tests/test_time.py\n"
        "Naive local timestamps broke time-series joins.\n",
        encoding="utf-8",
    )
    res = hq.refresh_queue(repo)
    assert res["ok"] is True
    assert res["total_pending"] == 2
    sources = [it["source"] for it in res["items"]]
    assert sources == ["recurring_cluster", "unshipped_candidate"]
    line = hq.format_summary_line(repo, limit=3, max_chars=400)
    assert "MYCELIUM HARDENING QUEUE (2 pending" in line
    assert "[recurring]" in line and "[candidate]" in line


def test_session_start_refreshes_stale_queue_after_external_edit(tmp_path: Path) -> None:
    """Manual/external edits to learnings.md between sessions refresh the queue on next SessionStart."""
    repo = tmp_path / "external_edit_repo"
    _init_git_repo(repo)
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(
        "# Learnings\n\n"
        "### [2026-12-01] Guard schema drift in pipeline export\n"
        "**Tags**: [schema, export]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_schema.py`, assert output columns match spec.\n",
        encoding="utf-8",
    )
    res = hq.refresh_queue(repo)
    assert res["total_pending"] == 1

    # Simulate external manual edit marking the learning shipped/structural (without running Stop)
    learnings.write_text(
        "# Learnings\n\n"
        "### [2026-12-01] Guard schema drift in pipeline export\n"
        "**Tags**: [schema, export]\n"
        "**mitigation_type**: structural\n"
        "**structural_mitigation_candidate**: In `tests/test_schema.py`, assert output columns match spec. Shipped: tests/test_schema.py (2026-12-02).\n",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["MYCELIUM_HOOK_HOST"] = "claude"
    start_proc = subprocess.run(
        ["bash", str(_HOOKS_DIR / "mycelium-health.sh")],
        input=json.dumps({"cwd": str(repo), "source": "startup", "session_id": "hq-ext-refresh"}),
        text=True,
        capture_output=True,
        cwd=repo,
        env=env,
        check=True,
    )
    ctx = json.loads(start_proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "MYCELIUM HARDENING QUEUE" not in ctx
    refreshed = json.loads((repo / ".mycelium" / "hardening-queue.json").read_text(encoding="utf-8"))
    assert refreshed["total_pending"] == 0


def test_recurring_cluster_max_sim_uses_all_pairs_not_only_rep(tmp_path: Path) -> None:
    """Cluster max_similarity & score must reflect strongest pair, not just similarity to members[0]."""
    repo = tmp_path / "all_pairs_repo"
    _init_git_repo(repo)
    # A (first in file) shares bridge vocabulary with B/C so union-find merges {A,B,C},
    # while B and C are near-identical (0.9+) and A-B / A-C are weaker (~0.50).
    (repo / ".living" / "learnings.md").write_text(
        "# Learnings\n\n"
        "### [2026-12-01] Bridge entry mentioning quantile normalization and batch effect\n"
        "**Tags**: normalization, batch\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: Assert sample alignment in tests/test_norm.py\n"
        "Quantile normalization interacted unexpectedly with batch effect covariates.\n\n"
        "### [2026-12-02] Quantile normalization without batch covariate alignment check\n"
        "**Tags**: normalization, batch, deseq\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: Assert DESeq design matrix columns in tests/test_deseq.py\n"
        "Quantile normalization and DESeq design matrix dropped batch covariate alignment silently.\n\n"
        "### [2026-12-03] Quantile normalization without batch covariate alignment verification\n"
        "**Tags**: normalization, batch, deseq\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: Assert DESeq design matrix columns in tests/test_deseq.py\n"
        "Quantile normalization and DESeq design matrix dropped batch covariate alignment silently.\n",
        encoding="utf-8",
    )
    res = hq.refresh_queue(repo)
    assert res["ok"] is True
    rc_items = [it for it in res["items"] if it["source"] == "recurring_cluster"]
    assert len(rc_items) == 1
    item = rc_items[0]
    assert len(item["member_ids"]) == 3
    assert item["max_similarity"] >= 0.85
    assert item["score"] == item["max_similarity"]
    assert item["confidence_band"] == "strong"


def test_mixed_h2_h3_trailing_date_and_bullet_entries_match_memory_index(
    tmp_path: Path,
) -> None:
    """Parser must avoid mixed ##/### body bleed and match memory_index canonical keys."""
    assert dr._extract_mitigation_type("- **mitigation_type**: structural") == "structural"

    repo = tmp_path / "mixed_headings_repo"
    _init_git_repo(repo)
    learnings = repo / ".living" / "learnings.md"
    learnings.write_text(
        "# Learnings\n\n"
        "## [2026-11-01] Legacy H2 entry without mitigation bleed\n"
        "**Tags**: [legacy, cohort]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: Assert H2 cohort invariant in tests/test_h2.py\n"
        "Top-level legacy observation.\n\n"
        "### [2026-11-05] Child H3 superseded structural entry\n"
        "**Tags**: [child, deprecated]\n"
        "**Status**: superseded\n"
        "**mitigation_type**: structural\n"
        "**structural_mitigation_candidate**: Shipped: tests/test_child.py\n"
        "Should NOT bleed Status: superseded or structural into the preceding ## entry.\n\n"
        "### Trailing date merge warning (2026-11-10)\n"
        "**Tags**: [merge]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_merge.py`, assert one_to_one merge.\n\n"
        "## Bullet learnings\n"
        "- 2026-11-15: Bullet lesson about row count invariants after inner joins across sample metadata tables #pandas #joins\n",
        encoding="utf-8",
    )

    records = dr.collect_learning_records(learnings)
    legacy_rec = next(r for r in records if "Legacy H2 entry" in r["title"])
    assert "Child H3 superseded" not in legacy_rec["body"]
    assert legacy_rec["mitigation_type"] == "ambient-awareness"

    mi_entries = {e["entry_id"]: e for e in hq.mi.parse_learnings_entries(learnings, repo)}
    res = hq.refresh_queue(repo)
    assert res["ok"] is True
    by_eid = {it["entry_id"]: it for it in res["items"]}
    assert "L-legacy-3" in by_eid
    assert by_eid["L-legacy-3"]["canonical_key"] == mi_entries["L-legacy-3"]["canonical_key"]
    assert "L-2" in by_eid
    assert by_eid["L-2"]["canonical_key"] == mi_entries["L-2"]["canonical_key"]


def test_dismiss_item_refreshes_when_queue_exceeds_max_stored_items(tmp_path: Path) -> None:
    """Dismissing from a truncated >50 queue must refresh so overflow items advance."""
    repo = tmp_path / "overflow_dismiss_repo"
    _init_git_repo(repo)
    blocks = ["# Learnings\n"]
    for idx in range(1, 56):
        uniq = " ".join(f"tok{idx:02d}w{k}" for k in range(1, 16))
        blocks.append(
            f"### [2026-10-{(idx % 28) + 1:02d}] Unique{idx} case{idx}dom\n"
            f"**Tags**: [tag_{idx}]\n"
            "**mitigation_type**: ambient-awareness\n"
            f"**structural_mitigation_candidate**: In `tests/test_item_{idx:03d}.py`, check spec_{idx}.\n"
            f"{uniq}.\n"
        )
    (repo / ".living" / "learnings.md").write_text("\n".join(blocks), encoding="utf-8")

    res = hq.refresh_queue(repo)
    assert res["ok"] is True
    assert res["total_pending"] == 55
    assert len(res["items"]) == 50
    first_id = res["items"][0]["id"]
    prev_ids = {it["id"] for it in res["items"]}

    dres = hq.dismiss_item(repo, first_id, reason="already covered")
    assert dres["ok"] is True
    assert dres["total_pending"] == 54

    updated = json.loads((repo / ".mycelium" / "hardening-queue.json").read_text(encoding="utf-8"))
    assert updated["total_pending"] == 54
    assert len(updated["items"]) == 50
    new_ids = {it["id"] for it in updated["items"]}
    assert first_id not in new_ids
    assert len(new_ids - prev_ids) == 1


# --- Recall-violated items are identified by canonical key, never by L-N position ---


_HQ_LEARNINGS = {
    "alpha": (
        "### [2026-11-01] Alpha timeout hang in http client\n"
        "**Tags**: [http]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_http.py`, assert timeout=15 is passed.\n"
        "Missing timeout caused a hang.\n"
    ),
    "beta": (
        "### [2026-11-02] Beta barcode swap in plate three\n"
        "**Tags**: [plate]\n"
        "**mitigation_type**: ambient-awareness\n"
        "**structural_mitigation_candidate**: In `tests/test_plate.py`, assert plate3 A1 maps to BC01.\n"
        "Wells A1 and A2 swapped barcodes.\n"
    ),
    "gamma": (
        "### [2026-11-03] Gamma schema duplicate sample ids\n"
        "**Tags**: [schema]\n"
        "**mitigation_type**: ambient-awareness\n"
        "Duplicate sample_id rows broke the downstream join.\n"
    ),
}


def _hq_repo(tmp_path: Path, order: list[str]) -> Path:
    repo = tmp_path / "rv_identity_repo"
    (repo / ".living" / "log").mkdir(parents=True, exist_ok=True)
    (repo / ".mycelium").mkdir(parents=True, exist_ok=True)
    _hq_write(repo, order)
    return repo


def _hq_write(repo: Path, order: list[str]) -> dict[str, dict]:
    text = "# Learnings\n\n" + "\n".join(_HQ_LEARNINGS[k] for k in order)
    (repo / ".living" / "learnings.md").write_text(text, encoding="utf-8")
    entries = mi.parse_living_entries(repo / ".living")
    return {k: next(e for e in entries if e["title"].startswith(k.capitalize())) for k in order}


def _hq_ledger(repo: Path, rows: dict[str, dict]) -> None:
    """rows: canonical_key -> {entry_id, title} of learnings with repeated post-injection errors."""
    entries = {
        ckey: {
            "canonical_key": ckey,
            "entry_id": row["entry_id"],
            "tier": "local",
            "source_file": "learnings",
            "mitigation_type": "ambient-awareness",
            "status": "active",
            "title": row["title"],
            "times_injected": 2,
            "post_injection_error": 2,
            "verified_crash_resolved": 0,
            "outcomes": {"post_injection_error": 2},
            "escalation": "needs_structural_hardening",
            "quarantined": True,
        }
        for ckey, row in rows.items()
    }
    ledger = {
        "schema_version": ra.LEDGER_SCHEMA_VERSION,
        "updated_at": "2026-11-10T00:00:00Z",
        "sessions_seen": ["s1", "s2"],
        "session_outcomes": {},
        "entries": entries,
    }
    (repo / ".mycelium" / "recall-ledger.json").write_text(json.dumps(ledger, indent=2), encoding="utf-8")


def _rv(items: list[dict]) -> list[dict]:
    return [it for it in items if it["source"] == "recall_violated"]


def test_rv_failure_evidence_is_not_attached_to_whichever_learning_has_its_old_position(tmp_path: Path) -> None:
    repo = _hq_repo(tmp_path, ["alpha", "gamma"])
    gamma = _hq_write(repo, ["alpha", "gamma"])["gamma"]
    assert gamma["entry_id"] == "L-2"
    # Gamma failed twice after recall; then a branch switch replaces it with Beta at L-2.
    _hq_ledger(repo, {gamma["canonical_key"]: {"entry_id": "L-2", "title": gamma["title"]}})
    beta = _hq_write(repo, ["alpha", "beta"])["beta"]
    assert beta["entry_id"] == "L-2"

    rv = _rv(hq.refresh_queue(repo, force=True)["items"])
    assert all(it["entry_id"] != "L-2" for it in rv), rv
    assert all(it.get("structural_mitigation_candidate", "") != hq._extract_candidate_text(beta["body"]) for it in rv)
    assert [it["title"] for it in rv] == [gamma["title"]]
    assert [it["id"] for it in rv] == [f"rv:{gamma['canonical_key']}"]


def test_rv_positive_control_matches_the_learning_by_canonical_key_after_a_reorder(tmp_path: Path) -> None:
    repo = _hq_repo(tmp_path, ["alpha", "gamma"])
    gamma = _hq_write(repo, ["alpha", "gamma"])["gamma"]
    _hq_ledger(repo, {gamma["canonical_key"]: {"entry_id": "L-2", "title": gamma["title"]}})
    # A merge inserts Beta above, so Gamma moves to L-3: the item follows Gamma.
    now = _hq_write(repo, ["alpha", "beta", "gamma"])
    rv = _rv(hq.refresh_queue(repo, force=True)["items"])
    assert [(it["entry_id"], it["title"]) for it in rv] == [("L-3", now["gamma"]["title"])]


def test_rv_dismissal_follows_the_learning_not_its_position(tmp_path: Path) -> None:
    repo = _hq_repo(tmp_path, ["alpha", "gamma"])
    first = _hq_write(repo, ["alpha", "gamma"])
    _hq_ledger(repo, {first["alpha"]["canonical_key"]: {"entry_id": "L-1", "title": first["alpha"]["title"]}})
    assert [it["entry_id"] for it in _rv(hq.refresh_queue(repo, force=True)["items"])] == ["L-1"]
    assert hq.dismiss_item(repo, "L-1", reason="covered")["ok"] is True

    # Beta is inserted above Alpha and also starts failing after recall.
    now = _hq_write(repo, ["beta", "alpha", "gamma"])
    _hq_ledger(repo, {
        first["alpha"]["canonical_key"]: {"entry_id": "L-1", "title": first["alpha"]["title"]},
        now["beta"]["canonical_key"]: {"entry_id": "L-1", "title": now["beta"]["title"]},
    })
    rv = _rv(hq.refresh_queue(repo, force=True)["items"])
    assert [(it["entry_id"], it["title"]) for it in rv] == [("L-1", now["beta"]["title"])]


def test_legacy_positional_dismissal_is_honoured_only_while_its_canonical_key_matches(tmp_path: Path) -> None:
    repo = _hq_repo(tmp_path, ["beta", "alpha", "gamma"])
    now = _hq_write(repo, ["beta", "alpha", "gamma"])
    alpha_key, beta_key = now["alpha"]["canonical_key"], now["beta"]["canonical_key"]
    _hq_ledger(repo, {
        alpha_key: {"entry_id": "L-2", "title": now["alpha"]["title"]},
        beta_key: {"entry_id": "L-1", "title": now["beta"]["title"]},
    })
    # A queue written by the old code dismissed Alpha while it sat at L-1. Its
    # signatures still match, so only the schema bump makes it rebuild.
    legacy = {
        "schema_version": "1",
        "learnings_sig": hq._file_sig(repo / ".living" / "learnings.md", repo.resolve()),
        "ledger_sig": hq._file_sig(repo / ".mycelium" / "recall-ledger.json", repo.resolve()),
        "items": [],
        "total_pending": 0,
        "dismissed": {
            "rv:L-1": {
                "id": "rv:L-1", "source": "recall_violated", "entry_id": "L-1",
                "stable_id": now["alpha"]["stable_id"], "canonical_key": alpha_key,
                "title": now["alpha"]["title"], "reason": "covered", "dismissed_at": "2026-11-09T00:00:00Z",
            }
        },
    }
    (repo / ".mycelium" / "hardening-queue.json").write_text(json.dumps(legacy), encoding="utf-8")

    res = hq.refresh_queue(repo)
    assert res["cached"] is False
    rv = _rv(res["items"])
    # Beta now holds L-1 but was never dismissed; Alpha (now L-2) stays dismissed.
    assert [(it["entry_id"], it["title"]) for it in rv] == [("L-1", now["beta"]["title"])]
    assert f"rv:{alpha_key}" in res["dismissed"]
    assert "rv:L-1" not in res["dismissed"]


# --- A dismissal outlives a refresh in which its item does not qualify ---

_DISMISS_A = (
    "### [2026-11-01] Dropna drops patient rows silently\n"
    "**Tags**: [pandas, cohort]\n"
    "**mitigation_type**: ambient-awareness\n"
    "**structural_mitigation_candidate**: In `tests/test_cohort.py`, assert row count is logged after dropna.\n"
    "Using pandas dropna removed cohort rows without logging attrition.\n\n"
)
# A near-duplicate of A: together they form a recurring cluster that covers A's candidate.
_DISMISS_A_TWIN = (
    "### [2026-11-02] Dropna removes control patient rows silently\n"
    "**Tags**: [pandas, cohort]\n"
    "**mitigation_type**: ambient-awareness\n"
    "Using pandas dropna removed control cohort rows without logging attrition.\n\n"
)
_DISMISS_B = (
    "### [2026-11-03] Repeated crash in http timeout\n"
    "**Tags**: [http]\n"
    "**mitigation_type**: ambient-awareness\n"
    "**structural_mitigation_candidate**: In `tests/test_http.py`, assert timeout=15 is passed.\n"
    "Requests hung without a timeout.\n\n"
)


def _dismiss_repo(tmp_path: Path, body: str) -> Path:
    repo = tmp_path / "dismiss_absent"
    _init_git_repo(repo)
    (repo / ".living" / "learnings.md").write_text("# Learnings\n\n" + body, encoding="utf-8")
    return repo


def _queue_file(repo: Path) -> dict:
    return json.loads((repo / ".mycelium" / "hardening-queue.json").read_text(encoding="utf-8"))


def test_dismissal_survives_a_refresh_while_its_learning_is_absent(tmp_path: Path) -> None:
    """A branch without the learning must not erase the user's dismissal of it."""
    import adaptive_health as ah

    learnings_path = tmp_path / "dismiss_absent" / ".living" / "learnings.md"
    repo = _dismiss_repo(tmp_path, _DISMISS_A + _DISMISS_B)
    res = hq.refresh_queue(repo, force=True)
    a_id = next(it["id"] for it in res["items"] if it["title"].startswith("Dropna"))
    assert hq.dismiss_item(repo, a_id, reason="not worth it")["ok"] is True

    # Another branch, or an edit in progress, lacks learning A.
    learnings_path.write_text("# Learnings\n\n" + _DISMISS_B, encoding="utf-8")
    absent = hq.refresh_queue(repo)
    assert a_id in absent["dismissed"]
    # Counts and telemetry describe only the items that exist now.
    assert absent["dismissed_entry_count"] == 0
    assert absent["dismissed_count"] == 0
    assert absent["total_pending"] == 1
    assert ah.build_adaptive_health(repo)["hardening_queue"]["dismissed_count"] == 0

    # Back on the original branch, A is still dismissed, with no undismiss needed.
    learnings_path.write_text("# Learnings\n\n" + _DISMISS_A + _DISMISS_B, encoding="utf-8")
    back = hq.refresh_queue(repo)
    assert a_id in back["dismissed"]
    assert a_id not in {it["id"] for it in back["items"]}
    assert back["total_pending"] == 1
    assert back["dismissed_count"] == 1 and back["dismissed_entry_count"] == 1
    assert _queue_file(repo)["dismissed"][a_id]["reason"] == "not worth it"
    # And it can still be restored by hand.
    assert hq.undismiss_item(repo, a_id)["total_pending"] == 2


def test_dismissal_survives_while_a_cluster_covers_its_item(tmp_path: Path) -> None:
    """A candidate hidden by a higher-priority recurrence cluster keeps its dismissal."""
    learnings_path = tmp_path / "dismiss_absent" / ".living" / "learnings.md"
    repo = _dismiss_repo(tmp_path, _DISMISS_A)
    res = hq.refresh_queue(repo, force=True)
    a_id = res["items"][0]["id"]
    assert a_id.startswith("uc:")
    assert hq.dismiss_item(repo, a_id)["ok"] is True

    learnings_path.write_text("# Learnings\n\n" + _DISMISS_A + _DISMISS_A_TWIN, encoding="utf-8")
    covered = hq.refresh_queue(repo)
    assert [it["source"] for it in covered["items"]] == ["recurring_cluster"]
    assert a_id in covered["dismissed"]

    learnings_path.write_text("# Learnings\n\n" + _DISMISS_A, encoding="utf-8")
    back = hq.refresh_queue(repo)
    assert back["items"] == []
    assert back["total_pending"] == 0
    assert a_id in back["dismissed"]


def test_dismissing_counts_only_current_items(tmp_path: Path) -> None:
    """A kept dismissal of an absent item does not inflate a later dismiss's counts."""
    learnings_path = tmp_path / "dismiss_absent" / ".living" / "learnings.md"
    repo = _dismiss_repo(tmp_path, _DISMISS_A + _DISMISS_B)
    res = hq.refresh_queue(repo, force=True)
    a_id = next(it["id"] for it in res["items"] if it["title"].startswith("Dropna"))
    b_id = next(it["id"] for it in res["items"] if it["id"] != a_id)
    assert hq.dismiss_item(repo, a_id)["ok"] is True
    learnings_path.write_text("# Learnings\n\n" + _DISMISS_B, encoding="utf-8")
    hq.refresh_queue(repo)

    assert hq.dismiss_item(repo, b_id)["ok"] is True
    q = _queue_file(repo)
    assert set(q["dismissed"]) == {a_id, b_id}
    assert q["dismissed_count"] == 1
    assert q["dismissed_entry_count"] == 1
    assert q["total_pending"] == 0


def test_dismissal_is_pruned_once_its_learning_ships(tmp_path: Path) -> None:
    """Shipping is a positive signal: the dismissal has nothing left to hide."""
    learnings_path = tmp_path / "dismiss_absent" / ".living" / "learnings.md"
    repo = _dismiss_repo(tmp_path, _DISMISS_A + _DISMISS_B)
    res = hq.refresh_queue(repo, force=True)
    a_id = next(it["id"] for it in res["items"] if it["title"].startswith("Dropna"))
    assert hq.dismiss_item(repo, a_id)["ok"] is True
    shipped = _DISMISS_A.replace(
        "**mitigation_type**: ambient-awareness", "**mitigation_type**: structural"
    ).replace("after dropna.", "after dropna. Shipped: tests/test_cohort.py")
    learnings_path.write_text("# Learnings\n\n" + shipped + _DISMISS_B, encoding="utf-8")
    assert a_id not in hq.refresh_queue(repo)["dismissed"]


# --- A malformed record in the queue file is ignored, never a crash ---


@pytest.mark.parametrize("members", [7, "uc-abc", {"sid": "x"}, [3, None, ["nested"]]],
                         ids=["number", "string", "object", "non-strings"])
def test_malformed_member_stable_ids_in_a_dismissal_never_break_refresh(
    tmp_path: Path, members: object
) -> None:
    """Regression: a dismissal whose member_stable_ids was not a list (a number, say) raised
    TypeError out of refresh_queue; a string named one stable id per character."""
    repo = _dismiss_repo(tmp_path, _DISMISS_A + _DISMISS_B)
    res = hq.refresh_queue(repo, force=True)
    a_id = next(it["id"] for it in res["items"] if it["title"].startswith("Dropna"))
    assert hq.dismiss_item(repo, a_id)["ok"] is True
    q = _queue_file(repo)
    q["dismissed"][a_id]["member_stable_ids"] = members
    q["dismissed"]["rc:hand-edited"] = {"member_stable_ids": members}
    (repo / ".mycelium" / "hardening-queue.json").write_text(json.dumps(q), encoding="utf-8")

    again = hq.refresh_queue(repo, force=True)
    assert again["ok"] is True
    # The field is ignored, not the dismissal: both are kept, and A stays dismissed.
    assert {a_id, "rc:hand-edited"} <= set(again["dismissed"])
    assert a_id not in {it["id"] for it in again["items"]}
    assert again["total_pending"] == 1


@pytest.mark.parametrize("members", [7, "uc-abc"], ids=["number", "string"])
def test_malformed_member_lists_in_queue_items_never_break_lookup_or_summary(
    tmp_path: Path, members: object
) -> None:
    repo = _dismiss_repo(tmp_path, _DISMISS_A + _DISMISS_B)
    hq.refresh_queue(repo, force=True)
    q = _queue_file(repo)
    for it in q["items"]:
        it["member_ids"] = members
        it["member_stable_ids"] = members
        it["source"] = "recurring_cluster"
    (repo / ".mycelium" / "hardening-queue.json").write_text(json.dumps(q), encoding="utf-8")
    # A substring of a malformed string member list matches no item.
    assert hq.dismiss_item(repo, "abc")["ok"] is False
    assert "MYCELIUM HARDENING QUEUE" in hq.format_summary_line(repo)


def test_malformed_queue_records_never_break_undismiss_or_list(tmp_path: Path) -> None:
    repo = _dismiss_repo(tmp_path, _DISMISS_A + _DISMISS_B)
    res = hq.refresh_queue(repo, force=True)
    a_id = next(it["id"] for it in res["items"] if it["title"].startswith("Dropna"))
    assert hq.dismiss_item(repo, a_id)["ok"] is True
    q = _queue_file(repo)
    q["dismissed"][a_id]["member_ids"] = 7
    q["dismissed"]["rc:other"] = {"member_ids": "L-77 L-78"}
    q["items"].append("not a record")
    (repo / ".mycelium" / "hardening-queue.json").write_text(json.dumps(q), encoding="utf-8")
    listed = hq.list_items(repo, include_dismissed=True)
    assert all(isinstance(it, dict) for it in listed["items"])
    # A substring of a malformed member list names no dismissal.
    assert hq.undismiss_item(repo, "L-77")["ok"] is False
    assert hq.undismiss_item(repo, a_id)["ok"] is True
