#!/usr/bin/env bash
# mycelium-data-lineage-stop.sh — internal Mycelium Stop phase
# At session end, if the session captured any data-analysis events into
# .mycelium/mycelium-data-events.tmp, invokes extract_data_lineage.py to
# consolidate them into .living/log/data-lineage/<session_id>.json and
# writes a status sentinel at .living/log/.data-lineage-status-<sid>.json.
#
# Invoked synchronously by mycelium-stop-check.sh before it decides whether the
# Stop is accepted. This script deliberately leaves the canonical session marker
# and cumulative events in place so a blocked Stop can continue the same lineage
# session. It must not be registered as a sibling Stop command because hook
# runtimes may launch sibling commands concurrently.
#
# Called only by mycelium-stop-check.sh; it is not registered as its own hook.
# Input: JSON on stdin: {session_id, cwd, ...}
# Output: Silent.
# Env override: MYCELIUM_DATA_EXTRACTOR may point at an alternate extractor.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/mycelium-hook-lib.sh"
exec 2>/dev/null

INPUT=$(cat)

mycelium_payload_preload INPUT 'get:cwd' 'opt:session_id'
# Stop runs this phase after its own start answered, so here python3 starts
# unbounded. Run any other way, a stalled start fails as a python3 that fails
# at once does here: exit 0 would read as "consolidated" to a caller.
if mycelium_python_stalled; then exit 1; fi

SESSION_CWD=$(mycelium_json_get 'cwd' INPUT)
HOST_SESSION_ID=$(mycelium_json_get_optional_string 'session_id' INPUT) || exit 0
if [[ -z "$SESSION_CWD" ]] || [[ ! -d "$SESSION_CWD" ]]; then exit 0; fi

# The same root Stop chose (Stop runs this in-process with its payload): after
# `cd` into a nested repository without .living/, the session's enclosing
# worktree, not the nested repository (issue #144).
REPO_ROOT=$(mycelium_session_repo_root "$SESSION_CWD" "$HOST_SESSION_ID")
if [[ -z "$REPO_ROOT" ]] || [[ ! -d "$REPO_ROOT/.living" ]]; then exit 0; fi
# One state call resolves and authorizes the transaction and reads its marker.
# A dead marker read (op 4) reads as an invalid marker, as the old helper's
# crash did; the session ID then falls back below.
if ! mycelium__state "$REPO_ROOT" "$INPUT" \
  prepare:read-only select:read-only owns marker; then
  (( MYCELIUM__STATE_FAILED == 4 )) || exit 0
  mycelium__state_marker_unread
fi

SESSION_MARKER="$STATE_DIR/data-lineage-session-id.tmp"

EVENTS_FILE="$STATE_DIR/mycelium-data-events.tmp"
if [[ ! -s "$EVENTS_FILE" ]]; then exit 0; fi  # no events this session

# Resolve SESSION_ID. Prefer mycelium's date-counter format (YYYY-MM-DD-NNN)
# so manifests cross-reference cleanly with LOG_REGISTRY rows. Mycelium
# writes the per-session log path into .mycelium/active-session-log.tmp at
# session start; the basename encodes the session ID. Fall back to Claude
# Code's UUID only if mycelium hasn't recorded an active session.
SESSION_ID=$(head -1 "$SESSION_MARKER" 2>/dev/null || echo "")
if [[ ! "$SESSION_ID" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+$ ]]; then
  SESSION_ID=""
fi
ACTIVE_LOG_FILE="$STATE_DIR/active-session-log.tmp"
if [[ -z "$SESSION_ID" && -f "$ACTIVE_LOG_FILE" ]]; then
  if [[ "$MYCELIUM_MARKER_STATE" == valid ]]; then
    LOG_PATH="$MYCELIUM_MARKER_LOG"
  else
    LOG_PATH=""
  fi
  if [[ -n "$LOG_PATH" ]]; then
    LOG_BASENAME=$(basename "$LOG_PATH" .md)
    # Extract mycelium session ID prefix YYYY-MM-DD-NNN. The project slug
    # that follows may contain dashes (e.g. scientific-claims-prefilter),
    # so anchor on the digit pattern rather than a trailing greedy strip.
    SESSION_ID=$(printf '%s' "$LOG_BASENAME" | sed -E 's/^([0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+).*$/\1/')
    # If the regex didn't match (basename doesn't have the prefix), clear
    # SESSION_ID so we fall through to the UUID fallback.
    if [[ ! "$SESSION_ID" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]+$ ]]; then
      SESSION_ID=""
    fi
  fi
fi
if [[ -z "$SESSION_ID" ]]; then
  SESSION_ID="$HOST_SESSION_ID"
fi
if [[ ! "$SESSION_ID" =~ ^[A-Za-z0-9._-]+$ ]]; then exit 1; fi

# A stream holding only data_command records is not session work: an idle
# turn with a look at data drops its session log and releases its
# YYYY-MM-DD-NNN number, which the next session may take again. Name its
# manifest by host session and first event_id instead, so it can never be
# overwritten. JSON escapes quotes inside strings, so only a record's own
# `"event_id": "` key matches. When the stream later gains an analysis
# event, the session manifest replaces that data-only one.
FIRST_EVENT_ID=$(grep -o '"event_id": "[0-9a-f]*"' "$EVENTS_FILE" 2>/dev/null \
  | head -1 | sed -E 's/.*: "([0-9a-f]*)"/\1/' | cut -c1-12 || true)
DATA_ONLY_ID=""
if [[ -n "$FIRST_EVENT_ID" ]]; then
  # A host session ID may be up to 200 characters; past 64, or with other
  # characters, it is replaced by a hash so the manifest, its status
  # sentinel, and their temp names stay well under the 255-byte limit. The
  # unowned-record flush in mycelium-hook-lib.sh applies the same rule.
  SID_PART="${HOST_SESSION_ID:-unknown}"
  if [[ ! "$SID_PART" =~ ^[A-Za-z0-9._-]{1,64}$ ]]; then
    SID_PART="h$(python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:16])' "$SID_PART")"
  fi
  DATA_ONLY_ID="data-commands-$(mycelium_hook_host)-${SID_PART}-${FIRST_EVENT_ID}"
fi
REPLACED_DATA_ONLY_ID=""
if ! grep -qv '"kind": "data_command"' "$EVENTS_FILE" 2>/dev/null \
  && [[ -n "$DATA_ONLY_ID" ]]; then
  SESSION_ID="$DATA_ONLY_ID"
else
  REPLACED_DATA_ONLY_ID="$DATA_ONLY_ID"
fi

EXTRACTOR="${MYCELIUM_DATA_EXTRACTOR:-$HERE/../scripts/extract_data_lineage.py}"
if [[ ! -f "$EXTRACTOR" ]]; then exit 1; fi

OUT_DIR="$REPO_ROOT/.living/log/data-lineage"
mkdir -p "$OUT_DIR"
OUT_FILE="$OUT_DIR/${SESSION_ID}.json"
STATUS_FILE="$REPO_ROOT/.living/log/.data-lineage-status-${SESSION_ID}.json"
LOG_TMP=$(mktemp)

OBSERVATION_FLAGS=()
if [[ -n "${MYCELIUM_SHARED_STATE_DIR:-}" && -d "$MYCELIUM_SHARED_STATE_DIR" \
  && ! -L "$MYCELIUM_SHARED_STATE_DIR" ]]; then
  # Observations live in the shared state directory, which a state-dir
  # override may move away from <repo>/.mycelium.
  OBSERVATION_FLAGS=(--observations-dir "$MYCELIUM_SHARED_STATE_DIR/io/obs")
fi
if [[ -n "$REPLACED_DATA_ONLY_ID" ]]; then
  # This manifest replaces the transaction's earlier data-only one, so the
  # unresolved calls that one claimed are still this transaction's.
  OBSERVATION_FLAGS+=(--replaces "$REPLACED_DATA_ONLY_ID")
fi

START=$(date +%s)
set +e
python3 "$EXTRACTOR" \
  --events-file "$EVENTS_FILE" \
  --output "$OUT_FILE" \
  --session-id "$SESSION_ID" \
  --repo-root "$REPO_ROOT" \
  --archive "$EVENTS_FILE.archive" \
  ${OBSERVATION_FLAGS[@]+"${OBSERVATION_FLAGS[@]}"} \
  > "$LOG_TMP" 2>&1
EXIT_CODE=$?
set -e
END=$(date +%s)

# Advisory access note (item 7): a script that wrote a table but recorded no
# record_ids access. Stop shows it only when it accepts, and never blocks on
# it. Nothing here may fail this phase: the function runs with its status
# discarded, and the helper bounds its own time and fails open. It starts only
# when the manifest names a table and an observed write.
mycelium__write_access_note() {
  local note_file="$STATE_DIR/access-note.tmp" since="" seen=()
  rm -f "$note_file" 2>/dev/null || return 0
  [[ "$EXIT_CODE" -eq 0 ]] || return 0
  grep -Eqi '\.(csv|tsv|csv\.gz|tsv\.gz|parquet|h5ad)"' "$OUT_FILE" 2>/dev/null || return 0
  grep -Eq '"observed_change":[[:space:]]*"(created|modified)"' "$OUT_FILE" 2>/dev/null || return 0
  since=$(head -1 "$STATE_DIR/session-start-ts.tmp" 2>/dev/null) || since=""
  [[ "$since" =~ ^[0-9]+$ ]] || since=""
  if [[ -n "${MYCELIUM_SHARED_STATE_DIR:-}" && -d "$MYCELIUM_SHARED_STATE_DIR" ]]; then
    seen=(--seen "$MYCELIUM_SHARED_STATE_DIR/access-note-seen.tsv")
  fi
  python3 "${MYCELIUM_ACCESS_NOTE_HELPER:-$HERE/../scripts/access_note.py}" \
    --manifest "$OUT_FILE" --repo-root "$REPO_ROOT" ${since:+--since "$since"} \
    ${seen[@]+"${seen[@]}"} > "$note_file" 2>/dev/null \
    || rm -f "$note_file" 2>/dev/null
  return 0
}
mycelium__write_access_note || true

# Advisory declared-steps note (declared workflows, phase 3): in a repository
# that chose Snakemake or DVC, files this session's commands wrote that no
# declared step's record lists. Same contract as the access note: shown only
# by an accepting Stop, never blocking, and the helper fails open. It starts
# only when the repository has a workflow choice and the manifest holds a
# non-empty created, modified or rewritten list.
mycelium__write_declared_note() {
  local note_file="$STATE_DIR/declared-note.tmp" seen=()
  rm -f "$note_file" 2>/dev/null || return 0
  [[ "$EXIT_CODE" -eq 0 ]] || return 0
  # A regular file only: never read it here (a FIFO would stall Stop); the
  # helper reads it under its own deadline.
  [[ -f "$REPO_ROOT/.living/workflow.json" && ! -L "$REPO_ROOT/.living/workflow.json" ]] || return 0
  grep -Eq '"(created|modified|rewritten)":[[:space:]]*\[([^]]|$)' "$OUT_FILE" 2>/dev/null || return 0
  if [[ -n "${MYCELIUM_SHARED_STATE_DIR:-}" && -d "$MYCELIUM_SHARED_STATE_DIR" ]]; then
    seen=(--seen "$MYCELIUM_SHARED_STATE_DIR/declared-note-seen.tsv")
  fi
  python3 "${MYCELIUM_DECLARED_NOTE_HELPER:-$HERE/../scripts/declared_note.py}" \
    --manifest "$OUT_FILE" --repo-root "$REPO_ROOT" \
    ${seen[@]+"${seen[@]}"} > "$note_file" 2>/dev/null \
    || rm -f "$note_file" 2>/dev/null
  return 0
}
mycelium__write_declared_note || true

# Write structured status sentinel via Python (handles quoting safely).
EVENTS_SIZE=$(mycelium_file_size "$EVENTS_FILE")
WALL=$((END - START))
python3 - "$STATUS_FILE" "$SESSION_ID" "$EXIT_CODE" "$WALL" "$EVENTS_SIZE" "$OUT_FILE" "$LOG_TMP" <<'PYINNER'
import datetime
import json
import os
import tempfile
import sys
from pathlib import Path

status_file, sid, exit_code, wall, events_size, out_file, log_tmp = sys.argv[1:8]
try:
    with open(log_tmp, encoding="utf-8", errors="replace") as f:
        log_tail = f.read()[-500:]
except OSError:
    log_tail = ""
status_path = Path(status_file)
descriptor, temp_name = tempfile.mkstemp(
    prefix=f".{status_path.name}.tmp.", dir=status_path.parent, text=True
)
try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as out:
        json.dump({
            "session_id": sid,
            "exit_code": int(exit_code),
            "wall_seconds": int(wall),
            "events_file_size": int(events_size),
            "output_path": out_file,
            "log_tail": log_tail,
            "dispatched_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace(
                "+00:00", "Z"
            ),
        }, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp_name, status_path)
finally:
    Path(temp_name).unlink(missing_ok=True)
PYINNER
rm -f "$LOG_TMP"

# Prune status sentinels to the 20 most recent so .living/log/ doesn't grow
# without bound. Sentinels are dot-prefixed; explicit glob avoids matching
# other hidden files.
STATUS_DIR="$REPO_ROOT/.living/log"
if [[ "$EXIT_CODE" -eq 0 && -n "$REPLACED_DATA_ONLY_ID" ]]; then
  rm -f "$OUT_DIR/${REPLACED_DATA_ONLY_ID}.json" \
    "$STATUS_DIR/.data-lineage-status-${REPLACED_DATA_ONLY_ID}.json"
fi
ls -t "$STATUS_DIR"/.data-lineage-status-*.json 2>/dev/null | tail -n +21 | xargs rm -f 2>/dev/null || true
exit "$EXIT_CODE"
