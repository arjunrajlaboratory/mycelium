"""Tests for dataset_source_check.py and claim-ledger metadata/citation grounding."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import claim_dag_eval as cde  # noqa: E402
import claim_ledger as cl  # noqa: E402
import claim_model as cm  # noqa: E402
import claim_provenance_verifier as cpv  # noqa: E402
import dataset_source_check as dsc  # noqa: E402


def _make_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".living" / "outputs" / "reviews").mkdir(parents=True)
    (root / "analysis" / "demo" / "scripts").mkdir(parents=True)
    (root / "analysis" / "demo" / "outputs").mkdir(parents=True)
    return root


def _resistrace_source(**overrides) -> dict:
    doc = {
        "schema": "mycelium.dataset_source.v1",
        "asset_id": "resistrace_gse223003",
        "accession": "GSE223003",
        "secondary_accessions": ["PRJNA926387"],
        "citation": {
            "first_author": "Zheng",
            "authors_short": "Zheng et al.",
            "year": 2024,
            "journal": "Nature Communications",
            "doi": "10.1038/s41467-024-45824-9",
            "pmid": "38383482",
        },
        "verified_at": "2026-12-11T09:00:00Z",
        "verified_via": "crossref+geo_soft",
        "metadata_overrides": [
            {
                "scope": "GSM6938171..GSM6938178",
                "upstream_label": "NK cells",
                "verified_label": "Kuramochi epithelial (NK-treated arm)",
                "evidence": "PAX8/KRT8 positive; NKG7/CD3D/GZMB/PRF1/GNLY absent",
            }
        ],
    }
    doc.update(overrides)
    return doc


def _write_source(repo: Path, dataset: str, doc: dict) -> Path:
    p = repo / "data" / "metadata" / dataset / "source.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return p


def _write_clean_review(repo: Path, snap: str) -> Path:
    rep = repo / ".living" / "outputs" / "reviews" / "2026-12-14-review.md"
    rep.write_text(
        "# Review\n\n"
        "**Scope**: full\n"
        f"**Claim ledger snapshot:** {snap}\n"
        "**Sub-agents run**: 6 specialists in 4 sub-agents\n\n"
        "## Findings\n\nNo findings.\n\n"
        "## Finding tally\n\n"
        "| Category | Major | Minor | Total |\n"
        "| --- | ---: | ---: | ---: |\n"
        "| Statistics & causal inference | 0 | 0 | 0 |\n"
        "| Data pipeline & leakage | 0 | 0 | 0 |\n"
        "| Bioinformatics | 0 | 0 | 0 |\n"
        "| LLM coding antipatterns | 0 | 0 | 0 |\n"
        "| Documentation & schema fidelity | 0 | 0 | 0 |\n"
        "| Code quality | 0 | 0 | 0 |\n"
        "| **Total** | **0** | **0** | **0** |\n",
        encoding="utf-8",
    )
    return rep


# ---------------------------------------------------------------------------
# 1. Schema validation & silent backward compatibility
# ---------------------------------------------------------------------------


def test_repo_without_source_json_is_silent_noop(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text("<!-- claim:C1 -->\nWe analyzed GSE223003 (Dai et al., 2024).\n", encoding="utf-8")
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Demo", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "strict"},
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "not_applicable"
    assert res["claims"]["C1"]["metadata_bindings"] == []


@pytest.mark.parametrize("bad_doc", [
    "not-an-object",
    {"schema": "other.v1", "accession": "GSE1"},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE 1"},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE1", "extra_key": 1},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE1", "secondary_accessions": ["gse1"]},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE1", "citation": {"first_author": "Zheng", "year": True}},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE1", "citation": {"first_author": "Zheng", "year": 2024, "doi": "not-a-doi"}},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE1", "citation": {"first_author": "Zheng", "year": 2024, "pmid": "abc"}},
    {"schema": "mycelium.dataset_source.v1", "accession": "GSE1", "metadata_overrides": [{"scope": "x", "upstream_label": "y"}]},
])
def test_validate_dataset_source_rejects_malformed_docs(bad_doc) -> None:
    rec, err = dsc.validate_dataset_source_doc(bad_doc, "source.json")
    assert rec is None and err is not None


# ---------------------------------------------------------------------------
# 2. Catching real citation/year/DOI/PMID drift (F3 Dai vs Zheng) without false positives
# ---------------------------------------------------------------------------


def test_catches_dai_vs_zheng_in_prose_table_and_data_asset_description(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_source(repo, "resistrace", _resistrace_source())

    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "We analyzed ReSisTrace Kuramochi scRNA-seq (Dai et al., 2024; GSE223003).\n\n"
        "| Study | Accession | Reference |\n"
        "| --- | --- | --- |\n"
        "| ReSisTrace | GSE223003 | Dai et al., 2024 |\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        data_assets={
            "resistrace_gse223003": cm.DataAsset(
                id="resistrace_gse223003",
                description="ReSisTrace Kuramochi scRNA-seq (Dai et al., 2024)",
            )
        },
        claims=[
            cm.Claim(
                id="C1",
                title="ReSisTrace memory",
                analysis="demo",
                report="analysis/demo/REPORT.md",
                data_assets=["resistrace_gse223003"],
            )
        ],
        verification={"provenance": "no-contradictions"},
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    targets = {c["target"] for c in c1["contradictions"]}
    assert "data_asset:resistrace_gse223003" in targets
    assert "analysis/demo/REPORT.md:L2#GSE223003" in targets
    assert "analysis/demo/REPORT.md:L6#GSE223003" in targets
    assert all(c["code"] == "metadata_citation_author_mismatch" for c in c1["contradictions"])
    assert c1["blocking_reasons"]


def test_method_citations_in_same_sentence_do_not_false_positive(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_source(repo, "resistrace", _resistrace_source())
    _write_source(
        repo,
        "larry",
        {
            "schema": "mycelium.dataset_source.v1",
            "asset_id": "larry_gse140802",
            "accession": "GSE140802",
            "citation": {"first_author": "Weinreb", "authors_short": "Weinreb et al.", "year": 2020},
        },
    )

    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "We normalized GSE223003 using SCTransform (Hafemeister & Satija, 2019) and Harmony (Korsunsky et al., 2019).\n"
        "We compared GSE140802 (Weinreb et al., 2020) against Zheng et al. (2024; GSE223003).\n"
        "Sample GSM6938171 was retained after marker QC.\n"
        "```python\n"
        "# Example inside fence must be ignored: (Dai et al., 2024; GSE223003)\n"
        "```\n"
        "Inline code `(Dai et al., 2024; GSE223003)` is also ignored.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        data_assets={
            "resistrace_gse223003": cm.DataAsset(
                id="resistrace_gse223003",
                description="ReSisTrace Kuramochi scRNA-seq (Zheng et al., 2024; GSE223003)",
            )
        },
        claims=[
            cm.Claim(
                id="C1",
                title="Clean citations",
                analysis="demo",
                report="analysis/demo/REPORT.md",
                data_assets=["resistrace_gse223003"],
            )
        ],
        verification={"provenance": "strict"},
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "verified", c1
    assert c1["contradictions"] == []
    assert c1["unverified"] == []


def test_explicit_cite_markers_year_doi_pmid_and_unregistered_study_accession(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_source(repo, "resistrace", _resistrace_source())

    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Good: <!-- cite:resistrace_gse223003 -->Zheng et al., 2024 (GSE223003)<!-- /cite -->.\n"
        "Wrong year: <!-- cite:GSE223003 -->Zheng et al., 2023<!-- /cite -->.\n"
        "Wrong DOI: GSE223003 (doi:10.1038/s41467-024-99999-9).\n"
        "Wrong PMID: GSE223003 (PMID: 99999999).\n"
        "Unregistered study: GSE999999.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Check", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "strict"},
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    c_codes = {i["code"] for i in c1["contradictions"]}
    u_codes = {i["code"] for i in c1["unverified"]}
    assert "metadata_citation_year_mismatch" in c_codes
    assert "metadata_citation_id_mismatch" in c_codes
    assert "metadata_accession_unregistered" in u_codes


def test_diacritic_insensitive_author_match_and_secondary_accession(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_source(
        repo,
        "muller_study",
        {
            "schema": "mycelium.dataset_source.v1",
            "accession": "GSE111111",
            "secondary_accessions": ["PRJNA111111"],
            "citation": {"first_author": "M\u00fcller", "year": 2022},
        },
    )
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text("<!-- claim:C1 -->\nData from PRJNA111111 (Muller et al., 2022).\n", encoding="utf-8")
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Diacritics", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "strict"},
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    assert res["claims"]["C1"]["status"] == "verified", res["claims"]["C1"]


# ---------------------------------------------------------------------------
# 3. Security, conflicts, explicit DataAsset.source_file, and plan-review overrides
# ---------------------------------------------------------------------------


def test_symlinked_and_conflicting_source_json_fail_closed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_resistrace_source()), encoding="utf-8")
    p = repo / "data" / "metadata" / "linked" / "source.json"
    p.parent.mkdir(parents=True)
    p.symlink_to(outside)

    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text("<!-- claim:C1 -->\nText.\n", encoding="utf-8")
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Sym", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "no-contradictions"},
    )
    sym_res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]["C1"]
    assert sym_res["status"] == "contradiction"
    assert sym_res["contradictions"][0]["code"] == "metadata_source_unsafe_path"

    # Replace symlink with two conflicting physical source.json files for GSE223003
    p.unlink()
    _write_source(repo, "study_a", _resistrace_source(asset_id="a1"))
    _write_source(
        repo,
        "study_b",
        _resistrace_source(
            asset_id="a2",
            citation={"first_author": "Dai", "year": 2024},
        ),
    )
    conf = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]["C1"]
    assert conf["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_conflict" for c in conf["contradictions"])


def test_plan_review_surfaces_active_metadata_overrides_and_strict_clearance_roundtrip(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src_path = _write_source(repo, "resistrace", _resistrace_source())
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Kuramochi epithelial cells from <!-- cite:resistrace_gse223003 -->Zheng et al., 2024 (GSE223003)<!-- /cite -->.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        data_assets={
            "resistrace_gse223003": cm.DataAsset(
                id="resistrace_gse223003",
                description="ReSisTrace Kuramochi scRNA-seq (Zheng et al., 2024; GSE223003)",
                source_file="data/metadata/resistrace/source.json",
            )
        },
        claims=[
            cm.Claim(
                id="C1",
                title="ReSisTrace grounded",
                analysis="demo",
                report="analysis/demo/REPORT.md",
                data_assets=["resistrace_gse223003"],
            )
        ],
        verification={"provenance": "strict"},
    )
    ledger_path = repo / ".living" / "claims.json"
    cm.save_ledger(ledger, ledger_path, repo)

    # Round-trip check for DataAsset.source_file
    reloaded = cm.load_ledger(ledger_path, repo)
    assert reloaded.data_assets["resistrace_gse223003"].source_file == "data/metadata/resistrace/source.json"

    cli = [sys.executable, str(HERE / "claim_ledger.py")]
    # 1. plan-review surfaces active metadata_overrides in both JSON and text output!
    plan_txt = subprocess.run(
        [*cli, "plan-review", "--repo", str(repo), "--analysis-dir", "analysis/demo"],
        capture_output=True,
        text=True,
    )
    assert plan_txt.returncode == 0, plan_txt.stderr
    assert "[metadata-override] GSE223003" in plan_txt.stdout
    assert "NK cells" in plan_txt.stdout

    plan_json = json.loads(
        subprocess.run(
            [*cli, "plan-review", "--repo", str(repo), "--analysis-dir", "analysis/demo", "--write", "--json"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert len(plan_json["dataset_metadata_overrides"]) == 1
    assert plan_json["dataset_metadata_overrides"][0]["claims"] == ["C1"]

    # 2. ingest-review --clear C1 --full --write clears cleanly under strict (eval_vf == prov_vf!)
    rev_md = _write_clean_review(repo, plan_json["full_snapshot_hash"])
    ing = subprocess.run(
        [*cli, "ingest-review", str(rev_md), "--repo", str(repo), "--clear", "C1", "--full", "--write", "--json"],
        capture_output=True,
        text=True,
    )
    assert ing.returncode == 0, ing.stdout + ing.stderr
    assert "C1" in json.loads(ing.stdout)["cleared_claims"]
    assert cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo).claims["C1"].effective_state == "standing"

    # 3. Editing source.json invalidates C1 immediately (hash_changed_since_review)!
    updated = _resistrace_source()
    updated["citation"]["year"] = 2025
    src_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    ev_dirty = cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo)
    assert ev_dirty.claims["C1"].effective_state == "open"
    assert any("hash_changed_since_review" in r for r in ev_dirty.claims["C1"].reasons)
    assert ev_dirty.claims["C1"].provenance_status == "contradiction"


# ---------------------------------------------------------------------------
# 4. Offline tests of GEO SOFT / PubMed / Crossref parsers + standalone CLI
# ---------------------------------------------------------------------------


def test_bibliographic_parsers_and_fetch_pipeline_offline(tmp_path: Path) -> None:
    soft_sample = (
        "^SERIES = GSE223003\n"
        "!Series_title = Single-cell lineage tracing of drug resistance\n"
        "!Series_pubmed_id = 38383482\n"
        "!Series_relation = BioProject: https://www.ncbi.nlm.nih.gov/bioproject/PRJNA926387\n"
    )
    pubmed_sample = json.dumps({
        "result": {
            "38383482": {
                "authors": [{"name": "Zheng Y"}, {"name": "Other A"}],
                "pubdate": "2024 Feb 21",
                "fulljournalname": "Nature Communications",
                "title": "ReSisTrace reveals pre-existing transcriptional states.",
                "articleids": [{"idtype": "doi", "value": "10.1038/s41467-024-45824-9"}],
            }
        }
    })
    crossref_sample = json.dumps({
        "message": {
            "author": [{"family": "Zheng", "given": "Y"}, {"family": "Other", "given": "A"}],
            "published-online": {"date-parts": [[2024, 2, 21]]},
            "container-title": ["Nature Communications"],
            "DOI": "10.1038/s41467-024-45824-9",
            "title": ["ReSisTrace reveals pre-existing transcriptional states"],
        }
    })

    def _fake_get(url: str) -> str:
        if "geo/query/acc.cgi" in url:
            return soft_sample
        if "esummary.fcgi" in url:
            return pubmed_sample
        if "api.crossref.org" in url:
            return crossref_sample
        raise AssertionError(f"unexpected URL {url}")

    doc = dsc.fetch_dataset_source(
        accession="GSE223003",
        asset_id="resistrace_gse223003",
        http_get_fn=_fake_get,
    )
    assert doc["schema"] == "mycelium.dataset_source.v1"
    assert doc["accession"] == "GSE223003"
    assert doc["secondary_accessions"] == ["PRJNA926387"]
    assert doc["citation"]["first_author"] == "Zheng"
    assert doc["citation"]["year"] == 2024
    assert doc["citation"]["doi"] == "10.1038/s41467-024-45824-9"
    assert doc["citation"]["pmid"] == "38383482"
    assert doc["verified_via"] == "geo_soft+pubmed+crossref"

    # Standalone CLI validate & check
    repo = _make_repo(tmp_path)
    _write_source(repo, "resistrace", doc)
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text("Dataset (Dai et al., 2024; GSE223003).\n", encoding="utf-8")

    cli = [sys.executable, str(HERE / "dataset_source_check.py")]
    v_res = subprocess.run([*cli, "validate", "--repo", str(repo), "--json"], capture_output=True, text=True)
    assert v_res.returncode == 0, v_res.stderr
    assert json.loads(v_res.stdout)["valid"] is True

    c_bad = subprocess.run(
        [*cli, "check", "analysis/demo/REPORT.md", "--repo", str(repo), "--json"],
        capture_output=True,
        text=True,
    )
    assert c_bad.returncode == 1
    assert json.loads(c_bad.stdout)["contradictions"][0]["code"] == "metadata_citation_author_mismatch"
