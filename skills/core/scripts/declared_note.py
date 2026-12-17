#!/usr/bin/env python3
"""Stop-time declared-steps note: files this session wrote that no declared
step lists.

In a repository that chose Snakemake or DVC (``.living/workflow.json``),
every kept result should come from a declared step. This helper reads the
lineage manifest the Stop phase just wrote and the committed declared-step
records (``.living/log/declared-steps/``). It prints one short advisory line
when an observed command this session created, modified or rewrote a file
that no declared step lists with those bytes, followed by one
``key\\t<path>\\t<sha256>`` line per file named. It prints nothing otherwise.
Stop shows the note only when it accepts, then remembers the keys so the
same file at the same content is never named again (``--seen``).

What counts as a written file, conservatively:

- a ``created`` or ``modified`` change (a ``rewritten`` one keeps the same
  bytes, so it never counts), with its sha256, in
  an observation the observer saw alone (``no-known-overlap``): the last
  one for each path. A later ``deleted`` change, a write in an overlapping
  or background observation, or the path's appearance in a rename
  candidate drops it, since that change may not be this session's command
  making new bytes;
- inside the repository with no symlink on the way, not ignored by Git
  (a tracked file always counts), and outside Mycelium's and the tools'
  bookkeeping (``.living/``, ``.mycelium/``, ``.snakemake/``, ``.dvc/``,
  ``dvc.yaml``, ``dvc.lock``, ``*.dvc``, Snakefiles, ``*.smk``,
  ``.gitignore``);
- still as observed: its size, modification and change times, inode and
  device match the observation, so the observed hash is the file's.
  Otherwise unknown.

A declared step covers the file when it lists the path, as an input or an
output, with those bytes: its ``sha256`` while the record vouches for it
(``matches-run``, ``at-export``), or its ``recorded`` hash after a change. A
listing with no hash at all (a folder, a link, an unreadable file), or a
declared folder holding the file, covers it too: the record cannot say, so
neither does the note. Paths are compared case- and normalization-folded,
since a case-insensitive volume lets one file have several spellings.

Errs toward silence: any unreadable or invalid declared record, a record
Git tracks that this checkout leaves out, a Git that cannot answer, or going over the file, byte or time budget prints nothing.
Advisory only: never blocks Stop. Every error prints nothing and exits 0.

Usage: declared_note.py --manifest PATH --repo-root DIR [--seen FILE]
       declared_note.py --remember FILE KEY...   (KEY: "<path>\\t<sha256>")
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from access_note import (  # noqa: E402 — shared bounded reads and seen cache
    _contained,
    _read_bounded,
    _read_seen,
    _resolve,
    _short,
    remember,
)

WRITE_KINDS = ("created", "modified", "rewritten")
EXCLUDED_TOP = frozenset({".living", ".mycelium", ".git", ".snakemake", ".dvc",
                          ".agents", ".claude", ".codex", ".gemini"})
EXCLUDED_NAMES = frozenset({"dvc.yaml", "dvc.lock", "snakefile", ".gitignore", ".dvcignore",
                            # Environment lockfiles a `uv run` or `pixi run` may
                            # refresh: neither a result nor scratch to ignore.
                            "uv.lock", "pixi.lock", "poetry.lock", "renv.lock",
                            "pdm.lock", "conda-lock.yml", "package-lock.json"})
EXCLUDED_SUFFIXES = (".dvc", ".smk")
VOUCHING = frozenset({"matches-run", "at-export"})
RECORD_DIR = Path(".living/log/declared-steps")
TOOLS = ("snakemake", "dvc")
_SHA = re.compile(r"^[0-9a-f]{64}$")

MAX_RECORD_FILES = 500
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_PATHS = 5000
TIME_BUDGET_SECONDS = 1.5
GIT_TIMEOUT_SECONDS = 1.0
HARD_DEADLINE_SECONDS = 3.0

MAX_LISTED = 3
MAX_NOTE_BYTES = 1500


class _Unknown(Exception):
    """Whether a file is declared cannot be told."""


def _workflow_tool(repo: Path) -> str | None:
    path = repo / ".living" / "workflow.json"
    if not _contained(path, repo):
        return None
    data = _read_bounded(path, 64 * 1024)
    try:
        tool = json.loads(data.decode("utf-8"))["workflow"]["tool"] if data else None
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return None
    return tool if tool in TOOLS else None


def _relative(raw: Any) -> str | None:
    """A repository-relative POSIX path, or None for anything else."""
    if not isinstance(raw, str) or not raw or "\n" in raw or "\t" in raw or "\0" in raw:
        return None
    path = PurePosixPath(raw)
    if path.is_absolute() or any(part in ("..", "") for part in path.parts):
        return None
    text = path.as_posix()
    return None if text in (".", "") else text


def _fold(rel: str) -> str:
    """The spelling a case- or normalization-insensitive volume compares."""
    return unicodedata.normalize("NFC", rel).casefold()


def _bookkeeping(rel: str) -> bool:
    parts = [_fold(part) for part in PurePosixPath(rel).parts]
    name = parts[-1]
    return (parts[0] in EXCLUDED_TOP or name in EXCLUDED_NAMES
            or name.endswith(EXCLUDED_SUFFIXES))


class _Written:
    def __init__(self, rel: str, sha: str, identity: dict) -> None:
        self.rel = rel
        self.sha = sha
        self.identity = identity


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _written(manifest: Any, deadline: float) -> dict[str, _Written]:
    """The last observed write of each path, in observation order."""
    observations = manifest.get("observations") if isinstance(manifest, dict) else None
    if not isinstance(observations, list):
        return {}
    ordered = [o for o in observations if isinstance(o, dict)]
    ordered.sort(key=lambda o: str(o.get("observed_at") or ""))
    last: dict[str, _Written] = {}
    for observation in ordered:
        if time.monotonic() > deadline:
            raise _Unknown("budget")
        changes = observation.get("changes")
        if not isinstance(changes, dict):
            continue
        # Only a call the observer saw alone is this command's writer.
        alone = observation.get("status") == "no-known-overlap"
        moved = set()
        for pair in _list(changes.get("rename_candidates")):
            if isinstance(pair, dict):
                moved.update(r for r in (_relative(pair.get("from")), _relative(pair.get("to")))
                             if r is not None)
        for kind in WRITE_KINDS:
            for change in _list(changes.get(kind)):
                if not isinstance(change, dict):
                    continue
                rel = _relative(change.get("path"))
                if rel is None:
                    continue
                after = change.get("after")
                sha = after.get("sha256") if isinstance(after, dict) else None
                identity = after.get("identity") if isinstance(after, dict) else None
                if (not alone or not isinstance(sha, str)
                        or not _SHA.match(sha) or not isinstance(identity, dict)):
                    last.pop(rel, None)  # a write this note cannot judge
                    continue
                before = change.get("before")
                if isinstance(before, dict) and before.get("sha256") == sha:
                    continue  # same bytes (a chmod, a touch): not a write
                last[rel] = _Written(rel, sha, identity)
        for change in _list(changes.get("deleted")):
            rel = _relative(change.get("path")) if isinstance(change, dict) else None
            if rel is not None:
                last.pop(rel, None)
        for rel in moved:  # bytes that moved, not bytes this command made
            last.pop(rel, None)
        if len(last) > MAX_PATHS:
            raise _Unknown("too many paths")
    return last


def _still_as_observed(written: _Written, repo: Path) -> bool:
    path = repo / written.rel
    if not _contained(path, repo):
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not os.path.isfile(path) or os.path.islink(path):
        return False
    expected = {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
                "ctime_ns": info.st_ctime_ns, "ino": info.st_ino, "dev": info.st_dev}
    # Every field the observer recorded must match; size and mtime at least.
    if not all(isinstance(written.identity.get(k), int) for k in ("size", "mtime_ns")):
        return False
    return all(written.identity[k] == v for k, v in expected.items()
               if k in written.identity)


def _ignored(repo: Path, rels: list[str]) -> set[str]:
    """The paths Git ignores. Tracked files are never reported ignored."""
    if not rels:
        return set()
    # Bytes both ways: text mode would translate a carriage return in a name.
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "check-ignore", "--stdin", "-z"],
            input=b"".join(os.fsencode(r) + b"\0" for r in rels), capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise _Unknown("git") from error
    if result.returncode not in (0, 1):  # 1: nothing ignored
        raise _Unknown("git")
    return {os.fsdecode(p) for p in result.stdout.split(b"\0") if p}


def _tracked_records_present(repo: Path) -> None:
    """A record Git tracks that this checkout leaves out (sparse checkout,
    skip-worktree, a deleted file) may be the one that covers a file."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "ls-files", "-z", "--stage", "--",
             RECORD_DIR.as_posix()],
            capture_output=True, timeout=GIT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise _Unknown("git") from error
    if result.returncode != 0:
        raise _Unknown("git")
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        meta, _, name = raw.partition(b"\t")
        if meta.split(b" ")[-1:] != [b"0"]:
            raise _Unknown("record in an unresolved merge")
        if not os.path.isfile(repo / os.fsdecode(name)):
            raise _Unknown("record left out of the checkout")


def _vouched(entry: dict) -> tuple[bool, set[str]]:
    """(lists the path without any hash, the hashes the record vouches for)."""
    hashes: set[str] = set()
    sha = entry.get("sha256")
    if isinstance(sha, str) and _SHA.match(sha) and entry.get("hash_status") in VOUCHING:
        hashes.add(sha)
    recorded = entry.get("recorded")
    if isinstance(recorded, dict):
        old = recorded.get("sha256")
        if isinstance(old, str) and _SHA.match(old):
            hashes.add(old)
    hashless = not hashes and not (isinstance(sha, str) and _SHA.match(sha))
    return hashless, hashes


class _Declared:
    """Every path the declared-step records list, with the bytes they vouch
    for. Any record that cannot be read whole makes everything unknown."""

    def __init__(self) -> None:
        self.hashes: dict[str, set[str]] = {}
        self.hashless: set[str] = set()

    def load(
        self,
        repo: Path,
        deadline: float,
        *,
        matches_run_outputs_only: bool = False,
        expected_tool: str | None = None,
    ) -> None:
        root = repo / RECORD_DIR
        if not os.path.lexists(root):
            return
        if not _contained(root, repo) or not os.path.isdir(root):
            raise _Unknown("record folder")
        files, total = 0, 0
        if matches_run_outputs_only and expected_tool is not None:
            # Active exporter outputs live strictly as direct `.json` files
            # under `.living/log/declared-steps/<expected_tool>/`. Never credit
            # archived subdirectories or other-tool records as active coverage.
            tool_dir = root / expected_tool
            if not os.path.lexists(tool_dir):
                return
            if os.path.islink(tool_dir) or not os.path.isdir(tool_dir):
                raise _Unknown("record folder")
            try:
                names = sorted(os.listdir(tool_dir))
            except OSError as error:
                raise _Unknown("record folder") from error
            for name in names:
                if time.monotonic() > deadline:
                    raise _Unknown("budget")
                if not name.casefold().endswith(".json"):
                    continue
                entry_path = tool_dir / name
                if not os.path.islink(entry_path) and os.path.isdir(entry_path):
                    continue
                files += 1
                if files > MAX_RECORD_FILES:
                    raise _Unknown("too many records")
                data = _read_bounded(
                    entry_path, min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total)
                )
                if data is None:
                    raise _Unknown("unreadable record")
                total += len(data)
                try:
                    document = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as error:
                    raise _Unknown("invalid record") from error
                self._add(
                    document,
                    matches_run_outputs_only=True,
                    expected_tool=expected_tool,
                )
            return
        # Every .json at any depth: a record where the exporter would not put
        # one is still a statement this note must not contradict.
        def unreadable(error: OSError) -> None:
            raise _Unknown("record folder") from error

        for folder, dirs, names in os.walk(root, onerror=unreadable):
            for name in dirs:
                if os.path.islink(os.path.join(folder, name)):
                    raise _Unknown("record folder")
            dirs.sort()
            for name in sorted(names):
                if time.monotonic() > deadline:
                    raise _Unknown("budget")
                if not name.casefold().endswith(".json"):
                    continue
                files += 1
                if files > MAX_RECORD_FILES:
                    raise _Unknown("too many records")
                data = _read_bounded(Path(folder) / name,
                                     min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total))
                if data is None:
                    raise _Unknown("unreadable record")
                total += len(data)
                try:
                    document = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as error:
                    raise _Unknown("invalid record") from error
                self._add(
                    document,
                    matches_run_outputs_only=matches_run_outputs_only,
                    expected_tool=expected_tool,
                )

    def _add(
        self,
        document: Any,
        *,
        matches_run_outputs_only: bool = False,
        expected_tool: str | None = None,
    ) -> None:
        steps = document.get("steps") if isinstance(document, dict) else None
        if not isinstance(steps, list):
            raise _Unknown("invalid record")
        if matches_run_outputs_only:
            if document.get("schema") != "mycelium.declared_steps.v1":
                raise _Unknown("invalid record")
            doc_tool = document.get("tool")
            if not isinstance(doc_tool, str) or (
                expected_tool is not None and doc_tool != expected_tool
            ):
                raise _Unknown("invalid record")
            for step in steps:
                if not isinstance(step, dict):
                    raise _Unknown("invalid record")
                for req in ("step_id", "workflow_file", "step"):
                    val = step.get(req)
                    if not isinstance(val, str) or not val.strip():
                        raise _Unknown("invalid record")
                if step.get("tool") != doc_tool:
                    raise _Unknown("invalid record")
                if not isinstance(step.get("inputs"), list) or not isinstance(step.get("outputs"), list):
                    raise _Unknown("invalid record")
                for entry in step["outputs"]:
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        raise _Unknown("invalid record")
                    rel = _relative(entry["path"])
                    if entry.get("hash_status") == "directory" and isinstance(entry.get("members"), list):
                        if rel is None:
                            continue
                        here = str(Path(__file__).resolve().parent)
                        if here not in sys.path:
                            sys.path.insert(0, here)
                        import claim_declared_dag

                        if not claim_declared_dag._dir_members_match_digest(entry, rel):
                            continue
                        dir_prefix = rel.rstrip("/") + "/"
                        for member in entry["members"]:
                            if not isinstance(member, dict) or not isinstance(member.get("path"), str):
                                raise _Unknown("invalid record")
                            mrel = _relative(member["path"])
                            if mrel is None or not mrel.startswith(dir_prefix) or len(mrel) <= len(dir_prefix):
                                continue
                            msha = member.get("sha256")
                            if (
                                member.get("hash_status") == "matches-run"
                                and isinstance(msha, str)
                                and _SHA.match(msha)
                            ):
                                self.hashes.setdefault(mrel, set()).add(msha)
                        continue
                    if rel is None:
                        continue
                    sha = entry.get("sha256")
                    if (
                        entry.get("hash_status") == "matches-run"
                        and isinstance(sha, str)
                        and _SHA.match(sha)
                    ):
                        self.hashes.setdefault(rel, set()).add(sha)
            return
        keys = ("inputs", "outputs")
        for step in steps:
            if not isinstance(step, dict):
                raise _Unknown("invalid record")
            for key in keys:
                entries = step.get(key)
                if not isinstance(entries, list):
                    raise _Unknown("invalid record")
                for entry in entries:
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        raise _Unknown("invalid record")
                    rel = _relative(entry["path"])
                    if rel is None:
                        continue  # outside the repository: covers nothing here
                    rel = _fold(rel)
                    hashless, hashes = _vouched(entry)
                    if hashless:
                        self.hashless.add(rel)
                    self.hashes.setdefault(rel, set()).update(hashes)

    def covers(self, written: _Written) -> bool:
        rel = _fold(written.rel)
        if rel in self.hashless:
            return True
        if written.sha in self.hashes.get(rel, set()):
            return True
        # A declared folder holding the file: its record has no per-file hash.
        parent = PurePosixPath(rel).parent
        while parent.as_posix() not in (".", ""):
            if parent.as_posix() in self.hashless:
                return True
            parent = parent.parent
        return False


def matches_run_outputs(repo: Path, *, deadline: float | None = None) -> dict[str, set[str]] | None:
    """Return `{exact_rel_path: {sha256, ...}}` for every `matches-run` output
    (including verified DVC directory members) in `.living/log/declared-steps/`
    of a DVC or Snakemake repo, or None if the repo uses no declared workflow or
    any record/schema/git check fails (fail closed)."""
    end = (time.monotonic() + TIME_BUDGET_SECONDS) if deadline is None else deadline
    try:
        resolved = _resolve(repo)
        wf_tool = _workflow_tool(resolved)
        if wf_tool is None:
            return None
        if os.path.lexists(resolved / ".git"):
            _tracked_records_present(resolved)
        declared = _Declared()
        declared.load(
            resolved, end, matches_run_outputs_only=True, expected_tool=wf_tool
        )
        return declared.hashes
    except (_Unknown, OSError, ValueError):
        return None


def _key(written: _Written) -> str:
    return f"{written.rel}\t{written.sha}"


def _note(missing: list[_Written]) -> tuple[str, int]:
    """The note and how many files it names."""
    for listed in range(min(MAX_LISTED, len(missing)), 0, -1):
        names = ", ".join(_short(w.rel) for w in missing[:listed])
        more = f" (+{len(missing) - listed} more)" if len(missing) > listed else ""
        note = (
            f"DECLARED STEPS NOTE: {len(missing)} file(s) this session wrote are in no "
            f"declared step's record: {names}{more}. If a declared run made it, export "
            "that run; if it is a kept result made outside the workflow, produce it "
            "through a Snakemake rule or DVC stage; if it is scratch, a log or a "
            "benchmark, add it to .gitignore (workflow guide). Advisory; nothing blocks."
        )
        if len(note.encode("utf-8")) <= MAX_NOTE_BYTES:
            return note, listed
    return "", 0


def note_lines(manifest_path: Path, repo_root: Path,
               seen_path: Path | None = None) -> list[str]:
    """The note and its key lines, or [] (also on any error or overrun)."""
    deadline = time.monotonic() + TIME_BUDGET_SECONDS
    try:
        repo = _resolve(Path(repo_root))
        if _workflow_tool(repo) is None:
            return []
        data = _read_bounded(Path(manifest_path), MAX_TOTAL_BYTES)
        if data is None:
            return []
        written = _written(json.loads(data.decode("utf-8")), deadline)
        seen = _read_seen(seen_path)
        candidates = [w for w in written.values()
                      if not _bookkeeping(w.rel) and _key(w) not in seen
                      and _still_as_observed(w, repo)]
        if not candidates:
            return []
        _tracked_records_present(repo)
        declared = _Declared()
        declared.load(repo, deadline)
        candidates = [w for w in candidates if not declared.covers(w)]
        ignored = _ignored(repo, [w.rel for w in candidates])
        missing = sorted((w for w in candidates if w.rel not in ignored), key=lambda w: w.rel)
        note, listed = _note(missing) if missing else ("", 0)
        if not note:
            return []
        # Only the files the note names are remembered as told.
        return [note] + [f"key\t{_key(w)}" for w in missing[:listed]]
    except Exception:  # noqa: BLE001 — Stop must fail open; _Unknown included.
        return []


def _deadline(*_: Any) -> None:
    os._exit(0)  # a hard stop prints nothing: the note is unknown


def main(argv: list[str] | None = None) -> int:
    try:
        if hasattr(signal, "setitimer"):
            signal.signal(signal.SIGALRM, _deadline)
            signal.setitimer(signal.ITIMER_REAL, HARD_DEADLINE_SECONDS)
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--remember")
        parser.add_argument("--manifest")
        parser.add_argument("--repo-root")
        parser.add_argument("--seen")
        args, rest = parser.parse_known_args(argv)
        if args.remember:
            # The accepting Stop passes the keys of the note it showed.
            remember(Path(args.remember), rest)
            return 0
        if not args.manifest or not args.repo_root:
            return 0
        lines = note_lines(Path(args.manifest), Path(args.repo_root),
                           Path(args.seen) if args.seen else None)
        if lines:
            # One write, so a deadline cannot leave half a note.
            sys.stdout.write("".join(line + "\n" for line in lines))
            sys.stdout.flush()
    except BaseException:  # noqa: BLE001 — argparse exits; Stop must fail open.
        return 0
    finally:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)  # an in-process caller lives on
    return 0


if __name__ == "__main__":
    sys.exit(main())
