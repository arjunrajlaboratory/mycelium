#!/usr/bin/env python3
"""export_declared_steps — Mycelium's record of the steps a workflow tool ran.

A repository that declares its analysis steps in Snakemake or DVC (see
``references/workflow-guide.md``) already has the tool's own record of what
each step read and wrote. This script translates that record into
Mycelium's committed record, one file per DVC workflow file or Snakemake
rule (the name is the URL-encoded workflow path or rule name)::

    .living/log/declared-steps/dvc/analysis%2Fef%2Fdvc.yaml.json
    .living/log/declared-steps/snakemake/<rule>.json

A step cannot move out of its record, an export rewrites only its own
tool's records, each from its own source, and no record is ever removed:
a failed write leaves every other record whole, and a checkout that cannot
see a pipeline (a sparse checkout, a collaborator's rule) leaves its record
as it was. Each step names its analysis: the ``analysis/<name>/`` folder
holding its outputs, else ``_repository``. The record holds no
command text or parameter values (the workflow file holds the declaration,
and a committed record keeps no unredacted command). Each input and output
carries its sha256 and size and a ``hash_status`` saying how far that hash
can be trusted:

- ``matches-run``: the tool recorded this same content for the run (DVC's
  md5, Snakemake's input checksum), so the sha256 is what the step used or
  wrote;
- ``at-export``: the tool kept no hash to compare (Snakemake outputs, large
  Snakemake inputs, DVC 2 hashes, DVC parameter files), so the sha256 is the
  file as it is now. A Snakemake output must still have the mtime Snakemake
  recorded for it, and an input must be older than its job;
- ``changed-since-run``: the tool recorded different content, or a
  Snakemake file failed that time check. The sha256 is the file now, not
  what the step used;
- ``params-match`` / ``params-changed``: a DVC parameter file, never
  hashed (one file serves many stages, each tracking its own keys): whether
  every value the lock tracked is still in the file;
- ``missing``, ``directory``, ``linked`` (a symbolic link on the way:
  never read), ``external`` (a URL), ``outside-repository``, ``unresolved``
  (a templated DVC ``wdir``), ``unreadable``: no hash.

Where the tool's record comes from:

- DVC: every ``dvc.yaml`` at the root and in ``analysis/*/``, with the
  ``dvc.lock`` beside it. Lock paths are relative to the stage's ``wdir``,
  which only ``dvc.yaml`` names. YAML is read with the parser DVC installs
  (``ruamel.yaml``, else PyYAML), so run this with the project's Python.
  A lock is committed and complete, so a workflow's record is rewritten from
  it; a workflow without a lock, or not in this checkout, keeps its record.
- Snakemake: ``.snakemake/metadata/``, one record per output; outputs of one
  job (same rule and ``job_hash``) are one step, known by its set of
  outputs. Outputs marked in ``.snakemake/incomplete/`` are skipped. The
  metadata is local and covers only what ran in this checkout: a recorded
  job is replaced only by this checkout's job of the same rule with the
  same outputs, every one still as that job left it; otherwise it is kept
  and checked against the files (a file that changed or went missing says
  so, and is vouched for again if put back as it was).

A record is rewritten only when its content changes, and holds no export
time, so exporting again without a new run leaves git clean. Exports of a
checkout take turns under a lock in ``.mycelium/``. A local cache of file
hashes, keyed on size, mtime, ctime, inode and device, lives in the tool's
own ignored folder (``.dvc/tmp/`` or ``.snakemake/``).

Usage::

    python3 export_declared_steps.py [--root DIR] dvc|snakemake
    python3 export_declared_steps.py [--root DIR] resolve RECORD...   # after a merge conflict

Run it after the tool: from Snakemake's ``onsuccess:`` handler, or after
``dvc repro``. Exit status: 0 exported (or nothing to export), 3 not a
Mycelium repository, a linked or unreadable record, or no YAML parser.
Standard library only, apart from DVC's YAML parser. Run it from the
plugin (``"$(cat .mycelium/plugin-root)/skills/core/scripts/..."``), not from
a copy in the project: the lineage detector counts a project script as an
analysis run.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hashlib
import json
import math
import os
import posixpath
import stat
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Iterator

SCHEMA = "mycelium.declared_steps.v1"
RECORD_DIR = Path(".living") / "log" / "declared-steps"
REPOSITORY_GROUP = "_repository"
EXIT_ERROR = 3
_CHUNK = 1024 * 1024
_CACHE_NAME = "mycelium-declared-steps-hashes.json"
_LOCK_NAME = "declared-steps.lock"
# A hash that says what the step used or wrote.
CURRENT = frozenset({"matches-run", "at-export"})
# Snakemake records each output's own mtime as its end time, and the job's
# start before any input it reads is replaced, so only float noise is
# allowed between them.
_MTIME_SLACK = 1e-6
_MAX_DIR_MANIFEST_BYTES = 16 * 1024 * 1024
_MAX_DIR_MEMBERS = 5000
_MAX_RECORD_BYTES = 3_500_000  # Strictly under downstream 4 MiB reader caps.


class ExportError(Exception):
    """A condition that stops the export without writing anything."""


# --------------------------------------------------------------------------
# Files


def _hash_file(path: Path) -> tuple[str, str]:
    """(sha256, md5) of a file, read once."""
    sha, md5 = hashlib.sha256(), hashlib.md5()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            sha.update(chunk)
            md5.update(chunk)
    return sha.hexdigest(), md5.hexdigest()


def _linked(root: Path, rel: str) -> bool:
    """Whether any component of ``rel`` under ``root`` is a symbolic link."""
    current = root
    for part in rel.split("/"):
        current = current / part
        if current.is_symlink():
            return True
    return False


def _real_dir(root: Path, rel: str) -> Path | None:
    """``root/rel`` when it is a directory reached through no link."""
    path = root / rel
    if _linked(root, rel) or not path.is_dir():
        return None
    return path


class Hasher:
    """Hashes files under the root, reusing a stat-keyed local cache."""

    def __init__(self, root: Path, cache_dir: Path | None) -> None:
        self.root = root
        self.cache_path = cache_dir / _CACHE_NAME if cache_dir else None
        self.cache: dict[str, list[Any]] = {}
        self.used: dict[str, list[Any]] = {}
        if self.cache_path and self.cache_path.is_file() and not self.cache_path.is_symlink():
            try:
                loaded = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.cache = loaded
            except (OSError, ValueError, RecursionError):
                self.cache = {}

    def file(self, rel: str) -> dict[str, Any]:
        """{"status", "sha256", "md5", "size", "mtime"} for a repository-
        relative path. A path through a symbolic link is never read."""
        if _linked(self.root, rel):
            return {"status": "linked"}
        path = self.root / rel
        try:
            info = path.stat()
        except FileNotFoundError:
            return {"status": "missing"}
        except OSError:
            return {"status": "unreadable"}
        if stat.S_ISDIR(info.st_mode):
            return {"status": "directory"}
        if not stat.S_ISREG(info.st_mode):
            return {"status": "unreadable"}
        # ctime cannot be set back, so a rewrite with a restored mtime and
        # the same size is still seen.
        key = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev]
        cached = self.used.get(rel) or self.cache.get(rel)  # this run's, then the cache
        if isinstance(cached, list) and len(cached) == 7 and cached[:5] == key:
            sha, md5 = cached[5], cached[6]
        else:
            try:
                sha, md5 = _hash_file(path)
                after = path.stat()
            except OSError:
                return {"status": "unreadable"}
            if [after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino,
                    after.st_dev] != key:
                return {"status": "unreadable"}  # changed while it was read
        self.used[rel] = key + [sha, md5]
        return {"status": "hashed", "sha256": sha, "md5": md5, "size": info.st_size,
                "mtime": info.st_mtime}

    def save(self) -> None:
        if not self.cache_path or self.used == self.cache:
            return
        try:
            _atomic_write(self.cache_path, json.dumps(self.used, sort_keys=True))
        except OSError:
            pass  # a cache that cannot be saved only costs time


def _atomic_write(path: Path, text: str) -> None:
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _repo_path(root: Path, base: str, raw: str) -> tuple[str | None, str | None]:
    """(repository-relative path, or None; status when it has none)."""
    if "://" in raw:
        return None, "external"
    raw = posixpath.join(base.replace(os.sep, "/"), raw.replace(os.sep, "/"))
    if posixpath.isabs(raw):
        # An absolute path names a repository file only when it lies under
        # the root as written or as resolved (macOS /private/var).
        for prefix in dict.fromkeys((root.as_posix(), os.path.realpath(root))):
            if raw.startswith(prefix.rstrip("/") + "/"):
                raw = raw[len(prefix.rstrip("/")) + 1:]
                break
        else:
            return None, "outside-repository"
    # Resolve `..` one step at a time: `link/..` is the link's parent folder
    # outside, not this repository's, so a link before `..` stops here.
    parts: list[str] = []
    for segment in raw.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                return None, "outside-repository"
            if _linked(root, "/".join(parts)):
                return None, "linked"
            parts.pop()
        else:
            parts.append(segment)
    if not parts:
        return None, "outside-repository"
    return "/".join(parts), None


def _finite_float(value: Any) -> float | None:
    """Convert a JSON int/float (excluding bool) to a finite float, or None on overflow/NaN/Inf."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (OverflowError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _file_entry(hasher: Hasher, base: str, raw: str, tool_hash: dict[str, str] | None,
                *, comparable: bool = True, unresolved: bool = False,
                not_after: float | None = None,
                exact_mtime: float | None = None) -> dict[str, Any]:
    """One input or output. ``tool_hash`` is what the tool recorded for the
    run ({"md5": ...} or {"sha256": ...}); ``comparable`` is False when that
    hash was not taken over the plain bytes (DVC 2). ``not_after`` is a time
    the file must not be newer than to be the one the run read (checked
    before the tool's hash, which Snakemake may take after the job read the
    file); ``exact_mtime`` is the mtime the tool recorded for a file it
    wrote, which the file must still have."""
    entry: dict[str, Any] = {"path": raw, "sha256": None, "size_bytes": None}
    drift_reason: str | None = None
    timing_bound: tuple[str, float] | None = None
    if unresolved:
        entry["hash_status"] = "unresolved"
    else:
        rel, status = _repo_path(hasher.root, base, raw)
        if rel is not None:
            entry["path"] = rel
            seen = hasher.file(rel)
            status = seen["status"]
            if status == "hashed":
                entry["sha256"], entry["size_bytes"] = seen["sha256"], seen["size"]
                if not_after is not None and seen["mtime"] > not_after + _MTIME_SLACK:
                    status = "changed-since-run"  # replaced after the job started
                    drift_reason = "mtime-changed"
                elif exact_mtime is not None and \
                        abs(seen["mtime"] - exact_mtime) > _MTIME_SLACK:
                    status = "changed-since-run"  # not the file the job left
                    drift_reason = "mtime-changed"
                elif tool_hash:
                    algo, value = next(iter(tool_hash.items()))
                    if not comparable or not _valid_tool_digest(algo, value, allow_dir=False):
                        status = "at-export"  # a normalised or malformed flat-file hash proves no bytes
                    elif isinstance(seen.get(algo), str) and seen[algo].lower() == value.lower():
                        status = "matches-run"
                    else:
                        status = "changed-since-run"
                        drift_reason = "hash-mismatch"
                else:
                    status = "at-export"
                if not_after is not None and status in ("matches-run", "at-export", "changed-since-run"):
                    timing_bound = ("not_after_mtime", float(not_after))
                elif exact_mtime is not None and status in ("at-export", "changed-since-run"):
                    timing_bound = ("expected_mtime", float(exact_mtime))
        entry["hash_status"] = status
    if drift_reason is not None:
        entry["drift_reason"] = drift_reason
    if timing_bound is not None:
        entry[timing_bound[0]] = timing_bound[1]
    if tool_hash:
        entry["tool_hash"] = dict(tool_hash)
        if entry["hash_status"] != "matches-run" and not_after is None and exact_mtime is None:
            entry["tool_hash_comparable"] = bool(comparable)
    return entry


def _reverify_entry(hasher: Hasher, entry: dict[str, Any]) -> None:
    if not isinstance(entry.get("path"), str):
        return
    recorded = entry.get("recorded") if isinstance(entry.get("recorded"), dict) else None
    if recorded is None and entry.get("hash_status") in CURRENT \
            and isinstance(entry.get("sha256"), str):
        recorded = {"sha256": entry["sha256"], "size_bytes": entry.get("size_bytes"),
                    "hash_status": entry["hash_status"]}
    if recorded is None or recorded.get("hash_status") not in CURRENT \
            or not isinstance(recorded.get("sha256"), str):
        return
    rel, status = _repo_path(hasher.root, "", entry["path"])
    seen = hasher.file(rel) if rel is not None else {"status": status}
    entry.pop("recorded", None)
    entry.pop("drift_reason", None)
    if seen["status"] == "hashed" and seen["sha256"] == recorded["sha256"]:
        entry.update(sha256=recorded["sha256"], size_bytes=seen["size"],
                     hash_status=recorded["hash_status"])
    elif seen["status"] == "hashed":
        entry.update(sha256=seen["sha256"], size_bytes=seen["size"],
                     hash_status="changed-since-run",
                     drift_reason="hash-mismatch",
                     recorded=recorded)
    else:
        entry.update(sha256=None, size_bytes=None, hash_status=seen["status"],
                     recorded=recorded)


def _reverify(hasher: Hasher, step: dict[str, Any]) -> dict[str, Any]:
    """A recorded step, with each hash it vouches for checked against the
    file now. One that changed is `changed-since-run`, one that is gone
    `missing`; the hash it vouched for moves to `recorded`, so a file put
    back as it was is vouched for again. A recorded path is data: it gets
    the same checks as the tool's own paths before anything is read."""
    step = json.loads(json.dumps(step))
    for direction in ("inputs", "outputs"):
        for entry in step.get(direction) or []:
            if not isinstance(entry, dict):
                continue
            _reverify_entry(hasher, entry)
            members = entry.get("members")
            if isinstance(members, list):
                for member in members:
                    if isinstance(member, dict):
                        _reverify_entry(hasher, member)
    return step


def _analysis_of(paths: list[str]) -> str | None:
    names = set()
    for path in paths:
        parts = path.split("/")
        if len(parts) < 3 or parts[0] != "analysis" or parts[1] in ("", ".", ".."):
            return None
        names.add(parts[1])
    return names.pop() if len(names) == 1 else None


_NO_PATH = frozenset({"external", "outside-repository", "unresolved"})


def _group_of(step: dict[str, Any]) -> str:
    outputs = [o["path"] for o in step.get("outputs") or []
               if isinstance(o, dict) and isinstance(o.get("path"), str)
               and o.get("hash_status") not in _NO_PATH]
    if outputs:
        return _analysis_of(outputs) or REPOSITORY_GROUP
    workflow = step.get("workflow_file") or ""
    return _analysis_of([workflow]) or REPOSITORY_GROUP


def _output_paths(step: dict[str, Any], statuses: frozenset[str] | None = None) -> set[str]:
    return {o["path"] for o in step.get("outputs") or []
            if isinstance(o, dict) and isinstance(o.get("path"), str)
            and (statuses is None or o.get("hash_status") in statuses)}


# --------------------------------------------------------------------------
# DVC


def _yaml_loader() -> Callable[[str], Any] | None:
    try:
        from ruamel.yaml import YAML  # type: ignore[import-not-found]

        def load_ruamel(text: str) -> Any:
            return YAML(typ="safe", pure=True).load(text)
        return load_ruamel
    except ImportError:
        pass
    try:
        import yaml  # type: ignore[import-not-found]
        return yaml.safe_load
    except ImportError:
        return None


def _dvc_workflow_files(root: Path) -> list[str]:
    found = []
    candidates = [root / "dvc.yaml"] + sorted((root / "analysis").glob("*/dvc.yaml"))
    for path in candidates:
        rel = path.relative_to(root).as_posix()
        if path.is_file() and not _linked(root, rel):
            found.append(rel)
    return found


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _valid_tool_digest(algo: str, value: str, *, allow_dir: bool = False) -> bool:
    """Validate hexadecimal syntax and algorithm-specific length (`.dir` only when ``allow_dir=True``)."""
    if algo == "md5":
        body = value[:-4] if (allow_dir and value.endswith(".dir")) else value
        return len(body) == 32 and all(ch in _HEX_CHARS for ch in body)
    if algo == "sha256":
        body = value[:-4] if (allow_dir and value.endswith(".dir")) else value
        return len(body) == 64 and all(ch in _HEX_CHARS for ch in body)
    return False


def _lock_hash(entry: dict[str, Any]) -> tuple[dict[str, str] | None, bool, bool]:
    """(tool hash, comparable, is a directory) for one lock entry."""
    md5 = entry.get("md5")
    if not isinstance(md5, str):
        return None, True, False
    if md5.endswith(".dir"):
        if _valid_tool_digest("md5", md5, allow_dir=True):
            # DVC 3 writes `hash: md5` for plain-bytes member md5s; DVC 2 wrote
            # none and normalised text line endings before hashing members.
            return {"md5": md5}, entry.get("hash") == "md5", True
        return {"md5": md5}, False, False
    # DVC 3 writes `hash: md5` for plain-bytes md5; DVC 2 wrote none and
    # hashed text files with line endings normalised. Malformed non-hex md5 is never comparable.
    comparable = entry.get("hash") == "md5" and _valid_tool_digest("md5", md5, allow_dir=False)
    return {"md5": md5}, comparable, False


def _safe_member_relpath(raw: Any) -> str | None:
    """Validate a member relpath inside a DVC .dir manifest."""
    if not isinstance(raw, str) or not raw or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return None
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return raw


def _strict_child_path(candidate: str, parent_dir: str) -> bool:
    cand_parts = candidate.split("/")
    dir_parts = parent_dir.split("/")
    return len(cand_parts) > len(dir_parts) and cand_parts[:len(dir_parts)] == dir_parts


def _dvc_dir_digest_matches(entries: list[dict[str, str]], expected_md5: str) -> bool:
    """Whether ``entries`` serializes under DVC's .dir JSON format to ``expected_md5``."""
    by_rel = sorted(entries, key=lambda e: e["relpath"])
    by_parts = sorted(entries, key=lambda e: tuple(e["relpath"].split("/")))
    orders = [by_rel] if by_rel == by_parts else [by_rel, by_parts]
    has_non_ascii = any(not e["relpath"].isascii() for e in by_rel)
    ascii_modes = (True, False) if has_non_ascii else (True,)
    for ordered in orders:
        for ensure_ascii in ascii_modes:
            for separators in (None, (",", ":")):
                try:
                    payload = json.dumps(
                        ordered,
                        sort_keys=True,
                        ensure_ascii=ensure_ascii,
                        separators=separators,
                    ).encode("utf-8")
                except UnicodeEncodeError:
                    return False
                if hashlib.md5(payload).hexdigest() == expected_md5:
                    return True
    return False


def _read_regular_bounded(path: Path, max_bytes: int) -> bytes | None:
    """Read a non-symlink regular file up to ``max_bytes`` without blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_verified_dvc_dir_cache(root: Path, expected_md5: str) -> list[tuple[str, str]] | None:
    """Return ``[(member_relpath, member_md5), ...]`` from a verified local `.dvc/cache` .dir file."""
    candidates = (
        f".dvc/cache/files/md5/{expected_md5[:2]}/{expected_md5[2:]}.dir",
        f".dvc/cache/{expected_md5[:2]}/{expected_md5[2:]}.dir",
    )
    for cache_rel in candidates:
        if _linked(root, cache_rel):
            continue
        raw = _read_regular_bounded(root / cache_rel, _MAX_DIR_MANIFEST_BYTES)
        if raw is None or hashlib.md5(raw).hexdigest() != expected_md5:
            continue
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(doc, list) or len(doc) > _MAX_DIR_MEMBERS:
            continue
        parsed: list[tuple[str, str]] = []
        seen_paths: set[str] = set()
        valid = True
        for item in doc:
            if not isinstance(item, dict):
                valid = False
                break
            relpath = _safe_member_relpath(item.get("relpath"))
            m_md5 = item.get("md5")
            if (relpath is None or relpath in seen_paths
                    or not isinstance(m_md5, str)
                    or not _valid_tool_digest("md5", m_md5, allow_dir=False)):
                valid = False
                break
            seen_paths.add(relpath)
            parsed.append((relpath, m_md5.lower()))
        if valid:
            parsed.sort(key=lambda kv: kv[0])
            return parsed
    return None


_MAX_DVCIGNORE_BYTES = 64 * 1024
_MAX_DVCIGNORE_RULES = 500


def _validate_glob_segment(seg: str) -> bool:
    """Validate one supported `.dvcignore` path segment (no nested/unclosed `[`)."""
    if not seg or "\x00" in seg or "\\" in seg:
        return False
    if "**" in seg and seg != "**":
        return False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "[":
            j = i + 1
            if j < n and seg[j] in ("!", "^"):
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                if seg[j] == "[":
                    return False
                j += 1
            if j >= n:
                return False
            i = j + 1
        elif ch == "]":
            return False
        else:
            i += 1
    return True


def _match_char_class(pat: str, start: int, ch: str) -> tuple[bool, int]:
    """Match a validated `[...]` class starting at ``start`` against ``ch``."""
    j = start + 1
    negate = False
    if j < len(pat) and pat[j] in ("!", "^"):
        negate = True
        j += 1
    matched = False
    first = True
    while j < len(pat) and (first or pat[j] != "]"):
        first = False
        c = pat[j]
        if j + 2 < len(pat) and pat[j + 1] == "-" and pat[j + 2] != "]":
            lo, hi = c, pat[j + 2]
            if lo <= ch <= hi:
                matched = True
            j += 3
        else:
            if ch == c:
                matched = True
            j += 1
    return (not matched if negate else matched), j + 1


def _glob_match_segment(pat: str, text: str) -> bool:
    """Linear-space, worst-case O(|pat| * |text|) single-segment glob matcher."""
    pi = 0
    ti = 0
    star_pi = -1
    star_ti = -1
    pn = len(pat)
    tn = len(text)
    while ti < tn:
        if pi < pn and pat[pi] == "*":
            star_pi = pi
            star_ti = ti
            pi += 1
        elif pi < pn and pat[pi] == "?":
            pi += 1
            ti += 1
        elif pi < pn and pat[pi] == "[":
            ok, next_pi = _match_char_class(pat, pi, text[ti])
            if ok:
                pi = next_pi
                ti += 1
            elif star_pi != -1:
                star_ti += 1
                ti = star_ti
                pi = star_pi + 1
            else:
                return False
        elif pi < pn and pat[pi] == text[ti]:
            pi += 1
            ti += 1
        elif star_pi != -1:
            star_ti += 1
            ti = star_ti
            pi = star_pi + 1
        else:
            return False
    while pi < pn and pat[pi] == "*":
        pi += 1
    return pi == pn


def _glob_match_segments(pat_segs: tuple[str, ...], path_segs: tuple[str, ...]) -> bool:
    """Two-pointer segment matcher supporting whole-segment ``**`` wildcards."""
    pi = 0
    si = 0
    dstar_pi = -1
    dstar_si = -1
    pn = len(pat_segs)
    sn = len(path_segs)
    while si < sn:
        if pi < pn and pat_segs[pi] == "**":
            dstar_pi = pi
            dstar_si = si
            pi += 1
        elif pi < pn and _glob_match_segment(pat_segs[pi], path_segs[si]):
            pi += 1
            si += 1
        elif dstar_pi != -1:
            dstar_si += 1
            si = dstar_si
            pi = dstar_pi + 1
        else:
            return False
    while pi < pn and pat_segs[pi] == "**":
        pi += 1
    return pi == pn


class DvcIgnoreSpec:
    """Compiled ancestor `.dvcignore` rules for a directory walk.

    Supports standard gitwildmatch ignore patterns (comments, blank lines,
    trailing `/` for directory-only rules, leading `/` anchoring, whole-segment
    `**`, and `*`/`?`/`[...]` segment globs). Unsupported constructs (such as
    `!` negation or backslash escapes) fail closed at load time.
    """

    def __init__(self, rules: tuple[tuple[str, tuple[str, ...], bool], ...]) -> None:
        # Each rule is `(base_rel, normalized_pat_segs, dir_only)`.
        self._rules = rules

    def is_ignored(self, repo_rel: str, *, is_dir: bool) -> bool:
        """Return True iff ``repo_rel`` (POSIX repo-relative path) is ignored."""
        if not self._rules:
            return False
        for base_rel, pat_segs, dir_only in self._rules:
            if dir_only and not is_dir:
                continue
            if base_rel:
                prefix = base_rel + "/"
                if not repo_rel.startswith(prefix):
                    continue
                rel = repo_rel[len(prefix):]
            else:
                rel = repo_rel
            if not rel:
                continue
            if _glob_match_segments(pat_segs, tuple(rel.split("/"))):
                return True
        return False


_EMPTY_DVCIGNORE = DvcIgnoreSpec(())


def _parse_dvcignore_text(
    text: str, base_rel: str, *, remaining_budget: int
) -> tuple[list[tuple[str, tuple[str, ...], bool]] | None, str | None]:
    if "\x00" in text:
        return None, "dvcignore-invalid"
    rules: list[tuple[str, tuple[str, ...], bool]] = []
    for raw_line in text.splitlines():
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line or not line.strip() or line.startswith("#"):
            continue
        # Fail closed on ANY leading or trailing whitespace (including Unicode
        # whitespace like U+00A0, since Python/DVC's `str.strip()` strips all
        # Unicode whitespace and honors indented `!negation`), negation, and escapes.
        if line != line.strip() or line.startswith("!") or "\\" in line:
            return None, "dvcignore-unsupported"
        if len(rules) >= remaining_budget:
            return None, "dvcignore-too-large"
        dir_only = line.endswith("/")
        body = line[:-1] if dir_only else line
        if not body:
            return None, "dvcignore-unsupported"
        anchored = body.startswith("/")
        if anchored:
            body = body[1:]
        if not body or "//" in body or body.endswith("/"):
            return None, "dvcignore-unsupported"
        raw_segs = body.split("/")
        if any(s in (".", "..") or not _validate_glob_segment(s) for s in raw_segs):
            return None, "dvcignore-unsupported"
        if len(raw_segs) == 1 and not anchored and raw_segs[0] != "**":
            norm_segs: list[str] = ["**", raw_segs[0]]
        else:
            norm_segs = []
            for s in raw_segs:
                if s == "**" and norm_segs and norm_segs[-1] == "**":
                    continue
                norm_segs.append(s)
            # In gitwildmatch/gitignore, a trailing `/**` (e.g. `foo/bar/**`)
            # matches everything *inside* `foo/bar` (at least one child segment),
            # never `foo/bar` itself (especially not a regular file `foo/bar`).
            if len(norm_segs) >= 2 and norm_segs[-1] == "**":
                norm_segs[-1] = "*"
                norm_segs.append("**")
        rules.append((base_rel, tuple(norm_segs), dir_only))
    return rules, None


def _read_regular_bounded_with_identity(
    path: Path, max_bytes: int
) -> tuple[bytes, tuple[int, int, int, int, int], str] | None:
    """Atomically read a non-symlink regular file up to ``max_bytes`` with stable identity + SHA-256."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
        after = os.fstat(fd)
        on_path = os.lstat(path)
    except OSError:
        return None
    finally:
        os.close(fd)
    ident = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
    after_ident = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    path_ident = (
        on_path.st_dev,
        on_path.st_ino,
        on_path.st_size,
        on_path.st_mtime_ns,
        on_path.st_ctime_ns,
    )
    if not stat.S_ISREG(on_path.st_mode) or ident != after_ident or ident != path_ident:
        return None
    raw = b"".join(chunks)
    return raw, ident, hashlib.sha256(raw).hexdigest()


def load_dvcignore_for_dir_with_probes(
    root: Path, dir_rel: str
) -> tuple[
    DvcIgnoreSpec | None,
    str | None,
    list[tuple[str, str, tuple[int, int, int, int, int] | None, str | None]],
]:
    """Load ancestor `.dvcignore` files strictly above ``dir_rel`` and return snapshot probes.

    Each probe is ``(ign_rel, "absent", None, None)`` or
    ``(ign_rel, "regular", ident_tuple, sha256_hex)`` so callers with a
    ``SnapshotRegistry`` can bind every consulted `.dvcignore` (present or
    absent) to the claim's snapshot consistency check.
    """
    parts = [p for p in dir_rel.split("/") if p]
    ancestors = [""] + ["/".join(parts[:i]) for i in range(1, len(parts))]
    all_rules: list[tuple[str, tuple[str, ...], bool]] = []
    probes: list[tuple[str, str, tuple[int, int, int, int, int] | None, str | None]] = []
    for base_rel in ancestors:
        ign_rel = f"{base_rel}/.dvcignore" if base_rel else ".dvcignore"
        if _linked(root, ign_rel):
            return None, "dvcignore-linked", probes
        ign_path = root / ign_rel
        try:
            st = os.lstat(ign_path)
        except FileNotFoundError:
            probes.append((ign_rel, "absent", None, None))
            continue
        except OSError:
            return None, "dvcignore-unreadable", probes
        if stat.S_ISLNK(st.st_mode):
            return None, "dvcignore-linked", probes
        if not stat.S_ISREG(st.st_mode):
            return None, "dvcignore-unreadable", probes
        if base_rel and all_rules:
            higher_spec = DvcIgnoreSpec(tuple(all_rules))
            base_parts = base_rel.split("/")
            if higher_spec.is_ignored(ign_rel, is_dir=False) or any(
                higher_spec.is_ignored("/".join(base_parts[:k]), is_dir=True)
                for k in range(1, len(base_parts) + 1)
            ):
                return None, "dvcignore-shadowed", probes
        read_res = _read_regular_bounded_with_identity(ign_path, _MAX_DVCIGNORE_BYTES)
        if read_res is None:
            return None, "dvcignore-unreadable", probes
        raw, ident, sha_hex = read_res
        probes.append((ign_rel, "regular", ident, sha_hex))
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None, "dvcignore-invalid", probes
        parsed, err = _parse_dvcignore_text(
            text, base_rel, remaining_budget=_MAX_DVCIGNORE_RULES - len(all_rules)
        )
        if err is not None or parsed is None:
            return None, err or "dvcignore-unsupported", probes
        all_rules.extend(parsed)
    return (DvcIgnoreSpec(tuple(all_rules)) if all_rules else _EMPTY_DVCIGNORE), None, probes


def load_dvcignore_for_dir(
    root: Path, dir_rel: str
) -> tuple[DvcIgnoreSpec | None, str | None]:
    """Load ancestor `.dvcignore` files strictly above ``dir_rel``.

    Returns ``(DvcIgnoreSpec, None)`` on success (empty spec when no ancestor
    `.dvcignore` exists), or ``(None, err_reason)`` fail-closed on symlinks,
    irregular/unreadable/oversized files, or unsupported patterns.
    """
    spec, err, _probes = load_dvcignore_for_dir_with_probes(root, dir_rel)
    return spec, err


def _verify_live_dvc_dir_members(
    root: Path,
    hasher: Hasher,
    rel: str,
    expected_md5: str,
    expected_nfiles: int | None,
) -> list[dict[str, Any]] | None:
    """Hash a non-linked live directory and return verified members iff its .dir MD5 matches."""
    dir_path = _real_dir(root, rel)
    if dir_path is None:
        return None
    ignore_spec, ignore_err = load_dvcignore_for_dir(root, rel)
    if ignore_err is not None or ignore_spec is None:
        return None
    walk_failed = False

    def _on_error(_exc: OSError) -> None:
        nonlocal walk_failed
        walk_failed = True

    collected: list[tuple[str, str]] = []
    dirs_queued = 1
    for dirpath, dirnames, filenames in os.walk(dir_path, followlinks=False, onerror=_on_error):
        if walk_failed:
            return None
        if not ignore_spec._rules:
            if dirs_queued + len(dirnames) > _MAX_DIR_MEMBERS:
                return None
            if len(collected) + len(filenames) > _MAX_DIR_MEMBERS:
                return None
        elif len(dirnames) > _MAX_DIR_MEMBERS * 4:
            return None
        dirnames.sort()
        filenames.sort()
        base_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in dirnames:
            full_d = base_dir / dname
            try:
                st_d = os.lstat(full_d)
            except OSError:
                return None
            if stat.S_ISLNK(st_d.st_mode):
                return None
            sub_d = full_d.relative_to(dir_path).as_posix()
            if ignore_spec.is_ignored(f"{rel}/{sub_d}", is_dir=True):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        dirs_queued += len(kept_dirs)
        if dirs_queued > _MAX_DIR_MEMBERS:
            return None
        for fname in filenames:
            if fname == ".dvcignore":
                return None
            full = base_dir / fname
            try:
                if not stat.S_ISREG(os.lstat(full).st_mode):
                    return None
            except OSError:
                return None
            sub_rel = full.relative_to(dir_path).as_posix()
            if _safe_member_relpath(sub_rel) is None:
                return None
            repo_rel = f"{rel}/{sub_rel}"
            if ignore_spec.is_ignored(repo_rel, is_dir=False):
                continue
            if len(collected) >= _MAX_DIR_MEMBERS:
                return None
            collected.append((sub_rel, repo_rel))
    if walk_failed:
        return None
    if expected_nfiles is not None and len(collected) != expected_nfiles:
        return None
    manifest_entries: list[dict[str, str]] = []
    members: list[dict[str, Any]] = []
    for sub_rel, repo_rel in collected:
        seen = hasher.file(repo_rel)
        if seen.get("status") != "hashed":
            return None
        manifest_entries.append({"md5": seen["md5"], "relpath": sub_rel})
        members.append({
            "path": repo_rel,
            "sha256": seen["sha256"],
            "size_bytes": seen["size"],
            "hash_status": "matches-run",
            "tool_hash": {"md5": seen["md5"]},
        })
    if not _dvc_dir_digest_matches(manifest_entries, expected_md5):
        return None
    members.sort(key=lambda m: m["path"])
    return members


def _dvc_dir_members(
    root: Path,
    hasher: Hasher,
    rel: str,
    tool_hash: dict[str, str],
    comparable: bool,
    nfiles: Any,
) -> list[dict[str, Any]] | None:
    """Return cryptographically verified member entries for a DVC `.dir` output/input, or None."""
    if not comparable:
        return None
    md5_val = tool_hash.get("md5")
    if not isinstance(md5_val, str) or not md5_val.endswith(".dir") \
            or not _valid_tool_digest("md5", md5_val, allow_dir=True):
        return None
    expected_md5 = md5_val[:-4].lower()
    cached = _read_verified_dvc_dir_cache(root, expected_md5)
    if cached is not None:
        members: list[dict[str, Any]] = []
        for sub_rel, m_md5 in cached:
            entry = _file_entry(hasher, rel, sub_rel, {"md5": m_md5}, comparable=True)
            if not isinstance(entry.get("path"), str) or not _strict_child_path(entry["path"], rel):
                return None
            members.append(entry)
        members.sort(key=lambda m: m["path"])
        return members
    expected_nfiles = (
        nfiles if isinstance(nfiles, int) and not isinstance(nfiles, bool) and nfiles >= 0 else None
    )
    return _verify_live_dvc_dir_members(root, hasher, rel, expected_md5, expected_nfiles)


_MISSING = object()


def _lookup(tree: Any, dotted: str) -> Any:
    """``a.b.c`` in nested mappings, as DVC names a parameter."""
    if not isinstance(dotted, str):
        return _MISSING
    node = tree
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


_MAX_PARAM_DEPTH = 64
_MAX_PARAM_NODES = 10_000
_MAX_PARAM_BYTES = 256 * 1024


def _canonical_param_value(
    val: Any,
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
    _budget: list[int] | None = None,
    _byte_budget: list[int] | None = None,
) -> Any:
    """Type-tagged deterministic representation of a YAML parameter value.

    Raises ``ValueError`` on cyclic (YAML anchor/alias), overly deep, or
    exponentially/memory-amplifying alias-DAG structures.
    """
    if _depth > _MAX_PARAM_DEPTH:
        raise ValueError("parameter nesting depth exceeded")
    budget = _budget if _budget is not None else [_MAX_PARAM_NODES]
    byte_budget = _byte_budget if _byte_budget is not None else [_MAX_PARAM_BYTES]
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError("parameter node budget exceeded")

    def _charge(n_bytes: int) -> None:
        byte_budget[0] -= n_bytes
        if byte_budget[0] < 0:
            raise ValueError("parameter serialized size budget exceeded")

    if val is None:
        _charge(8)
        return ["null"]
    if isinstance(val, bool):
        _charge(16)
        return ["bool", val]
    if isinstance(val, int):
        _charge(16 + len(str(val)))
        return ["int", val]
    if isinstance(val, float):
        rep = repr(val)
        _charge(16 + len(rep))
        return ["float", rep]
    if isinstance(val, str):
        _charge(16 + len(json.dumps(val)))
        return ["str", val]
    if isinstance(val, list):
        seen = _seen if _seen is not None else set()
        oid = id(val)
        if oid in seen:
            raise ValueError("cyclic parameter list")
        seen.add(oid)
        _charge(16)
        try:
            return [
                "list",
                [
                    _canonical_param_value(
                        v, _seen=seen, _depth=_depth + 1, _budget=budget, _byte_budget=byte_budget
                    )
                    for v in val
                ],
            ]
        finally:
            seen.discard(oid)
    if isinstance(val, dict):
        seen = _seen if _seen is not None else set()
        oid = id(val)
        if oid in seen:
            raise ValueError("cyclic parameter mapping")
        seen.add(oid)
        _charge(16)
        try:
            items = [
                (
                    _canonical_param_value(
                        k, _seen=seen, _depth=_depth + 1, _budget=budget, _byte_budget=byte_budget
                    ),
                    _canonical_param_value(
                        v, _seen=seen, _depth=_depth + 1, _budget=budget, _byte_budget=byte_budget
                    ),
                )
                for k, v in val.items()
            ]
            items.sort(key=lambda kv: json.dumps(kv[0], separators=(",", ":")))
            return ["dict", items]
        finally:
            seen.discard(oid)
    other_s = str(val)
    _charge(24 + len(type(val).__name__) + len(other_s.encode("utf-8", errors="replace")))
    return ["other", type(val).__name__, other_s]


def params_equal(a: Any, b: Any) -> bool:
    """Strict type-preserving parameter equality (``1 != 1.0``, ``True != 1``).

    Raises ``ValueError`` on cyclic or overly deep YAML structures.
    """
    return _canonical_param_value(a) == _canonical_param_value(b)


def params_fingerprint(tracked: dict[str, Any]) -> str:
    """Privacy-preserving canonical SHA-256 of DVC-tracked parameter key/value pairs."""
    payload = json.dumps(_canonical_param_value(tracked), separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_PARAM_BYTES:
        raise ValueError("parameter serialized size budget exceeded")
    return hashlib.sha256(payload).hexdigest()


def _params_entry(root: Path, base: str, raw: str, tracked: Any,
                  load: Callable[[str], Any], *, unresolved: bool) -> dict[str, Any]:
    """A parameter file as an input: no hash, and ``params-match`` when every
    value the lock tracked for it is still in the file, else
    ``params-changed`` (or why the file could not be read)."""
    entry: dict[str, Any] = {"path": raw, "sha256": None, "size_bytes": None}
    if unresolved:
        entry["hash_status"] = "unresolved"
        return entry
    rel, status = _repo_path(root, base, raw)
    if rel is None:
        entry["hash_status"] = status
        return entry
    entry["path"] = rel
    if _linked(root, rel):
        entry["hash_status"] = "linked"
        return entry
    path = root / rel
    if not path.is_file():
        entry["hash_status"] = "missing" if not path.exists() else "unreadable"
        return entry
    try:
        current = load(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - not YAML or JSON (a .py or .toml file)
        entry["hash_status"] = "unreadable"
        return entry
    if not isinstance(tracked, dict) or not all(isinstance(k, str) for k in tracked):
        entry["hash_status"] = "unreadable"
        return entry
    try:
        fp = params_fingerprint(tracked)
        same = all(
            (cur_val := _lookup(current, key)) is not _MISSING and params_equal(cur_val, value)
            for key, value in tracked.items()
        )
    except (ValueError, RecursionError):
        entry["hash_status"] = "unreadable"
        return entry
    entry["hash_status"] = "params-match" if same else "params-changed"
    # Privacy-preserving canonical fingerprint of the tracked key/value pairs (no values copied)
    # so downstream verifiers can bind live dvc.lock params to this exact export.
    entry["params_sha256"] = fp
    return entry


def _dvc_steps(root: Path, hasher: Hasher,
               warnings: list[str]) -> tuple[list[dict], set[str], set[str]]:
    """(steps, workflows whose lock was read, workflows that exist)."""
    load = _yaml_loader()
    workflow_files = _dvc_workflow_files(root)
    if workflow_files and load is None:
        raise ExportError("no YAML parser: run this with the Python DVC is installed in "
                          "(it provides ruamel.yaml)")
    steps: list[dict[str, Any]] = []
    read: set[str] = set()
    for workflow in workflow_files:
        folder = posixpath.dirname(workflow)
        lock_rel = posixpath.join(folder, "dvc.lock") if folder else "dvc.lock"
        lock_path = root / lock_rel
        if not lock_path.is_file() or _linked(root, lock_rel):
            continue  # nothing has run, or no lock to trust: recorded steps stay
        try:
            definition = load((root / workflow).read_text(encoding="utf-8")) or {}
            lock = load(lock_path.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001 - any parser error
            raise ExportError(f"cannot read {workflow} or its dvc.lock ({type(exc).__name__})")
        stages = definition.get("stages") if isinstance(definition, dict) else None
        locked = lock.get("stages") if isinstance(lock, dict) else None
        if not isinstance(stages, dict) or not isinstance(locked, dict):
            warnings.append(f"{workflow}: no stages; its recorded steps are kept")
            continue
        read.add(workflow)
        for name, entry in sorted(locked.items(), key=lambda kv: str(kv[0])):
            base_name = str(name).split("@", 1)[0]
            stage = stages.get(base_name)
            if not isinstance(stage, dict) or not isinstance(entry, dict):
                warnings.append(f"{workflow}: locked stage {name} is not in dvc.yaml; skipped")
                continue
            body = stage.get("do") if isinstance(stage.get("do"), dict) else stage
            wdir = body.get("wdir", ".")
            step_warnings: list[str] = []
            unresolved = not isinstance(wdir, str) or "${" in wdir
            if unresolved:
                step_warnings.append("wdir-unresolved")
                base = folder
            else:
                base = posixpath.normpath(posixpath.join(folder, wdir))
                base = "" if base == "." else base
                if posixpath.isabs(base) or base == ".." or base.startswith("../"):
                    step_warnings.append("wdir-outside-repository")
            step: dict[str, Any] = {
                "step_id": f"dvc:{workflow}:{name}", "tool": "dvc", "step": str(name),
                "workflow_file": workflow, "inputs": [], "outputs": [],
            }
            for direction, key in (("inputs", "deps"), ("outputs", "outs")):
                for item in entry.get(key) or []:
                    if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                        continue
                    tool_hash, comparable, is_dir = _lock_hash(item)
                    if is_dir:
                        rel, status = (None, "unresolved") if unresolved else \
                            _repo_path(root, base, item["path"])
                        if rel is not None and _linked(root, rel):
                            status = "linked"
                        dir_entry: dict[str, Any] = {
                            "path": rel or item["path"], "sha256": None, "size_bytes": None,
                            "hash_status": status or "directory", "tool_hash": tool_hash}
                        if rel is not None and status is None and tool_hash is not None:
                            members = _dvc_dir_members(
                                root, hasher, rel, tool_hash, comparable, item.get("nfiles"))
                            if members is not None:
                                dir_entry["members"] = members
                        step[direction].append(dir_entry)
                        continue
                    step[direction].append(_file_entry(hasher, base, item["path"], tool_hash,
                                                       comparable=comparable,
                                                       unresolved=unresolved))
            # Parameter files: DVC tracks chosen keys, not the bytes (one file
            # may serve many stages, each reading other keys), so the file
            # gets no hash, only whether the tracked values still match.
            # Values are not copied.
            params = entry.get("params")
            if isinstance(params, dict):
                for params_file, tracked_val in sorted(params.items(), key=lambda kv: str(kv[0])):
                    if isinstance(params_file, str):
                        step["inputs"].append(_params_entry(root, base, params_file,
                                                            tracked_val, load,
                                                            unresolved=unresolved))
            if step_warnings:
                step["warnings"] = step_warnings
            step["analysis"] = _group_of(step)
            steps.append(step)
    return steps, read, set(workflow_files)


# --------------------------------------------------------------------------
# Snakemake


def _b64_tree(
    folder: Path,
    warnings: list[str],
    *,
    skipped_names: set[str] | None = None,
) -> Iterator[tuple[str, Path]]:
    """(decoded name, file) for every record Snakemake keeps in ``folder``.
    Snakemake names a record by the urlsafe base64 of its output path, split
    into ``@``-prefixed folders when longer than a file name may be."""
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames.sort()
        parts = Path(dirpath).relative_to(folder).parts
        prefix = "".join(part[1:] for part in parts if part.startswith("@"))
        for filename in sorted(filenames):
            encoded = prefix + filename
            decoded_name: str | None = None
            try:
                decoded_name = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
            except (binascii.Error, UnicodeDecodeError, ValueError):
                decoded_name = None
            full = Path(dirpath) / filename
            if full.is_symlink():
                warnings.append(f"linked Snakemake record {filename}; skipped")
                if skipped_names is not None and decoded_name is not None:
                    skipped_names.add(decoded_name)
                continue
            if decoded_name is None:
                warnings.append(f"unreadable Snakemake record {filename}; skipped")
                continue
            yield decoded_name, full


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _parse_snakemake_sha256(val: Any) -> tuple[str | None, bool]:
    """Return ``(normalized_lower_hex64_or_None, is_malformed)`` for a Snakemake
    `input_checksums` value.

    Accepts Snakemake's `sha256:<64-hex>` format AND legacy unprefixed `<64-hex>` format;
    marks non-strings or invalid digests as malformed so they never shadow a sibling's
    valid mismatching digest [R25-P2-3].
    """
    if not isinstance(val, str):
        return None, True
    s = val.strip()
    dig = s[len("sha256:"):] if s.startswith("sha256:") else s
    if len(dig) == 64 and all(c in _HEX_CHARS for c in dig):
        return dig.lower(), False
    return None, True


def _snakemake_steps(
    root: Path,
    hasher: Hasher,
    warnings: list[str],
    *,
    incomplete_meta: set[str] | None = None,
    corrupted_outputs: set[str] | None = None,
) -> list[dict]:
    meta = _real_dir(root, ".snakemake/metadata")
    if meta is None:
        warnings.append("no .snakemake/metadata: nothing has run in this checkout, or "
                        "Snakemake keeps its records elsewhere (--persistence-backend, "
                        "--directory); nothing exported")
        return []
    incomplete_dir = _real_dir(root, ".snakemake/incomplete")
    incomplete_skipped: set[str] = set()
    incomplete = (
        {name for name, _ in _b64_tree(incomplete_dir, warnings, skipped_names=incomplete_skipped)}
        | incomplete_skipped
    ) if incomplete_dir else set()
    jobs: dict[tuple, dict[str, Any]] = {}
    skipped_meta_names: set[str] = set()
    for output, path in _b64_tree(meta, warnings, skipped_names=skipped_meta_names):
        rel, _ = _repo_path(root, "", output)
        try:
            body = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            warnings.append(f"unreadable Snakemake record for {output}; skipped")
            if corrupted_outputs is not None and rel is not None:
                corrupted_outputs.add(rel)
            continue
        if not isinstance(body, dict) or not isinstance(body.get("rule"), str):
            if corrupted_outputs is not None and rel is not None:
                corrupted_outputs.add(rel)
            continue
        if rel is None:
            continue  # not a repository file
        # [R24-P2-1 + R25-P2-2 + R26-P2-3] Group EVERY output of a job BEFORE checking `incomplete`
        # or malformed fields. Normalize non-scalar `job_hash`/`shellcmd`, track missing/null
        # `job_hash` in `corrupted_outputs` so a damaged sibling cannot split a recorded
        # multi-output job, and group valid-`job_hash` siblings by `(rule, job_hash)` so a mutated
        # `shellcmd` on one sibling skips the whole job rather than splitting it.
        raw_jh = body.get("job_hash")
        raw_sc = body.get("shellcmd")
        jh_valid = (isinstance(raw_jh, int) and not isinstance(raw_jh, bool)) or (
            isinstance(raw_jh, str) and bool(raw_jh.strip())
        )
        jh_missing = raw_jh is None
        sc_scalar = isinstance(raw_sc, (type(None), str))
        sc_key = raw_sc if sc_scalar else json.dumps(raw_sc, sort_keys=True)
        if jh_valid:
            key = (body["rule"], "jh", raw_jh)
        elif jh_missing:
            key = (body["rule"], "no_jh", sc_key)
        else:
            key = (body["rule"], "bad_jh", json.dumps(raw_jh, sort_keys=True), sc_key)
        job = jobs.setdefault(
            key, {"body": body, "outputs": [], "skip": False, "shellcmds": set(), "missing_jh": False}
        )
        job["outputs"].append((output, body))
        if sc_scalar:
            job["shellcmds"].add(raw_sc)
        if not sc_scalar or (not jh_valid and not jh_missing):
            warnings.append(f"malformed Snakemake job_hash/shellcmd for {output}; skipped")
            job["skip"] = True
            if corrupted_outputs is not None:
                corrupted_outputs.add(rel)
            continue
        if jh_missing:
            job["missing_jh"] = True
            if corrupted_outputs is not None:
                corrupted_outputs.add(rel)
            if "job_hash" in body:
                warnings.append(f"null Snakemake job_hash for {output}; skipped")
                job["skip"] = True
                continue
        if len(job["shellcmds"]) > 1:
            warnings.append(f"conflicting Snakemake shellcmd across siblings for {output}; skipped")
            job["skip"] = True
            if corrupted_outputs is not None:
                corrupted_outputs.add(rel)
            continue
        if body.get("incomplete") or output in incomplete:
            job["skip"] = True
            if corrupted_outputs is not None:
                corrupted_outputs.add(rel)
            continue
        # [R19-P2-2 + R20-P2-1] Reject present-but-null/malformed/non-finite timing fields instead
        # of coercing them to None (which would bypass mtime checks and erase recorded drift).
        if "starttime" in body and _finite_float(body.get("starttime")) is None:
            warnings.append(f"malformed Snakemake starttime for {output}; skipped")
            job["skip"] = True
            if corrupted_outputs is not None:
                corrupted_outputs.add(rel)
            continue
        if "endtime" in body and _finite_float(body.get("endtime")) is None:
            warnings.append(f"malformed Snakemake endtime for {output}; skipped")
            job["skip"] = True
            if corrupted_outputs is not None:
                corrupted_outputs.add(rel)
            continue
    if corrupted_outputs is not None:
        for raw_skip in skipped_meta_names:
            rel_skip, _ = _repo_path(root, "", raw_skip)
            if rel_skip is not None:
                corrupted_outputs.add(rel_skip)
    steps = []
    for key_tuple, job in jobs.items():
        rule = key_tuple[0]
        if job.get("skip"):
            if corrupted_outputs is not None:
                for raw_o, _ in job["outputs"]:
                    rel_o, _ = _repo_path(root, "", raw_o)
                    if rel_o is not None:
                        corrupted_outputs.add(rel_o)
            continue
        if not any((root / rel).exists() for raw, _ in job["outputs"]
                   for rel in [_repo_path(root, "", raw)[0]] if rel):
            continue  # every output is gone: a record of nothing here
        body = job["body"]
        # [R24-P2-2] Aggregate `starttime`, `input`, and `input_checksums` across ALL sibling
        # outputs of a multi-output job so a sibling's earlier `starttime` or conflicting
        # `input_checksums` can NEVER be masked by the first output's metadata!
        own_starts = [_finite_float(own.get("starttime")) for _, own in job["outputs"]]
        valid_starts = [s for s in own_starts if s is not None]
        start = min(valid_starts) if valid_starts else None
        starts_consistent = all(s is not None for s in own_starts)

        all_raw_inputs: list[str] = []
        seen_raw_inputs: set[str] = set()
        inputs_consistent = True
        canonical_inputs: list[str] | None = None
        checksums_by_input: dict[str, list[str]] = {}
        checksums_consistent = True
        for _, own in job["outputs"]:
            own_in = own.get("input")
            if own_in is not None and not isinstance(own_in, list):
                warnings.append(f"malformed Snakemake input for rule {rule}; treated as incomplete")
                inputs_consistent = False
            elif not isinstance(own_in, list) or not all(
                isinstance(x, str) and bool(x.strip()) for x in own_in
            ):
                inputs_consistent = False
            else:
                if canonical_inputs is None:
                    canonical_inputs = sorted(own_in)
                elif sorted(own_in) != canonical_inputs:
                    inputs_consistent = False
            if isinstance(own_in, list):
                for item in own_in:
                    if isinstance(item, str) and item.strip() and item not in seen_raw_inputs:
                        seen_raw_inputs.add(item)
                        all_raw_inputs.append(item)
            raw_cs = own.get("input_checksums")
            if raw_cs is not None and not isinstance(raw_cs, dict):
                checksums_consistent = False
            elif isinstance(raw_cs, dict):
                for inp_k, rec_v in raw_cs.items():
                    if not isinstance(inp_k, str):
                        checksums_consistent = False
                        continue
                    dig, is_bad = _parse_snakemake_sha256(rec_v)
                    if is_bad or dig is None:
                        checksums_consistent = False
                        continue
                    bucket = checksums_by_input.setdefault(inp_k, [])
                    if dig not in bucket:
                        bucket.append(dig)

        for dig_list in checksums_by_input.values():
            if len(dig_list) > 1:
                checksums_consistent = False

        inputs = []
        for raw in all_raw_inputs:
            dig_list = checksums_by_input.get(raw) or []
            tool_hash = None
            if len(dig_list) == 1:
                tool_hash = {"sha256": dig_list[0]}
            elif len(dig_list) > 1:
                # Sibling records disagree on this input's digest: prefer a digest that mismatches
                # disk (if any) so confirmed drift is surfaced rather than hidden!
                disk_rel, _ = _repo_path(root, "", raw)
                disk_info = hasher.file(disk_rel) if disk_rel is not None else {}
                disk_sha = disk_info.get("sha256") if isinstance(disk_info, dict) else None
                picked = next(
                    (d for d in dig_list if isinstance(disk_sha, str) and d.lower() != disk_sha.lower()),
                    dig_list[0],
                )
                tool_hash = {"sha256": picked}
            # An input newer than the job's earliest start is not the one it read.
            inputs.append(_file_entry(hasher, "", raw, tool_hash, not_after=start))
        # Snakemake hashes no output; it records each one's own mtime as its
        # end time, so a file newer than that was rewritten after the job.
        outputs = []
        all_ends_valid = True
        for raw, own in job["outputs"]:
            end = _finite_float(own.get("endtime"))
            if end is None:
                all_ends_valid = False
            outputs.append(_file_entry(hasher, "", raw, None, exact_mtime=end))
        paths = sorted(o["path"] for o in outputs)
        ident = paths[0] if len(paths) == 1 else \
            f"{paths[0]}#{hashlib.sha256(chr(0).join(paths).encode()).hexdigest()[:8]}"
        wf_file: str | None = None
        raw_sf = body.get("snakefile")
        if isinstance(raw_sf, str) and raw_sf:
            sf_rel, _ = _repo_path(root, "", raw_sf)
            if sf_rel is not None:
                wf_file = sf_rel
        step = {"step_id": f"snakemake:{rule}:{ident}", "tool": "snakemake", "step": rule,
                "workflow_file": wf_file, "inputs": inputs, "outputs": outputs}
        step["analysis"] = _group_of(step)
        # [R22-P2-6 + R23-P2-3 + R24-P2-2] Require complete, mutually consistent `starttime`,
        # `endtime`, `input`, and `input_checksums` across every output of the job before
        # allowing it to replace a previously recorded step.
        if incomplete_meta is not None:
            if not (starts_consistent and all_ends_valid and inputs_consistent and checksums_consistent):
                incomplete_meta.add(step["step_id"])
        steps.append(step)
    return steps


# --------------------------------------------------------------------------
# Records
#
# One record per thing a step cannot move out of: a DVC workflow file (its
# steps come only from that file and its lock) or a Snakemake rule (its jobs
# carry the rule's name). An export rewrites only its own tool's records,
# each from its own source, and never removes one, so no step moves between
# records, a failure leaves every other record whole, and a checkout that
# cannot see a pipeline (a sparse checkout, a collaborator's rule) leaves
# its record as it was.


def record_path(tool: str, source: str) -> Path:
    """Where the record for one DVC workflow file or Snakemake rule lives,
    relative to the repository root."""
    return RECORD_DIR / tool / f"{urllib.parse.quote(source, safe='')}.json"


def _check_unlinked(root: Path) -> Path:
    """The record folder, refusing any linked component inside the root."""
    living = root / ".living"
    if living.is_symlink() or not living.is_dir():
        raise ExportError(f"{root} is not a Mycelium repository with a real .living/ folder")
    current = root
    for part in RECORD_DIR.parts:
        current = current / part
        if current.is_symlink():
            raise ExportError(f"{current} is a symbolic link; records are only written "
                              "inside the repository")
        if current.exists() and not current.is_dir():
            raise ExportError(f"{current} is not a folder")
    return root / RECORD_DIR


def _load_records(root: Path, tool: str) -> dict[str, dict[str, Any]]:
    """{source: record} for one tool's records."""
    folder = root / RECORD_DIR / tool
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise ExportError(f"{folder} is not a real folder; records are only written "
                          "inside the repository")
    records: dict[str, dict[str, Any]] = {}
    if not folder.is_dir():
        return records
    for path in sorted(folder.iterdir()):
        if not path.name.endswith(".json") or path.name.startswith("."):
            continue
        if path.is_symlink() or not path.is_file():
            raise ExportError(f"{path} is not a regular file; replace or remove it")
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise ExportError(f"cannot read {path} ({type(exc).__name__}); fix or delete it, "
                              "then export again")
        if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or \
                doc.get("tool") != tool or not isinstance(doc.get("source"), str) or \
                not isinstance(doc.get("steps"), list) or \
                root / record_path(tool, doc["source"]) != path:
            raise ExportError(f"{path} is not a {SCHEMA} record for {tool}; fix or delete it")
        records[doc["source"]] = doc
    return records


def _render(
    tool: str,
    source: str,
    steps: list[dict[str, Any]],
    *,
    warnings: list[str] | None = None,
) -> str:
    ordered = []
    for step in sorted(steps, key=lambda s: str(s.get("step_id"))):
        step = dict(step)
        for direction in ("inputs", "outputs"):
            entries = []
            for item in sorted(step.get(direction) or [], key=lambda f: str(f.get("path"))):
                if isinstance(item, dict) and isinstance(item.get("members"), list):
                    item = dict(item)
                    item["members"] = sorted(
                        item["members"], key=lambda m: str(m.get("path") if isinstance(m, dict) else ""))
                entries.append(item)
            step[direction] = entries
        ordered.append(step)
    doc = {"schema": SCHEMA, "tool": tool, "source": source, "steps": ordered}
    text = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    if len(text.encode("utf-8")) > _MAX_RECORD_BYTES:
        # Budget the complete serialized record across all directories so downstream
        # readers' 4 MiB per-record cap is never exceeded: drop largest optional
        # `members` lists cleanly (inputs before outputs) until strictly under budget.
        candidates: list[tuple[int, int, str, str, dict[str, Any]]] = []
        for step in ordered:
            step_id = str(step.get("step_id") or "")
            for direction in ("inputs", "outputs"):
                prio = 0 if direction == "inputs" else 1
                for item in step.get(direction) or []:
                    if isinstance(item, dict) and isinstance(item.get("members"), list):
                        est = len(json.dumps(item["members"], indent=2, sort_keys=True).encode("utf-8"))
                        candidates.append((prio, -est, step_id, str(item.get("path") or ""), item))
        candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]))
        for _prio, _neg_est, _step_id, item_path, item in candidates:
            item.pop("members", None)
            if warnings is not None:
                warnings.append(
                    f"{source}: omitted optional directory members for {item_path} "
                    f"to keep record under {_MAX_RECORD_BYTES} bytes"
                )
            text = json.dumps(doc, indent=2, sort_keys=True) + "\n"
            if len(text.encode("utf-8")) <= _MAX_RECORD_BYTES:
                break
    return text


@contextlib.contextmanager
def _export_lock(root: Path) -> Iterator[None]:
    """Serialise exports of one checkout (Snakemake's handler and a DVC
    export can overlap). Without `.mycelium/` or `fcntl`, runs unlocked."""
    state = _real_dir(root, ".mycelium")
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        fcntl = None  # type: ignore[assignment]
    if state is None or fcntl is None:
        yield
        return
    lock_path = state / _LOCK_NAME
    if lock_path.is_symlink():
        raise ExportError(f"{lock_path} is a symbolic link")
    with open(lock_path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _snakemake_rule_steps(
    old: list[dict[str, Any]],
    new: list[dict[str, Any]],
    hasher: Hasher,
    *,
    incomplete_meta: set[str] | None = None,
    corrupted_outputs: set[str] | None = None,
) -> list[dict[str, Any]]:
    """One rule's jobs: a job is known by its set of outputs. A job this
    checkout ran replaces the recorded job with the same outputs only when
    it wrote every one of them as the files now are; otherwise the recorded
    job stays (checked against the files) and the local one is not added
    beside it. Recorded jobs with other outputs always stay."""
    def key(step: dict[str, Any]) -> frozenset[str]:
        return frozenset(_output_paths(step))

    def fresh_job(step: dict[str, Any]) -> bool:
        # Every output still as the job left it; one that is simply gone (a
        # deleted `temp()` output) does not count against it. Also require
        # complete metadata (`starttime`, list `input`, `endtime`), a finite
        # `expected_mtime` on every non-missing output, AND a finite
        # `not_after_mtime` on every non-missing input (with no drifted inputs)
        # so partial/un-timed metadata never overwrites a previously recorded
        # drifted step [R20-P2-1, R21-P2-1, R22-P2-6].
        if incomplete_meta and step.get("step_id") in incomplete_meta:
            return False
        outs = [o for o in (step.get("outputs") or []) if isinstance(o, dict)]
        statuses = {o.get("hash_status") for o in outs}
        if not (bool(statuses & CURRENT) and statuses <= CURRENT | {"missing"}):
            return False
        for o in outs:
            if o.get("hash_status") in CURRENT and _finite_float(o.get("expected_mtime")) is None:
                return False
        for inp in [i for i in (step.get("inputs") or []) if isinstance(i, dict)]:
            ist = inp.get("hash_status")
            if ist == "changed-since-run":
                return False
            if ist in CURRENT and _finite_float(inp.get("not_after_mtime")) is None:
                return False
        return True

    old_steps = [s for s in old if isinstance(s, dict)]
    old_keys = {key(s) for s in old_steps}

    def is_corrupted_split(step: dict[str, Any]) -> bool:
        # [R25-P2-2 + R26-P2-3 + R26-P2-4] If ANY member of a recorded multi-output job had
        # truncated/symlinked/malformed/missing-job_hash metadata, reject strict-subset split
        # fragments BEFORE building `fresh` and `kept` so neither a phantom fragment is added
        # nor a legitimate historical single-output job is deleted!
        if not corrupted_outputs:
            return False
        s_outs = key(step)
        if not s_outs:
            return False
        for o_outs in old_keys:
            if s_outs < o_outs and bool(o_outs & corrupted_outputs):
                return True
        return False

    valid_new = [s for s in new if not is_corrupted_split(s)]
    fresh = {key(s): s for s in valid_new if fresh_job(s)}
    kept = [_reverify(hasher, s) for s in old_steps if key(s) not in fresh]
    kept_keys = {key(s) for s in kept}
    return kept + [s for s in valid_new if key(s) in fresh or key(s) not in kept_keys]


def _tracked(root: Path, rel: Path) -> bool:
    """Whether git tracks ``rel`` (a record a sparse checkout left out).
    Without git, or outside a repository, nothing is tracked."""
    try:
        result = subprocess.run(["git", "-C", str(root), "ls-files", "--", rel.as_posix()],
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def export(root: Path, tool: str) -> list[str]:
    """Export and return report lines. Raises ExportError before any write."""
    _check_unlinked(root)
    with _export_lock(root):
        previous = _load_records(root, tool)
        warnings: list[str] = []
        cache_dir = _real_dir(root, ".dvc/tmp" if tool == "dvc" else ".snakemake")
        hasher = Hasher(root, cache_dir)
        records: dict[str, list[dict[str, Any]]] = {}
        if tool == "dvc":
            new_steps, read, existing = _dvc_steps(root, hasher, warnings)
            for workflow in sorted(read):
                # The lock is the stages that ran; a recorded stage it lacks
                # (an older lock restored, a stage renamed) is kept and
                # checked against the files.
                fresh = [s for s in new_steps if s["workflow_file"] == workflow]
                ids = {s["step_id"] for s in fresh}
                kept = [_reverify(hasher, s) for s in previous.get(workflow, {}).get("steps", [])
                        if isinstance(s, dict) and s.get("step_id") not in ids]
                records[workflow] = kept + fresh
                for step in kept:
                    warnings.append(f"{workflow}: recorded stage {step.get('step')} is not in "
                                    "its dvc.lock (renamed, moved, or an older lock); kept. "
                                    "Delete the record file and export again to retire it")
            for workflow in sorted(set(previous) - existing):
                warnings.append(f"{record_path(tool, workflow)} names {workflow}, which is not "
                                "in this checkout; it is kept (delete it if the pipeline was "
                                "removed)")
        else:
            incomplete_meta: set[str] = set()
            corrupted_outputs: set[str] = set()
            new_steps = _snakemake_steps(
                root,
                hasher,
                warnings,
                incomplete_meta=incomplete_meta,
                corrupted_outputs=corrupted_outputs,
            )
            by_rule: dict[str, list[dict[str, Any]]] = {}
            for step in new_steps:
                by_rule.setdefault(step["step"], []).append(step)
            for rule in sorted(set(by_rule) | set(previous)):
                old = previous.get(rule, {}).get("steps", [])
                records[rule] = _snakemake_rule_steps(
                    old,
                    by_rule.get(rule, []),
                    hasher,
                    incomplete_meta=incomplete_meta,
                    corrupted_outputs=corrupted_outputs,
                )
        report = []
        for source, steps in sorted(records.items()):
            path = root / record_path(tool, source)
            if not path.exists() and _tracked(root, record_path(tool, source)):
                warnings.append(f"{record_path(tool, source)} is tracked by git but not in "
                                "this checkout (a sparse checkout?); not written, so the "
                                "committed record is not replaced")
                continue
            text = _render(tool, source, steps, warnings=warnings)
            if path.exists() and path.read_text(encoding="utf-8") == text:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, text)
            report.append(f"wrote {path.relative_to(root)} ({len(steps)} steps)")
        hasher.save()
    if not report:
        report.append(f"declared steps unchanged ({len(new_steps)} from {tool})")
    return report + [f"warning: {w}" for w in warnings]


def _git_stage(root: Path, stage: int, rel: str) -> dict[str, Any]:
    result = subprocess.run(["git", "-C", str(root), "show", f":{stage}:{rel}"],
                            capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        raise ExportError(f"{rel} has no {'our' if stage == 2 else 'their'} side in git's "
                          "index: resolve only a record git reports as conflicted")
    try:
        doc = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ExportError(f"{'our' if stage == 2 else 'their'} side of {rel} is not JSON")
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or \
            not isinstance(doc.get("steps"), list):
        raise ExportError(f"a side of {rel} is not a {SCHEMA} record")
    return doc


def resolve(root: Path, rels: list[str]) -> list[str]:
    """Settle a merge conflict in records: keep every step either side
    recorded. A step both sides hold keeps this checkout's version; the
    next export checks it against the files either way."""
    _check_unlinked(root)
    report = []
    with _export_lock(root):
        for rel in rels:
            rel = posixpath.normpath(rel.replace(os.sep, "/"))
            parts = rel.split("/")
            if parts[:3] != list(RECORD_DIR.parts) or len(parts) != 5 or \
                    parts[3] not in ("dvc", "snakemake") or not rel.endswith(".json"):
                raise ExportError(f"{rel} is not a declared-step record")
            path = root / rel
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ExportError(f"{path} is not a regular file")
            ours, theirs = _git_stage(root, 2, rel), _git_stage(root, 3, rel)
            tool, source = parts[3], ours.get("source")
            if (ours.get("tool"), theirs.get("tool")) != (tool, tool) or \
                    theirs.get("source") != source or not isinstance(source, str) or \
                    record_path(tool, source).as_posix() != rel:
                raise ExportError(f"the two sides of {rel} are not the same record")
            steps = {s["step_id"]: s for s in theirs["steps"]
                     if isinstance(s, dict) and isinstance(s.get("step_id"), str)}
            steps.update({s["step_id"]: s for s in ours["steps"]
                          if isinstance(s, dict) and isinstance(s.get("step_id"), str)})
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, _render(tool, source, list(steps.values())))
            report.append(f"resolved {rel} ({len(steps)} steps from both sides); "
                          f"run `git add {rel}`, then export again")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="export_declared_steps",
                                     description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path.cwd(),
                        help="repository root (default: the current directory)")
    parser.add_argument("tool", choices=("dvc", "snakemake", "resolve"),
                        help="the tool to export from, or `resolve` for conflicted records")
    parser.add_argument("records", nargs="*", help="for `resolve`: the conflicted records")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_ERROR if exc.code else 0
    if (args.tool == "resolve") != bool(args.records):
        print("export_declared_steps: `resolve` takes the conflicted record paths; "
              "`dvc` and `snakemake` take none", file=sys.stderr)
        return EXIT_ERROR
    try:
        root = Path(os.path.abspath(args.root))
        lines = resolve(root, args.records) if args.tool == "resolve" else \
            export(root, args.tool)
    except ExportError as exc:
        print(f"export_declared_steps: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:
        print(f"export_declared_steps: {exc}; records already written stay, run it again",
              file=sys.stderr)
        return EXIT_ERROR
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
