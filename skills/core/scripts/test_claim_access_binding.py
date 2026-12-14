"""Tests for opt-in claim ``access_checks`` (``claim_access_binding.py`` + ledger integration)."""

from __future__ import annotations

import hashlib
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
import register_value as rv  # noqa: E402


def _make_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".living").mkdir(parents=True)
    (root / ".living" / "outputs" / "reviews").mkdir(parents=True)
    (root / "analysis" / "qc" / "scripts").mkdir(parents=True)
    (root / "analysis" / "qc" / "outputs").mkdir(parents=True)
    (root / "analysis" / "qc" / "reports").mkdir(parents=True)
    return root


def _write_access(
    repo: Path,
    ns: str,
    *,
    records: list[dict],
    disjoint: list[dict] | None = None,
) -> Path:
    p = repo / "analysis" / ns / "outputs" / "access.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    doc: dict = {"schema": "mycelium.access.v1", "namespace": ns, "records": records}
    if disjoint is not None:
        doc["disjoint"] = disjoint
    p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return p


def _rec(
    name: str,
    ids: list[str],
    *,
    axis: str = "row",
    role: str = "used",
    ordered: bool = False,
    source: dict | None = None,
) -> dict:
    set_sha, count, distinct, ord_sha = rv.id_set_fingerprint(ids)
    out: dict = {
        "name": name,
        "axis": axis,
        "role": role,
        "count": count,
        "distinct": distinct,
        "id_set_sha256": set_sha,
        "computed_at": "scripts/run.py:L1",
    }
    if ordered:
        out["order_sha256"] = ord_sha
    if source is not None:
        out["source"] = source
    return out


def _disj(left_name: str, left_ids: list[str], right_name: str, right_ids: list[str], *, axis: str = "row") -> dict:
    l_sha, _lc, l_dist, _lo, l_set = rv._fingerprint_ids(left_ids, caller_label="record_disjoint")
    r_sha, _rc, r_dist, _ro, r_set = rv._fingerprint_ids(right_ids, caller_label="record_disjoint")
    return {
        "left": left_name,
        "right": right_name,
        "axis": axis,
        "left_distinct": l_dist,
        "right_distinct": r_dist,
        "left_id_set_sha256": l_sha,
        "right_id_set_sha256": r_sha,
        "overlap_count": len(l_set & r_set),
        "computed_at": "scripts/run.py:L2",
    }


def _write_numbers(repo: Path, ns: str, values: list[dict], *, filename: str = "outputs/numbers.json") -> Path:
    p = repo / "analysis" / ns / filename
    p.parent.mkdir(parents=True, exist_ok=True)
    doc = {"namespace": ns, "values": values}
    p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return p


def _ledger_with_checks(checks: list[dict], *, mode: str = "strict", **claim_kw) -> cm.ClaimLedger:
    claim = cm.Claim(
        id="C1",
        title="Cohort invariants hold",
        analysis="qc",
        access_checks=checks,
        **claim_kw,
    )
    return cm.ClaimLedger(
        analysis="qc",
        claims=[claim],
        verification={"provenance": mode},
    )


# ---------------------------------------------------------------------------
# 1. Schema validation & backward-compatible evidence hashing
# ---------------------------------------------------------------------------


def test_claim_access_checks_roundtrip_and_hash_invariance(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    plain = cm.Claim(id="C1", title="No access checks", analysis="qc")
    assert "access_checks" not in plain.to_dict()
    ledger_plain = cm.ClaimLedger(analysis="qc", claims=[plain])
    h0, ev0, _, _ = cde.compute_claim_hash(
        plain, ledger_plain, repo, upstream_states={}, upstream_hashes={}
    )

    checks = [
        {
            "kind": "same_set",
            "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b"],
            "note": "same cohort",
        },
        {
            "kind": "count_equals_value",
            "record": "analysis/qc/outputs/access.json#a",
            "value_key": "n_cells",
            "field": "count",
        },
        {
            "kind": "disjoint_certified",
            "left": "analysis/qc/outputs/access.json#train",
            "right": "analysis/qc/outputs/access.json#test",
            "attestation_file": "analysis/qc/outputs/access.json",
        },
    ]
    d = plain.to_dict()
    d["access_checks"] = checks
    parsed = cm.Claim.from_dict(d)
    assert parsed.access_checks == checks
    assert parsed.to_dict()["access_checks"] == checks

    ledger_with = cm.ClaimLedger(analysis="qc", claims=[parsed])
    h1, ev1, _, _ = cde.compute_claim_hash(
        parsed, ledger_with, repo, upstream_states={}, upstream_hashes={}
    )
    assert ev1 != ev0 and h1 != h0

    # Editing access_checks invalidates evidence_hash.
    d2 = parsed.to_dict()
    d2["access_checks"][1]["value_key"] = "n_cells_other"
    parsed2 = cm.Claim.from_dict(d2)
    _, ev2, _, _ = cde.compute_claim_hash(
        parsed2,
        cm.ClaimLedger(analysis="qc", claims=[parsed2]),
        repo,
        upstream_states={},
        upstream_hashes={},
    )
    assert ev2 != ev1


@pytest.mark.parametrize("bad_checks", [
    "not-a-list",
    [123],
    [{"kind": "bogus"}],
    [{"kind": "same_set", "records": ["a/access.json#only_one"]}],
    [{"kind": "same_set", "records": ["a/access.json#x", "./a/access.json#x"]}],
    [{"kind": "same_set", "records": ["a/access.json#x", "a/access.json#y"], "extra": 1}],
    [{"kind": "same_order", "records": ["no_hash_sep", "a/access.json#y"]}],
    [{"kind": "count_equals_value", "record": "a/access.json#x", "value_key": ""}],
    [{"kind": "count_equals_value", "record": "a/access.json#x", "value_key": "n", "field": "median"}],
    [{"kind": "disjoint_certified", "left": "a/access.json#x", "right": "a/access.json#x"}],
    [{"kind": "disjoint_certified", "left": "a/access.json#x", "right": "a/access.json#y", "attestation_file": ""}],
    [{"kind": "same_set", "records": ["#missing_path", "a/access.json#y"]}],
    [{"kind": "same_set", "records": ["a/access.json#", "a/access.json#y"]}],
])
def test_claim_from_dict_rejects_malformed_access_checks(bad_checks) -> None:
    with pytest.raises(cm.ClaimLedgerError):
        cm.Claim.from_dict({"id": "C1", "title": "Bad", "access_checks": bad_checks})


# ---------------------------------------------------------------------------
# 2. same_set & same_order
# ---------------------------------------------------------------------------


def test_same_set_passes_across_files_and_different_order(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(repo, "qc", records=[_rec("primary", ["c1", "c2", "c3"])])
    _write_access(repo, "ablation", records=[_rec("alt", ["c3", "c1", "c2", "c2"])])

    ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": [
            "analysis/qc/outputs/access.json#primary",
            "analysis/ablation/outputs/access.json#alt",
        ],
    }])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "verified", c1
    assert c1["access_bindings"][0]["status"] == "verified"
    assert "access check(s) verified" in cpv.format_provenance_report(res)


def test_same_set_mismatch_and_axis_mismatch_are_contradictions(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(
        repo,
        "qc",
        records=[
            _rec("a", ["c1", "c2"]),
            _rec("b", ["c1", "c3"]),  # same count, different ID!
            _rec("empty_row", [], axis="row"),
            _rec("empty_feat", [], axis="feature"),
        ],
    )
    ledger = _ledger_with_checks([
        {"kind": "same_set", "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b"]},
        {"kind": "same_set", "records": ["analysis/qc/outputs/access.json#empty_row", "analysis/qc/outputs/access.json#empty_feat"]},
    ])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    codes = {i["code"] for i in c1["contradictions"]}
    assert "access_set_mismatch" in codes
    assert "access_axis_mismatch" in codes
    assert len(c1["blocking_reasons"]) == 2


def test_same_set_disagreement_not_hidden_when_third_record_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(repo, "qc", records=[_rec("a", ["c1"]), _rec("b", ["c2"])])
    ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": [
            "analysis/qc/outputs/access.json#a",
            "analysis/qc/outputs/access.json#b",
            "analysis/qc/outputs/access.json#missing_c",
        ],
    }])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert {i["code"] for i in c1["contradictions"]} == {"access_set_mismatch"}
    assert {i["code"] for i in c1["unverified"]} == {"access_record_missing"}


def test_same_order_pass_mismatch_and_missing_order_hash(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(
        repo,
        "qc",
        records=[
            _rec("r1", ["c1", "c2", "c3"], ordered=True),
            _rec("r2", ["c1", "c2", "c3"], ordered=True),
            _rec("r_rev", ["c3", "c2", "c1"], ordered=True),
            _rec("r_dup", ["c1", "c2", "c3", "c3"], ordered=True),
            _rec("r_unord", ["c1", "c2", "c3"], ordered=False),
        ],
    )

    ok_res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_order", "records": [
            "analysis/qc/outputs/access.json#r1", "analysis/qc/outputs/access.json#r2",
        ]}]),
        repo,
        default_mode="strict",
    )
    assert ok_res["claims"]["C1"]["status"] == "verified"

    rev_res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_order", "records": [
            "analysis/qc/outputs/access.json#r1", "analysis/qc/outputs/access.json#r_rev",
        ]}]),
        repo,
        default_mode="strict",
    )
    assert rev_res["claims"]["C1"]["status"] == "contradiction"
    assert rev_res["claims"]["C1"]["contradictions"][0]["code"] == "access_order_mismatch"

    dup_res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_order", "records": [
            "analysis/qc/outputs/access.json#r1", "analysis/qc/outputs/access.json#r_dup",
        ]}]),
        repo,
        default_mode="strict",
    )
    assert dup_res["claims"]["C1"]["status"] == "contradiction"
    assert dup_res["claims"]["C1"]["contradictions"][0]["code"] == "access_order_mismatch"

    unord_res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_order", "records": [
            "analysis/qc/outputs/access.json#r1", "analysis/qc/outputs/access.json#r_unord",
        ]}]),
        repo,
        default_mode="strict",
    )
    assert unord_res["claims"]["C1"]["status"] == "unverified"
    assert unord_res["claims"]["C1"]["unverified"][0]["code"] == "access_order_hash_missing"


def test_record_source_sha256_stale_missing_and_symlink_fail_closed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    src = repo / "analysis" / "qc" / "cells.csv"
    src.write_text("cell\nc1\nc2\n", encoding="utf-8")
    src_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    _write_access(
        repo,
        "qc",
        records=[
            _rec("a", ["c1", "c2"], source={"path": "analysis/qc/cells.csv", "sha256": src_sha}),
            _rec("b", ["c1", "c2"]),
        ],
    )
    ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b"],
    }])
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # Mutate cells.csv -> access_source_stale contradiction!
    src.write_text("cell\nc1\nc9\n", encoding="utf-8")
    stale = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert stale["status"] == "contradiction"
    assert stale["contradictions"][0]["code"] == "access_source_stale"

    # Delete cells.csv -> access_source_missing contradiction!
    src.unlink()
    miss = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert miss["status"] == "contradiction"
    assert miss["contradictions"][0]["code"] == "access_source_missing"

    # Replace with symlink -> access_source_unsafe contradiction!
    outside = tmp_path / "outside.csv"
    outside.write_text("cell\nc1\nc2\n", encoding="utf-8")
    src.symlink_to(outside)
    sym = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert sym["status"] == "contradiction"
    assert sym["contradictions"][0]["code"] == "access_source_unsafe"


# ---------------------------------------------------------------------------
# 3. count_equals_value
# ---------------------------------------------------------------------------


def test_count_equals_value_distinct_count_mismatch_bool_and_stale_source(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    tbl = repo / "analysis" / "qc" / "outputs" / "counts.csv"
    tbl.write_text("metric,n\ndistinct_cells,3\ntotal_rows,4\n", encoding="utf-8")
    tbl_sha = hashlib.sha256(tbl.read_bytes()).hexdigest()
    _write_access(repo, "qc", records=[_rec("cells", ["c1", "c2", "c3", "c3"])])
    _write_numbers(
        repo,
        "qc",
        [
            {
                "key": "n_distinct",
                "value": 3,
                "source": {
                    "path": "analysis/qc/outputs/counts.csv",
                    "sha256": tbl_sha,
                    "locator": {"row": "distinct_cells", "column": "n"},
                },
            },
            {
                "key": "n_total",
                "value": 4,
                "source": {
                    "path": "analysis/qc/outputs/counts.csv",
                    "sha256": tbl_sha,
                    "locator": {"row": "total_rows", "column": "n"},
                },
            },
            {"key": "wrong_count", "value": 99},
            {"key": "bool_val", "value": True},
        ],
    )

    ok_ledger = _ledger_with_checks([
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cells", "value_key": "n_distinct"},
        {
            "kind": "count_equals_value",
            "record": "analysis/qc/outputs/access.json#cells",
            "value_key": "n_total",
            "field": "count",
        },
    ])
    res_ok = cpv.verify_ledger_provenance(ok_ledger, repo, default_mode="strict")
    assert res_ok["claims"]["C1"]["status"] == "verified", res_ok["claims"]["C1"]

    # Mutate counts.csv -> check_numbers catches stale backing source even though JSON value == 3!
    tbl.write_text("metric,n\ndistinct_cells,5\ntotal_rows,6\n", encoding="utf-8")
    res_stale = cpv.verify_ledger_provenance(ok_ledger, repo, default_mode="strict")
    assert res_stale["claims"]["C1"]["status"] == "contradiction"
    assert any(c["code"] == "report_value_stale_value" for c in res_stale["claims"]["C1"]["contradictions"])

    # Mismatch and bool-is-not-int checks
    bad_ledger = _ledger_with_checks([
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cells", "value_key": "wrong_count"},
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cells", "value_key": "bool_val"},
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cells", "value_key": "no_such_key"},
    ])
    res_bad = cpv.verify_ledger_provenance(bad_ledger, repo, default_mode="strict")
    c_codes = {i["code"] for i in res_bad["claims"]["C1"]["contradictions"]}
    u_codes = {i["code"] for i in res_bad["claims"]["C1"]["unverified"]}
    assert {"access_count_value_mismatch", "access_count_value_not_int"} <= c_codes
    assert "access_value_key_missing" in u_codes


def test_count_equals_value_explicit_value_file_and_markdown_params_coexistence(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "analysis" / "qc" / "params.yaml").write_text("min_genes: 200\n", encoding="utf-8")
    src = repo / "analysis" / "qc" / "outputs" / "counts.csv"
    src.write_text("metric,n\ncells,2\n", encoding="utf-8")
    src_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    rep = repo / "analysis" / "qc" / "REPORT.md"
    rep.write_text(
        "<!-- claim:C1 -->\nFilter: <!-- param:min_genes -->200<!-- /param --> genes.\n",
        encoding="utf-8",
    )
    _write_access(repo, "qc", records=[_rec("cells", ["c1", "c2"])])
    _write_numbers(
        repo,
        "qc",
        [{
            "key": "n_cells",
            "value": 2,
            "source": {
                "path": "analysis/qc/outputs/counts.csv",
                "sha256": src_sha,
                "locator": {"row": "cells", "column": "n"},
            },
        }],
        filename="outputs/custom_vals.json",
    )
    ledger = _ledger_with_checks(
        [{
            "kind": "count_equals_value",
            "record": "analysis/qc/outputs/access.json#cells",
            "value_key": "n_cells",
            "value_file": "analysis/qc/outputs/custom_vals.json",
        }],
        report="analysis/qc/REPORT.md",
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "verified", c1
    # Verify discover_claim_value_files matches prov_vf exactly!
    disc = cpv.discover_claim_value_files(ledger.claims[0], ledger, repo)
    assert sorted(c1["value_file_hashes"].keys()) == disc


# ---------------------------------------------------------------------------
# 4. disjoint_certified
# ---------------------------------------------------------------------------


def test_disjoint_certified_pass_reversed_overlap_stale_missing_and_ambiguous(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    train = ["c1", "c2", "c3"]
    test = ["c4", "c5"]

    # 1. Clean disjoint recorded in REVERSED order (test, train) passes!
    _write_access(
        repo,
        "qc",
        records=[_rec("train", train), _rec("test", test)],
        disjoint=[_disj("test", test, "train", train)],
    )
    ledger = _ledger_with_checks([{
        "kind": "disjoint_certified",
        "left": "analysis/qc/outputs/access.json#train",
        "right": "analysis/qc/outputs/access.json#test",
    }])
    assert cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]["status"] == "verified"

    # 2. Overlap > 0 -> access_disjoint_overlap contradiction!
    leaked_test = ["c3", "c4", "c5"]
    _write_access(
        repo,
        "qc",
        records=[_rec("train", train), _rec("test", leaked_test)],
        disjoint=[_disj("train", train, "test", leaked_test)],
    )
    ov = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]["C1"]
    assert ov["status"] == "contradiction"
    assert ov["contradictions"][0]["code"] == "access_disjoint_overlap"
    assert ov["contradictions"][0]["overlap_count"] == 1

    # 3. Stale attestation (train re-recorded with new IDs after record_disjoint) -> contradiction!
    _write_access(
        repo,
        "qc",
        records=[_rec("train", ["c1", "c2", "c4"]), _rec("test", test)],
        disjoint=[_disj("train", train, "test", test)],
    )
    stale = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]["C1"]
    assert stale["status"] == "contradiction"
    assert stale["contradictions"][0]["code"] == "access_disjoint_stale_attestation"

    # 4. Missing attestation -> unverified (warns in no-contradictions, blocks in strict)!
    _write_access(repo, "qc", records=[_rec("train", train), _rec("test", test)])
    unv_nc = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")["claims"]["C1"]
    assert unv_nc["status"] == "unverified"
    assert unv_nc["blocking_reasons"] == []
    assert unv_nc["unverified"][0]["code"] == "access_disjoint_missing"
    unv_s = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert len(unv_s["blocking_reasons"]) == 1

    # 5. Cross-file conflicting attestations -> access_disjoint_ambiguous contradiction!
    _write_access(repo, "a", records=[_rec("train", train)], disjoint=[_disj("train", train, "test", test)])
    bad_att = _disj("train", train, "test", test)
    bad_att["overlap_count"] = 2
    _write_access(repo, "b", records=[_rec("test", test)], disjoint=[bad_att])
    cross = _ledger_with_checks([{
        "kind": "disjoint_certified",
        "left": "analysis/a/outputs/access.json#train",
        "right": "analysis/b/outputs/access.json#test",
    }])
    amb = cpv.verify_ledger_provenance(cross, repo, default_mode="strict")["claims"]["C1"]
    assert amb["status"] == "contradiction"
    assert amb["contradictions"][0]["code"] == "access_disjoint_ambiguous"


def test_disjoint_explicit_attestation_file_hashed_even_when_left_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(repo, "qc", records=[_rec("test", ["c4"])])
    _write_access(repo, "att", records=[], disjoint=[_disj("train", ["c1"], "test", ["c4"])])
    ledger = _ledger_with_checks([{
        "kind": "disjoint_certified",
        "left": "analysis/qc/outputs/access.json#train",
        "right": "analysis/qc/outputs/access.json#test",
        "attestation_file": "analysis/att/outputs/access.json",
    }])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "unverified"
    assert sorted(c1["value_file_hashes"].keys()) == cpv.discover_claim_value_files(
        ledger.claims[0], ledger, repo
    )


# ---------------------------------------------------------------------------
# 5. Security, malformed access.json, and mid-verdict mutation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_content,expected_code", [
    ('{"schema": "other.v1", "namespace": "qc", "records": []}', "access_file_invalid"),
    ('{"schema": "mycelium.access.v1", "namespace": "qc", "records": [], "extra": 1}', "access_file_invalid"),
    ('{"schema": "mycelium.access.v1", "namespace": "qc", "records": [], "records": []}', "access_file_invalid"),
    (
        json.dumps({
            "schema": "mycelium.access.v1",
            "namespace": "qc",
            "records": [_rec("dup", ["c1"]), _rec("dup", ["c2"])],
        }),
        "access_file_invalid",
    ),
    (
        json.dumps({
            "schema": "mycelium.access.v1",
            "namespace": "qc",
            "records": [_rec("a", ["c1"]), _rec("b", ["c2"])],
            "disjoint": [_disj("a", ["c1"], "b", ["c2"]), _disj("b", ["c2"], "a", ["c1"])],
        }),
        "access_file_invalid",
    ),
    (
        json.dumps({
            "schema": "mycelium.access.v1",
            "namespace": "qc",
            "records": [
                {"name": "a", "axis": "row", "role": "used", "count": 1, "distinct": 2, "id_set_sha256": "a" * 64},
                _rec("b", ["c2"]),
            ],
        }),
        "access_file_invalid",
    ),
])
def test_malformed_or_tampered_access_json_fails_closed(tmp_path: Path, raw_content: str, expected_code: str) -> None:
    repo = _make_repo(tmp_path)
    p = repo / "analysis" / "qc" / "outputs" / "access.json"
    p.write_text(raw_content, encoding="utf-8")
    ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b"],
    }])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    assert res["claims"]["C1"]["status"] == "contradiction"
    assert res["claims"]["C1"]["contradictions"][0]["code"] == expected_code


def test_symlinked_and_escaping_access_json_fail_closed(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps({"schema": "mycelium.access.v1", "namespace": "qc", "records": [_rec("a", ["c1"]), _rec("b", ["c1"])]}),
        encoding="utf-8",
    )
    (repo / "analysis" / "qc" / "outputs" / "access.json").symlink_to(outside)
    sym_ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b"],
    }])
    sym_res = cpv.verify_ledger_provenance(sym_ledger, repo, default_mode="no-contradictions")
    assert sym_res["claims"]["C1"]["status"] == "contradiction"
    assert sym_res["claims"]["C1"]["contradictions"][0]["code"] == "access_file_unsafe_path"

    esc_ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": ["../outside.json#a", "../outside.json#b"],
    }])
    esc_res = cpv.verify_ledger_provenance(esc_ledger, repo, default_mode="no-contradictions")
    assert esc_res["claims"]["C1"]["status"] == "contradiction"
    assert esc_res["claims"]["C1"]["contradictions"][0]["code"] == "access_file_unsafe_path"


# ---------------------------------------------------------------------------
# 6. End-to-end claim_ledger plan-review -> ingest-review --clear under strict
# ---------------------------------------------------------------------------


def _write_clean_review_report(repo: Path, snapshot_hash: str) -> Path:
    rep = repo / ".living" / "outputs" / "reviews" / "2026-12-14-review.md"
    rep.write_text(
        "# Review\n\n"
        "**Scope**: full\n"
        f"**Claim ledger snapshot:** {snapshot_hash}\n"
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


def test_full_ledger_clearance_and_invalidation_on_access_json_edit(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    script = repo / "analysis" / "qc" / "scripts" / "split.py"
    script.write_text(
        f"import sys\nfrom pathlib import Path\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import record_ids, record_disjoint, register_value\n"
        "train = ['c1', 'c2', 'c3']\n"
        "test = ['c4', 'c5']\n"
        "Path('outputs/split_summary.csv').write_text('split,n\\ntrain,3\\ntest,2\\n', encoding='utf-8')\n"
        "record_ids('train_cells', train, axis='row', role='used', ordered=True)\n"
        "record_ids('train_copy', train, axis='row', role='used', ordered=True)\n"
        "record_ids('test_cells', test, axis='row', role='used', ordered=True)\n"
        "record_disjoint('train_cells', train, 'test_cells', test, axis='row')\n"
        "register_value('n_train', len(train), source={'path': 'outputs/split_summary.csv', "
        "'locator': {'row': 'train', 'column': 'n'}})\n",
        encoding="utf-8",
    )
    run = subprocess.run([sys.executable, str(script)], cwd=repo / "analysis" / "qc", capture_output=True, text=True)
    assert run.returncode == 0, run.stderr

    ledger = _ledger_with_checks(
        [
            {
                "kind": "same_set",
                "records": [
                    "analysis/qc/outputs/access.json#train_cells",
                    "analysis/qc/outputs/access.json#train_copy",
                ],
            },
            {
                "kind": "same_order",
                "records": [
                    "analysis/qc/outputs/access.json#train_cells",
                    "analysis/qc/outputs/access.json#train_copy",
                ],
            },
            {
                "kind": "count_equals_value",
                "record": "analysis/qc/outputs/access.json#train_cells",
                "value_key": "n_train",
            },
            {
                "kind": "disjoint_certified",
                "left": "analysis/qc/outputs/access.json#train_cells",
                "right": "analysis/qc/outputs/access.json#test_cells",
            },
        ],
        scripts=["analysis/qc/scripts/split.py"],
    )
    ledger_path = repo / ".living" / "claims.json"
    cm.save_ledger(ledger, ledger_path, repo)

    # 1. CLI verify passes under strict provenance
    cli = [sys.executable, str(HERE / "claim_ledger.py")]
    ver_ok = subprocess.run([*cli, "verify", "--repo", str(repo), "--json"], capture_output=True, text=True)
    assert ver_ok.returncode == 0, ver_ok.stdout + ver_ok.stderr
    ver_payload = json.loads(ver_ok.stdout)
    assert ver_payload["passed"] is True
    assert ver_payload["provenance"]["claims"]["C1"]["status"] == "verified"

    # 2. CLI plan-review records snapshot
    plan_proc = subprocess.run(
        [*cli, "plan-review", "--repo", str(repo), "--analysis-dir", "analysis/qc", "--write", "--json"],
        capture_output=True,
        text=True,
    )
    assert plan_proc.returncode == 0, plan_proc.stdout + plan_proc.stderr
    plan = json.loads(plan_proc.stdout)
    snap = plan["full_snapshot_hash"]
    review_md = _write_clean_review_report(repo, snap)

    # 3. CLI ingest-review --clear C1 --full --write succeeds under strict provenance (eval_vf == prov_vf!)
    ing_proc = subprocess.run(
        [*cli, "ingest-review", str(review_md), "--repo", str(repo), "--clear", "C1", "--full", "--write", "--json"],
        capture_output=True,
        text=True,
    )
    assert ing_proc.returncode == 0, ing_proc.stdout + ing_proc.stderr
    ingest = json.loads(ing_proc.stdout)
    assert "C1" in ingest["cleared_claims"], ingest
    ev_after = cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo)
    assert ev_after.claims["C1"].effective_state == "standing"

    # 4. Editing access.json invalidates C1 immediately (hash_changed_since_review)!
    _write_access(
        repo,
        "qc",
        records=[
            _rec("train_cells", ["c1", "c2", "c3", "c9"], ordered=True),
            _rec("train_copy", ["c1", "c2", "c3", "c9"], ordered=True),
            _rec("test_cells", ["c4", "c5"], ordered=True),
        ],
        disjoint=[_disj("train_cells", ["c1", "c2", "c3", "c9"], "test_cells", ["c4", "c5"])],
    )
    ev_dirty = cl.evaluate_ledger(cm.load_ledger(ledger_path, repo), repo)
    assert ev_dirty.claims["C1"].effective_state == "open"
    assert any("hash_changed_since_review" in r for r in ev_dirty.claims["C1"].reasons)
    # And provenance catches n_train=3 vs train_cells.distinct=4!
    assert ev_dirty.claims["C1"].provenance_status == "contradiction"


def test_mid_verdict_access_json_mutation_caught_by_snapshot_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    p = _write_access(repo, "qc", records=[_rec("a", ["c1", "c2"]), _rec("b", ["c1", "c2"])])
    ledger = _ledger_with_checks([{
        "kind": "same_set",
        "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b"],
    }])

    real_verify = cpv.cab.verify_access_bindings

    def _mutate_after_read(*args, **kwargs):
        out = real_verify(*args, **kwargs)
        # Atomic replace of access.json mid-verdict (before SnapshotRegistry final check)
        tmp_new = p.with_suffix(".tmp")
        tmp_new.write_text(
            json.dumps({
                "schema": "mycelium.access.v1",
                "namespace": "qc",
                "records": [_rec("a", ["c1", "c2"]), _rec("b", ["c9"])],
            }) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_new, p)
        return out

    monkeypatch.setattr(cpv.cab, "verify_access_bindings", _mutate_after_read)
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="no-contradictions")
    c1 = res["claims"]["C1"]
    assert c1["status"] == "contradiction"
    assert any(i["code"] == "source_changed_during_verification" for i in c1["contradictions"])


# ---------------------------------------------------------------------------
# 7. Codex review P1/P2 regressions
# ---------------------------------------------------------------------------


def test_disjoint_rejects_identical_nonempty_sets_but_allows_two_empty_sets(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    fake_zero_att = _disj("a", ["c1", "c2"], "b", ["c1", "c2"])
    fake_zero_att["overlap_count"] = 0  # forged zero overlap for identical nonempty sets!
    _write_access(
        repo,
        "qc",
        records=[
            _rec("a", ["c1", "c2"]),
            _rec("b", ["c1", "c2"]),
            _rec("e1", []),
            _rec("e2", []),
        ],
        disjoint=[fake_zero_att, _disj("e1", [], "e2", [])],
    )
    bad = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "disjoint_certified",
            "left": "analysis/qc/outputs/access.json#a",
            "right": "analysis/qc/outputs/access.json#b",
        }]),
        repo,
        default_mode="strict",
    )["claims"]["C1"]
    assert bad["status"] == "contradiction"
    assert any(c["code"] == "access_disjoint_overlap" for c in bad["contradictions"])

    ok_empty = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "disjoint_certified",
            "left": "analysis/qc/outputs/access.json#e1",
            "right": "analysis/qc/outputs/access.json#e2",
        }]),
        repo,
        default_mode="strict",
    )["claims"]["C1"]
    assert ok_empty["status"] == "verified"


def test_same_order_catches_count_mismatch_when_order_hash_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(
        repo,
        "qc",
        records=[
            _rec("ord_one", ["x"], ordered=True),
            _rec("unord_two", ["x", "x"], ordered=False),
        ],
    )
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "same_order",
            "records": [
                "analysis/qc/outputs/access.json#ord_one",
                "analysis/qc/outputs/access.json#unord_two",
            ],
        }]),
        repo,
        default_mode="no-contradictions",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert any(c["code"] == "access_order_mismatch" for c in res["contradictions"])
    assert any(u["code"] == "access_order_hash_missing" for u in res["unverified"])
    assert res["blocking_reasons"]


def test_disjoint_surfaces_overlap_even_when_named_records_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    # record_disjoint called alone without record_ids (records: []) with overlap_count=2
    _write_access(
        repo,
        "qc",
        records=[],
        disjoint=[_disj("train", ["c1", "c2"], "test", ["c1", "c2", "c3"])],
    )
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "disjoint_certified",
            "left": "analysis/qc/outputs/access.json#train",
            "right": "analysis/qc/outputs/access.json#test",
        }]),
        repo,
        default_mode="no-contradictions",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert any(c["code"] == "access_disjoint_overlap" and c["overlap_count"] == 2 for c in res["contradictions"])
    assert res["blocking_reasons"]


def test_duplicate_record_via_hard_link_rejected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    acc = _write_access(repo, "qc", records=[_rec("a", ["c1", "c2"], ordered=True)])
    hl = acc.parent / "access_alias.json"
    os.link(acc, hl)

    for chk in (
        {"kind": "same_set", "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access_alias.json#a"]},
        {"kind": "same_order", "records": ["analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access_alias.json#a"]},
        {"kind": "disjoint_certified", "left": "analysis/qc/outputs/access.json#a", "right": "analysis/qc/outputs/access_alias.json#a"},
    ):
        res = cpv.verify_ledger_provenance(_ledger_with_checks([chk]), repo, default_mode="no-contradictions")["claims"]["C1"]
        assert res["status"] == "contradiction", chk
        assert any(c["code"] == "access_check_invalid" for c in res["contradictions"]), res


@pytest.mark.parametrize("doc", [
    # Unhashable axis in record must not raise TypeError
    {"schema": "mycelium.access.v1", "namespace": "qc", "records": [
        {"name": "a", "axis": [], "role": "used", "count": 1, "distinct": 1, "id_set_sha256": "a" * 64},
        _rec("b", ["c1"]),
    ]},
    # Unhashable axis in disjoint entry must not raise TypeError
    {"schema": "mycelium.access.v1", "namespace": "qc", "records": [_rec("a", ["c1"]), _rec("b", ["c1"])],
     "disjoint": [{"left": "a", "right": "b", "axis": [], "left_distinct": 1, "right_distinct": 1,
                   "left_id_set_sha256": "a" * 64, "right_id_set_sha256": "b" * 64, "overlap_count": 0}]},
    # Invalid role enum
    {"schema": "mycelium.access.v1", "namespace": "qc", "records": [
        {"name": "a", "axis": "row", "role": "bogus", "count": 1, "distinct": 1, "id_set_sha256": "a" * 64},
        _rec("b", ["c1"]),
    ]},
    # Explicit null source
    {"schema": "mycelium.access.v1", "namespace": "qc", "records": [
        {"name": "a", "axis": "row", "role": "used", "count": 1, "distinct": 1,
         "id_set_sha256": rv.id_set_fingerprint(["c1"])[0], "source": None},
        _rec("b", ["c1"]),
    ]},
    # Explicit null order_sha256
    {"schema": "mycelium.access.v1", "namespace": "qc", "records": [
        {"name": "a", "axis": "row", "role": "used", "count": 1, "distinct": 1,
         "id_set_sha256": rv.id_set_fingerprint(["c1"])[0], "order_sha256": None},
        _rec("b", ["c1"]),
    ]},
    # Forbidden locator key inside access_source
    {"schema": "mycelium.access.v1", "namespace": "qc", "records": [
        {"name": "a", "axis": "row", "role": "used", "count": 1, "distinct": 1,
         "id_set_sha256": rv.id_set_fingerprint(["c1"])[0],
         "source": {"path": "analysis/qc/cells.csv", "sha256": "a" * 64, "locator": "SECRET_ID"}},
        _rec("b", ["c1"]),
    ]},
])
def test_unhashable_axis_and_schema_invalid_records_fail_closed(tmp_path: Path, doc: dict) -> None:
    repo = _make_repo(tmp_path)
    (repo / "analysis" / "qc" / "outputs" / "access.json").write_text(json.dumps(doc), encoding="utf-8")
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_set", "records": [
            "analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b",
        ]}]),
        repo,
        default_mode="strict",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert any(c["code"] == "access_file_invalid" for c in res["contradictions"])


def test_symlinked_outputs_parent_dir_classified_as_unsafe_contradiction(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    outside = tmp_path / "outside_outputs"
    outside.mkdir()
    (outside / "access.json").write_text(
        json.dumps({"schema": "mycelium.access.v1", "namespace": "qc", "records": [_rec("a", ["c1"]), _rec("b", ["c1"])]}),
        encoding="utf-8",
    )
    outputs = repo / "analysis" / "qc" / "outputs"
    outputs.rmdir()
    outputs.symlink_to(outside, target_is_directory=True)

    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_set", "records": [
            "analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b",
        ]}]),
        repo,
        default_mode="no-contradictions",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert res["contradictions"][0]["code"] == "access_file_unsafe_path"
    assert res["blocking_reasons"]


def test_reused_stale_value_entry_preserves_binding_contradiction_and_dedups_claim_issues(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    tbl = repo / "analysis" / "qc" / "outputs" / "counts.csv"
    tbl.write_text("metric,n\ncells,2\n", encoding="utf-8")
    old_sha = hashlib.sha256(tbl.read_bytes()).hexdigest()
    # Mutate backing CSV so registered n_cells is stale
    tbl.write_text("metric,n\ncells,9\n", encoding="utf-8")

    _write_access(repo, "qc", records=[_rec("c_a", ["c1", "c2"]), _rec("c_b", ["c1", "c2"])])
    _write_numbers(
        repo,
        "qc",
        [{
            "key": "n_cells",
            "value": 2,
            "source": {
                "path": "analysis/qc/outputs/counts.csv",
                "sha256": old_sha,
                "locator": {"row": "cells", "column": "n"},
            },
        }],
    )
    # Value file ALSO explicitly declared in depends_on.value_files (checked upstream) AND reused by 2 checks!
    ledger = _ledger_with_checks(
        [
            {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#c_a", "value_key": "n_cells"},
            {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#c_b", "value_key": "n_cells"},
        ],
        value_files=["analysis/qc/outputs/numbers.json"],
    )
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert res["status"] == "contradiction"
    # BOTH access_bindings must report contradiction (never falsely "verified"!)
    assert [b["status"] for b in res["access_bindings"]] == ["contradiction", "contradiction"]
    # And claim-level stale contradiction should NOT be duplicated!
    stale_contras = [c for c in res["contradictions"] if c["code"] == "report_value_stale_value"]
    assert len(stale_contras) == 1


def test_invalid_utf8_access_json_classified_as_contradiction(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "analysis" / "qc" / "outputs" / "access.json").write_bytes(b"\xff")
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{"kind": "same_set", "records": [
            "analysis/qc/outputs/access.json#a", "analysis/qc/outputs/access.json#b",
        ]}]),
        repo,
        default_mode="no-contradictions",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert res["contradictions"][0]["code"] == "access_file_invalid"
    assert res["blocking_reasons"]


def test_impossible_empty_population_fingerprints_rejected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    empty_sha = hashlib.sha256(b"").hexdigest()
    _write_access(
        repo,
        "qc",
        records=[
            {"name": "bad_zero", "axis": "row", "role": "used", "count": 12, "distinct": 0, "id_set_sha256": empty_sha},
            _rec("empty_ok", []),
        ],
        disjoint=[{
            "left": "bad_zero", "right": "empty_ok", "axis": "row",
            "left_distinct": 0, "right_distinct": 0,
            "left_id_set_sha256": empty_sha, "right_id_set_sha256": empty_sha,
            "overlap_count": 0,
        }],
    )
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "disjoint_certified",
            "left": "analysis/qc/outputs/access.json#bad_zero",
            "right": "analysis/qc/outputs/access.json#empty_ok",
        }]),
        repo,
        default_mode="strict",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert any(c["code"] == "access_file_invalid" for c in res["contradictions"])


def test_conflicting_attestations_detected_when_one_record_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _write_access(
        repo, "a",
        records=[_rec("train", ["c1", "c2"])],
        disjoint=[_disj("train", ["c1", "c2"], "test", ["c3", "c4"])],
    )
    _write_access(
        repo, "b",
        records=[],
        disjoint=[_disj("train", ["c1", "c2"], "test", ["c8", "c9"])],
    )
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "disjoint_certified",
            "left": "analysis/a/outputs/access.json#train",
            "right": "analysis/b/outputs/access.json#test",
        }]),
        repo,
        default_mode="no-contradictions",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert any(c["code"] == "access_disjoint_ambiguous" for c in res["contradictions"])
    assert res["blocking_reasons"]


def test_auto_value_index_errors_propagate_to_dependent_count_binding(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    tbl = repo / "analysis" / "qc" / "outputs" / "counts.csv"
    tbl.write_text("metric,n\ncells,2\n", encoding="utf-8")
    tbl_sha = hashlib.sha256(tbl.read_bytes()).hexdigest()
    _write_access(repo, "qc", records=[_rec("cells", ["c1", "c2"])])
    # Duplicate key 'n' in numbers.json -> build_value_index emits md-values-invalid!
    _write_numbers(
        repo,
        "qc",
        [
            {"key": "n", "value": 2, "source": {
                "path": "analysis/qc/outputs/counts.csv", "sha256": tbl_sha,
                "locator": {"row": "cells", "column": "n"},
            }},
            {"key": "n", "value": 99},
        ],
    )
    res = cpv.verify_ledger_provenance(
        _ledger_with_checks([{
            "kind": "count_equals_value",
            "record": "analysis/qc/outputs/access.json#cells",
            "value_key": "n",
        }]),
        repo,
        default_mode="strict",
    )["claims"]["C1"]
    assert res["status"] == "contradiction"
    assert res["access_bindings"][0]["status"] == "contradiction"


def test_count_equals_value_batches_source_verification_and_supports_hash_in_record_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    tbl = repo / "analysis" / "qc" / "outputs" / "counts.csv"
    tbl.write_text("metric,n\na,1\nb,2\nc,3\n", encoding="utf-8")
    tbl_sha = hashlib.sha256(tbl.read_bytes()).hexdigest()
    _write_access(
        repo,
        "qc",
        records=[
            _rec("cohort#1", ["c1"]),
            _rec("cohort#2", ["c1", "c2"]),
            _rec("cohort#3", ["c1", "c2", "c3"]),
        ],
    )
    _write_numbers(
        repo,
        "qc",
        [
            {"key": f"n_{name}", "value": val, "source": {
                "path": "analysis/qc/outputs/counts.csv", "sha256": tbl_sha,
                "locator": {"row": name, "column": "n"},
            }}
            for name, val in (("a", 1), ("b", 2), ("c", 3))
        ],
    )
    calls = 0
    real_check = cpv.crv.check_numbers

    def _counting_check(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_check(*args, **kwargs)

    monkeypatch.setattr(cpv.crv, "check_numbers", _counting_check)
    ledger = _ledger_with_checks([
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cohort#1", "value_key": "n_a"},
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cohort#2", "value_key": "n_b"},
        {"kind": "count_equals_value", "record": "analysis/qc/outputs/access.json#cohort#3", "value_key": "n_c"},
    ])
    res = cpv.verify_ledger_provenance(ledger, repo, default_mode="strict")["claims"]["C1"]
    assert res["status"] == "verified", res
    assert calls == 1  # All 3 count checks batched into ONE crv.check_numbers call!
