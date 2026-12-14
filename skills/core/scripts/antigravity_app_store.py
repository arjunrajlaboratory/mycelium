"""Read one Antigravity App 2.31.0 native step from the App's own conversation store.

The App writes each conversation to ``~/.gemini/antigravity/conversations/<uuid>.db``
(SQLite, ``PRAGMA user_version=1``, table ``steps``). This module never opens the
App's files with SQLite: even a ``mode=ro`` WAL reader writes the shared-memory
(``-shm``) index and takes locks. It reads the database and its ``-wal`` with plain
file reads into a private snapshot (retrying until both are unchanged across the
copy), opens only that copy, with ``query_only``, so committed WAL rows are visible,
selects rows by native step index, and decodes only the few protobuf fields of the
observed wire shape. It never decodes model text, rendered
output or stdout, and never executes anything. Tool arguments are parsed as one
JSON object to compare their keys and paths; edit content in them is neither
returned nor exposed. No byte, file, or lock of the App's store is created or
changed.

Every outcome is one of: :class:`Pending` (the same native call has not reached a
terminal state), :class:`Unverified` (anything else that is not exact evidence), or
a small dict of verified values. Callers treat ``Unverified`` as unresolved.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time

# The App's store. The Antigravity CLI keeps the same schema and wire shape under
# its own root (~/.gemini/antigravity-cli/conversations, agy 1.5.16); callers pass
# their host profile's root explicitly, so one host never reads another's store.
STORE_ROOT = (".gemini", "antigravity", "conversations")
USER_VERSION = 1
COLUMNS = {"idx", "step_type", "status", "step_payload", "step_format"}
STEP_GENERIC, STEP_FORMAT = 132, 0
# The hosts' own CortexStepStatus enum, as App 2.36.0 and agy 1.5.25 embed it (their serialized
# protobuf descriptor). Only DONE is a finished call with a readable typed result. CLEARED is the
# host's trimmed history: a run of a long conversation's oldest steps whose typed results it
# removed (seen only on the App). CANCELED and ERROR rows have no typed result; ERROR carries an
# error message (step field 31). A value outside this table is reported by doctor.
STATUS_UNSPECIFIED, STATUS_PENDING, STATUS_RUNNING, STATUS_DONE, STATUS_INVALID = 0, 1, 2, 3, 4
STATUS_CLEARED, STATUS_CANCELED, STATUS_ERROR, STATUS_GENERATING, STATUS_WAITING = 5, 6, 7, 8, 9
STATUS_QUEUED, STATUS_INTERRUPTED = 11, 12
STATUS_NAMES = {STATUS_UNSPECIFIED: "UNSPECIFIED", STATUS_PENDING: "PENDING", STATUS_RUNNING: "RUNNING",
                STATUS_DONE: "DONE", STATUS_INVALID: "INVALID", STATUS_CLEARED: "CLEARED",
                STATUS_CANCELED: "CANCELED", STATUS_ERROR: "ERROR", STATUS_GENERATING: "GENERATING",
                STATUS_WAITING: "WAITING", STATUS_QUEUED: "QUEUED", STATUS_INTERRUPTED: "INTERRUPTED"}
DONE_STATUSES = frozenset({STATUS_DONE})
# The host's not-yet-finished values, all known to doctor.
IN_PROGRESS_STATUSES = frozenset({STATUS_PENDING, STATUS_RUNNING, STATUS_GENERATING, STATUS_WAITING,
                                  STATUS_QUEUED})
# Only RUNNING is Pending (Stop waits for it): it is the one in-progress value ever seen on a tool
# row at Stop, and a call the host runs does move on from it. A row WAITING for an approval that
# never comes, or left QUEUED, may never move, so the other in-progress values are Unverified
# (recorded as unresolved) rather than holding Stop to its retry limit.
PENDING_STATUSES = frozenset({STATUS_RUNNING})
# Explicit allowlist of non-DONE statuses that positively prove a step will not run further.
# Non-terminal, cleared, invalid, unspecified, and unknown future statuses fail closed and keep
# observer liveness open.
TERMINAL_NOT_DONE_STATUSES = frozenset({STATUS_CANCELED, STATUS_ERROR, STATUS_INTERRUPTED})
KNOWN_STATUSES = DONE_STATUSES | IN_PROGRESS_STATUSES | {
    STATUS_UNSPECIFIED, STATUS_INVALID, STATUS_CLEARED, STATUS_CANCELED, STATUS_ERROR, STATUS_INTERRUPTED}
_DONE_ORDER = tuple(sorted(DONE_STATUSES))
_DONE_SQL = ", ".join("?" * len(_DONE_ORDER))
_NOT_DONE_REASONS = {STATUS_CLEARED: "native step content was cleared by the host",
                     STATUS_CANCELED: "native step was cancelled",
                     STATUS_ERROR: "native step failed",
                     STATUS_INTERRUPTED: "native step was interrupted"}
TOOL_SOURCE_BUILTIN = 1
RUN_COMMAND_TYPE = "type.googleapis.com/exa.cortex.core.tools.RunCommand"
# ASSUMPTION: this type URL is inferred from the "FileEdit typed Any" evidence by
# analogy with RunCommand; it was never observed in a captured App row, and the
# tests use hand-built rows. A completed built-in edit whose record has another
# type, or another kind/argument shape, raises UnrecognizedShape: the adapter
# tells the model the edit was not tracked, and `tools/antigravity.py doctor
# --profile app` reports what the App's own stores contain (edit_shape_report).
FILE_EDIT_TYPE = "type.googleapis.com/exa.cortex.core.tools.FileEdit"
# Observed App run_command arguments (App 2.36+ adds NotificationTimeoutSeconds and
# allows BypassSandbox: true; IsDaemon remains unsupported except as explicit false).
COMMAND_ARGS = frozenset({
    "CommandLine", "WaitMsBeforeAsync", "NotificationTimeoutSeconds",
    "toolSummary", "BypassSandbox", "IsDaemon",
})
# FileEdit kinds from the App's descriptor: CREATE=1, OVERWRITE=2, EDIT=3. Each
# edit tool is accepted only with its captured argument keys and kinds.
EDIT_CREATE, EDIT_OVERWRITE, EDIT_EDIT = 1, 2, 3
# write_file's Append argument was captured from agy 1.5.20 and from the App's own store as
# exactly {Path, Content, Append: true} (Content a string), recorded as an OVERWRITE of its Path.
APPEND_ARGS = frozenset({"Path", "Content", "Append"})
# App 2.36+ batch edit_file carries exactly {Path, Edits: [{Target: str, Replacement: str}, ...]}
# as an EDIT FileEdit whose path field matches Path.
BATCH_EDIT_ARGS = frozenset({"Path", "Edits"})
BATCH_EDIT_ITEM_KEYS = frozenset({"Target", "Replacement"})
MAX_BATCH_EDITS = 1000
EDIT_TOOLS = {"write_file": (frozenset({"Path", "Content", "Overwrite", "Append"}),
                             frozenset({EDIT_CREATE, EDIT_OVERWRITE})),
              "edit_file": (frozenset({"Path", "Replacement", "Target", "Edits"}), frozenset({EDIT_EDIT}))}
# Step metadata (step_payload field 5) timestamps, each a protobuf Timestamp {1: seconds,
# 2: nanos}. Field 8 is completed_at (present on every terminal row). Field 32 is when the
# host started executing the call: on agy 1.5.22 and App rows, in a batch the host ran in
# order, each call's field 32 is its predecessor's field 8 plus about 2 ms, and it is never
# before the step's created_at (field 1). Only used to order an edit's completion before a
# command's start; a missing or malformed time proves no order.
STEP_STARTED_AT, STEP_COMPLETED_AT = 32, 8
MAX_PAYLOAD = 1024 * 1024
MAX_FIELDS = 4096
MAX_TEXT = 65536
# Serialized JSON arguments of a supported, identified FileEdit (they carry file
# content), bounded within the per-row payload cap.
MAX_EDIT_ARGS = 768 * 1024
# Deepest array/object nesting accepted in native tool arguments. Real arguments nest a few
# levels. The cap is checked before parsing, so deep input is refused the same way on every
# Python: from 3.14, json.loads no longer raises RecursionError at the interpreter's limit.
MAX_JSON_DEPTH = 64


class Unverified(Exception):
    """The native store does not prove this exact step."""

    def __init__(self, message="", *, call_id=None):
        super().__init__(message)
        self.call_id = call_id


class UnrecognizedShape(Unverified):
    """A completed built-in edit's native record does not have the assumed shape.

    Unlike other Unverified outcomes (a failed edit, a different path), this means
    the App's record format differs from what this module was written for, so
    every edit of that shape would go untracked. Callers must make it visible.
    """


class NotDone(Unverified):
    """The exact native call's own row has a status other than DONE (cleared, cancelled, failed,
    interrupted, in progress but not observed at Stop, or unknown). Unlike missing or
    mismatched evidence, the host reported what became of the step; ``status`` is its value."""

    def __init__(self, message, status, call_id, call_args=None):
        super().__init__(message)
        self.status = status
        self.call_id = call_id
        self.call_args = call_args  # the call's own arguments (a dict), or None if unreadable


def _unique_object_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise Unverified("native tool arguments contain duplicate JSON keys")
        out[key] = value
    return out


def _json_depth_exceeds(text, limit=MAX_JSON_DEPTH):
    """True when array/object nesting in ``text`` goes deeper than ``limit``.

    Brackets inside JSON strings are skipped. Malformed text is left for json.loads to refuse."""
    depth, in_string, escaped = 0, False, False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                return True
        elif char in "]}":
            depth -= 1
    return False


def _loads_unique_json(text):
    """Parse one JSON value, rejecting duplicate object keys at every nesting level."""
    if isinstance(text, str) and _json_depth_exceeds(text):
        raise Unverified("native tool arguments are not JSON (nested too deeply)")
    try:
        return json.loads(text, object_pairs_hook=_unique_object_pairs)
    except Unverified:
        raise
    except (TypeError, ValueError, RecursionError) as error:
        raise Unverified("native tool arguments are not JSON") from error


def _not_done_args(call):
    """A not-done row's call arguments, so a caller can check the row is its call; else None."""
    try:
        args = _loads_unique_json(_text(call, 3, limit=MAX_TEXT))
    except Unverified:
        return None
    return args if isinstance(args, dict) else None


class Pending(Exception):
    """The exact native call exists but has not reached a terminal state."""

    def __init__(self, call_id):
        super().__init__("native step still running")
        self.call_id = call_id


# ---- Bounded protobuf wire decoding (only the fields named below) -----------------------------

def _varint(blob, i):
    result = 0
    for n in range(10):
        if i >= len(blob):
            raise Unverified("truncated varint")
        b = blob[i]
        i += 1
        result |= (b & 0x7F) << (7 * n)
        if b < 0x80:
            return result, i
    raise Unverified("overlong varint")


def fields(blob):
    """{field: [(wire, value), ...]} for one message; malformed input is Unverified."""
    if not isinstance(blob, (bytes, bytearray)) or len(blob) > MAX_PAYLOAD:
        raise Unverified("message missing or over bound")
    out, i, count = {}, 0, 0
    while i < len(blob):
        tag, i = _varint(blob, i)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise Unverified("zero field number")
        if wire == 0:
            value, i = _varint(blob, i)
        elif wire in (1, 2, 5):
            size = 8 if wire == 1 else 4 if wire == 5 else None
            if size is None:
                size, i = _varint(blob, i)
            if i + size > len(blob):
                raise Unverified("truncated field")
            value, i = bytes(blob[i:i + size]), i + size
        else:
            raise Unverified("unsupported wire type")
        count += 1
        if count > MAX_FIELDS:
            raise Unverified("field bound exceeded")
        out.setdefault(number, []).append((wire, value))
    return out


def _one(message, number, wire, *, required=True):
    values = message.get(number, [])
    if len(values) > 1:
        raise Unverified(f"duplicate field {number}")
    if not values:
        if required:
            raise Unverified(f"missing field {number}")
        return None
    if values[0][0] != wire:
        raise Unverified(f"wrong wire type for field {number}")
    return values[0][1]


def _message(message, number, *, required=True):
    raw = _one(message, number, 2, required=required)
    return None if raw is None else fields(raw)


def _text(message, number, *, required=True, limit=None):
    raw = _one(message, number, 2, required=required)
    if raw is None:
        return None
    if len(raw) > (MAX_TEXT if limit is None else limit):
        raise Unverified(f"text field {number} over bound")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Unverified(f"text field {number} is not UTF-8") from error


def _flag(message, number):
    value = _one(message, number, 0, required=False)
    if value not in (None, 0, 1):
        raise Unverified(f"invalid boolean field {number}")
    return value == 1


def _step_time_ns(payload, number):
    """One step-metadata Timestamp in nanoseconds since the epoch, or None if absent or malformed."""
    try:
        stamp = _message(_message(fields(payload), 5), number, required=False)
        if stamp is None:
            return None
        seconds = _one(stamp, 1, 0, required=False) or 0
        nanos = _one(stamp, 2, 0, required=False) or 0
    except Unverified:
        return None
    if not 0 < seconds < 1 << 40 or not 0 <= nanos < 10**9:
        return None
    return seconds * 10**9 + nanos


def _int32(value):
    if value >= 1 << 63:
        value -= 1 << 64
    if not -(1 << 31) <= value < 1 << 31:
        raise Unverified("int32 out of range")
    return value


# ---- Exact store access ------------------------------------------------------------------------

def store_path(cid, root=None):
    return Path.home().joinpath(*(root or STORE_ROOT), f"{cid}.db")


def _check_owned(path, *, directory=False):
    info = os.lstat(path)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode):
        raise Unverified(f"unexpected native store entry type: {path.name}")
    if not directory and info.st_nlink != 1:
        raise Unverified(f"hard-linked native store file: {path.name}")
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Unverified(f"unexpected native store ownership or permissions: {path.name}")
    return info.st_dev, info.st_ino


def _validate(path):
    if not path.is_absolute() or ".." in path.parts:
        raise Unverified("native store path is not exact")
    for parent in reversed((path, *path.parents)):
        if parent.is_symlink():
            raise Unverified("linked native store path")
    if not path.exists():
        raise Unverified("native store unavailable")
    _check_owned(path.parent, directory=True)
    identity = _check_owned(path)
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.is_symlink() or side.exists():
            _check_owned(side)
    return identity


# A private snapshot is bounded and retried while the App is writing.
MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024
SNAPSHOT_ATTEMPTS = 5


def _file_identity(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


SNAPSHOT_CHUNK = 1024 * 1024
# Private snapshot directories not yet removed (see `discard_snapshots`).
_LIVE_SNAPSHOTS = set()


def discard_snapshots():
    """Remove the snapshot directories still in use. A hook past its hard deadline calls this
    before it exits without unwinding, so no copy of the store is left in the temp directory."""
    for directory in list(_LIVE_SNAPSHOTS):
        shutil.rmtree(directory, ignore_errors=True)
        _LIVE_SNAPSHOTS.discard(directory)


def _copy(source, target, deadline):
    """copyfileobj, but checked against ``deadline`` (a monotonic time) between chunks."""
    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise Unverified("no time left to snapshot the native store")
        chunk = source.read(SNAPSHOT_CHUNK)
        if not chunk:
            return
        target.write(chunk)


def _snapshot(path, directory, deadline=None):
    """Copy the store and its WAL with plain reads; both must be unchanged across the copy.

    With ``deadline`` (a monotonic time), a copy or retry that would run past it raises
    Unverified instead: a hook with a hard bound gives up rather than overrun it."""
    wal = path.with_name(path.name + "-wal")
    copy = Path(directory) / "store.db"
    for _ in range(SNAPSHOT_ATTEMPTS):
        if deadline is not None and time.monotonic() > deadline:
            raise Unverified("no time left to snapshot the native store")
        before = (_file_identity(path), _file_identity(wal))
        if before[0] is None:
            raise Unverified("native store unavailable")
        if before[0][2] + (before[1][2] if before[1] else 0) > MAX_SNAPSHOT_BYTES:
            raise Unverified("native store exceeds the snapshot bound")
        for stale in (copy, copy.with_name("store.db-wal"), copy.with_name("store.db-shm")):
            stale.unlink(missing_ok=True)
        try:
            with open(path, "rb") as source, open(copy, "xb") as target:
                _copy(source, target, deadline)
            if before[1] is not None:
                with open(wal, "rb") as source, open(copy.with_name("store.db-wal"), "xb") as target:
                    _copy(source, target, deadline)
        except FileNotFoundError:
            continue
        if deadline is not None and time.monotonic() > deadline:
            raise Unverified("no time left to snapshot the native store")  # the last read ran over
        if (_file_identity(path), _file_identity(wal)) == before:
            return copy
    raise Unverified("native store kept changing during its snapshot")


def _session(cid, work, root=None, deadline=None):
    """Run work(connection) on a query-only connection to a private snapshot of the exact store.

    ``deadline`` (a monotonic time) bounds the snapshot copy; see `_snapshot`."""
    path = store_path(cid, root)
    directory = None
    try:
        before = _validate(path)
        directory = tempfile.mkdtemp(prefix="mycelium-app-store-")
        _LIVE_SNAPSHOTS.add(directory)
        copy = _snapshot(path, directory, deadline)
        connection = sqlite3.connect(copy.as_uri(), uri=True, timeout=1, isolation_level=None)
        if hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):  # Python 3.12+
            # Closing the copy would otherwise checkpoint its WAL into it: time a hook lacks.
            connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    except (OSError, sqlite3.Error) as error:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
            _LIVE_SNAPSHOTS.discard(directory)
        raise Unverified(f"native store unavailable ({type(error).__name__})") from error
    except Unverified:
        if directory:
            shutil.rmtree(directory, ignore_errors=True)
            _LIVE_SNAPSHOTS.discard(directory)
        raise
    try:
        connection.execute("PRAGMA query_only = ON")
        if connection.execute("PRAGMA query_only").fetchone() != (1,):
            raise Unverified("native store connection is not query-only")
        if connection.execute("PRAGMA user_version").fetchone() != (USER_VERSION,):
            raise Unverified("unexpected native store version")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(steps)")}
        if not COLUMNS <= columns:
            raise Unverified("unexpected native store schema")
        result = work(connection)
    except sqlite3.Error as error:
        raise Unverified(f"native store read failed ({type(error).__name__})") from error
    finally:
        connection.close()
        shutil.rmtree(directory, ignore_errors=True)
        _LIVE_SNAPSHOTS.discard(directory)
    try:
        if _validate(path) != before:
            raise Unverified("native store changed identity during read")
    except OSError as error:
        raise Unverified("native store disappeared during read") from error
    return result


def read_row(cid, step, root=None):
    """(status, payload bytes) for exactly one native step row, or Unverified."""
    if not isinstance(step, int) or isinstance(step, bool) or step < 0:
        raise Unverified("invalid native step index")
    rows = _session(cid, lambda connection: connection.execute(
        "SELECT step_type, status, step_format, length(step_payload), "
        "CASE WHEN length(step_payload) <= ? THEN step_payload END FROM steps WHERE idx = ? LIMIT 2",
        (MAX_PAYLOAD, step)).fetchall(), root)
    return _checked_row(rows)


def _checked_row(rows):
    """(status, payload bytes) from the rows read for one native step, or Unverified."""
    if not rows:
        raise Unverified("native step row missing")
    if len(rows) != 1:
        raise Unverified("duplicate native step rows")
    step_type, status, step_format, size, payload = rows[0]
    if step_type != STEP_GENERIC or step_format != STEP_FORMAT or not isinstance(status, int):
        raise Unverified("unexpected native step type or format")
    if payload is None or not isinstance(payload, bytes) or size != len(payload):
        raise Unverified("native step payload missing or over bound")
    return status, payload


def command_args_supported(args):
    """Only the observed argument keys, a command line, valid optional flags, and no daemon request."""
    if not (isinstance(args, dict) and set(args) <= COMMAND_ARGS
            and isinstance(args.get("CommandLine"), str) and bool(args["CommandLine"])):
        return False
    if type(args.get("BypassSandbox", False)) is not bool:
        return False
    if args.get("IsDaemon", False) is not False:
        return False
    if "NotificationTimeoutSeconds" in args:
        timeout = args["NotificationTimeoutSeconds"]
        if type(timeout) is not int or timeout <= 0:
            return False
    return True


def _decode_tool(cid, step, status, payload, tool_names, expected_type):
    """Shared identity checks: (name, call_id, args, typed fields, generic response, source step)."""
    root = fields(payload)
    if _one(root, 1, 0) != STEP_GENERIC or _one(root, 4, 0) != status:
        raise Unverified("native step header disagrees with its row")
    metadata = _message(root, 5)
    call = _message(metadata, 4)
    call_id, name = _text(call, 1), _text(call, 2)
    if not call_id or name not in tool_names:
        raise Unverified("native step is a different tool call")
    origin = _message(metadata, 20)
    source_step = _one(origin, 2, 0, required=False) or 0
    # Exact captured rows carry their own result index here (row 4 -> 4, row 6 -> 6).
    if _text(origin, 4) != cid or source_step != step:
        raise Unverified("native step belongs to a different conversation or step")
    if _one(metadata, 38, 0) != TOOL_SOURCE_BUILTIN:
        raise Unverified("native tool is not built in")
    if status in PENDING_STATUSES:
        raise Pending(call_id)
    if status in IN_PROGRESS_STATUSES:
        raise NotDone(f"native step status {STATUS_NAMES[status]} (in progress, not observed at Stop) "
                      f"(status {status})", status, call_id, _not_done_args(call))
    if status not in DONE_STATUSES:
        # Before any typed decode: a cleared, cancelled or failed row has no typed result, and
        # that is not an unrecognised edit shape.
        raise NotDone(f"{_NOT_DONE_REASONS.get(status, 'native step did not complete')} (status {status})",
                      status, call_id, _not_done_args(call))
    try:
        _message(metadata, 8)  # completed_at must be present on a terminal row
        try:
            response = _message(_message(root, 140), 2)
            typed = _message(response, 6)
            type_url = _text(typed, 1)
        except Unverified as error:
            if name in EDIT_TOOLS and expected_type == FILE_EDIT_TYPE:
                raise UnrecognizedShape(f"native edit result has no typed record ({error})") from error
            raise
        if type_url != expected_type:
            if name in EDIT_TOOLS and expected_type == FILE_EDIT_TYPE:
                raise UnrecognizedShape("native edit result type is not the assumed FileEdit")
            raise Unverified("native result has an unexpected type")
        # Arguments are parsed only after tool and result type are identified; only a
        # supported FileEdit gets the larger bound. Their content is never returned.
        limit = MAX_EDIT_ARGS if name in EDIT_TOOLS and expected_type == FILE_EDIT_TYPE else MAX_TEXT
        args = _loads_unique_json(_text(call, 3, limit=limit))
        if not isinstance(args, dict):
            raise Unverified("native tool arguments are not an object")
        return name, call_id, args, fields(_one(typed, 2, 2)), response, source_step
    except Unverified as error:
        if error.call_id is None:
            error.call_id = call_id
        raise


# Payload bytes one unposted-command batch reads at most (the Stop-time edit scan's bound).
MAX_UNPOSTED_BYTES = 4 * 1024 * 1024


def unposted_command_states(cid, steps, *, root=None, deadline=None, expected_calls=None,
                            observed_calls=None):
    """(not_done_map, active_steps) for run_command steps that got a PreToolUse and no PostToolUse.

    ``not_done_map`` is {step: NotDone} for rows the host definitely reported as not done with
    supported command arguments (read from one snapshot of the store). ``active_steps`` is the
    set of requested steps not proven to have reached a terminal state: every requested step
    starts in ``active_steps`` and is removed only when its row is read cleanly and proves
    either DONE or a terminal (non-in-progress) NotDone for this exact conversation, step, and
    built-in ``run_command``. When ``expected_calls`` maps ``step`` to a non-None value, the
    decoded row's ``call_id`` must also equal that non-empty string (both on DONE and NotDone);
    a replacement or malformed expectation stays in ``active_steps`` and is excluded from
    ``not_done_map``. When ``observed_calls`` is provided (a ``dict``), every validated built-in
    ``run_command`` ``call_id`` observed for ``(cid, step)`` (unless rejected by ``expected_calls``)
    is recorded as ``observed_calls[step] = call_id``. Missing rows, RUNNING/in-progress rows,
    undecodable/Unverified rows, duplicate/oversized rows, steps past bounds, deadline expiry,
    and store errors all stay in ``active_steps`` (fail closed).
    """
    all_steps = sorted({s for s in steps if isinstance(s, int) and not isinstance(s, bool) and s >= 0})
    if not all_steps:
        return {}, set()
    active = set(all_steps)
    if expected_calls is not None and not isinstance(expected_calls, dict):
        return {}, active
    kept = all_steps[:MAX_EXACT_STEPS]
    if deadline is not None and time.monotonic() >= deadline:
        return {}, active

    def read(connection):
        if deadline is not None:
            connection.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, SCAN_CHECK_STEPS)
        # Count and size each index first, reading no payload: a duplicated index is rejected
        # unread, and the batch stops before its payloads pass the byte bound.
        sizes = {}
        for idx, copies, size in connection.execute(
                "SELECT idx, count(*), max(length(step_payload)) FROM steps "
                f"WHERE idx IN ({', '.join('?' * len(kept))}) GROUP BY idx", kept):
            if copies == 1 and isinstance(size, int) and size <= MAX_PAYLOAD:
                sizes[idx] = size
        chosen, total = [], 0
        for step in kept:
            if step in sizes:
                if total + sizes[step] > MAX_UNPOSTED_BYTES:
                    break
                total += sizes[step]
                chosen.append(step)
        if not chosen:
            return {}
        rows = {}
        cursor = connection.execute(
            "SELECT idx, step_type, status, step_format, length(step_payload), "
            "CASE WHEN length(step_payload) <= ? THEN step_payload END FROM steps "
            f"WHERE idx IN ({', '.join('?' * len(chosen))}) LIMIT ?", (MAX_PAYLOAD, *chosen, len(chosen)))
        for row in cursor:  # one row per chosen index: a private snapshot cannot change between queries
            rows.setdefault(row[0], []).append(row[1:])
        return rows

    try:
        rows = _session(cid, read, root, deadline)
    except Unverified:
        return {}, active
    found = {}
    for step in sorted(rows):
        if deadline is not None and time.monotonic() > deadline:
            break
        has_expected = expected_calls is not None and step in expected_calls and expected_calls[step] is not None
        expected_call = expected_calls[step] if has_expected else None
        if has_expected and (not isinstance(expected_call, str) or not expected_call):
            continue
        try:
            status, payload = _checked_row(rows[step])
            _, call_id, _, result, _, _ = _decode_tool(
                cid, step, status, payload, {"run_command"}, RUN_COMMAND_TYPE
            )
            if has_expected and call_id != expected_call:
                continue
            if observed_calls is not None and isinstance(call_id, str) and call_id:
                observed_calls[step] = call_id
            if not _flag(result, 2) and not _flag(result, 8):
                active.discard(step)
        except Pending as pending:
            if (observed_calls is not None and isinstance(pending.call_id, str) and pending.call_id
                    and (not has_expected or pending.call_id == expected_call)):
                observed_calls[step] = pending.call_id
        except NotDone as not_done:
            if has_expected and not_done.call_id != expected_call:
                continue
            if observed_calls is not None and isinstance(not_done.call_id, str) and not_done.call_id:
                observed_calls[step] = not_done.call_id
            if command_args_supported(not_done.call_args):
                found[step] = not_done
            if not_done.status in TERMINAL_NOT_DONE_STATUSES:
                active.discard(step)
        except Unverified as err:
            if (observed_calls is not None and isinstance(err.call_id, str) and err.call_id
                    and (not has_expected or err.call_id == expected_call)):
                observed_calls[step] = err.call_id
    return found, active


def unposted_command_statuses(cid, steps, *, root=None, deadline=None):
    """The host's own NotDone for each run_command step that got a PreToolUse and no PostToolUse.

    Returns {step: NotDone}, read from one snapshot of the store however many steps are asked
    about (each snapshot copies the whole store and WAL). With no Post there is no hook command
    line to compare, so a row must be this exact call by every other check (conversation, step,
    built-in run_command) and carry a supported command of its own. Only a definite not-done
    status is returned: a RUNNING row may still finish, and a DONE row, an unreadable row or
    another call says nothing about why no Post came.

    At most MAX_EXACT_STEPS steps (the lowest) are read, and only while their payloads fit in
    MAX_UNPOSTED_BYTES together; an index with more than one row is rejected without reading
    any of its payloads. ``deadline`` (a monotonic time) bounds the snapshot copy, the queries
    and the decoding: a store that cannot be read by then, or at all, yields {}, and a step not
    decoded by then is left out. A step left out keeps the record it would have had without the
    host's reason.
    """
    return unposted_command_states(cid, steps, root=root, deadline=deadline)[0]


def command(cid, step, expected, *, root=None):
    """Verified {call_id, cwd, exit_code, source_step, started_ns} for one exact App or CLI run_command
    step (``started_ns``: when the host started it, or None)."""
    status, payload = read_row(cid, step, root)
    try:
        call_id, args, result, response, source_step = _decode_tool(
            cid, step, status, payload, {"run_command"}, RUN_COMMAND_TYPE)[1:]
    except NotDone as not_done:
        # The host's status describes this hook call only if the row is that exact command.
        if not command_args_supported(not_done.call_args) or not_done.call_args.get("CommandLine") != expected:
            raise Unverified("native command arguments differ from the hook call",
                             call_id=not_done.call_id) from not_done
        raise
    try:
        if not command_args_supported(args) or args.get("CommandLine") != expected:
            raise Unverified("native command arguments differ from the hook call")
        exit_code = _int32(_one(result, 1, 0, required=False) or 0)
        bypass = args.get("BypassSandbox", False) is True
        sandbox = _message(result, 3, required=not bypass)
        if _flag(result, 2) or _flag(result, 8):
            raise Unverified("native command timed out or has an unknown exit")
        if _flag(result, 4):
            raise Unverified("native command used trusted CLI execution")
        sandboxed = False if sandbox is None else _flag(sandbox, 1)
        if not bypass and not sandboxed:
            raise Unverified("native command did not run in the App sandbox")
        command_line, cwd = _text(result, 6), _text(result, 7)
        if command_line != expected:
            raise Unverified("native command line differs from the hook call")
        # Structured terminal block; field 4 (stdout) is never decoded.
        block = _message(_message(_message(response, 3), 10), 3)
        explicit = _one(block, 3, 0)
        if (_text(block, 1) != command_line or _text(block, 2) != cwd or
                _int32(explicit) != exit_code):
            raise Unverified("typed command result and terminal block disagree")
        if not cwd or "\0" in cwd or not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd:
            raise Unverified("native working directory is not canonical")
    except Unverified as error:
        if error.call_id is None:
            error.call_id = call_id
        raise
    return {"call_id": call_id, "cwd": cwd, "exit_code": exit_code, "source_step": source_step,
            "started_ns": _step_time_ns(payload, STEP_STARTED_AT)}


def _edit_from(cid, step, status, payload, tool_names, expected_path=None):
    """The shared edit validator for callback and recovery evidence.

    Only captured shapes are supported: write_file {Path, Content, Overwrite} as
    CREATE or OVERWRITE, write_file {Path, Content, Append: true} as OVERWRITE (agy
    1.5.20 and the App), edit_file {Path, Replacement, Target} as EDIT, and batch
    edit_file {Path, Edits: [{Target, Replacement}, ...]} as EDIT (App 2.36+), each
    a built-in, terminal, typed FileEdit whose kind (field 1) and path (field 2)
    match the tool and its exact canonical ``Path`` argument. A callback also
    binds the hook's own path (``expected_path``).
    """
    name, call_id, args, result, _, source_step = _decode_tool(
        cid, step, status, payload, set(tool_names) & set(EDIT_TOOLS), FILE_EDIT_TYPE)
    keys, kinds = EDIT_TOOLS[name]
    path = args.get("Path")
    if set(args) - keys:
        raise UnrecognizedShape("native edit arguments have unrecognised keys")
    if (not isinstance(path, str) or not path or "\0" in path
            or not os.path.isabs(path) or os.path.normpath(path) != path):
        raise UnrecognizedShape("native edit arguments have an invalid Path")
    if expected_path is not None and path != expected_path:
        raise Unverified("native edit arguments differ from the hook call")
    kind = _one(result, 1, 0, required=False)
    if kind not in kinds:
        raise UnrecognizedShape("native edit kind does not match its tool")
    append = args.get("Append", False)
    if append is not False and (append is not True or set(args) != APPEND_ARGS or kind != EDIT_OVERWRITE
                                or not isinstance(args["Content"], str)):
        raise UnrecognizedShape("native append arguments do not match a captured append")
    if name == "edit_file" and "Edits" in args:
        edits = args["Edits"]
        if (set(args) != BATCH_EDIT_ARGS or not isinstance(edits, list)
                or not 1 <= len(edits) <= MAX_BATCH_EDITS
                or not all(isinstance(item, dict) and set(item) == BATCH_EDIT_ITEM_KEYS
                           and isinstance(item["Target"], str) and isinstance(item["Replacement"], str)
                           for item in edits)):
            raise UnrecognizedShape("native batch edit arguments do not match a captured edit")
    try:
        recorded = _text(result, 2)
    except Unverified as error:  # absent, repeated or non-text path field: format drift
        raise UnrecognizedShape("native edit record has no single text path field") from error
    if recorded != path:
        raise Unverified("native edit path differs from its arguments")
    # An append's Content is only the appended text, so it never proves the file's bytes.
    content = args.get("Content") if name == "write_file" and not append else None
    try:
        # Only a digest, never the content: it ties a later observed file to these bytes.
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest() if isinstance(content, str) else None
    except UnicodeEncodeError:
        digest = None
    return {"call_id": call_id, "path": path, "kind": kind, "tool": name, "source_step": source_step,
            "content_sha256": digest, "completed_ns": _step_time_ns(payload, STEP_COMPLETED_AT)}


def edit(cid, step, tool_name, expected_path, *, root=None):
    """Verified edit evidence for one exact App or CLI PostToolUse callback."""
    if tool_name not in EDIT_TOOLS:
        raise Unverified("unsupported native edit tool")
    status, payload = read_row(cid, step, root)
    return _edit_from(cid, step, status, payload, {tool_name}, expected_path)


# Stop-time recovery bounds: rows, materialized bytes, and SQLite work/time.
MAX_SCAN_ROWS = 64
MAX_SCAN_BYTES = 4 * 1024 * 1024
MAX_SCAN_VM_STEPS = 20_000_000
SCAN_CHECK_STEPS = 1000  # SQLite instructions between work/time checks
SCAN_SECONDS = 2.0
MAX_SCAN_REASONS = 32


MAX_EXACT_STEPS = 64


def recover_edits(cid, after, through, *, seconds=SCAN_SECONDS, root=None, steps=None,
                  bound_snapshot=False):
    """Committed verified edits with ``after < idx <= through``, from one read-only snapshot.

    Returns {"status": "complete" | "truncated", "edits": [...], "rejected": {idx: reason}}.
    The type marker is only a coarse SQL prefilter; every candidate passes the shared
    validator. A store that cannot be read raises Unverified; a scan that hits a row,
    byte, work, or time bound reports ``truncated`` and is never complete.

    ``steps`` limits the scan to those exact indexes (within the range), so rows nobody
    asked about cannot use up its row and byte bounds. With ``bound_snapshot``, ``seconds``
    bounds the snapshot copy too, not only the query (a hook under a hard deadline).
    """
    for value in (after, through):
        if not isinstance(value, int) or isinstance(value, bool) or value < -1:
            raise Unverified("invalid recovery range")
    if steps is not None:
        steps = sorted(set(steps))
        if not steps or len(steps) > MAX_EXACT_STEPS or not all(
                isinstance(k, int) and not isinstance(k, bool) and k >= 0 for k in steps):
            raise Unverified("invalid recovery steps")
    marker = FILE_EDIT_TYPE.encode()
    deadline = time.monotonic() + max(0.0, seconds)
    work = {"steps": 0}

    def scan(connection):
        def guard():
            work["steps"] += SCAN_CHECK_STEPS
            return 1 if work["steps"] > MAX_SCAN_VM_STEPS or time.monotonic() > deadline else 0

        connection.set_progress_handler(guard, SCAN_CHECK_STEPS)
        rows, size, status = [], 0, "complete"
        try:
            # One SELECT is one committed read snapshot.
            cursor = connection.execute(
                "SELECT idx, status, length(step_payload), CASE WHEN length(step_payload) <= ? THEN step_payload END, "
                # Uniqueness over every row with this idx, in the same statement snapshot.
                "(SELECT count(*) FROM steps AS other WHERE other.idx = steps.idx) "
                "FROM steps WHERE idx > ? AND idx <= ? AND step_type = ? AND step_format = ? "
                f"AND status IN ({_DONE_SQL}) AND instr(step_payload, ?) > 0"
                + (f" AND idx IN ({', '.join('?' * len(steps))})" if steps is not None else "")
                + " ORDER BY idx LIMIT ?",
                (MAX_PAYLOAD, after, through, STEP_GENERIC, STEP_FORMAT, *_DONE_ORDER, marker,
                 *(steps or ()), MAX_SCAN_ROWS + 1))
            for row in cursor:
                if len(rows) == MAX_SCAN_ROWS:
                    status = "truncated"
                    break
                size += row[2] or 0
                if size > MAX_SCAN_BYTES:
                    status = "truncated"
                    break
                rows.append(row)
        except sqlite3.OperationalError as error:
            if "interrupted" not in str(error):
                raise
            status = "truncated"
        return status, rows

    status, rows = _session(cid, scan, root, deadline if bound_snapshot else None)
    edits, rejected = [], {}
    for idx, row_status, size, payload, copies in rows:
        try:
            if copies != 1:
                raise Unverified("duplicate native step rows")
            if payload is None or size != len(payload):
                raise Unverified("native step payload missing or over bound")
            edits.append(dict(_edit_from(cid, idx, row_status, payload, EDIT_TOOLS), step=idx))
        except (Unverified, Pending) as error:
            if len(rejected) < MAX_SCAN_REASONS:
                rejected[str(idx)] = str(error)[:200]
    return {"status": status, "edits": edits, "rejected": rejected}


# ---- Doctor: does the App's own edit record match the assumed shape? ------------------------------

MAX_SHAPE_CONVERSATIONS = 20
# The status census counts only the tool calls this reader verifies: the edit tools and
# run_command. A row's call name is its call message's field 2 (tag 0x12, then the length), which
# App 2.36.0 and agy 1.5.25 rows carry within their first ~60 bytes; the window leaves room for
# longer call IDs. Matching the encoded field, not the bare word, keeps a read_file row whose
# arguments mention a tool name out of the count.
CENSUS_TOOLS = (*EDIT_TOOLS, "run_command")
# Argument forms the App added in 2.36 (#270). edit_shape_report counts how many completed,
# supported calls used each one, so a live audit can say whether it exercised them: 0 means
# no host sent that form in the stores scanned.
WIRE_SHAPES = ("edit_file_batch", "run_command_notification_timeout", "run_command_bypass_sandbox")
CENSUS_NAME_WINDOW = 512
_RUN_COMMAND_NAME_TAG = b"\x12" + bytes([len("run_command")]) + b"run_command"
_CENSUS_NAME_TAGS = tuple(b"\x12" + bytes([len(name)]) + name.encode() for name in CENSUS_TOOLS)
MAX_SHAPE_ROWS = 200


def edit_shape_report(*, max_conversations=MAX_SHAPE_CONVERSATIONS, max_rows=MAX_SHAPE_ROWS, root=None,
                      conversation=None):
    """Read-only census of completed built-in edit rows in the newest App (or ROOT) stores,
    or only in CONVERSATION's store when one is named (a live probe's own evidence).

    status: "unavailable" (no readable store), "no-evidence" (no completed edit
    rows yet), "recognized" (every edit row has the assumed FileEdit shape), or
    "unrecognized" (at least one does not, so such edits go untracked). ``wire_shapes`` counts
    the recognized edit rows and completed run_command rows with supported arguments that used
    each argument form in WIRE_SHAPES (at most ``max_rows`` command rows per store): forms the
    host sent, not a verification of each command's result. ``conversations`` lists the
    stores scanned. ``statuses`` counts
    the edit and command tool steps this reader verifies (CENSUS_TOOLS: generic step type and
    format, non-NULL status) by status value; ``unknown_statuses`` lists those values outside the hosts' known enum
    (KNOWN_STATUSES), which this reader would treat as not done.
    """
    import uuid
    report = {"status": "unavailable", "conversations_scanned": 0, "edit_rows": 0,
              "recognized": 0, "unrecognized": 0, "reasons": {}, "assumed_type": FILE_EDIT_TYPE,
              "statuses": {}, "unknown_statuses": [], "wire_shapes": dict.fromkeys(WIRE_SHAPES, 0),
              "conversations": []}
    directory = Path.home().joinpath(*(root or STORE_ROOT))
    try:
        if directory.is_symlink() or not directory.is_dir():
            return report
        stores = []
        for entry in directory.iterdir():
            try:
                if (entry.suffix == ".db" and str(uuid.UUID(entry.stem)) == entry.stem and not entry.is_symlink()
                        and conversation in (None, entry.stem)):
                    stores.append((entry.stat().st_mtime, entry.stem))
            except (ValueError, OSError):
                continue
    except OSError:
        return report
    edit_tags = tuple(b"\x12" + bytes([len(name)]) + name.encode() for name in EDIT_TOOLS)
    for _, cid in sorted(stores, reverse=True)[:max_conversations]:
        try:
            rows, census, commands = _session(cid, lambda connection: (connection.execute(
                "SELECT idx, status, step_payload FROM steps WHERE step_type = ? AND step_format = ? "
                f"AND status IN ({_DONE_SQL}) AND length(step_payload) <= ? AND ("
                # The encoded tool name, not the bare word, so another tool's row that only
                # mentions an edit tool cannot use up the row limit. Searched across the whole
                # (bounded) payload: a long call id can push the name past any fixed window.
                + " OR ".join(["instr(step_payload, ?) > 0"] * len(edit_tags))
                + ") ORDER BY idx DESC LIMIT ?",
                (STEP_GENERIC, STEP_FORMAT, *_DONE_ORDER, MAX_PAYLOAD, *edit_tags, max_rows)).fetchall(),
                # The status of every edit and command step this reader verifies, so a value
                # the host adds after an update is visible. Other tools, other step types and
                # NULL statuses are not read, so they are not counted.
                connection.execute(
                    "SELECT status, count(*) FROM steps WHERE step_type = ? AND step_format = ? "
                    "AND status IS NOT NULL AND ("
                    + " OR ".join(["instr(substr(step_payload, 1, ?), ?) > 0"] * len(_CENSUS_NAME_TAGS))
                    + ") GROUP BY status",
                    (STEP_GENERIC, STEP_FORMAT,
                     *(v for tag in _CENSUS_NAME_TAGS for v in (CENSUS_NAME_WINDOW, tag)))).fetchall(),
                connection.execute(
                    "SELECT idx, status, step_payload FROM steps WHERE step_type = ? AND step_format = ? "
                    f"AND status IN ({_DONE_SQL}) AND length(step_payload) <= ? "
                    # The encoded tool name, as for edits above.
                    "AND instr(step_payload, ?) > 0 ORDER BY idx DESC LIMIT ?",
                    (STEP_GENERIC, STEP_FORMAT, *_DONE_ORDER, MAX_PAYLOAD,
                     _RUN_COMMAND_NAME_TAG, max_rows)).fetchall()), root)
        except Unverified:
            continue
        report["conversations_scanned"] += 1
        report["conversations"].append(cid)
        for status, count in census:
            key = str(status)
            report["statuses"][key] = report["statuses"].get(key, 0) + count
            value = status if isinstance(status, int) else str(status)  # the report is JSON
            if value not in KNOWN_STATUSES and value not in report["unknown_statuses"]:
                report["unknown_statuses"].append(value)
                report["unknown_statuses"].sort(key=lambda v: (isinstance(v, str), str(v).zfill(20)))
        for idx, status, payload in rows:
            try:
                edit_record = _edit_from(cid, idx, status, payload, EDIT_TOOLS)
                report["recognized"] += 1
                if edit_record["tool"] == "edit_file" and "Edits" in _decode_tool(
                        cid, idx, status, payload, {"edit_file"}, FILE_EDIT_TYPE)[2]:
                    report["wire_shapes"]["edit_file_batch"] += 1
            except UnrecognizedShape as error:
                report["unrecognized"] += 1
                reason = str(error)[:200]
                report["reasons"][reason] = report["reasons"].get(reason, 0) + 1
            except (Unverified, Pending):
                continue  # not a completed built-in edit call (another tool, failed, ...)
        for idx, status, payload in commands:
            try:
                args = _decode_tool(cid, idx, status, payload, {"run_command"}, RUN_COMMAND_TYPE)[2]
            except (Unverified, Pending):
                continue
            if not command_args_supported(args):
                continue
            if "NotificationTimeoutSeconds" in args:
                report["wire_shapes"]["run_command_notification_timeout"] += 1
            if args.get("BypassSandbox") is True:
                report["wire_shapes"]["run_command_bypass_sandbox"] += 1
    report["edit_rows"] = report["recognized"] + report["unrecognized"]
    if report["conversations_scanned"]:
        report["status"] = ("unrecognized" if report["unrecognized"] else
                            "recognized" if report["recognized"] else "no-evidence")
    return report
