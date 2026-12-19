"""Tests for dataset_source_check.py and claim-ledger metadata/citation grounding."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.platform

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
    rep.write_text(
        "<!-- claim:C1 -->\nDataset GSE223003 (Zheng et al., 2024).\n\n"
        "<!-- claim:C2 -->\nSynthetic benchmark with no dataset references.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="Sym", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="Unrelated", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "no-contradictions"},
    )
    sym_out = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]
    assert sym_out["C1"]["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_unsafe_path" for c in sym_out["C1"]["contradictions"])
    # Claim without dataset references stays isolated.
    assert sym_out["C2"]["status"] == "not_applicable"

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
    conf_out = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]
    assert conf_out["C1"]["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_conflict" for c in conf_out["C1"]["contradictions"])
    assert conf_out["C2"]["status"] == "not_applicable"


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


# ---------------------------------------------------------------------------
# 5. Regression tests for Codex CLI review findings (P1 & P2)
# ---------------------------------------------------------------------------


def test_accession_only_sidecar_does_not_certify_bibliographic_citations(tmp_path: Path) -> None:
    """P1: A sidecar omitting `citation` may still carry overrides, but cannot verify citations."""
    repo = _make_repo(tmp_path)
    _write_source(
        repo,
        "resistrace",
        {
            "schema": "mycelium.dataset_source.v1",
            "accession": "GSE223003",
            "metadata_overrides": [
                {
                    "scope": "NK cell label",
                    "upstream_label": "NK",
                    "verified_label": "Kuramochi",
                    "evidence": "marker check",
                }
            ],
        },
    )
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Explicit <!-- cite:GSE223003 -->Wrong et al., 1992<!-- /cite -->.\n\n"
        "<!-- claim:C2 -->\n"
        "Paired GSE223003 (Wrong et al., 1992).\n\n"
        "<!-- claim:C3 -->\n"
        "Plain reference to GSE223003 without bibliographic attribution.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="Cite without canonical citation", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="Paired without canonical citation", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C3", title="Accession-only metadata override", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    out = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]
    assert out["C1"]["status"] == "unverified"
    assert any(u["code"] == "metadata_citation_unverified_source" for u in out["C1"]["unverified"])
    assert out["C2"]["status"] == "unverified"
    assert any(u["code"] == "metadata_citation_unverified_source" for u in out["C2"]["unverified"])
    assert out["C3"]["status"] == "verified"
    assert out["C3"]["metadata_bindings"][0]["active_overrides"]


def test_fetch_rejects_mismatched_geo_series_and_conflicting_pubmed_crossref(tmp_path: Path) -> None:
    """P1/P2: Require matching GEO ^SERIES and refuse conflicting GEO/PubMed/Crossref IDs."""
    # P2: HTTP-200 error page or mismatched ^SERIES must fail
    with pytest.raises(ValueError, match="\\^SERIES"):
        dsc.parse_geo_soft_quick("<html>Not found</html>", expected_accession="GSE223003")
    with pytest.raises(ValueError, match="expected 'GSE223003'"):
        dsc.parse_geo_soft_quick("^SERIES = GSE999999\n", expected_accession="GSE223003")

    soft_ok = "^SERIES = GSE223003\n!Series_pubmed_id = 38383482\n"
    pm_with_doi = json.dumps({
        "result": {
            "38383482": {
                "authors": [{"name": "Zheng Y"}],
                "pubdate": "2024 Feb 21",
                "articleids": [{"idtype": "doi", "value": "10.1038/s41467-024-45824-9"}],
            }
        }
    })
    pm_no_doi = json.dumps({
        "result": {
            "38383482": {
                "authors": [{"name": "Zheng Y"}],
                "pubdate": "2024 Feb 21",
                "articleids": [],
            }
        }
    })
    cr_other = json.dumps({
        "message": {
            "author": [{"family": "Smith"}],
            "issued": {"date-parts": [[2019]]},
            "DOI": "10.1111/other.paper",
        }
    })
    cr_wrong_returned_doi = json.dumps({
        "message": {
            "author": [{"family": "Zheng"}],
            "issued": {"date-parts": [[2024]]},
            "DOI": "10.1038/different-doi",
        }
    })

    # Explicit --doi conflicts with PubMed DOI
    with pytest.raises(ValueError, match="Conflicting identifiers"):
        dsc.fetch_dataset_source(
            accession="GSE223003",
            doi="10.1111/other.paper",
            http_get_fn=lambda u: soft_ok if "geo/query" in u else (pm_with_doi if "esummary" in u else cr_other),
        )

    # Explicit --pmid conflicts with GEO !Series_pubmed_id
    with pytest.raises(ValueError, match="Conflicting identifiers"):
        dsc.fetch_dataset_source(
            accession="GSE223003",
            pmid="99999999",
            http_get_fn=lambda u: soft_ok if "geo/query" in u else pm_with_doi,
        )

    # PubMed without DOI + Crossref for different paper (author/year conflict)
    with pytest.raises(ValueError, match="Conflicting PubMed and Crossref"):
        dsc.fetch_dataset_source(
            accession="GSE223003",
            pmid="38383482",
            doi="10.1111/other.paper",
            http_get_fn=lambda u: soft_ok if "geo/query" in u else (pm_no_doi if "esummary" in u else cr_other),
        )

    # Crossref returning a different DOI than requested
    with pytest.raises(ValueError, match="Crossref returned DOI"):
        dsc.fetch_dataset_source(
            accession="GSE223003",
            http_get_fn=lambda u: soft_ok if "geo/query" in u else (pm_with_doi if "esummary" in u else cr_wrong_returned_doi),
        )


def test_fetch_write_creates_missing_dirs_and_preserves_authored_overrides(tmp_path: Path) -> None:
    """P1/P2: Creating new data/metadata/<dataset>/ works and refreshing preserves metadata_overrides."""
    repo = _make_repo(tmp_path)
    target = repo / "data" / "metadata" / "new_study" / "source.json"
    assert not target.parent.exists()

    initial = _resistrace_source()
    initial["secondary_accessions"] = ["PRJNA926387", "SRP418000"]
    dsc.write_dataset_source_preserving_overrides(initial, target, repo, explicit_asset_id=initial["asset_id"])
    assert target.is_file()

    # Refresh with fresh fetch payload having empty metadata_overrides and no explicit asset_id
    refreshed_payload = {
        "schema": "mycelium.dataset_source.v1",
        "accession": "GSE223003",
        "secondary_accessions": ["PRJNA926387"],
        "citation": {"first_author": "Zheng", "year": 2024, "journal": "Nature Communications"},
        "verified_at": "2026-12-15T00:00:00Z",
        "verified_via": "geo_soft+pubmed+crossref",
        "metadata_overrides": [],
    }
    merged = dsc.write_dataset_source_preserving_overrides(refreshed_payload, target, repo, explicit_asset_id=None)
    on_disk = json.loads(target.read_text(encoding="utf-8"))
    assert on_disk == merged
    assert on_disk["metadata_overrides"] == initial["metadata_overrides"]
    assert on_disk["asset_id"] == "resistrace_gse223003"
    assert set(on_disk["secondary_accessions"]) == {"PRJNA926387", "SRP418000"}
    assert on_disk["verified_via"] == "geo_soft+pubmed+crossref"

    # Refuses to overwrite a file belonging to a different accession
    other_doc = {
        "schema": "mycelium.dataset_source.v1",
        "accession": "GSE140802",
        "metadata_overrides": [],
    }
    with pytest.raises(ValueError, match="differs from fetched accession"):
        dsc.write_dataset_source_preserving_overrides(other_doc, target, repo)

    # Refuses to write through a symlinked ancestor
    ext = tmp_path / "ext"
    ext.mkdir()
    sym_repo = _make_repo(tmp_path / "sym")
    (sym_repo / "data").symlink_to(ext)
    with pytest.raises(dsc.mycelium_locks.LockError):
        dsc.write_dataset_source_preserving_overrides(
            refreshed_payload,
            sym_repo / "data" / "metadata" / "x" / "source.json",
            sym_repo,
        )


def test_claim_scoped_source_evidence_hashes_isolate_unrelated_claims(tmp_path: Path) -> None:
    """P1: Editing an unrelated dataset source.json must not invalidate unrelated cleared claims."""
    repo = _make_repo(tmp_path)
    src_a = _write_source(repo, "resistrace", _resistrace_source())
    src_b = _write_source(
        repo,
        "larry",
        {
            "schema": "mycelium.dataset_source.v1",
            "asset_id": "larry_gse140802",
            "accession": "GSE140802",
            "citation": {"first_author": "Weinreb", "year": 2020},
            "verified_via": "manual",
        },
    )
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "ReSisTrace cohort (Zheng et al., 2024; GSE223003).\n\n"
        "<!-- claim:C2 -->\n"
        "Pure synthetic simulation without external datasets.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="ReSisTrace", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="Simulation", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    ledger_path = repo / ".living" / "claims.json"
    cm.save_ledger(ledger, ledger_path, repo)

    cli = [sys.executable, str(HERE / "claim_ledger.py")]
    plan = json.loads(
        subprocess.run(
            [*cli, "plan-review", "--repo", str(repo), "--analysis-dir", "analysis/demo", "--write", "--json"],
            capture_output=True, text=True, check=True,
        ).stdout
    )
    rev_md = _write_clean_review(repo, plan["full_snapshot_hash"])
    ing = subprocess.run(
        [*cli, "ingest-review", str(rev_md), "--repo", str(repo), "--clear", "C1,C2", "--full", "--write", "--json"],
        capture_output=True, text=True,
    )
    assert ing.returncode == 0, ing.stdout + ing.stderr

    ev0 = cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo)
    assert ev0.claims["C1"].effective_state == "standing"
    assert ev0.claims["C2"].effective_state == "standing"
    c1_hash0 = ev0.claims["C1"].current_hash
    c2_hash0 = ev0.claims["C2"].current_hash

    # Mutate unrelated larry/source.json: NEITHER C1 nor C2 should reopen or change hash!
    b_doc = json.loads(src_b.read_text(encoding="utf-8"))
    b_doc["verified_via"] = "geo_soft+pubmed+crossref"
    src_b.write_text(json.dumps(b_doc, indent=2) + "\n", encoding="utf-8")
    ev1 = cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo)
    assert ev1.claims["C1"].effective_state == "standing"
    assert ev1.claims["C1"].current_hash == c1_hash0
    assert ev1.claims["C2"].effective_state == "standing"
    assert ev1.claims["C2"].current_hash == c2_hash0

    # Mutate resistrace/source.json: C1 reopens, C2 stays standing!
    a_doc = json.loads(src_a.read_text(encoding="utf-8"))
    a_doc["verified_via"] = "geo_soft+pubmed+crossref"
    src_a.write_text(json.dumps(a_doc, indent=2) + "\n", encoding="utf-8")
    ev2 = cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo)
    assert ev2.claims["C1"].effective_state == "open"
    assert ev2.claims["C2"].effective_state == "standing"
    assert ev2.claims["C2"].current_hash == c2_hash0


def test_leading_paren_year_adjacent_doi_pmid_and_balanced_doi_parens(tmp_path: Path) -> None:
    """P2: Catch `Zheng et al. (2023; GSE223003)`, `GSE223003, doi:... / PMID:...`, and keep balanced DOI parens."""
    repo = _make_repo(tmp_path)
    _write_source(
        repo,
        "resistrace",
        _resistrace_source(
            citation={
                "first_author": "Zheng",
                "authors_short": "Zheng et al.",
                "year": 2024,
                "doi": "10.1016/S0140-6736(20)31142-9",
                "pmid": "38383482",
            }
        ),
    )
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Leading year mismatch: Zheng et al. (2023; GSE223003).\n\n"
        "<!-- claim:C2 -->\n"
        "Adjacent wrong DOI: GSE223003, doi:10.1111/wrong.paper.\n\n"
        "<!-- claim:C3 -->\n"
        "Adjacent wrong PMID: GSE223003, PMID: 99999999.\n\n"
        "<!-- claim:C4 -->\n"
        "Balanced DOI parens: Zheng et al. (2024; GSE223003; doi:10.1016/S0140-6736(20)31142-9) "
        "and GSE223003 (doi:10.1016/S0140-6736(20)31142-9), PMID: 38383482.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="Lead year", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="Adj DOI", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C3", title="Adj PMID", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C4", title="Balanced DOI", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    out = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]
    assert out["C1"]["status"] == "contradiction"
    assert out["C1"]["contradictions"][0]["code"] == "metadata_citation_year_mismatch"
    assert out["C2"]["status"] == "contradiction"
    assert out["C2"]["contradictions"][0]["code"] == "metadata_citation_id_mismatch"
    assert out["C3"]["status"] == "contradiction"
    assert out["C3"]["contradictions"][0]["code"] == "metadata_citation_id_mismatch"
    assert out["C4"]["status"] == "verified", out["C4"]


def test_asset_method_citations_no_false_positive_and_explicit_source_file_cite_target(tmp_path: Path) -> None:
    """P2: Scope method citations in DataAsset descriptions/caveats and resolve <!-- cite:<aid> --> via source_file."""
    repo = _make_repo(tmp_path)
    # Accession-only sidecar (no asset_id inside source.json)
    _write_source(
        repo,
        "ex",
        {
            "schema": "mycelium.dataset_source.v1",
            "accession": "GSE223003",
            "citation": {"first_author": "Zheng", "year": 2024},
        },
    )
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Referenced via explicit ledger asset_id: <!-- cite:example -->Zheng et al., 2024 (GSE223003)<!-- /cite -->.\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        data_assets={
            "example": cm.DataAsset(
                id="example",
                description="GSE223003 (Zheng et al., 2024) normalized with Harmony (Korsunsky et al., 2019)",
                caveat="Ambient RNA filtered via SoupX (Young & Behjati, 2020)",
                source_file="data/metadata/ex/source.json",
            )
        },
        claims=[
            cm.Claim(
                id="C1",
                title="Explicit source_file cite",
                analysis="demo",
                report="analysis/demo/REPORT.md",
                data_assets=["example"],
            )
        ],
        verification={"provenance": "strict"},
    )
    out = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert out["status"] == "verified", out

    # Conflicting asset_id mapping (another sidecar declares asset_id="example") must fail closed
    _write_source(
        repo,
        "other",
        {
            "schema": "mycelium.dataset_source.v1",
            "asset_id": "example",
            "accession": "GSE140802",
            "citation": {"first_author": "Weinreb", "year": 2020},
        },
    )
    conf = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert conf["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_conflict" for c in conf["contradictions"])


def test_symlinked_data_dir_noop_without_sidecars_and_scan_cap_propagated(tmp_path: Path) -> None:
    """P2: Symlinked data/ without sidecars is a no-op; >500 metadata dirs propagates scan cap."""
    # 1. Symlinked data/ directory with NO sidecars and NO cite markers -> silent no-op
    repo1 = _make_repo(tmp_path / "r1")
    ext_data = tmp_path / "shared_hpc_data"
    ext_data.mkdir()
    (repo1 / "data").symlink_to(ext_data)
    rep1 = repo1 / "analysis" / "demo" / "REPORT.md"
    rep1.write_text("<!-- claim:C1 -->\nOrdinary report mentioning GSE223003.\n", encoding="utf-8")
    ledger1 = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Symlinked data", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "strict"},
    )
    out1 = cpv.verify_ledger_provenance(ledger1, repo1, default_mode="strict")["claims"]["C1"]
    assert out1["status"] == "not_applicable", out1

    # Explicit <!-- cite:... --> with symlinked data/ DOES fail closed
    rep1.write_text("<!-- claim:C1 -->\n<!-- cite:GSE223003 -->Zheng et al., 2024<!-- /cite -->.\n", encoding="utf-8")
    out1_cite = cpv.verify_ledger_provenance(ledger1, repo1, default_mode="strict")["claims"]["C1"]
    assert out1_cite["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_unsafe_path" for c in out1_cite["contradictions"])

    # 2. >500 metadata dirs where sidecar lives in dir #501 -> must propagate metadata_scan_cap_exceeded
    repo2 = _make_repo(tmp_path / "r2")
    meta = repo2 / "data" / "metadata"
    for idx in range(dsc.MAX_METADATA_DIRS + 1):
        (meta / f"dir_{idx:04d}").mkdir(parents=True)
    # Place the only sidecar in the last directory returned by os.listdir
    last_dir = os.listdir(meta)[-1]
    (meta / last_dir / "source.json").write_text(
        json.dumps({"schema": dsc.SOURCE_SCHEMA, "accession": "GSE223003", "citation": {"first_author": "Zheng", "year": 2024}}),
        encoding="utf-8",
    )
    rep2 = repo2 / "analysis" / "demo" / "REPORT.md"
    rep2.write_text("<!-- claim:C1 -->\n<!-- cite:GSE223003 -->Wrong et al., 1999<!-- /cite -->\n", encoding="utf-8")
    ledger2 = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Cap", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "strict"},
    )
    out2 = cpv.verify_ledger_provenance(ledger2, repo2, default_mode="strict")["claims"]["C1"]
    assert out2["status"] in ("unverified", "contradiction")
    assert any(u["code"] == "metadata_scan_cap_exceeded" for u in out2["unverified"])


def test_linear_time_on_accession_heavy_markdown(tmp_path: Path) -> None:
    """P2: Repeated accession citations in one prose block must scale linearly (no O(N^2) rescan)."""
    import gc
    import time

    repo = _make_repo(tmp_path)
    _write_source(repo, "resistrace", _resistrace_source())
    rep = repo / "analysis" / "demo" / "REPORT.md"
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[cm.Claim(id="C1", title="Scale", analysis="demo", report="analysis/demo/REPORT.md")],
        verification={"provenance": "strict"},
    )

    def _measure(text: str) -> float:
        rep.write_text(text, encoding="utf-8")
        gc.collect()
        t0 = time.process_time()
        out = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
        elapsed = time.process_time() - t0
        assert out["status"] == "verified"
        return elapsed

    # 8x growth on repeated separate parentheticals: linear ~8x vs quadratic ~64x.
    multi_small = "<!-- claim:C1 -->\n" + " ".join(["Cohort (Zheng et al., 2024; GSE223003)."] * 250) + "\n"
    multi_large = "<!-- claim:C1 -->\n" + " ".join(["Cohort (Zheng et al., 2024; GSE223003)."] * 2000) + "\n"
    multi_pairs = [(_measure(multi_small), _measure(multi_large)) for _ in range(3)]
    t_small_m = min(s for s, _ in multi_pairs)
    t_large_m = min(lg for _, lg in multi_pairs)
    assert t_large_m < 60.0, (t_small_m, t_large_m)
    assert t_large_m < max(t_small_m * 20.0, 0.25), (
        f"multi-paren accession scan scaled superlinearly: 250={t_small_m:.4f}s, 2000={t_large_m:.4f}s CPU"
    )

    # P2-R2: 8x growth inside ONE parenthetical (500 vs 4,000 repeats) must stay O(N).
    one_small = "<!-- claim:C1 -->\n(Zheng et al., 2024; " + ", ".join(["GSE223003"] * 500) + ")\n"
    one_large = "<!-- claim:C1 -->\n(Zheng et al., 2024; " + ", ".join(["GSE223003"] * 4000) + ")\n"
    one_pairs = [(_measure(one_small), _measure(one_large)) for _ in range(3)]
    t_small_o = min(s for s, _ in one_pairs)
    t_large_o = min(lg for _, lg in one_pairs)
    assert t_large_o < 60.0, (t_small_o, t_large_o)
    assert t_large_o < max(t_small_o * 20.0, 0.15), (
        f"single-paren accession scan scaled superlinearly: 500={t_small_o:.4f}s, 4000={t_large_o:.4f}s CPU"
    )


# ---------------------------------------------------------------------------
# 6. Regression tests for Codex CLI Round-2 findings (P1 & P2)
# ---------------------------------------------------------------------------


def test_r2_unrecorded_doi_pmid_and_single_author_and_adjacent_citations(tmp_path: Path) -> None:
    """R2 P1/P2: unrecorded DOI/PMID -> unverified; single-author `(Dai, 2024)` caught; adjacent citations isolated."""
    repo = _make_repo(tmp_path)
    # Author/year-only sidecar (omits doi and pmid)
    _write_source(
        repo,
        "resistrace",
        {
            "schema": "mycelium.dataset_source.v1",
            "asset_id": "resistrace_gse223003",
            "accession": "GSE223003",
            "citation": {"first_author": "Zheng", "year": 2024},
        },
    )
    _write_source(
        repo,
        "larry",
        {
            "schema": "mycelium.dataset_source.v1",
            "asset_id": "larry_gse140802",
            "accession": "GSE140802",
            "citation": {"first_author": "Weinreb", "year": 2020, "doi": "10.1126/science.aaw3381"},
        },
    )
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Unrecorded PMID in sidecar: GSE223003 (PMID: 99999999).\n\n"
        "<!-- claim:C2 -->\n"
        "Unrecorded DOI in cite span: <!-- cite:GSE223003 -->Zheng et al., 2024 (doi:10.1111/fake)<!-- /cite -->.\n\n"
        "<!-- claim:C3 -->\n"
        "Single-author mismatch: GSE223003 (Dai, 2024).\n\n"
        "<!-- claim:C4 -->\n"
        "Adjacent clean datasets: GSE223003 (Zheng et al., 2024), GSE140802 (Weinreb et al., 2020), "
        "and GSE223003 (Zheng, 2024), Weinreb et al. (2020) (GSE140802), "
        "plus (Zheng et al., Nature, 2024; GSE223003).\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="Unrecorded PMID", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="Unrecorded DOI", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C3", title="Single author", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C4", title="Adjacent clean", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    out = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]
    assert out["C1"]["status"] == "unverified"
    assert any(u["code"] == "metadata_citation_unverified_source" for u in out["C1"]["unverified"])
    assert out["C2"]["status"] == "unverified"
    assert any(u["code"] == "metadata_citation_unverified_source" for u in out["C2"]["unverified"])
    assert out["C3"]["status"] == "contradiction"
    assert out["C3"]["contradictions"][0]["code"] == "metadata_citation_author_mismatch"
    assert out["C4"]["status"] == "verified", out["C4"]


def test_r2_markdown_linked_accessions_and_method_span_scoping(tmp_path: Path) -> None:
    """R2 P2: Markdown links `[GSE223003](url) (Dai et al., 2024)` caught; method spans excluded individually."""
    repo = _make_repo(tmp_path)
    _write_source(repo, "resistrace", _resistrace_source())
    rep = repo / "analysis" / "demo" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\n"
        "Linked wrong author: [GSE223003](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE223003) (Dai et al., 2024).\n\n"
        "<!-- claim:C2 -->\n"
        "Label-only link wrong author: [ReSisTrace](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE223003) (Dai et al., 2024).\n\n"
        "<!-- claim:C3 -->\n"
        "Linked clean + method paren: [GSE223003](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE223003) (Zheng et al., 2024) "
        "and GSE223003 (preprocessed using Harmony (Korsunsky et al., 2019)).\n",
        encoding="utf-8",
    )
    ledger = cm.ClaimLedger(
        analysis="demo",
        data_assets={
            "resistrace_gse223003": cm.DataAsset(
                id="resistrace_gse223003",
                description="Zheng et al., 2024; processed using Harmony (Korsunsky et al., 2019, doi:10.1111/method)",
            ),
            "bad_after_method": cm.DataAsset(
                id="bad_after_method",
                description="Normalized with Harmony (Korsunsky et al., 2019). Data: Dai et al., 2020.",
                source_file="data/metadata/resistrace/source.json",
            ),
        },
        claims=[
            cm.Claim(id="C1", title="Link wrong", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="URL-only link wrong", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C3", title="Link + method clean", analysis="demo", report="analysis/demo/REPORT.md", data_assets=["resistrace_gse223003"]),
            cm.Claim(id="C4", title="Bad after method", analysis="demo", data_assets=["bad_after_method"]),
        ],
        verification={"provenance": "strict"},
    )
    out = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]
    assert out["C1"]["status"] == "contradiction"
    assert out["C1"]["contradictions"][0]["code"] == "metadata_citation_author_mismatch"
    assert out["C2"]["status"] == "contradiction"
    assert out["C2"]["contradictions"][0]["code"] == "metadata_citation_author_mismatch"
    assert out["C3"]["status"] == "verified", out["C3"]
    assert out["C4"]["status"] == "contradiction"
    assert out["C4"]["contradictions"][0]["code"] == "metadata_citation_author_mismatch"


def test_r2_pubmed_error_subseries_and_refresh_preserves_citation(tmp_path: Path) -> None:
    """R2 P1/P2: PubMed error rejected, SubSeries/SuperSeries not aliased, refresh retains existing citation."""
    # 1. SubSeries / SuperSeries must NOT become secondary_accessions
    soft = (
        "^SERIES = GSE223003\n"
        "!Series_relation = SubSeries of: GSE999999\n"
        "!Series_relation = SuperSeries of: GSE888888\n"
        "!Series_relation = BioProject: https://www.ncbi.nlm.nih.gov/bioproject/PRJNA926387\n"
    )
    parsed = dsc.parse_geo_soft_quick(soft, expected_accession="GSE223003")
    assert parsed["secondary_accessions"] == ["PRJNA926387"]

    # 2. PubMed esummary error record must be rejected (never combined with Crossref as pubmed+crossref)
    def _pm_err_get(url: str) -> str:
        if "esummary" in url:
            return json.dumps({
                "result": {
                    "uids": ["99999999"],
                    "99999999": {"uid": "99999999", "error": "cannot get document summary"},
                }
            })
        return json.dumps({
            "message": {
                "DOI": "10.1234/example",
                "author": [{"family": "Smith"}],
                "issued": {"date-parts": [[2024]]},
            }
        })

    with pytest.raises(ValueError, match="PubMed esummary returned error"):
        dsc.fetch_dataset_source(
            accession="PRJNA123456",
            pmid="99999999",
            doi="10.1234/example",
            http_get_fn=_pm_err_get,
        )

    # 3. Refreshing with no resolved citation must preserve existing authored citation + provenance
    repo = _make_repo(tmp_path)
    target = repo / "data" / "metadata" / "resistrace" / "source.json"
    initial = _resistrace_source()
    dsc.write_dataset_source_preserving_overrides(initial, target, repo, explicit_asset_id=initial["asset_id"])
    citationless_refresh = {
        "schema": "mycelium.dataset_source.v1",
        "accession": "GSE223003",
        "secondary_accessions": ["PRJNA926387"],
        "verified_at": "2026-12-15T00:00:00Z",
        "verified_via": "geo_soft",
        "metadata_overrides": [],
    }
    merged = dsc.write_dataset_source_preserving_overrides(citationless_refresh, target, repo)
    assert merged["citation"] == initial["citation"]
    assert "geo_soft" in merged["verified_via"]


def test_r2_malformed_implicit_sidecar_symlink_subdir_and_prose_override_association(tmp_path: Path) -> None:
    """R2 P2: Malformed sidecar binds to its asset_id; symlinked subdir fails closed; plan-review tracks prose refs."""
    # 1. Malformed implicit sidecar (valid asset_id, invalid citation) binds to asset C1 but not C2
    repo1 = _make_repo(tmp_path / "r1")
    _write_source(
        repo1,
        "broken",
        {
            "schema": "mycelium.dataset_source.v1",
            "asset_id": "resistrace_gse223003",
            "accession": "GSE223003",
            "citation": {"first_author": "Zheng", "year": "bad-year"},
        },
    )
    ledger1 = cm.ClaimLedger(
        analysis="demo",
        data_assets={
            "resistrace_gse223003": cm.DataAsset(
                id="resistrace_gse223003",
                description="ReSisTrace Kuramochi scRNA-seq (Dai et al., 2024)",
            )
        },
        claims=[
            cm.Claim(id="C1", title="Broken asset", analysis="demo", data_assets=["resistrace_gse223003"]),
            cm.Claim(id="C2", title="Unrelated", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    (repo1 / "analysis" / "demo" / "REPORT.md").write_text("<!-- claim:C2 -->\nNo datasets.\n", encoding="utf-8")
    out1 = cpv.verify_ledger_provenance(ledger1, repo1, default_mode="strict")["claims"]
    assert out1["C1"]["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_invalid" for c in out1["C1"]["contradictions"])
    assert out1["C2"]["status"] == "not_applicable"

    # 2. Symlinked data/metadata/<dataset> fails closed for explicit <!-- cite: --> but not unrelated claim
    repo2 = _make_repo(tmp_path / "r2")
    ext_dir = tmp_path / "ext_ds"
    ext_dir.mkdir()
    (ext_dir / "source.json").write_text(json.dumps(_resistrace_source()), encoding="utf-8")
    (repo2 / "data" / "metadata").mkdir(parents=True)
    (repo2 / "data" / "metadata" / "linked_ds").symlink_to(ext_dir)
    (repo2 / "analysis" / "demo" / "REPORT.md").write_text(
        "<!-- claim:C1 -->\n<!-- cite:GSE223003 -->Zheng et al., 2024<!-- /cite -->\n\n"
        "<!-- claim:C2 -->\nPure simulation.\n",
        encoding="utf-8",
    )
    ledger2 = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="Cite symlink subdir", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="Unrelated", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    out2 = cpv.verify_ledger_provenance(ledger2, repo2, default_mode="strict")["claims"]
    assert out2["C1"]["status"] == "contradiction"
    assert any(c["code"] == "metadata_source_unsafe_path" for c in out2["C1"]["contradictions"])
    assert out2["C2"]["status"] == "not_applicable"

    # 3. plan-review derives override claim associations from Markdown prose bindings (even with data_assets=[])
    repo3 = _make_repo(tmp_path / "r3")
    _write_source(repo3, "resistrace", _resistrace_source())
    (repo3 / "analysis" / "demo" / "REPORT.md").write_text(
        "<!-- claim:C1 -->\nProse-only GSE223003 (Zheng et al., 2024).\n\n"
        "<!-- claim:C2 -->\nNo external datasets.\n",
        encoding="utf-8",
    )
    ledger3 = cm.ClaimLedger(
        analysis="demo",
        claims=[
            cm.Claim(id="C1", title="Prose ref", analysis="demo", report="analysis/demo/REPORT.md"),
            cm.Claim(id="C2", title="No ref", analysis="demo", report="analysis/demo/REPORT.md"),
        ],
        verification={"provenance": "strict"},
    )
    plan3 = cde.plan_review(ledger3, repo3)
    assert len(plan3["dataset_metadata_overrides"]) == 1
    assert plan3["dataset_metadata_overrides"][0]["claims"] == ["C1"]
    assert dsc.collect_active_metadata_overrides(ledger3, repo3, claim_ids=["C2"]) == []
