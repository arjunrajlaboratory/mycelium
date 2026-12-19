"""Report numbers are linked to the hash of the file they came from.

Item 5 of the provenance work: `register_value(..., source=...)` records the
source's repository-relative path, SHA-256 and locator; one checker
(`check_report_values`) flags numbers whose source changed, and both report
gates (`sync_html_report`, `check_html_report --manifest`) use it.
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

import check_report_values as crv  # noqa: E402
import lineage_index as li  # noqa: E402
import test_lineage_index as tli  # noqa: E402
import sync_html_report as shr  # noqa: E402
import io_observer as io  # noqa: E402

pytestmark = pytest.mark.platform

TABLE = "metric,count\npassing,812\nfailing,40\n"


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living").mkdir(parents=True)
    (root / "analysis" / "qc" / "outputs" / "tables").mkdir(parents=True)
    (root / "analysis" / "qc" / "scripts").mkdir(parents=True)
    (root / "analysis" / "qc" / "reports").mkdir(parents=True)
    (root / "analysis" / "qc" / "outputs" / "tables" / "cell_qc.csv").write_text(TABLE)
    return root


def register(project: Path, body: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    script = project / "analysis" / "qc" / "scripts" / "probe.py"
    script.write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value, ValueRegistrationError\n" + body + "\n")
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                          cwd=cwd or project / "analysis" / "qc")


def fragment(project: Path) -> dict:
    return json.loads((project / "analysis" / "qc" / "outputs" / "numbers.json").read_text())


LINKED = ('register_value("n_passing", 812, source={"path": "outputs/tables/cell_qc.csv", '
          '"locator": {"row": "passing", "column": "count"}})')


# -- registration --------------------------------------------------------------


def test_a_linked_number_records_path_hash_and_locator(project: Path) -> None:
    result = register(project, LINKED)
    assert result.returncode == 0, result.stderr
    (entry,) = fragment(project)["values"]
    source = entry["source"]
    assert source["path"] == "analysis/qc/outputs/tables/cell_qc.csv"
    assert source["root"] == "repo"
    assert source["sha256"] == hashlib.sha256(TABLE.encode()).hexdigest()
    assert source["size_bytes"] == len(TABLE)
    assert source["locator"] == {"row": "passing", "column": "count"}
    assert entry["provenance"] == ("analysis/qc/outputs/tables/cell_qc.csv:"
                                   "column=count,row=passing")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('register_value("n", 1, source={"path": "outputs/tables/missing.csv", "locator": "x"})',
         "register after the file is written"),
        ('register_value("n", 1, source="outputs/tables/cell_qc.csv")', "needs a locator"),
        ('register_value("n", 1, source={"path": "outputs/tables/cell_qc.csv", '
         '"locator": {"colour": "red"}})', "locator dict"),
        ('register_value("n", 1, source={"path": "/etc/hosts", "locator": "x"})',
         "outside the project root"),
    ],
)
def test_bad_sources_are_refused(project: Path, body: str, message: str) -> None:
    result = register(project, f"try:\n    {body}\nexcept ValueRegistrationError as e:\n"
                               "    print(e); raise SystemExit(3)")
    assert result.returncode == 3, result.stderr
    assert message in result.stdout


def test_relinking_the_same_value_updates_its_source(project: Path) -> None:
    other = project / "analysis" / "qc" / "outputs" / "tables" / "other.csv"
    other.write_text("metric,count\npassing,812\n")
    result = register(project, 'register_value("n_passing", 812)\n' + LINKED.replace(
        "cell_qc.csv", "other.csv"))
    assert result.returncode == 0, result.stderr
    (entry,) = fragment(project)["values"]
    assert entry["source"]["path"].endswith("other.csv")


def test_concurrent_registrations_keep_every_key(project: Path) -> None:
    scripts = []
    for index in range(8):
        script = project / "analysis" / "qc" / "scripts" / f"p{index}.py"
        script.write_text(
            f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
            "from register_value import register_value\n"
            f"for i in range(20):\n    register_value('k{index}_' + str(i), i)\n")
        scripts.append(script)
    procs = [subprocess.Popen([sys.executable, str(s)]) for s in scripts]
    assert all(p.wait() == 0 for p in procs)
    assert len(fragment(project)["values"]) == 160


def test_the_fragment_keeps_its_mode(project: Path) -> None:
    assert register(project, LINKED).returncode == 0
    path = project / "analysis" / "qc" / "outputs" / "numbers.json"
    os.chmod(path, 0o600)
    assert register(project, 'register_value("other", 2)').returncode == 0
    assert (os.stat(path).st_mode & 0o777) == 0o600


# -- checking ------------------------------------------------------------------


def check(project: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(HERE / "check_report_values.py"), *args],
                          capture_output=True, text=True)


def frag_path(project: Path) -> str:
    return str(project / "analysis" / "qc" / "outputs" / "numbers.json")


def test_a_current_number_is_clean(project: Path) -> None:
    assert register(project, LINKED).returncode == 0
    result = check(project, "--fragment", frag_path(project), "--json")
    assert result.returncode == 0, result.stdout
    assert json.loads(result.stdout)["findings"] == []


def test_a_changed_source_makes_the_number_stale(project: Path) -> None:
    assert register(project, LINKED).returncode == 0
    (project / "analysis" / "qc" / "outputs" / "tables" / "cell_qc.csv").write_text(
        "metric,count\npassing,799\n")
    result = check(project, "--fragment", frag_path(project), "--json")
    assert result.returncode == 1
    (finding,) = json.loads(result.stdout)["findings"]
    assert finding["code"] == "stale-value"
    assert finding["id"] == "n_passing"
    assert "rerun the analysis" in finding["message"]
    assert "Do not refresh the hash" in finding["message"]


def test_a_missing_source(project: Path) -> None:
    assert register(project, LINKED).returncode == 0
    (project / "analysis" / "qc" / "outputs" / "tables" / "cell_qc.csv").unlink()
    (finding,) = json.loads(check(project, "--fragment", frag_path(project),
                                  "--json").stdout)["findings"]
    assert finding["code"] == "source-missing"


@pytest.mark.parametrize("bad_path", ["/abs/x.csv", "a/../b.csv"])
def test_invalid_source_paths(project: Path, bad_path: str) -> None:
    entries = [{"id": "n", "value": 1, "source": {"path": bad_path, "sha256": "a" * 64,
                                                   "locator": "x"}}]
    (finding,) = crv.check_numbers(entries, project)
    assert finding["code"] == "source-invalid"


def test_a_symlinked_source_is_invalid(project: Path, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "t.csv").write_text(TABLE)
    os.symlink(tmp_path / "elsewhere", project / "linked")
    entries = [{"id": "n", "value": 1, "source": {
        "path": "linked/t.csv", "sha256": hashlib.sha256(TABLE.encode()).hexdigest(),
        "locator": "x"}}]
    (finding,) = crv.check_numbers(entries, project)
    assert finding["code"] == "source-invalid"


def test_unlinked_numbers_are_warnings_unless_strict(project: Path) -> None:
    assert register(project, 'register_value("n_samples", 48)').returncode == 0
    lenient = check(project, "--fragment", frag_path(project))
    assert lenient.returncode == 0
    assert "[unchecked-value] warning" in lenient.stdout
    assert check(project, "--fragment", frag_path(project), "--strict").returncode == 1


def test_manifest_ids_and_bad_input(project: Path) -> None:
    manifest = project / "analysis" / "qc" / "reports" / ".manifest.json"
    manifest.write_text(json.dumps({"numbers": [{"id": "n", "value": 1}]}))
    assert check(project, "--manifest", str(manifest)).returncode == 0
    manifest.write_text("{bad")
    assert check(project, "--manifest", str(manifest)).returncode == 2


# -- report gates ----------------------------------------------------------------


def _report(project: Path, numbers: list[dict]) -> tuple[Path, Path]:
    reports = project / "analysis" / "qc" / "reports"
    report = reports / "report.html"
    report.write_text("<!doctype html><html><body><main><p>812 cells passed.</p></main>"
                      "</body></html>")
    manifest = reports / ".manifest.json"
    manifest.write_text(json.dumps({"numbers": numbers, "figures": [], "data": []}))
    return report, manifest


def _linked_entry(project: Path) -> dict:
    assert register(project, LINKED).returncode == 0
    (entry,) = fragment(project)["values"]
    return {"id": entry["key"], "value": entry["value"], "provenance": entry["provenance"],
            "computed_at": entry["computed_at"], "source": entry["source"]}


def test_sync_refuses_a_stale_number_and_writes_nothing(project: Path) -> None:
    report, manifest = _report(project, [_linked_entry(project)])
    (project / "analysis" / "qc" / "outputs" / "tables" / "cell_qc.csv").write_text("changed\n")
    before = report.read_bytes()
    result = subprocess.run([sys.executable, str(HERE / "sync_html_report.py"), str(report),
                             "--manifest", str(manifest)], capture_output=True, text=True)
    assert result.returncode == 1
    assert "stale-value" in result.stderr
    assert report.read_bytes() == before


def test_sync_passes_a_current_number(project: Path) -> None:
    report, manifest = _report(project, [_linked_entry(project)])
    result = subprocess.run([sys.executable, str(HERE / "sync_html_report.py"), str(report),
                             "--manifest", str(manifest)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_html_checker_reports_stale_values_for_one_report(project: Path) -> None:
    report, manifest = _report(project, [_linked_entry(project)])
    (project / "analysis" / "qc" / "outputs" / "tables" / "cell_qc.csv").write_text("changed\n")
    script = str(HERE / "check_html_report.py")
    result = subprocess.run([sys.executable, script, str(report), "--manifest", str(manifest),
                             "--report-only"], capture_output=True, text=True)
    assert "[stale-value] error" in result.stdout
    assert result.returncode == 1
    two = subprocess.run([sys.executable, script, str(report), str(report), "--manifest",
                          str(manifest)], capture_output=True, text=True)
    assert two.returncode == 2


def test_tex_renderer_ignores_sources(project: Path) -> None:
    import render_report_values_tex as tex

    entry = _linked_entry(project)
    plain = {k: v for k, v in entry.items() if k != "source"}
    assert tex.render({"numbers": [entry]}) == tex.render({"numbers": [plain]})


def test_scitexlintr_parses_linked_numbers_unchanged(project: Path) -> None:
    manifest_mod = pytest.importorskip("scitexlintr._manifest")
    entry = _linked_entry(project)
    plain = {k: v for k, v in entry.items() if k != "source"}
    linked_doc = manifest_mod.parse_manifest({"numbers": [entry]})
    plain_doc = manifest_mod.parse_manifest({"numbers": [plain]})
    assert linked_doc == plain_doc


# -- acceptance: a rerun supersedes the output and flags the number -------------


def test_a_rerun_flags_a_number_registered_against_the_old_output(project: Path) -> None:
    import test_lineage_index as tli

    import io_observer as io
    import lineage_index as li

    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / "data").mkdir()
    (project / "out").mkdir()
    (project / ".mycelium").mkdir()
    (project / "data" / "in.csv").write_text("a\n1\n")
    (project / "fit.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv').to_csv('out/res.csv')\n")
    tli._run_call(project, "t1", "python fit.py",
                  lambda: (project / "out" / "res.csv").write_text("count\n812\n"))
    result = register(project, 'register_value("n_res", 812, source={"path": '
                               f'"{project / "out" / "res.csv"}", '
                               '"locator": {"row": 0, "column": "count"}})')
    assert result.returncode == 0, result.stderr
    tli._run_call(project, "t2", "python fit.py",
                  lambda: (project / "out" / "res.csv").write_text("count\n799\n"))
    import extract_data_lineage as stop

    manifest = stop.extract(project / "events.tmp", "sess", str(project),
                            project / ".mycelium" / "io" / "obs")
    lineage_dir = project / ".living" / "log" / "data-lineage"
    lineage_dir.mkdir(parents=True)
    stop.write_manifest_atomic(lineage_dir / "sess.json", manifest)
    old_sha = hashlib.sha256(b"count\n812\n").hexdigest()
    old = li.query_hash(li.load(project), old_sha)["paths"][0]["writes"][0]
    assert old["status"] == "superseded"
    findings = check(project, "--fragment", frag_path(project), "--json", "--explain")
    (finding,) = json.loads(findings.stdout)["findings"]
    assert finding["code"] == "stale-value"
    assert finding["expected"] == old_sha
    assert finding["lineage"]["status"] == "written-by"
    assert finding["lineage"]["write_call"].endswith("claude:t2")
    _ = io


def test_a_dotdot_or_symlinked_source_is_refused(project: Path, tmp_path: Path) -> None:
    result = register(project, "try:\n    register_value('n', 1, source={'path': "
                               "'outputs/tables/../tables/cell_qc.csv', 'locator': 'x'})\n"
                               "except ValueRegistrationError as e:\n    print(e); raise SystemExit(3)")
    assert result.returncode == 3 and "must not contain" in result.stdout
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "m.csv").write_text("a\n")
    import os

    os.symlink(tmp_path / "shared", project / "analysis" / "qc" / "outputs" / "current")
    result = register(project, "try:\n    register_value('n', 1, source={'path': "
                               "'outputs/current/m.csv', 'locator': 'x'})\n"
                               "except ValueRegistrationError as e:\n    print(e); raise SystemExit(3)")
    assert result.returncode == 3 and "symlink" in result.stdout


def test_threads_cannot_both_register_conflicting_values(project: Path) -> None:
    body = (
        "import threading\n"
        "errors = []\n"
        "def work(v):\n"
        "    try:\n"
        "        register_value('k', v)\n"
        "    except ValueRegistrationError:\n"
        "        errors.append(v)\n"
        "ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]\n"
        "[t.start() for t in ts]; [t.join() for t in ts]\n"
        "print(len(errors))\n")
    result = register(project, body)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "7"  # exactly one value won


def test_html_gates_use_the_manifests_checkout(project: Path, tmp_path: Path) -> None:
    report, manifest = _report(project, [_linked_entry(project)])
    (project / "analysis" / "qc" / "outputs" / "tables" / "cell_qc.csv").write_text("changed\n")
    elsewhere = tmp_path / "old-checkout"
    elsewhere.mkdir()
    staged = elsewhere / "report.html"
    staged.write_text(report.read_text())
    result = subprocess.run([sys.executable, str(HERE / "sync_html_report.py"), str(staged),
                             "--manifest", str(manifest)], capture_output=True, text=True)
    assert result.returncode == 1 and "stale-value" in result.stderr


def test_a_figure_only_manifest_with_null_numbers_passes(project: Path) -> None:
    manifest = project / "analysis" / "qc" / "reports" / ".manifest.json"
    manifest.write_text(json.dumps({"numbers": None, "figures": []}))
    assert check(project, "--manifest", str(manifest)).returncode == 0


def test_source_and_sources_together_are_invalid(tmp_path: Path) -> None:
    entry = {"id": "n", "value": 1, "source": {"path": "a", "sha256": "a" * 64, "locator": "x"},
             "sources": [{"path": "b", "sha256": "b" * 64, "locator": "y"}]}
    (finding,) = crv.check_numbers([entry], tmp_path)
    assert finding["code"] == "source-invalid"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture()
def project_2(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "out").mkdir()
    return root


def test_explain_names_only_the_writer_of_the_current_bytes(project_2: Path) -> None:
    (project_2 / "out" / "x").write_text("edited by hand")
    tli.write_store(project_2, [tli.observation(project_2, "c1", created=[("out/x", sha("v1"))],
                                              pre=1, post=2)])
    index = li.load(project_2, write=False)
    explanation = crv._explain(index, "out/x", sha("edited by hand"))
    assert explanation["status"] == "current-bytes-not-in-record"


@pytest.mark.parametrize("entry", [
    None,
    "n_passing",
    {"id": "n", "value": 1, "source": None},
    {"id": "n", "value": 1, "sources": None},
    {"id": "n", "value": 1, "sources": [None]},
])
def test_explicit_nulls_and_non_objects_are_source_invalid(project: Path, entry) -> None:
    findings = crv.check_numbers([entry], project)
    assert [(f["code"], f["severity"]) for f in findings] == [("source-invalid", "error")]


def test_only_a_record_with_neither_field_is_unchecked(project: Path) -> None:
    (finding,) = crv.check_numbers([{"id": "n", "value": 1}], project)
    assert (finding["code"], finding["severity"]) == ("unchecked-value", "warning")


TABLE_REL = "analysis/qc/outputs/tables/cell_qc.csv"


TABLE_SHA = hashlib.sha256(TABLE.encode()).hexdigest()


def linked(number_id: str = "n_passing") -> dict:
    return {"id": number_id, "value": 812,
            "source": {"path": TABLE_REL, "sha256": TABLE_SHA,
                       "locator": {"row": "passing", "column": "count"}}}


def report_with(project: Path, numbers: list) -> tuple[Path, Path]:
    reports = project / "analysis" / "qc" / "reports"
    report = reports / "report.html"
    report.write_text("<!doctype html><html><body><main><p>812 cells passed.</p></main>"
                      "</body></html>")
    manifest = reports / ".manifest.json"
    manifest.write_text(json.dumps({"numbers": numbers, "figures": [], "data": []}))
    return report, manifest


@pytest.mark.parametrize("bad", [None, {"id": "n", "value": 1, "source": None},
                                 {"id": "n", "value": 1, "sources": None}])
def test_html_gates_fail_on_explicit_nulls(project: Path, bad) -> None:
    report, manifest = report_with(project, [linked(), bad])
    before = report.read_bytes()
    sync = subprocess.run([sys.executable, str(HERE / "sync_html_report.py"), str(report),
                           "--manifest", str(manifest)], capture_output=True, text=True)
    assert sync.returncode == 1 and "source-invalid" in sync.stderr
    assert report.read_bytes() == before
    gate = subprocess.run([sys.executable, str(HERE / "check_html_report.py"), str(report),
                           "--manifest", str(manifest), "--report-only"],
                          capture_output=True, text=True)
    assert gate.returncode == 1 and "[source-invalid] error" in gate.stdout


def test_one_check_hashes_each_source_once(project: Path, monkeypatch) -> None:
    calls = []

    class Counting:
        @staticmethod
        def sha256(*args):
            calls.append(1)
            return hashlib.sha256(*args)

    monkeypatch.setattr(crv, "hashlib", Counting())
    numbers = [linked("a"), linked("b"),
               {"id": "c", "value": 1, "sources": [linked()["source"]]}]
    assert crv.check_numbers(numbers, project) == []
    assert len(calls) == 1


def test_the_hash_cache_rechecks_identity(project: Path) -> None:
    cache = crv._HashCache()
    path = project / TABLE_REL
    assert cache.sha256(path) == (TABLE_SHA, None)
    path.write_text(TABLE + "extra,1\n")
    digest, problem = cache.sha256(path)
    assert problem is None and digest == hashlib.sha256((TABLE + "extra,1\n").encode()).hexdigest()


def test_sync_runs_the_number_check_once(project: Path, monkeypatch) -> None:
    report, manifest = report_with(project, [linked(), {"id": "legacy", "value": 3}])
    real = shr.number_findings
    runs = []

    def counted(*args, **kwargs):
        runs.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(shr, "number_findings", counted)
    assert shr.main([str(report), "--manifest", str(manifest)]) == 0
    assert len(runs) == 1


def run_py(project: Path, body: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    script = project / "analysis" / "qc" / "scripts" / "probe.py"
    script.write_text(
        f"import os, sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import (register_value, record_ids, read_source, "
        "snapshot_source, ValueRegistrationError, AccessRecordError)\n" + body + "\n")
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                          cwd=cwd or project / "analysis" / "qc")


def _lineage_project(project: Path):
    import test_lineage_index as tli

    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / "data").mkdir()
    (project / "out").mkdir()
    (project / ".mycelium").mkdir()
    (project / "data" / "in.csv").write_text("a\n1\n")
    (project / "fit.py").write_text(
        "import pandas as pd\npd.read_csv('data/in.csv').to_csv('out/res.csv')\n")
    return tli


def _finish_lineage(project: Path) -> None:
    import extract_data_lineage as stop

    manifest = stop.extract(project / "events.tmp", "sess", str(project),
                            project / ".mycelium" / "io" / "obs")
    lineage_dir = project / ".living" / "log" / "data-lineage"
    lineage_dir.mkdir(parents=True)
    stop.write_manifest_atomic(lineage_dir / "sess.json", manifest)


def test_explain_does_not_credit_a_superseded_write_with_restored_bytes(project: Path) -> None:
    tli = _lineage_project(project)
    res = project / "out" / "res.csv"
    res.write_text("count\n700\n")  # outside the record
    result = run_py(project, 'register_value("n_res", 700, source={"path": '
                             f'"{res}", "locator": {{"row": 0, "column": "count"}}}})')
    assert result.returncode == 0, result.stderr
    tli._run_call(project, "t1", "python fit.py", lambda: res.write_text("count\n812\n"))
    tli._run_call(project, "t2", "python fit.py", lambda: res.write_text("count\n799\n"))
    res.write_text("count\n812\n")  # A restored outside the record, after B
    _finish_lineage(project)
    out = subprocess.run([sys.executable, str(HERE / "check_report_values.py"), "--fragment",
                          str(project / "analysis" / "qc" / "outputs" / "numbers.json"),
                          "--json", "--explain"], capture_output=True, text=True)
    (finding,) = json.loads(out.stdout)["findings"]
    assert finding["code"] == "stale-value"
    lineage = finding["lineage"]
    assert lineage["status"] == "current-bytes-match-superseded-write"
    assert "write_call" not in lineage
    assert [w["verdict"] for w in lineage["matching_writes"]] == ["superseded"]


def _fake_query(monkeypatch, writes: list[dict]) -> None:
    import lineage_index

    monkeypatch.setattr(lineage_index, "query_path",
                        lambda index, rel, disk=False: {"writes": writes})


def test_explain_does_not_credit_a_superseded_deletion(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "d1", "action": "deleted", "evidence": "observed",
         "record": {"status": "superseded"}},
        {"call": "w2", "action": "created", "sha256": "ab" * 32, "evidence": "observed",
         "record": {"status": "current-in-record"}},
    ])
    lineage = crv._explain(object(), "out/res.csv", None)
    assert lineage["status"] == "missing-after-superseded-deletion"
    assert "write_call" not in lineage


def test_explain_credits_a_current_deletion(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "w1", "action": "created", "sha256": "ab" * 32, "evidence": "observed",
         "record": {"status": "superseded"}},
        {"call": "d2", "action": "deleted", "evidence": "observed",
         "attribution": "sole", "record": {"status": "current-in-record"}},
    ])
    lineage = crv._explain(object(), "out/res.csv", None)
    assert (lineage["status"], lineage["write_call"]) == ("deleted-in-record", "d2")


def test_explain_does_not_credit_an_unverified_write(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "w1", "action": "modified", "sha256": "cd" * 32, "evidence": "observed",
         "record": {"status": "unknown", "reasons": ["gap"]}},
    ])
    lineage = crv._explain(object(), "out/res.csv", "cd" * 32)
    assert lineage["status"] == "current-bytes-match-unverified-write"
    assert "write_call" not in lineage


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".living" / "log" / "data-lineage").mkdir(parents=True)
    (root / ".mycelium").mkdir()
    (root / "out").mkdir()
    return root


def _pending(repo: Path, call: str, rel: str, identity: dict, *, pre: int, post: int) -> dict:
    record = tli.observation(repo, call, modified=[(rel, None)], pre=pre, post=post)
    record["changes"]["modified"][0]["after"]["identity"] = identity
    return record


def _identity(path: Path) -> dict:
    st = os.stat(path)
    return {"dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


def test_a_pending_later_write_is_resolved_by_identity_and_credited(repo: Path) -> None:
    res = repo / "out" / "res.csv"
    res.write_text("count\n812\n")
    older = tli.observation(repo, "c1", modified=[("out/res.csv", sha("count\n700\n"))],
                            pre=1, post=2)
    tli.write_store(repo, [older, _pending(repo, "c2", "out/res.csv", _identity(res),
                                           pre=3, post=4)])
    lineage = crv._explain(li.load(repo, write=False), "out/res.csv", sha("count\n812\n"))
    assert lineage["status"] == "written-by", lineage
    assert "c2" in lineage["write_call"]
    assert lineage["hash_origin"] == "query-identity-match"
    assert lineage["verdict"] == "current-in-record"


def test_an_unresolvable_pending_write_is_producer_unknown(repo: Path) -> None:
    res = repo / "out" / "res.csv"
    res.write_text("count\n812\n")
    seen = _identity(res)
    res.write_text("count\n8120\n")  # a different identity: the pending hash stays unknown
    older = tli.observation(repo, "c1", modified=[("out/res.csv", sha("count\n700\n"))],
                            pre=1, post=2)
    tli.write_store(repo, [older, _pending(repo, "c2", "out/res.csv", seen, pre=3, post=4)])
    lineage = crv._explain(li.load(repo, write=False), "out/res.csv", sha("count\n8120\n"))
    assert lineage["status"] == "producer-unknown", lineage
    assert "write-hash-unknown" in lineage["reasons"]
    assert "outside the record" not in json.dumps(lineage)


def test_an_applicable_gap_is_producer_unknown(repo: Path) -> None:
    (repo / "out" / "x").write_text("edited")
    tli.write_store(repo, [tli.observation(repo, "c1", created=[("out/x", sha("v1"))],
                                           pre=1, post=2)])
    store = io.observations_path(repo / ".mycelium", "claude", "s1")
    with store.open("ab") as handle:
        handle.write(b'{"kind": "observation", "x": "\xff\xfe"}\n')  # a lost record: a gap
    lineage = crv._explain(li.load(repo, write=False), "out/x", sha("edited"))
    assert lineage["status"] == "producer-unknown", lineage
    assert "gap" in lineage["reasons"]


def test_restored_bytes_with_a_later_unknown_write_are_producer_unknown(repo: Path) -> None:
    res = repo / "out" / "res.csv"
    res.write_text("v1")
    seen = _identity(res)
    res.write_text("v1")  # rewritten after the pending write: its identity no longer matches
    os.utime(res, ns=(seen["mtime_ns"] + 10**9, seen["mtime_ns"] + 10**9))
    tli.write_store(repo, [
        tli.observation(repo, "c1", modified=[("out/res.csv", sha("v1"))], pre=1, post=2),
        tli.observation(repo, "c2", modified=[("out/res.csv", sha("v2"))], pre=3, post=4),
        _pending(repo, "c3", "out/res.csv", seen, pre=5, post=6),
    ])
    lineage = crv._explain(li.load(repo, write=False), "out/res.csv", sha("v1"))
    assert lineage["status"] == "producer-unknown", lineage


def test_a_complete_record_still_says_outside_the_record(repo: Path) -> None:
    (repo / "out" / "x").write_text("edited by hand")
    tli.write_store(repo, [tli.observation(repo, "c1", created=[("out/x", sha("v1"))],
                                           pre=1, post=2)])
    lineage = crv._explain(li.load(repo, write=False), "out/x", sha("edited by hand"))
    assert lineage["status"] == "current-bytes-not-in-record"


def test_explain_names_no_producer_for_shared_attribution(monkeypatch) -> None:
    write = {"call": "s|claude:read", "sha256": sha("B"), "evidence": "observed",
             "action": "written", "attribution": "shared", "overlapping": ["s|claude:w"],
             "record": {"status": "current-in-record"}, "events": []}

    class FakeIndex:
        gaps: list = []

    monkeypatch.setattr(li, "query_path",
                        lambda index, rel, disk=False: {"writes": [write]})
    monkeypatch.setattr(crv, "_incomplete_reasons", lambda index, rel, writes: [])
    monkeypatch.setattr(crv, "_resolve_pending_writes", lambda index, rel, writes, a: writes)
    out = crv._explain(FakeIndex(), "out.csv", sha("B"))
    assert out["status"] == "producer-shared"
    assert "s|claude:w" in out["candidates"] and "write_call" not in out


A, B, C = "aa" * 32, "bb" * 32, "cc" * 32


def test_control_complete_record_still_says_outside(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "w1", "action": "created", "sha256": A, "evidence": "observed",
         "record": {"status": "current-in-record"}},
    ])
    assert crv._explain(object(), "out/res.csv", B)["status"] == "current-bytes-not-in-record"


UNPROVEN = {"status": "unknown", "reasons": ["coverage-unproven"],
            "unaccounted": [{"kind": "journal-compacted", "floor": 7}],
            "unaccounted_count": 1}


def test_coverage_unproven_write_is_not_called_outside_the_record(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "w1", "action": "created", "sha256": A, "evidence": "observed",
         "record": dict(UNPROVEN)},
    ])
    lineage = crv._explain(object(), "out/res.csv", B)
    assert lineage["status"] == "producer-unknown"
    assert "coverage-unproven" in lineage["reasons"]


def test_unproven_later_write_blocks_restored_outside_claim(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "w1", "action": "created", "sha256": A, "evidence": "observed",
         "record": {"status": "superseded"}},
        {"call": "w2", "action": "modified", "sha256": C, "evidence": "observed",
         "record": dict(UNPROVEN)},
    ])
    lineage = crv._explain(object(), "out/res.csv", A)
    assert lineage["status"] == "producer-unknown"
    assert "coverage-unproven" in lineage["reasons"]


def test_unproven_later_write_blocks_removed_outside_claim(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "d1", "action": "deleted", "evidence": "observed",
         "record": {"status": "superseded"}},
        {"call": "w2", "action": "created", "sha256": C, "evidence": "observed",
         "record": dict(UNPROVEN)},
    ])
    lineage = crv._explain(object(), "out/res.csv", None)
    assert lineage["status"] == "producer-unknown"


def test_unknown_verdict_without_reasons_is_still_incomplete(monkeypatch) -> None:
    _fake_query(monkeypatch, [
        {"call": "w1", "action": "created", "sha256": A, "evidence": "observed",
         "record": {"status": "unknown"}},
    ])
    assert crv._explain(object(), "out/res.csv", B)["status"] == "producer-unknown"


def test_a_source_from_a_sibling_checkout_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "a"
    sibling = tmp_path / "b"
    for root in (project, sibling):
        (root / ".living").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "data" / "counts.csv").write_text("x\n")
    script = project / "analysis" / "qc" / "scripts" / "r.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value, ValueRegistrationError\n"
        "try:\n"
        f"    register_value('n', 1, source={{'path': {str(sibling / 'data' / 'counts.csv')!r}, "
        "'locator': 'x'})\n"
        "except ValueRegistrationError as e:\n    print(e); raise SystemExit(3)\n")
    result = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert result.returncode == 3 and "outside the project root" in result.stdout


# -- Piece 4: structured value-locator evaluation (CSV, TSV, JSON) -------------


def _entry(
    path_rel: str,
    raw_bytes: bytes,
    value: object,
    locator: object,
    *,
    number_id: str = "n",
    role: str | None = None,
) -> dict:
    src: dict = {
        "path": path_rel,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "locator": locator,
    }
    if role is not None:
        src["role"] = role
    return {"id": number_id, "value": value, "source": src}


def test_csv_locator_catches_wrong_scalar_missing_and_ambiguous(project: Path) -> None:
    csv_path = project / TABLE_REL
    raw = csv_path.read_bytes()

    # Exact match passes (both string row key and 0-based integer row index).
    assert crv.check_numbers([
        _entry(TABLE_REL, raw, 812, {"row": "passing", "column": "count"}, number_id="by_key"),
        _entry(TABLE_REL, raw, 40, {"row": 1, "column": "count"}, number_id="by_idx"),
    ], project) == []

    # Wrong scalar registered against a fresh file hash -> locator-value-mismatch.
    (mismatch,) = crv.check_numbers([
        _entry(TABLE_REL, raw, 999, {"row": "passing", "column": "count"}, number_id="bad_val"),
    ], project)
    assert mismatch["code"] == "locator-value-mismatch"
    assert mismatch["severity"] == "error"
    assert mismatch["id"] == "bad_val"
    assert mismatch["registered_value"] == 999
    assert mismatch["source_value"] == "812"
    assert mismatch["locator"] == {"row": "passing", "column": "count"}

    # Non-existent row, non-existent column, and out-of-range integer row -> locator-missing.
    for loc in (
        {"row": "ghost", "column": "count"},
        {"row": "passing", "column": "no_such_col"},
        {"row": 5, "column": "count"},
    ):
        (missing,) = crv.check_numbers([_entry(TABLE_REL, raw, 812, loc)], project)
        assert missing["code"] == "locator-missing" and missing["severity"] == "error"

    # Duplicate row key and duplicate header column -> locator-ambiguous.
    dup_rows = project / "analysis" / "qc" / "outputs" / "tables" / "dup_rows.csv"
    dup_rows.write_text("metric,count\npassing,812\npassing,900\n", encoding="utf-8")
    (amb_row,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/dup_rows.csv", dup_rows.read_bytes(), 812,
               {"row": "passing", "column": "count"}),
    ], project)
    assert amb_row["code"] == "locator-ambiguous" and amb_row["matches"] == 2

    dup_cols = project / "analysis" / "qc" / "outputs" / "tables" / "dup_cols.csv"
    dup_cols.write_text("metric,count,count\npassing,812,900\n", encoding="utf-8")
    (amb_col,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/dup_cols.csv", dup_cols.read_bytes(), 812,
               {"row": "passing", "column": "count"}),
    ], project)
    assert amb_col["code"] == "locator-ambiguous" and amb_col["matches"] == 2


def test_csv_where_index_col_cell_tsv_bom_and_pandas_index(project: Path) -> None:
    tables = project / "analysis" / "qc" / "outputs" / "tables"

    # Composite multi-key CSV + UTF-8 BOM + quoted comma + float/bool/str matching.
    comp = tables / "arms.csv"
    comp_bytes = (
        "\ufeffarm,stage,q,passed,note,net_bits\n"
        'Control,pre,1.0,TRUE,"hello, world",5.3450\n'
        "Control,post,0.25,False,plain,2.100\n"
        "Drug,pre,1.0,true,other,4.857\n"
    ).encode("utf-8")
    comp.write_bytes(comp_bytes)
    comp_rel = "analysis/qc/outputs/tables/arms.csv"

    assert crv.check_numbers([
        _entry(comp_rel, comp_bytes, 5.345,
               {"where": {"arm": "Control", "stage": "pre"}, "column": "net_bits"}),
        _entry(comp_rel, comp_bytes, 2.1,
               {"where": {"arm": "Control", "q": 0.25}, "column": "net_bits"}),
        _entry(comp_rel, comp_bytes, True,
               {"where": {"arm": "Control", "stage": "pre"}, "column": "passed"}),
        _entry(comp_rel, comp_bytes, False,
               {"where": {"arm": "Control", "stage": "post"}, "column": "passed"}),
        _entry(comp_rel, comp_bytes, "hello, world",
               {"where": {"arm": "Control", "stage": "pre"}, "column": "note"}),
        _entry(comp_rel, comp_bytes, 4.857,
               {"row": "other", "index_col": "note", "column": "net_bits"}),
        _entry(comp_rel, comp_bytes, 5.345, {"cell": "F2"}),
        # Region-only locators check existence & uniqueness without comparing value.
        _entry(comp_rel, comp_bytes, 9999, {"column": "net_bits"}),
        _entry(comp_rel, comp_bytes, 9999, {"where": {"arm": "Drug", "stage": "pre"}}),
    ], project) == []

    # Ambiguous where (matches 2 Control rows) -> locator-ambiguous.
    (amb,) = crv.check_numbers([
        _entry(comp_rel, comp_bytes, 5.345, {"where": {"arm": "Control"}, "column": "net_bits"}),
    ], project)
    assert amb["code"] == "locator-ambiguous" and amb["matches"] == 2

    # Missing where column or row -> locator-missing.
    (miss_col,) = crv.check_numbers([
        _entry(comp_rel, comp_bytes, 5.345, {"where": {"bogus": "Control"}, "column": "net_bits"}),
    ], project)
    assert miss_col["code"] == "locator-missing"

    # Cell mismatch & out-of-bounds cell.
    (cell_bad,) = crv.check_numbers([_entry(comp_rel, comp_bytes, 9.9, {"cell": "F2"})], project)
    assert cell_bad["code"] == "locator-value-mismatch"
    (cell_oob,) = crv.check_numbers([_entry(comp_rel, comp_bytes, 1, {"cell": "Z99"})], project)
    assert cell_oob["code"] == "locator-missing"

    # TSV and pandas unnamed index (",count\npassing,812\n").
    tsv = tables / "metrics.tsv"
    tsv.write_text("metric\tscore\nauc\t0.3766\n", encoding="utf-8")
    assert crv.check_numbers([
        _entry("analysis/qc/outputs/tables/metrics.tsv", tsv.read_bytes(), 0.3766,
               {"row": "auc", "column": "score"}),
    ], project) == []
    (tsv_bad,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/metrics.tsv", tsv.read_bytes(), 0.91,
               {"row": "auc", "column": "score"}),
    ], project)
    assert tsv_bad["code"] == "locator-value-mismatch"

    pd_csv = tables / "pandas_idx.csv"
    pd_csv.write_text(",count\npassing,812\nfailing,40\n", encoding="utf-8")
    assert crv.check_numbers([
        _entry("analysis/qc/outputs/tables/pandas_idx.csv", pd_csv.read_bytes(), 812,
               {"row": "passing", "column": "count"}),
    ], project) == []


def test_csv_typed_matching_guards_bool_int_underscore_and_nan(project: Path) -> None:
    p = project / "analysis" / "qc" / "outputs" / "tables" / "types.csv"
    p.write_text(
        "k,v\n"
        "int_float,812.0\n"
        "int_sci,1e3\n"
        "int_frac,812.5\n"
        "underscore,1_000\n"
        "nan_val,NaN\n"
        "inf_val,Infinity\n"
        "one_str,1\n"
        "true_str,true\n"
        "spaced, hello \n",
        encoding="utf-8",
    )
    rel = "analysis/qc/outputs/tables/types.csv"
    raw = p.read_bytes()

    assert crv.check_numbers([
        _entry(rel, raw, 812, {"row": "int_float", "column": "v"}),
        _entry(rel, raw, 1000, {"row": "int_sci", "column": "v"}),
        _entry(rel, raw, "1_000", {"row": "underscore", "column": "v"}),
        _entry(rel, raw, True, {"row": "true_str", "column": "v"}),
        _entry(rel, raw, " hello ", {"row": "spaced", "column": "v"}),
    ], project) == []

    # Every one of these must fail with locator-value-mismatch (no silent coercions).
    mismatches = [
        (812, {"row": "int_frac", "column": "v"}),
        (1000, {"row": "underscore", "column": "v"}),
        (1000.0, {"row": "underscore", "column": "v"}),
        (0.0, {"row": "nan_val", "column": "v"}),
        (1.0, {"row": "inf_val", "column": "v"}),
        (True, {"row": "one_str", "column": "v"}),
        (1, {"row": "true_str", "column": "v"}),
        ("hello", {"row": "spaced", "column": "v"}),
    ]
    for val, loc in mismatches:
        (f,) = crv.check_numbers([_entry(rel, raw, val, loc)], project)
        assert f["code"] == "locator-value-mismatch", (val, loc, f)


def test_json_key_pointer_ambiguity_duplicates_and_types(project: Path) -> None:
    tables = project / "analysis" / "qc" / "outputs" / "tables"
    summary = tables / "summary.json"
    summary_text = (
        '{\n'
        '  "arms": {"Control": {"net_bits": 5.345, "ci": [4.84, 5.83]}, "empty": null},\n'
        '  "flag": true,\n'
        '  "count": 1,\n'
        '  "str_count": "1",\n'
        '  "big": 9007199254740993,\n'
        '  "v1.0": 7,\n'
        '  "a.b": 10,\n'
        '  "a": {"b": 20},\n'
        '  "slash/key": {"tilde~key": 99},\n'
        '  "other_nan": NaN\n'
        '}\n'
    )
    summary.write_text(summary_text, encoding="utf-8")
    rel = "analysis/qc/outputs/tables/summary.json"
    raw = summary.read_bytes()

    assert crv.check_numbers([
        _entry(rel, raw, 5.345, {"key": "arms.Control.net_bits"}),
        _entry(rel, raw, 4.84, {"key": "arms.Control.ci[0]"}),
        _entry(rel, raw, 5.83, {"pointer": "/arms/Control/ci/1"}),
        _entry(rel, raw, True, {"key": "flag"}),
        _entry(rel, raw, 1, {"key": "count"}),
        _entry(rel, raw, 9007199254740993, {"key": "big"}),
        _entry(rel, raw, 7, {"key": "v1.0"}),
        _entry(rel, raw, 10, {"pointer": "/a.b"}),
        _entry(rel, raw, 20, {"pointer": "/a/b"}),
        _entry(rel, raw, 99, {"pointer": "/slash~1key/tilde~0key"}),
    ], project) == []

    # Ambiguous dotted key vs nested object -> locator-ambiguous.
    (amb_dot,) = crv.check_numbers([_entry(rel, raw, 10, {"key": "a.b"})], project)
    assert amb_dot["code"] == "locator-ambiguous"

    # Bool vs int, str vs int, large-int off-by-one, null, object/list, NaN target -> mismatch.
    for val, loc in (
        (1, {"key": "flag"}),
        (True, {"key": "count"}),
        (1, {"key": "str_count"}),
        (9007199254740992, {"key": "big"}),
        (0, {"key": "arms.empty"}),
        (2, {"key": "arms.Control.ci"}),
        (5.0, {"key": "arms.Control"}),
        (0.0, {"key": "other_nan"}),
    ):
        (f,) = crv.check_numbers([_entry(rel, raw, val, loc)], project)
        assert f["code"] == "locator-value-mismatch", (val, loc, f)

    # Missing keys and invalid RFC-6901 leading-zero array index -> locator-missing.
    for loc in (
        {"key": "arms.Missing.net_bits"},
        {"key": "arms.Control.ci[5]"},
        {"pointer": "/arms/Control/ci/01"},
        {"pointer": "/no/such/path"},
    ):
        (f,) = crv.check_numbers([_entry(rel, raw, 1, loc)], project)
        assert f["code"] == "locator-missing", (loc, f)

    # Duplicate JSON key on traversed object -> locator-ambiguous (unrelated key still ok).
    dup_json = tables / "dup.json"
    dup_json.write_text('{"x": 1, "x": 2, "ok": 3}\n', encoding="utf-8")
    dup_rel = "analysis/qc/outputs/tables/dup.json"
    dup_raw = dup_json.read_bytes()
    assert crv.check_numbers([_entry(dup_rel, dup_raw, 3, {"key": "ok"})], project) == []
    (dup_f,) = crv.check_numbers([_entry(dup_rel, dup_raw, 2, {"key": "x"})], project)
    assert dup_f["code"] == "locator-ambiguous"

    # Malformed JSON with structured dict locator -> source-unreadable.
    bad_json = tables / "broken.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    (bad_f,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/broken.json", bad_json.read_bytes(), 1, {"key": "x"}),
    ], project)
    assert bad_f["code"] == "source-unreadable"


def test_multisource_roles_backward_compat_and_unchecked_flag(project: Path) -> None:
    tables = project / "analysis" / "qc" / "outputs" / "tables"
    cfg = tables / "params.json"
    cfg.write_text('{"threshold": 0.05}\n', encoding="utf-8")
    cfg_rel = "analysis/qc/outputs/tables/params.json"
    cfg_raw = cfg.read_bytes()
    csv_raw = (project / TABLE_REL).read_bytes()

    # In `sources`, default role is "dependency" (existence checked, value not equated).
    entry_multi = {
        "id": "derived_n",
        "value": 17,
        "sources": [
            {"path": TABLE_REL, "sha256": hashlib.sha256(csv_raw).hexdigest(),
             "locator": {"row": "passing", "column": "count"}},
            {"path": cfg_rel, "sha256": hashlib.sha256(cfg_raw).hexdigest(),
             "locator": {"key": "threshold"}},
        ],
    }
    assert crv.check_numbers([entry_multi], project) == []

    # Missing key inside a dependency source still fails closed with locator-missing!
    entry_multi_missing = {
        "id": "derived_n",
        "value": 17,
        "sources": [
            {"path": TABLE_REL, "sha256": hashlib.sha256(csv_raw).hexdigest(),
             "locator": {"row": "passing", "column": "count"}},
            {"path": cfg_rel, "sha256": hashlib.sha256(cfg_raw).hexdigest(),
             "locator": {"key": "missing_threshold"}},
        ],
    }
    (miss,) = crv.check_numbers([entry_multi_missing], project)
    assert miss["code"] == "locator-missing"

    # Marking role="value" in `sources` enforces value equality!
    entry_multi_val = {
        "id": "n_passing",
        "value": 999,
        "sources": [
            {"path": TABLE_REL, "sha256": hashlib.sha256(csv_raw).hexdigest(),
             "locator": {"row": "passing", "column": "count"}, "role": "value"},
            {"path": cfg_rel, "sha256": hashlib.sha256(cfg_raw).hexdigest(),
             "locator": {"key": "threshold"}},
        ],
    }
    (mm,) = crv.check_numbers([entry_multi_val], project)
    assert mm["code"] == "locator-value-mismatch"

    # Single source marked role="dependency" checks existence without equating value.
    assert crv.check_numbers([
        _entry(TABLE_REL, csv_raw, 17, {"row": "passing", "column": "count"}, role="dependency"),
    ], project) == []

    # Legacy string locator and binary/YAML files produce 0 findings by default (even strict),
    # and emit `locator-unchecked` (severity="info") when requested.
    yaml_p = tables / "params.yaml"
    yaml_p.write_text("threshold: 0.05\n", encoding="utf-8")
    legacy_entries = [
        _entry(TABLE_REL, csv_raw, 999, "row=passing,col=count", number_id="legacy_str"),
        _entry("analysis/qc/outputs/tables/params.yaml", yaml_p.read_bytes(), 0.05,
               {"key": "threshold"}, number_id="yaml_src"),
        _entry(TABLE_REL, csv_raw, 812, {"query": "metric == 'passing'"}, number_id="query_src"),
    ]
    assert crv.check_numbers(legacy_entries, project) == []
    infos = crv.check_numbers(legacy_entries, project, include_unchecked_locators=True)
    assert len(infos) == 3
    assert all(f["code"] == "locator-unchecked" and f["severity"] == "info" for f in infos)
    assert not crv.has_errors(infos, strict=True)


def test_register_value_and_checker_agree_on_new_locator_and_role_validation(project: Path) -> None:
    # register_value accepts where, index_col, pointer, and role, and formats deterministic provenance.
    summary = project / "analysis" / "qc" / "outputs" / "tables" / "summary.json"
    summary.write_text('{"a": {"b": 42}}\n', encoding="utf-8")
    res = register(
        project,
        'register_value("v_where", 812, source={"path": "outputs/tables/cell_qc.csv", '
        '"locator": {"where": {"metric": "passing"}, "column": "count"}, "role": "value"})\n'
        'register_value("v_ptr", 42, source={"path": "outputs/tables/summary.json", '
        '"locator": {"pointer": "/a/b"}})\n'
        'register_value("v_idx", 812, source={"path": "outputs/tables/cell_qc.csv", '
        '"locator": {"row": "passing", "index_col": "metric", "column": "count"}})\n',
    )
    assert res.returncode == 0, res.stderr
    chk = check(project, "--fragment", frag_path(project), "--strict", "--json")
    assert chk.returncode == 0, chk.stdout
    assert json.loads(chk.stdout)["findings"] == []

    # Invalid locators and roles are rejected by BOTH register_value and check_report_values.
    bad_specs = [
        {"locator": {"row": True, "column": "count"}},
        {"locator": {"row": -1, "column": "count"}},
        {"locator": {"row": "passing", "where": {"metric": "passing"}, "column": "count"}},
        {"locator": {"index_col": "metric", "column": "count"}},
        {"locator": {"key": "a", "pointer": "/a"}},
        {"locator": {"pointer": "no_leading_slash"}},
        {"locator": {"pointer": "/bad~2escape"}},
        {"locator": {"where": {}}},
        {"locator": {"where": {"": "x"}, "column": "count"}},
        {"locator": {"cell": "B2", "column": "count"}},
        {"locator": {"row": "passing", "column": "count"}, "role": "primary"},
    ]
    csv_raw = (project / TABLE_REL).read_bytes()
    for spec in bad_specs:
        src = {"path": TABLE_REL, "sha256": hashlib.sha256(csv_raw).hexdigest(), **spec}
        (f,) = crv.check_numbers([{"id": "bad", "value": 1, "source": src}], project)
        assert f["code"] == "source-invalid", (spec, f)

        reg_src = {"path": "outputs/tables/cell_qc.csv", **spec}
        out = register(
            project,
            f"try:\n    register_value('bad', 1, source={reg_src!r})\n"
            "except ValueRegistrationError:\n    raise SystemExit(3)\n",
        )
        assert out.returncode == 3, (spec, out.stdout, out.stderr)


def test_locator_eval_hashes_once_and_blocks_html_gates(project: Path, monkeypatch) -> None:
    calls = []

    class Counting:
        @staticmethod
        def sha256(*args):
            calls.append(1)
            return hashlib.sha256(*args)

    monkeypatch.setattr(crv, "hashlib", Counting())
    raw = (project / TABLE_REL).read_bytes()
    assert crv.check_numbers([
        _entry(TABLE_REL, raw, 812, {"row": "passing", "column": "count"}, number_id="a"),
        _entry(TABLE_REL, raw, 40, {"row": "failing", "column": "count"}, number_id="b"),
        _entry(TABLE_REL, raw, 812, {"cell": "B2"}, number_id="c"),
    ], project) == []
    assert len(calls) == 1

    # HTML sync & checker refuse a wrong registered value even when file SHA-256 is fresh!
    bad_entry = _entry(TABLE_REL, raw, 999, {"row": "passing", "column": "count"},
                       number_id="n_passing")
    report, manifest = report_with(project, [bad_entry])
    before = report.read_bytes()
    sync = subprocess.run([sys.executable, str(HERE / "sync_html_report.py"), str(report),
                           "--manifest", str(manifest)], capture_output=True, text=True)
    assert sync.returncode == 1 and "locator-value-mismatch" in sync.stderr
    assert report.read_bytes() == before
    gate = subprocess.run([sys.executable, str(HERE / "check_html_report.py"), str(report),
                           "--manifest", str(manifest), "--report-only"],
                          capture_output=True, text=True)
    assert gate.returncode == 1 and "[locator-value-mismatch] error" in gate.stdout


def test_locator_adversarial_json_records_incompatible_keys_oversize_and_cli(project: Path) -> None:
    tables = project / "analysis" / "qc" / "outputs" / "tables"

    # 1. JSON array of row records (`row`, `index_col`, `where`, `column`).
    recs = tables / "records.json"
    recs.write_text(
        '[{"arm": "Control", "bits": 5.25}, {"arm": "Drug", "bits": 3.5}]\n',
        encoding="utf-8",
    )
    recs_rel = "analysis/qc/outputs/tables/records.json"
    recs_raw = recs.read_bytes()
    assert crv.check_numbers([
        _entry(recs_rel, recs_raw, 5.25, {"row": 0, "column": "bits"}),
        _entry(recs_rel, recs_raw, 3.5, {"row": "Drug", "index_col": "arm", "column": "bits"}),
        _entry(recs_rel, recs_raw, 5.25, {"where": {"arm": "Control"}, "column": "bits"}),
        _entry(recs_rel, recs_raw, 999, {"column": "bits"}),
    ], project) == []
    (rec_mm,) = crv.check_numbers([
        _entry(recs_rel, recs_raw, 9.9, {"where": {"arm": "Drug"}, "column": "bits"}),
    ], project)
    assert rec_mm["code"] == "locator-value-mismatch"
    (rec_noidx,) = crv.check_numbers([
        _entry(recs_rel, recs_raw, 3.5, {"row": "Drug", "column": "bits"}),
    ], project)
    assert rec_noidx["code"] == "source-invalid"

    # 2. Format-incompatible locator keys & invalid A1 cell.
    csv_raw = (project / TABLE_REL).read_bytes()
    for loc in (
        {"key": "passing"},
        {"pointer": "/passing"},
        {"sheet": "S1", "cell": "B2"},
        {"cell": "not_a1"},
    ):
        (f,) = crv.check_numbers([_entry(TABLE_REL, csv_raw, 812, loc)], project)
        assert f["code"] == "source-invalid", (loc, f)
    (json_cell,) = crv.check_numbers([_entry(recs_rel, recs_raw, 1, {"cell": "A1"})], project)
    assert json_cell["code"] == "source-invalid"

    # 3. Missing or non-finite entry `value` on a scalar value locator -> source-invalid.
    no_val = {"id": "nv", "source": {
        "path": TABLE_REL, "sha256": hashlib.sha256(csv_raw).hexdigest(),
        "locator": {"row": "passing", "column": "count"},
    }}
    (nv_f,) = crv.check_numbers([no_val], project)
    assert nv_f["code"] == "source-invalid"
    nan_val = {**no_val, "value": float("nan")}
    (nan_f,) = crv.check_numbers([nan_val], project)
    assert nan_f["code"] == "source-invalid"

    # 4. Oversized file skips parsing without error; reports `file-too-large` info when requested.
    assert crv.check_numbers(
        [_entry(TABLE_REL, csv_raw, 999, {"row": "passing", "column": "count"})],
        project,
        max_parse_bytes=4,
    ) == []
    (big_info,) = crv.check_numbers(
        [_entry(TABLE_REL, csv_raw, 999, {"row": "passing", "column": "count"})],
        project,
        include_unchecked_locators=True,
        max_parse_bytes=4,
    )
    assert big_info["code"] == "locator-unchecked"
    assert big_info["severity"] == "info"
    assert big_info["reason"] == "file-too-large"

    # 5. CLI `--report-unchecked-locators` + `--strict` exits 0 for legacy string locators.
    frag = project / "analysis" / "qc" / "outputs" / "legacy.json"
    frag.write_text(json.dumps({
        "namespace": "qc",
        "values": [_entry(TABLE_REL, csv_raw, 812, "row=passing,col=count", number_id="leg")],
    }), encoding="utf-8")
    cli = check(project, "--fragment", str(frag), "--strict", "--report-unchecked-locators", "--json")
    assert cli.returncode == 0, cli.stdout + cli.stderr
    (cli_f,) = json.loads(cli.stdout)["findings"]
    assert cli_f["code"] == "locator-unchecked" and cli_f["severity"] == "info"


def test_codex_r1_p1_fixes_mixed_query_strict_csv_index_col_and_decimal_json(project: Path) -> None:
    tables = project / "analysis" / "qc" / "outputs" / "tables"
    csv_raw = (project / TABLE_REL).read_bytes()

    # [P1-1] Mixed `query` + structured keys rejected by BOTH checker and register_value!
    for bad_loc in (
        {"query": "metric == 'passing'", "row": 0, "column": "count"},
        {"query": "x", "column": "count"},
        # [P1-3] Integer `row` + `index_col` rejected!
        {"row": 0, "index_col": "metric", "column": "count"},
    ):
        (f,) = crv.check_numbers([_entry(TABLE_REL, csv_raw, 999, bad_loc)], project)
        assert f["code"] == "source-invalid", (bad_loc, f)
        res = register(
            project,
            f"try:\n    register_value('x', 999, source={{'path': 'outputs/tables/cell_qc.csv', 'locator': {bad_loc!r}}})\n"
            "except ValueRegistrationError:\n    raise SystemExit(3)\n",
        )
        assert res.returncode == 3, (bad_loc, res.stdout, res.stderr)

    # [P1-2] Strict CSV parsing rejects unterminated quotes, swallowed duplicates, trailing junk, and NUL.
    for name, body in (
        ("unterm.csv", b'id,v\nx,"42'),
        ("swallowed.csv", b'id,v,extra\nx,42,"text\nx,43,ok\n'),
        ("junk.csv", b'id,v\nx,"1"2\n'),
        ("nul.csv", b"id,v\nx,42\x00\n"),
    ):
        p = tables / name
        p.write_bytes(body)
        (f,) = crv.check_numbers([
            _entry(f"analysis/qc/outputs/tables/{name}", body, 42, {"row": "x", "column": "v"}),
        ], project)
        assert f["code"] == "source-unreadable", (name, f)

    # [P1-4] JSON parse_float=Decimal preserves exact integer comparison!
    dec_json = tables / "decimal_edge.json"
    dec_bytes = (
        b'{"big": 9007199254740993.0, "one_eps": 1.0000000000000001, '
        b'"tiny": 1e-1000, "exact": 812.0, "sci": 1e3}\n'
    )
    dec_json.write_bytes(dec_bytes)
    dec_rel = "analysis/qc/outputs/tables/decimal_edge.json"
    assert crv.check_numbers([
        _entry(dec_rel, dec_bytes, 812, {"key": "exact"}),
        _entry(dec_rel, dec_bytes, 1000, {"key": "sci"}),
    ], project) == []
    for key, val in (
        ("big", 9007199254740992),
        ("one_eps", 1),
        ("tiny", 0),
    ):
        (f,) = crv.check_numbers([_entry(dec_rel, dec_bytes, val, {"key": key})], project)
        assert f["code"] == "locator-value-mismatch", (key, val, f)
        # Ensure JSON serialization of the finding never fails on Decimal.
        json.dumps(f, allow_nan=False)


def test_codex_r1_p2_p3_fixes_order_bounds_compat_roles_duplicates_and_safety(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tables = project / "analysis" / "qc" / "outputs" / "tables"

    # [P2-5] Order-independent JSON record ambiguity.
    for name, body in (
        ("ord1.json", b'[{"v": 1}, {"v": 2, "v": 3}]'),
        ("ord2.json", b'[{"v": 2, "v": 3}, {"v": 1}]'),
    ):
        p = tables / name
        p.write_bytes(body)
        (f,) = crv.check_numbers([
            _entry(f"analysis/qc/outputs/tables/{name}", body, 1, {"column": "v"}),
        ], project)
        assert f["code"] == "locator-ambiguous", (name, f)

    where_ord = tables / "where_ord.json"
    # Record 0 is excluded by arm="Drug" (duplicate stage on excluded record must NOT fail in any key order).
    # Record 1 matches arm="Control" and stage="pre" uniquely.
    where_ord_bytes = (
        b'[{"arm": "Drug", "stage": "pre", "stage": "post", "v": 9}, '
        b'{"arm": "Control", "stage": "pre", "v": 5}]'
    )
    where_ord.write_bytes(where_ord_bytes)
    wo_rel = "analysis/qc/outputs/tables/where_ord.json"
    assert crv.check_numbers([
        _entry(wo_rel, where_ord_bytes, 5, {"where": {"arm": "Control", "stage": "pre"}, "column": "v"}),
        _entry(wo_rel, where_ord_bytes, 5, {"where": {"stage": "pre", "arm": "Control"}, "column": "v"}),
    ], project) == []

    # Candidate matching arm="Drug" with duplicate stage MUST report locator-ambiguous in BOTH key orders!
    for w_dict in ({"arm": "Drug", "stage": "pre"}, {"stage": "pre", "arm": "Drug"}):
        (f,) = crv.check_numbers([
            _entry(wo_rel, where_ord_bytes, 9, {"where": w_dict, "column": "v"}),
        ], project)
        assert f["code"] == "locator-ambiguous", (w_dict, f)

    # [P2-6] Huge numeric inputs never raise ValueError/OverflowError.
    csv_raw = (project / TABLE_REL).read_bytes()
    (a1_big,) = crv.check_numbers([
        _entry(TABLE_REL, csv_raw, 1, {"cell": "A" + "9" * 5000}),
    ], project)
    assert a1_big["code"] == "source-invalid"
    (a1_wide,) = crv.check_numbers([
        _entry(TABLE_REL, csv_raw, 1, {"cell": "A" * 50 + "1"}),
    ], project)
    assert a1_wide["code"] == "source-invalid"

    huge_j = tables / "huge.json"
    huge_bytes = ('{"arr": [1], "huge": ' + "9" * 400 + '}').encode("utf-8")
    huge_j.write_bytes(huge_bytes)
    hj_rel = "analysis/qc/outputs/tables/huge.json"
    (dk_big,) = crv.check_numbers([
        _entry(hj_rel, huge_bytes, 1, {"key": "arr[" + "9" * 5000 + "]"}),
    ], project)
    assert dk_big["code"] == "locator-missing"
    (pt_big,) = crv.check_numbers([
        _entry(hj_rel, huge_bytes, 1, {"pointer": "/arr/" + "9" * 5000}),
    ], project)
    assert pt_big["code"] == "locator-missing"
    (ovf_f,) = crv.check_numbers([
        _entry(hj_rel, huge_bytes, 1.0, {"key": "huge"}),
    ], project)
    assert ovf_f["code"] == "locator-value-mismatch"

    # [P2-8] Blank CSV rows skipped for logical row/where (matching sync_html_report),
    # physical A1 preserves blanks; strict numeric rejects "007" and " 7 ".
    blanks = tables / "blanks.csv"
    blanks_bytes = b"id,v\n007,10\n\nreal,20\nsp, 7 \n"
    blanks.write_bytes(blanks_bytes)
    bl_rel = "analysis/qc/outputs/tables/blanks.csv"
    assert crv.check_numbers([
        _entry(bl_rel, blanks_bytes, 20, {"row": 1, "column": "v"}),  # skips blank line
        _entry(bl_rel, blanks_bytes, 20, {"cell": "B4"}),  # physical line 4
        _entry(bl_rel, blanks_bytes, 10, {"where": {"id": "007"}, "column": "v"}),
    ], project) == []
    # Numeric 7 must NOT match "007" or " 7 "!
    (z_miss,) = crv.check_numbers([
        _entry(bl_rel, blanks_bytes, 10, {"where": {"id": 7}, "column": "v"}),
    ], project)
    assert z_miss["code"] == "locator-missing"
    (sp_mm,) = crv.check_numbers([
        _entry(bl_rel, blanks_bytes, 7, {"row": "sp", "column": "v"}),
    ], project)
    assert sp_mm["code"] == "locator-value-mismatch"

    # [P2-9] Legacy Excel locator {"sheet": 0, "cell": "B2"} passes registration & checker!
    xlsx = tables / "book.xlsx"
    xlsx.write_bytes(b"fake-xlsx-bytes")
    res_xl = register(
        project,
        'register_value("xl", 5, source={"path": "outputs/tables/book.xlsx", '
        '"locator": {"sheet": 0, "cell": "B2"}})',
    )
    assert res_xl.returncode == 0, res_xl.stderr
    assert check(project, "--fragment", frag_path(project), "--strict").returncode == 0

    # [P2-10] read_source(..., role="value") and snapshot_source(..., role="value") work with record_ids!
    res_acc = run_py(
        project,
        '_, s1 = read_source("outputs/tables/cell_qc.csv", {"row": "passing", "column": "count"}, role="value")\n'
        's2 = snapshot_source("outputs/tables/cell_qc.csv", {"row": "failing", "column": "count"}, role="dependency")\n'
        'record_ids("c1", ["a"], axis="row", role="used", source=s1)\n'
        'record_ids("c2", ["b"], axis="row", role="used", source=s2)\n',
    )
    assert res_acc.returncode == 0, res_acc.stderr
    acc_doc = json.loads((project / "analysis" / "qc" / "outputs" / "access.json").read_text())
    assert all("role" not in r["source"] for r in acc_doc["records"])

    # [P2-11] Duplicate manifest keys (e.g. `"role":"value","role":"dependency"`) rejected across CLI & HTML gates!
    dup_manifest = project / "analysis" / "qc" / "reports" / "dup_manifest.json"
    dup_manifest.write_text(
        '{"numbers": [{"id": "n", "value": 999, "source": {"path": "' + TABLE_REL + '", '
        '"sha256": "' + TABLE_SHA + '", "locator": {"row": "passing", "column": "count"}, '
        '"role": "value", "role": "dependency"}}], "figures": [], "data": []}\n',
        encoding="utf-8",
    )
    assert check(project, "--manifest", str(dup_manifest), "--strict").returncode == 2
    report_html, _ = report_with(project, [])
    sync_dup = subprocess.run(
        [sys.executable, str(HERE / "sync_html_report.py"), str(report_html), "--manifest", str(dup_manifest)],
        capture_output=True, text=True,
    )
    assert sync_dup.returncode == 2 and "duplicate JSON key" in sync_dup.stderr
    chk_dup = subprocess.run(
        [sys.executable, str(HERE / "check_html_report.py"), str(report_html),
         "--manifest", str(dup_manifest), "--report-only"],
        capture_output=True, text=True,
    )
    assert chk_dup.returncode == 2 and "duplicate JSON key" in chk_dup.stderr

    # [P2-13] Non-finite registered values rejected by register_value and by checker regardless of role;
    # dependency locator targeting JSON NaN fails with source-unreadable!
    res_nan = register(
        project,
        "try:\n    register_value('bad_nan', float('nan'))\n"
        "except ValueRegistrationError:\n    raise SystemExit(3)\n",
    )
    assert res_nan.returncode == 3, res_nan.stdout + res_nan.stderr
    (dep_nan_val,) = crv.check_numbers([
        _entry(TABLE_REL, csv_raw, float("nan"), {"row": "passing", "column": "count"}, role="dependency"),
    ], project)
    assert dep_nan_val["code"] == "source-invalid"
    nan_json = tables / "nan_src.json"
    nan_bytes = b'{"x": NaN, "ok": 1}\n'
    nan_json.write_bytes(nan_bytes)
    (dep_nan_src,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/nan_src.json", nan_bytes, 1, {"key": "x"}, role="dependency"),
    ], project)
    assert dep_nan_src["code"] == "source-unreadable"

    # [P3-15] Embedded NUL in register_value raises ValueRegistrationError; lone surrogate & huge path
    # & os.read OSError & deep manifest produce clean errors without crashing!
    res_nul = register(
        project,
        "try:\n    register_value('x', 1, source={'path': 'a\\x00b.csv', 'locator': 'x'})\n"
        "except ValueRegistrationError:\n    raise SystemExit(3)\n",
    )
    assert res_nul.returncode == 3, res_nul.stdout + res_nul.stderr
    for bad_path in ("bad\ud800.csv", "a" * 500 + ".csv"):
        (bf,) = crv.check_numbers([
            {"id": "x", "value": 1, "source": {"path": bad_path, "sha256": "a" * 64, "locator": "x"}},
        ], project)
        assert bf["code"] == "source-invalid", (bad_path, bf)

    def _boom_read(*_args, **_kwargs):
        raise OSError(5, "simulated I/O error")

    monkeypatch.setattr(crv.os, "read", _boom_read)
    (io_f,) = crv.check_numbers([_entry(TABLE_REL, csv_raw, 812, {"row": "passing", "column": "count"})], project)
    assert io_f["code"] == "source-unreadable"
    monkeypatch.undo()

    # Deeply nested manifest fails cleanly with exit 2 (no uncaught RecursionError).
    deep_manifest = project / "analysis" / "qc" / "reports" / "deep_manifest.json"
    deep_manifest.write_text("[" * 2500 + "]" * 2500, encoding="utf-8")
    assert check(project, "--manifest", str(deep_manifest)).returncode == 2
    assert subprocess.run(
        [sys.executable, str(HERE / "sync_html_report.py"), str(report_html), "--manifest", str(deep_manifest)],
        capture_output=True, text=True,
    ).returncode == 2
    assert subprocess.run(
        [sys.executable, str(HERE / "check_html_report.py"), str(report_html),
         "--manifest", str(deep_manifest), "--report-only"],
        capture_output=True, text=True,
    ).returncode == 2

    # [P2-7] Legacy string locators do not retain raw bytes; CSV row cap emits table-too-large.
    ctx_probe = crv._Check(project, explain=False, eval_rel_keys=set())
    crv._check_entry(_entry(TABLE_REL, csv_raw, 812, "legacy_str"), ctx_probe)
    assert ctx_probe.hashes._bytes == {}
    assert ctx_probe._parsed == {}

    monkeypatch.setattr(crv, "_MAX_CSV_ROWS", 2)
    assert crv.check_numbers(
        [_entry(TABLE_REL, csv_raw, 999, {"row": "passing", "column": "count"})],
        project,
    ) == []
    (tbl_big,) = crv.check_numbers(
        [_entry(TABLE_REL, csv_raw, 999, {"row": "passing", "column": "count"})],
        project,
        include_unchecked_locators=True,
    )
    assert tbl_big["code"] == "locator-unchecked" and tbl_big["reason"] == "table-too-large"
    monkeypatch.undo()

    # [P2-12] Descriptor-pinned open rejects a symlinked parent directory AND symlinked leaf
    # without relying on a pre-open Path.is_symlink() check.
    outside = project.parent / "outside_dir"
    outside.mkdir()
    (outside / "cell_qc.csv").write_bytes(csv_raw)
    os.symlink(outside, project / "analysis" / "qc" / "outputs" / "sym_parent")
    (sym_p,) = crv.check_numbers([
        _entry("analysis/qc/outputs/sym_parent/cell_qc.csv", csv_raw, 812,
               {"row": "passing", "column": "count"}),
    ], project)
    assert sym_p["code"] == "source-invalid" and "symlink" in sym_p["message"]
    os.symlink(outside / "cell_qc.csv", project / "analysis" / "qc" / "outputs" / "sym_leaf.csv")
    (sym_l,) = crv.check_numbers([
        _entry("analysis/qc/outputs/sym_leaf.csv", csv_raw, 812,
               {"row": "passing", "column": "count"}),
    ], project)
    assert sym_l["code"] == "source-invalid" and "symlink" in sym_l["message"]
    res_sym_leaf = register(
        project,
        "try:\n    register_value('x', 812, source={'path': 'outputs/sym_leaf.csv', "
        "'locator': {'row': 'passing', 'column': 'count'}})\n"
        "except ValueRegistrationError:\n    raise SystemExit(3)\n",
    )
    assert res_sym_leaf.returncode == 3


def test_codex_r2_p1_p2_p3_invariants(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    import register_value as rv

    tables = project / "analysis" / "qc" / "outputs" / "tables"
    csv_raw = (project / TABLE_REL).read_bytes()

    # [P1-1] Duplicate keys in an existing fragment cannot be collapsed by register_value upsert;
    # original bytes are preserved and check_report_values still exits 2!
    frag = project / "analysis" / "qc" / "outputs" / "numbers.json"
    dup_frag_text = (
        '{"namespace": "qc", "values": [{"key": "n_passing", "value": 99, '
        f'"source": {{"path": "{TABLE_REL}", "sha256": "{TABLE_SHA}", '
        '"locator": {"row": "passing", "column": "count"}, '
        '"role": "value", "role": "dependency"}}]}\n'
    )
    frag.write_text(dup_frag_text, encoding="utf-8")
    res_dup_reg = register(
        project,
        "try:\n    register_value('unrelated', 2)\n"
        "except ValueRegistrationError as exc:\n    print(exc); raise SystemExit(3)\n",
    )
    assert res_dup_reg.returncode == 3 and "duplicate JSON key" in res_dup_reg.stdout
    assert frag.read_text(encoding="utf-8") == dup_frag_text
    assert check(project, "--fragment", str(frag)).returncode == 2
    frag.unlink()

    # [P3-12] Legacy fragment containing multiple NaN values refuses upsert cleanly with
    # ValueRegistrationError + regeneration guidance and preserves original bytes!
    nan_frag_text = '{"namespace": "qc", "values": [{"key": "a", "value": NaN}, {"key": "b", "value": NaN}]}\n'
    frag.write_text(nan_frag_text, encoding="utf-8")
    res_nan_reg = register(
        project,
        "try:\n    register_value('a', 1)\n"
        "except ValueRegistrationError as exc:\n    print(exc); raise SystemExit(3)\n",
    )
    assert res_nan_reg.returncode == 3
    assert "Delete or move" in res_nan_reg.stdout
    assert frag.read_text(encoding="utf-8") == nan_frag_text
    frag.unlink()

    # [P1-2] Replacing an ancestor directory during os.read is caught by BOTH checker and registration!
    swap_dir = project / "swap_out"
    swap_dir.mkdir()
    swap_file = swap_dir / "x.csv"
    orig_bytes = b"metric,count\npassing,1\n"
    swap_file.write_bytes(orig_bytes)

    real_crv_read = crv.os.read
    swapped = {"done": False}

    def _swap_during_check_read(fd: int, n: int) -> bytes:
        chunk = real_crv_read(fd, n)
        if chunk and not swapped["done"]:
            swapped["done"] = True
            os.rename(swap_dir, project / "swap_out_old")
            swap_dir.mkdir()
            (swap_dir / "x.csv").write_bytes(b"metric,count\npassing,999\n")
        return chunk

    monkeypatch.setattr(crv.os, "read", _swap_during_check_read)
    (swap_f,) = crv.check_numbers([
        _entry("swap_out/x.csv", orig_bytes, 1, {"row": "passing", "column": "count"}),
    ], project)
    monkeypatch.undo()
    assert swap_f["code"] == "source-unreadable"
    assert "changed while it was read" in swap_f["message"]

    # Same ancestor-rename race during register_value hashing must raise ValueRegistrationError!
    reg_dir = project / "analysis" / "qc" / "outputs" / "swap_reg"
    reg_dir.mkdir()
    reg_file = reg_dir / "x.csv"
    reg_file.write_bytes(orig_bytes)
    real_rv_read = rv.os.read
    reg_swapped = {"done": False}
    rv._HASHES.clear()

    def _swap_during_rv_read(fd: int, n: int) -> bytes:
        chunk = real_rv_read(fd, n)
        if chunk and not reg_swapped["done"]:
            reg_swapped["done"] = True
            os.rename(reg_dir, project / "analysis" / "qc" / "outputs" / "swap_reg_old")
            reg_dir.mkdir()
            (reg_dir / "x.csv").write_bytes(b"metric,count\npassing,999\n")
        return chunk

    monkeypatch.setattr(rv.os, "read", _swap_during_rv_read)
    with pytest.raises(rv.ValueRegistrationError, match="changed while it was hashed"):
        rv._hash_contained_source(
            Path(os.path.realpath(project)),
            Path("analysis/qc/outputs/swap_reg/x.csv"),
            "outputs/swap_reg/x.csv",
        )
    monkeypatch.undo()

    # [P1-3] Strict RFC-4180 CSV parser rejects ragged rows (e.g. unquoted thousands separator)
    # and unescaped mid-field quotes, while accepting valid quoted multiline/escaped/empty fields!
    for name, body in (
        ("ragged_wide.csv", b"metric,count\npassing,1,234\n"),
        ("ragged_short.csv", b"metric,count\npassing\n"),
        ("mid_quote.csv", b'metric,count\npass"ing,1\n'),
        ("space_before_quote.csv", b'metric,count\n "passing",1\n'),
        ("huge_field.csv", b"metric,count\npassing," + b"1" * (crv._MAX_CSV_FIELD_SIZE + 1) + b"\n"),
    ):
        p = tables / name
        p.write_bytes(body)
        (f,) = crv.check_numbers([
            _entry(f"analysis/qc/outputs/tables/{name}", body, 1, {"row": 0, "column": "count"}),
        ], project)
        assert f["code"] == "source-unreadable", (name, f)

    valid_rfc = tables / "valid_rfc4180.csv"
    valid_rfc_bytes = (
        b'metric,note,count,\r\n'
        b'"pass""1","line1\r\nline2",42,\r\n'
        b'tail,ok,7,'
    )
    valid_rfc.write_bytes(valid_rfc_bytes)
    assert crv.check_numbers([
        _entry("analysis/qc/outputs/tables/valid_rfc4180.csv", valid_rfc_bytes, 42,
               {"row": 'pass"1', "column": "count"}),
        _entry("analysis/qc/outputs/tables/valid_rfc4180.csv", valid_rfc_bytes, "line1\r\nline2",
               {"row": 'pass"1', "column": "note"}),
        _entry("analysis/qc/outputs/tables/valid_rfc4180.csv", valid_rfc_bytes, 7,
               {"row": "tail", "column": "count"}),
    ], project) == []

    # [P2-4] Zero retained-byte leaks for stale CSVs AND O(1) active memory for interleaved fresh CSVs
    # while preserving exact original finding order and 1 hash per file!
    stale_entries = []
    for i in range(5):
        p = tables / f"stale_{i}.csv"
        p.write_text(f"k,v\nx,{i}\n", encoding="utf-8")
        stale_entries.append({
            "id": f"stale_{i}",
            "value": i,
            "source": {
                "path": f"analysis/qc/outputs/tables/stale_{i}.csv",
                "sha256": "0" * 64,
                "locator": {"row": "x", "column": "v"},
            },
        })
    peak_bytes = []
    peak_parsed = []
    after_clear_bytes = []
    after_clear_parsed = []
    orig_clear = crv._Check.clear_active_buffers

    def _spy_clear(self) -> None:
        peak_bytes.append(len(self.hashes._bytes))
        peak_parsed.append(len(self._parsed))
        orig_clear(self)
        after_clear_bytes.append(len(self.hashes._bytes))
        after_clear_parsed.append(len(self._parsed))

    monkeypatch.setattr(crv._Check, "clear_active_buffers", _spy_clear)
    stale_findings = crv.check_numbers(stale_entries, project)
    assert [f["id"] for f in stale_findings] == [f"stale_{i}" for i in range(5)]
    assert all(f["code"] == "stale-value" for f in stale_findings)
    assert max(peak_bytes) <= 1 and all(x == 0 for x in after_clear_bytes)
    assert all(x == 0 for x in after_clear_parsed)

    peak_bytes.clear()
    peak_parsed.clear()
    after_clear_bytes.clear()
    after_clear_parsed.clear()
    fresh_paths = []
    for name, val in (("a.csv", 10), ("b.csv", 20), ("c.csv", 30)):
        p = tables / name
        raw_b = f"k,v\nx,{val}\n".encode("utf-8")
        p.write_bytes(raw_b)
        fresh_paths.append((f"analysis/qc/outputs/tables/{name}", raw_b, val))
    interleaved = [
        _entry(fresh_paths[0][0], fresh_paths[0][1], 999, {"row": "x", "column": "v"}, number_id="a_bad"),
        _entry(fresh_paths[1][0], fresh_paths[1][1], 20, {"row": "x", "column": "v"}, number_id="b_ok"),
        _entry(fresh_paths[2][0], fresh_paths[2][1], 888, {"row": "x", "column": "v"}, number_id="c_bad"),
        _entry(fresh_paths[0][0], fresh_paths[0][1], 10, {"row": "x", "column": "v"}, number_id="a_ok"),
        _entry(fresh_paths[1][0], fresh_paths[1][1], 777, {"row": "x", "column": "v"}, number_id="b_bad"),
        _entry(fresh_paths[2][0], fresh_paths[2][1], 30, {"row": "x", "column": "v"}, number_id="c_ok"),
    ]
    inter_findings = crv.check_numbers(interleaved, project)
    monkeypatch.undo()
    assert [f["id"] for f in inter_findings] == ["a_bad", "c_bad", "b_bad"]
    assert max(peak_parsed) <= 1 and max(peak_bytes) <= 1
    assert all(x == 0 for x in after_clear_parsed) and all(x == 0 for x in after_clear_bytes)

    # [P2-5] Unambiguous linear numeric regex shared by check_report_values and sync_html_report!
    import gc

    assert shr._NUMBER_RE is crv._STRICT_NUMBER_RX

    def _measure_num_rx(n: int) -> float:
        s = "1" * n + "x"
        gc.collect()
        t0 = time.process_time()
        assert crv._is_strict_csv_number(s) is False
        assert shr._is_number(s) is False
        return time.process_time() - t0

    rx_pairs = [(_measure_num_rx(2_500), _measure_num_rx(20_000)) for _ in range(3)]
    t_small_rx = min(s for s, _ in rx_pairs)
    t_large_rx = min(lg for _, lg in rx_pairs)
    assert t_large_rx < 60.0, (t_small_rx, t_large_rx)
    assert t_large_rx < max(t_small_rx * 20.0, 0.15), (t_small_rx, t_large_rx)

    # [P2-6] Entry-level finite-scalar validation applies BEFORE locator/role/unlinked dispatch,
    # and strict manifest loading rejects overflowing 1e999 floats!
    bad_val_entries = [
        {"id": "dep_null", "value": None, "source": {
            "path": TABLE_REL, "sha256": TABLE_SHA,
            "locator": {"row": "passing", "column": "count"}, "role": "dependency",
        }},
        {"id": "reg_list", "value": [1, 2], "source": {
            "path": TABLE_REL, "sha256": TABLE_SHA, "locator": {"column": "count"},
        }},
        {"id": "reg_dict", "value": {"a": 1}, "source": {
            "path": TABLE_REL, "sha256": TABLE_SHA, "locator": {"column": "count"},
        }},
        {"id": "dep_missing", "source": {
            "path": TABLE_REL, "sha256": TABLE_SHA,
            "locator": {"row": "passing", "column": "count"}, "role": "dependency",
        }},
        {"id": "unlinked_inf", "value": float("inf")},
        {"id": "unlinked_null", "value": None},
    ]
    bad_val_findings = crv.check_numbers(bad_val_entries, project)
    assert len(bad_val_findings) == len(bad_val_entries)
    assert all(f["code"] == "source-invalid" and f["severity"] == "error" for f in bad_val_findings)

    ovf_manifest = project / "analysis" / "qc" / "reports" / "ovf_manifest.json"
    ovf_manifest.write_text('{"numbers": [{"id": "n", "value": 1e999}]}\n', encoding="utf-8")
    assert check(project, "--manifest", str(ovf_manifest)).returncode == 2

    # [P2-7] Extreme JSON exponent (1e9999999999999999999999) yields clean source-unreadable
    # across checker, HTML sync, and HTML check (no uncaught decimal.InvalidOperation)!
    exp_json = tables / "extreme_exp.json"
    exp_bytes = b'{"v": 1, "unrelated": 1e9999999999999999999999}\n'
    exp_json.write_bytes(exp_bytes)
    exp_rel = "analysis/qc/outputs/tables/extreme_exp.json"
    exp_entry = _entry(exp_rel, exp_bytes, 1, {"key": "v"})
    (exp_f,) = crv.check_numbers([exp_entry], project)
    assert exp_f["code"] == "source-unreadable"
    rep_html, rep_man = report_with(project, [exp_entry])
    assert subprocess.run(
        [sys.executable, str(HERE / "sync_html_report.py"), str(rep_html), "--manifest", str(rep_man)],
        capture_output=True, text=True,
    ).returncode == 1
    assert subprocess.run(
        [sys.executable, str(HERE / "check_html_report.py"), str(rep_html),
         "--manifest", str(rep_man), "--report-only"],
        capture_output=True, text=True,
    ).returncode == 1

    # [P2-9] Legacy numeric column/key preserved for unsupported formats (.xlsx, .parquet, .h5ad),
    # while rejected on evaluated CSV/JSON with source-invalid!
    for fname, loc in (
        ("book2.xlsx", {"sheet": 0, "row": 1, "column": 2}),
        ("tbl.parquet", {"column": 2}),
        ("adata.h5ad", {"key": 1}),
    ):
        (tables / fname).write_bytes(b"binary-bytes")
        reg_ok = register(
            project,
            f"register_value('k_{fname.split('.')[0]}', 5, "
            f"source={{'path': 'outputs/tables/{fname}', 'locator': {loc!r}}})",
        )
        assert reg_ok.returncode == 0, (fname, reg_ok.stderr)
    assert check(project, "--fragment", frag_path(project), "--strict").returncode == 0

    (csv_int_col,) = crv.check_numbers([_entry(TABLE_REL, csv_raw, 812, {"row": 0, "column": 1})], project)
    assert csv_int_col["code"] == "source-invalid"
    obj_json = tables / "obj_int_key.json"
    obj_bytes = b'{"1": 42}\n'
    obj_json.write_bytes(obj_bytes)
    (json_int_key,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/obj_int_key.json", obj_bytes, 42, {"key": 1}),
    ], project)
    assert json_int_key["code"] == "source-invalid"
    arr_json = tables / "arr_int_col.json"
    arr_bytes = b'[{"1": 42}]\n'
    arr_json.write_bytes(arr_bytes)
    (json_int_col,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/arr_int_col.json", arr_bytes, 42, {"row": 0, "column": 1}),
    ], project)
    assert json_int_col["code"] == "source-invalid"


def test_codex_r3_p1_p2_p3_invariants(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    import register_value as rv

    tables = project / "analysis" / "qc" / "outputs" / "tables"

    # [P1-1] One source group binds to ONE immutable snapshot: replacing the file between
    # two entries expecting incompatible versions (v1 vs v2) cannot certify both, only
    # hashes/parses once, and flags mid-group modification!
    race_json = tables / "race.json"
    v1_bytes = b'{"v": 1}\n'
    v2_bytes = b'{"v": 2}\n'
    race_json.write_bytes(v1_bytes)
    race_rel = "analysis/qc/outputs/tables/race.json"

    real_eval = crv._evaluate_locator
    eval_calls = {"n": 0}

    def _swap_after_first_eval(**kwargs):
        out = real_eval(**kwargs)
        eval_calls["n"] += 1
        if eval_calls["n"] == 1:
            race_json.write_bytes(v2_bytes)
            st = os.stat(race_json)
            os.utime(race_json, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        return out

    hash_calls = []
    real_sha256 = hashlib.sha256

    class CountingHashlib:
        @staticmethod
        def sha256(*args):
            hash_calls.append(1)
            return real_sha256(*args)

    monkeypatch.setattr(crv, "_evaluate_locator", _swap_after_first_eval)
    monkeypatch.setattr(crv, "hashlib", CountingHashlib())
    race_findings = crv.check_numbers([
        _entry(race_rel, v1_bytes, 1, {"key": "v"}, number_id="e_v1"),
        _entry(race_rel, v2_bytes, 2, {"key": "v"}, number_id="e_v2"),
    ], project)
    monkeypatch.undo()
    assert len(hash_calls) == 1
    codes_by_id = {f["id"]: f["code"] for f in race_findings}
    assert codes_by_id["e_v2"] == "stale-value"
    assert codes_by_id["e_v1"] == "source-unreadable"

    # [P2-1] Root symlink retargeting (`current -> A` switched to `current -> B`) is caught
    # on initial reads, cache hits, AND register_value hashing!
    dir_a = tmp_path / "root_a"
    dir_b = tmp_path / "root_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "x.json").write_bytes(v1_bytes)
    (dir_b / "x.json").write_bytes(b'{"v": 999}\n')
    cur_link = tmp_path / "current_root"
    os.symlink(dir_a, cur_link)

    real_crv_read = crv.os.read
    retargeted = {"done": False}

    def _retarget_during_check_read(fd: int, n: int) -> bytes:
        chunk = real_crv_read(fd, n)
        if chunk and not retargeted["done"]:
            retargeted["done"] = True
            os.unlink(cur_link)
            os.symlink(dir_b, cur_link)
        return chunk

    monkeypatch.setattr(crv.os, "read", _retarget_during_check_read)
    (rt_f,) = crv.check_numbers([_entry("x.json", v1_bytes, 1, {"key": "v"})], cur_link)
    monkeypatch.undo()
    assert rt_f["code"] == "source-unreadable"
    assert "changed while it was read" in rt_f["message"]

    # Cache-hit root retargeting probe:
    os.unlink(cur_link)
    os.symlink(dir_a, cur_link)
    cache = crv._HashCache()
    d1, ek1, *_ = cache.sha256_contained(cur_link, "x.json", ("x.json",), retain_bytes=True)
    assert ek1 is None and d1 == hashlib.sha256(v1_bytes).hexdigest()
    real_fresh_stat = crv._fresh_stat_contained
    hit_retargeted = {"done": False}

    def _retarget_before_cache_rewalk(*args, **kwargs):
        if not hit_retargeted["done"]:
            hit_retargeted["done"] = True
            os.unlink(cur_link)
            os.symlink(dir_b, cur_link)
        return real_fresh_stat(*args, **kwargs)

    monkeypatch.setattr(crv, "_fresh_stat_contained", _retarget_before_cache_rewalk)
    d2, ek2, det2, *_ = cache.sha256_contained(cur_link, "x.json", ("x.json",), retain_bytes=True)
    monkeypatch.undo()
    assert ek2 == "unreadable" and d2 is None and "changed while it was read" in (det2 or "")

    # Registration helper root retargeting probe:
    os.unlink(cur_link)
    os.symlink(dir_a, cur_link)
    rv._HASHES.clear()
    real_rv_read = rv.os.read
    rv_retargeted = {"done": False}

    def _retarget_during_rv_read(fd: int, n: int) -> bytes:
        chunk = real_rv_read(fd, n)
        if chunk and not rv_retargeted["done"]:
            rv_retargeted["done"] = True
            os.unlink(cur_link)
            os.symlink(dir_b, cur_link)
        return chunk

    monkeypatch.setattr(rv.os, "read", _retarget_during_rv_read)
    with pytest.raises(rv.ValueRegistrationError, match="changed while it was hashed"):
        rv._hash_contained_source(cur_link, Path("x.json"), "x.json")
    monkeypatch.undo()

    # [P2-2 + R4 P3-1] Mismatch findings bound diagnostic payloads and messages ONCE on
    # megabyte strings (exact original length in both field & message) and on expanding surrogates!
    big_json = tables / "big_str.json"
    big_val = "A" * 1_000_000
    big_bytes = json.dumps({"x": big_val}).encode("utf-8")
    big_json.write_bytes(big_bytes)
    big_rel = "analysis/qc/outputs/tables/big_str.json"
    big_entries = [
        _entry(big_rel, big_bytes, 0, {"key": "x"}, number_id=f"m_{i}") for i in range(24)
    ]
    big_findings = crv.check_numbers(big_entries, project)
    assert len(big_findings) == 24
    total_msg_chars = sum(len(f["message"]) for f in big_findings)
    assert total_msg_chars < 20_000
    for f in big_findings:
        assert f["code"] == "locator-value-mismatch"
        assert f["source_value_truncated"] is True
        assert f["source_value_length"] == 1_000_000
        assert len(f["source_value"]) < 260
        assert "<truncated, 1000000 chars total>" in f["message"]
        assert "236 chars total" not in f["message"]

    sur_200_json = tables / "sur_200.json"
    sur_200_bytes = ('{"x": "' + ("\\ud800" * 200) + '"}').encode("utf-8")
    sur_200_json.write_bytes(sur_200_bytes)
    (sur_200_f,) = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/sur_200.json", sur_200_bytes, 0, {"key": "x"}),
    ], project)
    assert sur_200_f["code"] == "locator-value-mismatch"
    assert sur_200_f["source_value_truncated"] is True
    assert sur_200_f["source_value_length"] == 200
    assert len(sur_200_f["source_value"]) < 260
    sur_200_f["message"].encode("utf-8")

    # [P2-3] Format-aware registration rejects selectors that evaluation rejects!
    (tables / "sample_rec.json").write_text('[{"name": "bob", "v": 1}]\n', encoding="utf-8")
    for rel_src, bad_loc in (
        ("outputs/tables/cell_qc.csv", {"row": 0, "column": 1}),
        ("outputs/tables/cell_qc.csv", {"sheet": 0, "cell": "B2"}),
        ("outputs/tables/cell_qc.csv", {"cell": "not_a1"}),
        ("outputs/tables/sample_rec.json", {"key": 1}),
        ("outputs/tables/sample_rec.json", {"row": "bob"}),
    ):
        res_fmt = register(
            project,
            f"try:\n    register_value('fmt_bad', 1, source={{'path': {rel_src!r}, 'locator': {bad_loc!r}}})\n"
            "except ValueRegistrationError:\n    raise SystemExit(3)\n",
        )
        assert res_fmt.returncode == 3, (rel_src, bad_loc, res_fmt.stdout, res_fmt.stderr)

    # [P2-4] Lone surrogate in JSON `index_col` is rejected cleanly and human CLI never crashes!
    rec_sur = tables / "rec_sur.json"
    rec_sur_bytes = b'[{"v": 1}]\n'
    rec_sur.write_bytes(rec_sur_bytes)
    sur_frag = project / "analysis" / "qc" / "outputs" / "sur_frag.json"
    sur_frag.write_text(
        '{"namespace": "qc", "values": [{"key": "s", "value": 1, "source": {'
        f'"path": "analysis/qc/outputs/tables/rec_sur.json", '
        f'"sha256": "{hashlib.sha256(rec_sur_bytes).hexdigest()}", '
        '"locator": {"row": "missing", "index_col": "\\ud800"}}}]}',
        encoding="utf-8",
    )
    sur_cli = check(project, "--fragment", str(sur_frag))
    assert sur_cli.returncode == 1
    assert "source-invalid" in sur_cli.stdout
    sur_cli.stdout.encode("utf-8")

    # [P3-1] Unicode digits like fullwidth "００７" or Arabic-Indic "٠٠٧" are NOT accepted as numbers!
    for uni_num in ("００７", "٠٠٧", "１２３"):
        assert crv._is_strict_csv_number(uni_num) is False
        assert crv._csv_cell_matches(uni_num, 7) is False
        assert shr._is_number(uni_num) is False

    # [P3-2] O(n) dotted JSON key parsing and wide composite CSV `where` lookups!
    import gc

    def _measure_dotted(n: int) -> float:
        expr = "a" + "[0]" * n
        gc.collect()
        t0 = time.process_time()
        steps = crv._parse_dotted_json_key(expr)
        elapsed = time.process_time() - t0
        assert steps is not None and len(steps) == n + 1
        return elapsed

    dot_pairs = [(_measure_dotted(625), _measure_dotted(5000)) for _ in range(3)]
    t_small_dot = min(s for s, _ in dot_pairs)
    t_large_dot = min(lg for _, lg in dot_pairs)
    assert t_large_dot < 60.0, (t_small_dot, t_large_dot)
    assert t_large_dot < max(t_small_dot * 20.0, 0.15), (t_small_dot, t_large_dot)

    def _measure_wide_csv(n_cols: int) -> float:
        wide_hdr = ",".join(f"c{i}" for i in range(n_cols))
        wide_row = ",".join(str(i) for i in range(n_cols))
        wide_csv = tables / f"wide_where_{n_cols}.csv"
        wide_bytes = f"{wide_hdr}\n{wide_row}\n".encode("utf-8")
        wide_csv.write_bytes(wide_bytes)
        entry = _entry(
            f"analysis/qc/outputs/tables/wide_where_{n_cols}.csv",
            wide_bytes,
            0,
            {"where": {f"c{i}": i for i in range(n_cols)}, "column": "c0"},
        )
        gc.collect()
        t1 = time.process_time()
        assert crv.check_numbers([entry], project) == []
        return time.process_time() - t1

    wide_pairs = [(_measure_wide_csv(250), _measure_wide_csv(2000)) for _ in range(3)]
    t_small_wide = min(s for s, _ in wide_pairs)
    t_large_wide = min(lg for _, lg in wide_pairs)
    assert t_large_wide < 60.0, (t_small_wide, t_large_wide)
    assert t_large_wide < max(t_small_wide * 20.0, 0.25), (t_small_wide, t_large_wide)

    # [P3-3] Non-string source.path emits schema-valid `path: None`!
    (bad_path_f,) = crv.check_numbers([{
        "id": "x", "value": 1,
        "source": {"path": 123, "sha256": "0" * 64, "locator": {"row": 0}},
    }], project)
    assert bad_path_f["code"] == "source-invalid"
    assert bad_path_f["path"] is None


def test_codex_r4_p1_p2_invariants(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    tables = project / "analysis" / "qc" / "outputs" / "tables"
    v1_bytes = b'{"v": 1}\n'
    v2_bytes = b'{"v": 2}\n'

    # [R4 P1-1] Hard links (and macOS case aliases) sharing one physical inode cannot
    # certify incompatible versions across separate groups in one check_numbers() call!
    hl_x = tables / "hl_x.json"
    hl_y = tables / "hl_y.json"
    hl_x.write_bytes(v1_bytes)
    os.link(hl_x, hl_y)
    assert os.path.samefile(hl_x, hl_y)

    orig_clear = crv._Check.clear_active_buffers
    swapped = {"n": 0}

    def _rewrite_hardlink_between_groups(self) -> None:
        orig_clear(self)
        swapped["n"] += 1
        if swapped["n"] == 1:
            hl_x.write_bytes(v2_bytes)
            st = os.stat(hl_x)
            os.utime(hl_x, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))

    monkeypatch.setattr(crv._Check, "clear_active_buffers", _rewrite_hardlink_between_groups)
    hl_findings = crv.check_numbers([
        _entry("analysis/qc/outputs/tables/hl_x.json", v1_bytes, 1, {"key": "v"}, number_id="e1"),
        _entry("analysis/qc/outputs/tables/hl_y.json", v2_bytes, 2, {"key": "v"}, number_id="e2"),
    ], project)
    monkeypatch.undo()
    assert hl_findings, "hard-linked alias swap must not certify both v1 and v2"
    # [R5 P3-1] BOTH the earlier certified group (e1) AND the conflicting group (e2) are flagged!
    assert {f["id"]: f["code"] for f in hl_findings} == {
        "e1": "source-unreadable",
        "e2": "source-unreadable",
    }

    # Case-insensitive filesystem atomic replace across `case_x.json` vs `CASE_X.JSON`:
    cx_lo = tables / "case_x.json"
    cx_hi = tables / "CASE_X.JSON"
    cx_lo.write_bytes(v1_bytes)
    if cx_hi.exists() and os.path.samefile(cx_lo, cx_hi):
        swapped_ci = {"n": 0}

        def _atomic_replace_case_alias(self) -> None:
            orig_clear(self)
            swapped_ci["n"] += 1
            if swapped_ci["n"] == 1:
                tmp_rep = tables / "case_x.tmp"
                tmp_rep.write_bytes(v2_bytes)
                os.replace(tmp_rep, cx_hi)

        monkeypatch.setattr(crv._Check, "clear_active_buffers", _atomic_replace_case_alias)
        ci_findings = crv.check_numbers([
            _entry("analysis/qc/outputs/tables/case_x.json", v1_bytes, 1, {"key": "v"}, number_id="c1"),
            _entry("analysis/qc/outputs/tables/CASE_X.JSON", v2_bytes, 2, {"key": "v"}, number_id="c2"),
        ], project)
        monkeypatch.undo()
        assert ci_findings, "case-alias atomic replace must not certify both v1 and v2"
        assert any(f["code"] == "source-unreadable" for f in ci_findings)

    # [R4 P2-1] Public register_value() invoked through a symlinked project root (`current -> A`)
    # detects retargeting `current -> B` during os.read() and writes nothing to A!
    root_a = tmp_path / "pub_root_a"
    root_b = tmp_path / "pub_root_b"
    for r, content in ((root_a, b'{"v": 1}\n'), (root_b, b'{"v": 999}\n')):
        (r / ".living").mkdir(parents=True)
        (r / "analysis" / "ef").mkdir(parents=True)
        (r / "analysis" / "ef" / "x.json").write_bytes(content)
    cur_sym = tmp_path / "pub_current"
    os.symlink(root_a, cur_sym)
    script_path = root_a / "analysis" / "ef" / "run.py"
    script_path.write_text(
        f"import os, sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        f"import register_value as rv\n"
        f"real_read = rv.os.read\n"
        f"done = {{'flag': False}}\n"
        f"def _retarget(fd, n):\n"
        f"    chunk = real_read(fd, n)\n"
        f"    if chunk and not done['flag']:\n"
        f"        done['flag'] = True\n"
        f"        os.unlink({str(cur_sym)!r})\n"
        f"        os.symlink({str(root_b)!r}, {str(cur_sym)!r})\n"
        f"    return chunk\n"
        f"rv.os.read = _retarget\n"
        f"try:\n"
        f"    rv.register_value('v', 1, source={{'path': 'x.json', 'locator': {{'key': 'v'}}}})\n"
        f"except rv.ValueRegistrationError as exc:\n"
        f"    print(exc)\n"
        f"    raise SystemExit(3)\n"
        f"raise SystemExit(0)\n",
        encoding="utf-8",
    )
    res_pub = subprocess.run(
        [sys.executable, str(cur_sym / "analysis" / "ef" / "run.py")],
        cwd=str(cur_sym / "analysis" / "ef"),
        capture_output=True,
        text=True,
    )
    assert res_pub.returncode == 3, (res_pub.returncode, res_pub.stdout, res_pub.stderr)
    assert "changed while it was hashed" in res_pub.stdout
    assert not (root_a / "analysis" / "ef" / "outputs" / "numbers.json").exists()

    # [R4 P2-4] Sparse JSON `where` short-circuits on definitive mismatch and hoists
    # predicate-dict traversal outside the row loop: verify exact O(rows) row lookups
    # AND exact O(|where|) predicate item yields (not rows * |where|), plus end-to-end
    # check_numbers() on 25k x 2k.
    lookup_count = 0
    where_item_yields = 0

    class _CountingRow(dict):
        def __contains__(self, key: object) -> bool:
            nonlocal lookup_count
            lookup_count += 1
            return super().__contains__(key)

        def __getitem__(self, key: object) -> Any:
            nonlocal lookup_count
            lookup_count += 1
            return super().__getitem__(key)

        def get(self, key: Any, default: Any = None) -> Any:
            nonlocal lookup_count
            lookup_count += 1
            return super().get(key, default)

    class _CountingView:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __iter__(self):
            nonlocal where_item_yields
            for item in self._inner:
                where_item_yields += 1
                yield item

        def __len__(self) -> int:
            return len(self._inner)

    class _CountingWhere(dict):
        def items(self):
            return _CountingView(super().items())

        def keys(self):
            return _CountingView(super().keys())

        def values(self):
            return _CountingView(super().values())

        def __iter__(self):
            return iter(_CountingView(super().__iter__()))

    sparse_rows = [_CountingRow() for _ in range(500)]
    sparse_loc = {"where": _CountingWhere({f"k{i}": i for i in range(200)}), "column": "v"}
    (direct_f,) = crv._evaluate_json_locator(
        number_id="sp",
        entry={"id": "sp", "value": 1},
        rel="analysis/qc/outputs/tables/sparse_where.json",
        doc=sparse_rows,
        locator=sparse_loc,
        role="value",
    )
    assert direct_f["code"] == "locator-missing"
    assert lookup_count == len(sparse_rows), (
        f"expected 1 predicate lookup per empty row ({len(sparse_rows)}), got {lookup_count}"
    )
    assert where_item_yields == len(sparse_loc["where"]), (
        f"expected predicate view to be traversed once ({len(sparse_loc['where'])} yields), "
        f"got {where_item_yields}"
    )

    import gc

    def _measure_sparse_json(n_rows: int, n_preds: int) -> float:
        rel = f"analysis/qc/outputs/tables/sparse_where_{n_rows}_{n_preds}.json"
        raw = ("[" + ",".join("{}" for _ in range(n_rows)) + "]").encode("utf-8")
        (project / rel).write_bytes(raw)
        entry = _entry(rel, raw, 1, {"where": {f"k{i}": i for i in range(n_preds)}, "column": "v"})
        gc.collect()
        t0 = time.process_time()
        (sp_f,) = crv.check_numbers([entry], project)
        elapsed = time.process_time() - t0
        assert sp_f["code"] == "locator-missing"
        return elapsed

    # Growing rows 8x AND predicates 8x (64x product): short-circuited hoisted
    # evaluation scales ~8x with rows, while O(rows * preds) regressions scale ~64x.
    sp_pairs = [
        (_measure_sparse_json(3_125, 250), _measure_sparse_json(25_000, 2_000))
        for _ in range(3)
    ]
    t_small_sp = min(s for s, _ in sp_pairs)
    t_large_sp = min(lg for _, lg in sp_pairs)
    assert t_large_sp < 60.0, (t_small_sp, t_large_sp)
    assert t_large_sp < max(t_small_sp * 20.0, 0.25), (
        f"sparse JSON where scan scaled superlinearly: small={t_small_sp:.4f}s, large={t_large_sp:.4f}s CPU"
    )

    # [R5 P1-2] Root retargeting AFTER hashing (immediately after acquiring flock) must NOT
    # redirect registration into checkout B or write into A!
    lock_a = tmp_path / "flock_a"
    lock_b = tmp_path / "flock_b"
    for r, val in ((lock_a, 42), (lock_b, 999)):
        (r / ".living").mkdir(parents=True)
        (r / "analysis" / "ef").mkdir(parents=True)
        (r / "analysis" / "ef" / "x.json").write_text(json.dumps({"n": val}) + "\n", encoding="utf-8")
    cur_flock = tmp_path / "flock_current"
    os.symlink(lock_a, cur_flock)
    flock_script = lock_a / "analysis" / "ef" / "run_flock.py"
    flock_script.write_text(
        f"import os, sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        f"import register_value as rv\n"
        f"orig_flock = rv.fcntl.flock\n"
        f"def _swap_on_lock(fd, mode):\n"
        f"    orig_flock(fd, mode)\n"
        f"    if mode == rv.fcntl.LOCK_EX:\n"
        f"        os.unlink({str(cur_flock)!r})\n"
        f"        os.symlink({str(lock_b)!r}, {str(cur_flock)!r})\n"
        f"rv.fcntl.flock = _swap_on_lock\n"
        f"try:\n"
        f"    rv.register_value('v', 42, source={{'path': 'x.json', 'locator': {{'key': 'n'}}}})\n"
        f"except rv.ValueRegistrationError as exc:\n"
        f"    print(exc)\n"
        f"    raise SystemExit(3)\n"
        f"raise SystemExit(0)\n",
        encoding="utf-8",
    )
    res_flock = subprocess.run(
        [sys.executable, str(cur_flock / "analysis" / "ef" / "run_flock.py")],
        cwd=str(cur_flock / "analysis" / "ef"),
        capture_output=True,
        text=True,
    )
    assert res_flock.returncode == 3, (res_flock.returncode, res_flock.stdout, res_flock.stderr)
    assert "changed during registration" in res_flock.stdout
    assert not (lock_b / "analysis" / "ef" / "outputs" / "numbers.json").exists()
    assert not (lock_a / "analysis" / "ef" / "outputs" / "numbers.json").exists()

    # [R5 P2-1] Relative script invocation through a symlinked working directory
    # (`cd current/analysis/qc && python run.py` with logical $PWD) succeeds cleanly!
    rel_a = tmp_path / "rel_a"
    (rel_a / ".living").mkdir(parents=True)
    (rel_a / "analysis" / "qc").mkdir(parents=True)
    (rel_a / "analysis" / "qc" / "x.json").write_text('{"n": 42}\n', encoding="utf-8")
    (rel_a / "analysis" / "qc" / "run.py").write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value\n"
        "register_value('v', 42, source={'path': 'x.json', 'locator': {'key': 'n'}})\n",
        encoding="utf-8",
    )
    cur_rel = tmp_path / "rel_current"
    os.symlink(rel_a, cur_rel)
    env_rel = {**os.environ, "PWD": str(cur_rel / "analysis" / "qc")}
    res_rel = subprocess.run(
        [sys.executable, "run.py"],
        cwd=str(cur_rel / "analysis" / "qc"),
        env=env_rel,
        capture_output=True,
        text=True,
    )
    assert res_rel.returncode == 0, (res_rel.stdout, res_rel.stderr)
    chk_rel = check(rel_a, "--fragment", str(rel_a / "analysis" / "qc" / "outputs" / "numbers.json"), "--strict")
    assert chk_rel.returncode == 0, chk_rel.stdout + chk_rel.stderr

    # [R5 P2-2] A document containing BOTH `numbers` and `values` is rejected by both
    # register_value (refusing to write into it) and check_report_values (exit 2)!
    amb_frag = project / "analysis" / "qc" / "outputs" / "numbers.json"
    amb_text = '{"namespace": "qc", "numbers": [], "values": []}\n'
    amb_frag.write_text(amb_text, encoding="utf-8")
    res_amb_reg = register(
        project,
        "try:\n    register_value('v', 1)\n"
        "except ValueRegistrationError as exc:\n    print(exc); raise SystemExit(3)\n",
    )
    assert res_amb_reg.returncode == 3 and "numbers" in res_amb_reg.stdout
    assert amb_frag.read_text(encoding="utf-8") == amb_text
    assert check(project, "--fragment", str(amb_frag), "--strict").returncode == 2
    amb_frag.unlink()

    # [R6 P1-2] Lexical `..` after a symlink (`B/sub -> A/sub`, invoked as
    # `python /abs/B/sub/../analysis/qc/run.py`) follows OS semantics and writes into A, NOT B!
    dot_a = tmp_path / "dotdot_a"
    dot_b = tmp_path / "dotdot_b"
    for r in (dot_a, dot_b):
        (r / ".living").mkdir(parents=True)
        (r / "analysis" / "qc").mkdir(parents=True)
    (dot_a / "sub").mkdir()
    os.symlink(dot_a / "sub", dot_b / "sub")
    (dot_a / "analysis" / "qc" / "run.py").write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value\n"
        "register_value('from_a', 42)\n",
        encoding="utf-8",
    )
    res_dot = subprocess.run(
        [sys.executable, f"{dot_b}/sub/../analysis/qc/run.py"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    assert res_dot.returncode == 0, (res_dot.stdout, res_dot.stderr)
    assert (dot_a / "analysis" / "qc" / "outputs" / "numbers.json").exists()
    assert not (dot_b / "analysis" / "qc" / "outputs" / "numbers.json").exists()

    # [R6 P1-3] Swapping `outputs` to a symlink into checkout B during `flock` MUST fail
    # closed and write nothing to B or the renamed directory!
    swap_a = tmp_path / "outswap_a"
    swap_b = tmp_path / "outswap_b"
    for r in (swap_a, swap_b):
        (r / ".living").mkdir(parents=True)
        (r / "analysis" / "qc" / "outputs").mkdir(parents=True)
    (swap_a / "analysis" / "qc" / "run_swap.py").write_text(
        f"import os, sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        f"import register_value as rv\n"
        f"orig_flock = rv.fcntl.flock\n"
        f"def _swap(fd, mode):\n"
        f"    orig_flock(fd, mode)\n"
        f"    if mode == rv.fcntl.LOCK_EX:\n"
        f"        out_dir = Path({str(swap_a / 'analysis' / 'qc' / 'outputs')!r})\n"
        f"        old_dir = Path({str(swap_a / 'analysis' / 'qc' / 'old_outputs')!r})\n"
        f"        out_dir.rename(old_dir)\n"
        f"        out_dir.symlink_to(Path({str(swap_b / 'analysis' / 'qc' / 'outputs')!r}))\n"
        f"rv.fcntl.flock = _swap\n"
        f"try:\n"
        f"    rv.register_value('v', 42)\n"
        f"except rv.ValueRegistrationError as exc:\n"
        f"    print(exc)\n"
        f"    raise SystemExit(3)\n"
        f"raise SystemExit(0)\n",
        encoding="utf-8",
    )
    res_swap = subprocess.run(
        [sys.executable, str(swap_a / "analysis" / "qc" / "run_swap.py")],
        cwd=str(swap_a / "analysis" / "qc"),
        capture_output=True,
        text=True,
    )
    assert res_swap.returncode == 3, (res_swap.returncode, res_swap.stdout, res_swap.stderr)
    assert not (swap_b / "analysis" / "qc" / "outputs" / "numbers.json").exists()
    assert not (swap_a / "analysis" / "qc" / "old_outputs" / "numbers.json").exists()

    # [R6 P1-4] record_ids() invoked through `current -> A` with `current` retargeted to B
    # after hashing MUST raise AccessRecordError and write nothing to B or A!
    rec_a = tmp_path / "rec_a"
    rec_b = tmp_path / "rec_b"
    for r in (rec_a, rec_b):
        (r / ".living").mkdir(parents=True)
        (r / "analysis" / "qc").mkdir(parents=True)
        (r / "analysis" / "qc" / "x.json").write_text('{"n": 1}\n', encoding="utf-8")
    cur_rec = tmp_path / "rec_current"
    os.symlink(rec_a, cur_rec)
    (rec_a / "analysis" / "qc" / "run_rec.py").write_text(
        f"import os, sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        f"import register_value as rv\n"
        f"orig_as = rv._access_source\n"
        f"def _retarget(*args, **kwargs):\n"
        f"    out = orig_as(*args, **kwargs)\n"
        f"    os.unlink({str(cur_rec)!r})\n"
        f"    os.symlink({str(rec_b)!r}, {str(cur_rec)!r})\n"
        f"    return out\n"
        f"rv._access_source = _retarget\n"
        f"try:\n"
        f"    rv.record_ids('cells', ['c1'], axis='row', role='used', source='x.json')\n"
        f"except rv.AccessRecordError as exc:\n"
        f"    print(exc)\n"
        f"    raise SystemExit(3)\n"
        f"raise SystemExit(0)\n",
        encoding="utf-8",
    )
    res_rec = subprocess.run(
        [sys.executable, str(cur_rec / "analysis" / "qc" / "run_rec.py")],
        cwd=str(cur_rec / "analysis" / "qc"),
        capture_output=True,
        text=True,
    )
    assert res_rec.returncode == 3, (res_rec.returncode, res_rec.stdout, res_rec.stderr)
    assert not (rec_b / "analysis" / "qc" / "outputs" / "access.json").exists()
    assert not (rec_a / "analysis" / "qc" / "outputs" / "access.json").exists()

    # [R6 P2-1] Equivalent symlink spellings (`cd current/analysis/qc && python run.py` calling
    # both register_value and record_ids; AND `other -> A` script run from `current -> A` cwd) succeed!
    sib_a = tmp_path / "sib_a"
    (sib_a / ".living").mkdir(parents=True)
    (sib_a / "analysis" / "qc").mkdir(parents=True)
    (sib_a / "analysis" / "qc" / "x.json").write_text('{"n": 42}\n', encoding="utf-8")
    (sib_a / "analysis" / "qc" / "run_both.py").write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value, record_ids\n"
        "register_value('v', 42, source={'path': 'x.json', 'locator': {'key': 'n'}})\n"
        "record_ids('cells', ['c1'], axis='row', role='used', source='x.json')\n",
        encoding="utf-8",
    )
    cur_sib = tmp_path / "sib_current"
    oth_sib = tmp_path / "sib_other"
    os.symlink(sib_a, cur_sib)
    os.symlink(sib_a, oth_sib)
    env_sib = {**os.environ, "PWD": str(cur_sib / "analysis" / "qc")}
    res_sib1 = subprocess.run(
        [sys.executable, "run_both.py"],
        cwd=str(cur_sib / "analysis" / "qc"),
        env=env_sib,
        capture_output=True,
        text=True,
    )
    assert res_sib1.returncode == 0, (res_sib1.stdout, res_sib1.stderr)
    assert (sib_a / "analysis" / "qc" / "outputs" / "numbers.json").exists()
    assert (sib_a / "analysis" / "qc" / "outputs" / "access.json").exists()
    res_sib2 = subprocess.run(
        [sys.executable, str(oth_sib / "analysis" / "qc" / "run_both.py")],
        cwd=str(cur_sib / "analysis" / "qc"),
        env=env_sib,
        capture_output=True,
        text=True,
    )
    assert res_sib2.returncode == 0, (res_sib2.stdout, res_sib2.stderr)

    # [R6 P3-1] Earlier certified group is revalidated even when a later case-alias group
    # encounters an atomic replace AND fails locator evaluation!
    r6_case_p = tables / "r6_case.json"
    r6_v1 = b'{"v": 42}\n'
    r6_v2 = b'{"v": 43}\n'
    r6_case_p.write_bytes(r6_v1)
    if (tables / "R6_CASE.JSON").exists() and os.path.samefile(r6_case_p, tables / "R6_CASE.JSON"):
        r6_state = {"calls": 0}

        def _swap_before_b(self) -> None:
            orig_clear(self)
            r6_state["calls"] += 1
            if r6_state["calls"] == 1:
                tmp_r6 = tables / "r6_case.json.tmp"
                tmp_r6.write_bytes(r6_v2)
                os.replace(tmp_r6, tables / "R6_CASE.JSON")

        monkeypatch.setattr(crv._Check, "clear_active_buffers", _swap_before_b)
        r6_findings = crv.check_numbers([
            _entry("analysis/qc/outputs/tables/r6_case.json", r6_v1, 42, {"key": "v"}, number_id="a_entry"),
            _entry("analysis/qc/outputs/tables/R6_CASE.JSON", r6_v2, 99, {"key": "v"}, number_id="b_entry"),
        ], project)
        monkeypatch.undo()
        codes_by_id = {(f.get("id"), f["code"]) for f in r6_findings}
        assert ("a_entry", "source-unreadable") in codes_by_id, r6_findings
        assert ("b_entry", "locator-value-mismatch") in codes_by_id, r6_findings

    # [R7 P1-1] check_numbers() with `repo_root = B/sub/..` (where `B/sub -> A/sub`) follows
    # OS physical traversal to A rather than lexically collapsing `..` into B!
    chk_a = tmp_path / "chk_dot_a"
    chk_b = tmp_path / "chk_dot_b"
    for r, content in ((chk_a, b'{"v": 10}\n'), (chk_b, b'{"v": 99}\n')):
        (r / ".living").mkdir(parents=True)
        (r / "data.json").write_bytes(content)
    (chk_a / "sub").mkdir()
    os.symlink(chk_a / "sub", chk_b / "sub")
    b_bytes = (chk_b / "data.json").read_bytes()
    dot_findings = crv.check_numbers(
        [_entry("data.json", b_bytes, 99, {"key": "v"})],
        Path(f"{chk_b}/sub/.."),
    )
    assert any(f["code"] == "stale-value" for f in dot_findings), dot_findings

    # [R7 P1-2] Transient root flip `current -> B` during `_find_analysis_root()`, restored to
    # `current -> A` before `_build_root_binding()`, MUST fail closed for BOTH register_value
    # and record_ids and write nothing into B or A!
    flip_a = tmp_path / "flip_a"
    flip_b = tmp_path / "flip_b"
    for r in (flip_a, flip_b):
        (r / ".living").mkdir(parents=True)
        (r / "analysis" / "qc").mkdir(parents=True)
    cur_flip = tmp_path / "flip_current"
    os.symlink(flip_a, cur_flip)
    (flip_a / "analysis" / "qc" / "run_flip.py").write_text(
        f"import os, sys\n"
        f"sys.path.insert(0, {str(HERE)!r})\n"
        f"import register_value as rv\n"
        f"orig_find = rv._find_analysis_root\n"
        f"def _flip_find(fn, ns):\n"
        f"    os.unlink({str(cur_flip)!r})\n"
        f"    os.symlink({str(flip_b)!r}, {str(cur_flip)!r})\n"
        f"    try:\n"
        f"        return orig_find(fn, ns)\n"
        f"    finally:\n"
        f"        os.unlink({str(cur_flip)!r})\n"
        f"        os.symlink({str(flip_a)!r}, {str(cur_flip)!r})\n"
        f"rv._find_analysis_root = _flip_find\n"
        f"errs = 0\n"
        f"for fn in (lambda: rv.register_value('v', 1), lambda: rv.record_ids('c', ['x'], axis='row', role='used')):\n"
        f"    try:\n"
        f"        fn()\n"
        f"    except rv.ValueRegistrationError:\n"
        f"        errs += 1\n"
        f"raise SystemExit(0 if errs == 2 else 1)\n",
        encoding="utf-8",
    )
    res_flip = subprocess.run(
        [sys.executable, str(cur_flip / "analysis" / "qc" / "run_flip.py")],
        cwd=str(flip_a / "analysis" / "qc"),
        capture_output=True,
        text=True,
    )
    assert res_flip.returncode == 0, (res_flip.stdout, res_flip.stderr)
    assert not (flip_b / "analysis" / "qc" / "outputs" / "numbers.json").exists()
    assert not (flip_b / "analysis" / "qc" / "outputs" / "access.json").exists()
    assert not (flip_a / "analysis" / "qc" / "outputs" / "numbers.json").exists()
    assert not (flip_a / "analysis" / "qc" / "outputs" / "access.json").exists()

    # [R7 P1-3] `record-ids` CLI pins root identity BEFORE opening a FIFO --ids-file, so
    # retargeting `current -> B` while blocked on the FIFO fails closed and writes nothing to B!
    if hasattr(os, "mkfifo"):
        cli_a = tmp_path / "cli_fifo_a"
        cli_b = tmp_path / "cli_fifo_b"
        for r in (cli_a, cli_b):
            (r / ".living").mkdir(parents=True)
            (r / "analysis" / "qc").mkdir(parents=True)
        cur_cli = tmp_path / "cli_fifo_current"
        os.symlink(cli_a, cur_cli)
        ids_fifo = tmp_path / "ids.fifo"
        os.mkfifo(ids_fifo)
        proc = subprocess.Popen(
            [
                sys.executable,
                str(HERE / "register_value.py"),
                "record-ids",
                "--analysis-root",
                str(cur_cli / "analysis" / "qc"),
                "--name",
                "cells",
                "--axis",
                "row",
                "--role",
                "used",
                "--ids-file",
                str(ids_fifo),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Wait until the CLI opens the FIFO for reading (O_WRONLY | O_NONBLOCK succeeds once reader opens it).
        deadline = time.monotonic() + 10.0
        wfd = -1
        while time.monotonic() < deadline:
            try:
                wfd = os.open(ids_fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError:
                time.sleep(0.02)
        assert wfd >= 0, "CLI never opened FIFO for reading"
        try:
            os.unlink(cur_cli)
            os.symlink(cli_b, cur_cli)
            os.write(wfd, b"cell_1\n")
        finally:
            os.close(wfd)
        cli_out, cli_err = proc.communicate(timeout=10)
        assert proc.returncode != 0, (proc.returncode, cli_out, cli_err)
        assert not (cli_b / "analysis" / "qc" / "outputs" / "access.json").exists()
        assert not (cli_a / "analysis" / "qc" / "outputs" / "access.json").exists()

    # [R7 P2-1] Analysis directory containing its OWN `.living/` marker (analysis_root == phys_root)
    # succeeds for BOTH register_value() and record_ids()!
    self_root = tmp_path / "self_root_proj" / "analysis" / "qc"
    (self_root / ".living").mkdir(parents=True)
    (self_root / "x.json").write_text('{"n": 7}\n', encoding="utf-8")
    (self_root / "run_self.py").write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value, record_ids\n"
        "register_value('n', 7, source={'path': 'x.json', 'locator': {'key': 'n'}})\n"
        "record_ids('cells', ['c1'], axis='row', role='used', source='x.json')\n",
        encoding="utf-8",
    )
    res_self = subprocess.run(
        [sys.executable, str(self_root / "run_self.py")],
        cwd=str(self_root),
        capture_output=True,
        text=True,
    )
    assert res_self.returncode == 0, (res_self.stdout, res_self.stderr)
    assert (self_root / "outputs" / "numbers.json").exists()
    assert (self_root / "outputs" / "access.json").exists()

    # [R7 bonus] Pre-planted FIFO at outputs/numbers.json or outputs/access.json fails fast
    # with non-regular file error instead of blocking!
    if hasattr(os, "mkfifo"):
        fifo_proj = tmp_path / "fifo_dest_proj"
        (fifo_proj / ".living").mkdir(parents=True)
        (fifo_proj / "analysis" / "qc" / "outputs").mkdir(parents=True)
        os.mkfifo(fifo_proj / "analysis" / "qc" / "outputs" / "numbers.json")
        os.mkfifo(fifo_proj / "analysis" / "qc" / "outputs" / "access.json")
        (fifo_proj / "analysis" / "qc" / "run_fifo_dest.py").write_text(
            f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
            "import register_value as rv\n"
            "errs = 0\n"
            "for fn in (lambda: rv.register_value('v', 1), lambda: rv.record_ids('c', ['x'], axis='row', role='used')):\n"
            "    try:\n"
            "        fn()\n"
            "    except rv.ValueRegistrationError as exc:\n"
            "        assert 'not a regular file' in str(exc), str(exc)\n"
            "        errs += 1\n"
            "raise SystemExit(0 if errs == 2 else 1)\n",
            encoding="utf-8",
        )
        res_fdest = subprocess.run(
            [sys.executable, str(fifo_proj / "analysis" / "qc" / "run_fifo_dest.py")],
            cwd=str(fifo_proj / "analysis" / "qc"),
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert res_fdest.returncode == 0, (res_fdest.stdout, res_fdest.stderr)

    # [R8 P1-3] `record-ids` CLI retains analysis-directory inode across FIFO reading:
    # exchanging `A/analysis/qc` with `B/analysis/qc` while blocked on FIFO fails closed!
    if hasattr(os, "mkfifo"):
        ex_a = tmp_path / "exch_a"
        ex_b = tmp_path / "exch_b"
        for r in (ex_a, ex_b):
            (r / ".living").mkdir(parents=True)
            (r / "analysis" / "qc").mkdir(parents=True)
        ex_fifo = tmp_path / "exch.fifo"
        os.mkfifo(ex_fifo)
        proc_ex = subprocess.Popen(
            [
                sys.executable,
                str(HERE / "register_value.py"),
                "record-ids",
                "--analysis-root",
                str(ex_a / "analysis" / "qc"),
                "--name",
                "cells",
                "--axis",
                "row",
                "--role",
                "used",
                "--ids-file",
                str(ex_fifo),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 10.0
        wfd = -1
        while time.monotonic() < deadline:
            try:
                wfd = os.open(ex_fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError:
                time.sleep(0.02)
        assert wfd >= 0, "CLI never opened exchange FIFO for reading"
        tmp_swap = tmp_path / "exch_tmp_qc"
        try:
            (ex_a / "analysis" / "qc").rename(tmp_swap)
            (ex_b / "analysis" / "qc").rename(ex_a / "analysis" / "qc")
            tmp_swap.rename(ex_b / "analysis" / "qc")
            os.write(wfd, b"cell_1\n")
        finally:
            os.close(wfd)
        ex_out, ex_err = proc_ex.communicate(timeout=10)
        assert proc_ex.returncode != 0, (proc_ex.returncode, ex_out, ex_err)
        assert not (ex_a / "analysis" / "qc" / "outputs" / "access.json").exists()
        assert not (ex_b / "analysis" / "qc" / "outputs" / "access.json").exists()

    # [R8 P2-2] Stable symlinks directly to `analysis/qc` OR directly to `run.py` succeed
    # for BOTH register_value() and record_ids() (including relative source from symlinked cwd)!
    sc_proj = tmp_path / "shortcut_proj"
    (sc_proj / ".living").mkdir(parents=True)
    (sc_proj / "analysis" / "qc").mkdir(parents=True)
    (sc_proj / "analysis" / "qc" / "x.json").write_text('{"n": 11}\n', encoding="utf-8")
    (sc_proj / "analysis" / "qc" / "run_sc.py").write_text(
        f"import sys\nsys.path.insert(0, {str(HERE)!r})\n"
        "from register_value import register_value, record_ids\n"
        "register_value('n', 11, source={'path': 'x.json', 'locator': {'key': 'n'}})\n"
        "record_ids('cells', ['c1'], axis='row', role='used', source='x.json')\n",
        encoding="utf-8",
    )
    link_qc = tmp_path / "link_to_qc"
    link_run = tmp_path / "link_to_run.py"
    os.symlink(sc_proj / "analysis" / "qc", link_qc)
    os.symlink(sc_proj / "analysis" / "qc" / "run_sc.py", link_run)
    res_lqc = subprocess.run(
        [sys.executable, str(link_qc / "run_sc.py")],
        cwd=str(link_qc),
        env={**os.environ, "PWD": str(link_qc)},
        capture_output=True,
        text=True,
    )
    assert res_lqc.returncode == 0, (res_lqc.stdout, res_lqc.stderr)
    res_lrun = subprocess.run(
        [sys.executable, str(link_run)],
        cwd=str(sc_proj / "analysis" / "qc"),
        capture_output=True,
        text=True,
    )
    assert res_lrun.returncode == 0, (res_lrun.stdout, res_lrun.stderr)
    assert (sc_proj / "analysis" / "qc" / "outputs" / "numbers.json").exists()
    assert (sc_proj / "analysis" / "qc" / "outputs" / "access.json").exists()

    # [R9 P2-1] In-repository shortcut (`repo/shortcut -> repo/analysis/qc`) with logical $PWD
    # and relative source `x.json` succeeds for BOTH register_value() and record_ids()!
    in_sc = sc_proj / "shortcut"
    os.symlink(sc_proj / "analysis" / "qc", in_sc)
    res_insc = subprocess.run(
        [sys.executable, str(in_sc / "run_sc.py")],
        cwd=str(in_sc),
        env={**os.environ, "PWD": str(in_sc)},
        capture_output=True,
        text=True,
    )
    assert res_insc.returncode == 0, (res_insc.stdout, res_insc.stderr)
