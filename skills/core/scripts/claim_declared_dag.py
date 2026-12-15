#!/usr/bin/env python3
"""Read-only declared-step DAG analysis for Mycelium's Claim Ledger.

Builds an in-memory bidirectional graph over committed Snakemake/DVC declared-step
records (``.living/log/declared-steps/<tool>/*.json``) and reads ``.living/workflow.json``
to power four Claim Ledger capabilities:

1. **Backward dependency audit & sync:** walk upstream from each claim's
   ``depends_on.tables`` to detect (and optionally populate via ``sync-declared-deps``)
   missing ``depends_on.scripts``, ``depends_on.data_assets``, ``depends_on.claims``,
   and upstream inputs/workflow files.
2. **Multi-hop graph indexing:** supply canonical output-to-producer lookup and
   directory-output coverage to ``claim_provenance_verifier.py`` so transitive
   staleness across chained DVC/Snakemake steps is verified end-to-end.
3. **Forward blast radius:** walk downstream from any ``data_asset``, raw input,
   script, or ``params.yaml`` (with optional DVC parameter-key filtering) to compute
   every affected declared step, output artifact, and claim (direct, declared-DAG,
   and transitive downstream via ``depends_on.claims``), and automatically propagate
   flagged ``data_assets`` through declared workflows.
4. **Declared-workflow coverage check:** read ``.living/workflow.json`` and flag
   claim tables not produced by any declared step when the repository configured
   ``snakemake`` or ``dvc``.

Pure Python 3.10+ stdlib only (optional YAML parsing for DVC parameter-key
filtering delegates to ``export_declared_steps._yaml_loader`` when installed and
fails safely to file-level blast radius otherwise). Strictly read-only: never
writes caches or mutates repository state.
"""

from __future__ import annotations

import errno
import json
import os
import posixpath
import stat
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import export_declared_steps as eds
import io_observer

_DEFAULT_CANONICAL_SPELLING = io_observer.canonical_spelling

DECLARED_SCHEMA = "mycelium.declared_steps.v1"
WORKFLOW_TOOLS_DECLARED = frozenset({"snakemake", "dvc"})
WORKFLOW_TOOLS_VALID = frozenset({"snakemake", "dvc", "none"})

_DECLARED_NO_PATH = frozenset({"external", "outside-repository", "unresolved", "linked"})
_DECLARED_DIR_STATUSES = frozenset({"directory"})
_IGNORED_PREFIXES = (
    ".living/",
    ".mycelium/",
    ".agents/",
    ".claude/",
    ".codex/",
    ".gemini/",
    ".git/",
    ".snakemake/",
    ".dvc/",
)

_SCRIPT_EXTENSIONS = frozenset({
    ".py",
    ".r",
    ".sh",
    ".bash",
    ".zsh",
    ".jl",
    ".pl",
    ".awk",
    ".smk",
    ".nf",
    ".ipynb",
    ".rmd",
    ".qmd",
})
_WORKFLOW_FILENAMES = frozenset({
    "snakefile",
    "dvc.yaml",
    "nextflow.config",
})

_MAX_WORKFLOW_JSON_BYTES = 64 * 1024
_MAX_DECLARED_RECORD_FILES = 500
_MAX_DECLARED_RECORD_BYTES = 4 * 1024 * 1024
_MAX_DECLARED_TOTAL_BYTES = 32 * 1024 * 1024
_MAX_LOCK_FILE_BYTES = 4 * 1024 * 1024

MAX_WALK_DEPTH = 64
MAX_WALK_NODES = 10_000
MULTI_FILE_INPUT_GROUP_MIN = 3
MULTI_FILE_INPUT_SAMPLE_LIMIT = 3


def _is_symlink_open_error(exc: OSError) -> bool:
    if exc.errno == errno.ELOOP:
        return True
    emlink = getattr(errno, "EMLINK", None)
    if emlink is not None and exc.errno == emlink:
        return True
    return False


def _normalize_repo_rel_posix(raw: Any) -> str | None:
    """Normalize a repo-relative POSIX path, returning None if empty, absolute, or escaping."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "\x00" in s or "\n" in s or "\r" in s or "<v>" in s or "://" in s:
        return None
    norm = s.replace("\\", "/")
    if norm.startswith("/"):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    joined = "/".join(parts)
    try:
        joined.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return joined


def _path_has_symlink_component(
    root: str | Path,
    rel_posix: str,
    *,
    symlink_cache: dict[str, str] | None = None,
) -> bool:
    """Return True if any existing component of ``rel_posix`` under ``root`` is a symlink."""
    base = os.path.abspath(root)
    parts = [p for p in rel_posix.split("/") if p]
    cur = base
    rel_prefix = ""
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        cur = os.path.join(cur, part)
        rel_prefix = part if not rel_prefix else f"{rel_prefix}/{part}"
        kind = symlink_cache.get(rel_prefix) if symlink_cache is not None else None
        if kind is None:
            try:
                st = os.lstat(cur)
            except (FileNotFoundError, NotADirectoryError):
                kind = "missing"
            except (OSError, UnicodeEncodeError):
                kind = "error"
            else:
                if stat.S_ISLNK(st.st_mode):
                    kind = "link"
                elif stat.S_ISDIR(st.st_mode):
                    kind = "dir"
                else:
                    kind = "other"
            if symlink_cache is not None:
                symlink_cache[rel_prefix] = kind
        if kind == "missing":
            return False
        if kind in ("link", "error"):
            return True
        if idx < last_idx and kind != "dir":
            return False
    return False


def _canonical_spelling_through_symlink(root_real: str, rel_posix: str) -> str:
    """Canonicalize component spelling up to and including the first symlink entry using
    pinned directory file descriptors (``O_NOFOLLOW | O_DIRECTORY``), never descending into
    or listing a symlink target directory even under concurrent replacement."""
    import unicodedata

    def _fold(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    parts = [p for p in rel_posix.split("/") if p]
    if not parts:
        return rel_posix
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    base_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0)
    use_dir_fd = os.open in os.supports_dir_fd and os.listdir in os.supports_fd
    root_abs = os.path.abspath(root_real)
    try:
        cur_fd = os.open(root_abs, base_flags)
    except OSError:
        return rel_posix
    out: list[str] = []
    try:
        for idx, part in enumerate(parts):
            try:
                names = os.listdir(cur_fd) if use_dir_fd else os.listdir(os.path.join(root_abs, *out))
            except OSError:
                out.extend(parts[idx:])
                break
            if part in names:
                chosen = part
            else:
                folded = _fold(part)
                matches = [n for n in names if _fold(n) == folded]
                if len(matches) == 1:
                    chosen = matches[0]
                else:
                    out.extend(parts[idx:])
                    break
            out.append(chosen)
            if idx == len(parts) - 1:
                break
            try:
                next_fd = (
                    os.open(chosen, dir_flags, dir_fd=cur_fd)
                    if use_dir_fd
                    else os.open(os.path.join(root_abs, *out), dir_flags)
                )
            except OSError:
                out.extend(parts[idx + 1 :])
                break
            os.close(cur_fd)
            cur_fd = next_fd
            try:
                if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                    out.extend(parts[idx + 1 :])
                    break
            except OSError:
                out.extend(parts[idx + 1 :])
                break
    finally:
        os.close(cur_fd)
    return "/".join(out) if out else rel_posix


def _canonical_spelling_cached(
    root_real: str,
    rel: str,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None],
) -> str | None:
    """Cached equivalent of ``io_observer.canonical_spelling`` listing each directory at most once."""
    if io_observer.canonical_spelling is not _DEFAULT_CANONICAL_SPELLING:
        return io_observer.canonical_spelling(root_real, rel)
    import unicodedata

    def fold(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    parts = rel.split("/")
    current = root_real
    out: list[str] = []
    for index, part in enumerate(parts):
        candidate = os.path.join(current, part)
        if not os.path.lexists(candidate):
            out.extend(parts[index:])
            break
        if current not in dir_cache:
            try:
                names = os.listdir(current)
            except OSError:
                dir_cache[current] = None
            else:
                exact = set(names)
                by_fold: dict[str, list[str]] = defaultdict(list)
                for n in names:
                    by_fold[fold(n)].append(n)
                dir_cache[current] = (exact, dict(by_fold))
        cached = dir_cache[current]
        if cached is None:
            return None
        exact, by_fold = cached
        if part in exact:
            chosen = part
        else:
            matches = by_fold.get(fold(part), ())
            if len(matches) != 1:
                return None
            chosen = matches[0]
        out.append(chosen)
        current = os.path.join(current, chosen)
    return "/".join(out)


def _canonical_repo_rel(
    raw: Any,
    repo_root_real: str | None,
    *,
    allow_linked_lexical: bool = False,
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] | None = None,
    symlink_cache: dict[str, str] | None = None,
) -> str | None:
    """Normalize ``raw`` using the filesystem's canonical spelling when contained & non-linked.

    Never calls ``io_observer.canonical_spelling`` (never lists symlink target directories) when
    any prefix component is a symlink. When ``allow_linked_lexical=True``, canonicalizes spelling
    strictly up to and including the symlink entry itself (without descending into its target) so
    case aliases like ``DATA/RAW/counts.csv`` still match ``data/raw/counts.csv``.
    """
    norm = _normalize_repo_rel_posix(raw)
    if norm is None:
        return None
    if repo_root_real:
        if _path_has_symlink_component(repo_root_real, norm, symlink_cache=symlink_cache):
            if not allow_linked_lexical:
                return None
            spelled_link = _canonical_spelling_through_symlink(repo_root_real, norm)
            return _normalize_repo_rel_posix(spelled_link) or norm
        spelled = (
            _canonical_spelling_cached(repo_root_real, norm, dir_cache)
            if dir_cache is not None
            else io_observer.canonical_spelling(repo_root_real, norm)
        )
        if isinstance(spelled, str) and spelled:
            norm_spelled = _normalize_repo_rel_posix(spelled)
            if norm_spelled is not None:
                return norm_spelled
    return norm


def _is_ignored_path(rel_posix: str) -> bool:
    return any(rel_posix.startswith(prefix) for prefix in _IGNORED_PREFIXES)


def _looks_like_script_or_workflow(rel_posix: str) -> bool:
    base = posixpath.basename(rel_posix).lower()
    if base in _WORKFLOW_FILENAMES:
        return True
    _, ext = posixpath.splitext(base)
    return ext in _SCRIPT_EXTENSIONS


def _open_dir_chain_nofollow(
    base: Path,
    rel_parts: tuple[str, ...],
) -> tuple[int | None, Path | None, str | None]:
    """Open ``base / rel_parts`` without following symlinks in ``rel_parts``."""
    base_abs = Path(os.path.abspath(base))
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    base_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0)
    use_dir_fd = os.open in os.supports_dir_fd

    try:
        cur_fd = os.open(base_abs, base_flags)
    except FileNotFoundError:
        return None, None, "missing"
    except NotADirectoryError:
        return None, None, "irregular"
    except OSError as exc:
        return None, None, f"unreadable:{type(exc).__name__}"

    cur_path = base_abs
    try:
        if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
            os.close(cur_fd)
            return None, None, "irregular"
        for part in rel_parts:
            next_path = cur_path / part
            try:
                next_fd = (
                    os.open(part, dir_flags, dir_fd=cur_fd)
                    if use_dir_fd
                    else os.open(next_path, dir_flags)
                )
            except FileNotFoundError:
                os.close(cur_fd)
                return None, None, "missing"
            except NotADirectoryError:
                try:
                    if stat.S_ISLNK(os.lstat(next_path).st_mode):
                        os.close(cur_fd)
                        return None, None, "linked"
                except OSError:
                    pass
                os.close(cur_fd)
                return None, None, "irregular"
            except OSError as exc:
                os.close(cur_fd)
                if _is_symlink_open_error(exc):
                    return None, None, "linked"
                return None, None, f"unreadable:{type(exc).__name__}"
            os.close(cur_fd)
            cur_fd = next_fd
            cur_path = next_path
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                os.close(cur_fd)
                return None, None, "irregular"
        return cur_fd, cur_path, None
    except BaseException:
        try:
            os.close(cur_fd)
        except OSError:
            pass
        raise


def _read_regular_file_bounded(
    path: Path,
    *,
    max_bytes: int,
    dir_fd: int | None = None,
    entry_name: str | None = None,
) -> tuple[bytes | None, str | None]:
    """Read a contained regular file with ``O_NOFOLLOW | O_NONBLOCK`` and byte cap."""
    use_dir = dir_fd is not None and entry_name is not None and os.open in os.supports_dir_fd
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(entry_name, flags, dir_fd=dir_fd) if use_dir else os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        if _is_symlink_open_error(exc):
            return None, "linked"
        if exc.errno == errno.ENXIO:
            return None, "irregular"
        return None, f"unreadable:{type(exc).__name__}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "irregular"
        if st.st_size > max_bytes:
            return None, "too_large"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "too_large"
            chunks.append(chunk)
        return b"".join(chunks), None
    except OSError as exc:
        return None, f"unreadable:{type(exc).__name__}"
    finally:
        os.close(fd)


def _is_contained_regular_file(rel_posix: str, repo_root: Path) -> bool:
    """Return True iff ``rel_posix`` is an existing contained non-symlink regular file."""
    norm = _normalize_repo_rel_posix(rel_posix)
    if norm is None:
        return False
    parts = tuple(norm.split("/"))
    if len(parts) > 1:
        dir_fd, _dir_path, err = _open_dir_chain_nofollow(repo_root, parts[:-1])
        if err is not None or dir_fd is None:
            return False
    else:
        dir_fd, _dir_path, err = _open_dir_chain_nofollow(repo_root, ())
        if err is not None or dir_fd is None:
            return False
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        use_dir = os.open in os.supports_dir_fd
        try:
            fd = (
                os.open(parts[-1], flags, dir_fd=dir_fd)
                if use_dir
                else os.open(repo_root / norm, flags)
            )
        except OSError:
            return False
        try:
            return stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError:
            return False
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


# ---------------------------------------------------------------------------
# Feature #4: .living/workflow.json config reader
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowConfig:
    """Parsed state of ``.living/workflow.json``."""

    exists: bool
    tool: str | None
    error: str | None = None
    path: str = ".living/workflow.json"

    @property
    def expects_declared_steps(self) -> bool:
        return self.error is None and self.tool in WORKFLOW_TOOLS_DECLARED

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "exists": self.exists,
            "tool": self.tool,
            "expects_declared_steps": self.expects_declared_steps,
            "error": self.error,
        }


def load_workflow_config(repo_root: Path) -> WorkflowConfig:
    """Safely read ``.living/workflow.json`` without following symlinks or blocking."""
    root = Path(os.path.abspath(repo_root))
    d_fd, d_path, d_err = _open_dir_chain_nofollow(root, (".living",))
    if d_err == "missing":
        return WorkflowConfig(exists=False, tool=None, error=None)
    if d_err is not None or d_fd is None or d_path is None:
        return WorkflowConfig(exists=True, tool=None, error=f"living_dir_{d_err or 'unreadable'}")
    try:
        raw, err = _read_regular_file_bounded(
            d_path / "workflow.json",
            max_bytes=_MAX_WORKFLOW_JSON_BYTES,
            dir_fd=d_fd,
            entry_name="workflow.json",
        )
    finally:
        os.close(d_fd)

    if err == "missing":
        return WorkflowConfig(exists=False, tool=None, error=None)
    if err is not None or raw is None:
        return WorkflowConfig(exists=True, tool=None, error=err or "unreadable")

    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return WorkflowConfig(exists=True, tool=None, error="invalid_json")

    if not isinstance(doc, dict):
        return WorkflowConfig(exists=True, tool=None, error="invalid_schema")
    wf = doc.get("workflow")
    if not isinstance(wf, dict):
        return WorkflowConfig(exists=True, tool=None, error="invalid_schema")
    tool = wf.get("tool")
    if not isinstance(tool, str) or tool not in WORKFLOW_TOOLS_VALID:
        return WorkflowConfig(exists=True, tool=None, error="invalid_tool")
    return WorkflowConfig(exists=True, tool=tool, error=None)


# ---------------------------------------------------------------------------
# Shared Declared-Step Graph
# ---------------------------------------------------------------------------


def _is_dir_record(rec: dict[str, Any]) -> bool:
    hs = rec.get("hash_status")
    if isinstance(hs, str) and hs in _DECLARED_DIR_STATUSES:
        return True
    th = rec.get("tool_hash")
    if isinstance(th, dict):
        md5 = th.get("md5")
        if isinstance(md5, str) and md5.endswith(".dir"):
            return True
    if isinstance(rec.get("members"), list):
        return True
    return False


@dataclass
class DeclaredStepGraph:
    """Read-only bidirectional index over ``.living/log/declared-steps/**/*.json``."""

    repo_root: Path
    root_real: str
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    producers_by_output: dict[str, list[str]] = field(default_factory=dict)
    dir_producers_by_prefix: dict[str, list[str]] = field(default_factory=dict)
    consumers_by_input: dict[str, list[str]] = field(default_factory=dict)
    dir_consumers_by_prefix: dict[str, list[str]] = field(default_factory=dict)
    param_consumers_by_file: dict[str, list[str]] = field(default_factory=dict)
    steps_by_workflow_file: dict[str, list[str]] = field(default_factory=dict)
    canonical_to_display: dict[str, str] = field(default_factory=dict)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    _dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] = field(
        default_factory=dict, repr=False, compare=False
    )
    _canon_cache: dict[str, str | None] = field(
        default_factory=dict, repr=False, compare=False
    )

    @property
    def has_steps(self) -> bool:
        return bool(self.steps)

    @property
    def has_gaps(self) -> bool:
        return bool(self.gaps)

    def canonical(self, raw_path: Any) -> str | None:
        if not isinstance(raw_path, str):
            return None
        if raw_path in self._canon_cache:
            return self._canon_cache[raw_path]
        res = _canonical_repo_rel(raw_path, self.root_real, dir_cache=self._dir_cache)
        self._canon_cache[raw_path] = res
        if res is not None:
            self._canon_cache[res] = res
        return res

    def producers_for_output(self, raw_path: str) -> list[str]:
        """Return declared step IDs producing ``raw_path`` directly (file or dir) or via a parent dir output."""
        canon = self.canonical(raw_path)
        if canon is None:
            return []
        direct: list[str] = []
        for sid in self.producers_by_output.get(canon, ()):
            if sid not in direct:
                direct.append(sid)
        for sid in self.dir_producers_by_prefix.get(canon, ()):
            if sid not in direct:
                direct.append(sid)
        if direct:
            return sorted(direct)
        # Check whether any declared directory output is a strict ancestor directory of `canon`.
        matched_dirs: list[str] = []
        parts = canon.split("/")
        for depth in range(len(parts) - 1, 0, -1):
            prefix = "/".join(parts[:depth])
            for sid in self.dir_producers_by_prefix.get(prefix, ()):
                if sid not in matched_dirs:
                    matched_dirs.append(sid)
        return sorted(matched_dirs)

    def covers_output(self, raw_path: str) -> bool:
        return bool(self.producers_for_output(raw_path))

    def step_input_paths(self, event_id: str) -> list[tuple[str, dict[str, Any]]]:
        """Return ``[(canon_path, raw_input_rec), ...]`` for valid repo-relative inputs."""
        step = self.steps.get(event_id)
        if not isinstance(step, dict):
            return []
        raw_inputs = step.get("inputs")
        if not isinstance(raw_inputs, list):
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        for rec in raw_inputs:
            if not isinstance(rec, dict):
                continue
            status = rec.get("hash_status")
            if not isinstance(status, str) or status in _DECLARED_NO_PATH:
                continue
            canon = self.canonical(rec.get("path"))
            if canon is not None:
                out.append((canon, rec))
        return out

    def step_output_paths(
        self, event_id: str, *, allow_linked_lexical: bool = False
    ) -> list[tuple[str, dict[str, Any]]]:
        """Return ``[(canon_path, raw_output_rec), ...]`` for valid repo-relative outputs."""
        step = self.steps.get(event_id)
        if not isinstance(step, dict):
            return []
        raw_outputs = step.get("outputs")
        if not isinstance(raw_outputs, list):
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        for rec in raw_outputs:
            if not isinstance(rec, dict):
                continue
            status = rec.get("hash_status")
            if not isinstance(status, str) or status in _DECLARED_NO_PATH:
                continue
            canon = _canonical_repo_rel(
                rec.get("path"), self.root_real, allow_linked_lexical=allow_linked_lexical
            )
            if canon is not None:
                out.append((canon, rec))
        return out


def _dir_members_match_digest(rec: dict[str, Any], norm_dir: str) -> bool:
    """Return True iff ``rec`` is a valid `hash_status=='directory'` DVC record
    whose exported ``members`` list cryptographically matches its `.dir` MD5."""
    if rec.get("hash_status") != "directory" or isinstance(rec.get("recorded"), dict):
        return False
    if "tool_hash_comparable" in rec:
        dir_comp = rec["tool_hash_comparable"]
        if type(dir_comp) is not bool or dir_comp is False:
            return False
    members = rec.get("members")
    if not isinstance(members, list) or len(members) > eds._MAX_DIR_MEMBERS:
        return False
    th = rec.get("tool_hash")
    if not isinstance(th, dict) or len(th) != 1 or not isinstance(th.get("md5"), str):
        return False
    md5_val = th["md5"]
    if not md5_val.endswith(".dir") or not eds._valid_tool_digest("md5", md5_val, allow_dir=True):
        return False
    dir_prefix = norm_dir + "/"
    seen_subs: set[str] = set()
    entries: list[dict[str, str]] = []
    for m in members:
        if not isinstance(m, dict):
            return False
        m_status = m.get("hash_status")
        if (
            not isinstance(m_status, str)
            or m_status in _DECLARED_NO_PATH
            or m_status not in ("matches-run", "changed-since-run", "missing", "directory")
        ):
            return False
        if "tool_hash_comparable" in m:
            m_comp = m["tool_hash_comparable"]
            if type(m_comp) is not bool or m_comp is False:
                return False
        m_path = _normalize_repo_rel_posix(m.get("path"))
        if m_path is None or not m_path.startswith(dir_prefix):
            return False
        sub_rel = m_path[len(dir_prefix):]
        if (
            "\n" in sub_rel
            or "\r" in sub_rel
            or eds._safe_member_relpath(sub_rel) != sub_rel
            or sub_rel in seen_subs
        ):
            return False
        try:
            sub_rel.encode("utf-8")
        except UnicodeEncodeError:
            return False
        m_th = m.get("tool_hash")
        if not isinstance(m_th, dict) or len(m_th) != 1 or not isinstance(m_th.get("md5"), str):
            return False
        m_md5 = m_th["md5"]
        if not eds._valid_tool_digest("md5", m_md5, allow_dir=False):
            return False
        seen_subs.add(sub_rel)
        entries.append({"md5": m_md5.lower(), "relpath": sub_rel})
    return eds._dvc_dir_digest_matches(entries, md5_val[:-4].lower())


def build_declared_step_graph(
    declared_steps_meta: dict[str, dict[str, Any]],
    repo_root: Path,
    *,
    gaps: list[dict[str, Any]] | None = None,
) -> DeclaredStepGraph:
    """Build a ``DeclaredStepGraph`` from already-loaded ``declared_steps_meta``."""
    root = Path(os.path.abspath(repo_root))
    root_real = os.path.realpath(root)

    steps: dict[str, dict[str, Any]] = {}
    producers_by_output: dict[str, list[str]] = defaultdict(list)
    dir_producers_by_prefix: dict[str, list[str]] = defaultdict(list)
    consumers_by_input: dict[str, list[str]] = defaultdict(list)
    dir_consumers_by_prefix: dict[str, list[str]] = defaultdict(list)
    param_consumers_by_file: dict[str, list[str]] = defaultdict(list)
    steps_by_workflow_file: dict[str, list[str]] = defaultdict(list)
    canonical_to_display: dict[str, str] = {}
    graph_gaps: list[dict[str, Any]] = list(gaps or ())
    dir_cache: dict[str, tuple[set[str], dict[str, list[str]]] | None] = {}
    symlink_cache: dict[str, str] = {}
    canon_cache: dict[str, str | None] = {}

    def _canon_build(raw_p: Any, *, allow_linked_lexical: bool = False) -> str | None:
        if not isinstance(raw_p, str):
            return None
        if not allow_linked_lexical and raw_p in canon_cache:
            return canon_cache[raw_p]
        res = _canonical_repo_rel(
            raw_p,
            root_real,
            allow_linked_lexical=allow_linked_lexical,
            dir_cache=dir_cache,
            symlink_cache=symlink_cache,
        )
        if not allow_linked_lexical:
            canon_cache[raw_p] = res
            if res is not None:
                canon_cache[res] = res
        return res

    def _add_unique(mapping: dict[str, list[str]], key: str, value: str) -> None:
        bucket = mapping[key]
        if value not in bucket:
            bucket.append(value)

    for event_id in sorted(declared_steps_meta):
        step = declared_steps_meta[event_id]
        if not isinstance(step, dict):
            continue
        steps[event_id] = step
        if step.get("conflict"):
            graph_gaps.append({
                "kind": "declared_step_conflict",
                "step_id": event_id,
                "message": f"duplicate conflicting declared-step records exist for {event_id}",
            })

        raw_wf = step.get("workflow_file")
        if isinstance(raw_wf, str) and raw_wf:
            norm_wf = _normalize_repo_rel_posix(raw_wf)
            canon_wf = _canon_build(raw_wf)
            if canon_wf is not None:
                canonical_to_display.setdefault(canon_wf, norm_wf or canon_wf)
                _add_unique(steps_by_workflow_file, canon_wf, event_id)

        raw_inputs = step.get("inputs")
        if isinstance(raw_inputs, list):
            for rec in raw_inputs:
                if not isinstance(rec, dict):
                    continue
                status = rec.get("hash_status")
                if not isinstance(status, str) or status in (
                    "external",
                    "outside-repository",
                    "unresolved",
                ):
                    continue
                raw_p = rec.get("path")
                norm_p = _normalize_repo_rel_posix(raw_p)
                # Retain lexical input path even if it later became a symlink on disk (never
                # calling canonical_spelling or listing outside repo) so forward blast-radius and
                # flagged-asset propagation never silently drop downstream claims.
                canon_p = _canon_build(raw_p, allow_linked_lexical=True)
                if canon_p is None:
                    continue
                canonical_to_display.setdefault(canon_p, norm_p or canon_p)
                _add_unique(consumers_by_input, canon_p, event_id)
                if _is_dir_record(rec):
                    _add_unique(dir_consumers_by_prefix, canon_p, event_id)
                if status in ("params-match", "params-changed"):
                    _add_unique(param_consumers_by_file, canon_p, event_id)

        raw_outputs = step.get("outputs")
        if isinstance(raw_outputs, list):
            for rec in raw_outputs:
                if not isinstance(rec, dict):
                    continue
                raw_p = rec.get("path")
                if isinstance(raw_p, str):
                    try:
                        raw_p.encode("utf-8")
                    except UnicodeEncodeError:
                        graph_gaps.append({
                            "kind": "declared_output_path_invalid",
                            "step_id": event_id,
                            "message": f"malformed non-UTF-8 output path in {event_id}",
                        })
                        continue
                status = rec.get("hash_status")
                is_dir_rec = _is_dir_record(rec)
                # Preserve repo-relative directory output edges even when `hash_status`
                # was corrupted to None/external/unresolved so the verifier inspects and
                # rejects malformed directory manifests rather than silently dropping them.
                if (not isinstance(status, str) or status in _DECLARED_NO_PATH) and not is_dir_rec:
                    continue
                norm_p = _normalize_repo_rel_posix(raw_p)
                canon_p = _canon_build(raw_p)
                if canon_p is None:
                    if is_dir_rec and (
                        not isinstance(status, str)
                        or status not in _DECLARED_NO_PATH
                        or isinstance(rec.get("members"), list)
                    ):
                        graph_gaps.append({
                            "kind": "declared_output_path_invalid",
                            "step_id": event_id,
                            "message": f"malformed directory output path in {event_id}",
                        })
                    continue
                canonical_to_display.setdefault(canon_p, norm_p or canon_p)
                if is_dir_rec:
                    if norm_p is not None and _dir_members_match_digest(rec, norm_p):
                        # Cryptographically verified directory membership: register the
                        # directory itself and ONLY its exact verified members (not broad
                        # prefix containment), so stray files inside the directory are never
                        # falsely credited as declared outputs.
                        members = rec["members"]
                        _add_unique(producers_by_output, canon_p, event_id)
                        dir_prefix = canon_p + "/"
                        for member in members:
                            if not isinstance(member, dict):
                                continue
                            m_status = member.get("hash_status")
                            if not isinstance(m_status, str) or m_status in _DECLARED_NO_PATH:
                                continue
                            m_raw_p = member.get("path")
                            m_norm_p = _normalize_repo_rel_posix(m_raw_p)
                            m_canon_p = _canon_build(m_raw_p)
                            if m_canon_p is None or not m_canon_p.startswith(dir_prefix):
                                continue
                            canonical_to_display.setdefault(m_canon_p, m_norm_p or m_canon_p)
                            _add_unique(producers_by_output, m_canon_p, event_id)
                    else:
                        # Unverified, missing, empty-vs-nonempty, or malformed `members`:
                        # keep prefix producer edge so the verifier always inspects and
                        # rejects inconsistent directory manifests rather than dropping edges.
                        _add_unique(dir_producers_by_prefix, canon_p, event_id)
                else:
                    _add_unique(producers_by_output, canon_p, event_id)

    return DeclaredStepGraph(
        repo_root=root,
        root_real=root_real,
        steps=steps,
        producers_by_output={k: sorted(v) for k, v in producers_by_output.items()},
        dir_producers_by_prefix={k: sorted(v) for k, v in dir_producers_by_prefix.items()},
        consumers_by_input={k: sorted(v) for k, v in consumers_by_input.items()},
        dir_consumers_by_prefix={k: sorted(v) for k, v in dir_consumers_by_prefix.items()},
        param_consumers_by_file={k: sorted(v) for k, v in param_consumers_by_file.items()},
        steps_by_workflow_file={k: sorted(v) for k, v in steps_by_workflow_file.items()},
        canonical_to_display=canonical_to_display,
        gaps=graph_gaps,
        _dir_cache=dir_cache,
        _canon_cache=canon_cache,
    )


def load_declared_step_graph(repo_root: Path) -> DeclaredStepGraph:
    """Read ``.living/log/declared-steps/<tool>/*.json`` strictly read-only into a graph."""
    root = Path(os.path.abspath(repo_root))
    raw_steps: dict[str, dict[str, Any]] = {}
    gaps: list[dict[str, Any]] = []

    d_fd, _d_path, d_err = _open_dir_chain_nofollow(root, (".living", "log", "declared-steps"))
    if d_err == "missing":
        return build_declared_step_graph(raw_steps, root, gaps=gaps)
    if d_err is not None or d_fd is None:
        gaps.append({
            "kind": "unsafe_declared_steps_dir" if d_err in ("linked", "irregular") else "unreadable_declared_steps_dir",
            "source": ".living/log/declared-steps",
            "message": f".living/log/declared-steps could not be read safely ({d_err})",
        })
        return build_declared_step_graph(raw_steps, root, gaps=gaps)

    files_seen = 0
    bytes_seen = 0
    try:
        try:
            tool_names = sorted(os.listdir(d_fd))
        except OSError as exc:
            gaps.append({
                "kind": "unreadable_declared_steps_dir",
                "source": ".living/log/declared-steps",
                "message": f"could not list .living/log/declared-steps: {type(exc).__name__}",
            })
            tool_names = []

        for tool_name in tool_names:
            if tool_name.startswith(".") or "\x00" in tool_name:
                continue
            t_fd, t_path, t_err = _open_dir_chain_nofollow(
                root, (".living", "log", "declared-steps", tool_name)
            )
            if t_err == "linked":
                gaps.append({
                    "kind": "unsafe_declared_steps_dir",
                    "source": f".living/log/declared-steps/{tool_name}",
                    "message": f".living/log/declared-steps/{tool_name} is a symlink and was skipped",
                })
                continue
            if t_err is not None or t_fd is None or t_path is None:
                if t_err not in ("missing", "irregular"):
                    gaps.append({
                        "kind": "unreadable_declared_steps_dir",
                        "source": f".living/log/declared-steps/{tool_name}",
                        "message": f".living/log/declared-steps/{tool_name} unreadable ({t_err})",
                    })
                continue
            try:
                try:
                    record_names = sorted(os.listdir(t_fd))
                except OSError as exc:
                    gaps.append({
                        "kind": "unreadable_declared_steps_dir",
                        "source": f".living/log/declared-steps/{tool_name}",
                        "message": f"could not list .living/log/declared-steps/{tool_name}: {type(exc).__name__}",
                    })
                    record_names = []

                for name in record_names:
                    if name.startswith(".") or not name.endswith(".json") or "\x00" in name:
                        continue
                    files_seen += 1
                    if files_seen > _MAX_DECLARED_RECORD_FILES:
                        gaps.append({
                            "kind": "declared_steps_budget_exceeded",
                            "source": ".living/log/declared-steps",
                            "message": f"declared-steps record count exceeded {_MAX_DECLARED_RECORD_FILES}",
                        })
                        return build_declared_step_graph(raw_steps, root, gaps=gaps)

                    rec_rel = f".living/log/declared-steps/{tool_name}/{name}"
                    raw_bytes, r_err = _read_regular_file_bounded(
                        t_path / name,
                        max_bytes=_MAX_DECLARED_RECORD_BYTES,
                        dir_fd=t_fd,
                        entry_name=name,
                    )
                    if r_err is not None or raw_bytes is None:
                        gaps.append({
                            "kind": "unsafe_declared_record" if r_err in ("linked", "irregular") else "unreadable_declared_record",
                            "source": rec_rel,
                            "message": f"{rec_rel} skipped ({r_err})",
                        })
                        continue
                    bytes_seen += len(raw_bytes)
                    if bytes_seen > _MAX_DECLARED_TOTAL_BYTES:
                        gaps.append({
                            "kind": "declared_steps_budget_exceeded",
                            "source": ".living/log/declared-steps",
                            "message": f"declared-steps total bytes exceeded {_MAX_DECLARED_TOTAL_BYTES}",
                        })
                        return build_declared_step_graph(raw_steps, root, gaps=gaps)

                    try:
                        doc = json.loads(raw_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                        gaps.append({
                            "kind": "invalid_declared_record",
                            "source": rec_rel,
                            "message": f"{rec_rel} is not valid JSON ({type(exc).__name__})",
                        })
                        continue

                    if (
                        not isinstance(doc, dict)
                        or not isinstance(doc.get("schema"), str)
                        or doc.get("schema") != DECLARED_SCHEMA
                        or not isinstance(doc.get("tool"), str)
                        or doc.get("tool") not in WORKFLOW_TOOLS_DECLARED
                        or not isinstance(doc.get("steps"), list)
                    ):
                        gaps.append({
                            "kind": "invalid_declared_record",
                            "source": rec_rel,
                            "message": f"{rec_rel} does not match {DECLARED_SCHEMA} schema",
                        })
                        continue

                    for step in doc["steps"]:
                        if not isinstance(step, dict) or not isinstance(step.get("step_id"), str) or not step["step_id"].strip():
                            gaps.append({
                                "kind": "invalid_declared_record",
                                "source": rec_rel,
                                "message": f"{rec_rel} contains a malformed step entry without a valid step_id",
                            })
                            continue
                        ident = f"declared:{step['step_id']}"
                        raw_in = step.get("inputs")
                        raw_out = step.get("outputs")
                        raw_warn = step.get("warnings")
                        step_copy = {
                            "event_id": ident,
                            "step_id": step["step_id"],
                            "tool": step.get("tool") if isinstance(step.get("tool"), str) else None,
                            "step": step.get("step") if isinstance(step.get("step"), str) else None,
                            "workflow_file": (
                                step.get("workflow_file")
                                if isinstance(step.get("workflow_file"), str)
                                else None
                            ),
                            "warnings": [w for w in raw_warn if isinstance(w, str)]
                            if isinstance(raw_warn, list)
                            else [],
                            "inputs": [dict(r) if isinstance(r, dict) else r for r in raw_in]
                            if isinstance(raw_in, list)
                            else None,
                            "outputs": [dict(r) if isinstance(r, dict) else r for r in raw_out]
                            if isinstance(raw_out, list)
                            else None,
                            "source": rec_rel,
                            "conflict": False,
                        }
                        prior = raw_steps.get(ident)
                        if prior is None:
                            raw_steps[ident] = step_copy
                        else:
                            # Compare structural fields ignoring `source` and `conflict`.
                            p_cmp = {k: v for k, v in prior.items() if k not in ("source", "conflict")}
                            c_cmp = {k: v for k, v in step_copy.items() if k not in ("source", "conflict")}
                            if p_cmp != c_cmp:
                                prior["conflict"] = True
            finally:
                os.close(t_fd)
    finally:
        os.close(d_fd)

    return build_declared_step_graph(raw_steps, root, gaps=gaps)


# ---------------------------------------------------------------------------
# Feature #1: Backward walk — auto-audit and auto-populate `depends_on`
# ---------------------------------------------------------------------------


def _walk_upstream_from_tables(
    graph: DeclaredStepGraph,
    seed_tables: list[str],
) -> dict[str, Any]:
    """Cycle-safe multi-hop backward BFS from ``seed_tables`` across declared steps."""
    visited_steps: dict[str, dict[str, Any]] = {}
    discovered_scripts: dict[str, dict[str, Any]] = {}
    discovered_unsafe_scripts: dict[str, dict[str, Any]] = {}
    discovered_inputs: dict[str, dict[str, Any]] = {}
    discovered_intermediates: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[str, int, str, list[str]]] = deque()
    # (step_event_id, hop, trigger_output, artifact_chain)

    seed_canon: set[str] = set()
    for raw_t in seed_tables:
        canon_t = graph.canonical(raw_t)
        if canon_t is None:
            continue
        seed_canon.add(canon_t)
        for sid in graph.producers_for_output(canon_t):
            if sid not in visited_steps:
                visited_steps[sid] = {
                    "event_id": sid,
                    "hop": 1,
                    "via_output": canon_t,
                    "chain": [canon_t],
                }
                queue.append((sid, 1, canon_t, [canon_t]))

    nodes_visited = 0
    truncated = False
    truncation_reasons: list[str] = []
    while queue and nodes_visited < MAX_WALK_NODES:
        sid, hop, via_out, chain = queue.popleft()
        nodes_visited += 1
        step = graph.steps.get(sid)
        if not isinstance(step, dict) or step.get("conflict"):
            continue

        # 1. Record workflow_file as a script/workflow dependency candidate.
        wf = step.get("workflow_file")
        if isinstance(wf, str) and wf:
            norm_wf = _normalize_repo_rel_posix(wf)
            canon_wf = graph.canonical(wf)
            if canon_wf and not _is_ignored_path(canon_wf):
                discovered_scripts.setdefault(
                    canon_wf,
                    {
                        "path": canon_wf,
                        "hop": hop,
                        "step_id": sid,
                        "role": "workflow_file",
                        "chain": list(chain),
                    },
                )
            elif norm_wf and not _is_ignored_path(norm_wf) and _looks_like_script_or_workflow(norm_wf):
                discovered_unsafe_scripts.setdefault(
                    norm_wf,
                    {
                        "path": norm_wf,
                        "hop": hop,
                        "step_id": sid,
                        "role": "workflow_file",
                    },
                )

        # 2. Record any symlinked/linked script inputs as skipped unsafe scripts without entering graph.
        raw_inputs_all = step.get("inputs")
        if isinstance(raw_inputs_all, list):
            for rec in raw_inputs_all:
                if not isinstance(rec, dict):
                    continue
                norm_raw = _normalize_repo_rel_posix(rec.get("path"))
                if not norm_raw or _is_ignored_path(norm_raw):
                    continue
                status_raw = rec.get("hash_status")
                is_linked_status = isinstance(status_raw, str) and status_raw == "linked"
                if (
                    (is_linked_status or graph.canonical(norm_raw) is None)
                    and _looks_like_script_or_workflow(norm_raw)
                ):
                    discovered_unsafe_scripts.setdefault(
                        norm_raw,
                        {
                            "path": norm_raw,
                            "hop": hop,
                            "step_id": sid,
                            "role": "declared_script_input",
                        },
                    )

        # 3. Inspect every contained input of `sid`.
        for canon_in, inp_rec in graph.step_input_paths(sid):
            if _is_ignored_path(canon_in):
                continue
            status = inp_rec.get("hash_status")
            is_param = isinstance(status, str) and status in ("params-match", "params-changed")
            up_producers = graph.producers_for_output(canon_in)

            if up_producers:
                # Intermediate artifact produced by an upstream declared step.
                discovered_intermediates.setdefault(
                    canon_in,
                    {
                        "path": canon_in,
                        "hop": hop,
                        "consumed_by": sid,
                        "produced_by": list(up_producers),
                        "chain": list(chain) + [canon_in],
                    },
                )
                unvisited_up = [up_sid for up_sid in up_producers if up_sid not in visited_steps]
                if unvisited_up:
                    if hop < MAX_WALK_DEPTH:
                        for up_sid in unvisited_up:
                            new_chain = list(chain) + [canon_in]
                            visited_steps[up_sid] = {
                                "event_id": up_sid,
                                "hop": hop + 1,
                                "via_output": canon_in,
                                "chain": new_chain,
                            }
                            queue.append((up_sid, hop + 1, canon_in, new_chain))
                    else:
                        truncated = True
                        reason = f"max_walk_depth ({MAX_WALK_DEPTH}) reached at {canon_in}"
                        if reason not in truncation_reasons:
                            truncation_reasons.append(reason)
            else:
                # Leaf input: classify script-like vs data/param input.
                if not is_param and _looks_like_script_or_workflow(canon_in):
                    discovered_scripts.setdefault(
                        canon_in,
                        {
                            "path": canon_in,
                            "hop": hop,
                            "step_id": sid,
                            "role": "declared_script_input",
                            "chain": list(chain),
                        },
                    )
                else:
                    existing = discovered_inputs.get(canon_in)
                    if existing is None:
                        discovered_inputs[canon_in] = {
                            "path": canon_in,
                            "hop": hop,
                            "step_id": sid,
                            "is_param": is_param,
                            "chain": list(chain),
                            "consumers": {sid: {"step_id": sid, "hop": hop, "chain": list(chain)}},
                        }
                    else:
                        existing["consumers"].setdefault(
                            sid, {"step_id": sid, "hop": hop, "chain": list(chain)}
                        )

            # Even if an intermediate artifact also looks like a script/input (e.g. generated script),
            # we still record it in intermediates and let upstream-claim / asset matching inspect both.

    if queue:
        truncated = True
        truncation_reasons.append(
            f"max_walk_nodes ({MAX_WALK_NODES}) reached with {len(queue)} unvisited upstream step(s)"
        )

    return {
        "steps": visited_steps,
        "scripts": discovered_scripts,
        "unsafe_scripts": discovered_unsafe_scripts,
        "inputs": discovered_inputs,
        "intermediates": discovered_intermediates,
        "seed_tables": seed_canon,
        "truncated": truncated,
        "truncation_reasons": truncation_reasons,
    }


def _claim_ancestors(claim_id: str, cmap: dict[str, Any]) -> set[str]:
    """Return all transitive upstream claim IDs of ``claim_id`` (excluding itself)."""
    seen: set[str] = set()
    stack = list(cmap[claim_id].depends_on_claims)
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in cmap:
            continue
        seen.add(cur)
        stack.extend(cmap[cur].depends_on_claims)
    return seen


def _claim_transitive_coverage_canon(
    claim_id: str,
    ledger: Any,
    root_real: str,
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return ``(covered_code, covered_all, covered_assets, covered_claims)`` canonicalized."""
    cmap = ledger.claim_map()
    visited: set[str] = set()
    stack = [claim_id]
    code_paths: set[str] = set()
    all_paths: set[str] = set()
    asset_ids: set[str] = set()
    while stack:
        cid = stack.pop()
        if cid in visited or cid not in cmap:
            continue
        visited.add(cid)
        cur = cmap[cid]
        for raw in (*cur.scripts, *cur.checks):
            cp = _canonical_repo_rel(raw, root_real)
            if cp:
                code_paths.add(cp)
                all_paths.add(cp)
        for raw in cur.tables:
            cp = _canonical_repo_rel(raw, root_real)
            if cp:
                all_paths.add(cp)
        for raw in getattr(cur, "value_files", ()) or ():
            cp = _canonical_repo_rel(raw, root_real)
            if cp:
                all_paths.add(cp)
        if cur.report:
            cp = _canonical_repo_rel(cur.report, root_real)
            if cp:
                all_paths.add(cp)
        for aid in cur.data_assets:
            asset_ids.add(aid)
            asset = ledger.data_assets.get(aid)
            if asset and asset.path:
                cp = _canonical_repo_rel(asset.path, root_real)
                if cp:
                    all_paths.add(cp)
        stack.extend(cur.depends_on_claims)
    visited.discard(claim_id)
    return code_paths, all_paths, asset_ids, visited


def _would_create_claim_cycle(
    claim_id: str,
    candidate_upstream: str,
    cmap: dict[str, Any],
) -> bool:
    """Return True if adding ``claim_id -> candidate_upstream`` introduces a cycle."""
    if claim_id == candidate_upstream:
        return True
    # Adding claim_id -> candidate_upstream creates a cycle iff claim_id is already
    # an ancestor of candidate_upstream.
    return claim_id in _claim_ancestors(candidate_upstream, cmap)


def audit_declared_dependencies(
    ledger: Any,
    repo_root: Path,
    order: list[str],
    *,
    graph: DeclaredStepGraph | None = None,
    workflow_cfg: WorkflowConfig | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Audit claim ``depends_on`` edges against ``.living/log/declared-steps/`` and ``workflow.json``.

    Returns ``(dependency_warnings, lineage_warnings)``. Strictly read-only.
    """
    root = Path(os.path.abspath(repo_root))
    wf_cfg = workflow_cfg if workflow_cfg is not None else load_workflow_config(root)
    g = graph if graph is not None else load_declared_step_graph(root)

    dep_warnings: list[dict[str, Any]] = []
    lineage_warnings: list[dict[str, Any]] = []

    if wf_cfg.error is not None:
        lineage_warnings.append({
            "manifest": wf_cfg.path,
            "kind": "workflow_config_invalid",
            "error": wf_cfg.error,
            "message": f"{wf_cfg.path} is invalid or unsafe ({wf_cfg.error}); declared-workflow coverage could not be checked",
        })

    for gap in g.gaps:
        lineage_warnings.append({
            "manifest": gap.get("source") or ".living/log/declared-steps",
            "kind": gap.get("kind") or "declared_steps_gap",
            "message": gap.get("message") or "declared-steps record gap",
        })

    if not g.has_steps and not wf_cfg.expects_declared_steps:
        return dep_warnings, lineage_warnings

    cmap = ledger.claim_map()
    root_real = g.root_real

    # Map canonical asset path -> sorted list of data_asset IDs.
    assets_by_path: dict[str, list[str]] = defaultdict(list)
    for aid, asset in sorted(ledger.data_assets.items()):
        if asset.path:
            cp = _canonical_repo_rel(asset.path, root_real)
            if cp and aid not in assets_by_path[cp]:
                assets_by_path[cp].append(aid)

    # Map canonical table path -> sorted list of claims declaring that table.
    claims_by_table: dict[str, list[str]] = defaultdict(list)
    for cid in order:
        for raw_t in cmap[cid].tables:
            cp = _canonical_repo_rel(raw_t, root_real)
            if cp and cid not in claims_by_table[cp]:
                claims_by_table[cp].append(cid)

    seen_keys: set[tuple[str, str, str]] = set()

    def _emit(
        cid: str,
        kind: str,
        target: str,
        payload: dict[str, Any],
        *,
        dedup_key: str | None = None,
    ) -> None:
        key = (cid, kind, dedup_key if dedup_key is not None else target)
        if key in seen_keys:
            return
        seen_keys.add(key)
        dep_warnings.append({"claim_id": cid, "kind": kind, "target": target, **payload})

    for cid in order:
        claim = cmap[cid]
        if not claim.tables:
            continue

        # Feature #4: Flag claim tables missing from declared workflow when configured.
        if wf_cfg.expects_declared_steps and not g.has_gaps:
            for raw_t in claim.tables:
                canon_t = g.canonical(raw_t)
                if canon_t is None:
                    continue
                if not g.covers_output(canon_t):
                    _emit(
                        cid,
                        "table_not_in_declared_workflow",
                        canon_t,
                        {
                            "evidence": "workflow_config",
                            "workflow_tool": wf_cfg.tool,
                            "source": wf_cfg.path,
                            "message": (
                                f"table {canon_t} is not produced by any declared {wf_cfg.tool} step "
                                f"({wf_cfg.path} declares workflow tool {wf_cfg.tool!r})"
                            ),
                        },
                    )

        if not g.has_steps:
            continue

        covered_code, covered_all, covered_assets, covered_claims = _claim_transitive_coverage_canon(
            cid, ledger, root_real
        )
        walk = _walk_upstream_from_tables(g, list(claim.tables))
        if walk.get("truncated"):
            lineage_warnings.append({
                "manifest": ".living/log/declared-steps",
                "kind": "declared_walk_truncated",
                "claim_id": cid,
                "reasons": list(walk.get("truncation_reasons") or ()),
                "message": (
                    f"backward declared-workflow audit for {cid} was truncated "
                    f"({'; '.join(walk.get('truncation_reasons') or ())}); discovered upstream edges may be incomplete"
                ),
            })

        # 1a. Undeclared upstream scripts / workflow files.
        for script_path, info in sorted(walk["scripts"].items()):
            if script_path in covered_code:
                continue
            if not _is_contained_regular_file(script_path, root):
                continue
            _emit(
                cid,
                "declared_undeclared_script",
                script_path,
                {
                    "evidence": "declared",
                    "source": info["step_id"],
                    "hop": info["hop"],
                    "role": info["role"],
                    "chain": info["chain"],
                    "message": (
                        f"declared workflow step {info['step_id']} (hop {info['hop']}) depends on "
                        f"{script_path}, which is not in {cid} depends_on.scripts"
                    ),
                },
            )

        # 1b. Undeclared upstream claims (intermediate artifacts claimed by another claim).
        # Prune any candidate already transitively covered by another candidate in `claims.json`.
        audit_claim_cands: dict[str, tuple[str, dict[str, Any]]] = {}
        for inter_path, info in sorted(walk["intermediates"].items()):
            for up_cid in claims_by_table.get(inter_path, ()):
                if up_cid == cid or up_cid in covered_claims:
                    continue
                if _would_create_claim_cycle(cid, up_cid, cmap):
                    continue
                audit_claim_cands.setdefault(up_cid, (inter_path, info))
        audit_cand_set = set(audit_claim_cands)
        audit_redundant: set[str] = set()
        for other_cid in audit_cand_set:
            audit_redundant |= (_claim_ancestors(other_cid, cmap) & audit_cand_set)
        for up_cid in sorted(audit_cand_set - audit_redundant):
            inter_path, info = audit_claim_cands[up_cid]
            _emit(
                cid,
                "declared_undeclared_upstream_claim",
                up_cid,
                {
                    "evidence": "declared",
                    "source": inter_path,
                    "hop": info["hop"],
                    "chain": info["chain"],
                    "message": (
                        f"declared workflow traces {cid} back through intermediate artifact "
                        f"{inter_path} (table of claim {up_cid}), which is not in {cid} depends_on.claims"
                    ),
                },
            )

        # 1c. Registered data_assets & other leaf inputs discovered upstream.
        all_upstream_paths = dict(walk["inputs"])
        for inter_path, info in walk["intermediates"].items():
            all_upstream_paths.setdefault(
                inter_path,
                {
                    "path": inter_path,
                    "hop": info["hop"],
                    "step_id": info["consumed_by"],
                    "is_param": False,
                    "chain": info["chain"],
                },
            )

        pending_leaf_inputs: list[tuple[str, dict[str, Any]]] = []
        for in_path, info in sorted(all_upstream_paths.items()):
            matched_assets = assets_by_path.get(in_path, [])
            if matched_assets:
                for aid in matched_assets:
                    if aid in covered_assets:
                        continue
                    _emit(
                        cid,
                        "declared_undeclared_data_asset",
                        aid,
                        {
                            "evidence": "declared",
                            "source": info["step_id"],
                            "path": in_path,
                            "hop": info["hop"],
                            "chain": info["chain"],
                            "message": (
                                f"declared workflow step {info['step_id']} (hop {info['hop']}) reads "
                                f"{in_path} (registered data_asset {aid!r}), which is not in {cid} depends_on.data_assets"
                            ),
                        },
                    )
                continue

            # Only emit generic `declared_undeclared_input` for leaf inputs (not intermediates
            # already covered by an upstream claim or declared path).
            if in_path not in walk["inputs"]:
                continue
            if in_path in covered_all:
                continue
            if not _is_contained_regular_file(in_path, root):
                continue
            if info.get("is_param"):
                _emit(
                    cid,
                    "declared_undeclared_param",
                    in_path,
                    {
                        "evidence": "declared",
                        "source": info["step_id"],
                        "hop": info["hop"],
                        "chain": info["chain"],
                        "message": (
                            f"declared workflow step {info['step_id']} (hop {info['hop']}) reads "
                            f"parameter file {in_path}, which is not declared in {cid} depends_on"
                        ),
                    },
                )
            else:
                pending_leaf_inputs.append((in_path, info))

        # Collapse multi-file raw dataset directories (>=3 sibling leaf inputs under one
        # non-root directory for the same declared step) into one bounded summary warning.
        # Retain every consuming step per path so shared files count toward each consumer.
        grouped_leaf: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for in_path, info in pending_leaf_inputs:
            parent_dir = posixpath.dirname(in_path)
            consumers = info.get("consumers") or {info["step_id"]: info}
            for c_step_id, c_info in sorted(consumers.items()):
                grouped_leaf[(c_step_id, parent_dir)].append((in_path, c_info))

        covered_by_group: set[str] = set()
        deferred_individual: list[tuple[str, dict[str, Any]]] = []
        for (step_id, parent_dir), items in sorted(grouped_leaf.items()):
            items_sorted = sorted(items, key=lambda pair: pair[0])
            if parent_dir and len(items_sorted) >= MULTI_FILE_INPUT_GROUP_MIN:
                min_hop = min(info["hop"] for _, info in items_sorted)
                first_chain = items_sorted[0][1]["chain"]
                sample_paths = [p for p, _ in items_sorted[:MULTI_FILE_INPUT_SAMPLE_LIMIT]]
                sample_names = [posixpath.basename(p) for p in sample_paths]
                ellipsis = ", ..." if len(items_sorted) > MULTI_FILE_INPUT_SAMPLE_LIMIT else ""
                covered_by_group.update(p for p, _ in items_sorted)
                _emit(
                    cid,
                    "declared_undeclared_input",
                    f"{parent_dir}/",
                    {
                        "evidence": "declared",
                        "source": step_id,
                        "hop": min_hop,
                        "chain": first_chain,
                        "grouped": True,
                        "directory": parent_dir,
                        "count": len(items_sorted),
                        "sample_paths": sample_paths,
                        "message": (
                            f"declared workflow step {step_id} (hop {min_hop}) reads "
                            f"{len(items_sorted)} input files under {parent_dir}/ "
                            f"(e.g., {', '.join(sample_names)}{ellipsis}), "
                            f"which are not declared in {cid} depends_on"
                        ),
                    },
                    dedup_key=f"{step_id}\x00{parent_dir}/",
                )
            else:
                deferred_individual.extend(items_sorted)

        for in_path, info in sorted(deferred_individual, key=lambda pair: (pair[0], pair[1]["step_id"])):
            if in_path in covered_by_group:
                continue
            _emit(
                cid,
                "declared_undeclared_input",
                in_path,
                {
                    "evidence": "declared",
                    "source": info["step_id"],
                    "hop": info["hop"],
                    "chain": info["chain"],
                    "message": (
                        f"declared workflow step {info['step_id']} (hop {info['hop']}) reads "
                        f"input {in_path}, which is not declared in {cid} depends_on"
                    ),
                },
            )

    return dep_warnings, lineage_warnings


def sync_declared_dependencies(
    ledger: Any,
    repo_root: Path,
    order: list[str],
    *,
    claim_ids: list[str] | None = None,
    include_scripts: bool = True,
    include_assets: bool = True,
    include_claims: bool = True,
    graph: DeclaredStepGraph | None = None,
) -> dict[str, Any]:
    """Populate missing ``depends_on`` edges on ``ledger`` from ``.living/log/declared-steps/``.

    Mutates ``ledger`` in-memory (call inside ``mutate_ledger(..., write=...)`` so dry-run
    never writes to disk and ``--write`` persists atomically under lock). Preserves all
    existing manual edges, never introduces cycles, and is idempotent on repeated runs.
    """
    root = Path(os.path.abspath(repo_root))
    g = graph if graph is not None else load_declared_step_graph(root)
    cmap = ledger.claim_map()
    root_real = g.root_real

    if claim_ids is not None:
        for cid in claim_ids:
            if cid not in cmap:
                raise ValueError(f"Unknown claim id {cid!r}")
        selected_set = set(claim_ids)
        selected_order = [cid for cid in order if cid in selected_set]
    else:
        selected_order = list(order)

    assets_by_path: dict[str, list[str]] = defaultdict(list)
    for aid, asset in sorted(ledger.data_assets.items()):
        if asset.path:
            cp = _canonical_repo_rel(asset.path, root_real)
            if cp and aid not in assets_by_path[cp]:
                assets_by_path[cp].append(aid)

    claims_by_table: dict[str, list[str]] = defaultdict(list)
    for cid in order:
        for raw_t in cmap[cid].tables:
            cp = _canonical_repo_rel(raw_t, root_real)
            if cp and cid not in claims_by_table[cp]:
                claims_by_table[cp].append(cid)

    changes_by_claim: dict[str, dict[str, list[str]]] = {}
    skipped: list[dict[str, Any]] = []

    if not g.has_steps:
        return {
            "has_declared_steps": False,
            "selected_claims": selected_order,
            "updated_claims": [],
            "changes": {},
            "skipped": skipped,
            "gaps": list(g.gaps),
            "truncated": False,
            "total_edges_added": 0,
        }

    # Walk each selected claim in advance so we can process upstream claims first.
    walks_by_claim: dict[str, dict[str, Any]] = {
        cid: _walk_upstream_from_tables(g, list(cmap[cid].tables))
        for cid in selected_order
        if cmap[cid].tables
    }

    # Order selected claims so any claim producing an intermediate table for another
    # selected claim is synced BEFORE its consumer (avoiding duplicating upstream scripts/assets!).
    inferred_deps: dict[str, set[str]] = {cid: set() for cid in selected_order}
    for cid, walk in walks_by_claim.items():
        for inter_path in walk["intermediates"]:
            for up_cid in claims_by_table.get(inter_path, ()):
                if up_cid != cid and up_cid in inferred_deps:
                    inferred_deps[cid].add(up_cid)

    ordered_for_sync: list[str] = []
    remaining = list(selected_order)
    done: set[str] = set()
    while remaining:
        progressed = False
        next_rem: list[str] = []
        for cid in remaining:
            if inferred_deps[cid] <= done:
                ordered_for_sync.append(cid)
                done.add(cid)
                progressed = True
            else:
                next_rem.append(cid)
        if not progressed:
            # Break any cycle in inferred_deps deterministically using existing topo order.
            ordered_for_sync.extend(next_rem)
            break
        remaining = next_rem

    total_added = 0
    for cid in ordered_for_sync:
        walk = walks_by_claim.get(cid)
        if not walk:
            continue
        claim = cmap[cid]
        added_claims: list[str] = []
        added_scripts: list[str] = []
        added_assets: list[str] = []

        # Step 1: Add upstream claim edges first so transitive coverage reflects them!
        if include_claims:
            _, _, _, covered_claims = _claim_transitive_coverage_canon(cid, ledger, root_real)
            cand_claims: list[str] = []
            for inter_path in sorted(walk["intermediates"]):
                for up_cid in claims_by_table.get(inter_path, ()):
                    if up_cid == cid or up_cid in covered_claims or up_cid in cand_claims:
                        continue
                    if _would_create_claim_cycle(cid, up_cid, cmap):
                        skipped.append({
                            "claim_id": cid,
                            "kind": "claim_cycle",
                            "target": up_cid,
                            "message": f"skipped adding depends_on.claims += {up_cid!r} on {cid} (would create cycle)",
                        })
                        continue
                    cand_claims.append(up_cid)
            # Drop candidates already covered transitively by another selected candidate
            # (preserves minimal no-redundant-edges contract when syncing linear chains).
            cand_set = set(cand_claims)
            redundant_cands: set[str] = set()
            for other_cid in cand_set:
                redundant_cands |= (_claim_ancestors(other_cid, cmap) & cand_set)
            for up_cid in sorted(cand_set - redundant_cands):
                if up_cid not in claim.depends_on_claims and not _would_create_claim_cycle(cid, up_cid, cmap):
                    claim.depends_on_claims.append(up_cid)
                    added_claims.append(up_cid)

        # Recompute transitive coverage AFTER upstream claims are added!
        covered_code, _, covered_assets, _ = _claim_transitive_coverage_canon(cid, ledger, root_real)

        # Step 2: Add upstream scripts & workflow files not covered by this claim or its ancestors.
        if include_scripts:
            existing_scripts_canon = {
                _canonical_repo_rel(s, root_real) for s in claim.scripts if _canonical_repo_rel(s, root_real)
            }
            for script_path in sorted(walk["scripts"]):
                if script_path in covered_code or script_path in existing_scripts_canon:
                    continue
                if not _is_contained_regular_file(script_path, root):
                    skipped.append({
                        "claim_id": cid,
                        "kind": "missing_or_unsafe_script",
                        "target": script_path,
                        "message": f"skipped {script_path} on {cid} (not an existing contained regular file)",
                    })
                    continue
                claim.scripts.append(script_path)
                existing_scripts_canon.add(script_path)
                added_scripts.append(script_path)
            for unsafe_script in sorted(walk.get("unsafe_scripts") or ()):
                skipped.append({
                    "claim_id": cid,
                    "kind": "missing_or_unsafe_script",
                    "target": unsafe_script,
                    "message": f"skipped {unsafe_script} on {cid} (symlinked or unsafe path)",
                })

        # Step 3: Add registered data_assets whose paths appear upstream.
        if include_assets:
            candidate_paths = set(walk["inputs"]) | set(walk["intermediates"])
            cand_assets: list[str] = []
            for p in sorted(candidate_paths):
                for aid in assets_by_path.get(p, ()):
                    if aid not in covered_assets and aid not in claim.data_assets and aid not in cand_assets:
                        cand_assets.append(aid)
            for aid in sorted(cand_assets):
                claim.data_assets.append(aid)
                added_assets.append(aid)

        if added_claims or added_scripts or added_assets:
            changes_by_claim[cid] = {
                "claims": added_claims,
                "scripts": added_scripts,
                "data_assets": added_assets,
            }
            total_added += len(added_claims) + len(added_scripts) + len(added_assets)

    sync_gaps = list(g.gaps)
    any_truncated = False
    for cid in ordered_for_sync:
        walk = walks_by_claim.get(cid)
        if walk and walk.get("truncated"):
            any_truncated = True
            sync_gaps.append({
                "kind": "declared_walk_truncated",
                "claim_id": cid,
                "source": ".living/log/declared-steps",
                "reasons": list(walk.get("truncation_reasons") or ()),
                "message": (
                    f"backward declared-workflow walk for {cid} was truncated "
                    f"({'; '.join(walk.get('truncation_reasons') or ())}); discovered edges may be incomplete"
                ),
            })

    return {
        "has_declared_steps": True,
        "selected_claims": selected_order,
        "updated_claims": [cid for cid in selected_order if cid in changes_by_claim],
        "changes": {cid: changes_by_claim[cid] for cid in selected_order if cid in changes_by_claim},
        "skipped": skipped,
        "gaps": sync_gaps,
        "truncated": any_truncated,
        "total_edges_added": total_added,
    }


# ---------------------------------------------------------------------------
# Feature #3: Forward walk — automatic data_assets / params.yaml blast radius
# ---------------------------------------------------------------------------


def _param_key_matches(tracked_key: str, query_key: str) -> bool:
    """Return True if DVC dotted parameter key ``tracked_key`` overlaps ``query_key``."""
    tk = tracked_key.strip()
    qk = query_key.strip()
    if not tk or not qk:
        return False
    return tk == qk or tk.startswith(qk + ".") or qk.startswith(tk + ".")


def _dvc_step_tracks_param_keys(
    step: dict[str, Any],
    canon_param_file: str,
    query_keys: list[str],
    repo_root: Path,
    root_real: str,
    yaml_cache: dict[str, tuple[Any, str | None]],
) -> tuple[bool, bool]:
    """Check whether DVC ``step`` tracks any of ``query_keys`` in ``canon_param_file``.

    Returns ``(is_affected, used_exact_lock_filter)``.
    When ``dvc.lock`` or a YAML loader is unavailable/unreadable, returns ``(True, False)``
    (fail-safe conservative inclusion so blast radius never silently drops an impacted step).
    """
    if step.get("tool") != "dvc":
        return True, False
    wf = _normalize_repo_rel_posix(step.get("workflow_file"))
    step_name = step.get("step")
    if not wf or not isinstance(step_name, str) or not step_name:
        return True, False
    loader = eds._yaml_loader()
    if loader is None:
        return True, False

    folder = posixpath.dirname(wf)
    lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"

    def _load_yaml_cached(rel: str) -> tuple[Any, str | None]:
        if rel in yaml_cache:
            return yaml_cache[rel]
        parts = tuple(rel.split("/"))
        dir_parts = parts[:-1]
        d_fd, d_path, d_err = _open_dir_chain_nofollow(repo_root, dir_parts)
        if d_err is not None or d_fd is None or d_path is None:
            yaml_cache[rel] = (None, d_err or "unreadable")
            return yaml_cache[rel]
        try:
            raw, err = _read_regular_file_bounded(
                d_path / parts[-1],
                max_bytes=_MAX_LOCK_FILE_BYTES,
                dir_fd=d_fd,
                entry_name=parts[-1],
            )
        finally:
            os.close(d_fd)
        if err is not None or raw is None:
            yaml_cache[rel] = (None, err or "unreadable")
            return yaml_cache[rel]
        try:
            doc = loader(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            yaml_cache[rel] = (None, "parse_error")
            return yaml_cache[rel]
        yaml_cache[rel] = (doc, None)
        return yaml_cache[rel]

    lock_doc, lock_err = _load_yaml_cached(lock_rel)
    if lock_err is not None or not isinstance(lock_doc, dict):
        return True, False
    stages = lock_doc.get("stages")
    if not isinstance(stages, dict):
        return True, False
    lock_stage = stages.get(step_name)
    if not isinstance(lock_stage, dict):
        return True, False
    params = lock_stage.get("params")
    if not isinstance(params, dict):
        return True, False

    # Resolve stage wdir from dvc.yaml so relative param file paths match `canon_param_file`.
    wf_doc, wf_err = _load_yaml_cached(wf)
    base = folder
    if wf_err is None and isinstance(wf_doc, dict) and isinstance(wf_doc.get("stages"), dict):
        base_name = step_name.split("@", 1)[0]
        stage_def = wf_doc["stages"].get(base_name)
        if isinstance(stage_def, dict):
            body = stage_def.get("do") if isinstance(stage_def.get("do"), dict) else stage_def
            wdir = body.get("wdir", ".")
            if isinstance(wdir, str) and "${" not in wdir:
                joined = posixpath.normpath(posixpath.join(folder, wdir))
                base = "" if joined == "." else joined
            else:
                return True, False

    matched_param_block: dict[str, Any] | None = None
    for raw_pf, tracked in params.items():
        if not isinstance(raw_pf, str) or not isinstance(tracked, dict):
            continue
        rel_pf, _st = eds._repo_path(repo_root, base, raw_pf)
        canon_pf = _canonical_repo_rel(rel_pf, root_real) if rel_pf is not None else None
        if canon_pf == canon_param_file:
            matched_param_block = tracked
            break

    if matched_param_block is None:
        return True, False

    tracked_keys = [k for k in matched_param_block if isinstance(k, str)]
    if not tracked_keys:
        return False, True
    hit = any(_param_key_matches(tk, qk) for tk in tracked_keys for qk in query_keys)
    return hit, True


def _walk_forward_from_paths(
    graph: DeclaredStepGraph,
    seed_paths: set[str],
    *,
    param_keys_by_file: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Cycle-safe multi-hop forward BFS through declared steps from ``seed_paths``."""
    visited_steps: dict[str, dict[str, Any]] = {}
    visited_outputs: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[str, int, str, list[str]]] = deque()
    # (step_event_id, hop, triggered_by_path, step_chain)
    yaml_cache: dict[str, tuple[Any, str | None]] = {}
    param_filter_notes: list[str] = []

    def _matching_consumers(path: str, *, is_seed: bool) -> list[str]:
        matched: list[str] = []
        # 1. Exact input match (file inputs + param files).
        for sid in graph.consumers_by_input.get(path, ()):
            if is_seed and param_keys_by_file and path in param_keys_by_file:
                qkeys = param_keys_by_file[path]
                if qkeys and sid in graph.param_consumers_by_file.get(path, ()):
                    step = graph.steps.get(sid)
                    if isinstance(step, dict):
                        affected, exact = _dvc_step_tracks_param_keys(
                            step, path, qkeys, graph.repo_root, graph.root_real, yaml_cache
                        )
                        if not exact:
                            note = f"{sid}: could not filter {path} by key(s) {qkeys} via live dvc.lock; included conservatively"
                            if note not in param_filter_notes:
                                param_filter_notes.append(note)
                        if not affected:
                            continue
            if sid not in matched:
                matched.append(sid)

        # 2. Workflow file match (if a seed path is e.g. dvc.yaml or Snakefile).
        if is_seed:
            for sid in graph.steps_by_workflow_file.get(path, ()):
                if sid not in matched:
                    matched.append(sid)

        # 3. Directory prefix match (both directions):
        #    (a) if `path` is a directory, any step reading a file inside `path/` is downstream;
        #    (b) if `path` is a file inside a directory declared as a directory input of a step,
        #        that step is downstream too.
        prefix = path.rstrip("/") + "/"
        for in_path, sids in graph.consumers_by_input.items():
            if in_path.startswith(prefix):
                for sid in sids:
                    if sid not in matched:
                        matched.append(sid)
        parts = path.split("/")
        for depth in range(len(parts) - 1, 0, -1):
            anc = "/".join(parts[:depth])
            for sid in graph.dir_consumers_by_prefix.get(anc, ()):
                if sid not in matched:
                    matched.append(sid)
        return sorted(matched)

    for sp in sorted(seed_paths):
        for sid in _matching_consumers(sp, is_seed=True):
            if sid not in visited_steps:
                visited_steps[sid] = {
                    "event_id": sid,
                    "hop": 1,
                    "triggered_by": sp,
                    "step_chain": [sid],
                    "artifact_chain": [sp],
                }
                queue.append((sid, 1, sp, [sid]))

    nodes_visited = 0
    truncated = False
    truncation_reasons: list[str] = []
    while queue and nodes_visited < MAX_WALK_NODES:
        sid, hop, _trig, step_chain = queue.popleft()
        nodes_visited += 1
        art_chain = visited_steps[sid]["artifact_chain"]
        for canon_out, out_rec in graph.step_output_paths(sid, allow_linked_lexical=True):
            is_dir = _is_dir_record(out_rec)
            out_info = visited_outputs.get(canon_out)
            if out_info is None:
                visited_outputs[canon_out] = {
                    "path": canon_out,
                    "hop": hop,
                    "is_directory": is_dir,
                    "produced_by": [sid],
                    "step_chain": list(step_chain),
                    "artifact_chain": list(art_chain) + [canon_out],
                }
            elif sid not in out_info["produced_by"]:
                out_info["produced_by"].append(sid)

            unvisited_next = [
                next_sid
                for next_sid in _matching_consumers(canon_out, is_seed=False)
                if next_sid not in visited_steps
            ]
            if unvisited_next:
                if hop < MAX_WALK_DEPTH:
                    for next_sid in unvisited_next:
                        next_step_chain = list(step_chain) + [next_sid]
                        next_art_chain = list(art_chain) + [canon_out]
                        visited_steps[next_sid] = {
                            "event_id": next_sid,
                            "hop": hop + 1,
                            "triggered_by": canon_out,
                            "step_chain": next_step_chain,
                            "artifact_chain": next_art_chain,
                        }
                        queue.append((next_sid, hop + 1, canon_out, next_step_chain))
                else:
                    truncated = True
                    reason = f"max_walk_depth ({MAX_WALK_DEPTH}) reached at {canon_out}"
                    if reason not in truncation_reasons:
                        truncation_reasons.append(reason)

    if queue:
        truncated = True
        truncation_reasons.append(
            f"max_walk_nodes ({MAX_WALK_NODES}) reached with {len(queue)} unvisited downstream step(s)"
        )

    return {
        "steps": visited_steps,
        "outputs": visited_outputs,
        "param_filter_notes": param_filter_notes,
        "truncated": truncated,
        "truncation_reasons": truncation_reasons,
    }


def _output_matches_reached(
    canon_path: str,
    reached_outputs: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Return reached output record if ``canon_path`` is directly reached or inside a reached dir."""
    direct = reached_outputs.get(canon_path)
    if direct is not None:
        return direct
    parts = canon_path.split("/")
    for depth in range(len(parts) - 1, 0, -1):
        prefix = "/".join(parts[:depth])
        cand = reached_outputs.get(prefix)
        if cand is not None and cand.get("is_directory"):
            return cand
    return None


def compute_blast_radius(
    ledger: Any,
    repo_root: Path,
    order: list[str],
    targets: list[str],
    *,
    param_keys: list[str] | None = None,
    graph: DeclaredStepGraph | None = None,
) -> dict[str, Any]:
    """Compute forward blast radius across declared steps and the claim DAG.

    Each item in ``targets`` may be:
      - a registered ``data_asset`` ID in ``ledger.data_assets``,
      - a repo-relative path (e.g. ``data/raw/counts.csv``, ``params.yaml``), or
      - ``<path>:<dotted.param.key>`` (e.g. ``params.yaml:model.alpha``).
    """
    if not targets:
        raise ValueError("blast-radius requires at least one target asset ID or repo-relative path")

    root = Path(os.path.abspath(repo_root))
    g = graph if graph is not None else load_declared_step_graph(root)
    root_real = g.root_real
    cmap = ledger.claim_map()

    resolved_targets: list[dict[str, Any]] = []
    seed_asset_ids: set[str] = set()
    seed_paths: set[str] = set()
    param_keys_by_file: dict[str, list[str]] = defaultdict(list)
    unrestricted_files: set[str] = set()
    global_param_keys = [k.strip() for k in (param_keys or ()) if isinstance(k, str) and k.strip()]

    linked_target_notes: list[dict[str, Any]] = []

    for raw_target in targets:
        t = (raw_target or "").strip()
        if not t or "\x00" in t:
            raise ValueError(f"Invalid blast-radius target {raw_target!r}")
        if t in ledger.data_assets:
            asset = ledger.data_assets[t]
            seed_asset_ids.add(t)
            canon_p: str | None = None
            target_keys: list[str] = []
            if asset.path:
                canon_p = _canonical_repo_rel(asset.path, root_real, allow_linked_lexical=True)
                if canon_p is None:
                    raise ValueError(f"data_asset {t!r} has unsafe/non-relative path {asset.path!r}")
                if _path_has_symlink_component(root_real, canon_p):
                    linked_target_notes.append({
                        "kind": "linked_target_path",
                        "source": canon_p,
                        "asset_id": t,
                        "message": (
                            f"target data_asset {t!r} ({canon_p}) traverses a symlink on disk; "
                            "computed lexical blast radius without following the link"
                        ),
                    })
                seed_paths.add(canon_p)
                if global_param_keys:
                    target_keys = list(global_param_keys)
                    for pk in global_param_keys:
                        if pk not in param_keys_by_file[canon_p]:
                            param_keys_by_file[canon_p].append(pk)
                else:
                    unrestricted_files.add(canon_p)
            resolved_targets.append({
                "input": t,
                "kind": "data_asset",
                "asset_id": t,
                "path": canon_p,
                "param_keys": target_keys,
            })
            continue

        # Support `<repo-rel-path>:<param.key>` selector (without breaking Windows drive letters
        # or URLs, which are rejected by `_normalize_repo_rel_posix`).
        inline_param: str | None = None
        raw_path_part = t
        if ":" in t and not t.startswith("/") and "://" not in t:
            left, right = t.split(":", 1)
            if left.strip() and right.strip():
                raw_path_part = left.strip()
                inline_param = right.strip()

        canon_p = _canonical_repo_rel(raw_path_part, root_real, allow_linked_lexical=True)
        if canon_p is None:
            raise ValueError(
                f"Target {raw_target!r} is neither a registered data_asset ID nor a valid repo-relative path"
            )
        if _path_has_symlink_component(root_real, canon_p):
            linked_target_notes.append({
                "kind": "linked_target_path",
                "source": canon_p,
                "message": (
                    f"target path {canon_p} traverses a symlink on disk; "
                    "computed lexical blast radius without following the link"
                ),
            })
        seed_paths.add(canon_p)
        # Also match any registered data_asset whose path equals `canon_p`.
        matched_aids: list[str] = []
        for aid, asset in sorted(ledger.data_assets.items()):
            if asset.path and _canonical_repo_rel(asset.path, root_real, allow_linked_lexical=True) == canon_p:
                seed_asset_ids.add(aid)
                matched_aids.append(aid)

        keys_for_file: list[str] = []
        if inline_param:
            keys_for_file.append(inline_param)
        for pk in global_param_keys:
            if pk not in keys_for_file:
                keys_for_file.append(pk)
        if keys_for_file:
            for pk in keys_for_file:
                if pk not in param_keys_by_file[canon_p]:
                    param_keys_by_file[canon_p].append(pk)
        else:
            unrestricted_files.add(canon_p)

        resolved_targets.append({
            "input": t,
            "kind": "path",
            "asset_ids": matched_aids,
            "path": canon_p,
            "param_keys": list(keys_for_file),
        })

    # Unrestricted whole-file targets take precedence over key-filtered selectors for the same file.
    effective_param_keys = {
        k: v for k, v in param_keys_by_file.items() if k not in unrestricted_files and v
    }

    fwd = _walk_forward_from_paths(
        g,
        seed_paths,
        param_keys_by_file=effective_param_keys or None,
    )
    reached_steps = fwd["steps"]
    reached_outputs = fwd["outputs"]

    direct_claims: list[str] = []
    declared_dag_claims: list[str] = []
    claim_reasons: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for cid in order:
        c = cmap[cid]
        # Layer 1: direct ledger references.
        is_direct = False
        for aid in c.data_assets:
            if aid in seed_asset_ids:
                is_direct = True
                claim_reasons[cid].append({
                    "layer": "direct",
                    "via": "data_asset",
                    "target": aid,
                })
        for field_name, items in (
            ("tables", c.tables),
            ("scripts", c.scripts),
            ("checks", c.checks),
            ("value_files", getattr(c, "value_files", ()) or ()),
        ):
            for raw_item in items:
                cp = _canonical_repo_rel(raw_item, root_real, allow_linked_lexical=True)
                if cp and cp in seed_paths:
                    is_direct = True
                    claim_reasons[cid].append({
                        "layer": "direct",
                        "via": field_name,
                        "target": cp,
                    })
        if is_direct:
            direct_claims.append(cid)

        # Layer 2: declared-step forward DAG matches on claim tables / value_files / scripts / derived data_assets.
        is_dag = False
        for field_name, items in (
            ("tables", c.tables),
            ("value_files", getattr(c, "value_files", ()) or ()),
            ("scripts", c.scripts),
        ):
            for raw_item in items:
                cp = _canonical_repo_rel(raw_item, root_real, allow_linked_lexical=True)
                if not cp:
                    continue
                hit = _output_matches_reached(cp, reached_outputs)
                if hit is not None:
                    is_dag = True
                    claim_reasons[cid].append({
                        "layer": "declared_dag",
                        "via": field_name,
                        "target": cp,
                        "matched_output": hit["path"],
                        "hop": hit["hop"],
                        "step_chain": list(hit["step_chain"]),
                        "artifact_chain": list(hit["artifact_chain"]),
                    })
        for aid in c.data_assets:
            if aid in seed_asset_ids:
                continue
            asset = ledger.data_assets.get(aid)
            if not asset or not asset.path:
                continue
            cp = _canonical_repo_rel(asset.path, root_real, allow_linked_lexical=True)
            if not cp:
                continue
            hit = _output_matches_reached(cp, reached_outputs)
            if hit is not None:
                is_dag = True
                claim_reasons[cid].append({
                    "layer": "declared_dag",
                    "via": "data_assets",
                    "target": aid,
                    "path": cp,
                    "matched_output": hit["path"],
                    "hop": hit["hop"],
                    "step_chain": list(hit["step_chain"]),
                    "artifact_chain": list(hit["artifact_chain"]),
                })
        if is_dag:
            declared_dag_claims.append(cid)

    # Layer 3: downstream claims via `depends_on.claims`.
    children: dict[str, list[str]] = defaultdict(list)
    for cid in order:
        for up in cmap[cid].depends_on_claims:
            children[up].append(cid)

    seed_claim_set = set(direct_claims) | set(declared_dag_claims)
    transitive_set: set[str] = set()
    q_claims: deque[tuple[str, str]] = deque((cid, cid) for cid in order if cid in seed_claim_set)
    visited_c: set[str] = set(seed_claim_set)
    while q_claims:
        cur, origin = q_claims.popleft()
        for ch in children.get(cur, ()):
            if ch not in seed_claim_set:
                transitive_set.add(ch)
                entry = {
                    "layer": "downstream_claim",
                    "via": "depends_on.claims",
                    "upstream_claim": cur,
                    "origin_claim": origin,
                }
                if entry not in claim_reasons[ch]:
                    claim_reasons[ch].append(entry)
            if ch not in visited_c:
                visited_c.add(ch)
                q_claims.append((ch, origin))

    transitive_claims = [cid for cid in order if cid in transitive_set]
    affected_claims = [cid for cid in order if cid in seed_claim_set or cid in transitive_set]

    steps_list = [
        {
            "event_id": sid,
            "step_id": g.steps[sid].get("step_id"),
            "tool": g.steps[sid].get("tool"),
            "step": g.steps[sid].get("step"),
            "workflow_file": g.steps[sid].get("workflow_file"),
            "hop": info["hop"],
            "triggered_by": info["triggered_by"],
            "step_chain": info["step_chain"],
        }
        for sid, info in sorted(
            reached_steps.items(), key=lambda kv: (kv[1]["hop"], kv[0])
        )
    ]
    outputs_list = [
        {
            "path": path,
            "hop": info["hop"],
            "is_directory": info["is_directory"],
            "produced_by": sorted(info["produced_by"]),
            "step_chain": info["step_chain"],
            "artifact_chain": info["artifact_chain"],
        }
        for path, info in sorted(
            reached_outputs.items(), key=lambda kv: (kv[1]["hop"], kv[0])
        )
    ]

    br_gaps = list(g.gaps) + linked_target_notes
    if fwd["truncated"]:
        br_gaps.append({
            "kind": "blast_radius_truncated",
            "source": ".living/log/declared-steps",
            "reasons": list(fwd["truncation_reasons"]),
            "message": (
                "forward declared-workflow walk was truncated "
                f"({'; '.join(fwd['truncation_reasons'])}); downstream impact list is incomplete"
            ),
        })

    return {
        "targets": resolved_targets,
        "has_declared_steps": g.has_steps,
        "affected_steps": steps_list,
        "affected_outputs": outputs_list,
        "direct_claims": direct_claims,
        "declared_dag_claims": declared_dag_claims,
        "transitive_claims": transitive_claims,
        "affected_claims": affected_claims,
        "claim_impacts": {cid: claim_reasons[cid] for cid in affected_claims},
        "param_filter_notes": fwd["param_filter_notes"],
        "truncated": bool(fwd["truncated"]),
        "gaps": br_gaps,
    }


def flagged_asset_declared_impacts(
    ledger: Any,
    repo_root: Path,
    *,
    graph: DeclaredStepGraph | None = None,
    warnings_out: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Map ``claim_id -> [{...}, ...]`` for flagged ``data_assets`` reaching a claim's
    tables, value_files, or derived ``data_assets`` through declared workflow steps.

    When a forward walk truncates (depth or node budget), fails closed on claims whose
    artifacts are covered by the declared workflow (and records a lineage warning in
    ``warnings_out`` if provided) so claims past the cutoff are never silently left standing.
    Returns ``{}`` immediately when no asset is flagged with a ``path`` or no declared
    steps exist (zero overhead on plain repos).
    """
    flagged_with_path = [
        (aid, asset)
        for aid, asset in sorted(ledger.data_assets.items())
        if asset.status == "flagged" and asset.path
    ]
    if not flagged_with_path:
        return {}

    root = Path(os.path.abspath(repo_root))
    g = graph if graph is not None else load_declared_step_graph(root)
    if not g.has_steps:
        return {}

    root_real = g.root_real
    impacts: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for aid, asset in flagged_with_path:
        canon_p = _canonical_repo_rel(asset.path, root_real, allow_linked_lexical=True)
        if canon_p is None:
            continue
        asset_is_linked = _path_has_symlink_component(root_real, canon_p)
        if asset_is_linked and warnings_out is not None:
            warnings_out.append({
                "manifest": ".living/log/declared-steps",
                "kind": "flagged_asset_linked_path",
                "asset_id": aid,
                "path": canon_p,
                "message": (
                    f"flagged data_asset {aid!r} ({canon_p}) traverses a symlink on disk; "
                    "propagating impact via lexical declared-workflow path without following link"
                ),
            })
        fwd = _walk_forward_from_paths(g, {canon_p})
        reached_outputs = fwd["outputs"]
        was_truncated = bool(fwd["truncated"])
        if was_truncated and warnings_out is not None:
            warnings_out.append({
                "manifest": ".living/log/declared-steps",
                "kind": "flagged_asset_walk_truncated",
                "asset_id": aid,
                "path": canon_p,
                "reasons": list(fwd["truncation_reasons"]),
                "message": (
                    f"forward declared-workflow walk for flagged data_asset {aid!r} ({canon_p}) "
                    f"was truncated ({'; '.join(fwd['truncation_reasons'])}); "
                    "claims with declared workflow outputs could not be ruled out"
                ),
            })
        if not reached_outputs and not was_truncated:
            continue
        for claim in ledger.claims:
            if aid in claim.data_assets:
                continue  # Already flagged directly via claim.data_assets.
            matched_direct = False
            # 1. Tables
            for raw_t in claim.tables:
                canon_t = _canonical_repo_rel(raw_t, root_real, allow_linked_lexical=True)
                if not canon_t:
                    continue
                hit = _output_matches_reached(canon_t, reached_outputs)
                if hit is not None:
                    impacts[claim.id].append({
                        "asset_id": aid,
                        "path": canon_p,
                        "matched_table": canon_t,
                        "matched_target": canon_t,
                        "matched_via": "tables",
                        "matched_output": hit["path"],
                        "hop": hit["hop"],
                        "step_chain": list(hit["step_chain"]),
                        "truncated": False,
                        "linked_path": asset_is_linked,
                    })
                    matched_direct = True
                    break
            if matched_direct:
                continue
            # 2. Value files
            for raw_vf in getattr(claim, "value_files", ()) or ():
                canon_vf = _canonical_repo_rel(raw_vf, root_real, allow_linked_lexical=True)
                if not canon_vf:
                    continue
                hit = _output_matches_reached(canon_vf, reached_outputs)
                if hit is not None:
                    impacts[claim.id].append({
                        "asset_id": aid,
                        "path": canon_p,
                        "matched_table": None,
                        "matched_target": canon_vf,
                        "matched_via": "value_files",
                        "matched_output": hit["path"],
                        "hop": hit["hop"],
                        "step_chain": list(hit["step_chain"]),
                        "truncated": False,
                        "linked_path": asset_is_linked,
                    })
                    matched_direct = True
                    break
            if matched_direct:
                continue
            # 3. Derived data_assets referenced by the claim
            for other_aid in claim.data_assets:
                other_asset = ledger.data_assets.get(other_aid)
                if not other_asset or not other_asset.path:
                    continue
                canon_ap = _canonical_repo_rel(other_asset.path, root_real, allow_linked_lexical=True)
                if not canon_ap:
                    continue
                hit = _output_matches_reached(canon_ap, reached_outputs)
                if hit is not None:
                    impacts[claim.id].append({
                        "asset_id": aid,
                        "path": canon_p,
                        "matched_table": None,
                        "matched_target": f"data_asset:{other_aid} ({canon_ap})",
                        "matched_asset": other_aid,
                        "matched_via": "data_assets",
                        "matched_output": hit["path"],
                        "hop": hit["hop"],
                        "step_chain": list(hit["step_chain"]),
                        "truncated": False,
                        "linked_path": asset_is_linked,
                    })
                    matched_direct = True
                    break
            if matched_direct or not was_truncated:
                continue
            # 4. Walk truncated: fail closed on any claim with an artifact produced by the
            #    declared workflow (tables, value_files, or derived data_assets), because the
            #    truncated frontier could reach it.
            trunc_table: str | None = None
            trunc_target: str | None = None
            trunc_via: str | None = None
            for raw_t in claim.tables:
                canon_t = _canonical_repo_rel(raw_t, root_real)
                if canon_t and g.covers_output(canon_t):
                    trunc_table = canon_t
                    trunc_target = canon_t
                    trunc_via = "tables"
                    break
            if trunc_target is None:
                for raw_vf in getattr(claim, "value_files", ()) or ():
                    canon_vf = _canonical_repo_rel(raw_vf, root_real)
                    if canon_vf and g.covers_output(canon_vf):
                        trunc_target = canon_vf
                        trunc_via = "value_files"
                        break
            if trunc_target is None:
                for other_aid in claim.data_assets:
                    other_asset = ledger.data_assets.get(other_aid)
                    if not other_asset or not other_asset.path:
                        continue
                    canon_ap = _canonical_repo_rel(other_asset.path, root_real)
                    if canon_ap and g.covers_output(canon_ap):
                        trunc_target = f"data_asset:{other_aid} ({canon_ap})"
                        trunc_via = "data_assets"
                        break
            if trunc_target is not None:
                impacts[claim.id].append({
                    "asset_id": aid,
                    "path": canon_p,
                    "matched_table": trunc_table,
                    "matched_target": trunc_target,
                    "matched_via": trunc_via,
                    "matched_output": None,
                    "hop": None,
                    "step_chain": [],
                    "truncated": True,
                    "truncation_reasons": list(fwd["truncation_reasons"]),
                })
    return dict(impacts)


def format_blast_radius_report(result: dict[str, Any]) -> str:
    """Render a concise human-readable summary of ``compute_blast_radius``."""
    targets_desc: list[str] = []
    for t in result.get("targets") or []:
        if t.get("kind") == "data_asset":
            suffix = f" ({t['path']})" if t.get("path") else ""
            targets_desc.append(f"asset:{t['asset_id']}{suffix}")
        else:
            pkeys = t.get("param_keys") or []
            suffix = f" [params: {', '.join(pkeys)}]" if pkeys else ""
            targets_desc.append(f"{t.get('path', t.get('input'))}{suffix}")

    steps = result.get("affected_steps") or []
    outputs = result.get("affected_outputs") or []
    affected = result.get("affected_claims") or []
    impacts = result.get("claim_impacts") or {}

    lines = [
        f"Blast radius for {', '.join(targets_desc)}:",
        f"  declared steps affected: {len(steps)}",
        f"  downstream outputs:      {len(outputs)}",
        f"  claims affected:         {len(affected)} "
        f"(direct={len(result.get('direct_claims') or [])}, "
        f"declared_dag={len(result.get('declared_dag_claims') or [])}, "
        f"downstream={len(result.get('transitive_claims') or [])})",
    ]
    for st in steps:
        lines.append(
            f"  [step hop={st['hop']}] {st['event_id']} "
            f"(triggered by {st['triggered_by']})"
        )
    for out in outputs:
        dir_tag = " [dir]" if out.get("is_directory") else ""
        lines.append(
            f"  [output hop={out['hop']}] {out['path']}{dir_tag} "
            f"<- {', '.join(out.get('produced_by') or [])}"
        )
    for cid in affected:
        reasons = impacts.get(cid) or []
        parts: list[str] = []
        for r in reasons:
            layer = r.get("layer")
            if layer == "direct":
                parts.append(f"direct via {r.get('via')}:{r.get('target')}")
            elif layer == "declared_dag":
                chain = " -> ".join(r.get("artifact_chain") or [str(r.get("target"))])
                parts.append(f"declared workflow (hop {r.get('hop')}): {chain}")
            elif layer == "downstream_claim":
                parts.append(f"downstream of {r.get('upstream_claim')}")
        lines.append(f"  [claim] {cid}: {'; '.join(parts)}")
    for note in result.get("param_filter_notes") or []:
        lines.append(f"  [note] {note}")
    for gap in result.get("gaps") or []:
        lines.append(f"  [gap] {gap.get('message', gap.get('kind', 'declared-steps gap'))}")
    return "\n".join(lines)
