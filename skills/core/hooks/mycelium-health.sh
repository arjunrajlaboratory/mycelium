#!/usr/bin/env bash
# mycelium-health.sh — Claude Code SessionStart hook
# Checks .living/ health and knowledge audit freshness on session start
#
# Install: Add to .claude/settings.local.json under "SessionStart" hooks
# Input: JSON on stdin with {cwd, source, ...}
# Output: Single JSON with structured additionalContext if issues found

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/mycelium-hook-lib.sh"

# Read stdin JSON
INPUT=$(cat)
mycelium_payload_preload INPUT 'opt:session_id' 'get:source' 'cwd0:'
if mycelium_python_stalled; then
  # Built without python3, and plain ASCII: nothing to escape.
  _LIMIT=$(mycelium__python_start_limit)
  printf '{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "MYCELIUM WARNING: python3 did not start within %s seconds, so Mycelium skipped session start. Its other hooks are skipped too while python3 does not respond, so this session may not be logged or checked."}, "systemMessage": "Mycelium: python3 did not start within %s seconds, so Mycelium hooks are skipped while it does not respond. Check the python3 first on PATH (a version-manager shim, or an interpreter on a network mount)."}\n' "$_LIMIT" "$_LIMIT"
  exit 0
fi
HOST_SESSION_ID=$(mycelium_json_get_optional_string 'session_id' INPUT) || exit 0
if [[ -n "$HOST_SESSION_ID" ]] \
  && ! mycelium_valid_session_id "$HOST_SESSION_ID"; then
  exit 0
fi

# Initialize message accumulator
MESSAGES=""
SYSTEM_MESSAGE=""
# Fixed directives the budgeter may shorten when the context is over its cap
# (the handoff path, a due transfer, the audit's notice), joined by the ASCII
# unit separator. note_advisory OFFSET [SHORT] records the block appended to
# MESSAGES since OFFSET. With SHORT, the budgeter uses that compact form
# (after an ASCII record separator); without it, the block's first sentence.
_ADVISORY_PIECES=""
note_advisory() {
  local block="${MESSAGES:$1}"
  _ADVISORY_PIECES="${_ADVISORY_PIECES}${block%"$MYCELIUM_NL$MYCELIUM_NL"}"
  if [[ -n "${2:-}" ]]; then
    _ADVISORY_PIECES="${_ADVISORY_PIECES}"$'\x1e'"$2"
  fi
  _ADVISORY_PIECES="${_ADVISORY_PIECES}"$'\x1f'
}
NOW_TS=$(date +%s)

# Extract cwd from input
CWD=$(mycelium_session_start_cwd INPUT)
if [ -z "$CWD" ]; then
  CWD=$(pwd)
fi
SOURCE=$(mycelium_json_get 'source' INPUT)
# `reopen` is Mycelium's own source, never a host's: a PostToolUse hook found
# its live host session without a transaction because a Stop already accepted
# that turn (hosts run Stop after every turn). It runs the same locked
# transaction setup as a start, and nothing else: no context, no scheduled-job
# prompts, no INDEX refresh. See mycelium_reopen_post_tool_transaction.
REOPEN=false
if [[ "$SOURCE" == "reopen" ]]; then
  REOPEN=true
fi

# Find git repo root
REPO_ROOT=$(cd "$CWD" && git rev-parse --show-toplevel 2>/dev/null || echo "")
if [ -z "$REPO_ROOT" ]; then
  exit 0  # Not in a git repo
fi

# Seen in this checkout: a subproject scope this session recorded in another
# checkout of the repository no longer holds (mycelium_drop_scope_outside).
# Done before anything below can return early.
STATE_DIR="" mycelium_drop_scope_outside "$REPO_ROOT" "$CWD"

# Generated guidance runs `$(cat .mycelium/plugin-root)`. Initialization writes
# that machine-local pointer in the checkout it ran in, so a linked worktree
# (issue #144) or a fresh clone has none. Seed a missing pointer with this hook
# bundle's own root, the same path init derives from its script location. The
# state call's shared-write step writes it atomically and refuses a linked or
# special file. A Codex dispatcher's live PLUGIN_ROOT, and an existing pointer,
# are left alone.
if [[ -z "${MYCELIUM_PLUGIN_ROOT:-}" && -d "$REPO_ROOT/.living" \
  && ! -e "$REPO_ROOT/.mycelium/plugin-root" \
  && ! -L "$REPO_ROOT/.mycelium/plugin-root" ]]; then
  MYCELIUM_PLUGIN_ROOT=$(cd "$HERE/../../.." 2>/dev/null && pwd -P) \
    || MYCELIUM_PLUGIN_ROOT=""
fi

# SessionStart and Stop both mutate the active-log ownership transaction.
# Serialize them with the same repository-local lock so concurrent primary and
# subagent starts cannot reserve separate logs or overwrite one another's
# marker while Stop is finalizing the prior session. One state call bootstraps
# the shared directory, takes the lifecycle lock, prepares shared state,
# selects (creating) this root's run directory, takes its session lock, and
# reads the active marker and owner token under both locks.
# Install the release before the call: it may wait for the session lock while
# holding the lifecycle lock. Releasing a lock never taken does nothing.
trap 'mycelium_release_session_lock; mycelium_release_stop_lock' EXIT
# Only a real start shows the reason; a reopen from a work hook discards its
# output, so it skips the extra walk that names the refused path.
EXPLAIN="+reason"
[[ "$REOPEN" == true ]] && EXPLAIN=""
STATE_OPS=(
  "prepare:bootstrap$EXPLAIN" lock:stop "prepare:write$EXPLAIN"
  select:create lock:session marker owner
)
# Never repair `.mycelium/helper.py` during a PostToolUse reopen: if the
# command that triggered the reopen ran a modified launcher, repairing it
# before `--append-to` extraction would suppress the event.
if [[ "$REOPEN" != true ]]; then
  STATE_OPS+=(seed:helper check:helper)
fi
if ! mycelium__state "$REPO_ROOT" "$INPUT" "${STATE_OPS[@]}"; then
  # The marker (op 6) and owner (op 7) reads never fail, so a failure there
  # means the process died with both locks held. An unread owner is treated
  # as invalid, which never supersedes another root. An unread marker is
  # harmless only when there is no marker file to read; otherwise leave the
  # existing transaction exactly as it is. Ops 8+ (seed:helper, check:helper)
  # are advisory: fall closed to direct bundled script paths if they die.
  if (( MYCELIUM__STATE_FAILED >= 8 )); then
    MYCELIUM_HELPER_VERIFIED=false
    MYCELIUM_VERIFIED_HELPERS=""
    _MYCELIUM_HELPER_CHECKED_ROOT="$REPO_ROOT"
  elif (( MYCELIUM__STATE_FAILED == 7 )) \
    || { (( MYCELIUM__STATE_FAILED == 6 )) \
      && [[ ! -f "$STATE_DIR/active-session-log.tmp" ]]; }; then
    if (( MYCELIUM__STATE_FAILED == 6 )); then
      MYCELIUM_MARKER_STATE=absent
    fi
    MYCELIUM_OWNER_STATE=invalid
    MYCELIUM_OWNER_ID=""
    MYCELIUM_HELPER_VERIFIED=false
    MYCELIUM_VERIFIED_HELPERS=""
    _MYCELIUM_HELPER_CHECKED_ROOT="$REPO_ROOT"
  else
    mycelium__state_release_held
    # A refusal with a known cause (a symlink in .living/ or the state tree)
    # silently disables lifecycle tracking for every later hook, so say why:
    # on stderr for host logs and adapters, and as context on a real start.
    if [[ -n "$MYCELIUM__STATE_REASON" ]]; then
      printf 'Mycelium: lifecycle tracking is off: %s\n' "$MYCELIUM__STATE_REASON" >&2
      if [[ "$REOPEN" != true ]]; then
        mycelium_emit_context "SessionStart" \
          "MYCELIUM WARNING: Session lifecycle tracking is off for this session: ${MYCELIUM__STATE_REASON}" || true
      fi
    fi
    exit 0
  fi
fi

if [[ "${MYCELIUM_SESSION_SCOPED:-false}" == true ]]; then
  _ADVISORY_AT=${#MESSAGES}
  MESSAGES="${MESSAGES}SESSION HANDOFF PATH: Write the complete five-section handoff for this root task to ${STATE_DIR}/last-session.md, using exactly these headings in this order, each with content: \`## What was worked on\`, \`## Key decisions made\`, \`## Blockers & surprises\`, \`## Current state\`, \`## Next steps\`. Each section needs at least one line of prose or a bullet besides its subheadings; write \`- None.\` when there is nothing to report. The \`### Locked decisions\` subsection (under \`## Key decisions made\`) and the \`### Dead ends — do not redo\` subsection (under \`## Blockers & surprises\`) are optional; Stop accepts a handoff without them. \`## Current state\` describes the project, not Stop status. Use these headings; a handoff that does not match a supported heading schema is replaced by a generic fallback at Stop. Accepted Stop will publish it to the shared resume pointer.${MYCELIUM_NL}${MYCELIUM_NL}"
  # The budgeter's compact form keeps every rule Stop acceptance depends on,
  # in less room than the first-sentence cut it replaces.
  note_advisory "$_ADVISORY_AT" "SESSION HANDOFF PATH: Write ${STATE_DIR}/last-session.md with headings, in order: \`## What was worked on\`, \`## Key decisions made\`, \`## Blockers & surprises\`, \`## Current state\` (of the project), \`## Next steps\`. Each needs a line or \`- None.\`, else Stop falls back to a generic handoff. [details omitted to fit the SessionStart budget]"
fi

# Clean up stale sentinels from a crashed previous session BEFORE the
# session-start-ts guard below — otherwise the guard mistakes the orphaned
# active-session-log.tmp for an in-progress session, skips refreshing the
# start ts, and the next stop hook computes duration_minutes from the
# crashed session's timestamp (e.g. 10 days = 14794 min).
#
# Sessions can legitimately run for many hours or days (long analyses,
# overnight jobs), so we cannot rely on owner_ts age alone to declare a
# session dead. The activity tracker touches mycelium-session-activity.tmp
# on every Edit/Write and the post-action hook touches
# mycelium-reminded.tmp on every Bash invocation, so a fresh mtime on
# either is a strong liveness signal. We only clean when owner_ts is old
# AND those signals are also quiet.
ACTIVE_LOG_FILE="$STATE_DIR/active-session-log.tmp"
ACTIVE_OWNER_FILE="$STATE_DIR/active-session-owner-id.tmp"
# A reopen only ever creates a transaction where none exists. Any marker it
# finds under the locks (a parallel hook's fresh transaction, or corrupt or
# foreign state that appeared while it waited) stays exactly as it is: the
# caller's locked validation decides whether it is usable. Stale and corrupt
# cleanup belong to host SessionStarts.
if [[ "$REOPEN" == true ]] \
  && [[ -e "$ACTIVE_LOG_FILE" || -L "$ACTIVE_LOG_FILE" ]]; then
  exit 0
fi
mycelium_archive_abandoned_events() {
  local fallback_id="$1"
  local events_file="$STATE_DIR/mycelium-data-events.tmp"
  local lineage_id=""
  local archive_dir="$MYCELIUM_SHARED_STATE_DIR/mycelium-data-events-abandoned"
  local destination=""

  if [[ -e "$events_file" || -L "$events_file" ]]; then
    [[ -f "$events_file" && ! -L "$events_file" ]] || return 1
  else
    return 0
  fi
  [[ -s "$events_file" ]] || return 0
  if [[ -e "$STATE_DIR/data-lineage-session-id.tmp" \
    || -L "$STATE_DIR/data-lineage-session-id.tmp" ]]; then
    [[ -f "$STATE_DIR/data-lineage-session-id.tmp" \
      && ! -L "$STATE_DIR/data-lineage-session-id.tmp" ]] || return 1
    lineage_id=$(head -1 "$STATE_DIR/data-lineage-session-id.tmp" 2>/dev/null || true)
  fi
  if [[ ! "$lineage_id" =~ ^[A-Za-z0-9._-]+$ ]]; then
    lineage_id="$fallback_id"
  fi
  if [[ ! "$lineage_id" =~ ^[A-Za-z0-9._-]+$ ]]; then
    lineage_id="abandoned-$(date +%s)"
  fi
  if [[ -e "$archive_dir" || -L "$archive_dir" ]]; then
    [[ -d "$archive_dir" && ! -L "$archive_dir" ]] || return 1
  else
    mkdir "$archive_dir" || return 1
  fi
  destination="$archive_dir/${lineage_id}.tmp"
  if [ -e "$destination" ] || [ -L "$destination" ]; then
    destination="$archive_dir/${lineage_id}-$(date +%s)-$$.tmp"
  fi
  rm -f "$events_file.archive"
  mycelium_archive_lineage_stream "$events_file" "$destination"
}
if [ -f "$ACTIVE_LOG_FILE" ]; then
  _SHOULD_CLEAN=false
  _STALE_LOG=""
  _STALE_OWNER_TS=""
  _STALE_OWNER_FORMAT=""
  _STALE_OWNER_ID=""
  _DIFFERENT_ROOT_OWNER=false
  _SUPERSEDED_OWNER=false
  if [[ "$MYCELIUM_MARKER_STATE" == valid ]]; then
    _STALE_LOG="$MYCELIUM_MARKER_LOG"
    _STALE_OWNER_TS="$MYCELIUM_MARKER_TS"
    _STALE_OWNER_FORMAT="$MYCELIUM_MARKER_FORMAT"
  else
    _SHOULD_CLEAN=true
    MESSAGES="${MESSAGES}CORRUPT SESSION MARKER: Removed an invalid active-session marker without following its path. Session lifecycle state will be rebuilt safely.${MYCELIUM_NL}${MYCELIUM_NL}"
  fi
  # SessionStart represents a root host task; current Claude and Codex
  # subagents use their dedicated lifecycle events and retain the parent's
  # session_id. A startup carrying a different valid host ID is therefore an
  # independent root task. Record the identity mismatch here, but do not let it
  # supersede a transaction until the ordinary liveness checks below prove the
  # prior owner abandoned.
  if [[ "$_SHOULD_CLEAN" != true \
    && "$SOURCE" == "startup" \
    && "$_STALE_OWNER_FORMAT" == "owner-id-v1" ]] \
    && mycelium_valid_session_id "$HOST_SESSION_ID"; then
    _STALE_OWNER_ID="$MYCELIUM_OWNER_ID"
    if [[ "$MYCELIUM_OWNER_STATE" == valid \
      && "$_STALE_OWNER_ID" != "$HOST_SESSION_ID" ]]; then
      _DIFFERENT_ROOT_OWNER=true
    fi
  fi
  # Definitive signals — clean regardless of activity:
  if [ "$_SHOULD_CLEAN" = true ]; then
    :
  elif [ -z "$_STALE_OWNER_TS" ]; then
    # Old format (no owner TS) — clean up for format upgrade
    _SHOULD_CLEAN=true
  elif [ -n "$_STALE_LOG" ] && [ -f "$_STALE_LOG" ] \
    && grep -q "^ended: [0-9]" "$_STALE_LOG" \
    && [ ! -e "$STATE_DIR/handoff-finalization-pending.tmp" ] \
    && [ ! -L "$STATE_DIR/handoff-finalization-pending.tmp" ]; then
    # Log already finalized but sentinel wasn't cleaned
    _SHOULD_CLEAN=true
  elif [ -n "$_STALE_LOG" ] && [ ! -f "$_STALE_LOG" ]; then
    # Log file deleted but sentinel remains
    _SHOULD_CLEAN=true
  elif [ "$(( $(date +%s) - _STALE_OWNER_TS ))" -gt 7200 ]; then
    # owner_ts > 2h: only conclude "crashed" if activity signals are also
    # quiet. If either is fresh, the session is alive — don't touch.
    _NOW=$(date +%s)
    _ACTIVITY_FILE="$STATE_DIR/mycelium-session-activity.tmp"
    _REMINDED_FILE="$STATE_DIR/mycelium-reminded.tmp"
    _ACT_AGE=999999999
    _REM_AGE=999999999
    if [ -f "$_ACTIVITY_FILE" ]; then
      _ACT_MTIME=$(mycelium_file_mtime "$_ACTIVITY_FILE")
      _ACT_AGE=$(( _NOW - _ACT_MTIME ))
    fi
    if [ -f "$_REMINDED_FILE" ]; then
      _REM_MTIME=$(mycelium_file_mtime "$_REMINDED_FILE")
      _REM_AGE=$(( _NOW - _REM_MTIME ))
    fi
    # Clean only if every activity signal is also old (> 2h). If any is
    # fresh, assume the session is still alive.
    # A hook that could not record its event is activity too.
    _UNREC_FILE="$STATE_DIR/mycelium-unrecorded-events.tmp"
    _UNREC_AGE=999999999
    if [ -f "$_UNREC_FILE" ]; then
      _UNREC_MTIME=$(mycelium_file_mtime "$_UNREC_FILE")
      _UNREC_AGE=$(( _NOW - _UNREC_MTIME ))
    fi
    if [ "$_ACT_AGE" -gt 7200 ] && [ "$_REM_AGE" -gt 7200 ] \
      && [ "$_UNREC_AGE" -gt 7200 ]; then
      _SHOULD_CLEAN=true
    fi
  fi
  if [[ "$_DIFFERENT_ROOT_OWNER" == true ]]; then
    if [[ "$_SHOULD_CLEAN" == true ]]; then
      _SUPERSEDED_OWNER=true
      MESSAGES="${MESSAGES}ABANDONED PRIOR SESSION: A new root host task superseded the inactive transaction owned by ${_STALE_OWNER_ID}. Its log and archived raw lineage were preserved for audit; this task has a fresh lifecycle transaction.${MYCELIUM_NL}${MYCELIUM_NL}"
    else
      MESSAGES="${MESSAGES}ACTIVE SESSION PRESERVED: Another root task (${_STALE_OWNER_ID}) still owns this repository's live Mycelium transaction. This task will not replace or mutate that lifecycle state.${MYCELIUM_NL}${MYCELIUM_NL}"
    fi
  fi
  if [ "$_SHOULD_CLEAN" = true ]; then
    # If the orphaned log was never finalized, surface a warning so the new
    # session knows about it. Archive raw lineage before dropping every
    # transaction-scoped sentinel so the fresh root cannot mix old evidence or
    # inherit a completed work cycle.
    if [ -n "$_STALE_LOG" ] && [ -f "$_STALE_LOG" ] && ! grep -q "## Session Summary" "$_STALE_LOG"; then
      MESSAGES="${MESSAGES}INCOMPLETE SESSION LOG: Previous session log at ${_STALE_LOG} was never finalized (likely a crashed session). Append a '## Session Summary' section (never rewrite the log; its header is hook-owned) and append a row to the registry, or delete it.${MYCELIUM_NL}${MYCELIUM_NL}"
    fi
    _ARCHIVE_FALLBACK="abandoned-$(date +%s)"
    if [ "${_SUPERSEDED_OWNER:-false}" = true ]; then
      _ARCHIVE_FALLBACK="$_STALE_OWNER_ID"
    fi
    if ! mycelium_archive_abandoned_events "$_ARCHIVE_FALLBACK"; then
      exit 0
    fi
    rm -f "$ACTIVE_LOG_FILE"
    rm -f "$ACTIVE_OWNER_FILE"
    rm -f "$STATE_DIR/session-start-ts.tmp"
    rm -f "$STATE_DIR/handoff-finalization-pending.tmp"
    rm -f "$STATE_DIR/handoff-check-blocked.tmp" 2>/dev/null || true
    rm -f "$STATE_DIR/data-lineage-session-id.tmp"
    rm -f "$STATE_DIR/mycelium-reminded.tmp"
    mycelium_clear_workflow_prompted
    # Never fatal, as at an accepted Stop: a directory here must not stop
    # the recovery half-way.
    rm -f "$STATE_DIR/living-block-repeat.tmp" 2>/dev/null || true
    rm -f "$STATE_DIR/mycelium-session-activity.tmp"
    # mycelium-unrecorded-events.tmp is kept: it is the only record of work
    # a hook could not record, and the replacement transaction's Stop takes
    # and enforces it.
    rm -f "$STATE_DIR/living-reminder-baseline.json"
    rm -f "$STATE_DIR/session-file-baseline.json"
  fi
fi

# A turn of a continuing host session (reopen, resume, compaction) starts
# when the previous turn's accepted Stop ended, as that Stop recorded; a
# reopen runs only after its turn's first command. A fresh startup always
# starts now.
CARRIED_START_TS=""
_CARRIED_TS_FILE="$STATE_DIR/next-turn-start-ts.tmp"
if [[ "$SOURCE" != "startup" && "${MYCELIUM_SESSION_SCOPED:-false}" == true ]] \
  && [ ! -f "$ACTIVE_LOG_FILE" ] \
  && [[ -f "$_CARRIED_TS_FILE" && ! -L "$_CARRIED_TS_FILE" ]]; then
  CARRIED_START_TS=$(head -1 "$_CARRIED_TS_FILE" 2>/dev/null || true)
  if [[ ! "$CARRIED_START_TS" =~ ^[0-9]{1,18}$ ]] \
    || (( CARRIED_START_TS > NOW_TS )); then
    CARRIED_START_TS=""
  fi
fi

# With no transaction here, a one-time handoff-explanation marker is left over
# from one that ended without an accepted Stop. Clear it before a move below
# can carry the moved transaction's marker in.
if [ ! -f "$ACTIVE_LOG_FILE" ]; then
  rm -f "$STATE_DIR/handoff-check-blocked.tmp" 2>/dev/null || true
  mycelium_clear_workflow_prompted
fi

# A session that moved here from a sibling checkout of this repository (a
# `cd` into a linked worktree, or EnterWorktree) still holds the reservation
# SessionStart made there. Take it over before reserving here, so the session
# has one transaction: carry its start and any handoff written at the path
# SessionStart announced, and remove the stub log and run state it left.
if [ ! -f "$ACTIVE_LOG_FILE" ] && [[ "${MYCELIUM_SESSION_SCOPED:-false}" == true ]] \
  && mycelium_take_moved_transaction "$REPO_ROOT" "$HOST_SESSION_ID" adopt; then
  if [[ -n "$MYCELIUM_MOVED_START_TS" ]] && (( MYCELIUM_MOVED_START_TS <= NOW_TS )); then
    CARRIED_START_TS="$MYCELIUM_MOVED_START_TS"
  fi
  MESSAGES="${MESSAGES}SESSION MOVED: This session's transaction moved here from ${MYCELIUM_MOVED_FROM}; its handoff path is now ${STATE_DIR}/last-session.md.${MYCELIUM_NL}${MYCELIUM_NL}"
fi

# Record session-start timestamp — only for primary sessions (not subagents).
# After the cleanup above, a remaining active-session-log.tmp implies a
# genuine in-progress primary session, so we preserve its start ts.
FRESH_PRIMARY_SESSION=false
if [ ! -f "$ACTIVE_LOG_FILE" ]; then
    printf '%s\n' "${CARRIED_START_TS:-$(date +%s)}" > "$STATE_DIR/session-start-ts.tmp"
    # A host session ID is the only per-invocation identity shared by its
    # SessionStart and Stop processes. Clear any orphaned prior owner before
    # reserving this fresh primary transaction.
    rm -f "$ACTIVE_OWNER_FILE"
    rm -f "$STATE_DIR/handoff-finalization-pending.tmp"
    FRESH_PRIMARY_SESSION=true
fi

# Clean up transaction sentinels only after the prior marker was removed and
# this invocation reserved a fresh primary transaction. A retained marker may
# belong to another live root whose reminder is old but activity is current;
# deleting the pair would erase the evidence that prevents false supersession.
if [ "$FRESH_PRIMARY_SESSION" = true ] \
  && [ -f "$STATE_DIR/mycelium-reminded.tmp" ]; then
  rm -f "$STATE_DIR/mycelium-reminded.tmp"
  rm -f "$STATE_DIR/mycelium-session-activity.tmp"
fi

# Compaction, resume and /clear drop the post-action protocol from the
# agent's context while its work cycle stays open. Forget only that it was
# shown, so the cycle's next analysis run shows it again; the cycle itself
# (reminder, baseline, activity) is kept. Claude and Codex report these
# sources; the Antigravity adapter always sends startup, and an unknown or
# missing source changes nothing.
case "$SOURCE" in
  compact | resume | clear)
    mycelium_clear_protocol_shown
    mycelium_clear_workflow_prompted
    ;;
esac

# --- Scheduled-job stamp parsing (knowledge audit and transfer) ---
# A stamp file's first whitespace-delimited token on line 1 is the stamp; any
# later tokens or lines are labels. Agents have written the label on its own
# line, so reading every line would turn a valid stamp into garbage. A CRLF
# line ending is not part of the stamp. An unreadable file yields an empty
# token, which stamp_due_reason reports; awk's failure status must not reach
# `set -e` through a bare assignment and abort SessionStart.
first_stamp_token() {
  awk 'NR == 1 { sub(/\r$/, ""); print $1; exit }' "$1" 2>/dev/null || true
}

# Set STAMP_DUE_REASON to why a job stamped at epoch $1 is due, or to "" when
# it ran within the last 24h. An unreadable or future stamp makes the job due
# and says so: the job rewrites the stamp, which is the repair, whereas
# computing an age from a fallback epoch reports a nonsense age (epoch 0 gives
# ~500000h) and a far-future stamp would suppress the job forever. Five
# minutes of future skew is tolerated as clock adjustment, not corruption.
stamp_due_reason() {
  local epoch="$1" age_suffix="$2" age_hours
  STAMP_DUE_REASON=""
  if [[ ! "$epoch" =~ ^[0-9]{1,18}$ ]]; then
    STAMP_DUE_REASON="timestamp unreadable"
    return
  fi
  epoch=$(( 10#$epoch ))
  if [ "$epoch" -gt $(( NOW_TS + 300 )) ]; then
    STAMP_DUE_REASON="timestamp is in the future"
    return
  fi
  age_hours=$(( (NOW_TS - epoch) / 3600 ))
  if [ "$age_hours" -ge 24 ]; then
    STAMP_DUE_REASON="${age_hours}h ${age_suffix}"
  fi
}

# --- Knowledge transfer staleness check ---
# Only runs if we're inside a meta-project (portfolio with multiple subprojects)
META_PROJECT=""
_CHECK_DIR=$(dirname "$REPO_ROOT")
if [[ "$REOPEN" == true ]]; then
  _CHECK_DIR="/"
fi
while [ "$_CHECK_DIR" != "/" ] && [ "$_CHECK_DIR" != "." ]; do
  if [ -d "$_CHECK_DIR/.living" ]; then
    META_PROJECT="$_CHECK_DIR"
    break
  fi
  _CHECK_DIR=$(dirname "$_CHECK_DIR")
done

# Also check if current dir IS the meta-project (has subprojects with .living/)
if [[ "$REOPEN" != true ]] && [ -z "$META_PROJECT" ] && [ -d "$REPO_ROOT/.living" ]; then
  SUBPROJECT_COUNT=0
  for _sp in "$REPO_ROOT"/*/.living; do
    [ -d "$_sp" ] && SUBPROJECT_COUNT=$(( SUBPROJECT_COUNT + 1 ))
  done
  [ "$SUBPROJECT_COUNT" -ge 2 ] && META_PROJECT="$REPO_ROOT"
fi

if [ -n "$META_PROJECT" ]; then
  TRANSFER_LAST_RUN="$META_PROJECT/.living/outputs/knowledge-transfers/.last-run"
  TRANSFER_STALE=false
  if [ ! -f "$TRANSFER_LAST_RUN" ]; then
    TRANSFER_STALE=true
    TRANSFER_AGE_MSG="never run"
  else
    # The transfer skill writes `date -u +%Y-%m-%dT%H:%M:%SZ`. Parse only that
    # shape, as UTC (BSD `date -jf` otherwise reads it as local time), and
    # leave TRANSFER_TS empty on failure so stamp_due_reason reports it. BSD
    # date normalizes impossible fields (Feb 31 becomes Mar 3) where GNU date
    # rejects them, so require the epoch to format back to the same stamp.
    TRANSFER_TS=""
    TRANSFER_STAMP=$(first_stamp_token "$TRANSFER_LAST_RUN")
    if [[ "$TRANSFER_STAMP" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]]; then
      if TRANSFER_TS=$(date -u -jf "%Y-%m-%dT%H:%M:%SZ" "$TRANSFER_STAMP" +%s 2>/dev/null); then
        TRANSFER_ROUNDTRIP=$(date -u -r "$TRANSFER_TS" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null) || TRANSFER_ROUNDTRIP=""
      elif TRANSFER_TS=$(date -u -d "$TRANSFER_STAMP" +%s 2>/dev/null); then
        TRANSFER_ROUNDTRIP=$(date -u -d "@$TRANSFER_TS" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null) || TRANSFER_ROUNDTRIP=""
      else
        TRANSFER_ROUNDTRIP=""
      fi
      [ "$TRANSFER_ROUNDTRIP" = "$TRANSFER_STAMP" ] || TRANSFER_TS=""
    fi
    stamp_due_reason "$TRANSFER_TS" "since last run"
    if [ -n "$STAMP_DUE_REASON" ]; then
      TRANSFER_STALE=true
      TRANSFER_AGE_MSG="$STAMP_DUE_REASON"
    fi
  fi

  # The notice is an offer, not a task: once a week per repository, so a
  # transfer the user passed on does not come back at every start. The offer
  # is recorded in this repository's private shared state only once a start's
  # emitted context carried all of it (after the budgeter; see the end of the
  # hook).
  _TRANSFER_OFFERED="${MYCELIUM_SHARED_STATE_DIR:-}/transfer-offered"
  if [ "$TRANSFER_STALE" = true ] && [[ -n "${MYCELIUM_SHARED_STATE_DIR:-}" \
    && -d "$MYCELIUM_SHARED_STATE_DIR" && ! -L "$MYCELIUM_SHARED_STATE_DIR" ]]; then
    _OFFERED_AT=$(first_stamp_token "$_TRANSFER_OFFERED")
    if [[ ! -L "$_TRANSFER_OFFERED" && "$_OFFERED_AT" =~ ^[0-9]{1,12}$ ]] \
      && (( NOW_TS - 10#$_OFFERED_AT < 7 * 86400 && 10#$_OFFERED_AT <= NOW_TS + 300 )); then
      TRANSFER_STALE=false
    elif [[ ! -L "$_TRANSFER_OFFERED" ]]; then
      _TRANSFER_RECORD=true
    fi
  fi
  if [ "$TRANSFER_STALE" = true ]; then
    # One sentence, so the budgeter's first-sentence cut keeps all of it.
    _TRANSFER_TEXT="KNOWLEDGE TRANSFER DUE (${TRANSFER_AGE_MSG}): the cross-project transfer for the subprojects under ${META_PROJECT} is due, optional and not part of the current task; mention it to the user or, when it fits, run the transfer skill (/mycelium:transfer or \$mycelium:transfer), which reviews their recent learnings and writes its report to ${META_PROJECT}/.living/outputs/knowledge-transfers/."
    _ADVISORY_AT=${#MESSAGES}
    MESSAGES="${MESSAGES}${_TRANSFER_TEXT}${MYCELIUM_NL}${MYCELIUM_NL}"
    note_advisory "$_ADVISORY_AT"
  fi
fi

# --- Session log setup (runs every invocation, idempotent) ---
LIVING_DIR="$REPO_ROOT/.living"
LOG_DIR="$LIVING_DIR/log"

if [ -d "$LIVING_DIR" ]; then
  # ACTIVE_LOG_FILE was set above (early stale-cleanup block). Reuse it.
  # Ensure log directory and registry exist
  mkdir -p "$LOG_DIR"
  mkdir -p "$LIVING_DIR/findings"
  if [ ! -f "$LOG_DIR/LOG_REGISTRY.md" ]; then
    cat > "$LOG_DIR/LOG_REGISTRY.md" << 'REGISTRY_EOF'
# Session Log Registry

| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |
|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|
REGISTRY_EOF
  fi

  # Create a log only when no active transaction exists. A retained marker may
  # belong to a subagent's parent or another live root task; neither caller may
  # reserve a competing repository-global transaction.
  if [ ! -f "$ACTIVE_LOG_FILE" ]; then
    TODAY=$(date +%Y-%m-%d)
    # Pick one greater than the highest number already used today. Counting
    # files can reuse an occupied number when the sequence has a gap (for
    # example 001 and 003), which would overwrite that existing log.
    MAX_SESSION_NUM=0
    for _f in "$LOG_DIR"/${TODAY}-*.md; do
      [ -f "$_f" ] || continue
      _SESSION_BASENAME="${_f##*/}"
      if [[ "$_SESSION_BASENAME" =~ ^${TODAY}-([0-9]+)-.*\.md$ ]]; then
        _SESSION_NUM_VALUE=$((10#${BASH_REMATCH[1]}))
        if (( _SESSION_NUM_VALUE > MAX_SESSION_NUM )); then
          MAX_SESSION_NUM=$_SESSION_NUM_VALUE
        fi
      fi
    done
    SESSION_NUM=$(printf "%03d" $((MAX_SESSION_NUM + 1)))

    # Derive slug from project directory name
    PROJECT_NAME=$(basename "$REPO_ROOT" | tr '[:upper:]' '[:lower:]' | tr ' _' '--' | tr -cd '[:alnum:]-')
    SESSION_ID="${TODAY}-${SESSION_NUM}"
    LOG_FILENAME="${SESSION_ID}-${PROJECT_NAME}.md"
    LOG_PATH="$LOG_DIR/$LOG_FILENAME"

    # Detect project and branch
    # rev-parse prints "HEAD" but exits nonzero for an unborn branch. Do not
    # combine partial stdout with a fallback inside one substitution.
    if ! BRANCH=$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null); then
      BRANCH=$(git -C "$REPO_ROOT" symbolic-ref --quiet --short HEAD 2>/dev/null || true)
    fi
    if [[ -z "$BRANCH" || "$BRANCH" == *$'\n'* ]]; then
      BRANCH="unknown"
    fi
    # JSON strings are valid YAML scalars and protect unusual but valid Git
    # branch names (for example, names beginning with a brace).
    BRANCH_YAML=$(mycelium_json_dumps_stdin "$BRANCH")
    STARTED=$(date +%Y-%m-%dT%H:%M:%S%z)
    TIME_SHORT=$(date +%H:%M)
    if [[ -n "$CARRIED_START_TS" ]]; then
      # BSD date reads an epoch with -r, GNU date with -d @.
      if _CARRIED_STARTED=$(date -r "$CARRIED_START_TS" +%Y-%m-%dT%H:%M:%S%z 2>/dev/null \
          || date -d "@$CARRIED_START_TS" +%Y-%m-%dT%H:%M:%S%z 2>/dev/null); then
        STARTED="$_CARRIED_STARTED"
        TIME_SHORT=$(date -r "$CARRIED_START_TS" +%H:%M 2>/dev/null \
          || date -d "@$CARRIED_START_TS" +%H:%M 2>/dev/null || date +%H:%M)
      fi
    fi

    # Find previous session log for this project (glob-safe, no pipefail risk)
    PREV_LOG=""
    for _pf in "$LOG_DIR"/*-${PROJECT_NAME}.md; do
      [ -f "$_pf" ] && PREV_LOG="$_pf"
    done
    if [ -n "$PREV_LOG" ]; then
      PREV_LINK="${PREV_LOG##*/}"
    else
      PREV_LINK="(first session)"
    fi

    # Write log file with frontmatter
    cat > "$LOG_PATH" << LOG_EOF
---
session_id: ${SESSION_ID}
project: ${PROJECT_NAME}
branch: ${BRANCH_YAML}
started: ${STARTED}
ended:
duration_minutes:
files_changed:
---

## Session Log

### ${TIME_SHORT} — Session started
- Branch: \`${BRANCH}\`
- Resuming from: ${PREV_LINK}
LOG_EOF

    # Publish the host's per-invocation identity before the active marker. A
    # concurrent child cannot observe the marker until its primary owner token
    # is complete. Older hosts without session_id retain the timestamp fallback.
    _ACTIVE_MARKER_FORMAT=""
    if mycelium_valid_session_id "$HOST_SESSION_ID"; then
      _ACTIVE_OWNER_TMP=$(mktemp "$STATE_DIR/.active-session-owner-id.tmp.XXXXXX") || {
        rm -f "$LOG_PATH"
        exit 0
      }
      if ! printf '%s\n' "$HOST_SESSION_ID" > "$_ACTIVE_OWNER_TMP" \
        || ! mv -f "$_ACTIVE_OWNER_TMP" "$ACTIVE_OWNER_FILE"; then
        rm -f "$_ACTIVE_OWNER_TMP" "$LOG_PATH"
        exit 0
      fi
      _ACTIVE_MARKER_FORMAT="owner-id-v1"
    fi

    # Store log path + owner timestamp, plus an ownership-format discriminator
    # when this host supplied a per-invocation identity. The third line makes a
    # missing companion owner token distinguishable from a legacy transaction.
    # Publish the complete marker atomically so PostToolUse can never observe a
    # partial transaction while SessionStart is still writing it.
    _ACTIVE_MARKER_TMP=$(mktemp "$STATE_DIR/.active-session-log.tmp.XXXXXX") || {
      rm -f "$ACTIVE_OWNER_FILE" "$LOG_PATH"
      exit 0
    }
    if ! {
      # The marker's timestamp is the owner's liveness clock, so a turn that
      # starts from a carried (earlier) accounting time is still marked as
      # owned from now: an idle gap must not make it look abandoned.
      printf "%s\n%s\n" \
        "$LOG_PATH" \
        "$(if [[ -n "$CARRIED_START_TS" ]]; then printf '%s' "$NOW_TS"; \
          else cat "$STATE_DIR/session-start-ts.tmp" 2>/dev/null || date +%s; fi)"
      if [[ -n "$_ACTIVE_MARKER_FORMAT" ]]; then
        printf '%s\n' "$_ACTIVE_MARKER_FORMAT"
      fi
    } > "$_ACTIVE_MARKER_TMP" \
      || ! mv -f "$_ACTIVE_MARKER_TMP" "$ACTIVE_LOG_FILE"; then
      rm -f "$_ACTIVE_MARKER_TMP" "$ACTIVE_OWNER_FILE" "$LOG_PATH"
      exit 0
    fi
    # Data-lineage consolidation may run concurrently with stop finalization,
    # so keep its canonical session ID in an independent sentinel.
    printf '%s\n' "$SESSION_ID" > "$STATE_DIR/data-lineage-session-id.tmp"

    # Refresh INDEX.md at session start (no LLM, <1s).
    # --summary-heuristic regenerates BOTH the quick reference and the
    # KNOWLEDGE SUMMARY block from tag annotations. Falls back to
    # --counts-only if the script is too old to know the new flag.
    GENERATE_INDEX_SCRIPT="$HERE/../scripts/generate_index.py"
    if [[ "$REOPEN" != true ]] && [ -f "$GENERATE_INDEX_SCRIPT" ]; then
      _INDEX_ERR=$(python3 "$GENERATE_INDEX_SCRIPT" --living-dir "$LIVING_DIR" --summary-heuristic 2>&1 >/dev/null) \
        || {
          _INDEX_REASON=$(printf '%s\n' "$_INDEX_ERR" | awk 'NF{l=$0} END{print l}' | tr -d '\r"\\' | cut -c1-120)
          python3 "$GENERATE_INDEX_SCRIPT" --living-dir "$LIVING_DIR" --counts-only >/dev/null 2>&1 || true
          MESSAGES="${MESSAGES}KNOWLEDGE MAP REFRESH FAILED: ${_INDEX_REASON:-unknown error}${MYCELIUM_NL}${MYCELIUM_NL}"
        }
    fi

    # Snapshot the repository only after SessionStart's own log/INDEX writes.
    # Stop compares against this baseline so pre-existing dirty or untracked
    # work is not misreported as activity from the current session.
    SESSION_CHANGES_SCRIPT="${MYCELIUM_SESSION_CHANGES_HELPER:-$HERE/../scripts/session_file_changes.py}"
    SESSION_BASELINE_FILE="$STATE_DIR/session-file-baseline.json"
    # An accepted Stop leaves the next turn of the same host session the
    # baseline it ended on (see mycelium_carry_baseline_forward). A reopen
    # runs after the turn's first command, so its own snapshot would hide
    # that command's changes; resume and compaction continue the same
    # session too. Only a fresh startup begins from a new snapshot.
    CARRIED_BASELINE_FILE="$STATE_DIR/next-turn-baseline.json"
    if [[ "$SOURCE" != "startup" && "${MYCELIUM_SESSION_SCOPED:-false}" == true ]] \
      && [[ -f "$CARRIED_BASELINE_FILE" && ! -L "$CARRIED_BASELINE_FILE" ]] \
      && mv -f "$CARRIED_BASELINE_FILE" "$SESSION_BASELINE_FILE" 2>/dev/null; then
      :
    elif [ -f "$SESSION_CHANGES_SCRIPT" ]; then
      # A fresh start also records the subproject the session starts in
      # (mycelium_drop_scope_outside). Any other start keeps the scope it
      # had, or none: a session that moved here never brings one.
      SCOPE_ARGS=()
      if [[ ("$SOURCE" == "startup" || "$SOURCE" == "clear") \
        && "${MYCELIUM_SESSION_SCOPED:-false}" == true ]] \
        && mycelium__plain_state_override; then
        rm -f "$STATE_DIR/session-scope.txt"
        SCOPE_ARGS=(--scope-output "$STATE_DIR/session-scope.txt")
      fi
      python3 "$SESSION_CHANGES_SCRIPT" snapshot \
        --repo-root "$REPO_ROOT" \
        --session-dir "$CWD" \
        ${SCOPE_ARGS[@]+"${SCOPE_ARGS[@]}"} \
        --output "$SESSION_BASELINE_FILE" >/dev/null 2>&1 \
        || rm -f "$SESSION_BASELINE_FILE" "$STATE_DIR/session-scope.txt"
    fi
  fi
fi

# Every start, including one that keeps an open transaction (compact,
# resume), checks the folder the session runs in now against its scope.
mycelium_drop_scope_outside "$REPO_ROOT" "$CWD"

# A fresh startup never continues an earlier turn, so it drops any carried
# baseline and start time. Run directories of ended host sessions keep theirs
# (a few kilobytes); deleting them by age would also hit a live session that
# idled, whose next turn would then lose its first command's changes.
if [[ "$SOURCE" == "startup" && "${MYCELIUM_SESSION_SCOPED:-false}" == true ]]; then
  rm -f "$STATE_DIR/next-turn-baseline.json" "$STATE_DIR/next-turn-start-ts.tmp"
elif [[ "$FRESH_PRIMARY_SESSION" == true ]]; then
  # This invocation opened the turn's transaction and consumed the pair.
  rm -f "$_CARRIED_TS_FILE"
fi

# A turn Stop let end without the .living/ update it asked for (see the
# repeat cap in mycelium-stop-check.sh) left one pending note. It is shown at
# each real start until the context carrying it is emitted, then acknowledged
# (below). Only a real, unlinked shared directory this user owns and a
# regular file in it. living_skip_notice.py words the notice and sizes it to
# the SessionStart budget; it goes first in the context, so the budgeter's
# head-keeping cut never reaches it.
LIVING_SKIP_NOTE=""
_SKIP_DIGEST=""
_SKIP_SHARED="${MYCELIUM_SHARED_STATE_DIR:-}"
_SKIP_SHARED="${_SKIP_SHARED%/}"
_SKIP_FILE="$_SKIP_SHARED/living-update-skipped.json"
if [[ "$REOPEN" != true && -n "$_SKIP_SHARED" && -d "$_SKIP_SHARED" && ! -L "$_SKIP_SHARED" \
  && -O "$_SKIP_SHARED" && -f "$_SKIP_FILE" && ! -L "$_SKIP_FILE" && -O "$_SKIP_FILE" ]]; then
  _SKIP_MAX="${MYCELIUM_SESSION_START_MAX_CHARS:-6000}"
  [[ "$_SKIP_MAX" =~ ^[0-9]+$ ]] || _SKIP_MAX=6000
  _SKIP_OUT=$(python3 -I "$HERE/../scripts/living_skip_notice.py" session-start \
    --note-file "$_SKIP_FILE" --max-chars "$_SKIP_MAX" 2>/dev/null) || _SKIP_OUT=""
  _SKIP_DIGEST="${_SKIP_OUT%%$'\n'*}"
  if [[ "$_SKIP_DIGEST" =~ ^[0-9a-f]{64}$ && "$_SKIP_OUT" == *$'\n'* ]]; then
    LIVING_SKIP_NOTE="${_SKIP_OUT#*$'\n'}${MYCELIUM_NL}${MYCELIUM_NL}"
  else
    _SKIP_DIGEST=""
  fi
fi

# Release lifecycle and session locks before read-only context/summary assembly
# so concurrent starts or Stop hooks never wait behind summary formatting.
mycelium_release_session_lock
mycelium_release_stop_lock

# A reopen is silent: the PostToolUse hook that asked for it reports to the
# model itself, with this transaction's log path.
if [[ "$REOPEN" == true ]]; then
  exit 0
fi
# First, so the budgeter's head-keeping cut cannot reach it (see above).
MESSAGES="${LIVING_SKIP_NOTE}${MESSAGES}"

# --- Knowledge store maintenance (every host SessionStart, never a reopen) ---
# The hook never touches the global store: a stalled stat or read on a
# network home would hold up the start, and Antigravity kills a slow startup
# hook and does not retry it. knowledge_audit.py does every store check, the
# due check and the deterministic part of the daily audit (promotion
# candidates by title, staleness, INDEX counts, the stamp). The hook launches
# it at every start in its own session after the context is emitted (end of
# the hook). It leaves its notice (a missing store, what the audit found, or
# why it failed) in this repository's private shared state; the next start
# shows it and, once the emitted context carried its opening, removes it.
# Promotion stays automatic: a notice with candidates is an instruction to
# promote them in a background subagent (or after the task's work), with the
# candidate list and the writer's command; only "does this apply beyond its
# project?" is left to judgment.
# At most $2 bytes of file $1, never ending inside a UTF-8 character: a split
# character would reach the JSON encoder as a lone surrogate, which a strict
# decoder rejects. Bytes are counted in the C locale.
_mycelium_head_utf8() (
  LC_ALL=C
  _s=$(head -c "$2" -- "$1" 2>/dev/null) || exit 1
  _i=${#_s}
  _k=0
  while (( _i > 0 && _k < 3 )); do
    case "${_s:_i-1:1}" in
      [$'\x80'-$'\xbf']) _i=$((_i - 1)); _k=$((_k + 1)) ;;
      *) break ;;
    esac
  done
  _need=0
  if (( _i > 0 )); then
    case "${_s:_i-1:1}" in
      [$'\xc0'-$'\xdf']) _need=1 ;;
      [$'\xe0'-$'\xef']) _need=2 ;;
      [$'\xf0'-$'\xf7']) _need=3 ;;
    esac
  fi
  if (( _need > _k )); then
    _s=${_s:0:_i-1}
  fi
  printf '%s' "$_s"
)

KNOWLEDGE_DIR=$(mycelium_knowledge_dir)
_AUDIT_NOTICE_FILE=""
_AUDIT_NOTICE_SHOWN=""
_NOTICE_SHARED="${MYCELIUM_SHARED_STATE_DIR:-}"
_NOTICE_SHARED="${_NOTICE_SHARED%/}"
if [[ -n "$_NOTICE_SHARED" && -d "$_NOTICE_SHARED" && ! -L "$_NOTICE_SHARED" && -O "$_NOTICE_SHARED" ]]; then
  _AUDIT_NOTICE_FILE="$_NOTICE_SHARED/knowledge-audit-notice.txt"
fi
if [[ -n "$_AUDIT_NOTICE_FILE" && -f "$_AUDIT_NOTICE_FILE" && ! -L "$_AUDIT_NOTICE_FILE" \
  && -O "$_AUDIT_NOTICE_FILE" ]]; then
  _AUDIT_NOTICE_SHOWN=$(_mycelium_head_utf8 "$_AUDIT_NOTICE_FILE" 4000) || _AUDIT_NOTICE_SHOWN=""
  case "$_AUDIT_NOTICE_SHOWN" in
    "KNOWLEDGE PROMOTION: "* | "KNOWLEDGE AUDIT: "* | "KNOWLEDGE STORE MISSING: "*)
      _ADVISORY_AT=${#MESSAGES}
      MESSAGES="${MESSAGES}${_AUDIT_NOTICE_SHOWN}${MYCELIUM_NL}${MYCELIUM_NL}"
      note_advisory "$_ADVISORY_AT"
      ;;
    "KNOWLEDGE AUDIT FAILED: "*)
      MESSAGES="${MESSAGES}${_AUDIT_NOTICE_SHOWN}${MYCELIUM_NL}${MYCELIUM_NL}"
      ;;
    *) _AUDIT_NOTICE_SHOWN="" ;;
  esac
fi

_HANDOFF_PIECE=""
_LOG_PIECE=""
_FINDINGS_INDEX_PIECE=""
_MAP_PIECE=""

if [ "$SOURCE" = "startup" ]; then

# --- Claude Science core plugin (Claude Code only) ---
# That plugin runs analysis in its own cells, which no Mycelium hook sees, so
# the agent has to be told before anything runs. Not every session loads a
# Mycelium skill or opens MYCELIUM.md, and in live runs the agent followed
# this hook's directives, so the line goes here.
# The line is given only when a settings file this session reads switches the
# plugin on and the repository has not recorded "keep". Asking the `claude`
# CLI would cost a process start at every session start, so the hook reads
# the three settings files itself: the first of them that names the plugin
# decides, in Claude Code's order (the project's local file, its shared file,
# then the user's). A plugin switched on any other way (managed settings, the
# `--settings` launch flag) gets no line here; the setup step, the analyze
# skill and MYCELIUM.md still run the check. The helper settles the answer.
# Over the cap, the budgeter keeps only the first sentence, and a large
# project with long paths has almost no room to spare there. So the first
# sentence names the check without any path, and the full command (two
# absolute paths) comes second.
_SCIENCE_HELPER="$HERE/../scripts/setup_claude_science.py"
_science_plugin_on_in_settings() {
  local file key='"claude-science@claudeai-claude-science"[[:space:]]*:[[:space:]]*'
  for file in "$REPO_ROOT/.claude/settings.local.json" "$REPO_ROOT/.claude/settings.json" \
    "${CLAUDE_CONFIG_DIR:-${HOME:-}/.claude}/settings.json"; do
    [[ -f "$file" ]] || continue
    if grep -Eq "${key}true" "$file" 2>/dev/null; then return 0; fi
    if grep -Eq "${key}false" "$file" 2>/dev/null; then return 1; fi
  done
  return 1
}
_science_keep_recorded() {
  local record="$LIVING_DIR/claude-science.json"
  [[ -f "$record" && ! -L "$record" ]] \
    && grep -Eq '"core_plugin"[[:space:]]*:[[:space:]]*"keep"' "$record" 2>/dev/null
}
if [[ "$(mycelium_hook_host)" == "claude" && -d "$LIVING_DIR" && ! -L "$LIVING_DIR" \
  && -f "$_SCIENCE_HELPER" ]] && _science_plugin_on_in_settings && ! _science_keep_recorded; then
  _SCIENCE_CMD="python3 $(mycelium_helper_cmd setup_claude_science "$_SCIENCE_HELPER") --target-dir $(mycelium_shell_word "$REPO_ROOT") status"
  _ADVISORY_AT=${#MESSAGES}
  MESSAGES="${MESSAGES}CLAUDE SCIENCE: If this session lists anything named \`claude-science\`, or you cannot tell, run Mycelium's \`setup_claude_science.py status\` check once before any analysis. The full command is \`${_SCIENCE_CMD}\`; do what it prints. The name can be on a skill, an agent type, a tool or an MCP server. Exit 2 means the Claude Science core plugin is enabled in this repository with no recorded answer: ask the user its question first, and never turn the plugin off without their yes. Until they answer, and whatever they answer, run analysis as scripts through the shell or the repository's workflow tool, not in that plugin's cells: Mycelium does not record what runs there. If nothing in this session has that name, skip this.${MYCELIUM_NL}${MYCELIUM_NL}"
  note_advisory "$_ADVISORY_AT"
fi

# --- Session resume: load last-session.md if recent ---
SESSION_FILE="$STATE_DIR/last-session.md"
if [[ ! -f "$SESSION_FILE" && "$STATE_DIR" != "$MYCELIUM_SHARED_STATE_DIR" ]]; then
  SESSION_FILE="$MYCELIUM_SHARED_STATE_DIR/last-session.md"
fi
if [ -f "$SESSION_FILE" ]; then
  SESSION_MTIME=$(mycelium_file_mtime "$SESSION_FILE")
  NOW_TS=$(date +%s)
  SESSION_AGE_DAYS=$(( (NOW_TS - SESSION_MTIME) / 86400 ))
  if [ "$SESSION_AGE_DAYS" -lt 7 ]; then
    SESSION_CONTENT=$(cat "$SESSION_FILE")
    if [ -n "$SESSION_CONTENT" ]; then
      # Build visible summary for user (systemMessage field)
      SESSION_DATE=$(stat -f '%Sm' -t '%Y-%m-%d %H:%M' "$SESSION_FILE" 2>/dev/null \
        || date -r "$SESSION_FILE" '+%Y-%m-%d %H:%M' 2>/dev/null \
        || echo "recent")
      SYSTEM_MESSAGE="SESSION RESUME (${SESSION_DATE}):${MYCELIUM_NL}${SESSION_CONTENT}"
      # Add full content to agent context via MESSAGES accumulator
      _HANDOFF_PIECE="$SESSION_CONTENT"
      MESSAGES="${MESSAGES}${SESSION_CONTENT}${MYCELIUM_NL}${MYCELIUM_NL}Present the user with a 1-2 sentence reminder of the above before proceeding.${MYCELIUM_NL}${MYCELIUM_NL}"
    fi
  fi
fi

# --- Load recent session log context (project-filtered) ---
SESSION_LOG_DIR="$REPO_ROOT/.living/log"
if [ -d "$SESSION_LOG_DIR" ] && [ -f "$SESSION_LOG_DIR/LOG_REGISTRY.md" ]; then
  PROJECT_SLUG=$(basename "$REPO_ROOT" | tr '[:upper:]' '[:lower:]' | tr ' _' '--' | tr -cd '[:alnum:]-')
  RECENT_ROWS=$({ grep "| $PROJECT_SLUG " "$SESSION_LOG_DIR/LOG_REGISTRY.md" || true; } 2>/dev/null | tail -5)
  if [ -n "$RECENT_ROWS" ]; then
    HEADER="| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |"
    SEPARATOR="|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|"
    LOG_CONTEXT="RECENT SESSION LOG (${PROJECT_SLUG}):${MYCELIUM_NL}${HEADER}${MYCELIUM_NL}${SEPARATOR}${MYCELIUM_NL}${RECENT_ROWS}${MYCELIUM_NL}${MYCELIUM_NL}Full logs: .living/log/"
    _LOG_PIECE="$LOG_CONTEXT"
    MESSAGES="${MESSAGES}${LOG_CONTEXT}${MYCELIUM_NL}${MYCELIUM_NL}"
  fi
fi

# --- Load findings INDEX.md if meta-project exists ---
if [ -d "$LIVING_DIR/findings" ]; then
  # Walk up to find meta-project (parent directory with .living/)
  META_ROOT=""
  CHECK_DIR=$(dirname "$REPO_ROOT")
  while [ "$CHECK_DIR" != "/" ] && [ "$CHECK_DIR" != "." ]; do
    if [ -d "$CHECK_DIR/.living" ]; then
      META_ROOT="$CHECK_DIR"
      break
    fi
    CHECK_DIR=$(dirname "$CHECK_DIR")
  done

  # Load cross-project findings index if it exists
  if [ -n "$META_ROOT" ] && [ -f "$META_ROOT/.living/findings/INDEX.md" ]; then
    FINDINGS_INDEX=$(cat "$META_ROOT/.living/findings/INDEX.md")
    _FINDINGS_INDEX_PIECE="$FINDINGS_INDEX"
    MESSAGES="${MESSAGES}${FINDINGS_INDEX}${MYCELIUM_NL}${MYCELIUM_NL}"
  fi

  # Mention per-project FINDINGS_REGISTRY.md if it exists
  FINDINGS_REGISTRY="$LIVING_DIR/findings/FINDINGS_REGISTRY.md"
  if [ -f "$FINDINGS_REGISTRY" ]; then
    # Count topic files (excluding INDEX.md and FINDINGS_REGISTRY.md)
    TOPIC_COUNT=0
    for _tf in "$LIVING_DIR/findings/"*.md; do
      [ -f "$_tf" ] || continue
      _bn="${_tf##*/}"
      if [ "$_bn" != "INDEX.md" ] && [ "$_bn" != "FINDINGS_REGISTRY.md" ]; then
        TOPIC_COUNT=$((TOPIC_COUNT + 1))
      fi
    done
    REGISTRY_ROWS=$(grep -c "^| F-" "$FINDINGS_REGISTRY" 2>/dev/null || true)
    REGISTRY_ROWS=${REGISTRY_ROWS:-0}
    MESSAGES="${MESSAGES}FINDINGS REGISTRY: .living/findings/FINDINGS_REGISTRY.md exists (${REGISTRY_ROWS} findings across ${TOPIC_COUNT} topics). Read it for a quick scan of all findings in this project.${MYCELIUM_NL}${MYCELIUM_NL}"
  fi
fi

# Check 1: .living/ directory exists
if [ ! -d "$LIVING_DIR" ]; then
  MESSAGES="${MESSAGES}MYCELIUM WARNING: This repository has no .living/ directory. The post-action hook protocol has nowhere to write learnings and decisions. Run mycelium init to scaffold the living layer, or create .living/ manually with decisions.md, learnings.md, and conventions.md.${MYCELIUM_NL}${MYCELIUM_NL}"
else
  # Check 2: Required files exist
  MISSING_FILES=()
  for f in decisions.md learnings.md conventions.md; do
    if [ ! -f "$LIVING_DIR/$f" ]; then
      MISSING_FILES+=("$f")
    fi
  done

  if [ ${#MISSING_FILES[@]} -gt 0 ]; then
    MISSING_LIST=$(printf ", %s" "${MISSING_FILES[@]}")
    MISSING_LIST=${MISSING_LIST:2}  # Remove leading ", "
    MESSAGES="${MESSAGES}MYCELIUM WARNING: .living/ is missing required files: ${MISSING_LIST}. Create them before starting work so the post-action protocol can log learnings and decisions.${MYCELIUM_NL}${MYCELIUM_NL}"
  fi
fi

# --- Content summary (always emit when .living/ exists) ---
if [ -d "$LIVING_DIR" ]; then
  # Count entries in each file
  LEARNINGS_COUNT=0
  DECISIONS_COUNT=0
  CONVENTIONS_COUNT=0
  # Count with generate_index's parser so headings inside code fences
  # (illustrative examples) are skipped, exactly as INDEX.md counts them.
  # -I keeps the project directory off sys.path. A bare grep is the fallback.
  _ENTRY_COUNTS=$(python3 -I - "$HERE/../scripts" "$LIVING_DIR" 2>/dev/null <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from generate_index import count_headers_and_topics

living = Path(sys.argv[2])
counts = []
for name, file_type in (
    ("learnings.md", "learnings"),
    ("decisions.md", "decisions"),
    ("conventions.md", "conventions"),
):
    path = living / name
    counts.append(count_headers_and_topics(path, file_type)[0] if path.is_file() else 0)
print(*counts)
PY
  ) || _ENTRY_COUNTS=""
  if [[ "$_ENTRY_COUNTS" =~ ^[0-9]+\ [0-9]+\ [0-9]+$ ]]; then
    read -r LEARNINGS_COUNT DECISIONS_COUNT CONVENTIONS_COUNT <<< "$_ENTRY_COUNTS"
  else
    [ -f "$LIVING_DIR/learnings.md" ]   && LEARNINGS_COUNT=$(grep -c '^### ' "$LIVING_DIR/learnings.md" 2>/dev/null || true)
    [ -f "$LIVING_DIR/decisions.md" ]   && DECISIONS_COUNT=$(grep -c '^### ' "$LIVING_DIR/decisions.md" 2>/dev/null || true)
    [ -f "$LIVING_DIR/conventions.md" ] && CONVENTIONS_COUNT=$(grep -c '^## ' "$LIVING_DIR/conventions.md" 2>/dev/null || true)
  fi
  LEARNINGS_COUNT=${LEARNINGS_COUNT:-0}
  DECISIONS_COUNT=${DECISIONS_COUNT:-0}
  CONVENTIONS_COUNT=${CONVENTIONS_COUNT:-0}

  # Count session logs (exclude registry files) and locate the most recent log in one pass
  SESSION_LOG_COUNT=0
  MOST_RECENT_LOG=""
  if [ -d "$LOG_DIR" ]; then
    for _lf in "$LOG_DIR"/*.md; do
      [ -f "$_lf" ] || continue
      _bn="${_lf##*/}"
      if [ "$_bn" != "LOG_REGISTRY.md" ] && [ "$_bn" != "REGISTRY.md" ]; then
        SESSION_LOG_COUNT=$((SESSION_LOG_COUNT + 1))
        MOST_RECENT_LOG="$_lf"
      fi
    done
  fi

  # Count findings topics (exclude INDEX.md and FINDINGS_REGISTRY.md)
  FINDINGS_COUNT=0
  if [ -d "$LIVING_DIR/findings" ]; then
    for _ff in "$LIVING_DIR/findings"/*.md; do
      [ -f "$_ff" ] || continue
      _ffbn="${_ff##*/}"
      [ "$_ffbn" != "INDEX.md" ] && [ "$_ffbn" != "FINDINGS_REGISTRY.md" ] && FINDINGS_COUNT=$((FINDINGS_COUNT + 1))
    done
  fi

  # Extract a brief highlight from the most recent session log
  LAST_SESSION_DATE=""
  LAST_SESSION_SNIPPET=""
  if [ -n "$MOST_RECENT_LOG" ]; then
    LAST_SESSION_DATE=$(printf '%s\n' "${MOST_RECENT_LOG##*/}" | cut -d'-' -f1-3)
    # Extract first timestamped entry content (bullet lines after the first ### HH:MM header)
    LAST_SESSION_SNIPPET=$(awk '/^### [0-9][0-9]:[0-9][0-9]/{found=1; next} found && /^-/{print; count++; if(count>=2) exit} found && /^###/{exit}' "$MOST_RECENT_LOG" 2>/dev/null | head -2 | sed 's/^- //' | tr '\n' ' ' | sed 's/  */ /g;s/ $//')
  fi

  # Build summary line
  SUMMARY_LINE="MYCELIUM SUMMARY: ${LEARNINGS_COUNT} learnings, ${DECISIONS_COUNT} decisions, ${CONVENTIONS_COUNT} conventions, ${SESSION_LOG_COUNT} session logs"
  [ "$FINDINGS_COUNT" -gt 0 ] && SUMMARY_LINE="${SUMMARY_LINE}, ${FINDINGS_COUNT} findings"
  SUMMARY_LINE="${SUMMARY_LINE}."
  if [ -n "$LAST_SESSION_DATE" ] && [ -n "$LAST_SESSION_SNIPPET" ]; then
    SUMMARY_LINE="${SUMMARY_LINE} Last session (${LAST_SESSION_DATE}): ${LAST_SESSION_SNIPPET}"
  elif [ -n "$LAST_SESSION_DATE" ]; then
    SUMMARY_LINE="${SUMMARY_LINE} Last session: ${LAST_SESSION_DATE}."
  fi

  MESSAGES="${MESSAGES}${SUMMARY_LINE}${MYCELIUM_NL}${MYCELIUM_NL}"

  # --- Inject INDEX.md knowledge cluster summaries ---
  _mycelium_neutralize_index_footers() {
    local text="$1"
    local neutral='_Heuristic clustering: tags with ≥2 entries, top 6 by count. Fetch matching entries with Mycelium'"'"'s `recall_lessons` helper (`--living-dir <path> --tag <tag>` or `--id L-N`)._'
    local old1='_Heuristic clustering: tags with ≥2 entries, top 6 by count. To fetch matching entries: `python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/recall_lessons.py" --living-dir <path> --tag <tag>` or `--id L-N`._'
    local old2='_Heuristic clustering: tags with ≥2 entries, top 6 by count. To fetch matching entries: `python3 skills/core/scripts/recall_lessons.py --living-dir <path> --tag <tag>` or `--id L-N`._'
    local old3='_Heuristic clustering: tags with ≥2 entries, top 6 by count. To fetch matching entries: `python3 .mycelium/helper.py recall_lessons --living-dir <path> --tag <tag>` or `--id L-N`._'
    text="${text//"$old1"/$neutral}"
    text="${text//"$old2"/$neutral}"
    text="${text//"$old3"/$neutral}"
    printf '%s' "$text"
  }
  INDEX_FILE="$LIVING_DIR/INDEX.md"
  if [ -f "$INDEX_FILE" ]; then
    # Only inject if sentinel markers are present (structured format — not legacy)
    if grep -q "<!-- BEGIN KNOWLEDGE SUMMARY -->" "$INDEX_FILE" 2>/dev/null; then
      KNOWLEDGE_SUMMARY=$(awk '/<!-- BEGIN KNOWLEDGE SUMMARY -->/{found=1; next} /<!-- END KNOWLEDGE SUMMARY -->/{exit} found{print}' "$INDEX_FILE" 2>/dev/null)
      if [ -n "$KNOWLEDGE_SUMMARY" ]; then
        KNOWLEDGE_SUMMARY=$(_mycelium_neutralize_index_footers "$KNOWLEDGE_SUMMARY")
        _MAP_PIECE="$KNOWLEDGE_SUMMARY"
        _RECALL_HINT=""
        if [ -f "$HERE/../scripts/recall_lessons.py" ]; then
          _RECALL_HINT=" To fetch matching entries: \`python3 $(mycelium_helper_cmd recall_lessons "$HERE/../scripts/recall_lessons.py") --living-dir $(mycelium_shell_word "$LIVING_DIR") --tag <tag>\` (or \`--id L-N\`)."
        fi
        MESSAGES="${MESSAGES}KNOWLEDGE MAP (read .living/INDEX.md for full details):${MYCELIUM_NL}${KNOWLEDGE_SUMMARY}${MYCELIUM_NL}${MYCELIUM_NL}Review relevant clusters before making decisions in those areas.${_RECALL_HINT}${MYCELIUM_NL}${MYCELIUM_NL}"
      fi
    fi
    # If file exists but has no sentinels (legacy format), skip — don't load the whole file
  fi
  # --- Surface active-recall escalation alerts when recall-ledger.json exists ---
  # Zero Python overhead on fresh repos without a recall-ledger.json file.
  if [ -f "$REPO_ROOT/.mycelium/recall-ledger.json" ] && [ ! -L "$REPO_ROOT/.mycelium/recall-ledger.json" ] && [ -f "$HERE/../scripts/recall_attribution.py" ]; then
    _ESC_LINE=$(python3 -I "$HERE/../scripts/recall_attribution.py" report --repo "$REPO_ROOT" --summary-line --local-only 2>/dev/null || true)
    if [ -n "$_ESC_LINE" ]; then
      MESSAGES="${MESSAGES}${_ESC_LINE}${MYCELIUM_NL}${MYCELIUM_NL}"
    fi
  fi
  # --- Surface automated hardening queue when hardening-queue.json exists ---
  # Zero Python overhead on fresh repos without a hardening-queue.json file.
  if [ "${MYCELIUM_HARDENING_QUEUE:-1}" = "1" ] && [ ! -L "$REPO_ROOT/.mycelium" ] && [ -f "$REPO_ROOT/.mycelium/hardening-queue.json" ] && [ ! -L "$REPO_ROOT/.mycelium/hardening-queue.json" ] && [ -f "$HERE/../scripts/hardening_queue.py" ]; then
    _HQ_LINE=$(python3 -I "$HERE/../scripts/hardening_queue.py" summary-line --repo "$REPO_ROOT" --max-chars 400 --refresh 2>/dev/null || true)
    if [ -n "$_HQ_LINE" ]; then
      MESSAGES="${MESSAGES}${_HQ_LINE}${MYCELIUM_NL}${MYCELIUM_NL}"
    fi
  fi
  # --- Surface adaptive telemetry alert when low-yield scilintr rules recur ---
  # Zero Python overhead unless scilintr is configured and >=2 per-session auto-lint
  # logs exist. The pooled .mycelium/auto-lint-events.jsonl is not a session and
  # does not count toward the gate.
  if [ "${MYCELIUM_ADAPTIVE_HEALTH:-1}" = "1" ] \
    && [ "${MYCELIUM_AUTO_LINT:-1}" = "1" ] \
    && [ ! -L "$LIVING_DIR" ] \
    && [ -f "$LIVING_DIR/linters.json" ] && [ ! -L "$LIVING_DIR/linters.json" ] \
    && [ ! -L "$REPO_ROOT/.mycelium" ] \
    && [ -f "$HERE/../scripts/adaptive_health.py" ]; then
    _AL_LOG_COUNT=0
    if [ "$_AL_LOG_COUNT" -lt 2 ] && [ -d "$REPO_ROOT/.mycelium/sessions" ] && [ ! -L "$REPO_ROOT/.mycelium/sessions" ]; then
      for _al_ev in "$REPO_ROOT/.mycelium/sessions"/*/auto-lint-events.jsonl; do
        [ -f "$_al_ev" ] && [ -s "$_al_ev" ] && [ ! -L "$_al_ev" ] && [ ! -L "${_al_ev%/*}" ] || continue
        _AL_LOG_COUNT=$(( _AL_LOG_COUNT + 1 ))
        if [ "$_AL_LOG_COUNT" -ge 2 ]; then
          break
        fi
      done
    fi
    if [ "$_AL_LOG_COUNT" -ge 2 ]; then
      _AH_LINE=$(python3 -I "$HERE/../scripts/adaptive_health.py" summary-line --repo "$REPO_ROOT" --max-chars 320 --only-if-linter-enabled 2>/dev/null || true)
      if [ -n "$_AH_LINE" ]; then
        MESSAGES="${MESSAGES}${_AH_LINE}${MYCELIUM_NL}${MYCELIUM_NL}"
      fi
    fi
  fi
fi
elif [ "$SOURCE" = "compact" ]; then
  # 1. Reset active-recall dedupe & char budget on compaction (zero Python overhead when absent)
  if [ "${MYCELIUM_ACTIVE_RECALL:-1}" = "1" ] && [ -f "$HERE/../scripts/active_recall.py" ]; then
    _RECALL_SID=""
    if [ -n "${HOST_SESSION_ID:-}" ] && [ "${#HOST_SESSION_ID}" -le 128 ]; then
      _RECALL_SID="$HOST_SESSION_ID"
    fi
    if [ -n "$_RECALL_SID" ]; then
      _RECALL_STATE_PATH="$REPO_ROOT/.mycelium/sessions/${_RECALL_SID}/active-recall-state.json"
    else
      _RECALL_STATE_PATH="$REPO_ROOT/.mycelium/active-recall-state.json"
    fi
    if [ -f "$_RECALL_STATE_PATH" ] && [ ! -L "$_RECALL_STATE_PATH" ]; then
      if [ -n "$_RECALL_SID" ]; then
        python3 -I "$HERE/../scripts/active_recall.py" compact-reset --repo-root "$REPO_ROOT" --session-id "$_RECALL_SID" >/dev/null 2>&1 || true
      else
        python3 -I "$HERE/../scripts/active_recall.py" compact-reset --repo-root "$REPO_ROOT" >/dev/null 2>&1 || true
      fi
    fi
  fi

  # 2. Remind the compacted model of the append-only active session log path
  if [ -f "$ACTIVE_LOG_FILE" ] && [ ! -L "$ACTIVE_LOG_FILE" ]; then
    _COMPACT_LOG_PATH=$(head -n 1 "$ACTIVE_LOG_FILE" 2>/dev/null || true)
    if [ -n "$_COMPACT_LOG_PATH" ]; then
      case "$MESSAGES" in
        *"$_COMPACT_LOG_PATH"*) ;;
        *) MESSAGES="${MESSAGES}ACTIVE SESSION LOG (append-only; do not rewrite header): ${_COMPACT_LOG_PATH}${MYCELIUM_NL}${MYCELIUM_NL}" ;;
      esac
    fi
  fi

  # 3. Re-inject only the compact KNOWLEDGE MAP (skipping stale last-session.md, LOG_REGISTRY.md, and counts)
  if [ -d "$LIVING_DIR" ] && [ ! -L "$LIVING_DIR" ]; then
    INDEX_FILE="$LIVING_DIR/INDEX.md"
    if [ -f "$INDEX_FILE" ] && [ ! -L "$INDEX_FILE" ] && grep -q "<!-- BEGIN KNOWLEDGE SUMMARY -->" "$INDEX_FILE" 2>/dev/null; then
      KNOWLEDGE_SUMMARY=$(awk '/<!-- BEGIN KNOWLEDGE SUMMARY -->/{found=1; next} /<!-- END KNOWLEDGE SUMMARY -->/{exit} found{print}' "$INDEX_FILE" 2>/dev/null)
      if [ -n "$KNOWLEDGE_SUMMARY" ]; then
        _KS_NEUTRAL='_Heuristic clustering: tags with ≥2 entries, top 6 by count. Fetch matching entries with Mycelium'"'"'s `recall_lessons` helper (`--living-dir <path> --tag <tag>` or `--id L-N`)._'
        _KS_OLD1='_Heuristic clustering: tags with ≥2 entries, top 6 by count. To fetch matching entries: `python3 "$(cat .mycelium/plugin-root)/skills/core/scripts/recall_lessons.py" --living-dir <path> --tag <tag>` or `--id L-N`._'
        _KS_OLD2='_Heuristic clustering: tags with ≥2 entries, top 6 by count. To fetch matching entries: `python3 skills/core/scripts/recall_lessons.py --living-dir <path> --tag <tag>` or `--id L-N`._'
        _KS_OLD3='_Heuristic clustering: tags with ≥2 entries, top 6 by count. To fetch matching entries: `python3 .mycelium/helper.py recall_lessons --living-dir <path> --tag <tag>` or `--id L-N`._'
        KNOWLEDGE_SUMMARY="${KNOWLEDGE_SUMMARY//"$_KS_OLD1"/$_KS_NEUTRAL}"
        KNOWLEDGE_SUMMARY="${KNOWLEDGE_SUMMARY//"$_KS_OLD2"/$_KS_NEUTRAL}"
        KNOWLEDGE_SUMMARY="${KNOWLEDGE_SUMMARY//"$_KS_OLD3"/$_KS_NEUTRAL}"
        _MAP_PIECE="$KNOWLEDGE_SUMMARY"
        _RECALL_HINT=""
        if [ -f "$HERE/../scripts/recall_lessons.py" ]; then
          _RECALL_HINT="${MYCELIUM_NL}${MYCELIUM_NL}To fetch matching entries: \`python3 $(mycelium_helper_cmd recall_lessons "$HERE/../scripts/recall_lessons.py") --living-dir $(mycelium_shell_word "$LIVING_DIR") --tag <tag>\` (or \`--id L-N\`)."
        fi
        MESSAGES="${MESSAGES}KNOWLEDGE MAP (re-injected after compaction; read .living/INDEX.md for full details):${MYCELIUM_NL}${KNOWLEDGE_SUMMARY}${_RECALL_HINT}${MYCELIUM_NL}${MYCELIUM_NL}"
      fi
    fi
  fi
fi

# --- Cap SessionStart channels at conservative character limits ---
# Route both additionalContext and systemMessage through the shared hook budgeter
# so both channels stay bounded on mature repositories.
_MAX_SESSION_CHARS="${MYCELIUM_SESSION_START_MAX_CHARS:-6000}"
_MAX_SYSTEM_CHARS="${MYCELIUM_SYSTEM_MESSAGE_MAX_CHARS:-4000}"
[[ "$_MAX_SESSION_CHARS" =~ ^[0-9]+$ ]] || _MAX_SESSION_CHARS=6000
[[ "$_MAX_SYSTEM_CHARS" =~ ^[0-9]+$ ]] || _MAX_SYSTEM_CHARS=4000
_HOOK_BUDGET_SCRIPT="$HERE/../scripts/hook_budget.py"
if [ -f "$_HOOK_BUDGET_SCRIPT" ] && {
  (( _MAX_SESSION_CHARS > 0 && ${#MESSAGES} > _MAX_SESSION_CHARS )) \
  || (( _MAX_SYSTEM_CHARS > 0 && ${#SYSTEM_MESSAGE} > _MAX_SYSTEM_CHARS ));
}; then
  _NEW_MESSAGES=""
  _NEW_SYSTEM=""
  _BUDGET_OK=""
  {
    IFS= read -r -d '' _NEW_MESSAGES || true
    IFS= read -r -d '' _NEW_SYSTEM || true
    IFS= read -r -d '' _BUDGET_OK || true
  } < <(
    printf '%s\0%s\0%s\0%s\0%s\0%s\0%s' \
      "$MESSAGES" "$SYSTEM_MESSAGE" "$_FINDINGS_INDEX_PIECE" "$_MAP_PIECE" "$_LOG_PIECE" "$_HANDOFF_PIECE" \
      "$_ADVISORY_PIECES" \
      | python3 -I "$_HOOK_BUDGET_SCRIPT" \
          --mode session-start \
          --max-context "$_MAX_SESSION_CHARS" \
          --max-system "$_MAX_SYSTEM_CHARS" 2>/dev/null || true
  )
  if [[ "$_BUDGET_OK" == "OK" ]]; then
    MESSAGES="$_NEW_MESSAGES"
    SYSTEM_MESSAGE="$_NEW_SYSTEM"
  fi
fi

# --- Emit combined JSON ---
_EMITTED=false
if [ -n "$MESSAGES" ] || [ -n "$SYSTEM_MESSAGE" ]; then
  if mycelium_emit_context "SessionStart" "$MESSAGES" "$SYSTEM_MESSAGE"; then
    _EMITTED=true
    if [[ -n "$_SKIP_DIGEST" && "$MESSAGES" == *"$LIVING_SKIP_NOTE"* ]] \
      && MYCELIUM_STOP_LOCK_MAX_ATTEMPTS=20 mycelium_acquire_stop_lock "$_SKIP_SHARED"; then
      # Delivered: acknowledge the note under the lock Stop writes it under,
      # removing it only if no newer skip replaced it meanwhile.
      python3 -I "$HERE/../scripts/living_skip_notice.py" ack --note-file "$_SKIP_FILE" \
        --digest "$_SKIP_DIGEST" >/dev/null 2>&1 || true
      mycelium_release_stop_lock
    fi
  fi
fi

# A notice counts as shown once the emitted context carried it. An audit
# notice's first sentence is a whole instruction (promotion: the command and
# the first candidates), so the budgeter's first-sentence cut keeps it; its
# last resort keeps the head of the context and can clip a notice further.
# Either way the notice was shown, so it counts as shown once its opening
# made it in (a clipped line never repeats at every start). It is removed
# only if no newer audit replaced it meanwhile, and the next daily audit
# publishes again what is still relevant (a candidate not promoted is listed
# again). The transfer offer is one
# sentence, recorded only when the context carried all of it.
if [[ "$_EMITTED" == true && -n "$_AUDIT_NOTICE_SHOWN" \
  && "$MESSAGES" == *"${_AUDIT_NOTICE_SHOWN:0:60}"* ]] \
  && [[ "$(_mycelium_head_utf8 "$_AUDIT_NOTICE_FILE" 4000)" == "$_AUDIT_NOTICE_SHOWN" ]]; then
  rm -f -- "$_AUDIT_NOTICE_FILE" 2>/dev/null || true
fi
if [[ "$_EMITTED" == true && "${_TRANSFER_RECORD:-}" == true \
  && -n "${_TRANSFER_TEXT:-}" && "$MESSAGES" == *"$_TRANSFER_TEXT"* && ! -L "$_TRANSFER_OFFERED" ]]; then
  printf '%s transfer-offered\n' "$NOW_TS" > "$_TRANSFER_OFFERED" 2>/dev/null || true
fi

# The store checks and the audit, last: in their own session
# (start_new_session, so a host that kills the hook's process group on a
# timeout cannot reach them), with no descriptor shared with the host, so the
# start never waits on them. MYCELIUM_KNOWLEDGE_AUDIT_WAIT=1 waits, for tests.
if [[ -n "$_AUDIT_NOTICE_FILE" ]]; then
  _AUDIT_HELPER="${MYCELIUM_KNOWLEDGE_AUDIT_HELPER:-$HERE/../scripts/knowledge_audit.py}"
  python3 -I -c '
import subprocess, sys
child = subprocess.Popen([sys.executable] + sys.argv[2:], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
if sys.argv[1] == "1":
    child.wait()
' "${MYCELIUM_KNOWLEDGE_AUDIT_WAIT:-0}" "$_AUDIT_HELPER" --knowledge-dir "$KNOWLEDGE_DIR" \
    --scan-root "$REPO_ROOT" --notice-file "$_AUDIT_NOTICE_FILE" \
    </dev/null >/dev/null 2>&1 || true
fi
exit 0
