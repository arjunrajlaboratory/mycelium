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
        tmp_path / "tests" / "test_plain.py",
        "assert 3 * 3 == 9\nprint('plain ok')\n",
    )
    root, ledger, c1 = _basic_repo(
        tmp_path,
        checks=["tests/test_unit.py", "tests/test_plain.py"],
    )
    with patch.object(ccr, "_probe_pytest_available", return_value=False):
        receipt = ccr.run_claim_checks(c1, ledger, root, runner="auto")
    assert receipt["status"] == "passed"
    by_path = {e["path"]: e for e in receipt["checks"]}
    assert by_path["tests/test_unit.py"]["runner"] == "unittest"
    assert by_path["tests/test_unit.py"]["passed_count"] == 2
    assert by_path["tests/test_unit.py"]["failed_count"] == 0
    assert by_path["tests/test_plain.py"]["runner"] == "python"
    assert by_path["tests/test_plain.py"]["passed_count"] is None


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
    for test_runner in ("pytest", "unittest"):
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
            rec["checks"][0][field] = bad_val  # type: ignore[index]
            res = ccr.evaluate_check_receipt(claim, rec, current_evidence_hash=eh, check_hashes=ch, mode="required")
            assert res["status"] == "invalid", f"{test_runner} {field}={bad_val!r}: {res}"

    # Plain python & rscript runners pass cleanly with null test counts
    for script_runner in ("python", "rscript"):
        rec = copy.deepcopy(base)
        rec["checks"][0]["runner"] = script_runner  # type: ignore[index]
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
    # Exact Codex regression: addopts = "-q" + console_output_style = "classic"
    # emits bare "s\n" with exit code 0 for an all-skipped test file.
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
    assert e_skip["stdout_tail"].strip() == "s"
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
    assert e_pass["stdout_tail"].strip() == "."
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

    with patch.object(ccr, "_parse_pytest_junit_xml", return_value=(None, None, None)):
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

