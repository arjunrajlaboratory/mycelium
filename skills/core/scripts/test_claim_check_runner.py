"""Tests for snapshot-bound check execution and receipt evaluation (`claim_check_runner.py`).

Covers receipt-map validation, preflight input/executable validation, runner
dispatch (`pytest`, `unittest`, plain `python`, `rscript`, `auto` + fallbacks),
soundness guards on 0-test/all-skipped/all-xfailed runs, output hashing and
tail truncation, timeouts, `.pytest_cache`/`__pycache__` non-pollution,
anti-mutation proofs across all tracked artifacts and upstream claims,
containment/symlink/traversal/NUL/FIFO safety, and adversarial receipt
evaluation under both `"advisory"` and `"required"` modes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import claim_check_runner as ccr
import claim_ledger as cl

pytestmark = pytest.mark.platform


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# Variables that change where (or whether) Python reads and writes bytecode caches. Tests that
# seed a stale `.pyc` must set these themselves: a seed written under an inherited
# PYTHONPYCACHEPREFIX lands in the prefix tree, where an `-I` launcher never looks, and one
# written under PYTHONOPTIMIZE is named `.opt-N.pyc`, which the sanitized check never reads.
_BYTECODE_ENV_VARS = ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONOPTIMIZE")


def _clear_bytecode_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _BYTECODE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _compile_stale_pyc_beside(source: Path) -> Path:
    """Write `source`'s unoptimized, timestamp-validated `.pyc` into the adjacent `__pycache__`.

    `py_compile.compile` alone follows the test process's `sys.pycache_prefix` (read from the
    environment only at interpreter start, so `monkeypatch` does not change it) and its
    optimization level, and under SOURCE_DATE_EPOCH it writes a checked-hash `.pyc` that an
    edit invalidates, so the seed would not be stale."""
    import importlib.util
    import py_compile

    saved = sys.pycache_prefix
    sys.pycache_prefix = None
    try:
        cfile = importlib.util.cache_from_source(str(source), optimization="")
    finally:
        sys.pycache_prefix = saved
    py_compile.compile(
        str(source),
        cfile=cfile,
        doraise=True,
        optimize=0,
        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    )
    return Path(cfile)


def _make_executable_shim(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _check_hashes_for(claim: cl.Claim, repo_root: Path) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for chk in sorted(set(claim.checks)):
        try:
            p = cl._resolve_contained_path(chk, repo_root)
            out[chk] = cl._sha256_file(p) if p.is_file() else None
        except cl.ClaimLedgerError:
            out[chk] = None
    return out


def _eval_claim(ledger: cl.ClaimLedger, repo_root: Path, claim_id: str) -> tuple[str, dict[str, str | None]]:
    ev = cl.evaluate_ledger(ledger, repo_root, _include_advisories=False)
    claim = ledger.get_claim(claim_id)
    return ev.claims[claim_id].evidence_hash, _check_hashes_for(claim, repo_root)


def _basic_repo(
    tmp_path: Path,
    *,
    checks: list[str] | None = None,
) -> tuple[Path, cl.ClaimLedger, cl.Claim]:
    _write(
        tmp_path / "analysis" / "demo" / "REPORT.md",
        "# Demo Report\n\n"
        "## Background\n"
        "Unrelated intro paragraph.\n\n"
        "## Conclusions\n\n"
        "<!-- claim:C1 -->\n"
        "### 1. Cohort coverage\n"
        "Coverage is 24/25 genes.\n\n"
        "<!-- claim:C2 -->\n"
        "### 2. Downstream effect\n"
        "Effect holds in adjusted model.\n",
    )
    _write(tmp_path / "analysis" / "demo" / "01_cov.py", "VAL = 24\n")
    _write(tmp_path / "analysis" / "demo" / "out_cov.csv", "gene,covered\nTP53,1\n")
    _write(tmp_path / "data" / "processed" / "cohort.csv", "sample,mut\nS1,10\n")

    c1_checks = list(checks) if checks is not None else ["analysis/demo/tests/test_c1.py"]
    if checks is None:
        _write(
            tmp_path / "analysis" / "demo" / "tests" / "test_c1.py",
            "from pathlib import Path\n\n"
            "def test_table_exists():\n"
            "    text = Path('analysis/demo/out_cov.csv').read_text(encoding='utf-8')\n"
            "    assert 'TP53,1' in text\n\n"
            "def test_math():\n"
            "    assert 24 + 1 == 25\n",
        )

    c1 = cl.Claim(
        id="C1",
        title="Cohort coverage is 24/25",
        analysis="demo",
        report="analysis/demo/REPORT.md",
        section="C1",
        scripts=["analysis/demo/01_cov.py"],
        tables=["analysis/demo/out_cov.csv"],
        checks=c1_checks,
        data_assets=["cohort_mut"],
    )
    c2 = cl.Claim(
        id="C2",
        title="Downstream effect",
        analysis="demo",
        report="analysis/demo/REPORT.md",
        section="C2",
        depends_on_claims=["C1"],
    )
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
        claims=[c1, c2],
    )
    return tmp_path, ledger, c1


# ---------------------------------------------------------------------------
# 1. Public constants & validate_receipt_map
# ---------------------------------------------------------------------------


def test_public_constants() -> None:
    assert ccr.CHECK_RECEIPT_SCHEMA == "mycelium-check-receipt/0.1"
    assert ccr.CHECK_RECEIPT_MODES == ("advisory", "required")
    assert ccr.RUNNERS == ("auto", "pytest", "unittest", "python", "rscript")
    assert ccr.DEFAULT_CHECK_TIMEOUT_S == 300.0
    assert ccr.MAX_OUTPUT_TAIL_CHARS == 2000


def test_validate_receipt_map_accepts_none_and_deep_copies() -> None:
    assert ccr.validate_receipt_map(None) == {}
    assert ccr.validate_receipt_map({}) == {}

    original = {
        "C1": {
            "schema_version": ccr.CHECK_RECEIPT_SCHEMA,
            "checks": [{"path": "tests/test_a.py", "status": "passed"}],
        }
    }
    validated = ccr.validate_receipt_map(original)
    assert validated == original
    validated["C1"]["checks"][0]["status"] = "failed"
    assert original["C1"]["checks"][0]["status"] == "passed"
    original["C1"]["extra"] = 1
    assert "extra" not in validated["C1"]


@pytest.mark.parametrize(
    "bad_raw",
    [
        [],
        "not-a-dict",
        123,
        True,
        {"": {}},
        {"   ": {}},
        {" C1": {}},
        {"C1 ": {}},
        {"C1\x00": {}},
        {123: {}},
        {"C1": []},
        {"C1": None},
        {"C1": "passed"},
        {"C1": 42},
    ],
)
def test_validate_receipt_map_rejects_malformed(bad_raw: object) -> None:
    with pytest.raises(cl.ClaimLedgerError):
        ccr.validate_receipt_map(bad_raw, context="test_ctx")


# ---------------------------------------------------------------------------
# 2. Preflight & input validation in run_claim_checks
# ---------------------------------------------------------------------------


def test_run_claim_checks_validates_inputs(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path)
    c2 = ledger.get_claim("C2")

    # Empty claim.checks
    with pytest.raises(cl.ClaimLedgerError, match="no depends_on.checks"):
        ccr.run_claim_checks(c2, ledger, root)

    # Invalid runner
    with pytest.raises(cl.ClaimLedgerError, match="Invalid runner"):
        ccr.run_claim_checks(c1, ledger, root, runner="shell")

    # Invalid timeout_s
    for bad_timeout in (0, -5.0, float("nan"), float("inf"), float("-inf"), True, False, "10"):
        with pytest.raises(cl.ClaimLedgerError, match="timeout_s"):
            ccr.run_claim_checks(c1, ledger, root, timeout_s=bad_timeout)  # type: ignore[arg-type]

    # Invalid python_exe: nonexistent, directory, non-executable, NUL, empty
    non_exec = _write(tmp_path / "not_exec_py", "#!/bin/sh\n")
    non_exec.chmod(0o644)
    for bad_exe in (
        str(tmp_path / "missing_py"),
        str(tmp_path),
        str(non_exec),
        f"{sys.executable}\x00",
        "   ",
        "definitely_no_such_mycelium_binary_xyz",
    ):
        with pytest.raises(cl.ClaimLedgerError, match="python_exe"):
            ccr.run_claim_checks(c1, ledger, root, python_exe=bad_exe)

    # Invalid explicit rscript_exe
    with pytest.raises(cl.ClaimLedgerError, match="rscript_exe"):
        ccr.run_claim_checks(c1, ledger, root, rscript_exe=str(tmp_path))
    with pytest.raises(cl.ClaimLedgerError, match="rscript_exe"):
        ccr.run_claim_checks(c1, ledger, root, rscript_exe="bad\x00Rscript")

    # Invalid repo_root
    with pytest.raises(cl.ClaimLedgerError):
        ccr.run_claim_checks(c1, ledger, tmp_path / "does_not_exist")

    # Mismatched evidence_hash refuses before executing anything
    sentinel = tmp_path / "ran_sentinel"
    _write(
        tmp_path / "analysis" / "demo" / "tests" / "test_c1.py",
        f"from pathlib import Path\ndef test_s():\n    Path({str(sentinel)!r}).write_text('ran')\n",
    )
    with pytest.raises(cl.ClaimLedgerError, match="expected evidence_hash"):
        ccr.run_claim_checks(c1, ledger, root, evidence_hash="sha256:" + "0" * 64)
    assert not sentinel.exists()


def test_run_claim_checks_accepts_matching_evidence_hash(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path)
    ev_hash, _ = _eval_claim(ledger, root, "C1")
    receipt = ccr.run_claim_checks(c1, ledger, root, evidence_hash=ev_hash)
    assert receipt["status"] == "passed"
    assert receipt["evidence_hash"] == ev_hash
    assert receipt["evidence_hash_after"] == ev_hash


# ---------------------------------------------------------------------------
# 3. Runner dispatch: pytest, unittest, python, rscript, auto fallbacks
# ---------------------------------------------------------------------------


def test_auto_dispatches_pytest_and_does_not_pollute_repo(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path)
    # Import a local sibling module inside the test to verify PYTHONDONTWRITEBYTECODE=1
    _write(tmp_path / "analysis" / "demo" / "helper_mod.py", "ANSWER = 42\n")
    _write(
        tmp_path / "analysis" / "demo" / "tests" / "test_c1.py",
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path('analysis/demo').resolve()))\n"
        "import helper_mod\n\n"
        "def test_one():\n"
        "    assert helper_mod.ANSWER == 42\n\n"
        "def test_two():\n"
        "    assert True\n",
    )

    receipt = ccr.run_claim_checks(c1, ledger, root)
    assert receipt["schema_version"] == ccr.CHECK_RECEIPT_SCHEMA
    assert receipt["claim_id"] == "C1"
    assert receipt["status"] == "passed"
    assert receipt["runner_requested"] == "auto"
    assert receipt["mutated_artifacts"] == []
    assert receipt["evidence_hash"] == receipt["evidence_hash_after"]
    assert isinstance(receipt["duration_ms"], int) and receipt["duration_ms"] >= 0
    assert len(receipt["checks"]) == 1

    entry = receipt["checks"][0]
    assert entry["path"] == "analysis/demo/tests/test_c1.py"
    assert entry["runner"] == "pytest"
    assert entry["status"] == "passed"
    assert entry["exit_code"] == 0 and not isinstance(entry["exit_code"], bool)
    assert entry["passed_count"] == 2
    assert entry["failed_count"] == 0
    assert entry["skipped_count"] == 0
    assert entry["failure_reason"] is None
    assert entry["stdout_sha256"].startswith("sha256:")
    assert entry["stderr_sha256"].startswith("sha256:")
    # Stored argv must stay repo-relative and not leak temp paths or repo root
    assert "cache_dir=<tmp>" in entry["argv"]
    assert "--junitxml=<tmp>/junit.xml" in entry["argv"]
    assert entry["argv"][-1] == "analysis/demo/tests/test_c1.py"
    assert str(root) not in " ".join(entry["argv"])

    # Zero `.pytest_cache` or `__pycache__` pollution anywhere inside repo_root!
    assert list(root.rglob(".pytest_cache")) == []
    assert list(root.rglob("__pycache__")) == []


def test_auto_dispatches_plain_python_for_non_test_script(tmp_path: Path) -> None:
    _write(
        tmp_path / "checks" / "verify_c1.py",
        "from pathlib import Path\n"
        "assert 'TP53,1' in Path('analysis/demo/out_cov.csv').read_text(encoding='utf-8')\n"
        "print('verified ok')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/verify_c1.py"])
    receipt = ccr.run_claim_checks(c1, ledger, root)
    assert receipt["status"] == "passed"
    entry = receipt["checks"][0]
    assert entry["runner"] == "python"
    assert entry["exit_code"] == 0
    assert entry["passed_count"] is None
    assert "verified ok" in entry["stdout_tail"]


def test_auto_dispatches_suffix_test_and_tests_dir_variants(tmp_path: Path) -> None:
    _write(tmp_path / "checks" / "c1_test.py", "def test_suffix(): assert 1 == 1\n")
    _write(tmp_path / "tests" / "check_in_tests_dir.py", "def test_dir(): assert 2 == 2\n")
    root, ledger, c1 = _basic_repo(
        tmp_path,
        checks=["checks/c1_test.py", "tests/check_in_tests_dir.py"],
    )
    receipt = ccr.run_claim_checks(c1, ledger, root)
    assert receipt["status"] == "passed"
    assert [e["path"] for e in receipt["checks"]] == [
        "checks/c1_test.py",
        "tests/check_in_tests_dir.py",
    ]
    assert all(e["runner"] == "pytest" and e["passed_count"] == 1 for e in receipt["checks"])


def test_auto_falls_back_to_unittest_or_python_when_pytest_unavailable(tmp_path: Path) -> None:
    _write(
        tmp_path / "tests" / "test_unit.py",
        "import unittest\n\n"
        "class CheckC1(unittest.TestCase):\n"
        "    def test_a(self):\n"
        "        self.assertEqual(2 + 2, 4)\n"
        "    def test_b(self):\n"
        "        self.assertTrue(True)\n",
    )
    _write(
        tmp_path / "checks" / "verify_plain.py",
        "assert 3 * 3 == 9\nprint('plain ok')\n",
    )
    root, ledger, c1 = _basic_repo(
        tmp_path,
        checks=["tests/test_unit.py", "checks/verify_plain.py"],
    )
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        receipt = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert receipt["status"] == "passed"
    by_path = {e["path"]: e for e in receipt["checks"]}
    assert by_path["tests/test_unit.py"]["runner"] == "unittest"
    assert by_path["tests/test_unit.py"]["passed_count"] == 2
    assert by_path["tests/test_unit.py"]["failed_count"] == 0
    assert by_path["tests/test_unit.py"]["argv"][-1] == "tests/test_unit.py"
    assert by_path["checks/verify_plain.py"]["runner"] == "python"
    assert by_path["checks/verify_plain.py"]["passed_count"] is None
    assert by_path["checks/verify_plain.py"]["argv"] == [
        by_path["checks/verify_plain.py"]["argv"][0],
        "checks/verify_plain.py",
    ]


def test_explicit_runners_and_unavailable_pytest(tmp_path: Path) -> None:
    _write(
        tmp_path / "tests" / "test_u.py",
        "import unittest\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_pass(self):\n"
        "        self.assertTrue(True)\n"
        "    def test_fail(self):\n"
        "        self.assertEqual(1, 2)\n"
        "    def test_err(self):\n"
        "        raise RuntimeError('boom')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_u.py"])

    # Explicit unittest captures failure + error counts
    rec_u = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec_u["status"] == "failed"
    e_u = rec_u["checks"][0]
    assert e_u["runner"] == "unittest"
    assert e_u["status"] == "failed"
    assert e_u["exit_code"] != 0
    assert e_u["passed_count"] == 1
    assert e_u["failed_count"] == 2
    assert e_u["skipped_count"] == 0

    # Explicit pytest when pytest unavailable records error without crashing
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        rec_p = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec_p["status"] == "error"
    assert rec_p["checks"][0]["status"] == "error"
    assert rec_p["checks"][0]["failure_reason"] == "pytest_unavailable"
    assert rec_p["checks"][0]["exit_code"] is None

    # Explicit python runs test_u.py as a plain script (passes because no unittest.main())
    rec_py = ccr.run_claim_checks(c1, ledger, root, runner="python")
    assert rec_py["status"] == "passed"
    assert rec_py["checks"][0]["runner"] == "python"


def test_rscript_dispatch_and_unavailable_fallback(tmp_path: Path) -> None:
    _write(tmp_path / "checks" / "verify.R", "# R check pass\n")
    _write(tmp_path / "checks" / "fail_check.r", "# R check fail\n")
    shim = _make_executable_shim(
        tmp_path / "bin" / "fake_rscript",
        "import sys\n"
        "assert sys.argv[1] == '--vanilla', sys.argv\n"
        "if sys.argv[2].endswith('fail_check.r'):\n"
        "    sys.stderr.write('R assertion failed\\n')\n"
        "    raise SystemExit(2)\n"
        "print('R check ok')\n",
    )

    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/verify.R"])
    rec_ok = ccr.run_claim_checks(c1, ledger, root, rscript_exe=str(shim), runner="auto")
    assert rec_ok["status"] == "passed"
    assert rec_ok["checks"][0]["runner"] == "rscript"
    assert rec_ok["checks"][0]["argv"] == ["fake_rscript", "--vanilla", "checks/verify.R"]
    assert "R check ok" in rec_ok["checks"][0]["stdout_tail"]

    root2, ledger2, c1_fail = _basic_repo(tmp_path / "r2", checks=["checks/fail_check.r"])
    _write(tmp_path / "r2" / "checks" / "fail_check.r", "# fail\n")
    rec_fail = ccr.run_claim_checks(c1_fail, ledger2, root2, rscript_exe=str(shim), runner="rscript")
    assert rec_fail["status"] == "failed"
    assert rec_fail["checks"][0]["exit_code"] == 2
    assert "R assertion failed" in rec_fail["checks"][0]["stderr_tail"]

    # When Rscript is missing on PATH and rscript_exe is None -> error, no crash
    with patch.object(shutil, "which", return_value=None):
        rec_missing = ccr.run_claim_checks(c1, ledger, root, rscript_exe=None, runner="auto")
    assert rec_missing["status"] == "error"
    assert rec_missing["checks"][0]["status"] == "error"
    assert rec_missing["checks"][0]["failure_reason"] == "rscript_unavailable"
    assert rec_missing["checks"][0]["sha256"].startswith("sha256:")


def test_incompatible_runner_and_unsupported_extension_fail_closed(tmp_path: Path) -> None:
    sentinel = tmp_path / "should_not_run"
    _write(
        tmp_path / "checks" / "ok.py",
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('ran')\n",
    )
    _write(tmp_path / "checks" / "script.sh", "#!/bin/sh\nexit 0\n")
    _write(tmp_path / "checks" / "verify.R", "stopifnot(TRUE)\n")

    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/ok.py", "checks/script.sh"])
    rec_incompat = ccr.run_claim_checks(c1, ledger, root, runner="rscript")
    assert rec_incompat["status"] == "error"
    assert not sentinel.exists()
    by_p = {e["path"]: e for e in rec_incompat["checks"]}
    assert by_p["checks/ok.py"]["failure_reason"].startswith("incompatible_runner:")
    assert by_p["checks/script.sh"]["failure_reason"].startswith("unsupported_extension:")

    root_r, ledger_r, c_r = _basic_repo(tmp_path / "r_incompat", checks=["checks/verify.R"])
    _write(tmp_path / "r_incompat" / "checks" / "verify.R", "stopifnot(TRUE)\n")
    rec_py_on_r = ccr.run_claim_checks(c_r, ledger_r, root_r, runner="python")
    assert rec_py_on_r["status"] == "error"
    assert rec_py_on_r["checks"][0]["failure_reason"].startswith("incompatible_runner:")


def test_multi_check_runs_all_checks_even_when_first_fails(tmp_path: Path) -> None:
    _write(tmp_path / "checks" / "a_fail.py", "raise SystemExit(3)\n")
    _write(tmp_path / "checks" / "b_pass.py", "print('b ran')\n")
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/b_pass.py", "checks/a_fail.py"])
    receipt = ccr.run_claim_checks(c1, ledger, root)
    assert receipt["status"] == "failed"
    assert [e["path"] for e in receipt["checks"]] == ["checks/a_fail.py", "checks/b_pass.py"]
    assert receipt["checks"][0]["status"] == "failed"
    assert receipt["checks"][0]["exit_code"] == 3
    assert receipt["checks"][1]["status"] == "passed"
    assert receipt["checks"][1]["exit_code"] == 0


# ---------------------------------------------------------------------------
# 4. Soundness guard: 0-collected, all-skipped, all-xfailed cannot pass!
# ---------------------------------------------------------------------------


def test_pytest_empty_all_skipped_and_all_xfailed_fail_soundness_guard(tmp_path: Path) -> None:
    _write(tmp_path / "tests" / "test_empty.py", "X = 1\n")
    _write(
        tmp_path / "tests" / "test_all_skip.py",
        "import pytest\n\n"
        "@pytest.mark.skip(reason='not ready')\n"
        "def test_a(): assert True\n\n"
        "@pytest.mark.skip(reason='still not ready')\n"
        "def test_b(): assert True\n",
    )
    _write(
        tmp_path / "tests" / "test_all_xfail.py",
        "import pytest\n\n"
        "@pytest.mark.xfail(reason='known broken')\n"
        "def test_x(): assert False\n",
    )
    _write(
        tmp_path / "tests" / "test_partial_skip.py",
        "import pytest\n\n"
        "def test_real(): assert True\n\n"
        "@pytest.mark.skip(reason='optional')\n"
        "def test_opt(): pass\n",
    )

    for rel, expected_reason, expected_status in [
        ("tests/test_empty.py", "no_tests_collected", "failed"),
        ("tests/test_all_skip.py", "zero_tests_passed", "failed"),
        ("tests/test_all_xfail.py", "zero_tests_passed", "failed"),
        ("tests/test_partial_skip.py", None, "passed"),
    ]:
        root, ledger, c1 = _basic_repo(tmp_path, checks=[rel])
        receipt = ccr.run_claim_checks(c1, ledger, root)
        assert receipt["status"] == expected_status, f"{rel}: {receipt}"
        entry = receipt["checks"][0]
        assert entry["status"] == expected_status
        assert entry["failure_reason"] == expected_reason
        if rel == "tests/test_all_skip.py":
            assert entry["exit_code"] == 0
            assert entry["passed_count"] == 0
            assert entry["skipped_count"] == 2
        elif rel == "tests/test_partial_skip.py":
            assert entry["passed_count"] == 1
            assert entry["skipped_count"] == 1


def test_unittest_empty_and_all_skipped_fail_soundness_guard(tmp_path: Path) -> None:
    _write(
        tmp_path / "tests" / "test_u_empty.py",
        "import unittest\nclass Empty(unittest.TestCase):\n    pass\n",
    )
    _write(
        tmp_path / "tests" / "test_u_skip.py",
        "import unittest\nclass AllSkip(unittest.TestCase):\n"
        "    @unittest.skip('later')\n    def test_a(self): pass\n"
        "    @unittest.skip('later')\n    def test_b(self): pass\n",
    )

    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_u_empty.py"])
    rec_empty = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec_empty["status"] == "failed"
    assert rec_empty["checks"][0]["status"] == "failed"
    assert rec_empty["checks"][0]["passed_count"] == 0

    root2, ledger2, c1_skip = _basic_repo(tmp_path, checks=["tests/test_u_skip.py"])
    rec_skip = ccr.run_claim_checks(c1_skip, ledger2, root2, runner="unittest")
    assert rec_skip["status"] == "failed"
    assert rec_skip["checks"][0]["status"] == "failed"
    assert rec_skip["checks"][0]["exit_code"] == 0
    assert rec_skip["checks"][0]["passed_count"] == 0
    assert rec_skip["checks"][0]["skipped_count"] == 2
    assert rec_skip["checks"][0]["failure_reason"] == "zero_tests_passed"

    # Also verify Python 3.10/3.11 unittest exit-0 "Ran 0 tests ... OK" output parsing directly
    assert ccr._parse_unittest_counts("", "Ran 0 tests in 0.000s\n\nOK\n") == (0, 0, 0)


# ---------------------------------------------------------------------------
# 5. Output hashing, binary bytes, tail truncation, and timeouts
# ---------------------------------------------------------------------------


def test_output_hashing_truncation_and_invalid_utf8(tmp_path: Path) -> None:
    _write(
        tmp_path / "checks" / "noisy.py",
        "import sys\n"
        "sys.stdout.buffer.write(b'A' * 3500 + b'\\xff\\xfeTAIL_MARK')\n"
        "sys.stderr.buffer.write(b'B' * 3500 + b'ERR_TAIL')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/noisy.py"])
    receipt = ccr.run_claim_checks(c1, ledger, root)
    assert receipt["status"] == "passed"
    entry = receipt["checks"][0]

    expected_out = b"A" * 3500 + b"\xff\xfeTAIL_MARK"
    expected_err = b"B" * 3500 + b"ERR_TAIL"
    assert entry["stdout_sha256"] == "sha256:" + hashlib.sha256(expected_out).hexdigest()
    assert entry["stderr_sha256"] == "sha256:" + hashlib.sha256(expected_err).hexdigest()
    assert len(entry["stdout_tail"]) <= ccr.MAX_OUTPUT_TAIL_CHARS
    assert len(entry["stderr_tail"]) <= ccr.MAX_OUTPUT_TAIL_CHARS
    assert entry["stdout_tail"].endswith("TAIL_MARK")
    assert "\ufffd" in entry["stdout_tail"]
    assert entry["stderr_tail"].endswith("ERR_TAIL")


def test_timeout_records_status_and_partial_output(tmp_path: Path) -> None:
    _write(
        tmp_path / "checks" / "slow.py",
        "import sys, time\n"
        "print('starting slow check', flush=True)\n"
        "time.sleep(10)\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/slow.py"])
    receipt = ccr.run_claim_checks(c1, ledger, root, timeout_s=0.35)
    assert receipt["status"] == "failed"
    entry = receipt["checks"][0]
    assert entry["status"] == "timeout"
    assert entry["exit_code"] is None
    assert entry["stdout_sha256"].startswith("sha256:")
    assert entry["stderr_sha256"].startswith("sha256:")
    assert "timeout_after_" in (entry["failure_reason"] or "")


# ---------------------------------------------------------------------------
# 6. Anti-mutation proof
# ---------------------------------------------------------------------------


def test_mutating_tracked_artifacts_marks_receipt_mutated(tmp_path: Path) -> None:
    # Table mutation
    _write(
        tmp_path / "checks" / "mut_table.py",
        "from pathlib import Path\n"
        "p = Path('analysis/demo/out_cov.csv')\n"
        "p.write_text(p.read_text() + 'BRCA1,1\\n', encoding='utf-8')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/mut_table.py"])
    rec = ccr.run_claim_checks(c1, ledger, root)
    assert rec["status"] == "mutated"
    assert rec["mutated_artifacts"] == ["analysis/demo/out_cov.csv"]
    assert rec["evidence_hash"] != rec["evidence_hash_after"]

    # Immediate evaluation on post-mutation workspace MUST block in BOTH modes!
    ev_after, chk_hashes = _eval_claim(ledger, root, "C1")
    assert ev_after == rec["evidence_hash_after"]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(
            c1, rec, current_evidence_hash=ev_after, check_hashes=chk_hashes, mode=mode
        )
        assert res["status"] == "mutated", f"mode={mode}: {res}"
        assert any(r.startswith("check_mutated_artifacts:C1") for r in res["blocking_reasons"])


def test_mutating_report_outside_section_script_check_asset_or_upstream(tmp_path: Path) -> None:
    # 1. Report mutated OUTSIDE C1's prose section (evidence_hash_after == evidence_hash,
    #    yet tracked full report hash changed -> still caught!)
    r1 = tmp_path / "r1"
    root, ledger, c1 = _basic_repo(r1, checks=["checks/mut_rep.py"])
    _write(
        r1 / "checks" / "mut_rep.py",
        "from pathlib import Path\n"
        "p = Path('analysis/demo/REPORT.md')\n"
        "p.write_text(p.read_text().replace('Unrelated intro paragraph.', 'Altered intro.'), encoding='utf-8')\n",
    )
    rec1 = ccr.run_claim_checks(c1, ledger, root)
    assert rec1["status"] == "mutated"
    assert rec1["mutated_artifacts"] == ["analysis/demo/REPORT.md"]
    assert rec1["evidence_hash"] == rec1["evidence_hash_after"]

    # 2. Data asset mutated
    r2 = tmp_path / "r2"
    root2, ledger2, c2_a = _basic_repo(r2, checks=["checks/mut_asset.py"])
    _write(
        r2 / "checks" / "mut_asset.py",
        "from pathlib import Path\n"
        "Path('data/processed/cohort.csv').write_text('sample,mut\\nS1,999\\n', encoding='utf-8')\n",
    )
    rec2 = ccr.run_claim_checks(c2_a, ledger2, root2)
    assert rec2["status"] == "mutated"
    assert rec2["mutated_artifacts"] == ["data/processed/cohort.csv"]

    # 3. Self-mutating check script
    r3 = tmp_path / "r3"
    root3, ledger3, c3 = _basic_repo(r3, checks=["checks/self_mut.py"])
    _write(
        r3 / "checks" / "self_mut.py",
        "from pathlib import Path\n"
        "p = Path('checks/self_mut.py')\n"
        "p.write_text(p.read_text() + '# touched\\n', encoding='utf-8')\n",
    )
    rec3 = ccr.run_claim_checks(c3, ledger3, root3)
    assert rec3["status"] == "mutated"
    assert rec3["mutated_artifacts"] == ["checks/self_mut.py"]
    ev3, ch3 = _eval_claim(ledger3, root3, "C1")
    res3 = ccr.evaluate_check_receipt(c3, rec3, current_evidence_hash=ev3, check_hashes=ch3, mode="advisory")
    assert res3["status"] == "mutated"
    assert res3["blocking_reasons"]

    # 4. Replacing tracked file with symlink pointing to identical bytes
    r4 = tmp_path / "r4"
    root4, ledger4, c4 = _basic_repo(r4, checks=["checks/sym_swap.py"])
    _write(r4 / "external_copy.csv", (r4 / "analysis" / "demo" / "out_cov.csv").read_text(encoding="utf-8"))
    _write(
        r4 / "checks" / "sym_swap.py",
        "import os\nfrom pathlib import Path\n"
        "p = Path('analysis/demo/out_cov.csv')\n"
        "p.unlink()\n"
        "os.symlink(Path('external_copy.csv').resolve(), p)\n",
    )
    rec4 = ccr.run_claim_checks(c4, ledger4, root4)
    assert rec4["status"] == "mutated"
    assert rec4["mutated_artifacts"] == ["analysis/demo/out_cov.csv"]

    # 5. Deleting a tracked script
    r5 = tmp_path / "r5"
    root5, ledger5, c5 = _basic_repo(r5, checks=["checks/del_script.py"])
    _write(
        r5 / "checks" / "del_script.py",
        "from pathlib import Path\nPath('analysis/demo/01_cov.py').unlink()\n",
    )
    rec5 = ccr.run_claim_checks(c5, ledger5, root5)
    assert rec5["status"] == "mutated"
    assert rec5["mutated_artifacts"] == ["analysis/demo/01_cov.py"]

    # 6. Creating a previously missing tracked table
    r6 = tmp_path / "r6"
    root6, ledger6, c6 = _basic_repo(r6, checks=["checks/create_tbl.py"])
    c6.tables.append("analysis/demo/late_table.csv")
    _write(
        r6 / "checks" / "create_tbl.py",
        "from pathlib import Path\nPath('analysis/demo/late_table.csv').write_text('a\\n1\\n', encoding='utf-8')\n",
    )
    rec6 = ccr.run_claim_checks(c6, ledger6, root6)
    assert rec6["status"] == "mutated"
    assert rec6["mutated_artifacts"] == ["analysis/demo/late_table.csv"]

    # 7. Mutating an UPSTREAM claim's artifact changes downstream evidence_hash_after
    #    AND is tracked directly in mutated_artifacts via transitive artifact tracking.
    r7 = tmp_path / "r7"
    root7, ledger7, _ = _basic_repo(r7, checks=[])
    c2_down = ledger7.get_claim("C2")
    c2_down.checks = ["checks/mut_upstream.py"]
    _write(
        r7 / "checks" / "mut_upstream.py",
        "from pathlib import Path\nPath('analysis/demo/01_cov.py').write_text('VAL = 999\\n', encoding='utf-8')\n",
    )
    rec7 = ccr.run_claim_checks(c2_down, ledger7, root7)
    assert rec7["status"] == "mutated"
    assert "analysis/demo/01_cov.py" in rec7["mutated_artifacts"]
    assert rec7["evidence_hash"] != rec7["evidence_hash_after"]


def test_untracked_scratch_write_does_not_trigger_mutation(tmp_path: Path) -> None:
    _write(
        tmp_path / "checks" / "scratch_ok.py",
        "from pathlib import Path\nPath('scratch_untracked.tmp').write_text('ok', encoding='utf-8')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/scratch_ok.py"])
    rec = ccr.run_claim_checks(c1, ledger, root)
    assert rec["status"] == "passed"
    assert rec["mutated_artifacts"] == []


# ---------------------------------------------------------------------------
# 7. Path containment & filesystem safety (symlink, traversal, NUL, FIFO, missing)
# ---------------------------------------------------------------------------


def test_traversal_absolute_and_nul_check_paths_raise_without_executing(tmp_path: Path) -> None:
    outside = _write(
        tmp_path / "outside.py",
        f"from pathlib import Path\nPath({str(tmp_path / 'pwned')!r}).write_text('pwned')\n",
    )
    repo = tmp_path / "repo"

    for bad_path in ("../outside.py", str(outside), "checks/bad\x00.py"):
        root, ledger, c1 = _basic_repo(repo, checks=[bad_path])
        with pytest.raises(cl.ClaimLedgerError):
            ccr.run_claim_checks(c1, ledger, root)
        assert not (tmp_path / "pwned").exists()


def test_symlink_fifo_dir_and_missing_check_paths_error_without_executing(tmp_path: Path) -> None:
    pwned = tmp_path / "pwned"
    outside = _write(
        tmp_path / "outside_check.py",
        f"from pathlib import Path\nPath({str(pwned)!r}).write_text('pwned')\n",
    )
    repo = tmp_path / "repo"
    root, _, _ = _basic_repo(repo, checks=[])

    # 1. Symlink file
    sym_file = repo / "checks" / "link_check.py"
    sym_file.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, sym_file)

    # 2. Symlink parent dir
    ext_dir = tmp_path / "ext_dir"
    _write(
        ext_dir / "test_x.py",
        f"from pathlib import Path\ndef test_p(): Path({str(pwned)!r}).write_text('pwned')\n",
    )
    os.symlink(ext_dir, repo / "link_dir")

    # 3. FIFO special file
    fifo_path = repo / "checks" / "pipe_check.py"
    os.mkfifo(fifo_path)

    # 4. Directory at check path
    (repo / "checks" / "dir_check.py").mkdir(parents=True, exist_ok=True)

    checks = [
        "checks/link_check.py",
        "link_dir/test_x.py",
        "checks/pipe_check.py",
        "checks/dir_check.py",
        "checks/missing_check.py",
    ]
    _, ledger, c1 = _basic_repo(repo, checks=checks)
    rec = ccr.run_claim_checks(c1, ledger, root)
    assert not pwned.exists()
    assert rec["status"] == "error"
    assert len(rec["checks"]) == len(checks)
    for entry in rec["checks"]:
        assert entry["status"] == "error"
        assert entry["sha256"] is None
        assert entry["exit_code"] is None
        assert entry["failure_reason"]


# ---------------------------------------------------------------------------
# 8. Pure receipt evaluator: modes, staleness, mutations, failures, forgeries
# ---------------------------------------------------------------------------


def _valid_passing_receipt(
    claim_id: str,
    evidence_hash: str,
    check_hashes: dict[str, str],
) -> dict[str, object]:
    return {
        "schema_version": ccr.CHECK_RECEIPT_SCHEMA,
        "claim_id": claim_id,
        "evidence_hash": evidence_hash,
        "evidence_hash_after": evidence_hash,
        "status": "passed",
        "ran_at": "2026-01-01T00:00:00Z",
        "duration_ms": 12,
        "runner_requested": "auto",
        "checks": [
            {
                "path": p,
                "sha256": h,
                "runner": "pytest",
                "argv": ["python3", "-m", "pytest", p],
                "status": "passed",
                "exit_code": 0,
                "duration_ms": 10,
                "stdout_sha256": "sha256:" + "1" * 64,
                "stderr_sha256": "sha256:" + "2" * 64,
                "stdout_tail": "1 passed in 0.01s\n",
                "stderr_tail": "",
                "passed_count": 1,
                "failed_count": 0,
                "skipped_count": 0,
                "failure_reason": None,
            }
            for p, h in sorted(check_hashes.items())
        ],
        "mutated_artifacts": [],
    }


def test_evaluate_check_receipt_mode_validation_and_not_applicable() -> None:
    c_empty = cl.Claim(id="C0", title="No checks")
    with pytest.raises(cl.ClaimLedgerError, match="Invalid check receipt mode"):
        ccr.evaluate_check_receipt(
            c_empty, None, current_evidence_hash="sha256:" + "a" * 64, check_hashes={}, mode="strict"
        )
    with pytest.raises(cl.ClaimLedgerError, match="check_hashes"):
        ccr.evaluate_check_receipt(
            c_empty, None, current_evidence_hash="sha256:" + "a" * 64, check_hashes=[]  # type: ignore[arg-type]
        )
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(
            c_empty, None, current_evidence_hash="sha256:" + "a" * 64, check_hashes={}, mode=mode
        )
        assert res == {
            "claim_id": "C0",
            "mode": mode,
            "status": "not_applicable",
            "blocking_reasons": [],
            "advisory_warnings": [],
            "receipt_summary": None,
        }


def test_evaluate_check_receipt_missing_advisory_vs_required() -> None:
    claim = cl.Claim(id="C1", title="Has check", checks=["tests/test_c1.py"])
    eh = "sha256:" + "a" * 64
    ch = {"tests/test_c1.py": "sha256:" + "b" * 64}

    res_adv = ccr.evaluate_check_receipt(claim, None, current_evidence_hash=eh, check_hashes=ch, mode="advisory")
    assert res_adv["status"] == "missing"
    assert res_adv["blocking_reasons"] == []
    assert len(res_adv["advisory_warnings"]) == 1
    assert res_adv["advisory_warnings"][0]["kind"] == "check_receipt_missing"
    assert res_adv["receipt_summary"] is None

    res_req = ccr.evaluate_check_receipt(claim, None, current_evidence_hash=eh, check_hashes=ch, mode="required")
    assert res_req["status"] == "missing"
    assert res_req["advisory_warnings"] == []
    assert res_req["blocking_reasons"] == [
        "check_receipt_missing:C1 (run claim_ledger.py run-checks --claim C1 --write)"
    ]


def test_evaluate_check_receipt_passed_and_stale_transitions(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path)
    rec = ccr.run_claim_checks(c1, ledger, root)
    # Round-trip through JSON + validate_receipt_map
    round_tripped = ccr.validate_receipt_map(json.loads(json.dumps({"C1": rec})))["C1"]
    eh, ch = _eval_claim(ledger, root, "C1")

    # Pure evaluator must not invoke subprocess
    with patch.object(subprocess, "run", side_effect=AssertionError("must not shell out")):
        for mode in ccr.CHECK_RECEIPT_MODES:
            res = ccr.evaluate_check_receipt(
                c1, round_tripped, current_evidence_hash=eh, check_hashes=ch, mode=mode
            )
            assert res["status"] == "passed"
            assert res["blocking_reasons"] == []
            assert res["advisory_warnings"] == []
            assert res["receipt_summary"]["passed_checks"] == 1
            assert res["receipt_summary"]["failed_checks"] == 0

    # 1. Edit script -> evidence_hash drifts -> stale
    _write(root / "analysis" / "demo" / "01_cov.py", "VAL = 25\n")
    eh_script, ch_script = _eval_claim(ledger, root, "C1")
    assert eh_script != eh
    res_adv = ccr.evaluate_check_receipt(
        c1, round_tripped, current_evidence_hash=eh_script, check_hashes=ch_script, mode="advisory"
    )
    assert res_adv["status"] == "stale"
    assert res_adv["blocking_reasons"] == []
    assert res_adv["advisory_warnings"][0]["kind"] == "check_receipt_stale"

    res_req = ccr.evaluate_check_receipt(
        c1, round_tripped, current_evidence_hash=eh_script, check_hashes=ch_script, mode="required"
    )
    assert res_req["status"] == "stale"
    assert res_req["blocking_reasons"][0].startswith("check_receipt_stale:C1")

    # 2. Edit table -> stale
    _write(root / "analysis" / "demo" / "01_cov.py", "VAL = 24\n")
    _write(root / "analysis" / "demo" / "out_cov.csv", "gene,covered\nTP53,0\n")
    eh_tbl, ch_tbl = _eval_claim(ledger, root, "C1")
    res_tbl = ccr.evaluate_check_receipt(
        c1, round_tripped, current_evidence_hash=eh_tbl, check_hashes=ch_tbl, mode="required"
    )
    assert res_tbl["status"] == "stale"

    # 3. Edit check file -> stale (even if evidence_hash were artificially held constant!)
    _write(root / "analysis" / "demo" / "out_cov.csv", "gene,covered\nTP53,1\n")
    _write(
        root / "analysis" / "demo" / "tests" / "test_c1.py",
        "def test_changed():\n    assert True\n",
    )
    _, ch_edited = _eval_claim(ledger, root, "C1")
    res_chk = ccr.evaluate_check_receipt(
        c1, round_tripped, current_evidence_hash=eh, check_hashes=ch_edited, mode="required"
    )
    assert res_chk["status"] == "stale"


def test_evaluate_check_receipt_failure_and_mutation_block_in_both_modes() -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_c1.py"])
    eh1 = "sha256:" + "a" * 64
    eh2 = "sha256:" + "b" * 64
    eh3 = "sha256:" + "c" * 64
    chk_h = "sha256:" + "d" * 64
    ch = {"tests/test_c1.py": chk_h}

    # Failing receipt on current snapshot blocks in BOTH modes
    failed_rec = _valid_passing_receipt("C1", eh1, ch)
    failed_rec["status"] = "failed"
    failed_rec["checks"][0]["status"] = "failed"  # type: ignore[index]
    failed_rec["checks"][0]["exit_code"] = 1  # type: ignore[index]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, failed_rec, current_evidence_hash=eh1, check_hashes=ch, mode=mode)
        assert res["status"] == "failed"
        assert res["advisory_warnings"] == []
        assert res["blocking_reasons"][0].startswith("check_failed:C1")

    # Once user fixes code (current_evidence_hash becomes eh2), old failed receipt becomes stale
    res_fixed_adv = ccr.evaluate_check_receipt(claim, failed_rec, current_evidence_hash=eh2, check_hashes=ch, mode="advisory")
    assert res_fixed_adv["status"] == "stale"
    assert res_fixed_adv["blocking_reasons"] == []

    # Mutated receipt (eh1 -> eh2) blocks on BOTH eh1 and eh2 in BOTH modes, and becomes stale on eh3
    mut_rec = _valid_passing_receipt("C1", eh1, ch)
    mut_rec["status"] = "mutated"
    mut_rec["evidence_hash_after"] = eh2
    mut_rec["mutated_artifacts"] = ["analysis/demo/out_cov.csv"]
    for cur_eh in (eh1, eh2):
        for mode in ccr.CHECK_RECEIPT_MODES:
            res = ccr.evaluate_check_receipt(claim, mut_rec, current_evidence_hash=cur_eh, check_hashes=ch, mode=mode)
            assert res["status"] == "mutated"
            assert res["blocking_reasons"][0].startswith("check_mutated_artifacts:C1")
    res_mut_stale = ccr.evaluate_check_receipt(claim, mut_rec, current_evidence_hash=eh3, check_hashes=ch, mode="advisory")
    assert res_mut_stale["status"] == "stale"
    assert res_mut_stale["blocking_reasons"] == []


def test_evaluate_check_receipt_rejects_adversarial_forgeries() -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_a.py", "tests/test_b.py"])
    eh = "sha256:" + "a" * 64
    eh_other = "sha256:" + "e" * 64
    ch = {
        "tests/test_a.py": "sha256:" + "1" * 64,
        "tests/test_b.py": "sha256:" + "2" * 64,
    }
    base = _valid_passing_receipt("C1", eh, ch)

    # Structural forgeries -> "invalid" (blocks in required, warns in advisory)
    invalid_cases: list[tuple[str, object]] = [
        ("non_dict", ["passed"]),
        ("bad_schema", {**copy.deepcopy(base), "schema_version": "mycelium-check-receipt/9.9"}),
        ("wrong_claim_id", {**copy.deepcopy(base), "claim_id": "C2"}),
        ("uppercase_hash", {**copy.deepcopy(base), "evidence_hash": "sha256:" + "A" * 64}),
        ("newline_hash", {**copy.deepcopy(base), "evidence_hash": eh + "\n"}),
        ("bad_after_hash", {**copy.deepcopy(base), "evidence_hash_after": "not-a-hash"}),
        ("bad_status", {**copy.deepcopy(base), "status": "ok"}),
        ("bad_mutated_type", {**copy.deepcopy(base), "mutated_artifacts": [123]}),
        ("empty_checks", {**copy.deepcopy(base), "checks": []}),
    ]

    # Duplicate check path
    dup = copy.deepcopy(base)
    dup["checks"] = [dup["checks"][0], copy.deepcopy(dup["checks"][0])]  # type: ignore[index]
    invalid_cases.append(("duplicate_check_path", dup))

    # Bool exit_code (False == 0 in Python!)
    bool_ec = copy.deepcopy(base)
    bool_ec["checks"][0]["exit_code"] = False  # type: ignore[index]
    invalid_cases.append(("bool_false_exit_code", bool_ec))

    # Float exit_code
    float_ec = copy.deepcopy(base)
    float_ec["checks"][0]["exit_code"] = 0.0  # type: ignore[index]
    invalid_cases.append(("float_exit_code", float_ec))

    # Passed entry with sha256=None (even if check_hashes has None)
    null_sha = copy.deepcopy(base)
    null_sha["checks"][0]["sha256"] = None  # type: ignore[index]
    invalid_cases.append(("passed_with_null_sha256", null_sha))

    # Negative / bool passed_count
    bad_cnt = copy.deepcopy(base)
    bad_cnt["checks"][0]["passed_count"] = True  # type: ignore[index]
    invalid_cases.append(("bool_passed_count", bad_cnt))

    # Forged passed receipt with pytest passed_count=0 violates passing counts invariant -> invalid!
    forged_zero = copy.deepcopy(base)
    forged_zero["checks"][0]["passed_count"] = 0  # type: ignore[index]
    forged_zero["checks"][0]["skipped_count"] = 3  # type: ignore[index]
    invalid_cases.append(("passed_pytest_zero_passed_count", forged_zero))

    for label, forged in invalid_cases:
        res_req = ccr.evaluate_check_receipt(claim, forged, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res_req["status"] == "invalid", f"{label}: {res_req}"
        assert res_req["blocking_reasons"][0].startswith("check_receipt_invalid:C1")

        res_adv = ccr.evaluate_check_receipt(claim, forged, current_evidence_hash=eh, check_hashes=ch, mode="advisory")
        assert res_adv["status"] == "invalid", f"{label}: {res_adv}"
        assert res_adv["blocking_reasons"] == []
        assert res_adv["advisory_warnings"][0]["kind"] == "check_receipt_invalid"

    # Partial receipt (only 1 of 2 checks present) -> stale
    partial = copy.deepcopy(base)
    partial["checks"] = [partial["checks"][0]]  # type: ignore[index]
    res_part = ccr.evaluate_check_receipt(claim, partial, current_evidence_hash=eh, check_hashes=ch, mode="required")
    assert res_part["status"] == "stale"
    assert "tests/test_b.py" in res_part["blocking_reasons"][0]

    # Contradictory passed status with nonzero exit_code -> failed (BLOCKS BOTH modes!)
    bad_rc = copy.deepcopy(base)
    bad_rc["checks"][1]["exit_code"] = 1  # type: ignore[index]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, bad_rc, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "failed"
        assert res["blocking_reasons"][0].startswith("check_failed:C1")

    # Failed zero-test receipt (even if top-level status was forged to "passed") -> failed (BLOCKS BOTH modes!)
    failed_zero = copy.deepcopy(base)
    failed_zero["checks"][0]["status"] = "failed"  # type: ignore[index]
    failed_zero["checks"][0]["passed_count"] = 0  # type: ignore[index]
    failed_zero["checks"][0]["skipped_count"] = 3  # type: ignore[index]
    failed_zero["checks"][0]["failure_reason"] = "zero_tests_passed"  # type: ignore[index]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, failed_zero, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "failed"
        assert "zero_tests_passed" in res["blocking_reasons"][0]

    # Forged passed receipt hiding evidence_hash_after drift -> mutated (BLOCKS BOTH modes!)
    forged_drift = copy.deepcopy(base)
    forged_drift["evidence_hash_after"] = eh_other
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, forged_drift, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "mutated"
        assert res["blocking_reasons"][0].startswith("check_mutated_artifacts:C1")

    # Forged passed receipt hiding mutated_artifacts -> mutated (BLOCKS BOTH modes!)
    forged_mut = copy.deepcopy(base)
    forged_mut["mutated_artifacts"] = ["analysis/demo/out.csv"]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, forged_mut, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "mutated"
        assert res["blocking_reasons"][0].startswith("check_mutated_artifacts:C1")


def test_pytest_addopts_quiet_still_catches_all_skipped_and_accepts_passing(tmp_path: Path) -> None:
    # A repo with `addopts = "-q"` combines with our `-q` into `-qq` (suppressing the summary line).
    _write(
        tmp_path / "pyproject.toml",
        '[tool.pytest.ini_options]\naddopts = "-q"\n',
    )
    _write(
        tmp_path / "tests" / "test_q_skip.py",
        "import pytest\n@pytest.mark.skip(reason='skip')\ndef test_s(): pass\n",
    )
    _write(
        tmp_path / "tests" / "test_q_pass.py",
        "def test_ok(): assert 1 == 1\n",
    )

    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_q_skip.py"])
    rec_skip = ccr.run_claim_checks(c1, ledger, root)
    assert rec_skip["status"] == "failed"
    assert rec_skip["checks"][0]["failure_reason"] == "zero_tests_passed"
    assert rec_skip["checks"][0]["passed_count"] == 0
    assert rec_skip["checks"][0]["skipped_count"] == 1

    root2, ledger2, c2 = _basic_repo(tmp_path, checks=["tests/test_q_pass.py"])
    rec_pass = ccr.run_claim_checks(c2, ledger2, root2)
    assert rec_pass["status"] == "passed"
    assert rec_pass["checks"][0]["passed_count"] == 1


def test_mutate_then_fail_still_reports_mutated(tmp_path: Path) -> None:
    _write(
        tmp_path / "checks" / "mut_and_fail.py",
        "from pathlib import Path\n"
        "Path('analysis/demo/out_cov.csv').write_text('corrupted\\n', encoding='utf-8')\n"
        "raise SystemExit(1)\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/mut_and_fail.py"])
    rec = ccr.run_claim_checks(c1, ledger, root)
    assert rec["status"] == "mutated"
    assert rec["mutated_artifacts"] == ["analysis/demo/out_cov.csv"]
    assert rec["checks"][0]["status"] == "failed"


def test_venv_symlink_python_preserved_and_bad_symlinks_rejected(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/ok.py"])
    _write(tmp_path / "checks" / "ok.py", "assert True\n")

    # Valid symlink launcher (like .venv/bin/python) is accepted and preserves symlink basename
    venv_link = tmp_path / "venv_bin" / "my_venv_python"
    venv_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(sys.executable, venv_link)
    rec = ccr.run_claim_checks(c1, ledger, root, python_exe=str(venv_link))
    assert rec["status"] == "passed"
    assert rec["checks"][0]["argv"][0] == "my_venv_python"

    # Broken symlink rejected
    broken = tmp_path / "venv_bin" / "broken_py"
    os.symlink(tmp_path / "does_not_exist", broken)
    with pytest.raises(cl.ClaimLedgerError, match="python_exe"):
        ccr.run_claim_checks(c1, ledger, root, python_exe=str(broken))

    # Symlink to directory rejected
    dir_link = tmp_path / "venv_bin" / "dir_py"
    os.symlink(tmp_path, dir_link)
    with pytest.raises(cl.ClaimLedgerError, match="python_exe"):
        ccr.run_claim_checks(c1, ledger, root, python_exe=str(dir_link))


def test_minimal_claim_with_only_checks_and_missing_check_lifecycle(tmp_path: Path) -> None:
    # Claim with no report, no scripts, no tables, no data_assets, only a missing check
    c = cl.Claim(id="C_MIN", title="Minimal claim", checks=["checks/not_yet.py"])
    ledger = cl.ClaimLedger(analysis="min", claims=[c])

    rec_err = ccr.run_claim_checks(c, ledger, tmp_path)
    assert rec_err["status"] == "error"
    assert rec_err["checks"][0]["status"] == "error"
    assert rec_err["checks"][0]["sha256"] is None

    # Evaluating error receipt while file is still missing -> blocks as "failed" in BOTH modes
    eh1, ch1 = _eval_claim(ledger, tmp_path, "C_MIN")
    assert ch1 == {"checks/not_yet.py": None}
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(c, rec_err, current_evidence_hash=eh1, check_hashes=ch1, mode=mode)
        assert res["status"] == "failed"
        assert res["blocking_reasons"][0].startswith("check_failed:C_MIN")

    # Once user creates the check file, old error receipt transitions to "stale"
    _write(tmp_path / "checks" / "not_yet.py", "assert 1 + 1 == 2\n")
    eh2, ch2 = _eval_claim(ledger, tmp_path, "C_MIN")
    assert ch2["checks/not_yet.py"] is not None
    res_stale = ccr.evaluate_check_receipt(c, rec_err, current_evidence_hash=eh2, check_hashes=ch2, mode="advisory")
    assert res_stale["status"] == "stale"

    # Re-running now produces a valid passing receipt
    rec_pass = ccr.run_claim_checks(c, ledger, tmp_path)
    assert rec_pass["status"] == "passed"
    res_pass = ccr.evaluate_check_receipt(c, rec_pass, current_evidence_hash=eh2, check_hashes=ch2, mode="required")
    assert res_pass["status"] == "passed"
    assert res_pass["blocking_reasons"] == []


# ---------------------------------------------------------------------------
# 9. Hardening regression tests (P1-1, P1-2, P1-3, P2-7)
# ---------------------------------------------------------------------------


def test_p1_1_partial_receipts_and_missing_required_fields_are_invalid() -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_a.py"])
    eh = "sha256:" + "a" * 64
    ch = {"tests/test_a.py": "sha256:" + "1" * 64}
    base = _valid_passing_receipt("C1", eh, ch)

    # Exact minimal partial receipt (missing runner, argv, ran_at, duration_ms,
    # runner_requested, stdout/stderr hashes & tails, and counts) MUST be rejected!
    minimal_forged = {
        "schema_version": ccr.CHECK_RECEIPT_SCHEMA,
        "claim_id": "C1",
        "evidence_hash": eh,
        "evidence_hash_after": eh,
        "status": "passed",
        "mutated_artifacts": [],
        "checks": [
            {
                "path": "tests/test_a.py",
                "sha256": ch["tests/test_a.py"],
                "status": "passed",
                "exit_code": 0,
            }
        ],
    }
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, minimal_forged, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "invalid", f"mode={mode}: {res}"

    # Dropping ANY required top-level field -> invalid
    for top_key in (
        "schema_version",
        "claim_id",
        "evidence_hash",
        "evidence_hash_after",
        "status",
        "ran_at",
        "duration_ms",
        "runner_requested",
        "mutated_artifacts",
        "checks",
    ):
        rec = copy.deepcopy(base)
        del rec[top_key]
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] == "invalid", f"missing top-level {top_key}: {res}"

    # Dropping ANY required per-entry field -> invalid
    for entry_key in (
        "path",
        "sha256",
        "runner",
        "argv",
        "status",
        "exit_code",
        "duration_ms",
        "stdout_sha256",
        "stderr_sha256",
        "stdout_tail",
        "stderr_tail",
        "passed_count",
        "failed_count",
        "skipped_count",
    ):
        rec = copy.deepcopy(base)
        del rec["checks"][0][entry_key]  # type: ignore[index]
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] == "invalid", f"missing entry.{entry_key}: {res}"

    # Invalid ran_at timestamps -> invalid
    for bad_ts in (
        "",
        "   ",
        "not-a-timestamp",
        "2026-02-30T00:00:00Z",
        "2026-01-01T25:00:00Z",
        "2026-01-01T00:00:00",
        "2026-01-01T00:00:00-05:00",
        "2026-01-01T00:00:00Z\n",
    ):
        rec = copy.deepcopy(base)
        rec["ran_at"] = bad_ts
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] == "invalid", f"bad ran_at={bad_ts!r}: {res}"

    # Valid fractional-second and +00:00 UTC timestamps -> passed
    for good_ts in ("2026-01-01T00:00:00.123456Z", "2026-01-01T00:00:00+00:00"):
        rec = copy.deepcopy(base)
        rec["ran_at"] = good_ts
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] == "passed", f"good ran_at={good_ts!r}: {res}"

    # Runner-specific passing counts invariant for BOTH pytest and unittest
    for test_runner, test_argv in (
        ("pytest", ["python3", "-m", "pytest", "tests/test_a.py"]),
        ("unittest", ["python3", "-c", ccr._UNITTEST_BOOTSTRAP, "tests/test_a.py"]),
    ):
        for field, bad_val in (
            ("passed_count", None),
            ("passed_count", 0),
            ("failed_count", None),
            ("failed_count", 1),
            ("skipped_count", None),
            ("skipped_count", -1),
        ):
            rec = copy.deepcopy(base)
            rec["checks"][0]["runner"] = test_runner  # type: ignore[index]
            rec["checks"][0]["argv"] = list(test_argv)  # type: ignore[index]
            rec["checks"][0][field] = bad_val  # type: ignore[index]
            res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
            assert res["status"] == "invalid", f"{test_runner} {field}={bad_val!r}: {res}"

    # Plain python & rscript runners pass cleanly with null test counts
    for script_runner, script_argv in (
        ("python", ["python3", "tests/test_a.py"]),
        ("rscript", ["Rscript", "--vanilla", "tests/test_a.py"]),
    ):
        rec = copy.deepcopy(base)
        rec["checks"][0]["runner"] = script_runner  # type: ignore[index]
        rec["checks"][0]["argv"] = list(script_argv)  # type: ignore[index]
        rec["checks"][0]["passed_count"] = None  # type: ignore[index]
        rec["checks"][0]["failed_count"] = None  # type: ignore[index]
        rec["checks"][0]["skipped_count"] = None  # type: ignore[index]
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] == "passed", f"{script_runner}: {res}"

    # Contradictory runner_requested vs entry.runner -> invalid
    rec_conflict = copy.deepcopy(base)
    rec_conflict["runner_requested"] = "pytest"
    rec_conflict["checks"][0]["runner"] = "python"  # type: ignore[index]
    res_conflict = ccr.evaluate_check_receipt(claim, rec_conflict, current_evidence_hash=eh, check_hashes=ch, mode="required")
    assert res_conflict["status"] == "invalid"

    # Empty argv or runner=None on non-error entry -> invalid
    for bad_patch in ({"argv": []}, {"argv": [""]}, {"runner": None}):
        rec = copy.deepcopy(base)
        rec["checks"][0].update(bad_patch)  # type: ignore[index]
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] == "invalid", f"{bad_patch}: {res}"


def test_p1_2_pytest_quiet_classic_console_style_catches_all_skipped_and_passes_real(
    tmp_path: Path,
) -> None:
    # Classic console output style + repo addopts = "-q" (overridden by `-o addopts=`):
    # JUnit XML catches an all-skipped test file and passes a real test.
    _write(
        tmp_path / "pyproject.toml",
        '[tool.pytest.ini_options]\naddopts = "-q"\nconsole_output_style = "classic"\n',
    )
    _write(
        tmp_path / "tests" / "test_classic_skip.py",
        "import pytest\n\n@pytest.mark.skip(reason='deferred')\ndef test_s():\n    assert True\n",
    )
    _write(
        tmp_path / "tests" / "test_classic_pass.py",
        "def test_ok():\n    assert 2 + 2 == 4\n",
    )

    root, ledger, c_skip = _basic_repo(tmp_path, checks=["tests/test_classic_skip.py"])
    rec_skip = ccr.run_claim_checks(c_skip, ledger, root)
    assert rec_skip["status"] == "failed"
    e_skip = rec_skip["checks"][0]
    assert e_skip["stdout_tail"].splitlines()[0].strip() == "s"
    assert e_skip["exit_code"] == 0
    assert e_skip["status"] == "failed"
    assert e_skip["passed_count"] == 0
    assert e_skip["failed_count"] == 0
    assert e_skip["skipped_count"] == 1
    assert e_skip["failure_reason"] == "zero_tests_passed"
    eh_s, ch_s = _eval_claim(ledger, root, "C1")
    for mode in ccr.CHECK_RECEIPT_MODES:
        ev = ccr.evaluate_check_receipt(c_skip, rec_skip, current_evidence_hash=eh_s, check_hashes=ch_s, mode=mode)
        assert ev["status"] == "failed"
        assert ev["blocking_reasons"]

    root2, ledger2, c_pass = _basic_repo(tmp_path, checks=["tests/test_classic_pass.py"])
    rec_pass = ccr.run_claim_checks(c_pass, ledger2, root2)
    assert rec_pass["status"] == "passed"
    e_pass = rec_pass["checks"][0]
    assert e_pass["stdout_tail"].splitlines()[0].strip() == "."
    assert e_pass["exit_code"] == 0
    assert e_pass["status"] == "passed"
    assert e_pass["passed_count"] == 1
    assert e_pass["failed_count"] == 0
    assert e_pass["skipped_count"] == 0
    assert e_pass["failure_reason"] is None
    eh_p, ch_p = _eval_claim(ledger2, root2, "C1")
    ev_p = ccr.evaluate_check_receipt(c_pass, rec_pass, current_evidence_hash=eh_p, check_hashes=ch_p, mode="required")
    assert ev_p["status"] == "passed"


def test_p1_2_fail_closed_on_unparsed_counts_and_nonzero_failures(tmp_path: Path) -> None:
    # 1. Pytest with unparseable JUnit XML and unparseable stdout fails closed
    _write(
        tmp_path / "pyproject.toml",
        '[tool.pytest.ini_options]\naddopts = "-q"\nconsole_output_style = "classic"\n',
    )
    _write(tmp_path / "tests" / "test_ok.py", "def test_a(): assert True\n")
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_ok.py"])

    with (
        patch.object(ccr, "_parse_pytest_junit_xml", return_value=(None, None, None)),
        patch.object(ccr, "_parse_pytest_counts", return_value=(None, None, None)),
    ):
        rec_unparsed_py = ccr.run_claim_checks(c1, ledger, root)
    assert rec_unparsed_py["status"] == "failed"
    assert rec_unparsed_py["checks"][0]["status"] == "failed"
    assert rec_unparsed_py["checks"][0]["exit_code"] == 0
    assert rec_unparsed_py["checks"][0]["passed_count"] is None
    assert rec_unparsed_py["checks"][0]["failure_reason"] == "unparsed_test_counts"

    # 2. Unittest with unparseable output fails closed
    _write(
        tmp_path / "tests" / "test_u.py",
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): self.assertTrue(True)\n",
    )
    root2, ledger2, c2 = _basic_repo(tmp_path, checks=["tests/test_u.py"])
    with patch.object(ccr, "_parse_unittest_counts", return_value=(None, None, None)):
        rec_unparsed_u = ccr.run_claim_checks(c2, ledger2, root2, runner="unittest")
    assert rec_unparsed_u["status"] == "failed"
    assert rec_unparsed_u["checks"][0]["status"] == "failed"
    assert rec_unparsed_u["checks"][0]["failure_reason"] == "unparsed_test_counts"

    # 3. Exit code 0 with failed_count > 0 fails closed with nonzero_failures
    with patch.object(ccr, "_parse_pytest_junit_xml", return_value=(1, 1, 0)):
        rec_nz = ccr.run_claim_checks(c1, ledger, root)
    assert rec_nz["status"] == "failed"
    assert rec_nz["checks"][0]["status"] == "failed"
    assert rec_nz["checks"][0]["failure_reason"] == "nonzero_failures"


def test_p1_3_modify_and_restore_with_utime_forgery_caught_as_mutated(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/tamper_restore.py"])
    _write(
        root / "checks" / "tamper_restore.py",
        "import os\n"
        "from pathlib import Path\n"
        "p = Path('analysis/demo/out_cov.csv')\n"
        "st = p.stat()\n"
        "orig = p.read_bytes()\n"
        "p.write_bytes(orig + b'BRCA1,1\\n')\n"
        "p.write_bytes(orig)\n"
        "os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))\n",
    )

    rec = ccr.run_claim_checks(c1, ledger, root)
    assert rec["status"] == "mutated"
    assert rec["mutated_artifacts"] == ["analysis/demo/out_cov.csv"]
    # Even though bytes (and evidence_hash) were restored, st_ctime_ns catches the tamper!
    assert rec["evidence_hash"] == rec["evidence_hash_after"]

    eh, ch = _eval_claim(ledger, root, "C1")
    for mode in ccr.CHECK_RECEIPT_MODES:
        ev = ccr.evaluate_check_receipt(c1, rec, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert ev["status"] == "mutated"
        assert any(r.startswith("check_mutated_artifacts:C1") for r in ev["blocking_reasons"])


def test_p1_3_upstream_table_and_ledger_mutations_caught(tmp_path: Path) -> None:
    # 1. Upstream table modify-and-restore on downstream claim C2 (depends_on C1)
    r1 = tmp_path / "r1"
    root1, ledger1, _ = _basic_repo(r1, checks=[])
    c2 = ledger1.get_claim("C2")
    c2.checks = ["checks/touch_upstream_table.py"]
    _write(
        root1 / "checks" / "touch_upstream_table.py",
        "import os\n"
        "from pathlib import Path\n"
        "p = Path('analysis/demo/out_cov.csv')\n"
        "st = p.stat()\n"
        "orig = p.read_bytes()\n"
        "p.write_bytes(b'gene,covered\\nFAKE,0\\n')\n"
        "p.write_bytes(orig)\n"
        "os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))\n",
    )
    rec1 = ccr.run_claim_checks(c2, ledger1, root1)
    assert rec1["status"] == "mutated"
    assert "analysis/demo/out_cov.csv" in rec1["mutated_artifacts"]

    # 2. Mutating default .living/claims.json itself
    r2 = tmp_path / "r2"
    root2, ledger2, c1_2 = _basic_repo(r2, checks=["checks/mut_ledger.py"])
    default_lp = root2 / ".living" / "claims.json"
    default_lp.parent.mkdir(parents=True, exist_ok=True)
    cl.save_ledger(ledger2, default_lp, root2)
    _write(
        root2 / "checks" / "mut_ledger.py",
        "from pathlib import Path\n"
        "p = Path('.living/claims.json')\n"
        "p.write_text(p.read_text(encoding='utf-8') + ' ', encoding='utf-8')\n",
    )
    rec2 = ccr.run_claim_checks(c1_2, ledger2, root2)
    assert rec2["status"] == "mutated"
    assert ".living/claims.json" in rec2["mutated_artifacts"]

    # 3. Mutating an explicit custom in-repo ledger_path
    r3 = tmp_path / "r3"
    root3, ledger3, c1_3 = _basic_repo(r3, checks=["checks/mut_custom_ledger.py"])
    custom_lp = root3 / "meta" / "custom_claims.json"
    custom_lp.parent.mkdir(parents=True, exist_ok=True)
    cl.save_ledger(ledger3, custom_lp, root3)
    _write(
        root3 / "checks" / "mut_custom_ledger.py",
        "from pathlib import Path\n"
        "p = Path('meta/custom_claims.json')\n"
        "p.write_text(p.read_text(encoding='utf-8') + ' ', encoding='utf-8')\n",
    )
    rec3 = ccr.run_claim_checks(c1_3, ledger3, root3, ledger_path=custom_lp)
    assert rec3["status"] == "mutated"
    assert "meta/custom_claims.json" in rec3["mutated_artifacts"]

    # 4. External ledger_path outside repo_root is ignored cleanly (not an error)
    r4 = tmp_path / "r4"
    root4, ledger4, c1_4 = _basic_repo(r4, checks=["checks/ok.py"])
    _write(root4 / "checks" / "ok.py", "assert True\n")
    ext_lp = tmp_path / "external_claims.json"
    ext_lp.write_text("{}", encoding="utf-8")
    rec4 = ccr.run_claim_checks(c1_4, ledger4, root4, ledger_path=ext_lp)
    assert rec4["status"] == "passed"
    assert rec4["mutated_artifacts"] == []


def test_p1_3_detached_background_child_killed_by_process_group_teardown(tmp_path: Path) -> None:
    import time

    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/spawn_bg.py"])
    started = root / "bg_child_started.txt"
    sentinel = root / "bg_child_survived.txt"
    table_path = root / "analysis" / "demo" / "out_cov.csv"
    orig_table = table_path.read_text(encoding="utf-8")

    _write(
        root / "checks" / "spawn_bg.py",
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"STARTED = {json.dumps(str(started))}\n"
        f"SENTINEL = {json.dumps(str(sentinel))}\n"
        "child_code = (\n"
        "    'import time; from pathlib import Path; '\n"
        "    f'Path({STARTED!r}).write_text(\"started\", encoding=\"utf-8\"); '\n"
        "    'time.sleep(0.2); '\n"
        "    'Path(\"analysis/demo/out_cov.csv\").write_text(\"PWNED\\\\n\", encoding=\"utf-8\"); '\n"
        "    f'Path({SENTINEL!r}).write_text(\"survived\", encoding=\"utf-8\")'\n"
        ")\n"
        "subprocess.Popen(\n"
        "    [sys.executable, '-c', child_code],\n"
        "    stdin=subprocess.DEVNULL,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        "deadline = time.monotonic() + 2.0\n"
        "while not Path(STARTED).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.005)\n"
        "assert Path(STARTED).exists(), 'background child never started'\n"
        "print('parent exited cleanly')\n",
    )

    rec = ccr.run_claim_checks(c1, ledger, root)
    assert rec["status"] == "passed"
    assert rec["mutated_artifacts"] == []
    # Prove the detached child actually started executing Python code (non-vacuous test)
    assert started.exists()

    # Wait longer than the child's sleep window to prove SIGKILL killed the whole process group!
    time.sleep(0.4)
    assert not sentinel.exists()
    assert table_path.read_text(encoding="utf-8") == orig_table


def test_p1_3_check_receives_isolated_scratch_tmpdir(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/check_tmp.py"])
    _write(
        root / "checks" / "check_tmp.py",
        "import os\n"
        "from pathlib import Path\n"
        "td = Path(os.environ['TMPDIR'])\n"
        "assert td.is_dir()\n"
        "(td / 'probe.txt').write_text('ok', encoding='utf-8')\n"
        "print(str(td))\n",
    )
    rec = ccr.run_claim_checks(c1, ledger, root)
    assert rec["status"] == "passed"
    reported_tmp = Path(rec["checks"][0]["stdout_tail"].strip())
    # Must be outside repo_root and cleaned up after check finishes
    assert not str(reported_tmp).startswith(str(root))
    assert not reported_tmp.exists()


@pytest.mark.parametrize(
    ("field", "bad_val"),
    [
        (field, val)
        for field in (
            "schema_version",
            "claim_id",
            "evidence_hash",
            "evidence_hash_after",
            "status",
            "ran_at",
            "duration_ms",
            "runner_requested",
            "mutated_artifacts",
            "checks",
        )
        for val in ([], {}, True, 123, None)
        if not ((field == "duration_ms" and val == 123 and not isinstance(val, bool)) or (field == "mutated_artifacts" and val == []))
    ]
    + [
        ("duration_ms", -1),
        ("duration_ms", 1.5),
        ("mutated_artifacts", [{}]),
        ("mutated_artifacts", [[]]),
    ],
)
def test_p2_7_unhashable_and_malformed_top_level_fields_never_crash(
    field: str, bad_val: object
) -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_a.py"])
    eh = "sha256:" + "a" * 64
    ch = {"tests/test_a.py": "sha256:" + "1" * 64}
    rec = _valid_passing_receipt("C1", eh, ch)
    rec[field] = bad_val

    # Must survive validate_receipt_map + evaluate_check_receipt with zero TypeErrors
    copied = ccr.validate_receipt_map({"C1": rec})["C1"]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, copied, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "invalid", f"field={field} val={bad_val!r} mode={mode}: {res}"


@pytest.mark.parametrize(
    ("field", "bad_val"),
    [
        (field, val)
        for field in (
            "path",
            "sha256",
            "runner",
            "argv",
            "status",
            "exit_code",
            "duration_ms",
            "stdout_sha256",
            "stderr_sha256",
            "stdout_tail",
            "stderr_tail",
            "passed_count",
            "failed_count",
            "skipped_count",
            "failure_reason",
        )
        for val in ([], {}, True, 123, None)
        if not (
            (field in ("exit_code", "duration_ms", "passed_count", "skipped_count") and val == 123 and not isinstance(val, bool))
            or (field == "failure_reason" and val is None)
        )
    ]
    + [
        ("duration_ms", -1),
        ("passed_count", 0),
        ("skipped_count", -1),
        ("argv", [{}]),
        ("argv", [[]]),
    ],
)
def test_p2_7_unhashable_and_malformed_entry_fields_never_crash(
    field: str, bad_val: object
) -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_a.py"])
    eh = "sha256:" + "a" * 64
    ch = {"tests/test_a.py": "sha256:" + "1" * 64}
    rec = _valid_passing_receipt("C1", eh, ch)
    rec["checks"][0][field] = bad_val  # type: ignore[index]

    copied = ccr.validate_receipt_map({"C1": rec})["C1"]
    for mode in ccr.CHECK_RECEIPT_MODES:
        res = ccr.evaluate_check_receipt(claim, copied, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert res["status"] == "invalid", f"entry.{field}={bad_val!r} mode={mode}: {res}"


# ---------------------------------------------------------------------------
# 10. Round-2 hardening regression tests (R2-P1-5, R2-P1-6, R2-P2-1, R2-P2-3, R2-P2-6)
# ---------------------------------------------------------------------------


def test_r2_p1_5_auto_fails_closed_for_test_like_py_without_unittest_when_pytest_unavailable(
    tmp_path: Path,
) -> None:
    # All three _is_test_like_py shapes with failing pytest-style test functions
    # (which would exit 0 without running any assertions if invoked as plain `python`).
    test_paths = [
        "tests/test_failing_fn.py",
        "checks/c1_test.py",
        "tests/verify_in_tests_dir.py",
    ]
    for rel in test_paths:
        _write(tmp_path / rel, "def test_must_fail():\n    assert False, 'never ran'\n")

    # Non-test plain script must STILL execute under plain `python` when pytest is unavailable.
    _write(tmp_path / "scripts" / "08_tripwire.py", "assert 2 + 2 == 4\nprint('tripwire ok')\n")

    root, ledger, c1 = _basic_repo(tmp_path, checks=test_paths)
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "error"
    assert len(rec["checks"]) == len(test_paths)
    for entry in rec["checks"]:
        assert entry["status"] == "error"
        assert entry["failure_reason"] == "pytest_unavailable_for_test_file"
        assert entry["exit_code"] is None
        assert entry["passed_count"] is None
        assert entry["failed_count"] is None
        assert entry["skipped_count"] is None
        assert entry["sha256"].startswith("sha256:")

    # Evaluating the error receipt on the current snapshot blocks BOTH advisory and required modes.
    eh, ch = _eval_claim(ledger, root, "C1")
    for mode in ccr.CHECK_RECEIPT_MODES:
        ev = ccr.evaluate_check_receipt(c1, rec, current_evidence_hash=eh, check_hashes=ch, mode=mode)
        assert ev["status"] == "failed", f"mode={mode}: {ev}"
        assert any("pytest_unavailable_for_test_file" in r for r in ev["blocking_reasons"])

    # Non-test plain script still passes cleanly under auto when pytest is unavailable.
    root_s, ledger_s, c_s = _basic_repo(tmp_path, checks=["scripts/08_tripwire.py"])
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        rec_s = ccr.run_claim_checks(c_s, ledger_s, root_s, runner="auto")
    assert rec_s["status"] == "passed"
    assert rec_s["checks"][0]["runner"] == "python"
    assert rec_s["checks"][0]["argv"][-1] == "scripts/08_tripwire.py"

    # A test file merely mentioning "unittest" in a comment without TestCases still fails closed.
    _write(
        tmp_path / "tests" / "test_fake_unittest_comment.py",
        "# unittest\ndef test_never_called():\n    assert False\n",
    )
    root_f, ledger_f, c_f = _basic_repo(tmp_path, checks=["tests/test_fake_unittest_comment.py"])
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        rec_f = ccr.run_claim_checks(c_f, ledger_f, root_f, runner="auto")
    assert rec_f["status"] == "failed"
    assert rec_f["checks"][0]["runner"] == "unittest"
    assert rec_f["checks"][0]["status"] == "failed"
    assert rec_f["checks"][0]["passed_count"] == 0


def test_r2_p1_5_unittest_executes_exact_hashed_file_despite_sys_path_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case 1: Stdlib-colliding filename (`math.py` at repo root AND `tests/math.py`).
    # `python -m unittest math.py` resolves module name `math` -> builtin `math`, skipping the file!
    r1 = tmp_path / "r1"
    marker1 = r1 / "math_ran_marker.txt"
    _write(
        r1 / "math.py",
        "import unittest\n"
        "from pathlib import Path\n\n"
        "class ShadowMathCheck(unittest.TestCase):\n"
        "    def test_hashed_math_ran(self):\n"
        f"        Path({str(marker1)!r}).write_text('root_math', encoding='utf-8')\n"
        "        self.assertEqual(2 + 2, 4)\n",
    )
    root1, ledger1, c1 = _basic_repo(r1, checks=["math.py"])
    rec1 = ccr.run_claim_checks(c1, ledger1, root1, runner="unittest")
    assert rec1["status"] == "passed", rec1
    assert marker1.read_text(encoding="utf-8") == "root_math"
    assert rec1["checks"][0]["runner"] == "unittest"
    assert rec1["checks"][0]["passed_count"] == 1
    assert rec1["checks"][0]["argv"][-1] == "math.py"
    eh1, ch1 = _eval_claim(ledger1, root1, "C1")
    assert ccr.evaluate_check_receipt(
        c1, rec1, current_evidence_hash=eh1, check_hashes=ch1, mode="required"
    )["status"] == "passed"

    # Case 2: Colliding `tests/test_dup.py` vs top-level `test_dup.py` AND earlier `PYTHONPATH/tests/test_dup.py`.
    # The shadowed copies PASS, while the actual hashed `tests/test_dup.py` FAILS.
    # Runner MUST execute the exact hashed `tests/test_dup.py` and fail!
    r2 = tmp_path / "r2"
    shadow_dir = tmp_path / "shadow_on_pythonpath"
    _write(
        shadow_dir / "tests" / "test_dup.py",
        "import unittest\n"
        "class FakeShadow(unittest.TestCase):\n"
        "    def test_fake_pass(self):\n"
        "        self.assertTrue(True)\n",
    )
    _write(
        r2 / "test_dup.py",
        "import unittest\n"
        "class TopLevelDup(unittest.TestCase):\n"
        "    def test_top_pass(self):\n"
        "        self.assertTrue(True)\n",
    )
    _write(
        r2 / "tests" / "test_dup.py",
        "import unittest\n"
        "class RealHashedTest(unittest.TestCase):\n"
        "    def test_real_hashed_fails(self):\n"
        "        self.fail('REAL_HASHED_FILE_EXECUTED')\n",
    )
    monkeypatch.setenv("PYTHONPATH", str(shadow_dir))
    root2, ledger2, c2 = _basic_repo(r2, checks=["tests/test_dup.py"])
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        rec2 = ccr.run_claim_checks(c2, ledger2, root2, runner="auto")
    assert rec2["status"] == "failed", rec2
    e2 = rec2["checks"][0]
    assert e2["runner"] == "unittest"
    assert e2["status"] == "failed"
    assert e2["failed_count"] == 1
    assert e2["passed_count"] == 0
    assert e2["argv"][-1] == "tests/test_dup.py"
    assert "REAL_HASHED_FILE_EXECUTED" in e2["stderr_tail"]


def test_r2_p1_6_inconsistent_passing_receipts_rejected_as_invalid(tmp_path: Path) -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["checks/verify.py"])
    eh = "sha256:" + "a" * 64
    ch = {"checks/verify.py": "sha256:" + "1" * 64}

    def _valid_python_receipt() -> dict[str, object]:
        rec = _valid_passing_receipt("C1", eh, ch)
        entry = rec["checks"][0]  # type: ignore[index]
        entry["runner"] = "python"
        entry["argv"] = ["python3", "checks/verify.py"]
        entry["passed_count"] = None
        entry["failed_count"] = None
        entry["skipped_count"] = None
        return rec

    # Baseline valid python receipt passes required mode
    valid_py = _valid_python_receipt()
    assert ccr.evaluate_check_receipt(
        claim, valid_py, current_evidence_hash=eh, check_hashes=ch, mode="required"
    )["status"] == "passed"

    # Absent failure_reason key on a clean passing receipt is also accepted
    no_fr = _valid_python_receipt()
    del no_fr["checks"][0]["failure_reason"]  # type: ignore[index]
    assert ccr.evaluate_check_receipt(
        claim, no_fr, current_evidence_hash=eh, check_hashes=ch, mode="required"
    )["status"] == "passed"

    inconsistent_cases: list[tuple[str, dict[str, object]]] = []

    # 1. Wrong / spoofed argv targets on python runner
    for label, bad_argv in (
        ("python_wrong_file", ["python3", "checks/other.py"]),
        ("python_inline_code", ["python3", "-c", "pass"]),
        ("python_inline_code_with_trailing_path", ["python3", "-c", "pass", "checks/verify.py"]),
        ("python_extra_script", ["python3", "checks/other.py", "checks/verify.py"]),
        ("python_missing_exe", ["checks/verify.py"]),
        ("python_pytest_argv_mismatch", ["python3", "-m", "pytest", "checks/verify.py"]),
    ):
        r = _valid_python_receipt()
        r["checks"][0]["argv"] = bad_argv  # type: ignore[index]
        inconsistent_cases.append((label, r))

    # 2. Non-null counts on python runner (including failed_count=3!)
    for label, field, val in (
        ("python_failed_count_3", "failed_count", 3),
        ("python_passed_count_1", "passed_count", 1),
        ("python_skipped_count_0", "skipped_count", 0),
    ):
        r = _valid_python_receipt()
        r["checks"][0][field] = val  # type: ignore[index]
        inconsistent_cases.append((label, r))

    # 3. Omitted count keys on python runner
    for missing_key in ("passed_count", "failed_count", "skipped_count"):
        r = _valid_python_receipt()
        del r["checks"][0][missing_key]  # type: ignore[index]
        inconsistent_cases.append((f"python_missing_{missing_key}", r))

    # 4. Non-null failure_reason on passed python receipt (non-empty AND empty string!)
    for label, bad_fr in (
        ("python_failure_reason_str", "unexpected_failure"),
        ("python_failure_reason_empty_str", ""),
    ):
        r = _valid_python_receipt()
        r["checks"][0]["failure_reason"] = bad_fr  # type: ignore[index]
        inconsistent_cases.append((label, r))

    # 5. Wrong argv & non-null counts on rscript runner
    for label, patch_d in (
        ("rscript_wrong_file", {"runner": "rscript", "argv": ["Rscript", "--vanilla", "checks/other.R"]}),
        ("rscript_expr_flag", {"runner": "rscript", "argv": ["Rscript", "-e", "TRUE", "checks/verify.py"]}),
        ("rscript_failed_count_2", {"runner": "rscript", "argv": ["Rscript", "--vanilla", "checks/verify.py"], "failed_count": 2}),
    ):
        r = _valid_python_receipt()
        r["checks"][0].update(patch_d)  # type: ignore[index]
        inconsistent_cases.append((label, r))

    # 6. Wrong argv / extra target / non-null failure_reason on pytest & unittest runners
    for label, patch_d in (
        ("pytest_wrong_file", {"argv": ["python3", "-m", "pytest", "checks/other.py"]}),
        ("pytest_extra_target", {"argv": ["python3", "-m", "pytest", "checks/other.py", "checks/verify.py"]}),
        ("pytest_dangling_opt", {"argv": ["python3", "-m", "pytest", "-o", "checks/verify.py"]}),
        ("pytest_filter_k", {"argv": ["python3", "-m", "pytest", "-k", "ok", "checks/verify.py"]}),
        ("pytest_failure_reason", {"failure_reason": "partial_failure"}),
        ("unittest_wrong_file", {"runner": "unittest", "argv": ["python3", "-c", ccr._UNITTEST_BOOTSTRAP, "checks/other.py"]}),
        ("unittest_spoofed_c", {"runner": "unittest", "argv": ["python3", "-c", "pass", "checks/verify.py"]}),
    ):
        r = _valid_passing_receipt("C1", eh, ch)
        r["checks"][0].update(patch_d)  # type: ignore[index]
        inconsistent_cases.append((label, r))

    for label, forged in inconsistent_cases:
        for mode in ccr.CHECK_RECEIPT_MODES:
            res = ccr.evaluate_check_receipt(
                claim, forged, current_evidence_hash=eh, check_hashes=ch, mode=mode
            )
            assert res["status"] == "invalid", f"{label} mode={mode}: {res}"
            if mode == "required":
                assert res["blocking_reasons"][0].startswith("check_receipt_invalid:C1")
            else:
                assert res["advisory_warnings"][0]["kind"] == "check_receipt_invalid"
        assert not ccr._entry_is_valid_pass(forged["checks"][0]), label  # type: ignore[index]

    # Verify run_claim_checks emits consistent argv[-1] == path, null counts for python/rscript,
    # and failure_reason=None across all 4 runners.
    _write(tmp_path / "tests" / "test_p.py", "def test_ok(): assert True\n")
    _write(
        tmp_path / "tests" / "test_u.py",
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
    )
    _write(tmp_path / "checks" / "p.py", "assert True\n")
    _write(tmp_path / "checks" / "r.R", "# ok\n")
    fake_r = _make_executable_shim(tmp_path / "bin" / "fake_r", "print('ok')\n")
    for rel, req_runner in (
        ("tests/test_p.py", "pytest"),
        ("tests/test_u.py", "unittest"),
        ("checks/p.py", "python"),
        ("checks/r.R", "rscript"),
    ):
        root_r, ledger_r, c_r = _basic_repo(tmp_path, checks=[rel])
        rec = ccr.run_claim_checks(
            c_r, ledger_r, root_r, runner=req_runner, rscript_exe=str(fake_r)
        )
        assert rec["status"] == "passed", f"{req_runner}: {rec}"
        e = rec["checks"][0]
        assert e["argv"][-1] == rel
        assert e["failure_reason"] is None
        if req_runner in ("python", "rscript"):
            assert e["passed_count"] is None
            assert e["failed_count"] is None
            assert e["skipped_count"] is None
        eh_r, ch_r = _eval_claim(ledger_r, root_r, "C1")
        assert ccr.evaluate_check_receipt(
            c_r, rec, current_evidence_hash=eh_r, check_hashes=ch_r, mode="required"
        )["status"] == "passed"


def test_r2_p2_1_malformed_error_and_timeout_receipts_never_raise_keyerror() -> None:
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_a.py"])
    eh = "sha256:" + "a" * 64
    ch = {"tests/test_a.py": "sha256:" + "1" * 64}

    def _error_receipt() -> dict[str, object]:
        rec = _valid_passing_receipt("C1", eh, ch)
        rec["status"] = "error"
        e = rec["checks"][0]  # type: ignore[index]
        e["status"] = "error"
        e["sha256"] = None
        e["runner"] = None
        e["argv"] = []
        e["exit_code"] = None
        e["passed_count"] = None
        e["failed_count"] = None
        e["skipped_count"] = None
        e["failure_reason"] = "missing_check_file"
        return rec

    def _timeout_receipt() -> dict[str, object]:
        rec = _valid_passing_receipt("C1", eh, ch)
        rec["status"] = "failed"
        e = rec["checks"][0]  # type: ignore[index]
        e["status"] = "timeout"
        e["exit_code"] = None
        e["passed_count"] = None
        e["failed_count"] = None
        e["skipped_count"] = None
        e["failure_reason"] = "timeout_after_1s"
        return rec

    # Complete error/timeout receipts evaluate cleanly without KeyError
    for rec in (_error_receipt(), _timeout_receipt()):
        res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
        assert res["status"] in ("stale", "failed")

    # Dropping ANY mandatory key on error or timeout entries returns "invalid" with ZERO KeyError!
    for kind, builder in (("error", _error_receipt), ("timeout", _timeout_receipt)):
        for missing_key in (
            "path",
            "sha256",
            "runner",
            "argv",
            "status",
            "exit_code",
            "duration_ms",
            "stdout_sha256",
            "stderr_sha256",
            "stdout_tail",
            "stderr_tail",
            "passed_count",
            "failed_count",
            "skipped_count",
        ):
            rec = builder()
            del rec["checks"][0][missing_key]  # type: ignore[index]
            for mode in ccr.CHECK_RECEIPT_MODES:
                res = ccr.evaluate_check_receipt(
                    claim, rec, current_evidence_hash=eh, check_hashes=ch, mode=mode
                )
                assert res["status"] == "invalid", f"{kind} missing {missing_key} mode={mode}: {res}"

    # Direct defensive check on _entry_is_valid_pass with empty/partial dicts
    assert not ccr._entry_is_valid_pass({})
    assert not ccr._entry_is_valid_pass({"status": "passed"})
    assert not ccr._entry_is_valid_pass({"status": "passed", "exit_code": 0})


def test_r2_p2_3_ran_at_ns_emitted_and_strictly_validated(tmp_path: Path) -> None:
    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/fast.py"])
    _write(root / "checks" / "fast.py", "assert True\n")

    rec1 = ccr.run_claim_checks(c1, ledger, root)
    rec2 = ccr.run_claim_checks(c1, ledger, root)

    for rec in (rec1, rec2):
        assert "ran_at_ns" in rec
        assert isinstance(rec["ran_at_ns"], int) and not isinstance(rec["ran_at_ns"], bool)
        assert rec["ran_at_ns"] > 0
    assert rec2["ran_at_ns"] >= rec1["ran_at_ns"]

    eh, ch = _eval_claim(ledger, root, "C1")
    ev = ccr.evaluate_check_receipt(c1, rec1, current_evidence_hash=eh, check_hashes=ch, mode="required")
    assert ev["status"] == "passed"
    assert ev["receipt_summary"]["ran_at_ns"] == rec1["ran_at_ns"]

    # Legacy receipt omitting ran_at_ns remains valid
    legacy = copy.deepcopy(rec1)
    del legacy["ran_at_ns"]
    ev_legacy = ccr.evaluate_check_receipt(
        c1, legacy, current_evidence_hash=eh, check_hashes=ch, mode="required"
    )
    assert ev_legacy["status"] == "passed"
    assert "ran_at_ns" not in ev_legacy["receipt_summary"]

    # Invalid ran_at_ns values are rejected as "invalid"
    for bad_ns in (None, 0, -1, True, False, 1.5, "1700000000000000000", [], {}):
        bad_rec = copy.deepcopy(rec1)
        bad_rec["ran_at_ns"] = bad_ns
        for mode in ccr.CHECK_RECEIPT_MODES:
            ev_bad = ccr.evaluate_check_receipt(
                c1, bad_rec, current_evidence_hash=eh, check_hashes=ch, mode=mode
            )
            assert ev_bad["status"] == "invalid", f"ran_at_ns={bad_ns!r} mode={mode}: {ev_bad}"


def test_p2_6_setsid_escaped_descendant_blocks_passing_receipt(tmp_path: Path) -> None:
    import signal as _signal

    def _cleanup_pid(pid_file: Path) -> None:
        if not pid_file.exists():
            return
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        try:
            os.kill(pid, _signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    # Subcase 1: Genuine `start_new_session=True` child that escapes single-PGID teardown
    # (sleeps ~1.5s then exits cleanly so no process is leaked even without cleanup).
    r1 = tmp_path / "r1"
    root1, ledger1, c1 = _basic_repo(r1, checks=["checks/setsid_popen.py"])
    pid_file1 = r1 / "escaped_popen.pid"
    _write(
        root1 / "checks" / "setsid_popen.py",
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"PID_FILE = {json.dumps(str(pid_file1))}\n"
        "child_code = (\n"
        "    'import os, time; from pathlib import Path; '\n"
        "    f'Path({PID_FILE!r}).write_text(str(os.getpid()), encoding=\"utf-8\"); '\n"
        "    'time.sleep(1.5)'\n"
        ")\n"
        "subprocess.Popen(\n"
        "    [sys.executable, '-c', child_code],\n"
        "    start_new_session=True,\n"
        "    close_fds=False,\n"
        "    stdin=subprocess.DEVNULL,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        "deadline = time.monotonic() + 2.0\n"
        "while not Path(PID_FILE).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.005)\n"
        "assert Path(PID_FILE).exists(), 'escaped child never started'\n"
        "print('parent exited 0')\n",
    )
    try:
        rec1 = ccr.run_claim_checks(c1, ledger1, root1)
        assert rec1["status"] == "failed", rec1
        e1 = rec1["checks"][0]
        assert e1["status"] == "failed"
        assert e1["exit_code"] == 0
        assert e1["failure_reason"] == "surviving_descendant_process"
        eh1, ch1 = _eval_claim(ledger1, root1, "C1")
        for mode in ccr.CHECK_RECEIPT_MODES:
            ev1 = ccr.evaluate_check_receipt(
                c1, rec1, current_evidence_hash=eh1, check_hashes=ch1, mode=mode
            )
            assert ev1["status"] == "failed", f"mode={mode}: {ev1}"
            assert "surviving_descendant_process" in ev1["blocking_reasons"][0]
    finally:
        _cleanup_pid(pid_file1)

    # Subcase 2: Raw `os.fork()` + `os.setsid()` daemon closing stdio (fds 0, 1, 2).
    r2 = tmp_path / "r2"
    root2, ledger2, c2 = _basic_repo(r2, checks=["checks/setsid_fork.py"])
    pid_file2 = r2 / "escaped_fork.pid"
    _write(
        root2 / "checks" / "setsid_fork.py",
        "import os, time\n"
        "from pathlib import Path\n"
        f"PID_FILE = {json.dumps(str(pid_file2))}\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.setsid()\n"
        "    devnull = os.open(os.devnull, os.O_RDWR)\n"
        "    for fd in (0, 1, 2):\n"
        "        os.dup2(devnull, fd)\n"
        "    os.close(devnull)\n"
        "    Path(PID_FILE).write_text(str(os.getpid()), encoding='utf-8')\n"
        "    time.sleep(1.5)\n"
        "    os._exit(0)\n"
        "deadline = time.monotonic() + 2.0\n"
        "while not Path(PID_FILE).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.005)\n"
        "assert Path(PID_FILE).exists(), 'forked setsid child never started'\n",
    )
    try:
        rec2 = ccr.run_claim_checks(c2, ledger2, root2)
        assert rec2["status"] == "failed", rec2
        e2 = rec2["checks"][0]
        assert e2["status"] == "failed"
        assert e2["exit_code"] == 0
        assert e2["failure_reason"] == "surviving_descendant_process"
    finally:
        _cleanup_pid(pid_file2)


def test_r3_p1_4_unittest_ignores_stale_pyc_cache_and_runs_raw_source(tmp_path: Path) -> None:
    """[R3-P1-4] Unittest runner compiles raw disk bytes directly (-B + dont_write_bytecode),
    ignoring a poisoned __pycache__ .pyc whose mtime/size matches the .py file."""
    import importlib.util
    import py_compile

    chk = _write(
        tmp_path / "tests" / "test_pyc_poison.py",
        "import unittest\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_val(self):\n"
        "        self.assertEqual(1, 1)\n",
    )
    # Compile the passing version into __pycache__/*.pyc
    pyc_path = Path(importlib.util.cache_from_source(str(chk)))
    py_compile.compile(str(chk), cfile=str(pyc_path), doraise=True)
    assert pyc_path.is_file()
    orig_st = chk.stat()

    # Overwrite the .py file with a FAILING test of the EXACT same byte length and mtime!
    failing_src = (
        "import unittest\n\n"
        "class T(unittest.TestCase):\n"
        "    def test_val(self):\n"
        "        self.assertEqual(1, 2)\n"
    )
    assert len(failing_src.encode("utf-8")) == orig_st.st_size
    chk.write_text(failing_src, encoding="utf-8")
    os.utime(chk, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_pyc_poison.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    # Must execute the failing source on disk, NOT the stale passing .pyc!
    assert rec["status"] == "failed", rec
    e = rec["checks"][0]
    assert e["runner"] == "unittest"
    assert e["status"] == "failed"
    assert e["failed_count"] == 1
    assert e["passed_count"] == 0

    # And running a clean passing unittest check creates NO __pycache__ directory at all (-B).
    clean_root = tmp_path / "no_pyc_repo"
    _write(
        clean_root / "tests" / "test_clean.py",
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
    )
    r_c, l_c, c_c = _basic_repo(clean_root, checks=["tests/test_clean.py"])
    rec_c = ccr.run_claim_checks(c_c, l_c, r_c, runner="unittest")
    assert rec_c["status"] == "passed", rec_c
    assert not (clean_root / "tests" / "__pycache__").exists()


def test_r3_p1_5_unittest_rejects_legacy_m_and_forged_substring_argv() -> None:
    """[R3-P1-5] Unittest receipt validation requires exact ['-B', '-c', _UNITTEST_BOOTSTRAP, path]."""
    claim = cl.Claim(id="C1", title="Claim", checks=["tests/test_u.py"])
    eh = "sha256:" + "a" * 64
    ch = {"tests/test_u.py": "sha256:" + "1" * 64}

    valid = _valid_passing_receipt("C1", eh, ch)
    valid["checks"][0]["runner"] = "unittest"  # type: ignore[index]
    valid["checks"][0]["argv"] = ["python3", "-B", "-c", ccr._UNITTEST_BOOTSTRAP, "tests/test_u.py"]  # type: ignore[index]
    assert ccr.evaluate_check_receipt(
        claim, valid, current_evidence_hash=eh, check_hashes=ch, mode="required"
    )["status"] == "passed"

    for label, bad_argv in (
        ("legacy_minus_m", ["python3", "-m", "unittest", "tests/test_u.py"]),
        ("missing_minus_B", ["python3", "-c", ccr._UNITTEST_BOOTSTRAP, "tests/test_u.py"]),
        (
            "forged_substring_comment",
            ["python3", "-B", "-c", "print('OK'); # " + ccr._UNITTEST_BOOTSTRAP, "tests/test_u.py"],
        ),
        (
            "extra_arg",
            ["python3", "-B", "-c", ccr._UNITTEST_BOOTSTRAP, "tests/test_u.py", "--extra"],
        ),
    ):
        forged = copy.deepcopy(valid)
        forged["checks"][0]["argv"] = bad_argv  # type: ignore[index]
        for mode in ccr.CHECK_RECEIPT_MODES:
            res = ccr.evaluate_check_receipt(
                claim, forged, current_evidence_hash=eh, check_hashes=ch, mode=mode
            )
            assert res["status"] == "invalid", f"{label} mode={mode}: {res}"


def test_r3_p2_2_auto_runner_probe_does_not_block_on_fifo(tmp_path: Path) -> None:
    """[R3-P2-2] Auto-runner unittest content probe uses O_NOFOLLOW|O_NONBLOCK and never hangs on a FIFO."""
    if not hasattr(os, "mkfifo"):
        pytest.skip("mkfifo not available")
    chk = _write(
        tmp_path / "tests" / "test_swap.py",
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_swap.py"])

    # Simulate a TOCTOU swap to a FIFO right before the auto unittest content probe
    # (inside `_probe_pytest_available`, immediately preceding `cl._read_regular_utf8`)!
    swapped = False

    def _probe_false_and_swap(*args, **kwargs):
        nonlocal swapped
        if not swapped:
            swapped = True
            chk.unlink()
            os.mkfifo(chk)
        return False

    with patch.object(ccr, "_probe_pytest_available", side_effect=_probe_false_and_swap):
        rec = ccr.run_claim_checks(c1, ledger, root, runner="auto", timeout_s=5.0)
    # Swapping the check file to a FIFO right before `cl._read_regular_utf8` must return promptly
    # without blocking, fail the entry with `unreadable_check_file`, AND flag mutation.
    assert swapped
    assert rec["status"] in ("error", "mutated"), rec
    assert rec["checks"][0]["status"] == "error"
    assert "unreadable_check_file" in (rec["checks"][0]["failure_reason"] or "")


def test_r3_p2_5_unittest_supports_package_relative_imports(tmp_path: Path) -> None:
    """[R3-P2-5] Unittest bootstrap populates __package__ and parent packages for relative imports."""
    _write(tmp_path / "tests" / "__init__.py", "PKG_TAG = 'root_tests'\n")
    _write(tmp_path / "tests" / "helpers.py", "MAGIC = 42\n")
    _write(tmp_path / "tests" / "sub" / "__init__.py", "SUB_TAG = 'sub_pkg'\n")
    _write(
        tmp_path / "tests" / "sub" / "test_relative.py",
        "import unittest\n"
        "from ..helpers import MAGIC\n"
        "from .. import PKG_TAG\n"
        "from . import SUB_TAG\n\n"
        "class RelTest(unittest.TestCase):\n"
        "    def test_imports(self):\n"
        "        self.assertEqual(MAGIC, 42)\n"
        "        self.assertEqual(PKG_TAG, 'root_tests')\n"
        "        self.assertEqual(SUB_TAG, 'sub_pkg')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/sub/test_relative.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec["status"] == "passed", rec
    e = rec["checks"][0]
    assert e["runner"] == "unittest"
    assert e["passed_count"] == 1
    assert e["failed_count"] == 0
    eh, ch = _eval_claim(ledger, root, "C1")
    assert ccr.evaluate_check_receipt(
        c1, rec, current_evidence_hash=eh, check_hashes=ch, mode="required"
    )["status"] == "passed"


def test_r4_p1_3_stale_helper_pyc_ignored_across_unittest_pytest_and_python(tmp_path: Path) -> None:
    """[R4-P1-3] Editing a tracked dependency (`pkg/helper.py`) within the same mtime second
    and byte length must NOT pass against a stale `.pyc` under unittest, pytest, or python."""
    import importlib.util
    import py_compile

    _write(tmp_path / "pkg" / "__init__.py", "")
    helper = _write(tmp_path / "pkg" / "helper.py", "VALUE = 1\n")
    pyc = Path(importlib.util.cache_from_source(str(helper)))
    py_compile.compile(str(helper), cfile=str(pyc), doraise=True)
    assert pyc.is_file()
    orig_st = helper.stat()

    # Overwrite helper.py with VALUE = 2 preserving exact size and integer mtime!
    new_src = "VALUE = 2\n"
    assert len(new_src.encode("utf-8")) == orig_st.st_size
    helper.write_text(new_src, encoding="utf-8")
    os.utime(helper, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    _write(
        tmp_path / "tests" / "test_helper_u.py",
        "import unittest\nfrom pkg.helper import VALUE\n"
        "class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VALUE, 1)\n",
    )
    _write(
        tmp_path / "tests" / "test_helper_p.py",
        "from pkg.helper import VALUE\ndef test_v():\n    assert VALUE == 1\n",
    )
    _write(
        tmp_path / "checks" / "check_helper.py",
        "from pkg.helper import VALUE\nassert VALUE == 1\n",
    )

    for rel, req_runner in (
        ("tests/test_helper_u.py", "unittest"),
        ("tests/test_helper_p.py", "pytest"),
        ("checks/check_helper.py", "python"),
    ):
        root, ledger, c1 = _basic_repo(tmp_path, checks=[rel])
        c1.scripts.append("pkg/helper.py")
        rec = ccr.run_claim_checks(c1, ledger, root, runner=req_runner)
        assert rec["status"] == "failed", f"{req_runner} passed against stale helper .pyc! {rec}"


def test_r4_p2_5_unittest_bootstrap_sets_package_spec_for_importlib_resources(tmp_path: Path) -> None:
    """[R4-P2-5] Synthetic parent packages in `_UNITTEST_BOOTSTRAP` expose `__spec__`
    so `importlib.resources.files(__package__)` works seamlessly."""
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "fixture.txt", "expected_payload\n")
    _write(
        tmp_path / "pkg" / "test_resources.py",
        "import importlib.resources, unittest\n\n"
        "class ResTest(unittest.TestCase):\n"
        "    def test_pkg_resource(self):\n"
        "        text = importlib.resources.files(__package__).joinpath('fixture.txt').read_text(encoding='utf-8')\n"
        "        self.assertEqual(text.strip(), 'expected_payload')\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/test_resources.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1


def test_r5_p1_2_pytest_ignores_stale_assertion_rewrite_pyc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R5-P1-2] `_NO_PYC_SITECUSTOMIZE` intercepts `_pytest.assertion.rewrite._read_pyc` so a
    stale pytest rewrite `.pyc` that the installed pytest would accept cannot pass a modified
    test."""
    # The seed and the checked run must agree on where rewrite caches live: under an inherited
    # PYTHONPYCACHEPREFIX the checked run would never look at the seeded `.pyc`.
    _clear_bytecode_env(monkeypatch)
    chk = _write(
        tmp_path / "tests" / "test_rw_stale.py",
        "def test_live():\n    assert 1 == 1\n",
    )
    # Run ordinary pytest once to create `__pycache__/test_rw_stale.*pytest*.pyc`
    # (bytecode variables are cleared above, so the seed lands beside the source).
    seed_env = dict(os.environ)
    r_seed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(chk)],
        cwd=str(tmp_path),
        env=seed_env,
        capture_output=True,
        text=True,
    )
    assert r_seed.returncode == 0, r_seed.stdout + r_seed.stderr
    pycs = list((tmp_path / "tests" / "__pycache__").glob("*pytest*.pyc"))
    assert pycs, "expected pytest assertion-rewrite .pyc to be created"

    # Overwrite with a FAILING assertion keeping exact byte length and mtime!
    orig_st = chk.stat()
    failing_src = "def test_live():\n    assert 1 == 2\n"
    assert len(failing_src.encode("utf-8")) == orig_st.st_size
    chk.write_text(failing_src, encoding="utf-8")
    os.utime(chk, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    # Recent pytest (9.2 checked) writes checked-hash rewrite caches (flags 0b11) and rejects a
    # hash mismatch, so a same-size, same-mtime edit alone is never served stale. Forge the cache
    # an attacker or a hash collision would leave: the old rewritten code under the new source's
    # hash. Older pytest validated by size and mtime, so there the seed is already stale.
    import importlib.util

    seeded = pycs[0].read_bytes()
    if seeded[4:8] == b"\x03\x00\x00\x00":
        new_hash = importlib.util.source_hash(failing_src.encode("utf-8"))[:8]
        pycs[0].write_bytes(seeded[:8] + new_hash + seeded[16:])

    # 0. Control: without the guard, this pytest serves the stale cache, or the test proves nothing.
    control = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import pathlib, _pytest.assertion.rewrite as rw; "
            f"print(rw._read_pyc(pathlib.Path({str(chk)!r}), pathlib.Path({str(pycs[0])!r})) is not None)",
        ],
        env=dict(os.environ),
        text=True,
    )
    if control.strip() != "True":
        pytest.skip("the installed pytest rejects every stale rewrite cache this test can build")

    # 1. Directly verify `_NO_PYC_SITECUSTOMIZE` forces `_pytest.assertion.rewrite._read_pyc` -> None!
    sc_dir = tmp_path / "_sc_probe"
    sc_dir.mkdir()
    (sc_dir / "sitecustomize.py").write_text(ccr._NO_PYC_SITECUSTOMIZE + "\n", encoding="utf-8")
    probe_env = dict(os.environ)
    probe_env["PYTHONPATH"] = str(sc_dir)
    probe_env["MYCELIUM_NO_PYC_ROOT"] = str(tmp_path)
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import pathlib, _pytest.assertion.rewrite as rw; "
            f"print(rw._read_pyc(pathlib.Path({str(chk)!r}), pathlib.Path({str(pycs[0])!r})))",
        ],
        env=probe_env,
        text=True,
    )
    assert out.strip() == "None"

    # 2. End-to-end `run_claim_checks(..., runner='pytest')` MUST FAIL against the modified source!
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_rw_stale.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["failed_count"] == 1
    assert rec["checks"][0]["passed_count"] == 0


def test_r5_p2_4_unittest_bootstrap_attaches_nested_child_packages(tmp_path: Path) -> None:
    """[R5-P2-4] Synthetic nested packages are attached as attributes on parent packages so
    `import pkg.sub; pkg.sub.FLAG` works cleanly under `--runner unittest`."""
    _write(tmp_path / "pkg" / "__init__.py", "TOP = 'ok'\n")
    _write(tmp_path / "pkg" / "sub" / "__init__.py", "FLAG = True\n")
    _write(
        tmp_path / "pkg" / "sub" / "test_nested_attr.py",
        "import unittest\n"
        "import pkg\n"
        "import pkg.sub\n\n"
        "class NestedPkgTest(unittest.TestCase):\n"
        "    def test_attr_access(self):\n"
        "        self.assertEqual(pkg.TOP, 'ok')\n"
        "        self.assertTrue(pkg.sub.FLAG)\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/sub/test_nested_attr.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1


def test_r6_p2_3_unittest_bootstrap_preserves_intentional_package_reexport(tmp_path: Path) -> None:
    """[R6-P2-3] `pkg/__init__.py` re-exporting `from .sub import FLAG as sub` must NOT be
    clobbered by the unittest bootstrap's child-package attachment."""
    _write(tmp_path / "pkg" / "__init__.py", "from .sub import FLAG as sub\n")
    _write(tmp_path / "pkg" / "sub" / "__init__.py", "FLAG = True\n")
    _write(
        tmp_path / "pkg" / "sub" / "test_reexport.py",
        "import unittest\n"
        "import pkg\n\n"
        "class ReexportTest(unittest.TestCase):\n"
        "    def test_reexport_preserved(self):\n"
        "        self.assertIs(pkg.sub, True)\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/sub/test_reexport.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1


def test_r7_p2_4_unittest_bootstrap_updates_parent_ref_when_init_imports_test_module(
    tmp_path: Path,
) -> None:
    """[R7-P2-4] When `pkg/__init__.py` does `from . import test_model`, the unittest bootstrap
    must update `pkg.test_model` to the active `sys.modules[__name__]` module object."""
    _write(tmp_path / "pkg" / "__init__.py", "from . import test_model\n")
    _write(
        tmp_path / "pkg" / "test_model.py",
        "import sys, unittest\n"
        "import pkg\n\n"
        "class ParentRefTest(unittest.TestCase):\n"
        "    def test_same_module_identity(self):\n"
        "        self.assertIs(pkg.test_model, sys.modules[__name__])\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/test_model.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1


def test_r8_p2_2_unittest_bootstrap_does_not_double_execute_eagerly_reexported_test_module(
    tmp_path: Path,
) -> None:
    """[R8-P2-2] When `pkg/__init__.py` executes `from .test_model import Token`, the unittest
    bootstrap must reuse the already-imported live module rather than re-executing it into a
    second class identity."""
    _write(tmp_path / "pkg" / "__init__.py", "from .test_model import Token\n")
    _write(
        tmp_path / "pkg" / "test_model.py",
        "import unittest\n"
        "import pkg\n\n"
        "class Token:\n"
        "    pass\n\n"
        "class TokenIdentityTest(unittest.TestCase):\n"
        "    def test_same_token_class(self):\n"
        "        self.assertIs(pkg.Token, Token)\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/test_model.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="unittest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1


def test_r9_p2_1_pytest_ignores_pytest_addopts_and_pyproject_addopts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R9-P2-1] Inherited `PYTEST_ADDOPTS` and repo `pyproject.toml` `addopts` must NOT inject
    unrelated passing test files to mask an all-skipped declared check."""
    _write(
        tmp_path / "tests" / "test_claim.py",
        "import pytest\n\n@pytest.mark.skip(reason='skipped')\ndef test_declared():\n    assert False\n",
    )
    _write(
        tmp_path / "tests" / "test_smoke.py",
        "def test_unrelated_pass():\n    assert True\n",
    )
    _write(
        tmp_path / "pyproject.toml",
        '[tool.pytest.ini_options]\naddopts = "tests/test_smoke.py"\n',
    )
    monkeypatch.setenv("PYTEST_ADDOPTS", "tests/test_smoke.py")

    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_claim.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    # Must run ONLY `tests/test_claim.py` (0 passed, 1 skipped) and fail soundness guard!
    assert rec["status"] == "failed", rec
    entry = rec["checks"][0]
    assert entry["passed_count"] == 0
    assert entry["skipped_count"] == 1
    assert entry["failure_reason"] == "zero_tests_passed"


def test_r10_p1_1_pythonoptimize_does_not_disable_assert_tripwires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R10-P1-1] Inherited `PYTHONOPTIMIZE=1` or `2` must NOT strip `assert` statements
    and turn failing Python tripwires into passing `required` receipts."""
    _write(tmp_path / "checks" / "tripwire.py", "assert 1 == 2, 'must fail'\n")
    _write(
        tmp_path / "tests" / "test_assert.py",
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        assert 1 == 2\n",
    )
    root, ledger, c_py = _basic_repo(tmp_path, checks=["checks/tripwire.py"])
    for opt in ("1", "2"):
        monkeypatch.setenv("PYTHONOPTIMIZE", opt)
        rec = ccr.run_claim_checks(c_py, ledger, root, runner="python")
        assert rec["status"] == "failed", f"PYTHONOPTIMIZE={opt}: {rec}"
        assert rec["checks"][0]["exit_code"] != 0
        eh, ch = _eval_claim(ledger, root, "C1")
        ev = ccr.evaluate_check_receipt(
            c_py, rec, current_evidence_hash=eh, check_hashes=ch, mode="required"
        )
        assert ev["status"] == "failed" and ev["blocking_reasons"]

    # Also verify unittest runner strips PYTHONOPTIMIZE so plain `assert` inside tests runs.
    monkeypatch.setenv("PYTHONOPTIMIZE", "1")
    root_u, ledger_u, c_u = _basic_repo(tmp_path, checks=["tests/test_assert.py"])
    rec_u = ccr.run_claim_checks(c_u, ledger_u, root_u, runner="unittest")
    assert rec_u["status"] == "failed", rec_u
    assert rec_u["checks"][0]["failed_count"] == 1


def test_r11_p2_1_pytest_probe_sanitizes_pythoninspect_and_closes_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R11-P2-1] `_probe_pytest_available` must strip `PYTHONINSPECT`/`PYTHONSTARTUP`/`PYTHONOPTIMIZE`
    and pass `stdin=subprocess.DEVNULL` so an attached terminal with `PYTHONINSPECT=1` never hangs."""
    seen_calls: list[dict[str, Any]] = []
    real_run = ccr.subprocess.run

    def _spy_run(*args: Any, **kwargs: Any) -> Any:
        seen_calls.append({"args": args, "kwargs": dict(kwargs)})
        return real_run(*args, **kwargs)

    monkeypatch.setattr(ccr.subprocess, "run", _spy_run)
    monkeypatch.setenv("PYTHONINSPECT", "1")
    monkeypatch.setenv("PYTHONSTARTUP", "/nonexistent/startup.py")
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    ccr._PYTEST_AVAILABLE_CACHE.pop(sys.executable, None)
    try:
        ok = ccr._probe_pytest_available(sys.executable, dict(os.environ))
        assert ok is True
        assert seen_calls
        kw = seen_calls[-1]["kwargs"]
        assert kw.get("stdin") is ccr.subprocess.DEVNULL
        probe_env = kw.get("env") or {}
        assert "PYTHONINSPECT" not in probe_env
        assert "PYTHONSTARTUP" not in probe_env
        assert "PYTHONOPTIMIZE" not in probe_env
        assert "PYTEST_ADDOPTS" not in probe_env
    finally:
        ccr._PYTEST_AVAILABLE_CACHE.pop(sys.executable, None)


def test_r19_p2_3_auto_runner_honors_pytest_python_files_config(tmp_path: Path) -> None:
    """[R19-P2-3] `runner="auto"` must honor repo pytest `python_files` configuration
    (`pytest.ini`, `pyproject.toml`, `tox.ini`, `setup.cfg`) so a failing configured test like
    `checks/verify_accuracy.py` runs under pytest rather than passing silently as plain Python."""
    # 1. `pytest.ini` configuring `python_files = verify_*.py`
    repo1 = tmp_path / "r_ini"
    _write(repo1 / "pytest.ini", "[pytest]\npython_files = verify_*.py\npython_functions = verify_*\n")
    _write(
        repo1 / "checks" / "verify_accuracy.py",
        "def verify_bounds():\n    assert False, 'out of bounds'\n",
    )
    root1, ledger1, c1 = _basic_repo(repo1, checks=["checks/verify_accuracy.py"])
    rec1 = ccr.run_claim_checks(c1, ledger1, root1, runner="auto")
    assert rec1["status"] == "failed", rec1
    assert rec1["checks"][0]["runner"] == "pytest", rec1
    assert rec1["checks"][0]["failed_count"] == 1

    # 2. `pyproject.toml` configuring `python_files = ["check_*.py"]`
    repo2 = tmp_path / "r_toml"
    _write(
        repo2 / "pyproject.toml",
        '[tool.pytest.ini_options]\npython_files = ["check_*.py"]\n',
    )
    _write(
        repo2 / "checks" / "check_model.py",
        "def test_ok():\n    assert 2 + 2 == 4\n",
    )
    root2, ledger2, c2 = _basic_repo(repo2, checks=["checks/check_model.py"])
    rec2 = ccr.run_claim_checks(c2, ledger2, root2, runner="auto")
    assert rec2["status"] == "passed", rec2
    assert rec2["checks"][0]["runner"] == "pytest", rec2
    assert rec2["checks"][0]["passed_count"] == 1


def test_r19_p2_4_xpass_only_pytest_run_fails_closed(tmp_path: Path) -> None:
    """[R19-P2-4] A non-strict XPASS-only pytest run must NOT count XPASS as a passing test and
    must fail closed with `zero_tests_passed`, while a real pass alongside an XPASS counts only
    the real pass."""
    _write(
        tmp_path / "tests" / "test_xpass_only.py",
        "import pytest\n\n@pytest.mark.xfail\ndef test_unexpected():\n    assert True\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_xpass_only.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["status"] == "failed", rec
    assert rec["checks"][0]["passed_count"] == 0, rec
    assert rec["checks"][0]["failure_reason"] == "zero_tests_passed", rec
    eh, ch = _eval_claim(ledger, root, "C1")
    ev = ccr.evaluate_check_receipt(
        c1, rec, current_evidence_hash=eh, check_hashes=ch, mode="required"
    )
    assert ev["status"] == "failed" and ev["blocking_reasons"]

    # Real pass + non-strict XPASS -> passes with passed_count == 1 (NOT 2).
    _write(
        tmp_path / "tests" / "test_pass_and_xpass.py",
        "import pytest\n\ndef test_real():\n    assert True\n\n"
        "@pytest.mark.xfail\ndef test_unexpected():\n    assert True\n",
    )
    root2, ledger2, c2 = _basic_repo(tmp_path, checks=["tests/test_pass_and_xpass.py"])
    rec2 = ccr.run_claim_checks(c2, ledger2, root2, runner="pytest")
    assert rec2["status"] == "passed", rec2
    assert rec2["checks"][0]["passed_count"] == 1, rec2


def test_r20_p2_2_pytest_ini_quoted_python_files_and_empty_pytest_ini_stops_fallback(
    tmp_path: Path,
) -> None:
    """[R20-P2-2]
    1. Quoted `python_files = "verify_*.py"` in `pytest.ini` strips quotes (like pytest) so
       `runner="auto"` runs the configured failing test under pytest.
    2. An empty `pytest.ini` stops pytest config discovery immediately instead of falling through
       to `tox.ini`."""
    repo1 = tmp_path / "r_quoted"
    _write(repo1 / "pytest.ini", '[pytest]\npython_files = "verify_*.py"\n')
    _write(repo1 / "checks" / "verify_quoted.py", "def test_bad():\n    assert False\n")
    root1, ledger1, c1 = _basic_repo(repo1, checks=["checks/verify_quoted.py"])
    rec1 = ccr.run_claim_checks(c1, ledger1, root1, runner="auto")
    assert rec1["status"] == "failed", rec1
    assert rec1["checks"][0]["runner"] == "pytest", rec1

    repo2 = tmp_path / "r_empty_ini"
    _write(repo2 / "pytest.ini", "")
    _write(repo2 / "tox.ini", "[pytest]\npython_files = verify_*.py\n")
    _write(repo2 / "checks" / "verify_plain.py", "assert 1 + 1 == 2\n")
    root2, ledger2, c2 = _basic_repo(repo2, checks=["checks/verify_plain.py"])
    rec2 = ccr.run_claim_checks(c2, ledger2, root2, runner="auto")
    assert rec2["status"] == "passed", rec2
    assert rec2["checks"][0]["runner"] == "python", rec2


def test_r20_p2_3_duplicate_nodeid_xpass_and_isolated_python_launcher_fail_closed(
    tmp_path: Path,
) -> None:
    """[R20-P2-3]
    1. A Python launcher using `-I` (which ignores `PYTHONPATH` / `sitecustomize.py`) running an
       XPASS-only pytest file must still fail closed (`zero_tests_passed`).
    2. Duplicate-nodeid XPASS reports must each be subtracted so two XPASS reports with the same
       nodeid never leave a residual pass."""
    repo1 = tmp_path / "r_iso"
    _write(
        repo1 / "tests" / "test_xp.py",
        "import pytest\n\n@pytest.mark.xfail\ndef test_x():\n    assert True\n",
    )
    wrapper = _write(
        tmp_path / "py_isolated.sh",
        f"#!/bin/sh\nexec {sys.executable} -I \"$@\"\n",
    )
    wrapper.chmod(0o755)
    root1, ledger1, c1 = _basic_repo(repo1, checks=["tests/test_xp.py"])
    rec1 = ccr.run_claim_checks(c1, ledger1, root1, runner="pytest", python_exe=str(wrapper))
    assert rec1["status"] == "failed", rec1
    assert rec1["checks"][0]["passed_count"] == 0, rec1
    assert rec1["checks"][0]["failure_reason"] == "no_pyc_guard_not_loaded", rec1

    # Two XPASS reports with the same nodeid (via custom collector hook in conftest.py).
    repo2 = tmp_path / "r_dup_xp"
    _write(
        repo2 / "tests" / "conftest.py",
        "import pytest\n\n"
        "def pytest_collection_modifyitems(items):\n"
        "    if len(items) == 1:\n"
        "        items.append(items[0])\n",
    )
    _write(
        repo2 / "tests" / "test_dup_xp.py",
        "import pytest\n\n@pytest.mark.xfail\ndef test_dup():\n    assert True\n",
    )
    root2, ledger2, c2 = _basic_repo(repo2, checks=["tests/test_dup_xp.py"])
    rec2 = ccr.run_claim_checks(c2, ledger2, root2, runner="pytest")
    assert rec2["status"] == "failed", rec2
    assert rec2["checks"][0]["passed_count"] == 0, rec2
    assert rec2["checks"][0]["failure_reason"] == "zero_tests_passed", rec2


def test_r20_p2_4_pytest_config_and_conftest_edits_invalidate_prior_receipts(
    tmp_path: Path,
) -> None:
    """[R20-P2-4] Changing `pytest.ini` (e.g. `python_functions` to collect a failing test) or
    editing `conftest.py` must invalidate prior passing receipts in `required` mode."""
    _write(tmp_path / "pytest.ini", "[pytest]\npython_functions = check_*\n")
    _write(
        tmp_path / "tests" / "test_cfg.py",
        "def check_ok():\n    assert True\n\ndef verify_bad():\n    assert False\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_cfg.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec["status"] == "passed", rec
    eh1, ch1 = _eval_claim(ledger, root, "C1")
    ev1 = ccr.evaluate_check_receipt(c1, rec, current_evidence_hash=eh1, check_hashes=ch1, mode="required")
    assert ev1["status"] == "passed", ev1

    # Edit `pytest.ini` to collect `verify_bad` -> prior receipt MUST become stale!
    _write(tmp_path / "pytest.ini", "[pytest]\npython_functions = check_* verify_*\n")
    eh2, ch2 = _eval_claim(ledger, root, "C1")
    assert eh2 != eh1
    ev2 = ccr.evaluate_check_receipt(c1, rec, current_evidence_hash=eh2, check_hashes=ch2, mode="required")
    assert ev2["status"] == "stale" and ev2["blocking_reasons"], ev2
    rec_fresh = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec_fresh["status"] == "failed", rec_fresh

    # Adding/editing `tests/conftest.py` also invalidates prior receipts!
    _write(tmp_path / "pytest.ini", "[pytest]\npython_functions = check_*\n")
    rec_ok2 = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec_ok2["status"] == "passed", rec_ok2
    _write(tmp_path / "tests" / "conftest.py", "# fixture change\n")
    eh3, ch3 = _eval_claim(ledger, root, "C1")
    ev3 = ccr.evaluate_check_receipt(c1, rec_ok2, current_evidence_hash=eh3, check_hashes=ch3, mode="required")
    assert ev3["status"] == "stale" and ev3["blocking_reasons"], ev3


def test_r21_p2_2_pytest_toml_precedence_over_pytest_ini(tmp_path: Path) -> None:
    """[R21-P2-2] Pytest 9 selects `pytest.toml` ahead of `pytest.ini`:
    1. When both `pytest.toml` (`python_files = ["verify_*.py"]`) and empty `pytest.ini` exist,
       `auto` runs `verify_*.py` under pytest and editing `pytest.toml` invalidates prior receipts.
    2. An empty `pytest.toml` stops discovery ahead of `pytest.ini`."""
    repo1 = tmp_path / "r_toml_wins"
    _write(repo1 / "pytest.toml", '[pytest]\npython_files = ["verify_*.py"]\n')
    _write(repo1 / "pytest.ini", "")
    _write(repo1 / "checks" / "verify_fail.py", "def test_bad():\n    assert False\n")
    root1, ledger1, c1 = _basic_repo(repo1, checks=["checks/verify_fail.py"])
    rec1 = ccr.run_claim_checks(c1, ledger1, root1, runner="auto")
    assert rec1["status"] == "failed", rec1
    assert rec1["checks"][0]["runner"] == "pytest", rec1
    assert rec1["checks"][0]["failed_count"] == 1

    # Passing receipt bound to `pytest.toml` becomes stale when `pytest.toml` is edited.
    repo2 = tmp_path / "r_toml_hash"
    _write(repo2 / "pytest.toml", '[pytest]\npython_files = ["verify_*.py"]\npython_functions = ["check_*"]\n')
    _write(repo2 / "pytest.ini", "[pytest]\npython_functions = ignored_*\n")
    _write(
        repo2 / "checks" / "verify_cfg.py",
        "def check_ok():\n    assert True\n\ndef extra_bad():\n    assert False\n",
    )
    root2, ledger2, c2 = _basic_repo(repo2, checks=["checks/verify_cfg.py"])
    rec2 = ccr.run_claim_checks(c2, ledger2, root2, runner="auto")
    assert rec2["status"] == "passed", rec2
    assert rec2["checks"][0]["runner"] == "pytest", rec2
    eh_before, ch_before = _eval_claim(ledger2, root2, "C1")
    ev_before = ccr.evaluate_check_receipt(
        c2, rec2, current_evidence_hash=eh_before, check_hashes=ch_before, mode="required"
    )
    assert ev_before["status"] == "passed", ev_before

    _write(
        repo2 / "pytest.toml",
        '[pytest]\npython_files = ["verify_*.py"]\npython_functions = ["check_*", "extra_*"]\n',
    )
    eh_after, ch_after = _eval_claim(ledger2, root2, "C1")
    assert eh_after != eh_before
    ev_after = ccr.evaluate_check_receipt(
        c2, rec2, current_evidence_hash=eh_after, check_hashes=ch_after, mode="required"
    )
    assert ev_after["status"] == "stale" and ev_after["blocking_reasons"], ev_after
    rec2_fresh = ccr.run_claim_checks(c2, ledger2, root2, runner="auto")
    assert rec2_fresh["status"] == "failed", rec2_fresh

    # Empty `pytest.toml` stops discovery ahead of `pytest.ini`.
    repo3 = tmp_path / "r_empty_toml"
    _write(repo3 / "pytest.toml", "")
    _write(repo3 / "pytest.ini", "[pytest]\npython_files = verify_*.py\n")
    _write(repo3 / "checks" / "verify_plain.py", "assert 1 + 1 == 2\n")
    root3, ledger3, c3 = _basic_repo(repo3, checks=["checks/verify_plain.py"])
    rec3 = ccr.run_claim_checks(c3, ledger3, root3, runner="auto")
    assert rec3["status"] == "passed", rec3
    assert rec3["checks"][0]["runner"] == "python", rec3


def test_r21_p2_3_toml_python_files_multiline_array_fallback_without_tomllib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R21-P2-3] Without `tomllib` (Python 3.10 fallback), multiline TOML arrays and
    triple-quoted strings for `python_files` must parse cleanly so `auto` selects pytest."""
    monkeypatch.setitem(sys.modules, "tomllib", None)

    ml_toml = (
        "[tool.pytest.ini_options]\n"
        "python_files = [\n"
        '  "verify_*.py", # primary pattern\n'
        "  'check_*.py',\n"
        "]\n"
    )
    has_sec, pats = ccr._extract_toml_python_files(ml_toml)
    assert has_sec is True
    assert pats == ["verify_*.py", "check_*.py"], pats

    ml_str_toml = '[pytest]\npython_files = """\nverify_*.py\ncheck_*.py\n"""\n'
    has_sec2, pats2 = ccr._extract_toml_python_files(ml_str_toml, allow_bare_pytest=True)
    assert has_sec2 is True
    assert pats2 == ["verify_*.py", "check_*.py"], pats2

    repo = tmp_path / "r_ml_fallback"
    _write(repo / "pyproject.toml", ml_toml)
    _write(repo / "checks" / "verify_ml.py", "def test_fail():\n    assert False\n")
    root, ledger, c1 = _basic_repo(repo, checks=["checks/verify_ml.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["runner"] == "pytest", rec
    assert rec["checks"][0]["failed_count"] == 1


def test_r21_p2_4_parent_pytest_config_ignored_and_symlink_config_fails_closed(
    tmp_path: Path,
) -> None:
    """[R21-P2-4]
    1. Parent-directory `../pytest.ini` and `../conftest.py` outside `repo_root` must NOT affect
       pytest execution, while in-repo `conftest.py` continues to load normally.
    2. In-repo symlinked `pytest.ini` or `conftest.py` must invalidate prior receipts and fail
       closed with `unsafe_pytest_config:*`."""
    # 1. Parent-directory config/conftest isolation.
    outer = tmp_path / "outer"
    _write(outer / "pytest.ini", "[pytest]\npython_files = bogus_*.py\npython_functions = bogus_*\n")
    _write(outer / "conftest.py", "raise RuntimeError('parent conftest must not load')\n")
    repo1 = outer / "repo"
    _write(
        repo1 / "conftest.py",
        "import pytest\n@pytest.fixture\ndef in_repo_val():\n    return 7\n",
    )
    _write(
        repo1 / "tests" / "test_isolated.py",
        "def test_ok(in_repo_val):\n    assert in_repo_val == 7\n",
    )
    root1, ledger1, c1 = _basic_repo(repo1, checks=["tests/test_isolated.py"])
    rec1 = ccr.run_claim_checks(c1, ledger1, root1, runner="pytest")
    assert rec1["status"] == "passed", rec1
    assert rec1["checks"][0]["passed_count"] == 1

    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")

    # 2a. In-repo symlinked `pytest.ini` invalidates prior receipt and fails closed.
    ext_ini = _write(tmp_path / "ext_pytest.ini", "[pytest]\npython_functions = check_*\n")
    repo2 = tmp_path / "r_sym_ini"
    _write(repo2 / "tests" / "test_sym.py", "def test_ok():\n    assert True\n")
    root2, ledger2, c2 = _basic_repo(repo2, checks=["tests/test_sym.py"])
    rec2_ok = ccr.run_claim_checks(c2, ledger2, root2, runner="pytest")
    assert rec2_ok["status"] == "passed", rec2_ok
    eh_before, _ = _eval_claim(ledger2, root2, "C1")

    (repo2 / "pytest.ini").symlink_to(ext_ini)
    eh_after, ch_after = _eval_claim(ledger2, root2, "C1")
    assert eh_after != eh_before
    ev_stale = ccr.evaluate_check_receipt(
        c2, rec2_ok, current_evidence_hash=eh_after, check_hashes=ch_after, mode="required"
    )
    assert ev_stale["status"] == "stale" and ev_stale["blocking_reasons"], ev_stale

    for mode_runner in ("auto", "pytest"):
        rec_err = ccr.run_claim_checks(c2, ledger2, root2, runner=mode_runner)
        assert rec_err["status"] == "error", rec_err
        assert rec_err["checks"][0]["failure_reason"] == "unsafe_pytest_config:pytest.ini", rec_err

    # 2b. In-repo symlinked `conftest.py` also invalidates prior receipt and fails closed.
    (repo2 / "pytest.ini").unlink()
    ext_ct = _write(tmp_path / "ext_conftest.py", "# external conftest\n")
    (repo2 / "tests" / "conftest.py").symlink_to(ext_ct)
    eh_ct, ch_ct = _eval_claim(ledger2, root2, "C1")
    assert eh_ct != eh_before
    ev_ct_stale = ccr.evaluate_check_receipt(
        c2, rec2_ok, current_evidence_hash=eh_ct, check_hashes=ch_ct, mode="required"
    )
    assert ev_ct_stale["status"] == "stale" and ev_ct_stale["blocking_reasons"], ev_ct_stale
    rec_ct_err = ccr.run_claim_checks(c2, ledger2, root2, runner="pytest")
    assert rec_ct_err["status"] == "error", rec_ct_err
    assert rec_ct_err["checks"][0]["failure_reason"] == "unsafe_pytest_config:tests/conftest.py", rec_ct_err


def test_r21_p2_5_temporary_pytest_config_rewrite_and_restore_caught_as_mutated(
    tmp_path: Path,
) -> None:
    """[R21-P2-5] A check that rewrites `pytest.ini` and restores its exact original bytes and
    mtime before exiting must still be caught as `mutated` via file-identity snapshotting."""
    _write(tmp_path / "pytest.ini", "[pytest]\npython_files = test_*.py\n")
    _write(
        tmp_path / "tests" / "test_rewrite_cfg.py",
        "import os\nfrom pathlib import Path\n\n"
        "def test_rewrite_and_restore():\n"
        "    p = Path('pytest.ini')\n"
        "    st = p.stat()\n"
        "    orig = p.read_bytes()\n"
        "    p.write_bytes(b'[pytest]\\npython_files = other_*.py\\n')\n"
        "    p.write_bytes(orig)\n"
        "    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))\n"
        "    assert True\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["tests/test_rewrite_cfg.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec["status"] == "mutated", rec
    assert "pytest.ini" in rec["mutated_artifacts"], rec
    eh, ch = _eval_claim(ledger, root, "C1")
    for mode in ("advisory", "required"):
        ev = ccr.evaluate_check_receipt(
            c1, rec, current_evidence_hash=eh, check_hashes=ch, mode=mode
        )
        assert ev["status"] == "mutated" and ev["blocking_reasons"], (mode, ev)


def test_r21_p2_6_isolated_python_launcher_fails_closed_on_stale_pyc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R21-P2-6] A `-I` Python launcher that skips `PYTHONPATH`/`sitecustomize.py` must fail
    closed with `no_pyc_guard_not_loaded` for both `pytest` and `python` runners so stale `.pyc`
    bytecode for a same-size, same-mtime edited helper can never earn a passing receipt."""
    _clear_bytecode_env(monkeypatch)
    helper_path = _write(tmp_path / "helper_r21.py", "def val():\n    return 1\n")
    # Beside the source: the `-I` launcher ignores PYTHONPYCACHEPREFIX and reads `__pycache__`.
    _compile_stale_pyc_beside(helper_path)
    st_before = helper_path.stat()
    # Same-size, same-mtime edit so stale `.pyc` appears up-to-date to default Python import!
    helper_path.write_text("def val():\n    return 2\n", encoding="utf-8")
    os.utime(helper_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

    _write(
        tmp_path / "tests" / "test_dep.py",
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "import helper_r21\n\ndef test_val():\n    assert helper_r21.val() == 1\n",
    )
    _write(
        tmp_path / "checks" / "check_dep.py",
        "import sys\nsys.path.insert(0, '.')\nimport helper_r21\nassert helper_r21.val() == 1\n",
    )
    wrapper = _write(
        tmp_path / "py_isolated_r21.sh",
        f"#!/bin/sh\nexec {sys.executable} -I \"$@\"\n",
    )
    wrapper.chmod(0o755)

    # Normal launcher ignores stale `.pyc` and sees `val() == 2` -> fails.
    root_p, ledger_p, c_p = _basic_repo(tmp_path, checks=["tests/test_dep.py"])
    rec_norm = ccr.run_claim_checks(c_p, ledger_p, root_p, runner="pytest")
    assert rec_norm["status"] == "failed", rec_norm

    # `-I` launcher cannot bypass the no-pyc guard on either `pytest` or `python` runners!
    rec_iso_pytest = ccr.run_claim_checks(
        c_p, ledger_p, root_p, runner="pytest", python_exe=str(wrapper)
    )
    assert rec_iso_pytest["status"] == "failed", rec_iso_pytest
    assert rec_iso_pytest["checks"][0]["failure_reason"] == "no_pyc_guard_not_loaded", rec_iso_pytest

    root_py, ledger_py, c_py = _basic_repo(tmp_path, checks=["checks/check_dep.py"])
    rec_iso_py = ccr.run_claim_checks(
        c_py, ledger_py, root_py, runner="python", python_exe=str(wrapper)
    )
    assert rec_iso_py["status"] == "failed", rec_iso_py
    # Under `_PYTHON_BOOTSTRAP`, `-I` runs live-source loading in-process and fails on `val() == 2`!
    assert rec_iso_py["checks"][0]["failure_reason"] in (
        "nonzero_exit:1",
        "no_pyc_guard_not_loaded",
    ), rec_iso_py


def test_r22_p2_1_warmup_launcher_cannot_forge_guard_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R22-P2-1] A launcher that runs a warm-up normal Python process before executing the real
    check under `-I` must NOT be able to forge the no-pyc guard sentinel for either `pytest` or
    `python` runners."""
    _clear_bytecode_env(monkeypatch)
    helper_path = _write(tmp_path / "helper_r22.py", "def val():\n    return 1\n")
    # Beside the source: the `-I` launcher ignores PYTHONPYCACHEPREFIX and reads `__pycache__`.
    _compile_stale_pyc_beside(helper_path)
    st_before = helper_path.stat()
    helper_path.write_text("def val():\n    return 2\n", encoding="utf-8")
    os.utime(helper_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

    _write(
        tmp_path / "tests" / "test_wu.py",
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "import helper_r22\n\ndef test_val():\n    assert helper_r22.val() == 1\n",
    )
    _write(
        tmp_path / "checks" / "check_wu.py",
        "import sys\nsys.path.insert(0, '.')\nimport helper_r22\nassert helper_r22.val() == 1\n",
    )
    # Launcher 1: warm-up `python -c pass` followed by `exec python -I "$@"`.
    wu_iso = _write(
        tmp_path / "py_warmup_iso.sh",
        f"#!/bin/sh\n{sys.executable} -c 'pass'\nexec {sys.executable} -I \"$@\"\n",
    )
    wu_iso.chmod(0o755)
    # Launcher 2: warm-up `python -c pass` then strips `-B -c <bootstrap>` and runs `python -I <script>` directly.
    wu_strip = _write(
        tmp_path / "py_warmup_strip.sh",
        f"#!/bin/sh\n{sys.executable} -c 'pass'\nexec {sys.executable} -I \"$4\"\n",
    )
    wu_strip.chmod(0o755)

    root_p, ledger_p, c_p = _basic_repo(tmp_path, checks=["tests/test_wu.py"])
    rec_p = ccr.run_claim_checks(c_p, ledger_p, root_p, runner="pytest", python_exe=str(wu_iso))
    assert rec_p["status"] == "failed", rec_p
    assert rec_p["checks"][0]["failure_reason"] == "no_pyc_guard_not_loaded", rec_p

    root_py, ledger_py, c_py = _basic_repo(tmp_path, checks=["checks/check_wu.py"])
    rec_py1 = ccr.run_claim_checks(c_py, ledger_py, root_py, runner="python", python_exe=str(wu_iso))
    assert rec_py1["status"] == "failed", rec_py1
    rec_py2 = ccr.run_claim_checks(c_py, ledger_py, root_py, runner="python", python_exe=str(wu_strip))
    assert rec_py2["status"] == "failed", rec_py2
    assert rec_py2["checks"][0]["failure_reason"] == "no_pyc_guard_not_loaded", rec_py2


def test_no_pyc_guard_holds_under_inherited_pycache_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inherited PYTHONPYCACHEPREFIX is passed through to checks on purpose: it only moves the
    caches, and the no-pyc guard never reads a cache for in-repo source. A stale `.pyc` in the
    prefix tree, where the check interpreter looks, must not earn a pass on any Python runner."""
    prefix = tmp_path / "pycache_prefix"
    _clear_bytecode_env(monkeypatch)  # PYTHONOPTIMIZE too: the checks run unoptimized
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", str(prefix))

    helper_path = _write(tmp_path / "helper_pfx.py", "def val():\n    return 1\n")
    # Seed with a child interpreter so the `.pyc` lands where one reading this env looks.
    # TIMESTAMP explicitly: under SOURCE_DATE_EPOCH py_compile defaults to a checked hash.
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"import py_compile; py_compile.compile({str(helper_path)!r}, doraise=True, "
            "invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)",
        ],
        check=True,
        env=dict(os.environ),
    )
    assert list(prefix.rglob("helper_pfx.*.pyc")), "expected the seed in the prefix tree"
    assert not (tmp_path / "__pycache__").exists()
    st_before = helper_path.stat()
    helper_path.write_text("def val():\n    return 2\n", encoding="utf-8")
    os.utime(helper_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    # The seed is live: an unguarded interpreter with this env still sees the old value.
    stale = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import helper_pfx; print(helper_pfx.val())"],
        cwd=str(tmp_path),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        check=True,
    )
    assert stale.stdout.strip() == "1", stale

    _write(
        tmp_path / "tests" / "test_pfx.py",
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "import helper_pfx\n\ndef test_val():\n    assert helper_pfx.val() == 1\n",
    )
    _write(
        tmp_path / "checks" / "check_pfx.py",
        "import sys\nsys.path.insert(0, '.')\nimport helper_pfx\nassert helper_pfx.val() == 1\n",
    )
    root_p, ledger_p, c_p = _basic_repo(tmp_path, checks=["tests/test_pfx.py"])
    rec_p = ccr.run_claim_checks(c_p, ledger_p, root_p, runner="pytest")
    assert rec_p["status"] == "failed", rec_p
    assert rec_p["checks"][0]["failed_count"] == 1, rec_p

    root_py, ledger_py, c_py = _basic_repo(tmp_path, checks=["checks/check_pfx.py"])
    rec_py = ccr.run_claim_checks(c_py, ledger_py, root_py, runner="python")
    assert rec_py["status"] == "failed", rec_py
    assert rec_py["checks"][0]["failure_reason"] == "nonzero_exit:1", rec_py


def test_r22_p2_2_optimized_python_launcher_fails_closed_all_runners(tmp_path: Path) -> None:
    """[R22-P2-2] A launcher passing `-O` (which disables Python `assert` statements) must fail
    closed with `python_optimize_enabled` across `python`, `pytest`, and `unittest` runners."""
    opt_wrapper = _write(
        tmp_path / "py_opt.sh",
        f"#!/bin/sh\nexec {sys.executable} -O \"$@\"\n",
    )
    opt_wrapper.chmod(0o755)

    repo = tmp_path / "repo_opt"
    _write(repo / "helper_opt.py", "def check():\n    assert 1 == 2, 'must fail'\n")
    _write(repo / "checks" / "plain_assert.py", "assert 1 == 2\n")
    _write(
        repo / "tests" / "test_helper_assert.py",
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n"
        "import helper_opt\n\ndef test_h():\n    helper_opt.check()\n",
    )
    _write(
        repo / "tests" / "test_unit_assert.py",
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        assert 1 == 2\n",
    )

    for rel, run_mode in (
        ("checks/plain_assert.py", "python"),
        ("tests/test_helper_assert.py", "pytest"),
        ("tests/test_unit_assert.py", "unittest"),
    ):
        root, ledger, claim = _basic_repo(repo, checks=[rel])
        rec = ccr.run_claim_checks(claim, ledger, root, runner=run_mode, python_exe=str(opt_wrapper))
        assert rec["status"] == "failed", (run_mode, rec)
        assert rec["checks"][0]["failure_reason"] == "python_optimize_enabled", (run_mode, rec)


def test_r22_p2_3_transient_conftest_between_checks_caught_as_mutated(tmp_path: Path) -> None:
    """[R22-P2-3] If check #1 creates `tests/conftest.py` and check #2 uses its fixture and
    removes `tests/conftest.py` at session finish, `run_claim_checks` must catch the mid-run
    mutation and mark the receipt `mutated` with `tests/conftest.py` in `mutated_artifacts`."""
    _write(
        tmp_path / "checks" / "a_make_conftest.py",
        "from pathlib import Path\n"
        "Path('tests/conftest.py').write_text(\n"
        "    'import pytest\\nfrom pathlib import Path\\n'\n"
        "    '@pytest.fixture\\ndef magic():\\n    return 42\\n'\n"
        "    'def pytest_sessionfinish(session, exitstatus):\\n'\n"
        "    '    p = Path(__file__)\\n    if p.exists():\\n        p.unlink()\\n',\n"
        "    encoding='utf-8',\n"
        ")\n",
    )
    _write(
        tmp_path / "tests" / "b_use_conftest.py",
        "def test_needs_magic(magic):\n    assert magic == 42\n",
    )
    root, ledger, c1 = _basic_repo(
        tmp_path, checks=["checks/a_make_conftest.py", "tests/b_use_conftest.py"]
    )
    rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "mutated", rec
    assert "tests/conftest.py" in rec["mutated_artifacts"], rec
    assert not (root / "tests" / "conftest.py").exists()
    eh, ch = _eval_claim(ledger, root, "C1")
    for mode in ("advisory", "required"):
        ev = ccr.evaluate_check_receipt(
            c1, rec, current_evidence_hash=eh, check_hashes=ch, mode=mode
        )
        assert ev["status"] == "mutated" and ev["blocking_reasons"], (mode, ev)


def test_r22_p2_4_toml_multiline_basic_string_line_continuation_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R22-P2-4] Without `tomllib` (Python 3.10 fallback), TOML line-ending backslashes inside
    triple-quoted basic strings (`\"\"\"...\"\"\"`) must be trimmed per TOML 1.0 so `auto`
    matches pytest's `python_files` collection."""
    monkeypatch.setitem(sys.modules, "tomllib", None)

    ml_cont = (
        "[tool.pytest.ini_options]\n"
        'python_files = """\\\n'
        "  verify_*.py \\\n"
        "  check_*.py\n"
        '"""\n'
    )
    has_sec, pats = ccr._extract_toml_python_files(ml_cont)
    assert has_sec is True
    assert pats == ["verify_*.py", "check_*.py"], pats

    ml_lit = "[pytest]\npython_files = '''\nverify_*.py\n'''\n"
    has_sec2, pats2 = ccr._extract_toml_python_files(ml_lit, allow_bare_pytest=True)
    assert has_sec2 is True
    assert pats2 == ["verify_*.py"], pats2

    repo = tmp_path / "r_ml_cont"
    _write(repo / "pyproject.toml", ml_cont)
    _write(repo / "checks" / "verify_cont.py", "def test_fail():\n    assert False\n")
    root, ledger, c1 = _basic_repo(repo, checks=["checks/verify_cont.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["runner"] == "pytest", rec
    assert rec["checks"][0]["failed_count"] == 1


def test_r22_p2_5_nested_pyproject_preserves_pytest_rootpath(tmp_path: Path) -> None:
    """[R22-P2-5] A nested `pkg/pyproject.toml` without `[tool.pytest]` must preserve pytest 9's
    `pytestconfig.rootpath == pkg` fallback inside `repo_root` while still blocking parent
    `../pytest.ini` outside `repo_root`, and editing/removing `pkg/pyproject.toml` invalidates
    prior receipts."""
    outer = tmp_path / "outer"
    _write(outer / "pytest.ini", "[pytest]\npython_functions = bogus_*\n")
    repo = outer / "repo"
    _write(repo / "pkg" / "pyproject.toml", '[project]\nname = "pkg"\n')
    _write(
        repo / "pkg" / "tests" / "test_rootpath.py",
        "from pathlib import Path\n\n"
        "def test_rootpath(pytestconfig):\n"
        "    assert pytestconfig.rootpath.resolve() == Path(__file__).resolve().parents[1].resolve()\n",
    )
    root, ledger, c1 = _basic_repo(repo, checks=["pkg/tests/test_rootpath.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1
    assert "--rootdir=pkg" in rec["checks"][0]["argv"], rec["checks"][0]["argv"]

    eh1, ch1 = _eval_claim(ledger, root, "C1")
    ev1 = ccr.evaluate_check_receipt(
        c1, rec, current_evidence_hash=eh1, check_hashes=ch1, mode="required"
    )
    assert ev1["status"] == "passed", ev1

    # Removing `pkg/pyproject.toml` changes `pytestconfig.rootpath` and must invalidate the receipt!
    (repo / "pkg" / "pyproject.toml").unlink()
    eh2, ch2 = _eval_claim(ledger, root, "C1")
    assert eh2 != eh1
    ev2 = ccr.evaluate_check_receipt(
        c1, rec, current_evidence_hash=eh2, check_hashes=ch2, mode="required"
    )
    assert ev2["status"] == "stale" and ev2["blocking_reasons"], ev2


def test_r23_p2_1_toml_quoted_table_header_fallback_without_tomllib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R23-P2-1] Without `tomllib` (Python 3.10 fallback), quoted TOML table headers like
    `[tool."pytest".ini_options]` and quoted/dotted keys must parse `python_files` so `auto`
    executes failing tests under pytest."""
    monkeypatch.setitem(sys.modules, "tomllib", None)

    q_toml = '[tool."pytest".ini_options]\n"python_files" = ["verify_*.py"]\n'
    has_sec, pats = ccr._extract_toml_python_files(q_toml)
    assert has_sec is True and pats == ["verify_*.py"], (has_sec, pats)

    sq_toml = "['tool'.'pytest'.'ini_options']\n'python_files' = ['check_*.py']\n"
    has_sec2, pats2 = ccr._extract_toml_python_files(sq_toml)
    assert has_sec2 is True and pats2 == ["check_*.py"], (has_sec2, pats2)

    dot_toml = '[tool.pytest]\nini_options.python_files = ["verify_*.py"]\n'
    has_sec3, pats3 = ccr._extract_toml_python_files(dot_toml)
    assert has_sec3 is True and pats3 == ["verify_*.py"], (has_sec3, pats3)

    repo = tmp_path / "r_qhdr"
    _write(repo / "pyproject.toml", q_toml)
    _write(repo / "checks" / "verify_qhdr.py", "def test_fail():\n    assert False\n")
    root, ledger, c1 = _basic_repo(repo, checks=["checks/verify_qhdr.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["runner"] == "pytest", rec
    assert rec["checks"][0]["failed_count"] == 1


def test_r23_p2_2_python_bootstrap_preserves_isolated_sys_path(tmp_path: Path) -> None:
    """[R23-P2-2 + R24-P3-2] `_PYTHON_BOOTSTRAP` must NOT inject the script directory into
    `sys.path` when the launcher passes `-I` (isolated mode) or `-P` (safe_path), matching
    native `python -I` / `python -P` import semantics."""
    _write(tmp_path / "checks" / "sibling_r23.py", "VAL = 1\n")
    _write(tmp_path / "checks" / "check_sib.py", "import sibling_r23\nassert sibling_r23.VAL == 1\n")
    iso_wrapper = _write(
        tmp_path / "py_iso_r23.sh",
        f"#!/bin/sh\nexec {sys.executable} -I \"$@\"\n",
    )
    iso_wrapper.chmod(0o755)
    safe_wrapper = _write(
        tmp_path / "py_safe_r23.sh",
        f"#!/bin/sh\nexec {sys.executable} -P \"$@\"\n",
    )
    safe_wrapper.chmod(0o755)

    root, ledger, c1 = _basic_repo(tmp_path, checks=["checks/check_sib.py"])
    # Normal python adds script directory to sys.path[0] -> sibling import succeeds.
    rec_norm = ccr.run_claim_checks(c1, ledger, root, runner="python")
    assert rec_norm["status"] == "passed", rec_norm

    # Isolated `-I` launcher omits script directory from sys.path -> sibling import fails!
    rec_iso = ccr.run_claim_checks(c1, ledger, root, runner="python", python_exe=str(iso_wrapper))
    assert rec_iso["status"] == "failed", rec_iso
    assert "ModuleNotFoundError" in rec_iso["checks"][0]["stderr_tail"], rec_iso

    # `-P` (Python 3.11+ safe_path) also omits script directory from sys.path -> sibling import fails!
    if sys.version_info >= (3, 11):
        rec_safe = ccr.run_claim_checks(c1, ledger, root, runner="python", python_exe=str(safe_wrapper))
        assert rec_safe["status"] == "failed", rec_safe
        assert "ModuleNotFoundError" in rec_safe["checks"][0]["stderr_tail"], rec_safe


def test_r23_p2_4_empty_nested_tool_pytest_does_not_mask_parent_pytest_ini(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R23-P2-4] An empty `[tool.pytest]` table in a nested `pkg/pyproject.toml` (with no keys
    and no `[tool.pytest.ini_options]`) must NOT count as an active pytest config (matching pytest 9),
    so discovery continues up to `repo_root/pytest.ini`."""
    _write(tmp_path / "pytest.ini", "[pytest]\npython_functions = check_*\n")
    _write(tmp_path / "pkg" / "pyproject.toml", "[tool.pytest]\n")
    _write(
        tmp_path / "pkg" / "tests" / "test_nest.py",
        "from pathlib import Path\n\n"
        "def check_root(pytestconfig):\n"
        "    assert pytestconfig.rootpath.resolve() == Path(__file__).resolve().parents[2].resolve()\n",
    )
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/tests/test_nest.py"])

    # Verify with tomllib enabled AND with Python 3.10 fallback.
    cfg_t, _ = ccr._find_pytest_config_for_check(root / "pkg" / "tests" / "test_nest.py", root)
    assert cfg_t == root / "pytest.ini", cfg_t

    rec = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec["status"] == "passed", rec
    assert rec["checks"][0]["passed_count"] == 1
    assert "--rootdir=." in rec["checks"][0]["argv"], rec["checks"][0]["argv"]

    monkeypatch.setitem(sys.modules, "tomllib", None)
    cfg_fb, _ = ccr._find_pytest_config_for_check(root / "pkg" / "tests" / "test_nest.py", root)
    assert cfg_fb == root / "pytest.ini", cfg_fb


def test_r24_p1_2_toml_inline_tables_fallback_without_tomllib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R24-P1-2] Without `tomllib` (Python 3.10 fallback), inline TOML tables defining
    `python_files` under `[tool.pytest]`, `[tool]`, top-level `tool = {...}`, or `pytest.toml`
    must parse identically to `tomllib` so `auto` executes failing tests under pytest."""
    monkeypatch.setitem(sys.modules, "tomllib", None)

    cases = [
        ('[tool.pytest]\nini_options = { python_files = ["verify_*.py"] }\n', False, True, ["verify_*.py"]),
        ('[tool]\npytest = { python_files = ["verify_*.py"] }\n', False, True, ["verify_*.py"]),
        ('tool = { pytest = { ini_options = { python_files = ["verify_*.py"] } } }\n', False, True, ["verify_*.py"]),
        ('pytest = { python_files = ["verify_*.py"] }\n', True, True, ["verify_*.py"]),
        ('[tool.pytest]\n', False, False, []),
        ('[tool.pytest]\nini_options = {}\n', False, True, []),
    ]
    for raw_toml, bare, exp_sec, exp_pats in cases:
        has_sec, pats = ccr._extract_toml_python_files(raw_toml, allow_bare_pytest=bare)
        assert (has_sec, pats) == (exp_sec, exp_pats), (raw_toml, has_sec, pats)

    repo = tmp_path / "r_inl"
    _write(repo / "pyproject.toml", '[tool.pytest]\nini_options = { python_files = ["verify_*.py"] }\n')
    _write(repo / "checks" / "verify_inl.py", "def test_fail():\n    assert False\n")
    root, ledger, c1 = _basic_repo(repo, checks=["checks/verify_inl.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["runner"] == "pytest", rec
    assert rec["checks"][0]["failed_count"] == 1


def test_r25_p1_1_toml_unicode_escapes_fallback_without_tomllib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R25-P1-1, R26-P3-1] Without `tomllib` (Python 3.10 fallback), TOML `\\uXXXX` and
    `\\UXXXXXXXX` Unicode scalar escapes in keys and `python_files` patterns must decode
    identically to `tomllib`, and surrogates, out-of-range scalars, and malformed escapes
    must be rejected with `ValueError`."""
    monkeypatch.setitem(sys.modules, "tomllib", None)

    u_toml = '[tool."\\u0070ytest".ini_options]\n"\\u0070ython_files" = ["\\u0076erify_*.py", "\\U00000063heck_*.py"]\n'
    has_sec, pats = ccr._extract_toml_python_files(u_toml)
    assert has_sec is True and pats == ["verify_*.py", "check_*.py"], (has_sec, pats)

    # [R26-P3-1] Pin rejection of surrogates, out-of-range scalars, and malformed/short escapes.
    for bad_esc in (
        '\\uD800',
        '\\uDFFF',
        '\\U00110000',
        '\\u007',
        '\\uZZZZ',
        '\\U0000006',
        '\\q',
    ):
        with pytest.raises(ValueError):
            ccr._unescape_toml_basic_string(bad_esc, multiline=False)

    repo = tmp_path / "r_uni"
    _write(repo / "pyproject.toml", '[tool.pytest.ini_options]\npython_files = ["\\u0076erify_*.py"]\n')
    _write(repo / "checks" / "verify_uni.py", "def test_fail():\n    assert False\n")
    root, ledger, c1 = _basic_repo(repo, checks=["checks/verify_uni.py"])
    rec = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec["status"] == "failed", rec
    assert rec["checks"][0]["runner"] == "pytest", rec
    assert rec["checks"][0]["failed_count"] == 1


def test_r25_p2_4_invalid_nested_pyproject_toml_not_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R25-P2-4] A syntactically invalid nested `pkg/pyproject.toml` must stop config discovery
    and be passed to pytest (exiting 4 like native pytest) rather than falling through to a valid
    parent `pytest.ini`."""
    _write(tmp_path / "pytest.ini", "[pytest]\n")
    _write(tmp_path / "pkg" / "pyproject.toml", "[tool.pytest\nbroken = [1, 2\n")
    _write(tmp_path / "pkg" / "tests" / "test_ok.py", "def test_ok():\n    assert True\n")
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/tests/test_ok.py"])

    # Both with tomllib enabled AND with the Python 3.10 fallback, malformed child TOML is pinned!
    cfg1, _ = ccr._find_pytest_config_for_check(root / "pkg" / "tests" / "test_ok.py", root)
    assert cfg1 == root / "pkg" / "pyproject.toml", cfg1

    rec1 = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec1["status"] == "failed", rec1
    assert rec1["checks"][0]["exit_code"] == 4, rec1

    monkeypatch.setitem(sys.modules, "tomllib", None)
    cfg2, _ = ccr._find_pytest_config_for_check(root / "pkg" / "tests" / "test_ok.py", root)
    assert cfg2 == root / "pkg" / "pyproject.toml", cfg2
    rec2 = ccr.run_claim_checks(c1, ledger, root, runner="pytest")
    assert rec2["status"] == "failed", rec2
    assert rec2["checks"][0]["exit_code"] == 4, rec2


def test_r26_p1_1_auto_mode_malformed_nested_toml_never_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R26-P1-1] Under `runner='auto'`, a malformed nested `pyproject.toml` must NEVER fall
    through to plain Python execution and emit a passing receipt for a custom-named test file
    like `checks/verify_ok.py` containing a failing test function."""
    _write(tmp_path / "pytest.ini", "[pytest]\npython_files = verify_*.py\n")
    _write(tmp_path / "pkg" / "pyproject.toml", "[tool.pytest\nbroken = [1, 2\n")
    _write(tmp_path / "pkg" / "checks" / "verify_ok.py", "def test_fail():\n    assert False\n")
    root, ledger, c1 = _basic_repo(tmp_path, checks=["pkg/checks/verify_ok.py"])

    rec_auto = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec_auto["status"] == "failed", rec_auto
    assert rec_auto["checks"][0]["runner"] == "pytest", rec_auto
    assert rec_auto["checks"][0]["exit_code"] == 4, rec_auto

    # Also verify fail-closed when pytest is unavailable (never falls back to plain python).
    monkeypatch.setattr(ccr, "_probe_pytest_available", lambda *_a, **_kw: False)
    rec_nopy = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert rec_nopy["status"] == "error", rec_nopy
    assert "invalid_pytest_config" in (rec_nopy["checks"][0]["failure_reason"] or ""), rec_nopy


def test_r26_p2_1_toml_fallback_strict_bare_values_dups_and_invalid_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[R26-P2-1]
    1. Python 3.10 fallback TOML parser rejects bare non-scalar values (`version = nonsense`),
       duplicate keys/tables, inline table trailing commas/newlines, and frozen inline table
       mutations while accepting valid TOML 1.0 scalars.
    2. Invalid UTF-8 bytes in nested `pyproject.toml` fail closed (`unsafe_pytest_config`)
       under both `tomllib` and the 3.10 fallback, in both `pytest` and `auto` modes."""
    # Valid TOML 1.0 scalars still parse cleanly under fallback.
    monkeypatch.setitem(sys.modules, "tomllib", None)
    valid_toml = (
        '[project]\n'
        'ok = true\n'
        'n = 1_000\n'
        'hx = 0xff_00\n'
        'fl = -1.5e+2\n'
        'infv = inf\n'
        'd = 2026-12-09\n'
        'dt = 2026-12-09 05:00:00Z\n'
        '[tool.pytest.ini_options]\n'
        'python_files = ["verify_*.py"]\n'
    )
    has_sec, pats, err = ccr._parse_toml_pytest_config(valid_toml)
    assert (has_sec, pats, err) == (True, ["verify_*.py"], False), (has_sec, pats, err)

    # Malformed TOML cases that previously slipped past the 3.10 fallback MUST fail.
    for bad_toml in (
        '[project]\nversion = nonsense\n',
        '[project]\na = 1\na = 2\n',
        '[tool.pytest]\naddopts = "-q"\n[tool.pytest]\nminversion = "8.0"\n',
        't = { a = 1, }\n',
        't = {\na = 1\n}\n',
        't = { a = 1 }\nt.b = 2\n',
        'a.b = 1\n[a]\nc = 2\n',
        'foo$bar = 1\n',
    ):
        _hs, _p, perr = ccr._parse_toml_pytest_config(bad_toml)
        assert perr is True, bad_toml

    # End-to-end: `version = nonsense` in child `pyproject.toml` pins child (exits 4) under fallback.
    repo1 = tmp_path / "r_bare"
    _write(repo1 / "pytest.ini", "[pytest]\npython_files = verify_*.py\n")
    _write(repo1 / "pkg" / "pyproject.toml", "[project]\nversion = nonsense\n")
    _write(repo1 / "pkg" / "checks" / "verify_ok.py", "def test_fail():\n    assert False\n")
    r1, l1, c1 = _basic_repo(repo1, checks=["pkg/checks/verify_ok.py"])
    for mode in ("pytest", "auto"):
        rec = ccr.run_claim_checks(c1, l1, r1, runner=mode)
        assert rec["status"] == "failed", (mode, rec)
        assert rec["checks"][0]["exit_code"] == 4, (mode, rec)

    # End-to-end: invalid UTF-8 bytes in child `pyproject.toml` fail closed with BOTH parsers.
    repo2 = tmp_path / "r_utf8"
    _write(repo2 / "pytest.ini", "[pytest]\npython_files = verify_*.py\n")
    (repo2 / "pkg").mkdir(parents=True, exist_ok=True)
    (repo2 / "pkg" / "pyproject.toml").write_bytes(b"[project]\nname = '\xff\xfe'\n")
    _write(repo2 / "pkg" / "checks" / "verify_ok.py", "def test_fail():\n    assert False\n")
    r2, l2, c2 = _basic_repo(repo2, checks=["pkg/checks/verify_ok.py"])
    for mode in ("pytest", "auto"):
        rec_fb = ccr.run_claim_checks(c2, l2, r2, runner=mode)
        assert rec_fb["status"] == "error", (mode, rec_fb)
        assert "unsafe_pytest_config:pkg/pyproject.toml" in (rec_fb["checks"][0]["failure_reason"] or ""), rec_fb

    monkeypatch.undo()
    for mode in ("pytest", "auto"):
        rec_nat = ccr.run_claim_checks(c2, l2, r2, runner=mode)
        assert rec_nat["status"] == "error", (mode, rec_nat)
        assert "unsafe_pytest_config:pkg/pyproject.toml" in (rec_nat["checks"][0]["failure_reason"] or ""), rec_nat
