"""The provenance schema file describes the records Mycelium really writes.

Real outputs produced here (a v2 manifest from the observer and extractor,
index query results, a report fragment with a hash-linked number, checker
findings, the ledger template) must validate against their entry points in
skills/core/references/provenance-schema.json, and malformed records must
not. CI sets MYCELIUM_REQUIRE_JSONSCHEMA=1, so a missing validator fails
there instead of skipping.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

SCHEMA_PATH = HERE.parent / "references" / "provenance-schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text())

try:
    import jsonschema
except ImportError:  # pragma: no cover - CI requires it
    jsonschema = None
    if os.environ.get("MYCELIUM_REQUIRE_JSONSCHEMA") == "1":
        raise
pytestmark = [
    pytest.mark.platform,
    pytest.mark.skipif(jsonschema is None, reason="jsonschema is not installed"),
]

ENTRY_POINTS = {
    "manifest_v1", "manifest_v2", "analysis_event", "data_command", "skip", "observation",
    "file_record", "step", "lineage_index", "index_query_result", "report_fragment",
    "report_number", "value_source", "report_finding", "sample_ledger",
    "declared_steps", "declared_step", "declared_file", "dataset_source",
}


def validator(entry: str):
    return jsonschema.Draft202012Validator({"$ref": f"#/$defs/{entry}", "$defs": SCHEMA["$defs"]})


def valid(entry: str, document) -> list[str]:
    return [error.message for error in validator(entry).iter_errors(document)]


def test_the_schema_is_well_formed_and_exposes_its_entry_points() -> None:
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    assert ENTRY_POINTS <= set(SCHEMA["$defs"])


@pytest.fixture(scope="module")
def produced(tmp_path_factory) -> dict:
    """One realistic project run: two observed calls rewrite an output, a
    number is registered against the first version, the index is queried."""
    import extract_data_lineage as stop
    import lineage_index as li
    import test_lineage_index as tli

    root = tmp_path_factory.mktemp("proj") / "repo"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "data").mkdir()
    (root / "out").mkdir()
    (root / "analysis" / "qc" / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "data" / "in.csv").write_text("a\n1\n")
    (root / "fit.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv').to_csv('out/res.csv')\n")
    import time

    time.sleep(0.05)
    tli._run_call(root, "t1", "OMP_NUM_THREADS=2 python fit.py --seed 3",
                  lambda: (root / "out" / "res.csv").write_text("v1\n"))
    script = root / "analysis" / "qc" / "scripts" / "reg.py"
    script.write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\nfrom register_value import register_value\n"
        f"register_value('n', 1, source={{'path': {str(root / 'out' / 'res.csv')!r}, "
        "'locator': {'row': 0}})\n"
        "register_value('plain', 2)\n")
    subprocess.run([sys.executable, str(script)], check=True, cwd=root / "analysis" / "qc")
    tli._run_call(root, "t2", "python fit.py", lambda: (root / "out" / "res.csv").write_text("v2\n"))
    manifest = stop.extract(root / "events.tmp", "sess", str(root), root / ".mycelium" / "io" / "obs")
    stop.write_manifest_atomic(root / ".living" / "log" / "data-lineage" / "sess.json", manifest)
    index = li.load(root)
    fragment = json.loads((root / "analysis" / "qc" / "outputs" / "numbers.json").read_text())
    findings = json.loads(subprocess.run(
        [sys.executable, str(HERE / "check_report_values.py"), "--fragment",
         str(root / "analysis" / "qc" / "outputs" / "numbers.json"), "--json"],
        capture_output=True, text=True).stdout)["findings"]
    return {
        "manifest": manifest,
        "by_hash": li.query_hash(index, hashlib.sha256(b"v1\n").hexdigest()),
        "by_path": li.query_path(index, "out/res.csv"),
        "summary": li.summary(index),
        "fragment": fragment,
        "findings": findings,
    }


def test_a_real_v2_manifest_validates(produced: dict) -> None:
    manifest = produced["manifest"]
    assert valid("manifest_v2", manifest) == []
    action = manifest["actions"][0]
    assert action["step"]["env"] == {"OMP_NUM_THREADS": "2"}
    for observation in manifest["observations"]:
        assert valid("observation", observation) == []


def test_real_index_results_validate(produced: dict) -> None:
    assert valid("index_query_result", json.loads(json.dumps(produced["by_hash"],
                                                              default=str))) == []
    assert valid("index_query_result", json.loads(json.dumps(produced["by_path"],
                                                              default=str))) == []
    assert valid("lineage_index", produced["summary"]) == []


def test_real_report_records_validate(produced: dict) -> None:
    assert valid("report_fragment", produced["fragment"]) == []
    codes = {f["code"] for f in produced["findings"]}
    assert codes == {"stale-value", "unchecked-value"}
    for finding in produced["findings"]:
        assert valid("report_finding", finding) == []


def test_the_ledger_template_validates() -> None:
    template = json.loads((HERE.parent / "templates" / "samples.ledger.json").read_text())
    assert valid("sample_ledger", template) == []


def test_a_v1_manifest_validates_as_v1_not_v2() -> None:
    v1 = {"session_id": "old", "repo_root": "/r", "actions": [
        {"ts": "2026-10-01T00:00:00Z", "inputs": [{"path": "/r/a", "sha256": "a" * 64}],
         "outputs": [], "filters_detected": [".query(x)"]}], "summary": {}}
    assert valid("manifest_v1", v1) == []
    assert valid("manifest_v2", v1) != []
    assert valid("manifest_v1", {**v1, "schema": "mycelium.data_lineage.manifest.v2"}) != []


@pytest.mark.parametrize(
    ("entry", "document"),
    [
        ("analysis_event", {}),
        ("file_record", {"path": "/a", "sha256": "NOT-A-HASH"}),
        ("value_source", {"path": "x.csv", "sha256": "a" * 64}),
        ("value_source", {"path": "x.csv", "sha256": "a" * 64, "locator": {"colour": "red"}}),
        ("value_source", {"path": "x.csv", "sha256": "a" * 64, "locator": {"row": -1}}),
        ("value_source", {"path": "x.csv", "sha256": "a" * 64, "locator": {"where": {}}}),
        ("value_source", {"path": "x.csv", "sha256": "a" * 64, "locator": {"pointer": "no-slash"}}),
        ("value_source", {"path": "x.csv", "sha256": "a" * 64, "locator": "x", "role": "primary"}),
        ("observation", {"kind": "observation", "observation_id": "c", "status": "fine"}),
        ("sample_ledger", {"schema": "mycelium.sample_ledger.v1", "file": "s.tsv"}),
        ("report_finding", {"schema": "mycelium.report_finding.v1", "code": "ok",
                            "severity": "error", "message": "m"}),
        ("step", {"env": {"X": 5}}),
        ("declared_steps", {"schema": "mycelium.declared_steps.v1", "analysis": "a"}),
        ("declared_file", {"path": "a", "sha256": None, "size_bytes": None,
                           "hash_status": "fine"}),
        ("declared_step", {"step_id": "x", "tool": "make", "step": "s", "workflow_file": None,
                           "inputs": [], "outputs": []}),
    ],
)
def test_malformed_records_are_rejected(entry: str, document) -> None:
    assert valid(entry, document) != []


def test_access_records_and_multi_source_numbers_validate(tmp_path: Path) -> None:
    root = tmp_path / "p"
    (root / ".living").mkdir(parents=True)
    (root / "analysis" / "qc" / "scripts").mkdir(parents=True)
    (root / "analysis" / "qc" / "t.csv").write_text("a\n")
    (root / "analysis" / "qc" / "c.yaml").write_text("k: 1\n")
    script = root / "analysis" / "qc" / "scripts" / "s.py"
    script.write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value, record_ids, record_disjoint\n"
        "record_ids('cells', ['a', 'b'], axis='row', role='used', source='t.csv', ordered=True)\n"
        "record_ids('test_cells', ['c'], axis='row', role='used')\n"
        "record_disjoint('cells', ['a', 'b'], 'test_cells', ['c'], axis='row')\n"
        "register_value('n', 2, source=[{'path': 't.csv', 'locator': 'rows'},"
        " {'path': 'c.yaml', 'locator': {'key': 'k'}}])\n")
    subprocess.run([sys.executable, str(script)], check=True, cwd=root / "analysis" / "qc")
    out = root / "analysis" / "qc" / "outputs"
    assert valid("access_fragment", json.loads((out / "access.json").read_text())) == []
    assert valid("report_fragment", json.loads((out / "numbers.json").read_text())) == []
    assert valid("access_record", {"name": "x", "axis": "column", "role": "used", "count": 1,
                                   "distinct": 1, "id_set_sha256": "a" * 64}) != []
    # Reject raw ids or negative overlap_count in access_disjoint_record.
    assert valid("access_disjoint_record", {
        "left": "a", "right": "b", "axis": "row", "left_distinct": 1, "right_distinct": 1,
        "left_id_set_sha256": "a" * 64, "right_id_set_sha256": "b" * 64, "overlap_count": 0,
        "raw_ids": ["secret"],
    }) != []
    assert valid("access_disjoint_record", {
        "left": "a", "right": "b", "axis": "row", "left_distinct": 1, "right_distinct": 1,
        "left_id_set_sha256": "a" * 64, "right_id_set_sha256": "b" * 64, "overlap_count": -1,
    }) != []

    # Validate dataset_source template & reject invalid dataset_source fields.
    template_source = json.loads((HERE.parent / "templates" / "source.json").read_text())
    assert valid("dataset_source", template_source) == []
    assert valid("dataset_source", {
        "schema": "mycelium.dataset_source.v1",
        "accession": "GSE223003",
        "citation": {"first_author": "Zheng", "year": 2024, "pmid": "not-digits"},
    }) != []
    assert valid("dataset_source", {
        "schema": "mycelium.dataset_source.v1",
        "accession": "GSE223003",
        "unknown_field": True,
    }) != []


def test_declared_step_records_and_their_index_results_validate(tmp_path: Path) -> None:
    """A real exported record (Snakemake and DVC), and index answers that
    join a declared output to an observed write or carry it on its own."""
    import export_declared_steps as eds
    import lineage_index as li
    import test_export_declared_steps as texp
    import test_lineage_index as tli

    root = tmp_path / "repo"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    raw = texp.two_rule_snakemake(root)
    if eds._yaml_loader() is not None:
        texp.put(root, "data/raw/z.csv", "z")
        texp.put(root, "analysis/zz/dvc.yaml", "stages:\n  s:\n    wdir: ../..\n    cmd: x\n")
        texp.put(root, "analysis/zz/dvc.lock",
                 "schema: '2.0'\nstages:\n  s:\n    cmd: x\n    deps:\n"
                 + texp.lock_entry("data/raw/z.csv", b"z"))
        assert eds.main(["--root", str(root), "dvc"]) == 0
    assert eds.main(["--root", str(root), "snakemake"]) == 0
    for record in sorted((root / eds.RECORD_DIR).rglob("*.json")):
        assert valid("declared_steps", json.loads(record.read_text())) == [], record.name
    # A re-checked step whose file went missing keeps what it vouched for.
    gone = root / "analysis/ef/outputs/ok.txt"
    kept = gone.read_bytes()
    for meta in (root / ".snakemake" / "metadata").iterdir():
        meta.unlink()
    gone.unlink()
    assert eds.main(["--root", str(root), "snakemake"]) == 0
    doc = json.loads((root / eds.record_path("snakemake", "ef_fit")).read_text())
    assert any("recorded" in o for s in doc["steps"] for o in s["outputs"])
    assert valid("declared_steps", doc) == []
    gone.write_bytes(kept)
    out = "analysis/ef/outputs/summary.json"
    tli.write_store(root, [tli.observation(root, "c1", created=[(out, texp.sha(raw[out]))],
                                           pre=1, post=2)])
    (root / "Snakefile").write_text("rule all:\n    input: []\n")
    tli.write_manifest(root, "m1", actions=[tli.action(root, "e1", "c1",
                                                       script=str(root / "Snakefile"))])
    index = li.load(root)
    joined = li.query_path(index, out)
    assert joined["writes"][0]["declared_steps"][0]["declared_hash_origin"] == \
        "declared-at-export"
    alone = li.query_path(index, "analysis/ef/outputs/clean.csv")
    assert alone["writes"][0]["evidence"] == "declared"
    read = li.query_path(index, "data/raw/counts.csv")
    assert read["readers"][0]["source"] == "declared"
    for result in (joined, alone, read,
                   li.query_event(index, "declared:" + doc["steps"][0]["step_id"]),
                   li.query_hash(index, texp.sha(raw[out]))):
        assert valid("index_query_result", json.loads(json.dumps(result, default=str))) == []


def test_locator_findings_and_new_locator_sources_validate(tmp_path: Path) -> None:
    import check_report_values as crv

    root = tmp_path / "loc_schema"
    (root / ".living").mkdir(parents=True)
    csv_p = root / "t.csv"
    csv_p.write_text("arm,count\nA,10\nA,20\nB,30\n", encoding="utf-8")
    csv_sha = hashlib.sha256(csv_p.read_bytes()).hexdigest()
    json_p = root / "s.json"
    json_p.write_text('{"x": {"y": 42}}\n', encoding="utf-8")
    json_sha = hashlib.sha256(json_p.read_bytes()).hexdigest()

    sources = [
        {"path": "t.csv", "sha256": csv_sha,
         "locator": {"where": {"arm": "B"}, "column": "count"}, "role": "value"},
        {"path": "t.csv", "sha256": csv_sha,
         "locator": {"row": "B", "index_col": "arm", "column": "count"}, "role": "dependency"},
        {"path": "s.json", "sha256": json_sha, "locator": {"pointer": "/x/y"}},
    ]
    for src in sources:
        assert valid("value_source", src) == [], src

    findings = crv.check_numbers([
        {"id": "mm", "value": 99, "source": {
            "path": "t.csv", "sha256": csv_sha, "locator": {"where": {"arm": "B"}, "column": "count"}}},
        {"id": "miss", "value": 1, "source": {
            "path": "s.json", "sha256": json_sha, "locator": {"pointer": "/x/missing"}}},
        {"id": "amb", "value": 10, "source": {
            "path": "t.csv", "sha256": csv_sha, "locator": {"row": "A", "column": "count"}}},
        {"id": "leg", "value": 1, "source": {
            "path": "t.csv", "sha256": csv_sha, "locator": "row=B,col=count"}},
    ], root, include_unchecked_locators=True)
    assert {f["code"] for f in findings} == {
        "locator-value-mismatch", "locator-missing", "locator-ambiguous", "locator-unchecked"
    }
    for finding in findings:
        assert valid("report_finding", finding) == [], finding

    # [P3-14 + R3 P2-3] Three-way format-aware parity corpus: schema, check_report_values,
    # register_value, AND live check_numbers() agree on every supported & unsupported format!
    import register_value as rv

    xlsx_p = root / "book.xlsx"
    xlsx_p.write_bytes(b"fake-xlsx")
    xlsx_sha = hashlib.sha256(xlsx_p.read_bytes()).hexdigest()
    pq_p = root / "tbl.parquet"
    pq_p.write_bytes(b"fake-parquet")
    pq_sha = hashlib.sha256(pq_p.read_bytes()).hexdigest()
    h5_p = root / "adata.h5ad"
    h5_p.write_bytes(b"fake-h5ad")
    h5_sha = hashlib.sha256(h5_p.read_bytes()).hexdigest()
    rec_p = root / "records.json"
    rec_p.write_text('[{"arm": "B", "count": 30}]\n', encoding="utf-8")
    rec_sha = hashlib.sha256(rec_p.read_bytes()).hexdigest()

    valid_format_cases = [
        ("t.csv", csv_sha, "legacy text"),
        ("t.csv", csv_sha, {"row": 0, "column": "count"}),
        ("t.csv", csv_sha, {"row": "B", "column": "count"}),
        ("t.csv", csv_sha, {"row": "B", "index_col": "arm", "column": "count"}),
        ("t.csv", csv_sha, {"where": {"arm": "B"}, "column": "count"}),
        ("t.csv", csv_sha, {"cell": "B2"}),
        ("t.csv", csv_sha, {"query": "arm == 'B'"}),
        ("s.json", json_sha, {"key": "x.y"}),
        ("s.json", json_sha, {"pointer": "/x/y"}),
        ("s.json", json_sha, {"pointer": "/a~1b/c~0d"}),
        ("records.json", rec_sha, {"row": 0, "column": "count"}),
        ("records.json", rec_sha, {"row": "B", "index_col": "arm", "column": "count"}),
        ("records.json", rec_sha, {"where": {"arm": "B"}, "column": "count"}),
        ("book.xlsx", xlsx_sha, {"sheet": 0, "cell": "B2"}),
        ("book.xlsx", xlsx_sha, {"sheet": "Summary", "cell": "B2"}),
        ("book.xlsx", xlsx_sha, {"sheet": 0, "row": 1, "column": 2}),
        ("tbl.parquet", pq_sha, {"column": 2}),
        ("adata.h5ad", h5_sha, {"key": 1}),
    ]
    invalid_format_cases = [
        ("t.csv", csv_sha, ""),
        ("t.csv", csv_sha, "   "),
        ("t.csv", csv_sha, {}),
        ("t.csv", csv_sha, {"colour": "red"}),
        ("t.csv", csv_sha, {"row": -1}),
        ("t.csv", csv_sha, {"row": True}),
        ("t.csv", csv_sha, {"row": 1.5}),
        ("t.csv", csv_sha, {"column": -1}),
        ("t.csv", csv_sha, {"column": True}),
        ("t.csv", csv_sha, {"key": -1}),
        ("t.csv", csv_sha, {"key": False}),
        ("book.xlsx", xlsx_sha, {"sheet": -1, "cell": "B2"}),
        ("book.xlsx", xlsx_sha, {"sheet": True, "cell": "B2"}),
        ("book.xlsx", xlsx_sha, {"sheet": 0.5, "cell": "B2"}),
        ("t.csv", csv_sha, {"index_col": "arm"}),
        ("t.csv", csv_sha, {"row": 0, "index_col": "arm", "column": "count"}),
        ("t.csv", csv_sha, {"row": 0, "where": {"arm": "B"}}),
        ("s.json", json_sha, {"key": "x", "pointer": "/x"}),
        ("s.json", json_sha, {"pointer": "no-slash"}),
        ("s.json", json_sha, {"pointer": "/bad~2escape"}),
        ("s.json", json_sha, {"pointer": "/trailing~"}),
        ("t.csv", csv_sha, {"cell": "B2", "column": "count"}),
        ("s.json", json_sha, {"key": "x", "column": "count"}),
        ("t.csv", csv_sha, {"query": "arm == 'B'", "row": 0, "column": "count"}),
        ("t.csv", csv_sha, {"where": {}}),
        # Format-specific mismatches rejected across schema, registration, and evaluation:
        ("t.csv", csv_sha, {"row": 0, "column": 1}),
        ("t.csv/", csv_sha, {"column": 2}),
        ("t.csv", csv_sha, {"sheet": 0, "cell": "B2"}),
        ("t.csv", csv_sha, {"cell": "not_a1"}),
        ("t.csv", csv_sha, {"key": "x"}),
        ("s.json", json_sha, {"key": 1}),
        ("s.json/.", json_sha, {"key": 1}),
        ("s.json", json_sha, {"cell": "A1"}),
        ("records.json", rec_sha, {"row": "B"}),
        ("records.json", rec_sha, {"row": 0, "column": 1}),
    ]
    for path_s, sha_s, loc in valid_format_cases:
        src = {"path": path_s, "sha256": sha_s, "locator": loc}
        assert valid("value_source", src) == [], f"schema rejected valid {(path_s, loc)!r}"
        assert crv._valid_locator_for_path(loc, path_s)[0] is True, f"crv rejected {(path_s, loc)!r}"
        assert rv._valid_locator_for_path(loc, path_s)[0] is True, f"rv rejected {(path_s, loc)!r}"
        res_f = crv.check_numbers([{"id": "p", "value": 1, "source": src}], root)
        assert not any(f["code"] == "source-invalid" for f in res_f), (path_s, loc, res_f)
    for path_s, sha_s, loc in invalid_format_cases:
        src = {"path": path_s, "sha256": sha_s, "locator": loc}
        assert valid("value_source", src) != [], f"schema accepted invalid {(path_s, loc)!r}"
        assert crv._valid_locator_for_path(loc, path_s)[0] is False, f"crv accepted {(path_s, loc)!r}"
        assert rv._valid_locator_for_path(loc, path_s)[0] is False, f"rv accepted {(path_s, loc)!r}"
        (res_f,) = crv.check_numbers([{"id": "p", "value": 1, "source": src}], root)
        assert res_f["code"] == "source-invalid", (path_s, loc, res_f)
        assert valid("report_finding", res_f) == [], res_f

    # [R4 P3-2] Trailing newline in a path name (`a.csv\n`) is NOT a `.csv` suffix in either
    # schema or Python validators.
    nl_src = {"path": "a.csv\n", "sha256": csv_sha, "locator": {"column": 2}}
    assert valid("value_source", nl_src) == []
    assert crv._valid_locator_for_path({"column": 2}, "a.csv\n")[0] is True
    assert rv._valid_locator_for_path({"column": 2}, "a.csv\n")[0] is True

    # [P3-10 + R4 P3-2] Documented Draft 2020-12 / RFC 8259 distinctions: JSON Schema treats
    # integral floats (0.0, 1.0) as "integer" and does not inspect Python in-memory lone
    # surrogates (\ud800), whereas both Python runtime validators strictly reject both.
    for path_s, sha_s, special_loc in (
        ("t.csv", csv_sha, {"row": 0.0}),
        ("book.xlsx", xlsx_sha, {"sheet": 1.0, "cell": "B2"}),
        ("tbl.parquet", pq_sha, {"column": 2.0}),
        ("adata.h5ad", h5_sha, {"key": 1.0}),
        ("s.json", json_sha, {"key": "\ud800"}),
        ("t.csv", csv_sha, {"where": {"x": "\ud800"}}),
    ):
        src = {"path": path_s, "sha256": sha_s, "locator": special_loc}
        assert valid("value_source", src) == [], f"expected Draft 2020-12 match for {special_loc!r}"
        assert crv._valid_locator(special_loc) is False
        assert rv._valid_locator_dict(special_loc) is False

    # [R3 P2-2 + P3-3] Truncated mismatch findings and non-string path findings validate cleanly!
    big_p = root / "big.json"
    big_p.write_text(json.dumps({"x": "Z" * 1000}), encoding="utf-8")
    big_sha = hashlib.sha256(big_p.read_bytes()).hexdigest()
    (trunc_f,) = crv.check_numbers([
        {"id": "t", "value": 0, "source": {"path": "big.json", "sha256": big_sha, "locator": {"key": "x"}}},
    ], root)
    assert trunc_f["source_value_truncated"] is True and trunc_f["source_value_length"] == 1000
    assert valid("report_finding", trunc_f) == [], trunc_f

    (non_str_path_f,) = crv.check_numbers([
        {"id": "x", "value": 1, "source": {"path": 123, "sha256": "0" * 64, "locator": {"row": 0}}},
    ], root)
    assert non_str_path_f["path"] is None
    assert valid("report_finding", non_str_path_f) == [], non_str_path_f

    # [R5 P2-2 + P2-3] `report_fragment` rejects ambiguous `numbers` + `values`,
    # and the value_source suffix regex is strictly linear on consecutive slashes!
    import time

    assert valid("report_fragment", {"namespace": "qc", "numbers": [], "values": []}) != []
    t_rx = time.process_time()
    slash_src = {"path": "a.csv" + "/" * 1000 + "x", "sha256": csv_sha, "locator": {"key": "v"}}
    assert valid("value_source", slash_src) == []
    assert (time.process_time() - t_rx) < 5.0


def test_malformed_ids_and_capped_observations_produce_schema_valid_v2_manifest(
    tmp_path: Path,
) -> None:
    """Malformed skip_id/event_id and capped/unavailable observations still yield a valid manifest_v2."""
    import extract_data_lineage as stop

    obs_dir = tmp_path / ".mycelium" / "io" / "obs" / "codex"
    obs_dir.mkdir(parents=True)
    (obs_dir / "s1.ndjson").write_text(
        "\n".join([
            json.dumps({
                "kind": "observation",
                "version": 1,
                "observation_id": "codex:c1",
                "host": "codex",
                "host_session_id": "s1",
                "status": "no-known-overlap",
                "observed_at": "2026-12-12T15:08:00Z",
                "changes": {
                    "created": [{"path": "out/a.csv"}],
                    "modified": [],
                    "deleted": [],
                    "counts": {"created": 2500, "modified": 0, "deleted": 0},
                    "capped": True,
                },
            }),
            json.dumps({
                "kind": "observation",
                "version": 1,
                "observation_id": "codex:c2",
                "host": "codex",
                "host_session_id": "s1",
                "status": "unavailable",
                "observed_at": "2026-12-12T15:09:00Z",
                "changes": None,
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    events_file = tmp_path / "events.ndjson"
    events_file.write_text(
        "\n".join([
            json.dumps({"kind": "skip", "skip_id": ["bad"], "skip_reason": "script-unreadable"}),
            json.dumps({
                "kind": "data_command",
                "event_id": {"bad": 1},
                "signals": ["data-path"],
                "observation_id": "codex:c1",
                "observation_session": "s1",
                "observation_status": "no-known-overlap",
            }),
            json.dumps({
                "kind": "data_command",
                "event_id": "",
                "signals": ["observation-unavailable"],
                "observation_id": "codex:c2",
                "observation_session": "s1",
                "observation_status": "unavailable",
            }),
            json.dumps({
                "ts": "2026-12-12T15:00:00Z",
                "event_id": "",
                "script": "run.py",
                "inputs": [],
                "outputs": [],
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    manifest = stop.extract(events_file, "sess-malformed", str(tmp_path), tmp_path / ".mycelium" / "io" / "obs")
    assert valid("manifest_v2", manifest) == []
    assert manifest["skipped"][0]["skip_id"] is None
    assert all(isinstance(dc["event_id"], str) and dc["event_id"] for dc in manifest["data_commands"])
    assert manifest["summary"]["observed_changes_capped"] is True
    assert manifest["summary"]["observed_changes_incomplete"] is True
    assert len(manifest["extraction_warnings"]) >= 3
