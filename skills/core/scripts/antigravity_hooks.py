#!/usr/bin/env python3
"""Translate Antigravity IDE, App and CLI hooks into base Mycelium lifecycle operations.

The model is deliberately not a routing input. Native USER_EXPLICIT transcript
steps identify work cycles; invocationNum and fullyIdle do not identify turns.
PreToolUse is observation only (``pre_tool_use``): it always answers
``{"decision": "allow"}``, which defers to the host's own approval policy, and
only opens the I/O observer's interval for the call. It never grants permissions.

The host profile comes from the package's hook command (``--host``; the IDE is
the default). A package label alone is not host proof: every event must also
name the exact native conversation directory and transcript under that host's
own data root before any state, lock, or receipt is touched. Each host keeps a
separate state, transaction, lock, and receipt namespace.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
from pathlib import Path
from typing import Any
import re
import signal
import stat
import subprocess
import sys
import time
import uuid

import antigravity_app_store as app_store
from init_repo import ensure_safe_project_directory, ensure_safe_regular_file
from mycelium_locks import LockError, atomic_write_text, durable_lock
import path_class

HOST = "antigravity-ide"  # default profile; existing IDE packages pass no --host
APP_HOST = "antigravity-app"
CLI_HOST = "antigravity-cli"
AUTO_HOST = "auto"  # portable Marketplace bundle selector; resolved strictly before state access
# Native data roots, relative to the user's home directory. The IDE root is the
# one recorded by every retained IDE run; the App root was observed in App 2.31.0.
# The CLI (`agy` 1.5.16) sends the App's hook payloads and tool names and keeps the
# App's conversation-store schema, under its own data root. A profile with a
# store_root takes command and edit evidence from that host's own step store
# ("store-backed"); the IDE profile has none.
PROFILES = {
    HOST: {"label": "Antigravity IDE", "native_root": (".gemini", "antigravity-ide", "brain"),
           "transcripts": frozenset({"transcript_full.jsonl", "transcript.jsonl"}),
           "lock": "antigravity", "legacy_state": True, "store_root": None, "package": "ide"},
    APP_HOST: {"label": "Antigravity App", "native_root": (".gemini", "antigravity", "brain"),
               "transcripts": frozenset({"transcript_full.jsonl"}),
               "lock": "antigravity-app", "legacy_state": False, "store_root": app_store.STORE_ROOT,
               "package": "app"},
    CLI_HOST: {"label": "Antigravity CLI", "native_root": (".gemini", "antigravity-cli", "brain"),
               "transcripts": frozenset({"transcript_full.jsonl"}),
               "lock": "antigravity-cli", "legacy_state": False,
               "store_root": (".gemini", "antigravity-cli", "conversations"), "package": "cli"},
}
_ACTIVE_HOST = contextvars.ContextVar("antigravity_host", default=HOST)
UNRESOLVED_TEMPLATE = ("{label} command step without authoritative workspace, working-directory, "
                       "and exit evidence; output provenance is not recorded")
APP_UNRESOLVED = UNRESOLVED_TEMPLATE.format(label="Antigravity App")
# The App or CLI step store holds this exact call, and the host itself says it did not finish
# (failed, cancelled, cleared, ...): not missing evidence, so the record says which.
HOST_NOT_DONE_TEMPLATE = ("{label} command step the host reported as not done: {reason}; "
                          "output provenance is not recorded")
UNRESOLVED_HOOK = "A Mycelium hook has an unresolved outcome. Inspect retained native-state.json before retrying."


def one_line(text, limit=2000):
    """TEXT as one printable, length-capped line for a model-facing message.

    Causes carry hook stderr and host error text, which can quote
    repository-controlled names: escape control characters (a newline could
    forge a new instruction line) and anything else unprintable.
    """
    text = "".join(c if c.isprintable() else c.encode("unicode_escape", "backslashreplace").decode("ascii")
                   for c in str(text))
    return text if len(text) <= limit else "..." + text[-(limit - 3):]


def mark_uncertain(turn, cause):
    """Hold this work cycle unresolved and record why.

    The first cause is kept: it is the one that made the outcome unknown,
    and later events cannot settle it. Ordinary native errors (a command
    that exited nonzero) never go here, so a blocked Stop cannot blame them.
    """
    if turn.get("uncertain") and "uncertain_cause" not in turn:
        # Marked unresolved by a release that kept no cause: never pin a
        # later, unrelated event on it.
        cause = turn.get("last_hook_error") or ("not recorded (this work cycle was marked "
                                                "unresolved by an earlier Mycelium version)")
    elif turn.get("uncertain") is not True:
        turn.pop("uncertain_cause", None)  # a cause never outlives its resolution
    turn["uncertain"] = True
    cause = str(cause)
    if len(cause) > 2000:  # keep the head that names the step or action, and the tail
        cause = cause[:1000] + " ... " + cause[-995:]
    turn.setdefault("uncertain_cause", cause)


def unresolved_reason(turn):
    """UNRESOLVED_HOOK plus the recorded cause, so a blocked Stop says what failed."""
    # State written before uncertain_cause existed can still name a hook error.
    detail = turn.get("uncertain_cause") or turn.get("last_hook_error")
    # The first cause is kept, so also name every action still unfinished:
    # one killed later must not hide behind an earlier, unrelated failure.
    running = sorted(action for action, value in turn.get("actions", {}).items() if value == "running")
    return (UNRESOLVED_HOOK + (f" Cause: {one_line(detail)}" if detail else "") +
            (" Unfinished hook actions: " + ", ".join(running) + "." if running else ""))


def unrecoverable_startup(turn):
    """Whether this work cycle is uncertain because startup failed.

    A startup failure records its cause with the "startup: " prefix (state
    written before uncertain_cause existed keeps it in last_hook_error). Any
    other cause, such as an interrupted Stop check, can still be settled by
    retrying Stop, even when startup is left marked running.
    """
    cause = turn.get("uncertain_cause") or turn.get("last_hook_error")
    return bool(
        turn.get("uncertain")
        and turn.get("actions", {}).get("startup") == "running"
        and isinstance(cause, str)
        and cause.startswith("startup: ")
    )


def save_then_raise(save, error):
    """Persist a recorded failure, then raise it; never let a failed save hide it."""
    try:
        save()
    except Exception as save_error:
        raise error from save_error
    raise error


# Leave time within the App package's 45-second Stop hook for Python startup,
# receipt reconciliation and the final state write. Share the budget across roots.
APP_STOP_BUDGET_SECONDS = 35
# Time kept for shared finalization after a Stop-time native edit scan.
APP_FINALIZE_RESERVE_SECONDS = 20
APP_RECOVERY_ACTION_SECONDS = 12  # the shared per-hook default
# Leave headroom inside the 45-second timeout Mycelium's installer sets for the
# PreInvocation hook (tools/antigravity.py), for
# large-repo startup snapshots (e.g., workspace repos with >100k untracked files),
# active recall, and multi-root state writes.
STARTUP_BUDGET_SECONDS = 35
STARTUP_TIMEOUT_SECONDS = 30
# One edit-time lint run. At PreInvocation it is also cut to what is left of the startup budget,
# and not started with less than the minimum: the edit stays unlinted for a later PreInvocation.
LINT_EDIT_TIMEOUT_SECONDS = 8
# A recovery batch starts only with at least this much real tracker allowance.
APP_RECOVERY_BATCH_MIN_SECONDS = 5
# The host's reasons for commands that got a Pre and no Post are read from one store snapshot,
# for at most this long, and only while the Stop-time edit scan, a recovery batch and
# finalization still fit after it; otherwise those steps keep their generic record.
APP_UNPOSTED_LOOKUP_SECONDS = 2.0
APP_RECOVERY_OBSERVE_MIN_SECONDS = 1  # one edit observation (a few hashes, no walk)
# The auto-lint Stop summary is telemetry. It runs after every root's required Stop work is
# saved, and only in what is left of the shared Stop budget: with at least this long left when
# the summary takes that deadline, or else its whole own bound (its lint budget plus this
# state-lock wait). Otherwise it is skipped and the findings stay open for a later Stop.
STOP_LINT_MIN_SECONDS = 1.0
# An accepted Antigravity Stop answers `{}`, so nothing it says reaches the user or the model.
# Its auto-lint summary is queued in the conversation's native state (`stop_notices`) and
# injected at the next PreInvocation, re-sent until the host's transcript records it, as
# post-action reminders are. The queue keeps the newest few; its write waits at most this
# long for the conversation lock (less when the shared Stop budget has less left).
MAX_STOP_NOTICES = 4
STOP_NOTICE_LOCK_SECONDS = 1.0
MAX_STOP_NOTICE_CHARS = 4000
STOP_NOTICE = ("[Mycelium reminder {token}] Your previous turn ended with auto-lint findings left "
               "open. The {label} does not show the user anything when a turn ends, so they have not "
               "seen this. Tell the user in one or two sentences near the start of your reply, then "
               "carry on with their request:\n{lines}")
ACTIVITY_HOOK = "mycelium-activity-tracker.sh"
# Set only by this adapter, only for its Stop-recovery batch. The shared tracker
# chooses batch mode from this flag plus the App host, never from payload text.
ACTIVITY_BATCH_ENV = "MYCELIUM_ANTIGRAVITY_ACTIVITY_BATCH"
HOOK_PYTHON = "bin/python3"  # generated by tools/antigravity.py
PORTABLE_HOOK_PYTHON = "scripts/shim/python3"  # portable Marketplace bundle shim
APP_EDIT_SHAPE_WARNING = (
    "Mycelium does not recognise the {label}'s record for edit step {step} ({reason}), "
    "so that edit was not tracked. Edit tracking assumes the FileEdit record captured from App 2.31.0 and agy 1.5.20; tell the user "
    "to run `tools/antigravity.py doctor --profile {package} --destination <package> --workspace <repo>` "
    "and report the result.")
STATE_SCHEMA = 2
PLUGIN = Path(__file__).resolve().parents[3]
MAX_STOP_RETRIES = 3
NO_CONTINUATION_ENV = "MYCELIUM_STOP_NO_CONTINUATION"
# A command still pending when the Stop allowance ends can no longer be settled.
FINAL_PENDING = ("Native command step had no terminal evidence when the Stop allowance ended; "
                 "output provenance is not recorded")
MAX_TRANSCRIPT_BYTES = 4 * 1024 * 1024
MAX_STATE_BYTES = 8 * 1024 * 1024
EVENTS = {"PreInvocation", "PostToolUse", "PostInvocation", "Stop"}
EDITS = {"write_to_file", "replace_file_content", "multi_replace_file_content"}
# App edit tools with captured typed native evidence (successful built-in edits).
APP_EDITS = set(app_store.EDIT_TOOLS)
# Top-level folders whose edits earn no activity credit: agent configuration and Mycelium's own
# state. Credit is decided by ``earns_activity``, which also asks path_class (the rule every
# hook uses for notes and runtime folders at any depth); this set adds Antigravity's agent
# configuration folders, which are project work on the other hosts.
PROTECTED = {".agents", "_agents", ".agent", ".mycelium", ".living"}
# What earns_activity adds to path_class: only the agent configuration folders. Notes and
# runtime folders are path_class's to judge, in the spellings it accepts and no others.
AGENT_DIRS = {".agents", "_agents", ".agent"}
# The protected folders the command observer never walks (io_observer.EXCLUDED_DIR_NAMES). An edit
# of a file there with no other name opens no observer interval, since no command's change list
# can ever include its bytes. Every other edit is observed, protected or not, wherever its path
# reaches the file from (``observed_edit_roots``): an edit with no interval lets a command running
# beside it claim the edit's bytes as its own, sole and current-in-record.
UNOBSERVED_EDIT_DIRS = {".mycelium", ".living"}


def protected_part(root, relative, names=PROTECTED, by_spelling=True):
    """Whether a root-relative path is the root itself or lies in one of ``names`` (by default
    the protected directories, which earn no activity credit).

    A spelling that differs only in case (`.Living`) counts only when it reaches a directory
    stored on disk under one of ``names``, as on a case-insensitive volume; a directory
    actually named `.Living` is project data. With ``by_spelling`` an exact spelling counts
    whatever the directory is stored as: activity credit, which the shared activity tracker
    also judges by spelling. Without it (``edit_unobserved``) the answer follows only the
    directory's name on disk, which is what the command observer's walk compares with its
    excluded names: `.living` reaching a directory stored as `.Living` does not count. A
    directory that does not exist yet is created under the spelling the path uses. The walk
    excludes only directories, so without ``by_spelling`` a file or link of that name (or the
    path naming one) is walked like any other file and does not count either."""
    parts = Path(relative).parts
    if not parts:
        return True
    first = parts[0]
    if by_spelling and first in names:
        return True
    if not by_spelling and len(parts) == 1:
        return False  # the path names `.living` itself: a file there is walked
    folded = first.casefold()
    if folded not in {name.casefold() for name in names}:
        return False
    try:
        reached = os.lstat(Path(root) / first)
    except FileNotFoundError:
        return first in names  # nothing there yet: a new directory of that spelling
    except OSError:
        return False
    if not by_spelling and not stat.S_ISDIR(reached.st_mode):
        return False  # a file, or a link the walk lists but never follows
    try:
        return any(name in names and name.casefold() == folded
                   and os.path.samestat(reached, os.lstat(Path(root) / name))
                   for name in os.listdir(root))
    except OSError:
        return False  # the name on disk is unproven: observe the edit


def earns_activity(root, relative):
    """Whether an edit at this root-relative path earns activity credit: project work as
    path_class decides it (never notes, runtime state or build debris, in any spelling and at
    any depth, as the shared activity tracker judges it) and not inside a protected folder.
    As in path_class, only folders count: a regular file named `.living` or `.agents` is
    project work, so ``protected_part`` is asked only about a path below the root's first
    component. What it adds to the classifier is Antigravity's agent configuration folders
    (`.agents`, `_agents`, `.agent`); a test holds the two to the same answer elsewhere."""
    parts = Path(relative).parts
    if not parts or not path_class.is_edit_work(Path(relative).as_posix()):
        return False
    return len(parts) == 1 or not protected_part(root, relative, names=AGENT_DIRS)


def edit_unobserved(root, relative):
    """Whether an edit at this root-relative path (spelled with no link) lands where the
    observer never walks: only the root itself and the protected directories it skips, judged
    as the observer judges them, by the directory's name on disk. A hard-linked file there is
    still observed (``observed_edit_roots``): its other names may be walked files."""
    return protected_part(root, relative, UNOBSERVED_EDIT_DIRS, by_spelling=False)


def _hard_linked(path):
    """Whether ``path`` (its final component not followed) is a regular file with other names,
    which may be files the observer walks. A file whose links cannot be counted is presumed so."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False  # nothing there yet: the edit creates a file with one name
    except (OSError, ValueError):
        return True
    return stat.S_ISREG(info.st_mode) and info.st_nlink > 1


def _physical_place(raw, roots):
    """(root, root-relative path) of the file an absolute path reaches, else None.

    Judged by what is on disk, not by spelling: links are followed and `..` applied as the
    kernel applies them (``os.path.realpath``), and the root is found by directory identity,
    so a case or Unicode alias of a root's spelling matches it. The deepest such directory
    wins, so a nested root is preferred to the one around it. The relative path is spelled
    as the resolved path spells it below the root, with no link in it."""
    identities = {}
    for root in roots:
        try:
            info = os.stat(root)
        except OSError:
            continue
        identities.setdefault((info.st_dev, info.st_ino), root)
    try:
        real = os.path.realpath(raw)
    except (OSError, ValueError, RecursionError):
        return None  # a link chain too long to resolve: placed by the hard-link rule instead
    ancestor = real
    while True:
        try:
            info = os.lstat(ancestor)
        except (OSError, ValueError):
            info = None  # not there yet: the edit creates it
        if info is not None and stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) in identities:
            return identities[(info.st_dev, info.st_ino)], Path(os.path.relpath(real, ancestor))
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            return None
        ancestor = parent


def _enclosing_walkers(inner, relative, roots, inner_walks):
    """The other roots around ``inner`` whose `.mycelium/io/scope` `root` lines bring
    ``inner/relative`` into their walk, which otherwise skips a nested checkout. Lines are
    compared case- and normalization-folded, as the walk spells them on a folding volume, so a
    root is never left out for a spelling: an extra root only makes a command `shared`.

    A line at the nested root walks what the nested root walks (``inner_walks``): the walk
    skips the same protected folders below it. A line that starts inside the nested root
    starts the walk there, so `root Model/.living` walks that folder's files although the
    nested root never does."""
    import unicodedata
    import io_observer

    def folded(path):
        return [unicodedata.normalize("NFC", part).casefold() for part in Path(path).parts]

    walkers = []
    for other in roots:
        try:
            nested = inner.relative_to(other)
        except ValueError:
            continue
        if other == inner:
            continue
        target, depth = folded(nested / relative), len(nested.parts)
        try:
            _, extra = io_observer._scope_overrides(Path(other))
        except (OSError, ValueError):
            extra = []
        if any(target[:len(line)] == line and (inner_walks or len(line) > depth)
               for line in map(folded, extra)):
            walkers.append(other)
    return walkers


def observed_edit_roots(raw, roots):
    """The opted-in roots whose command observer may walk the file an edit at ``raw`` writes:
    {root: (path the edit observation names, direct)}. An edit opens an observer interval in
    each, and is closed there with an edit observation; in no other root.

    ``direct`` only for a path spelled exactly under its root with no link and no other name
    (``contained_root``, one hard link): only such an edit may be hashed or vouch for other
    paths (single_path), as today. Any other path is judged by the file it reaches on disk
    (``_physical_place``): a case or Unicode alias of the root, a link inside or outside the
    checkout, a `..`, or a link from `.living` into watched files. It is observed in the root it
    lands in, named as the walk names it, with its bytes unknown; whether it lands in a
    directory the observer never walks follows that physical place, not the spelling. A
    hard-linked file may be any root's walked file under another name, so it is observed in
    every root, never hashed. An outer root whose `.mycelium/io/scope` `root` line walks into
    the nested checkout the edit lands in observes it too, with its bytes unknown
    (``_enclosing_walkers``). Activity credit is not decided here: it still follows the exact
    spelling (``contained_root``), so an indirect edit earns none.
    """
    if not isinstance(raw, str) or not os.path.isabs(raw) or "\0" in raw:
        return {}
    observed = {}
    root, found = contained_root(raw, roots), _physical_place(raw, roots)
    if root is not None and (found is None or found[0] == root):
        place = (root, Path(raw).relative_to(root), raw, True)
    else:
        # Not spelled exactly, or spelled under an outer root while it lands in a nested one
        # (`/outer/model/...` for a nested root stored as `/outer/Model`).
        place = (found[0], found[1], str(found[0] / found[1]), False) if found else None
    if place is not None and not edit_unobserved(place[0], place[1]):
        observed[place[0]] = (place[2], place[3])
    try:
        linked = _hard_linked(str(place[0] / place[1]) if place else os.path.realpath(raw))
    except (OSError, ValueError, RecursionError):
        linked = True
    if not linked and place is not None:
        for other in _enclosing_walkers(place[0], place[1], roots, place[0] in observed):
            observed.setdefault(other, (str(place[0] / place[1]), False))
    if linked:
        # The root it lands in first: PreToolUse opens intervals in this order, within its bound.
        first = [place[0]] if place else []
        observed = {other: (observed.get(other, (raw,))[0], False) for other in first + list(roots)}
    return observed


def file_sha256(path, limit=app_store.MAX_SCAN_BYTES, deadline=None):
    """SHA-256 of a regular file read without following a final link, or None.

    Bounded twice: never more than ``limit`` bytes are read, even from a file that
    grows after its size was checked, and the read gives up (None) once
    ``time.monotonic()`` passes ``deadline``.
    """
    try:
        # Nonblocking, so a FIFO swapped in for the file cannot hold Stop on open.
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        digest, total = hashlib.sha256(), 0
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            chunk = os.read(descriptor, min(1 << 20, limit + 1 - total))
            if not chunk:
                return digest.hexdigest()
            total += len(chunk)
            if total > limit:
                return None  # grew past the bound after the size check
            digest.update(chunk)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def tracker_ignores(relative):
    """The shared activity tracker's own exclusions, applied to a repository-relative path."""
    return not path_class.is_edit_work(relative)


def integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def safe_path(path: Path, *, regular=False):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Antigravity paths must be absolute and contain no traversal")
    for parent in reversed((path, *path.parents)):
        if parent.is_symlink():
            raise ValueError(f"Refusing linked native evidence: {parent}")
    if regular and not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Native transcript must be a regular file")


def profile(host):
    if host not in PROFILES:
        raise ValueError("Unsupported Antigravity host profile")
    return PROFILES[host]


def resolve_host(payload, host):
    """Resolve an explicit host or ``auto`` from exact native conversation paths.

    ``auto`` matches ``artifactDirectoryPath`` strictly against each profile's
    exact ``Path.home() / native_root / conversationId`` without resolving
    symlinks or aliases. ``auto`` is never a concrete profile name.
    """
    if host != AUTO_HOST:
        profile(host)
        return host
    if not isinstance(payload, dict):
        raise ValueError("Antigravity hook payload must be a JSON object")
    cid = identity(payload)
    artifact_raw = payload.get("artifactDirectoryPath")
    if not isinstance(artifact_raw, str):
        raise ValueError("Native conversation paths are missing")
    home = Path.home()
    if not home.is_absolute():
        raise ValueError("Home directory must be absolute")
    for candidate, spec in PROFILES.items():
        if artifact_raw == str(home.joinpath(*spec["native_root"], cid)):
            return candidate
    raise ValueError("Conversation does not match any supported Antigravity native root")


def store_root(host=None):
    """The host's own native step store, or None for a profile without one (the IDE)."""
    return profile(active_host(host))["store_root"]


def active_host(host=None):
    """The explicit host, else the profile of the dispatch in progress (IDE by default)."""
    host = host or _ACTIVE_HOST.get()
    profile(host)
    return host


def native_transcript(payload, cid, host):
    """Return the exact native transcript of this host's conversation, or refuse.

    Paths are compared as given, never resolved: an alias, a link, another
    host's root, or a matching suffix under any other directory is refused.
    """
    spec = profile(host)
    artifact_raw, transcript_raw = payload.get("artifactDirectoryPath"), payload.get("transcriptPath")
    if not isinstance(artifact_raw, str) or not isinstance(transcript_raw, str):
        raise ValueError("Native conversation paths are missing")
    artifact = Path.home().joinpath(*spec["native_root"], cid)
    if not artifact.is_absolute() or artifact_raw != str(artifact):
        raise ValueError(f"Conversation is outside the exact {spec['label']} native root")
    allowed = {str(artifact / ".system_generated/logs" / name) for name in spec["transcripts"]}
    if transcript_raw not in allowed:
        raise ValueError("Transcript is outside the exact native conversation")
    path = Path(transcript_raw)
    safe_path(path, regular=True)
    return path


def identity(payload):
    cid = payload.get("conversationId")
    if not isinstance(cid, str) or str(uuid.UUID(cid)) != cid:
        raise ValueError("Antigravity conversationId must be a canonical UUID")
    return cid


def roots_for(payload):
    paths = payload.get("workspacePaths")
    if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
        raise ValueError("workspacePaths must be an array of absolute paths")
    roots = set()
    for raw in paths:
        path = Path(raw)
        safe_path(path)
        if not path.is_dir():
            continue
        result = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode:
            continue
        # Git ends the path with one newline; a root name may itself end in whitespace.
        root = Path(result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout)
        safe_path(root)
        living = root / ".living"
        if not living.exists() and not living.is_symlink():
            continue
        if living.is_symlink() or not living.is_dir():
            raise ValueError("Unsafe Mycelium opt-in directory")
        roots.add(root)
    return sorted(roots)


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_ADDITIONAL_METADATA_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)
_CLI_TIMESTAMP_RE = re.compile(r"^(?:Created At|Completed At): [^\n]*\n?", re.MULTILINE)
_LINT_ADVISORY_HEADER_RE = re.compile(r"\A(MYCELIUM AUTO-LINT \(scilintr — [^\r\n]+?\):)")


def _lint_advisory_header(text):
    """Extract the leading scilintr advisory header line in O(1), or None for non-lint text."""
    if not isinstance(text, str):
        return None
    match = _LINT_ADVISORY_HEADER_RE.match(text)
    return match.group(1) if match else None


def _valid_lint_step_key(key):
    """True only for a single-line, bounded, non-empty scilintr advisory header key."""
    return (isinstance(key, str) and 0 < len(key) <= 4096
            and _LINT_ADVISORY_HEADER_RE.fullmatch(key) is not None)
# The transcript record types a host gives the messages this adapter injects (see transcript_records).
INJECTED_RECORD_TYPES = frozenset({"EPHEMERAL_MESSAGE", "SYSTEM_MESSAGE"})
# The host's own exit line heads a command record's content, after its timestamp lines
# (agy 1.5.22: GENERIC records whose only exit evidence is this text). Anchored to the
# start, so a line the program printed under "Command output:" is never read as status.
_HOST_EXIT_HEADER_RE = re.compile(
    r"\A\s*(?:(?:Created At|Completed At): [^\n]*\n)*Command exited with code (-?[0-9]{1,10})\.(?:\n|\Z)")
# Active recall's own record of command steps: the exact command and working directory the
# adapter verified (App/CLI native step store) or received (IDE run_command call) per step.
RECALL_COMMANDS_MAX = 128
RECALL_COMMAND_MAX_CHARS = 4096
# A passing re-run's own output, forwarded beside its verified exit status: the tail recall
# reads from any host's tool response (its last 6000 characters), where a test runner's
# summary line is.
RECALL_OUTPUT_MAX_CHARS = 6000
# The store sweep for edits committed after their callback, before a failure or re-run is
# offered to recall at a PreInvocation (the snapshot copy included).
RECALL_RECOVERY_SECONDS = 1.0
_HOST_OUTPUT_LABEL_RE = re.compile(r"\A\s*Command output:[ \t]*\n?")


def _command_output(record):
    """A finished command record's program output (its tail), never its exit evidence.

    An IDE ``RUN_COMMAND`` record carries it as ``output``; an App or agy ``GENERIC`` record
    has it after the host's exit header, under ``Command output:``.
    """
    raw = record.get("output") if record.get("type") == "RUN_COMMAND" else None
    if not isinstance(raw, str):
        content = record.get("content")
        match = _HOST_EXIT_HEADER_RE.match(content) if isinstance(content, str) else None
        if not match:
            return ""
        raw = _HOST_OUTPUT_LABEL_RE.sub("", content[match.end():], count=1)
    return raw.strip()[-RECALL_OUTPUT_MAX_CHARS:]


def _host_exit_code(record):
    """The exit code in the host's own header line of a command record, else None."""
    if record.get("type") not in ("GENERIC", "RUN_COMMAND"):
        return None
    raw = record.get("content")
    if not isinstance(raw, str):
        return None
    match = _HOST_EXIT_HEADER_RE.match(raw)
    return int(match.group(1)) if match else None


def recall_commands(state):
    """The state's per-step command table for active recall; a malformed table is reset."""
    table = state.get("recall_commands")
    if not isinstance(table, dict) or any(
            not (isinstance(k, str) and k.isdigit() and isinstance(v, dict) and
                 isinstance(v.get("command"), str) and isinstance(v.get("cwd"), str))
            for k, v in table.items()):
        table = {}
        state["recall_commands"] = table
    return table


def _native_ns(value):
    """A native store time in nanoseconds, or None."""
    return value if type(value) is int and value > 0 else None


def note_recall_command(state, step, command, cwd, started_ns=None):
    """Remember one command step's exact command and cwd for active recall. True if changed.

    ``started_ns`` is when the native host started it (App and agy step store), so an edit
    can be shown to have finished before it began."""
    if (os.environ.get("MYCELIUM_ACTIVE_RECALL", "1").strip() != "1" or not isinstance(command, str) or
            not 0 < len(command) <= RECALL_COMMAND_MAX_CHARS or not isinstance(cwd, str) or
            not os.path.isabs(cwd)):
        return False
    table = recall_commands(state)
    entry = dict({"command": command, "cwd": os.path.normpath(cwd)}, **(
        {"started_ns": started_ns} if _native_ns(started_ns) else {}))
    if table.get(str(step)) == entry:
        return False
    table[str(step)] = entry
    for old in sorted(table, key=int)[:-RECALL_COMMANDS_MAX]:
        del table[old]
    return True


def recall_edits(state):
    """The state's per-step table of verified edits for active recall; a malformed table is reset."""
    table = state.get("recall_edits")
    if not isinstance(table, dict) or any(
            not (isinstance(k, str) and k.isdigit() and isinstance(v, dict) and isinstance(v.get("path"), str))
            for k, v in table.items()):
        table = {}
        state["recall_edits"] = table
    return table


def note_recall_edit(state, step, path, completed_ns=None):
    """Remember one verified, successful native edit step for active recall. True if changed.

    Only edits the adapter verified (native step store or the IDE's DONE edit call) are
    noted, with the same bounds as the command table.
    """
    if (os.environ.get("MYCELIUM_ACTIVE_RECALL", "1").strip() != "1" or not isinstance(path, str) or
            not 0 < len(path) <= RECALL_COMMAND_MAX_CHARS or not os.path.isabs(path) or
            any(c in path for c in "\0\r\n")):
        return False
    table = recall_edits(state)
    entry = dict({"path": os.path.normpath(path)}, **(
        {"completed_ns": completed_ns} if _native_ns(completed_ns) else {}))
    if table.get(str(step)) == entry:
        return False
    table[str(step)] = entry
    for old in sorted(table, key=int)[:-RECALL_COMMANDS_MAX]:
        del table[old]
    return True


def _clean_user_prompt(raw):
    """Extract clean user prompt text from Antigravity IDE/App/CLI wrappers."""
    if not isinstance(raw, str):
        return ""
    match = _USER_REQUEST_RE.search(raw)
    text = match.group(1) if match else _ADDITIONAL_METADATA_RE.sub("", raw)
    return text.strip()[:4000]


def _extract_transcript_tool_error(record):
    """Extract compact command/tool failure text from a transcript record, if any."""
    exit_code = record.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        detail = (
            record.get("error")
            or record.get("stderr")
            or record.get("output")
            or record.get("content")
            or ""
        )
        text = f"Command exited with code {exit_code}."
        if isinstance(detail, str) and detail.strip():
            text += "\n" + detail.strip()
        return text[:2000]
    if record.get("type") in ("GENERIC", "RUN_COMMAND"):
        raw = record.get("content")
        host_exit = _host_exit_code(record)
        if isinstance(raw, str) and (host_exit not in (None, 0) or
                                     (host_exit is None and record.get("status") == "ERROR")):
            cleaned = _CLI_TIMESTAMP_RE.sub("", raw).strip()
            if cleaned:
                return cleaned[:2000]
    return ""


def transcript_records(path):
    safe_path(path, regular=True)
    with path.open("rb") as stream:
        length = stream.seek(0, 2)
        offset = max(0, length - MAX_TRANSCRIPT_BYTES)
        stream.seek(offset)
        if offset:
            stream.readline()  # Discard an incomplete leading record.
        content = stream.read(MAX_TRANSCRIPT_BYTES)
    records = []
    for line in content.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            raise ValueError("Native transcript contains an incomplete record")
        if not isinstance(record, dict) or not integer(record.get("step_index")):
            raise ValueError("Invalid native transcript step")
        # Never retain or reinterpret model reasoning as execution evidence.
        retained = {key: record[key] for key in
                    ("step_index", "source", "type", "status", "exit_code") if key in record}
        # A message this adapter injected (PreInvocation injectSteps), as the host recorded it:
        # EPHEMERAL_MESSAGE in the IDE and older Apps, SYSTEM_MESSAGE in App 2.36 and agy 1.5.25.
        # Its tokens acknowledge delivery, so a queued reminder is sent once, not on every
        # PreInvocation until Stop. Only the host's own SYSTEM_SDK records count: a model or
        # tool record that quotes a token proves nothing.
        if record.get("source") == "SYSTEM_SDK" and record.get("type") in INJECTED_RECORD_TYPES:
            retained["delivered_reminders"] = re.findall(
                r"\[Mycelium reminder ([A-Za-z0-9-]+)\]", str(record.get("content", "")))
        # Persistent context delivery (guidance, turn["context"], unresolved_commands):
        # ONLY host-authenticated SYSTEM_SDK SYSTEM_MESSAGE with status DONE and string content
        # stays in prompt history across invocations. Older hosts recording EPHEMERAL_MESSAGE
        # drop the injection after one model call and must keep receiving context every time;
        # model, user, tool, non-DONE, or malformed records never suppress delivery.
        if (record.get("source") == "SYSTEM_SDK" and record.get("type") == "SYSTEM_MESSAGE"
                and record.get("status") == "DONE" and isinstance(record.get("content"), str)):
            retained["delivered_context"] = re.findall(
                r"\[Mycelium context ([A-Za-z0-9_:-]+)\]", record["content"])
        if record.get("type") == "CHECKPOINT" and record.get("status") == "DONE":
            if "compaction" in str(record.get("content", ""))[:300].lower():
                retained["compaction"] = True
        if record.get("source") == "USER_EXPLICIT":
            raw_prompt = record.get("content") or record.get("text") or ""
            cleaned = _clean_user_prompt(raw_prompt)
            if cleaned:
                retained["user_prompt"] = cleaned
        tool_error = _extract_transcript_tool_error(record)
        exit_code = record.get("exit_code")
        host_exit = _host_exit_code(record)
        # A finished command step with exit 0 is a pass by the transcript's own contract:
        # an explicit integer exit_code (IDE RUN_COMMAND), or the host's own header line
        # (agy GENERIC records). Keep it so active recall can log the re-run as a pass.
        command_pass = (not tool_error and record.get("status") == "DONE" and (
            (record.get("type") == "RUN_COMMAND" and type(exit_code) is int and exit_code == 0) or
            host_exit == 0))
        if tool_error:
            retained["tool_error"] = tool_error
        if command_pass:
            retained["command_pass"] = True
            output = _command_output(record)
            if output:
                retained["pass_output"] = output
        if record.get("type") == "RUN_COMMAND" or host_exit is not None:
            retained["command_step"] = True  # a command ran; other tool errors are not recall failures
        if tool_error or command_pass:
            for meta_k in ("command", "cwd"):
                meta_v = record.get(meta_k)
                if isinstance(meta_v, str) and meta_v.strip():
                    retained[meta_k] = meta_v.strip()[:1000]
        records.append(retained)
    return records


def same_recall_command(a, b, cwd_a=None, cwd_b=None):
    """True when two retained commands have the same active-recall command identity.

    When both working directories are known they must match too: `pytest` in one
    subproject is not a re-run of `pytest` in its sibling.
    """
    if not isinstance(a, str) or not isinstance(b, str) or not a.strip() or not b.strip():
        return False
    if (isinstance(cwd_a, str) and cwd_a and isinstance(cwd_b, str) and cwd_b and
            os.path.normpath(cwd_a) != os.path.normpath(cwd_b)):
        return False
    try:
        import active_recall as _ar
        return _ar.command_identity(a) == _ar.command_identity(b)
    except Exception:
        return a.strip() == b.strip()


def hook_environment(host, plugin, *, batch=False):
    """Environment for a shared base hook run by this adapter."""
    # Strict capture makes a failed lineage extractor a nonzero hook outcome.
    env = dict(os.environ, MYCELIUM_HOOK_HOST=host, MYCELIUM_PLUGIN_ROOT=str(plugin),
               MYCELIUM_STRICT_CAPTURE="1")
    env.pop(ACTIVITY_BATCH_ENV, None)
    if batch:
        env[ACTIVITY_BATCH_ENV] = "1"
    # The shared hooks call plain `python3`; the installed package's shim runs
    # the interpreter selected at install time (or resolved at runtime for
    # portable Marketplace bundles). A source checkout has no shim.
    shim = Path(plugin) / HOOK_PYTHON
    if shim.is_file() and os.access(shim, os.X_OK):
        env["PATH"] = str(shim.parent) + os.pathsep + env.get("PATH", "")
    else:
        portable_shim = Path(plugin) / PORTABLE_HOOK_PYTHON
        if portable_shim.is_file() and os.access(portable_shim, os.X_OK):
            # Always pin child hooks to the running interpreter (sys.executable
            # preserves venv launcher spelling while bypassing cwd-sensitive
            # shims such as pyenv that a project's .python-version could divert).
            env["MYCELIUM_RESOLVED_PYTHON"] = sys.executable
            env["PATH"] = str(portable_shim.parent) + os.pathsep + env.get("PATH", "")
    return env


def run_hook(name, data, root, plugin, *, timeout=12, batch=False, last_stop=False, kill_group=False):
    host = active_host()
    env = hook_environment(host, plugin, batch=batch)
    # On the last allowed Stop a block cannot reach the agent, so the shared
    # Stop hook skips blocks that only explain (it publishes the fallback).
    env.pop(NO_CONTINUATION_ENV, None)
    if last_stop:
        env[NO_CONTINUATION_ENV] = "1"
    override = env.get("MYCELIUM_STATE_DIR")
    if override and Path(root, override).resolve() != (Path(root) / ".mycelium").resolve():
        # The adapter reads markers and receipts only under <root>/.mycelium.
        # Base hooks would keep state elsewhere, and dropping the override
        # instead would split the lifecycle lock from other hosts' sessions.
        raise RuntimeError("MYCELIUM_STATE_DIR is set, but the Antigravity adapter keeps lifecycle "
                           "state only in .mycelium/; unset it in the IDE, App or `agy` environment")
    script = plugin / "skills/core/hooks" / name
    marker = root / ".mycelium/run" / host / data["session_id"] / "active-session-log.tmp"
    had_marker = marker.is_file()
    if kill_group:
        # Its own process group, killed whole on timeout: a child left running
        # (the observer's Python) must not write after the adapter moved on.
        process = subprocess.Popen(["bash", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, cwd=root, env=env,
                                   start_new_session=True)
        try:
            stdout, stderr = process.communicate(json.dumps(data), timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            process.communicate()
            raise
        result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
    else:
        result = subprocess.run(["bash", str(script)], input=json.dumps(data), text=True,
                                capture_output=True, cwd=root, env=env, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{name} failed ({result.returncode}): {result.stderr[-1000:]}")
    decoded = json.loads(result.stdout) if result.stdout.strip() else {}
    if name == "mycelium-health.sh" and not marker.is_file():
        # The base hook exits 0 when it refuses to start (for example on a
        # symlink in the state tree); its stderr names the cause.
        detail = result.stderr.strip()[-1000:]
        raise RuntimeError("Base Mycelium did not establish an active lifecycle transaction" +
                           (f": {detail}" if detail else ""))
    if (name == "mycelium-stop-check.sh" and decoded.get("decision") != "block" and
            (not had_marker or not accepted_stop(root, data["session_id"], host))):
        raise RuntimeError("Base Mycelium did not confirm transaction finalization")
    return decoded


def stop_receipt_path(root, session_id, host=None):
    host = active_host(host)
    cid, separator, step = session_id.partition("-turn-")
    if not separator or not step.isdigit() or str(uuid.UUID(cid)) != cid:
        raise ValueError("Invalid native receipt identity")
    directory = ensure_safe_project_directory(root, f".mycelium/run/{host}/{session_id}", create=False)
    receipt = directory / "accepted-stop.json"
    ensure_safe_regular_file(receipt)
    return receipt


def record_accepted_stop(root, session_id, host=None):
    host = active_host(host)
    receipt = stop_receipt_path(root, session_id, host)
    atomic_write_text(receipt, json.dumps({"schema": 1, "host": host,
                      "session_id": session_id, "status": "accepted"}) + "\n",
                      root=root, default_mode=0o600)


def accepted_stop(root, session_id, host=None):
    host = active_host(host)
    receipt = stop_receipt_path(root, session_id, host)
    if not receipt.exists():
        return False
    if receipt.stat().st_size > 4096:
        raise ValueError("Invalid native finalization receipt")
    value = json.loads(receipt.read_text())
    if value != {"schema": 1, "host": host, "session_id": session_id, "status": "accepted"}:
        raise ValueError("Native finalization receipt identity mismatch")
    marker = receipt.parent / "active-session-log.tmp"
    ensure_safe_regular_file(marker)
    return not marker.exists()


def append_session_log(root, session_id, entry, host=None):
    """Append one entry to the active session log; False when no active log is available."""
    host = active_host(host)
    marker = root / ".mycelium/run" / host / session_id / "active-session-log.tmp"
    if not marker.is_file() or marker.is_symlink():
        return False
    lines = marker.read_text(encoding="utf-8").splitlines()
    log = Path(lines[0]) if lines else None
    try:  # every component from the project root down, without following a symlink
        log_dir = ensure_safe_project_directory(root, ".living/log", create=False)
    except ValueError:
        return False
    if (log is None or not log.is_absolute() or log.suffix != ".md" or not log_dir.is_dir() or
            os.path.realpath(log.parent) != str(log_dir)):
        return False
    target = log_dir / log.name  # written only through the validated directory
    ensure_safe_regular_file(target)
    if not target.is_file():
        return False
    descriptor = os.open(target, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
        stream.write(entry)
    return True


def append_unverified_provenance(root, session_id, label, steps, host=None):
    """Record unverified command provenance in the active session log (native state also keeps it).

    STEPS maps each step to its recorded reason; a step the host itself reported as not done
    gets its own line, so a host failure reads differently from missing evidence."""
    reported = "".join(f"- Step {step}: {steps[step]}\n" for step in sorted(steps, key=int)
                       if isinstance(steps, dict) and " the host reported as not done: " in str(steps[step]))
    return append_session_log(root, session_id, (
        f"\n### {time.strftime('%H:%M')} — Unverified command provenance ({label})\n"
        f"- Steps: {', '.join(sorted(steps, key=int))}\n" + reported +
        "- Mycelium could not verify where, how, or with what exit status these native command steps "
        "ran, or they were still running when the Stop allowance ended. No lineage was recorded for "
        "them; treat their outputs' provenance as unverified.\n"), host)


def append_undelivered_reminders(root, session_id, label, tokens, host=None):
    """Record post-action guidance that never reached the agent before the Stop allowance ended."""
    return append_session_log(root, session_id, (
        f"\n### {time.strftime('%H:%M')} — Undelivered post-action guidance ({label})\n"
        f"- Reminders: {', '.join(sorted(tokens))}\n"
        "- Mycelium queued post-action guidance for these native steps, but the Stop allowance ended "
        "before it reached the agent. Their session-log and living-layer follow-up may be incomplete.\n"), host)


def context(result):
    return result.get("hookSpecificOutput", {}).get("additionalContext", "") or result.get("systemMessage", "")


def preflight(root, cid):
    host = active_host()
    relative = f".mycelium/{host}/{cid}"
    directory = ensure_safe_project_directory(root, relative, create=False)
    ensure_safe_project_directory(root, f".mycelium/run/{host}", create=False)
    ensure_safe_project_directory(root, ".mycelium/locks", create=False)
    ensure_safe_regular_file(root / ".mycelium/plugin-root")
    ensure_safe_regular_file(directory / "native-state.json")
    return directory


def read_state(path, cid):
    if not path.exists():
        return {"schema": STATE_SCHEMA, "conversationId": cid, "turns": {}}
    if path.stat().st_size > MAX_STATE_BYTES:
        raise ValueError("Native state exceeded its safety bound; retained for inspection")
    state = json.loads(path.read_text())
    # A host without earlier releases has no legacy schema to adopt.
    schemas = {1, STATE_SCHEMA} if profile(active_host())["legacy_state"] else {STATE_SCHEMA}
    if (not isinstance(state, dict) or state.get("schema") not in schemas or
            isinstance(state.get("schema"), bool) or
            state.get("conversationId") != cid or not isinstance(state.get("turns"), dict) or
            ("last_compaction_step" in state and state["last_compaction_step"] is not None and not integer(state["last_compaction_step"]))):
        raise ValueError("Invalid native state; refusing to replace it")
    for key, turn in state["turns"].items():
        if (not key.isdigit() or not isinstance(turn, dict) or
                turn.get("status") not in {"active", "accepted", "incomplete"} or
                not isinstance(turn.get("actions"), dict) or
                not integer(turn.get("retries")) or not isinstance(turn.get("context"), list) or
                any(not isinstance(c, str) for c in turn["context"]) or
                any(value not in ("running", "done") for value in turn["actions"].values()) or
                not isinstance(turn.get("reminder", ""), str) or
                not isinstance(turn.get("reminder_id", ""), str) or
                not isinstance(turn.get("last_hook_error", ""), str) or
                not isinstance(turn.get("uncertain_cause", ""), str) or
                not isinstance(turn.get("uncertain"), bool) or
                ("active_recall_step" in turn and turn["active_recall_step"] is not None and not integer(turn["active_recall_step"])) or
                ("active_recall_err_step" in turn and turn["active_recall_err_step"] is not None and not integer(turn["active_recall_err_step"])) or
                ("active_recall_pass_step" in turn and turn["active_recall_pass_step"] is not None and not integer(turn["active_recall_pass_step"])) or
                ("lint_steps" in turn and (not isinstance(turn["lint_steps"], dict) or
                 any(not _valid_lint_step_key(k) or not integer(v) for k, v in turn["lint_steps"].items())))):
            raise ValueError("Invalid native work-cycle state")
        pending = turn.get("pending_commands", {})
        reminders = turn.setdefault("reminders", {})
        token_pattern = re.compile(re.escape(f"{cid}-turn-{key}-step-") + r"[0-9]+")
        if (not isinstance(reminders, dict) or any(
                not isinstance(token, str) or not token_pattern.fullmatch(token) or
                not isinstance(message, str) or not message
                for token, message in reminders.items())):
            raise ValueError("Invalid pending native reminders")
        # Additive schema-2 migration: preserve the one undelivered message
        # retained by earlier previews. Already overwritten messages cannot be
        # recovered or retroactively certified.
        old_message, old_token = turn.pop("reminder", ""), turn.pop("reminder_id", "")
        if bool(old_message) != bool(old_token) or (old_token and not token_pattern.fullmatch(old_token)):
            raise ValueError("Invalid legacy native reminder")
        if old_message:
            if old_token in reminders and reminders[old_token] != old_message:
                raise ValueError("Conflicting legacy native reminder")
            reminders[old_token] = old_message
        attempt = turn.get("stop_attempt")
        unresolved = turn.get("unresolved_commands", {})
        if (not isinstance(unresolved, dict) or any(
                not step.isdigit() or not isinstance(reason, str) or not reason or len(reason) > 2000
                for step, reason in unresolved.items())):
            raise ValueError("Invalid unresolved native command record")
        if (not isinstance(pending, dict) or any(
                not step.isdigit() or not isinstance(command, dict) or
                not isinstance(command.get("cwd"), str) or
                not isinstance(command.get("command"), str) or len(command["command"]) > 65536
                for step, command in pending.items())):
            raise ValueError("Invalid pending native command")
        if store_root() is not None:
            app_pending = turn.setdefault("app_pending", {})
            bindings = turn.setdefault("app_bindings", {})
            command_calls = turn.setdefault("app_command_calls", {})
            command_conflicts = turn.setdefault("app_command_conflicts", [])
            if (not isinstance(app_pending, dict) or not isinstance(bindings, dict) or
                    not isinstance(command_calls, dict) or not isinstance(command_conflicts, list) or any(
                    not step.isdigit() or not isinstance(binding, dict) or set(binding) != {"command", "call_id"} or
                    not isinstance(binding["command"], str) or len(binding["command"]) > 65536 or
                    not isinstance(binding["call_id"], str) or not 0 < len(binding["call_id"]) <= 256
                    for step, binding in app_pending.items()) or any(
                    not step.isdigit() or not isinstance(call, str) or not 0 < len(call) <= 256
                    for step, call in bindings.items()) or any(
                    not step.isdigit() or not isinstance(call, str) or not 0 < len(call) <= 256
                    for step, call in command_calls.items()) or any(
                    not isinstance(step, str) or not step.isdigit()
                    for step in command_conflicts)):
                raise ValueError("Invalid pending App command binding")
            recovery = turn.get("edit_recovery")
            if recovery is not None and (
                    not isinstance(recovery, dict) or
                    recovery.get("status") not in {"complete", "truncated", "unavailable", "deferred"} or
                    not isinstance(recovery.get("credited"), list) or
                    any(not integer(step) for step in recovery["credited"]) or
                    not isinstance(recovery.get("rejected"), dict) or len(recovery["rejected"]) > 64 or
                    not isinstance(recovery.get("reason"), str)):
                raise ValueError("Invalid native edit recovery record")
            turn.setdefault("unresolved_commands", {})
        if attempt is not None and (not isinstance(attempt, dict) or
                attempt.get("status") not in {"running", "blocked", "accepted"} or
                not integer(attempt.get("number"))):
            raise ValueError("Invalid native Stop attempt")
        root = path.parents[3]
        for command in pending.values():
            cwd = Path(command["cwd"])
            safe_path(cwd)
            if cwd != root and root not in cwd.parents:
                raise ValueError("Pending native command escapes its repository")
        stop_receipt_path(root, f"{cid}-turn-{key}")
        if state["schema"] == 1 and turn["status"] == "active":
            # Old previews could have permanently snapshotted RUNNING outputs.
            # Never certify that active history using the new completion rules.
            turn["reason"] = "Legacy active preview cycle requires inspection; start a fresh IDE conversation"
            turn["uncertain"] = True  # this migration is the known cause
            turn.setdefault("uncertain_cause", turn["reason"])
        turn.setdefault("pending_commands", {})
    if "stop_notices" in state:
        # Telemetry: a damaged queue is dropped or trimmed, never fatal.
        notices = state.pop("stop_notices")
        token_pattern = re.compile(re.escape(cid) + r"-turn-[0-9]{1,12}-lint-[0-9a-f]{8}")
        kept = ({token: message for token, message in notices.items()
                 if isinstance(token, str) and token_pattern.fullmatch(token) and
                 isinstance(message, str) and 0 < len(message) <= MAX_STOP_NOTICE_CHARS}
                if isinstance(notices, dict) else {})
        if kept:
            newest = sorted(kept, key=stop_notice_turn)[-MAX_STOP_NOTICES:]
            state["stop_notices"] = {token: kept[token] for token in newest}
    state["schema"] = STATE_SCHEMA
    return state


def stop_notice_token(cid, user_step, root):
    """The token of one work cycle's queued Stop notice for ROOT: ``<cid>-turn-<n>-lint-<root>``,
    the root a hash of its path, so one root's delivery never acknowledges another's notice."""
    digest = hashlib.sha256(os.fsencode(str(root))).hexdigest()[:8]
    return f"{cid}-turn-{user_step}-lint-{digest}"


def stop_notice_turn(token):
    """The user step a queued Stop notice token belongs to (validated: at most 12 digits)."""
    return int(token.rsplit("-turn-", 1)[1].split("-", 1)[0])


def expire_stop_notices(state, user_step):
    """At a Stop of work cycle USER_STEP, drop notices from earlier cycles: this cycle's
    PreInvocations were their delivery, so one the transcript never recorded is not re-sent on
    every call of every later turn (a host that stopped recording injections, say)."""
    notices = state.get("stop_notices")
    if not notices:
        return
    for token in [t for t in notices if stop_notice_turn(t) < user_step]:
        print(f"Mycelium Antigravity: Stop notice {token} expired unacknowledged", file=sys.stderr)
        del notices[token]
    if not notices:
        state.pop("stop_notices")


def acknowledge_stop_notices(state, records):
    """Drop queued Stop notices the host's own transcript records as injected."""
    notices = state.get("stop_notices")
    if not notices:
        return
    for record in records:
        for token in record.get("delivered_reminders", []):
            notices.pop(token, None)
    if not notices:
        state.pop("stop_notices")


def root_label(root, roots):
    """How to name ROOT beside a message of its own: nothing in a one-root workspace, its folder
    name when no other root shares it, else its whole path."""
    if len(roots) < 2:
        return ""
    names = [Path(r).name for r in roots]
    name = Path(root).name
    return name if name and names.count(name) == 1 else str(root)


def _extract_knowledge_map(root, max_chars=3000):
    """Read the bounded KNOWLEDGE SUMMARY cluster block from `.living/INDEX.md`, failing safe on symlinks."""
    living = Path(root) / ".living"
    index_path = living / "INDEX.md"
    try:
        if living.is_symlink() or not living.is_dir():
            return ""
        if index_path.is_symlink() or not index_path.is_file():
            return ""
        text = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    begin_marker = "<!-- BEGIN KNOWLEDGE SUMMARY -->"
    end_marker = "<!-- END KNOWLEDGE SUMMARY -->"
    start = text.find(begin_marker)
    if start < 0:
        return ""
    after = text[start + len(begin_marker):]
    end = after.find(end_marker)
    body = (after[:end] if end >= 0 else after).strip()
    if not body:
        return ""
    if max_chars > 0 and len(body) > max_chars:
        trim_note = "\n... [trimmed]"
        keep = max(0, max_chars - len(trim_note))
        body = body[:keep].rstrip() + trim_note
    return f"KNOWLEDGE MAP (re-injected after compaction; read .living/INDEX.md for full details):\n{body}"


def contained_root(raw, roots):
    """The most specific opted-in root containing an exact absolute path, else None."""
    if not isinstance(raw, str):
        return None
    path = Path(raw)
    try:
        safe_path(path)
    except (ValueError, OSError):
        return None
    for root in sorted(roots, key=lambda r: len(r.parts), reverse=True):
        if path == root or root in path.parents:
            return root
    return None


def app_tool(payload, roots):
    """Classify one App PostToolUse: (kind, target roots, read path).

    Only the observed shapes are supported (``read_file``/``Path`` is natively
    confirmed); any other or malformed shape is not tracked and no path is
    guessed. A supported ``run_command`` is settled later from the App's own
    step store (see antigravity_app_store); a command with any other shape, an
    unsupported flag, a native error, or a tool call that cannot be
    identified is unresolved in every opted-in root: neither the plugin cwd nor
    a mounted workspace proves where it ran. Edits are tracked only from typed
    native evidence.
    """
    call = payload.get("toolCall")
    name = call.get("name") if isinstance(call, dict) else None
    args = call.get("args") if isinstance(call, dict) else None
    if name == "read_file":
        raw = args.get("Path") if isinstance(args, dict) else None
        root = contained_root(raw, roots) if not payload.get("error") else None
        return ("read", [root], raw) if root else ("ignored", [], None)
    if name == "run_command" and isinstance(args, dict) and not payload.get("error"):
        if app_store.command_args_supported(args):
            # Where and how it ran is settled only by the App's own typed step record.
            return "command", list(roots), args["CommandLine"]
    if name == "run_command" or not isinstance(name, str):
        return "unresolved", list(roots), None
    if name in APP_EDITS and isinstance(args, dict) and isinstance(args.get("Path"), str) and not payload.get("error"):
        return "edit", list(roots), args["Path"]
    return "ignored", [], None


def target_root(payload, roots):
    call = payload.get("toolCall")
    if not isinstance(call, dict) or not isinstance(call.get("args"), dict):
        raise ValueError("This IDE profile requires PostToolUse.toolCall; no execution was inferred")
    args = call["args"]
    raw = args.get("Cwd") if call.get("name") == "run_command" else args.get("TargetFile", args.get("AbsolutePath"))
    if not isinstance(raw, str):
        return None
    path = Path(raw)
    safe_path(path)
    for root in sorted(roots, key=lambda r: len(r.parts), reverse=True):
        if path == root or root in path.parents:
            return root
    return None


def ide_targets(payload, roots):
    """The roots one IDE PostToolUse is handled in. An edit's: the root its exact spelling lies
    in (activity credit, as before) and every root its PreToolUse opened an interval in
    (``observed_edit_roots``), so a path through a link or an alias of the root closes the
    interval it opened instead of failing on the link. Any other call's: ``target_root``."""
    call = payload.get("toolCall")
    args = call.get("args") if isinstance(call, dict) else None
    raw = args.get("TargetFile") if isinstance(args, dict) and call.get("name") in EDITS else None
    if not isinstance(raw, str):
        return [target_root(payload, roots)]
    if not os.path.isabs(raw):
        raise ValueError("Antigravity paths must be absolute and contain no traversal")
    exact, observed = contained_root(raw, roots), observed_edit_roots(raw, roots)
    return [root for root in roots if root == exact or root in observed]


def edit_observation_recorded(root, host, session_id, step):
    """Whether an edit observation of this native step is already on record. A second one
    would hash the file again, later, when it may hold another call's bytes."""
    try:
        import io_observer
        state_dir = observer_state_dir(root)
        store = io_observer.observations_path(state_dir, host, session_id)
        if not io_observer._io_dir_chain_safe(state_dir / "io", store.parent):
            return False  # nothing trustworthy on record; the journal's `once` still guards
        observation = f"{host}:{observer_call_id(step)}"
        return any(record.get("observation_id") == observation and record.get("status") == "edit"
                   for record in io_observer._read_lines(store))
    except Exception:
        return False


def unposted_command_steps(root, session_id):
    """Native steps of this work cycle's run_command calls that got a PreToolUse and no Post.

    Read from the I/O observer's journal (open or expired intervals) and ``io/open/`` fallback
    markers (written when PreToolUse hit a journal lock timeout). Best effort: unreadable state
    yields none."""
    try:
        import io_observer
        state_dir = observer_state_dir(root)
        io_root = state_dir / "io"
        host = active_host()
        steps = set()
        journal = io_observer.journal_path(state_dir)
        if io_observer._io_dir_chain_safe(io_root, journal.parent) and journal.is_file() and not journal.is_symlink():
            for interval in io_observer._intervals(io_observer._journal_records(journal)).values():
                match = _OBSERVER_CALL.fullmatch(interval.call)
                if (match and interval.tool == "Bash" and interval.host == host and
                        interval.session == session_id and (interval.post_seq is None or interval.expired)):
                    steps.add(int(match.group(1)))
        marker_dir = io_root / "open" / io_observer._safe_component(host) / io_observer._safe_component(session_id)
        if io_observer._io_dir_chain_safe(io_root, marker_dir):
            for marker in os.scandir(marker_dir):
                if not marker.is_file(follow_symlinks=False):
                    continue
                data = io_observer._read_marker(marker.path)
                if not data or data.get("tool") != "Bash":
                    continue
                call = data.get("call") if isinstance(data.get("call"), str) else marker.name
                match = _OBSERVER_CALL.fullmatch(call)
                if match:
                    steps.add(int(match.group(1)))
        return sorted(steps)
    except Exception as exc:
        print(f"Mycelium Antigravity: unposted calls: {one_line(exc, 300)}", file=sys.stderr)
        return []


def open_foreground_command_intervals(root, session_id):
    """(steps, unknown_open) for non-background, non-agent intervals ``turn_end`` would close.

    Reads both ``journal.jsonl`` and ``io/open/<host>/<session>/`` (markers left by journal lock
    timeouts). ``Write`` intervals are edits (handled by Stop edit recovery). Any non-background,
    non-agent ``Bash`` interval yields its step index; any unreadable observer state or
    unidentifiable non-background open interval/marker that ``turn_end`` would remove sets
    ``unknown_open = True`` (fail closed so Stop does not close an interval that may still run).
    """
    try:
        import io_observer
        state_dir = observer_state_dir(root)
        io_root = state_dir / "io"
        if not os.path.lexists(io_root):
            return [], False
        if io_root.is_symlink() or not io_root.is_dir():
            return [], True
        host = active_host()
        steps = set()
        unknown_open = False
        journal = io_observer.journal_path(state_dir)
        if os.path.lexists(journal):
            if (not io_observer._io_dir_chain_safe(io_root, journal.parent)
                    or journal.is_symlink() or not journal.is_file()):
                return [], True
            for interval in io_observer._intervals(io_observer._journal_records(journal)).values():
                if (interval.post_seq is None and not interval.background and interval.agent is None
                        and interval.host == host and interval.session == session_id):
                    if interval.tool == "Write":
                        continue
                    match = _OBSERVER_CALL.fullmatch(interval.call) if interval.tool == "Bash" else None
                    if match:
                        steps.add(int(match.group(1)))
                    else:
                        unknown_open = True
        marker_dir = io_root / "open" / io_observer._safe_component(host) / io_observer._safe_component(session_id)
        if os.path.lexists(marker_dir):
            if not io_observer._io_dir_chain_safe(io_root, marker_dir):
                return sorted(steps), True
            for marker in os.scandir(marker_dir):
                if not marker.is_file(follow_symlinks=False):
                    continue
                data = io_observer._read_marker(marker.path)
                if data is None or data.get("background") or data.get("agent"):
                    continue
                tool = data.get("tool")
                if tool == "Write":
                    continue
                call = data.get("call") if isinstance(data.get("call"), str) else marker.name
                match = _OBSERVER_CALL.fullmatch(call) if tool == "Bash" else None
                if match:
                    steps.add(int(match.group(1)))
                else:
                    unknown_open = True
        return sorted(steps), unknown_open
    except Exception as exc:
        print(f"Mycelium Antigravity: open command intervals: {one_line(exc, 300)}", file=sys.stderr)
        return [], True


def observer_turn_end(root, session_id):
    """Close this work cycle's observer intervals that got no Post; best effort, never raises.

    Returns True only when closure is confirmed: the observer's turn end completed, or
    there is no observer state, so no interval is open. False (a lock timeout, an
    unsafe directory, any error) means intervals may still be open.
    """
    try:
        import io_observer
        state_dir = observer_state_dir(root)
        io_dir = state_dir / "io"
        if io_dir.is_symlink():
            return False
        if io_dir.is_dir():
            io_observer.turn_end(state_dir, host=active_host(), session=session_id)
        elif os.path.lexists(io_dir):
            return False
        return True
    except Exception as exc:
        print(f"Mycelium Antigravity: observer turn end: {one_line(exc, 300)}", file=sys.stderr)
        return False


def dispatch(event, payload, plugin_root=PLUGIN, host=HOST):
    host = resolve_host(payload, host)
    profile(host)
    token = _ACTIVE_HOST.set(host)
    try:
        return _dispatch(event, payload, plugin_root, host)
    finally:
        _ACTIVE_HOST.reset(token)


def run_stop_lint_summaries(jobs, deadline, cid=None):
    """Run the deferred auto-lint Stop summaries inside ``deadline`` and queue them for the user.

    Each job is ``(root, session_id, token, label)``: ``token`` names the work cycle's queued
    notice and ``label`` the root when the workspace has several. Called once every root's
    required Stop work is saved. Best effort: a summary that does not fit is skipped, never
    started, so the host's Stop timeout cannot cut a later write; a notice that cannot be
    queued is dropped (the findings are already logged as unresolved at Stop).
    """
    if not jobs:
        return
    try:
        import auto_lint as _al
    except Exception:
        return
    found = {}
    for root, sid, token, label in jobs:
        if deadline is not None and deadline - time.monotonic() < STOP_LINT_MIN_SECONDS:
            print("Mycelium auto-lint Stop summary skipped: no Stop time left; "
                  "its findings stay open for the next Stop", file=sys.stderr)
            break
        try:
            summary = (_al.record_stop_summary(root, sid, deadline=deadline) or {}).get(
                "summary_line") or ""
            if summary:
                if label:
                    summary = re.sub(r"^MYCELIUM AUTO-LINT SUMMARY:",
                                     lambda _m: f"MYCELIUM AUTO-LINT SUMMARY ({label}):", summary)
                print(summary, file=sys.stderr)
                found.setdefault((root, token), []).append(summary)
        except Exception:
            pass
    for (root, token), lines in found.items():
        try:
            queue_stop_notice(root, cid, token, "\n".join(lines), deadline)
        except Exception as exc:
            print(f"Mycelium auto-lint Stop summary not queued for the next turn: {one_line(exc, 300)}",
                  file=sys.stderr)


def queue_stop_notice(root, cid, token, lines, deadline):
    """Keep one work cycle's Stop notice in ROOT's native state for the next PreInvocation.

    Waits for the conversation lock no longer than STOP_NOTICE_LOCK_SECONDS, nor past the
    shared Stop ``deadline`` (one attempt when none is left). Raises on any failure; the
    caller drops the notice."""
    host = active_host()
    message = STOP_NOTICE.format(token=token, label=profile(host)["label"], lines=lines)
    if len(message) > MAX_STOP_NOTICE_CHARS:
        message = message[:MAX_STOP_NOTICE_CHARS - 3] + "..."
    timeout = STOP_NOTICE_LOCK_SECONDS
    if deadline is not None:
        timeout = max(0.0, min(timeout, deadline - time.monotonic()))
    directory = preflight(root, cid)
    with durable_lock(root, f"{profile(host)['lock']}-{cid}.lock", timeout=timeout):
        directory = preflight(root, cid)
        state = read_state(directory / "native-state.json", cid)
        notices = state.setdefault("stop_notices", {})
        notices[token] = message
        for old in sorted(notices, key=stop_notice_turn)[:-MAX_STOP_NOTICES]:
            del notices[old]
        text = json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n"
        if len(text.encode()) > MAX_STATE_BYTES:
            raise ValueError("Native state safety bound reached")
        atomic_write_text(directory / "native-state.json", text, root=root, default_mode=0o600)


def _dispatch(event, payload, plugin_root, host):
    if event not in EVENTS or not isinstance(payload, dict):
        raise ValueError("Unknown Antigravity event or malformed payload")
    native_store = profile(host)["store_root"]
    app_stop_deadline = (time.monotonic() + APP_STOP_BUDGET_SECONDS
                         if native_store is not None and event == "Stop" else None)
    startup_deadline = (time.monotonic() + STARTUP_BUDGET_SECONDS
                        if event == "PreInvocation" else None)
    cid = identity(payload)
    # Host proof precedes every workspace probe, state read, lock, or write.
    transcript = native_transcript(payload, cid, host)
    app = native_store is not None  # App-shaped tools; evidence from this host's own store
    label = profile(host)["label"]
    roots = roots_for(payload)
    if not roots:
        return {}
    # Preflight every mounted opted-in root before even creating a lock.
    directories = {root: preflight(root, cid) for root in roots}
    for root in roots:
        read_state(directories[root] / "native-state.json", cid)
    records = transcript_records(transcript)
    observed_turns = [r["step_index"] for r in records
                      if r.get("source") == "USER_EXPLICIT" and r.get("type") == "USER_INPUT"]
    boundary = payload.get("stepIdx") if event == "PostToolUse" else payload.get("initialNumSteps")
    if event == "Stop":
        boundary = max((r["step_index"] for r in records), default=-1)
    if not integer(boundary):
        raise ValueError("Missing native event step boundary")
    app_kind, app_read, evidence = None, None, {}

    def app_command(step, command):
        """Cached (kind, value) for one App command step; kind is pending, verified, not_done (the
        host's own row says this call did not finish) or unresolved (carrying any validated
        built-in ``run_command`` ``call_id`` when known, else ``None``)."""
        if (step, command) not in evidence:
            try:
                found = app_store.command(cid, step, command, root=native_store)
                root = contained_root(found["cwd"], roots)
                outcome = ("verified", dict(found, root=root)) if root and Path(found["cwd"]).is_dir() else \
                    ("unresolved", found.get("call_id"))
            except app_store.Pending as running:
                outcome = ("pending", running.call_id)
            except app_store.NotDone as not_done:  # this exact call, and the host says it did not finish
                outcome = ("not_done", {"call_id": not_done.call_id, "reason": str(not_done)[:300]})
            except app_store.Unverified as err:
                err_call = err.call_id if isinstance(getattr(err, "call_id", None), str) and err.call_id else None
                outcome = ("unresolved", err_call)
            evidence[(step, command)] = outcome
        return evidence[(step, command)]

    def app_edit(step, name, path):
        if ("edit", step) not in evidence:
            try:
                evidence[("edit", step)] = app_store.edit(cid, step, name, path, root=native_store)
            except app_store.UnrecognizedShape as error:
                evidence[("edit", step)] = None
                evidence[("edit-shape", step)] = str(error)[:200]
            except (app_store.Pending, app_store.Unverified):
                evidence[("edit", step)] = None
        return evidence[("edit", step)]

    def app_recovery(after, through):
        """One bounded Stop-time scan of committed native edits per exact range in this dispatch."""
        key = ("recovery", after, through)
        if key not in evidence:
            remaining = app_stop_deadline - time.monotonic()
            seconds = min(app_store.SCAN_SECONDS, remaining - APP_FINALIZE_RESERVE_SECONDS)
            if seconds <= 0:
                evidence[key] = {"status": "deferred", "edits": [], "rejected": {},
                                        "reason": "No time remained to scan native edits before finalization"}
            else:
                try:
                    evidence[key] = app_store.recover_edits(cid, after, through, seconds=seconds,
                                                            root=native_store)
                except app_store.Unverified as error:
                    evidence[key] = {"status": "unavailable", "edits": [], "rejected": {},
                                            "reason": str(error)[:200]}
        return evidence[key]

    if event == "PostToolUse" and app:
        app_kind, targets, app_read = app_tool(payload, roots)
    elif event == "PostToolUse":
        targets = ide_targets(payload, roots)
    # Cross-root command call_id bindings and conflicts for the same (user_step, step)
    # across mounted roots on PostToolUse, PreInvocation, and Stop, computed before
    # pending commands settle so no root settles or closes a step whose call_id
    # disagrees or conflicts with another mounted root.
    shared_command_calls = {}
    shared_command_conflicts = set()
    # A later root's receipt must not fail preflight after an earlier root starts.
    for root in roots:
        prior = read_state(directories[root] / "native-state.json", cid)
        candidates = [n for n in observed_turns + [int(k) for k in prior["turns"]] if n <= boundary]
        if candidates:
            prior_step = max(candidates)
            stop_receipt_path(root, f"{cid}-turn-{prior_step}")
            if app and event in ("PostToolUse", "PreInvocation", "Stop"):
                prior_turn = prior["turns"].get(str(prior_step))
                if isinstance(prior_turn, dict):
                    for step_key, c in (prior_turn.get("app_command_calls") or {}).items():
                        if step_key.isdigit() and isinstance(c, str) and c:
                            shared_command_calls.setdefault((prior_step, int(step_key)), set()).add(c)
                    for step_key, c in (prior_turn.get("app_bindings") or {}).items():
                        if step_key.isdigit() and isinstance(c, str) and c:
                            shared_command_calls.setdefault((prior_step, int(step_key)), set()).add(c)
                    for step_key, b in (prior_turn.get("app_pending") or {}).items():
                        c = b.get("call_id") if isinstance(b, dict) else None
                        if step_key.isdigit() and isinstance(c, str) and c:
                            shared_command_calls.setdefault((prior_step, int(step_key)), set()).add(c)
                    for step_key in prior_turn.get("app_command_conflicts") or ():
                        if isinstance(step_key, str) and step_key.isdigit():
                            shared_command_conflicts.add((prior_step, int(step_key)))
    for scope_key, call_set in shared_command_calls.items():
        if len(call_set) > 1:
            shared_command_conflicts.add(scope_key)
    injected, emitted_context_tokens, reasons = [], [], []
    # (root, session id, notice token, root label): lint Stop summaries, run after every root is saved
    stop_lint = []
    for root in roots:
        if event == "PostToolUse" and root not in targets:
            continue
        state_path = directories[root] / "native-state.json"
        # Validate persisted bytes before the first mutation, then revalidate
        # under the durable conversation lock before deriving new bytes. The
        # wait uses the shared bounded lock policy: a duplicate event must
        # outlast legitimate held hook work, and a real timeout still fails.
        read_state(state_path, cid)
        with durable_lock(root, f"{profile(host)['lock']}-{cid}.lock"):
            preflight(root, cid)
            state = read_state(state_path, cid)
            candidates = [n for n in observed_turns + [int(k) for k in state["turns"]] if n <= boundary]
            if not candidates:
                raise ValueError("No explicit native user-turn identity; no lifecycle was started")
            user_step = max(candidates)
            key = str(user_step)
            turn = state["turns"].get(key)
            if turn is None and event != "PreInvocation":
                continue  # Late delivery cannot create a transaction.
            session_id = f"{cid}-turn-{user_step}"
            data = {"cwd": str(root), "session_id": session_id, "source": "startup"}
            ensure_safe_project_directory(root, f".mycelium/run/{host}/{session_id}", create=False)
            stop_receipt_path(root, session_id)
            directory = ensure_safe_project_directory(root, directories[root].relative_to(root), create=True)

            def save():
                text = json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n"
                if len(text.encode()) > MAX_STATE_BYTES:
                    raise ValueError("Native state safety bound reached")
                atomic_write_text(directory / "native-state.json", text, root=root, default_mode=0o600)

            if turn is None:
                turn = {"status": "active", "actions": {}, "retries": 0, "context": [],
                        "uncertain": False, "pending_commands": {}, "reminders": {}}
                if app:
                    turn.update(unresolved_commands={}, app_pending={}, app_bindings={},
                                app_command_calls={}, app_command_conflicts=[])
                state["turns"][key] = turn
                turn["actions"]["startup"] = "running"
                save()
                try:
                    startup_timeout = (
                        min(STARTUP_TIMEOUT_SECONDS, max(1.0, startup_deadline - time.monotonic()))
                        if startup_deadline is not None
                        else STARTUP_TIMEOUT_SECONDS
                    )
                    result = run_hook(
                        "mycelium-health.sh",
                        data,
                        root,
                        plugin_root,
                        timeout=startup_timeout,
                        kill_group=True,
                    )
                except Exception as exc:
                    # As in apply_hooks: startup stays running and is never
                    # redispatched, but the retained state says why.
                    turn["last_hook_error"] = f"startup: {exc}"[-2000:]
                    mark_uncertain(turn, turn["last_hook_error"])
                    save_then_raise(save, exc)
                turn["actions"]["startup"] = "done"
                if context(result):
                    turn["context"].append(context(result))
                save()
            if turn["status"] != "active":
                continue
            if turn.get("stop_attempt", {}).get("status") == "running":
                if accepted_stop(root, session_id):
                    turn["stop_attempt"]["status"] = "accepted"
                    turn["status"] = "accepted"
                    if app:
                        turn["uncertain"] = False
                        turn.pop("uncertain_cause", None)
                    turn["context"] = []
                    turn.pop("lint_steps", None)
                    save()
                    continue
                mark_uncertain(turn, "Stop finalization: an earlier Stop check ended before "
                                     "recording whether it finalized this work cycle")
                save()
            running = sorted(action for action, value in turn["actions"].items() if value == "running")
            if running:
                # The process that ran these ended before recording an outcome.
                # Not a hook failure, so last_hook_error stays for real ones.
                mark_uncertain(turn, turn.get("last_hook_error") or (
                    ", ".join(running) + ": hook outcome was not recorded"))
                save()

            capture_deferred = []

            def capture_budget():
                """A capture hook's timeout inside a shared App Stop budget, or None to wait."""
                if app_stop_deadline is None:
                    return {}
                remaining = app_stop_deadline - time.monotonic() - APP_FINALIZE_RESERVE_SECONDS
                if remaining < APP_RECOVERY_BATCH_MIN_SECONDS:
                    return None
                return {"timeout": min(APP_RECOVERY_ACTION_SECONDS, remaining)}

            def apply_hooks(hooks, command_data, step_index):
                for hook in hooks:
                    action = f"{step_index}:{hook}"
                    if action in turn["actions"]:
                        continue
                    budget = capture_budget()
                    if budget is None:  # not journaled: a later Stop dispatches it once
                        capture_deferred.append(action)
                        return
                    turn["actions"][action] = "running"
                    save()
                    try:
                        result = run_hook(hook, command_data, root, plugin_root, **budget)
                    except Exception as exc:
                        # The action stays running: never redispatched, never
                        # accepted. Stop reports it until the bounded allowance ends.
                        turn["last_hook_error"] = f"{action}: {exc}"[-2000:]
                        mark_uncertain(turn, turn["last_hook_error"])
                        save_then_raise(save, exc)
                    turn["actions"][action] = "done"
                    reminder = context(result)
                    if reminder:
                        token = f"{cid}-turn-{user_step}-step-{step_index}"
                        if token in turn["reminders"]:
                            turn["reminders"][token] += "\n" + reminder
                        else:
                            turn["reminders"][token] = (
                                f"[Mycelium reminder {token}] Post-action guidance from native tool step {step_index}, "
                                "delivered at PreInvocation:\n" + reminder)
                    save()

            def is_call_reused(step_key, call_id):
                """True when ``call_id`` is already associated with a different step of this turn
                (verified binding, pending call, observed command call, or cross-root call)."""
                if not isinstance(call_id, str) or not call_id:
                    return False
                if any(c == call_id and s != step_key for s, c in turn.get("app_bindings", {}).items()):
                    return True
                if any(c == call_id and s != step_key for s, c in turn.get("app_command_calls", {}).items()):
                    return True
                if any(
                    isinstance(b, dict) and b.get("call_id") == call_id and s != step_key
                    for s, b in turn.get("app_pending", {}).items()
                ):
                    return True
                step_int = int(step_key)
                return any(
                    u == user_step and s != step_int and call_id in calls
                    for (u, s), calls in shared_command_calls.items()
                )

            def mark_command_conflict(step_key):
                """Durably mark ``step_key`` conflicted so no replacement row may settle or close it."""
                conflicts = turn.setdefault("app_command_conflicts", [])
                if step_key not in conflicts:
                    conflicts.append(step_key)
                    conflicts.sort(key=int)
                shared_command_conflicts.add((user_step, int(step_key)))

            def resolve_command_identity(step_key, expected_call=None):
                """Authoritative (bound_call, conflicted) for ``step_key`` across this turn and mounted roots."""
                step_int = int(step_key)
                known_calls = set(shared_command_calls.get((user_step, step_int), ()))
                for candidate in (
                    turn.get("app_command_calls", {}).get(step_key),
                    turn.get("app_bindings", {}).get(step_key),
                    (turn.get("app_pending", {}).get(step_key) or {}).get("call_id"),
                    expected_call,
                ):
                    if isinstance(candidate, str) and candidate:
                        known_calls.add(candidate)
                conflicted = (
                    step_key in turn.get("app_command_conflicts", [])
                    or (user_step, step_int) in shared_command_conflicts
                    or len(known_calls) > 1
                )
                if conflicted:
                    return None, True
                return (next(iter(known_calls)) if known_calls else None), False

            def note_error_run_command_call_id(step):
                """Best-effort native call_id extraction for an error-bearing run_command PostToolUse."""
                step_key = str(step)
                bound, conflicted = resolve_command_identity(step_key)
                if conflicted:
                    mark_command_conflict(step_key)
                    return
                if isinstance(bound, str) and 0 < len(bound) <= 256:
                    turn.setdefault("app_command_calls", {}).setdefault(step_key, bound)
                    shared_command_calls.setdefault((user_step, step), set()).add(bound)
                cache_key = ("error-call-id", step)
                if cache_key not in evidence:
                    observed = {}
                    try:
                        app_store.unposted_command_states(
                            cid, [step], root=native_store,
                            deadline=time.monotonic() + min(APP_UNPOSTED_LOOKUP_SECONDS, 1.5),
                            observed_calls=observed,
                        )
                    except Exception:
                        pass
                    evidence[cache_key] = observed.get(step)
                obs_call = evidence[cache_key]
                if isinstance(obs_call, str) and 0 < len(obs_call) <= 256:
                    if is_call_reused(step_key, obs_call) or (bound and obs_call != bound):
                        mark_command_conflict(step_key)
                    else:
                        turn.setdefault("app_command_calls", {}).setdefault(step_key, obs_call)
                        shared_command_calls.setdefault((user_step, step), set()).add(
                            turn["app_command_calls"][step_key]
                        )

            def settle_app_command(step_key, command, expected_call=None):
                """Bind one App command step to its exact native call, once, or leave it unresolved."""
                unresolved, pending, bindings = (turn["unresolved_commands"], turn["app_pending"],
                                                 turn["app_bindings"])
                command_calls = turn.setdefault("app_command_calls", {})
                bound, conflicted = resolve_command_identity(step_key, expected_call)
                if conflicted:
                    mark_command_conflict(step_key)
                    pending.pop(step_key, None)
                    unresolved.setdefault(step_key, UNRESOLVED_TEMPLATE.format(label=label))
                    save()
                    return
                kind, value = app_command(int(step_key), command)
                call = (
                    value if kind in ("pending", "unresolved") and isinstance(value, str) and value
                    else value["call_id"] if kind in ("verified", "not_done")
                    else None
                )
                reused = is_call_reused(step_key, call)
                stale = kind == "verified" and value["source_step"] < user_step
                if reused:
                    mark_command_conflict(step_key)
                # Preserve the earliest native call_id observed for this step (never
                # overwritten by a replacement row), even if the step is already
                # unresolved or rejected for execution provenance (e.g. timed_out).
                first_call = (
                    bound if isinstance(bound, str) and 0 < len(bound) <= 256
                    else call if isinstance(call, str) and 0 < len(call) <= 256 and not reused and not stale
                    else None
                )
                if first_call is not None:
                    command_calls.setdefault(step_key, first_call)
                    shared_command_calls.setdefault((user_step, int(step_key)), set()).add(
                        command_calls[step_key]
                    )
                if step_key in unresolved:  # historical unresolved state is never upgraded
                    pending.pop(step_key, None)
                    save()
                    return
                if kind in ("unresolved", "not_done") or (bound and call != bound) or reused or stale:
                    pending.pop(step_key, None)
                    # The host's reason only for the exact call this step is (or was) bound to.
                    reported = kind == "not_done" and not reused and (not bound or call == bound)
                    unresolved[step_key] = (HOST_NOT_DONE_TEMPLATE.format(label=label, reason=value["reason"])
                                            if reported else UNRESOLVED_TEMPLATE.format(label=label))
                    save()
                elif kind == "pending":
                    pending[step_key] = {"command": command, "call_id": call}
                    save()
                else:
                    # Bind first and keep the pending entry until every capture action
                    # is journaled, so an interruption here is retried, never dropped.
                    bindings[step_key] = call
                    if value["root"] == root and recall_active():
                        note_recall_command(state, step_key, command, value["cwd"], value.get("started_ns"))
                    save()
                    hooks = ["mycelium-data-tracker.sh", "mycelium-post-action.sh"]
                    if value["root"] == root:
                        apply_hooks(hooks, dict(data, cwd=value["cwd"], tool_name="Bash",
                                                tool_use_id=observer_call_id(int(step_key)),
                                                tool_input={"command": command},
                                                tool_response={"exit_code": value["exit_code"]}), int(step_key))
                    if value["root"] != root or all(f"{step_key}:{h}" in turn["actions"] for h in hooks):
                        pending.pop(step_key, None)
                        save()

            def record_unposted_commands():
                """Check unposted run_command calls and open foreground command intervals at Stop.

                Two distinct concerns share one store snapshot:
                1. Recording the host's definite NotDone reason in ``unresolved_commands`` for
                   commands not already accounted for in this turn.
                2. Checking liveness for every still-open non-background, non-agent ``Bash``
                   observer interval (both journal intervals and ``io/open/`` fallback markers),
                   even if already listed in ``unresolved_commands``. Returns True whenever any
                   open command interval is not proven terminal (or observer state is unreadable
                   or holds an unidentifiable non-background marker), so Stop skips
                   ``observer_turn_end`` instead of closing an interval that may still be writing.
                """
                known = (set(turn["unresolved_commands"]) | set(turn["app_pending"]) | set(turn["app_bindings"])
                         | {a.split(":", 1)[0] for a in turn["actions"]})
                record_steps = [step for step in unposted_command_steps(root, session_id)
                                if str(step) not in known and step > user_step]
                open_steps, unknown_open = open_foreground_command_intervals(root, session_id)
                all_steps = sorted(set(record_steps) | set(open_steps))
                command_calls = turn.setdefault("app_command_calls", {})
                expected_calls = {}
                conflicted_steps = set()
                changed = False
                for step in all_steps:
                    step_key = str(step)
                    expected, conflicted = resolve_command_identity(step_key)
                    if conflicted:
                        conflicted_steps.add(step)
                        if step_key not in turn.get("app_command_conflicts", []):
                            mark_command_conflict(step_key)
                            changed = True
                    elif expected is not None:
                        expected_calls[step] = expected
                        shared_command_calls.setdefault((user_step, step), set()).add(expected)
                        if 0 < len(expected) <= 256 and step_key not in command_calls:
                            command_calls[step_key] = expected
                            changed = True
                query_steps = [step for step in all_steps if step not in conflicted_steps]
                wanted = [step for step in query_steps
                          if ("unposted", step, expected_calls.get(step)) not in evidence]
                if wanted:
                    # One snapshot for every step (and every root) of this dispatch, inside the
                    # shared Stop budget: each snapshot copies the whole store and its WAL.
                    lookup_deadline = min(time.monotonic() + APP_UNPOSTED_LOOKUP_SECONDS,
                                          app_stop_deadline - APP_FINALIZE_RESERVE_SECONDS
                                          - app_store.SCAN_SECONDS - APP_RECOVERY_BATCH_MIN_SECONDS)
                    wanted_expected = {step: expected_calls[step] for step in wanted if step in expected_calls}
                    observed_calls = {}
                    found, active = app_store.unposted_command_states(
                        cid, wanted, root=native_store, deadline=lookup_deadline,
                        expected_calls=wanted_expected or None,
                        observed_calls=observed_calls,
                    )
                    for step in wanted:
                        obs_call = observed_calls.get(step)
                        entry = (found.get(step), step in active, obs_call)
                        evidence[("unposted", step, expected_calls.get(step))] = entry
                        if expected_calls.get(step) is None and isinstance(obs_call, str) and obs_call:
                            evidence[("unposted", step, obs_call)] = entry
                for step in query_steps:
                    not_done, _, obs_call = evidence[("unposted", step, expected_calls.get(step))]
                    step_key = str(step)
                    reused = is_call_reused(step_key, obs_call)
                    if reused:
                        conflicted_steps.add(step)
                        mark_command_conflict(step_key)
                        changed = True
                    elif (isinstance(obs_call, str) and 0 < len(obs_call) <= 256
                            and step_key not in command_calls):
                        command_calls[step_key] = obs_call
                        shared_command_calls.setdefault((user_step, step), set()).add(obs_call)
                        changed = True
                    if not reused and step in record_steps and not_done is not None:
                        turn["unresolved_commands"][step_key] = HOST_NOT_DONE_TEMPLATE.format(
                            label=label, reason=str(not_done)[:300])
                        changed = True
                if changed:
                    save()
                return unknown_open or any(
                    step in conflicted_steps
                    or evidence[("unposted", step, expected_calls.get(step))][1]
                    for step in open_steps
                )

            def record_unverified_provenance():
                """Record, once, every unresolved command not yet in unverified provenance."""
                record = turn.setdefault("unverified_provenance", {})
                unverified = {k: v for k, v in turn.get("unresolved_commands", {}).items() if k not in record}
                if unverified:
                    # No agent action can settle these, so they never hold Stop: record them explicitly.
                    append_unverified_provenance(root, session_id, profile(host)["label"], unverified)
                    record.update(unverified)
                    save()

            def edit_observed(step_index):
                return edit_observation_recorded(root, host, session_id, step_index)

            def recall_active():
                """Active recall is on (environment) and this root has not opted out."""
                if ("recall-active", str(root)) not in evidence:
                    on = os.environ.get("MYCELIUM_ACTIVE_RECALL", "1").strip() == "1"
                    if on:
                        try:
                            import active_recall as _ar
                            on = not _ar.repo_opted_out(root)
                        except Exception:
                            on = False
                    evidence[("recall-active", str(root))] = on
                return evidence[("recall-active", str(root))]

            def remember_edit(step_index, path, completed_ns=None):
                """Note one verified, successful edit of this root for active recall (with its native
                completion time, where the host's step store gives one)."""
                try:
                    if recall_active() and contained_root(path, roots) == root and \
                            note_recall_edit(state, step_index, path, completed_ns):
                        save()
                except Exception:
                    pass  # recall bookkeeping never breaks the lifecycle

            def observe_edit(step_index, path, timeout=12, expected_sha256=None, bytes_unknown=False,
                             single_path=False):
                """Close a successful edit's observer interval (opened by PreToolUse) with its
                edit observation. At most once per step, and never a lifecycle failure: an
                observation that cannot be made leaves the interval open until turn end."""
                action = f"{step_index}:io-observer"
                if action in turn["actions"]:
                    return
                if step_index <= turn.get("observer_ended_through", -1):
                    # An earlier Stop already closed this call's interval as turn-ended;
                    # an edit observation now would credit it with whatever later calls
                    # wrote to the file, with no overlap recorded after that expiry.
                    return
                turn["actions"][action] = "done"
                save()
                if edit_observed(step_index):
                    return  # a later call's PreToolUse already closed it (close_settled_app_edits)
                try:
                    run_hook("mycelium-io-observer.sh", dict(
                        data, hook_event_name="PostToolUse", tool_name="Write",
                        tool_use_id=observer_call_id(step_index), tool_input={"file_path": path},
                        # Callers pass only edits whose success the native record already
                        # proved (a DONE step without error, or a typed App FileEdit).
                        tool_response=dict({"success": True, "exit_code": 0}, **(
                            {"mycelium_expected_sha256": expected_sha256} if expected_sha256 else {}), **(
                            {"mycelium_bytes_unknown": True} if bytes_unknown else {}), **(
                            # A verified App write_file/edit_file changes only its one Path.
                            {"mycelium_single_path_edit": True} if single_path else {}))),
                        root, plugin_root, timeout=timeout, kill_group=True)
                except Exception as exc:
                    print(f"Mycelium Antigravity: edit observation for step {step_index}: "
                          f"{one_line(exc, 300)}", file=sys.stderr)

            def auto_lint_opted_in(ext=None):
                """Whether this root opted in to auto-lint (for `ext`, or any type) in .living/linters.json."""
                try:
                    import auto_lint as _al
                    return _al.linter_opted_in(root, ext)
                except Exception:
                    return False

            def lint_edit(step_index, path):
                """Run diff-scoped scilintr best-effort on edited Python/R files; never blocks Stop."""
                if Path(path).suffix not in {".py", ".R", ".r"}:
                    return
                if os.environ.get("MYCELIUM_AUTO_LINT", "1").strip() != "1":
                    return
                if not auto_lint_opted_in(Path(path).suffix):
                    return  # no bash and Python start in a repository that has not opted in
                action = f"{step_index}:auto-lint"
                if action in turn["actions"]:
                    return
                lint_timeout = LINT_EDIT_TIMEOUT_SECONDS
                if (startup_deadline is not None
                        and startup_deadline - time.monotonic() < lint_timeout):
                    # Advisory work inside the shared PreInvocation budget: start a run only
                    # with its full allowance, since the action is marked done before it
                    # runs and a run cut short would never be retried. Not marked: a later
                    # PreInvocation lints this edit.
                    return
                turn["actions"][action] = "done"
                save()
                try:
                    # In a workspace with several roots the same relative path can be in each,
                    # so each advisory header names its root.
                    label = root_label(root, roots)
                    prefixes = ()
                    try:
                        relative = Path(path).relative_to(root).as_posix()
                        # Every header this root's advisory for the file can have had, so it
                        # is replaced across a change of label (roots added or removed).
                        prefixes = tuple(dict.fromkeys(
                            f"MYCELIUM AUTO-LINT (scilintr — {name}{relative}):"
                            for name in ("", f"{root.name}: ", f"{root}: ")))
                    except ValueError:
                        pass
                    result = run_hook(
                        "mycelium-auto-lint.sh",
                        dict(
                            data,
                            session_id=cid,
                            hook_event_name="PostToolUse",
                            tool_name="Write",
                            tool_input={"file_path": path},
                            tool_response={"success": True},
                        ),
                        root,
                        plugin_root,
                        timeout=lint_timeout,
                        kill_group=True,
                    )
                    advisory = context(result)
                    if advisory and label:
                        advisory = re.sub(r"^MYCELIUM AUTO-LINT \(scilintr — ",
                                          lambda _m: f"MYCELIUM AUTO-LINT (scilintr — {label}: ",
                                          advisory, flags=re.MULTILINE)
                    changed = False
                    lint_steps = turn.get("lint_steps")
                    if prefixes:
                        filtered = [c for c in turn["context"] if not c.startswith(prefixes)]
                        if len(filtered) != len(turn["context"]):
                            turn["context"] = filtered
                            changed = True
                        if lint_steps:
                            for old_key in [k for k in lint_steps if k in prefixes]:
                                del lint_steps[old_key]
                                changed = True
                    if advisory and advisory not in turn["context"]:
                        turn["context"].append(advisory)
                        changed = True
                    if advisory:
                        lint_key = next(
                            (p for p in prefixes if advisory.startswith(p)),
                            _lint_advisory_header(advisory),
                        )
                        if lint_key and (turn.get("lint_steps") or {}).get(lint_key) != step_index:
                            turn.setdefault("lint_steps", {})[lint_key] = step_index
                            changed = True
                    if changed:
                        save()
                except Exception as exc:
                    print(
                        f"Mycelium Antigravity: auto-lint for step {step_index}: "
                        f"{one_line(exc, 300)}",
                        file=sys.stderr,
                    )

            def edit_relative(found, step_index):
                """One verified native edit's path relative to this root, or None if not this root's."""
                if found["source_step"] != step_index or step_index <= user_step:
                    return None
                if contained_root(found["path"], roots) != root:
                    return None
                return Path(found["path"]).relative_to(root)

            def edit_target(found, step_index):
                """Whether one verified native edit earns activity credit in this root."""
                relative = edit_relative(found, step_index)
                return relative is not None and earns_activity(root, relative)

            def observed_target(found, step_index):
                """(path to name, direct) for one verified native edit observed in this root, else
                None: placed as its PreToolUse placed it (``observed_edit_roots``)."""
                if found["source_step"] != step_index or step_index <= user_step:
                    return None
                return observed_edit_roots(found["path"], roots).get(root)

            def credit_app_edit(found, step_index):
                """Direct-callback activity credit (one durable action key per step) and observation."""
                relative = edit_relative(found, step_index)
                if relative is not None:
                    remember_edit(step_index, found["path"], found.get("completed_ns"))
                    if earns_activity(root, relative):
                        apply_hooks([ACTIVITY_HOOK],
                                    dict(data, tool_name="Write", tool_input={"file_path": found["path"]},
                                         tool_response={"success": True}), step_index)
                target = observed_target(found, step_index)
                if target is not None:
                    # Only a direct path may vouch for other paths or be hashed.
                    observe_edit(step_index, target[0], single_path=target[1], bytes_unknown=not target[1])
                if relative is not None and not edit_unobserved(root, relative):
                    lint_edit(step_index, found["path"])  # as `edit_target` lints it: exact spelling

            def recover_app_edits(scan):
                """One shared-tracker batch for this root's verified, not yet recorded native edits.

                Returns (status, reason, newly credited steps, extra rejections). All new
                keys become running in one write before the tracker starts and done in one
                write only after its exact acknowledgement; otherwise they stay running and
                are never redispatched.
                """
                selected, rejected = [], {}
                for found in scan["edits"]:
                    step = found["step"]
                    if not edit_target(found, step) or f"{step}:{ACTIVITY_HOOK}" in turn["actions"]:
                        continue
                    path = found["path"]
                    if tracker_ignores(Path(path).relative_to(root).as_posix()):
                        continue  # verified, but the shared tracker records no activity for it
                    if any(c in path for c in "\0\r\n") or len(path) > 4096 or os.path.realpath(path) != path:
                        rejected[str(step)] = "native edit path is not representable for activity tracking"
                        continue
                    try:
                        path.encode("utf-8")
                    except UnicodeEncodeError:
                        rejected[str(step)] = "native edit path is not valid UTF-8"
                        continue
                    selected.append((step, path))
                if not selected:
                    return scan["status"], scan.get("reason", ""), [], rejected
                remaining = app_stop_deadline - time.monotonic() - APP_FINALIZE_RESERVE_SECONDS
                if remaining < APP_RECOVERY_BATCH_MIN_SECONDS:
                    return "deferred", "No time remained to record recovered native edit activity", [], rejected
                unique = list(dict.fromkeys(path for _, path in selected))
                paths, size = [], 0
                for path in unique[:256]:  # the tracker's batch bounds; the rest waits, reported truncated
                    size += len(path.encode("utf-8")) + 1
                    if size > 256 * 1024:
                        break
                    paths.append(path)
                capped = len(unique) > len(paths)
                steps = [step for step, path in selected if path in paths]
                digest = hashlib.sha256("\n".join(paths).encode("utf-8")).hexdigest()
                batch = {"id": f"{session_id}-recovery-{min(steps)}-{max(steps)}-{digest[:16]}",
                         "count": len(paths), "sha256": digest}
                for step in steps:
                    turn["actions"][f"{step}:{ACTIVITY_HOOK}"] = "running"
                save()
                try:
                    result = run_hook(ACTIVITY_HOOK, dict(
                        data, tool_name="Write", tool_input={"file_paths": paths}, tool_response={"success": True},
                        mycelium_activity_batch=batch), root, plugin_root,
                        timeout=min(APP_RECOVERY_ACTION_SECONDS, remaining), batch=True)
                    if result != {"mycelium_activity_batch": dict(batch, status="recorded")}:
                        raise RuntimeError("missing or malformed batch acknowledgement")
                except Exception as exc:
                    turn["last_hook_error"] = (f"recovery batch {batch['id']} (steps "
                                               f"{', '.join(map(str, steps))}): {exc}")[-2000:]
                    mark_uncertain(turn, turn["last_hook_error"])
                    save()
                    return scan["status"], scan.get("reason", ""), [], rejected
                for step in steps:
                    turn["actions"][f"{step}:{ACTIVITY_HOOK}"] = "done"
                # Durable before any optional work: a kill during the edit observations
                # must not leave these acknowledged steps `running` (held as uncertain).
                save()
                return ("truncated" if capped else scan["status"]), scan.get("reason", ""), steps, rejected

            def observe_recovered_edits(scan):
                """Edit observations for verified edits that only Stop recovery credited.

                The App can deliver an edit's PostToolUse while its step row is still
                running, so the callback credits nothing and recovery credits it at Stop.
                Its PreToolUse interval must still close with an edit observation: an
                expired interval leaves every other write of the turn coverage-unproven.
                The App's write_file and edit_file change only their one verified,
                canonical Path, so the observation vouches for every other path. Its own
                bytes are observed at Stop, when the file may hold a later call's bytes:
                only a `write_file` whose file still holds exactly its Content is hashed
                (the observer re-checks that digest); any other edit is recorded as a
                write of the path with its bytes unknown. Only edits with recorded
                activity (or that earn none: tracker-ignored or protected paths, which
                the callback observes too) qualify. Optional work: it runs only in the Stop's last root, so no later
                root's required recovery waits on it, and only within the budget left
                before finalization.
                """
                if root != roots[-1]:
                    return
                for found in scan["edits"]:
                    step, path = found["step"], found["path"]
                    target = observed_target(found, step)
                    if target is None or f"{step}:io-observer" in turn["actions"]:
                        continue
                    named, direct = target
                    if any(c in path + named for c in "\0\r\n") or edit_observed(step):
                        continue
                    if direct:
                        # An indirect edit earns no credit by design, so it never waits for one.
                        relative = Path(path).relative_to(root)
                        credited = turn["actions"].get(f"{step}:{ACTIVITY_HOOK}") == "done"
                        if not credited and earns_activity(root, relative):
                            continue
                    spare = app_stop_deadline - time.monotonic() - APP_FINALIZE_RESERVE_SECONDS
                    if spare < APP_RECOVERY_OBSERVE_MIN_SECONDS:
                        return  # the rest close as turn-ended, never as a guessed edit
                    digest = found.get("content_sha256") if direct else None
                    # The probe ends with one observation's minimum to spare beyond the
                    # observation's own, so a probe that overshoots its deadline a little
                    # still leaves the edit observed (with its bytes unknown).
                    probe_deadline = (app_stop_deadline - APP_FINALIZE_RESERVE_SECONDS
                                      - 2 * APP_RECOVERY_OBSERVE_MIN_SECONDS)
                    proven = bool(digest) and file_sha256(path, deadline=probe_deadline) == digest
                    spare = app_stop_deadline - time.monotonic() - APP_FINALIZE_RESERVE_SECONDS
                    if spare < APP_RECOVERY_OBSERVE_MIN_SECONDS:
                        return  # hashing used the allowance; finalization keeps its reserve
                    observe_edit(step, named, timeout=min(APP_RECOVERY_ACTION_SECONDS, spare),
                                 expected_sha256=digest if proven else None, bytes_unknown=not proven,
                                 single_path=direct)

            def complete_commands():
                for step_key, command in list(turn["pending_commands"].items()):
                    step_index = int(step_key)
                    step = next((r for r in records if r["step_index"] == step_index), {})
                    if step_index > boundary or step.get("type") != "RUN_COMMAND" or step.get("status") != "DONE":
                        continue
                    command_root = target_root({"toolCall": {"name": "run_command", "args": {
                        "Cwd": command["cwd"]}}}, roots)
                    if command_root != root:
                        raise ValueError("Pending command no longer belongs to its native root")
                    exit_code = step.get("exit_code")
                    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                        exit_code = None
                    command_data = dict(data, cwd=command["cwd"], tool_name="Bash",
                                        tool_use_id=observer_call_id(step_index),
                                        tool_input={"command": command["command"]},
                                        tool_response={"exit_code": exit_code})
                    hooks = ["mycelium-data-tracker.sh", "mycelium-post-action.sh"]
                    apply_hooks(hooks, command_data, step_index)
                    if all(turn["actions"].get(f"{step_index}:{hook}") == "done" for hook in hooks):
                        del turn["pending_commands"][step_key]
                        save()

            def recall_entry(rec):
                return recall_commands(state).get(str(rec["step_index"])) or {}

            def rec_command(rec):
                """The step's command: the adapter's own record of it, else the transcript's field."""
                return recall_entry(rec).get("command") or rec.get("command")

            def rec_cwd(rec):
                return recall_entry(rec).get("cwd") or rec.get("cwd")

            def is_command(rec):
                """A command ran at this step (a read or edit tool error is not a recall failure)."""
                return bool(rec.get("command_step") or recall_entry(rec))

            def recall_cwd(rec):
                """The step's own directory when it is inside this root, else the root."""
                cwd = rec_cwd(rec)
                return cwd if cwd and contained_root(cwd, roots) == root else str(root)

            def same_run(a, b):
                return same_recall_command(rec_command(a), rec_command(b), rec_cwd(a), rec_cwd(b))

            def failed_before(rec):
                """True when an earlier retained failure ran exactly this command in the same directory."""
                return any(int(r["step_index"]) < int(rec["step_index"]) and r.get("tool_error") and
                           is_command(r) and same_run(r, rec) for r in records)

            def recall_failure(rec):
                """A command failure recall tracks for this root (the step's own cwd, if known, is here)."""
                return bool(rec.get("tool_error") and is_command(rec) and (
                    not rec_cwd(rec) or contained_root(rec_cwd(rec), roots) in (None, root)))

            def recall_cursor(key):
                """One recall cursor of this work cycle (the highest step of a kind offered), or None."""
                value = turn.get(key)
                return value if integer(value) else None

            def advance_cursor(key, step):
                # The result floor is fixed from the state before any cursor moves: set from
                # the moved cursor, the first offered result would close every earlier command
                # still running (an async run whose failure comes later).
                if not integer(turn.get("active_recall_result_floor")):
                    turn["active_recall_result_floor"] = result_floor()
                turn[key] = max(step, recall_cursor(key) if recall_cursor(key) is not None else step)

            def recall_mark():
                """The highest step of this work cycle already offered to recall, of any kind.

                No edit at or below it is ever forwarded: recall would see it out of order, and
                an edit verified only later must never land between a failure and its re-run.
                A command's own result is tracked by its step instead (`result_offered`).
                """
                return max([user_step] + [c for c in (recall_cursor(key) for key in (
                    "active_recall_edit_step", "active_recall_pass_step", "active_recall_err_step"))
                    if c is not None])

            def result_floor():
                """Steps at or below this have had their command results offered (or never will)."""
                floor = turn.get("active_recall_result_floor")
                if integer(floor):
                    return floor
                # A work cycle begun before results were tracked: its cursors stand in.
                return max([user_step] + [c for c in (recall_cursor("active_recall_err_step"),
                                                      recall_cursor("active_recall_pass_step")) if c is not None])

            def result_steps():
                steps = turn.get("active_recall_result_steps")
                return {s for s in steps if integer(s)} if isinstance(steps, list) else set()

            def result_offered(step):
                """Whether this command step's own final result already reached recall.

                Tracked per step, not by the mark: a command still running when a later step
                was offered (an async run) must still have its failure looked up when it ends.
                """
                return step <= result_floor() or step in result_steps()

            def offer_result(step):
                floor = result_floor()
                steps = sorted(s for s in result_steps() | {step} if s > floor)
                if len(steps) > RECALL_COMMANDS_MAX:
                    floor, steps = steps[-RECALL_COMMANDS_MAX - 1], steps[-RECALL_COMMANDS_MAX:]
                turn["active_recall_result_floor"] = floor
                turn["active_recall_result_steps"] = steps

            def newer_failure_offered(rec):
                """Whether a failure of this exact run (command and cwd) at a higher step already
                reached recall: a pass resolves only a failure from before its own step."""
                step = int(rec["step_index"])
                return any(int(r["step_index"]) > step and result_offered(int(r["step_index"]))
                           and recall_failure(r) and same_run(r, rec) for r in records)

            def recall_result(rec):
                """'fail' or 'pass' for a command result recall still has to see, else None."""
                step = int(rec["step_index"])
                if step <= user_step or result_offered(step):
                    return None
                if recall_failure(rec):
                    return "fail"
                if rec.get("command_pass") and rec_command(rec) and failed_before(rec):
                    return "pass"
                return None

            def finished_before(edit_entry, rec):
                """Whether a verified edit is shown to have finished before a re-run started.

                On the App and agy a higher step number proves no order: the host can start a
                later-numbered command while an edit still runs. The edit's native completion
                time must precede the re-run's native start; if either is unknown, it is not
                shown. The IDE reports an edit only once its call has finished, before the
                calls after it, so step order stands there.
                """
                if not app:
                    return True
                done = _native_ns(edit_entry.get("completed_ns"))
                started = _native_ns(recall_entry(rec).get("started_ns"))
                return bool(done and started and done < started)

            def recover_recall_edits(after, through):
                """Note this root's committed, verified native edits with ``after < step <= through``.

                On the App and agy an edit's callback arrives while its row is still RUNNING,
                so it verifies nothing; the next call's PreToolUse may close the edit, but is
                read-only on native state, and Stop recovery comes too late for a re-run that
                a PreInvocation forwards first. So before a failure or a re-run is offered to
                recall, the store is swept, as Stop recovery sweeps it, for the edits since
                the last offered step. One bounded scan per range and dispatch; a store that
                cannot be read in time adds nothing (no credit, never a guess).
                """
                if through <= after:
                    return
                key = ("recall-recovery", after, through)
                if key not in evidence:
                    try:
                        evidence[key] = app_store.recover_edits(
                            cid, after, through, seconds=RECALL_RECOVERY_SECONDS, root=native_store,
                            bound_snapshot=True)
                    except Exception:
                        evidence[key] = {"edits": []}
                for found in evidence[key].get("edits") or ():
                    if edit_relative(found, found["step"]) is not None:
                        remember_edit(found["step"], found["path"], found.get("completed_ns"))

            def forward_recall_steps(upper):
                """Offer this work cycle's verified edits, failures and exit-0 re-runs to recall, in step order.

                Antigravity reports failures, edits and passes to Mycelium only after the
                fact (the transcript and the native step store), so they reach recall here,
                in step order, each step once and never below the mark of what was already
                offered (`recall_mark`): a failure at step i, a verified edit at j > i and
                the identical command passing at k > j earn credit as they would on Claude;
                an edit before the failure, a failed edit (never verified), or an edit
                verified only after a later step was offered does not. Only the latest
                failure of an invocation is shown to the agent (its caller forwards that one
                in full); every other failure here reaches recall's bookkeeping only, so a
                pending command that failed again forgets the edits before it.
                """
                try:  # Fail open: recall bookkeeping never breaks the lifecycle.
                    if not recall_active():
                        return
                    lower = recall_mark()
                    if app and event != "Stop":  # Stop's own recovery ran before this
                        due = [int(r["step_index"]) for r in records
                               if int(r["step_index"]) <= upper + 1 and recall_result(r)]
                        if due:
                            recover_recall_edits(lower, min(upper, max(due)))
                    edited_through = recall_cursor("active_recall_edit_step")
                    steps = []
                    for step_key, entry in recall_edits(state).items():
                        step = int(step_key)
                        if lower < step <= upper:
                            steps.append((step, "edit", entry))
                    for rec in records:
                        step = int(rec["step_index"])
                        kind = recall_result(rec) if step <= upper else None
                        if kind == "pass" and ((edited_through is not None and edited_through > step) or
                                               newer_failure_offered(rec)):
                            # An async re-run that passed after a later edit, or a later failure
                            # of the same command, already reached recall: it started before
                            # them, so it is neither that edit's proof nor that failure's re-run
                            # (pending records are keyed by command and cwd, not by step).
                            # Closed here unoffered, as Claude leaves a background run.
                            offer_result(step)
                        elif kind:
                            steps.append((step, kind, rec))
                    # An edit reaches recall before a re-run only if it finished before the
                    # re-run started; otherwise right after it, so it still counts for later
                    # re-runs. Before a failure, every edit held so far goes first.
                    ordered, held = [], []
                    for entry in sorted(steps, key=lambda x: (x[0], x[1])):
                        if entry[1] == "edit":
                            held.append(entry)
                            continue
                        ready = [h for h in held if entry[1] == "fail" or finished_before(h[2], entry[2])]
                        held = [h for h in held if not any(h is r for r in ready)]
                        ordered += ready + [entry]
                    ordered += held
                    import active_recall as _ar
                    for step, kind, item in ordered:
                        try:
                            if kind == "edit" and contained_root(item["path"], roots) == root:
                                _ar.run_active_recall({
                                    "hook_event_name": "PostToolUse",
                                    "session_id": cid,
                                    "cwd": str(root),
                                    "tool_name": "Edit",
                                    "tool_input": {"file_path": item["path"]},
                                    "tool_response": {"success": True, "mycelium_verified_edit": True},
                                })
                            elif kind == "fail" and rec_command(item):
                                _ar.note_repeat_failure({
                                    "hook_event_name": "PostToolUseFailure",
                                    "session_id": cid,
                                    "cwd": recall_cwd(item),
                                    "tool_name": "Bash",
                                    "tool_input": {"command": rec_command(item)},
                                    "error": item["tool_error"],
                                })
                            elif kind == "pass" and not (
                                    rec_cwd(item) and contained_root(rec_cwd(item), roots) not in (None, root)):
                                _ar.run_active_recall({
                                    "hook_event_name": "PostToolUse",
                                    "session_id": cid,
                                    "cwd": recall_cwd(item),
                                    "tool_name": "Bash",
                                    "tool_input": {"command": rec_command(item)},
                                    # The exit status is the verified one; the output only
                                    # shows recall what the run printed (a test summary).
                                    "tool_response": dict({"exit_code": 0}, **(
                                        {"stdout": item["pass_output"]} if item.get("pass_output") else {})),
                                })
                        except Exception:
                            pass
                        advance_cursor({"edit": "active_recall_edit_step", "fail": "active_recall_err_step",
                                        "pass": "active_recall_pass_step"}[kind], step)
                        if kind != "edit":
                            offer_result(step)
                except Exception:
                    pass

            if event in ("PreInvocation", "Stop"):
                # A queued Stop notice the host's transcript records as injected is done; the
                # Stop of a turn with one model call is the first event to see that record.
                acknowledge_stop_notices(state, records)
                if event == "Stop":
                    expire_stop_notices(state, user_step)
            if app:
                for step_key, binding in list(turn["app_pending"].items()):
                    settle_app_command(step_key, binding["command"], binding["call_id"])
            if event != "Stop" or (payload.get("fullyIdle") is True and
                    payload.get("terminationReason") in {"NO_TOOL_CALL", "model_stop"} and not payload.get("error")):
                complete_commands()
            if event == "PreInvocation":
                delivered = {token for record in records for token in record.get("delivered_reminders", [])}
                for token in delivered:
                    turn["reminders"].pop(token, None)
                recall_enabled = recall_active()
                compaction_steps = [
                    int(r["step_index"])
                    for r in records
                    if r.get("compaction") and int(r["step_index"]) <= boundary
                ]
                latest_compact = max(compaction_steps) if compaction_steps else -1
                if compaction_steps:
                    prev_compact = state.get("last_compaction_step")
                    if prev_compact is None or latest_compact > int(prev_compact):
                        state["last_compaction_step"] = latest_compact
                        if recall_enabled:
                            try:
                                import active_recall as _ar
                                _ar.reset_session_for_compaction(root, cid)
                            except Exception:
                                pass
                            if (
                                turn.get("active_recall_step") is not None
                                and latest_compact > int(turn["active_recall_step"])
                            ):
                                turn["active_recall_step"] = None
                        km = _extract_knowledge_map(root)
                        if km and not any("KNOWLEDGE MAP (" in c for c in turn["context"]):
                            turn["context"].append(km)
                        save()
                if turn.get("active_recall_step") != user_step and recall_enabled:
                    user_rec = next((r for r in records if r["step_index"] == user_step), {})
                    user_prompt = str(
                        user_rec.get("user_prompt")
                        or _clean_user_prompt(payload.get("lastUserInput") or "")
                    ).strip()
                    if user_prompt:
                        try:
                            import active_recall as _ar
                            _ar_res = _ar.run_active_recall({
                                "hook_event_name": "UserPromptSubmit",
                                "session_id": cid,
                                "cwd": str(root),
                                "prompt": user_prompt,
                            })
                            turn["active_recall_step"] = user_step
                            _ar_ctx = context(_ar_res.get("hook_output") or {})
                            if _ar_ctx and _ar_ctx not in turn["context"]:
                                turn["context"].append(_ar_ctx)
                        except Exception:
                            pass
                if recall_enabled:
                    # The latest failure whose result recall has not seen, an async run's
                    # included even when later steps were offered while it ran.
                    err_rec = max((r for r in records
                                   if int(r["step_index"]) <= boundary and recall_result(r) == "fail"),
                                  key=lambda r: int(r["step_index"]), default=None)
                    # Edits, passes and earlier failures before the latest failure go first, so
                    # the order matches the transcript.
                    forward_recall_steps(int(err_rec["step_index"]) - 1 if err_rec is not None else boundary)
                    if err_rec is not None:
                        try:
                            import active_recall as _ar
                            _err_payload: dict[str, Any] = {
                                "hook_event_name": "PostToolUseFailure",
                                "session_id": cid,
                                "cwd": recall_cwd(err_rec),
                                "error": err_rec["tool_error"],
                            }
                            # A failure after an exit-0 run of the same command (since that
                            # command last failed) is forwarded without its command: it is
                            # neither a repeat failure nor a credited fix (only the latest
                            # failure of a work cycle is forwarded, so the passes and edits
                            # around the earlier ones are not a complete record).
                            err_step = int(err_rec["step_index"])
                            try:
                                prior_fail = max((int(r["step_index"]) for r in records
                                                  if int(r["step_index"]) < err_step and r.get("tool_error")
                                                  and is_command(r) and same_run(r, err_rec)),
                                                 default=None)
                                passed_between = prior_fail is not None and any(
                                    prior_fail < int(r["step_index"]) < err_step and r.get("command_pass")
                                    and same_run(r, err_rec)
                                    for r in records)
                            except Exception:
                                passed_between = False  # unknown: keep the failure as it was
                            if rec_command(err_rec) and not passed_between:
                                _err_payload["tool_name"] = "Bash"
                                _err_payload["tool_input"] = {"command": rec_command(err_rec)}
                            _ar_err = _ar.run_active_recall(_err_payload)
                            advance_cursor("active_recall_err_step", int(err_rec["step_index"]))
                            offer_result(int(err_rec["step_index"]))
                            _ar_err_ctx = context(_ar_err.get("hook_output") or {})
                            if _ar_err_ctx and _ar_err_ctx not in turn["context"]:
                                turn["context"].append(_ar_err_ctx)
                        except Exception:
                            pass
                        forward_recall_steps(boundary)
                if (app and boundary > user_step and os.environ.get("MYCELIUM_AUTO_LINT", "1").strip() == "1"
                        and auto_lint_opted_in()):  # the scan copies the whole store and WAL
                    try:
                        lint_scan = app_store.recover_edits(
                            cid, user_step, boundary, seconds=0.5, root=native_store
                        )
                        for found in lint_scan.get("edits") or ():
                            edit_step = found.get("step")
                            if (
                                edit_step is not None
                                and f"{edit_step}:auto-lint" not in turn["actions"]
                                and edit_target(found, edit_step)
                            ):
                                lint_edit(edit_step, found["path"])
                    except Exception:
                        pass
                save()  # Persist acknowledgement, active recall, and any singleton migration.
                state_compact = state.get("last_compaction_step")
                if state_compact is not None and int(state_compact) <= boundary:
                    latest_compact = max(latest_compact, int(state_compact))
                compact_epoch = latest_compact if latest_compact >= 0 else 0
                delivered_ctx = {
                    token
                    for record in records
                    if user_step <= int(record["step_index"]) <= boundary
                    and int(record["step_index"]) > latest_compact
                    for token in record.get("delivered_context", [])
                }
                rtag = hashlib.sha256(os.fsencode(str(root))).hexdigest()[:8]
                base_token = f"{cid}-r{rtag}-t{user_step}-c{compact_epoch}-base"
                label = profile(host)["label"]
                guidance = (f"MYCELIUM — {label}. Project: {root}. Read {root}/MYCELIUM.md "
                            f"for this project's scientific conventions. Use the current {label} model and native "
                            "tools; do not launch Claude Code, Codex, or Gemini CLI as a substitute. "
                            f"Private handoff: {root}/.mycelium/run/{host}/{session_id}/last-session.md.")
                notices = state.get("stop_notices") or {}
                parts = []
                seen_ctx_tokens = set()
                if base_token not in delivered_ctx:
                    emitted_context_tokens.append(base_token)
                    parts.append(guidance)
                lint_steps = turn.get("lint_steps") or {}
                for item in turn["context"]:
                    if not item or not item.strip():
                        continue
                    lint_header = _lint_advisory_header(item) if lint_steps else None
                    lint_rev = lint_steps.get(lint_header) if lint_header else None
                    hash_input = f"lint-step:{lint_rev}\n{item}" if lint_rev is not None else item
                    item_hash = hashlib.sha256(hash_input.encode("utf-8")).hexdigest()[:12]
                    ctx_token = f"{cid}-r{rtag}-t{user_step}-c{compact_epoch}-ctx-{item_hash}"
                    if ctx_token not in delivered_ctx and ctx_token not in seen_ctx_tokens:
                        seen_ctx_tokens.add(ctx_token)
                        emitted_context_tokens.append(ctx_token)
                        parts.append(item)
                for token in sorted(notices, key=stop_notice_turn):
                    parts.append(notices[token])
                if (turn.get("actions", {}).get("startup") == "running" and
                        turn.get("uncertain_cause", "").startswith("startup: ")):
                    parts.append(
                        "Mycelium could not start lifecycle tracking for this work cycle: "
                        + one_line(turn["uncertain_cause"])
                        + " Correct the cause, then start a new explicit request."
                    )
                elif turn.get("last_hook_error"):
                    parts.append(
                        "Mycelium capture failed and this work cycle cannot be finalized: "
                        + one_line(turn["last_hook_error"])
                        + " Inspect retained native-state.json; start a new explicit request after correcting the cause."
                    )
                elif turn.get("uncertain") and turn.get("uncertain_cause"):
                    parts.append(
                        "Mycelium cannot finalize this work cycle: "
                        + one_line(turn["uncertain_cause"])
                        + " Inspect retained native-state.json."
                    )
                if turn["reminders"]:
                    parts.extend(turn["reminders"].values())
                if turn["pending_commands"]:
                    parts.append(
                        "Mycelium is waiting for terminal native evidence for command steps "
                        + ", ".join(turn["pending_commands"]) + ". Output provenance is not finalized."
                    )
                if turn.get("app_pending"):
                    parts.append(
                        "Mycelium is waiting for the " + label + " to finish command steps "
                        + ", ".join(turn["app_pending"]) + ". Output provenance is not finalized."
                    )
                if turn.get("unresolved_commands"):
                    unres_key = ",".join(sorted(turn["unresolved_commands"]))
                    unres_hash = hashlib.sha256(unres_key.encode("utf-8")).hexdigest()[:12]
                    unres_token = f"{cid}-r{rtag}-t{user_step}-c{compact_epoch}-unres-{unres_hash}"
                    if unres_token not in delivered_ctx:
                        emitted_context_tokens.append(unres_token)
                        parts.append(
                            "Mycelium cannot verify where or how command steps "
                            + ", ".join(turn["unresolved_commands"]) + " ran in the " + label
                            + ". Their output provenance is unrecorded and will be logged as unverified when this work cycle ends."
                        )
                if parts:
                    if len(roots) > 1 and base_token in delivered_ctx:
                        rlabel = root_label(root, roots)
                        scope = rlabel if rlabel == str(root) else f"{rlabel} ({root})"
                        parts.insert(0, f"MYCELIUM — Project: {scope}:")
                    injected.append("\n".join(parts))
            elif event == "PostToolUse" and app:
                hooks = []
                if app_kind == "read":
                    data.update(tool_name="Read", tool_input={"file_path": app_read}, tool_response={})
                    hooks = ["mycelium-read-tracker.sh"]
                elif app_kind == "unresolved":
                    call_obj = payload.get("toolCall")
                    if (isinstance(call_obj, dict) and call_obj.get("name") == "run_command"
                            and payload.get("error")
                            and app_store.command_args_supported(call_obj.get("args"))):
                        note_error_run_command_call_id(boundary)
                    turn["unresolved_commands"][str(boundary)] = UNRESOLVED_TEMPLATE.format(label=label)
                    save()
                elif app_kind == "command":
                    settle_app_command(str(boundary), app_read)
                elif app_kind == "edit":
                    found = app_edit(boundary, payload["toolCall"]["name"], app_read)
                    if found:
                        credit_app_edit(found, boundary)
                    elif ("edit-shape", boundary) in evidence:
                        warning = APP_EDIT_SHAPE_WARNING.format(
                            label=label, package=profile(host)["package"],
                            step=boundary, reason=evidence[("edit-shape", boundary)])
                        print(warning, file=sys.stderr)
                        if warning not in turn["context"]:
                            turn["context"].append(warning)
                            save()
                apply_hooks(hooks, data, boundary)
            elif event == "PostToolUse":
                call = payload["toolCall"]
                name, args = call.get("name"), call["args"]
                step = next((r for r in records if r["step_index"] == boundary), {})
                hooks = []
                if name == "run_command":
                    if recall_active() and note_recall_command(state, boundary, args.get("CommandLine"),
                                                               args.get("Cwd")):
                        save()
                    if step.get("type") != "RUN_COMMAND" or step.get("status") not in {"DONE", "RUNNING"}:
                        turn["last_native_error"] = str(payload.get("error") or "Execution evidence unavailable")
                        if step.get("status") != "ERROR" or not payload.get("error"):
                            mark_uncertain(turn, f"command step {boundary}: native execution evidence "
                                                 f"unavailable ({turn['last_native_error']})")
                        save()
                        continue
                    command = args.get("CommandLine")
                    if not isinstance(command, str) or len(command) > 65536:
                        raise ValueError("Invalid native command")
                    hook_names = ["mycelium-data-tracker.sh", "mycelium-post-action.sh"]
                    if not all(turn["actions"].get(f"{boundary}:{hook}") == "done" for hook in hook_names):
                        turn["pending_commands"].setdefault(str(boundary), {"cwd": args["Cwd"], "command": command})
                        save()
                        complete_commands()
                elif name in EDITS and not payload.get("error") and step.get("status") == "DONE":
                    raw, relative = args["TargetFile"], None
                    if contained_root(raw, roots) == root:  # credit follows the exact spelling
                        relative = Path(raw).relative_to(root)
                        remember_edit(boundary, raw)
                        if earns_activity(root, relative):
                            apply_hooks([ACTIVITY_HOOK], dict(data, tool_name="Write", tool_input={
                                "file_path": raw}, tool_response={"success": True}), boundary)
                    target = observed_edit_roots(raw, roots).get(root)
                    if target is not None:
                        observe_edit(boundary, target[0], bytes_unknown=not target[1])
                    if relative is not None and not edit_unobserved(root, relative):
                        lint_edit(boundary, raw)  # the exact spelling only, never through a link
                elif name == "view_file" and not payload.get("error"):
                    data.update(tool_name="Read", tool_input={"file_path": args["AbsolutePath"]}, tool_response={})
                    hooks = ["mycelium-read-tracker.sh"]
                apply_hooks(hooks, data, boundary)
            elif event == "Stop":
                if payload.get("fullyIdle") is not True:
                    continue

                def finalize_stop_telemetry(accepted):
                    """Recall's Stop attribution and the auto-lint Stop summary, for a work cycle
                    that ends here (accepted, or incomplete with no Stop retry left). Best effort:
                    telemetry never changes the Stop outcome.

                    The lint summary runs only for an accepted cycle, as Claude's Stop hook does
                    (and Claude fires no Stop on a user interrupt). A cancelled, errored or
                    exhausted cycle was cut off, so its open findings are not "ignored"; they
                    stay active for a later accepted Stop to rule on. It is only queued here:
                    it runs once every root's required Stop work is saved, in what is left of
                    the shared Stop budget, so a slow linter never defers another root."""
                    forward_recall_steps(boundary)  # fail open; a no-op unless recall is active
                    if ((turn.get("active_recall_step") is not None or turn.get("active_recall_err_step") is not None) and
                            recall_active()):
                        try:
                            import active_recall as _ar
                            _ar.run_active_recall({
                                "hook_event_name": "Stop",
                                "session_id": cid,
                                "cwd": str(root),
                            })
                        except Exception:
                            pass
                    if not accepted or os.environ.get("MYCELIUM_AUTO_LINT", "1").strip() != "1":
                        return
                    try:
                        # Auto-lint state is conversation-scoped (``session_id=cid`` in lint_edit);
                        # a work cycle's own id is read too, for state written before that.
                        sessions = list(dict.fromkeys((cid, session_id)))
                        for sid in sessions:
                            state_path = root / ".mycelium" / "sessions" / sid / "auto-lint-state.json"
                            if state_path.is_file() and not state_path.is_symlink():
                                stop_lint.append((root, sid, stop_notice_token(cid, user_step, root),
                                                  root_label(root, roots)))
                    except Exception:
                        pass

                unposted_running = record_unposted_commands() if app else False
                if payload.get("terminationReason") not in {"NO_TOOL_CALL", "model_stop"} or payload.get("error"):
                    turn["status"] = "incomplete"
                    turn["reason"] = "Native cancellation, limit, or error; lifecycle evidence retained"
                    save()
                    # A cancelled turn is not finalized, but a command the host already reported
                    # as not done (one interrupted before its Post, say) is settled history:
                    # record it now, as a completed Stop would.
                    record_unverified_provenance()
                    # Its recall telemetry still ends here; its lint findings stay open.
                    finalize_stop_telemetry(accepted=False)
                    save()
                    continue
                if app:
                    # Recover committed native edits whose callback was not delivered,
                    # for this explicit-user turn only, before shared finalization.
                    scan = app_recovery(user_step, boundary)
                    for found in scan["edits"]:
                        if edit_relative(found, found["step"]) is not None:
                            remember_edit(found["step"], found["path"], found.get("completed_ns"))
                    status, reason, credited, extra = recover_app_edits(scan)
                    observe_recovered_edits(scan)
                    rejected = dict(list({**scan["rejected"], **extra}.items())[:64])
                    turn["edit_recovery"] = {"status": status, "after": user_step, "through": boundary,
                                             "credited": credited, "rejected": rejected, "reason": reason}
                    save()
                # Reminders already injected by an earlier PreInvocation are acknowledged here too.
                for token in {t for record in records for t in record.get("delivered_reminders", [])}:
                    turn["reminders"].pop(token, None)
                if turn["reminders"] and turn["retries"] >= MAX_STOP_RETRIES:
                    # Last allowed Stop: record undelivered guidance instead of holding Stop.
                    append_undelivered_reminders(root, session_id, profile(host)["label"], turn["reminders"])
                    turn.setdefault("undelivered_reminders", []).extend(sorted(turn["reminders"]))
                    turn["reminders"] = {}
                    save()
                if turn["retries"] >= MAX_STOP_RETRIES and not turn["uncertain"] and not capture_deferred:
                    # Last allowed Stop: commands still pending can no longer be settled.
                    unresolved = turn.setdefault("unresolved_commands", {})
                    for pending_key in ("pending_commands", "app_pending"):
                        for step_key in list(turn.get(pending_key, {})):
                            unresolved.setdefault(step_key, FINAL_PENDING)
                            del turn[pending_key][step_key]
                    save()
                record_unverified_provenance()
                if turn["uncertain"]:
                    result = {"decision": "block", "reason": unresolved_reason(turn)}
                elif capture_deferred:
                    result = {"decision": "block", "reason": "No time remained in this Stop to record completed native command steps. Active state was preserved; the next Stop records them."}
                elif turn["pending_commands"]:
                    result = {"decision": "block", "reason": "Native analysis commands still lack terminal evidence. Wait for completion; Mycelium has not finalized output provenance."}
                elif turn.get("app_pending"):
                    result = {"decision": "block", "reason": label + " command steps " + ", ".join(turn["app_pending"]) + " are still running. Wait for them to finish; Mycelium has not finalized their output provenance."}
                elif turn["reminders"]:
                    # Guidance queued after the last PreInvocation: this Stop reason delivers it once.
                    result = {"decision": "block", "reason": "Mycelium post-action guidance arrived after your "
                              "last step. Complete it, then end your turn again:\n" +
                              "\n".join(turn["reminders"].values())}
                    turn["reminders"] = {}
                elif app and turn["edit_recovery"]["status"] == "deferred":
                    result = {"decision": "block", "reason": "No time remains to recover native edit activity before Mycelium finalization. Active state was preserved for retry."}
                elif app_stop_deadline is not None and app_stop_deadline <= time.monotonic():
                    result = {"decision": "block", "reason": "No time remains to start Mycelium finalization. Active state was preserved for retry."}
                else:
                    if FINAL_PENDING not in turn.get("unresolved_commands", {}).values() and not unposted_running:
                        # Nothing of this work cycle is still running: close the observer
                        # intervals of calls that got no Post (denied, failed, unrecorded), as
                        # Claude's Stop does, so they stop marking later calls as overlapping. A
                        # command still running at Stop (or at the final allowance) keeps its
                        # interval open so later foreground calls never steal its writes.
                        if observer_turn_end(root, session_id):
                            # Only a confirmed closure suppresses later edit observations: after
                            # a failed one, those intervals are still open and a valid callback
                            # must still close them.
                            turn["observer_ended_through"] = max(boundary, turn.get("observer_ended_through", -1))
                    number = turn.get("stop_attempt", {}).get("number", 0) + 1
                    turn["stop_attempt"] = {"status": "running", "number": number}
                    save()
                    try:
                        budget = {} if app_stop_deadline is None else {
                            "timeout": max(0.001, app_stop_deadline - time.monotonic())}
                        result = run_hook("mycelium-stop-check.sh", data, root, plugin_root,
                                          last_stop=turn["retries"] >= MAX_STOP_RETRIES, **budget)
                    except (subprocess.SubprocessError, OSError, RuntimeError, ValueError) as error:
                        if not app:
                            raise
                        # A killed shell is not proof that its finalizer stopped.
                        # Reconcile an exact receipt or keep the attempt unresolved.
                        if accepted_stop(root, session_id):
                            result = {}
                        else:
                            turn["last_native_error"] = f"{label} Stop outcome unavailable ({type(error).__name__})"
                            mark_uncertain(turn, f"{turn['last_native_error']}: {one_line(error, 1000)}")
                            result = {"decision": "block", "reason": unresolved_reason(turn)}
                    if not turn["uncertain"]:
                        turn["stop_attempt"]["status"] = "blocked" if result.get("decision") == "block" else "accepted"
                    save()
                if result.get("decision") == "block":
                    reason = str(result.get("reason", "Mycelium work remains incomplete"))
                    if unrecoverable_startup(turn):
                        # Startup is never redispatched, so retrying Stop cannot settle it.
                        turn["status"] = "incomplete"
                        turn["reason"] = reason
                        print(
                            "Mycelium startup failed; marking work cycle incomplete without retrying Stop: "
                            f"{one_line(reason, 500)}",
                            file=sys.stderr,
                        )
                    elif turn["retries"] < MAX_STOP_RETRIES:
                        turn["retries"] += 1
                        reasons.append(reason)
                    else:
                        turn["status"] = "incomplete"
                        turn["reason"] = reason
                        print("Mycelium Stop allowance exhausted; incomplete evidence retained", file=sys.stderr)
                else:
                    turn["status"] = "accepted"
                    turn["context"] = []
                    turn.pop("lint_steps", None)
                if turn["status"] in ("accepted", "incomplete"):
                    # The work cycle ends here (a retried block does not end it). Its outcome
                    # is saved before any telemetry runs.
                    save()
                    finalize_stop_telemetry(accepted=turn["status"] == "accepted")
                save()
    run_stop_lint_summaries(stop_lint, app_stop_deadline, cid)
    if event == "PreInvocation" and injected:
        body = "\n\n".join(injected)
        if emitted_context_tokens:
            # Place all tokens on one compact top header line before the body so middle
            # truncation (`<truncated ... bytes>`) in transcript.jsonl preserves them. If an
            # unusually large batch ever exceeds the host's preserved head prefix, any
            # truncated tokens fail safe by remaining unacknowledged and re-delivering in a
            # smaller delta on the next PreInvocation until every token is acknowledged.
            header = " ".join(f"[Mycelium context {tok}]" for tok in emitted_context_tokens)
            body = f"{header}\n{body}"
        return {"injectSteps": [{"ephemeralMessage": body}]}
    if event == "Stop" and reasons:
        return {"decision": "continue", "reason": "\n\n".join(reasons)}
    return {}


# ---- PreToolUse: observation only ---------------------------------------------------------------
#
# Antigravity requires a `decision` from every PreToolUse hook; `allow` delegates to the next
# hook or the host's default policy. This handler prints exactly PRE_ALLOW on every path and
# nothing else: it never grants, denies, asks, or rewrites a call. Its only effect is the I/O
# observer's pre-snapshot (run_command) or journal interval (edit tools), keyed so the matching
# PostToolUse closes the same call. The packaged wrapper (mycelium-antigravity-pre.sh) discards
# this process's output and prints the allow itself, so even a crash here cannot change it.

PRE_ALLOW = '{"decision": "allow"}\n'
# Soft deadline for the whole handler, from its start; the wrapper's watchdog kills the process
# at about 2 s for anything this deadline cannot interrupt.
PRE_TOOL_SECONDS = 1.5
PRE_RESERVE_SECONDS = 0.15  # left after the walk for writing the snapshot
PRE_LOCK_SECONDS = 0.5  # journal lock wait; the observer's default (2 s) exceeds the budget
# Fault injection for live verification only: a word in this project file (or the environment)
# makes the handler fail on purpose, to show approvals are unchanged when observation fails.
PRE_FAULT_FILE = ".mycelium/antigravity-pre-fault"
PRE_FAULT_ENV = "MYCELIUM_ANTIGRAVITY_PRE_FAULT"
PRE_FAULTS = {"crash", "slow", "hang", "exit"}
# An App PreToolUse first closes earlier edits the App's store proves done (see
# close_settled_app_edits). It keeps this much of its deadline for its own call (journal
# append and snapshot walk), considers at most this many open edits, and hashes an edited
# file for its Content digest only up to this size (a larger one is recorded unhashed).
# An edit still open after this many later calls' PreToolUse (a failed, still running or
# unrecognised edit) is no longer looked up: each lookup copies the whole store.
APP_PRE_EDIT_CLOSE_RESERVE_SECONDS = 0.6
APP_PRE_EDIT_CLOSE_MAX = 16
APP_PRE_EDIT_CLOSE_TRIES = 3
APP_PRE_EDIT_HASH_MAX_BYTES = 4 * 1024 * 1024
_OBSERVER_CALL = re.compile(r"ag-step-([0-9]+)")


def observer_call_id(step):
    """The I/O observer's call id for one native tool step; Pre and Post derive it alike."""
    return f"ag-step-{step}"


def observer_state_dir(root):
    """The shared state directory the base hooks use for ROOT (<root>/.mycelium, physical)."""
    override = os.environ.get("MYCELIUM_STATE_DIR")
    if override and Path(root, override).resolve() != (Path(root) / ".mycelium").resolve():
        raise RuntimeError("MYCELIUM_STATE_DIR is set to another directory")
    directory = ensure_safe_project_directory(root, ".mycelium", create=False)
    if not directory.is_dir():
        raise RuntimeError("No Mycelium state directory")
    return Path(os.path.realpath(directory))


def _pre_fault(word, roots=()):
    """Apply one injected fault (live verification), after recording that it fired."""
    if word not in PRE_FAULTS:
        return
    for root in roots:
        try:
            import io_observer
            state_dir = observer_state_dir(root)
            io_observer.append_line(state_dir / "io" / "antigravity-pre-faults.ndjson",
                                    {"fault": word, "pid": os.getpid(), "wall_ns": time.time_ns()},
                                    io_root=state_dir / "io")
        except Exception:
            pass
    if word == "crash":
        raise RuntimeError("injected PreToolUse observer crash")
    if word == "exit":
        os._exit(3)
    if word == "hang":
        import signal
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM, signal.SIGTERM})
    time.sleep(60)


def _file_fault(roots):
    for root in roots:
        path = Path(root) / PRE_FAULT_FILE
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 64:
                continue
            word = path.read_text(errors="replace").strip()
        except OSError:
            continue
        if word in PRE_FAULTS:
            return word
    return None


def close_settled_app_edits(cid, root, roots, session, user_step, step, deadline, host=APP_HOST):
    """Close this work cycle's earlier edits that the host's own store (App or CLI) proves done.

    Runs at an App or CLI PreToolUse, before the new call's interval opens. The App
    delivers an edit's PostToolUse while the edit's step row is still RUNNING (every live
    App 2.36.0 run), so the callback cannot verify it and its interval stays open until
    Stop recovery. Every call in between is then journaled beside the edit: a script written
    and then run gets its outputs attributed `shared`.

    An edit interval of this session (``user_step < k < step``) is closed here only when
    the store's committed row ``k`` is a terminal, built-in, typed FileEdit for that same
    step, whose path reaches a file this root's observer may walk (``observed_edit_roots``, as
    its PreToolUse placed it): the validator Stop recovery uses. An edit that reaches the file
    indirectly (an alias, a link, a hard link) is named as the walk names it, with its bytes
    unknown and no ``single_path``. The row is read before this close is journaled, and the
    new call cannot start before its PreToolUse returns, so the edit finished first. The
    close is the edit observation the callback would have made, only later: any call that
    ran beside the edit until now is still listed as overlapping it. As at Stop, the path
    is hashed only for a `write_file` whose file holds exactly its Content (the observer
    checks that digest again); otherwise (an `edit_file` or an append) it is recorded as
    written with its bytes unknown.
    An edit the store does not prove done (still running, failed, another shape), or one
    there is no time for, stays open, so later calls stay `shared` with it. The store copy
    is bounded by the same spare time, so this never costs the new call its own interval.
    Of several closers of one edit (a parallel PreToolUse, the late callback, Stop
    recovery) only the first to reach the journal publishes (`io_observer.post`'s
    ``once``). Returns the closed steps.
    """
    import io_observer

    def spare():
        return deadline - time.monotonic() - APP_PRE_EDIT_CLOSE_RESERVE_SECONDS

    if spare() <= 0:
        return []
    state_dir = observer_state_dir(root)
    journal = io_observer.journal_path(state_dir)
    if not io_observer._io_dir_chain_safe(state_dir / "io", journal.parent):
        return []
    records = io_observer._journal_records(journal)
    candidates = {}
    for interval in io_observer._intervals(records).values():
        match = _OBSERVER_CALL.fullmatch(interval.call)
        if (match and interval.host == host and interval.session == session and interval.tool == "Write"
                and interval.post_seq is None and not interval.background
                and user_step < int(match.group(1)) < step):
            candidates[int(match.group(1))] = interval.pre_seq
    candidates = sorted(candidates.items())[-APP_PRE_EDIT_CLOSE_MAX:]
    # Earlier lookups of an edit: the journaled PreToolUse of each later step of this cycle
    # (a `start_unknown` pre, written for a call whose own never reached the journal, looked
    # nothing up). Counted only for the few edits kept above, so a long turn stays cheap.
    lookups = []
    for record in records:
        match = _OBSERVER_CALL.fullmatch(str(record.get("call")))
        if (match and record.get("ev") == "pre" and record.get("host") == host
                and record.get("session") == session and not record.get("start_unknown")
                and integer(record.get("seq"))):
            lookups.append((record["seq"], int(match.group(1))))
    open_edits = [edited for edited, pre_seq in candidates
                  if sum(seq > pre_seq and later > edited for seq, later in lookups)
                  < APP_PRE_EDIT_CLOSE_TRIES]
    if not open_edits or spare() <= 0:
        return []
    scan = app_store.recover_edits(cid, open_edits[0] - 1, open_edits[-1], steps=open_edits,
                                   seconds=min(app_store.SCAN_SECONDS, spare()), root=store_root(host),
                                   bound_snapshot=True)
    closed = []
    for found in scan["edits"]:
        edited, path = found["step"], found["path"]
        if edited not in open_edits or found["source_step"] != edited:
            continue
        # Placed as its PreToolUse placed it: only a root whose observer may walk its file.
        target = observed_edit_roots(path, roots).get(root)
        if target is None or any(c in path + target[0] for c in "\0\r\n"):
            continue
        named, direct = target
        if spare() <= 0:
            break
        if edit_observation_recorded(root, host, session, edited):
            continue  # a parallel PreToolUse closed it first
        digest = found.get("content_sha256") if direct else None
        proven = bool(digest) and file_sha256(named, limit=APP_PRE_EDIT_HASH_MAX_BYTES,
                                              deadline=deadline - APP_PRE_EDIT_CLOSE_RESERVE_SECONDS) == digest
        if spare() <= 0:
            break
        # Its lock waits stop where the reserve starts; a post that cannot reach the journal
        # in time publishes nothing (`once`) and the edit stays open.
        with io_observer.lock_deadline(deadline - APP_PRE_EDIT_CLOSE_RESERVE_SECONDS):
            published = io_observer.post(
                state_dir, host=host, session=session, call_id=observer_call_id(edited), tool="Write",
                repo_root=root, edited=[(named, "written")], outcome="success",
                expected_sha256=digest if proven else None, bytes_unknown=not proven,
                single_path=direct, once=True)
        if published is not None:
            closed.append(edited)
    return closed


def pre_tool_use(payload, host=HOST, *, deadline=None):
    """Open the observer's interval for one native call; return [(root, session, call)] observed.

    Never decides anything about the call. It refuses (observes nothing) on the same grounds as
    PostToolUse: host proof, the exact native conversation, an opted-in root, a supported tool
    shape, and an active work cycle (a late event never starts one). Read-only on native state.
    """
    if not isinstance(payload, dict):
        return []
    host = resolve_host(payload, host)
    profile(host)
    token = _ACTIVE_HOST.set(host)
    try:
        return _pre_tool_use(payload, host, time.monotonic() + PRE_TOOL_SECONDS if deadline is None
                             else deadline)
    finally:
        _ACTIVE_HOST.reset(token)


def _pre_tool_use(payload, host, deadline):
    import io_observer

    if not isinstance(payload, dict):
        return []
    app = profile(host)["store_root"] is not None  # App-shaped tool names and arguments
    call = payload.get("toolCall")
    name = call.get("name") if isinstance(call, dict) else None
    args = call.get("args") if isinstance(call, dict) else None
    step = payload.get("stepIdx")
    if name not in (APP_EDITS if app else EDITS) | {"run_command"} or not isinstance(args, dict) \
            or not integer(step):
        return []
    cid = identity(payload)
    transcript = native_transcript(payload, cid, host)
    roots = roots_for(payload)
    if not roots:
        return []
    fault = _file_fault(roots)
    if fault:
        _pre_fault(fault, roots)
    command = None
    # Roots where the call may write but will never be observed (no snapshot, and no Post that
    # closes it): it is journaled there as a background call, so every call that runs beside
    # it is marked overlapping instead of being credited with its writes. Turn end leaves a
    # background interval open; only the journal's age bound closes it.
    unobserved = []
    if name == "run_command":
        command = args.get("CommandLine")
        if not isinstance(command, str) or not command or len(command) > 65536:
            targets, unobserved = [], list(roots)
        elif app:
            # Where it ran is proven only afterwards, by the App's own step record. A daemon,
            # invalid flag, or unrecognised argument is never settled and may outlive the call.
            targets, unobserved = ((list(roots), []) if app_store.command_args_supported(args)
                                   else ([], list(roots)))
        else:
            root = contained_root(args.get("Cwd"), roots)
            # A command whose Cwd is outside every opted-in root is never credited, but it can
            # still `cd` into one and write there.
            targets, unobserved = (([root], []) if root and Path(args["Cwd"]).is_dir()
                                   else ([], list(roots)))
    else:
        # Every root whose observer may walk the file it writes, however the path reaches it.
        targets = list(observed_edit_roots(args.get("Path" if app else "TargetFile"), roots))
        if not targets:
            return []
    records = transcript_records(transcript)
    observed_turns = [r["step_index"] for r in records
                      if r.get("source") == "USER_EXPLICIT" and r.get("type") == "USER_INPUT"]
    call_id = observer_call_id(step)
    observed = []
    saved_lock_wait = io_observer.LOCK_WAIT_SECONDS
    io_observer.LOCK_WAIT_SECONDS = min(saved_lock_wait, PRE_LOCK_SECONDS)
    try:
        for root in targets + unobserved:
            try:
                directory = preflight(root, cid)
                state = read_state(directory / "native-state.json", cid)
                candidates = [n for n in observed_turns + [int(k) for k in state["turns"]] if n <= step]
                if not candidates:
                    continue
                user_step = max(candidates)
                turn = state["turns"].get(str(user_step))
                if turn is None:
                    continue  # no work cycle was ever started: nothing to key the call to
                session = f"{cid}-turn-{user_step}"
                if app and turn["status"] == "active":
                    try:  # before this call's interval opens, within a reserve kept for it
                        close_settled_app_edits(cid, root, roots, session, user_step, step, deadline, host)
                    except Exception as error:
                        print(f"Mycelium Antigravity PreToolUse ({root}): earlier edits: "
                              f"{one_line(error, 300)}", file=sys.stderr)
                state_dir = observer_state_dir(root)
                if root in unobserved or turn["status"] != "active":
                    # Late or unowned (no Post will close it), or never observable: journal
                    # it without a snapshot, as background, so it cannot hide behind others.
                    if name == "run_command":
                        try:
                            io_observer.pre(state_dir, host=host, session=session, call_id=call_id,
                                            tool="Bash", repo_root=root, snapshot=False,
                                            background=True, detached=True)
                        except io_observer.LockTimeout:
                            pass  # its open marker still marks later calls as overlapping
                    continue
                detached = command is not None and io_observer.starts_background_job(command)
                seconds = max(0.01, min(io_observer.DEFAULT_WALK_SECONDS,
                                        deadline - time.monotonic() - PRE_RESERVE_SECONDS))
                try:
                    # Leave command_checked=False on Antigravity: observed_edit_roots()
                    # excludes ordinary `.living/` edits, so concurrent native note
                    # edits are unobserved and Bash note recovery stays withheld here.
                    io_observer.pre(state_dir, host=host, session=session, call_id=call_id,
                                    tool="Bash" if command is not None else "Write",
                                    repo_root=root, snapshot=command is not None,
                                    background=detached, detached=detached,
                                    walk_seconds=seconds)
                except io_observer.LockTimeout:
                    pass  # the snapshot (if any) is still taken and records the journal gap
                observed.append((root, session, call_id))
            except Exception as error:
                print(f"Mycelium Antigravity PreToolUse ({root}): {one_line(error, 300)}", file=sys.stderr)
    finally:
        io_observer.LOCK_WAIT_SECONDS = saved_lock_wait
    return observed


def pre_tool_main(args, host):
    """Entry point for PreToolUse: always PRE_ALLOW on stdout and exit 0."""
    import signal

    def expire(_signum, _frame):
        os.write(1, PRE_ALLOW.encode())
        try:
            app_store.discard_snapshots()  # an early close's store copy, if it was mid-read
        except Exception:
            pass
        os._exit(0)

    try:
        signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, PRE_TOOL_SECONDS)
    except (ValueError, OSError, AttributeError):
        pass
    try:
        _pre_fault(os.environ.get(PRE_FAULT_ENV, ""))
        if len(args) == 1 and args[0] == "PreToolUse":
            raw = sys.stdin.read(1024 * 1024 + 1)
            if len(raw) <= 1024 * 1024 and raw.strip():
                pre_tool_use(json.loads(raw), host)
    except Exception as error:
        print(f"Mycelium Antigravity PreToolUse: {one_line(error, 300)}", file=sys.stderr)
    finally:
        try:
            signal.setitimer(signal.ITIMER_REAL, 0)
        except (ValueError, OSError, AttributeError):
            pass
    os.write(1, PRE_ALLOW.encode())
    return 0


def main():
    if "PreToolUse" in sys.argv[1:]:
        args, host = sys.argv[1:], HOST
        if len(args) == 3 and args[0] == "--host" and (args[1] in PROFILES or args[1] == AUTO_HOST):
            host, args = args[1], args[2:]
        return pre_tool_main(args, host)
    try:
        if len(sys.argv) in (4, 5) and sys.argv[1] == "--record-accepted-stop":
            # Existing IDE callers omit the host; the shared Stop hook names it.
            host = sys.argv[4] if len(sys.argv) == 5 else HOST
            record_accepted_stop(Path(sys.argv[2]), sys.argv[3], active_host(host))
            return 0
        args, host = sys.argv[1:], HOST
        if len(args) == 3 and args[0] == "--host":
            host, args = args[1], args[2:]
        if len(args) != 1:
            raise ValueError("Usage: antigravity_hooks.py [--host HOST] EVENT")
        if host != AUTO_HOST:
            profile(host)
        raw = sys.stdin.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Native payload exceeds safety bound")
        result = dispatch(args[0], json.loads(raw), host=host)
    except Exception as exc:
        print(f"Mycelium Antigravity: {exc}", file=sys.stderr)
        # Preserve the native approval policy and all unfinalized state.
        print("{}")
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
