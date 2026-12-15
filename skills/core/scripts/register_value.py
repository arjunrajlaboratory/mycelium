"""register_value — append a reportable value to analysis/<ns>/outputs/numbers.json.

Designed to be called from analysis scripts. The fragments produced here are
later merged into ``analysis/<ns>/reports/.manifest.json`` by the
``report-generator`` convention's Phase 1, and consumed by scitexlintr
(https://github.com/arjunrajlaboratory/scilintr/tree/main/tex/scitexlintr)
for drift detection in the report's ``.tex`` source.

Typical use::

    from register_value import register_value

    n_samples = sample_table.shape[0]
    register_value("n_samples", n_samples)
    register_value("fdr_threshold", 0.05)
    register_value("contrast_phrase", "treated versus control")

Auto-inference
--------------
The namespace is auto-inferred from the caller's path: the function walks
up the resolved file path and uses the directory that comes after the
first ``analysis`` segment. A script at
``/repo/analysis/diff-expr/scripts/01_preprocess.py`` writes under
namespace ``diff-expr``. Pass ``namespace=...`` to override.

``computed_at`` is captured automatically as ``<rel-path>:L<line>``,
where the path is relative to the analysis root. ``provenance`` defaults
to ``computed_at`` if not supplied.

Collisions
----------
Within a single process, two ``register_value`` calls with the same
``(namespace, key)`` but a *different* value raise
``ValueRegistrationError`` — that is a logic bug in the analysis itself.
Same value is a no-op.

Across processes / re-runs, ``register_value`` upserts silently — the
on-disk fragment always reflects the most recent registration. This is
intentional: re-running an analysis with updated data should produce an
updated fragment without manual cleanup.

Hash-linked sources
-------------------
Pass ``source=`` to tie a number to the file it was read from::

    table.to_csv("outputs/tables/cell_qc.csv")          # write and close first
    register_value("n_passing", n_passing,
                   source={"path": "outputs/tables/cell_qc.csv",
                           "locator": {"row": "passing", "column": "count"}})

The file is hashed at registration (it must already be written and
closed), and the entry records its repository-relative path, SHA-256,
size, and the locator. ``check_report_values.py`` later flags the number
as stale when the file no longer has that hash, and evaluates structured
dict locators against CSV, TSV, and JSON files to catch missing locators,
ambiguous lookups, or mismatched values: the fix is to rerun the analysis
that registers the number, never to refresh the hash. A relative
``source`` path resolves against the current working directory, as
``open()`` does. The locator is required; structured dict locators
(``row``/``column``/``index_col``/``where``/``cell`` for CSV/TSV,
``key``/``pointer`` for JSON) are evaluated by ``check_report_values.py``.

Output shape
------------
The fragment at ``analysis/<ns>/outputs/numbers.json`` looks like::

    {
      "namespace": "diff-expr",
      "values": [
        {"key": "fdr_threshold", "value": 0.05,
         "provenance": "config/contrast.yaml:fdr",
         "computed_at": "scripts/02_de.py:L17"},
        {"key": "n_samples", "value": 48,
         "provenance": "scripts/01_preprocess.py:L42",
         "computed_at": "scripts/01_preprocess.py:L42"}
      ]
    }

Entries are sorted by ``key`` for deterministic diffs.
"""

from __future__ import annotations

import contextlib
import datetime
import errno
import hashlib
import inspect
import json
import math
import os
import re
import secrets
import stat
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

try:  # POSIX; elsewhere fragment writes go unlocked, as before
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_VALID_TYPES = (int, float, bool, str)


class ValueRegistrationError(Exception):
    """Raised on namespace ambiguity, in-process collisions, or invalid fragment files."""


_SESSION: dict[tuple[str, str], tuple[Any, str]] = {}
# Digests of source files already hashed in this process, by the opened
# file's identity: many numbers usually come from one table.
_HASHES: dict[tuple[int, int, int, int, int], str] = {}
_LOCATOR_KEYS = frozenset({
    "row", "column", "key", "sheet", "cell", "query",
    "where", "index_col", "pointer",
})
_SOURCE_ROLES = frozenset({"value", "dependency"})
_TABULAR_EXTS = frozenset({".csv", ".tsv", ".tab"})
_JSON_EXTS = frozenset({".json"})
_A1_CELL_RX = re.compile(r"^([A-Za-z]{1,8})([1-9][0-9]{0,11})$")
# One registration at a time per process: the collision check, the fragment
# update and the session record happen together, so two threads can never
# both pass the check and write conflicting values.
_REGISTER_LOCK = threading.RLock()


def _logical_cwd() -> str:
    """Return the logical (symlink-preserving) working directory when ``$PWD``
    points to the same inode as ``.``, else ``os.getcwd()``."""
    pwd = os.environ.get("PWD")
    if pwd and os.path.isabs(pwd) and ".." not in Path(pwd).parts:
        try:
            st_pwd = os.stat(pwd)
            st_cur = os.stat(".")
            if (st_pwd.st_dev, st_pwd.st_ino) == (st_cur.st_dev, st_cur.st_ino):
                return pwd
        except OSError:
            pass
    return os.getcwd()


class _RootBinding:
    """Transaction-scoped physical root, analysis-directory, and alias identities."""

    __slots__ = (
        "phys_root",
        "root_dev_ino",
        "analysis_rel_parts",
        "analysis_dev_ino",
        "root_aliases",
        "caller_alias",
    )

    def __init__(
        self,
        phys_root: Path,
        root_dev_ino: tuple[int, int],
        analysis_rel_parts: tuple[str, ...],
        analysis_dev_ino: tuple[int, int],
        root_aliases: tuple[Path, ...],
        caller_alias: tuple[Path, tuple[int, int]] | None = None,
    ) -> None:
        self.phys_root = phys_root
        self.root_dev_ino = root_dev_ino
        self.analysis_rel_parts = analysis_rel_parts
        self.analysis_dev_ino = analysis_dev_ino
        self.root_aliases = root_aliases
        self.caller_alias = caller_alias


def _collect_root_aliases(
    phys_root: Path,
    root_dev_ino: tuple[int, int],
    *,
    call_site_filename: str | None = None,
    explicit_analysis_root: Path | None = None,
) -> tuple[Path, ...]:
    """Collect unresolved project-root aliases whose ``(st_dev, st_ino)`` matches
    ``root_dev_ino`` at transaction start (without ever collapsing ``..``)."""
    candidates: list[Path] = []
    if call_site_filename and ".." not in Path(call_site_filename).parts:
        if os.path.isabs(call_site_filename):
            candidates.append(Path(call_site_filename))
        else:
            candidates.append(Path(os.path.join(_logical_cwd(), call_site_filename)))
    candidates.append(Path(_logical_cwd()))
    if explicit_analysis_root is not None and ".." not in explicit_analysis_root.parts:
        if explicit_analysis_root.is_absolute():
            candidates.append(explicit_analysis_root)
        else:
            candidates.append(Path(os.path.join(_logical_cwd(), str(explicit_analysis_root))))

    aliases: list[Path] = [phys_root]
    seen: set[str] = {os.fspath(phys_root)}
    for cand in candidates:
        for anc in reversed((cand, *cand.parents)):
            try:
                st = os.stat(anc)
            except OSError:
                continue
            if (st.st_dev, st.st_ino) == root_dev_ino:
                key = os.fspath(anc)
                if key not in seen:
                    seen.add(key)
                    aliases.append(anc)
                break
    return tuple(aliases)


def _capture_caller_snapshot(
    call_site_filename: str,
) -> tuple[Path | None, tuple[int, int] | None, Path | None, set[tuple[int, int]]]:
    """Capture one consistent pre-discovery snapshot of the caller file and its
    ancestor directory inodes before namespace/analysis-root lookup."""
    logical_caller: Path | None = None
    pre_caller_dev_ino: tuple[int, int] | None = None
    if call_site_filename and ".." not in Path(call_site_filename).parts:
        cand = (
            Path(call_site_filename)
            if os.path.isabs(call_site_filename)
            else Path(os.path.join(_logical_cwd(), call_site_filename))
        )
        try:
            st = os.stat(cand)
        except OSError:
            pass
        else:
            logical_caller = cand
            pre_caller_dev_ino = (st.st_dev, st.st_ino)
    try:
        caller_resolved = Path(call_site_filename).resolve()
    except (OSError, ValueError):
        return logical_caller, pre_caller_dev_ino, None, set()
    parent_dev_inos: set[tuple[int, int]] = set()
    for anc in caller_resolved.parents:
        try:
            st = os.stat(anc)
        except OSError:
            continue
        parent_dev_inos.add((st.st_dev, st.st_ino))
    return logical_caller, pre_caller_dev_ino, caller_resolved, parent_dev_inos


def _build_root_binding(
    analysis_root: Path,
    *,
    call_site_filename: str | None = None,
    explicit_analysis_root: Path | None = None,
    caller_snapshot: tuple[Path | None, tuple[int, int] | None, Path | None, set[tuple[int, int]]] | None = None,
    require_analysis_ancestor: bool = False,
    error: type[ValueRegistrationError] = ValueRegistrationError,
) -> _RootBinding:
    prefix = "record_ids" if issubclass(error, AccessRecordError) else "register_value"
    ar = analysis_root.resolve() if ".." in analysis_root.parts else Path(os.path.abspath(analysis_root))
    orig_repo = Path(os.path.abspath(_repo_root(ar, ar)))
    phys_root = Path(os.path.realpath(orig_repo))
    try:
        rel = ar.relative_to(orig_repo)
    except ValueError as exc:
        raise error(f"{prefix}: {analysis_root} is outside the project {orig_repo}") from exc
    rel_parts = tuple(p for p in rel.parts if p and p != ".")
    if ".." in rel_parts:
        raise error(f"{prefix}: {analysis_root} is outside the project {orig_repo}")
    try:
        phys_st = os.stat(phys_root)
        orig_st = os.stat(orig_repo)
        ar_st = os.stat(ar)
    except OSError as exc:
        raise error(f"{prefix}: cannot stat project root {orig_repo}: {exc}") from exc
    root_dev_ino = (phys_st.st_dev, phys_st.st_ino)
    analysis_dev_ino = (ar_st.st_dev, ar_st.st_ino)
    if (orig_st.st_dev, orig_st.st_ino) != root_dev_ino:
        raise error(f"{prefix}: project root {orig_repo} changed during registration")

    # Verify caller-to-analysis consistency across root discovery so a transient
    # root flip (`current -> B` during `_find_analysis_root()`, restored before
    # binding) can never silently redirect registration to another checkout, while
    # still allowing stable shortcuts directly to `analysis/<ns>` or `run.py`.
    caller_alias: tuple[Path, tuple[int, int]] | None = None
    if caller_snapshot is not None:
        logical_caller, pre_caller_dev_ino, caller_resolved, pre_parent_dev_inos = caller_snapshot
        if logical_caller is not None and pre_caller_dev_ino is not None:
            try:
                post_caller_st = os.stat(logical_caller)
            except OSError as exc:
                raise error(f"{prefix}: project root changed during registration") from exc
            if (post_caller_st.st_dev, post_caller_st.st_ino) != pre_caller_dev_ino:
                raise error(f"{prefix}: project root changed during registration")
            if caller_resolved is not None:
                try:
                    res_st = os.stat(caller_resolved)
                except OSError as exc:
                    raise error(f"{prefix}: project root changed during registration") from exc
                if (res_st.st_dev, res_st.st_ino) != pre_caller_dev_ino:
                    raise error(f"{prefix}: project root changed during registration")
            caller_alias = (logical_caller, pre_caller_dev_ino)
        if pre_parent_dev_inos:
            ar_anchors: set[tuple[int, int]] = set()
            anchor_dirs = (ar,) if require_analysis_ancestor else (ar, ar.parent.parent)
            for cand_dir in anchor_dirs:
                try:
                    st_a = os.stat(cand_dir)
                except OSError:
                    continue
                ar_anchors.add((st_a.st_dev, st_a.st_ino))
            if not (ar_anchors & pre_parent_dev_inos):
                raise error(f"{prefix}: project root changed during registration")

    aliases = _collect_root_aliases(
        phys_root,
        root_dev_ino,
        call_site_filename=call_site_filename,
        explicit_analysis_root=explicit_analysis_root,
    )
    if os.fspath(orig_repo) not in {os.fspath(a) for a in aliases}:
        aliases = (*aliases, orig_repo)
    return _RootBinding(
        phys_root, root_dev_ino, rel_parts, analysis_dev_ino, aliases, caller_alias=caller_alias
    )


def _is_valid_utf8_str(val: Any) -> bool:
    if not isinstance(val, str):
        return False
    try:
        val.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _strict_no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r}")


def _strict_manifest_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ValueError(f"non-finite JSON number {token!r}")
    return val


def _load_json_strict_keys(text: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_strict_no_dup_pairs,
            parse_constant=_reject_json_constant,
            parse_float=_strict_manifest_float,
        )
    except (RecursionError, OverflowError) as exc:
        raise ValueError("JSON nesting or number out of range") from exc


def register_value(
    key: str,
    value: Any,
    *,
    namespace: str | None = None,
    provenance: str | None = None,
    source: Any = None,
) -> None:
    """Register a reportable value into the analysis's numbers.json fragment.

    Parameters
    ----------
    key:
        Snake-case identifier, e.g., ``"n_samples"``. Becomes the macro
        name (``\\NSamples``) via scitexlintr's documented id→macro
        transform.
    value:
        A JSON-serialisable scalar — ``int``, ``float``, ``bool``, or
        ``str``. Lists / dicts are not supported in v1.
    namespace:
        Override the auto-inferred namespace. Default: the
        ``analysis/<name>`` segment of the caller's path.
    provenance:
        Optional pointer to the data source, e.g.,
        ``"outputs/tables/cell_qc.csv:row=passing,col=count"``. Falls back
        to ``computed_at`` if omitted (or to ``<path>:<locator>`` when a
        ``source`` is given).
    source:
        Optional file the number was read from: a path, or
        ``{"path": ..., "locator": ...}``, or a list of such dicts when the
        number depends on several files (a table and the config that set its
        threshold); the number is stale when any of them changes. The locator
        (a non-empty string, or a dict with structured keys such as
        ``row``/``column``/``index_col``/``where``/``cell`` or ``key``/``pointer``)
        is required. An optional ``"role"`` (``"value"`` or ``"dependency"``)
        controls whether a scalar locator is compared against ``value``
        (default: ``"value"`` for a single source, ``"dependency"`` in a
        multi-source list). The file is hashed now, so register after writing
        and closing it.
    """
    if not _is_valid_utf8_str(key) or not key:
        raise ValueRegistrationError("register_value: key must be a non-empty UTF-8 string")
    if not isinstance(value, _VALID_TYPES) or isinstance(value, bool) and not isinstance(value, int):
        # ``isinstance(True, int)`` is True in Python, so we accept bool via
        # the tuple above; the second clause is a defensive belt.
        pass
    if not isinstance(value, _VALID_TYPES):
        raise TypeError(
            f"register_value: value for key={key!r} must be int / float / "
            f"bool / str (got {type(value).__name__})"
        )
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueRegistrationError(
            f"register_value: value for key={key!r} must be finite (got {value!r})"
        )
    if isinstance(value, str) and not _is_valid_utf8_str(value):
        raise ValueRegistrationError(
            f"register_value: string value for key={key!r} must be valid UTF-8"
        )

    caller = _caller_frame()
    caller_snapshot = _capture_caller_snapshot(caller.filename)
    inferred_ns = _infer_namespace(
        os.fspath(caller_snapshot[2]) if caller_snapshot[2] is not None else caller.filename
    )
    ns = namespace or inferred_ns
    if ns is None:
        raise ValueRegistrationError(
            f"register_value({key!r}): could not infer namespace from caller "
            f"path {caller.filename!r}. The caller must live under an "
            "analysis/<name>/ directory, or pass namespace= explicitly."
        )

    analysis_root = _find_analysis_root(caller.filename, ns)
    if analysis_root is None:
        raise ValueRegistrationError(
            f"register_value({key!r}): could not locate analysis/{ns}/ on "
            f"any ancestor of caller path {caller.filename!r}."
        )
    root_binding = _build_root_binding(
        analysis_root,
        call_site_filename=caller.filename,
        caller_snapshot=caller_snapshot,
        require_analysis_ancestor=(namespace is None),
        error=ValueRegistrationError,
    )

    computed_at = _relative_call_site(caller, analysis_root, caller_resolved=caller_snapshot[2])
    if isinstance(source, (list, tuple)):
        # Several files the number depends on (the table it was read from and
        # the config that chose its threshold): stale when any changes.
        if not source:
            raise ValueRegistrationError("register_value: an empty source list links nothing")
        source_entry: Any = [
            _source_entry(item, analysis_root, root_binding=root_binding) for item in source
        ]
        paths = [e["path"] for e in source_entry]
        if len(set(paths)) != len(paths):
            raise ValueRegistrationError("register_value: a source is listed twice")
    else:
        source_entry = (
            _source_entry(source, analysis_root, root_binding=root_binding)
            if source is not None
            else None
        )
    if provenance is not None:
        entry_provenance = provenance
    elif isinstance(source_entry, list):
        entry_provenance = "; ".join(f"{e['path']}:{_locator_text(e['locator'])}"
                                     for e in source_entry)
    elif source_entry is not None:
        entry_provenance = f"{source_entry['path']}:{_locator_text(source_entry['locator'])}"
    else:
        entry_provenance = computed_at

    with _REGISTER_LOCK:
        _register_locked(
            ns, key, value, computed_at, entry_provenance, source_entry,
            analysis_root, root_binding=root_binding,
        )


def _assert_root_unchanged(
    root_binding: _RootBinding | None,
    *,
    error: type[ValueRegistrationError] = ValueRegistrationError,
) -> None:
    if root_binding is None:
        return
    prefix = "record_ids" if issubclass(error, AccessRecordError) else "register_value"
    for alias in root_binding.root_aliases:
        try:
            st = os.stat(alias)
        except OSError as exc:
            raise error(
                f"{prefix}: project root {alias} changed during registration"
            ) from exc
        if (st.st_dev, st.st_ino) != root_binding.root_dev_ino:
            raise error(
                f"{prefix}: project root {alias} changed during registration"
            )
    if root_binding.caller_alias is not None:
        caller_path, expected_caller_dev_ino = root_binding.caller_alias
        try:
            st_c = os.stat(caller_path)
        except OSError as exc:
            raise error(
                f"{prefix}: caller path {caller_path} changed during registration"
            ) from exc
        if (st_c.st_dev, st_c.st_ino) != expected_caller_dev_ino:
            raise error(
                f"{prefix}: caller path {caller_path} changed during registration"
            )


def _register_locked(
    ns: str,
    key: str,
    value: Any,
    computed_at: str,
    entry_provenance: str,
    source_entry: Any,
    analysis_root: Path,
    *,
    root_binding: _RootBinding | None = None,
) -> None:
    session_key = (ns, key)
    if session_key in _SESSION:
        prev_value, prev_site = _SESSION[session_key]
        if prev_value != value:
            raise ValueRegistrationError(
                f"register_value({key!r}, namespace={ns!r}): collision — "
                f"was registered with value {prev_value!r} at {prev_site} "
                f"and again with {value!r} at {computed_at} in the same "
                f"process. If this is intentional, pass namespace= to "
                f"disambiguate."
            )
        if source_entry is None:
            return  # same value, same key, no new source: a no-op
        # Same value, newly linked (or relinked) source: record it.

    binding = root_binding or _build_root_binding(analysis_root, error=ValueRegistrationError)
    _upsert_fragment(
        binding,
        namespace=ns,
        key=key,
        value=value,
        provenance=entry_provenance,
        computed_at=computed_at,
        source=source_entry,
    )
    # Only once the fragment holds it: a failed write leaves no false
    # "already registered" behind.
    _SESSION[session_key] = (value, computed_at)


def _repo_root(start: Path, analysis_root: Path) -> Path:
    """The project root number sources are recorded against: the nearest
    ancestor with ``.living/``, else with ``.git``, else the directory that
    holds ``analysis/``."""
    for marker in (".living", ".git"):
        for candidate in (start, *start.parents):
            if (candidate / marker).exists():
                return candidate
    return analysis_root.parent.parent


def _outputs_file(
    analysis_root: Path,
    name: str,
    *,
    root_binding: _RootBinding | None = None,
    error: type[ValueRegistrationError] = ValueRegistrationError,
) -> Path:
    """Pinned physical ``<real_analysis>/outputs/<name>``, refusing a destination
    that a symlink below the project root would redirect or a project root that
    retargeted mid-transaction."""
    _assert_root_unchanged(root_binding, error=error)
    if root_binding is not None:
        real_root = os.fspath(root_binding.phys_root)
        real_analysis = os.path.realpath(
            root_binding.phys_root.joinpath(*root_binding.analysis_rel_parts)
        )
        root_label: Any = root_binding.phys_root
    else:
        root_label = _repo_root(analysis_root, analysis_root)
        real_root = os.path.realpath(root_label)
        real_analysis = os.path.realpath(analysis_root)
    if os.path.commonpath([real_root, real_analysis]) != real_root:
        raise error(f"register_value: {analysis_root} resolves outside the project {root_label}")
    outputs = Path(real_analysis) / "outputs"
    if outputs.is_symlink():
        raise error(f"register_value: {outputs} is a symlink; refusing to write through it")
    if not outputs.exists():
        try:
            outputs.mkdir()
        except FileExistsError:
            pass  # another process created it first: revalidated below
        if outputs.is_symlink():
            raise error(f"register_value: {outputs} is a symlink; refusing to write through it")
    if not outputs.is_dir():
        raise error(f"register_value: {outputs} is not a directory")
    target = outputs / name
    for candidate in (target, Path(f"{target}.lock")):
        if candidate.is_symlink():
            raise error(f"register_value: {candidate} is a symlink; refusing to write through it")
    if os.path.realpath(outputs) != os.path.join(real_analysis, "outputs"):
        raise error(f"register_value: {outputs} does not resolve inside {analysis_root}")
    _assert_root_unchanged(root_binding, error=error)
    return target


def _valid_json_pointer(pointer: Any) -> bool:
    if not _is_valid_utf8_str(pointer) or not pointer.startswith("/"):
        return False
    for raw in pointer[1:].split("/"):
        i = 0
        n = len(raw)
        while i < n:
            if raw[i] == "~":
                if i + 1 >= n or raw[i + 1] not in ("0", "1"):
                    return False
                i += 2
            else:
                i += 1
    return True


def _valid_locator_dict(locator: dict[str, Any]) -> bool:
    if not locator:
        return False
    keys = set(locator)
    if keys - _LOCATOR_KEYS:
        return False
    for k, v in locator.items():
        if k in ("row", "sheet", "column", "key"):
            if isinstance(v, bool):
                return False
            if isinstance(v, int):
                if v < 0:
                    return False
            elif not _is_valid_utf8_str(v) or v == "":
                return False
        elif k == "where":
            if not isinstance(v, dict) or not v:
                return False
            for wk, wv in v.items():
                if not _is_valid_utf8_str(wk) or not wk:
                    return False
                if isinstance(wv, float):
                    if not math.isfinite(wv):
                        return False
                elif isinstance(wv, str):
                    if not _is_valid_utf8_str(wv):
                        return False
                elif not isinstance(wv, (int, bool)):
                    return False
        elif k == "pointer":
            if not _valid_json_pointer(v):
                return False
        elif k == "index_col":
            if not _is_valid_utf8_str(v) or v == "":
                return False
        else:
            if isinstance(v, bool) or not _is_valid_utf8_str(v) or v == "":
                return False
    if "query" in keys and len(keys) > 1:
        return False
    if "row" in keys and "where" in keys:
        return False
    if "index_col" in keys and not isinstance(locator.get("row"), str):
        return False
    if "key" in keys and "pointer" in keys:
        return False
    if "cell" in keys and (keys & {"row", "column", "where", "index_col"}):
        return False
    if (keys & {"key", "pointer"}) and (keys & {"row", "column", "where", "index_col", "cell", "sheet"}):
        return False
    return True


def _valid_locator_for_path(locator: Any, rel_path: str) -> tuple[bool, str | None]:
    """Enforce format-specific locator constraints matching ``check_report_values.py``
    and ``provenance-schema.json`` while preserving legacy numeric selectors for
    unevaluated formats (.xlsx, .parquet, .h5ad, etc.)."""
    if isinstance(locator, str):
        if not _is_valid_utf8_str(locator) or not locator.strip():
            return False, "locator string must be non-empty valid UTF-8"
        return True, None
    if not isinstance(locator, dict) or not _valid_locator_dict(locator):
        return (
            False,
            "a locator dict takes valid non-empty values for any of "
            f"{sorted(_LOCATOR_KEYS)}",
        )
    if "query" in locator:
        return True, None
    ext = Path(rel_path).suffix.lower()
    keys = set(locator)
    if ext in _TABULAR_EXTS:
        if keys & {"key", "pointer"}:
            return (
                False,
                f"locator keys {sorted(keys & {'key', 'pointer'})} apply to JSON "
                "sources, not CSV/TSV (use row/column/where/cell)",
            )
        if "sheet" in keys:
            return False, "locator key 'sheet' does not apply to CSV/TSV files"
        if "column" in keys and not isinstance(locator["column"], str):
            return (
                False,
                f"CSV/TSV locator 'column' must be a column name string "
                f"(got {locator['column']!r})",
            )
        if "cell" in keys and not _A1_CELL_RX.fullmatch(locator["cell"].strip(" \t\r\n")):
            return (
                False,
                f"cell locator {locator['cell']!r} is not valid A1 notation "
                "(expected e.g. 'B2')",
            )
    elif ext in _JSON_EXTS:
        if keys & {"cell", "sheet"}:
            return (
                False,
                f"locator keys {sorted(keys & {'cell', 'sheet'})} do not apply to JSON files",
            )
        if "key" in keys and not isinstance(locator["key"], str):
            return (
                False,
                f"JSON locator 'key' must be a string path (got {locator['key']!r})",
            )
        if "column" in keys and not isinstance(locator["column"], str):
            return (
                False,
                f"JSON record locator 'column' must be a key name string "
                f"(got {locator['column']!r})",
            )
        if "row" in keys and isinstance(locator["row"], str) and "index_col" not in keys:
            return (
                False,
                "string `row` lookup on a JSON array requires `index_col` or `where`",
            )
    return True, None


def _locator_text(locator: Any) -> str:
    if isinstance(locator, dict):
        parts = []
        for k in sorted(locator):
            v = locator[k]
            if k == "where" and isinstance(v, dict):
                inner = ",".join(f"{wk}={v[wk]}" for wk in sorted(v))
                parts.append(f"where={{{inner}}}")
            else:
                parts.append(f"{k}={v}")
        return ",".join(parts)
    return str(locator)


def _source_entry(
    source: Any,
    analysis_root: Path,
    *,
    root_binding: _RootBinding | None = None,
) -> dict[str, Any]:
    role: Any = None
    has_role = False
    if isinstance(source, dict):
        raw = source.get("path")
        locator = source.get("locator")
        read_sha = source.get("sha256")
        has_role = "role" in source
        role = source.get("role")
        unknown = set(source) - {"path", "locator", "sha256", "role"}
        if unknown:
            raise ValueRegistrationError(
                f"register_value: unknown source keys {sorted(unknown)}")
    else:
        raw, locator, read_sha = source, None, None
    if has_role and (not isinstance(role, str) or role not in _SOURCE_ROLES):
        raise ValueRegistrationError(
            f"register_value: source role must be one of {sorted(_SOURCE_ROLES)} (got {role!r})")
    if not isinstance(raw, (str, os.PathLike)) or not str(raw):
        raise ValueRegistrationError("register_value: source needs a path")
    if isinstance(locator, str):
        if not _is_valid_utf8_str(locator):
            raise ValueRegistrationError("register_value: locator must be valid UTF-8")
        if not locator.strip():
            locator = None
    elif isinstance(locator, dict):
        if not _valid_locator_dict(locator):
            raise ValueRegistrationError(
                "register_value: a locator dict takes valid non-empty values for any of "
                f"{sorted(_LOCATOR_KEYS)}")
    elif locator is not None:
        raise ValueRegistrationError("register_value: locator must be a string or a dict")
    if locator is None:
        raise ValueRegistrationError(
            "register_value: a source needs a locator saying where in the file the "
            "number comes from (for example {'row': 'passing', 'column': 'count'})")
    text = os.fspath(raw)
    if isinstance(text, bytes):
        raise ValueRegistrationError("register_value: a source path must be text")
    if "\x00" in text:
        raise ValueRegistrationError(
            f"register_value: source path {text!r} must not contain NUL bytes")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueRegistrationError(
            f"register_value: source path {text!r} is not valid UTF-8") from exc
    if ".." in Path(text).parts:
        # `link/../x` names a different file than its collapsed form when
        # `link` is a symlink, so the hashed file might not be the one read.
        raise ValueRegistrationError(
            f"register_value: source path {text!r} must not contain `..`")
    binding = root_binding or _build_root_binding(analysis_root, error=ValueRegistrationError)
    _assert_root_unchanged(binding, error=ValueRegistrationError)
    # Relative sources resolve against the physical working directory (matching
    # `open()` and avoiding false symlink rejections when cwd is an in-repo
    # shortcut like `repo/shortcut -> repo/analysis/qc`), while any symlinks
    # inside `text` itself remain untouched and are rejected by `O_NOFOLLOW`,
    # and all bound root/caller aliases are still verified before, during, and
    # after hashing.
    path = Path(text if os.path.isabs(text) else os.path.join(os.getcwd(), text))
    matched_root: Path | None = None
    rel: Path | None = None
    for anc in reversed(path.parents):
        try:
            st = os.stat(anc)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) == binding.root_dev_ino:
            try:
                cand_rel = path.relative_to(anc)
            except ValueError:
                continue
            if cand_rel.parts:
                matched_root = anc
                rel = cand_rel
                break
    if matched_root is None or rel is None or not rel.parts:
        raise ValueRegistrationError(
            f"register_value: source {path} is outside the project root {binding.phys_root}")
    loc_ok, loc_err = _valid_locator_for_path(locator, rel.as_posix())
    if not loc_ok:
        raise ValueRegistrationError(f"register_value: {loc_err}")
    digest, size = _hash_contained_source(
        matched_root,
        rel,
        text,
        expected_root_dev_ino=binding.root_dev_ino,
        extra_root_aliases=binding.root_aliases,
    )
    if read_sha is not None and read_sha != digest:
        # The analysis hashed the file when it read it (snapshot_source); the
        # file has changed since, so the number was computed from bytes that
        # are no longer there.
        raise ValueRegistrationError(
            f"register_value: source {rel.as_posix()} changed after it was read "
            "(its hash differs from the snapshot taken then); rerun the analysis")
    out: dict[str, Any] = {
        "path": rel.as_posix(),
        "root": "repo",
        "sha256": digest,
        "size_bytes": size,
        "locator": locator,
        "hashed_at": datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
    }
    if has_role:
        out["role"] = role
    return out


def snapshot_source(
    path: Any, locator: Any = None, *, role: str | None = None
) -> dict[str, Any]:
    """Hash a file when the analysis reads it, for a later `source=`.

    For a file read early (a config) whose number is registered later,
    registration then refuses the file if it changed in between::

        cfg_source = snapshot_source("params.yaml", {"key": "threshold"})
        threshold = yaml.safe_load(open("params.yaml"))["threshold"]
        ...
        register_value("n_up", n_up, source=[table_source, cfg_source])
    """
    if role is not None and (not isinstance(role, str) or role not in _SOURCE_ROLES):
        raise ValueRegistrationError(
            f"register_value: source role must be one of {sorted(_SOURCE_ROLES)} (got {role!r})")
    absolute = _absolute_source_path(path)
    digest, _ = _hash_source(Path(absolute))
    # The absolute path, fixed now: registration validates this same file
    # even if the working directory changes in between.
    entry: dict[str, Any] = {"path": absolute, "sha256": digest}
    if locator is not None:
        entry["locator"] = locator
    if role is not None:
        entry["role"] = role
    return entry


def _absolute_source_path(path: Any) -> str:
    """The absolute path of a source read now, against the current working
    directory (which ``os.getcwd`` reports without symlinks). Components are
    kept as given, not collapsed, so registration still refuses a ``..`` or a
    symlinked component exactly as it would for the original path."""
    if not isinstance(path, (str, os.PathLike)) or not os.fspath(path):
        raise ValueRegistrationError("register_value: source needs a path")
    text = os.fspath(path)
    if isinstance(text, bytes):
        raise ValueRegistrationError("register_value: a source path must be text")
    if "\x00" in text:
        raise ValueRegistrationError(
            f"register_value: source path {text!r} must not contain NUL bytes")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueRegistrationError(
            f"register_value: source path {text!r} is not valid UTF-8") from exc
    if ".." in Path(text).parts:
        raise ValueRegistrationError(
            f"register_value: source path {text!r} must not contain `..`")
    return text if os.path.isabs(text) else os.path.join(os.getcwd(), text)


def read_source(
    path: Any, locator: Any = None, *, mode: str = "rb", role: str | None = None
) -> tuple[Any, dict[str, Any]]:
    """Read a file once and return (its content, a source entry for those
    exact bytes). The number is then linked to the bytes the analysis
    parsed, with no window between hashing and reading::

        text, cfg_source = read_source("params.yaml", {"key": "threshold"}, mode="r")
        threshold = yaml.safe_load(text)["threshold"]
        ...
        register_value("n_up", n_up, source=[table_source, cfg_source])

    Registration refuses the file if it no longer has those bytes.
    """
    if role is not None and (not isinstance(role, str) or role not in _SOURCE_ROLES):
        raise ValueRegistrationError(
            f"register_value: source role must be one of {sorted(_SOURCE_ROLES)} (got {role!r})")
    absolute = _absolute_source_path(path)
    with open(absolute, "rb") as handle:
        data = handle.read()
    # The absolute path of the file actually read, so a later change of the
    # working directory cannot link an identical file elsewhere instead.
    entry: dict[str, Any] = {"path": absolute,
                             "sha256": hashlib.sha256(data).hexdigest()}
    if locator is not None:
        entry["locator"] = locator
    if role is not None:
        entry["role"] = role
    return (data.decode("utf-8") if mode == "r" else data), entry


def _is_symlink_errno(err: int | None) -> bool:
    return err in (errno.ELOOP, getattr(errno, "EMLINK", -1))


def _hash_fd_stable(fd: int, display_path: Any, restat_fn: Any) -> tuple[str, int]:
    try:
        before = os.fstat(fd)
    except OSError as exc:
        raise ValueRegistrationError(f"register_value: cannot stat source {display_path}: {exc}") from exc
    if not stat.S_ISREG(before.st_mode):
        raise ValueRegistrationError(f"register_value: source {display_path} is not a regular file")
    ident = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
             before.st_ctime_ns)
    cached = _HASHES.get(ident)
    if cached is None:
        digest = hashlib.sha256()
        while True:
            try:
                chunk = os.read(fd, 1 << 20)
            except OSError as exc:
                raise ValueRegistrationError(
                    f"register_value: cannot read source {display_path}: {exc}"
                ) from exc
            if not chunk:
                break
            digest.update(chunk)
        cached = digest.hexdigest()
    try:
        after = os.fstat(fd)
        on_path = restat_fn()
    except OSError as exc:
        raise ValueRegistrationError(
            f"register_value: source {display_path} changed while it was hashed; register "
            "after the file is written and closed"
        ) from exc
    if not stat.S_ISREG(on_path.st_mode) or any(
        (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) != ident
        for s in (after, on_path)
    ):
        raise ValueRegistrationError(
            f"register_value: source {display_path} changed while it was hashed; register "
            "after the file is written and closed")
    _HASHES[ident] = cached
    return cached, before.st_size


def _open_dir_chain_nofollow(
    root_orig: Path,
    parent_parts: tuple[str, ...],
    display_text: str,
    *,
    error: type[ValueRegistrationError] = ValueRegistrationError,
    prefix: str = "register_value",
    target_label: str = "source",
) -> tuple[int, tuple[int, int]]:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    use_dir_fd = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    try:
        cur_fd = os.open(root_orig, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        raise error(
            f"{prefix}: cannot open project root {root_orig}: {exc}"
        ) from exc
    try:
        root_st = os.fstat(cur_fd)
    except OSError as exc:
        os.close(cur_fd)
        raise error(
            f"{prefix}: cannot stat project root {root_orig}: {exc}"
        ) from exc
    root_dev_ino = (root_st.st_dev, root_st.st_ino)
    cur_path = root_orig
    try:
        for part in parent_parts:
            cur_path = cur_path / part
            try:
                nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd) if use_dir_fd else os.open(cur_path, dir_flags)
            except FileNotFoundError as exc:
                if target_label == "source":
                    raise error(
                        f"{prefix}: source {display_text} does not exist; register after the "
                        "file is written and closed"
                    ) from exc
                raise error(
                    f"{prefix}: {target_label} {display_text} does not exist"
                ) from exc
            except OSError as exc:
                is_link = _is_symlink_errno(exc.errno)
                if not is_link and exc.errno == errno.ENOTDIR:
                    try:
                        st_bad = (
                            os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
                            if use_dir_fd
                            else os.stat(cur_path, follow_symlinks=False)
                        )
                        is_link = stat.S_ISLNK(st_bad.st_mode)
                    except OSError:
                        pass
                if is_link:
                    raise error(
                        f"{prefix}: {target_label} path {display_text!r} goes through a symlink ({part})"
                    ) from exc
                if exc.errno == errno.ENOTDIR:
                    raise error(
                        f"{prefix}: {target_label} {display_text} is not a directory"
                    ) from exc
                raise error(
                    f"{prefix}: cannot open {target_label} {display_text}: {exc}"
                ) from exc
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd, root_dev_ino
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise


def _fresh_stat_contained(
    root_orig: Path,
    expected_root_dev_ino: tuple[int, int],
    parent_parts: tuple[str, ...],
    leaf: str,
    display_text: str,
    *,
    extra_root_aliases: tuple[Path, ...] = (),
) -> os.stat_result:
    """Independently rewalk from the original unresolved ``root_orig`` with
    ``O_DIRECTORY | O_NOFOLLOW``, verifying ``root_orig`` and any bound root
    aliases still resolve to ``expected_root_dev_ino``, so both ancestor renames
    and root symlink retargeting during hashing are detected."""
    for alias in extra_root_aliases:
        st_alias = os.stat(alias)
        if (st_alias.st_dev, st_alias.st_ino) != expected_root_dev_ino:
            raise OSError("project root changed while hashing")
    try:
        fresh_parent_fd, fresh_root_dev_ino = _open_dir_chain_nofollow(
            root_orig, parent_parts, display_text
        )
    except ValueRegistrationError as exc:
        raise OSError(str(exc)) from exc
    use_dir_fd = os.stat in os.supports_dir_fd
    leaf_path = root_orig.joinpath(*parent_parts, leaf)
    try:
        if fresh_root_dev_ino != expected_root_dev_ino:
            raise OSError("project root changed while hashing")
        return (
            os.stat(leaf, dir_fd=fresh_parent_fd, follow_symlinks=False)
            if use_dir_fd
            else os.stat(leaf_path, follow_symlinks=False)
        )
    finally:
        os.close(fresh_parent_fd)


def _hash_contained_source(
    root_orig: Path,
    rel: Path,
    display_text: str,
    *,
    expected_root_dev_ino: tuple[int, int] | None = None,
    extra_root_aliases: tuple[Path, ...] = (),
) -> tuple[str, int]:
    """Descriptor-pinned containment hash: opens the unresolved ``root_orig``,
    walks every parent directory with ``O_DIRECTORY | O_NOFOLLOW``, opens the
    leaf with ``O_NOFOLLOW | O_NONBLOCK``, and independently rewalks from
    ``root_orig`` after reading."""
    root_abs = (
        Path(os.path.realpath(root_orig))
        if ".." in Path(root_orig).parts
        else Path(os.path.abspath(root_orig))
    )
    parts = tuple(p for p in rel.parts if p and p != ".")
    parent_parts, leaf = parts[:-1], parts[-1]
    use_dir_fd = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    cur_fd, root_dev_ino = _open_dir_chain_nofollow(root_abs, parent_parts, display_text)
    try:
        if expected_root_dev_ino is not None and root_dev_ino != expected_root_dev_ino:
            raise ValueRegistrationError(
                f"register_value: project root {root_abs} changed during registration"
            )
        open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        leaf_path = root_abs.joinpath(*parts)
        try:
            fd = os.open(leaf, open_flags, dir_fd=cur_fd) if use_dir_fd else os.open(leaf_path, open_flags)
        except FileNotFoundError as exc:
            raise ValueRegistrationError(
                f"register_value: source {display_text} does not exist; register after the "
                "file is written and closed"
            ) from exc
        except OSError as exc:
            if _is_symlink_errno(exc.errno):
                raise ValueRegistrationError(
                    f"register_value: source path {display_text!r} goes through a symlink ({leaf})"
                ) from exc
            raise ValueRegistrationError(
                f"register_value: cannot open source {display_text}: {exc}"
            ) from exc
        try:
            return _hash_fd_stable(
                fd,
                display_text,
                lambda: _fresh_stat_contained(
                    root_abs,
                    root_dev_ino,
                    parent_parts,
                    leaf,
                    display_text,
                    extra_root_aliases=extra_root_aliases,
                ),
            )
        finally:
            os.close(fd)
    finally:
        os.close(cur_fd)


def _hash_source(path: Path) -> tuple[str, int]:
    """SHA-256 of the file, only if it provably did not change while read:
    the opened descriptor and the path must have the same identity before
    and after reading."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError as exc:
        raise ValueRegistrationError(
            f"register_value: source {path} does not exist; register after the "
            "file is written and closed") from exc
    except OSError as exc:
        if _is_symlink_errno(exc.errno):
            raise ValueRegistrationError(
                f"register_value: source path {str(path)!r} goes through a symlink ({path.name})"
            ) from exc
        raise ValueRegistrationError(f"register_value: cannot open source {path}: {exc}") \
            from exc
    try:
        return _hash_fd_stable(fd, path, lambda: os.stat(path, follow_symlinks=False))
    finally:
        os.close(fd)


def _caller_frame() -> inspect.FrameInfo:
    """Return the first stack frame outside this module."""
    here = Path(__file__).resolve()
    for frame in inspect.stack()[1:]:
        try:
            if Path(frame.filename).resolve() == here:
                continue
        except (OSError, ValueError):
            continue
        return frame
    raise ValueRegistrationError(
        "register_value: could not locate a calling frame outside the helper."
    )


def _infer_namespace(call_site_filename: str) -> str | None:
    """Return the directory segment that follows the *nearest* ``analysis`` part.

    "Nearest" = closest to the caller's file along the path. Walking
    right-to-left handles nested layouts like
    ``/repo/analysis/outer/.../analysis/inner/scripts/run.py`` correctly:
    the caller belongs to ``inner``, not ``outer``.
    """
    try:
        parts = Path(call_site_filename).resolve().parts
    except (OSError, ValueError):
        return None
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] == "analysis":
            return parts[i + 1]
    return None


def _find_analysis_root(call_site_filename: str, ns: str) -> Path | None:
    """Locate the physical ``analysis/<ns>/`` directory for the given namespace.

    Always follows actual OS traversal semantics (``Path.resolve()``) so a
    lexical ``..`` after a symlink never redirects registration across checkouts.
    """
    try:
        resolved = Path(call_site_filename).resolve()
    except (OSError, ValueError):
        return None
    parts = resolved.parts
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] == "analysis" and parts[i + 1] == ns:
            return Path(*parts[: i + 2])
    here = resolved.parent
    for ancestor in [here, *here.parents]:
        candidate = ancestor / "analysis" / ns
        if candidate.is_dir():
            return candidate
    return None


def _relative_call_site(
    frame: inspect.FrameInfo,
    analysis_root: Path,
    *,
    caller_resolved: Path | None = None,
) -> str:
    abs_path = caller_resolved if caller_resolved is not None else Path(frame.filename).resolve()
    try:
        rel = abs_path.relative_to(analysis_root.resolve())
    except ValueError:
        rel = abs_path
    return f"{rel.as_posix()}:L{frame.lineno}"


class _OutputsTransaction:
    """Locked, directory-descriptor-pinned read/atomic-replace handle for one
    ``outputs/<filename>`` document (shared by ``register_value`` and ``record_ids``)."""

    __slots__ = ("display_path", "_existing_text", "_write_fn")

    def __init__(self, display_path: Path, existing_text: str | None, write_fn: Any) -> None:
        self.display_path = display_path
        self._existing_text = existing_text
        self._write_fn = write_fn

    def read_text(self) -> str | None:
        return self._existing_text

    def write_text_atomic(self, text: str) -> None:  # develop-lint: allow local-atomic-writer (standalone helper; dir_fd-pinned os.replace)
        self._write_fn(text)


@contextlib.contextmanager
def _pinned_outputs_transaction(
    binding: _RootBinding,
    filename: str,
    *,
    error: type[ValueRegistrationError] = ValueRegistrationError,
):
    """Pin ``<phys_root>/<analysis_rel>/outputs`` by directory descriptor,
    acquire ``<filename>.lock`` via ``dir_fd`` with ``O_NOFOLLOW``, re-verify
    both project-root aliases and ``outputs`` attachment immediately after
    locking and immediately before ``os.replace(..., src_dir_fd, dst_dir_fd)``."""
    prefix = "record_ids" if issubclass(error, AccessRecordError) else "register_value"
    outputs_rel_parts = (*binding.analysis_rel_parts, "outputs")
    outputs_display = binding.phys_root.joinpath(*outputs_rel_parts)
    display_path = outputs_display / filename
    _assert_root_unchanged(binding, error=error)

    use_dir_fd = (
        all(fn in os.supports_dir_fd for fn in (os.open, os.stat, os.mkdir, os.unlink))
        and (os.replace in os.supports_dir_fd or os.rename in os.supports_dir_fd)
    )
    if not use_dir_fd:
        target = _outputs_file(
            binding.phys_root.joinpath(*binding.analysis_rel_parts),
            filename,
            root_binding=binding,
            error=error,
        )
        with _fragment_lock(target):
            _assert_root_unchanged(binding, error=error)
            existing_text = target.read_text(encoding="utf-8") if target.exists() else None

            def _fallback_write(serialized: str) -> None:
                try:
                    mode = stat.S_IMODE(os.stat(target).st_mode)
                except OSError:
                    umask = os.umask(0)
                    os.umask(umask)
                    mode = 0o666 & ~umask
                fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(serialized)
                    os.chmod(tmp, mode)
                    _assert_root_unchanged(binding, error=error)
                    os.replace(tmp, target)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise

            yield _OutputsTransaction(target, existing_text, _fallback_write)
        return

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    analysis_fd, opened_root_dev_ino = _open_dir_chain_nofollow(
        binding.phys_root,
        binding.analysis_rel_parts,
        str(binding.phys_root.joinpath(*binding.analysis_rel_parts)),
        error=error,
        prefix=prefix,
        target_label="destination",
    )
    outputs_fd = -1
    lock_fd = -1
    try:
        if opened_root_dev_ino != binding.root_dev_ino:
            raise error(f"{prefix}: project root {binding.phys_root} changed during registration")
        opened_ar_st = os.fstat(analysis_fd)
        if (opened_ar_st.st_dev, opened_ar_st.st_ino) != binding.analysis_dev_ino:
            raise error(
                f"{prefix}: destination analysis directory {outputs_display.parent} changed during registration"
            )
        try:
            os.mkdir("outputs", dir_fd=analysis_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise error(f"{prefix}: cannot create {outputs_display}: {exc}") from exc
        try:
            outputs_fd = os.open("outputs", dir_flags, dir_fd=analysis_fd)
        except OSError as exc:
            is_link = _is_symlink_errno(exc.errno)
            if not is_link and exc.errno == errno.ENOTDIR:
                try:
                    st_bad = os.stat("outputs", dir_fd=analysis_fd, follow_symlinks=False)
                    is_link = stat.S_ISLNK(st_bad.st_mode)
                except OSError:
                    pass
            if is_link:
                raise error(
                    f"{prefix}: {outputs_display} is a symlink; refusing to write through it"
                ) from exc
            if exc.errno == errno.ENOTDIR:
                raise error(f"{prefix}: {outputs_display} is not a directory") from exc
            raise error(f"{prefix}: cannot open {outputs_display}: {exc}") from exc
    finally:
        os.close(analysis_fd)

    try:
        outputs_st = os.fstat(outputs_fd)
        outputs_dev_ino = (outputs_st.st_dev, outputs_st.st_ino)

        def _verify_attached() -> None:
            _assert_root_unchanged(binding, error=error)
            for root_cand in binding.root_aliases:
                fresh_ar_fd, fresh_root_dev_ino = _open_dir_chain_nofollow(
                    root_cand,
                    binding.analysis_rel_parts,
                    str(outputs_display.parent),
                    error=error,
                    prefix=prefix,
                    target_label="destination",
                )
                try:
                    if fresh_root_dev_ino != binding.root_dev_ino:
                        raise error(
                            f"{prefix}: project root {root_cand} changed during registration"
                        )
                    fresh_ar_st = os.fstat(fresh_ar_fd)
                    if (fresh_ar_st.st_dev, fresh_ar_st.st_ino) != binding.analysis_dev_ino:
                        raise error(
                            f"{prefix}: destination analysis directory {outputs_display.parent} changed during registration"
                        )
                    try:
                        fresh_out_fd = os.open("outputs", dir_flags, dir_fd=fresh_ar_fd)
                    except OSError as exc:
                        if _is_symlink_errno(exc.errno):
                            raise error(
                                f"{prefix}: {outputs_display} is a symlink; refusing to write through it"
                            ) from exc
                        raise error(
                            f"{prefix}: destination {outputs_display} changed during registration"
                        ) from exc
                    try:
                        fresh_st = os.fstat(fresh_out_fd)
                        if (fresh_st.st_dev, fresh_st.st_ino) != outputs_dev_ino:
                            raise error(
                                f"{prefix}: destination {outputs_display} changed during registration"
                            )
                    finally:
                        os.close(fresh_out_fd)
                finally:
                    os.close(fresh_ar_fd)

        if fcntl is not None:
            lock_name = f"{filename}.lock"
            try:
                lock_fd = os.open(
                    lock_name,
                    os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                    0o644,
                    dir_fd=outputs_fd,
                )
            except OSError as exc:
                if _is_symlink_errno(exc.errno):
                    raise error(
                        f"{prefix}: {display_path}.lock is a symlink; refusing to write through it"
                    ) from exc
                raise error(f"{prefix}: cannot open lock file {display_path}.lock: {exc}") from exc
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise error(f"{prefix}: lock file {display_path}.lock is not a regular file")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

        _verify_attached()

        existing_text: str | None = None
        existing_mode: int | None = None
        try:
            rfd = os.open(
                filename,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=outputs_fd,
            )
        except FileNotFoundError:
            pass
        except OSError as exc:
            if _is_symlink_errno(exc.errno):
                raise error(
                    f"{prefix}: {display_path} is a symlink; refusing to write through it"
                ) from exc
            raise error(f"{prefix}: cannot open {display_path}: {exc}") from exc
        else:
            try:
                rst = os.fstat(rfd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(rfd)
                raise
            if not stat.S_ISREG(rst.st_mode):
                with contextlib.suppress(OSError):
                    os.close(rfd)
                raise error(f"{prefix}: {display_path} is not a regular file")
            existing_mode = stat.S_IMODE(rst.st_mode)
            with os.fdopen(rfd, "rb") as handle:
                raw_bytes = handle.read()
            try:
                existing_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise error(f"{prefix}: {display_path} is not valid UTF-8: {exc}") from exc

        def _write_atomic(serialized: str) -> None:  # develop-lint: allow local-atomic-writer (standalone helper; dir_fd-pinned os.replace)
            payload = serialized.encode("utf-8")
            if existing_mode is not None:
                mode = existing_mode
            else:
                umask = os.umask(0)
                os.umask(umask)
                mode = 0o666 & ~umask
            tmp_name: str | None = None
            tmp_fd = -1
            for _ in range(32):
                cand_name = f".{filename}.{secrets.token_hex(8)}.tmp"
                try:
                    tmp_fd = os.open(
                        cand_name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                        dir_fd=outputs_fd,
                    )
                    tmp_name = cand_name
                    break
                except FileExistsError:
                    continue
            if tmp_name is None or tmp_fd < 0:
                raise error(f"{prefix}: could not create temporary file in {outputs_display}")
            try:
                with os.fdopen(tmp_fd, "wb") as handle:
                    tmp_fd = -1
                    handle.write(payload)
                    handle.flush()
                    if hasattr(os, "fchmod"):
                        os.fchmod(handle.fileno(), mode)
                _verify_attached()
                try:
                    cur_st = os.stat(filename, dir_fd=outputs_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if stat.S_ISLNK(cur_st.st_mode):
                        raise error(
                            f"{prefix}: {display_path} is a symlink; refusing to write through it"
                        )
                    if not stat.S_ISREG(cur_st.st_mode):
                        raise error(f"{prefix}: {display_path} is not a regular file")
                os.replace(tmp_name, filename, src_dir_fd=outputs_fd, dst_dir_fd=outputs_fd)
                tmp_name = None
            except BaseException:
                if tmp_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(tmp_fd)
                if tmp_name is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name, dir_fd=outputs_fd)
                raise

        yield _OutputsTransaction(display_path, existing_text, _write_atomic)
    finally:
        if lock_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        if outputs_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(outputs_fd)


def _upsert_fragment(
    binding: _RootBinding,
    *,
    namespace: str,
    key: str,
    value: Any,
    provenance: str,
    computed_at: str,
    source: Any = None,
) -> None:
    with _pinned_outputs_transaction(
        binding, "numbers.json", error=ValueRegistrationError
    ) as tx:
        _upsert_locked(
            tx,
            namespace=namespace,
            key=key,
            value=value,
            provenance=provenance,
            computed_at=computed_at,
            source=source,
        )


@contextlib.contextmanager
def _fragment_lock(path: Path):
    """Serialize read-modify-replace of one fragment across processes
    through a sidecar lock file, so two scripts registering different keys
    never drop each other's entries."""
    if fcntl is None:
        yield
        return
    # O_NOFOLLOW: a lock replaced by a symlink after the destination check
    # is refused rather than followed.
    fd = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _upsert_locked(
    tx: _OutputsTransaction,
    *,
    namespace: str,
    key: str,
    value: Any,
    provenance: str,
    computed_at: str,
    source: Any,
) -> None:
    path = tx.display_path
    existing_text = tx.read_text()
    if existing_text is not None:
        try:
            existing = _load_json_strict_keys(existing_text)
        except ValueError as exc:
            raise ValueRegistrationError(
                f"register_value: existing fragment {path} failed strict JSON validation ({exc}); "
                f"refusing to rewrite it. Delete or move {path} aside and re-run the analysis "
                "to regenerate a clean fragment."
            ) from exc
        if not isinstance(existing, dict):
            raise ValueRegistrationError(
                f"register_value: {path} root must be a JSON object."
            )
    else:
        existing = {"namespace": namespace, "values": []}

    if "numbers" in existing:
        raise ValueRegistrationError(
            f"register_value: {path} contains a 'numbers' field (report manifest format); "
            "refusing to write fragment 'values' alongside it."
        )

    file_ns = existing.get("namespace")
    if file_ns is not None and file_ns != namespace:
        raise ValueRegistrationError(
            f"register_value: {path} has namespace={file_ns!r}, refusing to "
            f"write namespace={namespace!r} into the same file."
        )
    existing["namespace"] = namespace

    values = existing.get("values", [])
    if not isinstance(values, list):
        raise ValueRegistrationError(
            f"register_value: {path}: 'values' must be a list, got "
            f"{type(values).__name__}"
        )

    new_entry: dict[str, Any] = {
        "key": key,
        "value": value,
        "provenance": provenance,
        "computed_at": computed_at,
    }
    if isinstance(source, list):
        new_entry["sources"] = source
    elif source is not None:
        new_entry["source"] = source
    for i, entry in enumerate(values):
        if isinstance(entry, dict) and entry.get("key") == key:
            values[i] = new_entry
            break
    else:
        values.append(new_entry)

    values.sort(key=lambda e: e.get("key", "") if isinstance(e, dict) else "")
    existing["values"] = values

    try:
        serialized = json.dumps(existing, indent=2, allow_nan=False) + "\n"
    except ValueError as exc:
        raise ValueRegistrationError(
            f"register_value: cannot serialize {path} with strict JSON ({exc}); "
            f"delete or move {path} aside and re-run the analysis to regenerate a clean fragment."
        ) from exc

    tx.write_text_atomic(serialized)


# --------------------------------------------------------------------------
# Row and feature access (provenance item 7)
#
# Hooks see files, not what a script did inside them. `record_ids` lets an
# analysis declare which rows (cells, samples) and features (genes) a step
# read, used, wrote or excluded. Only a count and a fingerprint are stored,
# never the ids: two steps that claim the same population can be compared,
# and a QC step's drop is a recorded number, without any barcode leaving the
# analysis. Written to analysis/<ns>/outputs/access.json, beside numbers.json.

# The format marker every access.json Mycelium writes carries. An existing
# file without it (or with keys this format does not define) belongs to
# someone else, a QC audit file with its own metadata for example, and is
# never rewritten.
ACCESS_SCHEMA = "mycelium.access.v1"
_ACCESS_DOC_KEYS = frozenset({"schema", "namespace", "records", "disjoint"})
_ACCESS_AXES = frozenset({"row", "feature"})
_ACCESS_ROLES = frozenset({"read", "used", "written", "excluded"})
_PROCESS_STARTED = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AccessRecordError(ValueRegistrationError):
    """Raised on an invalid access declaration."""


def _fingerprint_ids(ids: Any, *, caller_label: str = "record_ids") -> tuple[str, int, int, str, set[str]]:
    """Compute NFC-normalized ID fingerprints and the distinct set in one place."""
    import unicodedata

    if isinstance(ids, (str, bytes, bytearray)):
        # A string is iterable, but per character: "cell_1" would be
        # recorded as six one-letter ids.
        raise AccessRecordError(
            f"{caller_label}: ids must be a collection of ids, not a single "
            f"{type(ids).__name__}; to record one id, wrap it in a list ([id])")
    texts = []
    for item in ids:
        if not isinstance(item, str):
            # Numbers format differently across languages (R writes 100000
            # as 1e+05): ids are compared as text the caller chose.
            raise AccessRecordError(
                f"{caller_label}: ids must be strings; convert them deliberately "
                f"(got {type(item).__name__})")
        text = unicodedata.normalize("NFC", item)
        if text == "":
            raise AccessRecordError(f"{caller_label}: an id is empty")
        if "\n" in text or "\r" in text:
            raise AccessRecordError(f"{caller_label}: an id contains a line break")
        texts.append(text)
    distinct_set = set(texts)
    distinct = sorted(distinct_set)
    set_hash = hashlib.sha256("\n".join(distinct).encode("utf-8")).hexdigest()
    order_hash = hashlib.sha256("\n".join(texts).encode("utf-8")).hexdigest()
    return set_hash, len(texts), len(distinct), order_hash, distinct_set


def id_set_fingerprint(ids: Any) -> tuple[str, int, int, str]:
    """(sha256 of the id set, count, distinct count, sha256 in given order).

    Ids are compared as NFC-normalized text: the set hash is over the sorted
    distinct ids joined by newlines, so the same cells in any order give the
    same fingerprint. An id containing a newline is refused.
    """
    set_hash, count, distinct, order_hash, _distinct_set = _fingerprint_ids(
        ids, caller_label="record_ids"
    )
    return set_hash, count, distinct, order_hash


def record_ids(
    name: str,
    ids: Any,
    *,
    axis: str,
    role: str,
    source: Any = None,
    namespace: str | None = None,
    ordered: bool = False,
) -> dict[str, Any]:
    """Record which rows or features a step used, as a count and fingerprint.

    Parameters
    ----------
    name:
        What the set is, e.g. ``"cells_after_qc"`` or ``"genes_tested"``.
    ids:
        Any iterable of ids (``adata.obs_names``, ``df.index``, a list).
    axis:
        ``"row"`` (cells, samples, observations) or ``"feature"`` (genes,
        columns, variables).
    role:
        ``"read"``, ``"used"``, ``"written"`` or ``"excluded"`` (what a
        filter dropped).
    source:
        Optional file the ids came from: a path or ``{"path", "locator"}``;
        hashed now, like a report value's source (the locator is optional
        and never stored). An entry from ``read_source``/``snapshot_source``
        keeps its read-time digest: the call fails if the file changed since.
    ordered:
        Also keep a fingerprint of the given order, for steps where order
        matters (a split, a ranking).

    Returns the stored entry. Re-recording the same name replaces it. An
    existing access.json without the ``mycelium.access.v1`` schema marker
    (a file Mycelium did not write) is refused and left untouched.
    """
    _validate_access(name, axis, role)
    caller = _caller_frame()
    caller_snapshot = _capture_caller_snapshot(caller.filename)
    ns = namespace or _infer_namespace(
        os.fspath(caller_snapshot[2]) if caller_snapshot[2] is not None else caller.filename
    )
    if ns is None:
        raise AccessRecordError(
            f"record_ids({name!r}): could not infer the analysis namespace; pass namespace=")
    analysis_root = _find_analysis_root(caller.filename, ns)
    if analysis_root is None:
        raise AccessRecordError(f"record_ids({name!r}): could not locate analysis/{ns}/")
    root_binding = _build_root_binding(
        analysis_root,
        call_site_filename=caller.filename,
        caller_snapshot=caller_snapshot,
        require_analysis_ancestor=(namespace is None),
        error=AccessRecordError,
    )
    return _record_ids_at(name, ids, axis=axis, role=role, source=source, ns=ns,
                          analysis_root=analysis_root, ordered=ordered,
                          computed_at=_relative_call_site(caller, analysis_root, caller_resolved=caller_snapshot[2]),
                          root_binding=root_binding)


def _validate_access(name: Any, axis: Any, role: Any) -> None:
    if not isinstance(name, str) or not name:
        raise AccessRecordError("record_ids: name must be a non-empty string")
    if not isinstance(axis, str) or axis not in _ACCESS_AXES:
        raise AccessRecordError(f"record_ids: axis must be one of {sorted(_ACCESS_AXES)}")
    if not isinstance(role, str) or role not in _ACCESS_ROLES:
        raise AccessRecordError(f"record_ids: role must be one of {sorted(_ACCESS_ROLES)}")


def _record_ids_at(name: str, ids: Any, *, axis: str, role: str, source: Any, ns: str,
                   analysis_root: Path, ordered: bool, computed_at: str,
                   run: dict[str, Any] | None = None,
                   root_binding: _RootBinding | None = None) -> dict[str, Any]:
    # Validated here too, so the command line can never replace a good
    # record with a malformed one.
    _validate_access(name, axis, role)
    binding = root_binding or _build_root_binding(
        analysis_root,
        explicit_analysis_root=analysis_root,
        error=AccessRecordError,
    )
    set_hash, count, distinct, order_hash = id_set_fingerprint(ids)
    entry: dict[str, Any] = {
        "name": name, "axis": axis, "role": role, "count": count, "distinct": distinct,
        "id_set_sha256": set_hash, "computed_at": computed_at,
        # The analysis process: this one, or the caller the CLI names (an R
        # session). `process_started_at` is when the helper was first loaded
        # in that process, close to but not exactly its start.
        "run": run or {"pid": os.getpid(), "process_started_at": _PROCESS_STARTED},
    }
    if ordered:
        entry["order_sha256"] = order_hash
    if source is not None:
        entry["source"] = _access_source(source, analysis_root, root_binding=binding)
    with _REGISTER_LOCK, _pinned_outputs_transaction(
        binding, "access.json", error=AccessRecordError
    ) as tx:
        path = tx.display_path
        document: dict[str, Any] = {"schema": ACCESS_SCHEMA, "namespace": ns, "records": []}
        existing_text = tx.read_text()
        if existing_text is not None:
            try:
                document = _load_json_strict_keys(existing_text)
            except ValueError as exc:
                raise AccessRecordError(f"record_ids: {path} is not valid JSON: {exc}") from exc
            _check_access_document(path, document, ns)
        records = [r for r in document["records"] if r.get("name") != name]
        records.append(entry)
        records.sort(key=lambda r: r.get("name", ""))
        existing_disjoint = document.get("disjoint")
        document = {"schema": ACCESS_SCHEMA, "namespace": ns, "records": records}
        if existing_disjoint:
            document["disjoint"] = existing_disjoint
        tx.write_text_atomic(json.dumps(document, indent=2, allow_nan=False) + "\n")
    return entry


def _validate_disjoint(left_name: Any, right_name: Any, axis: Any) -> None:
    if not isinstance(left_name, str) or not left_name:
        raise AccessRecordError("record_disjoint: left_name must be a non-empty string")
    if not isinstance(right_name, str) or not right_name:
        raise AccessRecordError("record_disjoint: right_name must be a non-empty string")
    if left_name == right_name:
        raise AccessRecordError(
            f"record_disjoint: left_name and right_name must be distinct (got {left_name!r})"
        )
    if not isinstance(axis, str) or axis not in _ACCESS_AXES:
        raise AccessRecordError(f"record_disjoint: axis must be one of {sorted(_ACCESS_AXES)}")


def _disjoint_pair_key(entry: dict[str, Any]) -> tuple[str, str, str]:
    left = str(entry.get("left", ""))
    right = str(entry.get("right", ""))
    lo, hi = (left, right) if left <= right else (right, left)
    return (str(entry.get("axis", "")), lo, hi)


def record_disjoint(
    left_name: str,
    left_ids: Any,
    right_name: str,
    right_ids: Any,
    *,
    axis: str,
    namespace: str | None = None,
) -> dict[str, Any]:
    """Record a privacy-preserving pairwise overlap attestation in ``access.json``.

    Computes NFC-normalized ID set fingerprints and the exact intersection size
    (``overlap_count``) in-process, writing only counts and SHA-256 digests
    under the ``"disjoint"`` list of ``analysis/<ns>/outputs/access.json``.
    Raw IDs are never written to disk.

    Re-recording the same unordered ``(axis, {left_name, right_name})`` pair
    replaces the prior attestation.
    """
    _validate_disjoint(left_name, right_name, axis)
    caller = _caller_frame()
    caller_snapshot = _capture_caller_snapshot(caller.filename)
    ns = namespace or _infer_namespace(
        os.fspath(caller_snapshot[2]) if caller_snapshot[2] is not None else caller.filename
    )
    if ns is None:
        raise AccessRecordError(
            f"record_disjoint({left_name!r}, {right_name!r}): "
            "could not infer the analysis namespace; pass namespace="
        )
    analysis_root = _find_analysis_root(caller.filename, ns)
    if analysis_root is None:
        raise AccessRecordError(
            f"record_disjoint({left_name!r}, {right_name!r}): could not locate analysis/{ns}/"
        )
    root_binding = _build_root_binding(
        analysis_root,
        call_site_filename=caller.filename,
        caller_snapshot=caller_snapshot,
        require_analysis_ancestor=(namespace is None),
        error=AccessRecordError,
    )
    return _record_disjoint_at(
        left_name,
        left_ids,
        right_name,
        right_ids,
        axis=axis,
        ns=ns,
        analysis_root=analysis_root,
        computed_at=_relative_call_site(caller, analysis_root, caller_resolved=caller_snapshot[2]),
        root_binding=root_binding,
    )


def _record_disjoint_at(
    left_name: str,
    left_ids: Any,
    right_name: str,
    right_ids: Any,
    *,
    axis: str,
    ns: str,
    analysis_root: Path,
    computed_at: str,
    run: dict[str, Any] | None = None,
    root_binding: _RootBinding | None = None,
) -> dict[str, Any]:
    _validate_disjoint(left_name, right_name, axis)
    binding = root_binding or _build_root_binding(
        analysis_root,
        explicit_analysis_root=analysis_root,
        error=AccessRecordError,
    )
    left_hash, _lc, left_distinct, _lo, left_set = _fingerprint_ids(
        left_ids, caller_label="record_disjoint"
    )
    right_hash, _rc, right_distinct, _ro, right_set = _fingerprint_ids(
        right_ids, caller_label="record_disjoint"
    )
    overlap_count = len(left_set & right_set)
    entry: dict[str, Any] = {
        "left": left_name,
        "right": right_name,
        "axis": axis,
        "left_distinct": left_distinct,
        "right_distinct": right_distinct,
        "left_id_set_sha256": left_hash,
        "right_id_set_sha256": right_hash,
        "overlap_count": overlap_count,
        "computed_at": computed_at,
        "run": run or {"pid": os.getpid(), "process_started_at": _PROCESS_STARTED},
    }
    target_pair = _disjoint_pair_key(entry)
    with _REGISTER_LOCK, _pinned_outputs_transaction(
        binding, "access.json", error=AccessRecordError
    ) as tx:
        path = tx.display_path
        document: dict[str, Any] = {"schema": ACCESS_SCHEMA, "namespace": ns, "records": []}
        existing_text = tx.read_text()
        if existing_text is not None:
            try:
                document = _load_json_strict_keys(existing_text)
            except ValueError as exc:
                raise AccessRecordError(
                    f"record_disjoint: {path} is not valid JSON: {exc}"
                ) from exc
            _check_access_document(path, document, ns, caller_label="record_disjoint")
        records = list(document["records"])
        disjoint = [
            d for d in document.get("disjoint", [])
            if _disjoint_pair_key(d) != target_pair
        ]
        disjoint.append(entry)
        disjoint.sort(key=_disjoint_pair_key)
        document = {
            "schema": ACCESS_SCHEMA,
            "namespace": ns,
            "records": records,
            "disjoint": disjoint,
        }
        tx.write_text_atomic(json.dumps(document, indent=2, allow_nan=False) + "\n")
    return entry


def _access_source(
    source: Any,
    analysis_root: Path,
    *,
    root_binding: _RootBinding | None = None,
) -> dict[str, Any]:
    """The file reference and digest only: a locator is free text and could
    carry an id, which an access record must never hold. A source from
    ``read_source``/``snapshot_source`` keeps the digest taken when it was
    read, and is refused if the file at that absolute path has changed since,
    exactly as ``register_value`` refuses it."""
    if isinstance(source, dict):
        unknown = set(source) - {"path", "locator", "sha256", "role"}
        if unknown:
            raise AccessRecordError(f"record_ids: unknown source keys {sorted(unknown)}")
        if "role" in source and (
            not isinstance(source["role"], str) or source["role"] not in _SOURCE_ROLES
        ):
            raise AccessRecordError(
                f"record_ids: source role must be one of {sorted(_SOURCE_ROLES)} "
                f"(got {source['role']!r})"
            )
        spec: dict[str, Any] = {"path": source.get("path"), "locator": "file"}
        if "sha256" in source:
            if not isinstance(source["sha256"], str) or not source["sha256"]:
                raise AccessRecordError("record_ids: a source's sha256 must be a digest string")
            spec["sha256"] = source["sha256"]
    else:
        spec = {"path": source, "locator": "file"}
    try:
        hashed = _source_entry(spec, analysis_root, root_binding=root_binding)
    except AccessRecordError:
        raise
    except ValueRegistrationError as exc:
        raise AccessRecordError(str(exc).replace("register_value:", "record_ids:", 1)) from exc
    return {k: hashed[k] for k in ("path", "root", "sha256", "size_bytes", "hashed_at")}


def _check_access_document(
    path: Path,
    document: Any,
    ns: str,
    *,
    caller_label: str = "record_ids",
) -> None:
    """Refuse to update an access.json Mycelium did not write: no format
    marker, keys the format does not define, or records it cannot hold."""
    if not isinstance(document, dict):
        raise AccessRecordError(f"{caller_label}: {path} root must be a JSON object")
    if document.get("schema") != ACCESS_SCHEMA:
        raise AccessRecordError(
            f"{caller_label}: {path} has no {ACCESS_SCHEMA!r} schema marker, so Mycelium did "
            "not write it; refusing to overwrite it. Move it aside or record under "
            "another analysis.")
    unknown = set(document) - _ACCESS_DOC_KEYS
    if unknown:
        raise AccessRecordError(
            f"{caller_label}: {path} has keys this format does not define {sorted(unknown)}; "
            "refusing to overwrite it")
    records = document.get("records")
    if not isinstance(records, list) or not all(
            isinstance(r, dict) and isinstance(r.get("name"), str) for r in records):
        raise AccessRecordError(
            f"{caller_label}: {path} must hold a 'records' list of named records"
        )
    if "disjoint" in document:
        disjoint = document.get("disjoint")
        if not isinstance(disjoint, list) or not all(
            isinstance(d, dict)
            and isinstance(d.get("left"), str)
            and isinstance(d.get("right"), str)
            and isinstance(d.get("axis"), str)
            for d in disjoint
        ):
            raise AccessRecordError(
                f"{caller_label}: {path} must hold a 'disjoint' list of named pair attestations"
            )
    if document.get("namespace") != ns:
        raise AccessRecordError(f"{caller_label}: {path} belongs to another namespace")


def _split_id_lines(raw_text: str) -> list[str]:
    ids = raw_text.split("\n")
    if ids and ids[-1] == "":
        ids.pop()  # the final newline ends the last id; every other line is an id
    return ids


def _read_ids_file(ids_file: str) -> list[str]:
    with open(ids_file, encoding="utf-8") as handle:
        return _split_id_lines(handle.read())


def _unpack_framed_stdin_bytes(raw_bytes: bytes, *, caller_label: str) -> list[str]:
    """Decode ``<byte_len>\\n<exact body bytes ending in \\n>`` and return body lines.

    Never echoes stream contents in error messages so raw IDs cannot leak to stderr.
    """
    nl = raw_bytes.find(b"\n")
    if nl < 0:
        raise AccessRecordError(f"{caller_label}: truncated --ids-stdin stream (missing header)")
    hdr_bytes = raw_bytes[:nl]
    if not hdr_bytes or not all(48 <= b <= 57 for b in hdr_bytes):
        raise AccessRecordError(f"{caller_label}: invalid --ids-stdin byte-length header")
    expected_len = int(hdr_bytes.decode("ascii"))
    body_bytes = raw_bytes[nl + 1 :]
    if len(body_bytes) != expected_len:
        raise AccessRecordError(
            f"{caller_label}: incomplete --ids-stdin stream "
            f"(expected {expected_len} payload bytes, got {len(body_bytes)})"
        )
    if expected_len == 0 or not body_bytes.endswith(b"\n"):
        raise AccessRecordError(f"{caller_label}: malformed --ids-stdin frame terminator")
    try:
        body_text = body_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AccessRecordError(f"{caller_label}: --ids-stdin is not valid UTF-8: {exc}") from exc
    return _split_id_lines(body_text)


def _parse_framed_ids_stream(raw_bytes: bytes) -> list[str]:
    """Parse ``<byte_len>\\n<n_ids>\\n<id_1>\\n...<id_n>\\n`` from stdin without temp files."""
    lines = _unpack_framed_stdin_bytes(raw_bytes, caller_label="record_ids")
    if not lines or not (lines[0].isascii() and lines[0].isdigit()):
        raise AccessRecordError("record_ids: invalid --ids-stdin item count header")
    n_ids = int(lines[0])
    if len(lines) != 1 + n_ids:
        raise AccessRecordError(
            f"record_ids: --ids-stdin item count mismatch (expected {n_ids}, got {len(lines) - 1})"
        )
    return lines[1:]


def _parse_framed_disjoint_stream(raw_bytes: bytes) -> tuple[list[str], list[str]]:
    """Parse ``<byte_len>\\n<n_left>\\n<left...>\\n<n_right>\\n<right...>\\n`` from stdin."""
    lines = _unpack_framed_stdin_bytes(raw_bytes, caller_label="record_disjoint")
    if not lines or not (lines[0].isascii() and lines[0].isdigit()):
        raise AccessRecordError("record_disjoint: invalid --ids-stdin left count header")
    n_left = int(lines[0])
    if len(lines) < 1 + n_left + 1:
        raise AccessRecordError("record_disjoint: truncated --ids-stdin stream (left ids)")
    left_ids = lines[1 : 1 + n_left]
    right_hdr = lines[1 + n_left]
    if not (right_hdr.isascii() and right_hdr.isdigit()):
        raise AccessRecordError("record_disjoint: invalid --ids-stdin right count header")
    n_right = int(right_hdr)
    expected_total = 1 + n_left + 1 + n_right
    if len(lines) != expected_total:
        raise AccessRecordError(
            f"record_disjoint: --ids-stdin line count mismatch "
            f"(expected {expected_total}, got {len(lines)})"
        )
    right_ids = lines[2 + n_left :]
    return left_ids, right_ids


def _main(argv: list[str] | None = None) -> int:
    """Command line, so other languages (the R helper) share this one
    implementation: ``register_value.py record-ids ...`` and
    ``register_value.py record-disjoint ...`` (the two run options go
    together). Ids are read one per line (or streamed on stdin via
    ``--ids-stdin`` so callers never write raw ids to disk)."""
    import argparse

    parser = argparse.ArgumentParser(prog="register_value.py")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record-ids")
    rec.add_argument("--analysis-root", required=True)
    rec.add_argument("--name", required=True)
    rec.add_argument("--axis", required=True)
    rec.add_argument("--role", required=True)
    rec_src = rec.add_mutually_exclusive_group(required=True)
    rec_src.add_argument("--ids-file", default=None)
    rec_src.add_argument("--ids-stdin", action="store_true")
    rec.add_argument("--source", default=None)
    rec.add_argument("--ordered", action="store_true")
    rec.add_argument("--computed-at", default="unknown")
    rec.add_argument("--run-pid", type=int, default=None,
                     help="The calling analysis process (the R session), not this helper.")
    rec.add_argument("--run-started-at", default=None)

    disj = sub.add_parser("record-disjoint")
    disj.add_argument("--analysis-root", required=True)
    disj.add_argument("--left-name", required=True)
    disj.add_argument("--left-ids-file", default=None)
    disj.add_argument("--right-name", required=True)
    disj.add_argument("--right-ids-file", default=None)
    disj.add_argument("--ids-stdin", action="store_true")
    disj.add_argument("--axis", required=True)
    disj.add_argument("--computed-at", default="unknown")
    disj.add_argument("--run-pid", type=int, default=None,
                      help="The calling analysis process (the R session), not this helper.")
    disj.add_argument("--run-started-at", default=None)

    args = parser.parse_args(argv)
    if args.command == "record-disjoint":
        has_files = args.left_ids_file is not None or args.right_ids_file is not None
        if args.ids_stdin and has_files:
            print("register_value: --ids-stdin cannot be combined with --left-ids-file/--right-ids-file",
                  file=sys.stderr)
            return 2
        if not args.ids_stdin and (args.left_ids_file is None or args.right_ids_file is None):
            print("register_value: pass --ids-stdin or both --left-ids-file and --right-ids-file",
                  file=sys.stderr)
            return 2
    if (args.run_pid is None) != (args.run_started_at is None):
        # The run is one process: a pid without its start time (or the
        # reverse) cannot identify it, and a null field breaks the schema.
        print("register_value: --run-pid and --run-started-at must be given together",
              file=sys.stderr)
        return 2
    if args.run_started_at is not None and not args.run_started_at.strip():
        print("register_value: --run-started-at must not be empty", file=sys.stderr)
        return 2
    raw_root = Path(args.analysis_root)
    if ".." in raw_root.parts:
        root = raw_root.resolve()
    elif raw_root.is_absolute():
        root = raw_root
    else:
        root = Path(os.path.join(_logical_cwd(), str(raw_root)))
    phys_root_dir = Path(os.path.realpath(root))
    if phys_root_dir.parent.name != "analysis" or not phys_root_dir.is_dir():
        print("register_value: --analysis-root must be an existing analysis/<name> directory",
              file=sys.stderr)
        return 2
    run_info = (
        {"pid": args.run_pid, "process_started_at": args.run_started_at}
        if args.run_pid is not None
        else None
    )
    caller_label = "record_disjoint" if args.command == "record-disjoint" else "record_ids"
    try:
        # Establish and pin root identity BEFORE opening --ids-file / stdin (which may
        # block on a pipe/FIFO) so a root symlink retarget during ID reading
        # cannot redirect access.json into another checkout.
        pre_ar_st = os.stat(phys_root_dir)
        root_binding = _build_root_binding(
            root, explicit_analysis_root=root, error=AccessRecordError
        )
        bound_ar_st = os.stat(root_binding.phys_root.joinpath(*root_binding.analysis_rel_parts))
        if (bound_ar_st.st_dev, bound_ar_st.st_ino) != (pre_ar_st.st_dev, pre_ar_st.st_ino):
            raise AccessRecordError(
                f"{caller_label}: project root {root} changed during registration"
            )
        if args.command == "record-ids":
            if args.ids_stdin:
                ids = _parse_framed_ids_stream(sys.stdin.buffer.read())
            else:
                ids = _read_ids_file(args.ids_file)
            entry = _record_ids_at(
                args.name,
                ids,
                axis=args.axis,
                role=args.role,
                source=args.source,
                ns=phys_root_dir.name,
                analysis_root=root,
                ordered=args.ordered,
                computed_at=args.computed_at,
                run=run_info,
                root_binding=root_binding,
            )
        else:
            if args.ids_stdin:
                left_ids, right_ids = _parse_framed_disjoint_stream(sys.stdin.buffer.read())
            else:
                left_ids = _read_ids_file(args.left_ids_file)
                right_ids = _read_ids_file(args.right_ids_file)
            entry = _record_disjoint_at(
                args.left_name,
                left_ids,
                args.right_name,
                right_ids,
                axis=args.axis,
                ns=phys_root_dir.name,
                analysis_root=root,
                computed_at=args.computed_at,
                run=run_info,
                root_binding=root_binding,
            )
    except (ValueRegistrationError, OSError) as exc:
        print(f"register_value: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(entry))
    return 0


__all__ = ["register_value", "record_ids", "record_disjoint", "snapshot_source", "read_source",
           "id_set_fingerprint", "ValueRegistrationError", "AccessRecordError"]


if __name__ == "__main__":
    sys.exit(_main())
