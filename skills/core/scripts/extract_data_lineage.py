#!/usr/bin/env python3
"""extract_data_lineage — consolidate per-session data lineage events into a manifest.

Inputs:
    --events-file: path to NDJSON events file (one event per line, written by
        the future mycelium-data-tracker.sh PostToolUse hook). Each event
        captures one execution of an analysis script (python/R/Rscript/jupyter)
        or pipeline entry point (shell script, Snakefile, sbatch job, main.nf)
        and the data files it touched.
    --output: path to write the consolidated manifest JSON.
    --session-id: session ID for the manifest header.
    --repo-root: repo root used for relativizing paths in the manifest.

Output:
    A JSON manifest at --output with the shape:
        {
          "session_id": "...",
          "repo_root": "...",
          "git_sha": "...",
          "started_at": "...",
          "ended_at": "...",
          "n_actions": N,
          "agents_seen": ["main", "<subagent-id>", ...],
          "actions": [<event 1>, <event 2>, ...],
          "summary": {
            "unique_inputs": [{"path", "sha256"}, ...],
            "unique_outputs": [{"path", "sha256"}, ...],
            "total_wall_seconds": N | null,   # null when no action was timed
            "timed_action_count": N,
            "total_action_count": N,
            "known_exit_count": N,
            "failed_action_count": N,
            "scripts_executed": [...],
            "skipped_count": N,              # skip records the recorder could not record
            "skipped_call_count": N,         # distinct calls represented by skipped records
            "data_command_count": N,         # other Bash calls that touched data
            "observed_change_count": N       # distinct paths created/modified/deleted in observations
          },
          "skipped": [<skip 1>, ...],
          "data_commands": [<data command 1>, ...],
          "extraction_warnings": [...]
        }

Skip shape (NDJSON, `"kind": "skip"`) — written by the tracker hook when it
meant to record a command and could not, so a missing event is never read as
"nothing ran":
    {"ts", "kind": "skip", "skip_id", "skip_reason": "extractor-failed" | ...,
     "detail": "exit 3", "bash_cmd", "bash_exit", "agent_id", "agent_type"}
A skip_id is counted once even if a retried transfer repeated the record.
Manifests written before skips existed have no `skipped` key; read it as
unknown, not as zero.

Data command shape (NDJSON, `"kind": "data_command"`) — one per Bash call that
touched data without a proven analysis run (`head data/x.csv`, `cp a.tsv
outputs/`, an inline read the detector rejects). It is NOT an action: it never
claims that an analysis ran, so it is kept apart from `actions`:
    {"ts", "kind": "data_command", "event_id", "bash_cmd", "bash_exit", "cwd",
     "agent_id", "agent_type",
     "signals": ["data-path", "shell-io", "analysis-unproven"],
     "named_paths": [...],            # literal data-like words in the text;
                                      # mentions, not accesses; no direction
     "named_paths_truncated": bool,
     "analysis_candidates": [...],    # interpreter runs named but not proven
     "inputs":  [{"path", "sha256", "evidence": "redirection"|"cp"|"mv"}],
     "outputs": [{"path", "sha256", "evidence": ...}],  # only where shell
                                      # syntax proves direction, exit 0
     "io_detection": "unresolved"}
An event_id is counted once even if a retried transfer repeated the record.
Manifests written before data commands existed have no `data_commands` key;
read it as unknown, not as zero.

Event shape (NDJSON, one line each) — produced by the tracker hook:
    {
      "ts": "2026-05-26T15:32:11Z",
      "agent_id": null,                      # subagent id or null
      "agent_type": null,                    # subagent type or null
      "bash_cmd": "python analysis/foo.py",
      "bash_exit": 0,
      "bash_wall_s": 4.7,
      "script": "analysis/foo.py",           # or null for `-c` inline
      "script_sha256": "ab12...",            # may be null → compute from disk
      "script_source": "...",                # embedded if <100KB else null
      "script_candidate": null,              # R run with an uncertain script:
                                             # the file word the command names
      "git_sha": "c3d4...",
      "inputs":  [{"path", "sha256", "n_rows"?}],
      "outputs": [{"path", "sha256", "n_rows"?}],
      "io_detection": "static" | "unresolved",
      "lineage_warnings": ["..."],
      "filters_detected": ["df.query(...)", ...],
      "seeds_detected": [42, ...]
    }

Observation fields (events and data commands from an observing recorder):
    "observation_id": "<host>:<tool_use_id>" | null,
    "observation_status": "no-known-overlap" | "overlap" | "background"
                          | "unavailable" | null,
    "observation_session": host session id | null,
    "observation_reason": why unavailable (only when present),
  and on each inferred input/output record:
    "source": "inferred-static" | "inferred-repository" | "inferred-shell",
    "hash_status": "hashed" | "cached" | "pending" | "unstable" | ...,
    "pre_run_proven": bool,          # inputs: hash is the pre-run content
    "proof_reason": "changed-during-call" | "racy-timestamp" | ...,
    "observed_change": "created" | "modified" | "deleted" | "unchanged"
                       | "unwatched" | "outside-scope"
                       | "unknown-capped",  # joined at Stop; absent when
                                            # the observation has no changes
  A null `observation_id` means the call was not observed (older recorder,
  host without PreToolUse): unknown, never "nothing changed".

Manifest additions:
    "observations": [<observation record>, ...],   # each referenced one,
                                    # from .mycelium/io/obs/<host>/<sid>.ndjson
    "summary": {..., "observation_counts": {"<status>": N},
                "observations_missing": ["<observation_id>", ...]}
  The observation record is documented in io_observer.py. It lists the
  files the call changed (created / modified / deleted, rename candidates,
  metadata-only changes) with before/after hashes, the overlapping calls,
  and the watched scope; it never lists reads.

Design notes:
- The extractor is FORGIVING. Missing fields default to safe values. Invalid
  JSON lines are logged as warnings and skipped. Files that no longer exist
  on disk are recorded with sha256=null and a `_missing` marker.
- For records from recorders older than the observation protocol, the
  extractor COMPUTES missing SHAs from disk at Stop. A record that carries
  `hash_status`, `source`, or `pre_run_proven` is never enriched: its hash,
  or its explicit absence, describes the content at the time of the call.
- Files >100 MB get path+size only (sha256: null, _skipped_too_large: true)
  in old-format records.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

SIZE_LIMIT_BYTES = 100 * 1024 * 1024  # 100 MB
TABULAR_SUFFIXES = {".parquet", ".csv", ".tsv", ".feather", ".arrow", ".h5ad"}


def sha256_file(path: Path) -> str | None:
    """SHA256 of a file, chunked. Returns None if file too large or unreadable."""
    if not path.exists() or not path.is_file():
        return None
    size = path.stat().st_size
    if size > SIZE_LIMIT_BYTES:
        return None
    h = hashlib.sha256()
    try:
        fd = _open_regular_fd(path)
        if fd is None:
            return None
        with os.fdopen(fd, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _open_regular_fd(path: Path) -> int | None:
    """A read descriptor for ``path`` only if it is a regular file once
    opened. The open never blocks, so a path swapped for a FIFO after the
    caller's check cannot hang Stop."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return fd
    os.close(fd)
    return None


def n_rows_if_tabular(path: Path) -> int | None:
    """Best-effort row count for tabular formats. Returns None on any failure."""
    if not path.exists() or path.suffix.lower() not in TABULAR_SUFFIXES:
        return None
    try:
        suffix = path.suffix.lower()
        if suffix == ".parquet":
            try:
                import pyarrow.parquet as pq

                return pq.ParquetFile(path).metadata.num_rows
            except ImportError:
                return None
        if suffix in (".csv", ".tsv"):
            fd = _open_regular_fd(path)
            if fd is None:
                return None
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
                return sum(1 for _ in f) - 1  # minus header
        if suffix == ".h5ad":
            try:
                import anndata as ad

                return ad.read_h5ad(path, backed="r").n_obs
            except ImportError:
                return None
        if suffix in (".feather", ".arrow"):
            try:
                import pyarrow.feather as fea

                return fea.read_table(path).num_rows
            except ImportError:
                return None
    except Exception:
        return None
    return None


# Keys written at hook time under the observation protocol. A record that has
# any of them was captured by an observing recorder: its hash (or its
# explicit absence) describes the content at the time of the call, so Stop
# never fills or replaces it from what the file holds now.
_PROTOCOL_KEYS = ("hash_status", "source", "pre_run_proven", "rel_path")
_OBSERVATION_FIELDS = (
    "observation_id",
    "observation_status",
    "observation_session",
    "observation_reason",
)


def enrich_file_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Fill in sha256/n_rows for a file record if missing and file exists on disk.

    Only for records from recorders older than the observation protocol: a
    newer record keeps exactly what it was given at hook time.
    """
    out = dict(rec)
    if any(key in out for key in _PROTOCOL_KEYS):
        return out
    path_str = out.get("path")
    if not path_str or out.get("_missing"):
        # The hook found nothing at this path when the command ran; a file
        # created there later is not what the command touched.
        return out
    path = Path(path_str)
    if not path.exists():
        out["_missing"] = True
        return out
    if not path.is_file():
        # A FIFO, device, or directory: opening it to hash or count rows
        # could block Stop forever, and it has no content snapshot anyway.
        out.setdefault("sha256", None)
        return out
    size = path.stat().st_size
    out.setdefault("size_bytes", size)
    if size > SIZE_LIMIT_BYTES:
        out.setdefault("sha256", None)
        out["_skipped_too_large"] = True
        return out
    if "sha256" not in out or out["sha256"] is None:
        out["sha256"] = sha256_file(path)
    if "n_rows" not in out:
        n = n_rows_if_tabular(path)
        if n is not None:
            out["n_rows"] = n
    return out


# --- the commit allowlist ---------------------------------------------------
#
# A manifest is committed; the event queue it is built from is transient.
# Every free-text field of every record a manifest holds keeps only words
# the allowlist in lineage_redact knows to be safe (TEXT_POLICY): vocabulary
# command words, option and assignment names of the fixed shape, short
# numbers, operators, and exactly the record's own EVIDENCE-BACKED paths.
# Anything else becomes `<v>`. Embedded script source is never committed
# (its digest is).
#
# A path is evidence-backed when the record holds proof the file was there:
# a digest actually taken (`sha256`, `observed_sha256`, or the script's
# `script_sha256`) or an observed change entry. An operand as typed, a
# config that was missing or unresolved, an unreadable script, a named path
# nobody hashed: none of these proves anything, so none lends a word to the
# command text. A config record without evidence also has its `path` and
# `rel_path` replaced by `<v>`. Consolidating committed text reads no file
# system (a named path is never checked on disk: an unresponsive mount would
# hang Stop).

TEXT_POLICY = "allowlist-v1"
_HEX64_RX = re.compile(r"[0-9a-f]{64}\Z")
_OBSERVED_CHANGES = frozenset({"created", "modified", "deleted"})
_LR: Any = None
_HERE = os.path.dirname(os.path.abspath(__file__))


def _lr() -> Any:
    global _LR
    if _LR is None:
        here = _HERE
        if here not in sys.path:
            sys.path.insert(0, here)
        import lineage_redact

        _LR = lineage_redact
    return _LR


def _digest(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RX.match(value))


def _has_evidence(rec: Any) -> bool:
    """A file record whose file was provably there: hashed, or in an
    observation's change list."""
    if not isinstance(rec, dict):
        return False
    return (_digest(rec.get("sha256")) or _digest(rec.get("observed_sha256"))
            or rec.get("observed_change") in _OBSERVED_CHANGES)


def _commit_file_records(records: Any) -> Any:
    """Input and output records in a committed manifest. A record with no
    evidence that its file was ever there (no hash, no observed change, no
    size) names a file that does not exist: its path may be any word the
    command held (`cp TOKEN out`), so it becomes `<v>`. A file that exists
    with a pending or skipped hash keeps its path; the index matches on it."""
    if not isinstance(records, list):
        return records
    out = []
    for rec in records:
        if isinstance(rec, dict) and not _has_evidence(rec) \
                and not isinstance(rec.get("size_bytes"), int):
            rec = {**rec, **{k: _lr().COMMIT_VALUE for k in ("path", "rel_path")
                             if isinstance(rec.get(k), str)}}
        out.append(rec)
    return out


def _evidence_paths(records: Any) -> list[str]:
    out: list[str] = []
    for rec in records if isinstance(records, list) else []:
        if _has_evidence(rec):
            out.extend(rec[k] for k in ("path", "rel_path") if isinstance(rec.get(k), str))
    return out


def _commit_config_files(configs: Any) -> Any:
    """Config records under the allowlist: one with evidence keeps its path;
    any other (missing, unresolved, remote, unhashed) has `path` and
    `rel_path` as `<v>`, since they are only the operand as typed."""
    lr = _lr()
    if not isinstance(configs, list):
        return configs
    out = []
    for config in configs:
        if not isinstance(config, dict):
            out.append(config)
            continue
        config = dict(config)
        if not _has_evidence(config):
            for key in ("path", "rel_path"):
                if isinstance(config.get(key), str):
                    config[key] = lr.COMMIT_VALUE
        out.append(config)
    return out


def _commit_env(env: Any, keep: set[str]) -> Any:
    lr = _lr()
    if not isinstance(env, dict):
        return env
    out: dict[str, Any] = {}
    hidden = 0
    for name, value in env.items():
        if not lr._name_ok(str(name)):
            # The same name rule as the command text: a name that is not
            # plainly a variable name may itself be a credential.
            hidden += 1
            out[f"{lr.COMMIT_VALUE}#{hidden}"] = lr.COMMIT_VALUE
            continue
        secret = lr.is_secret_name(str(name))
        if isinstance(value, str):
            out[name] = lr.commit_safe_value(value, keep, secret)
        elif isinstance(value, dict) and isinstance(value.get("text"), str):
            out[name] = {**value, "text": lr.commit_safe_value(value["text"], keep, secret)}
        else:
            out[name] = value
    return out


_COMMIT_SEED_FLAGS = frozenset({"--seed", "--random-state", "--random_state", "--random-seed"})


def _short_seed(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and \
        _lr()._is_number(str(value))


def _argv_seed_survives(value: int, lists: list[list[Any]]) -> bool:
    """A seed read from the arguments is published only where the committed
    argv still shows it: a seed flag and its value both kept, adjacent
    (`--seed 42`) or joined (`--seed=42`). A value the argv masked (too long,
    after `--`, consumed by a secret flag) is never republished here."""
    text = str(value)
    for words in lists:
        for index, word in enumerate(words):
            if not isinstance(word, str):
                continue
            name, eq, rest = word.partition("=")
            if name not in _COMMIT_SEED_FLAGS:
                continue
            if eq and rest == text:
                return True
            if not eq and index + 1 < len(words) and words[index + 1] == text:
                return True
    return False


def _commit_seeds(step: dict[str, Any]) -> None:
    """`step.seeds` under the committed policy (after the argv is committed):
    an argv seed survives only as the committed argv shows it; a source seed
    (the source is not committed) only under the short-number rule."""
    seeds = step.get("seeds")
    if not isinstance(seeds, list):
        step.pop("seeds", None)
        return
    lists = [step[k] for k in ("script_args", "argv") if isinstance(step.get(k), list)]
    kept = []
    for seed in seeds:
        if not isinstance(seed, dict) or not _short_seed(seed.get("value")):
            continue
        if seed.get("origin") == "argv" and not _argv_seed_survives(seed["value"], lists):
            continue
        kept.append(seed)
    if kept:
        step["seeds"] = kept
    else:
        step.pop("seeds", None)


def _commit_step(step: Any, keep: set[str], known: set[str] | None = None) -> Any:
    """``known``: the long option names the run's own source spells (the
    evidence that such a word in its arguments is one of its options)."""
    lr = _lr()
    if not isinstance(step, dict):
        return step
    step = dict(step)
    if "argv" in step:
        step["argv"] = lr.commit_safe_argv(step["argv"], keep, True, known)
    for key in ("script_args", "params"):
        if key in step:
            step[key] = lr.commit_safe_argv(step[key], keep, False, known)
    if "wrappers" in step:
        step["wrappers"] = lr.commit_safe_argv(step["wrappers"], keep, command_word=True)
    for key in ("executable", "interpreter"):
        if isinstance(step.get(key), str):
            step[key] = lr.commit_safe_argv([step[key]], keep, command_word=True)[0]
    if "env" in step:
        step["env"] = _commit_env(step["env"], keep)
    if "seeds" in step:
        _commit_seeds(step)
    return step


def _commit_word_list(words: Any, keep: set[str], allowed: tuple[str, ...] = ()) -> list[Any]:
    """Recorded words (named paths, candidates): each kept only if it is
    exactly an evidence-backed path (or a fixed marker), never by shape."""
    lr = _lr()
    return [w if (w in allowed or (isinstance(w, str) and lr._keep_match(w, keep)))
            else lr.COMMIT_VALUE for w in words or []]


def commit_event(event: dict[str, Any]) -> dict[str, Any]:
    """An analysis event as a committed manifest holds it."""
    lr = _lr()
    event = dict(event)
    for direction in ("inputs", "outputs"):
        event[direction] = _commit_file_records(event.get(direction))
    step = dict(event["step"]) if isinstance(event.get("step"), dict) else None
    if step is not None and "config_files" in step:
        step["config_files"] = _commit_config_files(step["config_files"])
    paths = [*_evidence_paths(event.get("inputs")), *_evidence_paths(event.get("outputs"))]
    if isinstance(event.get("script"), str) and _digest(event.get("script_sha256")):
        paths.append(event["script"])
    if step is not None:
        paths.extend(_evidence_paths(step.get("config_files")))
    keep = lr.commit_keep_paths(paths)
    candidate = event.get("script_candidate")
    # A candidate is never read (R may have run another file), so it is
    # kept only if it is exactly one of the record's evidence-backed paths.
    safe_candidate = candidate if not isinstance(candidate, str) or lr._keep_match(
        candidate, keep) else lr.COMMIT_VALUE
    source = event.pop("script_source", None)
    # A script file's embedded source, when that file is evidence-backed
    # (hashed), is evidence that a long option word is one of its options.
    # An inline body is not: it is part of the very command it would vouch
    # for (`python -c '"--tok"' --tok`). Nothing is read from disk here.
    file_backed = isinstance(event.get("script"), str) and _digest(event.get("script_sha256"))
    known = lr.commit_source_options(source) if file_backed else set()
    event["bash_cmd"] = lr.commit_safe_command(event.get("bash_cmd"), keep, known)
    if "script_candidate" in event:
        event["script_candidate"] = safe_candidate
    if isinstance(source, str):
        # The source itself stays in the machine-local event queue; its
        # digest (script_sha256) identifies it here.
        event["script_source_bytes"] = len(source.encode("utf-8"))
        event["script_source_lines"] = source.count("\n") + (
            0 if source.endswith("\n") else 1)
    replace = ((candidate, safe_candidate),) if isinstance(candidate, str) else ()
    event["lineage_warnings"] = [
        lr.commit_safe_prose(w, keep, replace) for w in event.get("lineage_warnings") or []
    ]
    # Unevaluated regex text from 0.9.7 recorders: free source text.
    event.pop("filters_detected", None)
    if step is not None:
        event["step"] = _commit_step(step, keep, known)
    if "seeds_detected" in event:
        # Source literals (the source is not committed): short numbers only.
        event["seeds_detected"] = [v for v in event.get("seeds_detected") or []
                                   if _short_seed(v)]
    return event


def commit_skip(skip: dict[str, Any]) -> dict[str, Any]:
    """A skip has no file records: nothing in it is evidence (an unreadable
    script's path is only the word the command used)."""
    lr = _lr()
    skip = dict(skip)
    keep: set[str] = set()
    skip["bash_cmd"] = lr.commit_safe_command(skip.get("bash_cmd"), keep)
    if skip.get("skip_reason") == "script-unreadable":
        skip["detail"] = lr.commit_safe_unreadable_detail(skip.get("detail"))
    elif skip.get("skip_reason") == "extractor-failed":
        safe_diag = lr.commit_safe_extractor_crash_detail(skip.get("detail"))
        skip["detail"] = (
            safe_diag if safe_diag is not None else lr.commit_safe_prose(skip.get("detail"), keep)
        )
    else:
        skip["detail"] = lr.commit_safe_prose(skip.get("detail"), keep)
    return skip


def commit_data_command(record: dict[str, Any]) -> dict[str, Any]:
    lr = _lr()
    record = dict(record)
    for direction in ("inputs", "outputs"):
        if direction in record:
            record[direction] = _commit_file_records(record.get(direction))
    # A path shape is not proof (`data/<token>` is shaped like one), and
    # neither is a check on disk at Stop (it can hang on a dead mount): a
    # named word is kept only if it is exactly one of the record's own
    # evidence-backed file records.
    evidence = lr.commit_keep_paths(
        [*_evidence_paths(record.get("inputs")), *_evidence_paths(record.get("outputs"))])
    record["named_paths"] = _commit_word_list(record.get("named_paths"), evidence)
    record["analysis_candidates"] = _commit_word_list(
        record.get("analysis_candidates"), evidence, ("(inline)",))
    # The cwd and repository root are host-supplied structured fields the
    # record publishes anyway; their spellings may stay in the command.
    roots = [record[k] for k in ("cwd", "repo_root") if isinstance(record.get(k), str)]
    keep = evidence | lr.commit_keep_paths(roots)
    record["bash_cmd"] = lr.commit_safe_command(record.get("bash_cmd"), keep)
    if isinstance(record.get("step"), dict):
        record["step"] = _commit_step(record["step"], keep)
    return record


def commit_observation(observation: Any) -> Any:
    lr = _lr()
    if not isinstance(observation, dict) or not isinstance(observation.get("bash_cmd"), str):
        return observation
    # The observer stores this form; an older store holds text it did not.
    return {**observation, "bash_cmd": lr.commit_observation_command(observation)}


def normalize_event(
    raw: dict[str, Any], warnings: list[str], idx: int
) -> dict[str, Any] | None:
    """Normalize one event record. Returns None if the event is unusable."""
    if not isinstance(raw, dict):
        warnings.append(f"event[{idx}]: not a JSON object, skipped")
        return None
    if "ts" not in raw:
        warnings.append(f"event[{idx}]: missing 'ts', skipped")
        return None

    event = {
        "ts": raw["ts"],
        "agent_id": raw.get("agent_id"),
        "agent_type": raw.get("agent_type"),
        "bash_cmd": raw.get("bash_cmd"),
        "bash_exit": raw.get("bash_exit"),
        "bash_wall_s": raw.get("bash_wall_s"),
        "script": raw.get("script"),
        "script_sha256": raw.get("script_sha256"),
        "script_source": raw.get("script_source"),
        "script_candidate": raw.get("script_candidate"),
        "git_sha": raw.get("git_sha"),
        "inputs": [enrich_file_record(r) for r in (raw.get("inputs") or [])],
        "outputs": [enrich_file_record(r) for r in (raw.get("outputs") or [])],
        "io_detection": raw.get("io_detection")
        or ("static" if raw.get("inputs") or raw.get("outputs") else "unresolved"),
        "lineage_warnings": list(raw.get("lineage_warnings") or []),
        "filters_detected": list(raw.get("filters_detected") or []),
        "seeds_detected": list(raw.get("seeds_detected") or []),
        **_observation_link(raw),
        **_identity(raw),
    }
    if "event_id" in raw and not (isinstance(raw.get("event_id"), str) and raw["event_id"]):
        warnings.append(
            f"event[{idx}]: analysis event had missing or malformed event_id; omitted"
        )
    if "filters_detected" not in raw:
        # v2 recorders no longer collect it (unevaluated regex text); a
        # historical record keeps whatever it had.
        del event["filters_detected"]
    if isinstance(raw.get("step"), dict):
        event["step"] = raw["step"]
    if raw.get("script_sha256_of") == "sanitized":
        # An older recorder hashed a redacted source: the label travels
        # with that digest.
        event["script_sha256_of"] = "sanitized"
    if isinstance(raw.get("script_sha256_origin"), str) and raw.get("script_sha256") is not None:
        event["script_sha256_origin"] = raw["script_sha256_origin"]
    if raw.get("call_isolation") in ("single-stage", "unisolated"):
        event["call_isolation"] = raw["call_isolation"]
    if isinstance(raw.get("stages_not_recorded"), int):
        event["stages_not_recorded"] = raw["stages_not_recorded"]

    if event["script"] and event["script_sha256"] is None:
        _digest_script_file(event, Path(event["script"]))

    return event


def _digest_script_file(event: dict, script_path: Path) -> None:
    """The script file's digest, from one bounded read of a descriptor
    proven to be a regular file (a FIFO or device never blocks Stop)."""
    try:
        fd = _open_regular_fd(script_path)
    except OSError:
        return
    if fd is None:
        return
    try:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(SIZE_LIMIT_BYTES + 1)
    except OSError:
        return
    if len(data) <= SIZE_LIMIT_BYTES:
        event["script_sha256"] = hashlib.sha256(data).hexdigest()
        event["script_sha256_origin"] = "stop-backfill"


def normalize_skip(
    raw: dict[str, Any],
    warnings: list[str] | None = None,
    idx: int | None = None,
) -> dict[str, Any]:
    """Keep a skip record's known fields; it is evidence of a gap, not I/O."""
    raw_skip_id = raw.get("skip_id")
    if isinstance(raw_skip_id, str) and raw_skip_id:
        skip_id: str | None = raw_skip_id
    else:
        skip_id = None
        if raw_skip_id is not None and not isinstance(raw_skip_id, str):
            if warnings is not None:
                prefix = f"event[{idx}]: " if idx is not None else ""
                warnings.append(
                    f"{prefix}skip record had non-string skip_id; coerced to null"
                )
    raw_reason = raw.get("skip_reason")
    skip_reason = raw_reason if isinstance(raw_reason, str) and raw_reason else "unknown"
    raw_ts = raw.get("ts")
    ts = raw_ts if isinstance(raw_ts, str) else None
    raw_obs_id = raw.get("observation_id")
    raw_exit = raw.get("bash_exit")
    bash_exit = (
        raw_exit if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) else None
    )
    return {
        "ts": ts,
        "skip_id": skip_id,
        "skip_reason": skip_reason,
        # The call the skip belongs to, when known: the index reconciles a
        # skip with that call's observation instead of counting a gap.
        **({"observation_id": raw_obs_id}
           if isinstance(raw_obs_id, str) and raw_obs_id else {}),
        "detail": raw.get("detail") if isinstance(raw.get("detail"), str) else None,
        "bash_cmd": raw.get("bash_cmd") if isinstance(raw.get("bash_cmd"), str) else None,
        "bash_exit": bash_exit,
        "agent_id": raw.get("agent_id") if isinstance(raw.get("agent_id"), str) else None,
        "agent_type": raw.get("agent_type") if isinstance(raw.get("agent_type"), str) else None,
        **_identity(raw, minted=False),
    }


def normalize_data_command(
    raw: dict[str, Any],
    warnings: list[str] | None = None,
    idx: int | None = None,
) -> dict[str, Any]:
    """Keep a data command's known fields. Its file records were taken at
    hook time; a hash is filled only where none was recorded, and a path
    recorded as missing stays missing."""
    raw_event_id = raw.get("event_id")
    if isinstance(raw_event_id, str) and raw_event_id:
        event_id = raw_event_id
    else:
        canonical = json.dumps(raw, sort_keys=True, default=str, separators=(",", ":"))
        seed = f"{idx}:{canonical}" if idx is not None else canonical
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
        event_id = f"malformed-dc-{digest}"
        if warnings is not None:
            prefix = f"event[{idx}]: " if idx is not None else ""
            warnings.append(
                f"{prefix}data_command had missing or malformed event_id; "
                f"assigned synthetic id {event_id}"
            )
    raw_ts = raw.get("ts")
    ts = raw_ts if isinstance(raw_ts, str) else None
    raw_signals = raw.get("signals")
    signals = list(raw_signals) if isinstance(raw_signals, list) else []
    raw_exit = raw.get("bash_exit")
    bash_exit = (
        raw_exit if isinstance(raw_exit, int) and not isinstance(raw_exit, bool) else None
    )
    record = {
        "ts": ts,
        "event_id": event_id,
        "agent_id": raw.get("agent_id") if isinstance(raw.get("agent_id"), str) else None,
        "agent_type": raw.get("agent_type") if isinstance(raw.get("agent_type"), str) else None,
        "bash_cmd": raw.get("bash_cmd") if isinstance(raw.get("bash_cmd"), str) else None,
        "bash_exit": bash_exit,
        "cwd": raw.get("cwd") if isinstance(raw.get("cwd"), str) else None,
        "signals": signals,
        "named_paths": list(raw.get("named_paths") or []),
        "named_paths_truncated": bool(raw.get("named_paths_truncated")),
        "analysis_candidates": list(raw.get("analysis_candidates") or []),
        "inputs": [enrich_file_record(r) for r in (raw.get("inputs") or [])],
        "outputs": [enrich_file_record(r) for r in (raw.get("outputs") or [])],
        "io_detection": "unresolved",
        **_observation_link(raw),
        **_identity(raw, minted=False),
    }
    if isinstance(raw.get("step"), dict):
        record["step"] = raw["step"]
    return record


# v2 identity and frame fields. A field the record does not carry is left
# out rather than written as null, so a v1 record re-consolidated into a v2
# manifest still reads as v1 (no identity), never as "no host".
_IDENTITY_FIELDS = ("host", "host_session_id", "ts_ns", "repo_root")


def _identity(raw: dict[str, Any], *, minted: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _IDENTITY_FIELDS:
        if key not in raw:
            continue
        val = raw[key]
        if key == "ts_ns":
            if isinstance(val, int) and not isinstance(val, bool):
                out[key] = val
        elif val is None or isinstance(val, str):
            out[key] = val
    if minted and isinstance(raw.get("event_id"), str) and raw["event_id"]:
        out["event_id"] = raw["event_id"]
    return out


def _observation_link(raw: dict[str, Any]) -> dict[str, Any]:
    """The record's observation link: null (not observed) when absent."""
    link = {key: raw.get(key) for key in _OBSERVATION_FIELDS[:3]}
    if raw.get("observation_reason"):
        link["observation_reason"] = raw["observation_reason"]
    if raw.get("tool_outcome") in ("success", "failure", "unknown"):
        link["tool_outcome"] = raw["tool_outcome"]
    return link


def _safe_component(value: str) -> str:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import io_observer

    return io_observer._safe_component(value)


def _read_store(
    path: Path,
    *,
    wanted_ids: set[str] | frozenset[str] | None = None,
    anchor_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Records of one observation store, streamed line-by-line without following symlinks."""
    records: list[dict[str, Any]] = []
    status = _stream_obs_store(
        path,
        on_record=records.append,
        wanted_ids=wanted_ids,
        anchor_dir=anchor_dir,
        check_ancestors=False,
    )
    return records if status == "ok" else []


def _store_path_safe(obs_dir: Path, path: Path) -> bool:
    """Every directory from the observation root down is a real directory."""
    current = obs_dir
    for part in path.relative_to(obs_dir).parts[:-1]:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            return False
    return not obs_dir.is_symlink()


def _stand_in_claim(path: Path) -> str | None:
    """The manifest session that claimed an unresolved-call stand-in."""
    import os
    import stat as stat_module

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat_module.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = json.loads(os.read(fd, 65536) or b"{}")
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    claimed = data.get("claimed_by") if isinstance(data, dict) else None
    return claimed if isinstance(claimed, str) else None


def claim_stand_ins(paths: list[Path], session_id: str) -> None:
    """Mark stand-ins as listed by this manifest (atomic, never through a
    symlink); a later transaction then skips them."""
    import os
    import stat as stat_module
    import tempfile

    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            existing: dict[str, Any] = {}
            try:
                rfd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if stat_module.S_ISREG(os.fstat(rfd).st_mode):
                        loaded = json.loads(os.read(rfd, 65536) or b"{}")
                        if isinstance(loaded, dict):
                            existing = loaded
                finally:
                    os.close(rfd)
            except (OSError, ValueError):
                existing = {}
            call_name = (
                existing["call"]
                if isinstance(existing.get("call"), str) and existing["call"]
                else path.name[: -len(".unresolved")]
            )
            data = {**existing, "call": call_name, "claimed_by": session_id}
            fd, temp = tempfile.mkstemp(prefix=".unresolved.", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
                os.replace(temp, path)
            except BaseException:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
                raise
        except OSError:
            continue


def join_observations(
    records: list[dict[str, Any]],
    obs_dir: Path,
    repo_root: str,
    warnings: list[str],
    consume: list[Path] | None = None,
    session_id: str | None = None,
    claim_aliases: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Load each observation the records reference from its session store.

    A real observation is preferred over a swept `call-unresolved` record
    with the same id. Referenced but absent observations are returned as
    missing (and warned about), never silently dropped.
    """
    wanted: dict[tuple[str, str], set[str]] = {}
    for record in records:
        observation_id = record.get("observation_id")
        session = record.get("observation_session")
        if not isinstance(observation_id, str) or ":" not in observation_id:
            continue
        if not isinstance(session, str) or not session:
            continue
        host = observation_id.split(":", 1)[0]
        wanted.setdefault((host, session), set()).add(observation_id)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    anchor_dir = (
        obs_dir.parent.parent
        if obs_dir.name == "obs" and obs_dir.parent.name == "io"
        else obs_dir
    )
    for (host, session), ids in wanted.items():
        path = obs_dir / _safe_component(host) / f"{_safe_component(session)}.ndjson"
        if not _store_path_safe(obs_dir, path):
            continue
        store_found: dict[tuple[str, str], dict[str, Any]] = {}

        def _collect_join(
            observation: dict[str, Any],
            *,
            _session: str = session,
            _ids: set[str] = ids,
            _out: dict[tuple[str, str], dict[str, Any]] = store_found,
        ) -> None:
            observation_id = observation.get("observation_id")
            if not isinstance(observation_id, str) or observation_id not in _ids:
                return
            if observation.get("host_session_id") != _session:
                return
            key = (_session, observation_id)
            previous = _out.get(key)
            if previous is None or previous.get("reason") == "call-unresolved":
                _out[key] = observation

        status = _stream_obs_store(
            path,
            on_record=_collect_join,
            wanted_ids=ids,
            anchor_dir=anchor_dir,
            check_ancestors=False,
        )
        if status == "ok":
            found.update(store_found)
    referenced = sorted({(session, i) for (_, session), ids in wanted.items() for i in ids})
    missing = [i for key in referenced for i in [key[1]] if key not in found]
    # Calls of these host sessions whose Pre snapshot no Post has claimed
    # yet: still running (a Codex terminal not yet polled to completion), or
    # never completed. Their file changes are unknown so far.
    unresolved: list[str] = []
    consumable: list[Path] = []
    pre_dir = obs_dir.parent / "pre"
    for host, session in wanted:
        session_dir = pre_dir / _safe_component(host) / _safe_component(session)
        if session_dir.is_symlink() or not session_dir.is_dir():
            continue
        for entry in sorted(session_dir.iterdir()):
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.name.endswith(".snap"):
                unresolved.append(f"{host}:{entry.name[: -len('.snap')]}")
            elif entry.name.endswith(".unresolved"):
                # A call the turn ended without (turn_end). The first
                # manifest to list it claims it; a rewrite of that same
                # manifest (a blocked Stop's retry) lists it again, a later
                # transaction's manifest does not. The sweep removes it.
                claimed = _stand_in_claim(entry)
                if claimed is not None and claimed not in (session_id, *claim_aliases):
                    continue
                unresolved.append(f"{host}:{entry.name[: -len('.unresolved')]}")
                consumable.append(entry)
    if unresolved:
        warnings.append(
            f"{len(unresolved)} call(s) of this session have not completed an "
            "observation yet (still running or never reported); their file "
            "changes are unknown."
        )
    if missing:
        warnings.append(
            f"{len(missing)} referenced observation(s) were not found in the "
            "observation store; treat those calls' file changes as unknown."
        )
    _mark_observed_changes(records, found, repo_root)
    if consume is not None:
        consume.extend(consumable)
    return [found[k] for k in referenced if k in found], missing, unresolved


def _mark_observed_changes(
    records: list[dict[str, Any]], found: dict[Any, dict[str, Any]], repo_root: str
) -> None:
    """Say, per inferred output, whether the call's observation saw it change.

    Only for an observation that has a change list; an unavailable one
    claims nothing. The observation covers the whole call, so for a command
    running several scripts the mark says the call changed the path, not
    which script did.
    """
    import os

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import io_observer

    root = os.path.realpath(repo_root)
    for record in records:
        observation = found.get((record.get("observation_session"), record.get("observation_id")))
        if observation is None:
            observation = found.get(record.get("observation_id"))  # a caller keyed by id
        changes = observation.get("changes") if observation else None
        if not isinstance(changes, dict):
            continue
        scope = observation.get("scope") if isinstance(observation.get("scope"), dict) else {}
        unwatched = [u for u in scope.get("unwatched") or [] if isinstance(u, dict)]
        kinds: dict[str, str] = {}
        after: dict[str, dict[str, Any]] = {}
        for kind in ("created", "modified", "deleted"):
            for entry in changes.get(kind) or []:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    kinds[entry["path"]] = kind
                    if isinstance(entry.get("after"), dict):
                        after[entry["path"]] = entry["after"]
        for output in record.get("outputs") or []:
            path = output.get("path")
            if not isinstance(path, str):
                continue
            if "rel_path" in output:
                # A v2 record's own frame, set at hook time with the
                # observer's rules; an explicit null means it could not be
                # framed, so no observation entry is matched to it.
                rel = output["rel_path"]
                if not isinstance(rel, str):
                    continue
                _mark_one(output, rel, kinds, after, changes, unwatched, io_observer)
                continue
            try:
                # Lexically first: a symlinked directory inside the
                # repository (results -> scratch) is an unwatched part of
                # the repository, not a path outside it.
                rel = os.path.relpath(os.path.abspath(path), os.path.abspath(repo_root))
                if rel == ".." or rel.startswith("../"):
                    rel = os.path.relpath(os.path.realpath(path), root)
            except ValueError:
                continue
            _mark_one(output, rel, kinds, after, changes, unwatched, io_observer)


def _mark_one(
    output: dict[str, Any],
    rel: str,
    kinds: dict[str, str],
    after: dict[str, dict[str, Any]],
    changes: dict[str, Any],
    unwatched: list[dict[str, Any]],
    io_observer: Any,
) -> None:
    if rel in kinds:
        output["observed_change"] = kinds[rel]
        side = after.get(rel)
        if side is not None:
            # The protocol hash of the bytes the call left, taken only when
            # the file was provably stable; null (with its status) when it
            # was not. Never the hook digest.
            output["observed_sha256"] = side.get("sha256")
            output["observed_hash_status"] = side.get("hash_status")
        return
    # A path whose coverage changed during the call (the scope file moved)
    # could have been rewritten unseen.
    moved = changes.get("coverage_changed") or []
    if rel in moved or changes.get("coverage_changed_truncated"):
        output["observed_change"] = "unknown-coverage"
        return
    # Absent from the change list means "unchanged" only where the
    # observation could have seen a change.
    status = io_observer.watch_status(rel, unwatched)
    racy = changes.get("racy_unknown") or []
    racy_count = (changes.get("counts") or {}).get("racy_unknown", 0)
    if status != "watched":
        output["observed_change"] = status
    elif rel in racy:
        # A coarse-timestamp identity the observer could not prove
        # unchanged: a same-size rewrite in the same tick hides.
        output["observed_change"] = "unknown-racy"
    elif changes.get("capped") or (isinstance(racy_count, int) and racy_count > len(racy)):
        output["observed_change"] = "unknown-capped"
    else:
        output["observed_change"] = "unchanged"


def count_skipped_calls(skipped: list[dict[str, Any]]) -> int:
    """Count distinct affected Bash calls across skip records.

    Multiple skip records emitted for one observed call (for example, two
    unreadable scripts in one command) share a scoped
    ``(host_session_id, observation_id)`` key. Records without a non-empty
    string ``observation_id`` cannot be proven to share a call, so each counts
    as one distinct call.
    """
    linked: set[tuple[str, str]] = set()
    unlinked = 0
    for record in skipped:
        if not isinstance(record, dict):
            continue
        obs_id = record.get("observation_id")
        if isinstance(obs_id, str) and obs_id:
            host_sid = record.get("host_session_id")
            scope = host_sid if isinstance(host_sid, str) else ""
            linked.add((scope, obs_id))
        else:
            unlinked += 1
    return len(linked) + unlinked


def _deduped_skip_records(events_path: Path | str) -> list[dict[str, Any]]:
    """Read an NDJSON event stream and return deduplicated `kind == 'skip'` records."""
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    with open(events_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("kind") != "skip":
                continue
            skip_id = record.get("skip_id")
            if isinstance(skip_id, str) and skip_id:
                if skip_id in seen:
                    continue
                seen.add(skip_id)
            deduped.append(record)
    return deduped


def summarize_skip_stream(events_path: Path | str) -> dict[str, Any]:
    """Read an NDJSON event stream and summarize its deduplicated skip records."""
    deduped = _deduped_skip_records(events_path)
    reasons: collections.Counter[str] = collections.Counter()
    for record in deduped:
        reason = record.get("skip_reason")
        reasons[str(reason) if reason else "unknown"] += 1
    return {
        "record_count": len(deduped),
        "call_count": count_skipped_calls(deduped),
        "reasons": reasons,
    }


_MAX_OBS_STORE_BYTES = 32 * 1024 * 1024
_MAX_OBS_LINE_BYTES = 32 * 1024 * 1024
_MAX_OBS_STORE_STREAM_BYTES = 512 * 1024 * 1024
_OBS_ID_SCAN_RE = re.compile(rb'"observation_id"[ \t\r\n]*:[ \t\r\n]*"([^"\\]*)([\\"])')
_DISQUALIFYING_UNWATCHED_REASONS = frozenset({"unreadable", "symlink", "other-device"})


_OBS_CONFLICT: Any = object()
_DARWIN_SYSTEM_ROOT_LINKS = frozenset({Path("/tmp"), Path("/var"), Path("/etc")})


def _path_has_no_symlink_components(path: Path) -> bool:
    """True when neither ``path`` nor any of its parent components is a symlink
    (allowing macOS's standard root links ``/tmp``, ``/var``, ``/etc`` when they
    are strict ancestors, never the target itself)."""
    try:
        if path.is_symlink():
            return False
        cur = path.parent
        while cur != cur.parent:
            if not (sys.platform == "darwin" and cur in _DARWIN_SYSTEM_ROOT_LINKS):
                if cur.is_symlink():
                    return False
            cur = cur.parent
    except OSError:
        return False
    return True


def _read_regular_file_bounded(path: Path, max_bytes: int) -> bytes | None:
    """Descriptor-pinned, no-follow, non-blocking bounded read of a regular file."""
    if not _path_has_no_symlink_components(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return raw
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _line_may_match_obs_ids(raw_line: bytes, wanted_utf8: frozenset[bytes]) -> bool:
    """Lossless O(len(line)) pre-filter for NDJSON observation lines.

    Returns True whenever ``raw_line`` could possibly decode to a JSON object
    whose ``observation_id`` is in ``wanted_utf8``:
      - UTF-16/UTF-32 (``b"\\x00"``) or any ``\\uXXXX`` escape (which could
        encode either the ``"observation_id"`` key or its value) defers to
        ``json.loads``.
      - Otherwise scans every literal ``"observation_id": "..."`` pair in
        linear time and defers to ``json.loads`` if the value contains any
        backslash escape (``\\"``, ``\\\\``, ``\\/``, etc.) or matches
        ``wanted_utf8`` directly.
    """
    if b"\x00" in raw_line or b"\\u" in raw_line:
        return True
    for match in _OBS_ID_SCAN_RE.finditer(raw_line):
        if match.group(2) == b"\\" or match.group(1) in wanted_utf8:
            return True
    return False


def _open_store_nofollow_chain(path: Path, anchor_dir: Path | None) -> tuple[int | None, str]:
    """Open ``path`` without following symlinks on the leaf or any directory
    component below ``anchor_dir`` (when supplied) using ``dir_fd`` traversal
    so directory validation and file open share one descriptor chain.

    Returns ``(fd, "ok")`` on success, ``(None, "missing")`` on strict
    ``ENOENT`` (file or missing subdirectory below an existing real prefix),
    or ``(None, "unsafe")`` on symlink, non-directory intermediate component,
    or any other ``OSError``.
    """
    leaf_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if anchor_dir is None:
        try:
            return os.open(path, leaf_flags), "ok"
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "unsafe"
    try:
        rel_parts = path.relative_to(anchor_dir).parts
    except ValueError:
        return None, "unsafe"
    if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
        return None, "unsafe"
    dir_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_DIRECTORY", 0)
    cur_fd = -1
    try:
        try:
            cur_fd = os.open(anchor_dir, dir_flags)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "unsafe"
        if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
            return None, "unsafe"
        for part in rel_parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                return None, "missing"
            except OSError:
                return None, "unsafe"
            os.close(cur_fd)
            cur_fd = next_fd
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                return None, "unsafe"
        try:
            leaf_fd = os.open(rel_parts[-1], leaf_flags, dir_fd=cur_fd)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "unsafe"
        return leaf_fd, "ok"
    except OSError:
        return None, "unsafe"
    finally:
        if cur_fd >= 0:
            os.close(cur_fd)


def _strip_ndjson_eol(raw_line: bytes) -> bytes:
    """Strip a single trailing LF or CRLF delimiter without corrupting
    UTF-16/UTF-32 payloads (matching ``bytes.splitlines()`` line framing)."""
    if raw_line.endswith(b"\r\n"):
        return raw_line[:-2]
    if raw_line.endswith(b"\n"):
        return raw_line[:-1]
    return raw_line


def _stream_obs_store(
    path: Path,
    *,
    on_record: Any,
    wanted_ids: set[str] | frozenset[str] | None = None,
    anchor_dir: Path | None = None,
    check_ancestors: bool = False,
    max_line_bytes: int | None = None,
    max_stream_bytes: int | None = None,
) -> str:
    """Descriptor-pinned, no-follow, non-blocking line-by-line streaming reader
    for an NDJSON observation store. Invokes ``on_record(record)`` incrementally
    for each matching observation so callers retain O(unique keys) memory.

    Returns:
      - ``"ok"`` on a complete, verified scan (bytes consumed >= initial ``st_size``).
      - ``"missing"`` on strict ``ENOENT`` (no store file / missing parent dir).
      - ``"unsafe"`` (fail closed) on symlinked path/ancestors, non-regular file
        (FIFO/directory/device), per-line cap breach, total stream cap breach,
        premature EOF (``total_bytes < st_size``), or I/O error. Callers MUST
        discard any records accumulated via ``on_record`` unless ``"ok"`` is
        returned.
    """
    line_cap = _MAX_OBS_LINE_BYTES if max_line_bytes is None else max_line_bytes
    stream_cap = _MAX_OBS_STORE_STREAM_BYTES if max_stream_bytes is None else max_stream_bytes
    if check_ancestors and not _path_has_no_symlink_components(anchor_dir or path):
        return "unsafe"

    # Encode wanted IDs BEFORE opening any file descriptor so invalid
    # surrogates can never leak an fd or abort scanning; any JSON containing a
    # surrogate must use `\uXXXX` and is admitted by `_line_may_match_obs_ids`.
    wanted_utf8: frozenset[bytes] | None = None
    if wanted_ids is not None:
        encoded: set[bytes] = set()
        for oid in wanted_ids:
            if not isinstance(oid, str):
                continue
            try:
                encoded.add(oid.encode("utf-8"))
            except UnicodeEncodeError:
                continue
        wanted_utf8 = frozenset(encoded)

    fd, open_status = _open_store_nofollow_chain(path, anchor_dir)
    if open_status != "ok" or fd is None:
        return open_status

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > stream_cap:
            return "unsafe"
        expected_min_bytes = info.st_size
        total_bytes = 0
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            while True:
                raw_line = handle.readline(line_cap + 1)
                if not raw_line:
                    break
                if len(raw_line) > line_cap:
                    return "unsafe"
                total_bytes += len(raw_line)
                if total_bytes > stream_cap:
                    return "unsafe"
                line = _strip_ndjson_eol(raw_line)
                if not line.strip():
                    continue
                if wanted_utf8 is not None and not _line_may_match_obs_ids(line, wanted_utf8):
                    continue
                try:
                    value = json.loads(line)
                except RecursionError:
                    # Deeply nested JSON cannot be verified free of conflicts;
                    # fail closed on the entire store instead of skipping it.
                    return "unsafe"
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(value, dict) and value.get("kind") == "observation":
                    oid = value.get("observation_id")
                    if not isinstance(oid, str):
                        continue
                    if wanted_ids is None or oid in wanted_ids:
                        on_record(value)
        if total_bytes < expected_min_bytes:
            return "unsafe"
        return "ok"
    except OSError:
        return "unsafe"
    finally:
        if fd >= 0:
            os.close(fd)


def _load_observations_for_skips(
    skips: list[dict[str, Any]],
    *,
    state_dir: Path | str | None = None,
    manifest_path: Path | str | None = None,
) -> dict[tuple[str, str], Any]:
    """Load observation records matching `script-unreadable` skips from a manifest
    or observation store without following symlinks or exceeding bounded reads.
    Observation stores are streamed line-by-line in O(unique requested keys)
    memory so long-lived sessions (>32 MiB) stay reconcilable while remaining
    bounded against DoS. Conflicting duplicate observations for the same
    `(host_session_id, observation_id)` poison that key to `_OBS_CONFLICT` so
    reconciliation fails closed."""
    obs_map: dict[tuple[str, str], Any] = {}
    needed_keys: set[tuple[str, str]] = set()
    wanted_by_store: dict[tuple[str, str], set[str]] = {}
    for rec in skips:
        if rec.get("skip_reason") != "script-unreadable":
            continue
        obs_id = rec.get("observation_id")
        host_sid = rec.get("host_session_id")
        if not isinstance(obs_id, str) or ":" not in obs_id or not isinstance(host_sid, str) or not host_sid:
            continue
        host, _, _ = obs_id.partition(":")
        if not host:
            continue
        needed_keys.add((host_sid, obs_id))
        wanted_by_store.setdefault((host, host_sid), set()).add(obs_id)
    if not needed_keys:
        return obs_map

    def _index_into(
        target: dict[tuple[str, str], Any],
        record: Any,
        *,
        expected_session: str | None = None,
    ) -> None:
        if not isinstance(record, dict) or record.get("kind") != "observation":
            return
        oid = record.get("observation_id")
        sid = record.get("host_session_id")
        if not isinstance(oid, str) or not isinstance(sid, str):
            return
        if expected_session is not None and sid != expected_session:
            return
        key = (sid, oid)
        if key not in needed_keys:
            return
        prior = target.get(key)
        if prior is None:
            target[key] = record
        elif prior is _OBS_CONFLICT:
            return
        elif prior != record:
            target[key] = _OBS_CONFLICT

    if manifest_path is not None:
        raw_manifest = _read_regular_file_bounded(Path(manifest_path), _MAX_OBS_STORE_BYTES)
        if raw_manifest is not None:
            try:
                doc = json.loads(raw_manifest.decode("utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("observations"), list):
                    for item in doc["observations"]:
                        _index_into(obs_map, item)
            except RecursionError:
                return {key: _OBS_CONFLICT for key in needed_keys}
            except (ValueError, UnicodeDecodeError):
                pass

    if state_dir is not None:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import io_observer

        sd = Path(state_dir)
        if not _path_has_no_symlink_components(sd):
            # Unsafe/symlinked state_dir: poison any manifest-loaded keys so
            # reconciliation fails closed when both sources were supplied.
            for key in list(obs_map):
                obs_map[key] = _OBS_CONFLICT
            return obs_map
        for (host, host_sid), store_wanted in sorted(wanted_by_store.items()):
            obs_file = io_observer.observations_path(sd, host, host_sid)
            store_map: dict[tuple[str, str], Any] = {}

            def _collect_skip(
                record: dict[str, Any],
                *,
                _sid: str = host_sid,
                _out: dict[tuple[str, str], Any] = store_map,
            ) -> None:
                _index_into(_out, record, expected_session=_sid)

            status = _stream_obs_store(
                obs_file,
                on_record=_collect_skip,
                wanted_ids=store_wanted,
                anchor_dir=sd,
                check_ancestors=True,
            )
            if status == "missing":
                continue
            if status != "ok":
                # Live store existed or directory chain failed safety/size
                # bounds: discard partial store data and poison any manifest
                # record for keys belonging to this store.
                for oid in store_wanted:
                    key = (host_sid, oid)
                    if key in obs_map:
                        obs_map[key] = _OBS_CONFLICT
                continue
            for key, value in store_map.items():
                if value is _OBS_CONFLICT:
                    obs_map[key] = _OBS_CONFLICT
                else:
                    _index_into(obs_map, value, expected_session=host_sid)
    return obs_map


def _is_clean_covered_script_unreadable(
    record: dict[str, Any],
    obs_map: dict[tuple[str, str], Any],
    *,
    repo_root: Path,
    declared_outputs_fn: Any,
) -> bool:
    """Return True iff ``record`` is a `script-unreadable` skip whose complete,
    uncapped, non-racy observation (with `reason is None`, zero deletions, and
    clean scope) either:
      1. has `status == "no-known-overlap"` (empty `overlapping`) and made zero
         non-bookkeeping changed writes, OR
      2. has `status in ("no-known-overlap", "overlap")` and wrote only
         bookkeeping files plus outputs covered by `matches-run` declared steps
         (exact SHA-256 and exact path or `same_file`-verified alias), with at
         least one non-bookkeeping changed output covered when
         `status == "overlap"`.
    Always fails closed (False) on any missing, malformed, conflicting, or
    ambiguous field."""
    if record.get("skip_reason") != "script-unreadable":
        return False
    obs_id = record.get("observation_id")
    host_sid = record.get("host_session_id")
    if not isinstance(obs_id, str) or not isinstance(host_sid, str) or not obs_id or not host_sid:
        return False
    obs = obs_map.get((host_sid, obs_id))
    if obs is None or obs is _OBS_CONFLICT or not isinstance(obs, dict):
        return False
    obs_root = obs.get("repo_root")
    if not isinstance(obs_root, str) or not obs_root:
        return False
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import mycelium_guards

    if mycelium_guards.same_file(obs_root, repo_root) is not True:
        return False
    status = obs.get("status")
    if status not in ("no-known-overlap", "overlap") or obs.get("reason") is not None:
        return False
    if obs.get("outcome") != "success":
        return False
    bash_exit = obs.get("bash_exit")
    if bash_exit is not None and (type(bash_exit) is not int or bash_exit != 0):
        return False
    overlapping = obs.get("overlapping")
    if not isinstance(overlapping, list):
        return False
    if status == "no-known-overlap":
        if len(overlapping) != 0:
            return False
    else:
        if len(overlapping) == 0 or not all(
            isinstance(item, dict)
            and all(
                isinstance(item.get(k), str) and bool(item.get(k))
                for k in ("host", "session", "call", "tool")
            )
            for item in overlapping
        ):
            return False
    journal = obs.get("journal")
    if (
        not isinstance(journal, dict)
        or not isinstance(journal.get("id"), str)
        or not journal["id"]
        or type(journal.get("pre_seq")) is not int
        or journal["pre_seq"] <= 0
        or type(journal.get("post_seq")) is not int
        or journal["post_seq"] <= journal["pre_seq"]
        or journal.get("expired") is not False
    ):
        return False
    changes = obs.get("changes")
    if not isinstance(changes, dict):
        return False
    if (
        changes.get("capped") is not False
        or changes.get("coverage_changed")
        or changes.get("coverage_changed_truncated")
        or changes.get("racy_unknown")
        or changes.get("refused")
        or changes.get("rename_candidates")
        or changes.get("edited")
    ):
        return False
    for req_list in ("created", "modified", "deleted"):
        if not isinstance(changes.get(req_list), list):
            return False
    if changes["deleted"]:
        return False
    counts = changes.get("counts")
    if (
        not isinstance(counts, dict)
        or type(counts.get("created")) is not int
        or counts["created"] != len(changes["created"])
        or type(counts.get("modified")) is not int
        or counts["modified"] != len(changes["modified"])
        or type(counts.get("deleted")) is not int
        or counts["deleted"] != 0
        or type(counts.get("racy_unknown", 0)) is not int
        or counts.get("racy_unknown", 0) != 0
    ):
        return False
    scope = obs.get("scope")
    if not isinstance(scope, dict):
        return False
    if (
        type(scope.get("entries")) is not int
        or scope["entries"] < 0
        or ("truncated" in scope and scope["truncated"] is not False)
        or ("timed_out" in scope and scope["timed_out"] is not False)
    ):
        return False
    unwatched = scope.get("unwatched")
    if not isinstance(unwatched, list):
        return False
    for entry in unwatched:
        if not isinstance(entry, dict):
            return False
        why = entry.get("why")
        if not isinstance(why, str) or why in _DISQUALIFYING_UNWATCHED_REASONS:
            return False
    written: list[tuple[str, Any]] = [
        ("created", e) for e in changes["created"]
    ] + [("modified", e) for e in changes["modified"]]
    rewritten = changes.get("rewritten")
    if rewritten is not None:
        if not isinstance(rewritten, list):
            return False
        written.extend(("rewritten", e) for e in rewritten)
    if not written:
        # Zero-write overlap stays fail-closed (no affirmative matches-run
        # declared output covers what happened during the overlap).
        return status == "no-known-overlap"

    import declared_note

    declared_outputs = declared_outputs_fn()
    if declared_outputs is None:
        return False
    folded_index: dict[str, list[str]] | None = None
    covered_declared = 0
    for bucket, entry in written:
        if not isinstance(entry, dict):
            return False
        rel = declared_note._relative(entry.get("path"))
        if rel is None:
            return False
        if declared_note._bookkeeping(rel):
            continue
        after = entry.get("after")
        if not isinstance(after, dict):
            return False
        after_status = after.get("hash_status")
        if after_status is not None and after_status not in ("hashed", "cached"):
            return False
        sha = after.get("sha256")
        if not isinstance(sha, str) or not declared_note._SHA.match(sha):
            return False
        before = entry.get("before")
        before_sha = before.get("sha256") if isinstance(before, dict) else None
        before_status = before.get("hash_status") if isinstance(before, dict) else None
        before_status_ok = before_status is None or before_status in ("hashed", "cached")
        if before_status_ok and isinstance(before_sha, str) and before_sha == sha:
            continue
        # Under `overlap`, only newly created files or modified/rewritten files
        # with an affirmative proven before-SHA != after-SHA (and valid
        # before hash_status) count as covered writes (metadata-only touches,
        # unstable before-hashes, or rewritten entries missing `before` cannot
        # satisfy `covered_declared > 0`).
        affirmative_change = bucket == "created" or (
            before_status_ok
            and isinstance(before_sha, str)
            and bool(declared_note._SHA.match(before_sha))
            and before_sha != sha
        )
        if sha in declared_outputs.get(rel, set()):
            if affirmative_change:
                covered_declared += 1
            continue
        # Only accept a case/Unicode-folded alternate spelling when the OS
        # confirms both paths refer to the exact same file on disk.
        if folded_index is None:
            folded_index = {}
            for decl_rel in declared_outputs:
                folded_index.setdefault(declared_note._fold(decl_rel), []).append(decl_rel)
        candidates = folded_index.get(declared_note._fold(rel), [])
        matched_alias = any(
            sha in declared_outputs.get(cand, set())
            and mycelium_guards.same_file(repo_root / rel, repo_root / cand) is True
            for cand in candidates
        )
        if not matched_alias:
            return False
        if affirmative_change:
            covered_declared += 1
    if status == "overlap" and covered_declared == 0:
        return False
    return True


def format_lineage_gap_from_stream(
    events_path: Path | str,
    *,
    repo_root: Path | str | None = None,
    state_dir: Path | str | None = None,
    manifest_path: Path | str | None = None,
) -> str:
    """Format Stop's ``LINEAGE GAP:`` notice from a session's raw event stream.

    When ``repo_root`` and ``state_dir`` (or ``manifest_path``) are provided,
    `script-unreadable` skips whose clean `no-known-overlap` observation made
    zero writes, or whose clean `no-known-overlap`/`overlap` observation wrote
    only bookkeeping + `matches-run` declared outputs (requiring >= 1 covered
    non-bookkeeping output when overlapping), are reconciled out of the Stop
    warning (while remaining in the committed manifest's `skipped` list for
    auditability). All other skip reasons and any uncovered, incomplete, or
    errored observation always remain reported.
    """
    deduped = _deduped_skip_records(events_path)
    if not deduped:
        return ""
    if repo_root is not None and (state_dir is not None or manifest_path is not None):
        try:
            repo_path = Path(repo_root)
            obs_map = _load_observations_for_skips(
                deduped, state_dir=state_dir, manifest_path=manifest_path
            )
            declared_cache: dict[str, Any] = {"loaded": False, "outputs": None}

            def _get_declared() -> dict[str, set[str]] | None:
                if not declared_cache["loaded"]:
                    declared_cache["loaded"] = True
                    here = str(Path(__file__).resolve().parent)
                    if here not in sys.path:
                        sys.path.insert(0, here)
                    import declared_note

                    declared_cache["outputs"] = declared_note.matches_run_outputs(repo_path)
                return declared_cache["outputs"]

            deduped = [
                rec
                for rec in deduped
                if not _is_clean_covered_script_unreadable(
                    rec, obs_map, repo_root=repo_path, declared_outputs_fn=_get_declared
                )
            ]
        except Exception:  # noqa: BLE001 — fail closed to unreconciled warnings
            pass
    if not deduped:
        return ""
    reasons: collections.Counter[str] = collections.Counter()
    for record in deduped:
        reason = record.get("skip_reason")
        reasons[str(reason) if reason else "unknown"] += 1
    call_count = count_skipped_calls(deduped)
    record_count = len(deduped)
    detail = ", ".join(
        f"{reason} x{count}" for reason, count in sorted(reasons.items())
    )
    if call_count != record_count:
        subject = f"{call_count} data command(s) ({record_count} skip record(s))"
    else:
        subject = f"{call_count} data command(s)"
    return (
        f"LINEAGE GAP: {subject} so far this session were not recorded "
        f"({detail}). They are listed under `skipped` in this session's "
        ".living/log/data-lineage manifest; treat their provenance as unknown."
    )


def _summarize_observed_changes(
    observations: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Count distinct listed paths created, modified, or deleted across
    observations and record whether any observation was capped or incomplete."""
    paths: set[str] = set()
    capped = False
    unavailable = False
    for obs in observations or []:
        if not isinstance(obs, dict):
            unavailable = True
            continue
        changes = obs.get("changes")
        if not isinstance(changes, dict) or obs.get("status") in ("unavailable", "background"):
            unavailable = True
            if not isinstance(changes, dict):
                continue
        if changes.get("capped") is True:
            capped = True
        for kind in ("created", "modified", "deleted"):
            entries = changes.get(kind)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict):
                    path = entry.get("path")
                    if isinstance(path, str) and path:
                        paths.add(path)
    return {
        "count": len(paths),
        "capped": capped,
        "unavailable": unavailable,
        "incomplete": capped or unavailable,
    }


def _parse_iso_timestamp(value: str) -> float | None:
    """Parse an ISO-8601 timestamp into UTC epoch seconds (Python 3.9+ safe)."""
    text = value.strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    elif len(text) >= 5 and text[-5] in "+-" and text[-4:].isdigit():
        text = text[:-2] + ":" + text[-2:]
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def _fallback_time_bounds(
    skipped: list[dict[str, Any]] | None,
    data_commands: list[dict[str, Any]] | None,
    observations: list[dict[str, Any]] | None,
) -> tuple[str | None, str | None]:
    """Derive ``(started_at, ended_at)`` when a manifest has no actions."""
    raw_timestamps: list[str] = []
    for record in skipped or []:
        if isinstance(record, dict):
            ts = record.get("ts")
            if isinstance(ts, str) and ts.strip():
                raw_timestamps.append(ts)
    for record in data_commands or []:
        if isinstance(record, dict):
            ts = record.get("ts")
            if isinstance(ts, str) and ts.strip():
                raw_timestamps.append(ts)
    for obs in observations or []:
        if isinstance(obs, dict):
            ts = obs.get("observed_at")
            if isinstance(ts, str) and ts.strip():
                raw_timestamps.append(ts)
    if not raw_timestamps:
        return None, None
    parsed = [
        (epoch, ts)
        for ts in raw_timestamps
        for epoch in (_parse_iso_timestamp(ts),)
        if epoch is not None
    ]
    if parsed:
        return min(parsed, key=lambda item: (item[0], item[1]))[1], max(
            parsed, key=lambda item: (item[0], item[1])
        )[1]
    return min(raw_timestamps), max(raw_timestamps)


def build_manifest(
    events: list[dict[str, Any]],
    session_id: str,
    repo_root: str,
    warnings: list[str],
    skipped: list[dict[str, Any]] | None = None,
    data_commands: list[dict[str, Any]] | None = None,
    observations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble the consolidated manifest from normalized events."""
    if events:
        sorted_events = sorted(events, key=lambda e: e["ts"])
        started_at = sorted_events[0]["ts"]
        ended_at = sorted_events[-1]["ts"]
    else:
        sorted_events = []
        started_at, ended_at = _fallback_time_bounds(skipped, data_commands, observations)

    agents_seen = sorted({(e["agent_id"] or "main") for e in sorted_events})

    unique_inputs: dict[str, dict[str, Any]] = {}
    unique_outputs: dict[str, dict[str, Any]] = {}
    scripts_executed: list[str] = []
    # Hosts may legitimately omit wall time and exit status (the current Codex
    # Bash PostToolUse payload carries neither). Unknown telemetry must stay
    # unknown: totals cover only timed actions, coverage counters make partial
    # telemetry explicit, and an unknown exit is neither success nor failure.
    total_wall = 0.0
    timed_action_count = 0
    known_exit_count = 0
    failed_action_count = 0
    commit_placeholders = (_lr().COMMIT_VALUE, _lr().REDACTED)
    for e in sorted_events:
        # Prefer the script path; fall back to a label for inline `-c` / `-e`
        # invocations so the summary records every action, not just file-backed
        # scripts. Inline label uses the script SHA so distinct inline snippets
        # show as distinct entries; an R run whose script is uncertain shows
        # the file the command names.
        entry = e["script"]
        if not entry and e.get("script_sha256"):
            entry = f"(inline {e['script_sha256'][:12]})"
        elif not entry and e.get("script_candidate"):
            entry = f"(unresolved {e['script_candidate']})"
        if entry and entry not in scripts_executed:
            scripts_executed.append(entry)
        wall = e.get("bash_wall_s")
        if isinstance(wall, (int, float)) and not isinstance(wall, bool):
            total_wall += float(wall)
            timed_action_count += 1
        exit_code = e.get("bash_exit")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            known_exit_count += 1
            if exit_code != 0:
                failed_action_count += 1
        for warning in e.get("lineage_warnings", []):
            label = e.get("script") or e.get("bash_cmd") or f"event at {e['ts']}"
            rendered = f"{label}: {warning}"
            if rendered not in warnings:
                warnings.append(rendered)
        for rec in e["inputs"]:
            key = rec.get("path", "")
            if (
                isinstance(key, str)
                and key
                and key not in commit_placeholders
                and key not in unique_inputs
            ):
                unique_inputs[key] = {"path": key, "sha256": rec.get("sha256")}
        for rec in e["outputs"]:
            key = rec.get("path", "")
            if (
                isinstance(key, str)
                and key
                and key not in commit_placeholders
                and key not in unique_outputs
            ):
                unique_outputs[key] = {"path": key, "sha256": rec.get("sha256")}

    git_sha = next((e.get("git_sha") for e in sorted_events if e.get("git_sha")), None)

    obs_summary = _summarize_observed_changes(observations)
    return {
        "session_id": session_id,
        "repo_root": repo_root,
        "git_sha": git_sha,
        "started_at": started_at,
        "ended_at": ended_at,
        "n_actions": len(sorted_events),
        "agents_seen": agents_seen,
        "actions": sorted_events,
        "summary": {
            "unique_inputs": list(unique_inputs.values()),
            "unique_outputs": list(unique_outputs.values()),
            "total_wall_seconds": (
                int(round(total_wall)) if timed_action_count else None
            ),
            "timed_action_count": timed_action_count,
            "total_action_count": len(sorted_events),
            "known_exit_count": known_exit_count,
            "failed_action_count": failed_action_count,
            "scripts_executed": scripts_executed,
            "skipped_count": len(skipped or []),
            "skipped_call_count": count_skipped_calls(skipped or []),
            "data_command_count": len(data_commands or []),
            "observed_change_count": obs_summary["count"],
            "observed_changes_capped": obs_summary["capped"],
            "observed_changes_incomplete": obs_summary["incomplete"],
        },
        "skipped": sorted(skipped or [], key=lambda s: str(s.get("ts") or "")),
        "data_commands": sorted(
            data_commands or [], key=lambda d: str(d.get("ts") or "")
        ),
        "extraction_warnings": warnings,
    }


# The manifest's record shape. Absent means v1 (0.9.7 and earlier): no
# event identity, no path frame, no step settings.
MANIFEST_SCHEMA = "mycelium.data_lineage.manifest.v2"


def _format_manifest_json(manifest: dict[str, Any]) -> str:
    """Serialize a manifest with human-readable top-level sections and compact
    one-line JSON entries under ``observations``.

    Keeping each observation record on a single compact line avoids tens of
    thousands of indentation lines when overlapping calls carry large file
    change lists, while remaining 100% lossless standard JSON.
    """
    if not isinstance(manifest, dict) or not all(isinstance(k, str) for k in manifest):
        return json.dumps(manifest, indent=2) + "\n"
    observations = manifest.get("observations")
    if not isinstance(observations, list) or not observations:
        return json.dumps(manifest, indent=2) + "\n"
    parts: list[str] = []
    for key, value in manifest.items():
        key_json = json.dumps(key)
        if key == "observations":
            items = ",\n".join(
                "    " + json.dumps(obs, separators=(",", ":"))
                for obs in observations
            )
            parts.append(f"  {key_json}: [\n{items}\n  ]")
        else:
            rendered = json.dumps(value, indent=2)
            # json.dumps escapes literal newlines inside string values as \n,
            # so replacing "\n" only indents structural formatting lines.
            indented = rendered.replace("\n", "\n  ")
            parts.append(f"  {key_json}: {indented}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def write_manifest_atomic(path: Path, manifest: dict[str, Any]) -> None:
    """Publish the manifest whole: a reader (the lineage index, another
    session's query) sees the old file or the new one, never a torn one."""
    import os
    import stat
    import tempfile

    try:
        # An existing manifest keeps its mode (a private 0600 stays private);
        # a new one gets what a plain create would under the umask.
        mode = stat.S_IMODE(os.stat(path, follow_symlinks=False).st_mode)
    except OSError:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_format_manifest_json(manifest))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def extract(
    events_file: Path,
    session_id: str,
    repo_root: str,
    observations_dir: Path | None = None,
    consume: list[Path] | None = None,
    claim_aliases: tuple[str, ...] = (),
) -> dict[str, Any]:
    """End-to-end: read NDJSON events, normalize, build manifest.

    ``claim_aliases`` are earlier manifest ids of this same transaction (a
    data-only manifest this one replaces): their claims count as this one's.

    ``consume`` receives the unresolved-call stand-ins this manifest lists;
    the caller marks them claimed by this manifest only after it is written."""
    warnings: list[str] = []
    events: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen_skip_ids: set[str] = set()
    data_commands: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    if events_file.exists():
        for idx, line in enumerate(
            events_file.read_text(encoding="utf-8").splitlines()
        ):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                warnings.append(f"event[{idx}]: invalid JSON ({exc}), skipped")
                continue
            if isinstance(raw, dict) and raw.get("kind") == "skip":
                # A retried transfer can repeat a record; count each skip_id once.
                skip_id = raw.get("skip_id")
                if isinstance(skip_id, str) and skip_id:
                    if skip_id in seen_skip_ids:
                        continue
                    seen_skip_ids.add(skip_id)
                skipped.append(normalize_skip(raw, warnings, idx))
                continue
            if isinstance(raw, dict) and raw.get("kind") == "data_command":
                event_id = raw.get("event_id")
                if isinstance(event_id, str) and event_id:
                    if event_id in seen_event_ids:
                        continue
                    seen_event_ids.add(event_id)
                data_commands.append(normalize_data_command(raw, warnings, idx))
                continue
            normalized = normalize_event(raw, warnings, idx)
            if normalized is not None:
                # v2 events carry an id: a record repeated by a retried
                # transfer counts once. v1 events have none and are kept.
                event_id = normalized.get("event_id")
                if isinstance(event_id, str) and event_id:
                    if event_id in seen_event_ids:
                        continue
                    seen_event_ids.add(event_id)
                events.append(normalized)
    else:
        warnings.append(f"events file not found: {events_file}")
    if observations_dir is None:
        observations_dir = Path(repo_root) / ".mycelium" / "io" / "obs"
    observations, missing, unresolved = join_observations(
        [*events, *data_commands], observations_dir, repo_root, warnings, consume, session_id,
        claim_aliases,
    )
    # The manifest is committed: every record's text goes through the
    # allowlist (after the joins above, which read only paths and ids).
    events = [commit_event(e) for e in events]
    skipped = [commit_skip(s) for s in skipped]
    data_commands = [commit_data_command(d) for d in data_commands]
    committed_observations = [commit_observation(o) for o in observations]
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "text_policy": TEXT_POLICY,
        **build_manifest(
            events, session_id, repo_root, warnings, skipped, data_commands,
            committed_observations,
        ),
    }
    manifest["observations"] = committed_observations
    counts: dict[str, int] = {}
    for observation in observations:
        status = str(observation.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    manifest["summary"]["observation_counts"] = counts
    manifest["summary"]["observations_missing"] = missing
    manifest["summary"]["unresolved_calls"] = unresolved
    return manifest


def commit_stream(source: Path, archive: Path) -> None:
    """Archive a raw event stream (it outlives its session) with every
    record under the commit allowlist; nothing but the stream is read."""
    commit = {"skip": commit_skip, "data_command": commit_data_command}
    lines = []
    for line in source.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            record = commit.get(record.get("kind"), commit_event)(record)
            lines.append(json.dumps(record) + "\n")
    temp = archive.with_name(f".{archive.name}.tmp")
    temp.write_text("".join(lines), encoding="utf-8")
    os.replace(temp, archive)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--events-file", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--session-id", required=True)
    ap.add_argument("--repo-root", required=True)
    ap.add_argument(
        "--observations-dir",
        type=Path,
        default=None,
        help="Observation stores (default: <repo-root>/.mycelium/io/obs).",
    )
    ap.add_argument(
        "--replaces",
        action="append",
        default=[],
        help="An earlier manifest id of this transaction that this manifest "
        "replaces; its claims on unresolved calls carry over.",
    )
    ap.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="Also write the event stream, allowlisted, here (commit_stream): "
        "the copy an accepted Stop keeps.",
    )
    args = ap.parse_args()

    consumed: list[Path] = []
    manifest = extract(
        args.events_file, args.session_id, args.repo_root, args.observations_dir, consumed,
        tuple(args.replaces),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_manifest_atomic(args.output, manifest)
    if args.archive is not None:
        commit_stream(args.events_file, args.archive)
    # Listed in a written manifest: claimed by it, so a blocked Stop's retry
    # (which rewrites this manifest) still lists them and a later
    # transaction does not report them again.
    claim_stand_ins(consumed, args.session_id)
    summary = manifest["summary"]
    skipped_count = summary["skipped_count"]
    skipped_calls = summary["skipped_call_count"]
    if skipped_calls != skipped_count:
        skipped_text = f"{skipped_calls} skipped calls ({skipped_count} records)"
    else:
        skipped_text = f"{skipped_count} skipped"
    obs_list = manifest.get("observations") or []
    obs_count = len(obs_list)
    obs_changes = summary.get("observed_change_count", 0)
    obs_capped = bool(summary.get("observed_changes_capped"))
    obs_incomplete = bool(summary.get("observed_changes_incomplete"))
    if obs_count:
        has_unavailable = any(
            not isinstance(o, dict)
            or not isinstance(o.get("changes"), dict)
            or o.get("status") in ("unavailable", "background")
            for o in obs_list
        )
        if obs_capped and has_unavailable:
            obs_detail = f">={obs_changes} changed paths, capped, incomplete"
        elif obs_capped:
            obs_detail = f">={obs_changes} changed paths, capped"
        elif obs_incomplete:
            if obs_changes > 0:
                obs_detail = f">={obs_changes} changed paths, incomplete"
            else:
                obs_detail = "changed paths incomplete"
        else:
            obs_detail = f"{obs_changes} changed paths"
        obs_suffix = f", {obs_count} observations ({obs_detail})"
    else:
        obs_suffix = ""
    print(
        f"extract_data_lineage: wrote {args.output} "
        f"({manifest['n_actions']} actions, "
        f"{len(summary['unique_inputs'])} inputs, "
        f"{len(summary['unique_outputs'])} outputs, "
        f"{len(manifest['extraction_warnings'])} warnings, "
        f"{skipped_text}, "
        f"{summary['data_command_count']} data commands"
        f"{obs_suffix})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
