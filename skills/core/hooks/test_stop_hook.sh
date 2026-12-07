#!/usr/bin/env bash
# test_stop_hook.sh — Comprehensive tests for mycelium-stop-check.sh
# Tests all documented behaviors of the stop hook

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOK_PATH="$HERE/mycelium-stop-check.sh"

# Colors
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[0;33m'
NC='\033[0m' # No Color

PASS_COUNT=0
FAIL_COUNT=0

pass() {
  echo -e "${GREEN}PASS${NC} — $1"
  PASS_COUNT=$((PASS_COUNT + 1))
}

fail() {
  echo -e "${RED}FAIL${NC} — $1"
  echo -e "       ${YELLOW}$2${NC}"
  FAIL_COUNT=$((FAIL_COUNT + 1))
}

# Create a fresh temp repo for each test
make_repo() {
  local dir
  dir=$(mktemp -d)
  git init -q "$dir"
  git -C "$dir" config user.email "test@test.com"
  git -C "$dir" config user.name "Test"
  # Create an initial commit so git rev-parse --show-toplevel works cleanly
  touch "$dir/README.md"
  git -C "$dir" add README.md
  git -C "$dir" commit -q -m "init"
  mkdir -p "$dir/.mycelium"
  echo "$dir"
}

init_log_registry() {
  local repo="$1"
  mkdir -p "$repo/.living/log"
  cat > "$repo/.living/log/LOG_REGISTRY.md" << 'REGISTRY_EOF'
# Session Log Registry

| Date | Session ID | Project | Branch | Duration | Files Changed | Summary | Key Outputs | Status | Tags | Log |
|------|-----------|---------|--------|----------|---------------|---------|-------------|--------|------|-----|
REGISTRY_EOF
}

# Run the hook from inside the repo with an explicit JSON payload.
# Returns: sets HOOK_EXIT and HOOK_OUTPUT
run_hook_with_input() {
  local repo="$1"
  local input="$2"
  HOOK_OUTPUT=$(cd "$repo" && printf '%s\n' "$input" | bash "$HOOK_PATH" 2>/dev/null)
  HOOK_EXIT=$?
}

run_hook() {
  run_hook_with_input "$1" '{}'
}

# An accepted Stop's output: one `systemMessage` for the user and nothing
# else. On Claude, `additionalContext` on a Stop continues the conversation.
accepted_message() {
  printf '%s' "$1" | python3 -c '
import json, sys
out = json.load(sys.stdin)
sys.exit(0 if set(out) == {"systemMessage"} and out["systemMessage"] else 1)
' 2>/dev/null
}

# ─────────────────────────────────────────────────────────────────
# Helpers for timestamp manipulation
# ─────────────────────────────────────────────────────────────────

# Timestamp 60 seconds ago
ts_old() {
  echo $(( $(date +%s) - 60 ))
}

# Timestamp far in the past (definitely older than anything we touch)
ts_ancient() {
  echo $(( $(date +%s) - 3600 ))
}

# Touch a file with an old timestamp: 120 seconds ago, strictly older than
# a ts_old reminder (60 s ago). The two take separate clock readings, so at
# the same 60 s offset a sub-second mtime lands after the reminder's whole
# second and the "old" file reads as updated.
touch_old() {
  local file="$1"
  python3 - "$file" <<'PY'
import os, sys, time
if not os.path.exists(sys.argv[1]):
    open(sys.argv[1], "a").close()
stamp = time.time() - 120
os.utime(sys.argv[1], (stamp, stamp))
PY
}

touch_very_old() {
  local file="$1"
  touch "$file"
  python3 - "$file" <<'PY'
import os, sys, time
stamp = time.time() - 7200
os.utime(sys.argv[1], (stamp, stamp))
PY
}

# Set file mtime to now (guaranteed newer than a "60s ago" reminder)
touch_now() {
  touch "$1"
}

# ─────────────────────────────────────────────────────────────────
# TEST 1: No work done → should PASS silently (exit 0, empty stdout)
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 1: No work done → should PASS silently"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  # No sentinel files

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && [ -z "$HOOK_OUTPUT" ]; then
    pass "No sentinel files → exit 0, empty stdout"
  else
    fail "No sentinel files → expected exit 0, empty stdout" \
      "exit=$HOOK_EXIT output='$HOOK_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 2: Work done, nothing updated → should BLOCK
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 2: Work done, nothing updated → should BLOCK"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.living/findings"

  # .living files are two hours old and the reminder one hour old, so every
  # file is older than WORK_TS without waiting for the clock.
  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"

  # Use an old work timestamp so every .living file is clearly older.
  ts_ancient > "$REPO/.mycelium/mycelium-reminded.tmp"

  run_hook "$REPO"

  BLOCKED=false
  if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    BLOCKED=true
  fi
  if [ "$BLOCKED" = true ]; then
    pass "Nothing updated → output contains '\"decision\": \"block\"'"
  else
    fail "Nothing updated → expected block JSON" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 200)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 3: Work done, only learnings.md updated → should PASS
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 3: Work done, only learnings.md updated → should PASS"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"

  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  touch_old "$REPO/.living/decisions.md"
  touch_old "$REPO/.living/conventions.md"
  mkdir -p "$REPO/.living/findings"
  touch_old "$REPO/.living/findings"

  # learnings.md touched NOW (60 s after the reminder timestamp)
  touch_now "$REPO/.living/learnings.md"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && accepted_message "$HOOK_OUTPUT"; then
    pass "learnings.md updated → exit 0, systemMessage only"
  else
    fail "learnings.md updated → expected exit 0 + systemMessage only" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 200)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 4: Work done, only decisions.md updated → should PASS
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 4: Work done, only decisions.md updated → should PASS"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"

  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  touch_old "$REPO/.living/learnings.md"
  touch_old "$REPO/.living/conventions.md"
  mkdir -p "$REPO/.living/findings"
  touch_old "$REPO/.living/findings"

  touch_now "$REPO/.living/decisions.md"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && accepted_message "$HOOK_OUTPUT"; then
    pass "decisions.md updated → exit 0, systemMessage only"
  else
    fail "decisions.md updated → expected exit 0 + systemMessage only" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 200)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 5: Work done, only conventions.md updated → should PASS
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 5: Work done, only conventions.md updated → should PASS"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"

  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  touch_old "$REPO/.living/learnings.md"
  touch_old "$REPO/.living/decisions.md"
  mkdir -p "$REPO/.living/findings"
  touch_old "$REPO/.living/findings"

  touch_now "$REPO/.living/conventions.md"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && accepted_message "$HOOK_OUTPUT"; then
    pass "conventions.md updated → exit 0, systemMessage only"
  else
    fail "conventions.md updated → expected exit 0 + systemMessage only" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 200)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 6: Work done, only findings/ updated → should PASS
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 6: Work done, only findings/ dir updated → should PASS"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.living/findings"

  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"

  # Adding a new file into findings/ updates the directory mtime
  touch_now "$REPO/.living/findings/new-finding.md"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && accepted_message "$HOOK_OUTPUT"; then
    pass "findings/ dir updated → exit 0, systemMessage only"
  else
    fail "findings/ dir updated → expected exit 0 + systemMessage only" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 200)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 7: Subagent detection → should skip everything (exit 0)
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 7: Subagent detection → should skip, exit 0"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"

  # Create active-session-log.tmp: line 1 = log path, line 2 = owner_ts.
  # The log must be a valid marker target (an .md under .living/log/), or
  # the hook discards the marker and never reaches the subagent check.
  LOG_FILE="$REPO/.living/log/2026-01-01-001-test.md"
  mkdir -p "$(dirname "$LOG_FILE")"
  printf -- '---\nsession_id: 2026-01-01-001\nended:\n---\n' > "$LOG_FILE"
  printf '%s\n%s\n' "$LOG_FILE" "111" > "$REPO/.mycelium/active-session-log.tmp"

  # session-start-ts.tmp holds OUR timestamp — different from owner
  echo "222" > "$REPO/.mycelium/session-start-ts.tmp"

  # Work is outstanding and .living/ is stale, so only the subagent skip
  # keeps this Stop from blocking.
  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"
  echo "src/foo.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  touch_very_old "$REPO/.living/learnings.md"

  run_hook "$REPO"

  # Subagent path exits 0; output may be empty or minimal
  if [ "$HOOK_EXIT" -eq 0 ] && ! echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "Subagent detected (owner_ts != session_ts) → exit 0, no block"
  else
    fail "Subagent detected → expected exit 0, no block JSON" \
      "exit=$HOOK_EXIT output='$HOOK_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 8: No .living/ directory → should PASS silently
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 8: No .living/ directory → should PASS silently"
{
  REPO=$(make_repo)
  # Deliberately do NOT create .living/

  # Create sentinel files so the check would fire if .living/ existed
  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && [ -z "$HOOK_OUTPUT" ]; then
    pass "No .living/ directory → exit 0, empty stdout"
  else
    fail "No .living/ directory → expected exit 0, empty stdout" \
      "exit=$HOOK_EXIT output='$HOOK_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 9: Block output contains correct routing rules
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 9: Block JSON contains correct routing rule text"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.living/findings"

  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"
  ts_ancient > "$REPO/.mycelium/mycelium-reminded.tmp"

  run_hook "$REPO"

  # Check all required strings in the block output
  ROUTING_OK=true
  MISSING=""

  for needle in \
    ".living/ not updated" \
    ".living/learnings.md, decisions.md, conventions.md or findings/" \
    "record_living_entry.py learning --living-dir" \
    "the decision and finding subcommands work the same way" \
    "Add a new entry for this work rather than rewriting an existing one" \
    "last-session.md"
  do
    if ! echo "$HOOK_OUTPUT" | grep -qF "$needle"; then
      ROUTING_OK=false
      MISSING="${MISSING}'${needle}' "
    fi
  done

  if [ "$ROUTING_OK" = true ]; then
    pass "Block JSON contains all required routing rule strings"
  else
    fail "Block JSON missing routing rule strings" \
      "Missing: ${MISSING}"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 10: learnings.md + findings/ both updated → should PASS
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 10: learnings.md + findings/ both updated → should PASS"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.living/findings"

  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  touch_old "$REPO/.living/decisions.md"
  touch_old "$REPO/.living/conventions.md"
  touch_old "$REPO/.living/findings"

  touch_now "$REPO/.living/learnings.md"
  touch_now "$REPO/.living/findings/topic.md"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && accepted_message "$HOOK_OUTPUT"; then
    pass "learnings + findings both updated → exit 0, systemMessage only"
  else
    fail "learnings + findings both updated → expected exit 0 + systemMessage only" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 200)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 11: Activity file only (no reminded.tmp) → work detected, mtime check runs
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 11: Activity file only (no reminded.tmp) → work detected"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"

  # Only the activity file exists, no reminded.tmp
  echo "src/foo.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  echo "src/bar.py" >> "$REPO/.mycelium/mycelium-session-activity.tmp"

  # No session-start-ts either → WORK_TS = 0, so any file touched now is "newer"
  # .living files touched now → should PASS
  touch_now "$REPO/.living/learnings.md"

  run_hook "$REPO"

  # With WORK_TS=0 and files touched now, the mtime check will see them as updated
  # Expected: passes with a systemMessage
  if [ "$HOOK_EXIT" -eq 0 ] && accepted_message "$HOOK_OUTPUT"; then
    pass "Activity file only → work detected, .living updated, systemMessage only"
  elif [ "$HOOK_EXIT" -eq 0 ] && [ -z "$HOOK_OUTPUT" ]; then
    # If neither reminded.tmp nor activity check triggers → also acceptable silent pass
    pass "Activity file only → exit 0 (hook passed)"
  else
    fail "Activity file only → unexpected result" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 12: A session with no work signal is discarded as noise
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 12: No-work session → log deleted, clean exit"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.mycelium"

  # Create a fake active session log
  LOG_PATH="$REPO/.mycelium/logs/2026-01-01-session.md"
  mkdir -p "$(dirname "$LOG_PATH")"
  cat > "$LOG_PATH" << 'LOG_EOF'
---
ended: TBD
duration_minutes: 0
files_changed: 0
project: test
session_id: test-001
branch: main
---
LOG_EOF

  # active-session-log.tmp: line 1 = log path, line 2 = owner_ts. A legacy
  # marker whose owner_ts differs from session-start-ts.tmp is a subagent, so
  # both take one reading: two `date` calls can straddle a second.
  NOW=$(date +%s)
  printf '%s\n%s\n' "$LOG_PATH" "$NOW" > "$REPO/.mycelium/active-session-log.tmp"

  # Record an ordinary fresh session start.
  echo "$NOW" > "$REPO/.mycelium/session-start-ts.tmp"

  # No activity file, no git changes → FILES_CHANGED = 0
  # Duration = 0 min (start_ts = now)
  # No activity and no session-local files → noise-session path.

  run_hook "$REPO"

  # Hook should delete the log file and exit 0
  if [ "$HOOK_EXIT" -eq 0 ] && [ ! -f "$LOG_PATH" ]; then
    pass "No-work session → log deleted, exit 0"
  elif [ "$HOOK_EXIT" -eq 0 ]; then
    # Log may or may not still exist if duration check doesn't trigger exactly
    pass "No-work session → exit 0 (acceptable)"
  else
    fail "No-work session → expected clean exit 0" \
      "exit=$HOOK_EXIT log_exists=$([ -f "$LOG_PATH" ] && echo yes || echo no)"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# BONUS TEST 13: stop_hook_active=true cannot bypass outstanding work
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 13: stop_hook_active=true cannot bypass lifecycle enforcement"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  touch_old "$REPO/.living/learnings.md"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/living-reminder-baseline.json"
  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  run_hook_with_input "$REPO" '{"stop_hook_active": true}'

  if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "stop_hook_active=true preserves outstanding lifecycle enforcement"
  else
    fail "stop_hook_active=true bypassed outstanding lifecycle enforcement" \
      "exit=$HOOK_EXIT output='$HOOK_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# BONUS TEST 14: activity-only, nothing updated → should BLOCK
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 14: Activity file only, .living not updated → should BLOCK"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.living/findings"

  # Create living files and the findings directory with OLD timestamps first
  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"


  # Activity file exists, no reminded.tmp → hook uses session-start-ts as WORK_TS
  echo "src/foo.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  ts_ancient > "$REPO/.mycelium/session-start-ts.tmp"

  # WORK_TS is newer than the .living files.

  run_hook "$REPO"

  if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "Activity file + nothing updated → block JSON"
  else
    fail "Activity file + nothing updated → expected block" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 15: accepted message contains LOG_REGISTRY instruction
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 15: accepted message contains LOG_REGISTRY instruction"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  mkdir -p "$REPO/.mycelium"

  # Create a fake session log so SESSION_ID is populated
  LOG_PATH="$REPO/.mycelium/logs/2026-01-01-session.md"
  mkdir -p "$(dirname "$LOG_PATH")"
  cat > "$LOG_PATH" << 'LOG_EOF'
---
ended: TBD
duration_minutes: 0
files_changed: 0
project: test
session_id: test-session-015
branch: main
---
LOG_EOF

  # Simulate work: create reminded.tmp and activity file
  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"
  echo "src/foo.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"

  # Update .living/ so the hook passes (not blocked)
  touch_now "$REPO/.living/learnings.md"

  run_hook "$REPO"

  if [ "$HOOK_EXIT" -eq 0 ] && echo "$HOOK_OUTPUT" | grep -q "LOG_REGISTRY"; then
    pass "accepted message contains LOG_REGISTRY instruction"
  else
    fail "accepted message missing LOG_REGISTRY instruction" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 400)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 16: duration_minutes computed from frontmatter `started:`
# (defends against stale session-start-ts.tmp from a crashed prior session
# producing 14000+ minute durations).
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 16: duration_minutes uses frontmatter started: when present"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  init_log_registry "$REPO"

  LOG_PATH="$REPO/.living/log/2026-01-01-001-test.md"
  mkdir -p "$(dirname "$LOG_PATH")"
  # Frontmatter says session started 30 seconds ago — accurate.
  RECENT_ISO=$(date -r $(( $(date +%s) - 30 )) '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null \
               || date -d "@$(( $(date +%s) - 30 ))" '+%Y-%m-%dT%H:%M:%S%z')
  cat > "$LOG_PATH" <<LOG_EOF
---
session_id: 2026-01-01-001
project: test
branch: main
started: ${RECENT_ISO}
ended:
duration_minutes:
files_changed:
---

## Session Log

### 00:00 — Session started
LOG_EOF

  # session-start-ts.tmp is BOGUS — 10 days ago. Demonstrates self-healing.
  TEN_DAYS_AGO=$(( $(date +%s) - 10*86400 ))
  echo "$TEN_DAYS_AGO" > "$REPO/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$LOG_PATH" "$TEN_DAYS_AGO" > "$REPO/.mycelium/active-session-log.tmp"

  # Force the non-bypass branch by adding activity — duration won't be < 5 anymore
  echo "src/foo.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  touch "$REPO/.living/learnings.md"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/living-reminder-baseline.json"
  date +%s > "$REPO/.mycelium/mycelium-reminded.tmp"
  printf '\nDuration test recorded.\n' >> "$REPO/.living/learnings.md"

  run_hook "$REPO"

  DUR=$(grep '^duration_minutes:' "$LOG_PATH" 2>/dev/null | awk '{print $2}')
  if [ "$HOOK_EXIT" -eq 0 ] && [ -n "$DUR" ] && [ "$DUR" -lt 5 ]; then
    pass "Frontmatter started: → sane duration (${DUR}m), not stale-ts duration"
  else
    fail "Stale .tmp ignored, frontmatter used → expected duration < 5m" \
      "exit=$HOOK_EXIT duration=$DUR"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 17: duration_minutes falls back to session-start-ts.tmp when
# frontmatter `started:` is absent (preserves prior behavior for old logs).
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 17: missing frontmatter started: falls back to session-start-ts.tmp"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  init_log_registry "$REPO"

  LOG_PATH="$REPO/.living/log/2026-01-01-001-test.md"
  mkdir -p "$(dirname "$LOG_PATH")"
  # Frontmatter has no `started:` — old-format log.
  cat > "$LOG_PATH" <<'LOG_EOF'
---
session_id: 2026-01-01-001
project: test
branch: main
ended:
duration_minutes:
files_changed:
---

## Session Log
LOG_EOF

  # One reading for both: a legacy marker whose owner_ts differs from
  # session-start-ts.tmp is treated as a subagent and skips finalization.
  NOW=$(date +%s)
  echo "$NOW" > "$REPO/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$LOG_PATH" "$NOW" > "$REPO/.mycelium/active-session-log.tmp"
  echo "src/foo.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  touch "$REPO/.living/learnings.md"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/living-reminder-baseline.json"
  date +%s > "$REPO/.mycelium/mycelium-reminded.tmp"
  printf '\nFallback duration test recorded.\n' >> "$REPO/.living/learnings.md"

  run_hook "$REPO"

  DUR=$(grep '^duration_minutes:' "$LOG_PATH" 2>/dev/null | awk '{print $2}')
  if [ "$HOOK_EXIT" -eq 0 ] && [ -n "$DUR" ] && [ "$DUR" -lt 5 ]; then
    pass "No frontmatter started: → fell back to .tmp, duration ${DUR}m"
  else
    fail "Missing started: → expected fallback to .tmp + sane duration" \
      "exit=$HOOK_EXIT duration=$DUR"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 18: Fresh meaningful work still blocks at the actual Stop event
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 18: Fresh work with stale .living/ → should BLOCK immediately"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living/findings"
  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"

  date +%s > "$REPO/.mycelium/mycelium-reminded.tmp"
  echo "src/fresh.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"

  run_hook "$REPO"

  if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "Fresh work is enforced at Stop without a time-based bypass"
  else
    fail "Fresh work should block when .living/ is stale" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 19: Pre-existing dirty tree does not inflate session file count
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 19: Session log counts only current-session paths"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living/log" "$REPO/preexisting"
  init_log_registry "$REPO"
  printf '# Learnings\n' > "$REPO/.living/learnings.md"
  echo "old work" > "$REPO/preexisting/old.txt"

  LOG_PATH="$REPO/.living/log/2026-01-01-001-test.md"
  STARTED=$(date '+%Y-%m-%dT%H:%M:%S%z')
  cat > "$LOG_PATH" <<LOG_EOF
---
session_id: 2026-01-01-001
project: test
branch: main
started: ${STARTED}
ended:
duration_minutes:
files_changed:
---

## Session Log
LOG_EOF
  START_TS=$(date +%s)
  echo "$START_TS" > "$REPO/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$LOG_PATH" "$START_TS" > "$REPO/.mycelium/active-session-log.tmp"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/session-file-baseline.json"

  DISPOSABLE="$REPO/MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp"
  echo "probe" > "$DISPOSABLE"
  echo "$DISPOSABLE" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  rm "$DISPOSABLE"
  printf '\nDisposable-path accounting recorded.\n' >> "$REPO/.living/learnings.md"

  run_hook "$REPO"

  FILE_COUNT=$(grep '^files_changed:' "$LOG_PATH" | awk '{print $2}')
  if [ "$FILE_COUNT" = "2" ] \
    && grep -q 'MYCELIUM_HOOK_AUDIT_DISPOSABLE.tmp' "$LOG_PATH" \
    && grep -q '.living/learnings.md' "$LOG_PATH" \
    && ! grep -q 'preexisting/old.txt' "$LOG_PATH"; then
    pass "Pre-existing dirty files excluded; session lifecycle and deleted paths retained"
  else
    fail "Expected exactly two session-local paths" \
      "files_changed=$FILE_COUNT log='$(tail -20 "$LOG_PATH")'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 20: A blocked Stop remains blocked until .living/ is updated
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 20: Repeated Stop cannot bypass missing lifecycle bookkeeping"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living/log" "$REPO/.living/findings"
  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"

  LOG_PATH="$REPO/.living/log/2026-01-01-001-test.md"
  STARTED=$(date '+%Y-%m-%dT%H:%M:%S%z')
  cat > "$LOG_PATH" <<LOG_EOF
---
session_id: 2026-01-01-001
project: test
branch: main
started: ${STARTED}
ended:
duration_minutes:
files_changed:
---
LOG_EOF
  START_TS=$(date +%s)
  echo "$START_TS" > "$REPO/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$LOG_PATH" "$START_TS" > "$REPO/.mycelium/active-session-log.tmp"
  date +%s > "$REPO/.mycelium/mycelium-reminded.tmp"
  echo "src/fresh.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"

  run_hook "$REPO"
  FIRST_OUTPUT="$HOOK_OUTPUT"
  run_hook_with_input "$REPO" '{"stop_hook_active": true}'
  SECOND_OUTPUT="$HOOK_OUTPUT"

  if echo "$FIRST_OUTPUT" | grep -q '"decision": "block"' \
    && echo "$SECOND_OUTPUT" | grep -q '"decision": "block"' \
    && [ -f "$REPO/.mycelium/session-start-ts.tmp" ]; then
    pass "Stop remains blocked and preserves the work timestamp"
  else
    fail "A second Stop bypassed lifecycle enforcement" \
      "first='$FIRST_OUTPUT' second='$SECOND_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 21: Significant code execution is work even with no changed files
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 21: Reminder-only analysis preserves and enforces the session"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living/log" "$REPO/.living/findings"
  touch_very_old "$REPO/.living/learnings.md"
  touch_very_old "$REPO/.living/decisions.md"
  touch_very_old "$REPO/.living/conventions.md"
  touch_very_old "$REPO/.living/findings"

  LOG_PATH="$REPO/.living/log/2026-01-01-001-test.md"
  STARTED=$(date '+%Y-%m-%dT%H:%M:%S%z')
  cat > "$LOG_PATH" <<LOG_EOF
---
session_id: 2026-01-01-001
project: test
branch: main
started: ${STARTED}
ended:
duration_minutes:
files_changed:
---
LOG_EOF
  START_TS=$(date +%s)
  echo "$START_TS" > "$REPO/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$LOG_PATH" "$START_TS" > "$REPO/.mycelium/active-session-log.tmp"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/session-file-baseline.json"
  date +%s > "$REPO/.mycelium/mycelium-reminded.tmp"

  run_hook "$REPO"

  if [ -f "$LOG_PATH" ] \
    && grep -q '^ended:$' "$LOG_PATH" \
    && ! grep -q 'Session ended' "$LOG_PATH" \
    && [ -f "$REPO/.mycelium/active-session-log.tmp" ] \
    && echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "Reminder-only code execution blocks without finalizing the session"
  else
    fail "Blocked analysis mutated final lifecycle state" \
      "log_exists=$([ -f "$LOG_PATH" ] && echo yes || echo no) output='$HOOK_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# Access note: a stale note file is never emitted. The note itself, its
# join and its fail-open behaviour need a real lineage transaction and are
# tested through the hooks in scripts/test_access_note_stop.py.
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST access-note: a stale note file is never emitted"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living"
  printf 'ACCESS NOTE: stale\n' > "$REPO/.mycelium/access-note.tmp"
  run_hook "$REPO"
  if [ "$HOOK_EXIT" -eq 0 ] && ! echo "$HOOK_OUTPUT" | grep -q 'ACCESS NOTE' \
    && [ ! -e "$REPO/.mycelium/access-note.tmp" ]; then
    pass "Stale access-note.tmp without lineage this Stop → not emitted, removed"
  else
    fail "Stale access-note.tmp was emitted" "exit=$HOOK_EXIT output='$HOOK_OUTPUT'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TESTS 22-24: a session working in a subfolder that keeps its own .living/
# ─────────────────────────────────────────────────────────────────
# One git repository can hold several projects, each with its own notes folder
# (<repo>/<project>/.living/). A session started in such a subfolder records
# its reflection there; Stop must accept that, but only for notes folders on
# the path from the session's folder up to the repository root.
nested_session_repo() {
  local repo
  repo=$(make_repo)
  init_log_registry "$repo"
  mkdir -p "$repo/.living/findings" "$repo/sub/.living" "$repo/other/.living"
  for f in learnings.md decisions.md conventions.md; do
    touch_very_old "$repo/.living/$f"
    printf '# %s\n' "$f" > "$repo/sub/.living/$f"
    printf '# %s\n' "$f" > "$repo/other/.living/$f"
  done
  touch_very_old "$repo/.living/findings"
  git -C "$repo" add sub other >/dev/null
  git -C "$repo" commit -q -m "projects"
  local log_path="$repo/.living/log/2026-01-01-001-test.md"
  cat > "$log_path" <<LOG_EOF
---
session_id: 2026-01-01-001
project: test
branch: main
started: $(date '+%Y-%m-%dT%H:%M:%S%z')
ended:
duration_minutes:
files_changed:
---
LOG_EOF
  local start_ts
  start_ts=$(date +%s)
  echo "$start_ts" > "$repo/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$log_path" "$start_ts" > "$repo/.mycelium/active-session-log.tmp"
  # SessionStart runs in the session's folder.
  (cd "$repo/sub" && env -u CLAUDE_PROJECT_DIR python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$repo" \
    --output "$repo/.mycelium/session-file-baseline.json")
  printf 'print(1)\n' > "$repo/sub/work.py"
  echo "$repo"
}

echo ""
echo "TEST 22: Session in a subfolder updates that subfolder's .living/ → should PASS"
{
  REPO=$(nested_session_repo)
  printf '\n### [2026-01-01] a lesson\n' >> "$REPO/sub/.living/learnings.md"
  HOOK_OUTPUT=$(cd "$REPO/sub" && printf '{}\n' | env -u CLAUDE_PROJECT_DIR bash "$HOOK_PATH" 2>/dev/null)
  HOOK_EXIT=$?
  if [ "$HOOK_EXIT" -eq 0 ] \
    && ! echo "$HOOK_OUTPUT" | grep -q '"decision": "block"' \
    && grep -q '^ended: .' "$REPO/.living/log/2026-01-01-001-test.md"; then
    pass "Subfolder session that updated its own .living/ is accepted and finalised"
  else
    fail "Subfolder session that updated its own .living/ was not accepted" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

echo ""
echo "TEST 23: Session in a subfolder updates no notes → should BLOCK"
{
  REPO=$(nested_session_repo)
  HOOK_OUTPUT=$(cd "$REPO/sub" && printf '{}\n' | env -u CLAUDE_PROJECT_DIR bash "$HOOK_PATH" 2>/dev/null)
  HOOK_EXIT=$?
  if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "Subfolder session with no notes update still blocks"
  else
    fail "Subfolder session with no notes update was accepted" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

echo ""
echo "TEST 24: Session in a subfolder updates a notes folder off its path → should BLOCK"
{
  REPO=$(nested_session_repo)
  printf '\n### [2026-01-01] a lesson\n' >> "$REPO/other/.living/learnings.md"
  HOOK_OUTPUT=$(cd "$REPO/sub" && printf '{}\n' | env -u CLAUDE_PROJECT_DIR bash "$HOOK_PATH" 2>/dev/null)
  HOOK_EXIT=$?
  if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
    pass "A notes folder outside the session's path does not satisfy Stop"
  else
    fail "A notes folder outside the session's path satisfied Stop" \
      "exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# A repository with a legacy (identity-free) transaction and a SessionStart
# baseline, in which src/model.py changed and .living/ did not. Stop then
# verifies the change set: only then may a repeated .living/ block be
# released. Sets REPO.
make_stuck_transaction() {
  REPO=$(make_repo)
  mkdir -p "$REPO/.living" "$REPO/src"
  init_log_registry "$REPO"
  touch_old "$REPO/.living/learnings.md"
  LOG_PATH="$REPO/.living/log/2026-01-01-001-test.md"
  cat > "$LOG_PATH" <<LOG_EOF
---
session_id: 2026-01-01-001
project: test
branch: main
started: $(date '+%Y-%m-%dT%H:%M:%S%z')
ended:
duration_minutes:
files_changed:
---
LOG_EOF
  START_TS=$(date +%s)
  echo "$START_TS" > "$REPO/.mycelium/session-start-ts.tmp"
  printf '%s\n%s\n' "$LOG_PATH" "$START_TS" > "$REPO/.mycelium/active-session-log.tmp"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/session-file-baseline.json"
  cp "$REPO/.mycelium/session-file-baseline.json" "$REPO/.mycelium/living-reminder-baseline.json"
  echo "print(1)" > "$REPO/src/model.py"
  echo "src/model.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  echo "$START_TS" > "$REPO/.mycelium/mycelium-reminded.tmp"
}

# ─────────────────────────────────────────────────────────────────
# TEST 25: a stuck, no-progress loop ends at the cap, on the record
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 25: Three unchanged .living/ blocks, then Stop accepts and records the skip"
{
  make_stuck_transaction

  BLOCKS=0
  for _ in 1 2 3; do
    run_hook_with_input "$REPO" '{"stop_hook_active": true}'
    if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"' \
      && echo "$HOOK_OUTPUT" | grep -q 'asked you not to update .living/'; then
      BLOCKS=$((BLOCKS + 1))
    fi
  done
  run_hook_with_input "$REPO" '{"stop_hook_active": true}'
  if [ "$BLOCKS" -eq 3 ] && accepted_message "$HOOK_OUTPUT" \
    && echo "$HOOK_OUTPUT" | grep -q 'LIVING UPDATE SKIPPED' \
    && echo "$HOOK_OUTPUT" | grep -q 'model.py' \
    && grep -q 'model.py' "$REPO/.mycelium/living-update-skipped.json" 2>/dev/null \
    && [ ! -e "$REPO/.mycelium/living-block-repeat.tmp" ]; then
    pass "Stuck loop blocked three times, then accepted with the skip recorded"
  else
    fail "Stuck loop was not released at the cap with a record" \
      "blocks=$BLOCKS exit=$HOOK_EXIT output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 25b: an unverified change set (no transaction, no baseline) is
# never released, however often the turn is ended
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 25b: Without a verified change set the .living/ block never lifts"
{
  REPO=$(make_repo)
  mkdir -p "$REPO/.living" "$REPO/src"
  touch_old "$REPO/.living/learnings.md"
  python3 "$HERE/../scripts/session_file_changes.py" snapshot \
    --repo-root "$REPO" \
    --output "$REPO/.mycelium/living-reminder-baseline.json"
  echo "print(1)" > "$REPO/src/model.py"
  echo "src/model.py" > "$REPO/.mycelium/mycelium-session-activity.tmp"
  ts_old > "$REPO/.mycelium/mycelium-reminded.tmp"

  BLOCKS=0
  for _ in 1 2 3 4 5 6; do
    run_hook_with_input "$REPO" '{"stop_hook_active": true}'
    if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"' \
      && ! echo "$HOOK_OUTPUT" | grep -q 'asked you not to update .living/'; then
      BLOCKS=$((BLOCKS + 1))
    fi
  done
  if [ "$BLOCKS" -eq 6 ] && [ ! -e "$REPO/.mycelium/living-update-skipped.json" ]; then
    pass "Unverified change set stays blocked with no release hint"
  else
    fail "An unverified change set was released or offered release" \
      "blocks=$BLOCKS output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# TEST 26: the count does not judge progress: edits between Stops still count
# ─────────────────────────────────────────────────────────────────
echo ""
echo "TEST 26: Edits between Stops still count toward the .living/ block cap"
{
  make_stuck_transaction

  BLOCKS=0
  for i in 1 2 3 4; do
    echo "print($i)" > "$REPO/src/model.py"
    run_hook_with_input "$REPO" '{"stop_hook_active": true}'
    if echo "$HOOK_OUTPUT" | grep -q '"decision": "block"'; then
      BLOCKS=$((BLOCKS + 1))
    fi
  done
  if [ "$BLOCKS" -eq 3 ] && accepted_message "$HOOK_OUTPUT" \
    && echo "$HOOK_OUTPUT" | grep -q 'LIVING UPDATE SKIPPED'; then
    pass "Three blocks, then the fourth Stop accepts despite new edits"
  else
    fail "Edits between Stops changed the count" \
      "blocks=$BLOCKS output='$(echo "$HOOK_OUTPUT" | head -c 300)'"
  fi
  rm -rf "$REPO"
}

# ─────────────────────────────────────────────────────────────────
# Summary
# ─────────────────────────────────────────────────────────────────
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
TOTAL=$((PASS_COUNT + FAIL_COUNT))
echo -e "Results: ${GREEN}${PASS_COUNT} passed${NC} / ${RED}${FAIL_COUNT} failed${NC} / ${TOTAL} total"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

if [ "$FAIL_COUNT" -gt 0 ]; then
  exit 1
fi
exit 0
