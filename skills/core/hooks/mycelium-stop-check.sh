#!/usr/bin/env bash
# mycelium-stop-check.sh — Claude Code Stop hook
# 1. Auto-finalizes session log in .living/log/ (factual record, guaranteed)
# 2. Blocks session end if meaningful work was performed but .living/
#    learnings/decisions were not updated (enforces reflection)
# Does NOT block read-only or config-only sessions.
#
# Install: Add to .claude/settings.local.json under "Stop" hooks
# Input: JSON on stdin with session metadata
# Output: JSON with {"decision": "block", "reason": "..."} to prevent stop if needed

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/mycelium-hook-lib.sh"

# Consume the hook payload. Claude Code and Codex set stop_hook_active=true
# after a Stop hook asks the model to continue. That flag must not bypass an
# outstanding Mycelium reminder: the state checks below naturally stop
# blocking once .living/ has been updated, which is the recursion guard.
INPUT=$(cat)
mycelium_payload_preload INPUT 'opt:session_id' 'get:cwd'
if mycelium_python_stalled; then exit 0; fi
HOST_SESSION_ID=$(mycelium_json_get_optional_string 'session_id' INPUT) || exit 0
# The working directory the host reported for this session, read once and
# used twice: the repository root is resolved from it (below), and it is the
# session's own folder for Stop's snapshots, which record a subproject's
# .living/ from it because the Codex dispatcher runs this hook from the
# repository root. A missing or unusable cwd (an empty payload) leaves the
# root to mycelium_session_repo_root's own fallback (the hook's git toplevel)
# and makes the hook's own directory the session folder.
PAYLOAD_CWD=$(mycelium_json_get 'cwd' INPUT)
SESSION_CWD="$PAYLOAD_CWD"
if [[ -z "$SESSION_CWD" || ! -d "$SESSION_CWD" ]]; then
  SESSION_CWD=$(pwd)
fi

# Determine repo root early (used by both log finalization and .living/ checks)
# from the session's own directory, as SessionStart and the PostToolUse
# trackers do (issue #144: a worktree session's hooks run in the main checkout).
REPO_ROOT=$(mycelium_session_repo_root "$PAYLOAD_CWD" "$HOST_SESSION_ID")
if [ -z "$REPO_ROOT" ]; then
  exit 0
fi

# Seen in this checkout: a subproject scope this session recorded in another
# checkout of the repository no longer holds (mycelium_drop_scope_outside).
# Done before anything below can return early.
STATE_DIR="" mycelium_drop_scope_outside "$REPO_ROOT" "$SESSION_CWD"
# Reconcile open observation intervals at Stop. Claude Code runs no foreground
# tool call past the end of its turn, so its open foreground calls that never
# got a Post (denied or interrupted) close at turn end. Codex calls can outlive
# a turn as yielded PTY sessions, so Codex never closes blindly at turn end: it
# closes only open non-detached Bash calls whose own rollout transcript shows
# `item_completed` with an integer exit code. Runs on every Stop path,
# transaction or not; observation is never session work.
IO_STATE_HINT="${MYCELIUM_STATE_DIR:-$REPO_ROOT/.mycelium}"
if [[ "$IO_STATE_HINT" != /* ]]; then IO_STATE_HINT="$REPO_ROOT/$IO_STATE_HINT"; fi
# The `io` directory test comes first and starts no interpreter, so a
# repository that has never observed a call pays nothing here.
IO_HOST=$(mycelium_hook_host)
if [[ ( "$IO_HOST" == "claude" || "$IO_HOST" == "codex" ) && -n "$HOST_SESSION_ID" \
  && -d "$IO_STATE_HINT/io" \
  && -d "$REPO_ROOT/.living" && ! -L "$REPO_ROOT/.living" ]] \
  && mycelium_valid_session_id "$HOST_SESSION_ID" \
  && IO_SHARED=$(mycelium__checked_shared_state_dir "$REPO_ROOT" 2>/dev/null) \
  && [[ -d "$IO_SHARED/io" && ! -L "$IO_SHARED/io" ]]; then
  # On Claude, the Stop payload's transcript_path closes refused calls and
  # background_tasks ends finished background jobs; on Codex, transcript_path
  # closes completed-without-Post yielded Bash calls.
  printf '%s' "$INPUT" | python3 "${MYCELIUM_IO_OBSERVER:-$HERE/../scripts/io_observer.py}" \
    turn-end --state-dir "$IO_SHARED" --host "$IO_HOST" --session "$HOST_SESSION_ID" \
    --stop-payload-stdin >/dev/null 2>&1 || true
fi
# Report, and clear, the skips this host session's hooks recorded while it had
# no transaction it owned. Used on the paths that end Stop without one. With
# `own-run`, STATE_DIR is this host session's own run directory with no
# transaction: lineage and read records a hook left there after the previous
# Stop accepted are reported and cleared too (work records reopen instead,
# before this runs).
mycelium_report_unowned_lineage_gaps() {
  local gap=""
  local taken=""
  local file="${STATE_DIR:-}/mycelium-unrecorded-events.tmp"
  gap=$(mycelium_take_unowned_lineage_skips \
    "$REPO_ROOT" "$(mycelium_hook_host)" "$HOST_SESSION_ID") || gap=""
  if [[ "${1:-}" == own-run && "${MYCELIUM_SESSION_SCOPED:-false}" == true \
    && -n "${STATE_DIR:-}" && "$STATE_DIR" != "${MYCELIUM_SHARED_STATE_DIR:-}" \
    && -f "$file" && ! -L "$file" ]]; then
    # One flock for the read and the removal: a duplicate Stop holds no
    # session lock here either.
    taken=$(mycelium_unrecorded_events drain-other "$file" 2>/dev/null) || taken=""
    if [[ "$taken" =~ ^[1-9][0-9]*$ ]]; then
      gap="${gap:+$gap }UNRECORDED EVENTS: ${taken} data-lineage or .living read record(s) this session were dropped because the session lock was unavailable; treat their provenance as unknown."
    fi
  fi
  if [[ -n "$gap" ]]; then
    mycelium_emit_context "Stop" "$gap"
  fi
}

# With no transaction for this host session, compare the repository against
# the baseline the previous accepted Stop carried forward (from the time it
# recorded). Project changes outside `.living/` and `.mycelium/` mean the turn
# did work no PostToolUse hook reopened for: reopen (status 0). Changes only
# under `.living/` (a note written in a turn with no other work) refresh the
# carried baseline and start time instead, so that note can never stand in
# for the reflection a later turn's work owes. Called with the state call's
# run directory in STATE_DIR and no locks held.
mycelium_stop_reopen_for_shell_changes() {
  local state_dir="${STATE_DIR:-}"
  local carried="$state_dir/next-turn-baseline.json"
  local helper="${MYCELIUM_SESSION_CHANGES_HELPER:-$HERE/../scripts/session_file_changes.py}"
  local start_ts=""
  local changed=""
  local collect_args=()
  [[ "${MYCELIUM_SESSION_SCOPED:-false}" == true && -n "$state_dir" \
    && "$state_dir" != "${MYCELIUM_SHARED_STATE_DIR:-}" ]] || return 1
  [[ -f "$carried" && ! -L "$carried" && -f "$helper" ]] || return 1
  start_ts=$(head -1 "$state_dir/next-turn-start-ts.tmp" 2>/dev/null || true)
  collect_args=(collect --classes --repo-root "$REPO_ROOT" --baseline "$carried" \
    --scope-file "$state_dir/session-scope.txt" \
    --exclude-prefix ".living/log/" --exclude ".living/INDEX.md")
  if [[ "$start_ts" =~ ^[0-9]{1,18}$ ]]; then
    collect_args+=(--start-ts "$start_ts")
  fi
  changed=$(python3 "$helper" "${collect_args[@]}" 2>/dev/null) || return 1
  [[ -n "$changed" ]] || return 1
  # Only project work reopens. Notes in any notes folder (this session's or
  # another's) are not work, as in the transaction's own count of changed
  # files; they only move the carried baseline, below.
  if [[ -n "$(mycelium_changes_of work <<<"$changed")" ]]; then
    mycelium_reopen_post_tool_transaction "$REPO_ROOT" "$INPUT"
    return $?
  fi
  python3 "$helper" snapshot --repo-root "$REPO_ROOT" \
    ${SESSION_CWD:+--session-dir "$SESSION_CWD"} --output "$carried.tmp" \
    >/dev/null 2>&1 && mv -f "$carried.tmp" "$carried" \
    && printf '%s\n' "$(date +%s)" > "$state_dir/next-turn-start-ts.tmp"
  rm -f "$carried.tmp"
  return 1
}

# A post-tool hook whose lock wait outlasted the previous Stop's acceptance
# left work evidence in a run directory with no transaction. Reopen, so this
# Stop runs once more against a transaction that takes and enforces it. A
# lineage or read record alone waits for this session's next transaction.
# Called with STATE_DIR set to the run directory and no locks held.
mycelium_stop_reopen_for_unrecorded_work() {
  local file="${STATE_DIR:-}/mycelium-unrecorded-events.tmp"
  local taken=""
  [[ "${MYCELIUM_SESSION_SCOPED:-false}" == true && -n "${STATE_DIR:-}" \
    && "$STATE_DIR" != "${MYCELIUM_SHARED_STATE_DIR:-}" ]] || return 1
  [[ -f "$file" && ! -L "$file" ]] || return 1
  taken=$(mycelium_unrecorded_events take "$file" 2>/dev/null) || return 1
  [[ "$taken" =~ ^[1-9][0-9]*\  ]] || return 1
  mycelium_reopen_post_tool_transaction "$REPO_ROOT" "$INPUT"
}

# Codex has no separate active-recall Stop registration, so this hook runs the
# recall Stop attribution (ledger update, recovery-sentinel cleanup) once per
# Stop on every exit after the state call: accepted, blocked, a child session,
# no transaction for this session (a read-only turn), or a state failure. The
# accepted paths call it before their own follow-up work, with `accepted`; the
# EXIT trap covers the rest. Claude registers active recall on Stop itself, so
# this does nothing there. Fails open and prints nothing, so no exit's output or
# status changes. On an accepted Stop the router's recall advisory (lessons
# paused or due for structural hardening), which Claude shows from its own
# Stop registration, is kept in _MYCELIUM_AR_ADVISORY as one line of at most
# 600 characters for mycelium_emit_accepted_stop, together with any advisory a
# non-accepting Stop of the same session kept (other exits have already
# written their output, so theirs waits for the next accepted Stop).
_MYCELIUM_AR_STOP_DONE=""
_MYCELIUM_AR_ADVISORY=""
_mycelium_codex_active_recall_stop() {
  [[ -z "$_MYCELIUM_AR_STOP_DONE" ]] || return 0
  _MYCELIUM_AR_STOP_DONE=1
  [[ "$(mycelium_hook_host)" == "codex" && "${MYCELIUM_ACTIVE_RECALL:-1}" == "1" ]] || return 0
  local _ar_hook="$HERE/mycelium-active-recall.sh"
  local _accepted=0
  [[ "${1:-}" == accepted ]] && _accepted=1
  [[ -x "$_ar_hook" ]] || return 0
  local _target_root=""
  if [[ -n "${REPO_ROOT:-}" && -d "$REPO_ROOT/.living" && ! -L "$REPO_ROOT/.living" ]]; then
    _target_root="$REPO_ROOT"
  elif [[ -n "${LIVING_DIR:-}" && -d "$LIVING_DIR" && ! -L "$LIVING_DIR" ]]; then
    _target_root="$(cd "$(dirname "$LIVING_DIR")" 2>/dev/null && pwd || true)"
  fi
  [[ -n "$_target_root" && -d "$_target_root/.living" && ! -L "$_target_root/.living" ]] || return 0
  local _shared="${MYCELIUM_SHARED_STATE_DIR:-$_target_root/.mycelium}"
  local _ar_out="" _ar_msg="" _pending="" _saved=""
  if [[ -f "$_shared/active-recall-state.json" ]] || compgen -G "$_shared/sessions/*/active-recall-state.json" >/dev/null 2>&1; then
    _ar_out=$(
      cd "$_target_root" 2>/dev/null || true
      printf '%s' "${INPUT:-}" | MYCELIUM_STOP_ACCEPTED="$_accepted" "$_ar_hook" 2>/dev/null | head -c 8192
    ) || true
    if [[ -n "$_ar_out" ]]; then
      _ar_msg=$(printf '%s' "$_ar_out" | mycelium_json_get_optional_string systemMessage 2>/dev/null) \
        || _ar_msg=""
      _ar_msg=${_ar_msg//$'\r'/ }
      _ar_msg=${_ar_msg//$'\n'/ }
      # The router budgets it to 600 characters; never cut one mid-character.
      (( ${#_ar_msg} <= 2400 )) || _ar_msg=""
    fi
  fi
  # A fresh advisory follows the router, which produced it only where recall
  # is on. A kept one is shown and deleted only if this repository has not
  # opted out since; otherwise it stays untouched. The router's rule is asked
  # only when such a file is there, so most Stops start no Python for it.
  _pending=$(_mycelium_ar_pending_file "$_shared") || _pending=""
  if (( _accepted )); then
    if [[ -n "$_pending" && -f "$_pending" && ! -L "$_pending" ]] \
      && _mycelium_ar_recall_enabled "$_target_root"; then
      _saved=$(_mycelium_ar_take_pending "$_pending") || _saved=""
    fi
    _MYCELIUM_AR_ADVISORY=$(_mycelium_ar_merge_lines "$_saved" "$_ar_msg") || _MYCELIUM_AR_ADVISORY=""
  elif [[ -n "$_ar_msg" && -n "$_pending" ]]; then
    _mycelium_ar_save_pending "$_pending" "$_ar_msg" || true
  fi
  return 0
}

# A recall advisory from a Stop that did not accept is kept for the same
# session's next accepted Stop: the router speaks on a turn's first Stop, which
# Codex often blocks, and the retry (stop_hook_active) gets none. One regular
# file per session id under .mycelium/recall-advisory-pending/, at most two
# distinct lines of 2400 characters, replaced through a temporary file and
# deleted when an accepted Stop takes it. Files untouched for 7 days are
# pruned. Session ids outside [A-Za-z0-9._-]{1,128} keep nothing. Nothing is
# read, written, pruned or deleted unless `.mycelium/` and the pending
# directory are real directories this user owns (no links) and the file is a
# regular file, so no cleanup can reach outside the project. Each helper
# fails open.
_mycelium_ar_pending_file() {
  local shared="$1" sid="${HOST_SESSION_ID:-}"
  [[ "$sid" =~ ^[A-Za-z0-9._-]{1,128}$ && "$sid" != "." && "$sid" != ".." ]] || return 1
  shared="${shared%/}"
  [[ "${shared##*/}" == ".mycelium" && -d "$shared" && ! -L "$shared" && -O "$shared" ]] || return 1
  printf '%s/recall-advisory-pending/%s.txt' "$shared" "$sid"
}
# _mycelium_ar_pending_dir_safe FILE: the pending directory holding FILE and
# its parent `.mycelium/` are real directories owned by this user.
_mycelium_ar_pending_dir_safe() {
  local dir="${1%/*}"
  local shared="${dir%/*}"
  [[ "${dir##*/}" == "recall-advisory-pending" && "${shared##*/}" == ".mycelium" ]] || return 1
  [[ -d "$shared" && ! -L "$shared" && -O "$shared" ]] || return 1
  [[ -d "$dir" && ! -L "$dir" && -O "$dir" ]] || return 1
}
# _mycelium_ar_read_pending FILE: print a kept advisory (nothing if the file
# or its directory is unsafe, or the file is over the bound).
_mycelium_ar_read_pending() {
  local file="$1" saved=""
  _mycelium_ar_pending_dir_safe "$file" || return 0
  [[ -f "$file" && ! -L "$file" && -O "$file" ]] || return 0
  saved=$(head -c 4803 -- "$file" 2>/dev/null) || saved=""
  (( ${#saved} <= 4801 )) || saved=""
  printf '%s' "$saved"
}
_mycelium_ar_take_pending() {
  local file="$1"
  _mycelium_ar_pending_dir_safe "$file" || return 0
  [[ -f "$file" && ! -L "$file" && -O "$file" ]] || return 0
  _mycelium_ar_read_pending "$file"
  rm -f -- "$file" 2>/dev/null || true
  return 0
}
# _mycelium_ar_merge_lines TEXT...: the last two distinct non-empty lines of
# TEXT..., in order, joined by newlines.
_mycelium_ar_merge_lines() {
  local text="" line="" seen="" out=() duplicate
  for text in "$@"; do
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ -n "$line" && ${#line} -le 2400 ]] || continue
      duplicate=0
      for seen in ${out[@]+"${out[@]}"}; do
        if [[ "$seen" == "$line" ]]; then duplicate=1; fi
      done
      if (( ! duplicate )); then out+=("$line"); fi
    done <<< "$text"
  done
  if (( ${#out[@]} > 2 )); then
    out=("${out[@]:${#out[@]}-2}")
  fi
  local IFS=$'\n'
  printf '%s' "${out[*]:-}"
}
_mycelium_ar_save_pending() {
  local file="$1" message="$2" dir="" merged="" tmp=""
  dir="${file%/*}"
  [[ ! -L "$dir" ]] || return 0
  [[ -e "$dir" ]] || mkdir -- "$dir" 2>/dev/null || return 0
  _mycelium_ar_pending_dir_safe "$file" || return 0
  if [[ -e "$file" || -L "$file" ]]; then
    [[ -f "$file" && ! -L "$file" && -O "$file" ]] || return 0
  fi
  find "$dir" -maxdepth 1 -type f -name '*.txt' -mtime +7 -exec rm -f {} + 2>/dev/null || true
  merged=$(_mycelium_ar_merge_lines "$(_mycelium_ar_read_pending "$file")" "$message") || return 0
  [[ -n "$merged" ]] || return 0
  tmp=$(mktemp "$dir/.pending.XXXXXX" 2>/dev/null) || return 0
  if printf '%s\n' "$merged" > "$tmp" 2>/dev/null \
    && _mycelium_ar_pending_dir_safe "$file" && mv -f -- "$tmp" "$file" 2>/dev/null; then
    return 0
  fi
  rm -f -- "$tmp" 2>/dev/null || true
  return 0
}
# _mycelium_ar_recall_enabled ROOT: active recall is on for the repository,
# by the router's own rule (active_recall.repo_opted_out), not a shell
# imitation of its JSON reading. With no settings file it is off by default
# and on only under MYCELIUM_ACTIVE_RECALL=1, decided without starting Python. The check runs under a 2-second alarm and prints nothing;
# a failure or timeout counts as opted out, so a kept advisory then stays
# untouched for a later Stop.
_mycelium_ar_recall_enabled() {
  local root="$1" cfg="$1/.living/active-recall.json"
  if [[ ! -e "$cfg" && ! -L "$cfg" ]]; then
    [[ "${MYCELIUM_ACTIVE_RECALL:-}" == "1" ]]
    return
  fi
  python3 -I -c '
import signal, sys
from pathlib import Path
signal.alarm(2)
sys.path.insert(0, sys.argv[1])
from active_recall import repo_opted_out
sys.exit(1 if repo_opted_out(Path(sys.argv[2])) else 0)
' "$HERE/../scripts" "$root" >/dev/null 2>&1 </dev/null
}

# One state call runs the whole entry sequence below; a lock that is already
# held falls back to the bash retry loop and resumes the remaining checks.
#
# An identified late Stop must not recreate a completed transaction, so it
# resolves only an already-existing private run before normal shared setup.
# Another Stop for the same root may complete while this one waits for the
# repository lifecycle lock, and a duplicate may win the session lock first:
# re-resolve without creating state after each lock. A missing marker at any
# of those points means a harmless duplicate or late delivery.
if [[ -n "$HOST_SESSION_ID" ]]; then
  _STOP_OPS=(
    prepare:read-only+reason select:read-only require-marker
    lock:stop
    prepare:write+reason
    prepare:read-only+reason select:read-only require-marker
    lock:session
    prepare:read-only+reason select:read-only require-marker
    marker owner check:helper
  )
  _STOP_LOCK_OP=4
  _STOP_PREPARE_OP=5
  _STOP_SESSION_LOCK_OP=9
  _STOP_READ_OP=13
  _STOP_HELPER_OP=15
else
  _STOP_OPS=(
    prepare:bootstrap+reason select:read-only
    lock:stop
    prepare:write+reason
    lock:session
    marker owner check:helper
  )
  _STOP_LOCK_OP=3
  _STOP_PREPARE_OP=4
  _STOP_SESSION_LOCK_OP=5
  _STOP_READ_OP=6
  _STOP_HELPER_OP=8
fi
# Release whatever the state call takes even if this hook is killed while it
# waits: the lifecycle lock is recorded before any wait for the session lock.
# Both releases do nothing for a lock that was never taken. Recall attribution
# runs after them, so it never holds up another lifecycle hook. The note-cache
# lock (mycelium_emit_accepted_stop) is released too if the hook dies holding it.
trap '${_MYCELIUM_NOTE_CACHE_LOCK:+mycelium_release_note_cache_lock}; mycelium_release_session_lock; mycelium_release_stop_lock; _mycelium_codex_active_recall_stop' EXIT
if ! mycelium__state "$REPO_ROOT" "$INPUT" "${_STOP_OPS[@]}"; then
  _STOP_FAILED="$MYCELIUM__STATE_FAILED"
  _STOP_UNSAFE="$MYCELIUM__STATE_UNSAFE"
  _STOP_REASON="$MYCELIUM__STATE_REASON"
  if (( _STOP_FAILED == _STOP_HELPER_OP )); then
    # marker and owner already succeeded with both locks held; a failure on
    # the advisory helper check falls back to the direct bundled script path.
    MYCELIUM_HELPER_VERIFIED=false
    MYCELIUM_VERIFIED_HELPERS=""
    _MYCELIUM_HELPER_CHECKED_ROOT="$REPO_ROOT"
  else
    mycelium__state_release_held
    if (( _STOP_FAILED == _STOP_LOCK_OP )); then
      # A concurrent owner may still fail or be interrupted, so accepting this
      # Stop would bypass lifecycle enforcement. Preserve state and ask the host
      # to retry.
      mycelium_emit_stop_block \
        "STOP BLOCKED — the lifecycle transaction lock remained busy. Active state was preserved; wait for the other lifecycle hook to finish, then retry Stop."
    elif (( _STOP_FAILED == _STOP_PREPARE_OP || _STOP_UNSAFE > 0 )); then
      _STOP_UNSAFE_MSG="STOP BLOCKED — shared lifecycle state preparation failed. Active state was preserved; repair the unsafe state and retry Stop."
      if [[ -n "$_STOP_REASON" ]]; then
        _STOP_UNSAFE_MSG="STOP BLOCKED — shared lifecycle state preparation failed (${_STOP_REASON}). Active state was preserved; repair the unsafe state and retry Stop."
      fi
      mycelium_emit_stop_block "$_STOP_UNSAFE_MSG"
    elif (( _STOP_FAILED == _STOP_SESSION_LOCK_OP )); then
      mycelium_emit_stop_block \
        "STOP BLOCKED — the session event lock remained busy. Active state was preserved; wait for the in-flight hook to finish, then retry Stop."
    elif (( _STOP_FAILED >= _STOP_READ_OP )); then
      # The marker and owner reads never fail; reaching here means the state
      # process died after both locks were taken. Never accept on that.
      mycelium_emit_stop_block \
        "STOP BLOCKED — the active session state could not be read. Active state was preserved; retry Stop."
    elif [[ -n "$HOST_SESSION_ID" ]]; then
      mycelium_drop_scope_outside "$REPO_ROOT" "$SESSION_CWD"
      # This host session has no transaction. A turn whose only work was shell
      # edits (`printf > model.py`) reopens nothing from PostToolUse, so check
      # the baseline the last accepted Stop carried forward; if project files
      # changed, reopen and run this Stop once more against that transaction.
      if [[ -z "${MYCELIUM__STOP_REOPENED:-}" ]] \
        && { mycelium_stop_reopen_for_unrecorded_work \
          || mycelium_stop_reopen_for_shell_changes; }; then
        export MYCELIUM__STOP_REOPENED=1
        exec "$HERE/mycelium-stop-check.sh" <<<"$INPUT"
      fi
      # A session that moved here from another checkout of this repository and
      # did no work here since still holds its reservation there. Reopen here,
      # which takes it over (or leaves it if it recorded work), and run this
      # Stop once more against the transaction that now holds the session.
      if [[ -z "${MYCELIUM__STOP_REOPENED:-}" ]] \
        && mycelium_take_moved_transaction "$REPO_ROOT" "$HOST_SESSION_ID" probe \
        && mycelium_reopen_post_tool_transaction "$REPO_ROOT" "$INPUT"; then
        export MYCELIUM__STOP_REOPENED=1
        exec "$HERE/mycelium-stop-check.sh" <<<"$INPUT"
      fi
      # Commands its hooks could not record were kept in the shared unowned-
      # skip file; report them now rather than end the turn in silence.
      mycelium_report_unowned_lineage_gaps own-run
    fi
    exit 0
  fi
fi

mycelium_drop_scope_outside "$REPO_ROOT" "$SESSION_CWD"
HANDOFF_PATH="$STATE_DIR/last-session.md"

# Resolve and validate the active transaction before any Stop-side mutation.
# The host session ID is per invocation; repository timestamps are shared and
# therefore cannot distinguish a primary from a concurrently running child.
ACTIVE_LOG_FILE="$STATE_DIR/active-session-log.tmp"
ACTIVE_OWNER_FILE="$STATE_DIR/active-session-owner-id.tmp"
ACTIVE_MARKER_VALID=false
SESSION_OWNERSHIP="legacy"
LOG_PATH=""
OWNER_TS=""
OWNER_FORMAT=""
if [ -f "$ACTIVE_LOG_FILE" ]; then
  if [[ "$MYCELIUM_MARKER_STATE" == valid ]]; then
    ACTIVE_MARKER_VALID=true
    LOG_PATH="$MYCELIUM_MARKER_LOG"
    OWNER_TS="$MYCELIUM_MARKER_TS"
    OWNER_FORMAT="$MYCELIUM_MARKER_FORMAT"
  else
    # Never trust a separate owner token when the marker it supposedly owns is
    # invalid. Remove both and continue to independent lifecycle enforcement.
    rm -f "$ACTIVE_LOG_FILE" "$ACTIVE_OWNER_FILE"
  fi
fi

if [[ "$ACTIVE_MARKER_VALID" == true \
  && ( "$OWNER_FORMAT" == "owner-id-v1" \
    || -e "$ACTIVE_OWNER_FILE" || -L "$ACTIVE_OWNER_FILE" ) ]]; then
  OWNER_SESSION_ID="$MYCELIUM_OWNER_ID"
  if [[ "$MYCELIUM_OWNER_STATE" != valid ]] \
    || ! mycelium_valid_session_id "$HOST_SESSION_ID"; then
    mycelium_emit_stop_block \
      "STOP BLOCKED — active session ownership could not be validated. The primary lifecycle state was preserved; repair the owner marker or retry from its host session."
    exit 0
  elif [[ "$OWNER_SESSION_ID" != "$HOST_SESSION_ID" ]]; then
    # Child session: do not consolidate lineage, finalize/delete the primary
    # log, or consume any of the primary's shared enforcement state. Its own
    # unowned gaps are still reported, never appended to the owner's stream.
    mycelium_report_unowned_lineage_gaps
    exit 0
  else
    SESSION_OWNERSHIP="host-id"
  fi
fi

# Skips this host session's hooks recorded while it had no transaction (a
# refused reopen, a failed detector) join its raw stream when this Stop holds
# a valid transaction it owns, so the manifest's `skipped` list and the
# LINEAGE GAP report include them. Without one (the marker was invalid and
# has just been removed) no manifest will be written, so they are reported
# directly in this Stop's message instead.
UNOWNED_GAP_MSG=""
if [[ -n "$HOST_SESSION_ID" ]]; then
  if [[ "$ACTIVE_MARKER_VALID" == true && "$SESSION_OWNERSHIP" == host-id ]]; then
    # A failed move may leave copies in both the session stream and the
    # shared file. Accepting now would archive this stream and let a later
    # turn report the same gaps again, so block and let the retry finish the
    # move; skip_id collapses the repeated append within this manifest.
    if ! mycelium_take_unowned_lineage_skips "$REPO_ROOT" "$(mycelium_hook_host)" \
      "$HOST_SESSION_ID" "$STATE_DIR/mycelium-data-events.tmp" >/dev/null; then
      mycelium_emit_stop_block \
        "STOP BLOCKED — this session's unowned lineage skip records could not be moved into its lineage stream (lineage-skips-unowned.ndjson rewrite failed). Active state was preserved; retry Stop."
      exit 0
    fi
  else
    UNOWNED_GAP_MSG=$(mycelium_take_unowned_lineage_skips \
      "$REPO_ROOT" "$(mycelium_hook_host)" "$HOST_SESSION_ID") || UNOWNED_GAP_MSG=""
  fi
fi

# Consolidate lineage in-process before lifecycle enforcement. Hook runtimes
# launch sibling command hooks concurrently, so registering consolidation as a
# separate Stop handler would race the accepted-Stop cleanup below.
LINEAGE_HOOK="$HERE/mycelium-data-lineage-stop.sh"
# The lineage phase may leave an advisory access note (access_note.py); only
# the one it writes during this Stop is read.
ACCESS_NOTE_FILE="$STATE_DIR/access-note.tmp"
DECLARED_NOTE_FILE="$STATE_DIR/declared-note.tmp"
rm -f "$ACCESS_NOTE_FILE" "$DECLARED_NOTE_FILE" 2>/dev/null || true
if [[ -s "$STATE_DIR/mycelium-data-events.tmp" ]]; then
  if [[ ! -x "$LINEAGE_HOOK" ]] \
    || ! printf '%s' "$INPUT" | "$LINEAGE_HOOK"; then
    mycelium_emit_stop_block \
      "STOP BLOCKED — data-lineage consolidation failed. Raw events and active session state were preserved; inspect the lineage status sentinel or hook installation, then retry Stop."
    exit 0
  fi
fi
# Lineage counts as session work only through a record other than a
# data_command: a look at a data file (`head data/x.csv`) is recorded, but
# is not work that obliges a session log, as it does not reopen a
# transaction either. Every writer emits `"kind": "data_command"` with
# json.dumps spacing; inside a JSON string the quotes are escaped, so a
# command that merely contains that text cannot match.
LINEAGE_EVENT_COUNT=0
if [[ -s "$STATE_DIR/mycelium-data-events.tmp" ]] \
  && grep -qv '"kind": "data_command"' "$STATE_DIR/mycelium-data-events.tmp" 2>/dev/null; then
  LINEAGE_EVENT_COUNT=1
fi

# Commands the lineage recorder meant to record but could not left skip
# records in the raw stream (now the manifest's `skipped` list). Say so at
# Stop: silence must never read as "nothing ran".
LINEAGE_GAP_MSG=""
if [[ -s "$STATE_DIR/mycelium-data-events.tmp" ]] \
  && grep -q '"kind": "skip"' "$STATE_DIR/mycelium-data-events.tmp" 2>/dev/null; then
  LINEAGE_GAP_MSG=$(python3 - "$STATE_DIR/mycelium-data-events.tmp" "$HERE/../scripts" "$REPO_ROOT" "${MYCELIUM_SHARED_STATE_DIR:-}" <<'PY' 2>/dev/null || true
import sys
sys.path.insert(0, sys.argv[2])
import extract_data_lineage
msg = extract_data_lineage.format_lineage_gap_from_stream(
    sys.argv[1],
    repo_root=sys.argv[3] or None,
    state_dir=sys.argv[4] or None,
)
if msg:
    print(msg)
PY
)
fi
if [[ -n "$UNOWNED_GAP_MSG" ]]; then
  LINEAGE_GAP_MSG="${LINEAGE_GAP_MSG:+$LINEAGE_GAP_MSG }$UNOWNED_GAP_MSG"
fi
# The advisory access note (access_note.py): its first line is the note, the
# rest are `key<TAB>script<TAB>sha` lines. It is shown only by an accepting
# Stop (mycelium_emit_accepted_stop), never in a block reason, and its keys are
# then remembered so the same script at the same content is not named again.
ACCESS_NOTE=""
ACCESS_NOTE_KEYS=""
if [[ -f "$ACCESS_NOTE_FILE" && ! -L "$ACCESS_NOTE_FILE" ]] \
  && (( $(mycelium_file_size "$ACCESS_NOTE_FILE" 2>/dev/null || echo 99999) < 65536 )); then
  { IFS= read -r ACCESS_NOTE || true; } < "$ACCESS_NOTE_FILE" 2>/dev/null || ACCESS_NOTE=""
  if [[ "$ACCESS_NOTE" == "ACCESS NOTE: "* ]] && (( ${#ACCESS_NOTE} <= 2000 )); then
    ACCESS_NOTE_KEYS=$(grep $'^key\t' "$ACCESS_NOTE_FILE" 2>/dev/null | cut -f2-) || ACCESS_NOTE_KEYS=""
  else
    ACCESS_NOTE=""
  fi
fi
rm -f "$ACCESS_NOTE_FILE" 2>/dev/null || true
# The advisory declared-steps note (declared_note.py), read the same way: its
# first line is the note, the rest `key<TAB>path<TAB>sha` lines.
DECLARED_NOTE=""
DECLARED_NOTE_KEYS=""
if [[ -f "$DECLARED_NOTE_FILE" && ! -L "$DECLARED_NOTE_FILE" ]] \
  && (( $(mycelium_file_size "$DECLARED_NOTE_FILE" 2>/dev/null || echo 99999) < 65536 )); then
  { IFS= read -r DECLARED_NOTE || true; } < "$DECLARED_NOTE_FILE" 2>/dev/null || DECLARED_NOTE=""
  if [[ "$DECLARED_NOTE" == "DECLARED STEPS NOTE: "* ]] && (( ${#DECLARED_NOTE} <= 2000 )); then
    DECLARED_NOTE_KEYS=$(grep $'^key\t' "$DECLARED_NOTE_FILE" 2>/dev/null | cut -f2-) || DECLARED_NOTE_KEYS=""
  else
    DECLARED_NOTE=""
  fi
fi
rm -f "$DECLARED_NOTE_FILE" 2>/dev/null || true
# mycelium__remember_note_keys HELPER CACHE KEYS: record the named keys so the
# same file at the same content is not named again. The helper writes the
# cache: a regular file only, through an exclusively created temporary file,
# under its own deadline. Never fails.
mycelium__remember_note_keys() {
  local helper="$1" cache="$2" lines="$3" key="" keys=()
  [[ -n "$lines" && -n "${MYCELIUM_SHARED_STATE_DIR:-}" \
    && -d "$MYCELIUM_SHARED_STATE_DIR" ]] || return 0
  while IFS= read -r key; do
    [[ -z "$key" ]] || keys+=("$key")
  done <<< "$lines"
  python3 "$helper" --remember "$MYCELIUM_SHARED_STATE_DIR/$cache" \
    ${keys[@]+"${keys[@]}"} >/dev/null 2>&1 || true
  return 0
}
# mycelium_emit_accepted_stop MESSAGE [GAP]: the accepting Stop's output.
# Everything an accepted Stop says goes to `systemMessage`, on every host:
# MESSAGE (the routine ".living/ updated" confirmation), GAP (a lineage gap
# or unrecorded-events warning), the access and declared-steps notes and, on
# Codex, the recall advisory. On Claude,
# `additionalContext` on a Stop makes the model take another turn; a live run
# showed that turn opening a new transaction whose fallback handoff replaced
# the one just accepted. A Stop that finalized a transaction has already
# written GAP into its session log and published handoff, which the next
# session reads. A Stop with none of these stays silent. The notes' keys are
# then remembered so the same file at the same content is not named again.
# Never fails.
mycelium_emit_accepted_stop() {
  local message="$1" gap="${2:-}" escaped="" user=""
  # One line per part: Claude Code shows each line of a Stop's
  # `systemMessage` as its own "Stop says:" line, so a blank separator line
  # would show as an empty one.
  user="$message"
  if [[ -n "$gap" ]]; then
    user="${user:+$user$'\n'}$gap"
  fi
  if [[ -n "$ACCESS_NOTE" ]]; then
    user="${user:+$user$'\n'}$ACCESS_NOTE"
  fi
  if [[ -n "$DECLARED_NOTE" ]]; then
    user="${user:+$user$'\n'}$DECLARED_NOTE"
  fi
  # Codex's recall advisory (see _mycelium_codex_active_recall_stop) comes
  # last, and is dropped rather than lose the rest if it cannot be encoded.
  if [[ -n "${_MYCELIUM_AR_ADVISORY:-}" ]]; then
    escaped=$(mycelium_json_dumps_stdin "${user:+$user$'\n'}$_MYCELIUM_AR_ADVISORY" 2>/dev/null) \
      || escaped=""
  fi
  if [[ -z "$escaped" && -n "$user" ]]; then
    escaped=$(mycelium_json_dumps_stdin "$user" 2>/dev/null) || return 0
  fi
  if [[ -n "$escaped" ]]; then
    mycelium__fast_write "{\"systemMessage\": $escaped}"$'\n' || return 0
  else
    return 0
  fi
  [[ -n "$ACCESS_NOTE$DECLARED_NOTE" && -n "${MYCELIUM_SHARED_STATE_DIR:-}" ]] || return 0
  # Accepted Stops of different sessions run this after releasing their
  # lifecycle locks, so two can read and replace the same note cache at once
  # and one would drop the other's keys. One shared lock covers both caches;
  # if it is not free within about two seconds, nothing is remembered and
  # the note may be named once more.
  mycelium_acquire_directory_lock "$MYCELIUM_SHARED_STATE_DIR" note-cache.lock \
    _MYCELIUM_NOTE_CACHE_LOCK 40 2>/dev/null || return 0
  if [[ -n "$ACCESS_NOTE" ]]; then
    mycelium__remember_note_keys \
      "${MYCELIUM_ACCESS_NOTE_HELPER:-$HERE/../scripts/access_note.py}" \
      access-note-seen.tsv "$ACCESS_NOTE_KEYS"
  fi
  if [[ -n "$DECLARED_NOTE" ]]; then
    mycelium__remember_note_keys \
      "${MYCELIUM_DECLARED_NOTE_HELPER:-$HERE/../scripts/declared_note.py}" \
      declared-note-seen.tsv "$DECLARED_NOTE_KEYS"
  fi
  mycelium_release_note_cache_lock
  return 0
}
_MYCELIUM_NOTE_CACHE_LOCK=""
# Idempotent: forget the lock before removing it, so the EXIT trap never
# removes one this hook no longer holds.
mycelium_release_note_cache_lock() {
  local lock="$_MYCELIUM_NOTE_CACHE_LOCK"
  _MYCELIUM_NOTE_CACHE_LOCK=""
  [[ -z "$lock" ]] || mycelium_release_directory_lock "$lock" 2>/dev/null || true
  return 0
}
# Post-tool events of this transaction that a hook could not record (its
# session lock was unavailable). Take them now, under this Stop's locks. A
# `work` record (a project edit, a proven analysis run) is work of unknown
# extent: it starts a fresh work cycle, so only a .living/ update made after
# this point satisfies Stop, the block reason says why, and the record is
# consumed (the cycle now carries it). A `lineage` or `read` record is not
# session work, as its recorded counterpart is not; it is reported with the
# lineage gaps so its provenance reads as unknown rather than absent, and it
# stays in the file until an accepting Stop has reported it. Anything a hook
# appends while this Stop runs is caught by the acceptance checks below.
SESSION_CHANGES_KNOWN=0
# 1 when the comparison saw anything differ from the baseline, whether or not
# it counts for this session; see mycelium__baseline_still_exact.
BASELINE_STALE=0
COLLECT_FAILED=0
# Work a post-tool hook could not record (it timed out on the session lock)
# is of unknown extent. Stop takes that evidence once; this marker keeps the
# requirement with the transaction until an accepted Stop (a .living/ update)
# removes it, so a later Stop never waives the cycle as zero-change.
MYCELIUM_UNRECORDED_WORK_MARKER="$STATE_DIR/unrecorded-work-pending.tmp"
UNRECORDED_FILE="$STATE_DIR/mycelium-unrecorded-events.tmp"
UNRECORDED_MSG=""
UNRECORDED_KEPT=0
UNRECORDED_KEPT_GEN=0
if [[ -e "$UNRECORDED_FILE" || -L "$UNRECORDED_FILE" ]]; then
  _UNRECORDED_STATUS=0
  _UNRECORDED_TAKEN=$(mycelium_unrecorded_events take "$UNRECORDED_FILE" 2>/dev/null) \
    || _UNRECORDED_STATUS=$?
  if (( _UNRECORDED_STATUS == 75 )); then
    mycelium_emit_stop_block \
      "STOP BLOCKED — a post-tool hook is still writing evidence of an event it could not record. Active state was preserved; retry Stop." || true
    exit 0
  fi
  _UNRECORDED_WORK=1
  _UNRECORDED_OTHER=0
  _UNRECORDED_SIZE=""
  _UNRECORDED_GEN=""
  if [[ "$_UNRECORDED_TAKEN" =~ ^([0-9]+)\ ([0-9]+)\ ([0-9]+)\ ([0-9a-f]+)$ ]]; then
    _UNRECORDED_WORK="${BASH_REMATCH[1]}"
    _UNRECORDED_OTHER="${BASH_REMATCH[2]}"
    _UNRECORDED_SIZE="${BASH_REMATCH[3]}"
    _UNRECORDED_GEN="${BASH_REMATCH[4]}"
  fi
  if (( _UNRECORDED_WORK > 0 )); then
    if ! mycelium_start_work_cycle "$REPO_ROOT" \
      "${MYCELIUM_SESSION_CHANGES_HELPER:-$HERE/../scripts/session_file_changes.py}" \
      "$SESSION_CWD"; then
      # Without a fresh fingerprint and reminder an earlier .living/ update
      # could satisfy this work. Keep the evidence and retry.
      mycelium_emit_stop_block \
        "STOP BLOCKED — work a post-tool hook could not record needs a fresh .living/ fingerprint and reminder, and writing them failed. The evidence was preserved; repair ${STATE_DIR} if needed, then retry Stop." || true
      exit 0
    fi
    # Remember it with the transaction before the evidence is consumed.
    # Only a real state directory and a regular file (or nothing) at the
    # marker: mv into a linked directory would write the marker elsewhere.
    _UNRECORDED_MARK_TMP=""
    if ! mycelium_is_plain_state_file_slot "$STATE_DIR" "$MYCELIUM_UNRECORDED_WORK_MARKER" \
      || ! _UNRECORDED_MARK_TMP=$(mktemp "$STATE_DIR/.unrecorded-work-pending.XXXXXX" 2>/dev/null) \
      || ! printf '%s\n' "$_UNRECORDED_WORK" > "$_UNRECORDED_MARK_TMP" \
      || ! mv -f "$_UNRECORDED_MARK_TMP" "$MYCELIUM_UNRECORDED_WORK_MARKER" 2>/dev/null; then
      [[ -z "$_UNRECORDED_MARK_TMP" ]] || rm -f "$_UNRECORDED_MARK_TMP"
      mycelium_emit_stop_block \
        "STOP BLOCKED — work a post-tool hook could not record must be remembered until .living/ is updated, and writing that record failed. The evidence was preserved; repair ${STATE_DIR} if needed, then retry Stop." || true
      exit 0
    fi
    UNRECORDED_MSG="UNRECORDED WORK: ${_UNRECORDED_WORK} edit or analysis hook run(s) this session could not record their event because the session lock was unavailable. That work is not in the counts above; triage this turn's work as if it ran."
  fi
  if (( _UNRECORDED_OTHER > 0 )); then
    _UNRECORDED_NOTE="UNRECORDED EVENTS: ${_UNRECORDED_OTHER} data-lineage or .living read record(s) this session were dropped because the session lock was unavailable; treat their provenance as unknown."
    LINEAGE_GAP_MSG="${LINEAGE_GAP_MSG:+$LINEAGE_GAP_MSG }$_UNRECORDED_NOTE"
  fi
  if [[ -n "$_UNRECORDED_SIZE" ]]; then
    _UNRECORDED_STATUS=0
    _UNRECORDED_KEPT=$(mycelium_unrecorded_events consume-work "$UNRECORDED_FILE" \
      "$_UNRECORDED_SIZE" "$_UNRECORDED_GEN" 2>/dev/null) || _UNRECORDED_STATUS=$?
    if (( _UNRECORDED_STATUS != 0 )) \
      || [[ ! "$_UNRECORDED_KEPT" =~ ^([0-9]+)\ ([0-9a-f]+)$ ]]; then
      mycelium_emit_stop_block \
        "STOP BLOCKED — evidence of an event a post-tool hook could not record could not be updated. It was preserved; retry Stop." || true
      exit 0
    fi
    UNRECORDED_KEPT="${BASH_REMATCH[1]}"
    UNRECORDED_KEPT_GEN="${BASH_REMATCH[2]}"
  elif ! rm -f "$UNRECORDED_FILE" 2>/dev/null; then
    # Unreadable and unremovable (a directory, say). The work cycle above
    # already stands in for it, but it would block every retry: say so.
    mycelium_emit_stop_block \
      "STOP BLOCKED — ${UNRECORDED_FILE} is not a regular file Mycelium can read or remove. Remove it, then retry Stop." || true
    exit 0
  fi
fi
# The evidence was consumed by an earlier Stop, but its requirement still
# stands: say why on every retry instead of a bare "0 files changed".
if [[ -z "$UNRECORDED_MSG" ]] && [[ -e "$MYCELIUM_UNRECORDED_WORK_MARKER" || -L "$MYCELIUM_UNRECORDED_WORK_MARKER" ]]; then
  UNRECORDED_MSG="UNRECORDED WORK: an edit or analysis hook run earlier in this session could not record its event because the session lock was unavailable. That work is not in the counts above, and .living/ has not been updated since; triage this turn's work as if it ran."
fi
# Project files that changed in the checkout this session moved from, before
# its reservation moved here (mycelium_take_moved_transaction). That checkout's
# Stop will never run for this session, so this one enforces them: start a work
# cycle, as for unrecorded work, then consume the record. The cycle's reminder
# keeps a retry enforced until .living/ is updated.
MOVED_CHANGES_FILE="$STATE_DIR/moved-checkout-changes.tmp"
if [[ -f "$MOVED_CHANGES_FILE" && ! -L "$MOVED_CHANGES_FILE" ]]; then
  # One reader per value, each reading the whole file: a `| head` consumer
  # that exits early would kill its producer with SIGPIPE and, under
  # pipefail, this whole hook with it (exit 141, failing open on every retry).
  _MOVED_COUNT=$(awk 'NF { n++ } END { print n + 0 }' "$MOVED_CHANGES_FILE" 2>/dev/null || true)
  _MOVED_NAMES=$(awk 'NF && ++n <= 15 { printf "%s%s", (n > 1 ? ", " : ""), $0 }' \
    "$MOVED_CHANGES_FILE" 2>/dev/null || true)
  if ! mycelium_start_work_cycle "$REPO_ROOT" \
    "${MYCELIUM_SESSION_CHANGES_HELPER:-$HERE/../scripts/session_file_changes.py}" \
    "$SESSION_CWD"; then
    mycelium_emit_stop_block \
      "STOP BLOCKED — changes this session left in the checkout it moved from need a fresh .living/ fingerprint and reminder, and writing them failed. The evidence was preserved; repair ${STATE_DIR} if needed, then retry Stop." || true
    exit 0
  fi
  _MOVED_MORE=""
  if [[ "${_MOVED_COUNT:-0}" =~ ^[0-9]+$ ]] && (( _MOVED_COUNT > 15 )); then
    _MOVED_MORE=" (+$((_MOVED_COUNT - 15)) more)"
  fi
  _MOVED_MSG="MOVED SESSION: this session moved here from another checkout of this repository. ${_MOVED_COUNT:-0} project file(s) changed there after it started, or still owed reflection, and are not in the counts above: ${_MOVED_NAMES}${_MOVED_MORE}. Triage them if they are this session's work."
  UNRECORDED_MSG="${UNRECORDED_MSG:+$UNRECORDED_MSG }$_MOVED_MSG"
  rm -f "$MOVED_CHANGES_FILE"
fi
# The file now holds only the UNRECORDED_KEPT bytes (generation
# UNRECORDED_KEPT_GEN) of the lineage and read records this Stop reports.
# Anything else means a hook failed while this Stop ran: evidence this Stop
# has not accounted for, so ask for a retry that will.
mycelium_block_for_late_unrecorded() {
  local taken=""
  [[ -e "$UNRECORDED_FILE" || -L "$UNRECORDED_FILE" ]] || return 1
  taken=$(mycelium_unrecorded_events take "$UNRECORDED_FILE" 2>/dev/null) || taken=""
  if [[ "$taken" =~ ^0\ [0-9]+\ ([0-9]+)\ ([0-9a-f]+)$ \
    && "${BASH_REMATCH[1]}" == "$UNRECORDED_KEPT" ]] \
    && { (( UNRECORDED_KEPT == 0 )) \
      || [[ "${BASH_REMATCH[2]}" == "$UNRECORDED_KEPT_GEN" ]]; }; then
    return 1
  fi
  mycelium_emit_stop_block \
    "STOP BLOCKED — a post-tool hook could not record its event while this Stop ran. Active state was preserved; retry Stop so that event is accounted for." || true
  return 0
}
# Once acceptance can no longer fail before it reports them, the kept
# lineage and read records are done with (that generation only).
mycelium_consume_reported_unrecorded() {
  if (( UNRECORDED_KEPT > 0 )); then
    mycelium_unrecorded_events consume "$UNRECORDED_FILE" "$UNRECORDED_KEPT" \
      "$UNRECORDED_KEPT_GEN" >/dev/null 2>&1 || true
  fi
}
# mycelium_living_howto [record]: what satisfies a ".living/ not updated"
# block, with the exact recorder command, so an agent need not read this
# hook to find out. Stop checks the content of .living/learnings.md,
# decisions.md, conventions.md and findings/ against the cycle's start.
# The command between backticks runs as printed (a `learning|decision|...`
# alternative would run as a shell pipeline); the other subcommands are named
# in prose.
mycelium_living_howto() {
  local helper helper_cmd living lead="Record what this work taught"
  helper=$(cd "$HERE/../scripts" 2>/dev/null && pwd)/record_living_entry.py
  helper_cmd=$(mycelium_helper_cmd record_living_entry "$helper")
  living="${REPO_ROOT:-.}/.living"
  [[ "${1:-}" != record ]] || lead="record it"
  printf '%s as a new entry in .living/learnings.md, decisions.md, conventions.md or findings/ (that is what Stop checks). Run `python3 %s learning --living-dir %s --help` to see the fields of a learning, then run it again with those fields in place of --help; the decision and finding subcommands work the same way. Add a new entry for this work rather than rewriting an existing one; updating the Source: citations or mitigation_type of an existing entry, as the post-action protocol asks, is fine. Then update %s.' \
    "$lead" "$helper_cmd" "$(mycelium_shell_word "$living")" "$HANDOFF_PATH"
}
# mycelium_with_unrecorded REASON FILE_COUNT: append the unrecorded-work
# sentence. When no file change was seen at all, the "0 files changed" lead
# would contradict it, so the lead is replaced.
mycelium_with_unrecorded() {
  local reason="$1"
  if [[ -z "$UNRECORDED_MSG" ]]; then
    printf '%s' "$reason"
    return 0
  fi
  if [[ "${2:-0}" == 0 ]]; then
    reason="STOP BLOCKED — work this turn could not be fully recorded and .living/ was not updated. $(mycelium_living_howto)"
  fi
  printf '%s\n\n%s' "$reason" "$UNRECORDED_MSG"
}
mycelium_with_lineage_gap() {
  if [[ -n "$LINEAGE_GAP_MSG" ]]; then
    printf '%s\n\n%s' "$1" "$LINEAGE_GAP_MSG"
  else
    printf '%s' "$1"
  fi
}

# Hosts run Stop after every turn, so an accepted Stop usually ends a turn,
# not the host session. The next turn's work reopens a transaction from a
# PostToolUse hook, after its first command already ran, so SessionStart's
# snapshot at that moment would count that command's changes as pre-existing.
# Leave the next turn a baseline taken here instead: a turn in which no file
# changed keeps its baseline, which is still exact, and any other turn gets a
# fresh snapshot of where it ended. Reopen, resume, and compaction use it,
# together with the turn's start time (next-turn-start-ts.tmp).
TURN_HAD_WORK=1
BASELINE_CARRIED=false
mycelium__carry_is_scoped() {
  [[ "${MYCELIUM_SESSION_SCOPED:-false}" == true \
    && "$STATE_DIR" != "$MYCELIUM_SHARED_STATE_DIR" ]]
}

# The transaction's baseline may be carried as it is only when this Stop's
# comparison found nothing changed at all. That is the comparison's own
# answer (BASELINE_STALE), not this session's file count: a turn with no
# project work can still have changed a note (a .living/ entry written with
# no hook), and a sibling session's notes or work are no part of this
# session's count yet differ from the baseline all the same. Carrying the
# baseline from before any of them would charge them to a later turn, or let
# a note count as the reflection that turn's work owes.
mycelium__baseline_still_exact() {
  [[ "$TURN_HAD_WORK" == 0 && "${FILES_CHANGED:-}" =~ ^0+$ \
    && "${BASELINE_STALE:-0}" == 0 ]]
}

# Take the successor snapshot of a turn in which anything changed before any
# active state is removed. It fails, and the caller blocks with the
# transaction intact, when the snapshot cannot be written: accepting without
# a successor baseline would let the next turn's shell-only edits go
# unenforced.
mycelium_prepare_carried_baseline() {
  local helper="${MYCELIUM_SESSION_CHANGES_HELPER:-$SCRIPT_DIR/scripts/session_file_changes.py}"
  local next="$STATE_DIR/next-turn-baseline.json.next"
  # Once per Stop: a successor already installed is the one snapshot this
  # Stop takes.
  [[ "$BASELINE_CARRIED" == false ]] || return 0
  rm -f "$next"
  mycelium__carry_is_scoped || return 0
  mycelium__baseline_still_exact && return 0
  [[ -f "$helper" ]] || return 1
  python3 "$helper" snapshot --repo-root "$REPO_ROOT" \
    ${SESSION_CWD:+--session-dir "$SESSION_CWD"} --output "$next" \
    >/dev/null 2>&1 && [[ -f "$next" && ! -L "$next" ]] || {
    rm -f "$next"
    return 1
  }
}

# Install what the next turn starts from: the prepared snapshot, or, after a
# turn in which no file changed, this turn's own baseline, which is still exact.
mycelium_carry_baseline_forward() {
  local baseline="$STATE_DIR/session-file-baseline.json"
  local carried="$STATE_DIR/next-turn-baseline.json"
  local next="$STATE_DIR/next-turn-baseline.json.next"
  [[ "$BASELINE_CARRIED" == false ]] || return 0
  BASELINE_CARRIED=true
  if ! mycelium__carry_is_scoped; then
    rm -f "$baseline"
    return 0
  fi
  rm -f "$carried"
  # The next turn begins now. Its reopened log starts from this time, not
  # from the reopen, so a commit its first command makes is still inside the
  # window session accounting reads commits from.
  printf '%s\n' "$(date +%s)" > "$STATE_DIR/next-turn-start-ts.tmp" 2>/dev/null || true
  if [[ -f "$next" && ! -L "$next" ]]; then
    mv -f "$next" "$carried" 2>/dev/null || rm -f "$next"
    rm -f "$baseline"
  elif mycelium__baseline_still_exact \
    && [[ -f "$baseline" && ! -L "$baseline" ]]; then
    mv -f "$baseline" "$carried" 2>/dev/null || rm -f "$baseline"
  else
    rm -f "$baseline"
  fi
}

mycelium_block_for_carried_baseline() {
  mycelium_emit_stop_block \
    "STOP BLOCKED — the baseline this session's next turn starts from could not be written (session_file_changes.py snapshot failed). Active state was preserved; retry Stop."
}

# Accepting Stop owns final cleanup of data-lineage state. Retaining both files
# across a blocked Stop lets later analysis append to the same manifest.
mycelium_accept_lineage_session() {
  local session_marker="$STATE_DIR/data-lineage-session-id.tmp"
  local events_file="$STATE_DIR/mycelium-data-events.tmp"
  local session_id
  session_id=$(head -1 "$session_marker" 2>/dev/null || echo "")
  if [[ -z "$session_id" ]]; then
    session_id="$HOST_SESSION_ID"
  fi
  if [[ ! "$session_id" =~ ^[A-Za-z0-9._-]+$ ]]; then
    session_id="unattributed-$(date +%s)"
  fi

  if [[ -f "$events_file" ]]; then
    local prev_dir="$MYCELIUM_SHARED_STATE_DIR/mycelium-data-events-prev"
    local first_event_id=""
    # A stream of only data commands belongs to a turn that may release its
    # session number, which the next session can take again; name its raw
    # archive by the stream's first event_id too, as its manifest is. The
    # archive is the allowlisted copy consolidation wrote; the raw stream
    # is removed either way.
    if ! grep -qv '"kind": "data_command"' "$events_file" 2>/dev/null; then
      first_event_id=$(grep -o '"event_id": "[0-9a-f]*"' "$events_file" 2>/dev/null \
        | head -1 | sed -E 's/.*: "([0-9a-f]*)"/\1/' | cut -c1-12 || true)
      if [[ -n "$first_event_id" ]]; then
        session_id="${session_id}-data-commands-${first_event_id}"
      fi
    fi
    mkdir -p "$prev_dir"
    if [[ -f "$events_file.archive" ]]; then
      mv "$events_file.archive" "$prev_dir/${session_id}.tmp"
    fi
    rm -f "$events_file"
    # Keep only the 20 most recent (allowlisted) event archives.
    ls -t "$prev_dir"/*.tmp 2>/dev/null | tail -n +21 | xargs rm -f 2>/dev/null || true
  fi
  rm -f "$session_marker"
}

mycelium_cleanup_accepted_scoped_state() {
  # The one-time handoff explanation belongs to the accepted transaction, in a
  # flat (legacy) state directory as much as a scoped one. Never fatal: a
  # directory at this path must not fail an accepted Stop.
  rm -f "$STATE_DIR/handoff-check-blocked.tmp" "$STATE_DIR/.last-session.snapshot" \
    "$STATE_DIR/.last-session.fallback" "$STATE_DIR/zero-change-asked.tmp" \
    "$STATE_DIR/unrecorded-work-pending.tmp" "$STATE_DIR/$MYCELIUM_PROTOCOL_SHOWN_NAME" \
    "$STATE_DIR/$MYCELIUM_WORKFLOW_PROMPTED_NAME" \
    "$STATE_DIR/living-block-repeat.tmp" 2>/dev/null || true
  if [[ "${MYCELIUM_SESSION_SCOPED:-false}" != true \
    || "$STATE_DIR" == "$MYCELIUM_SHARED_STATE_DIR" ]]; then
    return 0
  fi
  # These are accepted-session artifacts only; retry-bearing state is retained
  # on every earlier failure/block path. Never recurse into an identity-derived
  # directory.
  rm -f "$STATE_DIR/last-session.md"
  rm -f "$STATE_DIR/mycelium-read-access.log"
  # This IDE can lose the hook response after finalization. Publish an
  # identity-bound receipt only after all acceptance effects have completed;
  # the native adapter can reconcile it without dispatching Stop again.
  local antigravity_host
  antigravity_host=$(mycelium_hook_host)
  if [[ "$antigravity_host" == antigravity-ide || "$antigravity_host" == antigravity-app \
        || "$antigravity_host" == antigravity-cli ]]; then
    python3 "$HERE/../scripts/antigravity_hooks.py" --record-accepted-stop \
      "$REPO_ROOT" "$HOST_SESSION_ID" "$antigravity_host"
  fi
  mycelium_release_session_lock
  rmdir "$STATE_DIR" 2>/dev/null || true
}

# The accepted transaction is complete: release the lifecycle and session
# locks before the best-effort follow-up (recall attribution, the hardening
# queue), which keeps its own file locks. Held through that work, they made
# another root's SessionStart or Stop time out after this transaction had
# already finished. Each release forgets its lock before removing it, so the
# EXIT trap's later release does nothing and never removes a lock a successor
# has taken since. The EXIT trap itself releases both before recall runs.
mycelium_release_lifecycle_locks() {
  mycelium_release_session_lock
  mycelium_release_stop_lock
}

_mycelium_refresh_hardening_queue() {
  [ "${MYCELIUM_HARDENING_QUEUE:-1}" = "1" ] || return 0
  local _hq_script="${SCRIPT_DIR:-$HERE/..}/scripts/hardening_queue.py"
  [ -f "$_hq_script" ] || return 0
  local _target_root=""
  if [ -d "$REPO_ROOT/.living" ] && [ ! -L "$REPO_ROOT/.living" ]; then
    _target_root="$REPO_ROOT"
  elif [ -n "${LIVING_DIR:-}" ] && [ -d "$LIVING_DIR" ] && [ ! -L "$LIVING_DIR" ]; then
    _target_root="$(cd "$(dirname "$LIVING_DIR")" 2>/dev/null && pwd || true)"
  fi
  [ -n "$_target_root" ] && [ -d "$_target_root/.living" ] && [ ! -L "$_target_root/.living" ] || return 0
  [ -f "$_target_root/.living/learnings.md" ] && [ ! -L "$_target_root/.living/learnings.md" ] || return 0
  python3 -I "$_hq_script" refresh --repo "$_target_root" >/dev/null 2>&1 || true
}

# _mycelium_auto_lint_has_state DIR SID: DIR holds auto-lint state for SID (or
# the session-less state when SID is empty), where auto_lint.lint_state_dir
# puts it: DIR's own .mycelium/, whatever MYCELIUM_STATE_DIR says.
_mycelium_auto_lint_has_state() {
  local _f="$1/.mycelium/auto-lint-state.json"
  [ -z "$2" ] || _f="$1/.mycelium/sessions/$2/auto-lint-state.json"
  [ -f "$_f" ] && [ ! -L "$_f" ]
}

# The edit hook keeps its records under the nearest .living/ above its payload
# cwd (auto_lint.lint_root_for), which is a subproject's own root when the
# session works in one. auto_lint.py resolves the roots the same way from
# SESSION_CWD, and also reads the repository Stop acts on. This shell check
# only spares a Python start when no state file exists in that repository or
# in the session's directory or any directory above it, up to its repository.
_mycelium_auto_lint_stop_summary() {
  [ "${MYCELIUM_AUTO_LINT:-1}" = "1" ] || return 0
  local _al_script="${SCRIPT_DIR:-$HERE/..}/scripts/auto_lint.py"
  [ -f "$_al_script" ] || return 0
  local _target_root=""
  if [ -d "$REPO_ROOT/.living" ] && [ ! -L "$REPO_ROOT/.living" ]; then
    _target_root="$REPO_ROOT"
  elif [ -n "${LIVING_DIR:-}" ] && [ -d "$LIVING_DIR" ] && [ ! -L "$LIVING_DIR" ]; then
    _target_root="$(cd "$(dirname "$LIVING_DIR")" 2>/dev/null && pwd || true)"
  fi
  local _sid=""
  if [ -n "${HOST_SESSION_ID:-}" ] && mycelium_valid_session_id "$HOST_SESSION_ID" 2>/dev/null; then
    _sid="$HOST_SESSION_ID"
  fi
  local _found="" _dir=""
  if [ -n "$_target_root" ] && _mycelium_auto_lint_has_state "$_target_root" "$_sid"; then
    _found=1
  elif [ -n "${SESSION_CWD:-}" ]; then
    _dir=$(cd "$SESSION_CWD" 2>/dev/null && pwd -P) || _dir=""
    while [ -n "$_dir" ]; do
      if _mycelium_auto_lint_has_state "$_dir" "$_sid"; then
        _found=1
        break
      fi
      if [ -e "$_dir/.git" ] || [ -L "$_dir/.git" ] || [ "$_dir" = "/" ]; then
        break
      fi
      _dir="${_dir%/*}"
      [ -n "$_dir" ] || _dir="/"
    done
  fi
  [ -n "$_found" ] || return 0
  # Codex shows the model nothing a Stop says, and `codex exec` shows the user
  # nothing either, so there the summary is also queued for the session's next
  # turn (stop_notices.py; the Codex dispatcher delivers it).
  local _queue=()
  if [ -n "$_target_root" ] && [ -n "$_sid" ] && [ "$(mycelium_hook_host)" = "codex" ]; then
    _queue=(--queue-notice-root "$_target_root")
  fi
  if [ -n "$_target_root" ]; then
    python3 -I "$_al_script" stop-summary --repo "$_target_root" --cwd "${SESSION_CWD:-$_target_root}" \
      --session-id "$_sid" --max-chars 350 ${_queue[@]+"${_queue[@]}"} 2>/dev/null || true
  else
    python3 -I "$_al_script" stop-summary --cwd "$SESSION_CWD" \
      --session-id "$_sid" --max-chars 350 2>/dev/null || true
  fi
  return 0
}

# A work cycle whose only work was an analysis run that changed no project
# file (no edit, no changed, untracked or capped path, no unrecorded work) is
# asked for a reflection once. Blocking it on every retry left an agent with
# nothing worth recording only two ways out: filler in .living/, or the host
# overriding the hook. The marker holds the cycle's reminder stamp and the
# transaction's log, so the next cycle or transaction is asked again. A cycle
# that changed project files is never softened. Marker problems fail closed:
# the caller then blocks as before.
mycelium_zero_change_marker() { printf '%s\n' "$STATE_DIR/zero-change-asked.tmp"; }
# mycelium_zero_change_waivable: this Stop proved the round of work changed
# nothing. Needs a completed change comparison against a readable baseline
# that found no path, no edit activity, and no unrecorded work, now or
# earlier in the transaction. Anything unknown keeps the strict block.
mycelium_zero_change_waivable() {
  [[ "${SESSION_CHANGES_KNOWN:-0}" == 1 ]] || return 1
  [[ "${PROJECT_FILES_CHANGED:-${FILES_CHANGED:-}}" =~ ^0+$ ]] || return 1
  [[ "${ACTIVITY_COUNT:-0}" =~ ^0+$ ]] || return 1
  [[ "${FILE_COUNT:-0}" =~ ^0+$ ]] || return 1
  [[ -z "${UNRECORDED_MSG:-}" ]] || return 1
  [[ ! -e "$MYCELIUM_UNRECORDED_WORK_MARKER" && ! -L "$MYCELIUM_UNRECORDED_WORK_MARKER" ]]
}
mycelium_zero_change_already_asked() {
  local marker
  marker=$(mycelium_zero_change_marker)
  [[ -f "$marker" && ! -L "$marker" ]] || return 1
  [[ "$(head -n 1 "$marker" 2>/dev/null || true)" == "$1 ${LOG_PATH:-}" ]]
}
mycelium_mark_zero_change_asked() {
  local marker temp=""
  marker=$(mycelium_zero_change_marker)
  mycelium_is_plain_state_file_slot "$STATE_DIR" "$marker" || return 1
  temp=$(mktemp "$STATE_DIR/.zero-change-asked.XXXXXX" 2>/dev/null) || return 1
  if printf '%s\n' "$1 ${LOG_PATH:-}" > "$temp" && mv -f "$temp" "$marker" 2>/dev/null; then
    return 0
  fi
  rm -f "$temp"
  return 1
}
mycelium_block_for_zero_change() {
  local reason
  reason="STOP BLOCKED — this turn ran analysis but changed no project files, and .living/ was not updated. If the run taught something worth keeping (a result, a decision, a gotcha), $(mycelium_living_howto record) If there is nothing worth recording, do not invent an entry: end your turn again and Stop will accept it. This is asked once per round of work."
  reason=$(mycelium_with_lineage_gap "$reason")
  mycelium_emit_stop_block "$reason" || true
}

# A ".living/ not updated" block is lifted only by a .living/ update, and
# stop_hook_active never bypasses it. When the user has told the agent not to
# write .living/ (or a permission prompt or sandbox refused the write), that
# blocked every Stop forever (a live Codex run: 28 blocks in two minutes). So
# the plain reflection block is given at most MYCELIUM_LIVING_REPEAT_CAP times
# per transaction; the next Stop accepts, whatever changed in between, warns
# the user (systemMessage), marks the session log footer, and keeps a note the
# next SessionStart shows until delivered. Nothing is written into the
# knowledge files. A .living/ update, an accepted Stop, a new work cycle or an
# abandoned transaction resets the count. A count left behind
# by a turn interrupted between blocks can release a later turn of the same
# transaction early; that is accepted, since the release is always reported.
# Only the plain block of a verified change set counts: a failed comparison,
# unrecorded-work evidence and every other STOP BLOCKED reason are never
# released. A moved-from checkout's record blocks only the Stop that consumes
# it (UNRECORDED_MSG, not counted); later plain blocks count, so the cap can
# release a turn whose source checkout could not be compared, and the
# warning then names only what this checkout saw. A counter that
# cannot be read or written keeps blocking, except that the host's own retry
# (stop_hook_active) then releases, so it cannot loop forever. On the
# Antigravity adapter's last allowed Stop (MYCELIUM_STOP_NO_CONTINUATION) a
# block cannot reach the agent, so the skip is reported there at once.
MYCELIUM_LIVING_REPEAT_CAP=3
REPEAT_RELEASED=false
REPEAT_SUMMARY=""
REPEAT_MESSAGE=""
mycelium_living_repeat_marker() { printf '%s\n' "$STATE_DIR/living-block-repeat.tmp"; }
mycelium_clear_living_repeat() {
  rm -f "$(mycelium_living_repeat_marker)" 2>/dev/null || true
}
# mycelium_living_repeat_eligible: this is the plain reflection block, with
# the change set compared against the session baseline (not an mtime guess,
# so never on the activity-only path of a Stop with no transaction) and no
# evidence of work a hook could not record.
mycelium_living_repeat_eligible() {
  [[ "${SESSION_CHANGES_KNOWN:-0}" == 1 ]] || return 1
  [[ "${COLLECT_FAILED:-0}" == 0 && -z "${UNRECORDED_MSG:-}" ]] || return 1
  [[ ! -e "$MYCELIUM_UNRECORDED_WORK_MARKER" && ! -L "$MYCELIUM_UNRECORDED_WORK_MARKER" ]]
}
# mycelium_living_repeat_hint: the block's way out for an agent told not to
# record, so a loop ends at the cap quickly and on the record.
mycelium_living_repeat_hint() {
  mycelium_living_repeat_eligible || return 0
  printf ' If the user asked you not to update .living/, say so and end your turn; after %s such blocks, the next Stop lets the turn end and tells the user the update was skipped.' \
    "$MYCELIUM_LIVING_REPEAT_CAP"
}
# mycelium_living_repeat_release REMINDERS PATHS: let this Stop through and
# word the warning (living_skip_notice.py builds it, so names are cut by
# characters, never by bytes). A failed helper still releases, with a plain
# warning.
mycelium_living_repeat_release() {
  local texts=""
  REPEAT_RELEASED=true
  texts=$(printf '%s\n' "$2" | python3 -I "$HERE/../scripts/living_skip_notice.py" stop \
    --reminders "$1" --repo-root "$REPO_ROOT" 2>/dev/null) || texts=""
  REPEAT_SUMMARY="${texts%%$'\n'*}"
  REPEAT_MESSAGE="${texts#*$'\n'}"
  REPEAT_MESSAGE="${REPEAT_MESSAGE%%$'\n'*}"
  if [[ -z "$texts" || "$texts" != *$'\n'* || -z "$REPEAT_SUMMARY" || -z "$REPEAT_MESSAGE" ]]; then
    REPEAT_SUMMARY="This turn's changes were not recorded in .living/ after $1 reminders."
    REPEAT_MESSAGE="LIVING UPDATE SKIPPED: ${REPEAT_SUMMARY} What it learned is not in the project's memory; ask the agent to record it in .living/ if that was not intended."
  fi
}
# mycelium_living_repeat_released PATHS: decide one plain ".living/ not
# updated" Stop. Returns 0 (setting REPEAT_RELEASED) when this Stop is let
# through; otherwise counts this block and returns 1.
mycelium_living_repeat_released() {
  local paths="$1" marker="" line="" size="" count=0 usable=false temp=""
  mycelium_living_repeat_eligible || return 1
  marker=$(mycelium_living_repeat_marker)
  if mycelium_is_plain_state_file_slot "$STATE_DIR" "$marker"; then
    if [[ ! -e "$marker" ]]; then
      usable=true
    elif [[ -f "$marker" ]] && size=$(wc -c < "$marker" 2>/dev/null); then
      usable=true
      # Only the bytes the writer emits, one digit 0..CAP and a newline, are
      # trusted; anything else resets the count. Command substitution drops
      # NULs and strips trailing newlines, so the size must be exactly 2 and
      # the read carries a trailing x.
      size=${size//[!0-9]/}
      if [[ "$size" == 2 ]] && line=$(head -c 2 "$marker" 2>/dev/null && printf x) \
        && [[ "$line" == [0-9]$'\n'x ]] && (( ${line:0:1} <= MYCELIUM_LIVING_REPEAT_CAP )); then
        count=${line:0:1}
      fi
    fi
  fi
  if [[ "${MYCELIUM_STOP_NO_CONTINUATION:-}" == 1 ]]; then
    mycelium_living_repeat_release "$(( count > 0 ? count : 1 ))" "$paths"
    return 0
  fi
  if [[ "$usable" == true ]]; then
    if (( count >= MYCELIUM_LIVING_REPEAT_CAP )); then
      mycelium_living_repeat_release "$count" "$paths"
      return 0
    fi
    if temp=$(mktemp "$STATE_DIR/.living-block-repeat.XXXXXX" 2>/dev/null) \
      && printf '%s\n' "$((count + 1))" > "$temp" 2>/dev/null \
      && mv -f "$temp" "$marker" 2>/dev/null; then
      return 1
    fi
    [[ -z "$temp" ]] || rm -f "$temp" 2>/dev/null || true
  fi
  # The count cannot be kept: keep blocking, but let the host's own retry
  # through, so this can never loop forever.
  if [[ "$(mycelium_json_get 'stop_hook_active' INPUT 2>/dev/null || true)" == True ]]; then
    mycelium_living_repeat_release "$(( count > 0 ? count : 1 ))" "$paths"
    return 0
  fi
  return 1
}
# mycelium_note_living_skip: keep the skip for the next SessionStart, which
# shows it until delivered (mycelium-health.sh). One pending note in the
# shared state directory's living-update-skipped.json: this skip, and how
# many earlier undelivered ones it replaced (living_skip_notice.py note).
# Written under the lifecycle lock. Only a real, unlinked shared directory
# this user owns and a regular file (or none) there. Session ids outside
# [A-Za-z0-9._-]{1,128} are left out. Never fails.
mycelium_note_living_skip() {
  local shared="${MYCELIUM_SHARED_STATE_DIR:-}" file="" sid="${HOST_SESSION_ID:-}"
  shared="${shared%/}"
  [[ -n "$shared" && -d "$shared" && ! -L "$shared" && -O "$shared" ]] || return 0
  file="$shared/living-update-skipped.json"
  if [[ -e "$file" || -L "$file" ]]; then
    [[ -f "$file" && ! -L "$file" && -O "$file" ]] || return 0
  fi
  if [[ ! "$sid" =~ ^[A-Za-z0-9._-]{1,128}$ || "$sid" == "." || "$sid" == ".." ]]; then
    sid=""
  fi
  python3 -I "$HERE/../scripts/living_skip_notice.py" note --note-file "$file" \
    --line "$REPEAT_SUMMARY" --session "$sid" >/dev/null 2>&1 || true
}

# Explain a handoff the agent wrote this transaction but that the finalizer
# would reject, once per transaction, instead of replacing it silently. The
# marker holds the transaction's session ID, so a retry that still fails falls
# back and a later transaction is not suppressed by a stale marker. Accepted
# Stop and SessionStart's replacement of a transaction remove it. Fails open:
# returns 1 (caller publishes the fallback) unless the validator gave a definite
# diagnosis and the marker was recorded; returns 0 only after emitting a block.
mycelium_block_once_for_incomplete_handoff() {
  local handoff="$1"
  local transaction="$2"
  local marker="$STATE_DIR/handoff-check-blocked.tmp"
  local diagnosis=""
  local status=0
  local marker_tmp=""
  local headings='`## What was worked on`, `## Key decisions made`, `## Blockers & surprises`, `## Current state`, `## Next steps`'

  [[ -n "$transaction" && -f "$FINALIZE_HANDOFF_SCRIPT" ]] || return 1
  # The host has no continuation left (the Antigravity adapter's last allowed
  # Stop): a block would never reach the agent, so publish the fallback now.
  if [[ "${MYCELIUM_STOP_NO_CONTINUATION:-}" == 1 ]]; then
    return 1
  fi
  if [[ -L "$marker" || ( -e "$marker" && ! -f "$marker" ) ]]; then
    return 1
  fi
  # "carried": a session adopted from another checkout already had its one
  # explanation there (see mycelium__take_moved_from).
  if [[ -f "$marker" ]]; then
    case "$(head -n 1 "$marker" 2>/dev/null || true)" in
      "$transaction" | carried) return 1 ;;
    esac
  fi
  diagnosis=$(python3 "$FINALIZE_HANDOFF_SCRIPT" \
    --handoff "$handoff" --diagnose 2>/dev/null) || status=$?
  if [[ "$status" -ne 3 || -z "$diagnosis" || "$diagnosis" == *$'\n'* ]]; then
    return 1
  fi
  marker_tmp=$(mktemp "$STATE_DIR/.handoff-check-blocked.tmp.XXXXXX" 2>/dev/null) || return 1
  if ! printf '%s\n' "$transaction" > "$marker_tmp" \
    || ! mv -f "$marker_tmp" "$marker"; then
    rm -f "$marker_tmp"
    return 1
  fi
  mycelium_emit_stop_block \
    "STOP BLOCKED — the session handoff ${handoff} would be replaced by a generic fallback: ${diagnosis}. Rewrite it with exactly these headings, once each, in this order: ${headings}. Give each section at least one line of prose or a bullet besides its subheadings (\`- None.\` when there is nothing to report). The \`### Locked decisions\` subsection (under \`## Key decisions made\`) and the \`### Dead ends — do not redo\` subsection (under \`## Blockers & surprises\`) are optional; Stop accepts a handoff without them. \`## Current state\` describes the project, not Stop status; Stop-status lines are removed before the check. Then end your turn again. This is asked once: if a second Stop still finds the handoff incomplete, it publishes the generic fallback." \
    || return 1
  return 0
}

# Copy the handoff once into a private snapshot that Stop judges and publishes.
# Sets _HANDOFF_SNAPSHOT_STATE to regular, absent (also when the copy fails)
# or other (a non-file, left for publication to reject as before).
_HANDOFF_SNAPSHOT=""
_HANDOFF_FALLBACK=""
_HANDOFF_SNAPSHOT_STATE=absent
mycelium_snapshot_handoff() {
  local handoff="$1"
  _HANDOFF_SNAPSHOT="$STATE_DIR/.last-session.snapshot"
  _HANDOFF_FALLBACK="$STATE_DIR/.last-session.fallback"
  _HANDOFF_SNAPSHOT_STATE=absent
  rm -f "$_HANDOFF_SNAPSHOT" "$_HANDOFF_FALLBACK" 2>/dev/null || true
  if [[ -L "$handoff" ]]; then
    # The fallback used to be moved over a link; publication now writes the
    # destination, which must not be a link.
    rm -f "$handoff" 2>/dev/null || true
  elif [[ -f "$handoff" ]]; then
    if cp -p "$handoff" "$_HANDOFF_SNAPSHOT" 2>/dev/null; then
      _HANDOFF_SNAPSHOT_STATE=regular
    fi
  elif [[ -e "$handoff" ]]; then
    _HANDOFF_SNAPSHOT_STATE=other
  fi
  return 0
}

# Resolve this hook's mycelium-core dir once, in absolute form. Used to locate
# the upsert script and the log-scribe template. BASH_SOURCE may be unset in
# weird invocations (e.g. `sh -c "$(...)"`), so fall back to $0; if even that
# fails, leave SCRIPT_DIR empty and downstream existence checks will skip.
HOOK_SOURCE="${BASH_SOURCE[0]:-$0}"
SCRIPT_DIR=$(cd "$(dirname "$(dirname "$HOOK_SOURCE")")" 2>/dev/null && pwd || echo "")
UPSERT_SCRIPT="${MYCELIUM_REGISTRY_UPSERT_HELPER:-$SCRIPT_DIR/scripts/upsert_registry_row.py}"
FINALIZE_LOG_SCRIPT="${MYCELIUM_LOG_FINALIZER_HELPER:-$SCRIPT_DIR/scripts/finalize_session_log.py}"
FINALIZE_HANDOFF_SCRIPT="${MYCELIUM_HANDOFF_FINALIZER_HELPER:-$SCRIPT_DIR/scripts/finalize_handoff.py}"

# --- Session log finalization ---
if [[ "$ACTIVE_MARKER_VALID" == true ]]; then
  OUR_TS=$(cat "$STATE_DIR/session-start-ts.tmp" 2>/dev/null || echo "")

  # Backward compatibility for an active session created before owner IDs were
  # introduced. New sessions use the per-host identity gate above.
  if [[ "$SESSION_OWNERSHIP" == "legacy" \
    && "$OWNER_TS" =~ ^[0-9]{1,18}$ \
    && "$OUR_TS" =~ ^[0-9]{1,18}$ \
    && "$OWNER_TS" != "$OUR_TS" ]]; then
      # Subagent: skip all finalization and .living/ checks
      # File activity is tracked in the shared activity file for the primary session
      exit 0
  fi

  if [[ "$ACTIVE_MARKER_VALID" == true && -f "$LOG_PATH" ]]; then
    # Resolve session start timestamp. Prefer the frontmatter `started:` field
    # (set when the SessionStart hook created this log) over
    # session-start-ts.tmp, which can be stale across crashed sessions and
    # produce nonsense durations like 14794 minutes for a 55-second session.
    # The end clock and duration are sampled once right before finalization
    # commits so `ended:`, `duration_minutes:`, footer, and registry agree.
    LOG_REPO="$REPO_ROOT"
    START_FILE="$STATE_DIR/session-start-ts.tmp"
    DURATION_MIN=0
    START_TS=""

    # Strictly parse YYYY-MM-DDTHH:MM:SS±HHMM into a positive Unix epoch without
    # spawning Python. BSD `date -j -f` normalizes impossible calendar dates
    # (e.g. 2026-02-31 -> 2026-03-03) and accepts out-of-range offsets (+2500),
    # so validate the offset with regex and require the UTC local-part to
    # round-trip back to the exact input string (matching mycelium-health.sh).
    _mycelium_parse_strict_iso_epoch() {
      local stamp="$1"
      [[ "$stamp" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-]([01][0-9]|2[0-3])[0-5][0-9]$ ]] || return 1
      local local_part="${stamp:0:19}"
      local sign="${stamp:19:1}"
      local off_h="${stamp:20:2}"
      local off_m="${stamp:22:2}"
      local utc_local_ts="" roundtrip=""
      if utc_local_ts=$(date -u -j -f "%Y-%m-%dT%H:%M:%S" "$local_part" +%s 2>/dev/null); then
        roundtrip=$(date -u -r "$utc_local_ts" +%Y-%m-%dT%H:%M:%S 2>/dev/null) || roundtrip=""
      elif utc_local_ts=$(date -u -d "${local_part}Z" +%s 2>/dev/null); then
        roundtrip=$(date -u -d "@$utc_local_ts" +%Y-%m-%dT%H:%M:%S 2>/dev/null) || roundtrip=""
      else
        return 1
      fi
      [[ "$roundtrip" == "$local_part" ]] || return 1
      local off_sec=$(( (10#$off_h * 60 + 10#$off_m) * 60 ))
      local epoch=""
      if [[ "$sign" == "+" ]]; then
        epoch=$(( utc_local_ts - off_sec ))
      else
        epoch=$(( utc_local_ts + off_sec ))
      fi
      (( epoch > 0 )) || return 1
      printf '%s\n' "$epoch"
    }

    FM_STARTED=$({ grep -m1 '^started:' "$LOG_PATH" 2>/dev/null || true; } | sed 's/^started:[[:space:]]*//; s/[[:space:]]*$//')
    if [ -n "$FM_STARTED" ]; then
      # Frontmatter format is e.g. 2026-04-26T06:43:53-0400.
      START_TS=$(_mycelium_parse_strict_iso_epoch "$FM_STARTED" || echo "")
    fi
    if [ -z "$START_TS" ] && [ -f "$START_FILE" ]; then
      START_TS=$(cat "$START_FILE" 2>/dev/null || echo "")
    fi

    # Build one unique, session-local file set. SessionStart snapshots the
    # pre-existing dirty state, so an uncommitted repository does not make
    # every old path look like work from this session.
    ACTIVITY_FILE_CHECK="$STATE_DIR/mycelium-session-activity.tmp"
    SESSION_BASELINE_FILE="$STATE_DIR/session-file-baseline.json"
    SESSION_CHANGES_SCRIPT="${MYCELIUM_SESSION_CHANGES_HELPER:-$SCRIPT_DIR/scripts/session_file_changes.py}"
    ACTIVE_LOG_REL=""
    case "$LOG_PATH" in
      "$LOG_REPO"/*) ACTIVE_LOG_REL="${LOG_PATH#"$LOG_REPO"/}" ;;
    esac
    if [ -f "$SESSION_CHANGES_SCRIPT" ]; then
      _CHANGE_ARGS=(collect --classes --repo-root "$LOG_REPO" --baseline "$SESSION_BASELINE_FILE" --activity-file "$ACTIVITY_FILE_CHECK")
      # The session's subproject scope, if it still has one; a log kept in
      # another checkout is compared there over the whole repository.
      if [[ "$LOG_REPO" == "$REPO_ROOT" \
        && "${MYCELIUM_SESSION_SCOPED:-false}" == true \
        && "$STATE_DIR" != "${MYCELIUM_SHARED_STATE_DIR:-}" ]]; then
        _CHANGE_ARGS+=(--scope-file "$STATE_DIR/session-scope.txt")
      fi
      if [ -n "$START_TS" ] && [ "$START_TS" -gt 0 ] 2>/dev/null; then
        _CHANGE_ARGS+=(--start-ts "$START_TS")
      fi
      if [ -n "$ACTIVE_LOG_REL" ]; then
        _CHANGE_ARGS+=(--exclude "$ACTIVE_LOG_REL")
      fi
      _CHANGE_ARGS+=(--exclude ".living/log/LOG_REGISTRY.md")
      _CHANGE_ARGS+=(--exclude-prefix ".living/log/")
      # SessionStart regenerates this shared derived index. A second root's
      # startup must not make an otherwise idle transaction look like user work.
      _CHANGE_ARGS+=(--exclude ".living/INDEX.md")
      # Only a comparison that ran to completion against a readable baseline
      # can prove "nothing changed" (SESSION_CHANGES_KNOWN); a missing
      # baseline is unknown, and the mtime guess then still names files for
      # the message. A failed comparison (COLLECT_FAILED) keeps the paths it
      # could still see, such as commits, but is never read as an idle turn:
      # Stop then blocks strictly and keeps the transaction.
      _COLLECT_STATUS=0
      _CLASSIFIED_CHANGES=$(python3 "$SESSION_CHANGES_SCRIPT" "${_CHANGE_ARGS[@]}" \
        --require-baseline 2>/dev/null) || _COLLECT_STATUS=$?
      if [ "$_COLLECT_STATUS" -eq 0 ]; then
        SESSION_CHANGES_KNOWN=1
      elif [ "$_COLLECT_STATUS" -eq 3 ]; then
        _CLASSIFIED_CHANGES=$(python3 "$SESSION_CHANGES_SCRIPT" "${_CHANGE_ARGS[@]}" 2>/dev/null) \
          || COLLECT_FAILED=1
      else
        COLLECT_FAILED=1
      fi
      # The helper has already said what each path is. Project work owes a
      # reflection; notes are the reflection, never the work that owes one,
      # and neither require one nor appear among the files a block names.
      # The session's file list (registry row, handoff, file count) is its
      # work and the notes that count for it; another project's notes
      # ("other-notes") are no part of this session.
      PROJECT_CHANGED_FILES=$(mycelium_changes_of work <<<"$_CLASSIFIED_CHANGES")
      SESSION_CHANGED_FILES=$(mycelium_changes_of work notes <<<"$_CLASSIFIED_CHANGES" \
        | LC_ALL=C sort -u)
      if [ "$COLLECT_FAILED" -eq 1 ] \
        || [ -n "$(mycelium_changes_of baseline <<<"$_CLASSIFIED_CHANGES")" ]; then
        BASELINE_STALE=1
      fi
    else
      # Compatibility fallback for an incomplete/older installation.
      SESSION_CHANGED_FILES=$(
        {
          if [ -n "$START_TS" ] && [ "$START_TS" -gt 0 ] 2>/dev/null; then
            git -C "$LOG_REPO" log --since="@${START_TS}" --name-only --pretty=format: 2>/dev/null || true
          fi
          if [ -f "$ACTIVITY_FILE_CHECK" ]; then
            while IFS= read -r activity_path; do
              [ -z "$activity_path" ] && continue
              case "$activity_path" in
                ("$LOG_REPO"/*) printf '%s\n' "${activity_path#"$LOG_REPO"/}" ;;
                (*) printf '%s\n' "$activity_path" ;;
              esac
            done < "$ACTIVITY_FILE_CHECK"
          fi
        } | sed '/^[[:space:]]*$/d' | sort -u
      )
      # Without the classifier nothing can be called notes: every path then
      # counts as project work.
      if _CLASSIFIED_CHANGES=$(printf '%s\n' "$SESSION_CHANGED_FILES" \
        | mycelium_classify_paths 2>/dev/null); then
        PROJECT_CHANGED_FILES=$(mycelium_changes_of project <<<"$_CLASSIFIED_CHANGES")
      else
        PROJECT_CHANGED_FILES=$SESSION_CHANGED_FILES
      fi
    fi
    FILES_CHANGED=0
    if [ -n "$SESSION_CHANGED_FILES" ]; then
      FILES_CHANGED=$(printf '%s\n' "$SESSION_CHANGED_FILES" | LC_ALL=C grep -c . || true)
      FILES_CHANGED=${FILES_CHANGED:-0}
    fi
    PROJECT_FILES_CHANGED=0
    if [ -n "$PROJECT_CHANGED_FILES" ]; then
      PROJECT_FILES_CHANGED=$(printf '%s\n' "$PROJECT_CHANGED_FILES" | LC_ALL=C grep -c . || true)
      PROJECT_FILES_CHANGED=${PROJECT_FILES_CHANGED:-0}
    fi

    # Explicit Edit/Write activity is an independent work signal. The helper's
    # file set already includes committed and Bash-mutated paths.
    ACTIVITY_COUNT=0
    if [ -f "$ACTIVITY_FILE_CHECK" ]; then
      ACTIVITY_COUNT=$(LC_ALL=C sort -u "$ACTIVITY_FILE_CHECK" | LC_ALL=C grep -c . 2>/dev/null || true)
      ACTIVITY_COUNT=${ACTIVITY_COUNT:-0}
    fi
    REMINDER_COUNT=0
    if [ -f "$STATE_DIR/mycelium-reminded.tmp" ]; then
      REMINDER_COUNT=1
    fi

    # Decide whether Stop is accepted before mutating any final state. File
    # changes discovered from Git are an enforcement signal even when a Bash
    # command bypassed the editor/activity hook. Lineage-only inline work keeps
    # its log and session ID but does not require a scientific reflection.
    ENFORCEMENT_REQUIRED=0
    if [ "$ACTIVITY_COUNT" -gt 0 ] \
      || [ "$REMINDER_COUNT" -gt 0 ] \
      || [ "$PROJECT_FILES_CHANGED" -gt 0 ] \
      || [ "$COLLECT_FAILED" -eq 1 ]; then
      ENFORCEMENT_REQUIRED=1
    fi
    TURN_HAD_WORK=$ENFORCEMENT_REQUIRED
    if [ "$ENFORCEMENT_REQUIRED" -eq 1 ]; then
      WORK_TS=$(head -1 "$STATE_DIR/mycelium-reminded.tmp" 2>/dev/null || echo "$START_TS")
      [[ "$WORK_TS" =~ ^[0-9]+$ ]] || WORK_TS=0
      LIVING_BASELINE_FILE="$STATE_DIR/living-reminder-baseline.json"
      if [[ ! -f "$LIVING_BASELINE_FILE" ]]; then
        LIVING_BASELINE_FILE="$SESSION_BASELINE_FILE"
      fi
      if mycelium_living_changed \
        "$REPO_ROOT" "$LIVING_BASELINE_FILE" "$SESSION_CHANGES_SCRIPT" "$WORK_TS"; then
        mycelium_clear_living_repeat
      elif ! { mycelium_zero_change_waivable \
          && mycelium_zero_change_already_asked "$WORK_TS"; }; then
        if mycelium_zero_change_waivable && mycelium_mark_zero_change_asked "$WORK_TS"; then
          mycelium_block_for_zero_change
          exit 0
        fi
        FILE_NAMES=$(printf '%s\n' "$PROJECT_CHANGED_FILES" | mycelium_first_names 15 \
          | LC_ALL=C tr '\n' ',' | LC_ALL=C sed 's/,$//; s/,/, /g')
        # A stuck loop is released at its cap: this Stop then finalizes and
        # accepts below, recording the skip.
        if ! mycelium_living_repeat_released "$PROJECT_CHANGED_FILES"; then
          REASON="STOP BLOCKED — ${PROJECT_FILES_CHANGED} files changed (${FILE_NAMES}) but .living/ not updated. $(mycelium_living_howto)"
          if [ "$PROJECT_FILES_CHANGED" -eq 0 ]; then
            REASON="STOP BLOCKED — work ran this turn but .living/ not updated. $(mycelium_living_howto)"
          fi
          if [ "$COLLECT_FAILED" -eq 1 ]; then
            if [ "$PROJECT_FILES_CHANGED" -eq 0 ]; then
              REASON="STOP BLOCKED — Mycelium could not compare the repository with its state at session start (a git command failed), so this turn's changes are unknown, and .living/ was not updated. $(mycelium_living_howto)"
            else
              REASON="${REASON} The comparison with the session-start state failed part-way (a git command failed), so other files may have changed too."
            fi
          fi
          # A failed comparison's reason already explains its zero; keep it.
          _REASON_FILE_COUNT=$PROJECT_FILES_CHANGED
          [ "$COLLECT_FAILED" -eq 0 ] || _REASON_FILE_COUNT=unknown
          REASON="${REASON}$(mycelium_living_repeat_hint)"
          REASON=$(mycelium_with_unrecorded "$REASON" "$_REASON_FILE_COUNT")
          REASON=$(mycelium_with_lineage_gap "$REASON")
          ESCAPED_REASON=$(mycelium_json_dumps_stdin "$REASON" 2>/dev/null)
          mycelium__fast_write "{\"decision\": \"block\", \"reason\": $ESCAPED_REASON}"$'\n' || true
          exit 0
        fi
      fi
    fi

    # Last look before this transaction is discarded or finalized.
    if mycelium_block_for_late_unrecorded; then
      exit 0
    fi
    # Skip finalization only if NO evidence of work exists in any signal.
    # Lineage-only inline analyses still reserve their session ID and manifest.
    # A failed comparison is never evidence of an idle turn.
    if [ "$ACTIVITY_COUNT" -eq 0 ] \
      && [ "$REMINDER_COUNT" -eq 0 ] \
      && [ "$FILES_CHANGED" -eq 0 ] \
      && [ "$COLLECT_FAILED" -eq 0 ] \
      && [ "$LINEAGE_EVENT_COUNT" -eq 0 ]; then
      # Nothing here is this session's, but the tree may still have moved on
      # (BASELINE_STALE): take the next turn's baseline before any state goes.
      if ! mycelium_prepare_carried_baseline; then
        mycelium_block_for_carried_baseline
        exit 0
      fi
      rm -f "$LOG_PATH"
      rm -f "$ACTIVE_LOG_FILE"
      rm -f "$ACTIVE_OWNER_FILE"
      rm -f "$STATE_DIR/session-start-ts.tmp"
      mycelium_carry_baseline_forward
      rm -f "$STATE_DIR/living-reminder-baseline.json"
      # No registry row, no finalization — clean exit (noise session)
    else
      # Prepare the finalization transaction, but do not stamp the log as
      # accepted until every required registry/context write has succeeded.
      # SessionStart treats a nonempty `ended:` field as definitive cleanup
      # evidence, so writing it before a failed registry upsert loses retry
      # ownership on resume/compact.
      LOG_DIR=$(dirname "$LOG_PATH")

      # Append to LOG_REGISTRY.md
      PROJECT_SLUG=$({ grep '^project:' "$LOG_PATH" || echo "project: unknown"; } | sed 's/^project: *//')
      SESSION_ID=$({ grep '^session_id:' "$LOG_PATH" || echo "session_id: unknown"; } | sed 's/^session_id: *//')
      BRANCH=$({ grep '^branch:' "$LOG_PATH" || echo "branch: unknown"; } \
        | sed 's/^branch: *//' \
        | python3 -c '
import json
import sys

raw = sys.stdin.read().strip()
try:
    value = json.loads(raw)
except (TypeError, ValueError):
    value = raw
print(value if isinstance(value, str) and "\n" not in value else "unknown")
')
      if [[ ! "$SESSION_ID" =~ ^[A-Za-z0-9._-]+$ ]]; then
        mycelium_emit_stop_block \
          "STOP BLOCKED — session registry finalization failed because the session ID is invalid. Active state was preserved for repair and retry."
        exit 0
      fi
      # Judge the handoff before any registry write: a blocked attempt must
      # leave the row untouched, or it reads as complete and --preserve-authored
      # later keeps this attempt's generated summary as if the agent wrote it.
      _SESSION_FILE="$STATE_DIR/last-session.md"
      _SESSION_COMPLETE=true
      _SESSION_FRESH=false
      _SESSION_MTIME=0
      if [ -f "$_SESSION_FILE" ] && [ ! -L "$_SESSION_FILE" ]; then
        _SESSION_MTIME=$(mycelium_file_mtime "$_SESSION_FILE" 2>/dev/null || echo "0")
        # Ask the finalizer to validate the exact body it would publish after
        # removing obsolete lifecycle prose. A pre-cleanup check can accept a
        # section whose only content is then deleted during finalization.
        if [ -f "$FINALIZE_HANDOFF_SCRIPT" ] \
          && python3 "$FINALIZE_HANDOFF_SCRIPT" \
            --handoff "$_SESSION_FILE" \
            --check-complete \
            >/dev/null 2>/dev/null; then
          _SESSION_COMPLETE=true
        else
          _SESSION_COMPLETE=false
        fi
        if [[ "$START_TS" =~ ^[0-9]+$ \
          && "$_SESSION_MTIME" =~ ^[0-9]+$ \
          && "$_SESSION_MTIME" -ge "$START_TS" ]]; then
          _SESSION_FRESH=true
        fi
      else
        _SESSION_COMPLETE=false
      fi

      # A handoff the agent wrote this transaction but that fails the check
      # gets one specific explanation before the fallback replaces it.
      # Once a previous attempt ended the log (handoff-finalization-pending),
      # the registry row is complete: fall back rather than block.
      if [[ "$_SESSION_COMPLETE" != true && "$_SESSION_FRESH" == true \
        && ! -e "$STATE_DIR/handoff-finalization-pending.tmp" ]] \
        && mycelium_block_once_for_incomplete_handoff \
          "$_SESSION_FILE" "$SESSION_ID"; then
        exit 0
      fi

      # Summary from the first 3 paths in the same unique session file set.
      SUMMARY=""
      if [ -n "$SESSION_CHANGED_FILES" ]; then
        SUMMARY=$(printf '%s\n' "$SESSION_CHANGED_FILES" | mycelium_first_names 3 \
          | LC_ALL=C tr '\n' ',' | LC_ALL=C sed 's/,$//; s/,/, /g')
        if [ "$FILES_CHANGED" -gt 3 ]; then
          SUMMARY="${SUMMARY} (+$((FILES_CHANGED - 3)) more)"
        fi
      fi
      # Prefer commit subjects when the agent has not already authored a row.
      # Compute the best machine fallback before the single preserving upsert;
      # otherwise a preliminary filename row looks "authored" to a second
      # upsert and accidentally defeats this deterministic summary.
      if [ -n "$START_TS" ] && [ "$START_TS" -gt 0 ] 2>/dev/null; then
        DETERMINISTIC_SUMMARY=$(
          { git -C "$LOG_REPO" log --since="@${START_TS}" --pretty=format:'%s' 2>/dev/null || true; } \
            | head -3 | tr '\n' ';' | sed 's/;$//; s/;/; /g'
        )
        if [ ${#DETERMINISTIC_SUMMARY} -gt 200 ]; then
          DETERMINISTIC_SUMMARY="${DETERMINISTIC_SUMMARY:0:197}..."
        fi
        if [ -n "$DETERMINISTIC_SUMMARY" ]; then
          SUMMARY="$DETERMINISTIC_SUMMARY"
        fi
      fi
      PROJECT_SLUG=$(printf '%s' "$PROJECT_SLUG" | mycelium_registry_cell)
      BRANCH=$(printf '%s' "$BRANCH" | mycelium_registry_cell)
      SUMMARY=$(printf '%s' "$SUMMARY" | mycelium_registry_cell)
      LOG_BASENAME=$(basename "$LOG_PATH")
      # Sample the finalization clock ONCE so LOG_REGISTRY, fallback handoff,
      # frontmatter `ended:`, `duration_minutes:`, footer time, and `--accepted-at`
      # all derive from the exact same instant (no minute-boundary drift).
      # If a prior attempt already pinned a valid timestamp in
      # handoff-finalization-pending.tmp, reuse that exact instant on retry.
      HANDOFF_PENDING_FILE="$STATE_DIR/handoff-finalization-pending.tmp"
      if [[ ( -e "$HANDOFF_PENDING_FILE" || -L "$HANDOFF_PENDING_FILE" ) \
        && ( ! -f "$HANDOFF_PENDING_FILE" || -L "$HANDOFF_PENDING_FILE" ) ]]; then
        mycelium_emit_stop_block \
          "STOP BLOCKED — handoff retry state is unsafe. Active state was preserved for repair."
        exit 0
      fi
      NOW_TS=""
      NOW_ENDED=""
      NOW_TIME_SHORT=""
      NOW_DATE=""
      _PINNED_VALID=false
      if [ -f "$HANDOFF_PENDING_FILE" ] && [ ! -L "$HANDOFF_PENDING_FILE" ]; then
        _PINNED_LINES=$(awk 'END { print NR }' "$HANDOFF_PENDING_FILE" 2>/dev/null || true)
        if [ "$_PINNED_LINES" = 2 ]; then
          _PINNED_ENDED=$(sed -n '1p' "$HANDOFF_PENDING_FILE" 2>/dev/null || true)
          _PINNED_SHORT=$(sed -n '2p' "$HANDOFF_PENDING_FILE" 2>/dev/null || true)
          if [[ "$_PINNED_ENDED" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-]([01][0-9]|2[0-3])[0-5][0-9]$ \
            && "$_PINNED_SHORT" =~ ^[0-9]{2}:[0-9]{2}$ \
            && "$_PINNED_SHORT" == "${_PINNED_ENDED:11:5}" ]]; then
            _PINNED_TS=$(_mycelium_parse_strict_iso_epoch "$_PINNED_ENDED" || echo "")
            if [ -n "$_PINNED_TS" ] && [ "$_PINNED_TS" -gt 0 ] 2>/dev/null; then
              NOW_TS="$_PINNED_TS"
              NOW_ENDED="$_PINNED_ENDED"
              NOW_TIME_SHORT="$_PINNED_SHORT"
              NOW_DATE="${_PINNED_ENDED%%T*}"
              _PINNED_VALID=true
            fi
          fi
        fi
      fi
      if [[ "$_PINNED_VALID" != true ]]; then
        _NOW_CLOCK=$(date '+%s %Y-%m-%dT%H:%M:%S%z %H:%M %Y-%m-%d')
        IFS=' ' read -r NOW_TS NOW_ENDED NOW_TIME_SHORT NOW_DATE <<< "$_NOW_CLOCK"
      fi
      DURATION_MIN=0
      if [ -n "$START_TS" ] && [ "$START_TS" -gt 0 ] 2>/dev/null \
        && [ -n "$NOW_TS" ] && [ "$NOW_TS" -gt 0 ] 2>/dev/null; then
        DURATION_MIN=$(( (NOW_TS - START_TS) / 60 ))
        [ "$DURATION_MIN" -lt 0 ] && DURATION_MIN=0
      fi
      # Atomic upsert via the script resolved at the top of this hook ($UPSERT_SCRIPT).
      NEW_ROW="| ${NOW_DATE} | ${SESSION_ID} | ${PROJECT_SLUG} | ${BRANCH} | ${DURATION_MIN}m | ${FILES_CHANGED} | ${SUMMARY} | | complete | | [log](${LOG_BASENAME}) |"
      REGISTRY_OK=false
      if [ -f "$LOG_DIR/LOG_REGISTRY.md" ]; then
        if [ -f "$UPSERT_SCRIPT" ]; then
          # If the script rejects (e.g. wrong pipe count), the error stays in
          # .upsert_registry_row.err for operator debugging. Do NOT echo the
          # row on rejection — that would defeat the validation the script
          # exists to perform.
          # --log-link folds a row the agent keyed by a guessed session ID
          # but linked to this session's log, so one session keeps one row.
          python3 "$UPSERT_SCRIPT" --preserve-authored --log-link "$LOG_BASENAME" \
            "$LOG_DIR/LOG_REGISTRY.md" "$SESSION_ID" "$NEW_ROW" \
            >/dev/null 2>"$LOG_DIR/.upsert_registry_row.err" \
            && { rm -f "$LOG_DIR/.upsert_registry_row.err"; REGISTRY_OK=true; }
        fi
      fi
      if [[ "$REGISTRY_OK" != true ]]; then
        mycelium_emit_stop_block \
          "STOP BLOCKED — session registry finalization failed. The active log and session baselines were preserved; inspect .living/log/.upsert_registry_row.err or the helper installation, then retry Stop."
        exit 0
      fi

      # Read the handoff once, after the registry wait, then judge and publish
      # exactly those bytes. The early check above ran before that wait, so a
      # handoff written meanwhile is judged here. Nothing after this point
      # blocks on the handoff: the registry row is already complete. A write
      # racing Stop itself is undefined, as it always was.
      mycelium_snapshot_handoff "$_SESSION_FILE"
      _HANDOFF_SOURCE="$_HANDOFF_SNAPSHOT"
      _SESSION_COMPLETE=false
      _SESSION_FRESH=false
      if [[ "$_HANDOFF_SNAPSHOT_STATE" == regular ]]; then
        if [ -f "$FINALIZE_HANDOFF_SCRIPT" ] \
          && python3 "$FINALIZE_HANDOFF_SCRIPT" \
            --handoff "$_HANDOFF_SNAPSHOT" \
            --check-complete \
            >/dev/null 2>/dev/null; then
          _SESSION_COMPLETE=true
        fi
        _SESSION_MTIME=$(mycelium_file_mtime "$_HANDOFF_SNAPSHOT" 2>/dev/null || echo "0")
        if [[ "$START_TS" =~ ^[0-9]+$ \
          && "$_SESSION_MTIME" =~ ^[0-9]+$ \
          && "$_SESSION_MTIME" -ge "$START_TS" ]]; then
          _SESSION_FRESH=true
        fi
      fi

      # Preserve a complete handoff authored during this session. If it is
      # absent, stale, or partial, publish a complete deterministic fallback
      # atomically instead of replacing a rich handoff with two headings.
      if [[ "$_SESSION_COMPLETE" != true || "$_SESSION_FRESH" != true ]]; then
        _WORK_LINES=""
        # Try recent commit messages first
        if [ -n "${START_TS:-}" ]; then
          _WORK_LINES=$(
            { git -C "$REPO_ROOT" log --since="@${START_TS}" --pretty=format:"- %s" 2>/dev/null || true; } \
              | head -10
          )
        fi
        # Fall back to the de-duplicated modified file list.
        if [ -z "$_WORK_LINES" ] && [ -n "$SESSION_CHANGED_FILES" ]; then
          _WORK_LINES=$(printf '%s\n' "$SESSION_CHANGED_FILES" | mycelium_first_names 10 | while IFS= read -r _f; do printf '%s\n' "- Modified \`$_f\`"; done)
        fi
        if [ -z "$_WORK_LINES" ] && [ "$LINEAGE_EVENT_COUNT" -gt 0 ]; then
          _WORK_LINES="- Captured data-lineage provenance"
        fi
        # Last resort: generic summary
        if [ -z "$_WORK_LINES" ]; then
          _WORK_LINES="- Session: ${FILES_CHANGED} files changed over ${DURATION_MIN}m"
        fi
        _UNCOMMITTED_COUNT=$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
        _BRANCH_NOTE="Branch: \`${BRANCH}\`"
        [ "$_UNCOMMITTED_COUNT" -gt 0 ] && _BRANCH_NOTE="${_BRANCH_NOTE}, ${_UNCOMMITTED_COUNT} uncommitted changes"
        _SESSION_TMP=$(mktemp "$STATE_DIR/.last-session.tmp.XXXXXX") || {
          mycelium_emit_stop_block \
            "STOP BLOCKED — session handoff finalization failed. Active state was preserved for retry."
          exit 0
        }
        if ! cat > "$_SESSION_TMP" << LAST_SESSION_EOF
SESSION RESUME — Last session (${NOW_DATE} ${NOW_TIME_SHORT}):

## What was worked on
- Completed the session work recorded in the finalized session log.
${_WORK_LINES}

## Key decisions made
- See \`.living/decisions.md\` for decisions recorded during this session.

## Blockers & surprises
- See the finalized session log and \`.living/learnings.md\` for recorded issues.

## Current state
- ${_BRANCH_NOTE}

## Next steps
- Review the finalized session log and continue from the current branch state.
LAST_SESSION_EOF
        then
          rm -f "$_SESSION_TMP"
          mycelium_emit_stop_block \
            "STOP BLOCKED — session handoff finalization failed. Active state was preserved for retry."
          exit 0
        fi
        if ! mv -f "$_SESSION_TMP" "$_HANDOFF_FALLBACK"; then
          rm -f "$_SESSION_TMP"
          mycelium_emit_stop_block \
            "STOP BLOCKED — session handoff finalization failed. Active state was preserved for retry."
          exit 0
        fi
        _HANDOFF_SOURCE="$_HANDOFF_FALLBACK"
      fi

      if [ ! -f "$FINALIZE_HANDOFF_SCRIPT" ]; then
        mycelium_emit_stop_block \
          "STOP BLOCKED — session handoff finalization failed. Active state was preserved for retry."
        exit 0
      fi

      # All other transaction participants have accepted the session. Publish
      # the completed frontmatter and matching footer with one atomic replace,
      # so SessionStart can never observe an ended log without its footer.
      # A retry sentinel distinguishes a fully accepted ended log from the
      # narrow state where the log committed but handoff publication did not.
      # It also pins the timestamp so a retry cannot make frontmatter/footer
      # disagree about when Stop was accepted.
      ENDED="$NOW_ENDED"
      END_TIME_SHORT="$NOW_TIME_SHORT"
      if [[ "$_PINNED_VALID" != true ]]; then
        _HANDOFF_PENDING_TMP=$(mktemp "$STATE_DIR/.handoff-finalization-pending.tmp.XXXXXX") || {
          mycelium_emit_stop_block \
            "STOP BLOCKED — session handoff finalization could not reserve retry state. Active state was preserved."
          exit 0
        }
        if ! printf '%s\n%s\n' "$ENDED" "$END_TIME_SHORT" > "$_HANDOFF_PENDING_TMP" \
          || ! mv -f "$_HANDOFF_PENDING_TMP" "$HANDOFF_PENDING_FILE"; then
          rm -f "$_HANDOFF_PENDING_TMP"
          mycelium_emit_stop_block \
            "STOP BLOCKED — session handoff finalization could not reserve retry state. Active state was preserved."
          exit 0
        fi
      fi
      _FINALIZE_LOG_STATUS=0
      if [ ! -f "$FINALIZE_LOG_SCRIPT" ]; then
        _FINALIZE_LOG_STATUS=127
      else
        printf '%s' "$SESSION_CHANGED_FILES" \
          | python3 "$FINALIZE_LOG_SCRIPT" \
            --log-path "$LOG_PATH" \
            --ended "$ENDED" \
            --duration-minutes "$DURATION_MIN" \
            --files-changed "$FILES_CHANGED" \
            --end-time "$END_TIME_SHORT" \
            --lineage-gap "$LINEAGE_GAP_MSG" \
            --reflection-skipped "$([[ "$REPEAT_RELEASED" != true ]] || printf '%s' "$REPEAT_SUMMARY")" \
            >/dev/null 2>"$LOG_DIR/.finalize_session_log.err" \
          || _FINALIZE_LOG_STATUS=$?
      fi
      if [ "$_FINALIZE_LOG_STATUS" -eq 3 ]; then
        # Status 3 is the finalizer's frontmatter-defect contract: the agent
        # rewrote or truncated the hook-owned log header. Name the log and the
        # cause in the block itself so the agent can repair it without reading
        # hook source or the .err sidecar.
        _FRONTMATTER_CAUSE=$(head -n 1 "$LOG_DIR/.finalize_session_log.err" 2>/dev/null \
          | tr -d '\r' | cut -c 1-200 || true)
        mycelium_emit_stop_block \
          "STOP BLOCKED — session log ${LOG_PATH#"$REPO_ROOT"/} lost its YAML frontmatter (${_FRONTMATTER_CAUSE:-header is missing or malformed}); restore the header block (session_id, project, branch, started, ended, duration_minutes, files_changed) or append to the log instead of rewriting it, then retry Stop."
        exit 0
      elif [ "$_FINALIZE_LOG_STATUS" -ne 0 ]; then
        mycelium_emit_stop_block \
          "STOP BLOCKED — session log finalization failed. The active log and session baselines were preserved; inspect the helper installation, then retry Stop."
        exit 0
      fi
      rm -f "$LOG_DIR/.finalize_session_log.err"

      # Only now is it truthful to publish an authoritative accepted state in
      # the rich handoff. If this atomic write fails, the pending sentinel keeps
      # SessionStart and Stop on the same retryable transaction.
      _FINALIZE_HANDOFF_ARGS=(
        --handoff "$_HANDOFF_SOURCE"
        --accepted-at "$ENDED"
        --publish-to "$MYCELIUM_SHARED_STATE_DIR/last-session.md"
      )
      if ! python3 "$FINALIZE_HANDOFF_SCRIPT" \
        "${_FINALIZE_HANDOFF_ARGS[@]}" \
        >/dev/null 2>"$LOG_DIR/.finalize_handoff.err"; then
        mycelium_emit_stop_block \
          "STOP BLOCKED — session handoff finalization failed. Active state was preserved for retry."
        exit 0
      fi
      rm -f "$LOG_DIR/.finalize_handoff.err"
      rm -f "$_HANDOFF_SNAPSHOT" "$_HANDOFF_FALLBACK" 2>/dev/null || true
      # Keep the active marker and retry sentinel until the shared enforcement
      # and lineage phase below accepts and archives the whole transaction.
    fi
  else
    # Log file doesn't exist (was deleted?) — clean up sentinels
    rm -f "$ACTIVE_LOG_FILE"
    rm -f "$ACTIVE_OWNER_FILE"
    if [[ "${ACTIVE_MARKER_VALID:-false}" == true ]]; then
      rm -f "$STATE_DIR/session-file-baseline.json"
    fi
  fi
fi

# Not in a git repo — nothing further to check
if [ -z "$REPO_ROOT" ]; then
  exit 0
fi

# If no .living/ directory, skip (SessionStart hook handles scaffolding)
LIVING_DIR="$REPO_ROOT/.living"
if [ ! -d "$LIVING_DIR" ]; then
  rm -f "$ACTIVE_LOG_FILE"
  rm -f "$ACTIVE_OWNER_FILE"
  rm -f "$UNRECORDED_FILE"
  rm -f "$STATE_DIR/handoff-finalization-pending.tmp"
  rm -f "$STATE_DIR/session-file-baseline.json"
  rm -f "$STATE_DIR/living-reminder-baseline.json"
  mycelium_accept_lineage_session
  mycelium_cleanup_accepted_scoped_state
  exit 0
fi

# Check if any work was done this session.
# Work detected by: mycelium-reminded.tmp (analysis or Edit/Write, or an
# unrecorded work event taken above) or mycelium-session-activity.tmp.
REMINDER_FILE="$STATE_DIR/mycelium-reminded.tmp"
ACTIVITY_FILE="$STATE_DIR/mycelium-session-activity.tmp"
if [ ! -f "$REMINDER_FILE" ] && [ ! -f "$ACTIVITY_FILE" ]; then
  if mycelium_block_for_late_unrecorded; then
    exit 0
  fi
  if ! mycelium_prepare_carried_baseline; then
    mycelium_block_for_carried_baseline
    exit 0
  fi
  mycelium_consume_reported_unrecorded
  rm -f "$ACTIVE_LOG_FILE"
  rm -f "$ACTIVE_OWNER_FILE"
  rm -f "$STATE_DIR/handoff-finalization-pending.tmp"
  rm -f "$STATE_DIR/session-start-ts.tmp"
  mycelium_carry_baseline_forward
  rm -f "$STATE_DIR/living-reminder-baseline.json"
  # The transaction pass released a stuck loop whose work left no reminder
  # or activity record (shell-only edits): say so and keep the note.
  _ACCEPT_MSG=""
  if [[ "$REPEAT_RELEASED" == true ]]; then
    _ACCEPT_MSG="$REPEAT_MESSAGE"
    mycelium_note_living_skip
  fi
  mycelium_accept_lineage_session
  mycelium_cleanup_accepted_scoped_state
  mycelium_release_lifecycle_locks
  _mycelium_codex_active_recall_stop accepted
  _mycelium_refresh_hardening_queue
  _AUTO_LINT_SUMMARY=$(_mycelium_auto_lint_stop_summary || true)
  if [ -n "$_AUTO_LINT_SUMMARY" ]; then
    if [ -n "$_ACCEPT_MSG" ]; then
      _ACCEPT_MSG="${_ACCEPT_MSG}"$'\n'"${_AUTO_LINT_SUMMARY}"
    else
      _ACCEPT_MSG="$_AUTO_LINT_SUMMARY"
    fi
  fi
  mycelium_emit_accepted_stop "$_ACCEPT_MSG" "$LINEAGE_GAP_MSG" || true
  exit 0
fi

# Use reminder timestamp if available, otherwise session start timestamp
if [ -f "$REMINDER_FILE" ]; then
  WORK_TS=$(cat "$REMINDER_FILE")
elif [ -f "$STATE_DIR/session-start-ts.tmp" ]; then
  WORK_TS=$(cat "$STATE_DIR/session-start-ts.tmp")
else
  WORK_TS=0
fi

# Post-action hook fired. Check if .living/ was updated AFTER the reminder.
REMINDER_TS="$WORK_TS"

LIVING_UPDATED=false
LIVING_BASELINE_FILE="$STATE_DIR/living-reminder-baseline.json"
if [[ ! -f "$LIVING_BASELINE_FILE" ]]; then
  LIVING_BASELINE_FILE="$STATE_DIR/session-file-baseline.json"
fi
SESSION_CHANGES_SCRIPT="${MYCELIUM_SESSION_CHANGES_HELPER:-$SCRIPT_DIR/scripts/session_file_changes.py}"
if mycelium_living_changed \
  "$REPO_ROOT" "$LIVING_BASELINE_FILE" "$SESSION_CHANGES_SCRIPT" "$REMINDER_TS"; then
  LIVING_UPDATED=true
fi

# Build file context for triage instructions
FILE_COUNT=0
FILE_NAMES=""
if [ -f "$ACTIVITY_FILE" ]; then
  FILE_COUNT=$(LC_ALL=C sort -u "$ACTIVITY_FILE" | LC_ALL=C grep -c . || true)
  FILE_COUNT=${FILE_COUNT:-0}
  FILE_NAMES=$(LC_ALL=C sort -u "$ACTIVITY_FILE" | mycelium_first_names 15 \
    | LC_ALL=C tr '\n' ',' | LC_ALL=C sed 's/,$//')
fi

# --- Session-end triage (short signals — full protocol is in the mycelium skill) ---

# A cycle with no changed project file is asked once (see
# mycelium_zero_change_already_asked); ending the turn again accepts it. Only
# when this Stop's transaction pass counted the session's changed files
# (FILES_CHANGED, which includes Bash-written and untracked paths): without
# that count, zero edits do not prove zero changes.
ZERO_CHANGE_ACCEPTED=false
if [ "$LIVING_UPDATED" != true ] && [ "$REPEAT_RELEASED" != true ] \
  && mycelium_zero_change_waivable; then
  if mycelium_zero_change_already_asked "$WORK_TS"; then
    ZERO_CHANGE_ACCEPTED=true
  elif mycelium_mark_zero_change_asked "$WORK_TS"; then
    mycelium_block_for_zero_change
    exit 0
  fi
fi

# A stuck ".living/ not updated" loop ends at its cap (see
# mycelium_living_repeat_released). The transaction pass above may already
# have released this Stop; otherwise count it here.
if [ "$LIVING_UPDATED" = true ]; then
  mycelium_clear_living_repeat
elif [ "$ZERO_CHANGE_ACCEPTED" != true ] && [ "$REPEAT_RELEASED" != true ]; then
  _ACTIVITY_PATHS=""
  if [[ -f "$ACTIVITY_FILE" && ! -L "$ACTIVITY_FILE" ]]; then
    _ACTIVITY_PATHS=$(LC_ALL=C sort -u "$ACTIVITY_FILE" 2>/dev/null || true)
  fi
  mycelium_living_repeat_released "$_ACTIVITY_PATHS" || true
fi

# If any was updated after the post-action hook fired, protocol was followed
if [ "$LIVING_UPDATED" = true ] || [ "$ZERO_CHANGE_ACCEPTED" = true ] \
  || [ "$REPEAT_RELEASED" = true ]; then
  if mycelium_block_for_late_unrecorded; then
    exit 0
  fi
  if ! mycelium_prepare_carried_baseline; then
    mycelium_block_for_carried_baseline
    exit 0
  fi
  mycelium_consume_reported_unrecorded
  # Clean up reminder file — cycle complete
  rm -f "$REMINDER_FILE"
  rm -f "$ACTIVITY_FILE"
  rm -f "$ACTIVE_LOG_FILE"
  rm -f "$ACTIVE_OWNER_FILE"
  rm -f "$STATE_DIR/handoff-finalization-pending.tmp"
  rm -f "$STATE_DIR/session-start-ts.tmp"
  mycelium_carry_baseline_forward
  rm -f "$STATE_DIR/living-reminder-baseline.json"

  ENHANCE_MSG=".living/ updated. The accepted handoff was published to ${MYCELIUM_SHARED_STATE_DIR}/last-session.md, and the deterministic LOG_REGISTRY summary is in place."
  if [ "$LIVING_UPDATED" != true ] && [ "$REPEAT_RELEASED" = true ]; then
    ENHANCE_MSG="$REPEAT_MESSAGE"
    mycelium_note_living_skip
  elif [ "$LIVING_UPDATED" != true ]; then
    ENHANCE_MSG="Nothing recorded in .living/: this round of work changed no project files. The accepted handoff was published to ${MYCELIUM_SHARED_STATE_DIR}/last-session.md, and the deterministic LOG_REGISTRY summary is in place."
  fi
  mycelium_accept_lineage_session
  mycelium_cleanup_accepted_scoped_state
  mycelium_release_lifecycle_locks
  _mycelium_codex_active_recall_stop accepted
  _mycelium_refresh_hardening_queue
  _AUTO_LINT_SUMMARY=$(_mycelium_auto_lint_stop_summary || true)
  if [ -n "$_AUTO_LINT_SUMMARY" ]; then
    ENHANCE_MSG="${ENHANCE_MSG}"$'\n'"${_AUTO_LINT_SUMMARY}"
  fi
  mycelium_emit_accepted_stop "$ENHANCE_MSG" "$LINEAGE_GAP_MSG" || true
  exit 0
fi

# Block: work happened but .living/ was never updated
REASON="STOP BLOCKED — ${FILE_COUNT} files changed (${FILE_NAMES}) but .living/ not updated. $(mycelium_living_howto)$(mycelium_living_repeat_hint)"
REASON=$(mycelium_with_unrecorded "$REASON" "$FILE_COUNT")
REASON=$(mycelium_with_lineage_gap "$REASON")

ESCAPED_REASON=$(mycelium_json_dumps_stdin "$REASON" 2>/dev/null)
# A host that stopped reading must not keep the hook from releasing its locks.
mycelium__fast_write "{\"decision\": \"block\", \"reason\": $ESCAPED_REASON}"$'\n' || true
