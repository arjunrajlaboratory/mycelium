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
import datetime as dt
import configparser
import fnmatch
import hashlib
import math
import os
import re
import secrets
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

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
_ISO8601_UTC_RE = re.compile(
    r"\A(?P<y>\d{4})-(?P<mo>\d{2})-(?P<d>\d{2})T"
    r"(?P<h>\d{2}):(?P<mi>\d{2}):(?P<s>\d{2})"
    r"(?:\.(?P<frac>\d{1,6}))?"
    r"(?:Z|\+00:00)\Z"
)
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
_DESCENDANT_SENTINEL_GRACE_S = 0.5

_REQUIRED_CHECK_ENTRY_KEYS = (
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
)

# Pure-stdlib unittest bootstrap that compiles ONLY the exact raw source bytes
# from disk (bypassing .pyc bytecode caches and sys.path/module-name collisions),
# verifies the SHA-256 against MYCELIUM_EXPECTED_CHECK_SHA256 when set, supports
# package-relative imports when nested under repo __init__.py packages, and
# requires testsRun > 0.
_NO_PYC_SITECUSTOMIZE = "\n".join(
    [
        "import importlib.machinery as _im",
        "import importlib.util as _iu",
        "import os as _os",
        "import sys as _sys",
        "_sys.dont_write_bytecode = True",
        "_root = _os.environ.get('MYCELIUM_NO_PYC_ROOT')",
        "if _root:",
        "    _root_real = _os.path.realpath(_root)",
        "    def _in_repo(p):",
        "        try:",
        "            rp = _os.path.realpath(_os.fspath(p))",
        "        except (TypeError, OSError):",
        "            return False",
        "        return rp == _root_real or rp.startswith(_root_real + _os.sep)",
        "    _orig_get_code = _im.SourceFileLoader.get_code",
        "    def _no_pyc_get_code(self, fullname):",
        "        sp = getattr(self, 'path', None)",
        "        if isinstance(sp, str) and _in_repo(sp):",
        "            return self.source_to_code(self.get_data(sp), sp)",
        "        return _orig_get_code(self, fullname)",
        "    _im.SourceFileLoader.get_code = _no_pyc_get_code",
        "    def _patch_pytest_rw(mod):",
        "        orig = getattr(mod, '_read_pyc', None)",
        "        if callable(orig) and not getattr(orig, '_mycelium_patched', False):",
        "            def _wrapped_read_pyc(*args, **kwargs):",
        "                src = args[0] if args else kwargs.get('source')",
        "                if src is not None and _in_repo(src):",
        "                    return None",
        "                return orig(*args, **kwargs)",
        "            _wrapped_read_pyc._mycelium_patched = True",
        "            mod._read_pyc = _wrapped_read_pyc",
        "    _xpass_log = _os.environ.pop('MYCELIUM_PYTEST_XPASS_LOG', None)",
        "    _expected_junit = _os.environ.pop('MYCELIUM_PYTEST_JUNIT_XML', None)",
        "    _expected_junit_real = _os.path.realpath(_expected_junit) if _expected_junit else None",
        "    _active_path = _os.environ.pop('MYCELIUM_NO_PYC_ACTIVE', None)",
        "    _active_tok = _os.environ.pop('MYCELIUM_NO_PYC_TOKEN', None)",
        "    _xpass_count = [0]",
        "    def _matches_junit(obj):",
        "        if not _expected_junit_real:",
        "            return False",
        "        lf = getattr(obj, 'logfile', None)",
        "        if not isinstance(lf, (str, _os.PathLike)):",
        "            return False",
        "        try:",
        "            return _os.path.realpath(_os.fspath(lf)) == _expected_junit_real",
        "        except OSError:",
        "            return False",
        "    def _write_xpass_count():",
        "        if _xpass_log:",
        "            try:",
        "                with open(_xpass_log, 'w', encoding='utf-8') as _xf:",
        "                    _xf.write(str(_xpass_count[0]))",
        "            except OSError:",
        "                pass",
        "    def _write_pytest_guard():",
        "        if _active_path and _active_tok:",
        "            try:",
        "                _val = 'OPTIMIZE_ENABLED' if _sys.flags.optimize else _active_tok",
        "                with open(_active_path, 'w', encoding='utf-8') as _af:",
        "                    _af.write(_val)",
        "            except OSError:",
        "                pass",
        "    def _patch_pytest_junit(mod):",
        "        if not _xpass_log and not _expected_junit_real:",
        "            return",
        "        cls = getattr(mod, 'LogXML', None)",
        "        if cls is None:",
        "            return",
        "        orig = getattr(cls, 'pytest_runtest_logreport', None)",
        "        if callable(orig) and not getattr(orig, '_mycelium_xpass_patched', False):",
        "            def _wrapped_logreport(self, report):",
        "                if (",
        "                    _matches_junit(self)",
        "                    and getattr(report, 'when', None) == 'call'",
        "                    and getattr(report, 'outcome', None) == 'passed'",
        "                    and hasattr(report, 'wasxfail')",
        "                ):",
        "                    _xpass_count[0] += 1",
        "                if _matches_junit(self):",
        "                    _write_xpass_count()",
        "                return orig(self, report)",
        "            _wrapped_logreport._mycelium_xpass_patched = True",
        "            cls.pytest_runtest_logreport = _wrapped_logreport",
        "        orig_fin = getattr(cls, 'pytest_sessionfinish', None)",
        "        if callable(orig_fin) and not getattr(orig_fin, '_mycelium_guard_patched', False):",
        "            def _wrapped_finish(self, *args, **kwargs):",
        "                res = orig_fin(self, *args, **kwargs)",
        "                if _matches_junit(self):",
        "                    _write_xpass_count()",
        "                    _write_pytest_guard()",
        "                return res",
        "            _wrapped_finish._mycelium_guard_patched = True",
        "            cls.pytest_sessionfinish = _wrapped_finish",
        "    if '_pytest.assertion.rewrite' in _sys.modules:",
        "        _patch_pytest_rw(_sys.modules['_pytest.assertion.rewrite'])",
        "    if '_pytest.junitxml' in _sys.modules:",
        "        _patch_pytest_junit(_sys.modules['_pytest.junitxml'])",
        "    class _PytestNoPycFinder:",
        "        def find_spec(self, fullname, path, target=None):",
        "            if fullname not in ('_pytest.assertion.rewrite', '_pytest.junitxml'):",
        "                return None",
        "            for finder in list(_sys.meta_path):",
        "                if finder is self or not hasattr(finder, 'find_spec'):",
        "                    continue",
        "                spec = finder.find_spec(fullname, path, target)",
        "                if spec is not None and spec.loader is not None and hasattr(spec.loader, 'exec_module'):",
        "                    orig_exec = spec.loader.exec_module",
        "                    def _exec(module, _oe=orig_exec, _fn=fullname):",
        "                        _oe(module)",
        "                        if _fn == '_pytest.assertion.rewrite':",
        "                            _patch_pytest_rw(module)",
        "                        elif _fn == '_pytest.junitxml':",
        "                            _patch_pytest_junit(module)",
        "                    spec.loader.exec_module = _exec",
        "                    return spec",
        "            return None",
        "    _sys.meta_path.insert(0, _PytestNoPycFinder())",
        "_here = _os.path.realpath(_os.path.dirname(__file__))",
        "for _entry in list(_sys.path):",
        "    if not isinstance(_entry, str) or not _entry:",
        "        continue",
        "    try:",
        "        if _os.path.realpath(_entry) == _here:",
        "            continue",
        "        _cand = _os.path.join(_entry, 'sitecustomize.py')",
        "        if _os.path.isfile(_cand):",
        "            _sp = _iu.spec_from_file_location('_mycelium_chained_sitecustomize', _cand)",
        "            if _sp and _sp.loader:",
        "                _m = _iu.module_from_spec(_sp)",
        "                _sp.loader.exec_module(_m)",
        "            break",
        "    except Exception:",
        "        break",
    ]
)

# Pure-stdlib plain-Python check bootstrap that runs inside the check interpreter itself
# (so `-I`/`-S` launchers and warm-up launcher processes cannot bypass live-source loading
# or assert checking) [R22-P2-1, R22-P2-2].
_PYTHON_BOOTSTRAP = "\n".join(
    [
        "import hashlib, importlib.machinery, os, stat, sys, types",
        "sys.dont_write_bytecode = True",
        "_guard_path = os.environ.pop('MYCELIUM_PY_GUARD_ACTIVE', None)",
        "_guard_tok = os.environ.pop('MYCELIUM_PY_GUARD_TOKEN', None)",
        "if sys.flags.optimize:",
        "    if _guard_path:",
        "        try:",
        "            with open(_guard_path, 'w', encoding='utf-8') as _gf:",
        "                _gf.write('OPTIMIZE_ENABLED')",
        "        except OSError:",
        "            pass",
        "    sys.stderr.write('MYCELIUM_PYTHON_OPTIMIZE_ENABLED\\n')",
        "    sys.exit(1)",
        "_root = os.path.abspath(os.getcwd())",
        "_root_real = os.path.realpath(_root)",
        "_orig_get_code = importlib.machinery.SourceFileLoader.get_code",
        "def _no_pyc_get_code(self, fullname):",
        "    sp = getattr(self, 'path', None)",
        "    if isinstance(sp, str):",
        "        try:",
        "            rp = os.path.realpath(sp)",
        "        except OSError:",
        "            rp = None",
        "        if rp and (rp == _root_real or rp.startswith(_root_real + os.sep)):",
        "            return self.source_to_code(self.get_data(sp), sp)",
        "    return _orig_get_code(self, fullname)",
        "importlib.machinery.SourceFileLoader.get_code = _no_pyc_get_code",
        "def _read_reg(path):",
        "    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)",
        "    fd = os.open(path, flags)",
        "    try:",
        "        if not stat.S_ISREG(os.fstat(fd).st_mode):",
        "            raise RuntimeError('non-regular check source: ' + path)",
        "        with os.fdopen(fd, 'rb') as fh:",
        "            fd = -1",
        "            return fh.read()",
        "    finally:",
        "        if fd >= 0:",
        "            os.close(fd)",
        "p = os.path.abspath(sys.argv[1])",
        "src = _read_reg(p)",
        "exp = os.environ.pop('MYCELIUM_EXPECTED_CHECK_SHA256', None)",
        "if exp and hashlib.sha256(src).hexdigest() != exp:",
        "    raise RuntimeError('check source changed before exec')",
        "if _guard_path and _guard_tok:",
        "    try:",
        "        with open(_guard_path, 'w', encoding='utf-8') as _gf:",
        "            _gf.write(_guard_tok)",
        "    except OSError:",
        "        pass",
        "if not sys.flags.isolated and not getattr(sys.flags, 'safe_path', 0):",
        "    _script_dir = os.path.dirname(p)",
        "    if sys.path and sys.path[0] == '':",
        "        sys.path[0] = _script_dir",
        "    elif _script_dir not in sys.path:",
        "        sys.path.insert(0, _script_dir)",
        "sys.argv = [p]",
        "_main = types.ModuleType('__main__')",
        "_main.__file__ = p",
        "_main.__package__ = None",
        "_main.__cached__ = None",
        "_main.__spec__ = None",
        "sys.modules['__main__'] = _main",
        "exec(compile(src, p, 'exec'), _main.__dict__)",
    ]
)

_UNITTEST_BOOTSTRAP = "\n".join(
    [
        "import hashlib, importlib.machinery, os, stat, sys, types, unittest",
        "sys.dont_write_bytecode = True",
        "if sys.flags.optimize:",
        "    sys.stderr.write('MYCELIUM_PYTHON_OPTIMIZE_ENABLED\\n')",
        "    sys.exit(1)",
        "root = os.path.abspath(os.getcwd())",
        "_root_real = os.path.realpath(root)",
        "_orig_get_code = importlib.machinery.SourceFileLoader.get_code",
        "def _no_pyc_get_code(self, fullname):",
        "    sp = getattr(self, 'path', None)",
        "    if isinstance(sp, str):",
        "        try:",
        "            rp = os.path.realpath(sp)",
        "        except OSError:",
        "            rp = None",
        "        if rp and (rp == _root_real or rp.startswith(_root_real + os.sep)):",
        "            return self.source_to_code(self.get_data(sp), sp)",
        "    return _orig_get_code(self, fullname)",
        "importlib.machinery.SourceFileLoader.get_code = _no_pyc_get_code",
        "def _read_reg(path):",
        "    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)",
        "    fd = os.open(path, flags)",
        "    try:",
        "        if not stat.S_ISREG(os.fstat(fd).st_mode):",
        "            raise RuntimeError('non-regular check source: ' + path)",
        "        with os.fdopen(fd, 'rb') as fh:",
        "            fd = -1",
        "            return fh.read()",
        "    finally:",
        "        if fd >= 0:",
        "            os.close(fd)",
        "p = os.path.abspath(sys.argv[1])",
        "src = _read_reg(p)",
        "exp = os.environ.get('MYCELIUM_EXPECTED_CHECK_SHA256')",
        "if exp and hashlib.sha256(src).hexdigest() != exp:",
        "    raise RuntimeError('check source changed before exec')",
        "is_init = os.path.basename(p) == '__init__.py'",
        "pkg_dirs = []",
        "cur = os.path.dirname(os.path.dirname(p)) if is_init else os.path.dirname(p)",
        "while cur != root and cur.startswith(root + os.sep) and os.path.isfile(os.path.join(cur, '__init__.py')):",
        "    pkg_dirs.append(cur)",
        "    parent = os.path.dirname(cur)",
        "    if parent == cur:",
        "        break",
        "    cur = parent",
        "pkg_dirs.reverse()",
        "if pkg_dirs:",
        "    if cur not in sys.path:",
        "        sys.path.insert(0, cur)",
        "    parts = []",
        "    for d in pkg_dirs:",
        "        parts.append(os.path.basename(d))",
        "        qname = '.'.join(parts)",
        "        init_p = os.path.join(d, '__init__.py')",
        "        if qname not in sys.modules or getattr(sys.modules[qname], '__file__', None) != init_p:",
        "            spec = importlib.machinery.ModuleSpec(qname, importlib.machinery.SourceFileLoader(qname, init_p), origin=init_p, is_package=True)",
        "            spec.submodule_search_locations = [d]",
        "            pkg = types.ModuleType(qname)",
        "            pkg.__file__ = init_p",
        "            pkg.__path__ = [d]",
        "            pkg.__package__ = qname",
        "            pkg.__spec__ = spec",
        "            pkg.__loader__ = spec.loader",
        "            sys.modules[qname] = pkg",
        "            if len(parts) > 1:",
        "                _p_mod = sys.modules['.'.join(parts[:-1])]",
        "                if not hasattr(_p_mod, parts[-1]):",
        "                    setattr(_p_mod, parts[-1], pkg)",
        "            exec(compile(_read_reg(init_p), init_p, 'exec'), pkg.__dict__)",
        "    pkg_name = '.'.join(parts)",
        "    stem = os.path.splitext(os.path.basename(p))[0]",
        "    mod_name = pkg_name + '.' + os.path.basename(os.path.dirname(p)) if is_init else pkg_name + '.' + stem",
        "    if is_init:",
        "        pkg_name = mod_name",
        "else:",
        "    if is_init and os.path.dirname(p) != root:",
        "        pkg_name = os.path.basename(os.path.dirname(p))",
        "        mod_name = pkg_name",
        "    else:",
        "        pkg_name = ''",
        "        mod_name = '_mycelium_check_target'",
        "_prev_mod = sys.modules.get(mod_name)",
        "_prev_file = getattr(_prev_mod, '__file__', None) if _prev_mod is not None else None",
        "if _prev_mod is not None and isinstance(_prev_file, str) and os.path.realpath(_prev_file) == os.path.realpath(p):",
        "    if exp and hashlib.sha256(_read_reg(p)).hexdigest() != exp:",
        "        raise RuntimeError('check source changed before exec')",
        "    mod = _prev_mod",
        "else:",
        "    mod_spec = importlib.machinery.ModuleSpec(mod_name, importlib.machinery.SourceFileLoader(mod_name, p), origin=p, is_package=is_init)",
        "    if is_init:",
        "        mod_spec.submodule_search_locations = [os.path.dirname(p)]",
        "    mod = types.ModuleType(mod_name)",
        "    mod.__file__ = p",
        "    mod.__package__ = pkg_name",
        "    mod.__spec__ = mod_spec",
        "    mod.__loader__ = mod_spec.loader",
        "    if is_init:",
        "        mod.__path__ = [os.path.dirname(p)]",
        "    sys.modules[mod_name] = mod",
        "    if '.' in mod_name:",
        "        _parent_name, _child_attr = mod_name.rsplit('.', 1)",
        "        if _parent_name in sys.modules:",
        "            _p_mod = sys.modules[_parent_name]",
        "            if (not hasattr(_p_mod, _child_attr)) or (_prev_mod is not None and getattr(_p_mod, _child_attr, None) is _prev_mod):",
        "                setattr(_p_mod, _child_attr, mod)",
        "    exec(compile(src, p, 'exec'), mod.__dict__)",
        "suite = unittest.defaultTestLoader.loadTestsFromModule(mod)",
        "res = unittest.TextTestRunner(verbosity=2).run(suite)",
        "sys.exit(0 if (res.wasSuccessful() and res.testsRun > 0) else 1)",
    ]
)


def _model() -> Any:
    """Return active `claim_ledger` when already loaded (preserving facade patches), else `claim_model`.

    Avoids importing `claim_ledger` transitively when callers use `claim_model` directly.
    """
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
    mod = sys.modules.get("claim_model")
    if mod is not None:
        return mod
    import claim_model as mod  # noqa: PLC0415

    return mod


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


def _is_valid_iso8601_utc(val: Any) -> bool:
    """Validate an ISO-8601 UTC timestamp string (Python 3.10+ compatible)."""
    if not isinstance(val, str):
        return False
    m = _ISO8601_UTC_RE.match(val)
    if not m:
        return False
    frac = m.group("frac")
    microsecond = int(frac.ljust(6, "0")) if frac else 0
    try:
        dt.datetime(
            int(m.group("y")),
            int(m.group("mo")),
            int(m.group("d")),
            int(m.group("h")),
            int(m.group("mi")),
            int(m.group("s")),
            microsecond,
            tzinfo=dt.timezone.utc,
        )
    except ValueError:
        return False
    return True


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
    cl = _model()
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


def _sanitize_python_env(
    env: dict[str, str], *, strip_pytest_addopts: bool = False
) -> dict[str, str]:
    """Return a copy of ``env`` with Python/pytest option-injection variables removed."""
    cleaned = dict(env)
    cleaned.pop("PYTHONOPTIMIZE", None)
    cleaned.pop("PYTHONINSPECT", None)
    cleaned.pop("PYTHONSTARTUP", None)
    if strip_pytest_addopts:
        cleaned.pop("PYTEST_ADDOPTS", None)
    return cleaned


def _probe_pytest_available(python_exe: str, env: dict[str, str]) -> bool:
    """Return True if `[python_exe, '-m', 'pytest', '--version']` exits 0 (cached per exe)."""
    cached = _PYTEST_AVAILABLE_CACHE.get(python_exe)
    if cached is not None:
        return cached
    available = False
    probe_env = _sanitize_python_env(env, strip_pytest_addopts=True)
    try:
        with tempfile.TemporaryDirectory(prefix="mycelium-pytest-probe-") as tmp_dir:
            proc = subprocess.run(
                [python_exe, "-m", "pytest", "--version"],
                cwd=tmp_dir,
                env=probe_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_PYTEST_PROBE_TIMEOUT_S,
                check=False,
            )
            available = proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        available = False
    _PYTEST_AVAILABLE_CACHE[python_exe] = available
    return available


def _split_ini_patterns(raw: str) -> list[str]:
    """Split INI `python_files` value using pytest-compatible shell lexing (stripping quotes) [R20-P2-2]."""
    if not raw or not raw.strip():
        return []
    try:
        return [tok for tok in shlex.split(raw) if tok]
    except ValueError:
        return [tok.strip('"').strip("'") for tok in raw.split() if tok.strip('"').strip("'")]


def _strip_toml_comment(line: str) -> str:
    """Strip a TOML `#` comment outside single- or double-quoted strings."""
    in_dq = False
    in_sq = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_dq:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "#":
                return line[:idx]
    return line


def _toml_bracket_balance(text: str) -> int:
    """Return unquoted `[` minus `]` nesting depth for TOML array continuation [R21-P2-3]."""
    depth = 0
    in_dq = False
    in_sq = False
    escaped = False
    for ch in text:
        if in_dq:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
    return depth


def _unescape_toml_basic_string(raw: str, *, multiline: bool = False) -> str:
    """Decode a TOML 1.0 basic string (single-line or `\"\"\"...\"\"\"`), honoring line-ending
    backslash trimming and `\\uXXXX` / `\\UXXXXXXXX` Unicode scalar escapes [R22-P2-4, R25-P1-1]."""
    if multiline:
        if raw.startswith("\r\n"):
            raw = raw[2:]
        elif raw.startswith("\n"):
            raw = raw[1:]
    out: list[str] = []
    i = 0
    n = len(raw)
    esc_map = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
    while i < n:
        ch = raw[i]
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("unterminated TOML escape sequence")
            if multiline:
                # Line-ending backslash: `\` followed by optional horizontal whitespace and
                # a newline trims the backslash and ALL following whitespace/newlines.
                j = i + 1
                while j < n and raw[j] in (" ", "\t"):
                    j += 1
                if j < n and raw[j] in ("\n", "\r"):
                    while j < n and raw[j] in (" ", "\t", "\r", "\n"):
                        j += 1
                    i = j
                    continue
            nxt = raw[i + 1]
            if nxt in esc_map:
                out.append(esc_map[nxt])
                i += 2
                continue
            if nxt in ("u", "U"):
                width = 4 if nxt == "u" else 8
                hex_part = raw[i + 2 : i + 2 + width]
                if len(hex_part) != width or not all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    raise ValueError(f"invalid TOML Unicode escape: \\{nxt}{hex_part}")
                cp = int(hex_part, 16)
                if cp > 0x10FFFF or (0xD800 <= cp <= 0xDFFF):
                    raise ValueError(f"invalid TOML Unicode scalar value: U+{cp:04X}")
                out.append(chr(cp))
                i += 2 + width
                continue
            raise ValueError(f"invalid TOML escape: \\{nxt}")
        out.append(ch)
        i += 1
    return "".join(out)


def _trim_toml_multiline_literal(raw: str) -> str:
    """Trim a single immediate leading newline from a TOML `'''...'''` literal string."""
    if raw.startswith("\r\n"):
        return raw[2:]
    if raw.startswith("\n"):
        return raw[1:]
    return raw


def _parse_toml_string_array(arr_text: str) -> list[str]:
    """Parse quoted string items (single-line or multiline) from a TOML `[...]` array literal."""
    inner = arr_text[1:-1]
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch in " \t\r\n,":
            i += 1
            continue
        if inner.startswith('"""', i):
            i += 3
            start = i
            while i < n and not inner.startswith('"""', i):
                if inner[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
            val = _unescape_toml_basic_string(inner[start:i], multiline=True).strip()
            if inner.startswith('"""', i):
                i += 3
            if val:
                out.append(val)
        elif inner.startswith("'''", i):
            i += 3
            start = i
            end = inner.find("'''", start)
            if end == -1:
                val = _trim_toml_multiline_literal(inner[start:]).strip()
                i = n
            else:
                val = _trim_toml_multiline_literal(inner[start:end]).strip()
                i = end + 3
            if val:
                out.append(val)
        elif ch == '"':
            i += 1
            start = i
            while i < n:
                if inner[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if inner[i] == '"':
                    break
                i += 1
            val = _unescape_toml_basic_string(inner[start:i], multiline=False).strip()
            if i < n and inner[i] == '"':
                i += 1
            if val:
                out.append(val)
        elif ch == "'":
            i += 1
            start = i
            while i < n and inner[i] != "'":
                i += 1
            val = inner[start:i].strip()
            if i < n and inner[i] == "'":
                i += 1
            if val:
                out.append(val)
        else:
            i += 1
    return out


_TOML_BARE_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")
_TOML_INT_DEC_RE = re.compile(r"\A[+-]?(?:0|[1-9](?:_?[0-9])*)\Z")
_TOML_INT_HEX_RE = re.compile(r"\A0x[0-9a-fA-F](?:_?[0-9a-fA-F])*\Z")
_TOML_INT_OCT_RE = re.compile(r"\A0o[0-7](?:_?[0-7])*\Z")
_TOML_INT_BIN_RE = re.compile(r"\A0b[01](?:_?[01])*\Z")
_TOML_FLOAT_SPECIAL_RE = re.compile(r"\A[+-]?(?:inf|nan)\Z")
_TOML_FLOAT_DEC_RE = re.compile(
    r"\A[+-]?(?:0|[1-9](?:_?[0-9])*)"
    r"(?:\.[0-9](?:_?[0-9])*(?:[eE][+-]?[0-9](?:_?[0-9])*)?|[eE][+-]?[0-9](?:_?[0-9])*)\Z"
)
_TOML_DATE_RE = re.compile(r"\A(\d{4})-(\d{2})-(\d{2})\Z")
_TOML_TIME_RE = re.compile(r"\A(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\Z")
_TOML_DATETIME_RE = re.compile(
    r"\A(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?"
    r"(?:([Zz])|([+-])(\d{2}):(\d{2}))?\Z"
)


def _check_toml_control_chars(raw: str, *, multiline: bool) -> None:
    """Reject illegal unescaped TOML 1.0 control chars and bare CR."""
    n = len(raw)
    for i, ch in enumerate(raw):
        o = ord(ch)
        if ch == "\r":
            if multiline and i + 1 < n and raw[i + 1] == "\n":
                continue
            raise ValueError("bare CR in TOML text")
        if ch == "\n":
            if multiline:
                continue
            raise ValueError("unescaped newline in TOML single-line string")
        if ch == "\t":
            continue
        if o < 0x20 or o == 0x7F:
            raise ValueError(f"illegal control character U+{o:04X} in TOML")


def _parse_toml_bare_scalar(raw: str) -> Any:
    """Validate and decode a TOML 1.0 bare scalar (bool, int, float, RFC 3339 date/time);
    raises `ValueError` on arbitrary bare identifiers like `version = nonsense` [R26-P2-1]."""
    if raw == "true":
        return True
    if raw == "false":
        return False
    if _TOML_INT_DEC_RE.fullmatch(raw):
        return int(raw.replace("_", ""), 10)
    if _TOML_INT_HEX_RE.fullmatch(raw):
        return int(raw.replace("_", ""), 16)
    if _TOML_INT_OCT_RE.fullmatch(raw):
        return int(raw.replace("_", ""), 8)
    if _TOML_INT_BIN_RE.fullmatch(raw):
        return int(raw.replace("_", ""), 2)
    if _TOML_FLOAT_SPECIAL_RE.fullmatch(raw):
        return float(raw)
    if _TOML_FLOAT_DEC_RE.fullmatch(raw):
        return float(raw.replace("_", ""))
    m_dt = _TOML_DATETIME_RE.fullmatch(raw)
    if m_dt:
        y, mo, d = int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3))
        hh, mm, ss = int(m_dt.group(4)), int(m_dt.group(5)), int(m_dt.group(6))
        frac = m_dt.group(7)
        us = int((frac[:6]).ljust(6, "0")) if frac else 0
        tz: dt.timezone | None = None
        if m_dt.group(8):
            tz = dt.timezone.utc
        elif m_dt.group(9):
            off_h, off_m = int(m_dt.group(10)), int(m_dt.group(11))
            if off_h > 23 or off_m > 59:
                raise ValueError(f"invalid TOML timezone offset: {raw!r}")
            delta = dt.timedelta(hours=off_h, minutes=off_m)
            tz = dt.timezone(delta if m_dt.group(9) == "+" else -delta)
        return dt.datetime(y, mo, d, hh, mm, ss, us, tzinfo=tz)
    m_d = _TOML_DATE_RE.fullmatch(raw)
    if m_d:
        return dt.date(int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3)))
    m_t = _TOML_TIME_RE.fullmatch(raw)
    if m_t:
        frac = m_t.group(4)
        us = int((frac[:6]).ljust(6, "0")) if frac else 0
        return dt.time(int(m_t.group(1)), int(m_t.group(2)), int(m_t.group(3)), us)
    raise ValueError(f"invalid TOML bare value: {raw!r}")


def _skip_toml_ws_and_comments(s: str, pos: int) -> int:
    n = len(s)
    while pos < n:
        ch = s[pos]
        if ch in " \t\n":
            pos += 1
        elif ch == "\r":
            if pos + 1 < n and s[pos + 1] == "\n":
                pos += 2
            else:
                raise ValueError("bare CR in TOML document")
        elif ch == "#":
            pos += 1
            while pos < n and s[pos] != "\n":
                c = s[pos]
                o = ord(c)
                if c == "\r":
                    if pos + 1 < n and s[pos + 1] == "\n":
                        pos += 1
                        break
                    raise ValueError("bare CR in TOML comment")
                if c != "\t" and (o < 0x20 or o == 0x7F):
                    raise ValueError(f"illegal control character U+{o:04X} in TOML comment")
                pos += 1
        else:
            break
    return pos


def _parse_toml_key_at(s: str, pos: int) -> tuple[tuple[str, ...] | None, int]:
    """Parse a TOML 1.0 dotted key starting at `pos` (bare, basic, or literal segments)."""
    n = len(s)
    parts: list[str] = []
    while pos < n:
        while pos < n and s[pos] in " \t":
            pos += 1
        if pos >= n:
            return None, pos
        ch = s[pos]
        if ch == '"':
            pos += 1
            start = pos
            while pos < n:
                if s[pos] in ("\n", "\r"):
                    raise ValueError("unterminated TOML quoted key")
                if s[pos] == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if s[pos] == '"':
                    break
                pos += 1
            if pos >= n or s[pos] != '"':
                return None, pos
            raw_seg = s[start:pos]
            _check_toml_control_chars(raw_seg, multiline=False)
            parts.append(_unescape_toml_basic_string(raw_seg, multiline=False))
            pos += 1
        elif ch == "'":
            pos += 1
            start = pos
            while pos < n and s[pos] not in ("'", "\n", "\r"):
                pos += 1
            if pos >= n or s[pos] != "'":
                return None, pos
            raw_seg = s[start:pos]
            _check_toml_control_chars(raw_seg, multiline=False)
            parts.append(raw_seg)
            pos += 1
        else:
            start = pos
            while pos < n and s[pos] not in ".= \t\r\n\"'[]{},#":
                pos += 1
            seg = s[start:pos]
            if not seg or not _TOML_BARE_KEY_RE.fullmatch(seg):
                return None, pos
            parts.append(seg)
        while pos < n and s[pos] in " \t":
            pos += 1
        if pos < n and s[pos] == ".":
            pos += 1
            continue
        break
    return (tuple(parts) if parts else None), pos


def _freeze_toml_subtree(obj: Any, frozen_tables: set[int]) -> None:
    if isinstance(obj, dict):
        frozen_tables.add(id(obj))
        for v in obj.values():
            _freeze_toml_subtree(v, frozen_tables)
    elif isinstance(obj, list):
        for item in obj:
            _freeze_toml_subtree(item, frozen_tables)


def _set_toml_dotted(
    target: dict[str, Any],
    key_parts: tuple[str, ...],
    val: Any,
    *,
    explicit_tables: set[int],
    header_tables: set[int],
    frozen_tables: set[int],
) -> None:
    cur = target
    for seg in key_parts[:-1]:
        if id(cur) in frozen_tables:
            raise ValueError(f"cannot mutate immutable TOML table at {seg!r}")
        if seg in cur:
            nxt = cur[seg]
            if not isinstance(nxt, dict):
                raise ValueError(f"cannot redefine TOML non-table key {seg!r}")
            if id(nxt) in frozen_tables or id(nxt) in header_tables:
                raise ValueError(f"cannot extend TOML table {seg!r} via dotted key")
            cur = nxt
        else:
            nxt = {}
            cur[seg] = nxt
            explicit_tables.add(id(nxt))
            cur = nxt
    leaf = key_parts[-1]
    if id(cur) in frozen_tables:
        raise ValueError(f"cannot mutate immutable TOML table at {leaf!r}")
    if leaf in cur:
        raise ValueError(f"duplicate TOML key {leaf!r}")
    cur[leaf] = val


def _parse_toml_value_at(
    s: str,
    pos: int,
    depth: int = 0,
    *,
    frozen_tables: set[int],
    inline_only: bool = False,
) -> tuple[Any, int]:
    """Recursive-descent TOML 1.0 value parser (Python 3.10 fallback without `tomllib`)
    supporting strings (single/multiline basic & literal with `\\u`/`\\U` escapes), validated
    scalars, arrays, and nested inline tables; raises `ValueError` on malformed TOML
    [R21-P2-3, R22-P2-4, R23-P2-1, R24-P1-2, R25-P1-1, R25-P2-4, R26-P2-1]."""
    n = len(s)
    if inline_only:
        while pos < n and s[pos] in " \t":
            pos += 1
    else:
        pos = _skip_toml_ws_and_comments(s, pos)
    if pos >= n or depth > 32:
        raise ValueError("unexpected end of TOML value")
    if s.startswith('"""', pos):
        pos += 3
        start = pos
        while pos < n and not s.startswith('"""', pos):
            if s[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            pos += 1
        if not s.startswith('"""', pos):
            raise ValueError("unterminated TOML multiline basic string")
        raw_body = s[start:pos]
        _check_toml_control_chars(raw_body, multiline=True)
        val = _unescape_toml_basic_string(raw_body, multiline=True)
        pos += 3
        # Handle up to 2 extra quotes immediately before closing `"""` per TOML 1.0.
        extra_q = 0
        while pos < n and s[pos] == '"' and extra_q < 2:
            val += '"'
            pos += 1
            extra_q += 1
        if pos < n and s[pos] == '"':
            raise ValueError("too many quotes closing TOML multiline basic string")
        return val, pos
    if s.startswith("'''", pos):
        pos += 3
        start = pos
        end = s.find("'''", start)
        if end == -1:
            raise ValueError("unterminated TOML multiline literal string")
        raw_body = s[start:end]
        _check_toml_control_chars(raw_body, multiline=True)
        val = _trim_toml_multiline_literal(raw_body)
        pos = end + 3
        extra_q = 0
        while pos < n and s[pos] == "'" and extra_q < 2:
            val += "'"
            pos += 1
            extra_q += 1
        if pos < n and s[pos] == "'":
            raise ValueError("too many quotes closing TOML multiline literal string")
        return val, pos
    ch = s[pos]
    if ch == '"':
        pos += 1
        start = pos
        while pos < n:
            if s[pos] in ("\n", "\r"):
                raise ValueError("unterminated TOML basic string")
            if s[pos] == "\\" and pos + 1 < n:
                pos += 2
                continue
            if s[pos] == '"':
                break
            pos += 1
        if pos >= n or s[pos] != '"':
            raise ValueError("unterminated TOML basic string")
        raw_body = s[start:pos]
        _check_toml_control_chars(raw_body, multiline=False)
        val = _unescape_toml_basic_string(raw_body, multiline=False)
        return val, pos + 1
    if ch == "'":
        pos += 1
        start = pos
        while pos < n and s[pos] not in ("'", "\n", "\r"):
            pos += 1
        if pos >= n or s[pos] != "'":
            raise ValueError("unterminated TOML literal string")
        raw_body = s[start:pos]
        _check_toml_control_chars(raw_body, multiline=False)
        return raw_body, pos + 1
    if ch == "[":
        pos += 1
        items: list[Any] = []
        while pos < n:
            pos = _skip_toml_ws_and_comments(s, pos)
            if pos >= n:
                raise ValueError("unterminated TOML array")
            if s[pos] == "]":
                return items, pos + 1
            item, new_pos = _parse_toml_value_at(
                s, pos, depth + 1, frozen_tables=frozen_tables, inline_only=False
            )
            items.append(item)
            pos = _skip_toml_ws_and_comments(s, new_pos)
            if pos < n and s[pos] == ",":
                pos += 1
            elif pos < n and s[pos] == "]":
                return items, pos + 1
            else:
                raise ValueError("expected ',' or ']' in TOML array")
        raise ValueError("unterminated TOML array")
    if ch == "{":
        pos += 1
        tbl: dict[str, Any] = {}
        inl_explicit: set[int] = set()
        inl_header: set[int] = set()
        first = True
        while pos < n:
            while pos < n and s[pos] in " \t":
                pos += 1
            if pos >= n:
                raise ValueError("unterminated TOML inline table")
            if s[pos] == "}":
                if not first:
                    raise ValueError("trailing comma in TOML inline table")
                _freeze_toml_subtree(tbl, frozen_tables)
                return tbl, pos + 1
            first = False
            kp, new_pos = _parse_toml_key_at(s, pos)
            if not kp:
                raise ValueError("invalid key in TOML inline table")
            pos = new_pos
            while pos < n and s[pos] in " \t":
                pos += 1
            if pos >= n or s[pos] != "=":
                raise ValueError("expected '=' in TOML inline table")
            pos += 1
            val, pos = _parse_toml_value_at(
                s, pos, depth + 1, frozen_tables=frozen_tables, inline_only=True
            )
            _set_toml_dotted(
                tbl,
                kp,
                val,
                explicit_tables=inl_explicit,
                header_tables=inl_header,
                frozen_tables=frozen_tables,
            )
            while pos < n and s[pos] in " \t":
                pos += 1
            if pos < n and s[pos] == ",":
                pos += 1
            elif pos < n and s[pos] == "}":
                _freeze_toml_subtree(tbl, frozen_tables)
                return tbl, pos + 1
            else:
                raise ValueError("expected ',' or '}' in TOML inline table")
        raise ValueError("unterminated TOML inline table")
    # Bare scalar (int, float, bool, RFC 3339 datetime): scan until delimiter & validate strictly.
    start = pos
    while pos < n and s[pos] not in ",]}#\r\n":
        pos += 1
    raw_scalar = s[start:pos].strip()
    if not raw_scalar:
        raise ValueError("missing TOML value")
    return _parse_toml_bare_scalar(raw_scalar), pos


def _parse_toml_fallback_doc(text: str) -> dict[str, Any]:
    """Pure-stdlib Python 3.10 fallback TOML 1.0 parser producing a nested dict compatible with
    `tomllib.loads` for pytest config discovery; raises `ValueError` on malformed TOML, invalid
    bare values, or duplicate keys/tables [R24-P1-2, R25-P2-4, R26-P2-1]."""
    doc: dict[str, Any] = {}
    cur_table: dict[str, Any] = doc
    explicit_tables: set[int] = {id(doc)}
    header_tables: set[int] = {id(doc)}
    frozen_tables: set[int] = set()
    aot_lists: set[int] = set()
    n = len(text)
    pos = 0
    while pos < n:
        pos = _skip_toml_ws_and_comments(text, pos)
        if pos >= n:
            break
        if text[pos] == "[":
            is_aot = text.startswith("[[", pos)
            pos += 2 if is_aot else 1
            kp, pos = _parse_toml_key_at(text, pos)
            if not kp:
                raise ValueError("invalid TOML table header")
            while pos < n and text[pos] in " \t":
                pos += 1
            if is_aot:
                if not text.startswith("]]", pos):
                    raise ValueError("unterminated TOML array-of-tables header")
                pos += 2
            else:
                if pos >= n or text[pos] != "]":
                    raise ValueError("unterminated TOML table header")
                pos += 1
            while pos < n and text[pos] in " \t":
                pos += 1
            if pos < n and text[pos] not in ("\n", "\r", "#"):
                raise ValueError("unexpected trailing content after TOML table header")
            parent = doc
            for seg in kp[:-1]:
                if id(parent) in frozen_tables:
                    raise ValueError(f"cannot define TOML table under inline table {seg!r}")
                nxt = parent.get(seg)
                if nxt is None:
                    nxt = {}
                    parent[seg] = nxt
                    parent = nxt
                elif isinstance(nxt, list):
                    if id(nxt) not in aot_lists or not nxt or not isinstance(nxt[-1], dict):
                        raise ValueError(f"cannot define TOML table under static array {seg!r}")
                    parent = nxt[-1]
                elif isinstance(nxt, dict):
                    if id(nxt) in frozen_tables:
                        raise ValueError(f"cannot define TOML table under inline table {seg!r}")
                    parent = nxt
                else:
                    raise ValueError(f"cannot redefine TOML scalar {seg!r} as table")
            leaf = kp[-1]
            if id(parent) in frozen_tables:
                raise ValueError(f"cannot define TOML table under inline table {leaf!r}")
            if is_aot:
                arr = parent.get(leaf)
                if arr is None:
                    arr = []
                    parent[leaf] = arr
                    aot_lists.add(id(arr))
                elif not (isinstance(arr, list) and id(arr) in aot_lists):
                    raise ValueError(f"cannot redefine TOML key {leaf!r} as array of tables")
                new_item: dict[str, Any] = {}
                arr.append(new_item)
                explicit_tables.add(id(new_item))
                header_tables.add(id(new_item))
                cur_table = new_item
            else:
                nxt = parent.get(leaf)
                if nxt is None:
                    nxt = {}
                    parent[leaf] = nxt
                    explicit_tables.add(id(nxt))
                    header_tables.add(id(nxt))
                    cur_table = nxt
                elif isinstance(nxt, dict):
                    if id(nxt) in explicit_tables or id(nxt) in frozen_tables:
                        raise ValueError(f"duplicate TOML table declaration: {kp!r}")
                    explicit_tables.add(id(nxt))
                    header_tables.add(id(nxt))
                    cur_table = nxt
                else:
                    raise ValueError(f"cannot redefine TOML key {leaf!r} as table")
            continue
        kp, new_pos = _parse_toml_key_at(text, pos)
        if not kp:
            raise ValueError("invalid TOML key")
        pos = new_pos
        while pos < n and text[pos] in " \t":
            pos += 1
        if pos >= n or text[pos] != "=":
            raise ValueError("expected '=' in TOML key-value assignment")
        pos += 1
        val, pos = _parse_toml_value_at(
            text, pos, 0, frozen_tables=frozen_tables, inline_only=True
        )
        _set_toml_dotted(
            cur_table,
            kp,
            val,
            explicit_tables=explicit_tables,
            header_tables=header_tables,
            frozen_tables=frozen_tables,
        )
        while pos < n and text[pos] in " \t":
            pos += 1
        if pos < n and text[pos] not in ("\n", "\r", "#"):
            raise ValueError("unexpected trailing content after TOML value")
    return doc


def _parse_iniconfig_stdlib(text: str) -> dict[str, dict[str, str]]:
    """Pure-stdlib INI parser matching pytest 9's `iniconfig.parse_ini_data` semantics;
    raises `ValueError` on malformed INI syntax or duplicate sections/keys [R26-P1-1]."""
    if text.startswith("\ufeff"):
        text = text[1:]
    sections: dict[str, dict[str, str]] = {}
    cur_sec: str | None = None
    cur_key: str | None = None
    cur_vals: list[str] | None = None

    def _flush() -> None:
        nonlocal cur_key, cur_vals
        if cur_sec is not None and cur_key is not None and cur_vals is not None:
            sections[cur_sec][cur_key] = "\n".join(cur_vals)
        cur_key = None
        cur_vals = None

    for raw_line in text.splitlines(True):
        c = raw_line.lstrip()[:1]
        if c in ("#", ";"):
            line = ""
        else:
            line = raw_line.rstrip()
        if not line:
            continue
        if line[0] == "[":
            realline = line
            sec_line = line
            for cc in ("#", ";"):
                sec_line = sec_line.split(cc)[0].rstrip()
            if sec_line.endswith("]"):
                _flush()
                sec_name = sec_line[1:-1]
                if not sec_name:
                    raise ValueError("empty INI section name")
                if sec_name in sections:
                    raise ValueError(f"duplicate INI section {sec_name!r}")
                sections[sec_name] = {}
                cur_sec = sec_name
                continue
            if cur_vals is None:
                raise ValueError(f"unexpected INI continuation: {realline!r}")
            cur_vals.append(realline.strip())
            continue
        if not line[0].isspace():
            _flush()
            if cur_sec is None:
                raise ValueError("INI key without section header")
            if "=" in line and (":" not in line or line.index("=") < line.index(":")):
                k, v = line.split("=", 1)
            elif ":" in line:
                k, v = line.split(":", 1)
            else:
                raise ValueError(f"unexpected INI line: {line!r}")
            key_name = k.strip()
            if key_name in sections[cur_sec]:
                raise ValueError(f"duplicate INI key {key_name!r} in [{cur_sec}]")
            val_str = v.strip()
            cur_key = key_name
            cur_vals = [val_str] if val_str else []
            continue
        if cur_vals is None:
            raise ValueError(f"unexpected INI continuation: {line!r}")
        cur_vals.append(line.strip())
    _flush()
    return sections


def _parse_toml_pytest_config(
    text: str, *, allow_bare_pytest: bool = False
) -> tuple[bool, list[str], bool]:
    """Return ``(has_pytest_section, python_files_patterns, parse_error)`` from TOML config.

    Mirrors pytest 9's `_config_from_tool_pytest` and `_config_from_pytest_table`: in
    `pyproject.toml`, an empty `[tool.pytest]` table with no keys and no `[tool.pytest.ini_options]`
    does NOT count as a pytest config, whereas `[tool.pytest.ini_options]`, any non-empty
    `[tool.pytest]`, mixing both non-empty `[tool.pytest]` and `[tool.pytest.ini_options]`, or a
    TOML syntax error stops discovery so pytest fails on the invalid nested file instead of
    falling back to a parent config [R23-P2-1, R23-P2-4, R24-P1-2, R25-P2-4, R26-P1-1].
    """
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        _tomllib = None
    try:
        if _tomllib is not None:
            doc = _tomllib.loads(text)
        else:
            doc = _parse_toml_fallback_doc(text)
    except ValueError:
        return False, [], True
    if not isinstance(doc, dict):
        return False, [], True
    section: dict[str, Any] | None = None
    if allow_bare_pytest:
        if "pytest" in doc:
            if not isinstance(doc["pytest"], dict):
                return False, [], True
            section = doc["pytest"]
        elif any(not isinstance(v, dict) for v in doc.values()):
            # Matches pytest 9 `_config_from_pytest_table` top-level option UsageError.
            return False, [], True
    else:
        if "tool" in doc and not isinstance(doc["tool"], dict):
            return False, [], True
        tool = doc.get("tool")
        if isinstance(tool, dict) and "pytest" in tool:
            if not isinstance(tool["pytest"], dict):
                return False, [], True
            pytest_tbl = tool["pytest"]
            toml_cfg = {k: v for k, v in pytest_tbl.items() if k != "ini_options"}
            ini_opts = pytest_tbl.get("ini_options")
            if ini_opts is not None and not isinstance(ini_opts, dict):
                return False, [], True
            if toml_cfg and ini_opts:
                # Matches pytest 9 UsageError for mixing [tool.pytest] and [tool.pytest.ini_options].
                return False, [], True
            if toml_cfg:
                section = toml_cfg
            elif isinstance(ini_opts, dict):
                section = ini_opts
    if section is None:
        return False, [], False
    raw = section.get("python_files")
    if isinstance(raw, str):
        return True, _split_ini_patterns(raw), False
    if isinstance(raw, list):
        return True, [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()], False
    return True, [], False


def _extract_toml_python_files(text: str, *, allow_bare_pytest: bool = False) -> tuple[bool, list[str]]:
    """Return ``(has_pytest_section, python_files_patterns)`` from TOML config (Python 3.10+)."""
    has_sec, pats, _parse_err = _parse_toml_pytest_config(text, allow_bare_pytest=allow_bare_pytest)
    return has_sec, pats


def _inspect_pytest_config_for_check(
    abs_check: Path, repo_root: Path
) -> tuple[Path | None, list[str], list[Path], Path | None, bool]:
    """Return ``(active_config_path, python_files_patterns, unsafe_config_paths,
    fallback_pyproject, parse_error)`` matching pytest 9's exact discovery precedence, strict
    UTF-8 decoding, syntax-error pinning, and `pyproject.toml` rootdir fallback
    [R19-P2-3, R20-P2-2, R21-P2-2, R21-P2-4, R22-P2-5, R25-P2-4, R26-P1-1, R26-P2-1].

    Order per directory (pytest 9 `CONFIG_LOADERS_BY_NAME`):
    `pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`,
    `pyproject.toml`, `tox.ini`, `setup.cfg`.

    The first four ALWAYS match as soon as present (even when empty). If no active pytest config
    is found inside `repo_root`, `fallback_pyproject` records the nearest regular `pyproject.toml`
    inside `repo_root` so nested subprojects preserve pytest 9's `rootpath` semantics. Any symlinked,
    non-regular, unreadable, or invalid-UTF-8 config encountered before an active regular config is
    reported in `unsafe_config_paths` so callers fail closed instead of skipping it. Any malformed
    TOML/INI syntax sets `parse_error=True` and pins `cfg_path` so neither `pytest` nor `auto`
    mode falls through to a parent config or plain Python execution.
    """
    cl = _model()
    root_real = os.path.realpath(repo_root)
    cur = abs_check.parent
    visited: set[str] = set()
    unsafe_paths: list[Path] = []
    fallback_pyproject: Path | None = None
    candidates = (
        ("pytest.toml", "toml_always", ""),
        (".pytest.toml", "toml_always", ""),
        ("pytest.ini", "ini_always", "pytest"),
        (".pytest.ini", "ini_always", "pytest"),
        ("pyproject.toml", "toml", "tool.pytest"),
        ("tox.ini", "ini", "pytest"),
        ("setup.cfg", "ini", "tool:pytest"),
    )
    while True:
        cur_real = os.path.realpath(cur)
        if cur_real in visited:
            break
        visited.add(cur_real)
        if cur_real != root_real and not cur_real.startswith(root_real + os.sep):
            break
        for fname, kind, sec in candidates:
            cfg_path = cur / fname
            try:
                st = cfg_path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                unsafe_paths.append(cfg_path)
                return None, [], unsafe_paths, fallback_pyproject, False
            if stat.S_ISDIR(st.st_mode):
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                unsafe_paths.append(cfg_path)
                return None, [], unsafe_paths, fallback_pyproject, False
            try:
                # Strict UTF-8 matching pytest 9 (`read_text(encoding="utf-8")`) [R26-P2-1].
                text = cl._read_regular_utf8(cfg_path, "pytest_config")
            except cl.ClaimLedgerError:
                unsafe_paths.append(cfg_path)
                return None, [], unsafe_paths, fallback_pyproject, False
            if fname == "pyproject.toml" and fallback_pyproject is None:
                fallback_pyproject = cfg_path
            if kind == "toml":
                has_sec, pats, parse_err = _parse_toml_pytest_config(text)
                if has_sec or parse_err:
                    # Malformed `pyproject.toml` stops discovery (matching pytest 9 exit 4)
                    # rather than falling through to a parent `pytest.ini` [R25-P2-4, R26-P1-1].
                    return cfg_path, pats, [], fallback_pyproject, parse_err
            elif kind == "toml_always":
                _has_sec, pats, parse_err = _parse_toml_pytest_config(text, allow_bare_pytest=True)
                return cfg_path, pats, [], fallback_pyproject, parse_err
            else:
                try:
                    sections = _parse_iniconfig_stdlib(text)
                except ValueError:
                    return cfg_path, [], [], fallback_pyproject, True
                if sec in sections:
                    raw = sections[sec].get("python_files", "")
                    return cfg_path, _split_ini_patterns(raw), [], fallback_pyproject, False
                if fname == "setup.cfg" and "pytest" in sections:
                    # Matches pytest 9 `CFG_PYTEST_SECTION` error for `[pytest]` in `setup.cfg`.
                    return cfg_path, [], [], fallback_pyproject, True
                if kind == "ini_always":
                    # Empty or headerless `pytest.ini` / `.pytest.ini` still stops pytest config search!
                    return cfg_path, [], [], fallback_pyproject, False
        if cur_real == root_real:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None, [], unsafe_paths, fallback_pyproject, False


def _inspect_conftest_files_for_check(
    abs_check: Path, repo_root: Path
) -> tuple[list[Path], list[Path]]:
    """Return ``(regular_conftests, unsafe_conftests)`` along `abs_check.parent..repo_root`."""
    root_real = os.path.realpath(repo_root)
    cur = abs_check.parent
    seen_dirs: set[str] = set()
    regular: list[Path] = []
    unsafe: list[Path] = []
    while True:
        cur_real = os.path.realpath(cur)
        if cur_real in seen_dirs:
            break
        seen_dirs.add(cur_real)
        if cur_real != root_real and not cur_real.startswith(root_real + os.sep):
            break
        conftest = cur / "conftest.py"
        try:
            st = conftest.lstat()
        except FileNotFoundError:
            st = None
        except OSError:
            unsafe.append(conftest)
            st = None
        if st is not None and not stat.S_ISDIR(st.st_mode):
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                unsafe.append(conftest)
            else:
                regular.append(conftest)
        if cur_real == root_real:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return regular, unsafe


def _find_pytest_config_for_check(abs_check: Path, repo_root: Path) -> tuple[Path | None, list[str]]:
    """Return ``(active_config_path, python_files_patterns)`` matching pytest 9's discovery rules."""
    cfg_path, pats, _unsafe, _fallback_pp, _parse_err = _inspect_pytest_config_for_check(abs_check, repo_root)
    return cfg_path, pats


def _configured_pytest_python_files(abs_check: Path, repo_root: Path) -> list[str]:
    """Return configured pytest ``python_files`` patterns from the nearest pytest config in repo."""
    _cfg_path, pats = _find_pytest_config_for_check(abs_check, repo_root)
    return pats


def _unsafe_config_marker(path: Path) -> str:
    try:
        st = path.lstat()
    except OSError:
        return "unsafe:unreadable"
    if stat.S_ISLNK(st.st_mode):
        return "unsafe:symlink"
    if not stat.S_ISREG(st.st_mode):
        return "unsafe:non_regular"
    return "unsafe:unreadable"


def collect_pytest_config_hashes(
    claim: Claim,
    repo_root: Path,
    *,
    file_cache: dict[Path, str] | None = None,
) -> dict[str, str]:
    """Return ``{repo_rel_posix: sha256_or_unsafe_marker}`` for active pytest configs and
    `conftest.py` files affecting any `.py` check in ``claim.checks`` [R20-P2-4, R21-P2-4].

    Returns ``{}`` when no `.py` check is affected by any pytest config or `conftest.py` so
    existing ledgers without pytest configs keep byte-identical evidence hashes.
    """
    cl = _model()
    regular_paths: set[Path] = set()
    unsafe_paths: set[Path] = set()
    for chk in claim.checks:
        if not isinstance(chk, str) or not chk.endswith(".py"):
            continue
        try:
            abs_chk = cl._resolve_contained_path(chk, repo_root)
        except cl.ClaimLedgerError:
            continue
        cfg_path, _pats, unsafe_cfgs, fallback_pp, _parse_err = _inspect_pytest_config_for_check(
            abs_chk, repo_root
        )
        if cfg_path is not None:
            regular_paths.add(cfg_path)
        elif fallback_pp is not None and os.path.realpath(fallback_pp.parent) != os.path.realpath(repo_root):
            # Nested `pyproject.toml` without `[tool.pytest]` sets pytest 9's `rootpath` [R22-P2-5].
            regular_paths.add(fallback_pp)
        unsafe_paths.update(unsafe_cfgs)
        reg_conftests, unsafe_conftests = _inspect_conftest_files_for_check(abs_chk, repo_root)
        regular_paths.update(reg_conftests)
        unsafe_paths.update(unsafe_conftests)
    out: dict[str, str] = {}
    for p in sorted(regular_paths, key=lambda x: x.as_posix()):
        try:
            rel = p.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        try:
            cl._check_regular_file(p, "pytest_config")
            if file_cache is not None and p in file_cache:
                digest = file_cache[p]
            else:
                digest = cl._sha256_file(p)
                if file_cache is not None:
                    file_cache[p] = digest
            out[rel] = digest
        except (cl.ClaimLedgerError, OSError):
            out[rel] = _unsafe_config_marker(p)
    for p in sorted(unsafe_paths, key=lambda x: x.as_posix()):
        try:
            rel = p.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        out[rel] = _unsafe_config_marker(p)
    return out


def _is_test_like_py(
    check_rel: str,
    *,
    repo_root: Path | None = None,
    abs_check: Path | None = None,
    configured_patterns: list[str] | None = None,
) -> bool:
    p = Path(check_rel)
    name = p.name
    if fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py"):
        return True
    if "tests" in p.parts:
        return True
    if configured_patterns is None and repo_root is not None and abs_check is not None:
        configured_patterns = _configured_pytest_python_files(abs_check, repo_root)
    if configured_patterns:
        if any(
            fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(check_rel, pat)
            for pat in configured_patterns
        ):
            return True
    return False


def _parse_nonneg_xml_int(raw: str | None, *, default: int | None = None) -> int | None:
    if raw is None:
        return default
    stripped = raw.strip()
    if not stripped or not stripped.isdigit():
        return None
    return int(stripped)


def _parse_pytest_junit_xml(xml_path: Path) -> tuple[int | None, int | None, int | None]:
    """Parse `(passed, failed, skipped)` from pytest's JUnit XML report, or `(None, None, None)`."""
    try:
        meta = xml_path.lstat()
    except OSError:
        return None, None, None
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
        return None, None, None
    try:
        raw_xml = xml_path.read_text(encoding="utf-8", errors="replace")
        root = ET.fromstring(raw_xml)
    except (OSError, ET.ParseError):
        return None, None, None

    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = root.findall("testsuite")
        if not suites and "tests" in root.attrib:
            suites = [root]
    else:
        return None, None, None

    if not suites:
        return None, None, None

    total_tests = 0
    total_errors = 0
    total_failures = 0
    total_skipped = 0
    for suite in suites:
        tests = _parse_nonneg_xml_int(suite.attrib.get("tests"))
        if tests is None:
            return None, None, None
        errors = _parse_nonneg_xml_int(suite.attrib.get("errors"), default=0)
        failures = _parse_nonneg_xml_int(suite.attrib.get("failures"), default=0)
        skipped_attr = suite.attrib.get("skipped")
        if skipped_attr is None:
            skipped_attr = suite.attrib.get("skips")
        skipped = _parse_nonneg_xml_int(skipped_attr, default=0)
        if errors is None or failures is None or skipped is None:
            return None, None, None
        total_tests += tests
        total_errors += errors
        total_failures += failures
        total_skipped += skipped

    failed = total_errors + total_failures
    passed = max(0, total_tests - failed - total_skipped)
    return passed, failed, total_skipped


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


_FileIdentity = tuple[int, int, int, int, int]
_ArtifactSnapshot = tuple[str, Optional[str], Optional[_FileIdentity]]


def _resolve_repo_relative_ledger_path(
    repo_root: Path, ledger_path: Path | str | None
) -> str | None:
    """Return repo-relative POSIX path for the ledger if contained in `repo_root`, else None."""
    cl = _model()
    if ledger_path is None:
        default_rel = Path(cl.DEFAULT_LEDGER_REL)
        if not default_rel.is_absolute():
            return default_rel.as_posix()
        candidate = Path(os.path.abspath(default_rel))
    else:
        if not isinstance(ledger_path, (str, os.PathLike)):
            raise cl.ClaimLedgerError("ledger_path must be a path string or Path")
        cl._reject_nul_bytes(ledger_path, "ledger_path")
        raw_str = os.fspath(ledger_path)
        if not isinstance(raw_str, str) or not raw_str.strip():
            raise cl.ClaimLedgerError("ledger_path must be a non-empty path")
        lp = Path(raw_str)
        if lp.is_absolute():
            candidate = Path(os.path.abspath(lp))
        else:
            cand_cwd = Path(os.path.abspath(lp))
            try:
                cand_cwd.relative_to(repo_root)
                candidate = cand_cwd
            except ValueError:
                candidate = Path(os.path.abspath(repo_root / lp))

    try:
        rel = candidate.relative_to(repo_root).as_posix()
    except ValueError:
        try:
            real_root = Path(os.path.realpath(repo_root))
            real_cand = Path(os.path.realpath(candidate))
            rel = real_cand.relative_to(real_root).as_posix()
        except ValueError:
            return None
    if not rel or rel == ".":
        return None
    return rel


def _collect_all_pytest_config_hashes(
    claim: Claim, ledger: ClaimLedger, repo_root: Path
) -> dict[str, str]:
    """Collect active pytest config and `conftest.py` hashes for `claim` and all transitive
    upstream claims."""
    cmap = ledger.claim_map()
    seen_claims: set[str] = set()
    stack: list[Claim] = [claim]
    merged: dict[str, str] = {}
    while stack:
        cur_claim = stack.pop()
        if cur_claim.id in seen_claims:
            continue
        seen_claims.add(cur_claim.id)
        merged.update(collect_pytest_config_hashes(cur_claim, repo_root))
        for up_id in cur_claim.depends_on_claims:
            up_claim = cmap.get(up_id)
            if up_claim is not None and up_id not in seen_claims:
                stack.append(up_claim)
    return merged


def _collect_tracked_artifact_paths(
    claim: Claim,
    ledger: ClaimLedger,
    repo_root: Path | None = None,
    ledger_path: Path | str | None = None,
) -> list[str]:
    """Return sorted unique repo-relative artifact paths tracked by `claim`, its
    transitive upstream claims, and the ledger file (when contained in `repo_root`)."""
    cl = _cl()
    paths: set[str] = set(cl._transitive_claim_artifacts(claim, ledger, repo_root))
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
    if repo_root is not None:
        # Include active pytest config and conftest.py files for this claim and its
        # transitive upstream claims so temporary rewrite-and-restore edits are caught
        # by the file-identity snapshot [R21-P2-5].
        paths.update(_collect_all_pytest_config_hashes(claim, ledger, repo_root).keys())
        ledger_rel = _resolve_repo_relative_ledger_path(repo_root, ledger_path)
        if ledger_rel is not None:
            paths.add(ledger_rel)
    return sorted(paths)


def _snapshot_artifact(rel_path: str, repo_root: Path) -> _ArtifactSnapshot:
    """Return `(state, sha256_or_none, posix_identity_or_none)` without following symlinks."""
    cl = _model()
    try:
        target = cl._resolve_contained_path(rel_path, repo_root)
    except cl.UnsafePathError:
        return ("unsafe", None, None)
    except cl.ClaimLedgerError:
        return ("invalid", None, None)

    try:
        meta = target.lstat()
    except FileNotFoundError:
        return ("missing", None, None)
    except OSError:
        return ("unreadable", None, None)

    if stat.S_ISLNK(meta.st_mode):
        return ("unsafe", None, None)
    if stat.S_ISDIR(meta.st_mode):
        return ("dir", None, None)
    if not stat.S_ISREG(meta.st_mode):
        return ("unsafe", None, None)

    try:
        digest = cl._sha256_file(target)
    except cl.ClaimLedgerError:
        return ("unreadable", None, None)
    identity: _FileIdentity = (
        meta.st_dev,
        meta.st_ino,
        meta.st_size,
        meta.st_mtime_ns,
        meta.st_ctime_ns,
    )
    return ("file", digest, identity)


def _snapshot_claim_artifacts(
    tracked_paths: list[str], repo_root: Path
) -> dict[str, _ArtifactSnapshot]:
    return {p: _snapshot_artifact(p, repo_root) for p in tracked_paths}


def validate_receipt_map(raw: Any, context: str = "check_receipts") -> dict[str, dict[str, Any]]:
    """Validate and deep-copy a `{claim_id: receipt_dict}` mapping.

    Accepts `None` (returning `{}`) or a dict mapping non-empty string keys to
    dict values. Raises `claim_ledger.ClaimLedgerError` on malformed container
    types. Full per-receipt schema validation is performed by
    `evaluate_check_receipt` so one corrupt entry does not unload the ledger.
    """
    cl = _model()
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
        "stdout_sha256": _sha256_bytes(b""),
        "stderr_sha256": _sha256_bytes(b""),
        "stdout_tail": "",
        "stderr_tail": "",
        "passed_count": None,
        "failed_count": None,
        "skipped_count": None,
        "failure_reason": failure_reason,
    }


def _kill_process_group(proc: subprocess.Popen[bytes], use_pg: bool) -> None:
    """Send SIGKILL to the check subprocess's entire process group (POSIX) and process."""
    if use_pg:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _teardown_process_group(proc: subprocess.Popen[bytes], use_pg: bool) -> None:
    """Guarantee no surviving descendant remains in the process group and reap `proc`."""
    _kill_process_group(proc, use_pg)
    if proc.poll() is None:
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    if use_pg:
        pgid = proc.pid
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError, OSError):
                break
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                break
            time.sleep(0.005)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _wait_for_sentinel_eof(sentinel_r: int, grace_s: float = _DESCENDANT_SENTINEL_GRACE_S) -> bool:
    """Return True iff every descendant holding the inherited sentinel write end exited."""
    deadline = time.monotonic() + max(0.0, grace_s)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            ready_list, _, _ = select.select([sentinel_r], [], [], remaining)
            is_ready = bool(ready_list)
        except ValueError:
            if hasattr(select, "poll"):
                try:
                    poller = select.poll()
                    poller.register(sentinel_r, select.POLLIN | select.POLLHUP)
                    is_ready = bool(poller.poll(int(math.ceil(remaining * 1000))))
                except OSError:
                    return False
            else:
                return False
        except OSError:
            return False
        if not is_ready:
            return False
        try:
            chunk = os.read(sentinel_r, 4096)
        except OSError:
            return False
        if chunk == b"":
            return True
        # A surviving descendant wrote to the sentinel fd; keep draining until EOF or deadline.


def _sweep_escaped_descendants_by_marker(marker: str, *, exclude_pid: int) -> bool:
    """Best-effort detection and SIGKILL of surviving same-UID descendants carrying `marker`
    in their environment (e.g. Python `Popen(..., start_new_session=True)` with `close_fds=True`)."""
    if os.name != "posix" or not marker:
        return False
    my_pid = os.getpid()
    my_uid = os.getuid() if hasattr(os, "getuid") else None
    found_pids: set[int] = set()
    marker_bytes = marker.encode("utf-8")

    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            entries = list(os.scandir(proc_root))
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in (my_pid, exclude_pid):
                continue
            try:
                if my_uid is not None and entry.stat(follow_symlinks=False).st_uid != my_uid:
                    continue
                env_bytes = (proc_root / entry.name / "environ").read_bytes()
            except OSError:
                continue
            if marker_bytes in env_bytes:
                found_pids.add(pid)
    elif sys.platform == "darwin" and my_uid is not None:
        try:
            ps_proc = subprocess.run(
                ["ps", "-E", "-ww", "-U", str(my_uid), "-o", "pid=,command="],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.0,
                check=False,
            )
            if ps_proc.returncode == 0:
                for line in ps_proc.stdout.splitlines():
                    if marker not in line:
                        continue
                    parts = line.strip().split(None, 1)
                    if not parts or not parts[0].isdigit():
                        continue
                    pid = int(parts[0])
                    if pid not in (my_pid, exclude_pid):
                        found_pids.add(pid)
        except (OSError, subprocess.TimeoutExpired):
            pass

    for pid in found_pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return bool(found_pids)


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
    cl = _model()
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
    active_pytest_cfg: Path | None = None
    fallback_pyproject: Path | None = None

    if is_py:
        if runner == "rscript":
            return _error_check_entry(
                check_rel,
                sha256=check_sha256,
                used_runner=None,
                failure_reason=f"incompatible_runner:rscript_for_{suffix}",
                duration_ms=int(round((time.monotonic() - t0) * 1000)),
            )
        configured_patterns: list[str] = []
        pytest_cfg_parse_err = False
        if runner in ("auto", "pytest"):
            (
                active_pytest_cfg,
                configured_patterns,
                unsafe_pytest_cfgs,
                fallback_pyproject,
                pytest_cfg_parse_err,
            ) = _inspect_pytest_config_for_check(abs_check, repo_root)
            if unsafe_pytest_cfgs:
                bad_cfg = unsafe_pytest_cfgs[0]
                try:
                    bad_rel = bad_cfg.relative_to(repo_root).as_posix()
                except ValueError:
                    bad_rel = bad_cfg.name
                return _error_check_entry(
                    check_rel,
                    sha256=check_sha256,
                    used_runner="pytest" if runner == "pytest" else None,
                    failure_reason=f"unsafe_pytest_config:{bad_rel}",
                    duration_ms=int(round((time.monotonic() - t0) * 1000)),
                )
        if runner == "auto":
            if pytest_cfg_parse_err and active_pytest_cfg is not None:
                # [R26-P1-1] A malformed nested pytest config prevents reliable `python_files`
                # pattern discovery; NEVER fall through to plain Python execution (which could
                # issue a passing receipt for a custom-named test file without running its tests).
                if _probe_pytest_available(python_exe, env):
                    used_runner = "pytest"
                else:
                    try:
                        bad_rel = active_pytest_cfg.relative_to(repo_root).as_posix()
                    except ValueError:
                        bad_rel = active_pytest_cfg.name
                    return _error_check_entry(
                        check_rel,
                        sha256=check_sha256,
                        used_runner="pytest",
                        failure_reason=f"invalid_pytest_config:{bad_rel}",
                        duration_ms=int(round((time.monotonic() - t0) * 1000)),
                    )
            elif _is_test_like_py(
                rel_target,
                repo_root=repo_root,
                abs_check=abs_check,
                configured_patterns=configured_patterns,
            ):
                if _probe_pytest_available(python_exe, env):
                    used_runner = "pytest"
                else:
                    try:
                        text = cl._read_regular_utf8(abs_check, "check", errors="replace")
                    except cl.ClaimLedgerError as exc:
                        return _error_check_entry(
                            check_rel,
                            sha256=None,
                            used_runner=None,
                            failure_reason=f"unreadable_check_file:{exc}",
                            duration_ms=int(round((time.monotonic() - t0) * 1000)),
                        )
                    if _UNITTEST_MENTION_RE.search(text):
                        used_runner = "unittest"
                    else:
                        return _error_check_entry(
                            check_rel,
                            sha256=check_sha256,
                            used_runner="pytest",
                            failure_reason="pytest_unavailable_for_test_file",
                            duration_ms=int(round((time.monotonic() - t0) * 1000)),
                        )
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
        if used_runner == "pytest":
            _reg_conftests, unsafe_conftests = _inspect_conftest_files_for_check(
                abs_check, repo_root
            )
            if unsafe_conftests:
                bad_ct = unsafe_conftests[0]
                try:
                    bad_rel = bad_ct.relative_to(repo_root).as_posix()
                except ValueError:
                    bad_rel = bad_ct.name
                return _error_check_entry(
                    check_rel,
                    sha256=check_sha256,
                    used_runner="pytest",
                    failure_reason=f"unsafe_pytest_config:{bad_rel}",
                    duration_ms=int(round((time.monotonic() - t0) * 1000)),
                )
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

    use_pg = os.name == "posix" and hasattr(os, "killpg") and hasattr(signal, "SIGKILL")
    passed_count: int | None = None
    failed_count: int | None = None
    skipped_count: int | None = None

    with tempfile.TemporaryDirectory(prefix="mycelium-check-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        scratch_tmp = tmp_root / "tmp"
        scratch_tmp.mkdir(parents=True, exist_ok=True)
        check_env = dict(env)
        check_env["TMPDIR"] = str(scratch_tmp)
        check_env["TEMP"] = str(scratch_tmp)
        check_env["TMP"] = str(scratch_tmp)

        tmp_no_pyc_sentinel = tmp_root / "no_pyc_active.txt"
        no_pyc_token = ""
        tmp_junit_xml = tmp_root / "junit.xml"
        tmp_xpass_log = tmp_root / "pytest_xpassed.txt"
        if used_runner in ("pytest", "unittest", "python"):
            # Strip PYTHONOPTIMIZE (e.g. PYTHONOPTIMIZE=1/2) so inherited optimization flags
            # cannot turn `assert` statements in Python tripwires into no-ops, plus interactive hooks.
            check_env = _sanitize_python_env(
                check_env, strip_pytest_addopts=(used_runner == "pytest")
            )
            # Prepend a temporary sitecustomize.py that forces SourceFileLoader to compile
            # live `.py` bytes for every module inside `repo_root` (preventing stale `.pyc`
            # execution when a tracked dependency is modified within the same mtime second).
            sc_dir = tmp_root / "py_site"
            sc_dir.mkdir(parents=True, exist_ok=True)
            (sc_dir / "sitecustomize.py").write_text(_NO_PYC_SITECUSTOMIZE + "\n", encoding="utf-8")
            check_env["MYCELIUM_NO_PYC_ROOT"] = str(repo_root)
            if used_runner == "pytest":
                no_pyc_token = secrets.token_hex(16)
                check_env["MYCELIUM_NO_PYC_ACTIVE"] = str(tmp_no_pyc_sentinel)
                check_env["MYCELIUM_NO_PYC_TOKEN"] = no_pyc_token
                check_env["MYCELIUM_PYTEST_JUNIT_XML"] = str(tmp_junit_xml)
            elif used_runner == "python":
                # Distinct env vars popped ONLY by `_PYTHON_BOOTSTRAP` so a launcher warm-up
                # `python -c ...` loading `sitecustomize.py` can NEVER forge the sentinel [R22-P2-1].
                no_pyc_token = secrets.token_hex(16)
                check_env["MYCELIUM_PY_GUARD_ACTIVE"] = str(tmp_no_pyc_sentinel)
                check_env["MYCELIUM_PY_GUARD_TOKEN"] = no_pyc_token
                check_env["MYCELIUM_EXPECTED_CHECK_SHA256"] = check_sha256.removeprefix("sha256:")
            existing_pp = check_env.get("PYTHONPATH")
            check_env["PYTHONPATH"] = (
                f"{sc_dir}{os.pathsep}{existing_pp}" if existing_pp else str(sc_dir)
            )

        if used_runner == "pytest":
            check_env["MYCELIUM_PYTEST_XPASS_LOG"] = str(tmp_xpass_log)
            # Pin pytest rootdir, conftest cut-off, and config file to `repo_root` so neither
            # parent-directory `../pytest.ini`/`../conftest.py` nor unhashed external configs
            # can affect collection or execution [R21-P2-4], while honoring pytest 9's nested
            # `pyproject.toml` rootdir fallback inside `repo_root` [R22-P2-5].
            if active_pytest_cfg is not None:
                cfg_arg = str(active_pytest_cfg)
                cfg_stored = active_pytest_cfg.relative_to(repo_root).as_posix()
                rootdir_path = active_pytest_cfg.parent
                rootdir_rel = rootdir_path.relative_to(repo_root).as_posix() or "."
            else:
                empty_cfg = tmp_root / "empty_pytest.ini"
                empty_cfg.write_text("[pytest]\n", encoding="utf-8")
                cfg_arg = str(empty_cfg)
                cfg_stored = "<tmp>/empty_pytest.ini"
                rootdir_path = fallback_pyproject.parent if fallback_pyproject is not None else repo_root
                rootdir_rel = rootdir_path.relative_to(repo_root).as_posix() or "."
            # Override repo addopts (PYTEST_ADDOPTS already stripped above) so neither the
            # environment nor pyproject.toml/pytest.ini can inject extra test targets or `-k` filters.
            tmp_cache_dir = str(tmp_root / "pytest_cache")
            real_argv = [
                exec_exe,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "-o",
                "addopts=",
                "-o",
                f"cache_dir={tmp_cache_dir}",
                f"--rootdir={rootdir_path}",
                f"--confcutdir={repo_root}",
                "-c",
                cfg_arg,
                f"--junitxml={tmp_junit_xml}",
                str(abs_check),
            ]
            stored_argv = [
                exe_label,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "-o",
                "addopts=",
                "-o",
                "cache_dir=<tmp>",
                f"--rootdir={rootdir_rel}",
                "--confcutdir=.",
                "-c",
                cfg_stored,
                "--junitxml=<tmp>/junit.xml",
                check_rel,
            ]
        elif used_runner == "unittest":
            check_env["MYCELIUM_EXPECTED_CHECK_SHA256"] = check_sha256.removeprefix("sha256:")
            real_argv = [exec_exe, "-B", "-c", _UNITTEST_BOOTSTRAP, rel_target]
            stored_argv = [exe_label, "-B", "-c", _UNITTEST_BOOTSTRAP, check_rel]
        elif used_runner == "python":
            real_argv = [exec_exe, "-B", "-c", _PYTHON_BOOTSTRAP, str(abs_check)]
            stored_argv = [exe_label, check_rel]
        else:
            real_argv = [exec_exe, "--vanilla", str(abs_check)]
            stored_argv = [exe_label, "--vanilla", check_rel]

        popen_kwargs: dict[str, Any] = {
            "cwd": str(repo_root),
            "env": check_env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        sentinel_r: int | None = None
        sentinel_w: int | None = None
        surviving_descendant = False
        if use_pg:
            popen_kwargs["start_new_session"] = True
            sentinel_r, sentinel_w = os.pipe()
            try:
                os.set_inheritable(sentinel_w, True)
            except OSError:
                os.close(sentinel_r)
                os.close(sentinel_w)
                sentinel_r = None
                sentinel_w = None
            else:
                popen_kwargs["pass_fds"] = (sentinel_w,)

        try:
            try:
                proc = subprocess.Popen(real_argv, **popen_kwargs)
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
            finally:
                if sentinel_w is not None:
                    try:
                        os.close(sentinel_w)
                    except OSError:
                        pass
                    sentinel_w = None

            timed_out = False
            out_b = b""
            err_b = b""
            try:
                out_raw, err_raw = proc.communicate(timeout=timeout_s)
                out_b = _to_bytes(out_raw)
                err_b = _to_bytes(err_raw)
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                _kill_process_group(proc, use_pg)
                try:
                    rem_out, rem_err = proc.communicate(timeout=2.0)
                    out_b = _to_bytes(rem_out)
                    err_b = _to_bytes(rem_err)
                    if not out_b and exc.stdout:
                        out_b = _to_bytes(exc.stdout)
                    if not err_b and exc.stderr:
                        err_b = _to_bytes(exc.stderr)
                except subprocess.TimeoutExpired:
                    out_b = _to_bytes(exc.stdout)
                    err_b = _to_bytes(exc.stderr)
            finally:
                _teardown_process_group(proc, use_pg)

            if sentinel_r is not None and not timed_out:
                if not _wait_for_sentinel_eof(sentinel_r, _DESCENDANT_SENTINEL_GRACE_S):
                    surviving_descendant = True
            if use_pg:
                if _sweep_escaped_descendants_by_marker(
                    str(scratch_tmp), exclude_pid=proc.pid
                ) and not timed_out:
                    surviving_descendant = True
        finally:
            if sentinel_w is not None:
                try:
                    os.close(sentinel_w)
                except OSError:
                    pass
            if sentinel_r is not None:
                try:
                    os.close(sentinel_r)
                except OSError:
                    pass

        dur_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        out_txt = out_b.decode("utf-8", errors="replace")
        err_txt = err_b.decode("utf-8", errors="replace")

        if timed_out:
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

        exit_code = int(proc.returncode)
        # Verify our per-process attested no-pyc + non-optimized guard actually ran inside the
        # check interpreter (blocks `-I`/`-E`/`-S`, warm-up launcher processes, and `-O`/`-OO`
        # launchers across pytest/python/unittest) [R21-P2-6, R22-P2-1, R22-P2-2].
        no_pyc_guard_state = "ok"
        if used_runner in ("pytest", "python"):
            no_pyc_guard_state = "missing"
            try:
                if tmp_no_pyc_sentinel.is_file() and not tmp_no_pyc_sentinel.is_symlink():
                    sentinel_val = tmp_no_pyc_sentinel.read_text(encoding="utf-8").strip()
                    if sentinel_val == no_pyc_token:
                        no_pyc_guard_state = "ok"
                    elif sentinel_val == "OPTIMIZE_ENABLED":
                        no_pyc_guard_state = "optimize_enabled"
            except OSError:
                no_pyc_guard_state = "missing"
        elif used_runner == "unittest" and "MYCELIUM_PYTHON_OPTIMIZE_ENABLED" in err_txt:
            no_pyc_guard_state = "optimize_enabled"
        if used_runner == "pytest":
            passed_count, failed_count, skipped_count = _parse_pytest_junit_xml(tmp_junit_xml)
            out_passed, out_failed, _out_skipped = _parse_pytest_counts(out_txt, err_txt)
            if passed_count is not None:
                # [R19-P2-4 + R20-P2-3] JUnit XML counts non-strict XPASS alongside passes:
                # 1. Subtract every call-phase XPASS recorded by the LogXML hook (not deduplicated
                #    by nodeid so duplicate-nodeid XPASS reports are all subtracted), AND
                # 2. Cross-check pytest's summary counts so real passes cap JUnit XML counts.
                hook_seen = False
                try:
                    if tmp_xpass_log.is_file() and not tmp_xpass_log.is_symlink():
                        raw_xp = tmp_xpass_log.read_text(encoding="utf-8").strip()
                        if raw_xp.isdigit():
                            hook_seen = True
                            passed_count = max(0, passed_count - int(raw_xp))
                except OSError:
                    pass
                if out_passed is not None:
                    passed_count = min(passed_count, out_passed)
                elif not hook_seen:
                    # Neither hook nor stdout summary confirmed true passes vs XPASS:
                    # fail closed rather than trusting JUnit XML alone.
                    passed_count, failed_count, skipped_count = None, None, None
                if failed_count is not None and out_failed is not None:
                    failed_count = max(failed_count, out_failed)
            else:
                passed_count, failed_count, skipped_count = out_passed, out_failed, _out_skipped
        elif used_runner == "unittest":
            passed_count, failed_count, skipped_count = _parse_unittest_counts(out_txt, err_txt)

    failure_reason: str | None = None
    if surviving_descendant:
        entry_status = "failed"
        failure_reason = "surviving_descendant_process"
    elif no_pyc_guard_state == "optimize_enabled":
        entry_status = "failed"
        failure_reason = "python_optimize_enabled"
    elif exit_code != 0:
        entry_status = "failed"
        if used_runner == "pytest" and exit_code == 5:
            failure_reason = "no_tests_collected"
        elif used_runner == "unittest" and passed_count == 0 and failed_count == 0:
            failure_reason = "no_tests_collected"
        else:
            failure_reason = f"nonzero_exit:{exit_code}"
    elif used_runner in ("pytest", "python") and no_pyc_guard_state != "ok":
        entry_status = "failed"
        failure_reason = "no_pyc_guard_not_loaded"
    elif used_runner in ("pytest", "unittest"):
        # Fail-closed soundness guards: unparsed counts, zero passing tests, or nonzero
        # failures can NEVER produce a passing receipt.
        if passed_count is None or failed_count is None or skipped_count is None:
            entry_status = "failed"
            failure_reason = "unparsed_test_counts"
        elif passed_count < 1:
            entry_status = "failed"
            failure_reason = "zero_tests_passed"
        elif failed_count > 0:
            entry_status = "failed"
            failure_reason = "nonzero_failures"
        else:
            entry_status = "passed"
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
    ledger_path: Path | None = None,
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

    if ledger_path is not None:
        _resolve_repo_relative_ledger_path(root, ledger_path)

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

    tracked_paths = _collect_tracked_artifact_paths(claim, ledger, root, ledger_path)
    snap_before = _snapshot_claim_artifacts(tracked_paths, root)
    cfgs_before = _collect_all_pytest_config_hashes(claim, ledger, root)

    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    t_start = time.monotonic()
    ran_at_ns = time.time_ns()
    ran_at = cl.utc_now_iso()
    check_entries: list[dict[str, Any]] = []
    all_mutated: set[str] = set()
    evidence_changed_mid_run = False
    ev_last = ev_before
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
        # Per-check anti-mutation verification: catch transient pytest configs (e.g. check #1
        # creates `conftest.py`, check #2 uses and deletes it) or transient tracked edits [R22-P2-3].
        snap_step = _snapshot_claim_artifacts(tracked_paths, root)
        for p in tracked_paths:
            if snap_before.get(p) != snap_step.get(p):
                all_mutated.add(p)
        cfgs_step = _collect_all_pytest_config_hashes(claim, ledger, root)
        for p in set(cfgs_before) | set(cfgs_step):
            if cfgs_before.get(p) != cfgs_step.get(p):
                all_mutated.add(p)
        ev_last = cl.evaluate_ledger(
            ledger, root, _include_advisories=False, _include_provenance=False
        )
        if ev_last.claims[claim.id].evidence_hash != evidence_hash_before:
            evidence_changed_mid_run = True
    total_duration_ms = max(0, int(round((time.monotonic() - t_start) * 1000)))

    mutated_artifacts = sorted(all_mutated)
    evidence_hash_after = ev_last.claims[claim.id].evidence_hash

    if mutated_artifacts or evidence_changed_mid_run or evidence_hash_after != evidence_hash_before:
        receipt_status = "mutated"
    elif check_entries and all(_entry_is_valid_pass(e) for e in check_entries):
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
        "ran_at_ns": ran_at_ns,
        "duration_ms": total_duration_ms,
        "runner_requested": runner,
        "checks": check_entries,
        "mutated_artifacts": mutated_artifacts,
    }


def _argv_targets_path(runner: str, argv: list[str], path: str) -> bool:
    """Return True iff `argv` explicitly targets `path` for `runner` with no conflicting target."""
    if len(argv) < 2 or argv[-1] != path:
        return False
    if runner == "python":
        return len(argv) == 2 and argv[1] == path
    if runner == "rscript":
        for arg in argv[1:-1]:
            if not arg.startswith("-") or arg.startswith("-e") or arg.startswith("--expr"):
                return False
        return True
    if runner == "pytest":
        if argv[1:3] == ["-m", "pytest"]:
            opt_args = argv[3:-1]
        elif "pytest" in Path(argv[0]).name.lower():
            opt_args = argv[1:-1]
        else:
            return False
        i = 0
        while i < len(opt_args):
            tok = opt_args[i]
            if tok in ("-o", "--override-ini", "--rootdir", "--confcutdir", "-c"):
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            return False
        return i == len(opt_args)
    if runner == "unittest":
        return (
            len(argv) == 5
            and argv[1:3] == ["-B", "-c"]
            and argv[3] == _UNITTEST_BOOTSTRAP
            and argv[4] == path
        )
    return False


def _validate_receipt_structure(
    claim_id: str, receipt: Any
) -> tuple[bool, str | None, dict[str, dict[str, Any]]]:
    """Validate receipt schema strictly. Returns `(is_valid, error_detail, entries_by_path)`."""
    if not isinstance(receipt, dict):
        return False, "receipt is not a JSON object", {}
    sv = receipt.get("schema_version")
    if not isinstance(sv, str) or sv != CHECK_RECEIPT_SCHEMA:
        return (
            False,
            f"unsupported schema_version {sv!r}",
            {},
        )
    cid = receipt.get("claim_id")
    if not isinstance(cid, str) or cid != claim_id:
        return (
            False,
            f"claim_id mismatch ({cid!r} != {claim_id!r})",
            {},
        )
    if not _is_valid_sha256(receipt.get("evidence_hash")):
        return False, "invalid evidence_hash", {}
    if not _is_valid_sha256(receipt.get("evidence_hash_after")):
        return False, "invalid evidence_hash_after", {}
    status = receipt.get("status")
    if not isinstance(status, str) or status not in _VALID_RECEIPT_STATUSES:
        return False, f"invalid status {status!r}", {}
    if not _is_valid_iso8601_utc(receipt.get("ran_at")):
        return False, f"invalid ran_at timestamp {receipt.get('ran_at')!r}", {}
    if "ran_at_ns" in receipt:
        ran_at_ns = receipt.get("ran_at_ns")
        if not _is_strict_int(ran_at_ns) or ran_at_ns <= 0:
            return False, "ran_at_ns must be a positive integer", {}
    dur = receipt.get("duration_ms")
    if not _is_strict_int(dur) or dur < 0:
        return False, "duration_ms must be a non-negative integer", {}
    runner_req = receipt.get("runner_requested")
    if not isinstance(runner_req, str) or runner_req not in RUNNERS:
        return False, f"invalid runner_requested {runner_req!r}", {}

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
        for req_key in _REQUIRED_CHECK_ENTRY_KEYS:
            if req_key not in entry:
                return False, f"checks[{idx}] missing required field {req_key!r}", {}
        path = entry.get("path")
        if not isinstance(path, str) or not path.strip() or "\x00" in path:
            return False, f"checks[{idx}].path must be a non-empty string", {}
        if path in entries_by_path:
            return False, f"duplicate check entry for {path!r}", {}
        est = entry.get("status")
        if not isinstance(est, str) or est not in _VALID_CHECK_ENTRY_STATUSES:
            return False, f"checks[{idx}].status {est!r} is invalid", {}

        sha = entry.get("sha256")
        if est == "error":
            if sha is not None and not _is_valid_sha256(sha):
                return False, f"checks[{idx}].sha256 is invalid", {}
        else:
            if not _is_valid_sha256(sha):
                return False, f"checks[{idx}].sha256 must be a valid sha256 digest", {}

        entry_runner = entry.get("runner")
        if est == "error":
            if entry_runner is not None and (
                not isinstance(entry_runner, str) or entry_runner not in _VALID_ENTRY_RUNNERS
            ):
                return False, f"checks[{idx}].runner {entry_runner!r} is invalid", {}
        else:
            if not isinstance(entry_runner, str) or entry_runner not in _VALID_ENTRY_RUNNERS:
                return False, f"checks[{idx}].runner {entry_runner!r} is invalid", {}
            if runner_req != "auto" and entry_runner != runner_req:
                return (
                    False,
                    f"checks[{idx}].runner {entry_runner!r} conflicts with runner_requested {runner_req!r}",
                    {},
                )

        argv = entry.get("argv")
        if not isinstance(argv, list) or not all(
            isinstance(arg, str) and bool(arg) and "\x00" not in arg for arg in argv
        ):
            return False, f"checks[{idx}].argv must be a list of non-empty strings", {}
        if est != "error" and not argv:
            return False, f"checks[{idx}].argv must be a non-empty list of strings", {}
        if est == "passed" and (
            not isinstance(entry_runner, str) or not _argv_targets_path(entry_runner, argv, path)
        ):
            return False, f"checks[{idx}].argv must explicitly target {path!r}", {}

        ec = entry.get("exit_code")
        if est in ("timeout", "error"):
            if ec is not None and not _is_strict_int(ec):
                return False, f"checks[{idx}].exit_code must be an integer or null", {}
        else:
            if not _is_strict_int(ec):
                return False, f"checks[{idx}].exit_code must be a strict integer", {}

        entry_dur = entry.get("duration_ms")
        if not _is_strict_int(entry_dur) or entry_dur < 0:
            return False, f"checks[{idx}].duration_ms must be a non-negative integer", {}

        if not _is_valid_sha256(entry.get("stdout_sha256")):
            return False, f"checks[{idx}].stdout_sha256 must be a valid sha256 digest", {}
        if not _is_valid_sha256(entry.get("stderr_sha256")):
            return False, f"checks[{idx}].stderr_sha256 must be a valid sha256 digest", {}
        if not isinstance(entry.get("stdout_tail"), str):
            return False, f"checks[{idx}].stdout_tail must be a string", {}
        if not isinstance(entry.get("stderr_tail"), str):
            return False, f"checks[{idx}].stderr_tail must be a string", {}

        fr = entry.get("failure_reason")
        if fr is not None and not isinstance(fr, str):
            return False, f"checks[{idx}].failure_reason must be a string or null", {}
        if est == "passed" and fr is not None:
            return False, f"checks[{idx}].failure_reason must be null for passed check", {}

        for count_key in ("passed_count", "failed_count", "skipped_count"):
            cval = entry.get(count_key)
            if cval is not None and (not _is_strict_int(cval) or cval < 0):
                return False, f"checks[{idx}].{count_key} must be a non-negative integer or null", {}

        if isinstance(entry_runner, str) and entry_runner in ("python", "rscript"):
            if (
                entry.get("passed_count") is not None
                or entry.get("failed_count") is not None
                or entry.get("skipped_count") is not None
            ):
                return (
                    False,
                    f"checks[{idx}] test counts must be null for {entry_runner} runner",
                    {},
                )
        elif est == "passed" and isinstance(entry_runner, str) and entry_runner in ("pytest", "unittest"):
            pc = entry.get("passed_count")
            fc = entry.get("failed_count")
            sc = entry.get("skipped_count")
            if not _is_strict_int(pc) or pc < 1:
                return (
                    False,
                    f"checks[{idx}].passed_count must be a positive integer for passed {entry_runner} check",
                    {},
                )
            if not _is_strict_int(fc) or fc != 0:
                return (
                    False,
                    f"checks[{idx}].failed_count must be 0 for passed {entry_runner} check",
                    {},
                )
            if not _is_strict_int(sc) or sc < 0:
                return (
                    False,
                    f"checks[{idx}].skipped_count must be a non-negative integer for passed {entry_runner} check",
                    {},
                )

        entries_by_path[path] = entry

    return True, None, entries_by_path


def _entry_is_valid_pass(entry: dict[str, Any]) -> bool:
    if entry.get("status") != "passed":
        return False
    ec = entry.get("exit_code")
    if not _is_strict_int(ec) or ec != 0:
        return False
    if not _is_valid_sha256(entry.get("sha256")):
        return False
    if entry.get("failure_reason") is not None:
        return False
    runner = entry.get("runner")
    if not isinstance(runner, str) or runner not in _VALID_ENTRY_RUNNERS:
        return False
    path = entry.get("path")
    argv = entry.get("argv")
    if (
        not isinstance(path, str)
        or not path.strip()
        or "\x00" in path
        or not isinstance(argv, list)
        or not all(isinstance(arg, str) and bool(arg) and "\x00" not in arg for arg in argv)
        or not _argv_targets_path(runner, argv, path)
    ):
        return False
    for count_key in ("passed_count", "failed_count", "skipped_count"):
        if count_key not in entry:
            return False
    pc = entry.get("passed_count")
    fc = entry.get("failed_count")
    sc = entry.get("skipped_count")
    if runner in ("pytest", "unittest"):
        if not _is_strict_int(pc) or pc < 1:
            return False
        if not _is_strict_int(fc) or fc != 0:
            return False
        if not _is_strict_int(sc) or sc < 0:
            return False
    else:
        if pc is not None or fc is not None or sc is not None:
            return False
    return True


def _summarize_valid_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    checks = receipt["checks"]
    passed_checks = sum(1 for e in checks if _entry_is_valid_pass(e))
    summary: dict[str, Any] = {
        "schema_version": receipt["schema_version"],
        "status": receipt["status"],
        "evidence_hash": receipt["evidence_hash"],
        "evidence_hash_after": receipt["evidence_hash_after"],
        "ran_at": receipt["ran_at"],
        "duration_ms": receipt["duration_ms"],
        "runner_requested": receipt["runner_requested"],
        "check_count": len(checks),
        "passed_checks": passed_checks,
        "failed_checks": len(checks) - passed_checks,
        "mutated_artifacts": list(receipt["mutated_artifacts"]),
    }
    if "ran_at_ns" in receipt:
        summary["ran_at_ns"] = receipt["ran_at_ns"]
    return summary


def evaluate_check_receipt(
    claim: Claim,
    receipt: Any,
    *,
    current_evidence_hash: str,
    check_hashes: dict[str, str | None],
    mode: str = "advisory",
) -> dict[str, Any]:
    """Pure, deterministic evaluator for a claim's check receipt (no disk I/O or subprocesses)."""
    cl = _model()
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
            p for p in sorted(expected_checks) if entries_by_path[p].get("sha256") != check_hashes.get(p)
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
    if receipt.get("status") != "passed":
        failed_details.append(f"receipt status={receipt.get('status')}")
    for p in sorted(expected_checks):
        entry = entries_by_path[p]
        ec = entry.get("exit_code")
        runner_val = entry.get("runner")
        zero_tests = (
            isinstance(runner_val, str)
            and runner_val in ("pytest", "unittest")
            and entry.get("passed_count") == 0
        )
        if not _entry_is_valid_pass(entry):
            reason = entry.get("failure_reason")
            if zero_tests and not reason:
                reason = "zero_tests_passed"
            tag = f"{p}:{entry.get('status')}"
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
