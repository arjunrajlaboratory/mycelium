"""Tests for the optional Mycelium Claim Ledger (`.living/claims.json`).

Covers transactional locking, containment/symlink/special-file safety, DAG
validation, human-only `contingent` sign-off bound to assumption text,
crystallization gating, conclusion-scoped prose anchors with CommonMark fence
awareness, validated 6- and 7-category `/mycelium:review` report ingestion,
evidence binding, digest caching, and multi-session staleness propagation.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import claim_ledger as cl

pytestmark = pytest.mark.platform


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _valid_review(
    *,
    findings_body: str = "",
    tally_overrides: dict[str, tuple[int, int]] | None = None,
    include_7th: bool = True,
    title: str = "# Scientific Code Review — demo",
    snapshot: str | None = None,
    scope: str | None = "Whole repository",
    subagents_run: str | None = None,
) -> str:
    """Build a structurally valid 6- or 7-category Mycelium review report."""
    overrides = tally_overrides or {}
    cats = [
        "Statistics & causal inference",
        "Data pipeline & leakage",
        "Bioinformatics",
        "LLM coding antipatterns",
        "Documentation & schema fidelity",
        "Code quality",
    ]
    if include_7th:
        cats.insert(0, "Empirical claims & results")
    tot_maj = sum(v[0] for v in overrides.values())
    tot_min = sum(v[1] for v in overrides.values())
    rows = []
    for cat in cats:
        maj, mn = overrides.get(cat, (0, 0))
        rows.append(f"| {cat} | {maj} | {mn} | {maj + mn} |")
    rows.append(f"| **Total** | **{tot_maj}** | **{tot_min}** | **{tot_maj + tot_min}** |")
    tally_table = (
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        + "\n".join(rows)
        + "\n"
    )
    meta_lines: list[str] = []
    if scope:
        meta_lines.append(f"**Scope**: {scope}")
    if snapshot:
        meta_lines.append(f"**Claim ledger snapshot:** {snapshot}")
    if subagents_run is None:
        subagents_run = (
            "7 specialists in 5 sub-agents" if include_7th else "6 specialists in 4 sub-agents"
        )
    if subagents_run:
        meta_lines.append(f"**Sub-agents run**: {subagents_run}")
    meta_block = ("\n" + "\n".join(meta_lines) + "\n") if meta_lines else ""
    return f"{title}\n{meta_block}\n## Findings\n\n{findings_body}\n\n{tally_table}"


def _basic_repo(tmp_path: Path) -> tuple[Path, cl.ClaimLedger]:
    """Create a minimal repo with a 3-claim DAG (C1 -> C2 -> C3) + shared asset."""
    _write(
        tmp_path / "analysis" / "demo" / "REPORT.md",
        "# Demo Report\n\n"
        "## Abstract\n"
        "Initial abstract summary.\n\n"
        "## Methods\n\n"
        "### 1. Preprocessing setup\n"
        "Unrelated methods section numbered 1.\n\n"
        "## Conclusions\n\n"
        "<!-- claim:C1 -->\n"
        "### 1. Cohort coverage\n"
        "Coverage is 24/25 genes.\n\n"
        "<!-- claim:C2 -->\n"
        "### 2. Primary site difference\n"
        "Metastatic tumors carry higher burden.\n\n"
        "<!-- claim:C3 -->\n"
        "### 3. Adjusted regression\n"
        "Site effect survives adjustment for age and panel.\n",
    )
    _write(tmp_path / "analysis" / "demo" / "01_cov.py", "print('cov=24/25')\n")
    _write(tmp_path / "analysis" / "demo" / "02_site.py", "print('site=up')\n")
    _write(tmp_path / "analysis" / "demo" / "03_reg.py", "print('reg=ok')\n")
    _write(tmp_path / "analysis" / "demo" / "out_cov.csv", "gene,covered\nTP53,1\n")
    _write(tmp_path / "data" / "processed" / "cohort.csv", "sample,mut\nS1,10\n")

    ledger = cl.ClaimLedger(
        analysis="demo",
        data_assets={
            "cohort_mut": cl.DataAsset(
                id="cohort_mut",
                path="data/processed/cohort.csv",
                column="mut",
                description="Cohort mutation counts",
            )
        },
        claims=[
            cl.Claim(
                id="C1",
                title="Cohort coverage",
                report="analysis/demo/REPORT.md",
                scripts=["analysis/demo/01_cov.py"],
                tables=["analysis/demo/out_cov.csv"],
            ),
            cl.Claim(
                id="C2",
                title="Primary site difference",
                report="analysis/demo/REPORT.md",
                depends_on_claims=["C1"],
                scripts=["analysis/demo/02_site.py"],
                data_assets=["cohort_mut"],
                assumptions=[
                    cl.Assumption(
                        id="a1",
                        text="Site label accurately reflects metastatic status",
                        kind="external_metadata",
                    )
                ],
            ),
            cl.Claim(
                id="C3",
                title="Adjusted regression",
                report="analysis/demo/REPORT.md",
                depends_on_claims=["C2"],
                scripts=["analysis/demo/03_reg.py"],
            ),
        ],
    )
    (tmp_path / ".living").mkdir(parents=True, exist_ok=True)
    cl.save_ledger(ledger, tmp_path / ".living" / "claims.json", tmp_path)
    return tmp_path, ledger


# ---------------------------------------------------------------------------
# Init, transactional locking, containment, symlink & decoding safety
# ---------------------------------------------------------------------------


def test_init_roundtrip_and_force_behavior(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cl.main(["init", "--repo", str(tmp_path), "--analysis", "pilot"])
    assert rc == 0
    ledger_path = tmp_path / ".living" / "claims.json"
    assert ledger_path.is_file()
    assert (tmp_path / ".mycelium" / "locks").is_dir()

    loaded = cl.load_ledger(ledger_path, tmp_path)
    assert loaded.schema_version == cl.SCHEMA_VERSION
    assert loaded.analysis == "pilot"
    assert loaded.claims == []

    rc2 = cl.main(["init", "--repo", str(tmp_path), "--analysis", "other"])
    assert rc2 == 1
    assert "already exists" in capsys.readouterr().err

    rc3 = cl.main(["init", "--repo", str(tmp_path), "--analysis", "other", "--force"])
    assert rc3 == 0
    assert cl.load_ledger(ledger_path, tmp_path).analysis == "other"


def test_concurrent_mutate_ledger_preserves_both_writes(tmp_path: Path) -> None:
    """Two concurrent read-modify-write mutations must serialize without losing either flag."""
    (tmp_path / ".living").mkdir()
    ledger = cl.ClaimLedger(
        analysis="race",
        data_assets={
            "asset_a": cl.DataAsset(id="asset_a", column="col_a"),
            "asset_b": cl.DataAsset(id="asset_b", column="col_b"),
        },
    )
    ledger_path = tmp_path / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, tmp_path)

    entered_first = threading.Event()
    release_first = threading.Event()
    errors: list[BaseException] = []

    def writer_a() -> None:
        try:
            def op(l: cl.ClaimLedger) -> None:
                entered_first.set()
                assert release_first.wait(timeout=5.0)
                l.flag_data_asset("asset_a", caveat="caveat A", flagged_by="Dr. Rivera")

            cl.mutate_ledger(ledger_path, tmp_path, op, write=True)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def writer_b() -> None:
        try:
            assert entered_first.wait(timeout=5.0)
            # Release writer_a right after writer_b enters mutate_ledger's lock wait.
            timer = threading.Timer(0.1, release_first.set)
            timer.start()
            cl.mutate_ledger(
                ledger_path,
                tmp_path,
                lambda l: l.flag_data_asset("asset_b", caveat="caveat B", flagged_by="Jane Doe"),
                write=True,
            )
            timer.join()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=writer_a)
    t2 = threading.Thread(target=writer_b)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == []
    final = cl.load_ledger(ledger_path, tmp_path)
    assert final.data_assets["asset_a"].status == "flagged"
    assert final.data_assets["asset_b"].status == "flagged"


def test_init_rejects_escaping_path_without_creating_external_dirs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "escaped_dir" / "claims.json"
    rc = cl.main(["init", "--repo", str(repo), "--claims", str(outside)])
    assert rc == 1
    assert not outside.parent.exists()


def test_symlink_path_escape_fifo_and_invalid_utf8_rejection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".living").mkdir(parents=True)
    outside = _write(tmp_path / "secret.json", '{"schema_version":"mycelium-claims/0.1","claims":[]}\n')
    outside_py = _write(tmp_path / "outside.py", "print(1)\n")
    outside_rev = _write(tmp_path / "outside_review.md", _valid_review())

    # 1. Symlinked ledger
    sym_ledger = repo / ".living" / "claims.json"
    sym_ledger.symlink_to(outside)
    with pytest.raises(cl.ClaimLedgerError):
        cl.load_ledger(sym_ledger, repo)
    with pytest.raises(cl.ClaimLedgerError):
        cl.save_ledger(cl.ClaimLedger(), sym_ledger, repo)
    sym_ledger.unlink()

    # 2. Invalid UTF-8 in ledger raises ClaimLedgerError (not UnicodeDecodeError)
    bad_utf8 = repo / ".living" / "claims.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00not-utf8")
    with pytest.raises(cl.ClaimLedgerError, match="UTF-8"):
        cl.load_ledger(bad_utf8, repo)
    bad_utf8.unlink()

    # 3. Symlinked script, absolute path, '..' escape, unreferenced asset escape
    (repo / "analysis").mkdir()
    # A symlinked script is never read; it blocks only its own claim (missing:unsafe_path).
    (repo / "analysis" / "link.py").symlink_to(outside_py)
    ev_sym = cl.evaluate_ledger(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Sym", scripts=["analysis/link.py"])]), repo)
    assert ev_sym.claims["C1"].effective_state == "open"
    assert any(r.startswith("missing:unsafe_path:") and "symlink" in r for r in ev_sym.claims["C1"].reasons)

    with pytest.raises(cl.ClaimLedgerError, match="repo-relative"):
        cl.evaluate_ledger(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Abs", scripts=[str(outside_py)])]), repo)

    with pytest.raises(cl.ClaimLedgerError, match="escapes|\\.\\."):
        cl.evaluate_ledger(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Esc", scripts=["../outside.py"])]), repo)

    with pytest.raises(cl.ClaimLedgerError):
        cl.evaluate_ledger(
            cl.ClaimLedger(data_assets={"bad": cl.DataAsset(id="bad", path="../outside.py")}),
            repo,
        )

    # 4. Out-of-repo, symlinked, or FIFO review report rejected before reading
    (repo / ".living" / "outputs" / "reviews").mkdir(parents=True)
    sym_rev = repo / ".living" / "outputs" / "reviews" / "sym.md"
    sym_rev.symlink_to(outside_rev)
    with pytest.raises(cl.ClaimLedgerError):
        cl.ingest_review(cl.ClaimLedger(), outside_rev, repo)
    with pytest.raises(cl.ClaimLedgerError):
        cl.ingest_review(cl.ClaimLedger(), sym_rev, repo)

    fifo_rev = repo / ".living" / "outputs" / "reviews" / "pipe.md"
    os.mkfifo(fifo_rev)
    with pytest.raises(cl.ClaimLedgerError, match="non-regular"):
        cl.ingest_review(cl.ClaimLedger(), fifo_rev, repo)

    fifo_script = repo / "analysis" / "pipe.py"
    os.mkfifo(fifo_script)
    ev_fifo = cl.evaluate_ledger(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Fifo", scripts=["analysis/pipe.py"])]), repo)
    assert any("special file" in r for r in ev_fifo.claims["C1"].reasons)


def test_schema_validation_rejects_malformed_types_and_duplicates() -> None:
    with pytest.raises(cl.ClaimLedgerError, match="schema_version"):
        cl.ClaimLedger.from_dict({"schema_version": "unknown/9", "claims": []})

    with pytest.raises(cl.ClaimLedgerError, match="list of strings"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [{"id": "C1", "title": "Bad", "depends_on": {"scripts": "not_a_list.py"}}],
        })

    with pytest.raises(cl.ClaimLedgerError, match="hygiene_todos"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [],
            "hygiene_todos": "not-a-list",
        })

    with pytest.raises(cl.ClaimLedgerError, match="Duplicate claim id"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [{"id": "C1", "title": "A"}, {"id": "C1", "title": "B"}],
        })

    with pytest.raises(cl.ClaimLedgerError, match="duplicate assumption"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [{
                "id": "C1",
                "title": "A",
                "assumptions": [{"id": "a1", "text": "one"}, {"id": "a1", "text": "two"}],
            }],
        })


# ---------------------------------------------------------------------------
# DAG validation & missing data assets / reportless claims / conjectures
# ---------------------------------------------------------------------------


def test_dag_rejects_cycles_self_deps_and_dangling_refs() -> None:
    with pytest.raises(cl.ClaimLedgerError, match="itself"):
        cl.topological_order(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="A", depends_on_claims=["C1"])]))

    with pytest.raises(cl.ClaimLedgerError, match="cycle"):
        cl.topological_order(
            cl.ClaimLedger(
                claims=[
                    cl.Claim(id="C1", title="A", depends_on_claims=["C3"]),
                    cl.Claim(id="C2", title="B", depends_on_claims=["C1"]),
                    cl.Claim(id="C3", title="C", depends_on_claims=["C2"]),
                ]
            )
        )

    with pytest.raises(cl.ClaimLedgerError, match="unknown claim"):
        cl.topological_order(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="A", depends_on_claims=["C99"])]))

    with pytest.raises(cl.ClaimLedgerError, match="unknown data_asset"):
        cl.topological_order(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="A", data_assets=["missing"])]))


def test_missing_declared_data_asset_keeps_claim_open_while_pathless_asset_is_allowed(tmp_path: Path) -> None:
    (tmp_path / "data" / "as_dir").mkdir(parents=True)
    ledger = cl.ClaimLedger(
        data_assets={
            "missing_file": cl.DataAsset(id="missing_file", path="data/nope.csv"),
            "dir_asset": cl.DataAsset(id="dir_asset", path="data/as_dir"),
            "logical_only": cl.DataAsset(id="logical_only", column="MUTATION_COUNT"),
        },
        claims=[
            cl.Claim(id="C1", title="Uses missing file", data_assets=["missing_file"]),
            cl.Claim(id="C2", title="Uses directory", data_assets=["dir_asset"]),
            cl.Claim(id="C3", title="Uses logical asset", data_assets=["logical_only"]),
        ],
    )
    rev = _write(tmp_path / ".living" / "outputs" / "reviews" / "r1.md", _valid_review())
    # Without a snapshot, reportless/pathless C3 is refused first-time clearance
    res_nosnap = cl.ingest_review(ledger, rev, tmp_path, clear_claims=["C3"])
    assert res_nosnap["cleared_claims"] == []
    assert any("missing_review_snapshot" in s["reason"] for s in res_nosnap["clear_skipped"])

    snap = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev_snap = _write(tmp_path / ".living" / "outputs" / "reviews" / "r2.md", _valid_review(snapshot=snap))
    res = cl.ingest_review(ledger, rev_snap, tmp_path, clear_claims=["C1", "C2", "C3"])
    assert res["cleared_claims"] == ["C3"]
    skipped = {s["claim_id"]: s["reason"] for s in res["clear_skipped"]}
    assert "missing:data_asset:missing_file:data/nope.csv" in skipped["C1"]
    assert "missing:data_asset:dir_asset:data/as_dir" in skipped["C2"]


def test_reportless_claim_hashes_title_and_asserted_dependent_on_conjecture_is_blocked(tmp_path: Path) -> None:
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C0", title="Exploratory hypothesis", declared_state="conjecture"),
            cl.Claim(id="C1", title="Original reportless claim text"),
            cl.Claim(id="C2", title="Depends on conjecture", depends_on_claims=["C0"]),
        ]
    )
    snap = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev = _write(tmp_path / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    res = cl.ingest_review(ledger, rev, tmp_path, clear_claims=["C0", "C1", "C2"])
    # C0 (conjecture) and C1 (reportless asserted) clear; C2 is blocked by upstream_conjecture:C0!
    assert res["cleared_claims"] == ["C0", "C1"]
    skipped = {s["claim_id"]: s["reason"] for s in res["clear_skipped"]}
    assert "upstream_conjecture:C0" in skipped["C2"]
    assert cl.gate_crystallize(ledger, tmp_path, ["C2"])["eligible"] is False

    # Editing reportless C1's title invalidates its cleared_hash
    assert cl.evaluate_ledger(ledger, tmp_path).claims["C1"].effective_state == "standing"
    ledger.get_claim("C1").title = "Replaced opposite claim text"
    ev_after = cl.evaluate_ledger(ledger, tmp_path)
    assert ev_after.claims["C1"].effective_state == "open"
    assert "hash_changed_since_review" in ev_after.claims["C1"].reasons

    # A review carrying the pre-edit snapshot MUST NOT clear the edited reportless title on first import!
    rev_stale = _write(tmp_path / ".living" / "outputs" / "reviews" / "r_stale.md", _valid_review(title="# Stale", snapshot=snap))
    res_stale = cl.ingest_review(ledger, rev_stale, tmp_path, clear_claims=["C1"])
    assert res_stale["cleared_claims"] == []
    assert any("snapshot_mismatch" in s["reason"] for s in res_stale["clear_skipped"])


# ---------------------------------------------------------------------------
# Human-only contingent sign-off, wording binding, and contingent resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_signer",
    [
        "",
        "   ",
        "claude",
        "Claude-Opus-5-5",
        "opus",
        "sonnet",
        "haiku",
        "codex",
        "gemini",
        "antigravity",
        "agent",
        "ai",
        "llm",
        "claude/sonnet",
        "agent:1",
        "mycelium",
    ],
)
def test_human_signer_rejects_automated_identities(bad_signer: str) -> None:
    with pytest.raises(cl.ClaimLedgerError):
        cl.validate_human_signer(bad_signer)


def test_contingent_signoff_wording_invalidation_and_contingent_finding_resolution(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)

    # Attach open refutation finding against C2/a1
    ledger.get_claim("C2").findings.append(
        cl.FindingLink(
            id="F4",
            summary="External metadata contradicts metastatic label",
            severity="major",
            kind="epistemic",
            status="open",
            refutes_assumption="a1",
        )
    )
    with pytest.raises(cl.ClaimLedgerError, match="refutation"):
        ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")

    # Cannot resolve a finding as accepted_contingent without a human-signed assumption
    with pytest.raises(cl.ClaimLedgerError, match="--assumption"):
        ledger.resolve_finding("C2", "F4", status="accepted_contingent")

    # Add a second non-refuted assumption a2 and non-refuting finding F5
    ledger.get_claim("C2").assumptions.append(
        cl.Assumption(id="a2", text="Panel capture bias is negligible", kind="modeling")
    )
    ledger.get_claim("C2").findings.append(
        cl.FindingLink(id="F5", summary="Unverified panel bias", severity="major", kind="epistemic", status="open")
    )
    # Unaccepted a2 still rejected for accepted_contingent
    with pytest.raises(cl.ClaimLedgerError, match="accept-assumption"):
        ledger.resolve_finding("C2", "F5", status="accepted_contingent", assumption_id="a2")

    # Resolve F4 normally, sign a2, resolve F5 as accepted_contingent on a2
    ledger.resolve_finding("C2", "F4", status="resolved", note="Reconciled clinical table")
    ledger.accept_assumption("C2", "a2", accepted_by="Dr. Rivera")
    ledger.resolve_finding("C2", "F5", status="accepted_contingent", assumption_id="a2")

    # Review & clear C1 and C2 BEFORE signing a1 -> C2 stays open on unaccepted a1
    snap1 = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev1 = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap1))
    cl.ingest_review(ledger, rev1, repo, clear_claims=["C1", "C2"])
    ev_pre = cl.evaluate_ledger(ledger, repo)
    assert ev_pre.claims["C1"].effective_state == "standing"
    assert ev_pre.claims["C2"].effective_state == "open"

    # Human signs a1 -> C2 flips open -> contingent without redundant re-review
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    ev_signed = cl.evaluate_ledger(ledger, repo)
    assert ev_signed.claims["C2"].effective_state == "contingent"
    assert ev_signed.claims["C2"].hash_synced is True

    # Editing assumption a1's wording invalidates BOTH hash AND sign-off even after re-review!
    ledger.get_claim("C2").assumptions[0].text = "Materially different assumption wording"
    snap2 = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev2 = _write(repo / ".living" / "outputs" / "reviews" / "r2.md", _valid_review(title="# Review 2", snapshot=snap2))
    cl.ingest_review(ledger, rev2, repo, clear_claims=["C2"])
    ev_edited = cl.evaluate_ledger(ledger, repo)
    assert ev_edited.claims["C2"].effective_state == "open"
    assert any("stale_assumption_signoff:a1" in r for r in ev_edited.claims["C2"].reasons)
    assert cl.gate_crystallize(ledger, repo, ["C2"])["eligible"] is False

    # Human re-signs the new wording -> C2 returns to contingent, C3 clears and inherits caveats
    ledger.accept_assumption("C2", "a1", accepted_by="Jane Doe")
    snap3 = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev3 = _write(repo / ".living" / "outputs" / "reviews" / "r3.md", _valid_review(title="# Review 3", snapshot=snap3))
    cl.ingest_review(ledger, rev3, repo, clear_claims=["C3"])
    gate = cl.gate_crystallize(ledger, repo, ["C1", "C3"])
    assert gate["eligible"] is True
    c3_item = next(x for x in gate["allowed"] if x["claim_id"] == "C3")
    assert c3_item["effective_state"] == "contingent"
    assert any(c["accepted_by"] == "Jane Doe" and "Materially different" in c["text"] for c in c3_item["required_caveats"])


def test_gate_crystallize_blocks_open_and_retracted_and_labels_conjecture(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.claims.append(cl.Claim(id="C4", title="Exploratory idea", declared_state="conjecture"))
    ledger.get_claim("C1").declared_state = "retracted"

    gate = cl.gate_crystallize(ledger, repo, ["C1", "C2", "C4"])
    assert gate["eligible"] is False
    blocked_ids = {b["claim_id"]: b["effective_state"] for b in gate["blocked"]}
    assert blocked_ids == {"C1": "retracted", "C2": "open"}
    assert [a["claim_id"] for a in gate["allowed"]] == ["C4"]
    assert gate["allowed"][0]["exploratory"] is True


# ---------------------------------------------------------------------------
# Conclusion-scoped anchors, partial anchoring coverage, full-report pass
# ---------------------------------------------------------------------------


def test_conclusion_scoped_lookup_partial_anchoring_and_full_pass_invalidation(tmp_path: Path) -> None:
    report = _write(
        tmp_path / "analysis" / "rep.md",
        "# Results\n\n"
        "## Abstract\n"
        "Abstract v1.\n\n"
        "## Methods\n\n"
        "### 1. Setup step\n"
        "Methods text numbered 1.\n\n"
        "```markdown\n"
        "<!-- claim:C99 -->\n"
        "### 99. Fenced example\n"
        "```\n\n"
        "## Conclusions\n\n"
        "<!-- claim:C1 -->\n"
        "### 1. Original Title\n"
        "Claim 1 body.\n\n"
        "### 2. Unanchored Peer Section\n"
        "Claim 2 body.\n\n"
        "### 3. Untracked Section\n"
        "Claim 3 body.\n",
    )

    # Partially anchored report MUST still report untracked conclusion 3 (and 2 if untracked)
    ledger = cl.ClaimLedger(
        claims=[
            cl.Claim(id="C1", title="First", report="analysis/rep.md"),
            cl.Claim(id="C2", title="Second", report="analysis/rep.md", section="2"),
        ]
    )
    ev1 = cl.evaluate_ledger(ledger, tmp_path)
    assert ev1.claims["C1"].anchor_method == "anchor:C1"
    assert ev1.claims["C2"].anchor_method == "heading_num:2"
    assert ev1.coverage_warnings == [{"report": "analysis/rep.md", "untracked_conclusions": ["3"]}]

    # Numbered lookup without anchor must pick Conclusions' ### 1., NOT Methods' ### 1.!
    l_num = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="First", report="analysis/rep.md", section="1")])
    rev_num = _write(tmp_path / ".living" / "outputs" / "reviews" / "r_num.md", _valid_review())
    # Strip anchor from C1 temporarily to test pure numbered lookup
    report.write_text(report.read_text(encoding="utf-8").replace("<!-- claim:C1 -->\n", ""), encoding="utf-8")
    snap_num = cl.evaluate_ledger(l_num, tmp_path).full_snapshot_hash
    rev_num = _write(
        tmp_path / ".living" / "outputs" / "reviews" / "r_num2.md",
        _valid_review(title="# R2", snapshot=snap_num),
    )
    cl.ingest_review(l_num, rev_num, tmp_path, clear_claims=["C1"], is_full_review=True)
    assert cl.evaluate_ledger(l_num, tmp_path).claims["C1"].effective_state == "standing"

    # Editing Methods' ### 1. Setup does NOT invalidate C1's claim hash,
    # BUT DOES invalidate the full-report pass so plan_review asks for full_report_pass!
    report.write_text(
        report.read_text(encoding="utf-8").replace("Methods text numbered 1.", "Methods text UPDATED."),
        encoding="utf-8",
    )
    assert cl.evaluate_ledger(l_num, tmp_path).claims["C1"].effective_state == "standing"
    plan_after_methods = cl.plan_review(l_num, tmp_path)
    assert plan_after_methods["full_pass_due"] is True
    assert plan_after_methods["mode"] == "full_report_pass"

    # Editing Conclusions' ### 1. body DOES invalidate C1!
    report.write_text(
        report.read_text(encoding="utf-8").replace("Claim 1 body.", "Claim 1 CHANGED."),
        encoding="utf-8",
    )
    assert cl.evaluate_ledger(l_num, tmp_path).claims["C1"].effective_state == "open"


# ---------------------------------------------------------------------------
# Review report validation, fenced evidence metadata, reopening, stale review,
# ambiguous resolve, and digest caching
# ---------------------------------------------------------------------------


def test_review_validation_fenced_metadata_reopen_and_stale_review_rejection(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)

    # 1. Reject empty / missing-Findings / missing-tally / wrong-tally review reports
    empty_rev = _write(repo / ".living" / "outputs" / "reviews" / "empty.md", "")
    with pytest.raises(cl.ClaimLedgerError, match="## Findings"):
        cl.ingest_review(ledger, empty_rev, repo, clear_claims=["C1"], is_full_review=True)

    no_tally = _write(repo / ".living" / "outputs" / "reviews" / "notally.md", "## Findings\n\nNone.\n")
    with pytest.raises(cl.ClaimLedgerError, match="## Finding tally"):
        cl.ingest_review(ledger, no_tally, repo, clear_claims=["C1"])

    bad_tally = _write(
        repo / ".living" / "outputs" / "reviews" / "badtally.md",
        _valid_review(
            findings_body="### Empirical claims & results\n#### Major\n##### F1. Real bug\nDetails.\n",
            tally_overrides={},  # says 0 findings while F1 exists!
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="tally"):
        cl.ingest_review(ledger, bad_tally, repo)

    # 2. Valid 7-category review: fenced **Blocking:** no must NOT downgrade Major F1 to hygiene!
    snap_r1 = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev1 = _write(
        repo / ".living" / "outputs" / "reviews" / "2026-11-28-r1.md",
        _valid_review(
            snapshot=snap_r1,
            findings_body=(
                "### Empirical claims & results\n\n"
                "#### Major\n\n"
                "##### F1. Site label contradicted by metadata\n"
                "**Claims:** C2\n"
                "Example quoted inside a fence must be ignored:\n"
                "```markdown\n"
                "**Blocking:** no\n"
                "##### F99. Fake finding inside code fence\n"
                "```\n\n"
                "##### F2. Unmapped major defect\n"
                "No claim tag so must surface in unmapped_majors.\n\n"
                "### Documentation & schema fidelity\n\n"
                "#### Minor\n\n"
                "##### F3. Missing manifest link\n"
                "**Blocking:** no\n"
                "Pure hygiene polish.\n"
            ),
            tally_overrides={
                "Empirical claims & results": (2, 0),
                "Documentation & schema fidelity": (0, 1),
            },
        ),
    )

    # Unknown --bind finding ID fails closed
    with pytest.raises(cl.ClaimLedgerError, match="not present"):
        cl.ingest_review(ledger, rev1, repo, bindings=cl.parse_bind_specs(["F99=C1:epistemic"]))

    summary = cl.ingest_review(ledger, rev1, repo, clear_claims=["C1", "C2", "C3"])
    assert summary["parsed_findings"] == 3  # F99 inside fence ignored!
    assert [u["id"] for u in summary["unmapped_majors"]] == ["F2"]
    assert len(summary["hygiene_added"]) == 1 and summary["hygiene_added"][0]["id"] == "F3"
    # The untagged Major F2 blocks every clear until it is bound or human-waived as hygiene.
    assert summary["cleared_claims"] == []
    assert all("unmapped_major" in s["reason"] for s in summary["clear_skipped"])
    # Epistemic-category Major cannot route to :hygiene without explicit human waiver.
    with pytest.raises(cl.ClaimLedgerError, match="waive-hygiene-by"):
        cl.ingest_review(
            ledger, rev1, repo, bindings=cl.parse_bind_specs(["F2=:hygiene"]), clear_claims=["C1", "C2", "C3"],
        )
    summary = cl.ingest_review(
        ledger,
        rev1,
        repo,
        bindings=cl.parse_bind_specs(["F2=:hygiene"]),
        clear_claims=["C1", "C2", "C3"],
        hygiene_waived_by="Dr. Rivera",
    )
    # F1 stayed epistemic (fenced **Blocking:** no was ignored!), so C2 is blocked and C1 clears
    assert summary["cleared_claims"] == ["C1"]
    assert ledger.get_claim("C2").findings[0].kind == "epistemic"
    assert ledger.get_claim("C2").findings[0].status == "open"

    # 3. Reusing the exact same review filename with a DIFFERENT F1 defect must REOPEN resolved F1!
    ledger.resolve_finding("C2", "F1", status="resolved", note="Fixed old issue")
    assert ledger.get_claim("C2").findings[0].status == "resolved"
    rev1.write_text(
        rev1.read_text(encoding="utf-8").replace("Site label contradicted by metadata", "Brand new Major defect"),
        encoding="utf-8",
    )
    summary_reopen = cl.ingest_review(ledger, rev1, repo, clear_claims=["C2"])
    assert ledger.get_claim("C2").findings[0].status == "open"
    assert summary_reopen["cleared_claims"] == []
    assert any(s["claim_id"] == "C2" and "open_blockers:F1" in s["reason"] for s in summary_reopen["clear_skipped"])

    # 4. Stale review rejection: editing C1's script and re-ingesting rev1 MUST NOT re-clear C1!
    _write(repo / "analysis" / "demo" / "01_cov.py", "print('cov=25/25')\n")
    # Force strictly newer mtime AND rely on pinned review evidence hash
    rev_st = rev1.stat()
    os.utime(repo / "analysis" / "demo" / "01_cov.py", ns=(rev_st.st_atime_ns, rev_st.st_mtime_ns + 5_000_000_000))
    summary_stale = cl.ingest_review(ledger, rev1, repo, clear_claims=["C1"])
    assert summary_stale["cleared_claims"] == []
    assert any(s["claim_id"] == "C1" and "stale_review" in s["reason"] for s in summary_stale["clear_skipped"])

    # 5. Ambiguous F1 across two reviews requires --review or <report>::F1 in resolve
    rev2 = _write(
        repo / ".living" / "outputs" / "reviews" / "2026-11-29-r2.md",
        _valid_review(
            findings_body="### Statistics & causal inference\n#### Major\n##### F1. Second review F1\n**Claims:** C2\n",
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    cl.ingest_review(ledger, rev2, repo)
    with pytest.raises(cl.ClaimLedgerError, match="ambiguous"):
        ledger.resolve_finding("C2", "F1")
    ledger.resolve_finding(
        "C2",
        "F1",
        review_report=".living/outputs/reviews/2026-11-29-r2.md",
        note="Fixed r2",
    )
    f_r1 = next(f for f in ledger.get_claim("C2").findings if f.review_report.endswith("r1.md"))
    f_r2 = next(f for f in ledger.get_claim("C2").findings if f.review_report.endswith("r2.md"))
    assert f_r1.status == "open"
    assert f_r2.status == "resolved"


def test_ingest_review_caches_shared_asset_digests(tmp_path: Path) -> None:
    """25 claims sharing one data asset must hash that asset once per ingestion, not 675 times."""
    _write(tmp_path / "data" / "big.csv", "x,y\n1,2\n")
    ledger = cl.ClaimLedger(
        data_assets={"shared": cl.DataAsset(id="shared", path="data/big.csv")},
        claims=[
            cl.Claim(id=f"C{i}", title=f"Claim {i}", data_assets=["shared"])
            for i in range(1, 26)
        ],
    )
    snap = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev = _write(tmp_path / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    big_path = (tmp_path / "data" / "big.csv").resolve()
    hashed_big = 0
    orig_sha = cl._sha256_file

    def counting_sha(path: Path, digest_cache: dict[Path, str] | None = None) -> str:
        nonlocal hashed_big
        was_cached = digest_cache is not None and path in digest_cache
        res = orig_sha(path, digest_cache)
        if not was_cached and path.resolve() == big_path:
            hashed_big += 1
        return res

    with patch.object(cl, "_sha256_file", side_effect=counting_sha):
        res = cl.ingest_review(ledger, rev, tmp_path, clear_claims=[f"C{i}" for i in range(1, 26)])
    assert len(res["cleared_claims"]) == 25
    assert hashed_big == 1


# ---------------------------------------------------------------------------
# 25-claim, 4-session long-analysis stress test
# ---------------------------------------------------------------------------


def test_long_25_claim_4_session_staleness_and_retroactive_asset_flag(tmp_path: Path) -> None:
    report_lines = ["# Long Multi-Session Analysis\n\n## Conclusions\n"]
    claims: list[cl.Claim] = []
    for i in range(1, 26):
        cid = f"C{i}"
        report_lines.append(f"\n<!-- claim:{cid} -->\n### {i}. Claim {i}\nResult {i} = {i * 10}.\n")
        _write(tmp_path / "analysis" / "long" / f"s{i:02d}.py", f"print({i})\n")
        deps: list[str] = []
        assets: list[str] = []
        if i == 2:
            assets = ["shared_clinical"]
        if 7 <= i <= 12:
            deps = [f"C{i - 6}"]
        elif 13 <= i <= 18:
            deps = [f"C{i - 6}"]
        elif 19 <= i <= 22:
            deps = [f"C{i - 6}"]
        claims.append(
            cl.Claim(
                id=cid,
                title=f"Claim {i}",
                report="analysis/long/REPORT.md",
                depends_on_claims=deps,
                scripts=[f"analysis/long/s{i:02d}.py"],
                data_assets=assets,
            )
        )
    _write(tmp_path / "analysis" / "long" / "REPORT.md", "".join(report_lines))
    _write(tmp_path / "data" / "processed" / "clinical.csv", "id,stage\nP1,IV\n")

    ledger = cl.ClaimLedger(
        analysis="long",
        data_assets={
            "shared_clinical": cl.DataAsset(
                id="shared_clinical",
                path="data/processed/clinical.csv",
                column="stage",
            )
        },
        claims=claims,
    )
    snap1 = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev1 = _write(tmp_path / ".living" / "outputs" / "reviews" / "full1.md", _valid_review(title="# Full 1", snapshot=snap1))
    res = cl.ingest_review(
        ledger,
        rev1,
        tmp_path,
        clear_claims=[f"C{i}" for i in range(1, 26)],
        is_full_review=True,
    )
    assert len(res["cleared_claims"]) == 25
    assert cl.plan_review(ledger, tmp_path)["mode"] == "clean"

    # 1. Leaf edit (C25) -> 1/25 dirty -> 96% skip, scoped mode!
    _write(tmp_path / "analysis" / "long" / "s25.py", "print(250)\n")
    p_leaf = cl.plan_review(ledger, tmp_path)
    assert p_leaf["mode"] == "scoped"
    assert p_leaf["dirty_claims"] == ["C25"]
    assert p_leaf["skip_fraction"] == 0.96
    assert "--focus C25 --cleared " in p_leaf["recommended_command"]

    # Fresh scoped review clears C25
    snap2 = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev2 = _write(tmp_path / ".living" / "outputs" / "reviews" / "scoped2.md", _valid_review(title="# Scoped C25", snapshot=snap2))
    assert cl.ingest_review(ledger, rev2, tmp_path, clear_claims=["C25"])["cleared_claims"] == ["C25"]

    # 2. Upstream edit (C1 -> C7 -> C13 -> C19) -> exact 4-claim cone dirty, roots-first!
    _write(tmp_path / "analysis" / "long" / "s01.py", "print(100)\n")
    p_cone = cl.plan_review(ledger, tmp_path)
    assert p_cone["mode"] == "scoped"
    assert p_cone["dirty_claims"] == ["C1", "C7", "C13", "C19"]
    assert p_cone["skip_fraction"] == round(21 / 25, 4)

    snap3 = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev3 = _write(tmp_path / ".living" / "outputs" / "reviews" / "scoped3.md", _valid_review(title="# Scoped C1 cone", snapshot=snap3))
    assert cl.ingest_review(ledger, rev3, tmp_path, clear_claims=["C1", "C7", "C13", "C19"])["cleared_claims"] == [
        "C1", "C7", "C13", "C19"
    ]

    # 3. Retroactive Session-4 discovery: flag shared_clinical -> invalidates Session-1 C2 + C8, C14, C20!
    assert cl.gate_crystallize(ledger, tmp_path, ["C2", "C20"])["eligible"] is True
    ledger.flag_data_asset(
        "shared_clinical",
        caveat="12% mislabelled stage III/IV samples",
        flagged_by="Dr. Rivera",
    )
    p_flag = cl.plan_review(ledger, tmp_path)
    assert p_flag["dirty_claims"] == ["C2", "C8", "C14", "C20"]
    gate_after = cl.gate_crystallize(ledger, tmp_path, ["C2", "C20"])
    assert gate_after["eligible"] is False
    assert {b["claim_id"] for b in gate_after["blocked"]} == {"C2", "C20"}


# ---------------------------------------------------------------------------
# End-to-end CLI smoke tests
# ---------------------------------------------------------------------------


def test_cli_end_to_end_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _ = _basic_repo(tmp_path)
    review_md = _write(
        repo / ".living" / "outputs" / "reviews" / "r1.md",
        _valid_review(
            findings_body="### Code quality\n#### Minor\n##### F1. Minor polish\n**Blocking:** no\nNote.\n",
            tally_overrides={"Code quality": (0, 1)},
        ),
    )

    assert cl.main(["check", "--repo", str(repo), "--json"]) == 1
    out_check = json.loads(capsys.readouterr().out)
    assert out_check["state_counts"]["open"] == 3

    assert cl.main(["gate-crystallize", "C1", "--repo", str(repo), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["eligible"] is False

    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["mode"] == "full_report_pass"
    snap = plan_out["full_snapshot_hash"]
    # The review runs after plan-review and records that snapshot in its header.
    review_md.write_text(
        _valid_review(
            snapshot=snap,
            findings_body="### Code quality\n#### Minor\n##### F1. Minor polish\n**Blocking:** no\nNote.\n",
            tally_overrides={"Code quality": (0, 1)},
        ),
        encoding="utf-8",
    )

    assert cl.main(["accept-assumption", "C2", "a1", "--by", "claude", "--repo", str(repo)]) == 1
    capsys.readouterr()

    assert cl.main(["accept-assumption", "C2", "a1", "--by", "Dr. Rivera", "--repo", str(repo), "--write"]) == 0
    capsys.readouterr()

    assert cl.main([
        "ingest-review", str(review_md), "--snapshot", snap, "--clear", "C1,C2,C3", "--full", "--repo", str(repo),
    ]) == 0
    assert "dry-run" in capsys.readouterr().out
    assert cl.main(["check", "--repo", str(repo)]) == 1
    capsys.readouterr()

    assert cl.main([
        "ingest-review", str(review_md), "--snapshot", snap, "--clear", "C1,C2,C3", "--full", "--repo", str(repo), "--write",
    ]) == 0
    capsys.readouterr()
    assert cl.main(["check", "--repo", str(repo)]) == 0
    capsys.readouterr()

    assert cl.main(["gate-crystallize", "C1", "C3", "--repo", str(repo), "--json"]) == 0
    gate_out = json.loads(capsys.readouterr().out)
    assert gate_out["eligible"] is True

    assert cl.main([
        "flag-asset", "cohort_mut", "--caveat", "batch drift", "--by", "Dr. Rivera",
        "--repo", str(repo), "--write",
    ]) == 0
    capsys.readouterr()
    assert cl.main(["check", "--repo", str(repo)]) == 1
    capsys.readouterr()


# ---------------------------------------------------------------------------
# Regression tests for Codex round-2 edge cases
# ---------------------------------------------------------------------------


def test_transitive_artifact_mtime_and_pinned_review_boundaries(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    # 1. Separate evidence changes from upstream human sign-off:
    #    R1 covers C1 (unaccepted a1) -> C2. After human signs C1/a1, R1 can clear C2 without re-review!
    ledger.get_claim("C1").assumptions.append(
        cl.Assumption(id="a0", text="Panel coordinates are hg38", kind="external_metadata")
    )
    ledger.get_claim("C2").assumptions.clear()
    snap1 = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev1 = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(title="# R1", snapshot=snap1))
    res1 = cl.ingest_review(ledger, rev1, repo, clear_claims=["C1", "C2"])
    assert res1["cleared_claims"] == ["C1"]
    ledger.accept_assumption("C1", "a0", accepted_by="Dr. Rivera")
    res1_retry = cl.ingest_review(ledger, rev1, repo, clear_claims=["C2"])
    assert res1_retry["cleared_claims"] == ["C2"]
    assert cl.evaluate_ledger(ledger, repo).claims["C2"].effective_state == "contingent"

    # 2. A claim added AFTER rev1 was pinned cannot be cleared by reusing rev1!
    ledger.claims.append(cl.Claim(id="C4", title="New claim added later"))
    res_new = cl.ingest_review(ledger, rev1, repo, clear_claims=["C4"])
    assert res_new["cleared_claims"] == []
    assert any("claim_missing_from_pinned_review" in s["reason"] for s in res_new["clear_skipped"])

    # 3. Transitive upstream script edited after review blocks clearing downstream C3 AND --full!
    snap_old = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev_old = _write(repo / ".living" / "outputs" / "reviews" / "r_old.md", _valid_review(title="# Old", snapshot=snap_old))
    _write(repo / "analysis" / "demo" / "01_cov.py", "print('cov=changed')\n")
    old_st = rev_old.stat()
    os.utime(repo / "analysis" / "demo" / "01_cov.py", ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 5_000_000_000))
    # Clear C1 and C2 with a newer review, then attempt to clear C3 (or --full) with rev_old
    snap_mid = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev_mid = _write(repo / ".living" / "outputs" / "reviews" / "r_mid.md", _valid_review(title="# Mid", snapshot=snap_mid))
    os.utime(rev_mid, ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 10_000_000_000))
    cl.ingest_review(ledger, rev_mid, repo, clear_claims=["C1", "C2"])
    res_old = cl.ingest_review(ledger, rev_old, repo, clear_claims=["C3"], is_full_review=True)
    assert res_old["cleared_claims"] == []
    assert any("stale_review" in s["reason"] for s in res_old["clear_skipped"])
    assert res_old["full_review_recorded"] is False
    assert res_old["full_review_skipped"] and "stale_review" in res_old["full_review_skipped"]


def test_reopen_via_stored_binding_below_heading_anchor_and_strict_schema(tmp_path: Path) -> None:
    # 1. Below-heading anchor hashes its enclosing heading too
    rep = _write(
        tmp_path / "analysis" / "below.md",
        "# Report\n\n## Conclusions\n\n"
        "### 1. Exposure reduces outcome\n"
        "<!-- claim:C1 -->\n"
        "Effect = -0.4.\n\n"
        "### 2. Second conclusion\n"
        "Effect = 0.2.\n",
    )
    ledger = cl.ClaimLedger(
        data_assets={"cohort": cl.DataAsset(id="cohort", description="Adults age >= 18")},
        claims=[
            cl.Claim(id="C1", title="First", report="analysis/below.md", data_assets=["cohort"]),
        ],
    )
    rev1 = _write(
        tmp_path / ".living" / "outputs" / "reviews" / "r1.md",
        _valid_review(
            findings_body="### Statistics & causal inference\n#### Major\n##### F1. Original defect\nBody.\n",
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    # Bind F1 via --bind, resolve it, then revise F1 in same file and re-ingest WITHOUT repeating --bind!
    cl.ingest_review(ledger, rev1, tmp_path, bindings=cl.parse_bind_specs(["F1=C1:epistemic"]))
    ledger.resolve_finding("C1", "F1", status="resolved")
    rev1.write_text(rev1.read_text(encoding="utf-8").replace("Original defect", "Replacement defect"), encoding="utf-8")
    res_reopen = cl.ingest_review(ledger, rev1, tmp_path, clear_claims=["C1"])
    assert ledger.get_claim("C1").findings[0].status == "open"
    assert res_reopen["cleared_claims"] == []

    # Resolve replacement defect, clear C1 with a fresh review carrying snapshot
    ledger.resolve_finding("C1", "F1", status="resolved")
    snap2 = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev2 = _write(tmp_path / ".living" / "outputs" / "reviews" / "r2.md", _valid_review(title="# R2", snapshot=snap2))
    assert cl.ingest_review(ledger, rev2, tmp_path, clear_claims=["C1"])["cleared_claims"] == ["C1"]
    assert cl.evaluate_ledger(ledger, tmp_path).claims["C1"].effective_state == "standing"

    # Flipping enclosing heading above <!-- claim:C1 --> invalidates C1!
    rep.write_text(rep.read_text(encoding="utf-8").replace("reduces", "increases"), encoding="utf-8")
    assert cl.evaluate_ledger(ledger, tmp_path).claims["C1"].effective_state == "open"

    # Re-clear, then editing pathless data_asset description invalidates C1!
    snap3 = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev3 = _write(tmp_path / ".living" / "outputs" / "reviews" / "r3.md", _valid_review(title="# R3", snapshot=snap3))
    assert cl.ingest_review(ledger, rev3, tmp_path, clear_claims=["C1"])["cleared_claims"] == ["C1"]
    ledger.data_assets["cohort"].description = "Adults age >= 65 only"
    assert cl.evaluate_ledger(ledger, tmp_path).claims["C1"].effective_state == "open"


def test_bind_order_unscoped_sections_mapping_types_and_exact_coverage(tmp_path: Path) -> None:
    # 1. Targetless epistemic binding rejected
    with pytest.raises(cl.ClaimLedgerError, match="requires at least one claim ID"):
        cl.parse_bind_specs(["F1=:epistemic"])

    # 2. Tally before Findings rejected
    inverted = _write(
        tmp_path / ".living" / "outputs" / "reviews" / "inv.md",
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 0 | 0 |\n"
        "| **Total** | **0** | **0** | **0** |\n\n"
        "## Findings\n\n### Code quality\n#### Major\n##### F1. Hidden after tally\n",
    )
    with pytest.raises(cl.ClaimLedgerError, match="must precede"):
        cl.parse_review_report(inverted, tmp_path)

    # 3. Unscoped numbered section in a report with ## Methods / ## Summary (no ## Conclusions) is refused
    _write(
        tmp_path / "analysis" / "no_conc.md",
        "# Draft\n\n## Methods\n\n### 1. Preprocessing\nSteps.\n\n## Summary\nProse.\n",
    )
    l_unscoped = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Main", report="analysis/no_conc.md", section="1")])
    ev_u = cl.evaluate_ledger(l_unscoped, tmp_path)
    assert any("unscoped_numbered_section" in r for r in ev_u.claims["C1"].reasons)

    # 4. Exact resolved-section coverage: C1 tracking section "2" does NOT hide untracked section "1"
    _write(
        tmp_path / "analysis" / "cov.md",
        "## Conclusions\n\n### 1. Untracked\nBody 1.\n\n### 2. Tracked\nBody 2.\n",
    )
    l_cov = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Tracked", report="analysis/cov.md", section="2")])
    ev_cov = cl.evaluate_ledger(l_cov, tmp_path)
    assert ev_cov.coverage_warnings == [{"report": "analysis/cov.md", "untracked_conclusions": ["1"]}]

    # 5. Strict mapping validation rejects [] in depends_on and data_assets values
    with pytest.raises(cl.ClaimLedgerError, match="JSON object"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [{"id": "C1", "title": "Bad", "depends_on": []}],
        })
    with pytest.raises(cl.ClaimLedgerError, match="JSON object"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "data_assets": {"cohort": []},
            "claims": [],
        })


# ---------------------------------------------------------------------------
# Regression tests for Codex round-3 edge cases
# ---------------------------------------------------------------------------


def test_preserve_explicit_bindings_reject_unknown_inline_and_reopen_hygiene(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)

    # 1. Explicit --bind F1=C2:epistemic:refutes=a1 must survive re-ingestion even when report has **Claims:** C2
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "r_explicit.md",
        _valid_review(
            findings_body=(
                "### Code quality\n#### Minor\n"
                "##### F1. Metadata mismatch\n**Claims:** C2\nDetails.\n\n"
                "##### F2. Stale readme link\n**Blocking:** no\nOld hygiene wording.\n"
            ),
            tally_overrides={"Code quality": (0, 2)},
        ),
    )
    cl.ingest_review(ledger, rev, repo, bindings=cl.parse_bind_specs(["F1=C2:epistemic:refutes=a1"]))
    assert ledger.get_claim("C2").findings[0].kind == "epistemic"
    assert ledger.get_claim("C2").findings[0].refutes_assumption == "a1"
    # Mark standalone hygiene F2 resolved, then re-ingest unchanged review without --bind
    ledger.hygiene_todos[0]["status"] = "resolved"
    cl.ingest_review(ledger, rev, repo)
    assert ledger.get_claim("C2").findings[0].kind == "epistemic"
    assert ledger.get_claim("C2").findings[0].refutes_assumption == "a1"
    assert ledger.hygiene_todos[0]["status"] == "resolved"

    # Revising standalone hygiene F2 reopens it instead of dropping the replacement TODO
    rev.write_text(rev.read_text(encoding="utf-8").replace("Stale readme link", "Missing schema doc"), encoding="utf-8")
    cl.ingest_review(ledger, rev, repo)
    assert ledger.hygiene_todos[0]["status"] == "open"
    assert ledger.hygiene_todos[0]["summary"] == "Missing schema doc"

    # 2. Typo claim ID on explicitly **Blocking:** yes Minor finding raises ClaimLedgerError
    rev_typo = _write(
        repo / ".living" / "outputs" / "reviews" / "r_typo.md",
        _valid_review(
            findings_body="### Code quality\n#### Minor\n##### F1. Typo blocker\n**Blocking:** yes\n**Claims:** C01\n",
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger, rev_typo, repo)


def test_ambiguous_trailing_anchor_misplaced_findings_unclosed_fences_and_mixed_sections(tmp_path: Path) -> None:
    # 1. Trailing anchor sandwiched between two headings is rejected as ambiguous_anchor_placement
    _write(
        tmp_path / "analysis" / "ambig.md",
        "## Conclusions\n\n### 1. Headline-only claim\n<!-- claim:C1 -->\n\n### 2. Second claim\nBody 2.\n",
    )
    l_amb = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="C1", report="analysis/ambig.md")])
    ev_amb = cl.evaluate_ledger(l_amb, tmp_path)
    assert any("ambiguous_anchor_placement" in r for r in ev_amb.claims["C1"].reasons)

    # 2. Misplaced finding outside ## Findings is rejected by parse_review_report
    rev_misplaced = _write(
        tmp_path / ".living" / "outputs" / "reviews" / "misplaced.md",
        _valid_review().replace(
            "## Finding tally",
            "## What was checked but is fine\n\n##### F1. Hidden misplaced finding\n\n## Finding tally",
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="outside '## Findings'"):
        cl.parse_review_report(rev_misplaced, tmp_path)

    # 3. Unclosed code fence in a linked report blocks the claims anchored in it
    _write(
        tmp_path / "analysis" / "unclosed.md",
        "## Conclusions\n\n### 1. First\n```python\nx = 1\n\n### 2. Swallowed\n",
    )
    ev_unclosed = cl.evaluate_ledger(
        cl.ClaimLedger(claims=[cl.Claim(id="C1", title="First", report="analysis/unclosed.md", section="1")]),
        tmp_path,
    )
    assert ev_unclosed.claims["C1"].effective_state == "open"
    assert any("Unclosed code fence" in r for r in ev_unclosed.claims["C1"].reasons)

    # 4. Mixed numbered headings (Preliminary conclusions) + numbered list (Final conclusions) both checked
    _write(
        tmp_path / "analysis" / "mixed.md",
        "## Preliminary conclusions\n\n### 1. Prelim\nBody.\n\n"
        "## Final conclusions\n\n2. **Final result** stands.\n",
    )
    l_mix = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Prelim", report="analysis/mixed.md", section="1")])
    ev_mix = cl.evaluate_ledger(l_mix, tmp_path)
    assert ev_mix.coverage_warnings == [{"report": "analysis/mixed.md", "untracked_conclusions": ["2"]}]


def test_nested_evidence_hash_validation_nul_paths_and_human_names(tmp_path: Path) -> None:
    # 1. Malformed ingested_reviews[k].evidence_hashes rejected on load
    with pytest.raises(cl.ClaimLedgerError, match="evidence_hashes"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [],
            "ingested_reviews": {"sha256:abc": {"evidence_hashes": ["not-a-dict"]}},
        })

    # 2. Embedded NUL in artifact path raises ClaimLedgerError (not bare ValueError from lstat)
    l_nul = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Nul", scripts=["analysis/bad\x00.py"])])
    with pytest.raises(cl.ClaimLedgerError, match="NUL"):
        cl.evaluate_ledger(l_nul, tmp_path)

    # 3. Ordinary human names containing a model first name are accepted; automated names stay rejected
    assert cl.validate_human_signer("Claude Bernard") == "Claude Bernard"
    with pytest.raises(cl.ClaimLedgerError):
        cl.validate_human_signer("claude-code")


# ---------------------------------------------------------------------------
# Regression tests for Codex round-4 edge cases
# ---------------------------------------------------------------------------


def test_unverified_retry_cannot_bypass_snapshot_and_rebind_reconciles_links(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)

    # 1. Missing-snapshot review skipped on first call must STILL be skipped on retry (not pinned!)
    rev_nosnap = _write(repo / ".living" / "outputs" / "reviews" / "nosnap.md", _valid_review())
    r1 = cl.ingest_review(ledger, rev_nosnap, repo, clear_claims=["C1"], is_full_review=True)
    assert r1["cleared_claims"] == []
    assert r1["full_review_recorded"] is False
    r2 = cl.ingest_review(ledger, rev_nosnap, repo, clear_claims=["C1"], is_full_review=True)
    assert r2["cleared_claims"] == []
    assert r2["full_review_recorded"] is False

    # 2. Revised inline finding changing **Claims:** C1 -> C2 moves blocker to C2 and clears C1
    rev_inline = _write(
        repo / ".living" / "outputs" / "reviews" / "inline.md",
        _valid_review(
            findings_body="### Statistics & causal inference\n#### Major\n##### F1. First issue\n**Claims:** C1\n",
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    cl.ingest_review(ledger, rev_inline, repo)
    assert [f.id for f in ledger.get_claim("C1").findings] == ["F1"]
    rev_inline.write_text(
        rev_inline.read_text(encoding="utf-8").replace("**Claims:** C1", "**Claims:** C2"),
        encoding="utf-8",
    )
    cl.ingest_review(ledger, rev_inline, repo)
    assert ledger.get_claim("C1").findings == []
    assert [f.id for f in ledger.get_claim("C2").findings] == ["F1"]

    # 3. Explicit --bind F1=C3:epistemic reconciles and removes superseded link from C2
    cl.ingest_review(ledger, rev_inline, repo, bindings=cl.parse_bind_specs(["F1=C3:epistemic"]))
    assert ledger.get_claim("C2").findings == []
    assert [f.id for f in ledger.get_claim("C3").findings] == ["F1"]
    assert ledger.get_claim("C3").findings[0].explicit_bind is True


def test_finding_after_tally_extra_fields_list_anchor_boundary_and_restarted_numbering(tmp_path: Path) -> None:
    # 1. Finding heading after ## Finding tally rejected
    rev_after = _write(
        tmp_path / ".living" / "outputs" / "reviews" / "after.md",
        _valid_review() + "\n## Notes\n\n##### F1. Hidden after tally\n",
    )
    with pytest.raises(cl.ClaimLedgerError, match="after '## Finding tally'"):
        cl.parse_review_report(rev_after, tmp_path)

    # 2. User-authored extra fields preserved across plan-review --write
    (tmp_path / ".living").mkdir(parents=True, exist_ok=True)
    ledger_path = tmp_path / ".living" / "claims.json"
    ledger_path.write_text(
        json.dumps({
            "schema_version": cl.SCHEMA_VERSION,
            "owner": "lab-group",
            "claims": [{"id": "C1", "title": "Claim", "notes": "keep me verbatim"}],
        }),
        encoding="utf-8",
    )
    assert cl.main(["plan-review", "--repo", str(tmp_path), "--write", "--json"]) == 0
    saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert saved["owner"] == "lab-group"
    assert saved["claims"][0]["notes"] == "keep me verbatim"

    # 3. Anchored list conclusion stops at next unanchored list item
    rep_list = _write(
        tmp_path / "analysis" / "list.md",
        "## Conclusions\n\n"
        "<!-- claim:C1 -->\n"
        "1. **First finding** holds.\n"
        "2. **Second finding** holds.\n",
    )
    l_list = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="First", report="analysis/list.md")])
    snap = cl.evaluate_ledger(l_list, tmp_path).full_snapshot_hash
    rev = _write(tmp_path / ".living" / "outputs" / "reviews" / "r_list.md", _valid_review(snapshot=snap))
    assert cl.ingest_review(l_list, rev, tmp_path, clear_claims=["C1"])["cleared_claims"] == ["C1"]
    rep_list.write_text(rep_list.read_text(encoding="utf-8").replace("Second finding", "Second CHANGED"), encoding="utf-8")
    assert cl.evaluate_ledger(l_list, tmp_path).claims["C1"].effective_state == "standing"

    # 4. Restarted numbering across two conclusion sections still reports untracked second `1`
    _write(
        tmp_path / "analysis" / "restart.md",
        "## Preliminary conclusions\n\n### 1. Prelim one\nBody.\n\n"
        "## Final conclusions\n\n1. **Final one** untracked.\n",
    )
    l_res = cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Prelim", report="analysis/restart.md", section="1")])
    ev_res = cl.evaluate_ledger(l_res, tmp_path)
    assert ev_res.coverage_warnings == [{"report": "analysis/restart.md", "untracked_conclusions": ["1"]}]


def test_skills_and_docs_strongly_recommend_claim_ledger() -> None:
    plugin_root = Path(__file__).resolve().parents[3]
    targets = [
        plugin_root / "skills" / "core" / "SKILL.md",
        plugin_root / "skills" / "analyze" / "SKILL.md",
        plugin_root / "skills" / "report" / "SKILL.md",
        plugin_root / "skills" / "core" / "templates" / "MYCELIUM.md.template",
        plugin_root / "skills" / "core" / "references" / "claim-ledger.md",
        plugin_root / "README.md",
    ]
    for path in targets:
        text = " ".join(path.read_text(encoding="utf-8").split()).lower()
        assert ".living/claims.json" in text, path
        assert "strongly recommend" in text or "strongly suggest" in text, path
        assert "claim-ledger.md" in text or path.name == "claim-ledger.md", path





# ---------------------------------------------------------------------------
# Regression tests for the PR #186 review
# ---------------------------------------------------------------------------


def _review_with_major(snapshot: str, title: str = "# Review") -> str:
    return _valid_review(
        title=title,
        snapshot=snapshot,
        findings_body="### Empirical claims & results\n#### Major\n##### F1. Site label unverified\nBody.\n",
        tally_overrides={"Empirical claims & results": (1, 0)},
    )


def test_documented_contingent_workflow_clears_claim_on_reingest(tmp_path: Path) -> None:
    """bind F1 -> C2, clear C1, sign a1, resolve F1 contingent, re-ingest --clear C2 (claim-ledger.md)."""
    repo, ledger = _basic_repo(tmp_path)
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _review_with_major(snap))
    first = cl.ingest_review(
        ledger, rev, repo, bindings=cl.parse_bind_specs(["F1=C2:epistemic"]), clear_claims=["C1"],
    )
    assert first["cleared_claims"] == ["C1"]
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    ledger.resolve_finding("C2", "F1", status="accepted_contingent", assumption_id="a1")
    second = cl.ingest_review(ledger, rev, repo, clear_claims=["C2"])
    assert second["cleared_claims"] == ["C2"], second["clear_skipped"]
    assert cl.evaluate_ledger(ledger, repo).claims["C2"].effective_state == "contingent"


def test_gate_blocks_conjecture_with_flagged_asset_or_open_finding(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.claims.append(
        cl.Claim(id="C4", title="Exploratory on flagged data", declared_state="conjecture", data_assets=["cohort_mut"])
    )
    ledger.claims.append(cl.Claim(
        id="C5", title="Exploratory with open finding", declared_state="conjecture",
        findings=[cl.FindingLink(id="F9", summary="Wrong cohort", kind="epistemic", status="open")],
    ))
    ledger.claims.append(cl.Claim(id="C6", title="Plain exploratory idea", declared_state="conjecture"))
    ledger.flag_data_asset("cohort_mut", caveat="44% 8-oxoG artifact", flagged_by="Dr. Rivera")

    gate = cl.gate_crystallize(ledger, repo, ["C4", "C5", "C6"])
    blocked = {b["claim_id"]: b for b in gate["blocked"]}
    assert set(blocked) == {"C4", "C5"}
    assert any("flagged_data_asset:cohort_mut" in r for r in blocked["C4"]["reasons"])
    assert any("open_blocker:F9" in r for r in blocked["C5"]["reasons"])
    assert [a["claim_id"] for a in gate["allowed"]] == ["C6"]
    assert gate["allowed"][0]["exploratory"] is True


def test_symlinked_data_directory_only_affects_claims_that_use_it(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ext = tmp_path / "ext"
    _write(ext / "big.csv", "a\n1\n")
    repo.mkdir()
    (repo / "data").symlink_to(ext, target_is_directory=True)
    _write(repo / "analysis" / "ok.py", "print(1)\n")
    ledger = cl.ClaimLedger(
        data_assets={"big": cl.DataAsset(id="big", path="data/big.csv")},
        claims=[
            cl.Claim(id="C1", title="Unrelated", scripts=["analysis/ok.py"]),
            cl.Claim(id="C2", title="Uses linked data", data_assets=["big"]),
        ],
    )
    ev = cl.evaluate_ledger(ledger, repo)
    assert not any("unsafe_path" in r for r in ev.claims["C1"].reasons)
    assert any(r.startswith("missing:unsafe_path:") and "symlink" in r for r in ev.claims["C2"].reasons)
    gate = cl.gate_crystallize(ledger, repo, ["C1"])
    assert gate["blocked"][0]["reasons"] == ["unreviewed"]


@pytest.mark.parametrize("cmd", [
    ["accept-assumption", "C2", "a1", "--by", "Dr. Rivera"],
    ["flag-asset", "cohort_mut", "--caveat", "drift", "--by", "Dr. Rivera"],
    ["unflag-asset", "cohort_mut", "--by", "Dr. Rivera", "--note", "re-called"],
])
def test_mutating_commands_say_dry_run_without_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], cmd: list[str]
) -> None:
    repo, ledger = _basic_repo(tmp_path)
    if cmd[0] == "unflag-asset":
        ledger.flag_data_asset("cohort_mut", caveat="drift", flagged_by="Dr. Rivera")
        cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    before = (repo / ".living" / "claims.json").read_text(encoding="utf-8")
    assert cl.main([*cmd, "--repo", str(repo)]) == 0
    assert "dry-run" in capsys.readouterr().out
    assert (repo / ".living" / "claims.json").read_text(encoding="utf-8") == before


def test_resolve_says_dry_run_without_write(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.get_claim("C1").findings.append(cl.FindingLink(id="F1", summary="x", kind="epistemic"))
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    assert cl.main(["resolve", "C1", "F1", "--repo", str(repo)]) == 0
    assert "dry-run" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["Ai Tanaka", "Auto Kim", "Max Claude", "Claude Bernard"])
def test_human_signer_accepts_real_names(name: str) -> None:
    assert cl.validate_human_signer(name) == name


@pytest.mark.parametrize("name", ["auto", "AI", "claude", "claude-code", "Claude Opus 5"])
def test_human_signer_still_rejects_automated_names(name: str) -> None:
    with pytest.raises(cl.ClaimLedgerError):
        cl.validate_human_signer(name)


def test_hand_edited_automated_signer_loads_but_does_not_count(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    a1 = ledger.get_claim("C2").assumptions[0]
    raw = ledger.to_dict()
    raw["claims"][1]["assumptions"][0].update(
        {"accepted_by": "claude", "accepted_at": "2026-01-01T00:00:00Z", "accepted_digest": a1.content_digest()}
    )
    loaded = cl.ClaimLedger.from_dict(raw)
    reasons = cl.evaluate_ledger(loaded, repo).claims["C2"].reasons
    assert any(r.startswith("unaccepted_assumption:a1") for r in reasons)


def test_unflag_asset_restores_dependent_claims(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    cl.ingest_review(ledger, rev, repo, clear_claims=["C1", "C2", "C3"])
    assert cl.evaluate_ledger(ledger, repo).claims["C3"].effective_state == "contingent"

    ledger.flag_data_asset("cohort_mut", caveat="batch drift", flagged_by="Dr. Rivera")
    assert cl.evaluate_ledger(ledger, repo).claims["C3"].effective_state == "open"
    with pytest.raises(cl.ClaimLedgerError):
        ledger.unflag_data_asset("cohort_mut", unflagged_by="agent", note="looks fine")
    with pytest.raises(cl.ClaimLedgerError, match="note"):
        ledger.unflag_data_asset("cohort_mut", unflagged_by="Dr. Rivera", note=" ")
    ledger.unflag_data_asset("cohort_mut", unflagged_by="Dr. Rivera", note="drift was a plotting bug")
    asset = ledger.data_assets["cohort_mut"]
    assert asset.status == "ok" and asset.caveat == ""
    assert asset.extras["unflag_history"][-1]["previous_caveat"] == "batch drift"
    assert cl.evaluate_ledger(ledger, repo).claims["C3"].effective_state == "contingent"


# ---------------------------------------------------------------------------
# Second review round: snapshot provenance, unmapped Majors, transitive
# conjecture premises, per-claim read errors, dry-run notes, signer names
# ---------------------------------------------------------------------------


def _one_claim_repo(tmp_path: Path, *, scripts: list[str] | None = None) -> Path:
    _write(tmp_path / "rep.md", "## Conclusions\n\n<!-- claim:C1 -->\n### 1. Effect\nEffect is real.\n")
    for s in scripts or []:
        _write(tmp_path / s, "print('v1')\n")
    (tmp_path / ".living").mkdir()
    cl.save_ledger(
        cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Effect", report="rep.md", scripts=list(scripts or []))]),
        tmp_path / ".living" / "claims.json",
        tmp_path,
    )
    return tmp_path


def _cli_snapshot(repo: Path, capsys: pytest.CaptureFixture[str]) -> str:
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    return json.loads(capsys.readouterr().out)["full_snapshot_hash"]


def test_snapshot_taken_after_code_change_cannot_vouch_for_review(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fresh --snapshot must not stand in for the snapshot the review actually saw."""
    repo = _one_claim_repo(tmp_path, scripts=["s.py"])
    _cli_snapshot(repo, capsys)
    rev = _write(repo / ".living" / "outputs" / "reviews" / "R.md", _valid_review(include_7th=False))
    _write(repo / "s.py", "print('v2 -- a different analysis')\n")  # code changes after the review
    snap2 = _cli_snapshot(repo, capsys)
    rev.write_text(rev.read_text(encoding="utf-8") + "\n## Notes\n- tagged\n", encoding="utf-8")
    os.utime(rev)  # the review file is now newer than every artifact

    assert cl.main([
        "ingest-review", str(rev), "--repo", str(repo), "--snapshot", snap2, "--clear", "C1", "--write", "--json",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cleared_claims"] == []
    assert "missing_review_snapshot" in out["clear_skipped"][0]["reason"]
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].effective_state == "open"


def test_header_snapshot_conflicting_with_cli_snapshot_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _one_claim_repo(tmp_path, scripts=["s.py"])
    snap1 = _cli_snapshot(repo, capsys)
    rev = _write(repo / ".living" / "outputs" / "reviews" / "R.md", _valid_review(snapshot=snap1))
    _write(repo / "s.py", "print('v2')\n")
    snap2 = _cli_snapshot(repo, capsys)
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    with pytest.raises(cl.ClaimLedgerError, match="conflicts"):
        cl.ingest_review(ledger, rev, repo, clear_claims=["C1"], expected_snapshot=snap2)
    res = cl.ingest_review(ledger, rev, repo, clear_claims=["C1"])
    assert res["cleared_claims"] == []
    assert "stale_review" in res["clear_skipped"][0]["reason"]


def _review_with_untagged_major(snapshot: str) -> str:
    return _valid_review(
        include_7th=False,
        snapshot=snapshot,
        findings_body=(
            "### Statistics & causal inference\n#### Major\n"
            "##### F1. Section 1 effect is a pseudoreplication artifact\n"
            "`rep.md:4`\n**Why it matters here**: invalidates conclusion 1.\n**Fix**: aggregate per donor.\n"
        ),
        tally_overrides={"Statistics & causal inference": (1, 0)},
    )


def test_unmapped_major_blocks_clear_and_is_stored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _one_claim_repo(tmp_path)
    snap = _cli_snapshot(repo, capsys)
    rev = _write(repo / ".living" / "outputs" / "reviews" / "R.md", _review_with_untagged_major(snap))
    path = repo / ".living" / "claims.json"

    assert cl.main(["ingest-review", str(rev), "--repo", str(repo), "--clear", "C1", "--write", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cleared_claims"] == []
    assert "unmapped_major" in out["clear_skipped"][0]["reason"]
    ledger = cl.load_ledger(path, repo)
    assert [(u["id"], u["review_report"]) for u in ledger.unmapped_findings] == [("F1", ".living/outputs/reviews/R.md")]
    assert "F1" in path.read_text(encoding="utf-8")

    # The stored finding keeps blocking: check fails and the gate refuses.
    assert cl.main(["check", "--repo", str(repo)]) == 1
    assert "unmapped" in capsys.readouterr().out
    gate = cl.gate_crystallize(ledger, repo, ["C1"])
    assert gate["eligible"] is False
    assert any("unmapped_major" in r for r in gate["blocked"][0]["reasons"])

    # Re-ingesting without triage stores it once, not twice.
    cl.ingest_review(ledger, rev, repo, clear_claims=["C1"])
    assert len(ledger.unmapped_findings) == 1

    # Binding it to the claim removes it from the unmapped list and makes it a blocker.
    res = cl.ingest_review(ledger, rev, repo, bindings=cl.parse_bind_specs(["F1=C1:epistemic"]), clear_claims=["C1"])
    assert ledger.unmapped_findings == []
    assert res["cleared_claims"] == []
    assert "open_blockers:F1" in res["clear_skipped"][0]["reason"]


def test_unmapped_major_triaged_as_hygiene_stays_triaged(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _one_claim_repo(tmp_path)
    snap = _cli_snapshot(repo, capsys)
    rev = _write(repo / ".living" / "outputs" / "reviews" / "R.md", _review_with_untagged_major(snap))
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    cl.ingest_review(ledger, rev, repo)
    assert len(ledger.unmapped_findings) == 1
    with pytest.raises(cl.ClaimLedgerError, match="waive-hygiene-by"):
        cl.ingest_review(ledger, rev, repo, bindings=cl.parse_bind_specs(["F1=:hygiene"]), clear_claims=["C1"])
    res = cl.ingest_review(
        ledger,
        rev,
        repo,
        bindings=cl.parse_bind_specs(["F1=:hygiene"]),
        clear_claims=["C1"],
        hygiene_waived_by="Dr. Rivera",
    )
    assert ledger.unmapped_findings == []
    assert res["cleared_claims"] == ["C1"]
    again = cl.ingest_review(ledger, rev, repo)
    assert again["unmapped_majors"] == [] and ledger.unmapped_findings == []


def test_conjecture_gate_sees_bad_premises_more_than_one_hop_up(tmp_path: Path) -> None:
    ledger = cl.ClaimLedger(
        data_assets={"d": cl.DataAsset(id="d", column="x", status="flagged", caveat="bad batch")},
        claims=[
            cl.Claim(id="C1", title="withdrawn", declared_state="retracted"),
            cl.Claim(id="C2", title="mid", depends_on_claims=["C1"]),
            cl.Claim(id="C3", title="idea", declared_state="conjecture", depends_on_claims=["C2"]),
            cl.Claim(id="C4", title="flagged", data_assets=["d"]),
            cl.Claim(id="C5", title="mid2", depends_on_claims=["C4"]),
            cl.Claim(id="C6", title="idea2", declared_state="conjecture", depends_on_claims=["C5"]),
            cl.Claim(id="C7", title="clean idea", declared_state="conjecture"),
        ],
    )
    gate = cl.gate_crystallize(ledger, tmp_path, ["C3", "C6", "C7"])
    blocked = {b["claim_id"]: b["reasons"] for b in gate["blocked"]}
    assert set(blocked) == {"C3", "C6"}
    assert any("C1" in r for r in blocked["C3"])
    assert any("flagged_data_asset:d" in r for r in blocked["C6"])
    assert [a["claim_id"] for a in gate["allowed"]] == ["C7"]


def test_unclosed_fence_in_one_report_only_affects_its_claims(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path / "a" / "A.md", "## Conclusions\n\n<!-- claim:C1 -->\n### 1. Good\nok\n")
    _write(tmp_path / "b" / "B.md", "## Conclusions\n\n<!-- claim:C2 -->\n### 1. Draft\n```python\nx=1\n")
    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="good", report="a/A.md"),
        cl.Claim(id="C2", title="draft", report="b/B.md"),
    ])
    snap = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev = _write(tmp_path / ".living" / "outputs" / "reviews" / "R.md", _valid_review(snapshot=snap))
    cl.ingest_review(ledger, rev, tmp_path, clear_claims=["C1"])
    cl.save_ledger(ledger, tmp_path / ".living" / "claims.json", tmp_path)

    ev = cl.evaluate_ledger(ledger, tmp_path)
    assert ev.claims["C1"].effective_state == "standing"
    assert any(r.startswith("missing:unreadable:b/B.md") for r in ev.claims["C2"].reasons)
    assert cl.main(["gate-crystallize", "C1", "--repo", str(tmp_path)]) == 0
    capsys.readouterr()
    assert cl.main(["plan-review", "--repo", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dirty_claims"] == ["C2"]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can read mode-000 files")
def test_unreadable_table_only_affects_its_claim(tmp_path: Path) -> None:
    _write(tmp_path / "rep.md", "## Conclusions\n\n<!-- claim:C1 -->\n### 1. A\nok\n\n<!-- claim:C2 -->\n### 2. B\nok\n")
    t = _write(tmp_path / "t.csv", "x\n1\n")
    ledger = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="a", report="rep.md"),
        cl.Claim(id="C2", title="b", report="rep.md", tables=["t.csv"]),
    ])
    snap = cl.evaluate_ledger(ledger, tmp_path).full_snapshot_hash
    rev = _write(tmp_path / ".living" / "outputs" / "reviews" / "R.md", _valid_review(snapshot=snap))
    cl.ingest_review(ledger, rev, tmp_path, clear_claims=["C1"])
    os.chmod(t, 0)
    try:
        ev = cl.evaluate_ledger(ledger, tmp_path)
        assert ev.claims["C1"].effective_state == "standing"
        assert any(r.startswith("missing:unreadable:t.csv") for r in ev.claims["C2"].reasons)
        assert cl.gate_crystallize(ledger, tmp_path, ["C1"])["eligible"] is True
    finally:
        os.chmod(t, 0o644)


def test_plan_review_and_json_ingest_say_dry_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _one_claim_repo(tmp_path)
    assert cl.main(["plan-review", "--repo", str(repo)]) == 0
    assert "dry-run" in capsys.readouterr().out
    assert cl.main(["plan-review", "--repo", str(repo), "--json"]) == 0
    captured = capsys.readouterr()
    json.loads(captured.out)  # stdout stays valid JSON
    assert "dry-run" in captured.err
    snap = cl.evaluate_ledger(cl.load_ledger(repo / ".living" / "claims.json", repo), repo).full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "R.md", _valid_review(snapshot=snap))
    assert cl.main(["ingest-review", str(rev), "--repo", str(repo), "--json"]) == 0
    captured = capsys.readouterr()
    json.loads(captured.out)
    assert "dry-run" in captured.err


@pytest.mark.parametrize("name", [
    "Anthropic Claude", "Claude (for the PI)", "Claude for Dr. Rivera", "o3", "OpenAI o3", "o4-mini",
    "Grok", "Cursor", "Devin", "DeepSeek", "Qwen", "Jules", "Llama 3", "Mistral", "Gemini [agent]",
])
def test_human_signer_rejects_more_automated_names(name: str) -> None:
    with pytest.raises(cl.ClaimLedgerError):
        cl.validate_human_signer(name)


@pytest.mark.parametrize("name", ["Devin Smith", "Jules Martin", "Claude Bernard (PI)", "Dr. Rivera (for the PI)"])
def test_human_signer_accepts_names_sharing_model_tokens(name: str) -> None:
    assert cl.validate_human_signer(name) == name


# ---------------------------------------------------------------------------
# Kernel hardening: epistemic-Major :hygiene waiver, --full header checks,
# depends_on.checks proof obligations, and AST + lineage missing-edge floor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "category",
    [
        "Empirical claims & results",
        "Statistics & causal inference",
        "Data pipeline & leakage",
        "Bioinformatics",
        "LLM coding antipatterns",
    ],
)
def test_epistemic_major_hygiene_requires_human_waiver_and_rechecks_on_revision(
    tmp_path: Path, category: str
) -> None:
    repo = _one_claim_repo(tmp_path, scripts=["s.py"])
    ledger_path = repo / ".living" / "claims.json"
    snap = cl.evaluate_ledger(cl.load_ledger(ledger_path, repo), repo).full_snapshot_hash
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "R.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                f"### {category}\n#### Major\n"
                "##### F1. Epistemic defect\nDetails.\n"
            ),
            tally_overrides={category: (1, 0)},
        ),
    )
    before_bytes = ledger_path.read_bytes()

    # Unbound :hygiene and claim-bound :hygiene both fail closed via CLI without mutation.
    assert cl.main([
        "ingest-review", str(rev), "--repo", str(repo), "--bind", "F1=:hygiene", "--clear", "C1", "--write",
    ]) == 1
    assert ledger_path.read_bytes() == before_bytes
    assert cl.main([
        "ingest-review", str(rev), "--repo", str(repo), "--bind", "F1=C1:hygiene", "--clear", "C1", "--write",
    ]) == 1
    assert ledger_path.read_bytes() == before_bytes

    # Automated waiver signer is rejected.
    assert cl.main([
        "ingest-review", str(rev), "--repo", str(repo),
        "--bind", "F1=:hygiene", "--waive-hygiene-by", "claude", "--clear", "C1", "--write",
    ]) == 1
    assert ledger_path.read_bytes() == before_bytes

    # Explicit human waiver succeeds, records signer + hash, clears C1, and survives unchanged re-ingest.
    assert cl.main([
        "ingest-review", str(rev), "--repo", str(repo),
        "--bind", "F1=:hygiene", "--waive-hygiene-by", "Dr. Rivera", "--clear", "C1", "--write",
    ]) == 0
    ledger = cl.load_ledger(ledger_path, repo)
    assert len(ledger.hygiene_todos) == 1
    assert ledger.hygiene_todos[0]["waived_by"] == "Dr. Rivera"
    assert ledger.hygiene_todos[0]["waived_finding_hash"] == ledger.hygiene_todos[0]["finding_hash"]
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].effective_state == "standing"

    # Unchanged re-ingest keeps the waiver without repeating --waive-hygiene-by.
    again = cl.ingest_review(ledger, rev, repo)
    assert again["unmapped_majors"] == []

    # Revising F1 invalidates the prior waiver so it re-enters unmapped_majors and blocks clearing.
    rev.write_text(rev.read_text(encoding="utf-8").replace("Epistemic defect", "Different defect"), encoding="utf-8")
    rev_res = cl.ingest_review(ledger, rev, repo, clear_claims=["C1"])
    assert [u["id"] for u in rev_res["unmapped_majors"]] == ["F1"]
    assert rev_res["cleared_claims"] == []


def test_inline_blocking_no_cannot_downgrade_epistemic_major_while_mechanical_and_minor_stay_allowed(
    tmp_path: Path,
) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "r_inline.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Tagged epistemic major trying Blocking: no\n"
                "**Claims:** C1\n"
                "**Blocking:** no\nDetails.\n\n"
                "##### F2. Untagged epistemic major trying Blocking: no\n"
                "**Blocking:** no\nDetails.\n\n"
                "#### Minor\n"
                "##### F3. Epistemic minor with Blocking: no\n"
                "**Blocking:** no\nDetails.\n\n"
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F4. Docs major routed to hygiene\n"
                "**Blocking:** no\nDetails.\n\n"
                "### Code quality\n"
                "#### Major\n"
                "##### F5. Code quality major routed via bind\n"
                "Details.\n"
            ),
            tally_overrides={
                "Statistics & causal inference": (2, 1),
                "Documentation & schema fidelity": (1, 0),
                "Code quality": (1, 0),
            },
        ),
    )

    res = cl.ingest_review(
        ledger,
        rev,
        repo,
        bindings=cl.parse_bind_specs(["F5=:hygiene"]),
        clear_claims=["C1", "C2"],
    )
    # F1 ignored **Blocking:** no and attached to C1 as epistemic; F2 stayed unmapped Major.
    assert ledger.get_claim("C1").findings[0].id == "F1"
    assert ledger.get_claim("C1").findings[0].kind == "epistemic"
    assert [u["id"] for u in res["unmapped_majors"]] == ["F2"]
    # F3 (Minor), F4 (Docs Major), and F5 (Code quality Major) went to hygiene_todos without human waiver.
    assert {h["id"] for h in ledger.hygiene_todos} == {"F3", "F4", "F5"}
    assert res["cleared_claims"] == []

    # Claim-bound :hygiene on epistemic Major WITH human waiver succeeds and allows C1 to clear.
    res_waived = cl.ingest_review(
        ledger,
        rev,
        repo,
        bindings=cl.parse_bind_specs(["F1=C1:hygiene", "F2=:hygiene", "F5=:hygiene"]),
        clear_claims=["C1"],
        hygiene_waived_by="Dr. Rivera",
    )
    assert res_waived["cleared_claims"] == ["C1"]
    assert ledger.get_claim("C1").findings[0].kind == "hygiene"
    assert ledger.get_claim("C1").findings[0].waived_by == "Dr. Rivera"

    # Revising F1 in place clears its claim-bound waiver and flips C1 open!
    rev.write_text(
        rev.read_text(encoding="utf-8").replace(
            "Tagged epistemic major trying Blocking: no", "Revised epistemic major"
        ),
        encoding="utf-8",
    )
    cl.ingest_review(ledger, rev, repo)
    ev_rev = cl.evaluate_ledger(ledger, repo)
    assert ev_rev.claims["C1"].effective_state == "open"
    assert any("unwaived_epistemic_hygiene:F1" in r for r in ev_rev.claims["C1"].reasons)


def test_hand_edited_unwaived_epistemic_hygiene_major_is_blocked_while_resolved_history_passes(
    tmp_path: Path,
) -> None:
    repo = _one_claim_repo(tmp_path)
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    assert cl.ingest_review(ledger, rev, repo, clear_claims=["C1"])["cleared_claims"] == ["C1"]

    # Historical resolved epistemic Major hygiene item stays non-blocking (backwards-compatible).
    ledger.hygiene_todos.append({
        "id": "F7",
        "severity": "major",
        "category": "Statistics & causal inference",
        "summary": "Historical resolved finding",
        "review_report": ".living/outputs/reviews/old.md",
        "status": "resolved",
        "finding_hash": "sha256:" + "a" * 64,
    })
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].effective_state == "standing"
    assert cl.gate_crystallize(ledger, repo, ["C1"])["eligible"] is True

    # Hand-edited OPEN unwaived (or agent-waived) epistemic Major in hygiene_todos blocks check & gate.
    ledger.hygiene_todos.append({
        "id": "F8",
        "severity": "major",
        "category": "LLM coding antipatterns",
        "summary": "Smuggled open major",
        "review_report": ".living/outputs/reviews/r1.md",
        "status": "open",
        "finding_hash": "sha256:" + "b" * 64,
        "waived_by": "claude",
        "waived_finding_hash": "sha256:" + "b" * 64,
    })
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    assert cl.main(["check", "--repo", str(repo)]) == 1
    gate = cl.gate_crystallize(ledger, repo, ["C1"])
    assert gate["eligible"] is False
    assert any("unwaived_epistemic_hygiene" in r for r in gate["blocked"][0]["reasons"])

    # Hand-edited OPEN unwaived epistemic Major on claim.findings flips the claim open.
    ledger.hygiene_todos.pop()
    ledger.get_claim("C1").findings.append(
        cl.FindingLink(
            id="F9",
            summary="Smuggled claim hygiene major",
            severity="major",
            kind="hygiene",
            status="open",
            category="Data pipeline & leakage",
            finding_hash="sha256:" + "c" * 64,
        )
    )
    ev = cl.evaluate_ledger(ledger, repo)
    assert ev.claims["C1"].effective_state == "open"
    assert any("unwaived_epistemic_hygiene:F9" in r for r in ev.claims["C1"].reasons)


def test_full_review_flag_validates_scope_and_subagents_header(tmp_path: Path) -> None:
    repo = _one_claim_repo(tmp_path, scripts=["s.py"])
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash

    # 1. Scoped review (focus/cleared in **Scope**:) clears dirty claim C1 but refuses --full.
    rev_scoped = _write(
        repo / ".living" / "outputs" / "reviews" / "r_scoped.md",
        _valid_review(
            title="# Scoped Review",
            snapshot=snap,
            scope="Working tree; focus: C1; cleared: none",
            subagents_run="7 specialists in 5 sub-agents",
        ),
    )
    res_scoped = cl.ingest_review(ledger, rev_scoped, repo, clear_claims=["C1"], is_full_review=True)
    assert res_scoped["cleared_claims"] == ["C1"]
    assert res_scoped["full_review_recorded"] is False
    assert res_scoped["full_review_skipped"] and "incomplete_full_review" in res_scoped["full_review_skipped"]
    assert cl.plan_review(ledger, repo)["full_pass_due"] is True

    # 2. Targeted 2-agent verification re-review (even mentioning "7 specialists" in prose) refuses --full.
    rev_two = _write(
        repo / ".living" / "outputs" / "reviews" / "r_two.md",
        _valid_review(
            title="# Verification Re-review",
            snapshot=snap,
            scope="Independent post-remediation verification audit of C1",
            subagents_run="2 independent read-only adversarial verification re-reviewers (covering 7 specialists' prior findings)",
        ),
    )
    res_two = cl.ingest_review(ledger, rev_two, repo, clear_claims=["C1"], is_full_review=True)
    assert res_two["full_review_recorded"] is False
    assert res_two["full_review_skipped"] and "incomplete_full_review" in res_two["full_review_skipped"]

    # 2b. Non-zero skipped specialists count refuses --full.
    rev_skipped = _write(
        repo / ".living" / "outputs" / "reviews" / "r_skipped.md",
        _valid_review(
            title="# Skipped Specialists",
            snapshot=snap,
            scope="Whole analysis directory",
            subagents_run="7 specialists in 5 sub-agents (2 skipped due to budget)",
        ),
    )
    res_sk = cl.ingest_review(ledger, rev_skipped, repo, clear_claims=["C1"], is_full_review=True)
    assert res_sk["full_review_recorded"] is False
    assert res_sk["full_review_skipped"] and "incomplete_full_review" in res_sk["full_review_skipped"]

    # 3. Scoped in-line review refuses --full.
    rev_inline_scoped = _write(
        repo / ".living" / "outputs" / "reviews" / "r_inline_scoped.md",
        _valid_review(
            title="# Scoped In-line",
            snapshot=snap,
            scope="Analysis directory",
            subagents_run="7 specialists in-line (scoped review; results-and-claims run first)",
        ),
    )
    res_is = cl.ingest_review(ledger, rev_inline_scoped, repo, clear_claims=["C1"], is_full_review=True)
    assert res_is["full_review_recorded"] is False
    assert res_is["full_review_skipped"] and "incomplete_full_review" in res_is["full_review_skipped"]

    # 4. Missing **Sub-agents run**: header (or only inside a code fence) refuses --full.
    rev_no_hdr = _write(
        repo / ".living" / "outputs" / "reviews" / "r_nohdr.md",
        _valid_review(
            title="# Missing Header",
            snapshot=snap,
            scope="Whole analysis directory\n```markdown\n**Sub-agents run**: 7 specialists in 5 sub-agents\n```",
            subagents_run="",
        ),
    )
    res_nh = cl.ingest_review(ledger, rev_no_hdr, repo, clear_claims=["C1"], is_full_review=True)
    assert res_nh["full_review_recorded"] is False
    assert res_nh["full_review_skipped"] and "incomplete_full_review" in res_nh["full_review_skipped"]

    # 5. 6 specialists on a 7-category empirical report refuses --full; 7 specialists succeeds.
    rev_six_emp = _write(
        repo / ".living" / "outputs" / "reviews" / "r_six_emp.md",
        _valid_review(
            title="# Partial Empirical",
            snapshot=snap,
            include_7th=True,
            scope="Whole analysis directory",
            subagents_run="6 specialists in 4 sub-agents",
        ),
    )
    res_6e = cl.ingest_review(ledger, rev_six_emp, repo, clear_claims=["C1"], is_full_review=True)
    assert res_6e["full_review_recorded"] is False

    rev_full = _write(
        repo / ".living" / "outputs" / "reviews" / "r_full.md",
        _valid_review(
            title="# Full Review",
            snapshot=snap,
            include_7th=True,
            scope="Whole analysis directory `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents (0 skipped)",
        ),
    )
    res_full = cl.ingest_review(ledger, rev_full, repo, clear_claims=["C1"], is_full_review=True)
    assert res_full["full_review_recorded"] is True
    assert res_full["full_review_skipped"] is None
    assert cl.plan_review(ledger, repo)["full_pass_due"] is False

    # 6. Pure-software 6-category report with 6 specialists qualifies for --full.
    _write(repo / "s.py", "print('v2')\n")
    snap2 = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev_sw = _write(
        repo / ".living" / "outputs" / "reviews" / "r_sw.md",
        _valid_review(
            title="# Software Full Review",
            snapshot=snap2,
            include_7th=False,
            scope="Whole repository (pure software)",
            subagents_run="6 specialists in 4 sub-agents",
        ),
    )
    res_sw = cl.ingest_review(ledger, rev_sw, repo, clear_claims=["C1"], is_full_review=True)
    assert res_sw["full_review_recorded"] is True


def test_depends_on_checks_backwards_compat_invalidation_mtime_and_safety(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")

    # 1. Backwards compatibility: empty checks produces identical hashes and omits "checks" key.
    ev_before = cl.evaluate_ledger(ledger, repo)
    assert "checks" not in ledger.get_claim("C1").to_dict()["depends_on"]
    raw = ledger.to_dict()
    raw["claims"][0]["depends_on"]["checks"] = []
    loaded_empty = cl.ClaimLedger.from_dict(raw)
    ev_empty = cl.evaluate_ledger(loaded_empty, repo)
    assert ev_empty.claims["C1"].evidence_hash == ev_before.claims["C1"].evidence_hash
    assert ev_empty.claims["C1"].current_hash == ev_before.claims["C1"].current_hash
    assert ev_empty.full_snapshot_hash == ev_before.full_snapshot_hash

    # Schema validation rejects non-list checks.
    with pytest.raises(cl.ClaimLedgerError, match="depends_on.checks"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "claims": [{"id": "C1", "title": "Bad", "depends_on": {"checks": "tests/t.py"}}],
        })

    # 2. Attach executable check to C1, clear C1 -> C2, then edit check -> invalidates C1 & C2!
    chk = _write(repo / "tests" / "test_cov_invariant.py", "def test_cov():\n    assert 24 <= 25\n")
    ledger.get_claim("C1").checks = ["tests/test_cov_invariant.py"]
    assert ledger.get_claim("C1").to_dict()["depends_on"]["checks"] == ["tests/test_cov_invariant.py"]
    ev_with_chk = cl.evaluate_ledger(ledger, repo)
    assert ev_with_chk.claims["C1"].evidence_hash != ev_before.claims["C1"].evidence_hash

    snap = ev_with_chk.full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    res = cl.ingest_review(ledger, rev, repo, clear_claims=["C1", "C2"], is_full_review=True)
    assert res["cleared_claims"] == ["C1", "C2"]
    assert res["full_review_recorded"] is True

    # Editing check file invalidates C1 and transitively invalidates C2.
    chk.write_text("def test_cov():\n    assert 24 <= 30\n", encoding="utf-8")
    ev_edited = cl.evaluate_ledger(ledger, repo)
    assert ev_edited.claims["C1"].effective_state == "open"
    assert "hash_changed_since_review" in ev_edited.claims["C1"].reasons
    assert ev_edited.claims["C2"].effective_state == "open"
    assert "upstream_open:C1" in ev_edited.claims["C2"].reasons

    # Mtime freshness on check file blocks re-clearing C2 and --full with an older review.
    rev_st = rev.stat()
    os.utime(chk, ns=(rev_st.st_atime_ns, rev_st.st_mtime_ns + 5_000_000_000))
    res_stale = cl.ingest_review(ledger, rev, repo, clear_claims=["C2"], is_full_review=True)
    assert res_stale["cleared_claims"] == []
    assert any("stale_review" in s["reason"] for s in res_stale["clear_skipped"])
    assert res_stale["full_review_recorded"] is False

    # Deleting check file records missing:check:...
    chk.unlink()
    ev_missing = cl.evaluate_ledger(ledger, repo)
    assert "missing:check:tests/test_cov_invariant.py" in ev_missing.claims["C1"].reasons

    # Symlinked check file only blocks the claim using it; escaping path raises ClaimLedgerError.
    outside = _write(tmp_path / "outside_check.py", "assert True\n")
    (repo / "tests" / "sym_check.py").symlink_to(outside)
    l_sym = cl.ClaimLedger(claims=[
        cl.Claim(id="C1", title="Sym check", checks=["tests/sym_check.py"]),
        cl.Claim(id="C2", title="Clean"),
    ])
    ev_sym = cl.evaluate_ledger(l_sym, repo)
    assert any(r.startswith("missing:unsafe_path:") for r in ev_sym.claims["C1"].reasons)
    assert not any("unsafe_path" in r for r in ev_sym.claims["C2"].reasons)
    with pytest.raises(cl.ClaimLedgerError, match="escapes|\\.\\."):
        cl.evaluate_ledger(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="Esc", checks=["../outside_check.py"])]), repo)


def test_python_local_import_missing_edge_warning_floor(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write(repo / "analysis" / "demo" / "REPORT.md", "## Conclusions\n\n<!-- claim:C1 -->\n### 1. First\nBody.\n\n<!-- claim:C2 -->\n### 2. Second\nBody.\n")
    _write(repo / "analysis" / "demo" / "shared_helpers.py", "def helper():\n    return 1\n")
    _write(repo / "analysis" / "demo" / "00_base.py", "BASE = 42\n")
    _write(repo / "analysis" / "demo" / "type_only.py", "class T: pass\n")
    _write(repo / "analysis" / "demo" / "fake_dyn.py", "X = 1\n")
    _write(repo / "analysis" / "pkg" / "__init__.py", "")
    _write(repo / "analysis" / "pkg" / "sub.py", "VAL = 2\n")
    _write(repo / "analysis" / "pkg2" / "__init__.py", "def real_fn():\n    return 7\n")
    _write(repo / "analysis" / "pkg2" / "leaf.py", "LEAF = 9\n")
    _write(repo / "analysis" / "demo" / "01_first.py", (
        "from __future__ import annotations\n"
        "import importlib\n"
        "import json\n"
        "import os\n"
        "from typing import TYPE_CHECKING\n"
        "import numpy as np\n"
        "if TYPE_CHECKING:\n"
        "    import type_only\n"
        "from shared_helpers import helper\n"
        "from analysis.pkg import sub\n"
        "from analysis.pkg2 import leaf, real_fn\n"
        "base = importlib.import_module('00_base')\n"
        "def custom_import_module(name):\n"
        "    return name\n"
        "custom_import_module('fake_dyn')\n"
    ))
    _write(repo / "analysis" / "demo" / "02_second.py", (
        "from . import shared_helpers\n"
        "import importlib\n"
        "first = importlib.import_module('01_first')\n"
    ))
    # Symlinked local module must never be followed or crash evaluation.
    outside_mod = _write(tmp_path / "outside_mod.py", "SECRET = 1\n")
    (repo / "analysis" / "demo" / "linked_mod.py").symlink_to(outside_mod)
    _write(repo / "analysis" / "demo" / "03_bad_syntax.py", "import linked_mod\ndef broken(:\n")

    ledger = cl.ClaimLedger(
        analysis="demo",
        claims=[
            cl.Claim(
                id="C1",
                title="First",
                report="analysis/demo/REPORT.md",
                scripts=["analysis/demo/01_first.py", "analysis/demo/03_bad_syntax.py"],
            ),
            cl.Claim(
                id="C2",
                title="Second",
                report="analysis/demo/REPORT.md",
                depends_on_claims=["C1"],
                scripts=["analysis/demo/02_second.py"],
            ),
        ],
    )
    (repo / ".living").mkdir(parents=True)
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    assert cl.ingest_review(ledger, rev, repo, clear_claims=["C1", "C2"], is_full_review=True)["cleared_claims"] == ["C1", "C2"]
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)

    ev = cl.evaluate_ledger(ledger, repo)
    # Non-blocking: claims remain standing and check exits 0 despite missing-edge warnings.
    assert ev.claims["C1"].effective_state == "standing"
    assert ev.claims["C2"].effective_state == "standing"
    assert cl.main(["check", "--repo", str(repo)]) == 0

    c1_targets = {w["target"] for w in ev.dependency_warnings if w["claim_id"] == "C1"}
    assert c1_targets == {
        "analysis/demo/shared_helpers.py",
        "analysis/pkg/sub.py",
        "analysis/pkg2/leaf.py",
        "analysis/pkg2/__init__.py",
        "analysis/demo/00_base.py",
    }
    # C2 depends on C1 (which covers 01_first.py), so C2 only warns on shared_helpers.py, NOT 01_first.py!
    c2_targets = {w["target"] for w in ev.dependency_warnings if w["claim_id"] == "C2"}
    assert c2_targets == {"analysis/demo/shared_helpers.py"}

    # Once shared_helpers.py is added to C1, BOTH C1 and downstream C2 stop warning about it!
    ledger.get_claim("C1").scripts.append("analysis/demo/shared_helpers.py")
    ev2 = cl.evaluate_ledger(ledger, repo)
    assert all(w["target"] != "analysis/demo/shared_helpers.py" for w in ev2.dependency_warnings)

    # plan-review and gate-crystallize both expose dependency_warnings without blocking standing claims.
    ledger.get_claim("C1").scripts.remove("analysis/demo/shared_helpers.py")
    plan = cl.plan_review(ledger, repo)
    assert any(w["target"] == "analysis/demo/shared_helpers.py" for w in plan["dependency_warnings"])
    gate = cl.gate_crystallize(ledger, repo, ["C1"])
    assert gate["eligible"] is True
    assert any(w["target"] == "analysis/demo/shared_helpers.py" for w in gate["dependency_warnings"])


def test_observed_lineage_missing_edges_and_gap_warnings(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    _write(repo / "analysis" / "demo" / "hidden_gen.py", "print('gen')\n")
    _write(repo / "data" / "processed" / "undeclared_in.csv", "a\n1\n")
    _write(repo / ".living" / "notes.csv", "ignored\n")

    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(repo / ".living" / "outputs" / "reviews" / "r1.md", _valid_review(snapshot=snap))
    assert cl.ingest_review(ledger, rev, repo, clear_claims=["C1", "C2", "C3"], is_full_review=True)["cleared_claims"] == [
        "C1", "C2", "C3"
    ]

    # Seed an observed lineage manifest from another clone root (like a committed manifest).
    other_root = "/remote/clone/demo"
    lineage_dir = repo / ".living" / "log" / "data-lineage"
    _write(
        lineage_dir / "2026-12-08-001.json",
        json.dumps({
            "schema": "mycelium.data_lineage.manifest.v2",
            "session_id": "2026-12-08-001",
            "repo_root": other_root,
            "actions": [
                {
                    "script": f"{other_root}/analysis/demo/hidden_gen.py",
                    "bash_exit": 0,
                    "tool_outcome": "success",
                    "inputs": [],
                    "outputs": [{
                        "path": f"{other_root}/analysis/demo/out_cov.csv",
                        "rel_path": "analysis/demo/out_cov.csv",
                        "observed_change": "modified",
                    }],
                    "observation_status": "no-known-overlap",
                },
                {
                    # Failed run whose output stayed unchanged must NOT be flagged as a producer.
                    "script": f"{other_root}/analysis/demo/03_reg.py",
                    "bash_exit": 1,
                    "tool_outcome": "failure",
                    "inputs": [],
                    "outputs": [{
                        "path": f"{other_root}/analysis/demo/out_cov.csv",
                        "rel_path": "analysis/demo/out_cov.csv",
                        "observed_change": "unchanged",
                    }],
                    "observation_status": "no-known-overlap",
                },
                {
                    "script": f"{other_root}/analysis/demo/01_cov.py",
                    "bash_exit": 0,
                    "tool_outcome": "success",
                    "inputs": [
                        {
                            "path": f"{other_root}/data/processed/undeclared_in.csv",
                            "rel_path": "data/processed/undeclared_in.csv",
                        },
                        {
                            "path": f"{other_root}/.living/notes.csv",
                            "rel_path": ".living/notes.csv",
                        },
                    ],
                    "outputs": [],
                    "observation_status": "unavailable",
                },
            ],
            "skipped": [
                {"skip_id": "s1", "skip_reason": "script-unreadable"},
            ],
            "summary": {
                "skipped_count": 1,
                "observations_missing": ["claude:call-9"],
                "unresolved_calls": [],
            },
        }),
    )
    # Malformed and symlinked manifests must degrade to lineage_warnings without crashing.
    _write(lineage_dir / "2026-12-08-002.json", "{not-json")
    outside_manifest = _write(tmp_path / "outside_manifest.json", "{}")
    (lineage_dir / "2026-12-08-003.json").symlink_to(outside_manifest)

    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    ev = cl.evaluate_ledger(ledger, repo)
    assert ev.claims["C1"].effective_state == "standing"
    assert cl.main(["check", "--repo", str(repo)]) == 0

    dep_pairs = {(w["claim_id"], w["kind"], w["target"]) for w in ev.dependency_warnings}
    assert ("C1", "lineage_undeclared_producer", "analysis/demo/hidden_gen.py") in dep_pairs
    assert ("C1", "lineage_undeclared_input", "data/processed/undeclared_in.csv") in dep_pairs
    # Failed run and .living/ control-plane input must NOT trigger dependency warnings.
    assert ("C1", "lineage_undeclared_producer", "analysis/demo/03_reg.py") not in dep_pairs
    assert all(w["target"] != ".living/notes.csv" for w in ev.dependency_warnings)

    # Lineage gaps surfaced cleanly across valid gap manifest, malformed manifest, and symlinked manifest.
    manifests_warned = {w["manifest"] for w in ev.lineage_warnings}
    assert ".living/log/data-lineage/2026-12-08-001.json" in manifests_warned
    assert ".living/log/data-lineage/2026-12-08-002.json" in manifests_warned
    assert ".living/log/data-lineage/2026-12-08-003.json" in manifests_warned
    gap_001 = next(w for w in ev.lineage_warnings if w["manifest"].endswith("2026-12-08-001.json"))
    assert gap_001["skipped_count"] == 1
    assert gap_001["unavailable_observations"] == 1
    assert gap_001["observations_missing"] == 1

    gate = cl.gate_crystallize(ledger, repo, ["C1"])
    assert gate["eligible"] is True
    assert gate["lineage_warnings"] == ev.lineage_warnings
    assert any(w["target"] == "analysis/demo/hidden_gen.py" for w in gate["dependency_warnings"])

    # Symlinked .living/log ancestor fails safe to unsafe_lineage_dir without following it.
    ext_log = tmp_path / "ext_log"
    _write(ext_log / "data-lineage" / "evil.json", "{}")
    repo2 = tmp_path / "repo_symlog"
    (repo2 / ".living").mkdir(parents=True)
    (repo2 / ".living" / "log").symlink_to(ext_log, target_is_directory=True)
    ev_symlog = cl.evaluate_ledger(cl.ClaimLedger(claims=[cl.Claim(id="C1", title="T")]), repo2)
    assert any(w.get("kind") == "unsafe_lineage_dir" for w in ev_symlog.lineage_warnings)


def test_observed_lineage_groups_multi_file_undeclared_inputs_per_directory(tmp_path: Path):
    """Observed lineage scanner collapses >=3 undeclared sibling inputs per (claim, script, dir)."""
    repo = tmp_path / "repo_lin_group"
    (repo / ".living" / "log" / "data-lineage").mkdir(parents=True)
    _write(repo / "scripts" / "run.py", "print('ok')\n")
    _write(repo / "outputs" / "res.csv", "x\n1\n")

    cohort_files = []
    for i in range(1, 5):
        rel = f"data/raw/cohort/sample_{i}.gz"
        _write(repo / rel, f"v{i}\n")
        cohort_files.append({"path": str(repo / rel), "rel_path": rel})
    meta_files = []
    for name in ("a.tsv", "b.tsv"):
        rel = f"data/meta/{name}"
        _write(repo / rel, "m\n")
        meta_files.append({"path": str(repo / rel), "rel_path": rel})
    root_files = []
    for i in range(1, 4):
        rel = f"root_{i}.csv"
        _write(repo / rel, "r\n")
        root_files.append({"path": str(repo / rel), "rel_path": rel})

    manifest = json.dumps({
        "repo_root": str(repo),
        "actions": [{
            "script": "scripts/run.py",
            "bash_exit": 0,
            "inputs": cohort_files + meta_files + root_files,
            "outputs": [{"path": str(repo / "outputs/res.csv"), "rel_path": "outputs/res.csv"}],
        }],
    })
    # Write the same reads across two manifests to ensure dedup occurs before grouping/counting.
    _write(repo / ".living" / "log" / "data-lineage" / "2026-12-08-001.json", manifest)
    _write(repo / ".living" / "log" / "data-lineage" / "2026-12-08-002.json", manifest)

    ledger = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Observed cohort", scripts=["scripts/run.py"], tables=["outputs/res.csv"])]
    )
    ev = cl.evaluate_ledger(ledger, repo)
    in_warns = [w for w in ev.dependency_warnings if w["kind"] == "lineage_undeclared_input"]
    grouped = [w for w in in_warns if w.get("grouped")]
    individual = [w for w in in_warns if not w.get("grouped")]

    assert len(grouped) == 1
    g = grouped[0]
    assert g["target"] == "data/raw/cohort/"
    assert g["directory"] == "data/raw/cohort"
    assert g["count"] == 4
    assert g["sample_paths"] == [
        "data/raw/cohort/sample_1.gz",
        "data/raw/cohort/sample_2.gz",
        "data/raw/cohort/sample_3.gz",
    ]
    assert "4 possible input files under data/raw/cohort/" in g["message"]
    assert "..." in g["message"]

    assert {w["target"] for w in individual} == {
        "data/meta/a.tsv",
        "data/meta/b.tsv",
        "root_1.csv",
        "root_2.csv",
        "root_3.csv",
    }

    # Multi-manifest group: 1 input per manifest across 3 manifests preserves all source manifests.
    repo2 = tmp_path / "repo_lin_multi_manifest"
    (repo2 / ".living" / "log" / "data-lineage").mkdir(parents=True)
    _write(repo2 / "scripts" / "run.py", "print('ok')\n")
    _write(repo2 / "outputs" / "res.csv", "x\n1\n")
    for idx in (1, 2, 3):
        rel = f"data/raw/split/s{idx}.gz"
        _write(repo2 / rel, f"v{idx}\n")
        m_doc = json.dumps({
            "repo_root": str(repo2),
            "actions": [{
                "script": "scripts/run.py",
                "bash_exit": 0,
                "inputs": [{"path": str(repo2 / rel), "rel_path": rel}],
                "outputs": [{"path": str(repo2 / "outputs/res.csv"), "rel_path": "outputs/res.csv"}],
            }],
        })
        _write(repo2 / ".living" / "log" / "data-lineage" / f"2026-12-08-00{idx}.json", m_doc)

    ledger2 = cl.ClaimLedger(
        claims=[cl.Claim(id="C1", title="Multi-manifest", scripts=["scripts/run.py"], tables=["outputs/res.csv"])]
    )
    ev2 = cl.evaluate_ledger(ledger2, repo2)
    split_warns = [w for w in ev2.dependency_warnings if w["kind"] == "lineage_undeclared_input"]
    assert len(split_warns) == 1
    sw = split_warns[0]
    assert sw["grouped"] is True
    assert sw["count"] == 3
    assert "3 manifests" in sw["message"]
    assert sw["manifests"] == [
        ".living/log/data-lineage/2026-12-08-001.json",
        ".living/log/data-lineage/2026-12-08-002.json",
        ".living/log/data-lineage/2026-12-08-003.json",
    ]
    assert sw["sample_sources"] == [
        {"path": "data/raw/split/s1.gz", "manifest": ".living/log/data-lineage/2026-12-08-001.json"},
        {"path": "data/raw/split/s2.gz", "manifest": ".living/log/data-lineage/2026-12-08-002.json"},
        {"path": "data/raw/split/s3.gz", "manifest": ".living/log/data-lineage/2026-12-08-003.json"},
    ]


# ---------------------------------------------------------------------------
# Regression tests for PR #217 Codex CLI review (1 P1 + 9 P2)
# ---------------------------------------------------------------------------


def test_codex_waiver_scoping_digest_binding_and_targetless_reingest_preservation(
    tmp_path: Path,
) -> None:
    repo = _one_claim_repo(tmp_path, scripts=["s.py"])
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash

    # [P1] --waive-hygiene-by must apply ONLY to explicitly --bind-selected findings,
    # never implicitly to another Major finding carrying inline **Blocking:** no!
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "r_scope.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                "### Statistics & causal inference\n#### Major\n"
                "##### F1. Explicitly waived major\nDetails.\n\n"
                "##### F2. Unselected inline major trying Blocking: no\n"
                "**Claims:** C1\n"
                "**Blocking:** no\nDetails.\n"
            ),
            tally_overrides={"Statistics & causal inference": (2, 0)},
        ),
    )
    res = cl.ingest_review(
        ledger,
        rev,
        repo,
        bindings=cl.parse_bind_specs(["F1=:hygiene"]),
        clear_claims=["C1"],
        hygiene_waived_by="Dr. Rivera",
    )
    assert [h["id"] for h in ledger.hygiene_todos] == ["F1"]
    assert ledger.hygiene_todos[0]["waived_by"] == "Dr. Rivera"
    # F2 must NOT receive Dr. Rivera's waiver; it stays epistemic and blocks C1!
    assert len(ledger.get_claim("C1").findings) == 1
    assert ledger.get_claim("C1").findings[0].id == "F2"
    assert ledger.get_claim("C1").findings[0].kind == "epistemic"
    assert ledger.get_claim("C1").findings[0].waived_by is None
    assert res["cleared_claims"] == []

    # [P2] Explicitly binding F2 (which has inline **Claims:** C1 and **Blocking:** no)
    # to targetless :hygiene with a human waiver must SURVIVE unchanged re-ingestion
    # without repeating --bind or --waive-hygiene-by!
    res2 = cl.ingest_review(
        ledger,
        rev,
        repo,
        bindings=cl.parse_bind_specs(["F2=:hygiene"]),
        clear_claims=["C1"],
        hygiene_waived_by="Dr. Rivera",
    )
    assert res2["cleared_claims"] == ["C1"]
    assert ledger.get_claim("C1").findings == []
    assert {h["id"] for h in ledger.hygiene_todos} == {"F1", "F2"}

    res_reingest = cl.ingest_review(ledger, rev, repo)
    assert ledger.get_claim("C1").findings == []
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].effective_state == "standing"
    assert res_reingest["unmapped_majors"] == []

    # Revising F2's wording expires the targetless explicit override and blocks C1 again!
    rev.write_text(
        rev.read_text(encoding="utf-8").replace(
            "Unselected inline major trying Blocking: no", "Changed defect wording"
        ),
        encoding="utf-8",
    )
    cl.ingest_review(ledger, rev, repo)
    assert len(ledger.get_claim("C1").findings) == 1
    assert ledger.get_claim("C1").findings[0].kind == "epistemic"
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].effective_state == "open"

    # [P2] Empty/missing finding_hash or waived_finding_hash must NEVER pass waiver validation.
    assert cl.has_valid_hygiene_waiver("Dr. Rivera", None, None) is False
    assert cl.has_valid_hygiene_waiver("Dr. Rivera", "", "") is False
    assert cl.has_valid_hygiene_waiver("Dr. Rivera", "sha256:abc", None) is False
    l_nodigest = cl.ClaimLedger(
        claims=[
            cl.Claim(
                id="C1",
                title="T",
                findings=[
                    cl.FindingLink(
                        id="F9",
                        summary="Digestless waiver",
                        severity="major",
                        kind="hygiene",
                        status="open",
                        category="Bioinformatics",
                        waived_by="Dr. Rivera",
                    )
                ],
            )
        ],
        hygiene_todos=[{
            "id": "F10",
            "severity": "major",
            "category": "Bioinformatics",
            "summary": "Digestless todo waiver",
            "review_report": ".living/outputs/reviews/r.md",
            "status": "open",
            "waived_by": "Dr. Rivera",
        }],
    )
    ev_nd = cl.evaluate_ledger(l_nodigest, repo)
    assert any("unwaived_epistemic_hygiene:F9" in r for r in ev_nd.claims["C1"].reasons)
    assert [u["id"] for u in ev_nd.unwaived_hygiene_majors] == ["F10"]


def test_codex_full_review_requires_scope_header_and_rejects_named_skips(tmp_path: Path) -> None:
    repo = _one_claim_repo(tmp_path, scripts=["s.py"])
    ledger = cl.load_ledger(repo / ".living" / "claims.json", repo)
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash

    # [P2] Missing **Scope**: header (even with valid specialist count) refuses --full, while still clearing C1.
    rev_noscope = _write(
        repo / ".living" / "outputs" / "reviews" / "r_noscope.md",
        _valid_review(
            title="# No Scope",
            snapshot=snap,
            scope="",
            subagents_run="7 specialists in 5 sub-agents",
        ),
    )
    res_ns = cl.ingest_review(ledger, rev_noscope, repo, clear_claims=["C1"], is_full_review=True)
    assert res_ns["cleared_claims"] == ["C1"]
    assert res_ns["full_review_recorded"] is False
    assert res_ns["full_review_skipped"] and "missing_scope_header" in res_ns["full_review_skipped"]

    # [P2] Named specialist skip (non-N/A reason) refuses --full; explicit "0 skipped" or "skipped: none" still passes.
    rev_named_skip = _write(
        repo / ".living" / "outputs" / "reviews" / "r_named_skip.md",
        _valid_review(
            title="# Named Skip",
            snapshot=snap,
            scope="Whole analysis directory",
            subagents_run="7 specialists in 5 sub-agents (stats-causal skipped: out of budget)",
        ),
    )
    res_skip = cl.ingest_review(ledger, rev_named_skip, repo, clear_claims=["C1"], is_full_review=True)
    assert res_skip["full_review_recorded"] is False
    assert res_skip["full_review_skipped"] and "specialists_skipped" in res_skip["full_review_skipped"]

    # Documented N/A bioinformatics self-skip ("no biology here") IS accepted for --full on non-biology analyses!
    rev_nobio = _write(
        repo / ".living" / "outputs" / "reviews" / "r_nobio.md",
        _valid_review(
            title="# Non-Biology Full Review",
            snapshot=snap,
            scope="Whole analysis directory",
            subagents_run="6 specialists in 4 sub-agents (bioinformatics self-skipped: no biology here)",
        ),
    )
    res_nobio = cl.ingest_review(ledger, rev_nobio, repo, clear_claims=["C1"], is_full_review=True)
    assert res_nobio["full_review_recorded"] is True

    rev_zero_skip = _write(
        repo / ".living" / "outputs" / "reviews" / "r_zero_skip.md",
        _valid_review(
            title="# Zero Skip",
            snapshot=snap,
            scope="Whole analysis directory",
            subagents_run="7 specialists in 5 sub-agents (skipped: none)",
        ),
    )
    res_ok = cl.ingest_review(ledger, rev_zero_skip, repo, clear_claims=["C1"], is_full_review=True)
    assert res_ok["full_review_recorded"] is True


def test_codex_ast_ancestor_init_and_lineage_hardening(tmp_path: Path) -> None:
    repo, ledger = _basic_repo(tmp_path)

    # [P2] Non-empty ancestor package __init__.py must be flagged when child is imported & declared.
    _write(repo / "pkg_active" / "__init__.py", "CALIBRATION = 42\n")
    _write(repo / "pkg_active" / "child.py", "def run(): return 1\n")
    _write(repo / "pkg_empty" / "__init__.py", '"""Empty marker."""\n')
    _write(repo / "pkg_empty" / "child.py", "def noop(): return 0\n")
    _write(
        repo / "analysis" / "demo" / "01_cov.py",
        "import pkg_active.child\nimport pkg_empty.child\n",
    )
    _write(repo / "tests" / "test_cov_check.py", "def test_ok(): assert True\n")
    _write(repo / "data" / "processed" / "golden.csv", "k,v\n1,2\n")
    _write(repo / "analysis" / "demo" / "make_table.py", "print('make')\n")
    _write(repo / "analysis" / "demo" / "summarize.py", "print('sum')\n")
    _write(repo / "analysis" / "demo" / "inferred_writer.py", "print('inf')\n")
    _write(repo / "analysis" / "demo" / "uncertain_writer.py", "print('unc')\n")

    ledger.get_claim("C1").scripts.extend(["pkg_active/child.py", "pkg_empty/child.py"])
    ledger.get_claim("C1").checks = ["tests/test_cov_check.py"]

    lineage_dir = repo / ".living" / "log" / "data-lineage"
    # [P2] Malformed collection shapes must NEVER crash with TypeError.
    _write(
        lineage_dir / "2026-12-08-bad1.json",
        json.dumps({"schema": "v2", "observations": 1, "actions": "not-a-list", "skipped": 7}),
    )
    _write(
        lineage_dir / "2026-12-08-bad2.json",
        json.dumps({
            "schema": "v2",
            "actions": [{"script": "analysis/demo/01_cov.py", "inputs": 123, "outputs": "bad"}],
            "observations": [{"observation_id": "c:1", "changes": {"created": 99}}],
        }),
    )
    # [P2] Positive write evidence, call-scoped multi-action observation, and checks inputs.
    _write(
        lineage_dir / "2026-12-08-good.json",
        json.dumps({
            "schema": "mycelium.data_lineage.manifest.v2",
            "session_id": "2026-12-08-good",
            "repo_root": str(repo),
            "actions": [
                # Shared multi-script call: make_table.py && summarize.py.
                # Only make_table.py lists out_cov.csv; summarize.py must NOT be blamed!
                {
                    "script": "analysis/demo/make_table.py",
                    "bash_exit": 0,
                    "tool_outcome": "success",
                    "observation_id": "claude:shared-1",
                    "observation_session": "s1",
                    "inputs": [],
                    "outputs": [{"rel_path": "analysis/demo/out_cov.csv", "observed_change": "modified"}],
                },
                {
                    "script": "analysis/demo/summarize.py",
                    "bash_exit": 0,
                    "tool_outcome": "success",
                    "observation_id": "claude:shared-1",
                    "observation_session": "s1",
                    "inputs": [],
                    "outputs": [],
                },
                # Ambiguous unknown-coverage observation must NOT be reported as observed write.
                {
                    "script": "analysis/demo/uncertain_writer.py",
                    "bash_exit": 0,
                    "tool_outcome": "success",
                    "inputs": [],
                    "outputs": [{"rel_path": "analysis/demo/out_cov.csv", "observed_change": "unknown-coverage"}],
                },
                # Unobserved v1-style inferred output must be labeled inferred, NOT observed!
                {
                    "script": "analysis/demo/inferred_writer.py",
                    "bash_exit": 0,
                    "inputs": [],
                    "outputs": [{"rel_path": "analysis/demo/out_cov.csv"}],
                },
                # Proof check reading undeclared golden fixture must warn on C1!
                {
                    "script": "tests/test_cov_check.py",
                    "bash_exit": 0,
                    "inputs": [{"rel_path": "data/processed/golden.csv"}],
                    "outputs": [],
                },
            ],
            "observations": [
                {
                    "observation_id": "claude:shared-1",
                    "host_session_id": "s1",
                    "status": "no-known-overlap",
                    "changes": {
                        "created": [],
                        "modified": [{"path": "analysis/demo/out_cov.csv"}],
                    },
                }
            ],
        }),
    )

    ev = cl.evaluate_ledger(ledger, repo)
    # 1. Non-empty pkg_active/__init__.py flagged; docstring-only pkg_empty/__init__.py not flagged.
    c1_imports = {w["target"] for w in ev.dependency_warnings if w["claim_id"] == "C1" and w["kind"] == "undeclared_local_import"}
    assert "pkg_active/__init__.py" in c1_imports
    assert "pkg_empty/__init__.py" not in c1_imports

    # 2. Malformed manifests reported in lineage_warnings without crashing.
    bad_manifests = {w["manifest"] for w in ev.lineage_warnings if w.get("kind") == "invalid_manifest"}
    assert ".living/log/data-lineage/2026-12-08-bad1.json" in bad_manifests
    assert ".living/log/data-lineage/2026-12-08-bad2.json" in bad_manifests

    # 3. Call-wide write in a multi-script call stays inferred (never observed) for make_table.py,
    #    never blames summarize.py; uncertain_writer ignored; inferred_writer labeled inferred.
    c1_deps = {(w["kind"], w["target"]) for w in ev.dependency_warnings if w["claim_id"] == "C1"}
    assert ("lineage_undeclared_producer", "analysis/demo/make_table.py") not in c1_deps
    assert ("lineage_inferred_producer", "analysis/demo/make_table.py") in c1_deps
    assert ("lineage_undeclared_producer", "analysis/demo/summarize.py") not in c1_deps
    assert ("lineage_inferred_producer", "analysis/demo/summarize.py") not in c1_deps
    assert ("lineage_undeclared_producer", "analysis/demo/uncertain_writer.py") not in c1_deps
    assert ("lineage_undeclared_producer", "analysis/demo/inferred_writer.py") not in c1_deps
    assert ("lineage_inferred_producer", "analysis/demo/inferred_writer.py") in c1_deps

    # 4. Undeclared golden fixture read by depends_on.checks file is caught!
    assert ("lineage_undeclared_input", "data/processed/golden.csv") in c1_deps


def test_codex_round2_full_scope_continuations_reclassification_waiver_types_and_lineage(
    tmp_path: Path,
) -> None:
    repo, ledger = _basic_repo(tmp_path)  # ledger.analysis == "demo"
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash

    # [P1] Commit range / PR / wrong-analysis scopes must NOT record --full for `analysis="demo"`.
    for slug, bad_scope in [
        ("commit", "Commit range abc123..def456"),
        ("pr", "PR #99"),
        ("other_analysis", "Whole analysis directory `analysis/unrelated_study`"),
    ]:
        r_bad = _write(
            repo / ".living" / "outputs" / "reviews" / f"r_{slug}.md",
            _valid_review(title=f"# {slug}", snapshot=snap, scope=bad_scope),
        )
        res = cl.ingest_review(ledger, r_bad, repo, clear_claims=["C1"], is_full_review=True)
        assert res["full_review_recorded"] is False, slug
        assert res["full_review_skipped"] and "incomplete_full_review" in res["full_review_skipped"]

    # [P2] Indented continuation lines under **Scope**: and **Sub-agents run**: are parsed.
    r_cont_scope = _write(
        repo / ".living" / "outputs" / "reviews" / "r_cont_scope.md",
        _valid_review(
            title="# Cont Scope",
            snapshot=snap,
            scope="Whole analysis directory `analysis/demo`\n  ; focus: C1; cleared: C2, C3",
        ),
    )
    assert cl.ingest_review(ledger, r_cont_scope, repo, is_full_review=True)["full_review_recorded"] is False

    r_cont_skip = _write(
        repo / ".living" / "outputs" / "reviews" / "r_cont_skip.md",
        _valid_review(
            title="# Cont Skip",
            snapshot=snap,
            scope="Whole analysis directory `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents\n  (stats-causal skipped: time limit)",
        ),
    )
    assert cl.ingest_review(ledger, r_cont_skip, repo, is_full_review=True)["full_review_recorded"] is False

    # Matching whole-analysis scope DOES record --full.
    r_good = _write(
        repo / ".living" / "outputs" / "reviews" / "r_good_full.md",
        _valid_review(title="# Full Demo", snapshot=snap, scope="Whole analysis directory `analysis/demo`"),
    )
    assert cl.ingest_review(ledger, r_good, repo, clear_claims=["C1"], is_full_review=True)["full_review_recorded"] is True

    # [P2] Reclassifying an open legacy epistemic Major in hygiene_todos to an untagged Minor retires the old blocker.
    r_reclass = _write(
        repo / ".living" / "outputs" / "reviews" / "r_reclass.md",
        _valid_review(
            title="# Reclass",
            snapshot=snap,
            findings_body="### Code quality\n#### Minor\n##### F1. Now just a minor note\nBody.\n",
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    ledger.hygiene_todos.append({
        "id": "F1",
        "severity": "major",
        "category": "Statistics & causal inference",
        "summary": "Old open unwaived major",
        "review_report": ".living/outputs/reviews/r_reclass.md",
        "status": "open",
        "finding_hash": "sha256:" + "0" * 64,
    })
    assert cl.evaluate_ledger(ledger, repo).unwaived_hygiene_majors
    res_rc = cl.ingest_review(ledger, r_reclass, repo, clear_claims=["C1"])
    assert ledger.hygiene_todos == []
    assert cl.evaluate_ledger(ledger, repo).unwaived_hygiene_majors == []
    assert res_rc["cleared_claims"] == ["C1"]

    # [P2] Non-string waived_by in FindingLink.from_dict is rejected on load.
    with pytest.raises(cl.ClaimLedgerError, match="waived_by"):
        cl.FindingLink.from_dict(
            {"id": "F1", "summary": "x", "waived_by": {"not": "a-string"}},
            "C1",
        )

    # [P2 + P3] Lineage hardening: NUL repo_root, overlap/background isolation, shell-only writes,
    # data_commands unavailable gap, inferred-input wording, and relative-import package __init__.py!
    _write(repo / "pkg_rel" / "__init__.py", "REL_CONST = 99\n")
    _write(repo / "pkg_rel" / "helper.py", "def h(): return 1\n")
    _write(repo / "pkg_rel" / "run.py", "from . import helper\n")
    _write(repo / "analysis" / "demo" / "overlap_w.py", "print('ov')\n")
    _write(repo / "analysis" / "demo" / "shell_only_s.py", "print('sh')\n")
    _write(repo / "data" / "processed" / "possible_in.csv", "a\n1\n")

    ledger.get_claim("C1").scripts.extend(["pkg_rel/run.py", "pkg_rel/helper.py"])
    lineage_dir = repo / ".living" / "log" / "data-lineage"
    # NUL byte in repo_root must produce invalid_manifest advisory, never ValueError.
    _write(
        lineage_dir / "2026-12-08-nul.json",
        json.dumps({
            "schema": "mycelium.data_lineage.manifest.v2",
            "repo_root": "/tmp/bad\x00root",
            "actions": [{"script": "/tmp/bad\x00root/analysis/demo/01_cov.py"}],
        }),
    )
    # Overlap call, shell-only write (no script output record), data_commands unavailable gap, inferred input.
    _write(
        lineage_dir / "2026-12-08-iso.json",
        json.dumps({
            "schema": "mycelium.data_lineage.manifest.v2",
            "session_id": "2026-12-08-iso",
            "repo_root": str(repo),
            "actions": [
                {
                    "script": "analysis/demo/overlap_w.py",
                    "bash_exit": 0,
                    "observation_id": "claude:ov1",
                    "observation_session": "s1",
                    "observation_status": "overlap",
                    "outputs": [{"rel_path": "analysis/demo/out_cov.csv", "observed_change": "modified"}],
                },
                {
                    "script": "analysis/demo/shell_only_s.py",
                    "bash_exit": 0,
                    "observation_id": "claude:sh1",
                    "observation_session": "s1",
                    "observation_status": "no-known-overlap",
                    "outputs": [],
                },
                {
                    "script": "analysis/demo/01_cov.py",
                    "bash_exit": 0,
                    "inputs": [{"rel_path": "data/processed/possible_in.csv"}],
                    "outputs": [],
                },
            ],
            "observations": [
                {
                    "observation_id": "claude:ov1",
                    "host_session_id": "s1",
                    "status": "overlap",
                    "changes": {"created": [], "modified": [{"path": "analysis/demo/out_cov.csv"}]},
                },
                {
                    "observation_id": "claude:sh1",
                    "host_session_id": "s1",
                    "status": "no-known-overlap",
                    "changes": {"created": [], "modified": [{"path": "analysis/demo/out_cov.csv"}]},
                },
            ],
            "data_commands": [
                {"observation_status": "unavailable", "observation_id": None},
            ],
        }),
    )

    ev = cl.evaluate_ledger(ledger, repo)
    # NUL repo_root reported safely as invalid_manifest.
    assert any(
        w.get("manifest") == ".living/log/data-lineage/2026-12-08-nul.json"
        and w.get("kind") == "invalid_manifest"
        for w in ev.lineage_warnings
    )
    # data_commands unavailable gap reported.
    iso_gap = next(
        w for w in ev.lineage_warnings
        if w.get("manifest") == ".living/log/data-lineage/2026-12-08-iso.json" and w.get("kind") == "lineage_gap"
    )
    assert iso_gap["unavailable_observations"] == 1
    # Overlap call stays inferred (not observed); shell_only_s (which never listed out_cov.csv) is NOT blamed!
    c1_deps = {(w["kind"], w["target"]) for w in ev.dependency_warnings if w["claim_id"] == "C1"}
    assert ("lineage_undeclared_producer", "analysis/demo/overlap_w.py") not in c1_deps
    assert ("lineage_inferred_producer", "analysis/demo/overlap_w.py") in c1_deps
    assert ("lineage_undeclared_producer", "analysis/demo/shell_only_s.py") not in c1_deps
    assert ("lineage_inferred_producer", "analysis/demo/shell_only_s.py") not in c1_deps
    # Static lineage input uses inferred/possible wording rather than claiming observed read.
    in_warn = next(w for w in ev.dependency_warnings if w["target"] == "data/processed/possible_in.csv")
    assert in_warn.get("evidence") == "inferred"
    assert "observed lineage" not in in_warn["message"].lower()
    # [P3] Enclosing package initializer pkg_rel/__init__.py flagged for relative import in pkg_rel/run.py!
    assert ("undeclared_local_import", "pkg_rel/__init__.py") in c1_deps


def test_codex_round3_exact_scope_empirical_skip_deep_ast_legacy_hygiene_and_importlib(
    tmp_path: Path,
) -> None:
    repo, ledger = _basic_repo(tmp_path)  # ledger.analysis == "demo"
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash

    # [P1] Subdirectory and hyphen-suffixed sibling scopes must NOT record --full for `demo`.
    for slug, bad_scope in [
        ("subdir", "Whole analysis directory `analysis/demo/scripts`"),
        ("subdir_bare", "`analysis/demo/scripts`"),
        ("sibling_hyphen", "Whole analysis directory `analysis/demo-v2`"),
        ("sibling_under", "Whole analysis directory `analysis/demo_v2`"),
    ]:
        r_bad = _write(
            repo / ".living" / "outputs" / "reviews" / f"r3_{slug}.md",
            _valid_review(title=f"# {slug}", snapshot=snap, scope=bad_scope),
        )
        res = cl.ingest_review(ledger, r_bad, repo, clear_claims=["C1"], is_full_review=True)
        assert res["full_review_recorded"] is False, (slug, res["full_review_skipped"])

    # [P2] 7-category report with 0|0|0 Empirical row + documented results-and-claims self-skip passes --full.
    r_emp_na = _write(
        repo / ".living" / "outputs" / "reviews" / "r3_emp_na.md",
        _valid_review(
            title="# Software With 0-Row Empirical",
            snapshot=snap,
            include_7th=True,
            scope="Whole analysis directory `analysis/demo`",
            subagents_run="6 specialists in 4 sub-agents (results-and-claims self-skipped: no empirical results or output tables in scope)",
        ),
    )
    assert cl.ingest_review(ledger, r_emp_na, repo, is_full_review=True)["full_review_recorded"] is True

    # [P2] Resolved legacy targetless hygiene Major (without explicit_bind) survives unchanged re-ingest
    # even when report has inline **Claims:** C1 and **Blocking:** no.
    r_leg = _write(
        repo / ".living" / "outputs" / "reviews" / "r3_leg.md",
        _valid_review(
            title="# Legacy Resolved",
            snapshot=snap,
            findings_body=(
                "### Statistics & causal inference\n#### Major\n"
                "##### F1. Historical resolved major\n"
                "**Claims:** C1\n**Blocking:** no\nDetails.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    parsed_leg = cl.parse_review_report(r_leg, repo)
    ledger.hygiene_todos.append({
        "id": "F1",
        "severity": "major",
        "category": "Statistics & causal inference",
        "summary": "Historical resolved major",
        "review_report": ".living/outputs/reviews/r3_leg.md",
        "status": "resolved",
        "finding_hash": parsed_leg[0].finding_hash,
    })
    res_leg = cl.ingest_review(ledger, r_leg, repo, clear_claims=["C1"])
    assert ledger.get_claim("C1").findings == []
    assert any(h["id"] == "F1" and h["status"] == "resolved" for h in ledger.hygiene_todos)
    assert res_leg["cleared_claims"] == ["C1"]

    # [P3] Retained :refutes= binding targeting a removed assumption fails preflight before mutation.
    r_ref = _write(
        repo / ".living" / "outputs" / "reviews" / "r3_ref.md",
        _valid_review(
            title="# Refute",
            snapshot=snap,
            findings_body="### Statistics & causal inference\n#### Major\n##### F1. Refutes a1\nDetails.\n",
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    cl.ingest_review(ledger, r_ref, repo, bindings=cl.parse_bind_specs(["F1=C2:epistemic:refutes=a1"]))
    ledger.get_claim("C2").assumptions.clear()
    with pytest.raises(cl.ClaimLedgerError, match="unknown assumption"):
        cl.ingest_review(ledger, r_ref, repo)

    # [P2 + P3] Deep AST (1,200 chained additions) never raises RecursionError; keyword & relative
    # importlib.import_module calls resolve local modules; unavailable observation keeps inferred producer.
    _write(repo / "analysis" / "demo" / "kw_helper.py", "K = 1\n")
    _write(repo / "analysis" / "demo" / "rel_helper.py", "R = 2\n")
    _write(repo / "analysis" / "demo" / "unavail_w.py", "print('u')\n")
    deep_expr = " + ".join(["1"] * 1200)
    _write(
        repo / "analysis" / "demo" / "01_cov.py",
        (
            "import importlib\n"
            f"X = {deep_expr}\n"
            "m1 = importlib.import_module(name='kw_helper')\n"
            "m2 = importlib.import_module('.rel_helper', __package__)\n"
        ),
    )
    lineage_dir = repo / ".living" / "log" / "data-lineage"
    _write(
        lineage_dir / "2026-12-08-unavail.json",
        json.dumps({
            "schema": "mycelium.data_lineage.manifest.v2",
            "session_id": "2026-12-08-unavail",
            "repo_root": str(repo),
            "actions": [{
                "script": "analysis/demo/unavail_w.py",
                "bash_exit": 0,
                "observation_status": "unavailable",
                "inputs": [],
                "outputs": [{"rel_path": "analysis/demo/out_cov.csv"}],
            }],
        }),
    )
    ev = cl.evaluate_ledger(ledger, repo)
    c1_deps = {(w["kind"], w["target"]) for w in ev.dependency_warnings if w["claim_id"] == "C1"}
    assert ("undeclared_local_import", "analysis/demo/kw_helper.py") in c1_deps
    assert ("undeclared_local_import", "analysis/demo/rel_helper.py") in c1_deps
    assert ("lineage_inferred_producer", "analysis/demo/unavail_w.py") in c1_deps


def test_verification_policy_and_check_receipts_end_to_end_cli_and_clearance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Piece #1 integration: run-checks, advisory vs required modes, mutation, and clearance gating."""
    repo, ledger = _basic_repo(tmp_path)
    # Attach a real pytest check to C1 and verify toggling verification leaves hashes byte-identical.
    ev_before_policy = cl.evaluate_ledger(ledger, repo)
    c1_ev_before = ev_before_policy.claims["C1"].evidence_hash
    c2_ev_before = ev_before_policy.claims["C2"].evidence_hash
    ledger.verification = {"check_receipts": "required"}
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].evidence_hash == c1_ev_before
    assert cl.evaluate_ledger(ledger, repo).claims["C2"].evidence_hash == c2_ev_before

    chk_path = _write(
        repo / "tests" / "test_c1_invariant.py",
        "def test_positive():\n    assert 1 + 1 == 2\n",
    )
    ledger.get_claim("C1").checks.append("tests/test_c1_invariant.py")
    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)

    # Round-trip preserves verification policy and rejects unknown/invalid keys.
    reloaded = cl.load_ledger(ledger_path, repo)
    assert reloaded.verification == {"check_receipts": "required"}
    # Adding a check to C1 updates C1's evidence_hash and propagates into C2's upstream_evidence.
    assert cl.evaluate_ledger(reloaded, repo).claims["C1"].evidence_hash != c1_ev_before
    assert cl.evaluate_ledger(reloaded, repo).claims["C2"].evidence_hash != c2_ev_before
    with pytest.raises(cl.ClaimLedgerError, match="unsupported verification key"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "verification": {"unknown_knob": "strict"},
            "claims": [],
        })
    with pytest.raises(cl.ClaimLedgerError, match="invalid mode"):
        cl.ClaimLedger.from_dict({
            "schema_version": cl.SCHEMA_VERSION,
            "verification": {"provenance": "always"},
            "claims": [],
        })

    # Under check_receipts="required", missing receipt blocks ingest-review --clear AND gate-crystallize.
    snap = cl.evaluate_ledger(reloaded, repo).full_snapshot_hash
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "r_chk.md",
        _valid_review(title="# Clean", snapshot=snap, findings_body="No findings.\n"),
    )
    res_block = cl.ingest_review(reloaded, rev, repo, clear_claims=["C1"])
    assert res_block["cleared_claims"] == []
    assert any(
        s["claim_id"] == "C1" and "check_receipt_missing:" in s["reason"]
        for s in res_block["clear_skipped"]
    )
    # Notice review pinned C1's evidence even though clearing was skipped on missing receipt!
    cl.save_ledger(reloaded, ledger_path, repo)

    # Dry-run run-checks does NOT persist receipt and prints dry-run note on stderr under --json.
    rc_dry = cl.main(["run-checks", "--repo", str(repo), "--json"])
    out_dry = capsys.readouterr()
    assert rc_dry == 0
    assert json.loads(out_dry.out)["all_passed"] is True
    assert "dry-run" in out_dry.err
    assert cl.load_ledger(ledger_path, repo).check_receipts == {}

    # Persist receipt with --write, then re-ingest the SAME review to clear C1 cleanly!
    rc_write = cl.main(["run-checks", "--repo", str(repo), "--claim", "C1", "--write", "--json"])
    out_write = capsys.readouterr()
    assert rc_write == 0
    assert json.loads(out_write.out)["receipts"]["C1"]["status"] == "passed"
    assert out_write.err == ""

    loaded_after_chk = cl.load_ledger(ledger_path, repo)
    res_clear = cl.ingest_review(loaded_after_chk, rev, repo, clear_claims=["C1"])
    assert res_clear["cleared_claims"] == ["C1"]
    ev_stand = cl.evaluate_ledger(loaded_after_chk, repo)
    assert ev_stand.claims["C1"].effective_state == "standing"
    assert ev_stand.claims["C1"].check_status == "passed"
    assert cl.gate_crystallize(loaded_after_chk, repo, ["C1"])["eligible"] is True
    cl.save_ledger(loaded_after_chk, ledger_path, repo)

    # Editing the check script invalidates both evidence_hash and receipt -> stale blocks in required mode.
    _write(chk_path, "def test_positive():\n    assert 2 + 2 == 4\n")
    ev_stale = cl.evaluate_ledger(loaded_after_chk, repo)
    assert ev_stale.claims["C1"].check_status == "stale"
    assert ev_stale.claims["C1"].effective_state == "open"
    assert any(r.startswith("check_receipt_stale:C1") for r in ev_stale.claims["C1"].reasons)

    # Even in advisory mode, an actively FAILING receipt on current evidence_hash blocks C1
    # AND propagates upstream_compromised into C2!
    loaded_after_chk.verification = {"check_receipts": "advisory"}
    _write(chk_path, "def test_fail():\n    assert False\n")
    cl.save_ledger(loaded_after_chk, ledger_path, repo)
    rc_fail = cl.main(["run-checks", "--repo", str(repo), "--claim", "C1", "--write"])
    capsys.readouterr()
    assert rc_fail == 1
    loaded_fail = cl.load_ledger(ledger_path, repo)
    ev_fail = cl.evaluate_ledger(loaded_fail, repo)
    assert ev_fail.claims["C1"].check_status == "failed"
    assert ev_fail.claims["C1"].effective_state == "open"
    assert any(r.startswith("check_failed:C1") for r in ev_fail.claims["C1"].reasons)
    assert any(r.startswith("upstream_compromised:C1") for r in ev_fail.claims["C2"].reasons)

    # A check that mutates a tracked table produces status='mutated' and blocks even in advisory mode!
    _write(
        chk_path,
        "from pathlib import Path\n"
        "def test_mutates():\n"
        "    Path('analysis/demo/out_cov.csv').write_text('x,y\\n9,9\\n')\n"
        "    assert True\n",
    )
    cl.save_ledger(loaded_fail, ledger_path, repo)
    rc_mut = cl.main(["run-checks", "--repo", str(repo), "--claim", "C1", "--write"])
    capsys.readouterr()
    assert rc_mut == 1
    loaded_mut = cl.load_ledger(ledger_path, repo)
    ev_mut = cl.evaluate_ledger(loaded_mut, repo)
    assert ev_mut.claims["C1"].check_status == "mutated"
    assert any(r.startswith("check_mutated_artifacts:C1") for r in ev_mut.claims["C1"].reasons)
    assert cl.gate_crystallize(loaded_mut, repo, ["C1"])["eligible"] is False


def test_provenance_modes_verify_cli_and_fable_c2_non_blocking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Piece #2 integration: advisory vs no-contradictions vs strict, numbers.json, and verify CLI."""
    import hashlib

    repo, ledger = _basic_repo(tmp_path)
    # Add an explicit value file and test hash tracking + stale-value contradiction.
    table_path = repo / "analysis" / "demo" / "out_cov.csv"
    table_sha = hashlib.sha256(table_path.read_bytes()).hexdigest()
    num_path = _write(
        repo / "analysis" / "demo" / "outputs" / "numbers.json",
        json.dumps({
            "schema": "mycelium.numbers.v1",
            "values": [{
                "key": "cov_n",
                "value": 1,
                "source": {
                    "path": "analysis/demo/out_cov.csv",
                    "sha256": table_sha,
                    "locator": {"row": 0, "column": "covered"},
                },
            }],
        }),
    )
    ledger.get_claim("C1").value_files.append("analysis/demo/outputs/numbers.json")
    ledger_path = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, ledger_path, repo)

    # Clear C1 in default advisory mode (no observation store -> table is unverified, NOT contradiction).
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "r_prov.md",
        _valid_review(title="# Clean", snapshot=snap, findings_body="No findings.\n"),
    )
    res_adv = cl.ingest_review(ledger, rev, repo, clear_claims=["C1"])
    assert res_adv["cleared_claims"] == ["C1"]
    assert cl.evaluate_ledger(ledger, repo).claims["C1"].effective_state == "standing"

    # Under no-contradictions mode (Fable's C2 rule!), incomplete provenance (no-observations)
    # stays unverified and does NOT block C1 from remaining standing!
    ledger.verification = {"provenance": "no-contradictions"}
    ev_nc = cl.evaluate_ledger(ledger, repo)
    assert ev_nc.claims["C1"].provenance_status == "unverified"
    assert ev_nc.claims["C1"].effective_state == "standing"
    cl.save_ledger(ledger, ledger_path, repo)

    # CLI `verify` with --provenance-mode no-contradictions passes (0), while --provenance-mode strict fails (1).
    rc_nc = cl.main(["verify", "--repo", str(repo), "--claim", "C1", "--provenance-mode", "no-contradictions", "--json"])
    out_nc = json.loads(capsys.readouterr().out)
    assert rc_nc == 0
    assert out_nc["passed"] is True
    assert out_nc["provenance"]["claims"]["C1"]["status"] == "unverified"

    rc_strict = cl.main(["verify", "--repo", str(repo), "--claim", "C1", "--provenance-mode", "strict", "--json"])
    out_strict = json.loads(capsys.readouterr().out)
    assert rc_strict == 1
    assert out_strict["passed"] is False
    assert any(r.startswith("provenance_unverified:") for r in out_strict["blocking_reasons"]["C1"])

    # Now introduce a POSITIVE contradiction: mutate numbers.json recorded sha256 -> stale-value!
    _write(
        num_path,
        json.dumps({
            "schema": "mycelium.numbers.v1",
            "values": [{
                "key": "cov_n",
                "value": 1,
                "source": {
                    "path": "analysis/demo/out_cov.csv",
                    "sha256": "0" * 64,
                    "locator": {"row": 0, "column": "covered"},
                },
            }],
        }),
    )
    ev_contra = cl.evaluate_ledger(ledger, repo)
    assert ev_contra.claims["C1"].provenance_status == "contradiction"
    assert ev_contra.claims["C1"].effective_state == "open"
    assert any(r.startswith("provenance_contradiction:") for r in ev_contra.claims["C1"].reasons)
    assert any(r.startswith("upstream_compromised:C1") for r in ev_contra.claims["C2"].reasons)
    assert cl.gate_crystallize(ledger, repo, ["C1"])["eligible"] is False

    # And ingest-review --clear refuses to clear a claim with an active provenance contradiction!
    snap2 = ev_contra.full_snapshot_hash
    rev2 = _write(
        repo / ".living" / "outputs" / "reviews" / "r_prov2.md",
        _valid_review(title="# Clean 2", snapshot=snap2, findings_body="No findings.\n"),
    )
    res_contra = cl.ingest_review(ledger, rev2, repo, clear_claims=["C1"])
    assert res_contra["cleared_claims"] == []
    assert any(
        s["claim_id"] == "C1" and "provenance_contradiction:" in s["reason"]
        for s in res_contra["clear_skipped"]
    )
    # Confirm read-only: verify never creates a lineage index cache under .mycelium/!
    assert not (repo / ".mycelium" / "lineage").exists()
    assert not list((repo / ".mycelium").rglob("*index*"))


def test_codex_verification_round1_overrides_conjectures_stale_publish_auto_values_and_positional_compat(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Codex P2/P3 regressions: CLI overrides, conjecture parity, stale receipt publish,
    auto-discovered value pinning, provenance_warnings surfacing, and positional constructors."""
    import hashlib

    # [P3-2] Positional Claim and ClaimLedger constructors remain backwards compatible with 0469d62.
    pos_claim = cl.Claim(
        "C1", "Title", "demo", "rep.md", "1", "asserted",
        [], ["s.py"], ["t.csv"], ["chk.py"], ["asset1"],
    )
    assert pos_claim.data_assets == ["asset1"]
    assert pos_claim.value_files == []
    assert pos_claim.check_receipt_mode is None
    assert pos_claim.provenance_mode is None

    pos_ledger = cl.ClaimLedger(
        cl.SCHEMA_VERSION, "demo", [pos_claim], {"asset1": cl.DataAsset(id="asset1")},
        [{"id": "F1", "summary": "todo"}],
    )
    assert pos_ledger.hygiene_todos == [{"id": "F1", "summary": "todo"}]
    assert pos_ledger.verification == {}
    assert pos_ledger.check_receipts == {}

    # [P2-4] Under opt-in provenance enforcement, editing an auto-discovered numbers.json AFTER review
    # changes full_snapshot_hash / evidence_hash and blocks ingest-review --clear!
    repo, ledger = _basic_repo(tmp_path / "auto_val")
    ledger.verification = {"provenance": "no-contradictions"}
    table_rel = "analysis/demo/out_cov.csv"
    table_sha = hashlib.sha256((repo / table_rel).read_bytes()).hexdigest()
    num_path = _write(
        repo / "analysis" / "demo" / "outputs" / "numbers.json",
        json.dumps({
            "values": [{
                "key": "n_val",
                "value": 1,
                "source": {"path": table_rel, "sha256": table_sha, "locator": {"row": 0}},
            }]
        }),
    )
    ev0 = cl.evaluate_ledger(ledger, repo)
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "r_auto.md",
        _valid_review(title="# Clean", snapshot=ev0.full_snapshot_hash, findings_body="No findings.\n"),
    )
    # Edit value in auto-discovered numbers.json while keeping table SHA unchanged!
    _write(
        num_path,
        json.dumps({
            "values": [{
                "key": "n_val",
                "value": 999,
                "source": {"path": table_rel, "sha256": table_sha, "locator": {"row": 0}},
            }]
        }),
    )
    ev1 = cl.evaluate_ledger(ledger, repo)
    assert ev1.full_snapshot_hash != ev0.full_snapshot_hash
    res_auto = cl.ingest_review(ledger, rev, repo, clear_claims=["C1"])
    assert res_auto["cleared_claims"] == []
    assert any(s["claim_id"] == "C1" and "stale_review:" in s["reason"] for s in res_auto["clear_skipped"])

    # [P3-1] no-contradictions mode surfaces provenance_warnings in plan_review, gate_crystallize, and text check!
    plan = cl.plan_review(ledger, repo)
    assert any(w.get("claim_id") == "C1" for w in plan["provenance_warnings"])
    gate = cl.gate_crystallize(ledger, repo, ["C1"])
    assert any(w.get("claim_id") == "C1" for w in gate["provenance_warnings"])
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    cl.main(["check", "--repo", str(repo)])
    check_txt = capsys.readouterr().out
    assert "[provenance-unverified]" in check_txt

    # [P2-5] CLI --provenance-mode strict overrides per-claim provenance_mode="advisory",
    # and gate_crystallize enforces required checks & strict provenance on conjectures consistently!
    ledger.get_claim("C1").provenance_mode = "advisory"
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    rc_ov = cl.main(["verify", "--repo", str(repo), "--claim", "C1", "--provenance-mode", "strict", "--json"])
    ov_data = json.loads(capsys.readouterr().out)
    assert rc_ov == 1
    assert ov_data["passed"] is False
    assert ov_data["provenance"]["claims"]["C1"]["mode"] == "strict"

    conj_repo, conj_ledger = _basic_repo(tmp_path / "conj")
    _write(conj_repo / "tests" / "test_conj.py", "def test_ok():\n    assert True\n")
    c1 = conj_ledger.get_claim("C1")
    c1.declared_state = "conjecture"
    c1.checks.append("tests/test_conj.py")
    conj_ledger.verification = {"check_receipts": "required", "provenance": "strict"}
    gate_conj = cl.gate_crystallize(conj_ledger, conj_repo, ["C1"])
    assert gate_conj["eligible"] is False
    conj_reasons = gate_conj["blocked"][0]["reasons"]
    assert any(r.startswith("check_receipt_missing:C1") for r in conj_reasons)
    assert any(r.startswith("provenance_unverified:") for r in conj_reasons)

    # [P2-6] Late stale check receipt publication is rejected and preserves newer failure evidence!
    pub_repo, pub_ledger = _basic_repo(tmp_path / "pub")
    chk_f = _write(pub_repo / "tests" / "test_pub.py", "def test_ok():\n    assert True\n")
    pub_ledger.get_claim("C1").checks.append("tests/test_pub.py")
    pub_path = pub_repo / ".living" / "claims.json"
    cl.save_ledger(pub_ledger, pub_path, pub_repo)

    # First run succeeds on E1 (not persisted yet — simulates slow late worker).
    slow_res = cl.run_ledger_checks(pub_ledger, pub_repo, claim_ids=["C1"], ledger_path=pub_path)
    assert slow_res["all_passed"] is True
    # Meanwhile, script changes -> E2, and a newer failing check runs & persists!
    _write(chk_f, "def test_fail():\n    assert False\n")
    fast_res = cl.run_ledger_checks(pub_ledger, pub_repo, claim_ids=["C1"], ledger_path=pub_path)
    assert fast_res["all_passed"] is False
    cl.persist_check_receipts(
        pub_path,
        pub_repo,
        fast_res["receipts"],
        expected_checks_by_claim={"C1": {"tests/test_pub.py"}},
        pre_receipts_by_claim={"C1": None},
    )
    # Slow worker now tries to publish its older E1 receipt -> MUST fail and preserve E2 failure!
    with pytest.raises(cl.ClaimLedgerError, match="evidence changed concurrently"):
        cl.persist_check_receipts(
            pub_path,
            pub_repo,
            slow_res["receipts"],
            expected_checks_by_claim={"C1": {"tests/test_pub.py"}},
            pre_receipts_by_claim={"C1": None},
        )
    preserved = cl.load_ledger(pub_path, pub_repo)
    assert preserved.check_receipts["C1"]["status"] == "failed"
    assert preserved.check_receipts["C1"]["evidence_hash"] == fast_res["receipts"]["C1"]["evidence_hash"]


def test_codex_verification_round2_same_second_failure_value_race_and_nonblocking_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Codex P2 regressions: same-second failure tiebreaker, auto-value race detection,
    and O_NONBLOCK/O_NOFOLLOW FIFO safety on ledger and artifact reads."""
    import hashlib
    import os

    # [R2-P2-3] Same-second (even identical-timestamp) failure beats an earlier pass,
    # whereas an equal-timestamp pass NEVER overwrites an existing failure!
    repo, ledger = _basic_repo(tmp_path / "tie")
    chk_f = _write(repo / "tests" / "test_tie.py", "def test_ok():\n    assert True\n")
    ledger.get_claim("C1").checks.append("tests/test_tie.py")
    lpath = repo / ".living" / "claims.json"
    cl.save_ledger(ledger, lpath, repo)

    res1 = cl.run_ledger_checks(ledger, repo, claim_ids=["C1"], ledger_path=lpath)
    pass_rec = dict(res1["receipts"]["C1"])
    pass_rec["ran_at"] = "2026-12-08T20:00:00Z"
    pass_rec["ran_at_ns"] = 1_765_224_000_000_000_000
    cl.persist_check_receipts(
        lpath,
        repo,
        {"C1": pass_rec},
        expected_checks_by_claim={"C1": {"tests/test_tie.py"}},
        pre_receipts_by_claim={"C1": None},
    )
    # A concurrent failure with the EXACT same ran_at AND ran_at_ns overwrites the pass!
    fail_rec = dict(pass_rec)
    fail_rec["status"] = "failed"
    cl.persist_check_receipts(
        lpath,
        repo,
        {"C1": fail_rec},
        expected_checks_by_claim={"C1": {"tests/test_tie.py"}},
        pre_receipts_by_claim={"C1": None},
    )
    assert cl.load_ledger(lpath, repo).check_receipts["C1"]["status"] == "failed"
    # Conversely, a concurrent pass with the SAME timestamp cannot overwrite the failure!
    with pytest.raises(cl.ClaimLedgerError, match="refusing to overwrite newer evidence"):
        cl.persist_check_receipts(
            lpath,
            repo,
            {"C1": pass_rec},
            expected_checks_by_claim={"C1": {"tests/test_tie.py"}},
            pre_receipts_by_claim={"C1": None},
        )
    assert cl.load_ledger(lpath, repo).check_receipts["C1"]["status"] == "failed"

    # [R2-P2-4] Concurrent replacement of auto-discovered numbers.json between hashing and
    # provenance verification blocks ingest_review --clear!
    r2, l2 = _basic_repo(tmp_path / "race")
    l2.verification = {"provenance": "no-contradictions"}
    rel_t = "analysis/demo/out_cov.csv"
    t_sha = hashlib.sha256((r2 / rel_t).read_bytes()).hexdigest()
    num_p = _write(
        r2 / "analysis" / "demo" / "outputs" / "numbers.json",
        json.dumps({"values": [{"key": "k", "value": 1, "source": {"path": rel_t, "sha256": t_sha, "locator": {"row": 0}}}]}),
    )
    ev0 = cl.evaluate_ledger(l2, r2)
    rev = _write(
        r2 / ".living" / "outputs" / "reviews" / "r_race.md",
        _valid_review(title="# Clean", snapshot=ev0.full_snapshot_hash, findings_body="No findings.\n"),
    )
    orig_verify = cl._run_provenance_verification

    def _racy_verify(*args, **kwargs):
        # Mutate numbers.json RIGHT AFTER ev_pre hashed V1, before provenance runs!
        _write(
            num_p,
            json.dumps({"values": [{"key": "k", "value": 2, "source": {"path": rel_t, "sha256": t_sha, "locator": {"row": 0}}}]}),
        )
        return orig_verify(*args, **kwargs)

    monkeypatch.setattr(cl, "_run_provenance_verification", _racy_verify)
    res_race = cl.ingest_review(l2, rev, r2, clear_claims=["C1"])
    assert res_race["cleared_claims"] == []
    assert any(
        s["claim_id"] == "C1" and "value_file_changed_during_verification" in s["reason"]
        for s in res_race["clear_skipped"]
    )

    # [R2-P2-5] Non-blocking O_NOFOLLOW/O_NONBLOCK open rejects a FIFO immediately without hanging!
    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "fifo_repo"
        (fifo_dir / ".living").mkdir(parents=True)
        fifo_path = fifo_dir / ".living" / "claims.json"
        os.mkfifo(fifo_path)
        with pytest.raises(cl.ClaimLedgerError, match="non-regular"):
            cl._read_regular_utf8(fifo_path, "ledger")
        with pytest.raises(cl.ClaimLedgerError, match="non-regular"):
            cl._sha256_file(fifo_path)


def test_r3_p2_1_ingest_review_catches_value_file_restored_after_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R3-P2-1] A stale numbers.json deleted before `ingest_review` and restored either
    (a) between `_run_provenance_verification` and `ev_cur`, or (b) mid `--clear` loop
    after an upstream claim clears, MUST be caught by `value_file_changed_during_verification`."""
    import os

    # Case A: Delete-then-restore race on C1 between prov_cache and ev_cur (even with original mtime!)
    repo_a, ledger_a = _basic_repo(tmp_path / "postprov")
    ledger_a.verification = {"provenance": "no-contradictions"}
    rel_t1 = "analysis/demo/out_cov.csv"
    bad_sha = "0" * 64
    stale_payload = json.dumps(
        {
            "values": [
                {
                    "key": "k_stale",
                    "value": 999,
                    "source": {"path": rel_t1, "sha256": bad_sha, "locator": {"row": 0}},
                }
            ]
        }
    )
    num_a = _write(repo_a / "analysis" / "demo" / "outputs" / "numbers.json", stale_payload)
    orig_st = num_a.stat()
    ev0_a = cl.evaluate_ledger(ledger_a, repo_a)
    rev_a = _write(
        repo_a / ".living" / "outputs" / "reviews" / "r_postprov.md",
        _valid_review(title="# Clean", snapshot=ev0_a.full_snapshot_hash, findings_body="No findings.\n"),
    )
    # Delete numbers.json before ingest_review so ev_pre and prov_cache both see `{}`.
    num_a.unlink()

    orig_prov = cl._run_provenance_verification

    def _restore_after_prov(*args, **kwargs):
        res_p = orig_prov(*args, **kwargs)
        # Restore stale numbers.json with original pre-review mtime right after prov_cache finishes!
        _write(num_a, stale_payload)
        os.utime(num_a, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        return res_p

    monkeypatch.setattr(cl, "_run_provenance_verification", _restore_after_prov)
    res_a = cl.ingest_review(ledger_a, rev_a, repo_a, clear_claims=["C1"])
    assert res_a["cleared_claims"] == []
    assert any(
        s["claim_id"] == "C1" and "value_file_changed_during_verification" in s["reason"]
        for s in res_a["clear_skipped"]
    )
    assert ledger_a.get_claim("C1").declared_state != "standing"
    monkeypatch.undo()

    # Case B: Restore mid `--clear` loop after C1 clears, before C2 clears!
    repo_b, ledger_b = _basic_repo(tmp_path / "midloop")
    ledger_b.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    ledger_b.verification = {"provenance": "no-contradictions"}
    rel_t2 = "analysis/demo2/out_reg.csv"
    _write(repo_b / rel_t2, "a,b\n1,2\n")
    ledger_b.get_claim("C2").tables.append(rel_t2)
    stale_payload_b = json.dumps(
        {
            "values": [
                {
                    "key": "k_stale",
                    "value": 999,
                    "source": {"path": rel_t2, "sha256": bad_sha, "locator": {"row": 0}},
                }
            ]
        }
    )
    num_b = _write(repo_b / "analysis" / "demo2" / "outputs" / "numbers.json", stale_payload_b)
    orig_st_b = num_b.stat()
    ev0_b = cl.evaluate_ledger(ledger_b, repo_b)
    ledger_b.review_snapshots[ev0_b.full_snapshot_hash] = {
        "evidence_hashes": {cid: ev0_b.claims[cid].evidence_hash for cid in ev0_b.topo_order}
    }
    rev_b = _write(
        repo_b / ".living" / "outputs" / "reviews" / "r_midloop.md",
        _valid_review(title="# Clean", snapshot=ev0_b.full_snapshot_hash, findings_body="No findings.\n"),
    )
    # Delete C2's numbers.json so ev_pre, prov_cache, and initial ev_cur see `{}` for C2.
    num_b.unlink()

    orig_eval = cl.evaluate_ledger
    eval_calls = 0

    def _inject_numbers_on_loop_re_eval(*args, **kwargs):
        nonlocal eval_calls
        eval_calls += 1
        # Call 1: ev_pre; Call 2: ev_cur (post-prov); Call 3: re-evaluation inside --clear loop after C1 clears!
        if eval_calls == 3:
            _write(num_b, stale_payload_b)
            os.utime(num_b, ns=(orig_st_b.st_atime_ns, orig_st_b.st_mtime_ns))
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(cl, "evaluate_ledger", _inject_numbers_on_loop_re_eval)
    res_b = cl.ingest_review(ledger_b, rev_b, repo_b, clear_claims=["C1", "C2"])
    # C1 had no value file change and cleared; C2 MUST be blocked by value_file_changed_during_verification!
    assert res_b["cleared_claims"] == ["C1"]
    assert any(
        s["claim_id"] == "C2" and "value_file_changed_during_verification" in s["reason"]
        for s in res_b["clear_skipped"]
    )
    assert ledger_b.get_claim("C2").declared_state != "standing"


def test_r4_p2_3_and_p2_4_clear_loop_cache_eviction_and_full_review_race_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R4-P2-3 & R4-P2-4]
    1. Replacing C2's present numbers.json mid `--clear` loop (preserving pre-review mtime)
       must NOT reuse a stale digest from `file_cache` — C2 must be blocked.
    2. `--full` must refuse to record `full_review_recorded` or pin raced claims in
       `ingested_reviews` when a value-file race occurred during verification."""
    import hashlib
    import os

    # [R4-P2-3] Present numbers.json swapped with same pre-review mtime after C1 clears!
    repo_c, ledger_c = _basic_repo(tmp_path / "swap_present")
    ledger_c.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    ledger_c.verification = {"provenance": "no-contradictions"}
    rel_t2 = "analysis/demo2/out_reg.csv"
    t2_path = _write(repo_c / rel_t2, "a,b\n1,2\n")
    t2_sha = hashlib.sha256(t2_path.read_bytes()).hexdigest()
    ledger_c.get_claim("C2").tables.append(rel_t2)

    valid_payload = json.dumps(
        {
            "values": [
                {
                    "key": "k_ok",
                    "value": 1,
                    "source": {"path": rel_t2, "sha256": t2_sha, "locator": {"row": 0}},
                }
            ]
        }
    )
    stale_payload = json.dumps(
        {
            "values": [
                {
                    "key": "k_ok",
                    "value": 1,
                    "source": {"path": rel_t2, "sha256": "0" * 64, "locator": {"row": 0}},
                }
            ]
        }
    )
    num_c = _write(repo_c / "analysis" / "demo2" / "outputs" / "numbers.json", valid_payload)
    orig_st_c = num_c.stat()
    ev0_c = cl.evaluate_ledger(ledger_c, repo_c)
    ledger_c.review_snapshots[ev0_c.full_snapshot_hash] = {
        "evidence_hashes": {cid: ev0_c.claims[cid].evidence_hash for cid in ev0_c.topo_order}
    }
    rev_c = _write(
        repo_c / ".living" / "outputs" / "reviews" / "r_swap_present.md",
        _valid_review(title="# Clean", snapshot=ev0_c.full_snapshot_hash, findings_body="No findings.\n"),
    )

    orig_eval = cl.evaluate_ledger
    eval_calls = 0

    def _swap_c2_mid_loop(*args, **kwargs):
        nonlocal eval_calls
        eval_calls += 1
        # Call 1: ev_pre; Call 2: ev_cur (post-prov); Call 3: re-eval inside --clear loop after C1 clears!
        if eval_calls == 3:
            _write(num_c, stale_payload)
            os.utime(num_c, ns=(orig_st_c.st_atime_ns, orig_st_c.st_mtime_ns))
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(cl, "evaluate_ledger", _swap_c2_mid_loop)
    res_c = cl.ingest_review(ledger_c, rev_c, repo_c, clear_claims=["C1", "C2"])
    assert res_c["cleared_claims"] == ["C1"]
    assert any(
        s["claim_id"] == "C2" and "value_file_changed_during_verification" in s["reason"]
        for s in res_c["clear_skipped"]
    )
    assert ledger_c.get_claim("C2").declared_state != "standing"
    monkeypatch.undo()

    # [R4-P2-4] `--full` MUST refuse recording & pinning when value-file race occurred!
    repo_f, ledger_f = _basic_repo(tmp_path / "full_race")
    ledger_f.verification = {"provenance": "no-contradictions"}
    rel_t1 = "analysis/demo/out_cov.csv"
    bad_payload = json.dumps(
        {
            "values": [
                {
                    "key": "k_bad",
                    "value": 999,
                    "source": {"path": rel_t1, "sha256": "0" * 64, "locator": {"row": 0}},
                }
            ]
        }
    )
    num_f = _write(repo_f / "analysis" / "demo" / "outputs" / "numbers.json", bad_payload)
    orig_st_f = num_f.stat()
    ev0_f = cl.evaluate_ledger(ledger_f, repo_f)
    rev_f = _write(
        repo_f / ".living" / "outputs" / "reviews" / "r_full_race.md",
        _valid_review(
            title="# Full Review",
            scope="Full repo review (analysis/demo)",
            snapshot=ev0_f.full_snapshot_hash,
            findings_body="No findings.\n",
        ),
    )
    num_f.unlink()

    orig_prov = cl._run_provenance_verification

    def _restore_f_after_prov(*args, **kwargs):
        res_p = orig_prov(*args, **kwargs)
        _write(num_f, bad_payload)
        os.utime(num_f, ns=(orig_st_f.st_atime_ns, orig_st_f.st_mtime_ns))
        return res_p

    monkeypatch.setattr(cl, "_run_provenance_verification", _restore_f_after_prov)
    res_f = cl.ingest_review(ledger_f, rev_f, repo_f, clear_claims=["C1"], is_full_review=True)
    assert res_f["cleared_claims"] == []
    assert res_f["full_review_recorded"] is False
    assert res_f["full_review_skipped"] == "stale_review:value_file_changed_during_verification"
    assert ledger_f.last_full_review_hash is None
    pinned = ledger_f.ingested_reviews.get(res_f["review_hash"])
    assert pinned is None or "C1" not in (pinned.get("evidence_hashes") or {})
    assert pinned is None or "full_snapshot_hash" not in pinned


def test_r5_p2_1_and_p2_2_ev_final_rollback_and_dot_slash_value_file_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R5-P2-1 & R5-P2-2]
    1. A value-file race first detected in `ev_final` rolls back clearance metadata and drops
       the claim from `cleared_claims` and `ingested_reviews`.
    2. An unchanged `./numbers.json` declared in `depends_on.value_files` does NOT trigger a
       false `value_file_changed_during_verification` race."""
    import hashlib
    import os

    # [R5-P2-1] Post-loop race detected in ev_final rolls back C1 clearance + review pin!
    repo_r, ledger_r = _basic_repo(tmp_path / "ev_final_race")
    ledger_r.verification = {"provenance": "no-contradictions"}
    rel_t1 = "analysis/demo/out_cov.csv"
    t1_sha = hashlib.sha256((repo_r / rel_t1).read_bytes()).hexdigest()
    good_payload = json.dumps(
        {"values": [{"key": "k", "value": 1, "source": {"path": rel_t1, "sha256": t1_sha, "locator": {"row": 0}}}]}
    )
    stale_payload = json.dumps(
        {"values": [{"key": "k", "value": 1, "source": {"path": rel_t1, "sha256": "0" * 64, "locator": {"row": 0}}}]}
    )
    num_r = _write(repo_r / "analysis" / "demo" / "outputs" / "numbers.json", good_payload)
    orig_st_r = num_r.stat()
    ev0_r = cl.evaluate_ledger(ledger_r, repo_r)
    rev_r = _write(
        repo_r / ".living" / "outputs" / "reviews" / "r_evfinal.md",
        _valid_review(
            title="# Full Review",
            scope="Full repo review (analysis/demo)",
            snapshot=ev0_r.full_snapshot_hash,
            findings_body="No findings.\n",
        ),
    )

    orig_eval = cl.evaluate_ledger
    eval_calls = 0

    def _swap_before_ev_final(*args, **kwargs):
        nonlocal eval_calls
        eval_calls += 1
        # Call 1: ev_pre; Call 2: ev_cur (post-prov); Call 3: ev_final (after C1 cleared in loop!)
        if eval_calls == 3:
            _write(num_r, stale_payload)
            os.utime(num_r, ns=(orig_st_r.st_atime_ns, orig_st_r.st_mtime_ns))
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(cl, "evaluate_ledger", _swap_before_ev_final)
    res_r = cl.ingest_review(ledger_r, rev_r, repo_r, clear_claims=["C1"], is_full_review=True)
    assert res_r["cleared_claims"] == []
    assert any(
        s["claim_id"] == "C1" and "value_file_changed_during_verification" in s["reason"]
        for s in res_r["clear_skipped"]
    )
    c1 = ledger_r.get_claim("C1")
    assert c1.cleared_hash is None
    assert c1.cleared_at is None
    assert c1.cleared_by_review is None
    assert c1.cleared_by_review_hash is None
    assert res_r["full_review_recorded"] is False
    assert res_r["full_review_skipped"] == "stale_review:value_file_changed_during_verification"
    pinned_r = ledger_r.ingested_reviews.get(res_r["review_hash"])
    assert pinned_r is None or "C1" not in (pinned_r.get("evidence_hashes") or {})
    monkeypatch.undo()

    # [R5-P2-2] Unchanged `./numbers.json` declared explicitly must NOT cause a false race!
    repo_d, ledger_d = _basic_repo(tmp_path / "dot_slash_vf")
    ledger_d.verification = {"provenance": "no-contradictions"}
    t1_d_sha = hashlib.sha256((repo_d / rel_t1).read_bytes()).hexdigest()
    _write(
        repo_d / "numbers.json",
        json.dumps(
            {"values": [{"key": "k", "value": 1, "source": {"path": rel_t1, "sha256": t1_d_sha, "locator": {"row": 0}}}]}
        ),
    )
    ledger_d.get_claim("C1").value_files.append("./numbers.json")
    ev0_d = cl.evaluate_ledger(ledger_d, repo_d)
    rev_d = _write(
        repo_d / ".living" / "outputs" / "reviews" / "r_dotslash.md",
        _valid_review(
            title="# Full Review",
            scope="Full repo review (analysis/demo)",
            snapshot=ev0_d.full_snapshot_hash,
            findings_body="No findings.\n",
        ),
    )
    res_d = cl.ingest_review(ledger_d, rev_d, repo_d, clear_claims=["C1"], is_full_review=True)
    assert res_d["cleared_claims"] == ["C1"], res_d
    assert res_d["clear_skipped"] == []
    assert res_d["full_review_recorded"] is True, res_d


def test_r6_p2_1_late_upstream_race_on_standing_claim_rolls_back_downstream_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R6-P2-1] When already-standing claim C1 experiences a late value-file race detected in
    `ev_final` during `--clear C2`, rollback MUST propagate from C1 to downstream C2 and drop C2's pin."""
    import hashlib
    import os

    repo, ledger = _basic_repo(tmp_path / "upstream_late_race")
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Rivera")
    ledger.verification = {"provenance": "no-contradictions"}
    rel_t1 = "analysis/demo/out_cov.csv"
    t1_sha = hashlib.sha256((repo / rel_t1).read_bytes()).hexdigest()
    good_payload = json.dumps(
        {"values": [{"key": "k", "value": 1, "source": {"path": rel_t1, "sha256": t1_sha, "locator": {"row": 0}}}]}
    )
    stale_payload = json.dumps(
        {"values": [{"key": "k", "value": 1, "source": {"path": rel_t1, "sha256": "0" * 64, "locator": {"row": 0}}}]}
    )
    num_p = _write(repo / "analysis" / "demo" / "outputs" / "numbers.json", good_payload)
    orig_st = num_p.stat()

    # First, cleanly clear C1 so C1 is ALREADY standing!
    ev1 = cl.evaluate_ledger(ledger, repo)
    rev1 = _write(
        repo / ".living" / "outputs" / "reviews" / "r1_clear_c1.md",
        _valid_review(title="# Review 1", snapshot=ev1.full_snapshot_hash, findings_body="No findings.\n"),
    )
    res1 = cl.ingest_review(ledger, rev1, repo, clear_claims=["C1"])
    assert res1["cleared_claims"] == ["C1"]

    # Now prepare a fresh review to clear downstream C2 (`C2` depends on standing `C1`).
    ev2 = cl.evaluate_ledger(ledger, repo)
    rev2 = _write(
        repo / ".living" / "outputs" / "reviews" / "r2_clear_c2.md",
        _valid_review(title="# Review 2", snapshot=ev2.full_snapshot_hash, findings_body="No findings.\n"),
    )

    orig_eval = cl.evaluate_ledger
    eval_calls = 0

    def _mutate_c1_before_ev_final(*args, **kwargs):
        nonlocal eval_calls
        eval_calls += 1
        # Call 1: ev_pre; Call 2: ev_cur (post-prov); Call 3: ev_final (after C2 cleared in loop!)
        if eval_calls == 3:
            _write(num_p, stale_payload)
            os.utime(num_p, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(cl, "evaluate_ledger", _mutate_c1_before_ev_final)
    res2 = cl.ingest_review(ledger, rev2, repo, clear_claims=["C2"])
    assert res2["cleared_claims"] == []
    assert any(
        s["claim_id"] == "C2" and "upstream_value_file_race:C1" in s["reason"]
        for s in res2["clear_skipped"]
    )
    assert ledger.get_claim("C2").cleared_hash is None
    pinned2 = ledger.ingested_reviews.get(res2["review_hash"])
    assert pinned2 is None or "C2" not in (pinned2.get("evidence_hashes") or {})

    # Restoring C1's original value file MUST NOT make C2 standing!
    monkeypatch.undo()
    _write(num_p, good_payload)
    os.utime(num_p, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    ev_after = cl.evaluate_ledger(ledger, repo)
    assert ev_after.claims["C1"].effective_state == "standing"
    assert ev_after.claims["C2"].effective_state != "standing"


def test_r10_p3_1_huge_integer_json_handled_cleanly(tmp_path: Path) -> None:
    """[R10-P3-1 + R11-P3-1] A 5,000-digit integer in a claim ledger or lineage manifest (Python
    3.11+ `ValueError` on int_max_str_digits) must raise `ClaimLedgerError` / warn cleanly,
    independent of inherited `PYTHONINTMAXSTRDIGITS`."""
    import sys

    repo = tmp_path / "repo"
    repo.mkdir()
    huge_json = '{"x": ' + ("9" * 5000) + "}"

    prev_limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
    if prev_limit is not None:
        sys.set_int_max_str_digits(4300)
    try:
        # 1. Ledger loader raises ClaimLedgerError instead of bare ValueError
        bad_ledger = repo / ".living" / "claims.json"
        _write(bad_ledger, huge_json)
        with pytest.raises(cl.ClaimLedgerError, match="Invalid JSON"):
            cl.load_ledger(bad_ledger, repo)

        # 2. Lineage manifest scanner records `unreadable_manifest` warning instead of crashing
        _write(repo / ".living" / "log" / "data-lineage" / "huge.json", huge_json)
        _, warnings = cl._scan_observed_lineage(cl.ClaimLedger(), repo, [])
        assert any(w.get("kind") == "unreadable_manifest" for w in warnings), warnings
    finally:
        if prev_limit is not None:
            sys.set_int_max_str_digits(prev_limit)


def test_full_review_rejects_inline_self_review_unless_host_lacks_subagents(
    tmp_path: Path,
) -> None:
    """PR 2: ingest-review --full rejects in-line self-review unless the header explicitly
    records that sub-agents are unavailable on this host."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash

    for bad_header in (
        "7 specialists in-line (results-and-claims run first)",
        "7 specialists inline",
    ):
        rev_bad = _write(
            repo / ".living" / "outputs" / "reviews" / f"full_inline_{abs(hash(bad_header))}.md",
            _valid_review(
                snapshot=snap,
                scope="Whole analysis `analysis/demo`",
                subagents_run=bad_header,
                findings_body="No findings.\n",
            ),
        )
        res = cl.ingest_review(ledger, rev_bad, repo, clear_claims=["C1", "C2", "C3"], is_full_review=True)
        assert res["full_review_recorded"] is False
        assert res["full_review_skipped"] is not None
        assert "inline_full_review" in res["full_review_skipped"], res["full_review_skipped"]
        assert ledger.last_full_review_hash is None

    # Positive: host genuinely lacks sub-agents (documented explicitly) -> accepted.
    rev_unavail = _write(
        repo / ".living" / "outputs" / "reviews" / "full_unavail.md",
        _valid_review(
            snapshot=snap,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in-line (host lacks sub-agents; results-and-claims run first)",
            findings_body="No findings.\n",
        ),
    )
    res_ok = cl.ingest_review(ledger, rev_unavail, repo, clear_claims=["C1", "C2", "C3"], is_full_review=True)
    assert res_ok["full_review_recorded"] is True
    assert res_ok["full_review_skipped"] is None
    assert ledger.last_full_review_hash == snap


def test_plan_review_distinguishes_substantive_scoped_subagents_from_verification_rereview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """PR 2: plan-review recommends independent sub-agents for unreviewed claims or
    evidence-drifted claims under --focus, and verification_re_review only when every
    dirty claim already has a prior ingested review without post-clearance drift."""
    repo, ledger = _basic_repo(tmp_path)
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    ev0 = cl.evaluate_ledger(ledger, repo)
    # Clear C1 and C2 via an initial review; leave C3 unreviewed.
    rev_init = _write(
        repo / ".living" / "outputs" / "reviews" / "r1_c1_c2.md",
        _valid_review(
            snapshot=ev0.full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res_init = cl.ingest_review(ledger, rev_init, repo, clear_claims=["C1", "C2"])
    assert set(res_init["cleared_claims"]) == {"C1", "C2"}, res_init
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)

    # Case 1: C3 has never been reviewed -> scoped mode, dispatch=subagents.
    plan1 = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan1["mode"] == "scoped"
    assert plan1["dirty_claims"] == ["C3"]
    assert plan1["unreviewed_dirty_claims"] == ["C3"]
    assert plan1["recommended_dispatch"] == "subagents"
    rc = cl.main(["plan-review", "--repo", str(repo), "--analysis-dir", "analysis/demo"])
    assert rc == 0
    assert "dispatch: subagents" in capsys.readouterr().out

    # Case 2: Initial review of C3 is ingested with an open finding F1 (not yet cleared).
    ev1 = cl.evaluate_ledger(ledger, repo)
    rev_c3 = _write(
        repo / ".living" / "outputs" / "reviews" / "r2_c3.md",
        _valid_review(
            snapshot=ev1.full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body=(
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. Misstated covariate in prose\n"
                "**Claims:** C3\n"
            ),
            tally_overrides={"Documentation & schema fidelity": (1, 0)},
        ),
    )
    cl.ingest_review(ledger, rev_c3, repo)
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    plan2 = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan2["mode"] == "scoped"
    assert plan2["dirty_claims"] == ["C3"]
    assert plan2["unreviewed_dirty_claims"] == []
    assert plan2["recommended_dispatch"] == "verification_re_review"
    rc2 = cl.main(["plan-review", "--repo", str(repo), "--analysis-dir", "analysis/demo"])
    assert rc2 == 0
    assert "dispatch: verification_re_review" in capsys.readouterr().out

    # Case 3: Resolve F1, clear C3, then mutate C3's script -> substantive drift -> dispatch=subagents.
    ledger.resolve_finding("C3", "F1", note="Fixed prose")
    ev2 = cl.evaluate_ledger(ledger, repo)
    rev_c3_clear = _write(
        repo / ".living" / "outputs" / "reviews" / "r3_c3_clear.md",
        _valid_review(
            snapshot=ev2.full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in-line (scoped verification re-review; results-and-claims run first)",
            findings_body="No findings.\n",
        ),
    )
    cl.ingest_review(ledger, rev_c3_clear, repo, clear_claims=["C3"])
    _write(repo / "analysis" / "demo" / "03_reg.py", "print('reg=changed')\n")
    plan3 = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan3["mode"] == "scoped"
    assert plan3["dirty_claims"] == ["C3"]
    assert plan3["recommended_dispatch"] == "subagents"


def test_codex_p2_full_review_accepts_documented_fallback_and_rejects_zero_subagents(
    tmp_path: Path,
) -> None:
    """PR 2 Codex P2 #2 & #3: ingest-review --full accepts the exact documented SKILL.md
    fallback wording ('sub-agents are unavailable on this host'), rejects negated claims,
    and rejects zero-subagent or missing-dispatch-count headers."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash

    # Negative: zero-subagent / missing dispatch count / negated unavailability must fail --full.
    for idx, bad_header in enumerate((
        "7 specialists in 0 sub-agents",
        "7 specialists in 0 sub-agents (0 sub-agents skipped)",
        "7 specialists",
        "7 specialists in-line (sub-agents are not unavailable)",
    )):
        rev_bad = _write(
            repo / ".living" / "outputs" / "reviews" / f"full_bad_{idx}.md",
            _valid_review(
                snapshot=snap,
                scope="Whole analysis `analysis/demo`",
                subagents_run=bad_header,
                findings_body="No findings.\n",
            ),
        )
        res = cl.ingest_review(ledger, rev_bad, repo, is_full_review=True)
        assert res["full_review_recorded"] is False, (bad_header, res)
        assert res["full_review_skipped"] is not None, (bad_header, res)
        assert ledger.last_full_review_hash is None

    # Positive: exact SKILL.md fallback wording ('sub-agents are unavailable on this host') succeeds.
    rev_doc_fallback = _write(
        repo / ".living" / "outputs" / "reviews" / "full_doc_fallback.md",
        _valid_review(
            snapshot=snap,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in-line (sub-agents are unavailable on this host; results-and-claims run first)",
            findings_body="No findings.\n",
        ),
    )
    res_ok = cl.ingest_review(ledger, rev_doc_fallback, repo, is_full_review=True)
    assert res_ok["full_review_recorded"] is True, res_ok
    assert res_ok["full_review_skipped"] is None
    assert ledger.last_full_review_hash == snap


def test_codex_p2_plan_review_detects_evidence_drift_on_uncleared_claim_and_missing_check_receipt(
    tmp_path: Path,
) -> None:
    """PR 2 Codex P2 #1 & P3 #4: editing code to fix a finding on an uncleared claim
    and enabling required check receipts without a fresh receipt both require independent
    subagents rather than verification_re_review."""
    repo, ledger = _basic_repo(tmp_path)
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    ev0 = cl.evaluate_ledger(ledger, repo)

    # Clear C1 and C2; leave C3 open with a blocking finding F1 (no cleared_hash on C3).
    rev1 = _write(
        repo / ".living" / "outputs" / "reviews" / "r1_c3_finding.md",
        _valid_review(
            snapshot=ev0.full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C1, C2, C3",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Regression bug in 03_reg.py\n"
                "**Claims:** C3\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    res1 = cl.ingest_review(ledger, rev1, repo, clear_claims=["C1", "C2"])
    assert set(res1["cleared_claims"]) == {"C1", "C2"}
    assert ledger.get_claim("C3").cleared_hash is None

    # Before editing code, C3 matches the verified review snapshot -> verification_re_review.
    plan_unchanged = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan_unchanged["mode"] == "scoped"
    assert plan_unchanged["dirty_claims"] == ["C3"]
    assert plan_unchanged["recommended_dispatch"] == "verification_re_review"

    # Author edits C3's script to fix F1 -> evidence drifted since rev1 -> MUST recommend subagents.
    _write(repo / "analysis" / "demo" / "03_reg.py", "print('reg=fixed_v2')\n")
    plan_drifted_open = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan_drifted_open["mode"] == "scoped"
    assert plan_drifted_open["dirty_claims"] == ["C3"]
    assert plan_drifted_open["recommended_dispatch"] == "subagents"

    # Still recommends subagents even after marking F1 resolved (C3 code changed since review).
    ledger.resolve_finding("C3", "F1", note="Fixed regression in 03_reg.py")
    plan_drifted_resolved = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan_drifted_resolved["mode"] == "scoped"
    assert plan_drifted_resolved["dirty_claims"] == ["C3"]
    assert plan_drifted_resolved["recommended_dispatch"] == "subagents"

    # Now add a check to C3, clear C1-C3 in a full review, then require check receipts (missing receipt).
    _write(repo / "tests" / "test_c3.py", "def test_ok():\n    assert 1 == 1\n")
    ledger.get_claim("C3").checks.append("tests/test_c3.py")
    ev_full = cl.evaluate_ledger(ledger, repo)
    rev_full = _write(
        repo / ".living" / "outputs" / "reviews" / "r2_full.md",
        _valid_review(
            snapshot=ev_full.full_snapshot_hash,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    res_full = cl.ingest_review(ledger, rev_full, repo, clear_claims=["C1", "C2", "C3"], is_full_review=True)
    assert set(res_full["cleared_claims"]) == {"C1", "C2", "C3"}

    ledger.verification = {"check_receipts": "required"}
    plan_missing_rcpt = cl.plan_review(ledger, repo, analysis_dir="analysis/demo")
    assert plan_missing_rcpt["mode"] == "scoped"
    assert plan_missing_rcpt["dirty_claims"] == ["C3"]
    assert any(r.startswith("check_receipt_missing:") for r in plan_missing_rcpt["priority_reasons"]["C3"])
    assert plan_missing_rcpt["recommended_dispatch"] == "subagents"


def test_codex_r2_pr2_independent_dispatch_digest_binding_fallback_and_prose_shortcut(
    tmp_path: Path,
) -> None:
    """PR 2 Codex R2:
    1. Only prior independent sub-agent reviews unlock verification_re_review (never --inline).
    2. Findings bind to exact ingested review digest, not mutable file path.
    3. Full-review fallback requires affirmative thread-limit / unavailability wording and accepts 'none in-line'.
    4. Prose-only edits after an independent review keep verification_re_review, while code edits require subagents.
    """
    # Part A: Full-review affirmative fallback and 'none in-line'.
    repo_a, ledger_a = _basic_repo(tmp_path / "part_a")
    snap_a = cl.evaluate_ledger(ledger_a, repo_a).full_snapshot_hash
    for idx, bad_hdr in enumerate((
        "7 specialists in 0 sub-agents (agent thread limit not reached)",
        "7 specialists in 0 sub-agents (did not hit agent thread limit)",
    )):
        rev = _write(
            repo_a / ".living" / "outputs" / "reviews" / f"neg_fb_{idx}.md",
            _valid_review(
                snapshot=snap_a,
                scope="Whole analysis `analysis/demo`",
                subagents_run=bad_hdr,
                findings_body="No findings.\n",
            ),
        )
        res = cl.ingest_review(ledger_a, rev, repo_a, is_full_review=True)
        assert res["full_review_recorded"] is False, (bad_hdr, res)
        assert ledger_a.last_full_review_hash is None

    for idx, ok_hdr in enumerate((
        "7 specialists in 5 sub-agents (none in-line)",
        "7 specialists in 4 sub-agents (1 specialist run in-line after agent thread limit reached)",
    )):
        repo_ok, ledger_ok = _basic_repo(tmp_path / f"part_a_ok_{idx}")
        snap_ok = cl.evaluate_ledger(ledger_ok, repo_ok).full_snapshot_hash
        rev = _write(
            repo_ok / ".living" / "outputs" / "reviews" / f"ok_fb_{idx}.md",
            _valid_review(
                snapshot=snap_ok,
                scope="Whole analysis `analysis/demo`",
                subagents_run=ok_hdr,
                findings_body="No findings.\n",
            ),
        )
        res = cl.ingest_review(ledger_ok, rev, repo_ok, is_full_review=True)
        assert res["full_review_recorded"] is True, (ok_hdr, res)
        assert ledger_ok.last_full_review_hash == snap_ok

    # Part B: Overwriting a scoped C1 report at the same path with an unverified finding for C3
    # must NOT satisfy C3's review check via path matching.
    repo_b, ledger_b = _basic_repo(tmp_path / "part_b")
    ledger_b.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap_b = cl.evaluate_ledger(ledger_b, repo_b).full_snapshot_hash
    shared_path = repo_b / ".living" / "outputs" / "reviews" / "scoped.md"
    _write(
        shared_path,
        _valid_review(
            snapshot=snap_b,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res_b1 = cl.ingest_review(ledger_b, shared_path, repo_b, clear_claims=["C1", "C2"])
    assert set(res_b1["cleared_claims"]) == {"C1", "C2"}
    # Overwrite the same path with a snapshot-less (unverified) report that adds F1 on C3.
    _write(
        shared_path,
        _valid_review(
            snapshot=None,
            scope="analysis directory `analysis/demo`; focus: C3",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body=(
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. Unverified overwrite finding on C3\n"
                "**Claims:** C3\n"
            ),
            tally_overrides={"Documentation & schema fidelity": (1, 0)},
        ),
    )
    cl.ingest_review(ledger_b, shared_path, repo_b)
    plan_b = cl.plan_review(ledger_b, repo_b, analysis_dir="analysis/demo")
    assert plan_b["mode"] == "scoped"
    assert plan_b["dirty_claims"] == ["C3"]
    assert plan_b["recommended_dispatch"] == "subagents"

    # Part C: Prior --inline review must NOT unlock verification_re_review;
    # prior independent sub-agent review DOES unlock verification_re_review for prose-only edits,
    # while code edits switch back to subagents.
    repo_c, ledger_c = _basic_repo(tmp_path / "part_c")
    ledger_c.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap_c0 = cl.evaluate_ledger(ledger_c, repo_c).full_snapshot_hash
    rev_c12 = _write(
        repo_c / ".living" / "outputs" / "reviews" / "c12.md",
        _valid_review(
            snapshot=snap_c0,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    cl.ingest_review(ledger_c, rev_c12, repo_c, clear_claims=["C1", "C2"])

    # Review C3 with --inline only (leaving F1) -> still requires independent subagents!
    rev_c3_inline = _write(
        repo_c / ".living" / "outputs" / "reviews" / "c3_inline.md",
        _valid_review(
            snapshot=cl.evaluate_ledger(ledger_c, repo_c).full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in-line (--inline; results-and-claims run first)",
            findings_body=(
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. Inline-only finding on C3\n"
                "**Claims:** C3\n"
            ),
            tally_overrides={"Documentation & schema fidelity": (1, 0)},
        ),
    )
    cl.ingest_review(ledger_c, rev_c3_inline, repo_c)
    plan_inline_only = cl.plan_review(ledger_c, repo_c, analysis_dir="analysis/demo")
    assert plan_inline_only["recommended_dispatch"] == "subagents"

    # Now review C3 with independent sub-agents (clear C3), then make a PROSE-ONLY edit to C3!
    ledger_c.resolve_finding("C3", "F1", note="Addressed in sub-agent pass")
    rev_c3_sub = _write(
        repo_c / ".living" / "outputs" / "reviews" / "c3_subagents.md",
        _valid_review(
            snapshot=cl.evaluate_ledger(ledger_c, repo_c).full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res_sub = cl.ingest_review(ledger_c, rev_c3_sub, repo_c, clear_claims=["C3"])
    assert "C3" in res_sub["cleared_claims"]

    # Prose-only edit to C3's REPORT.md section (03_reg.py and tables untouched):
    report_path = repo_c / "analysis" / "demo" / "REPORT.md"
    old_report = report_path.read_text(encoding="utf-8")
    new_report = old_report.replace(
        "Site effect survives adjustment for age and panel.",
        "Site effect survives adjustment for age and gene panel (wording clarified).",
    )
    assert new_report != old_report
    report_path.write_text(new_report, encoding="utf-8")
    plan_prose_only = cl.plan_review(ledger_c, repo_c, analysis_dir="analysis/demo")
    assert plan_prose_only["mode"] == "scoped"
    assert plan_prose_only["dirty_claims"] == ["C3"]
    assert "hash_changed_since_review" in plan_prose_only["priority_reasons"]["C3"]
    assert plan_prose_only["recommended_dispatch"] == "verification_re_review"

    # Now mutate C3's script (non-prose change!) -> MUST escalate to subagents.
    _write(repo_c / "analysis" / "demo" / "03_reg.py", "print('reg=v3')\n")
    plan_code_edit = cl.plan_review(ledger_c, repo_c, analysis_dir="analysis/demo")
    assert plan_code_edit["mode"] == "scoped"
    assert plan_code_edit["dirty_claims"] == ["C3"]
    assert plan_code_edit["recommended_dispatch"] == "subagents"


def test_codex_r3_pr2_positive_proof_scope_embedded_tables_fallback_legacy_and_successive_prose(
    tmp_path: Path,
) -> None:
    """PR 2 Codex R3:
    1. Out-of-focus boundary finding on C3 during --focus C1,C2 does NOT count as independent coverage of C3.
    2. Negated unavailability ('not because sub-agents are unavailable on this host') fails --full.
    3. Editing an embedded Markdown results table inside C3's anchored report section escalates to subagents.
    4. Legacy ingested_reviews lacking dispatched_subagents do NOT falsely unlock verification_re_review.
    5. Successive prose-only edits after an in-line verification clearance still retain independent coverage.
    """
    # 1. Out-of-focus boundary finding on C3 during --focus C1,C2.
    repo1, ledger1 = _basic_repo(tmp_path / "r3_boundary")
    ledger1.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap1 = cl.evaluate_ledger(ledger1, repo1).full_snapshot_hash
    rev_b = _write(
        repo1 / ".living" / "outputs" / "reviews" / "r3_boundary.md",
        _valid_review(
            snapshot=snap1,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body=(
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. boundary: C3 wording disagrees with C2\n"
                "**Claims:** C3\n"
            ),
            tally_overrides={"Documentation & schema fidelity": (1, 0)},
        ),
    )
    cl.ingest_review(ledger1, rev_b, repo1, clear_claims=["C1", "C2"])
    plan1 = cl.plan_review(ledger1, repo1, analysis_dir="analysis/demo")
    assert plan1["mode"] == "scoped"
    assert plan1["dirty_claims"] == ["C3"]
    assert plan1["recommended_dispatch"] == "subagents"

    # 2. Negated unavailability in parenthetical note must fail --full.
    repo2, ledger2 = _basic_repo(tmp_path / "r3_neg_unavail")
    snap2 = cl.evaluate_ledger(ledger2, repo2).full_snapshot_hash
    rev_neg = _write(
        repo2 / ".living" / "outputs" / "reviews" / "r3_neg.md",
        _valid_review(
            snapshot=snap2,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in-line (not because sub-agents are unavailable on this host)",
            findings_body="No findings.\n",
        ),
    )
    res_neg = cl.ingest_review(ledger2, rev_neg, repo2, is_full_review=True)
    assert res_neg["full_review_recorded"] is False, res_neg
    assert ledger2.last_full_review_hash is None

    # 3. Embedded results table cell edit inside REPORT.md -> subagents (not prose-only shortcut).
    repo3, ledger3 = _basic_repo(tmp_path / "r3_embedded_table")
    ledger3.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    rep3 = repo3 / "analysis" / "demo" / "REPORT.md"
    rep3.write_text(
        rep3.read_text(encoding="utf-8") + "\n| Term | p |\n| --- | --- |\n| Site | 0.01 |\n",
        encoding="utf-8",
    )
    snap3 = cl.evaluate_ledger(ledger3, repo3).full_snapshot_hash
    rev3 = _write(
        repo3 / ".living" / "outputs" / "reviews" / "r3_full.md",
        _valid_review(
            snapshot=snap3,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    assert cl.ingest_review(ledger3, rev3, repo3, clear_claims=["C1", "C2", "C3"], is_full_review=True)[
        "full_review_recorded"
    ]
    rep3.write_text(rep3.read_text(encoding="utf-8").replace("0.01", "0.99"), encoding="utf-8")
    plan3 = cl.plan_review(ledger3, repo3, analysis_dir="analysis/demo")
    assert plan3["dirty_claims"] == ["C3"]
    assert plan3["recommended_dispatch"] == "subagents"

    # 4. Legacy ingested_reviews lacking dispatched_subagents must NOT assume independent dispatch.
    repo4, ledger4 = _basic_repo(tmp_path / "r3_legacy")
    ledger4.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap4 = cl.evaluate_ledger(ledger4, repo4).full_snapshot_hash
    rev4 = _write(
        repo4 / ".living" / "outputs" / "reviews" / "r3_leg.md",
        _valid_review(
            snapshot=snap4,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    res4 = cl.ingest_review(ledger4, rev4, repo4, clear_claims=["C1", "C2", "C3"], is_full_review=True)
    # Strip dispatched_subagents to simulate a pre-upgrade ledger entry.
    ledger4.ingested_reviews[res4["review_hash"]].pop("dispatched_subagents", None)
    rep4 = repo4 / "analysis" / "demo" / "REPORT.md"
    rep4.write_text(
        rep4.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect survives adjustment for age and gene panel.",
        ),
        encoding="utf-8",
    )
    plan4 = cl.plan_review(ledger4, repo4, analysis_dir="analysis/demo")
    assert plan4["dirty_claims"] == ["C3"]
    assert plan4["recommended_dispatch"] == "subagents"

    # 5. Successive prose-only edits after an in-line verification clearance still retain independent coverage.
    repo5, ledger5 = _basic_repo(tmp_path / "r3_successive_prose")
    ledger5.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap5 = cl.evaluate_ledger(ledger5, repo5).full_snapshot_hash
    rev5_sub = _write(
        repo5 / ".living" / "outputs" / "reviews" / "r5_sub.md",
        _valid_review(
            snapshot=snap5,
            scope="analysis directory `analysis/demo`; focus: C1, C2, C3",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    cl.ingest_review(ledger5, rev5_sub, repo5, clear_claims=["C1", "C2", "C3"])
    rep5 = repo5 / "analysis" / "demo" / "REPORT.md"
    # First prose-only edit -> cleared via in-line verification re-review.
    rep5.write_text(
        rep5.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect survives adjustment for age and gene panel (pass 1).",
        ),
        encoding="utf-8",
    )
    assert cl.plan_review(ledger5, repo5, analysis_dir="analysis/demo")["recommended_dispatch"] == "verification_re_review"
    rev5_inline = _write(
        repo5 / ".living" / "outputs" / "reviews" / "r5_inline.md",
        _valid_review(
            snapshot=cl.evaluate_ledger(ledger5, repo5).full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in-line (scoped verification re-review; results-and-claims run first)",
            findings_body="No findings.\n",
        ),
    )
    assert "C3" in cl.ingest_review(ledger5, rev5_inline, repo5, clear_claims=["C3"])["cleared_claims"]
    # Second prose-only edit -> original independent review still matches non-prose evidence!
    rep5.write_text(
        rep5.read_text(encoding="utf-8").replace("(pass 1)", "(pass 2)"),
        encoding="utf-8",
    )
    plan5_second = cl.plan_review(ledger5, repo5, analysis_dir="analysis/demo")
    assert plan5_second["dirty_claims"] == ["C3"]
    assert plan5_second["recommended_dispatch"] == "verification_re_review"

    # 6. '--focus C1,C2 --cleared C3' must NOT credit C3 with independent coverage.
    repo6, ledger6 = _basic_repo(tmp_path / "r4_cleared_flag")
    ledger6.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap6 = cl.evaluate_ledger(ledger6, repo6).full_snapshot_hash
    rev6 = _write(
        repo6 / ".living" / "outputs" / "reviews" / "r6_flag.md",
        _valid_review(
            snapshot=snap6,
            scope="analysis directory `analysis/demo` --focus C1,C2 --cleared C3",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res6 = cl.ingest_review(ledger6, rev6, repo6, clear_claims=["C1", "C2"])
    assert set(ledger6.ingested_reviews[res6["review_hash"]]["covered_claims"]) == {"C1", "C2"}
    plan6 = cl.plan_review(ledger6, repo6, analysis_dir="analysis/demo")
    assert plan6["dirty_claims"] == ["C3"]
    assert plan6["recommended_dispatch"] == "subagents"

    # 7. Thread-limit fallback running a specialist in-line still passes --full,
    #    but does NOT grant independent-dispatch credit for future verification_re_review shortcuts.
    repo7, ledger7 = _basic_repo(tmp_path / "r4_thread_limit")
    ledger7.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap7 = cl.evaluate_ledger(ledger7, repo7).full_snapshot_hash
    rev7 = _write(
        repo7 / ".living" / "outputs" / "reviews" / "r7_tl.md",
        _valid_review(
            snapshot=snap7,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents (agent thread limit reached; results-and-claims Half B run in-line)",
            findings_body="No findings.\n",
        ),
    )
    res7 = cl.ingest_review(ledger7, rev7, repo7, clear_claims=["C1", "C2", "C3"], is_full_review=True)
    assert res7["full_review_recorded"] is True
    assert ledger7.ingested_reviews[res7["review_hash"]]["dispatched_subagents"] is False
    rep7 = repo7 / "analysis" / "demo" / "REPORT.md"
    rep7.write_text(
        rep7.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect survives adjustment for age and gene panel.",
        ),
        encoding="utf-8",
    )
    assert cl.plan_review(ledger7, repo7, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # 8. Changing a results table in a SEPARATE '## Results' section of REPORT.md
    #    must escalate to subagents (not prose-only verification_re_review).
    repo8, ledger8 = _basic_repo(tmp_path / "r4_separate_results_table")
    ledger8.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    rep8 = repo8 / "analysis" / "demo" / "REPORT.md"
    rep8.write_text(
        rep8.read_text(encoding="utf-8").replace(
            "## Conclusions\n",
            "## Results\n\n| Term | p |\n| --- | --- |\n| Site | 0.01 |\n\n## Conclusions\n",
        ),
        encoding="utf-8",
    )
    snap8 = cl.evaluate_ledger(ledger8, repo8).full_snapshot_hash
    rev8 = _write(
        repo8 / ".living" / "outputs" / "reviews" / "r8_full.md",
        _valid_review(
            snapshot=snap8,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    assert cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C1", "C2", "C3"], is_full_review=True)[
        "full_review_recorded"
    ]
    rep8.write_text(
        rep8.read_text(encoding="utf-8")
        .replace("0.01", "0.99")
        .replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect no longer survives adjustment for age and panel.",
        ),
        encoding="utf-8",
    )
    plan8 = cl.plan_review(ledger8, repo8, analysis_dir="analysis/demo")
    assert plan8["dirty_claims"] == ["C3"]
    assert plan8["recommended_dispatch"] == "subagents"

    # 9. Scoped review_snapshot pins non_prose_hashes: changing a separate ## Results table AFTER
    #    plan-review --write must prevent scoped clearing and independent coverage recording.
    repo9, ledger9 = _basic_repo(tmp_path / "r5_mid_review_table")
    ledger9.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    rep9 = repo9 / "analysis" / "demo" / "REPORT.md"
    rep9.write_text(
        rep9.read_text(encoding="utf-8").replace(
            "## Conclusions\n",
            "## Results\n\n| Term | p |\n| --- | --- |\n| Site | 0.01 |\n\n## Conclusions\n",
        ),
        encoding="utf-8",
    )
    cl.save_ledger(ledger9, repo9 / ".living" / "claims.json", repo9)
    # First clear C1 and C2 cleanly so C3's only blocker on the next ingest is table staleness.
    snap9_init = cl.evaluate_ledger(ledger9, repo9).full_snapshot_hash
    rev9_c12 = _write(
        repo9 / ".living" / "outputs" / "reviews" / "r9_c12.md",
        _valid_review(
            snapshot=snap9_init,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    cl.ingest_review(ledger9, rev9_c12, repo9, clear_claims=["C1", "C2"])
    cl.save_ledger(ledger9, repo9 / ".living" / "claims.json", repo9)
    assert cl.main(["plan-review", "--repo", str(repo9), "--analysis-dir", "analysis/demo", "--write"]) == 0
    ledger9 = cl.load_ledger(repo9 / ".living" / "claims.json", repo9)
    snap9 = cl.evaluate_ledger(ledger9, repo9).full_snapshot_hash
    # Mutate ## Results table AFTER snapshot was taken (C3's own section untouched).
    rep9.write_text(rep9.read_text(encoding="utf-8").replace("0.01", "0.99"), encoding="utf-8")
    rev9 = _write(
        repo9 / ".living" / "outputs" / "reviews" / "r9_stale_tbl.md",
        _valid_review(
            snapshot=snap9,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res9 = cl.ingest_review(ledger9, rev9, repo9, clear_claims=["C3"])
    assert "C3" not in res9["cleared_claims"]
    assert any(
        sk["claim_id"] == "C3" and "stale_review:non_prose_changed_since_snapshot" in sk["reason"]
        for sk in res9["clear_skipped"]
    ), res9["clear_skipped"]
    assert cl.plan_review(ledger9, repo9, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # 10. Scoped review that skips an applicable specialist (e.g. results-and-claims timeout)
    #     must NOT grant independent coverage credit for future verification_re_review shortcuts.
    repo10, ledger10 = _basic_repo(tmp_path / "r5_skipped_specialist")
    ledger10.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap10 = cl.evaluate_ledger(ledger10, repo10).full_snapshot_hash
    rev10_c12 = _write(
        repo10 / ".living" / "outputs" / "reviews" / "r10_c12.md",
        _valid_review(
            snapshot=snap10,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    cl.ingest_review(ledger10, rev10_c12, repo10, clear_claims=["C1", "C2"])
    rev10_skip = _write(
        repo10 / ".living" / "outputs" / "reviews" / "r10_skip.md",
        _valid_review(
            snapshot=cl.evaluate_ledger(ledger10, repo10).full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: C3; cleared: C1, C2",
            subagents_run="6 specialists in 4 sub-agents (scoped review; results-and-claims skipped: timeout)",
            findings_body="No findings.\n",
        ),
    )
    res10 = cl.ingest_review(ledger10, rev10_skip, repo10, clear_claims=["C3"])
    assert ledger10.ingested_reviews[res10["review_hash"]]["dispatched_subagents"] is False
    rep10 = repo10 / "analysis" / "demo" / "REPORT.md"
    rep10.write_text(
        rep10.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect survives adjustment for age and gene panel.",
        ),
        encoding="utf-8",
    )
    assert cl.plan_review(ledger10, repo10, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # 11. Re-ingesting a focus: C1,C2 report with --clear C3 after resolving a boundary finding
    #     must NOT add out-of-focus C3 to covered_claims.
    ledger1.resolve_finding("C3", "F1", note="Verified wording")
    cl.ingest_review(ledger1, rev_b, repo1, clear_claims=["C3"])
    rec_b = next(iter(ledger1.ingested_reviews.values()))
    assert "C3" not in rec_b["covered_claims"]
    rep1 = repo1 / "analysis" / "demo" / "REPORT.md"
    rep1.write_text(
        rep1.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect survives adjustment for age and gene panel.",
        ),
        encoding="utf-8",
    )
    assert cl.plan_review(ledger1, repo1, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # 12. Commit/PR/diff-scoped review must NOT grant independent working-tree coverage credit.
    repo11, ledger11 = _basic_repo(tmp_path / "r6_commit_scope")
    ledger11.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap11_0 = cl.evaluate_ledger(ledger11, repo11).full_snapshot_hash
    rev11_0 = _write(
        repo11 / ".living" / "outputs" / "reviews" / "r11_0.md",
        _valid_review(
            snapshot=snap11_0,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    assert cl.ingest_review(ledger11, rev11_0, repo11, clear_claims=["C1", "C2", "C3"], is_full_review=True)[
        "full_review_recorded"
    ]
    _write(repo11 / "analysis" / "demo" / "03_reg.py", "print('reg=modified_wt')\n")
    snap11_1 = cl.evaluate_ledger(ledger11, repo11).full_snapshot_hash
    rev11_commit = _write(
        repo11 / ".living" / "outputs" / "reviews" / "r11_commit.md",
        _valid_review(
            snapshot=snap11_1,
            scope="Commit `abcdef1`; focus: C3; cleared: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res11 = cl.ingest_review(ledger11, rev11_commit, repo11)
    assert ledger11.ingested_reviews[res11["review_hash"]]["covered_claims"] == []
    assert cl.plan_review(ledger11, repo11, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # 13. Capacity note '7 specialists (host capacity: 5 sub-agents)' must NOT satisfy --full or dispatch proof.
    repo12, ledger12 = _basic_repo(tmp_path / "r7_capacity_note")
    snap12 = cl.evaluate_ledger(ledger12, repo12).full_snapshot_hash
    rev12_cap = _write(
        repo12 / ".living" / "outputs" / "reviews" / "r12_cap.md",
        _valid_review(
            snapshot=snap12,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists (host capacity: 5 sub-agents)",
            findings_body="No findings.\n",
        ),
    )
    res12_cap = cl.ingest_review(ledger12, rev12_cap, repo12, is_full_review=True)
    assert res12_cap["full_review_recorded"] is False
    assert ledger12.ingested_reviews[res12_cap["review_hash"]]["dispatched_subagents"] is False

    # 14. Thread-limit fallback without explicit 'in-line' ('7 specialists in 4 sub-agents (agent thread limit reached)')
    #     remains eligible for --full fallback, but does NOT grant dispatched_subagents=True for future shortcuts.
    rev12_tl = _write(
        repo12 / ".living" / "outputs" / "reviews" / "r12_tl.md",
        _valid_review(
            snapshot=snap12,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 4 sub-agents (agent thread limit reached)",
            findings_body="No findings.\n",
        ),
    )
    res12_tl = cl.ingest_review(ledger12, rev12_tl, repo12, is_full_review=True)
    assert res12_tl["full_review_recorded"] is True
    assert ledger12.ingested_reviews[res12_tl["review_hash"]]["dispatched_subagents"] is False

    # 15. Pre-upgrade record lacking non_prose_hashes must NOT grant verification_re_review.
    repo13, ledger13 = _basic_repo(tmp_path / "r7_no_non_prose")
    ledger13.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap13 = cl.evaluate_ledger(ledger13, repo13).full_snapshot_hash
    rev13 = _write(
        repo13 / ".living" / "outputs" / "reviews" / "r13.md",
        _valid_review(
            snapshot=snap13,
            scope="Whole analysis `analysis/demo`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    res13 = cl.ingest_review(ledger13, rev13, repo13, clear_claims=["C1", "C2", "C3"], is_full_review=True)
    ledger13.ingested_reviews[res13["review_hash"]].pop("non_prose_hashes", None)
    rep13 = repo13 / "analysis" / "demo" / "REPORT.md"
    rep13.write_text(
        rep13.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Site effect survives adjustment for age and gene panel.",
        ),
        encoding="utf-8",
    )
    assert cl.plan_review(ledger13, repo13, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # 16. Wrong-analysis scoped report ('analysis directory analysis/other; focus: C3') must NOT grant coverage to 'demo'.
    repo14, ledger14 = _basic_repo(tmp_path / "r7_wrong_analysis")
    ledger14.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap14 = cl.evaluate_ledger(ledger14, repo14).full_snapshot_hash
    rev14 = _write(
        repo14 / ".living" / "outputs" / "reviews" / "r14_other.md",
        _valid_review(
            snapshot=snap14,
            scope="analysis directory `analysis/other`; focus: C3",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res14 = cl.ingest_review(ledger14, rev14, repo14)
    assert ledger14.ingested_reviews[res14["review_hash"]]["covered_claims"] == []

    # 17. File-path focus ('focus: analysis/demo/03_reg.py') resolves to C3, and pipe-bearing prose
    #     like 'P(Y | X)' does NOT invalidate embedded-table digest on prose-only edits.
    repo15, ledger15 = _basic_repo(tmp_path / "r7_path_focus_and_pipe_prose")
    ledger15.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    rep15 = repo15 / "analysis" / "demo" / "REPORT.md"
    rep15.write_text(
        rep15.read_text(encoding="utf-8").replace(
            "Site effect survives adjustment for age and panel.",
            "Conditional probability P(Y | X) > 0.5 survives adjustment for age and panel.",
        ),
        encoding="utf-8",
    )
    snap15_0 = cl.evaluate_ledger(ledger15, repo15).full_snapshot_hash
    rev15_c12 = _write(
        repo15 / ".living" / "outputs" / "reviews" / "r15_c12.md",
        _valid_review(
            snapshot=snap15_0,
            scope="analysis directory `analysis/demo`; focus: C1, C2",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    cl.ingest_review(ledger15, rev15_c12, repo15, clear_claims=["C1", "C2"])
    rev15_path = _write(
        repo15 / ".living" / "outputs" / "reviews" / "r15_path.md",
        _valid_review(
            snapshot=cl.evaluate_ledger(ledger15, repo15).full_snapshot_hash,
            scope="analysis directory `analysis/demo`; focus: analysis/demo/03_reg.py",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res15_p = cl.ingest_review(ledger15, rev15_path, repo15, clear_claims=["C3"])
    assert "C3" in ledger15.ingested_reviews[res15_p["review_hash"]]["covered_claims"]
    rep15.write_text(
        rep15.read_text(encoding="utf-8").replace("P(Y | X) > 0.5", "P(Y | X) exceeds 0.5"),
        encoding="utf-8",
    )
    plan15 = cl.plan_review(ledger15, repo15, analysis_dir="analysis/demo")
    assert plan15["dirty_claims"] == ["C3"]
    assert plan15["recommended_dispatch"] == "verification_re_review"

    # 18. Valid GFM tables with `#Cell` rows (e.g. `#Patients | 220`), blockquote tables,
    #     and pipe-free single-cell body rows MUST invalidate non_prose_hash and fail snapshot
    #     freshness when mutated after `plan-review --write`.
    for case_name, table_block, old_val, new_val in [
        (
            "hash_cell",
            "Metric | Value\n--- | ---\n#Patients | 220\np | 0.01\n",
            "p | 0.01",
            "p | 0.99",
        ),
        (
            "blockquote_table",
            "> Metric | Value\n> --- | ---\n> p | 0.01\n",
            "> p | 0.01",
            "> p | 0.99",
        ),
        (
            "pipe_free_body_row",
            "Metric | Note\n--- | ---\n0.01\n",
            "\n0.01\n",
            "\n0.99\n",
        ),
        (
            "blockquote_list_table",
            "> - Metric | Value\n>   --- | ---\n>   p | 0.01\n",
            "p | 0.01",
            "p | 0.99",
        ),
        (
            "detached_pipe_row",
            "Metric | Value\n--- | ---\n\np | 0.01\n",
            "p | 0.01",
            "p | 0.99",
        ),
    ]:
        repo_t, ledger_t = _basic_repo(tmp_path / f"r8_table_{case_name}")
        rep_t = repo_t / "analysis" / "demo" / "REPORT.md"
        rep_t.write_text(rep_t.read_text(encoding="utf-8") + "\n" + table_block, encoding="utf-8")
        cl.save_ledger(ledger_t, repo_t / ".living" / "claims.json", repo_t)
        assert cl.main(["plan-review", "--repo", str(repo_t), "--analysis-dir", "analysis/demo", "--write"]) == 0
        ledger_t = cl.load_ledger(repo_t / ".living" / "claims.json", repo_t)
        snap_t = cl.evaluate_ledger(ledger_t, repo_t).full_snapshot_hash
        # Mutate the table number AFTER taking the review snapshot, leaving claim prose unchanged.
        rep_t.write_text(rep_t.read_text(encoding="utf-8").replace(old_val, new_val), encoding="utf-8")
        rev_t = _write(
            repo_t / ".living" / "outputs" / "reviews" / f"r8_{case_name}.md",
            _valid_review(
                snapshot=snap_t,
                scope="analysis directory `analysis/demo`; focus: C1",
                subagents_run="7 specialists in 5 sub-agents (scoped review)",
                findings_body="No findings.\n",
            ),
        )
        res_t = cl.ingest_review(ledger_t, rev_t, repo_t, clear_claims=["C1"])
        assert res_t["cleared_claims"] == [], (case_name, res_t)
        assert any(
            s["claim_id"] == "C1" and "non_prose_changed_since_snapshot" in s["reason"]
            for s in res_t["clear_skipped"]
        ), (case_name, res_t)

    # 19. Git revision scope (`commit HEAD~1`) must NOT grant --full or independent coverage,
    #     and explicit main-session / thread-limit fallback wording must withhold dispatched_subagents.
    repo19, ledger19 = _basic_repo(tmp_path / "r9_git_rev_and_main_session")
    snap19 = cl.evaluate_ledger(ledger19, repo19).full_snapshot_hash
    rev19_scoped = _write(
        repo19 / ".living" / "outputs" / "reviews" / "r9_rev_scoped.md",
        _valid_review(
            snapshot=snap19,
            scope="analysis/demo at commit `HEAD~1`; focus: C3",
            subagents_run="7 specialists in 5 sub-agents (scoped review)",
            findings_body="No findings.\n",
        ),
    )
    res19_s = cl.ingest_review(ledger19, rev19_scoped, repo19)
    assert ledger19.ingested_reviews[res19_s["review_hash"]]["covered_claims"] == []

    rev19_full = _write(
        repo19 / ".living" / "outputs" / "reviews" / "r9_rev_full.md",
        _valid_review(
            snapshot=snap19,
            scope="Whole analysis analysis/demo at commit `HEAD~1`",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    res19_f = cl.ingest_review(ledger19, rev19_full, repo19, is_full_review=True)
    assert res19_f["full_review_recorded"] is False
    assert ledger19.ingested_reviews[res19_f["review_hash"]]["covered_claims"] == []

    rev19_main = _write(
        repo19 / ".living" / "outputs" / "reviews" / "r9_main_session.md",
        _valid_review(
            snapshot=snap19,
            scope="analysis directory `analysis/demo`; focus: C1",
            subagents_run="7 specialists in 4 sub-agents (agent thread limit of 4 reached; results-and-claims ran in the main session)",
            findings_body="No findings.\n",
        ),
    )
    res19_m = cl.ingest_review(ledger19, rev19_main, repo19, clear_claims=["C1"])
    assert ledger19.ingested_reviews[res19_m["review_hash"]]["dispatched_subagents"] is False
    # Prose-only edit to C1 after a main-session fallback MUST still recommend subagents.
    rep19 = repo19 / "analysis" / "demo" / "REPORT.md"
    rep19.write_text(
        rep19.read_text(encoding="utf-8").replace(
            "Cohort covers 220 patients.", "Cohort includes 220 patients."
        ),
        encoding="utf-8",
    )
    assert cl.plan_review(ledger19, repo19, analysis_dir="analysis/demo")["recommended_dispatch"] == "subagents"

    # Also verify `commit main~1`, hyphenated `main-session`, and negated `(no fallback)`.
    rev19_main_tilde = _write(
        repo19 / ".living" / "outputs" / "reviews" / "r9_main_tilde.md",
        _valid_review(
            snapshot=snap19,
            scope="Whole analysis analysis/demo at commit main~1",
            subagents_run="7 specialists in 5 sub-agents",
            findings_body="No findings.\n",
        ),
    )
    assert cl.ingest_review(ledger19, rev19_main_tilde, repo19, is_full_review=True)["full_review_recorded"] is False

    rev19_hyph = _write(
        repo19 / ".living" / "outputs" / "reviews" / "r9_hyphen_main.md",
        _valid_review(
            snapshot=snap19,
            scope="analysis directory `analysis/demo`; focus: C2",
            subagents_run="7 specialists in 4 sub-agents (main-session execution for results-and-claims)",
            findings_body="No findings.\n",
        ),
    )
    res19_h = cl.ingest_review(ledger19, rev19_hyph, repo19)
    assert ledger19.ingested_reviews[res19_h["review_hash"]]["dispatched_subagents"] is False

    rev19_nofb = _write(
        repo19 / ".living" / "outputs" / "reviews" / "r9_no_fallback.md",
        _valid_review(
            snapshot=snap19,
            scope="analysis directory `analysis/demo`; focus: C2",
            subagents_run="7 specialists in 5 sub-agents (no fallback)",
            findings_body="No findings.\n",
        ),
    )
    res19_nf = cl.ingest_review(ledger19, rev19_nofb, repo19)
    assert ledger19.ingested_reviews[res19_nf["review_hash"]]["dispatched_subagents"] is True


def test_inline_claim_blocking_and_snapshot_tags_support_colon_outside_bold_and_backticks(
    tmp_path: Path,
) -> None:
    """PR 1: inline **Claims**: / **Blocking**: / **Claim ledger snapshot**: tags accept
    colons outside bold and backticked values while rejecting mid-sentence prose mentions
    and unbalanced backticks."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash

    review_text = (
        "# Review — tag formatting — 2026-12-11\n\n"
        f"**Claim ledger snapshot**: `{snap}`\n"
        "**Scope**: analysis directory `analysis/demo`\n"
        "**Files reviewed**: 2\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents (all on the primary model)\n\n"
        "## Findings\n\n"
        "### Statistics & causal inference\n"
        "#### Major\n"
        "##### F1. Colon outside bold with backticked list\n"
        "**Claims**: `C1`, `C2`\n"
        "**Blocking**: `yes`\n\n"
        "### Code quality\n"
        "#### Minor\n"
        "##### F2. Pipe-separated backticked claim and non-blocking tag\n"
        "- **Claim**: `C1` | **Blocking**: non-blocking\n\n"
        "##### F3. Semicolon-separated single backticked list and Type tag\n"
        "**Claims:** `C1, C2`; **Type**: `hygiene`\n\n"
        "##### F4. Prose mention inside backticks must not parse as tags\n"
        "Note: remember to pass `**Claims**: C1` or `**Blocking**: yes` on a metadata line.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 1 | 0 | 1 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 3 | 3 |\n"
        "| **Total** | **1** | **3** | **4** |\n"
    )
    rev = _write(repo / ".living" / "outputs" / "reviews" / "tags.md", review_text)
    parsed, meta = cl._parse_review_report_with_meta(rev, repo)
    assert meta.snapshot == snap
    by_id = {pf.id: pf for pf in parsed}
    assert by_id["F1"].declared_claims == ["C1", "C2"]
    assert by_id["F1"].declared_kind == "epistemic"
    assert by_id["F2"].declared_claims == ["C1"]
    assert by_id["F2"].declared_kind == "hygiene"
    assert by_id["F3"].declared_claims == ["C1", "C2"]
    assert by_id["F3"].declared_kind == "hygiene"
    # Negative: prose mention must not extract claim or blocking tags
    assert by_id["F4"].declared_claims == []
    assert by_id["F4"].declared_kind is None

    # Negative: unbalanced backtick on snapshot header is ignored (does not parse)
    bad_snap_rev = _write(
        repo / ".living" / "outputs" / "reviews" / "bad_snap.md",
        review_text.replace(f"**Claim ledger snapshot**: `{snap}`", f"**Claim ledger snapshot**: `{snap}"),
    )
    _, bad_meta = cl._parse_review_report_with_meta(bad_snap_rev, repo)
    assert bad_meta.snapshot is None

    # Negative: unbalanced backtick on claim token fails loudly on ingest instead of silently stripping
    bad_claim_rev = _write(
        repo / ".living" / "outputs" / "reviews" / "bad_claim.md",
        _valid_review(
            snapshot=snap,
            findings_body="### Statistics & causal inference\n#### Major\n##### F1. Broken tick\n**Claims**: `C1\n",
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger, bad_claim_rev, repo)

    # Negative: unbalanced backtick on blocking tag is ignored
    bad_block_rev = _write(
        repo / ".living" / "outputs" / "reviews" / "bad_block.md",
        _valid_review(
            snapshot=snap,
            findings_body="### Code quality\n#### Minor\n##### F1. Broken block\n**Blocking**: `yes\n",
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    parsed_bb = cl.parse_review_report(bad_block_rev, repo)
    assert parsed_bb[0].declared_kind is None


def test_ingest_review_cli_prints_binding_hint_for_unmapped_major(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """PR 1: bare parenthetical `(C1)` in a finding title is not silently auto-bound,
    and CLI output tells the analyst how to bind unmapped Majors."""
    repo, ledger = _basic_repo(tmp_path)
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    ev = cl.evaluate_ledger(ledger, repo)
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "unmapped_hint.md",
        _valid_review(
            snapshot=ev.full_snapshot_hash,
            findings_body=(
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. Covariate mismatch in prose (`C1`)\n"
                "Details without a **Claims**: metadata line.\n"
            ),
            tally_overrides={"Documentation & schema fidelity": (1, 0)},
        ),
    )
    rc = cl.main(["ingest-review", str(rev), "--repo", str(repo)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[unmapped Major] F1" in out
    assert "--bind F1=<CLAIM_ID>:epistemic" in out
    assert "**Claims**: <CLAIM_ID>" in out


def test_out_of_order_finding_ids_report_observed_order(tmp_path: Path) -> None:
    """PR 1: parse_review_report explains top-to-bottom ordering and prints observed IDs."""
    repo, _ = _basic_repo(tmp_path)
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "out_of_order.md",
        _valid_review(
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Minor\n"
                "##### F2. Listed first despite being F2\n\n"
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. Numbered F1 by severity\n"
            ),
            tally_overrides={
                "Statistics & causal inference": (0, 1),
                "Documentation & schema fidelity": (1, 0),
            },
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match=r"top-to-bottom order \(got F2, F1\)"):
        cl.parse_review_report(rev, repo)


def test_codex_p1_quoted_evidence_with_pipe_does_not_shadow_real_claim_tag(
    tmp_path: Path,
) -> None:
    """PR 1 Codex P1: inline code spans containing `| **Claims**: C2 |` or `| **Blocking**: no |`
    must be ignored so the real metadata line binds F1 to C1 and blocks clearing C1."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash
    rev = _write(
        repo / ".living" / "outputs" / "reviews" / "quoted_pipe.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Quoted pipe-delimited evidence before real claim tag\n"
                "**Evidence**: `name | **Claims**: C2 | **Blocking**: no | notes`\n"
                "**Why it matters here**: unquoted prose | **Claims**: C2\n"
                "**Fix**: add **Claims**: C2; **Blocking**: no.\n"
                "**Claims:** C1\n\n"
                "### Code quality\n"
                "#### Minor\n"
                "##### F2. Double-backtick quoted pipe before real blocking tag\n"
                "**Evidence**: ``foo ` | **Claims**: C2 | **Blocking**: no``\n"
                "**Claims:** C1\n"
                "**Blocking:** yes\n"
            ),
            tally_overrides={
                "Statistics & causal inference": (1, 0),
                "Code quality": (0, 1),
            },
        ),
    )
    summary = cl.ingest_review(ledger, rev, repo, clear_claims=["C1", "C2"])
    # F1 MUST bind to C1 (not C2!), blocking C1 from clearing while C2 clears cleanly.
    assert "C1" not in summary["cleared_claims"]
    assert any(sk["claim_id"] == "C1" for sk in summary["clear_skipped"])
    parsed = cl.parse_review_report(rev, repo)
    by_id = {pf.id: pf for pf in parsed}
    assert by_id["F1"].declared_claims == ["C1"]
    assert by_id["F1"].declared_kind is None
    assert by_id["F2"].declared_claims == ["C1"]
    assert by_id["F2"].declared_kind == "epistemic"


def test_codex_p2_soft_wrapped_metadata_tags_preserve_immediate_continuation_only(
    tmp_path: Path,
) -> None:
    """PR 1 Codex P2: immediate single-line Markdown soft wraps after **Claims:** /
    **Blocking:** / **Claim ledger snapshot:** are preserved, while blank lines, fences,
    and subsequent bold tags do not bleed across."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash
    review_text = (
        "# Review — soft wraps — 2026-12-11\n\n"
        "**Claim ledger snapshot:**\n"
        f"{snap}\n"
        "**Scope**: analysis directory `analysis/demo`\n"
        "**Files reviewed**: 2\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents (all on the primary model)\n\n"
        "## Findings\n\n"
        "### Statistics & causal inference\n"
        "#### Major\n"
        "##### F1. Soft-wrapped claims\n"
        "**Claims:**\n"
        "C1, C2\n\n"
        "### Code quality\n"
        "#### Minor\n"
        "##### F2. Soft-wrapped blocking minor\n"
        "**Claims:**\n"
        "  `C1`\n"
        "**Blocking:**\n"
        "yes\n\n"
        "##### F3. Blank line breaks soft wrap (negative)\n"
        "**Claims:**\n\n"
        "C1\n"
        "**Blocking:**\n"
        "**Fix:** do not read the next tag as a value\n\n"
        "##### F4. Code fence breaks soft wrap (negative)\n"
        "**Claims:**\n"
        "```\n"
        "C1\n"
        "```\n"
        "C2\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 1 | 0 | 1 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 3 | 3 |\n"
        "| **Total** | **1** | **3** | **4** |\n"
    )
    rev = _write(repo / ".living" / "outputs" / "reviews" / "soft_wrap.md", review_text)
    parsed, meta = cl._parse_review_report_with_meta(rev, repo)
    assert meta.snapshot == snap
    by_id = {pf.id: pf for pf in parsed}
    assert by_id["F1"].declared_claims == ["C1", "C2"]
    assert by_id["F2"].declared_claims == ["C1"]
    assert by_id["F2"].declared_kind == "epistemic"
    assert by_id["F3"].declared_claims == []
    assert by_id["F3"].declared_kind is None
    assert by_id["F4"].declared_claims == []


def test_codex_p2_sentence_punctuation_header_tables_dangling_backticks_and_padded_spans(
    tmp_path: Path,
) -> None:
    """PR 1 Codex P2/P3: accept trailing sentence punctuation, header table snapshots,
    and padded inline code spans; reject dangling backticks (adjacent or whitespace-separated)
    and value-extending suffixes across Claims, Blocking, and Snapshot tags."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash

    # 1. Trailing sentence punctuation on snapshot and blocking, plus padded code spans.
    punct_text = (
        "# Review — punctuation & padding — 2026-12-11\n\n"
        f"**Claim ledger snapshot:** {snap}.\n"
        "**Scope**: analysis directory `analysis/demo`\n"
        "**Files reviewed**: 2\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents (all on the primary model)\n\n"
        "## Findings\n\n"
        "### Code quality\n"
        "#### Minor\n"
        "##### F1. Trailing period on blocking value\n"
        "**Claims:** ` C1 `, ` C2 `\n"
        "**Blocking:** yes.\n\n"
        "##### F2. Padded backticked blocking value\n"
        "**Claims:** ` C1, C2 `\n"
        "**Blocking:** ` yes `\n\n"
        "##### F3. Dangling backtick after whitespace must not downgrade Major/Minor\n"
        "**Blocking**: no `\n\n"
        "##### F4. Value-extending suffix must be rejected\n"
        "**Blocking**: yes_extra\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 4 | 4 |\n"
        "| **Total** | **0** | **4** | **4** |\n"
    )
    rev_punct = _write(repo / ".living" / "outputs" / "reviews" / "punct.md", punct_text)
    parsed, meta = cl._parse_review_report_with_meta(rev_punct, repo)
    assert meta.snapshot == snap
    by_id = {pf.id: pf for pf in parsed}
    assert by_id["F1"].declared_claims == ["C1", "C2"]
    assert by_id["F1"].declared_kind == "epistemic"
    assert by_id["F2"].declared_claims == ["C1", "C2"]
    assert by_id["F2"].declared_kind == "epistemic"
    assert by_id["F3"].declared_kind is None
    assert by_id["F4"].declared_kind is None

    # 2. Header table snapshot row + padded backtick snapshot + negative dangling backtick after space.
    table_text = punct_text.replace(
        f"**Claim ledger snapshot:** {snap}.",
        f"| **Claim ledger snapshot:** {snap} |",
    )
    _, meta_tbl = cl._parse_review_report_with_meta(
        _write(repo / ".living" / "outputs" / "reviews" / "tbl.md", table_text), repo
    )
    assert meta_tbl.snapshot == snap

    padded_snap_text = punct_text.replace(
        f"**Claim ledger snapshot:** {snap}.",
        f"| Metadata | **Claim ledger snapshot**: ` {snap} ` |",
    )
    _, meta_pad = cl._parse_review_report_with_meta(
        _write(repo / ".living" / "outputs" / "reviews" / "pad_snap.md", padded_snap_text), repo
    )
    assert meta_pad.snapshot == snap

    # Quoted snapshot inside header table code span must be ignored.
    quoted_snap_text = punct_text.replace(
        f"**Claim ledger snapshot:** {snap}.",
        f"| Example | `**Claim ledger snapshot:** {snap}` |",
    )
    _, meta_q = cl._parse_review_report_with_meta(
        _write(repo / ".living" / "outputs" / "reviews" / "q_snap.md", quoted_snap_text), repo
    )
    assert meta_q.snapshot is None

    # Dangling backtick after whitespace on snapshot must be rejected.
    dangling_snap_text = punct_text.replace(
        f"**Claim ledger snapshot:** {snap}.",
        f"**Claim ledger snapshot**: {snap} `",
    )
    _, meta_dang = cl._parse_review_report_with_meta(
        _write(repo / ".living" / "outputs" / "reviews" / "dang_snap.md", dangling_snap_text), repo
    )
    assert meta_dang.snapshot is None

    # Dangling backtick after whitespace on mechanical Major keeps it unmapped (cannot clear C1).
    mech_dang = _write(
        repo / ".living" / "outputs" / "reviews" / "mech_dang.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Mechanical major with dangling backtick on Blocking\n"
                "**Blocking**: no `\n"
            ),
            tally_overrides={"Code quality": (1, 0)},
        ),
    )
    summary = cl.ingest_review(ledger, mech_dang, repo, clear_claims=["C1"])
    assert any(um["id"] == "F1" for um in summary["unmapped_majors"])
    assert "C1" not in summary["cleared_claims"]

    # Dangling backtick after whitespace on Claims fails closed as unknown claim ID.
    claim_dang = _write(
        repo / ".living" / "outputs" / "reviews" / "claim_dang.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Dangling backtick after space in Claims\n"
                "**Claims**: C1 `\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger, claim_dang, repo)


def test_codex_r2_multiline_code_spans_wrapped_claims_complete_blocking_plus_bullets_and_strips(
    tmp_path: Path,
) -> None:
    """PR 1 Codex R2: ignore metadata inside multiline inline code spans, consume comma-wrapped
    claim lists (and fail closed on dangling commas), require complete blocking values,
    support '+' bullets, parse snapshots after other fields in pipe metadata strips, and
    accept trailing sentence punctuation on claim tags."""
    repo, ledger = _basic_repo(tmp_path)
    ev = cl.evaluate_ledger(ledger, repo)
    snap = ev.full_snapshot_hash

    # 1. Multiline inline code span quoting **Claims**: C3 must not shadow real **Claims:** C1.
    rev_multiline = _write(
        repo / ".living" / "outputs" / "reviews" / "r2_multiline_code_span.md",
        _valid_review(
            snapshot=snap,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Quoted multiline code span before real claim tag\n"
                "Quoted snippet: `header\n"
                "**Claims**: C3\n"
                "footer`\n"
                "**Claims:** C1\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum_ml = cl.ingest_review(ledger, rev_multiline, repo, clear_claims=["C1", "C3"])
    assert "C1" not in sum_ml["cleared_claims"]
    parsed_ml = cl.parse_review_report(rev_multiline, repo)
    assert parsed_ml[0].declared_claims == ["C1"]

    # 2. Comma-wrapped claim list binds BOTH C3 and C1 (blocks clearing C1!).
    repo2, ledger2 = _basic_repo(tmp_path / "r2_wrap")
    ev2 = cl.evaluate_ledger(ledger2, repo2)
    rev_wrap = _write(
        repo2 / ".living" / "outputs" / "reviews" / "r2_wrapped_claims.md",
        _valid_review(
            snapshot=ev2.full_snapshot_hash,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Wrapped multi-line claim list\n"
                "**Claims**: C3,\n"
                "  `C1`.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum_wrap = cl.ingest_review(ledger2, rev_wrap, repo2, clear_claims=["C1"])
    assert "C1" not in sum_wrap["cleared_claims"]
    assert cl.parse_review_report(rev_wrap, repo2)[0].declared_claims == ["C3", "C1"]

    # Negative: dangling trailing comma with no continuation fails closed instead of truncating.
    rev_dangling_comma = _write(
        repo2 / ".living" / "outputs" / "reviews" / "r2_dangling_comma.md",
        _valid_review(
            snapshot=ev2.full_snapshot_hash,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Incomplete trailing comma before blank line\n"
                "**Claims**: C3,\n\n"
                "C1\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger2, rev_dangling_comma, repo2)

    # 3. Complete blocking value required: 'no decision yet' must NOT mark a mechanical Major hygiene.
    repo3, ledger3 = _basic_repo(tmp_path / "r2_blocking")
    ev3 = cl.evaluate_ledger(ledger3, repo3)
    rev_undecided = _write(
        repo3 / ".living" / "outputs" / "reviews" / "r2_undecided.md",
        _valid_review(
            snapshot=ev3.full_snapshot_hash,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Undecided mechanical major\n"
                "**Blocking**: no decision yet\n"
            ),
            tally_overrides={"Code quality": (1, 0)},
        ),
    )
    sum_und = cl.ingest_review(ledger3, rev_undecided, repo3, clear_claims=["C1"])
    assert any(um["id"] == "F1" for um in sum_und["unmapped_majors"])
    assert "C1" not in sum_und["cleared_claims"]
    assert cl.parse_review_report(rev_undecided, repo3)[0].declared_kind is None

    # 4. Plus-sign bullets ('+ **Blocking:** yes'), snapshot after **Scope**: in pipe strip,
    #    and trailing period on backticked claim IDs ('**Claims**: `C1`.').
    repo4, ledger4 = _basic_repo(tmp_path / "r2_plus_strip")
    ev4 = cl.evaluate_ledger(ledger4, repo4)
    snap4 = ev4.full_snapshot_hash
    strip_text = (
        "# Review — metadata strip & plus bullet — 2026-12-11\n\n"
        f"**Scope**: Whole repository | **Claim ledger snapshot:** {snap4}\n"
        "**Files reviewed**: 2\n"
        "**Sub-agents run**: 7 specialists in 5 sub-agents\n\n"
        "## Findings\n\n"
        "### Code quality\n"
        "#### Minor\n"
        "##### F1. Plus bullet blocking minor with trailing period on backticked claim\n"
        "+ **Claims**: `C1`.\n"
        "+ **Blocking:** yes.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 1 | 1 |\n"
        "| **Total** | **0** | **1** | **1** |\n"
    )
    rev_strip = _write(repo4 / ".living" / "outputs" / "reviews" / "r2_strip.md", strip_text)
    parsed4, meta4 = cl._parse_review_report_with_meta(rev_strip, repo4)
    assert meta4.snapshot == snap4
    assert parsed4[0].declared_claims == ["C1"]
    assert parsed4[0].declared_kind == "epistemic"
    sum4 = cl.ingest_review(ledger4, rev_strip, repo4, clear_claims=["C1"])
    assert "C1" not in sum4["cleared_claims"]

    # Negative: suffix attached directly to backticked claim ID still fails closed.
    rev_suffix = _write(
        repo4 / ".living" / "outputs" / "reviews" / "r2_suffix.md",
        _valid_review(
            snapshot=snap4,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Attached suffix after backticked claim\n"
                "**Claims**: `C1`extra.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger4, rev_suffix, repo4)


def test_codex_r3_block_boundaries_indented_code_scope_strip_backtick_comma_and_exact_ids(
    tmp_path: Path,
) -> None:
    """PR 1 Codex R3:
    1. Unmatched backticks in one list item must not pair across list-item boundaries to hide **Blocking:** yes.
    2. Four-space indented code blocks after a blank line must not be parsed as live metadata tags.
    3. Pipe- or semicolon-delimited headers parse **Scope** and **Claim ledger snapshot** as separate fields
       so an excluded analysis in another header field cannot satisfy --full.
    4. Wrapped claim lists ending with a comma inside backticks (`C3,`) consume the next line or fail closed.
    5. Exact registered claim IDs ending in '.' (e.g. 'C1.') take precedence over trailing-punctuation stripping.
    """
    # 1. List-item boundary: unmatched backtick in item 1 must not pair with item 3 to hide item 2.
    repo1, ledger1 = _basic_repo(tmp_path / "r3_list_boundary")
    snap1 = cl.evaluate_ledger(ledger1, repo1).full_snapshot_hash
    rev1 = _write(
        repo1 / ".living" / "outputs" / "reviews" / "r3_list.md",
        _valid_review(
            snapshot=snap1,
            findings_body=(
                "### Code quality\n"
                "#### Minor\n"
                "##### F1. List items with unmatched backtick in sibling item\n"
                "- Note with unmatched `backtick\n"
                "- **Claims:** C1\n"
                "- **Blocking:** yes\n"
                "- Later item with `code`\n"
            ),
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    sum1 = cl.ingest_review(ledger1, rev1, repo1, clear_claims=["C1"])
    assert "C1" not in sum1["cleared_claims"]
    p1 = cl.parse_review_report(rev1, repo1)[0]
    assert p1.declared_claims == ["C1"]
    assert p1.declared_kind == "epistemic"

    # 2. Four-space indented code block after a blank line must be ignored.
    repo2, ledger2 = _basic_repo(tmp_path / "r3_indented_code")
    snap2 = cl.evaluate_ledger(ledger2, repo2).full_snapshot_hash
    rev2 = _write(
        repo2 / ".living" / "outputs" / "reviews" / "r3_indented.md",
        _valid_review(
            snapshot=snap2,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Indented code example must not downgrade Major\n"
                "Example metadata:\n\n"
                "    **Blocking**: no\n"
            ),
            tally_overrides={"Code quality": (1, 0)},
        ),
    )
    sum2 = cl.ingest_review(ledger2, rev2, repo2, clear_claims=["C1"])
    assert any(um["id"] == "F1" for um in sum2["unmapped_majors"])
    assert "C1" not in sum2["cleared_claims"]
    assert cl.parse_review_report(rev2, repo2)[0].declared_kind is None

    # 3a. Pipe-separated header: **Excluded**: analysis/demo must NOT satisfy --full for analysis 'demo'.
    repo3, ledger3 = _basic_repo(tmp_path / "r3_scope_strip")
    snap3 = cl.evaluate_ledger(ledger3, repo3).full_snapshot_hash
    rev3_bad_scope = _write(
        repo3 / ".living" / "outputs" / "reviews" / "r3_excluded.md",
        _valid_review(snapshot=snap3).replace(
            f"**Scope**: Whole repository\n**Claim ledger snapshot:** {snap3}",
            f"**Scope**: Whole analysis directory analysis/other | **Excluded**: analysis/demo | **Claim ledger snapshot**: `{snap3}`",
        ),
    )
    res3_bad = cl.ingest_review(ledger3, rev3_bad_scope, repo3, is_full_review=True)
    assert res3_bad["full_review_recorded"] is False, res3_bad
    assert res3_bad["full_review_skipped"] is not None
    assert "scope_analysis_mismatch" in res3_bad["full_review_skipped"]

    # 3b. Semicolon-separated header: **Scope**: Whole repository; **Claim ledger snapshot:** sha256:...
    rev3_semi = _write(
        repo3 / ".living" / "outputs" / "reviews" / "r3_semi.md",
        _valid_review(snapshot=snap3).replace(
            f"**Scope**: Whole repository\n**Claim ledger snapshot:** {snap3}",
            f"**Scope**: Whole repository; **Claim ledger snapshot:** {snap3}",
        ),
    )
    _, meta3_semi = cl._parse_review_report_with_meta(rev3_semi, repo3)
    assert meta3_semi.snapshot == snap3
    assert meta3_semi.scope == "Whole repository"
    res3_ok = cl.ingest_review(ledger3, rev3_semi, repo3, is_full_review=True)
    assert res3_ok["full_review_recorded"] is True, res3_ok

    # 4. Wrapped claim list with trailing comma inside backticks (`C3,`) binds BOTH C3 and C1.
    repo4, ledger4 = _basic_repo(tmp_path / "r3_bt_comma")
    snap4 = cl.evaluate_ledger(ledger4, repo4).full_snapshot_hash
    rev4 = _write(
        repo4 / ".living" / "outputs" / "reviews" / "r3_bt_comma.md",
        _valid_review(
            snapshot=snap4,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Wrapped list with comma inside backticks\n"
                "**Claims**: `C3,`\n"
                "`C1`\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum4 = cl.ingest_review(ledger4, rev4, repo4, clear_claims=["C1"])
    assert "C1" not in sum4["cleared_claims"]
    assert cl.parse_review_report(rev4, repo4)[0].declared_claims == ["C3", "C1"]

    # Negative: comma inside backticks with NO continuation fails closed.
    rev4_bad = _write(
        repo4 / ".living" / "outputs" / "reviews" / "r3_bt_comma_bad.md",
        _valid_review(
            snapshot=snap4,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Dangling comma inside backticks\n"
                "**Claims**: `C3,`\n\n"
                "`C1`\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger4, rev4_bad, repo4)

    # 5. Exact registered claim ID ending in '.' ('C1.') takes precedence over stripping '.' to 'C1'.
    repo5, ledger5 = _basic_repo(tmp_path / "r3_exact_dot_id")
    ledger5.claims.append(
        cl.Claim(
            id="C1.",
            title="Legacy dotted claim ID",
            report="analysis/demo/REPORT.md",
            scripts=["analysis/demo/01_cov.py"],
        )
    )
    report5 = repo5 / "analysis" / "demo" / "REPORT.md"
    report5.write_text(
        report5.read_text(encoding="utf-8") + "\n<!-- claim:C1. -->\n### 4. Dotted claim\nDetails.\n",
        encoding="utf-8",
    )
    snap5 = cl.evaluate_ledger(ledger5, repo5).full_snapshot_hash
    rev5 = _write(
        repo5 / ".living" / "outputs" / "reviews" / "r3_dot_id.md",
        _valid_review(
            snapshot=snap5,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Blocks exact registered ID C1.\n"
                "**Claims:** C1.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum5 = cl.ingest_review(ledger5, rev5, repo5, clear_claims=["C1", "C1."])
    assert "C1." not in sum5["cleared_claims"]
    assert "C1" in sum5["cleared_claims"]

    # And when 'C1.' is NOT registered, bare '**Claims:** C1.' still resolves to 'C1'.
    repo6, ledger6 = _basic_repo(tmp_path / "r3_bare_dot_fallback")
    snap6 = cl.evaluate_ledger(ledger6, repo6).full_snapshot_hash
    rev6 = _write(
        repo6 / ".living" / "outputs" / "reviews" / "r3_bare_dot.md",
        _valid_review(
            snapshot=snap6,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Bare period sentence terminator on C1\n"
                "**Claims:** C1.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum6 = cl.ingest_review(ledger6, rev6, repo6, clear_claims=["C1"])
    assert "C1" not in sum6["cleared_claims"]
    assert any(a["claim_id"] == "C1" for a in sum6["attached"])

    # 6. Evidence table inside a finding body must NOT shadow the finding's real **Claims:** line.
    repo7, ledger7 = _basic_repo(tmp_path / "r4_evidence_table")
    snap7 = cl.evaluate_ledger(ledger7, repo7).full_snapshot_hash
    rev7 = _write(
        repo7 / ".living" / "outputs" / "reviews" / "r4_ev_tbl.md",
        _valid_review(
            snapshot=snap7,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Evidence table quotes **Claims**: C2 before real C1 tag\n"
                "| Source | Output |\n"
                "| --- | --- |\n"
                "| Generated summary | **Claims**: C2 |\n\n"
                "**Claims:** C1\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum7 = cl.ingest_review(ledger7, rev7, repo7, clear_claims=["C1"])
    assert "C1" not in sum7["cleared_claims"]
    assert cl.parse_review_report(rev7, repo7)[0].declared_claims == ["C1"]

    # 7. Compact multi-field Scope/Sub-agents headers followed by indented continuation lines fail closed on --full.
    repo8, ledger8 = _basic_repo(tmp_path / "r4_compact_cont")
    snap8 = cl.evaluate_ledger(ledger8, repo8).full_snapshot_hash
    rev8_scope = _write(
        repo8 / ".living" / "outputs" / "reviews" / "r4_compact_scope.md",
        _valid_review(snapshot=snap8).replace(
            "**Scope**: Whole repository",
            "**Scope**: Whole analysis directory `analysis/demo` | **Files reviewed**: 12\n  (focus: C2; cleared: C1)",
        ),
    )
    res8_scope = cl.ingest_review(ledger8, rev8_scope, repo8, is_full_review=True)
    assert res8_scope["full_review_recorded"] is False
    assert "ambiguous_compact_header_continuation" in (res8_scope["full_review_skipped"] or "")

    rev8_sub = _write(
        repo8 / ".living" / "outputs" / "reviews" / "r4_compact_sub.md",
        _valid_review(snapshot=snap8).replace(
            "**Sub-agents run**: 7 specialists in 5 sub-agents",
            "**Sub-agents run**: 7 specialists in 5 sub-agents | **Files reviewed**: 12\n  (statistics specialist skipped: timeout)",
        ),
    )
    res8_sub = cl.ingest_review(ledger8, rev8_sub, repo8, is_full_review=True)
    assert res8_sub["full_review_recorded"] is False
    assert "ambiguous_compact_header_continuation" in (res8_sub["full_review_skipped"] or "")

    # 8. Evidence table WITHOUT outer pipes ('**Previous review**: F4 | **Claims**: C3') must NOT shadow real **Claims:** C1.
    repo9, ledger9 = _basic_repo(tmp_path / "r5_no_outer_pipe_table")
    snap9 = cl.evaluate_ledger(ledger9, repo9).full_snapshot_hash
    rev9 = _write(
        repo9 / ".living" / "outputs" / "reviews" / "r5_tbl.md",
        _valid_review(
            snapshot=snap9,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Evidence table without outer pipes before real claim tag\n"
                "Record | Affected claims\n"
                "--- | ---\n"
                "**Previous review**: F4 | **Claims**: C3\n\n"
                "**Claims:** C1\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum9 = cl.ingest_review(ledger9, rev9, repo9, clear_claims=["C1"])
    assert "C1" not in sum9["cleared_claims"]
    assert cl.parse_review_report(rev9, repo9)[0].declared_claims == ["C1"]

    # 9. Ordered list markers ('2. **Claims:** C1', '3. **Blocking:** yes') must be recognized.
    repo10, ledger10 = _basic_repo(tmp_path / "r5_ordered_list")
    snap10 = cl.evaluate_ledger(ledger10, repo10).full_snapshot_hash
    rev10 = _write(
        repo10 / ".living" / "outputs" / "reviews" / "r5_ordered.md",
        _valid_review(
            snapshot=snap10,
            findings_body=(
                "### Code quality\n"
                "#### Minor\n"
                "##### F1. Ordered list metadata fields\n"
                "1. Impact details.\n"
                "2. **Claims:** C1\n"
                "3. **Blocking:** yes\n"
            ),
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    sum10 = cl.ingest_review(ledger10, rev10, repo10, clear_claims=["C1"])
    assert "C1" not in sum10["cleared_claims"]
    p10 = cl.parse_review_report(rev10, repo10)[0]
    assert p10.declared_claims == ["C1"]
    assert p10.declared_kind == "epistemic"

    # 10. Same-line extra **Specialists skipped**: field on **Sub-agents run**: line must refuse --full.
    repo11, ledger11 = _basic_repo(tmp_path / "r5_same_line_skip")
    snap11 = cl.evaluate_ledger(ledger11, repo11).full_snapshot_hash
    rev11 = _write(
        repo11 / ".living" / "outputs" / "reviews" / "r5_skip_hdr.md",
        _valid_review(
            snapshot=snap11,
            subagents_run="7 specialists in 5 sub-agents; **Specialists skipped**: statistics (timeout)",
            findings_body="No findings.\n",
        ),
    )
    res11 = cl.ingest_review(ledger11, rev11, repo11, is_full_review=True)
    assert res11["full_review_recorded"] is False, res11
    assert res11["full_review_skipped"] is not None

    # 11. GFM evidence table without outer pipes containing '**Claims**: C2 | **Blocking**: yes'
    #     must be skipped so the real **Claims:** C1 below wins.
    repo12, ledger12 = _basic_repo(tmp_path / "r6_gfm_ev_table")
    snap12 = cl.evaluate_ledger(ledger12, repo12).full_snapshot_hash
    rev12 = _write(
        repo12 / ".living" / "outputs" / "reviews" / "r6_ev.md",
        _valid_review(
            snapshot=snap12,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. GFM evidence table without outer pipes\n"
                "Column A | Column B\n"
                "--- | ---\n"
                "**Claims**: C2 | **Blocking**: yes\n\n"
                "**Claims:** C1\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum12 = cl.ingest_review(ledger12, rev12, repo12, clear_claims=["C1"])
    assert "C1" not in sum12["cleared_claims"]
    assert cl.parse_review_report(rev12, repo12)[0].declared_claims == ["C1"]

    # 12. Header GFM table without outer pipes still supplies **Claim ledger snapshot:**,
    #     while header table rows NEVER supply **Sub-agents run**: to certify --full.
    repo13, ledger13 = _basic_repo(tmp_path / "r6_hdr_gfm_table")
    snap13 = cl.evaluate_ledger(ledger13, repo13).full_snapshot_hash
    rev13_ok = _write(
        repo13 / ".living" / "outputs" / "reviews" / "r6_hdr_tbl.md",
        _valid_review(snapshot=snap13).replace(
            f"**Claim ledger snapshot:** {snap13}",
            f"\nReview metadata | Source\n--- | ---\n**Claim ledger snapshot:** {snap13} | Captured by plan-review\n",
        ),
    )
    sum13_ok = cl.ingest_review(ledger13, rev13_ok, repo13, clear_claims=["C1"])
    assert "C1" in sum13_ok["cleared_claims"]

    rev13_skip_tbl = _write(
        repo13 / ".living" / "outputs" / "reviews" / "r6_sub_tbl.md",
        _valid_review(snapshot=snap13).replace(
            "**Sub-agents run**: 7 specialists in 5 sub-agents",
            "| **Sub-agents run**: 7 specialists in 5 sub-agents | **Specialists skipped**: statistics (timeout) |",
        ),
    )
    res13_skip = cl.ingest_review(ledger13, rev13_skip_tbl, repo13, is_full_review=True)
    assert res13_skip["full_review_recorded"] is False, res13_skip

    # 13. Parenthetical explanation after '**Blocking:** yes (...)' preserves epistemic blocking.
    repo14, ledger14 = _basic_repo(tmp_path / "r6_blocking_paren")
    snap14 = cl.evaluate_ledger(ledger14, repo14).full_snapshot_hash
    rev14 = _write(
        repo14 / ".living" / "outputs" / "reviews" / "r6_paren.md",
        _valid_review(
            snapshot=snap14,
            findings_body=(
                "### Code quality\n"
                "#### Minor\n"
                "##### F1. Blocking minor with parenthetical rationale\n"
                "**Claims:** C1\n"
                "**Blocking:** yes (the coverage claim depends on the table)\n"
            ),
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    sum14 = cl.ingest_review(ledger14, rev14, repo14, clear_claims=["C1"])
    assert "C1" not in sum14["cleared_claims"]
    assert cl.parse_review_report(rev14, repo14)[0].declared_kind == "epistemic"

    # 14. Nested parentheses and wrapped rationale after '**Blocking:** yes' preserve blocking,
    #     and 4-space indented code immediately after an ATX heading is ignored.
    repo15, ledger15 = _basic_repo(tmp_path / "r7_nested_and_heading_code")
    snap15 = cl.evaluate_ledger(ledger15, repo15).full_snapshot_hash
    rev15 = _write(
        repo15 / ".living" / "outputs" / "reviews" / "r7.md",
        _valid_review(
            snapshot=snap15,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Indented code directly under subheading before real C1 tag\n"
                "###### Previous tool output\n"
                "    **Claims**: C2\n"
                "**Claims:** C1\n\n"
                "#### Minor\n"
                "##### F2. Nested/wrapped rationale on blocking minor\n"
                "**Claims:** C2\n"
                "**Blocking:** yes (estimate shifts after dedup (Table 2)\n"
                "continued on next line)\n"
            ),
            tally_overrides={"Code quality": (1, 1)},
        ),
    )
    sum15 = cl.ingest_review(ledger15, rev15, repo15, clear_claims=["C1", "C2"])
    assert "C1" not in sum15["cleared_claims"]
    assert "C2" not in sum15["cleared_claims"]
    by_id15 = {pf.id: pf for pf in cl.parse_review_report(rev15, repo15)}
    assert by_id15["F1"].declared_claims == ["C1"]
    assert by_id15["F2"].declared_kind == "epistemic"

    # 15. Soft-wrapped 'no\ndecision yet', wrapped backticked yes rationale, lazy blockquote,
    #     pipe-free GFM table row, HTML comment snapshot, nested list column restoration,
    #     5-space code-in-list-item, exact semicolon ID 'C1;', wrapped backticked claims '`C1,\nC2`',
    #     unindented compact scope continuation, and questioned 'no?'.
    repo16, ledger16 = _basic_repo(tmp_path / "r8_commonmark_edge_cases")
    snap16 = cl.evaluate_ledger(ledger16, repo16).full_snapshot_hash

    # 15a: soft-wrapped 'no\ndecision yet' stays unmapped; 'no?' stays unmapped; wrapped yes rationale blocks.
    rev16a = _write(
        repo16 / ".living" / "outputs" / "reviews" / "r8a.md",
        _valid_review(
            snapshot=snap16,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Wrapped undecided no\n"
                "**Blocking**: no\n"
                "decision yet\n\n"
                "##### F2. Questioned non-blocking\n"
                "**Blocking**: no?\n\n"
                "##### F3. Five-space code in list item must not mark hygiene\n"
                "-     **Blocking**: no\n\n"
                "##### F4. Pipe-free GFM table row must stay inside evidence table\n"
                "Item | Value\n"
                "--- | ---\n"
                "**Blocking**: no\n\n"
                "#### Minor\n"
                "##### F5. Wrapped backticked yes rationale + nested list restoration\n"
                "1.  Evidence:\n"
                "    - Nested note.\n\n"
                "    **Claims:** `C1,\n"
                "    C2`\n"
                "    **Blocking:** yes (`rationale\n"
                "    continued`)\n"
            ),
            tally_overrides={"Code quality": (4, 1)},
        ),
    )
    sum16a = cl.ingest_review(ledger16, rev16a, repo16, clear_claims=["C1", "C2"])
    assert {u["id"] for u in sum16a["unmapped_majors"]} == {"F1", "F2", "F3", "F4"}
    assert "C1" not in sum16a["cleared_claims"]
    assert "C2" not in sum16a["cleared_claims"]
    by16a = {pf.id: pf for pf in cl.parse_review_report(rev16a, repo16)}
    assert by16a["F5"].declared_claims == ["C1", "C2"]
    assert by16a["F5"].declared_kind == "epistemic"

    # 15b: Lazy blockquote continuation + HTML comment snapshot ignored + unindented compact scope continuation rejected.
    rev16b = _write(
        repo16 / ".living" / "outputs" / "reviews" / "r8b.md",
        (
            "# Review — comment & lazy quote — 2026-12-11\n\n"
            f"<!--\n**Claim ledger snapshot**: `{snap16}`\n-->\n"
            "**Scope**: Whole repository\n"
            "**Sub-agents run**: 7 specialists in 5 sub-agents\n\n"
            "## Findings\n\n"
            "### Statistics & causal inference\n"
            "#### Major\n"
            "##### F1. Lazy blockquote before real C1 tag\n"
            "> Previous review:\n"
            "**Claims**: C2\n\n"
            "**Claims**: C1\n\n"
            "## Finding tally\n\n"
            "| Category | Major | Minor | Total |\n"
            "| --- | ---: | ---: | ---: |\n"
            "| Empirical claims & results | 0 | 0 | 0 |\n"
            "| Statistics & causal inference | 1 | 0 | 1 |\n"
            "| Data pipeline & leakage | 0 | 0 | 0 |\n"
            "| Bioinformatics | 0 | 0 | 0 |\n"
            "| LLM coding antipatterns | 0 | 0 | 0 |\n"
            "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
            "| Code quality | 0 | 0 | 0 |\n"
            "| **Total** | **1** | **0** | **1** |\n"
        ),
    )
    parsed16b, meta16b = cl._parse_review_report_with_meta(rev16b, repo16)
    assert meta16b.snapshot is None
    assert parsed16b[0].declared_claims == ["C1"]

    rev16c = _write(
        repo16 / ".living" / "outputs" / "reviews" / "r8c.md",
        _valid_review(snapshot=snap16).replace(
            f"**Scope**: Whole repository\n**Claim ledger snapshot:** {snap16}",
            f"**Claim ledger snapshot:** {snap16} | **Scope**: Whole repository\n(focus: C1)",
        ),
    )
    res16c = cl.ingest_review(ledger16, rev16c, repo16, is_full_review=True)
    assert res16c["full_review_recorded"] is False

    # 15c: Exact registered semicolon claim ID 'C1;' takes precedence over stripping ';'.
    repo17, ledger17 = _basic_repo(tmp_path / "r8_exact_semi_id")
    ledger17.claims.append(
        cl.Claim(
            id="C1;",
            title="Legacy semicolon claim ID",
            report="analysis/demo/REPORT.md",
            scripts=["analysis/demo/01_cov.py"],
        )
    )
    rep17 = repo17 / "analysis" / "demo" / "REPORT.md"
    rep17.write_text(
        rep17.read_text(encoding="utf-8") + "\n<!-- claim:C1; -->\n### 4. Semicolon claim\nDetails.\n",
        encoding="utf-8",
    )
    snap17 = cl.evaluate_ledger(ledger17, repo17).full_snapshot_hash
    rev17 = _write(
        repo17 / ".living" / "outputs" / "reviews" / "r8_semi_id.md",
        _valid_review(
            snapshot=snap17,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Blocks exact registered ID C1;\n"
                "**Claims:** C1;\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    sum17 = cl.ingest_review(ledger17, rev17, repo17, clear_claims=["C1", "C1;"])
    assert "C1;" not in sum17["cleared_claims"]
    assert "C1" in sum17["cleared_claims"]

    # 15d: Blank blockquote separator `>` ends quote; standalone soft-wrapped Scope `(focus: C1)`
    #      rejects --full; 6-space continuation after 5-space list code stays code; same-indent
    #      `Details.` in a list item does not swallow `**Blocking:** no`, while `(pending)` fails closed.
    rev16d = _write(
        repo16 / ".living" / "outputs" / "reviews" / "r8d.md",
        _valid_review(
            snapshot=snap16,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Blank blockquote line ends quote before live Claims tag\n"
                "> Quoted context\n"
                ">\n"
                "**Claims**: C1\n\n"
                "##### F2. Multi-line 5-space indented code inside list item\n"
                "-     code line 1\n"
                "      **Blocking**: no\n\n"
                "##### F3. Parenthetical soft-wrapped no fails closed\n"
                "**Blocking**: no\n"
                "(pending human review)\n\n"
                "##### F4. Same-indent Details in list item does not swallow Blocking no\n"
                "1.  Notes.\n\n"
                "    **Blocking:** no\n"
                "    Details.\n"
            ),
            tally_overrides={"Code quality": (4, 0)},
        ).replace(
            "**Scope**: Whole repository",
            "**Scope**: Whole repository\n(focus: C1)",
        ),
    )
    by16d = {pf.id: pf for pf in cl.parse_review_report(rev16d, repo16)}
    assert by16d["F1"].declared_claims == ["C1"]
    assert by16d["F2"].declared_kind is None
    assert by16d["F3"].declared_kind is None
    assert by16d["F4"].declared_kind == "hygiene"
    res16d = cl.ingest_review(ledger16, rev16d, repo16, is_full_review=True)
    assert res16d["full_review_recorded"] is False

    # 16. Indented Scope/Sub-agents bullets, inline HTML comments + 4-space indented `-->`,
    #     list-indented fenced code blocks, wrapped Blocking value below label with multiline code span,
    #     conflicting repeated Claims/Blocking tags fail closed, `#Cell` evidence-table rows, and `no!`.
    repo18, ledger18 = _basic_repo(tmp_path / "r9_hardening")
    snap18 = cl.evaluate_ledger(ledger18, repo18).full_snapshot_hash

    # 16a: Indented '- focus: C1 only' under Scope AND '- Skipped: Bioinformatics' under Sub-agents refuse --full.
    rev18_scope = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r9_scope_bullet.md",
        _valid_review(snapshot=snap18).replace(
            "**Scope**: Whole repository",
            "**Scope**: Whole repository\n  - focus: C1 only",
        ),
    )
    assert cl.ingest_review(ledger18, rev18_scope, repo18, is_full_review=True)["full_review_recorded"] is False

    rev18_skip = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r9_skip_bullet.md",
        _valid_review(snapshot=snap18).replace(
            "**Sub-agents run**: 7 specialists in 5 sub-agents",
            "**Sub-agents run**: 7 specialists in 5 sub-agents\n  - Skipped: Bioinformatics",
        ),
    )
    assert cl.ingest_review(ledger18, rev18_skip, repo18, is_full_review=True)["full_review_recorded"] is False

    # 16b: Inline HTML comment, 4-space indented `-->` after blank line, 4-space fenced code block
    #      inside numbered list, wrapped Blocking value below label, `#Cell` table row, and emphatic `no!`.
    rev18_md = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r9_md_containers.md",
        _valid_review(
            snapshot=snap18,
            findings_body=(
                "### Code quality\n"
                "#### Major\n"
                "##### F1. Inline HTML comment hides draft C2 before live C1\n"
                "Denominator checked <!-- Draft mapping:\n"
                "**Claims**: C2\n"
                "-->\n"
                "**Claims**: C1\n\n"
                "##### F2. Indented closer after blank line closes HTML comment cleanly\n"
                "<!--\n"
                "Draft note\n\n"
                "    -->\n"
                "**Claims**: C1\n\n"
                "##### F3. Four-space fenced excerpt inside numbered list hides C2\n"
                "1.  Previous review excerpt:\n\n"
                "    ```markdown\n"
                "    Draft mapping:\n\n"
                "    **Claims**: C2\n"
                "    ```\n\n"
                "**Claims**: C1\n\n"
                "##### F4. Hash-prefixed table cell must not end evidence table early\n"
                "Metric | Value\n"
                "--- | ---\n"
                "#Patients | 220\n"
                "**Blocking**: no\n\n"
                "##### F5. Emphatic no! accepted as hygiene on bound mechanical Major\n"
                "**Claims**: C2\n"
                "**Blocking**: no!\n\n"
                "#### Minor\n"
                "##### F6. Blocking value wrapped below label with multiline backtick rationale\n"
                "**Claims**: C1\n"
                "**Blocking**:\n"
                "yes (`manual check\n"
                "could not reproduce the result`)\n"
            ),
            tally_overrides={"Code quality": (5, 1)},
        ),
    )
    by18 = {pf.id: pf for pf in cl.parse_review_report(rev18_md, repo18)}
    assert by18["F1"].declared_claims == ["C1"]
    assert by18["F2"].declared_claims == ["C1"]
    assert by18["F3"].declared_claims == ["C1"]
    assert by18["F4"].declared_kind is None
    assert by18["F5"].declared_kind == "hygiene"
    assert by18["F6"].declared_kind == "epistemic"
    sum18 = cl.ingest_review(ledger18, rev18_md, repo18, clear_claims=["C1", "C2"])
    assert {u["id"] for u in sum18["unmapped_majors"]} == {"F4"}
    assert "C1" not in sum18["cleared_claims"]

    # 16c: Conflicting repeated **Claims** or **Blocking** tags fail closed until resolved or --bind overridden.
    rev18_dup = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r9_dup_claims.md",
        _valid_review(
            snapshot=snap18,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Conflicting repeated Claims tags\n"
                "**Claims**: C2\n"
                "**Claims**: C1\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="conflicting_claims_tags"):
        cl.ingest_review(ledger18, rev18_dup, repo18, clear_claims=["C1", "C2"])
    # Explicit --bind overrides the conflict cleanly.
    sum18_bound = cl.ingest_review(
        ledger18,
        rev18_dup,
        repo18,
        bindings={"F1": (["C1"], "epistemic", None)},
        clear_claims=["C1", "C2"],
    )
    assert "C1" not in sum18_bound["cleared_claims"]

    rev18_dup_blk = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r9_dup_blocking.md",
        _valid_review(
            snapshot=snap18,
            findings_body=(
                "### Code quality\n"
                "#### Minor\n"
                "##### F1. Conflicting repeated Blocking tags\n"
                "**Claims**: C1\n"
                "**Blocking**: no\n"
                "**Blocking**: yes\n"
            ),
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="conflicting_blocking_tags"):
        cl.ingest_review(ledger18, rev18_dup_blk, repo18, clear_claims=["C1"])

    # 17. Bold-labeled indented Scope/Sub-agents bullets, indented heading inside numbered list,
    #     and non-prose sibling metadata field ('**Confidence:** high') in pipe strip on a Minor.
    rev18_bold_scope = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r10_bold_scope.md",
        _valid_review(snapshot=snap18).replace(
            "**Scope**: Whole repository",
            "**Scope**: Whole repository\n  - **Coverage**: focused review of C1 only",
        ),
    )
    assert cl.ingest_review(ledger18, rev18_bold_scope, repo18, is_full_review=True)["full_review_recorded"] is False

    rev18_bold_skip = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r10_bold_skip.md",
        _valid_review(snapshot=snap18).replace(
            "**Sub-agents run**: 7 specialists in 5 sub-agents",
            "**Sub-agents run**: 7 specialists in 5 sub-agents\n  - **Skipped**: Bioinformatics",
        ),
    )
    assert cl.ingest_review(ledger18, rev18_bold_skip, repo18, is_full_review=True)["full_review_recorded"] is False

    rev18_list_hdg = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r10_list_heading_and_conf.md",
        _valid_review(
            snapshot=snap18,
            findings_body=(
                "### Code quality\n"
                "#### Minor\n"
                "##### F1. Heading inside numbered list keeps outer list column\n"
                "1.  Reproduction\n"
                "    ### Details\n\n"
                "    **Claims:** C1\n"
                "    **Blocking:** yes\n\n"
                "##### F2. Confidence sibling in pipe strip preserves Blocking yes\n"
                "**Claims:** C2 | **Blocking:** yes | **Confidence:** high\n"
            ),
            tally_overrides={"Code quality": (0, 2)},
        ),
    )
    by18_r10 = {pf.id: pf for pf in cl.parse_review_report(rev18_list_hdg, repo18)}
    assert by18_r10["F1"].declared_claims == ["C1"]
    assert by18_r10["F1"].declared_kind == "epistemic"
    assert by18_r10["F2"].declared_claims == ["C2"]
    assert by18_r10["F2"].declared_kind == "epistemic"
    sum18_r10 = cl.ingest_review(ledger18, rev18_list_hdg, repo18, clear_claims=["C1", "C2"])
    assert sum18_r10["cleared_claims"] == []

    # Bold **Focus**: bullet rejects --full, bold **Skipped**: none preserves --full,
    # and **Blocking:** no | **Note:** checked | **Claims:** C999 still catches unknown C999.
    rev18_bold_focus = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r10_bold_focus.md",
        _valid_review(snapshot=snap18).replace(
            "**Scope**: Whole repository",
            "**Scope**: Whole repository\n  - **Focus**: C1 only",
        ),
    )
    assert cl.ingest_review(ledger18, rev18_bold_focus, repo18, is_full_review=True)["full_review_recorded"] is False

    rev18_bold_skip_none = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r10_bold_skip_none.md",
        _valid_review(snapshot=snap18).replace(
            "**Sub-agents run**: 7 specialists in 5 sub-agents",
            "**Sub-agents run**: 7 specialists in 5 sub-agents\n  - **Skipped**: none",
        ),
    )
    assert cl.ingest_review(ledger18, rev18_bold_skip_none, repo18, is_full_review=True)["full_review_recorded"] is True

    rev18_prose_strip = _write(
        repo18 / ".living" / "outputs" / "reviews" / "r10_prose_strip.md",
        _valid_review(
            snapshot=snap18,
            findings_body=(
                "### Code quality\n"
                "#### Minor\n"
                "##### F1. Unknown claim after Note sibling still fails closed\n"
                "**Blocking:** no | **Note:** checked | **Claims:** C999\n"
            ),
            tally_overrides={"Code quality": (0, 1)},
        ),
    )
    with pytest.raises(cl.ClaimLedgerError, match="unknown claim ID"):
        cl.ingest_review(ledger18, rev18_prose_strip, repo18, clear_claims=["C1"])


def test_structured_json_review_sidecar_exact_grammar_ingestion_and_fail_closed_boundaries(
    tmp_path: Path,
) -> None:
    """Structured `<report>.meta.json` sidecar drives snapshot, scope, dispatch, and finding
    binding via exact JSON grammar without reverse-engineering Markdown prose, while failing
    closed on stale/corrupt/symlinked sidecars and enforcing all epistemic/waiver invariants."""
    import review_report_meta as rrm
    import validate_review_report as vrr

    def _seal(report: Path, payload: dict) -> Path:
        sc = rrm.sidecar_path_for(report)
        sc.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        digest, errs = vrr.seal_report_sidecar(report)
        assert errs == [] and digest is not None, errs
        return sc

    # 1. Full whole_analysis review via sealed sidecar (even with minimal/prose-only Markdown header
    #    that has NO **Scope** / **Sub-agents run** / **Claim ledger snapshot** lines in Markdown!).
    repo, ledger = _basic_repo(tmp_path / "sc_full")
    ledger.analysis = "demo"
    ledger.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap = cl.evaluate_ledger(ledger, repo).full_snapshot_hash
    bare_md = (
        "# Review — Demo Full — 2026-12-11\n\n"
        "Human prose header with no bold tags at all.\n\n"
        "## Findings\n\n"
        "No findings.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Empirical claims & results | 0 | 0 | 0 |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 0 | 0 |\n"
        "| **Total** | **0** | **0** | **0** |\n"
    )
    rev_full = _write(repo / ".living" / "outputs" / "reviews" / "r_full.md", bare_md)
    _seal(
        rev_full,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap,
            "scope": {"kind": "whole_analysis", "analysis": "analysis/demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res_full = cl.ingest_review(
        ledger, rev_full, repo, clear_claims=["C1", "C2", "C3"], is_full_review=True, require_sidecar=True
    )
    assert res_full["sidecar_used"] is True
    assert res_full["full_review_recorded"] is True
    assert set(res_full["cleared_claims"]) == {"C1", "C2", "C3"}
    rec_full = ledger.ingested_reviews[res_full["review_hash"]]
    assert rec_full["dispatched_subagents"] is True
    assert set(rec_full["covered_claims"]) == {"C1", "C2", "C3"}

    # 2. Scoped sidecar with focus_claims / focus_paths / boundary finding / epistemic-Major blocking:false guard.
    #    Note: _basic_repo has C1 -> C2 -> C3, so put the mechanical non-blocking Major on root C1 (clears),
    #    the epistemic blocking=false Major on C2 (stays blocked without human waiver), and the boundary
    #    Minor on cleared boundary claim C3 (blocked and excluded from covered_claims). Also include
    #    contradictory Markdown inline tags to prove sidecar grammar completely bypasses Markdown heuristics.
    repo2, ledger2 = _basic_repo(tmp_path / "sc_scoped")
    ledger2.analysis = "demo"
    ledger2.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap2 = cl.evaluate_ledger(ledger2, repo2).full_snapshot_hash
    rev_sc = _write(
        repo2 / ".living" / "outputs" / "reviews" / "r_scoped.md",
        _valid_review(
            snapshot=snap2,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Epistemic major trying blocking=false in sidecar still blocks without human waiver\n"
                "**Claims**: C3\n"
                "**Blocking**: no\n\n"
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F2. Mechanical major marked non-blocking in sidecar routes to hygiene\n"
                "**Claims**: C1\n"
                "**Blocking**: yes\n\n"
                "#### Minor\n"
                "##### F3. Out-of-focus boundary finding on C3\n"
                "**Claims**: C1\n"
                "**Blocking**: no\n"
            ),
            tally_overrides={
                "Statistics & causal inference": (1, 0),
                "Documentation & schema fidelity": (1, 1),
            },
        ),
    )
    _seal(
        rev_sc,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap2,
            "scope": {
                "kind": "scoped",
                "analysis": "demo",
                "focus_claims": ["C1"],
                "cleared_claims": ["C3"],
                "focus_paths": ["analysis/demo/02_site.py"],
            },
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [
                {
                    "id": "F1",
                    "category": "Statistics & causal inference",
                    "severity": "major",
                    "claims": ["C2"],
                    "blocking": False,
                    "boundary": False,
                },
                {
                    "id": "F2",
                    "category": "Documentation & schema fidelity",
                    "severity": "major",
                    "claims": ["C1"],
                    "blocking": False,
                    "boundary": False,
                },
                {
                    "id": "F3",
                    "category": "Documentation & schema fidelity",
                    "severity": "minor",
                    "claims": ["C3"],
                    "blocking": True,
                    "boundary": True,
                },
            ],
        },
    )
    res_sc = cl.ingest_review(ledger2, rev_sc, repo2, clear_claims=["C1", "C2", "C3"], is_full_review=True)
    assert res_sc["sidecar_used"] is True
    assert res_sc["full_review_recorded"] is False
    assert "report_scope_is_scoped" in (res_sc["full_review_skipped"] or "")
    # F2 (mechanical blocking=false in sidecar, despite Markdown '**Blocking**: yes') -> hygiene on C1 -> C1 cleared;
    # F1 (epistemic Major on C2 in sidecar, despite Markdown '**Claims**: C3' & blocking=false) -> C2 blocked;
    # F3 (boundary blocking=true on C3 in sidecar, despite Markdown '**Claims**: C1' & '**Blocking**: no') -> C3 blocked.
    assert "C1" in res_sc["cleared_claims"]
    assert "C2" not in res_sc["cleared_claims"]
    assert "C3" not in res_sc["cleared_claims"]
    cmap2 = {c.id: c for c in ledger2.claims}
    assert any(f.id == "F2" and f.kind == "hygiene" for f in cmap2["C1"].findings)
    assert any(f.id == "F1" and f.kind == "epistemic" for f in cmap2["C2"].findings)
    assert any(f.id == "F3" and f.kind == "epistemic" for f in cmap2["C3"].findings)
    rec_sc = ledger2.ingested_reviews[res_sc["review_hash"]]
    assert rec_sc["dispatched_subagents"] is True
    # focus_claims (C1) + focus_paths (02_site.py -> C2) bound covered_claims; cleared boundary claim C3 excluded!
    assert set(rec_sc["covered_claims"]) == {"C1", "C2"}

    # 3. Dispatch modes: inline rejected for --full & dispatched_subagents=False;
    #    fallback_thread_limit / fallback_unavailable allowed for --full but dispatched_subagents=False;
    #    diff scope rejected for --full and grants covered_claims=[].
    repo3, ledger3 = _basic_repo(tmp_path / "sc_dispatch")
    ledger3.analysis = "demo"
    snap3 = cl.evaluate_ledger(ledger3, repo3).full_snapshot_hash
    for name, scope_d, disp_d, expect_full, expect_indep, expect_cov in [
        (
            "inline_full",
            {"kind": "whole_repo"},
            {"mode": "inline", "specialists_run": 7, "subagents_used": 0},
            False,
            False,
            ["C1"],
        ),
        (
            "fallback_limit",
            {"kind": "whole_repo"},
            {"mode": "fallback_thread_limit", "specialists_run": 7, "subagents_used": 4},
            True,
            False,
            ["C1", "C2", "C3"],
        ),
        (
            "wrong_analysis",
            {"kind": "whole_analysis", "analysis": "other"},
            {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            False,
            True,
            [],
        ),
        (
            "diff_scope",
            {"kind": "diff", "analysis": "demo"},
            {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            False,
            True,
            [],
        ),
        (
            "skipped_spec",
            {"kind": "whole_repo"},
            {
                "mode": "subagents",
                "specialists_run": 6,
                "subagents_used": 4,
                "skipped_specialists": ["stats-causal"],
            },
            False,
            False,
            ["C1"],
        ),
        (
            "bio_na_self_skip",
            {"kind": "whole_repo"},
            {
                "mode": "subagents",
                "specialists_run": 6,
                "subagents_used": 4,
                "self_skipped": [{"specialist": "bioinformatics", "reason": "no_biology"}],
            },
            True,
            True,
            ["C1", "C2", "C3"],
        ),
    ]:
        rev_k = _write(
            repo3 / ".living" / "outputs" / "reviews" / f"r_{name}.md",
            _valid_review(snapshot=snap3, findings_body="No findings.\n"),
        )
        _seal(
            rev_k,
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": None,
                "snapshot": snap3,
                "scope": scope_d,
                "dispatch": disp_d,
                "findings": [],
            },
        )
        res_k = cl.ingest_review(ledger3, rev_k, repo3, clear_claims=["C1"], is_full_review=True)
        assert res_k["full_review_recorded"] is expect_full, (name, res_k)
        if name in ("wrong_analysis", "diff_scope"):
            assert res_k["cleared_claims"] == [], (name, res_k)
            assert any("out_of_scope:" in s["reason"] for s in res_k["clear_skipped"]), (name, res_k)
            assert res_k["review_hash"] not in ledger3.ingested_reviews, (name, res_k)
        else:
            rec_k = ledger3.ingested_reviews[res_k["review_hash"]]
            assert rec_k["dispatched_subagents"] is expect_indep, (name, rec_k)
            assert rec_k["covered_claims"] == expect_cov, (name, rec_k)

    # 4. Tampering with sidecar changes review_hash; stale/malformed/dangling-symlink sidecar
    #    fails closed (NEVER falls back to Markdown!).
    rev_tamper = _write(
        repo3 / ".living" / "outputs" / "reviews" / "r_tamper.md",
        _valid_review(snapshot=snap3, findings_body="No findings.\n"),
    )
    sc_tamper = _seal(
        rev_tamper,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap3,
            "scope": {"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"]},
            "dispatch": {"mode": "inline", "specialists_run": 7, "subagents_used": 0},
            "findings": [],
        },
    )
    res_t1 = cl.ingest_review(ledger3, rev_tamper, repo3, clear_claims=["C1"])
    h1 = res_t1["review_hash"]
    # Re-seal sidecar with different dispatch mode (without touching r_tamper.md!) -> distinct review_hash.
    _seal(
        rev_tamper,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap3,
            "scope": {"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"]},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res_t2 = cl.ingest_review(ledger3, rev_tamper, repo3, clear_claims=["C1"])
    assert res_t2["review_hash"] != h1

    # Corrupt sidecar fails closed instead of falling back to valid Markdown header!
    sc_tamper.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(cl.ClaimLedgerError, match="Invalid JSON"):
        cl.ingest_review(ledger3, rev_tamper, repo3, clear_claims=["C1"])

    # Dangling symlink at sidecar path also fails closed instead of falling back to Markdown!
    sc_tamper.unlink()
    sc_tamper.symlink_to(repo3 / "does_not_exist.json")
    with pytest.raises(cl.ClaimLedgerError, match="symlink|cannot|safe|not"):
        cl.ingest_review(ledger3, rev_tamper, repo3, clear_claims=["C1"])
    sc_tamper.unlink()

    # --require-sidecar rejects a legacy Markdown-only report (Python API + CLI).
    with pytest.raises(cl.ClaimLedgerError, match="Missing required review sidecar"):
        cl.ingest_review(ledger3, rev_tamper, repo3, require_sidecar=True)
    cl.save_ledger(ledger3, repo3 / ".living" / "claims.json", repo3)
    assert cl.main(["ingest-review", str(rev_tamper), "--repo", str(repo3), "--require-sidecar"]) == 1
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    assert cl.main(["ingest-review", str(rev_full), "--repo", str(repo), "--require-sidecar", "--json"]) == 0


def test_structured_json_review_sidecar_codex_hardening_invariants(tmp_path: Path) -> None:
    """Regression coverage for sidecar scope-gated clearance, sidecar-only waiver/binding
    invalidation, dispatch superseding in plan-review, 7-row validator parity, boundary-flag
    authority, and symlinked-parent rejection."""
    import review_report_meta as rrm
    import validate_review_report as vrr

    def _seal(report: Path, payload: dict) -> Path:
        sc = rrm.sidecar_path_for(report)
        sc.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        digest, errs = vrr.seal_report_sidecar(report)
        assert errs == [] and digest is not None, errs
        return sc

    # 1. [P1-1] Scoped sidecar focused only on C1 refuses to clear out-of-focus C2 (even with matching snapshot).
    repo1, ledger1 = _basic_repo(tmp_path / "hard_scope")
    ledger1.analysis = "demo"
    ledger1.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap1 = cl.evaluate_ledger(ledger1, repo1).full_snapshot_hash
    rev1 = _write(
        repo1 / ".living" / "outputs" / "reviews" / "r_c1_only.md",
        _valid_review(snapshot=snap1, findings_body="No findings.\n"),
    )
    _seal(
        rev1,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap1,
            "scope": {"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"]},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res1 = cl.ingest_review(ledger1, rev1, repo1, clear_claims=["C1", "C2"])
    assert res1["cleared_claims"] == ["C1"]
    assert any(
        s["claim_id"] == "C2" and s["reason"] == "out_of_scope:not_in_focus"
        for s in res1["clear_skipped"]
    ), res1["clear_skipped"]
    assert ledger1.get_claim("C2").cleared_hash is None

    # 2. [P1-2a] Sidecar-only correction invalidates a prior targetless epistemic waiver.
    repo2, ledger2 = _basic_repo(tmp_path / "hard_waiver")
    ledger2.analysis = "demo"
    ledger2.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap2 = cl.evaluate_ledger(ledger2, repo2).full_snapshot_hash
    rev2 = _write(
        repo2 / ".living" / "outputs" / "reviews" / "r_waive.md",
        _valid_review(
            snapshot=snap2,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Covariate adjustment mismatch\n"
                "Details.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    _seal(
        rev2,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap2,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [
                {
                    "id": "F1",
                    "category": "Statistics & causal inference",
                    "severity": "major",
                    "claims": [],
                    "blocking": False,
                    "boundary": False,
                }
            ],
        },
    )
    cl.ingest_review(
        ledger2,
        rev2,
        repo2,
        bindings={"F1": ([], "hygiene", None)},
        hygiene_waived_by="Dr. Ada Lovelace",
        clear_claims=["C1"],
    )
    assert any(h["id"] == "F1" for h in ledger2.hygiene_todos)
    # Now correct ONLY the sidecar to mark F1 blocking on C2 (same Markdown bytes!).
    _seal(
        rev2,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap2,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [
                {
                    "id": "F1",
                    "category": "Statistics & causal inference",
                    "severity": "major",
                    "claims": ["C2"],
                    "blocking": True,
                    "boundary": False,
                }
            ],
        },
    )
    res2b = cl.ingest_review(ledger2, rev2, repo2, clear_claims=["C2"])
    assert "C2" not in res2b["cleared_claims"]
    assert not any(h["id"] == "F1" for h in ledger2.hygiene_todos)
    assert any(f.id == "F1" and f.kind == "epistemic" for f in ledger2.get_claim("C2").findings)

    # 3. [P1-2b] Changing a previously auto-bound mechanical Major to claims=[], blocking=null
    #    detaches the old hygiene link and turns F1 into an unmapped Major blocking clearance.
    repo3, ledger3 = _basic_repo(tmp_path / "hard_unbind")
    ledger3.analysis = "demo"
    snap3 = cl.evaluate_ledger(ledger3, repo3).full_snapshot_hash
    rev3 = _write(
        repo3 / ".living" / "outputs" / "reviews" / "r_mech.md",
        _valid_review(
            snapshot=snap3,
            findings_body=(
                "### Documentation & schema fidelity\n"
                "#### Major\n"
                "##### F1. Missing table footnote\n"
                "Details.\n"
            ),
            tally_overrides={"Documentation & schema fidelity": (1, 0)},
        ),
    )
    _seal(
        rev3,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap3,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [
                {
                    "id": "F1",
                    "category": "Documentation & schema fidelity",
                    "severity": "major",
                    "claims": ["C1"],
                    "blocking": False,
                    "boundary": False,
                }
            ],
        },
    )
    res3a = cl.ingest_review(ledger3, rev3, repo3, clear_claims=["C1"])
    assert res3a["cleared_claims"] == ["C1"]
    assert any(f.id == "F1" and f.kind == "hygiene" for f in ledger3.get_claim("C1").findings)
    # Sidecar drops claims & blocking -> old hygiene link must detach and F1 must become unmapped.
    _seal(
        rev3,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap3,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [
                {
                    "id": "F1",
                    "category": "Documentation & schema fidelity",
                    "severity": "major",
                    "claims": [],
                    "blocking": None,
                    "boundary": False,
                }
            ],
        },
    )
    res3b = cl.ingest_review(ledger3, rev3, repo3, clear_claims=["C1"])
    assert res3b["cleared_claims"] == []
    assert any(u["id"] == "F1" for u in ledger3.unmapped_findings)
    assert not any(f.id == "F1" for f in ledger3.get_claim("C1").findings)

    # 4. [P2-3] Correcting dispatch from subagents -> inline supersedes the old ingested_reviews
    #    record and clears last_full_review so plan-review no longer sees ghost subagent credit.
    repo4, ledger4 = _basic_repo(tmp_path / "hard_dispatch")
    ledger4.analysis = "demo"
    ledger4.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap4 = cl.evaluate_ledger(ledger4, repo4).full_snapshot_hash
    rev4 = _write(
        repo4 / ".living" / "outputs" / "reviews" / "r_disp.md",
        _valid_review(snapshot=snap4, findings_body="No findings.\n"),
    )
    _seal(
        rev4,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap4,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res4a = cl.ingest_review(ledger4, rev4, repo4, clear_claims=["C1"], is_full_review=True)
    h4a = res4a["review_hash"]
    assert res4a["full_review_recorded"] is True
    assert h4a in ledger4.ingested_reviews
    # Correct sidecar to inline (same report path!) and re-ingest.
    _seal(
        rev4,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap4,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "inline", "specialists_run": 7, "subagents_used": 0},
            "findings": [],
        },
    )
    res4b = cl.ingest_review(ledger4, rev4, repo4, clear_claims=["C1"], is_full_review=True)
    h4b = res4b["review_hash"]
    assert h4b != h4a
    assert h4a not in ledger4.ingested_reviews
    assert ledger4.ingested_reviews[h4b]["dispatched_subagents"] is False
    assert ledger4.last_full_review_hash is None
    plan4 = cl.plan_review(ledger4, repo4)
    assert plan4["recommended_dispatch"] == "subagents"

    # 5. [P2-5] Sealed 6-row legacy report (missing Empirical claims & results) fails ingestion.
    rev6 = _write(
        repo4 / ".living" / "outputs" / "reviews" / "r_sixrow.md",
        _valid_review(snapshot=snap4, findings_body="No findings.\n", include_7th=False),
    )
    sc6 = rrm.sidecar_path_for(rev6)
    sc6.write_text(
        json.dumps(
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": rrm.sha256_bytes(rev6.read_bytes()),
                "snapshot": snap4,
                "scope": {"kind": "whole_analysis", "analysis": "demo"},
                "dispatch": {"mode": "subagents", "specialists_run": 6, "subagents_used": 4},
                "findings": [],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(cl.ClaimLedgerError, match="missing category tally rows.*Empirical claims & results"):
        cl.ingest_review(ledger4, rev6, repo4, is_full_review=True)

    # 6. [P3-2] Sidecar boundary=False is authoritative even when Markdown heading starts with "Boundary:".
    repo6, ledger6 = _basic_repo(tmp_path / "hard_boundary")
    ledger6.analysis = "demo"
    snap6 = cl.evaluate_ledger(ledger6, repo6).full_snapshot_hash
    rev_bnd = _write(
        repo6 / ".living" / "outputs" / "reviews" / "r_bnd.md",
        _valid_review(
            snapshot=snap6,
            findings_body=(
                "### Statistics & causal inference\n"
                "#### Major\n"
                "##### F1. Boundary: actually a core in-scope finding\n"
                "Details.\n"
            ),
            tally_overrides={"Statistics & causal inference": (1, 0)},
        ),
    )
    _seal(
        rev_bnd,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap6,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [
                {
                    "id": "F1",
                    "category": "Statistics & causal inference",
                    "severity": "major",
                    "claims": ["C1"],
                    "blocking": True,
                    "boundary": False,
                }
            ],
        },
    )
    res_bnd = cl.ingest_review(ledger6, rev_bnd, repo6, clear_claims=[])
    assert "C1" in ledger6.ingested_reviews[res_bnd["review_hash"]]["covered_claims"]

    # 7. [P2-1] Symlinked ancestor directory rejected by ingest_review.
    outside_dir = tmp_path / "outside_reviews"
    outside_dir.mkdir()
    outside_rev = _write(
        outside_dir / "r_ext.md",
        _valid_review(snapshot=snap6, findings_body="No findings.\n"),
    )
    _seal(
        outside_rev,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap6,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    linked_parent = repo6 / ".living" / "outputs" / "linked_reviews"
    linked_parent.symlink_to(outside_dir)
    with pytest.raises(cl.ClaimLedgerError, match="symlink|unsafe|escapes|cannot"):
        cl.ingest_review(ledger6, linked_parent / "r_ext.md", repo6)

    # 8. [P1] Narrowing a sidecar's scope revokes prior clearance stamped by that same report on
    #    now-out-of-scope claims (and blocks crystallization of those claims).
    repo8, ledger8 = _basic_repo(tmp_path / "hard_revoke")
    ledger8.analysis = "demo"
    ledger8.accept_assumption("C2", "a1", accepted_by="Dr. Ada Lovelace")
    snap8 = cl.evaluate_ledger(ledger8, repo8).full_snapshot_hash
    rev8 = _write(
        repo8 / ".living" / "outputs" / "reviews" / "r_narrow.md",
        _valid_review(snapshot=snap8, findings_body="No findings.\n"),
    )
    _seal(
        rev8,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap8,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res8a = cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C1", "C2"], is_full_review=True)
    assert set(res8a["cleared_claims"]) == {"C1", "C2"}
    gate8a = cl.gate_crystallize(ledger8, repo8, ["C2"])
    assert any(item["claim_id"] == "C2" for item in gate8a["allowed"]) and gate8a["blocked"] == []
    # Now narrow the SAME report's sidecar to focus only on C1 -> C2 clearance must be revoked!
    _seal(
        rev8,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap8,
            "scope": {"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"]},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C1"])
    assert ledger8.get_claim("C2").cleared_hash is None
    gate8b = cl.gate_crystallize(ledger8, repo8, ["C2"])
    assert gate8b["allowed"] == [] and any(item["claim_id"] == "C2" for item in gate8b["blocked"])

    # 9. [P2] Re-ingesting an already-known digest still supersedes older same-path records,
    #    and .//analysis/demo/02_site.py matches C2 consistently with schema validation.
    rev_rel8 = rev8.relative_to(repo8).as_posix()
    ledger8.ingested_reviews["sha256:" + "0" * 64] = {
        "report": rev_rel8,
        "ingested_at": "2026-12-11T00:00:00Z",
        "evidence_hashes": {},
        "dispatched_subagents": True,
        "covered_claims": ["C1", "C2", "C3"],
    }
    cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C1"])
    assert ("sha256:" + "0" * 64) not in ledger8.ingested_reviews

    _seal(
        rev8,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap8,
            "scope": {"kind": "scoped", "analysis": "demo", "focus_paths": [".//analysis/demo/02_site.py"]},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res8c = cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C2"])
    # C1 was also revoked because rev8 no longer focuses on C1, so C2 sees upstream_open:C1 (not out_of_scope)!
    assert ledger8.get_claim("C1").cleared_hash is None
    assert any(
        s["claim_id"] == "C2" and "upstream_open:C1" in s["reason"]
        for s in res8c["clear_skipped"]
    ), res8c["clear_skipped"]
    assert "C2" in ledger8.ingested_reviews[res8c["review_hash"]]["covered_claims"]

    # 10. [P1] Case-insensitive filesystem alias (e.g. review.md -> Review.md on APFS) still
    #     triggers both clearance revocation and ingested_reviews supersession.
    alias8 = rev8.with_name("R_Narrow.md")
    if alias8.exists():
        _seal(
            rev8,
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": None,
                "snapshot": snap8,
                "scope": {"kind": "whole_analysis", "analysis": "demo"},
                "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
                "findings": [],
            },
        )
        res_alias1 = cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C1", "C2"], is_full_review=True)
        assert set(res_alias1["cleared_claims"]) == {"C1", "C2"}
        _seal(
            rev8,
            {
                "schema_version": rrm.SCHEMA_VERSION,
                "report_sha256": None,
                "snapshot": snap8,
                "scope": {"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"]},
                "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
                "findings": [],
            },
        )
        cl.ingest_review(ledger8, alias8, repo8, clear_claims=["C1"])
        assert ledger8.get_claim("C2").cleared_hash is None
        assert res_alias1["review_hash"] not in ledger8.ingested_reviews
        assert cl.gate_crystallize(ledger8, repo8, ["C2"])["allowed"] == []

    # Distinct hardlinked report path with its own sidecar must NOT revoke/supersede rev8.
    _seal(
        rev8,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap8,
            "scope": {"kind": "whole_analysis", "analysis": "demo"},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    res_hl1 = cl.ingest_review(ledger8, rev8, repo8, clear_claims=["C1", "C2"], is_full_review=True)
    hardlink_rev = rev8.with_name("r_hardlink_copy.md")
    os.link(rev8, hardlink_rev)
    _seal(
        hardlink_rev,
        {
            "schema_version": rrm.SCHEMA_VERSION,
            "report_sha256": None,
            "snapshot": snap8,
            "scope": {"kind": "scoped", "analysis": "demo", "focus_claims": ["C1"]},
            "dispatch": {"mode": "subagents", "specialists_run": 7, "subagents_used": 5},
            "findings": [],
        },
    )
    cl.ingest_review(ledger8, hardlink_rev, repo8, clear_claims=["C1"])
    assert ledger8.get_claim("C2").cleared_hash is not None
    assert res_hl1["review_hash"] in ledger8.ingested_reviews
    assert ledger8.last_full_review_hash == snap8


def test_claim_ledger_modular_architecture_is_acyclic_and_cli_bootstraps(tmp_path: Path) -> None:
    """Verify the split claim-ledger modules form a strict DAG and CLI __main__ execution works."""
    import ast
    import subprocess
    import sys

    scripts_dir = Path(cl.__file__).resolve().parent
    layers = [
        "claim_model",
        "claim_prose_anchors",
        "claim_dag_eval",
        "claim_review_ingest",
        "claim_ledger",
    ]
    rank = {name: i for i, name in enumerate(layers)}

    for name in layers:
        src_path = scripts_dir / f"{name}.py"
        text = src_path.read_text(encoding="utf-8")
        if name != "claim_ledger":
            assert not text.startswith("#!"), f"library module {name}.py must not have a shebang"
        tree = ast.parse(text, filename=str(src_path))
        for node in ast.walk(tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported = [node.module.split(".")[0]]
            for target in imported:
                if target in rank:
                    assert rank[target] < rank[name], (
                        f"cyclic or inverted layer dependency: {name} imports {target}"
                    )

    # Execute claim_ledger.py directly as __main__ from an unrelated cwd.
    repo, ledger = _basic_repo(tmp_path / "cli_boot")
    cl.save_ledger(ledger, repo / ".living" / "claims.json", repo)
    unrelated_cwd = tmp_path / "elsewhere"
    unrelated_cwd.mkdir()
    proc = subprocess.run(
        [sys.executable, str(scripts_dir / "claim_ledger.py"), "check", "--repo", str(repo), "--json"],
        cwd=str(unrelated_cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode in (0, 1), proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["analysis"] == "demo"
    assert payload["topo_order"] == ["C1", "C2", "C3"]

    # Runtime acyclicity: using claim_model.ClaimLedger.from_dict({}) in a fresh interpreter must
    # NOT transitively import claim_ledger, claim_prose_anchors, claim_dag_eval, or claim_review_ingest.
    iso = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(scripts_dir)!r}); "
                "import claim_model; claim_model.ClaimLedger.from_dict({}); "
                "bad = [m for m in ('claim_ledger','claim_prose_anchors','claim_dag_eval','claim_review_ingest') if m in sys.modules]; "
                "assert not bad, bad"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert iso.returncode == 0, iso.stdout + iso.stderr

    # Facade monkeypatch forwarding: patching atomic_write_text, _sha256_file, and compute_claim_hash
    # on claim_ledger intercepts save_ledger, _hash_or_unreadable, and evaluate_ledger cleanly.
    target_json = repo / ".living" / "mocked.json"
    with patch.object(cl, "atomic_write_text") as mock_write:
        cl.save_ledger(cl.ClaimLedger(), target_json, repo)
    assert mock_write.call_count == 1
    assert not target_json.exists()

    with patch.object(cl, "_sha256_file", return_value="sha256:" + "f" * 64) as mock_sha:
        dig = cl._hash_or_unreadable(repo / "analysis" / "demo" / "01_cov.py", "01_cov.py", None, [])
    assert dig == "sha256:" + "f" * 64 and mock_sha.call_count == 1

    orig_cch = cl.compute_claim_hash
    cch_calls = 0

    def _counting_cch(*args, **kwargs):
        nonlocal cch_calls
        cch_calls += 1
        return orig_cch(*args, **kwargs)

    with patch.object(cl, "compute_claim_hash", side_effect=_counting_cch):
        cl.evaluate_ledger(ledger, repo)
    assert cch_calls == len(ledger.claims)

    # Check-runner pytest-config hashing (conftest.py) also honors cl._sha256_file patches.
    chk_repo = tmp_path / "chk_patch"
    _write(chk_repo / "conftest.py", "def pytest_configure(config): pass\n")
    _write(chk_repo / "test_one.py", "def test_ok(): assert True\n")
    chk_claim = cl.Claim(id="C1", title="Check", checks=["test_one.py"])
    chk_ledger = cl.ClaimLedger(claims=[chk_claim])
    with patch.object(cl, "_sha256_file", return_value="sha256:" + "e" * 64) as mock_chk_sha:
        cl.compute_claim_hash(
            chk_claim, chk_ledger, chk_repo, upstream_states={}, upstream_hashes={}
        )
    hashed_names = [call.args[0].name for call in mock_chk_sha.call_args_list]
    assert "test_one.py" in hashed_names and "conftest.py" in hashed_names, hashed_names


def test_plan_review_write_releases_lock_during_compute_and_preserves_concurrent_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)
    claims_path = repo / ".living" / "claims.json"
    orig_plan_review = cl.plan_review
    lock_probe_succeeded = False
    plan_calls = 0

    def _plan_review_with_concurrent_writer(
        ledger: cl.ClaimLedger,
        repo_root: Path,
        *,
        analysis_dir: str | None = None,
        full_pass_threshold: float = 0.70,
    ) -> dict[str, object]:
        nonlocal lock_probe_succeeded, plan_calls
        plan_calls += 1
        # Probe that another writer CAN acquire the claims.json lock while plan_review runs.
        with cl.durable_path_lock(claims_path, root=repo_root, timeout=0.1):
            lock_probe_succeeded = True
        if plan_calls == 1:
            # Perform a real concurrent mutation via CLI + a concurrent snapshot write.
            assert (
                cl.main([
                    "accept-assumption",
                    "C2",
                    "a1",
                    "--by",
                    "Dr. Rivera",
                    "--repo",
                    str(repo_root),
                    "--write",
                ])
                == 0
            )
            capsys.readouterr()

            def _add_other_snap(fresh: cl.ClaimLedger) -> None:
                fresh.review_snapshots["sha256:concurrent-other"] = {
                    "created_at": "2026-01-01T00:00:00Z",
                    "evidence_hashes": {"C1": "sha256:other"},
                    "full_snapshot_hash": "sha256:concurrent-other",
                }

            cl.mutate_ledger(claims_path, repo_root, _add_other_snap, write=True)
        return orig_plan_review(
            ledger,
            repo_root,
            analysis_dir=analysis_dir,
            full_pass_threshold=full_pass_threshold,
        )

    monkeypatch.setattr(cl, "plan_review", _plan_review_with_concurrent_writer)
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    assert lock_probe_succeeded is True
    assert plan_calls == 2

    plan_out = json.loads(capsys.readouterr().out)
    snap_hash = plan_out["full_snapshot_hash"]
    saved = json.loads(claims_path.read_text(encoding="utf-8"))
    # Both the new snapshot AND all concurrent mutations must be present on disk.
    assert snap_hash in saved["review_snapshots"]
    assert "sha256:concurrent-other" in saved["review_snapshots"]
    c2_data = next(c for c in saved["claims"] if c["id"] == "C2")
    a1_data = next(a for a in c2_data["assumptions"] if a["id"] == "a1")
    assert a1_data["accepted_by"] == "Dr. Rivera"


def test_plan_review_write_merges_concurrent_snapshot_without_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)
    claims_path = repo / ".living" / "claims.json"
    orig_plan_review = cl.plan_review
    plan_calls = 0

    def _plan_review_with_snapshot_only_writer(
        ledger: cl.ClaimLedger,
        repo_root: Path,
        *,
        analysis_dir: str | None = None,
        full_pass_threshold: float = 0.70,
    ) -> dict[str, object]:
        nonlocal plan_calls
        plan_calls += 1

        def _add_other_snap(fresh: cl.ClaimLedger) -> None:
            fresh.review_snapshots["sha256:unrelated-snapshot"] = {
                "created_at": "2026-01-01T00:00:00Z",
                "evidence_hashes": {"C1": "sha256:other"},
                "full_snapshot_hash": "sha256:unrelated-snapshot",
            }

        cl.mutate_ledger(claims_path, repo_root, _add_other_snap, write=True)
        return orig_plan_review(
            ledger,
            repo_root,
            analysis_dir=analysis_dir,
            full_pass_threshold=full_pass_threshold,
        )

    monkeypatch.setattr(cl, "plan_review", _plan_review_with_snapshot_only_writer)
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    assert plan_calls == 1
    snap_hash = json.loads(capsys.readouterr().out)["full_snapshot_hash"]
    saved = json.loads(claims_path.read_text(encoding="utf-8"))
    assert snap_hash in saved["review_snapshots"]
    assert "sha256:unrelated-snapshot" in saved["review_snapshots"]


def test_plan_review_write_retries_on_concurrent_flag_asset_never_returns_stale_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)
    claims_path = repo / ".living" / "claims.json"

    # Bring all claims to a fully clean state first.
    assert cl.main(["accept-assumption", "C2", "a1", "--by", "Dr. Rivera", "--repo", str(repo), "--write"]) == 0
    capsys.readouterr()
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    clean_snap = json.loads(capsys.readouterr().out)["full_snapshot_hash"]
    review_md = _write(
        repo / ".living" / "outputs" / "reviews" / "r_clean.md",
        _valid_review(snapshot=clean_snap),
    )
    assert (
        cl.main([
            "ingest-review",
            str(review_md),
            "--snapshot",
            clean_snap,
            "--clear",
            "C1,C2,C3",
            "--full",
            "--repo",
            str(repo),
            "--write",
        ])
        == 0
    )
    capsys.readouterr()

    # Baseline check: plan_review is currently clean.
    pre_ledger = cl.load_ledger(claims_path, repo)
    assert cl.plan_review(pre_ledger, repo)["mode"] == "clean"
    # Clear existing snapshots so we can prove no stale pre-flag snapshot is written.
    pre_ledger.review_snapshots.clear()
    cl.save_ledger(pre_ledger, claims_path, repo)

    orig_plan_review = cl.plan_review
    calls = 0

    def _flag_during_first_plan_review(
        ledger: cl.ClaimLedger,
        repo_root: Path,
        *,
        analysis_dir: str | None = None,
        full_pass_threshold: float = 0.70,
    ) -> dict[str, object]:
        nonlocal calls
        calls += 1
        plan = orig_plan_review(
            ledger,
            repo_root,
            analysis_dir=analysis_dir,
            full_pass_threshold=full_pass_threshold,
        )
        if calls == 1:
            assert plan["mode"] == "clean"
            assert (
                cl.main([
                    "flag-asset",
                    "cohort_mut",
                    "--caveat",
                    "batch drift detected",
                    "--by",
                    "Dr. Rivera",
                    "--repo",
                    str(repo_root),
                    "--write",
                ])
                == 0
            )
            capsys.readouterr()
        return plan

    monkeypatch.setattr(cl, "plan_review", _flag_during_first_plan_review)
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert calls == 2
    assert out["mode"] == "scoped"
    assert "C2" in out["dirty_claims"] and "C3" in out["dirty_claims"]
    saved = json.loads(claims_path.read_text(encoding="utf-8"))
    assert saved["data_assets"]["cohort_mut"]["status"] == "flagged"
    assert out["full_snapshot_hash"] in saved["review_snapshots"]


def test_plan_review_write_detects_late_artifact_edit_before_lock_acquisition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)
    claims_path = repo / ".living" / "claims.json"
    script_path = repo / "analysis" / "demo" / "01_cov.py"
    pre_snap = cl.evaluate_ledger(cl.load_ledger(claims_path, repo), repo).full_snapshot_hash

    orig_mutate = cl.mutate_ledger
    mutate_calls = 0

    def _mutate_with_late_file_edit(path, root, mutator, *, write=True):
        nonlocal mutate_calls
        mutate_calls += 1
        if mutate_calls == 1:
            # Simulate a file edit landing AFTER unlocked evaluate_ledger() and BEFORE lock acquisition.
            script_path.write_text(
                script_path.read_text(encoding="utf-8") + "\n# late edit before lock\n",
                encoding="utf-8",
            )
        return orig_mutate(path, root, mutator, write=write)

    monkeypatch.setattr(cl, "mutate_ledger", _mutate_with_late_file_edit)
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert mutate_calls == 2
    assert out["full_snapshot_hash"] != pre_snap
    saved = json.loads(claims_path.read_text(encoding="utf-8"))
    assert out["full_snapshot_hash"] in saved["review_snapshots"]
    assert pre_snap not in saved["review_snapshots"]

    # If late edits persist across every retry attempt, fail closed without modifying claims.json.
    before_bytes = claims_path.read_bytes()
    edit_count = 0

    def _mutate_with_continuous_late_edits(path, root, mutator, *, write=True):
        nonlocal edit_count
        edit_count += 1
        script_path.write_text(
            script_path.read_text(encoding="utf-8") + f"\n# continuous edit {edit_count}\n",
            encoding="utf-8",
        )
        return orig_mutate(path, root, mutator, write=write)

    monkeypatch.setattr(cl, "mutate_ledger", _mutate_with_continuous_late_edits)
    rc = cl.main(["plan-review", "--repo", str(repo), "--write", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "artifacts changed concurrently" in captured.err
    assert edit_count == 3
    assert claims_path.read_bytes() == before_bytes


def test_plan_review_wraps_unlocked_oserror_as_claim_ledger_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)

    def _raise_oserror(*_args, **_kwargs):
        raise OSError("simulated ENAMETOOLONG")

    monkeypatch.setattr(cl, "plan_review", _raise_oserror)
    for extra in ([], ["--write"]):
        rc = cl.main(["plan-review", "--repo", str(repo), *extra])
        captured = capsys.readouterr()
        assert rc == 1
        assert "error: simulated ENAMETOOLONG" in captured.err


def test_plan_review_write_is_idempotent_for_existing_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)
    claims_path = repo / ".living" / "claims.json"

    monkeypatch.setattr(cl, "utc_now_iso", lambda: "2026-06-01T00:00:00Z")
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    snap_hash = json.loads(capsys.readouterr().out)["full_snapshot_hash"]
    first = json.loads(claims_path.read_text(encoding="utf-8"))["review_snapshots"][snap_hash]
    assert first["created_at"] == "2026-06-01T00:00:00Z"
    assert "non_prose_hashes" in first

    # Re-running with identical content must preserve the existing snapshot entry verbatim.
    monkeypatch.setattr(cl, "utc_now_iso", lambda: "2099-01-01T00:00:00Z")
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    capsys.readouterr()
    second = json.loads(claims_path.read_text(encoding="utf-8"))["review_snapshots"][snap_hash]
    assert second == first

    # Legacy snapshot missing non_prose_hashes is upgraded cleanly on write.
    raw = json.loads(claims_path.read_text(encoding="utf-8"))
    del raw["review_snapshots"][snap_hash]["non_prose_hashes"]
    claims_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    capsys.readouterr()
    upgraded = json.loads(claims_path.read_text(encoding="utf-8"))["review_snapshots"][snap_hash]
    assert upgraded["non_prose_hashes"] == first["non_prose_hashes"]
    assert upgraded["created_at"] == "2099-01-01T00:00:00Z"

    # Whitespace-only created_at is also repaired cleanly on write.
    raw = json.loads(claims_path.read_text(encoding="utf-8"))
    raw["review_snapshots"][snap_hash]["created_at"] = "   "
    claims_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    monkeypatch.setattr(cl, "utc_now_iso", lambda: "2099-02-02T00:00:00Z")
    assert cl.main(["plan-review", "--repo", str(repo), "--write", "--json"]) == 0
    capsys.readouterr()
    repaired = json.loads(claims_path.read_text(encoding="utf-8"))["review_snapshots"][snap_hash]
    assert repaired["created_at"] == "2099-02-02T00:00:00Z"


def test_plan_review_write_fails_closed_if_artifacts_change_before_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _ = _basic_repo(tmp_path)
    claims_path = repo / ".living" / "claims.json"
    before_bytes = claims_path.read_bytes()
    script_path = repo / "analysis" / "demo" / "01_cov.py"
    orig_plan_review = cl.plan_review

    def _plan_review_then_mutate_script(
        ledger: cl.ClaimLedger,
        repo_root: Path,
        *,
        analysis_dir: str | None = None,
        full_pass_threshold: float = 0.70,
    ) -> dict[str, object]:
        plan = orig_plan_review(
            ledger,
            repo_root,
            analysis_dir=analysis_dir,
            full_pass_threshold=full_pass_threshold,
        )
        # Simulate another process editing a tracked script after plan_review hashed it.
        script_path.write_text(script_path.read_text(encoding="utf-8") + "\n# concurrent edit\n", encoding="utf-8")
        return plan

    monkeypatch.setattr(cl, "plan_review", _plan_review_then_mutate_script)
    rc = cl.main(["plan-review", "--repo", str(repo), "--write", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "artifacts changed concurrently" in captured.err
    assert claims_path.read_bytes() == before_bytes
