#!/usr/bin/env python3
"""lineage_index — a project-level content-hash index over Mycelium lineage.

Answers, across sessions, for one checkout:

- which recorded events read the content with hash H;
- which call produced H, and at which path;
- whether a write is still current, or a later recorded write superseded it.

Sources, deduplicated by event and observation identity:

- every lineage manifest in ``.living/log/data-lineage/*.json`` (v1 from
  0.9.7 and earlier, v2 from 0.10.0): events, data commands, skips, and the
  observations each manifest joined. Manifests are project history: their
  repository-relative paths hold across clones and worktrees.
- every observation store in ``<state>/io/obs/**/*.ndjson`` of this
  checkout: Bash observations no event referenced, and edit-tool
  observations, which never reach a manifest. Stores are local evidence; an
  observation naming another checkout (a shared state directory) is ignored.
- every declared-step record in ``.living/log/declared-steps/<tool>/*.json``
  (written by ``export_declared_steps.py`` from Snakemake's or DVC's own
  record). A declared input is a read with ``source: "declared"``. A
  declared output whose hash matches the one observed call that wrote
  those bytes at its path is joined to that write (``declared_steps``: a
  content match, which an event query lists as ``matching_writes``); any
  other is a ``declared`` write which, like an inferred one, never
  supersedes.

Writes come from observations, one set per tool call. Inferred outputs of
calls with no observation are kept as *candidate* writes that never
supersede anything on their own. Reads are always inferred (a hook cannot
see a read); their hashes say how they were taken (``hash_origin``).

Order is asserted only from the observer's call journal (same journal id,
neither interval expired, one call's end before the other's start). Clock
time orders display, never a verdict. A content difference is asserted only
between two known hashes. ``current-in-record`` needs positive proof: every
journaled call since the write is accounted for at its path. A gap the
journal cannot place (an unreadable source, a manifest-only call, a
background job) also makes the status ``unknown``. The disk is checked
separately; the headline is ``current`` only when both agree.

The index is derived state: it is cached per checkout under the shared
state directory, rebuilt incrementally from changed sources on every query,
and never committed. Nothing here runs on the hook path.

Usage::

    lineage_index.py query --hash <sha256> [--json] [--record-only]
    lineage_index.py query --path data/processed/x.csv [--json]
    lineage_index.py query --event <event_id> [--json]
    lineage_index.py build [--json]

Exit codes: 0 answered (whatever the status), 1 nothing recorded for the
selector, 2 bad input.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import posixpath
import re
import shlex
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import io_observer  # noqa: E402

BUILDER_VERSION = 8  # 4: slim overlaps keep their background flag; 5: edits keep single_path;
#                     6: declared-step records; 7: dir members & verified wrapper join;
#                     8: wrapper argv & partial-step verification
DECLARED_SCHEMA = "mycelium.declared_steps.v1"
INDEX_SCHEMA = "mycelium.lineage_index.v1"
QUERY_SCHEMA = "mycelium.lineage_query.v1"
DEFAULT_MAX_BYTES = 4 * 1024**3
_MAX_WRAPPER_BYTES = 256 * 1024
_WRAPPER_SUFFIXES = (".sh", ".bash", ".zsh")
_STEP_TRUNCATED_MARK = "\u2026[truncated]"
LOCK_TIMEOUT_SECONDS = 2.0
MANIFEST_DIR = Path(".living") / "log" / "data-lineage"
DECLARED_DIR = Path(".living") / "log" / "declared-steps"
# How far a declared file's hash is trusted, as the index labels it. Any
# other status (changed since the run, missing, a folder) gives no hash.
_DECLARED_ORIGIN = {"matches-run": "declared-tool-verified", "at-export": "declared-at-export"}
# Statuses whose path is the tool's own spelling, not a repository path.
_DECLARED_NO_PATH = frozenset({"external", "outside-repository", "unresolved"})
_SHA256_CHARS = frozenset("0123456789abcdef")
V2_SCHEMA = "mycelium.data_lineage.manifest.v2"

# Observation statuses that leave the call's file changes unknown.
_GAP_STATUSES = frozenset({"unavailable"})


def _obs_key(host_session_id: Any, observation_id: Any) -> str | None:
    """A call's identity: its observation id within its host session (the
    same tool id in two sessions is two calls)."""
    if not isinstance(observation_id, str) or not observation_id:
        return None
    return f"{host_session_id if isinstance(host_session_id, str) else ''}|{observation_id}"


# --------------------------------------------------------------------------
# Locating sources


def resolve_state_dir(root: Path, explicit: Path | None = None) -> Path:
    """The shared state directory the hooks use for this checkout."""
    if explicit is not None:
        return explicit
    requested = os.environ.get("MYCELIUM_STATE_DIR")
    if requested:
        candidate = Path(requested)
        if not candidate.is_absolute():
            candidate = root / candidate
        real = os.path.realpath(candidate)
        if real.startswith(os.path.realpath(root) + os.sep):
            return Path(real)
    return root / ".mycelium"


def _identity_key(path: Path) -> str | None:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def source_path(root: Path, state_dir: Path, name: str) -> Path:
    kind, _, rest = name.partition(":")
    if kind == "manifest":
        return root / MANIFEST_DIR / rest
    if kind == "declared":
        return root / DECLARED_DIR / rest
    return state_dir / "io" / "obs" / rest


def list_sources(root: Path, state_dir: Path) -> dict[str, str]:
    """{source name: identity key} for every manifest, observation store and
    declared-step record."""
    sources: dict[str, str] = {}

    def listing(path: Path, label: str) -> list[os.DirEntry]:
        # A directory that is absent holds no records; one that cannot be
        # listed may hold any, so it becomes a source that is all gap.
        try:
            return sorted(os.scandir(path), key=lambda e: e.name)
        except FileNotFoundError:
            return []
        except OSError as exc:
            sources[f"unreadable:{label}"] = f"unreadable:{type(exc).__name__}"
            return []

    for entry in listing(root / MANIFEST_DIR, "manifests"):
        if entry.name.endswith(".json") and not entry.name.startswith("."):
            key = _identity_key(Path(entry.path))
            if key:
                sources[f"manifest:{entry.name}"] = key
            else:
                sources[f"unreadable:manifest/{entry.name}"] = "unreadable:irregular"
    declared_linked = any((root / Path(*DECLARED_DIR.parts[:n])).is_symlink()
                          for n in range(1, len(DECLARED_DIR.parts) + 1))
    if declared_linked:
        # Records reached through a link may be another checkout's.
        sources["unreadable:declared-linked"] = "unreadable:linked"
    # One folder per tool (`dvc/`, `snakemake/`), one record per workflow
    # file or rule inside it.
    for tool in [] if declared_linked else listing(root / DECLARED_DIR, "declared"):
        if tool.name.startswith("."):
            continue
        try:
            linked = tool.is_symlink()
            is_dir = tool.is_dir(follow_symlinks=False)
        except OSError:
            linked, is_dir = False, False
        if linked:
            sources["unreadable:declared-linked"] = "unreadable:linked"
            continue
        if not is_dir:
            continue
        for entry in listing(Path(tool.path), f"declared/{tool.name}"):
            if entry.name.endswith(".json") and not entry.name.startswith("."):
                key = _identity_key(Path(entry.path))
                if key:
                    sources[f"declared:{tool.name}/{entry.name}"] = key
                else:
                    sources[f"unreadable:declared/{tool.name}/{entry.name}"] = \
                        "unreadable:irregular"
    for host in listing(state_dir / "io" / "obs", "stores"):
        try:
            is_dir = host.is_dir(follow_symlinks=False)
        except OSError:
            is_dir = False
        if not is_dir:
            sources[f"unreadable:store/{host.name}"] = "unreadable:irregular"
            continue
        for store in listing(Path(host.path), f"store/{host.name}"):
            if store.name.endswith(".ndjson"):
                key = _identity_key(Path(store.path))
                if key:
                    sources[f"store:{host.name}/{store.name}"] = key
                else:
                    sources[f"unreadable:store/{host.name}/{store.name}"] = \
                        "unreadable:irregular"
    return sources


# --------------------------------------------------------------------------
# Paths


def _lexical_under(path: str, base: str) -> str | None:
    if path == base:
        return None
    prefix = base.rstrip(os.sep) + os.sep
    return os.path.relpath(path, base) if path.startswith(prefix) else None


def _frame(raw: Any, rel: Any, record_root: Any, root_real: str,
           *, framed_at_hook: bool = False) -> tuple[str | None, str]:
    """(path key, frame) for a file record.

    v2 records carry `rel_path`; one whose hook refused a frame (a
    symlinked component, a climbing path) is never re-framed here. A v1
    path is made relative to its manifest's recorded root: lexically first,
    then through an alias *above* that root (macOS /var for /private/var).
    A path that cannot be framed keeps its absolute form, marked
    `unresolved`, and is never joined to a repository path.
    """
    if isinstance(rel, str) and rel:
        return rel, "repo"
    if not isinstance(raw, str) or not raw:
        return None, "none"
    if framed_at_hook or ".." in Path(raw).parts or not os.path.isabs(raw):
        return raw, "unresolved"
    lexical = os.path.normpath(raw)
    for base in filter(None, (record_root, root_real)):
        if not isinstance(base, str):
            continue
        for candidate in (os.path.normpath(base), os.path.realpath(base)):
            rel_path = _lexical_under(lexical, candidate)
            if rel_path:
                return rel_path, "repo"
        # An alias above the recorded root: the outermost ancestor of the
        # path that resolves to that root, when both still exist.
        base_real = os.path.realpath(base)
        ancestors = []
        ancestor = lexical
        while True:
            parent = os.path.dirname(ancestor)
            if parent == ancestor:
                break
            ancestors.append(parent)
            ancestor = parent
        for ancestor in reversed(ancestors):
            if os.path.realpath(ancestor) == base_real:
                rel_path = os.path.relpath(lexical, ancestor)
                if rel_path not in (".", "..") and not rel_path.startswith(".." + os.sep):
                    return rel_path, "repo"
                break
    return raw, "unresolved"


# --------------------------------------------------------------------------
# Per-source contributions


def _valid_step_tokens(raw: Any, *, allow_empty: bool) -> list[str] | None:
    """Return a copy of ``raw`` iff it is a list of non-truncated strings."""
    if not isinstance(raw, list) or (not allow_empty and not raw):
        return None
    if not all(isinstance(a, str) and not a.endswith(_STEP_TRUNCATED_MARK) for a in raw):
        return None
    return list(raw)


def _unwrap_canonical_shlex_quote(token: str) -> str:
    """Unwrap ``token`` iff it is the exact canonical ``shlex.quote`` form of one word."""
    if len(token) >= 2 and token[0] == "'" and token[-1] == "'":
        try:
            parts = shlex.split(token, comments=False, posix=True)
        except ValueError:
            return token
        if len(parts) == 1 and shlex.quote(parts[0]) == token:
            return parts[0]
    return token


def _is_supported_shell_bin(token: str) -> bool:
    """Whether ``token`` names ``sh``, ``bash``, or ``zsh`` (raw or canonically shlex-quoted)."""
    if not token or token.endswith("/") or "\x00" in token:
        return False
    unquoted = _unwrap_canonical_shlex_quote(token)
    if not unquoted or unquoted.endswith("/") or "\x00" in unquoted:
        return False
    return os.path.basename(unquoted) in ("sh", "bash", "zsh")


def _argv_script_matches(
    token: str,
    script_rel: str,
    root_real: str,
    *,
    under_shell: bool,
) -> bool:
    """Whether an ``argv`` script operand names ``script_rel`` without contradiction.

    Accepts raw or canonically ``shlex.quote``-wrapped tokens. Rejects empty
    strings, trailing slashes, redacted ``<v>`` components, ``..`` / ``.``
    segments (beyond leading ``./`` on relative paths), and leading ``-``
    when invoked under a shell (``sh``/``bash``/``zsh`` parse it as an option).
    """
    if not token or "\x00" in token:
        return False
    unquoted = _unwrap_canonical_shlex_quote(token)
    if not unquoted or "\x00" in unquoted or unquoted.endswith("/"):
        return False
    if under_shell and unquoted.startswith("-"):
        return False
    if os.path.isabs(unquoted):
        if any(part in (".", "..", "<v>") for part in unquoted.split("/") if part):
            return False
        framed, frame = _frame(unquoted, None, None, root_real)
        return frame == "repo" and framed == script_rel
    rel = unquoted
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or rel.endswith("/"):
        return False
    parts = rel.split("/")
    if any(not part or part in (".", "..", "<v>") for part in parts):
        return False
    script_parts = script_rel.split("/")
    return len(parts) <= len(script_parts) and parts == script_parts[-len(parts):]


def _event_ref(record: dict[str, Any], *, kind: str, manifest: str, session_id: Any,
               ident: str, synthetic: bool) -> dict[str, Any]:
    host_session = record.get("host_session_id") or record.get("observation_session")
    ref = {
        "event_id": ident,
        "kind": kind,
        "manifest": manifest,
        "session_id": session_id,
        "host": record.get("host"),
        "host_session_id": host_session,
        "agent_id": record.get("agent_id"),
        "ts": record.get("ts"),
        "ts_ns": record.get("ts_ns"),
        "script": record.get("script"),
        "bash_exit": record.get("bash_exit"),
        "tool_outcome": record.get("tool_outcome"),
        "observation_id": record.get("observation_id"),
        "observation_status": record.get("observation_status"),
        "call": _obs_key(host_session, record.get("observation_id")),
    }
    script_sha = record.get("script_sha256")
    if isinstance(script_sha, str) and len(script_sha) == 64 \
            and set(script_sha.lower()) <= _SHA256_CHARS:
        ref["script_sha256"] = script_sha.lower()
    if record.get("script_sha256_of") == "sanitized":
        ref["script_sha256_of"] = "sanitized"
    sha_origin = record.get("script_sha256_origin")
    if isinstance(sha_origin, str) and sha_origin:
        ref["script_sha256_origin"] = sha_origin
    call_iso = record.get("call_isolation")
    if call_iso in ("single-stage", "unisolated"):
        ref["call_isolation"] = call_iso
    if "step" in record:
        step_obj = record.get("step")
        if isinstance(step_obj, dict):
            # Per provenance-schema.json, `partial` and `truncated` are only
            # permitted as `const: true` when present; any presence disqualifies.
            step_partial = ("partial" in step_obj) or ("truncated" in step_obj)
            if "script_args" in step_obj:
                sargs = _valid_step_tokens(step_obj.get("script_args"), allow_empty=True)
                if sargs is not None:
                    ref["script_args"] = sargs
                else:
                    step_partial = True
            if "argv" in step_obj:
                sargv = _valid_step_tokens(step_obj.get("argv"), allow_empty=False)
                if sargv is not None:
                    ref["script_argv"] = sargv
                else:
                    step_partial = True
            elif any(k in step_obj for k in ("executable", "interpreter", "wrappers")):
                # Modern runner record missing `argv`: cannot prove no args were passed.
                step_partial = True
            if step_partial:
                ref["script_step_partial"] = True
        elif step_obj is not None:
            ref["script_step_partial"] = True
    if synthetic:
        ref["synthetic"] = True
    return ref


def _read_origin(record: dict[str, Any]) -> str:
    """How a recorded hash was taken. Only a v2 producer's explicit label,
    or an explicit pre-run proof, says; an unlabelled digest (a 0.9.7
    record, even one re-consolidated into a v2 manifest) is `unknown`."""
    if isinstance(record.get("hash_origin"), str):
        return record["hash_origin"]
    if record.get("pre_run_proven") is True:
        return "pre-run-proven"
    return "unknown"


def _empty() -> dict[str, Any]:
    return {"events": [], "reads": [], "candidates": [], "observations": [], "gaps": [],
            "pending_gaps": [], "ends": [], "declared_outputs": [],
            "declared_dir_outputs": []}


def _is_declared_directory_record(file_rec: dict[str, Any]) -> bool:
    """Whether ``file_rec`` represents a declared directory output (not a regular file
    replaced on disk by a directory)."""
    if file_rec.get("hash_status") != "directory":
        return False
    if isinstance(file_rec.get("recorded"), dict):
        return False
    th = file_rec.get("tool_hash")
    if isinstance(th, dict) and th:
        return any(isinstance(v, str) and v.endswith(".dir") for v in th.values())
    return False


def _declared_path(raw: Any) -> str | None:
    """A declared file's repository-relative path, or None for one that is
    absolute, climbs out, or names a URL."""
    if not isinstance(raw, str) or not raw or "://" in raw or os.path.isabs(raw) or "\x00" in raw:
        return None
    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return raw


def _strict_child_path(candidate: str, parent_dir: str) -> bool:
    """Whether normalized repo-relative ``candidate`` lies strictly inside ``parent_dir``."""
    cand_parts = candidate.split("/")
    dir_parts = parent_dir.split("/")
    return len(cand_parts) > len(dir_parts) and cand_parts[:len(dir_parts)] == dir_parts


def _declared_contribution(path: Path, name: str) -> dict[str, Any]:
    """Reads and outputs of the steps a workflow tool ran, as exported."""
    out = _empty()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        out["gaps"].append({"kind": "declared-record-unreadable", "scope": "info",
                            "source": name, "detail": type(exc).__name__})
        return out
    if not isinstance(doc, dict) or doc.get("schema") != DECLARED_SCHEMA or \
            doc.get("tool") not in ("dvc", "snakemake") or \
            not isinstance(doc.get("steps"), list):
        out["gaps"].append({"kind": "declared-record-invalid", "scope": "info",
                            "source": name})
        return out
    def text(value: Any) -> str | None:
        return value if isinstance(value, str) else None

    for step in doc["steps"]:
        if not isinstance(step, dict) or not isinstance(step.get("step_id"), str):
            continue
        ident = f"declared:{step['step_id']}"
        wf_file = text(step.get("workflow_file"))
        tool_name = text(step.get("tool"))
        step_name = text(step.get("step"))
        ref = {
            "event_id": ident, "kind": "declared_step", "manifest": None, "source": name,
            "session_id": None, "host": None, "host_session_id": None, "agent_id": None,
            "ts": None, "ts_ns": None, "script": None, "bash_exit": None,
            "tool_outcome": None, "observation_id": None, "observation_status": None,
            "call": None,
            "workflow": {"tool": tool_name, "step": step_name,
                         "file": wf_file},
            # Every output the step declares, with or without a usable hash
            # (a folder, a file changed since the run).
            "declared_outputs": [],
        }
        out["events"].append(ref)
        for direction in ("inputs", "outputs"):
            files = step.get(direction)
            for file_rec in files if isinstance(files, list) else []:
                if not isinstance(file_rec, dict):
                    continue
                status = text(file_rec.get("hash_status"))
                rel = _declared_path(file_rec.get("path"))
                if rel is None or status is None or status in _DECLARED_NO_PATH:
                    continue
                members = file_rec.get("members") if _is_declared_directory_record(file_rec) else None
                has_verified_members = isinstance(members, list)
                if direction == "outputs":
                    decl_rec: dict[str, Any] = {"path": rel, "hash_status": status}
                    if has_verified_members:
                        decl_rec["members_verified"] = True
                    ref["declared_outputs"].append(decl_rec)
                    if _is_declared_directory_record(file_rec) and not has_verified_members:
                        out["declared_dir_outputs"].append({
                            "event_id": ident, "path": rel,
                        })
                origin = _DECLARED_ORIGIN.get(status)
                digest = file_rec.get("sha256")
                digest = digest if origin and isinstance(digest, str) and len(digest) == 64 \
                    and set(digest) <= _SHA256_CHARS else None
                if direction == "inputs":
                    out["reads"].append({
                        "event_id": ident, "path": rel, "frame": "repo", "sha256": digest,
                        "hash_origin": origin if digest else "unknown",
                        "hash_status": status,
                        "pre_run_proven": None, "source": "declared"})
                elif digest:
                    out["declared_outputs"].append({
                        "event_id": ident, "path": rel, "sha256": digest,
                        "hash_origin": origin, "tool": tool_name,
                        "workflow_file": wf_file, "step": step_name})
                if has_verified_members:
                    for member in members:
                        if not isinstance(member, dict):
                            continue
                        m_status = text(member.get("hash_status"))
                        m_rel = _declared_path(member.get("path"))
                        if (m_rel is None or m_status is None
                                or m_status in _DECLARED_NO_PATH
                                or not _strict_child_path(m_rel, rel)):
                            continue
                        m_origin = _DECLARED_ORIGIN.get(m_status)
                        m_digest = member.get("sha256")
                        m_digest = (
                            m_digest
                            if m_origin and isinstance(m_digest, str) and len(m_digest) == 64
                            and set(m_digest) <= _SHA256_CHARS
                            else None
                        )
                        if direction == "inputs":
                            out["reads"].append({
                                "event_id": ident, "path": m_rel, "frame": "repo",
                                "sha256": m_digest,
                                "hash_origin": m_origin if m_digest else "unknown",
                                "hash_status": m_status,
                                "pre_run_proven": None, "source": "declared",
                                "via_directory": rel})
                        else:
                            ref["declared_outputs"].append({
                                "path": m_rel, "hash_status": m_status,
                                "via_directory": rel})
                            if m_digest:
                                out["declared_outputs"].append({
                                    "event_id": ident, "path": m_rel, "sha256": m_digest,
                                    "hash_origin": m_origin, "tool": tool_name,
                                    "workflow_file": wf_file, "step": step_name,
                                    "via_directory": rel})
    return out


def _manifest_contribution(path: Path, name: str, root_real: str) -> dict[str, Any]:
    out = _empty()
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        out["gaps"].append({"kind": "manifest-unreadable", "scope": "repo", "source": name,
                            "detail": type(exc).__name__})
        return out
    if not isinstance(manifest, dict):
        out["gaps"].append({"kind": "manifest-invalid", "scope": "repo", "source": name,
                            "detail": "not an object"})
        return out
    manifest_root = manifest.get("repo_root") if isinstance(manifest.get("repo_root"),
                                                            str) else None
    session_id = manifest.get("session_id")
    for kind, records in (("analysis", manifest.get("actions")),
                          ("data_command", manifest.get("data_commands"))):
        if records is None:
            continue
        if not isinstance(records, list):
            out["gaps"].append({"kind": "manifest-invalid", "scope": "repo", "source": name,
                                "detail": f"{kind} records are not a list"})
            continue
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                out["gaps"].append({"kind": "manifest-invalid", "scope": "repo",
                                    "source": name, "detail": f"{kind}[{index}]"})
                continue
            ident = record.get("event_id")
            synthetic = not isinstance(ident, str) or not ident
            if synthetic:
                ident = f"v1:{name}#{kind}:{index}"
            ref = _event_ref(record, kind=kind, manifest=name, session_id=session_id,
                             ident=ident, synthetic=synthetic)
            out["events"].append(ref)
            own_root = record.get("repo_root") if isinstance(record.get("repo_root"),
                                                             str) else manifest_root
            foreign = isinstance(own_root, str) and os.path.realpath(own_root) != root_real
            if foreign:
                ref["checkout"] = "foreign"
            raw_script = record.get("script")
            if not foreign and isinstance(raw_script, str) and raw_script:
                if os.path.isabs(raw_script):
                    s_key, s_frame = _frame(raw_script, None, own_root, root_real)
                    if s_frame == "repo" and s_key is not None and _declared_path(s_key) is not None:
                        ref["script_rel"] = s_key
                else:
                    s_key = _declared_path(raw_script)
                    if s_key is not None:
                        ref["script_rel"] = s_key
            if not foreign and ref["call"] is None and \
                    record.get("observation_status") == "unavailable":
                # The observer failed outright for this call (no id): its
                # file changes are unknown, anywhere in the repository.
                out["gaps"].append({"kind": "observation-unavailable", "scope": "repo",
                                    "source": name, "event_id": ident,
                                    "reason": record.get("observation_reason"),
                                    "ts": record.get("ts"), "ts_ns": record.get("ts_ns")})
            record_root = record.get("repo_root") if isinstance(record.get("repo_root"),
                                                                str) else manifest_root
            # A record made in another checkout (a manifest committed from a
            # worktree or a collaborator's clone) still says which content
            # its steps read, but its writes went to that checkout's files:
            # they never enter this checkout's write history.
            effective_root = record.get("repo_root") if isinstance(record.get("repo_root"),
                                                                   str) else manifest_root
            foreign = isinstance(effective_root, str) and \
                os.path.realpath(effective_root) != root_real
            if foreign:
                ref["checkout"] = "foreign"
            for direction in ("inputs", "outputs"):
                files = record.get(direction)
                if not isinstance(files, list):
                    continue
                for file_rec in files:
                    if not isinstance(file_rec, dict):
                        continue
                    key, frame = _frame(file_rec.get("path"), file_rec.get("rel_path"),
                                        record_root, root_real,
                                        framed_at_hook="rel_path" in file_rec)
                    if key is None:
                        continue
                    sha = file_rec.get("sha256") if isinstance(file_rec.get("sha256"),
                                                               str) else None
                    if direction == "inputs":
                        read = {
                            "event_id": ident, "path": key, "frame": frame, "sha256": sha,
                            "hash_origin": _read_origin(file_rec),
                            "hash_status": file_rec.get("hash_status"),
                            "pre_run_proven": file_rec.get("pre_run_proven"),
                            "source": file_rec.get("source"),
                        }
                        if foreign:
                            read["checkout"] = "foreign"
                        out["reads"].append(read)
                    elif not foreign:
                        out["candidates"].append({
                            "event_id": ident, "path": key, "frame": frame, "sha256": sha,
                            "hash_origin": file_rec.get("hash_origin") or "unknown",
                            "call": ref["call"],
                            "observed_change": file_rec.get("observed_change"),
                            "ts": record.get("ts"), "ts_ns": record.get("ts_ns"),
                        })
    observations = manifest.get("observations")
    for observation in observations if isinstance(observations, list) else []:
        if isinstance(observation, dict):
            # A 0.9.7 observation names no checkout; the manifest holding it
            # does, so a collaborator's committed record stays theirs.
            out["observations"].append({"record": _slim_observation(observation), "source": name,
                                        "manifest_root": manifest_root})
    skipped = manifest.get("skipped")
    local_manifest = not isinstance(manifest_root, str) or \
        os.path.realpath(manifest_root) == root_real
    for skip in skipped if isinstance(skipped, list) else []:
        if isinstance(skip, dict) and local_manifest:
            # Reconciled after loading: a skip whose call has an observation
            # with a change list is covered; any other skip is a gap.
            out["pending_gaps"].append({
                "kind": "skip-unreconciled", "scope": "repo", "source": name,
                "reason": skip.get("skip_reason"), "ts": skip.get("ts"),
                "ts_ns": skip.get("ts_ns"),
                "observation_id": skip.get("observation_id"),
                "host_session_id": skip.get("host_session_id")})
    summary = manifest.get("summary") if isinstance(manifest.get("summary"), dict) else {}
    # Reconciled after every source is loaded: a store may hold the record.
    # A collaborator's committed manifest frames its gaps in its own
    # checkout, like its skips: they never cloud this checkout's verdicts.
    for kind, field in (("observation-missing", "observations_missing"),
                        ("call-unresolved", "unresolved_calls")):
        items = summary.get(field) if local_manifest else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str):
                out["pending_gaps"].append({"kind": kind, "scope": "repo", "source": name,
                                            "observation_id": item})
    return out


def _store_contribution(path: Path, name: str) -> dict[str, Any]:
    out = _empty()
    try:
        lines = path.read_bytes().split(b"\n")
    except OSError as exc:
        out["gaps"].append({"kind": "store-unreadable", "scope": "repo", "source": name,
                            "detail": type(exc).__name__})
        return out
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            # A torn or corrupt record may have been an edit or a change
            # list: its evidence is lost, so the gap is recorded.
            out["gaps"].append({"kind": "store-record-unreadable", "scope": "repo",
                                "source": name, "detail": f"line {number}"})
            continue
        if isinstance(record, dict) and record.get("kind") == "background-end":
            # A background job's host-confirmed end, kept in the store so it
            # outlives journal compaction.
            key = _obs_key(record.get("host_session_id"), record.get("observation_id"))
            bound = record.get("journal")
            if key and isinstance(bound, dict) and isinstance(bound.get("post_seq"), int):
                out["ends"].append({"call": key, "journal": bound})
            continue
        if isinstance(record, dict) and record.get("kind") == "observation":
            out["observations"].append({"record": _slim_observation(record), "source": name})
    return out


# The observation fields the index reads. Only these are kept in the cache:
# a 0.9.7 record may carry an unredacted `bash_cmd` (or other text), and the
# index must never copy it into a new file.
_OBSERVATION_FIELDS = ("kind", "version", "observation_id", "host", "host_session_id",
                       "agent_id", "tool", "status", "reason", "outcome", "bash_exit",
                       "observed_at", "repo_root", "journal", "overlapping", "scope",
                       "changes", "single_path")


def _slim_observation(record: dict[str, Any]) -> dict[str, Any]:
    slim = {key: record[key] for key in _OBSERVATION_FIELDS if key in record}
    overlapping = slim.get("overlapping")
    if isinstance(overlapping, list):
        slim["overlapping"] = [{k: o.get(k) for k in ("call", "host", "session", "background")
                                if k in o}
                               for o in overlapping if isinstance(o, dict)]
    return slim


def contribution(root: Path, state_dir: Path, name: str) -> dict[str, Any]:
    root_real = os.path.realpath(root)
    if name == "unreadable:declared-linked":
        out = _empty()
        out["gaps"].append({"kind": "declared-records-linked", "scope": "info", "source": name})
        return out
    if name.startswith("unreadable:"):
        out = _empty()
        out["gaps"].append({"kind": "source-unreadable", "scope": "repo", "source": name})
        return out
    path = source_path(root, state_dir, name)
    if name.startswith("manifest:"):
        return _manifest_contribution(path, name.partition(":")[2], root_real)
    if name.startswith("declared:"):
        return _declared_contribution(path, name)
    return _store_contribution(path, name)


# --------------------------------------------------------------------------
# Verified shell wrapper recognition (Risk Family A/B/C/G)
#
# Narrow, fail-closed grammar for project `run.sh` wrappers (see
# `skills/core/references/workflow-guide.md`). Any construct outside this
# grammar, any disk/hash mismatch, or any uncertain `io_observer.read_shell`
# result returns False so the declared output stays unjoined.

_ASSIGN_NAME_RX = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_IDENT_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DIRNAME_SELF = r"""dirname\s+(?:"\$0"|\$0|"\$\{BASH_SOURCE\[0\]\}"|\$\{BASH_SOURCE\[0\]\}|"\$\{BASH_SOURCE\}"|\$\{BASH_SOURCE\})"""
_DIRNAME_EXPR_RX = re.compile(
    rf"""^"?\$\(\s*(?:cd\s+"?\$\(\s*{_DIRNAME_SELF}\s*\)(?P<sub1>/[^\s"'`$();&|<>]*)?"?\s*&&\s*pwd|{_DIRNAME_SELF})\s*\)(?P<sub2>/[^\s"'`$();&|<>]*)?"?$"""
)
_VAR_DIR_EXPR_RX = re.compile(
    r"""^"?\$(?:\{(?P<v1>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<v2>[A-Za-z_][A-Za-z0-9_]*))(?P<sub>/[^\s"'`$();&|<>]*)?"?$"""
)
_FORBIDDEN_ASSIGN_VARS = frozenset({
    "CDPATH", "IFS", "BASH_ENV", "ENV", "PROMPT_COMMAND",
})
_SAFE_SET_SHORT = frozenset("euEx")
_SAFE_SET_OPTIONS = frozenset({"pipefail", "errexit", "nounset", "errtrace"})
_SAFE_DVC_FORWARDED_ARGS = frozenset({"-f", "--force", "-q", "--quiet", "-v", "--verbose"})
_SAFE_SNAKEMAKE_FORWARDED_ARGS = frozenset({"-f", "--force", "-F", "--forceall"})
_PLUGIN_ROOT_ARG_RX = re.compile(
    r"""^"?(?:\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)/)?\.mycelium/plugin-root"?$"""
)
_EXPORT_SCRIPT_ARG_RX = re.compile(
    r"""^"?(?:\$\(\s*cat\s+"?(?:\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)/)?\.mycelium/plugin-root"?\s*\)|\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)|[^\s"'`$();&|<>]+)/skills/core/scripts/export_declared_steps\.py"?$"""
)
_MAX_PAREN_DEPTH = 16
_DVC_GLOBAL_LONG = {
    "--quiet": False, "--verbose": False, "--help": False, "--version": False,
    "--cd": True, "--wait-for-lock": False, "--cprofile": False, "--cprofile-dump": True,
    "--yappi": False, "--yappi-separate-threads": False, "--viztracer": False,
    "--viztracer-depth": True, "--viztracer-async": False, "--instrument": False,
    "--instrument-open": False, "--pdb": False,
}
_DVC_GLOBAL_SHORT = {"q": False, "v": False, "h": False, "V": False}
_DVC_REPRO_LONG = {
    "--force": False, "--interactive": False, "--single-item": False, "--pipeline": False,
    "--all-pipelines": False, "--recursive": False, "--downstream": False,
    "--force-downstream": False, "--pull": False, "--allow-missing": False, "--dry": False,
    "--keep-going": False, "--ignore-errors": False, "--glob": False, "--no-commit": False,
    "--no-run-cache": False, "--help": False,
}
_DVC_REPRO_SHORT = {"f": False, "i": False, "s": False, "p": False, "P": False,
                    "R": False, "k": False, "h": False}
_DVC_EXP_RUN_LONG = {
    **_DVC_REPRO_LONG, "--name": True, "--set-param": True, "--queue": False,
    "--run-all": False, "--jobs": True, "--temp": False, "--copy-paths": True,
    "--message": True, "--no-hydra": False,
}
_DVC_EXP_RUN_SHORT = {**_DVC_REPRO_SHORT, "n": True, "S": True, "j": True, "C": True, "m": True}
_DVC_GROUP_LONG = {"--quiet": False, "--verbose": False, "--help": False}
_DVC_GROUP_SHORT = {"q": False, "v": False, "h": False}
_SNAKEMAKE_NON_EXEC_LONG = frozenset({
    "--dry-run", "--dryrun", "--help", "--version", "--lint", "--summary",
    "--detailed-summary", "--dag", "--rulegraph", "--filegraph", "--list",
    "--list-rules", "--list-target-rules", "--list-input-changes", "--list-code-changes",
    "--list-params-changes", "--list-untracked", "--touch", "--unlock",
    "--cleanup-metadata", "--cleanup-shadow", "--delete-all-output",
    "--delete-temp-output", "--export-cwl", "--generate-unit-tests", "--report",
    "--archive", "--edit-notebook",
})
_SNAKEMAKE_NON_EXEC_SHORT = frozenset({"n", "h", "v", "l", "S", "D"})


def _read_verified_wrapper(root_real: str, script_rel: str, expected_sha256: str) -> str | None:
    """Read a non-symlink repo shell wrapper iff its live bytes match ``expected_sha256``."""
    if _declared_path(script_rel) is None or not script_rel.lower().endswith(_WRAPPER_SUFFIXES):
        return None
    rel, _ = io_observer.repo_relative_unfollowed(os.path.join(root_real, script_rel), root_real)
    if rel is None:
        return None
    full = os.path.join(root_real, rel)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(full, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_WRAPPER_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, _MAX_WRAPPER_BYTES - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_WRAPPER_BYTES:
                return None
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if b"\x00" in raw or hashlib.sha256(raw).hexdigest() != expected_sha256:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = text.replace("\r\n", "\n")
    if "\r" in text or "\u0085" in text or "\u2028" in text or "\u2029" in text:
        return None
    return text


def _scan_shell_tokens(text: str) -> list[tuple[str, str, str]] | None:
    """Tokenize heredoc-blanked shell text into ``(value, kind, raw)`` tuples.

    ``kind`` is ``'literal'``, ``'argv_pass'``, ``'opaque'``, ``'op'``, or ``'redir'``.
    Returns ``None`` on unterminated quotes/substitutions.
    """
    tokens: list[tuple[str, str, str]] = []
    n = len(text)
    i = 0

    def _scan_dollar_paren(pos: int) -> int:
        # Iterative bounded scan starting right after `$(`; rejects newlines,
        # backticks, `#` comments, and excessive nesting (fails closed).
        stack: list[str | None] = [None]
        while pos < n and stack:
            ch = text[pos]
            if ch in ("\n", "`"):
                return -1
            quote = stack[-1]
            if quote == "'":
                if ch == "'":
                    stack[-1] = None
                pos += 1
            elif quote == '"':
                if ch == "\\" and pos + 1 < n:
                    if text[pos + 1] == "\n":
                        return -1
                    pos += 2
                elif ch == '"':
                    stack[-1] = None
                    pos += 1
                elif ch == "$" and pos + 1 < n and text[pos + 1] == "(":
                    if len(stack) >= _MAX_PAREN_DEPTH:
                        return -1
                    stack.append(None)
                    pos += 2
                else:
                    pos += 1
            else:
                if ch == "\\" and pos + 1 < n:
                    if text[pos + 1] == "\n":
                        return -1
                    pos += 2
                elif ch == "#":
                    return -1
                elif ch in ("'", '"'):
                    stack[-1] = ch
                    pos += 1
                elif ch == "(":
                    if len(stack) >= _MAX_PAREN_DEPTH:
                        return -1
                    stack.append(None)
                    pos += 1
                elif ch == ")":
                    stack.pop()
                    pos += 1
                else:
                    pos += 1
        return pos if not stack else -1

    while i < n:
        ch = text[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
            continue
        if ch == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "\n":
            tokens.append(("\n", "op", "\n"))
            i += 1
            continue
        if ch in (";", "&", "|", "(", ")"):
            if text[i:i + 2] in ("&&", "||", "|&", ";;"):
                op = text[i:i + 2]
                tokens.append((op, "op", op))
                i += 2
            elif ch == "&" and i + 1 < n and text[i + 1] == ">":
                op = "&>>" if text[i:i + 3] == "&>>" else "&>"
                tokens.append((op, "redir", op))
                i += len(op)
            else:
                tokens.append((ch, "op", ch))
                i += 1
            continue
        # Redirection operator (optional leading fd digits, e.g. `2>&1`, `2>err`).
        j = i
        while j < n and text[j].isdigit():
            j += 1
        if j < n and text[j] in ("<", ">"):
            op_start = i
            k = j + 1
            if text[j:j + 3] in ("<<<", "<<-"):
                k = j + 3
            elif text[j:j + 2] in (">>", "<<", ">&", "<&", ">|", "<>"):
                k = j + 2
            op = text[op_start:k]
            tokens.append((op, "redir", op))
            i = k
            continue
        # Scan one shell word.
        start = i
        buf: list[str] = []
        opaque = False
        while i < n:
            c = text[i]
            if c in (" ", "\t", "\n", ";", "&", "|", "(", ")", "<", ">"):
                break
            if c == "\\":
                if i + 1 >= n:
                    return None
                if text[i + 1] == "\n":
                    i += 2
                    continue
                buf.append(text[i + 1])
                i += 2
                continue
            if c == "'":
                end = text.find("'", i + 1)
                if end < 0:
                    return None
                buf.append(text[i + 1:end])
                i = end + 1
                continue
            if c == '"':
                i += 1
                while i < n and text[i] != '"':
                    dc = text[i]
                    if dc == "\\" and i + 1 < n:
                        nxt_c = text[i + 1]
                        if nxt_c == "\n":
                            i += 2
                            continue
                        if nxt_c in ('"', "\\", "$", "`"):
                            buf.append(nxt_c)
                        else:
                            buf.append("\\" + nxt_c)
                        i += 2
                        continue
                    if dc == "$":
                        opaque = True
                        if i + 1 < n and text[i + 1] == "(":
                            end_sub = _scan_dollar_paren(i + 2)
                            if end_sub < 0:
                                return None
                            buf.append(text[i:end_sub])
                            i = end_sub
                            continue
                    elif dc == "`":
                        return None
                    buf.append(dc)
                    i += 1
                if i >= n or text[i] != '"':
                    return None
                i += 1
                continue
            if c == "`":
                return None
            if c == "$":
                opaque = True
                if i + 1 < n and text[i + 1] == "(":
                    end_sub = _scan_dollar_paren(i + 2)
                    if end_sub < 0:
                        return None
                    buf.append(text[i:end_sub])
                    i = end_sub
                    continue
                if i + 1 < n and text[i + 1] == "'":
                    # ANSI-C quoting `$'...'` -> treat as opaque.
                    i += 2
                    while i < n and text[i] != "'":
                        i += 2 if text[i] == "\\" and i + 1 < n else 1
                    if i >= n:
                        return None
                    i += 1
                    continue
                buf.append(c)
                i += 1
                continue
            if c in ("*", "?", "["):
                opaque = True
            buf.append(c)
            i += 1
        raw = text[start:i]
        val = "".join(buf)
        if raw in ('"$@"', '"${@}"', "$@", "${@}"):
            tokens.append((val, "argv_pass", raw))
        else:
            tokens.append((val, "opaque" if opaque else "literal", raw))
    return tokens


def _resolve_repo_rel_dir(base_dir: str | None, raw_rel: str) -> str | None:
    """Resolve a literal relative directory against ``base_dir`` inside the repo, or None."""
    if base_dir is None or not raw_rel or raw_rel.startswith("/") or raw_rel.startswith("~") \
            or "\x00" in raw_rel:
        return None
    joined = posixpath.normpath(posixpath.join(base_dir, raw_rel) if base_dir else raw_rel)
    if joined == ".":
        return ""
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return None
    return joined


def _resolve_dir_expr(
    raw: str, script_dir: str, dir_vars: dict[str, str]
) -> str | None:
    """Resolve supported `$(dirname "$0")[/rel]` or `$VAR[/rel]` directory expressions."""
    m = _DIRNAME_EXPR_RX.match(raw)
    if m:
        cur: str | None = script_dir
        for grp in ("sub1", "sub2"):
            sub = m.group(grp)
            if sub:
                cur = _resolve_repo_rel_dir(cur, sub.lstrip("/"))
        return cur
    mv = _VAR_DIR_EXPR_RX.match(raw)
    if mv:
        vname = mv.group("v1") or mv.group("v2")
        if vname not in dir_vars:
            return None
        cur = dir_vars[vname]
        sub = mv.group("sub")
        if sub:
            cur = _resolve_repo_rel_dir(cur, sub.lstrip("/"))
        return cur
    return None


def _is_safe_assignment(raw: str) -> tuple[str, str] | None:
    """Validate ``VAR=RHS`` in a single-purpose wrapper; reject shell-altering vars and command subst."""
    m = _ASSIGN_NAME_RX.match(raw)
    if not m:
        return None
    vname, rhs = m.group(1), m.group(2)
    if vname in _FORBIDDEN_ASSIGN_VARS:
        return None
    if _DIRNAME_EXPR_RX.match(rhs):
        return vname, rhs
    if "$(" in rhs or "`" in rhs or "<(" in rhs or ">(" in rhs:
        return None
    return vname, rhs


def _is_safe_set_cmd(words: list[tuple[str, str, str]]) -> bool:
    """Allow only benign shell error-handling options (`set -e`, `set -euo pipefail`, etc.)."""
    if len(words) < 2 or words[0] != ("set", "literal", "set"):
        return False
    idx = 1
    while idx < len(words):
        val, kind, _ = words[idx]
        if kind != "literal" or not val.startswith("-") or len(val) < 2 or val == "--":
            return False
        flags = val[1:]
        for pos, ch in enumerate(flags):
            if ch == "o":
                if pos != len(flags) - 1:
                    return False
                if idx + 1 >= len(words) or words[idx + 1][1] != "literal" \
                        or words[idx + 1][0] not in _SAFE_SET_OPTIONS:
                    return False
                idx += 1
            elif ch not in _SAFE_SET_SHORT:
                return False
        idx += 1
    return True


def _is_safe_redir(op: str, target: tuple[str, str, str] | None) -> bool:
    """Allow only stderr/stdout duplication or `/dev/null` redirections; forbid file writes."""
    if target is None or target[1] != "literal":
        return False
    tval = target[0]
    if op in (">&", "1>&", "2>&") and tval in ("1", "2"):
        return True
    if op in (">", "1>", "2>", "&>", ">>", "1>>", "2>>", "&>>") and tval == "/dev/null":
        return True
    return False


def _is_export_declared_steps_cmd(words: list[tuple[str, str, str]], tool: str) -> bool:
    """Whether ``words`` is strictly a `python[3] .../export_declared_steps.py [--root ...] <tool>` call."""
    if not words or words[0][1] != "literal":
        return False
    prog = os.path.basename(words[0][0])
    if prog not in ("python", "python3") or len(words) < 3:
        return False
    if not _EXPORT_SCRIPT_ARG_RX.match(words[1][2]):
        return False
    rest = words[2:]
    idx = 0
    if len(rest) >= 2 and rest[0] == ("--root", "literal", "--root"):
        root_tok = rest[1]
        if "$(" in root_tok[2] or "`" in root_tok[2] or "<(" in root_tok[2] or ">(" in root_tok[2]:
            return False
        idx = 2
    if len(rest) != idx + 1:
        return False
    return rest[idx] == (tool, "literal", tool)


def _is_benign_fallback_cmd(words: list[tuple[str, str, str]]) -> bool:
    """Allow only `true`, `:`, or literal `echo ...` after `||` on an export trailer."""
    if not words or words[0][1] != "literal":
        return False
    head = words[0][0]
    if head in ("true", ":") and len(words) == 1:
        return True
    if head == "echo":
        return all(
            "$(" not in w[2] and "`" not in w[2] and "<(" not in w[2] and ">(" not in w[2]
            for w in words[1:]
        )
    return False


def _is_export_trailer_statements(
    remaining: list[tuple[str, list[tuple[str, str, str]]]], tool: str
) -> bool:
    """Allow only an optional `export_declared_steps.py` trailer at the end of a wrapper."""
    if not remaining:
        return True
    p0, w0 = remaining[0]
    # Direct or `&&`-chained `export_declared_steps.py` call (with optional `|| true` / `|| echo ...`).
    if p0 in ("\n", ";", "&&") and _is_export_declared_steps_cmd(w0, tool):
        if len(remaining) == 1:
            return True
        if len(remaining) == 2 and remaining[1][0] == "||" \
                and _is_benign_fallback_cmd(remaining[1][1]):
            return True
        return False
    # Standard `if [ -f .mycelium/plugin-root ]; then ... export_declared_steps.py ...; fi` trailer.
    if p0 not in ("\n", ";") or not w0 or w0[0] != ("if", "literal", "if"):
        return False
    cond = w0[1:]
    cond_ok = (
        (len(cond) == 4 and cond[0][2] == "[" and cond[1] == ("-f", "literal", "-f")
         and cond[3][2] == "]" and _PLUGIN_ROOT_ARG_RX.match(cond[2][2]))
        or (len(cond) == 4 and cond[0][2] == "[["
            and cond[1] == ("-f", "literal", "-f") and cond[3][2] == "]]"
            and _PLUGIN_ROOT_ARG_RX.match(cond[2][2]))
        or (len(cond) == 3 and cond[0] == ("test", "literal", "test")
            and cond[1] == ("-f", "literal", "-f") and _PLUGIN_ROOT_ARG_RX.match(cond[2][2]))
    )
    if not cond_ok or len(remaining) < 3:
        return False
    p1, w1 = remaining[1]
    if p1 not in ("\n", ";") or not w1 or w1[0] != ("then", "literal", "then"):
        return False
    body_stmts: list[tuple[str, list[tuple[str, str, str]]]] = []
    if len(w1) > 1:
        body_stmts.append(("\n", w1[1:]))
        rest_start = 2
    else:
        rest_start = 2
    p_last, w_last = remaining[-1]
    if p_last not in ("\n", ";") or w_last != [("fi", "literal", "fi")]:
        return False
    body_stmts.extend(remaining[rest_start:-1])
    if not body_stmts:
        return False
    if body_stmts[0][0] not in ("\n", ";") or not _is_export_declared_steps_cmd(body_stmts[0][1], tool):
        return False
    if len(body_stmts) == 1:
        return True
    if len(body_stmts) == 2 and body_stmts[1][0] == "||" \
            and _is_benign_fallback_cmd(body_stmts[1][1]):
        return True
    return False


def _dvc_parse_tokens(
    tokens: list[tuple[str, str, str]],
    long_opts: dict[str, bool],
    short_opts: dict[str, bool],
    *,
    stop_at_positional: bool,
    allow_argv_pass: bool = False,
    script_args: list[str] | None = None,
) -> tuple[list[str], list[tuple[str, str, str]], int] | None:
    """Parse one DVC argparse level from shell tokens; returns None on dry/help/unknown flags."""
    options: list[str] = []
    positionals: list[tuple[str, str, str]] = []
    idx = 0
    while idx < len(tokens):
        val, kind, raw = tokens[idx]
        if kind == "argv_pass":
            if not allow_argv_pass or script_args is None:
                return None
            if not all(arg in _SAFE_DVC_FORWARDED_ARGS for arg in script_args):
                return None
            idx += 1
            continue
        if kind != "literal":
            if stop_at_positional:
                return None
            positionals.append((val, kind, raw))
            idx += 1
            continue
        if val == "--":
            after_dd = tokens[idx + 1:]
            for t in after_dd:
                if t[1] == "argv_pass" and script_args != []:
                    return None
            positionals.extend(after_dd)
            return options, positionals, len(tokens)
        if val.startswith("--"):
            name, has_val, opt_val = val.partition("=")
            matches = [o for o in long_opts if o.startswith(name)]
            if name in long_opts:
                resolved = name
            elif len(matches) == 1:
                resolved = matches[0]
            else:
                return None
            if resolved in ("--help", "--version"):
                return None
            takes_value = long_opts[resolved]
            if takes_value and not has_val:
                if idx + 1 >= len(tokens) or tokens[idx + 1][1] != "literal":
                    return None
                opt_val = tokens[idx + 1][0]
            options.append(resolved)
            if resolved == "--cd":
                options.append("--cd=" + opt_val)
            idx += 2 if takes_value and not has_val else 1
            continue
        if val.startswith("-") and len(val) > 1:
            consumed = 1
            for offset, letter in enumerate(val[1:]):
                if letter in ("h", "V") and letter in short_opts:
                    return None
                if letter not in short_opts:
                    return None
                options.append("-" + letter)
                if short_opts[letter]:
                    if offset == len(val) - 2:
                        if idx + 1 >= len(tokens) or tokens[idx + 1][1] != "literal":
                            return None
                        consumed = 2
                    break
            idx += consumed
            continue
        if stop_at_positional:
            return options, positionals + [(val, kind, raw)], idx
        positionals.append((val, kind, raw))
        idx += 1
    return options, positionals, idx


def _dvc_stage_matches(selector: str, step_name: str | None) -> bool:
    if not step_name:
        return False
    return selector == step_name or ("@" not in selector and step_name.startswith(selector + "@"))


def _dvc_command_matches(
    args: list[tuple[str, str, str]],
    cwd: str | None,
    workflow_file: str | None,
    step_name: str | None = None,
    script_args: list[str] | None = None,
) -> bool:
    if not workflow_file:
        return False
    top = _dvc_parse_tokens(
        args, _DVC_GLOBAL_LONG, _DVC_GLOBAL_SHORT,
        stop_at_positional=True, allow_argv_pass=False, script_args=script_args,
    )
    if top is None:
        return False
    top_opts, _, top_idx = top
    rest = args[top_idx:]
    if not rest or rest[0][1] != "literal":
        return False
    subcmd = rest[0][0]
    if subcmd == "repro":
        level = _dvc_parse_tokens(
            rest[1:], _DVC_REPRO_LONG, _DVC_REPRO_SHORT,
            stop_at_positional=False, allow_argv_pass=True, script_args=script_args,
        )
    elif subcmd in ("exp", "experiments"):
        grp = _dvc_parse_tokens(
            rest[1:], _DVC_GROUP_LONG, _DVC_GROUP_SHORT,
            stop_at_positional=True, allow_argv_pass=False, script_args=script_args,
        )
        if grp is None:
            return False
        sub = rest[1 + grp[2]:]
        if not sub or sub[0][1] != "literal" or sub[0][0] != "run":
            return False
        level = _dvc_parse_tokens(
            sub[1:], _DVC_EXP_RUN_LONG, _DVC_EXP_RUN_SHORT,
            stop_at_positional=False, allow_argv_pass=True, script_args=script_args,
        )
    else:
        return False
    if level is None:
        return False
    opts = set(level[0])
    if "--dry" in opts or "--temp" in opts or ("--queue" in opts and "--run-all" not in opts):
        return False
    eff_cwd = cwd
    for opt in top_opts:
        if opt.startswith("--cd="):
            eff_cwd = _resolve_repo_rel_dir(eff_cwd, opt.split("=", 1)[1])
    targets = [t for t in level[1] if t[1] != "argv_pass"]
    if any(t[1] != "literal" for t in targets):
        return False
    if opts & {"--all-pipelines", "-P", "--run-all"}:
        return eff_cwd is not None
    wf_dir = posixpath.dirname(workflow_file)
    if opts & {"--recursive", "-R"}:
        if not targets:
            return eff_cwd is not None and (eff_cwd == "" or _strict_child_path(workflow_file, eff_cwd))
        for val, _, _ in targets:
            resolved = _resolve_repo_rel_dir(eff_cwd, val)
            if resolved is not None and (
                resolved == "" or resolved == wf_dir or _strict_child_path(workflow_file, resolved)
            ):
                return True
        return False
    if not targets:
        return eff_cwd is not None and eff_cwd == wf_dir
    for val, _, _ in targets:
        if not val:
            continue
        if ":" in val:
            path_part, stage_part = val.rsplit(":", 1)
            if not stage_part:
                continue
            resolved = _resolve_repo_rel_dir(eff_cwd, path_part) if path_part else eff_cwd
            if resolved is None:
                continue
            if (resolved == workflow_file or resolved == wf_dir) \
                    and _dvc_stage_matches(stage_part, step_name):
                return True
            continue
        if "/" not in val and val != "dvc.yaml" and val != ".":
            # Subdirectory in eff_cwd matching wf_dir, or bare stage name when in wf_dir.
            resolved_dir = _resolve_repo_rel_dir(eff_cwd, val)
            if resolved_dir == wf_dir:
                return True
            if eff_cwd is not None and eff_cwd == wf_dir and _dvc_stage_matches(val, step_name):
                return True
            continue
        resolved = _resolve_repo_rel_dir(eff_cwd, val)
        if resolved is None:
            continue
        if resolved == workflow_file or resolved == wf_dir:
            return True
    return False


def _snakemake_command_matches(
    args: list[tuple[str, str, str]],
    cwd: str | None,
    workflow_file: str | None,
    script_args: list[str] | None = None,
) -> bool:
    if not workflow_file:
        return False
    eff_cwd = cwd
    snakefile: str | None = None
    idx = 0
    while idx < len(args):
        val, kind, _ = args[idx]
        if kind == "argv_pass":
            if script_args is None or not all(
                arg in _SAFE_SNAKEMAKE_FORWARDED_ARGS for arg in script_args
            ):
                return False
            idx += 1
            continue
        if kind != "literal":
            return False
        if val == "--":
            # Positional targets after `--` must be literal (or empty forwarded `$@`).
            for _t_val, t_kind, _ in args[idx + 1:]:
                if t_kind == "argv_pass":
                    if script_args != []:
                        return False
                elif t_kind != "literal":
                    return False
            break
        if val.startswith("--"):
            name, has_val, opt_val = val.partition("=")
            if len(name) >= 3 and any(opt.startswith(name) for opt in _SNAKEMAKE_NON_EXEC_LONG):
                return False
            if name == "--snakefile" or name == "--directory":
                if not has_val:
                    if idx + 1 >= len(args) or args[idx + 1][1] != "literal" \
                            or args[idx + 1][0].startswith("-"):
                        return False
                    opt_val = args[idx + 1][0]
                    idx += 2
                else:
                    idx += 1
                if name == "--snakefile":
                    snakefile = opt_val
                else:
                    eff_cwd = _resolve_repo_rel_dir(eff_cwd, opt_val)
                continue
            if len(name) >= 3 and ("--snakefile".startswith(name) or "--directory".startswith(name)):
                return False
            idx += 1
            continue
        if val.startswith("-") and len(val) > 1:
            consumed = 1
            for offset, letter in enumerate(val[1:]):
                if letter in _SNAKEMAKE_NON_EXEC_SHORT:
                    return False
                if letter in ("s", "d"):
                    rest_val = val[2 + offset:]
                    if not rest_val:
                        if idx + 1 >= len(args) or args[idx + 1][1] != "literal" \
                                or args[idx + 1][0].startswith("-"):
                            return False
                        rest_val = args[idx + 1][0]
                        consumed = 2
                    if letter == "s":
                        snakefile = rest_val
                    else:
                        eff_cwd = _resolve_repo_rel_dir(eff_cwd, rest_val)
                    break
                if letter in ("c", "j"):
                    rest_val = val[2 + offset:]
                    if rest_val and (rest_val.isdigit() or rest_val == "all"):
                        break
                    if not rest_val and idx + 1 < len(args) and args[idx + 1][1] == "literal" \
                            and (args[idx + 1][0].isdigit() or args[idx + 1][0] == "all"):
                        consumed = 2
                        break
            idx += consumed
            continue
        idx += 1
    if snakefile is not None:
        resolved_sf = _resolve_repo_rel_dir(eff_cwd, snakefile)
        if resolved_sf is None:
            return False
        return resolved_sf == workflow_file
    if eff_cwd is None:
        return False
    default_candidates = {
        _resolve_repo_rel_dir(eff_cwd, name)
        for name in ("Snakefile", "snakefile", "workflow/Snakefile", "workflow/snakefile")
    }
    return workflow_file in default_candidates


def _unwrap_launcher(
    cmd: list[tuple[str, str, str]],
) -> list[tuple[str, str, str]] | None:
    """Strip safe leading env assignments and supported transparent launchers, or return None."""
    i = 0
    while i < len(cmd) and _ASSIGN_NAME_RX.match(cmd[i][2]) and cmd[i][1] != "argv_pass":
        if _is_safe_assignment(cmd[i][2]) is None:
            return None
        i += 1
    cmd = cmd[i:]
    if not cmd or cmd[0][1] != "literal":
        return None
    for _ in range(4):
        if not cmd or cmd[0][1] != "literal":
            return None
        base = os.path.basename(cmd[0][0])
        if base in ("exec", "time", "command"):
            if len(cmd) < 2 or (cmd[1][1] == "literal" and cmd[1][0].startswith("-")):
                return None
            cmd = cmd[1:]
            continue
        if base == "env":
            j = 1
            while j < len(cmd) and _ASSIGN_NAME_RX.match(cmd[j][2]) and cmd[j][1] != "argv_pass":
                if _is_safe_assignment(cmd[j][2]) is None:
                    return None
                j += 1
            if j >= len(cmd) or cmd[j][1] != "literal" or cmd[j][0].startswith("-"):
                return None
            cmd = cmd[j:]
            continue
        if base in ("uv", "poetry", "pixi") and len(cmd) >= 3 \
                and cmd[1][1] == "literal" and cmd[1][0] == "run":
            cmd = cmd[2:]
            continue
        if base == "conda" and len(cmd) >= 3 and cmd[1][1] == "literal" and cmd[1][0] == "run":
            j = 2
            while j < len(cmd) and cmd[j][1] == "literal" and cmd[j][0].startswith("-"):
                flag = cmd[j][0]
                if flag in ("-n", "--name", "-p", "--prefix"):
                    if j + 1 >= len(cmd) or cmd[j + 1][1] != "literal":
                        return None
                    j += 2
                elif flag.startswith(("--name=", "--prefix=")) or flag == "--no-capture-output":
                    j += 1
                else:
                    return None
            cmd = cmd[j:]
            continue
        break
    return cmd if cmd and cmd[0][1] == "literal" else None


def _wrapper_runs_tool(
    script_text: str,
    script_rel: str,
    tool: str,
    workflow_file: str | None,
    step_name: str | None = None,
    script_args: list[str] | None = None,
) -> bool:
    """Whether verified shell wrapper ``script_text`` is a strictly unconditional,
    single-purpose wrapper invoking ``tool`` for ``workflow_file`` (and ``step_name``).

    Allowed statements before the single workflow invocation:
    - benign `set` options (`set -e`, `set -u`, `set -euo pipefail`, ...)
    - plain variable assignments (`VAR=...`) and `export VAR[=...]` with no arbitrary command subst
    - `cd` resolving strictly inside the repository
    Followed by the single unconditional `dvc repro` / `dvc exp run` / `snakemake` command,
    and optionally a trailing `export_declared_steps.py` call (directly, via `&&`, or in the
    standard `if [ -f .mycelium/plugin-root ]; then ...; fi` trailer).
    Any other command, conditional guard before the tool, heredoc, file-writing redirection,
    or unsupported construct fails closed (returns False).
    """
    reading = io_observer.read_shell(script_text)
    if reading.unterminated or reading.uncertain or reading.bodies:
        return False
    tokens = _scan_shell_tokens("\n".join(reading.lines))
    if tokens is None:
        return False
    # Fail closed on unsupported control operators (`|`, `|&`, `&`, `(`, `)`, `;;`).
    for val, kind, _ in tokens:
        if kind == "op" and val not in ("\n", ";", "&&", "||"):
            return False
    # Split into `(preceding_op, words)` top-level statements; reject unsafe redirections.
    statements: list[tuple[str, list[tuple[str, str, str]]]] = []
    prec_op = "start"
    cur: list[tuple[str, str, str]] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        val, kind, _ = tok
        if kind == "op":
            if cur:
                statements.append((prec_op, cur))
                cur = []
            prec_op = val
            idx += 1
            continue
        if kind == "redir":
            target = tokens[idx + 1] if idx + 1 < len(tokens) and tokens[idx + 1][1] != "op" else None
            if not _is_safe_redir(val, target):
                return False
            idx += 2
            continue
        cur.append(tok)
        idx += 1
    if cur:
        statements.append((prec_op, cur))

    script_dir = posixpath.dirname(script_rel)
    cwd: str | None = ""
    dir_vars: dict[str, str] = {}

    for stmt_idx, (p_op, words) in enumerate(statements):
        if not words:
            continue
        # No conditional guard (`&&` or `||`) may precede boilerplate or the workflow command.
        if p_op not in ("start", "\n", ";"):
            return False
        # 1. Pure variable assignments (`REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"`).
        if all(_ASSIGN_NAME_RX.match(w[2]) and w[1] != "argv_pass" for w in words):
            for w in words:
                parsed = _is_safe_assignment(w[2])
                if parsed is None:
                    return False
                vname, rhs = parsed
                resolved = _resolve_dir_expr(rhs, script_dir, dir_vars)
                if resolved is not None:
                    dir_vars[vname] = resolved
                else:
                    dir_vars.pop(vname, None)
            continue
        head_val, head_kind, _ = words[0]
        # 2. Benign `set` options.
        if head_kind == "literal" and head_val == "set":
            if not _is_safe_set_cmd(words):
                return False
            continue
        # 3. Safe `export VAR[=...]` statements.
        if head_kind == "literal" and head_val == "export":
            if len(words) < 2:
                return False
            for w in words[1:]:
                if w[1] == "argv_pass":
                    return False
                if _ASSIGN_NAME_RX.match(w[2]):
                    parsed = _is_safe_assignment(w[2])
                    if parsed is None:
                        return False
                    vname, rhs = parsed
                    resolved = _resolve_dir_expr(rhs, script_dir, dir_vars)
                    if resolved is not None:
                        dir_vars[vname] = resolved
                    else:
                        dir_vars.pop(vname, None)
                elif w[1] == "literal" and _IDENT_RX.match(w[0]) and w[0] not in _FORBIDDEN_ASSIGN_VARS:
                    continue
                else:
                    return False
            continue
        # 4. Safe `cd <repo-relative>` statement.
        if head_kind == "literal" and head_val == "cd":
            if len(words) != 2:
                return False
            arg_val, arg_kind, arg_raw = words[1]
            if arg_kind == "literal":
                cwd = None if arg_val.startswith("-") else _resolve_repo_rel_dir(cwd, arg_val)
            else:
                cwd = _resolve_dir_expr(arg_raw, script_dir, dir_vars)
            if cwd is None:
                return False
            continue
        # 5. The single unconditional workflow-tool invocation.
        cmd = _unwrap_launcher(words)
        if not cmd:
            return False
        prog = os.path.basename(cmd[0][0])
        args = cmd[1:]
        if prog in ("python", "python3") and len(args) >= 2 \
                and args[0] == ("-m", "literal", "-m") and args[1][1] == "literal":
            prog = args[1][0]
            args = args[2:]
        matched = False
        if tool == "dvc" and prog == "dvc":
            matched = _dvc_command_matches(args, cwd, workflow_file, step_name, script_args)
        elif tool == "snakemake" and prog == "snakemake":
            matched = _snakemake_command_matches(args, cwd, workflow_file, script_args)
        if not matched:
            return False
        return _is_export_trailer_statements(statements[stmt_idx + 1:], tool)
    return False


# --------------------------------------------------------------------------
# Cache


def cache_file(root: Path, state_dir: Path) -> Path:
    digest = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:12]
    return state_dir / "lineage" / f"index-{digest}.json"


def _load_cache(path: Path, root_real: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (not isinstance(data, dict) or data.get("builder_version") != BUILDER_VERSION
            or data.get("root") != root_real or not isinstance(data.get("sources"), dict)):
        return {}
    return data


def _write_cache(path: Path, data: dict[str, Any], root: Path) -> bool:
    """Publish the cache under a short lock; give up quietly when busy or
    read-only (the query still answers from memory)."""
    try:
        import mycelium_locks

        if not _cache_dir_safe(path.parent, root):
            return False
        if not path.parent.exists():
            os.mkdir(path.parent, 0o755)
        if not _cache_dir_safe(path.parent, root):
            return False
        with mycelium_locks.durable_lock(root, "lineage-index", timeout=LOCK_TIMEOUT_SECONDS):
            fd, temp = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
                os.replace(temp, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp)
                raise
        return True
    except Exception:  # noqa: BLE001 - a cache that cannot be written is only slower
        return False


def _cache_dir_safe(directory: Path, root: Path) -> bool:
    """The cache directory and every ancestor up to the root are real
    directories inside the checkout (no symlink, nothing outside), or the
    cache directory does not exist yet under such a parent."""
    root_real = os.path.realpath(root)
    current = Path(os.path.abspath(directory))
    while True:
        if current.is_symlink():
            return False
        if current.exists() and not current.is_dir():
            return False
        if os.path.realpath(current) == root_real:
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def load(root: Path, state_dir: Path | None = None, *, write: bool = True) -> "Index":
    """The index for ``root``, refreshed from every changed source."""
    root = Path(os.path.abspath(root))
    state_dir = resolve_state_dir(root, state_dir)
    root_real = os.path.realpath(root)
    path = cache_file(root, state_dir)
    cached = _load_cache(path, root_real)
    old_sources: dict[str, Any] = cached.get("sources", {}) if cached else {}
    current = list_sources(root, state_dir)
    sources: dict[str, Any] = {}
    changed = False
    for name, key in current.items():
        entry = old_sources.get(name)
        if isinstance(entry, dict) and entry.get("key") == key:
            sources[name] = entry
            continue
        part = contribution(root, state_dir, name)
        # A source that changed while it was read is used for this answer
        # but not cached under the old identity: the next query re-reads it.
        settled = _identity_key(source_path(root, state_dir, name)) == key
        sources[name] = {"key": key if settled else None, "contribution": part}
        changed = True
    if set(old_sources) - set(current):
        changed = True
    if changed and write:
        _write_cache(path, {"builder_version": BUILDER_VERSION, "root": root_real,
                            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "sources": sources}, root)
    return Index(root, state_dir, sources)


# --------------------------------------------------------------------------
# The aggregated index


def _before(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool | None:
    """True if call a provably ended before call b started, False if b
    ended before a started, None when the journal cannot say (different
    journal, an expired bound, an open interval, or overlap)."""
    if not a or not b or a.get("id") != b.get("id") or a.get("expired") or b.get("expired"):
        return None
    a_pre, a_post, b_pre, b_post = (a.get("pre_seq"), a.get("post_seq"),
                                    b.get("pre_seq"), b.get("post_seq"))
    if isinstance(a_post, int) and isinstance(b_pre, int) and a_post < b_pre:
        return True
    if isinstance(b_post, int) and isinstance(a_pre, int) and b_post < a_pre:
        return False
    return None


def _is_confirmed_expire_reason(value: Any) -> bool:
    return isinstance(value, str) and value in io_observer.CONFIRMED_EXPIRE_REASONS


def _ended_before(gap: dict[str, Any] | None, write: dict[str, Any] | None) -> bool:
    """Whether a gap's call provably ended before a write's call started.
    Unlike write order, an expiry bound counts here: the journal closes an
    interval no later than that, so nothing the gap hides comes after it."""
    if not gap or not write or gap.get("id") != write.get("id"):
        return False
    g_post, w_pre = gap.get("post_seq"), write.get("pre_seq")
    return isinstance(g_post, int) and isinstance(w_pre, int) and g_post < w_pre


def _clock(entry: dict[str, Any]) -> tuple:
    journal = entry.get("journal") or {}
    return (entry.get("ts_ns") or 0, str(entry.get("ts") or entry.get("observed_at") or ""),
            journal.get("pre_seq") or 0)


def _fold(text: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", text).casefold()


def _mentions(record: dict[str, Any], path: str) -> bool:
    """Whether an observation's change list names ``path`` at all,
    metadata-only changes included."""
    changes = record.get("changes")
    if not isinstance(changes, dict):
        return False
    for kind in ("created", "modified", "edited", "deleted"):
        for entry in changes.get(kind) or []:
            if isinstance(entry, dict) and entry.get("path") == path:
                return True
    return path in (changes.get("metadata_only") or [])


class Index:
    def __init__(self, root: Path, state_dir: Path, sources: dict[str, Any]) -> None:
        self.root = root
        self.root_real = os.path.realpath(root)
        self.state_dir = state_dir
        self.sources = sources
        self.events: dict[str, dict[str, Any]] = {}
        self.reads: list[dict[str, Any]] = []
        self.writes: list[dict[str, Any]] = []
        self.declared_dir_outputs: list[dict[str, Any]] = []
        self.gaps: list[dict[str, Any]] = []
        self.observations: dict[str, dict[str, Any]] = {}
        self.observation_records: dict[str, list[dict[str, Any]]] = {}
        self.journal_now: dict[str, Any] = {}
        self._disk_memo: dict[str, tuple[Any, str | None, str | None]] = {}
        self._wrapper_text_memo: dict[tuple[str, str], str | None] = {}
        self._wrapper_runs_memo: dict[
            tuple[str, str, str, str | None, str | None, tuple[str, ...] | None], bool
        ] = {}
        self._canon_memo: dict[str, str] = {}
        self._dir_listing_memo: dict[str, tuple[set[str], list[str]]] = {}
        # The journal that proves coverage: its id, and where compaction cut
        # (nothing that started before the floor can be proven complete).
        self.journal_id: str | None = None
        self.journal_floor = 0
        self._foreign_calls: set[str] = set()
        self.background_ends: dict[str, dict[str, Any]] = {}
        try:
            records = io_observer._journal_records(io_observer.journal_path(state_dir))
            jid = next((r["jid"] for r in reversed(records) if isinstance(r.get("jid"), str)),
                       None)
            floor = max([0] + [r["floor"] for r in records
                               if r.get("ev") == "floor" and isinstance(r.get("floor"), int)])
            intervals = io_observer._intervals(records)
            # Published only once the whole journal parsed, every line of
            # it: a torn line may have been a Post, so it proves nothing.
            if not io_observer.journal_intact(io_observer.journal_path(state_dir)):
                raise ValueError("journal has an unreadable line")
            self.journal_id = jid
            self.journal_floor = floor
            for key, interval in intervals.items():
                self.journal_now[key] = {"id": jid, "pre_seq": interval.pre_seq,
                                         "post_seq": interval.post_seq,
                                         "expired": interval.expired,
                                         "tool": interval.tool,
                                         "background": interval.background,
                                         "host": interval.host,
                                         "session": interval.session,
                                         "call": interval.call,
                                         "observe": interval.observe,
                                         "end_reason": interval.end_reason,
                                         "agent": interval.agent}
        except Exception:  # noqa: BLE001 - no journal: background bounds stay open
            self.journal_id = None
            self.journal_now = {}
        self._aggregate()

    # -- building ----------------------------------------------------------

    def _canon_existing(self, rel: str) -> str:
        """Canonicalize an existing repo-relative path to its on-disk directory spelling
        (matching `query_path` on case-insensitive filesystems) without following symlinks."""
        cached = self._canon_memo.get(rel)
        if cached is not None:
            return cached
        if _declared_path(rel) is None:
            self._canon_memo[rel] = rel
            return rel
        parts = rel.split("/")
        current = self.root_real
        out: list[str] = []
        for idx, part in enumerate(parts):
            candidate = os.path.join(current, part)
            if os.path.islink(candidate) or not os.path.lexists(candidate):
                out.extend(parts[idx:])
                break
            names = self._dir_listing_memo.get(current)
            if names is None:
                try:
                    raw_names = os.listdir(current)
                except OSError:
                    self._canon_memo[rel] = rel
                    return rel
                names = (set(raw_names), raw_names)
                self._dir_listing_memo[current] = names
            name_set, raw_names = names
            if part in name_set:
                chosen = part
            else:
                folded = _fold(part)
                matches = [n for n in raw_names if _fold(n) == folded]
                if len(matches) != 1:
                    self._canon_memo[rel] = rel
                    return rel
                chosen = matches[0]
            if os.path.islink(os.path.join(current, chosen)):
                out.extend(parts[idx:])
                break
            out.append(chosen)
            current = os.path.join(current, chosen)
        spelled = "/".join(out)
        result = spelled if _declared_path(spelled) is not None else rel
        self._canon_memo[rel] = result
        return result

    def _aggregate(self) -> None:
        candidates: list[dict[str, Any]] = []
        declared_outputs: list[dict[str, Any]] = []
        pending_gaps: list[dict[str, Any]] = []
        all_observed: set[str] = set()
        reads: dict[tuple, dict[str, Any]] = {}
        for name in sorted(self.sources):
            part = self.sources[name].get("contribution") or {}
            for ref in part.get("events", []):
                if ref.get("kind") == "declared_step" and isinstance(ref.get("declared_outputs"), list):
                    canon_outs = []
                    for d_out in ref["declared_outputs"]:
                        if isinstance(d_out, dict) and isinstance(d_out.get("path"), str):
                            item = dict(d_out)
                            item["path"] = self._canon_existing(item["path"])
                            if isinstance(item.get("via_directory"), str):
                                item["via_directory"] = self._canon_existing(item["via_directory"])
                            canon_outs.append(item)
                        else:
                            canon_outs.append(d_out)
                    ref = {**ref, "declared_outputs": canon_outs}
                self.events.setdefault(ref["event_id"], ref)
            for read in part.get("reads", []):
                if read.get("source") == "declared" and isinstance(read.get("path"), str):
                    read = {**read, "path": self._canon_existing(read["path"])}
                    if isinstance(read.get("via_directory"), str):
                        read["via_directory"] = self._canon_existing(read["via_directory"])
                reads.setdefault((read["event_id"], read["path"], read.get("sha256")), read)
            candidates.extend(part.get("candidates", []))
            for d_out in part.get("declared_outputs", []):
                if isinstance(d_out, dict) and isinstance(d_out.get("path"), str):
                    d_copy = {**d_out, "path": self._canon_existing(d_out["path"])}
                    if isinstance(d_copy.get("via_directory"), str):
                        d_copy["via_directory"] = self._canon_existing(d_copy["via_directory"])
                    declared_outputs.append(d_copy)
                else:
                    declared_outputs.append(d_out)
            for dir_out in part.get("declared_dir_outputs", []):
                if isinstance(dir_out, dict) and isinstance(dir_out.get("path"), str):
                    self.declared_dir_outputs.append(
                        {**dir_out, "path": self._canon_existing(dir_out["path"])}
                    )
                else:
                    self.declared_dir_outputs.append(dir_out)
            self.gaps.extend(part.get("gaps", []))
            pending_gaps.extend(part.get("pending_gaps", []))
            for end in part.get("ends", []):
                self.background_ends[end["call"]] = end["journal"]
            for item in part.get("observations", []):
                record = item["record"]
                key = _obs_key(record.get("host_session_id"), record.get("observation_id"))
                if key is None:
                    continue
                # Every call some checkout observed, ours or not: a journaled
                # call with an observation elsewhere is not missing one.
                all_observed.add(key)
                root = record.get("repo_root")
                if not isinstance(root, str):
                    root = item.get("manifest_root")
                if isinstance(root, str) and os.path.realpath(root) != self.root_real:
                    self._foreign_calls.add(key)
                    continue  # another checkout (a shared state dir, a committed record)
                self.observation_records.setdefault(key, []).append(record)
                prior = self.observations.get(key)
                # A manifest's copy and the store's are the same record;
                # prefer the one with a change list.
                if prior is None or (prior["record"].get("changes") is None
                                     and record.get("changes") is not None):
                    self.observations[key] = {"record": record, "source": item["source"]}
        self.reads = list(reads.values())
        events_by_call: dict[str, list[str]] = {}
        for ref in self.events.values():
            if ref.get("call"):
                events_by_call.setdefault(ref["call"], []).append(ref["event_id"])
        for key, item in self.observations.items():
            self._add_observation(key, item, sorted(set(events_by_call.get(key, []))))
        # Missing and unresolved calls: a gap unless some source holds the
        # call's observation with a change list after all.
        resolved_ids = {item["record"].get("observation_id")
                        for item in self.observations.values()
                        if isinstance(item["record"].get("changes"), dict)}
        known_ids = {item["record"].get("observation_id") for item in self.observations.values()}
        # Calls whose own observation is a gap the journal bounds (a turn
        # that ended without a Post): a manifest summary naming the same
        # call is that gap, already placed, not a second unbounded one.
        bounded_ids = {item["record"].get("observation_id")
                       for item in self.observations.values()
                       if isinstance(item["record"].get("journal"), dict)}
        for gap in pending_gaps:
            if gap["kind"] == "skip-unreconciled":
                key = _obs_key(gap.get("host_session_id"), gap.get("observation_id"))
                observed = self.observations.get(key) if key else None
                if (observed is None and not gap.get("host_session_id")
                        and gap.get("observation_id") in resolved_ids):
                    # A legacy skip naming no session: the bare call id is
                    # all there is to match on.
                    continue
                if observed is not None and isinstance(observed["record"].get("changes"), dict):
                    continue
                self.gaps.append(gap)
                continue
            target = resolved_ids if gap["kind"] == "call-unresolved" else known_ids
            if gap.get("observation_id") in target:
                continue
            if gap["kind"] == "call-unresolved" and gap.get("observation_id") in bounded_ids:
                continue
            self.gaps.append(gap)
        for ref in self.events.values():
            call = ref.get("call")
            if ref.get("checkout") == "foreign":
                continue  # another checkout's missing observation clouds nothing here
            if call and call not in self.observations and ref.get("observation_status"):
                self.gaps.append({"kind": "observation-missing", "scope": "repo",
                                  "source": ref.get("manifest"), "event_id": ref["event_id"],
                                  "observation_id": ref.get("observation_id")})
        observed_calls = {key for key, item in self.observations.items()
                          if isinstance(item["record"].get("changes"), dict)}
        # A Bash call whose Pre is journaled but whose Post has not been
        # observed may still be changing files. It is reported with every
        # verdict that follows it (`open_calls`), not counted as a gap: the
        # command running this very query is always such a call.
        for interval in self.journal_now.values():
            call_key = _obs_key(interval.get("session"),
                                f"{interval.get('host')}:{interval.get('call')}")
            if call_key in all_observed:
                continue
            if interval.get("background") and interval.get("observe"):
                # A launched background job whose launch observation never
                # reached a store: it may still be writing, so the gap has
                # no end, whatever the journal later says.
                self.gaps.append({"kind": "background-job", "scope": "repo", "call": call_key,
                                  "source": "journal",
                                  "journal": {"id": interval["id"],
                                              "pre_seq": interval["pre_seq"],
                                              "post_seq": None, "expired": False}})
                continue
            # A closed call with no observation on record is unaccounted for
            # by positive proof (`_unaccounted_since`), not a gap here.
            if interval.get("post_seq") is None and interval.get("tool") == "Bash":
                self.gaps.append({"kind": "call-open", "scope": "info", "call": call_key,
                                  "journal": {"id": interval["id"],
                                              "pre_seq": interval["pre_seq"],
                                              "post_seq": None, "expired": False}})
        seen_candidates = set()
        for cand in candidates:
            if cand.get("call") in observed_calls:
                continue  # the observation is the evidence for this call's writes
            key = (cand["event_id"], cand["path"])
            if key in seen_candidates:
                continue
            seen_candidates.add(key)
            self.writes.append({
                "path": cand["path"], "frame": cand["frame"], "sha256": cand.get("sha256"),
                "hash_origin": cand.get("hash_origin"), "action": "written",
                "evidence": "inferred", "call": cand.get("call"),
                "events": [cand["event_id"]], "attribution": "inferred", "journal": None,
                "ts": cand.get("ts"), "ts_ns": cand.get("ts_ns"),
                "observed_change": cand.get("observed_change"),
            })
        self._join_declared(declared_outputs)

    def _join_declared(self, outputs: list[dict[str, Any]]) -> None:
        """Credit each declared output to the observed write of the same
        bytes at its path; with none, it is a write of its own that carries
        no order and supersedes nothing (`record_status`)."""
        observed: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for write in self.writes:
            if write.get("evidence") == "observed" and write.get("action") == "written" \
                    and isinstance(write.get("sha256"), str):
                observed.setdefault((write["path"], write["sha256"]), []).append(write)

        def ran_tool(
            write: dict[str, Any], tool: Any, workflow_file: str | None, step_name: str | None
        ) -> bool:
            # The call's recorded event ran the tool on a workflow file (or a
            # byte-verified, pre-run-proven, single-stage shell wrapper whose
            # script unconditionally invokes the tool on that workflow): a copy
            # of the same bytes (`cp` of a collaborator's output) is no evidence
            # of the step's run, and must not take its place.
            for event_id in write.get("events") or []:
                ev = self.events.get(event_id) or {}
                script = ev.get("script")
                name = os.path.basename(script) if isinstance(script, str) else ""
                if tool == "dvc" and name == "dvc.yaml":
                    if ev.get("checkout") == "foreign":
                        continue
                    if isinstance(workflow_file, str) and workflow_file:
                        wf_norm = _declared_path(workflow_file)
                        if wf_norm is None:
                            continue
                        script_rel = ev.get("script_rel")
                        if isinstance(script_rel, str):
                            script_rel = _declared_path(script_rel)
                        elif os.path.isabs(script):
                            s_key, s_frame = _frame(
                                script, None, ev.get("repo_root"), self.root_real
                            )
                            script_rel = s_key if s_frame == "repo" else None
                        else:
                            script_rel = _declared_path(script)
                        if script_rel is None:
                            continue
                        import mycelium_guards

                        ev_path = os.path.join(self.root_real, script_rel)
                        wf_path = os.path.join(self.root_real, wf_norm)
                        same = mycelium_guards.same_file(ev_path, wf_path)
                        if same is True or (same is None and script_rel == wf_norm):
                            return True
                        continue
                    return True
                if tool == "snakemake" and (name in ("Snakefile", "snakefile")
                                            or name.endswith(".smk")):
                    return True
                if tool in ("dvc", "snakemake") and self._event_wrapper_ran_tool(
                    ev, tool, workflow_file, step_name
                ):
                    return True
            return False
        seen: set[tuple[str, str, str]] = set()
        for out in outputs:
            key = (out["event_id"], out["path"], out["sha256"])
            if key in seen:
                continue
            seen.add(key)
            matches = observed.get((out["path"], out["sha256"]))
            wf_file = out.get("workflow_file")
            step_name = out.get("step")
            if wf_file is None or step_name is None:
                wf_info = (self.events.get(out["event_id"]) or {}).get("workflow")
                if isinstance(wf_info, dict):
                    if wf_file is None and isinstance(wf_info.get("file"), str):
                        wf_file = wf_info["file"]
                    if step_name is None and isinstance(wf_info.get("step"), str):
                        step_name = wf_info["step"]
            # Matching bytes name the run only when one observed call wrote
            # them; with several, nothing says which was the step's.
            if matches and len({w.get("call") for w in matches}) == 1 \
                    and all(ran_tool(w, out.get("tool"), wf_file, step_name) for w in matches):
                for write in matches:
                    steps = write.setdefault("declared_steps", [])
                    if all(s["event_id"] != out["event_id"] for s in steps):
                        # The observation is the evidence for the write; the
                        # declaration's own trust in these bytes is kept.
                        joined_entry: dict[str, Any] = {
                            "event_id": out["event_id"],
                            "hash_origin": out["hash_origin"],
                        }
                        if out.get("via_directory"):
                            joined_entry["via_directory"] = out["via_directory"]
                        steps.append(joined_entry)
                continue
            declared_write: dict[str, Any] = {
                "path": out["path"], "frame": "repo", "sha256": out["sha256"],
                "hash_origin": out["hash_origin"], "action": "written",
                "evidence": "declared", "call": None, "events": [out["event_id"]],
                "attribution": "declared", "journal": None, "ts": None, "ts_ns": None,
            }
            if out.get("via_directory"):
                declared_write["via_directory"] = out["via_directory"]
            self.writes.append(declared_write)

    def _event_wrapper_ran_tool(
        self,
        ev: dict[str, Any],
        tool: str,
        workflow_file: str | None,
        step_name: str | None = None,
    ) -> bool:
        if ev.get("checkout") == "foreign" or ev.get("script_sha256_of") == "sanitized":
            return False
        if ev.get("script_sha256_origin") != "pre-run-proven":
            return False
        if ev.get("call_isolation") != "single-stage":
            return False
        script_sha = ev.get("script_sha256")
        if not (isinstance(script_sha, str) and len(script_sha) == 64
                and set(script_sha) <= _SHA256_CHARS):
            return False
        script_rel = ev.get("script_rel")
        if not isinstance(script_rel, str):
            raw_script = ev.get("script")
            if not isinstance(raw_script, str) or not raw_script:
                return False
            if os.path.isabs(raw_script):
                s_key, s_frame = _frame(raw_script, None, None, self.root_real)
                script_rel = s_key if s_frame == "repo" else None
            else:
                script_rel = _declared_path(raw_script)
        if not isinstance(script_rel, str) or _declared_path(script_rel) is None:
            return False
        if not script_rel.lower().endswith(_WRAPPER_SUFFIXES):
            return False
        script_args: list[str] | None = None
        if ev.get("script_step_partial"):
            script_args = None
        elif "script_argv" in ev:
            raw_argv = _valid_step_tokens(ev.get("script_argv"), allow_empty=False)
            has_sargs = "script_args" in ev
            raw_sargs = (
                _valid_step_tokens(ev.get("script_args"), allow_empty=True) if has_sargs else None
            )
            if raw_argv is not None and (not has_sargs or raw_sargs is not None):
                argv_args: list[str] | None = None
                if _argv_script_matches(
                    raw_argv[0], script_rel, self.root_real, under_shell=False
                ):
                    argv_args = raw_argv[1:]
                elif (len(raw_argv) >= 2
                      and _is_supported_shell_bin(raw_argv[0])
                      and _argv_script_matches(
                          raw_argv[1], script_rel, self.root_real, under_shell=True
                      )):
                    argv_args = raw_argv[2:]
                if argv_args is None:
                    script_args = None
                elif raw_sargs and raw_sargs != argv_args:
                    script_args = None
                else:
                    script_args = argv_args
        else:
            raw_sargs = _valid_step_tokens(ev.get("script_args"), allow_empty=True)
            if raw_sargs is not None:
                script_args = raw_sargs
        args_key = tuple(script_args) if script_args is not None else None
        memo_key = (script_rel, script_sha, tool, workflow_file, step_name, args_key)
        cached = self._wrapper_runs_memo.get(memo_key)
        if cached is not None:
            return cached
        text_key = (script_rel, script_sha)
        if text_key not in self._wrapper_text_memo:
            self._wrapper_text_memo[text_key] = _read_verified_wrapper(
                self.root_real, script_rel, script_sha
            )
        text = self._wrapper_text_memo[text_key]
        result = (
            _wrapper_runs_tool(text, script_rel, tool, workflow_file, step_name, script_args)
            if text is not None
            else False
        )
        self._wrapper_runs_memo[memo_key] = result
        return result

    def _never_ran(self, other: dict[str, Any], journal: dict[str, Any] | None) -> bool:
        """Whether an observation's overlapping call is one the current
        journal, the one the observation was made in, closed as refused."""
        if not journal or not self.journal_id or journal.get("id") != self.journal_id:
            return False
        now = self.journal_now.get(io_observer.interval_key(
            str(other.get("host") or ""), str(other.get("session") or ""),
            str(other.get("call") or "")))
        return bool(now) and now.get("end_reason") == "denied"

    def _add_observation(self, key: str, item: dict[str, Any], events: list[str]) -> None:
        """Credit an observation's writes. What it could not see (no change
        list, a capped diff, an unwatched, racy, refused or moved path, an
        unconfirmed edit) is not recorded here: positive proof finds it at
        each later write's path (`_unaccounted_since`)."""
        record = item["record"]
        status = record.get("status")
        journal = record.get("journal") if isinstance(record.get("journal"), dict) else None
        base = {"call": key, "observation_id": record.get("observation_id"),
                "events": events, "journal": journal,
                "observed_at": record.get("observed_at"), "source": item["source"],
                "tool": record.get("tool"), "tool_outcome": record.get("outcome")}
        changes = record.get("changes")
        if status in _GAP_STATUSES or not isinstance(changes, dict):
            return
        if status == "edit" and record.get("outcome") != "success":
            # An edit not shown to have succeeded: nothing says the call
            # changed its targets (an edit records no before-state), so no
            # write is credited to it.
            return
        attribution = {"no-known-overlap": "sole", "overlap": "shared",
                       "background": "uncertain", "edit": "sole"}.get(status, "uncertain")
        listed = [o for o in record.get("overlapping") or [] if isinstance(o, dict)]
        # A call the journal now shows the host refused never ran: it was
        # open when this observation was made (run in parallel, or another
        # session's), but it wrote nothing beside this call.
        beside = [o for o in listed if not self._never_ran(o, journal)]
        if (status == "overlap" and listed and not beside
                and record.get("reason") != "own-interval-expired"):
            attribution = "sole"
        overlapping = [o.get("call") for o in beside]
        if overlapping and attribution == "sole":
            attribution = "shared"
        # A change seen while a background job ran beside the observing call
        # is most likely the job's (a live run credited a job's output to the
        # foreground poll that happened to see it). Nothing here can prove
        # which one wrote it, so none is named: the job comes first among
        # the candidates.
        background_beside = [
            _obs_key(o.get("session"), f"{o.get('host')}:{o.get('call')}")
            for o in beside if o.get("background")]
        background_beside = [c for c in background_beside if c]
        candidates = None
        if background_beside:
            attribution = "uncertain"
            candidates = background_beside + [key]
        if status == "background":
            # A background job may keep writing after its launch snapshot;
            # its writes are unknown until the journal bounds its interval.
            host, _, call = str(record.get("observation_id") or "").partition(":")
            now = self.journal_now.get(io_observer.interval_key(
                host, str(record.get("host_session_id") or ""), call))
            bound = dict(now or journal or {})
            if bound.get("expired") and not _is_confirmed_expire_reason(bound.get("end_reason")):
                # The journal's timeout is not evidence the job stopped.
                bound["post_seq"] = None
            end = self.background_ends.get(key)
            if end and end.get("id") == bound.get("id"):
                # The host confirmed the end, after compaction dropped it.
                bound["post_seq"], bound["expired"] = end["post_seq"], False
            self.gaps.append({"kind": "background-job", "scope": "repo",
                              **{**base, "journal": bound or None}})
        incomplete = bool(changes.get("capped"))
        for kind, action in (("created", "written"), ("modified", "written"),
                             ("edited", "written"), ("rewritten", "written"),
                             ("deleted", "deleted")):
            entries = changes.get(kind)
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    continue
                after = entry.get("after") if isinstance(entry.get("after"), dict) else {}
                sha = after.get("sha256") if action == "written" else None
                self.writes.append({
                    "path": entry["path"], "frame": "repo",
                    "sha256": sha if isinstance(sha, str) else None,
                    "hash_status": after.get("hash_status"),
                    "identity": after.get("identity"),
                    "hash_origin": "observed" if isinstance(sha, str) else None,
                    "action": action, "change": kind, "evidence": "observed",
                    "attribution": attribution, "overlapping": overlapping,
                    **({"candidates": candidates} if candidates else {}),
                    "incomplete": incomplete, **base,
                })

    # -- answering -----------------------------------------------------------

    def writes_at(self, path: str) -> list[dict[str, Any]]:
        return sorted((w for w in self.writes if w["path"] == path), key=_clock)

    def _call_is_background(self, write: dict[str, Any]) -> bool:
        """True if ``write``'s call is known to have launched a background job."""
        journal = write.get("journal")
        if isinstance(journal, dict) and journal.get("background"):
            return True
        call = write.get("call")
        obs_entry = self.observations.get(call) if isinstance(call, str) else None
        obs = obs_entry.get("record") if isinstance(obs_entry, dict) else None
        if isinstance(obs, dict) and obs.get("status") == "background":
            return True
        if isinstance(obs, dict) and isinstance(journal, dict) and journal.get("id") == self.journal_id:
            host, _, raw_call = str(obs.get("observation_id") or "").partition(":")
            now = self.journal_now.get(io_observer.interval_key(
                host, str(obs.get("host_session_id") or ""), raw_call))
            if isinstance(now, dict) and now.get("background"):
                return True
        return False

    def _deletion_superseded_by_later_snapshot(
        self, deleted_write: dict[str, Any], later_write: dict[str, Any]
    ) -> bool:
        """True iff a confirmed non-background deletion closed strictly before a
        confirmed non-background non-deleted observation *began* its post-call
        filesystem snapshot in the same monotonic journal.

        Requires ``deleted.post_seq <= later.snap_after_seq < later.post_seq``,
        where ``snap_after_seq`` is the journal head read by ``io_observer.post``
        before walking/hashing the checkout. This establishes the linearizable
        happens-before chain
        ``deleted.post_snap < deleted.post_seq <= later.snap_after_seq < later.post_snap``
        and avoids false supersession when a concurrent deletion closes between
        ``later``'s snapshot and ``later``'s journal close.
        """
        w_j = deleted_write.get("journal")
        o_j = later_write.get("journal")
        if (
            not isinstance(w_j, dict)
            or not isinstance(o_j, dict)
            or not w_j.get("id")
            or w_j.get("id") != o_j.get("id")
            or w_j.get("expired")
            or o_j.get("expired")
        ):
            return False
        w_post = w_j.get("post_seq")
        o_snap_after = o_j.get("snap_after_seq")
        o_post = o_j.get("post_seq")
        if (
            type(w_post) is not int
            or type(o_snap_after) is not int
            or type(o_post) is not int
            or not (w_post <= o_snap_after < o_post)
        ):
            return False
        if not isinstance(later_write.get("sha256"), str) or not later_write["sha256"]:
            return False
        if self._call_is_background(deleted_write) or self._call_is_background(later_write):
            return False
        return True

    def record_status(self, write: dict[str, Any]) -> dict[str, Any]:
        """The lineage verdict for one write, from the record alone."""
        path = write["path"]
        if write.get("evidence") != "observed":
            reason = "declared-write" if write.get("evidence") == "declared" \
                else "inferred-write"
            return {"status": "unknown", "reasons": [reason]}
        mine = write.get("sha256")
        deleted = write.get("action") == "deleted"
        later_diff: list[dict[str, Any]] = []
        later_maybe: list[dict[str, Any]] = []
        unordered: list[dict[str, Any]] = []
        for other in self.writes_at(path):
            if other is write or other["call"] == write["call"]:
                continue
            theirs = other.get("sha256")
            other_deleted = other.get("action") == "deleted"
            if other.get("evidence") != "observed":
                if theirs != mine or theirs is None:
                    unordered.append(other)
                continue
            order = _before(write.get("journal"), other.get("journal"))
            if order is False:
                continue
            if order is None:
                if (
                    deleted
                    and not other_deleted
                    and self._deletion_superseded_by_later_snapshot(write, other)
                ):
                    later_diff.append(other)
                    continue
                # Unordered, even with the same bytes: which call left the
                # current content is then unproven.
                unordered.append(other)
                continue
            if deleted:
                if not other_deleted:
                    later_diff.append(other)  # recreated after the deletion
                continue
            if other_deleted or (mine is not None and theirs is not None and mine != theirs):
                later_diff.append(other)
            elif theirs is None or mine is None:
                later_maybe.append(other)  # a difference cannot be proven
        # Every gap left is checkout-wide: what the journal cannot place (an
        # unreadable source, a manifest-only call, a background job).
        gaps = [g for g in self.gaps if g.get("scope") == "repo"
                and (g.get("call") != write["call"] or g.get("kind") == "background-job")
                and not _ended_before(g.get("journal"), write.get("journal"))]
        if later_diff:
            # A journal-ordered later write with different known bytes (or a
            # deletion) replaced these bytes, whatever else a gap may hide;
            # the gaps are reported with the verdict, not instead of it.
            first = min(later_diff, key=lambda w: (w["journal"] or {}).get("pre_seq") or 0)
            result = {"status": "superseded", "superseded_by": _write_summary(first, self)}
            if gaps:
                result["gaps"] = [_gap_summary(g) for g in gaps[:10]]
                result["gap_count"] = len(gaps)
            return result
        if later_maybe:
            first = min(later_maybe, key=lambda w: (w["journal"] or {}).get("pre_seq") or 0)
            reason = "earlier-hash-unknown" if mine is None else "later-write-hash-unknown"
            return {"status": "superseded-unverified",
                    "superseded_by": _write_summary(first, self), "reasons": [reason]}
        reasons = []
        if unordered:
            reasons.append("order-unproven")
        if io_observer.watch_status(path, []) != "watched":
            # A Bash observation never sees this path (an excluded
            # directory or name): a later Bash call could have changed it.
            reasons.append("unwatched-path")
        if gaps:
            reasons.append("gap")
        if mine is None and not deleted:
            reasons.append("write-hash-unknown")
        if write.get("incomplete"):
            reasons.append("incomplete-observation")
        unaccounted = self._unaccounted_since(write)
        if unaccounted:
            reasons.append("coverage-unproven")
        open_calls = [g["call"] for g in self.gaps if g.get("kind") == "call-open"
                      and not _ended_before(g.get("journal"), write.get("journal"))]
        if reasons:
            result: dict[str, Any] = {"status": "unknown", "reasons": reasons}
            if unordered:
                result["unordered_writes"] = [_write_summary(w, self) for w in unordered[:10]]
            if gaps:
                result["gaps"] = [_gap_summary(g) for g in gaps[:10]]
                result["gap_count"] = len(gaps)
            if unaccounted:
                result["unaccounted"] = unaccounted[:10]
                result["unaccounted_count"] = len(unaccounted)
        else:
            result = {"status": "current-in-record"}
        if open_calls:
            result["open_calls"] = open_calls[:10]
        return result

    def _unaccounted_since(self, write: dict[str, Any]) -> list[dict[str, Any]]:
        """Positive proof of coverage for one write: every journaled call
        that ran during or after it must be accounted for at its path, by a
        complete observation of this checkout that watched the path. What
        is not (including anything the journal can no longer show) is
        returned; an empty list is the proof."""
        path = write["path"]
        journal = write.get("journal") or {}
        if not self.journal_id or journal.get("id") != self.journal_id:
            return [{"kind": "journal-discontinuous"}]
        start = journal.get("pre_seq")
        if not isinstance(start, int) or start < self.journal_floor:
            return [{"kind": "journal-compacted", "floor": self.journal_floor}]
        out: list[dict[str, Any]] = []
        placed: set[str] = set()
        for interval in self.journal_now.values():
            call = _obs_key(interval.get("session"),
                            f"{interval.get('host')}:{interval.get('call')}")
            if call is None or call == write.get("call"):
                continue
            post = interval.get("post_seq")
            if post is None and not interval.get("background"):
                continue  # still running: reported as an open call
            placed.add(call)
            if interval.get("end_reason") == "denied":
                continue  # the host refused it before it ran: it changed nothing
            if (isinstance(post, int) and post < start
                    and not (interval.get("expired")
                             and not _is_confirmed_expire_reason(interval.get("end_reason")))):
                continue  # ended before this write began (an age expiry is no end)
            observed = self.observations.get(call)
            if observed is None:
                # Another checkout's call (a shared state directory) covers
                # only its own tree; it could still write here by absolute
                # path, so it does not vouch for this one.
                kind = "foreign-call" if call in self._foreign_calls else "no-observation"
                out.append({"kind": kind, "call": call})
                continue
            if self._single_path_elsewhere(observed["record"], path):
                # A verified single-path edit changed only its own path, so it
                # accounts for this one whenever it ran (its Pre may have been
                # missed, leaving its start unknown). Never for its own path.
                continue
            write_end = journal.get("post_seq")
            overlaps = not (isinstance(write_end, int)
                            and isinstance(interval.get("pre_seq"), int)
                            and interval["pre_seq"] > write_end)
            if overlaps and not (isinstance(post, int) and isinstance(write_end, int)
                                 and post <= write_end):
                # It started before the write ended and ran on past it: its
                # own two walks do not bracket the write (it could swap a
                # parent directory away and back), so it cannot vouch.
                out.append({"kind": "overlapping-call", "call": call})
                continue
            if overlaps and _mentions(observed["record"], path):
                # It ran beside the write and touched the path: its two
                # walks do not bracket the write, so a restore it made after
                # the write (old bytes at both of its ends) is invisible.
                out.append({"kind": "overlapping-touch", "call": call})
                continue
            problem = self._observation_gap_at(observed["record"], path, interval)
            if problem:
                out.append({"kind": problem, "call": call})
        # Observations the journal does not place (compacted away, another
        # journal, a Post that never reached it) are unordered: each counts
        # unless its own bound shows it ended before the write. A background
        # launch is the `background-job` gap instead.
        for call, item in self.observations.items():
            record = item["record"]
            if (call in placed or call == write.get("call")
                    or record.get("status") == "background"
                    or _ended_before(record.get("journal"), journal)):
                continue
            problem = self._observation_gap_at(record, path, {})
            if problem:
                out.append({"kind": problem, "call": call})
        return out

    def _single_path_elsewhere(self, record: dict[str, Any], path: str) -> bool:
        """Whether ``record`` is a successful single-path edit (an adapter's
        verified App write_file/edit_file) of this checkout whose one target
        is provably not ``path``: not the same name under any case or Unicode
        folding, and neither an ancestor nor a descendant of it."""
        changes = record.get("changes")
        if (record.get("single_path") is not True or record.get("status") != "edit"
                or record.get("outcome") != "success" or not isinstance(changes, dict)
                or changes.get("deleted") or changes.get("refused")):
            return False
        edited = changes.get("edited")
        if not (isinstance(edited, list) and len(edited) == 1 and isinstance(edited[0], dict)):
            return False
        target = edited[0].get("path")
        if not isinstance(target, str) or not target or os.path.isabs(target) \
                or ".." in target.split("/"):
            return False
        mine, other = _fold(target), _fold(path)
        return not (mine == other or other.startswith(mine + "/") or mine.startswith(other + "/"))

    def _observation_gap_at(self, record: dict[str, Any], path: str,
                            interval: dict[str, Any]) -> str | None:
        """Why an observation does not account for ``path``, or None."""
        changes = record.get("changes")
        status = record.get("status")
        if status in _GAP_STATUSES or not isinstance(changes, dict):
            return f"observation-{status or 'unknown'}"
        if status == "background" or interval.get("background"):
            bound = interval.get("post_seq")
            if bound is None or (interval.get("expired")
                                 and not _is_confirmed_expire_reason(interval.get("end_reason"))):
                return "background-running"
            # Ended, but what it did between launch and end was not seen.
            return "background-unobserved"
        if status == "edit" and record.get("outcome") != "success":
            return "edit-unconfirmed"
        if changes.get("capped"):
            # A capped diff lists only some changes; complete top-level
            # counts say where the rest are. Without them, anywhere.
            tops = changes.get("top_level")
            if not (isinstance(tops, dict) and tops and changes.get("top_level_complete") is True
                    and path.split("/")[0] not in tops):
                return "observation-capped"
        if status != "edit":
            scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
            if io_observer.watch_status(path, scope.get("unwatched") or []) != "watched":
                return "path-unwatched"
        racy = changes.get("racy_unknown") or []
        counts = changes.get("counts") if isinstance(changes.get("counts"), dict) else {}
        if path in racy or (isinstance(counts.get("racy_unknown"), int)
                            and counts["racy_unknown"] > len(racy)):
            return "path-racy-unknown"
        if path in (changes.get("coverage_changed") or []) \
                or changes.get("coverage_changed_truncated"):
            return "path-coverage-changed"
        for refused in changes.get("refused") or []:
            if not isinstance(refused, dict):
                continue
            target = refused.get("path")
            if refused.get("reason") == "edit-target-unknown" or target == path or (
                    refused.get("casefold") and isinstance(target, str)
                    and _fold(target) == _fold(path)):
                # A casefold refusal (a deletion a case-insensitive volume
                # could not check) covers every spelling of the name.
                return "path-uncertain"
        return None

    def disk_status(self, path: str, expected: str | None, *,
                    identity: dict[str, Any] | None = None,
                    max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
        """What the file at ``path`` holds now, compared with ``expected``."""
        if os.path.isabs(path) or ".." in Path(path).parts:
            return {"disk": "unverified", "reason": "unframed-path"}
        rel, reason = io_observer.repo_relative_unfollowed(
            os.path.join(self.root_real, path), self.root_real)
        if rel is None:
            return {"disk": "unverified", "reason": reason}
        full = Path(self.root_real) / rel
        # The cache is loaded before the file's identity is sampled, and the
        # identity is checked again after any lookup or hash: a file
        # replaced meanwhile is never certified with the old digest.
        cache = io_observer.load_cache(self.state_dir)
        try:
            st = os.lstat(full)
        except FileNotFoundError:
            return {"disk": "missing"}
        except OSError as exc:
            return {"disk": "unverified", "reason": type(exc).__name__}
        if not stat.S_ISREG(st.st_mode):
            return {"disk": "unverified", "reason": "not-a-regular-file"}
        ident = io_observer.identity_of(st)
        cached = cache.get(io_observer._cache_key(ident))
        memo = self._disk_memo.get(path)
        if memo is not None and memo[0] == ident:
            digest, origin = memo[1], memo[2]
        elif cached:
            digest, origin = cached, "hash-cache"
        elif st.st_size > max_bytes:
            return {"disk": "unverified", "reason": "too-large", "size_bytes": st.st_size}
        else:
            result, _ = io_observer.stable_hash(full, ident, deadline=time.monotonic() + 3600,
                                                cache={}, new_cache={})
            digest, origin = result.sha256, "hashed"
            if digest is None:
                return {"disk": "unverified", "reason": result.status}
        try:
            if io_observer.identity_of(os.lstat(full)) != ident:
                return {"disk": "unverified", "reason": "changed-during-check"}
        except OSError:
            return {"disk": "unverified", "reason": "changed-during-check"}
        self._disk_memo[path] = (ident, digest, origin)
        out: dict[str, Any] = {"disk_sha256": digest, "disk_hash_origin": origin}
        if expected is None:
            out["disk"] = "unverified"
            out["reason"] = "nothing-to-compare"
            if identity and all(identity.get(k) == getattr(ident, k)
                                for k in ("dev", "ino", "size", "mtime_ns", "ctime_ns")):
                # A pending hash resolved: the file still has exactly the
                # identity the observer saw after the call.
                out["disk"] = "match"
                out["resolved_sha256"] = digest
                out["disk_hash_origin"] = "query-identity-match"
                out.pop("reason")
            return out
        out["disk"] = "match" if digest == expected else "differs"
        return out

    def write_status(self, write: dict[str, Any], *, disk: bool = True,
                     max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
        record = self.record_status(write)
        result: dict[str, Any] = {"record": record}
        if disk and write.get("frame") == "repo":
            result.update(self.disk_status(write["path"], write.get("sha256"),
                                           identity=write.get("identity"),
                                           max_bytes=max_bytes))
        result["status"] = _headline(record["status"], result.get("disk") if disk else None,
                                     write.get("action"))
        if (disk and result["status"] == "unknown" and result.get("disk") == "match"
                and not self._background_open() and self._identity_unchanged(write)):
            # The record cannot account for everything since this write,
            # but the file itself can: it still has exactly the identity it
            # had right after the write, and its ctime moves on any change
            # and cannot be set back. Nothing has touched it since.
            result["status"] = "current"
            result["basis"] = "identity-unchanged-since-write"
        return result

    def _background_open(self) -> bool:
        """Whether some background job may still be running. Identity
        continuity is then not used: a process still holding the file open
        (a shared memory mapping, for one) can change it without moving its
        timestamps until it flushes."""
        if getattr(self, "_bg_open", None) is None:
            # A job past the journal's age bound no longer blocks this (it
            # stays a gap in the record): a mapping left unflushed for a day
            # is not a realistic case, and a Codex job never reports an end.
            open_ = any(g.get("kind") == "background-job"
                        and (g.get("journal") or {}).get("post_seq") is None
                        and not (g.get("journal") or {}).get("expired")
                        for g in self.gaps)
            # A call flagged background at Pre whose launch never reached
            # the journal (its Post failed) is just as open.
            open_ = open_ or any(i.get("background") and i.get("post_seq") is None
                                 and not i.get("expired")
                                 for i in self.journal_now.values())
            self._bg_open = open_
        return self._bg_open

    def _identity_unchanged(self, write: dict[str, Any]) -> bool:
        ident = write.get("identity")
        if not isinstance(ident, dict) or write.get("action") == "deleted":
            return False
        if write.get("evidence") != "observed" or not isinstance(write.get("sha256"), str):
            return False
        keys = ("dev", "ino", "size", "mtime_ns", "ctime_ns")
        if not all(isinstance(ident.get(k), int) for k in keys):
            return False
        if ident["ctime_ns"] % 1_000_000_000 == 0 and ident["mtime_ns"] % 1_000_000_000 == 0:
            return False  # whole-second timestamps: a change in the same second hides
        rel, _ = io_observer.repo_relative_unfollowed(
            os.path.join(self.root_real, write["path"]), self.root_real)
        if rel is None:
            return False
        try:
            st = os.lstat(os.path.join(self.root_real, rel))
        except OSError:
            return False
        now = io_observer.identity_of(st)
        return all(getattr(now, k) == ident[k] for k in keys)


def _headline(record: str, disk: str | None, action: str | None) -> str:
    if record in ("superseded", "superseded-unverified"):
        return record
    if record == "current-in-record":
        if disk is None:
            return "current-in-record"
        if action == "deleted":
            # Only a path shown to exist again is a change outside the
            # record; one that could not be checked stays unverified.
            if disk == "missing":
                return "current"
            return "changed-outside-record" if disk in ("match", "differs") else "unverified"
        return {"match": "current", "differs": "changed-outside-record",
                "missing": "missing-on-disk"}.get(disk, "unverified")
    return "unknown"


def _slim_event_ref(event: dict[str, Any] | None) -> dict[str, Any] | None:
    """Event reference for nested per-write/per-read summaries (omits bulky `declared_outputs`)."""
    if event is None or "declared_outputs" not in event:
        return event
    return {k: v for k, v in event.items() if k != "declared_outputs"}


def _write_summary(write: dict[str, Any], index: Index) -> dict[str, Any]:
    journal = write.get("journal") or None
    return {
        "path": write["path"], "call": write.get("call"),
        "observation_id": write.get("observation_id"), "action": write.get("action"),
        "change": write.get("change"), "sha256": write.get("sha256"),
        "hash_status": write.get("hash_status"), "hash_origin": write.get("hash_origin"),
        "evidence": write.get("evidence"), "attribution": write.get("attribution"),
        "overlapping": write.get("overlapping") or [],
        **({"candidates": write["candidates"]} if write.get("candidates") else {}),
        "incomplete": bool(write.get("incomplete")), "source": write.get("source"),
        "tool": write.get("tool"), "tool_outcome": write.get("tool_outcome"),
        "events": [_slim_event_ref(index.events.get(e, {"event_id": e}))
                   for e in write.get("events") or []],
        **({"via_directory": write["via_directory"]} if write.get("via_directory") else {}),
        **({"declared_steps": [{**(_slim_event_ref(index.events.get(s["event_id"], {"event_id": s["event_id"]})) or {}),
                                "declared_hash_origin": s["hash_origin"],
                                **({"via_directory": s["via_directory"]}
                                   if s.get("via_directory") else {})}
                               for s in write["declared_steps"]]}
           if write.get("declared_steps") else {}),
        "journal": journal, "order_basis": "journal" if journal else "clock",
        "observed_at": write.get("observed_at"), "ts": write.get("ts"),
    }


def _gap_summary(gap: dict[str, Any]) -> dict[str, Any]:
    return {k: gap.get(k) for k in ("kind", "scope", "path", "call", "observation_id",
                                    "event_id", "reason", "source", "observed_at", "ts")
            if gap.get(k) is not None}


# --------------------------------------------------------------------------
# Queries


def _resolve_pending(index: Index, sha256: str, max_bytes: int) -> list[dict[str, Any]]:
    """Observed writes whose hash was pending at Post but whose file still
    has the identity the observer recorded, and now hashes to ``sha256``."""
    resolved = []
    for write in index.writes:
        if write.get("sha256") is None and write.get("identity") and write.get("frame") == "repo":
            # A cheap identity check first: only a file that still has the
            # observed identity is worth hashing.
            try:
                st = os.lstat(os.path.join(index.root_real, write["path"]))
            except (OSError, ValueError):
                continue
            ident = write["identity"]
            if any(ident.get(k) != getattr(st, f"st_{k}") for k in
                   ("dev", "ino", "size", "mtime_ns", "ctime_ns")):
                continue
            disk = index.disk_status(write["path"], None, identity=write["identity"],
                                     max_bytes=max_bytes)
            if disk.get("resolved_sha256") == sha256:
                resolved.append(write)
    return resolved


def query_hash(index: Index, sha256: str, *, disk: bool = True,
               max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
    producers = [w for w in index.writes if w.get("sha256") == sha256]
    if disk:
        producers.extend(_resolve_pending(index, sha256, max_bytes))
    readers = [r for r in index.reads if r.get("sha256") == sha256]
    paths: dict[str, dict[str, Any]] = {}
    for write in sorted(producers, key=_clock):
        entry = paths.setdefault(write["path"], {"path": write["path"], "writes": [],
                                                 "readers": []})
        entry["writes"].append({**_write_summary(write, index),
                                **index.write_status(write, disk=disk, max_bytes=max_bytes)})
    order = {"pre-run-proven": 0, "hashed-at-post": 1, "observed": 1,
             "declared-tool-verified": 1, "hook-post": 2, "declared-at-export": 2,
             "unknown": 3}
    for read in sorted(readers, key=lambda r: order.get(r.get("hash_origin"), 4)):
        entry = paths.setdefault(read["path"], {"path": read["path"], "writes": [],
                                                "readers": []})
        entry["readers"].append({**read, "event": _slim_event_ref(index.events.get(read["event_id"]))})
    for entry in paths.values():
        if not entry["writes"]:
            entry["record"] = _no_write_record(index)
            if disk:
                entry.update(index.disk_status(entry["path"], sha256, max_bytes=max_bytes))
    return {"schema": QUERY_SCHEMA, "selector": {"hash": sha256},
            "found": bool(producers or readers),
            "readers": len({r["event_id"] for r in readers}),
            "producers": len({w["call"] or w["events"][0] for w in producers}),
            "paths": list(paths.values()), "coverage": _coverage(index)}


def _no_write_record(index: Index) -> dict[str, Any]:
    """With no observation store at all (a host package that installs no
    observer, such as an Antigravity package from before its PreToolUse
    observer), the absence of a write proves nothing."""
    if any(s.startswith("store:") for s in index.sources):
        return {"status": "no-recorded-write"}
    return {"status": "no-recorded-write", "reasons": ["no-observations"]}


def query_path(index: Index, path: str, *, disk: bool = True,
               max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
    selector = path
    if path and not os.path.isabs(path) and ".." not in path.split("/"):
        # An existing file is looked up in the spelling its directory lists
        # (the one the record uses): `readme.md` on a case-insensitive
        # volume is `README.md`'s history, not an empty one.
        spelled = io_observer.canonical_spelling(index.root_real, path)
        if spelled:
            path = spelled
    writes = index.writes_at(path)
    readers = [r for r in index.reads if r["path"] == path]
    # Outputs a step declares with no hash to place (a folder, a file
    # changed since the run) are still named, along with unverified declared
    # directory outputs whose folder contains `path` (never through symlinks or
    # escaping paths, and never fabricating a file-level sha256).
    declared: list[dict[str, Any]] = []
    exact_step_ids: set[str] = set()
    for ref in index.events.values():
        if ref.get("kind") != "declared_step":
            continue
        eid = ref["event_id"]
        if any(path == w["path"] and eid in (w.get("events") or []) for w in writes):
            continue
        for out in ref.get("declared_outputs") or []:
            if out.get("path") == path:
                item: dict[str, Any] = {"event": _slim_event_ref(ref), "hash_status": out["hash_status"]}
                if out.get("via_directory"):
                    item["via_directory"] = out["via_directory"]
                declared.append(item)
                exact_step_ids.add(eid)
    safe_path = _declared_path(path)
    if safe_path is not None and index.declared_dir_outputs:
        safe_rel, _ = io_observer.repo_relative_unfollowed(
            os.path.join(index.root_real, safe_path), index.root_real
        )
        safe_ok = safe_rel is not None
        if safe_ok:
            try:
                st_path = os.lstat(os.path.join(index.root_real, safe_rel))
                if not stat.S_ISREG(st_path.st_mode):
                    safe_ok = False
            except FileNotFoundError:
                pass
            except OSError:
                safe_ok = False
        if safe_ok:
            joined_step_ids = {
                s["event_id"]
                for w in writes
                for s in (w.get("declared_steps") or [])
                if isinstance(s, dict) and isinstance(s.get("event_id"), str)
            }
            covered_step_ids = exact_step_ids | joined_step_ids | {
                eid for w in writes for eid in (w.get("events") or [])
            }
            for dir_out in index.declared_dir_outputs:
                eid = dir_out.get("event_id")
                out_dir = _declared_path(dir_out.get("path"))
                if not isinstance(eid, str) or eid in covered_step_ids or out_dir is None:
                    continue
                if not _strict_child_path(safe_path, out_dir):
                    continue
                dir_rel, _ = io_observer.repo_relative_unfollowed(
                    os.path.join(index.root_real, out_dir), index.root_real
                )
                if dir_rel is None:
                    continue
                try:
                    st_dir = os.lstat(os.path.join(index.root_real, dir_rel))
                    if not stat.S_ISDIR(st_dir.st_mode):
                        continue
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                ref = index.events.get(eid)
                if ref is None:
                    continue
                declared.append({
                    "event": _slim_event_ref(ref),
                    "hash_status": "directory",
                    "matched_directory": out_dir,
                })
                covered_step_ids.add(eid)
    history = [{**_write_summary(w, index), **index.write_status(w, disk=disk,
                                                                 max_bytes=max_bytes)}
               for w in writes]
    result: dict[str, Any] = {
        "schema": QUERY_SCHEMA, "selector": {"path": selector},
        "found": bool(writes or readers or declared), "writes": history,
        "readers": [{**r, "event": _slim_event_ref(index.events.get(r["event_id"]))}
                    for r in readers],
        **({"declared_outputs": declared} if declared else {}),
        "coverage": _coverage(index),
    }
    if not writes:
        result["record"] = _no_write_record(index)
        if disk:
            result.update(index.disk_status(path, None, max_bytes=max_bytes))
    return result


def query_event(index: Index, event_id: str, *, disk: bool = True,
                max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
    ref = index.events.get(event_id)
    reads = [r for r in index.reads if r["event_id"] == event_id]
    writes = [w for w in index.writes if event_id in (w.get("events") or [])]
    # Observed writes of the same bytes a declared step recorded: a content
    # match, not evidence that the call was the step's run.
    matching = [w for w in index.writes if w not in writes
                and any(s["event_id"] == event_id for s in w.get("declared_steps") or [])]

    def summary(w: dict[str, Any]) -> dict[str, Any]:
        return {**_write_summary(w, index), **index.write_status(w, disk=disk,
                                                                 max_bytes=max_bytes)}

    result = {
        "schema": QUERY_SCHEMA, "selector": {"event": event_id},
        "found": ref is not None, "event": ref, "reads": reads,
        "writes": [summary(w) for w in writes],
        "coverage": _coverage(index),
    }
    if matching:
        result["matching_writes"] = [summary(w) for w in matching]
    return result


def _coverage(index: Index) -> dict[str, Any]:
    kinds: dict[str, int] = {}
    for gap in index.gaps:
        kinds[gap.get("kind", "unknown")] = kinds.get(gap.get("kind", "unknown"), 0) + 1
    return {
        "manifests": sum(1 for s in index.sources if s.startswith("manifest:")),
        "stores": sum(1 for s in index.sources if s.startswith("store:")),
        "declared_records": sum(1 for s in index.sources if s.startswith("declared:")),
        "events": len(index.events), "observed_calls": len(index.observations),
        "writes": len(index.writes), "reads": len(index.reads), "gaps": kinds,
    }


def summary(index: Index) -> dict[str, Any]:
    return {"schema": INDEX_SCHEMA, "root": index.root_real,
            "builder_version": BUILDER_VERSION, "coverage": _coverage(index)}


# --------------------------------------------------------------------------
# CLI


def _repo_root(start: Path) -> Path:
    for candidate in (start, *start.parents):
        if (candidate / ".living").is_dir():
            return candidate
    return start


def _step_label(event: dict[str, Any] | None) -> str | None:
    workflow = (event or {}).get("workflow")
    if not isinstance(workflow, dict):
        return None
    where = f" ({workflow['file']})" if workflow.get("file") else ""
    return f"declared step {workflow.get('tool')} {workflow.get('step')}{where}"


def _write_lines(write: dict[str, Any], indent: str) -> None:
    for event in write.get("events") or []:
        label = _step_label(event)
        if label:
            origin = f" [{write.get('hash_origin')}]" if write.get("evidence") == "declared" \
                else ""
            print(f"{indent}by {label}{origin}")
    for event in write.get("declared_steps") or []:
        label = _step_label(event)
        if label:
            via = f" via {event['via_directory']}" if event.get("via_directory") else ""
            print(f"{indent}declared by {label} [{event.get('declared_hash_origin')}]{via}")


def _print_text(result: dict[str, Any]) -> None:
    selector = result.get("selector", {})
    print(f"query {json.dumps(selector)}: {'found' if result.get('found') else 'nothing recorded'}")
    for entry in result.get("paths", []):
        print(f"  {entry['path']}")
        for write in entry.get("writes", []):
            print(f"    written by call {write.get('call')} -> {write['status']}"
                  f" (record: {write['record']['status']}, disk: {write.get('disk', '-')})")
            _write_lines(write, "      ")
            sup = write["record"].get("superseded_by")
            if sup:
                print(f"      superseded by call {sup.get('call')} ({sup.get('action')})")
            for reason in write["record"].get("reasons") or []:
                print(f"      reason: {reason}")
        for read in entry.get("readers", []):
            event = read.get("event") or {}
            print(f"    read by {read['event_id']} [{read.get('hash_origin')}]"
                  f" {event.get('script') or _step_label(event) or ''}")
        if not entry.get("writes"):
            print(f"    no recorded write; disk: {entry.get('disk', '-')}")
    for write in result.get("writes", []):
        print(f"  write {write.get('call')} {write.get('action')} {write.get('sha256')}"
              f" -> {write['status']}")
        _write_lines(write, "    ")
    for read in result.get("readers", []):
        print(f"  read by {read['event_id']} [{read.get('hash_origin')}]"
              f" {_step_label(read.get('event')) or ''}".rstrip())
    for item in result.get("declared_outputs", []):
        where = f" (in {item['matched_directory']})" if item.get("matched_directory") else ""
        print(f"  declared by {_step_label(item.get('event'))} [{item.get('hash_status')}]{where}")
    gaps = result.get("coverage", {}).get("gaps") or {}
    if gaps:
        print("  gaps in the record: " + ", ".join(f"{k}={v}" for k, v in sorted(gaps.items())))


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=None,
                        help="Repository root (default: nearest ancestor with .living/).")
    parser.add_argument("--state-dir", type=Path, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="Refresh the cached index and print a summary.")
    build.add_argument("--json", action="store_true")
    query = sub.add_parser("query", help="Answer one provenance question.")
    selector = query.add_mutually_exclusive_group(required=True)
    selector.add_argument("--hash")
    selector.add_argument("--path")
    selector.add_argument("--event")
    query.add_argument("--json", action="store_true")
    query.add_argument("--record-only", action="store_true",
                       help="Do not read the disk; report the record's verdict only.")
    query.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    query.add_argument("--no-write", action="store_true",
                       help="Never write the cache (read-only callers).")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(os.path.abspath(args.root)) if args.root else _repo_root(Path.cwd())
    if args.command == "build":
        index = load(root, args.state_dir)
        result = summary(index)
        print(json.dumps(result, indent=2) if args.json else
              f"lineage index for {result['root']}: {json.dumps(result['coverage'])}")
        return 0
    if args.hash is not None and (len(args.hash) != 64
                                  or any(c not in "0123456789abcdef" for c in args.hash)):
        print("lineage_index: --hash must be a lowercase 64-hex sha256", file=sys.stderr)
        return 2
    path = args.path
    if path is not None:
        if "\0" in path or ".." in Path(path).parts:
            print("lineage_index: --path must not climb (`..`)", file=sys.stderr)
            return 2
    index = load(root, args.state_dir, write=not args.no_write)
    disk = not args.record_only
    if args.hash is not None:
        result = query_hash(index, args.hash, disk=disk, max_bytes=args.max_bytes)
    elif path is not None:
        if os.path.isabs(path):
            rel, _ = io_observer.repo_relative_unfollowed(path, index.root_real)
            path = rel or path
        result = query_path(index, os.path.normpath(path), disk=disk, max_bytes=args.max_bytes)
    else:
        result = query_event(index, args.event, disk=disk, max_bytes=args.max_bytes)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        _print_text(result)
    return 0 if result.get("found") else 1


if __name__ == "__main__":
    sys.exit(main())
