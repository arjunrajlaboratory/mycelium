#!/usr/bin/env python3
"""Snapshot-bound execution runner and receipt evaluator for `depends_on.checks`.

Runs ordinary project-native checks (`pytest` files, `unittest`, plain `.py`
scripts, `.R` scripts) already declared on a claim in `.living/claims.json`,
records tamper-evident receipts bound to the claim's exact `evidence_hash`,
verifies that no tracked artifact was mutated during execution, and evaluates
receipts deterministically under `"advisory"` or `"required"` enforcement.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from claim_ledger import Claim, ClaimLedger

CHECK_RECEIPT_SCHEMA = "mycelium-check-receipt/0.1"
CHECK_RECEIPT_MODES = ("advisory", "required")
RUNNERS = ("auto", "pytest", "unittest", "python", "rscript")
DEFAULT_CHECK_TIMEOUT_S = 300.0
MAX_OUTPUT_TAIL_CHARS = 2000

_VALID_RECEIPT_STATUSES = frozenset({"passed", "failed", "mutated", "error"})
_VALID_CHECK_ENTRY_STATUSES = frozenset({"passed", "failed", "timeout", "error"})
_VALID_ENTRY_RUNNERS = frozenset({"pytest", "unittest", "python", "rscript"})

_SHA256_RE = re.compile(r"\Asha256:[0-9a-f]{64}\Z")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_UNITTEST_MENTION_RE = re.compile(r"\bunittest\b")

# Pytest final summary line:
#   "2 passed in 0.01s"
#   "1 failed, 2 passed, 1 skipped in 0.12s"
#   "=== 4 passed, 1 warning in 1.23s (0:00:01) ==="
#   "no tests ran in 0.00s"
_PYTEST_SUMMARY_RE = re.compile(
    r"\A(?:=+\s*)?(?P<body>no tests ran|\d+\s+[A-Za-z][A-Za-z0-9_ -]*(?:\s*,\s*\d+\s+[A-Za-z][A-Za-z0-9_ -]*)*)"
    r"\s+in\s+\d+(?:\.\d+)?s(?:\s*\([^)]*\))?(?:\s*=+)?\Z"
)
_PYTEST_COUNT_TOKEN_RE = re.compile(r"\A(\d+)\s+([A-Za-z][A-Za-z0-9_ -]*)\Z")
# Fallback when repo config sets `addopts = "-q"` (combining with our `-q` into `-qq`
# and suppressing the summary line, leaving only progress symbols ending in `[100%]`).
_PYTEST_PROGRESS_LINE_RE = re.compile(r"\A([.FsExXp]+)\s+\[\s*(\d+)%\]\Z")

# Unittest summary lines:
#   "Ran 3 tests in 0.001s"
#   "OK" / "OK (skipped=1)" / "FAILED (failures=1, errors=1)" / "NO TESTS RAN"
_UNITTEST_RAN_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+\d+(?:\.\d+)?s\s*$", re.MULTILINE)
_UNITTEST_STATUS_RE = re.compile(
    r"^(OK|FAILED|NO TESTS RAN)(?:\s*\(([^)]*)\))?\s*$",
    re.MULTILINE,
)

# Per-interpreter pytest availability probe cache.
_PYTEST_AVAILABLE_CACHE: dict[str, bool] = {}

_PYTEST_PROBE_TIMEOUT_S = 15.0


def _cl() -> Any:
    """Return the active `claim_ledger` module without duplicating it under `__main__`."""
    mod = sys.modules.get("claim_ledger")
    if mod is not None:
        return mod
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and getattr(main_mod, "__file__", None):
        try:
            sibling = (Path(__file__).resolve().parent / "claim_ledger.py").resolve()
            if Path(main_mod.__file__).resolve() == sibling:
                return main_mod
        except OSError:
            pass
    import claim_ledger as mod  # noqa: PLC0415

    return mod


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_valid_sha256(val: Any) -> bool:
    return isinstance(val, str) and bool(_SHA256_RE.match(val))


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _to_bytes(val: bytes | str | None) -> bytes:
    if val is None:
        return b""
    if isinstance(val, bytes):
        return val
    return val.encode("utf-8", errors="replace")


def _truncate_tail(text: str, limit: int = MAX_OUTPUT_TAIL_CHARS) -> str:
    if len(text) <= limit:
        return text
    marker = "...[truncated]...\n"
    if limit <= len(marker):
        return text[-limit:]
    return marker + text[-(limit - len(marker)) :]


def _validate_executable(raw_exe: Any, label: str) -> str:
    """Validate an interpreter executable path without resolving venv symlinks."""
    cl = _cl()
    if isinstance(raw_exe, os.PathLike):
        raw_str = os.fspath(raw_exe)
    elif isinstance(raw_exe, str):
        raw_str = raw_exe
    else:
        raise cl.ClaimLedgerError(f"{label} must be a non-empty path string")
    if not isinstance(raw_str, str) or not raw_str.strip():
        raise cl.ClaimLedgerError(f"{label} must be a non-empty path string")
    if "\x00" in raw_str:
        raise cl.ClaimLedgerError(f"{label} must not contain NUL bytes")

    has_sep = os.sep in raw_str or (os.altsep is not None and os.altsep in raw_str)
    if has_sep:
        candidate = os.path.abspath(raw_str)
    else:
        found = shutil.which(raw_str)
        if not found:
            raise cl.ClaimLedgerError(f"{label} executable not found on PATH: {raw_str!r}")
        candidate = os.path.abspath(found)

    if not os.path.exists(candidate):
        raise cl.ClaimLedgerError(f"{label} executable does not exist: {raw_str!r}")
    if os.path.isdir(candidate):
        raise cl.ClaimLedgerError(f"{label} path is a directory, not an executable: {raw_str!r}")
    if not os.path.isfile(candidate):
        raise cl.ClaimLedgerError(f"{label} path is not a regular executable file: {raw_str!r}")
    if not os.access(candidate, os.X_OK):
        raise cl.ClaimLedgerError(f"{label} is not executable: {raw_str!r}")
    return candidate


def _probe_pytest_available(python_exe: str, env: dict[str, str]) -> bool:
    """Return True if `[python_exe, '-m', 'pytest', '--version']` exits 0 (cached per exe)."""
    cached = _PYTEST_AVAILABLE_CACHE.get(python_exe)
    if cached is not None:
        return cached
    available = False
    try:
        with tempfile.TemporaryDirectory(prefix="mycelium-pytest-probe-") as tmp_dir:
            proc = subprocess.run(
                [python_exe, "-m", "pytest", "--version"],
                cwd=tmp_dir,
                env=env,
                capture_output=True,
                timeout=_PYTEST_PROBE_TIMEOUT_S,
                check=False,
            )
            available = proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        available = False
    _PYTEST_AVAILABLE_CACHE[python_exe] = available
    return available


def _is_test_like_py(check_rel: str) -> bool:
    p = Path(check_rel)
    name = p.name
    if fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py"):
        return True
    return "tests" in p.parts


def _parse_pytest_counts(stdout_text: str, stderr_text: str) -> tuple[int | None, int | None, int | None]:
    """Parse `(passed, failed, skipped)` from pytest summary output, or `(None, None, None)`."""
    for blob in (stdout_text, stderr_text):
        cleaned = _ANSI_RE.sub("", blob)
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
        for line in reversed(lines[-15:]):
            m = _PYTEST_SUMMARY_RE.match(line)
            if not m:
                continue
            body = m.group("body").strip()
            if body == "no tests ran":
                return 0, 0, 0
            counts: dict[str, int] = {}
            valid = True
            for part in body.split(","):
                tok = _PYTEST_COUNT_TOKEN_RE.match(part.strip())
                if not tok:
                    valid = False
                    break
                num = int(tok.group(1))
                label = tok.group(2).strip().lower()
                counts[label] = counts.get(label, 0) + num
            if not valid:
                continue
            passed = counts.get("passed", 0)
            failed = counts.get("failed", 0) + counts.get("error", 0) + counts.get("errors", 0)
            skipped = counts.get("skipped", 0)
            return passed, failed, skipped

    # Fallback for `-qq` output (e.g. repo pyproject.toml sets `addopts = "-q"`):
    # collect contiguous progress lines terminating at `[100%]`.
    cleaned_out = _ANSI_RE.sub("", stdout_text)
    out_lines = [ln.strip() for ln in cleaned_out.splitlines() if ln.strip()]
    if out_lines:
        last_m = _PYTEST_PROGRESS_LINE_RE.match(out_lines[-1])
        if last_m and last_m.group(2) == "100":
            symbols: list[str] = []
            for ln in reversed(out_lines):
                pm = _PYTEST_PROGRESS_LINE_RE.match(ln)
                if not pm:
                    break
                symbols.append(pm.group(1))
            joined = "".join(reversed(symbols))
            return (
                joined.count("."),
                joined.count("F") + joined.count("E"),
                joined.count("s"),
            )
    return None, None, None


def _parse_unittest_counts(
    stdout_text: str, stderr_text: str
) -> tuple[int | None, int | None, int | None]:
    """Parse `(passed, failed, skipped)` from unittest summary output, or `(None, None, None)`."""
    combined = _ANSI_RE.sub("", stderr_text)
    ran_matches = list(_UNITTEST_RAN_RE.finditer(combined))
    if not ran_matches:
        combined = _ANSI_RE.sub("", stdout_text)
        ran_matches = list(_UNITTEST_RAN_RE.finditer(combined))
    if not ran_matches:
        return None, None, None

    last_ran = ran_matches[-1]
    ran = int(last_ran.group(1))
    tail = combined[last_ran.end() :]
    status_matches = list(_UNITTEST_STATUS_RE.finditer(tail))
    if not status_matches:
        return None, None, None

    status_word = status_matches[-1].group(1)
    detail = status_matches[-1].group(2) or ""
    if status_word == "NO TESTS RAN" or ran == 0:
        return 0, 0, 0

    metrics: dict[str, int] = {}
    for item in detail.split(","):
        if "=" not in item:
            continue
        k, v = item.split("=", 1)
        k_norm = k.strip().lower()
        v_str = v.strip()
        if v_str.isdigit():
            metrics[k_norm] = int(v_str)

    failures = metrics.get("failures", 0)
    errors = metrics.get("errors", 0)
    unexpected = metrics.get("unexpected successes", 0)
    skipped = metrics.get("skipped", 0)
    expected_failures = metrics.get("expected failures", 0)

    failed = failures + errors + unexpected
    passed = max(0, ran - failed - skipped - expected_failures)
    return passed, failed, skipped


def _collect_tracked_artifact_paths(claim: Claim, ledger: ClaimLedger) -> list[str]:
    """Return sorted unique repo-relative artifact paths tracked by `claim`."""
    paths: set[str] = set()
    if claim.report:
        paths.add(claim.report)
    paths.update(claim.scripts)
    paths.update(claim.tables)
    paths.update(claim.checks)
    paths.update(getattr(claim, "value_files", ()))
    for aid in claim.data_assets:
        asset = ledger.data_assets.get(aid)
        if asset is not None and asset.path:
            paths.add(asset.path)
    return sorted(paths)


def _snapshot_artifact(rel_path: str, repo_root: Path) -> tuple[str, str | None]:
    """Return `(state, sha256_or_none)` for `rel_path` without following symlinks."""
    cl = _cl()
    try:
        target = cl._resolve_contained_path(rel_path, repo_root)
    except cl.UnsafePathError:
        return ("unsafe", None)
    except cl.ClaimLedgerError:
        return ("invalid", None)

    try:
        meta = target.lstat()
    except FileNotFoundError:
        return ("missing", None)
    except OSError:
        return ("unreadable", None)

    if stat.S_ISLNK(meta.st_mode):
        return ("unsafe", None)
    if stat.S_ISDIR(meta.st_mode):
        return ("dir", None)
    if not stat.S_ISREG(meta.st_mode):
        return ("unsafe", None)

    try:
        digest = cl._sha256_file(target)
    except cl.ClaimLedgerError:
        return ("unreadable", None)
    return ("file", digest)


def _snapshot_claim_artifacts(
    tracked_paths: list[str], repo_root: Path
) -> dict[str, tuple[str, str | None]]:
    return {p: _snapshot_artifact(p, repo_root) for p in tracked_paths}


def validate_receipt_map(raw: Any, context: str = "check_receipts") -> dict[str, dict[str, Any]]:
    """Validate and deep-copy a `{claim_id: receipt_dict}` mapping.

    Accepts `None` (returning `{}`) or a dict mapping non-empty string keys to
    dict values. Raises `claim_ledger.ClaimLedgerError` on malformed container
    types. Full per-receipt schema validation is performed by
    `evaluate_check_receipt` so one corrupt entry does not unload the ledger.
    """
    cl = _cl()
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise cl.ClaimLedgerError(f"{context} must be a JSON object")
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k or k != k.strip() or "\x00" in k:
            raise cl.ClaimLedgerError(f"{context} keys must be non-empty trimmed strings")
        if not isinstance(v, dict):
            raise cl.ClaimLedgerError(f"{context}[{k!r}] must be a JSON object")
        out[k] = copy.deepcopy(v)
    return out


def _error_check_entry(
    check_rel: str,
    *,
    sha256: str | None,
    used_runner: str | None,
    failure_reason: str,
    duration_ms: int = 0,
    argv: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "path": check_rel,
        "sha256": sha256,
        "runner": used_runner,
        "argv": list(argv) if argv is not None else [],
        "status": "error",
        "exit_code": None,
        "duration_ms": max(0, int(duration_ms)),
        "stdout_sha256": None,
        "stderr_sha256": None,
        "stdout_tail": "",
        "stderr_tail": "",
        "passed_count": None,
        "failed_count": None,
        "skipped_count": None,
        "failure_reason": failure_reason,
    }


def _execute_single_check(
    check_rel: str,
    repo_root: Path,
    *,
    python_exe: str,
    rscript_exe: str | None,
    runner: str,
    timeout_s: float,
    env: dict[str, str],
) -> dict[str, Any]:
    cl = _cl()
    t0 = time.monotonic()

    # Strict containment + regular-file verification before reading or executing anything.
    try:
        abs_check = cl._resolve_contained_path(check_rel, repo_root)
    except cl.UnsafePathError as exc:
        return _error_check_entry(
            check_rel,
            sha256=None,
            used_runner=None,
            failure_reason=f"unsafe_check_path:{exc}",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )
    except cl.ClaimLedgerError as exc:
        return _error_check_entry(
            check_rel,
            sha256=None,
            used_runner=None,
            failure_reason=f"invalid_check_path:{exc}",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )

    try:
        meta = abs_check.lstat()
    except FileNotFoundError:
        return _error_check_entry(
            check_rel,
            sha256=None,
            used_runner=None,
            failure_reason="missing_check_file",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )
    except OSError as exc:
        return _error_check_entry(
            check_rel,
            sha256=None,
            used_runner=None,
            failure_reason=f"unreadable_check_file:{exc}",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )

    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
        return _error_check_entry(
            check_rel,
            sha256=None,
            used_runner=None,
            failure_reason="unsafe_non_regular_check_file",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )

    try:
        cl._check_regular_file(abs_check, "check")
        check_sha256 = cl._sha256_file(abs_check)
    except cl.ClaimLedgerError as exc:
        return _error_check_entry(
            check_rel,
            sha256=None,
            used_runner=None,
            failure_reason=f"unreadable_check_file:{exc}",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )

    rel_target = abs_check.relative_to(repo_root).as_posix()
    suffix = abs_check.suffix
    is_py = suffix == ".py"
    is_r = suffix in (".R", ".r")

    used_runner: str | None = None
    exec_exe: str | None = None

    if is_py:
        if runner == "rscript":
            return _error_check_entry(
                check_rel,
                sha256=check_sha256,
                used_runner=None,
                failure_reason=f"incompatible_runner:rscript_for_{suffix}",
                duration_ms=int(round((time.monotonic() - t0) * 1000)),
            )
        if runner == "auto":
            if _is_test_like_py(check_rel):
                if _probe_pytest_available(python_exe, env):
                    used_runner = "pytest"
                else:
                    try:
                        text = abs_check.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        text = ""
                    used_runner = "unittest" if _UNITTEST_MENTION_RE.search(text) else "python"
            else:
                used_runner = "python"
        elif runner == "pytest":
            if not _probe_pytest_available(python_exe, env):
                return _error_check_entry(
                    check_rel,
                    sha256=check_sha256,
                    used_runner="pytest",
                    failure_reason="pytest_unavailable",
                    duration_ms=int(round((time.monotonic() - t0) * 1000)),
                )
            used_runner = "pytest"
        elif runner in ("unittest", "python"):
            used_runner = runner
        exec_exe = python_exe
    elif is_r:
        if runner not in ("auto", "rscript"):
            return _error_check_entry(
                check_rel,
                sha256=check_sha256,
                used_runner=None,
                failure_reason=f"incompatible_runner:{runner}_for_{suffix}",
                duration_ms=int(round((time.monotonic() - t0) * 1000)),
            )
        r_bin = rscript_exe
        if r_bin is None:
            found_r = shutil.which("Rscript")
            if found_r:
                cand_r = os.path.abspath(found_r)
                if os.path.isfile(cand_r) and os.access(cand_r, os.X_OK):
                    r_bin = cand_r
        if not r_bin:
            return _error_check_entry(
                check_rel,
                sha256=check_sha256,
                used_runner="rscript",
                failure_reason="rscript_unavailable",
                duration_ms=int(round((time.monotonic() - t0) * 1000)),
            )
        used_runner = "rscript"
        exec_exe = r_bin
    else:
        return _error_check_entry(
            check_rel,
            sha256=check_sha256,
            used_runner=None,
            failure_reason=f"unsupported_extension:{suffix or '(none)'}",
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
        )

    assert used_runner is not None and exec_exe is not None
    exe_label = Path(exec_exe).name or exec_exe

    with tempfile.TemporaryDirectory(prefix="mycelium-check-") as tmp_dir:
        if used_runner == "pytest":
            tmp_cache_dir = str(Path(tmp_dir) / "pytest_cache")
            real_argv = [
                exec_exe,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "-o",
                f"cache_dir={tmp_cache_dir}",
                str(abs_check),
            ]
            stored_argv = [
                exe_label,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "-o",
                "cache_dir=<tmp>",
                check_rel,
            ]
        elif used_runner == "unittest":
            if rel_target.startswith("-"):
                real_argv = [exec_exe, "-m", "unittest", "--", rel_target]
                stored_argv = [exe_label, "-m", "unittest", "--", check_rel]
            else:
                real_argv = [exec_exe, "-m", "unittest", rel_target]
                stored_argv = [exe_label, "-m", "unittest", check_rel]
        elif used_runner == "python":
            real_argv = [exec_exe, str(abs_check)]
            stored_argv = [exe_label, check_rel]
        else:
            real_argv = [exec_exe, "--vanilla", str(abs_check)]
            stored_argv = [exe_label, "--vanilla", check_rel]

        try:
            proc = subprocess.run(
                real_argv,
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            out_b = _to_bytes(exc.stdout)
            err_b = _to_bytes(exc.stderr)
            out_txt = out_b.decode("utf-8", errors="replace")
            err_txt = err_b.decode("utf-8", errors="replace")
            return {
                "path": check_rel,
                "sha256": check_sha256,
                "runner": used_runner,
                "argv": stored_argv,
                "status": "timeout",
                "exit_code": None,
                "duration_ms": dur_ms,
                "stdout_sha256": _sha256_bytes(out_b),
                "stderr_sha256": _sha256_bytes(err_b),
                "stdout_tail": _truncate_tail(out_txt),
                "stderr_tail": _truncate_tail(err_txt),
                "passed_count": None,
                "failed_count": None,
                "skipped_count": None,
                "failure_reason": f"timeout_after_{timeout_s:g}s",
            }
        except OSError as exc:
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return _error_check_entry(
                check_rel,
                sha256=check_sha256,
                used_runner=used_runner,
                failure_reason=f"exec_error:{exc}",
                duration_ms=dur_ms,
                argv=stored_argv,
            )

    dur_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
    out_b = _to_bytes(proc.stdout)
    err_b = _to_bytes(proc.stderr)
    out_txt = out_b.decode("utf-8", errors="replace")
    err_txt = err_b.decode("utf-8", errors="replace")
    exit_code = int(proc.returncode)

    passed_count: int | None = None
    failed_count: int | None = None
    skipped_count: int | None = None
    if used_runner == "pytest":
        passed_count, failed_count, skipped_count = _parse_pytest_counts(out_txt, err_txt)
    elif used_runner == "unittest":
        passed_count, failed_count, skipped_count = _parse_unittest_counts(out_txt, err_txt)

    failure_reason: str | None = None
    if exit_code != 0:
        entry_status = "failed"
        if used_runner == "pytest" and exit_code == 5:
            failure_reason = "no_tests_collected"
        elif used_runner == "unittest" and passed_count == 0 and failed_count == 0:
            failure_reason = "no_tests_collected"
        else:
            failure_reason = f"nonzero_exit:{exit_code}"
    elif used_runner in ("pytest", "unittest") and passed_count == 0:
        # Soundness guard: all-skipped, all-xfailed, or 0-test runs cannot produce a passing receipt.
        entry_status = "failed"
        failure_reason = "zero_tests_passed"
    else:
        entry_status = "passed"

    return {
        "path": check_rel,
        "sha256": check_sha256,
        "runner": used_runner,
        "argv": stored_argv,
        "status": entry_status,
        "exit_code": exit_code,
        "duration_ms": dur_ms,
        "stdout_sha256": _sha256_bytes(out_b),
        "stderr_sha256": _sha256_bytes(err_b),
        "stdout_tail": _truncate_tail(out_txt),
        "stderr_tail": _truncate_tail(err_txt),
        "passed_count": passed_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "failure_reason": failure_reason,
    }


def run_claim_checks(
    claim: Claim,
    ledger: ClaimLedger,
    repo_root: Path,
    *,
    evidence_hash: str | None = None,
    python_exe: str | None = None,
    rscript_exe: str | None = None,
    runner: str = "auto",
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
) -> dict[str, Any]:
    """Execute all `claim.checks` and return a snapshot-bound, mutation-checked receipt."""
    cl = _cl()

    if not isinstance(runner, str) or runner not in RUNNERS:
        raise cl.ClaimLedgerError(f"Invalid runner {runner!r}; expected one of {RUNNERS}")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise cl.ClaimLedgerError(f"timeout_s must be a positive finite number, got {timeout_s!r}")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise cl.ClaimLedgerError(f"timeout_s must be a positive finite number, got {timeout_s!r}")

    if not claim.checks:
        raise cl.ClaimLedgerError(f"claim {claim.id}: has no depends_on.checks to run")

    cl._reject_nul_bytes(repo_root, "repo_root")
    root = Path(os.path.abspath(repo_root))
    if not root.is_dir():
        raise cl.ClaimLedgerError(f"repo_root is not a directory: {repo_root}")

    validated_python = _validate_executable(
        sys.executable if python_exe is None else python_exe,
        "python_exe",
    )
    validated_rscript = (
        _validate_executable(rscript_exe, "rscript_exe")
        if rscript_exe is not None
        else None
    )

    ledger_claim = ledger.get_claim(claim.id)
    if set(ledger_claim.checks) != set(claim.checks):
        raise cl.ClaimLedgerError(
            f"claim {claim.id}: provided claim.checks does not match ledger entry"
        )

    ev_before = cl.evaluate_ledger(
        ledger, root, _include_advisories=False, _include_provenance=False
    )
    if claim.id not in ev_before.claims:
        raise cl.ClaimLedgerError(f"Unknown claim id {claim.id!r}")
    evidence_hash_before = ev_before.claims[claim.id].evidence_hash

    if evidence_hash is not None:
        if not isinstance(evidence_hash, str) or evidence_hash != evidence_hash_before:
            raise cl.ClaimLedgerError(
                f"claim {claim.id}: expected evidence_hash {evidence_hash!r}, "
                f"but current snapshot is {evidence_hash_before!r}"
            )

    tracked_paths = _collect_tracked_artifact_paths(claim, ledger)
    snap_before = _snapshot_claim_artifacts(tracked_paths, root)

    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    t_start = time.monotonic()
    ran_at = cl.utc_now_iso()
    check_entries: list[dict[str, Any]] = []
    for check_rel in sorted(set(claim.checks)):
        entry = _execute_single_check(
            check_rel,
            root,
            python_exe=validated_python,
            rscript_exe=validated_rscript,
            runner=runner,
            timeout_s=float(timeout_s),
            env=env,
        )
        check_entries.append(entry)
    total_duration_ms = max(0, int(round((time.monotonic() - t_start) * 1000)))

    # Post-execution anti-mutation proof: re-snapshot every tracked artifact and recompute evidence_hash.
    snap_after = _snapshot_claim_artifacts(tracked_paths, root)
    mutated_artifacts = sorted(
        p for p in tracked_paths if snap_before.get(p) != snap_after.get(p)
    )
    ev_after = cl.evaluate_ledger(
        ledger, root, _include_advisories=False, _include_provenance=False
    )
    evidence_hash_after = ev_after.claims[claim.id].evidence_hash

    if mutated_artifacts or evidence_hash_after != evidence_hash_before:
        receipt_status = "mutated"
    elif check_entries and all(
        e["status"] == "passed" and _is_strict_int(e["exit_code"]) and e["exit_code"] == 0
        for e in check_entries
    ):
        receipt_status = "passed"
    elif any(e["status"] in ("failed", "timeout") for e in check_entries):
        receipt_status = "failed"
    else:
        receipt_status = "error"

    return {
        "schema_version": CHECK_RECEIPT_SCHEMA,
        "claim_id": claim.id,
        "evidence_hash": evidence_hash_before,
        "evidence_hash_after": evidence_hash_after,
        "status": receipt_status,
        "ran_at": ran_at,
        "duration_ms": total_duration_ms,
        "runner_requested": runner,
        "checks": check_entries,
        "mutated_artifacts": mutated_artifacts,
    }


def _validate_receipt_structure(
    claim_id: str, receipt: Any
) -> tuple[bool, str | None, dict[str, dict[str, Any]]]:
    """Validate receipt schema strictly. Returns `(is_valid, error_detail, entries_by_path)`."""
    if not isinstance(receipt, dict):
        return False, "receipt is not a JSON object", {}
    if receipt.get("schema_version") != CHECK_RECEIPT_SCHEMA:
        return (
            False,
            f"unsupported schema_version {receipt.get('schema_version')!r}",
            {},
        )
    if receipt.get("claim_id") != claim_id:
        return (
            False,
            f"claim_id mismatch ({receipt.get('claim_id')!r} != {claim_id!r})",
            {},
        )
    if not _is_valid_sha256(receipt.get("evidence_hash")):
        return False, "invalid evidence_hash", {}
    if not _is_valid_sha256(receipt.get("evidence_hash_after")):
        return False, "invalid evidence_hash_after", {}
    if receipt.get("status") not in _VALID_RECEIPT_STATUSES:
        return False, f"invalid status {receipt.get('status')!r}", {}

    mutated = receipt.get("mutated_artifacts")
    if not isinstance(mutated, list) or not all(
        isinstance(item, str) and bool(item.strip()) and "\x00" not in item for item in mutated
    ):
        return False, "mutated_artifacts must be a list of non-empty strings", {}

    checks = receipt.get("checks")
    if not isinstance(checks, list) or not checks:
        return False, "checks must be a non-empty list of objects", {}

    entries_by_path: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(checks):
        if not isinstance(entry, dict):
            return False, f"checks[{idx}] is not an object", {}
        path = entry.get("path")
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return False, f"checks[{idx}].path must be a non-empty string", {}
        if path in entries_by_path:
            return False, f"duplicate check entry for {path!r}", {}
        est = entry.get("status")
        if est not in _VALID_CHECK_ENTRY_STATUSES:
            return False, f"checks[{idx}].status {est!r} is invalid", {}

        sha = entry.get("sha256")
        if est == "error":
            if sha is not None and not _is_valid_sha256(sha):
                return False, f"checks[{idx}].sha256 is invalid", {}
        else:
            if not _is_valid_sha256(sha):
                return False, f"checks[{idx}].sha256 must be a valid sha256 digest", {}

        ec = entry.get("exit_code")
        if est in ("timeout", "error"):
            if ec is not None and not _is_strict_int(ec):
                return False, f"checks[{idx}].exit_code must be an integer or null", {}
        else:
            if not _is_strict_int(ec):
                return False, f"checks[{idx}].exit_code must be a strict integer", {}

        entry_runner = entry.get("runner")
        if entry_runner is not None and entry_runner not in _VALID_ENTRY_RUNNERS:
            return False, f"checks[{idx}].runner {entry_runner!r} is invalid", {}

        for count_key in ("passed_count", "failed_count", "skipped_count"):
            cval = entry.get(count_key)
            if cval is not None and (not _is_strict_int(cval) or cval < 0):
                return False, f"checks[{idx}].{count_key} must be a non-negative integer or null", {}

        entries_by_path[path] = entry

    return True, None, entries_by_path


def _summarize_valid_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    checks = receipt["checks"]
    passed_checks = sum(
        1
        for e in checks
        if e["status"] == "passed"
        and _is_strict_int(e["exit_code"])
        and e["exit_code"] == 0
        and not (e.get("runner") in ("pytest", "unittest") and e.get("passed_count") == 0)
    )
    return {
        "schema_version": receipt["schema_version"],
        "status": receipt["status"],
        "evidence_hash": receipt["evidence_hash"],
        "evidence_hash_after": receipt["evidence_hash_after"],
        "ran_at": receipt.get("ran_at") if isinstance(receipt.get("ran_at"), str) else None,
        "duration_ms": (
            receipt.get("duration_ms") if _is_strict_int(receipt.get("duration_ms")) else None
        ),
        "runner_requested": (
            receipt.get("runner_requested")
            if isinstance(receipt.get("runner_requested"), str)
            else None
        ),
        "check_count": len(checks),
        "passed_checks": passed_checks,
        "failed_checks": len(checks) - passed_checks,
        "mutated_artifacts": list(receipt["mutated_artifacts"]),
    }


def evaluate_check_receipt(
    claim: Claim,
    receipt: Any,
    *,
    current_evidence_hash: str,
    check_hashes: dict[str, str | None],
    mode: str = "advisory",
) -> dict[str, Any]:
    """Pure, deterministic evaluator for a claim's check receipt (no disk I/O or subprocesses)."""
    cl = _cl()
    if not isinstance(mode, str) or mode not in CHECK_RECEIPT_MODES:
        raise cl.ClaimLedgerError(
            f"Invalid check receipt mode {mode!r}; expected one of {CHECK_RECEIPT_MODES}"
        )
    if not isinstance(check_hashes, dict):
        raise cl.ClaimLedgerError("check_hashes must be a mapping")

    if not claim.checks:
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "not_applicable",
            "blocking_reasons": [],
            "advisory_warnings": [],
            "receipt_summary": None,
        }

    if receipt is None:
        if mode == "required":
            return {
                "claim_id": claim.id,
                "mode": mode,
                "status": "missing",
                "blocking_reasons": [
                    f"check_receipt_missing:{claim.id} "
                    f"(run claim_ledger.py run-checks --claim {claim.id} --write)"
                ],
                "advisory_warnings": [],
                "receipt_summary": None,
            }
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "missing",
            "blocking_reasons": [],
            "advisory_warnings": [
                {
                    "claim_id": claim.id,
                    "kind": "check_receipt_missing",
                    "message": (
                        f"claim {claim.id}: no check receipt recorded "
                        f"(run claim_ledger.py run-checks --claim {claim.id} --write)"
                    ),
                }
            ],
            "receipt_summary": None,
        }

    valid_struct, struct_err, entries_by_path = _validate_receipt_structure(claim.id, receipt)
    if not valid_struct:
        err_summary: dict[str, Any] = {"error": struct_err}
        if isinstance(receipt, dict):
            if isinstance(receipt.get("schema_version"), str):
                err_summary["schema_version"] = receipt["schema_version"]
            if isinstance(receipt.get("status"), str):
                err_summary["status"] = receipt["status"]
        if mode == "required":
            return {
                "claim_id": claim.id,
                "mode": mode,
                "status": "invalid",
                "blocking_reasons": [f"check_receipt_invalid:{claim.id} ({struct_err})"],
                "advisory_warnings": [],
                "receipt_summary": err_summary,
            }
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "invalid",
            "blocking_reasons": [],
            "advisory_warnings": [
                {
                    "claim_id": claim.id,
                    "kind": "check_receipt_invalid",
                    "message": f"claim {claim.id}: invalid check receipt ({struct_err})",
                }
            ],
            "receipt_summary": err_summary,
        }

    summary = _summarize_valid_receipt(receipt)
    expected_checks = set(claim.checks)
    receipt_paths = set(entries_by_path.keys())
    paths_match = receipt_paths == expected_checks

    is_mutated_receipt = (
        receipt["status"] == "mutated"
        or bool(receipt["mutated_artifacts"])
        or receipt["evidence_hash_after"] != receipt["evidence_hash"]
    )

    # If a check run mutated tracked artifacts, the workspace is now at
    # `evidence_hash_after` (or was reverted back to `evidence_hash`). Either way,
    # while the claim's declared check set still matches, keep blocking as
    # `mutated` in BOTH modes instead of letting the mutation turn its own receipt stale.
    if is_mutated_receipt and paths_match and (
        receipt["evidence_hash"] == current_evidence_hash
        or receipt["evidence_hash_after"] == current_evidence_hash
    ):
        mut_list = receipt["mutated_artifacts"]
        if mut_list:
            detail = "mutated: " + ", ".join(mut_list)
        else:
            detail = "evidence_hash changed during check execution"
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "mutated",
            "blocking_reasons": [f"check_mutated_artifacts:{claim.id} ({detail})"],
            "advisory_warnings": [],
            "receipt_summary": summary,
        }

    # Staleness check: evidence_hash, check path set, and every individual check file hash must match.
    stale_details: list[str] = []
    if receipt["evidence_hash"] != current_evidence_hash:
        stale_details.append("evidence_hash changed since checks ran")
    if not paths_match:
        missing_in_receipt = sorted(expected_checks - receipt_paths)
        extra_in_receipt = sorted(receipt_paths - expected_checks)
        if missing_in_receipt:
            stale_details.append("untested check(s): " + ", ".join(missing_in_receipt))
        if extra_in_receipt:
            stale_details.append("removed check(s): " + ", ".join(extra_in_receipt))
    else:
        changed_checks = [
            p for p in sorted(expected_checks) if entries_by_path[p]["sha256"] != check_hashes.get(p)
        ]
        if changed_checks:
            stale_details.append("check file hash changed: " + ", ".join(changed_checks))

    if stale_details:
        detail = "; ".join(stale_details)
        if mode == "required":
            return {
                "claim_id": claim.id,
                "mode": mode,
                "status": "stale",
                "blocking_reasons": [
                    f"check_receipt_stale:{claim.id} ({detail}; "
                    f"re-run claim_ledger.py run-checks --claim {claim.id} --write)"
                ],
                "advisory_warnings": [],
                "receipt_summary": summary,
            }
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "stale",
            "blocking_reasons": [],
            "advisory_warnings": [
                {
                    "claim_id": claim.id,
                    "kind": "check_receipt_stale",
                    "message": (
                        f"claim {claim.id}: stale check receipt ({detail}; "
                        f"re-run claim_ledger.py run-checks --claim {claim.id} --write)"
                    ),
                }
            ],
            "receipt_summary": summary,
        }

    # Anti-mutation check (defense-in-depth on current_evidence_hash).
    if is_mutated_receipt or receipt["evidence_hash_after"] != current_evidence_hash:
        mut_list = receipt["mutated_artifacts"]
        detail = (
            "mutated: " + ", ".join(mut_list)
            if mut_list
            else "evidence_hash_after does not match current_evidence_hash"
        )
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "mutated",
            "blocking_reasons": [f"check_mutated_artifacts:{claim.id} ({detail})"],
            "advisory_warnings": [],
            "receipt_summary": summary,
        }

    # Failure check (on current_evidence_hash): ALWAYS blocks in both advisory and required modes.
    failed_details: list[str] = []
    if receipt["status"] != "passed":
        failed_details.append(f"receipt status={receipt['status']}")
    for p in sorted(expected_checks):
        entry = entries_by_path[p]
        ec = entry["exit_code"]
        zero_tests = (
            entry.get("runner") in ("pytest", "unittest")
            and entry.get("passed_count") == 0
        )
        if (
            entry["status"] != "passed"
            or not _is_strict_int(ec)
            or ec != 0
            or not _is_valid_sha256(entry["sha256"])
            or zero_tests
        ):
            reason = entry.get("failure_reason")
            if zero_tests and not reason:
                reason = "zero_tests_passed"
            tag = f"{p}:{entry['status']}"
            if _is_strict_int(ec) and ec != 0:
                tag += f"(exit={ec})"
            if isinstance(reason, str) and reason:
                tag += f"[{reason}]"
            failed_details.append(tag)

    if failed_details:
        detail = "; ".join(failed_details)
        return {
            "claim_id": claim.id,
            "mode": mode,
            "status": "failed",
            "blocking_reasons": [f"check_failed:{claim.id} ({detail})"],
            "advisory_warnings": [],
            "receipt_summary": summary,
        }

    return {
        "claim_id": claim.id,
        "mode": mode,
        "status": "passed",
        "blocking_reasons": [],
        "advisory_warnings": [],
        "receipt_summary": summary,
    }
