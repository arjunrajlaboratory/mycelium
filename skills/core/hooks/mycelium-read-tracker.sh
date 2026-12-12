#!/usr/bin/env bash
# mycelium-read-tracker.sh — Claude Code PostToolUse hook (Read matcher)
# Tracks when an exposed read tool reads .living/ files to measure access rates
# over time. Appends one line per access to .mycelium/mycelium-read-access.log.
#
# Install: Add to .claude/settings.local.json under "PostToolUse" hooks
#   with matcher "Read"
# Input: JSON on stdin with {tool_name, tool_input: {file_path, ...}, ...}
# Output: Silent (no additionalContext, no JSON)

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/mycelium-hook-lib.sh"

# The guard below silences stderr; an event the session lock kept from
# being recorded still reports on the original stream.
exec 3>&2
MYCELIUM_HOOK_DIAG_FD=3
# An event this hook could not record is read, not session work.
MYCELIUM_POST_TOOL_EVENT_KIND=read

# Wrap everything in a guard — if anything fails, exit 0 silently
{
  INPUT=$(cat)
  mycelium_payload_preload INPUT 'get:tool_input.file_path' 'get:cwd' 'opt:session_id'
  if mycelium_python_stalled; then exit 0; fi

  # Extract the file path from tool input
  FILE_PATH=$(mycelium_json_get 'tool_input.file_path' INPUT)
  if [[ -z "$FILE_PATH" ]]; then
    exit 0
  fi

  # A relative path is read from the session's folder, which may itself be
  # a notes folder.
  SESSION_CWD=$(mycelium_json_get 'cwd' INPUT)
  [[ -z "$SESSION_CWD" ]] && SESSION_CWD=$(pwd)
  [[ "$FILE_PATH" == /* ]] || FILE_PATH="$SESSION_CWD/$FILE_PATH"

  # Only reads of notes matter. Most reads are not, so skip the ones that
  # cannot be, in any letter case, before asking the classifier below.
  shopt -s nocasematch
  if [[ "$FILE_PATH" != *".living/"* ]]; then  # a pre-filter only: path_class decides
    exit 0
  fi
  shopt -u nocasematch

  # Find repo root — must be a git repo with .living/ present
  REPO_ROOT=$(git -C "$SESSION_CWD" rev-parse --show-toplevel 2>/dev/null || echo "")
  if [[ -z "$REPO_ROOT" ]]; then
    exit 0
  fi
  mycelium_prepare_locked_post_tool_state "$REPO_ROOT" "$INPUT" || exit 0
  trap mycelium_release_session_lock EXIT

  # The path inside its notes folder, as scripts/path_class.py splits it
  # (the rule every hook uses for what notes are), written under the usual
  # folder name: <repo>/sub/.Living/INDEX.md is logged as .living/INDEX.md.
  # Nothing is logged for a path the classifier does not call notes.
  RELATIVE_PATH=$(python3 -c '
import os, sys
sys.path.insert(0, sys.argv[1])
import path_class
path = sys.argv[2]
if not os.path.isabs(path):
    path = os.path.join(sys.argv[4], path)
relative = os.path.relpath(os.path.normpath(path), sys.argv[3]).replace(os.sep, "/")
while relative.startswith("../"):
    relative = relative[3:]
location = path_class.notes_location(relative)
if location is not None and location[2] and "\n" not in location[2]:
    print(path_class.NOTES_DIR + "/" + location[2])
' "$HERE/../scripts" "$FILE_PATH" "$REPO_ROOT" "$SESSION_CWD")
  [[ -n "$RELATIVE_PATH" ]] || exit 0

  # ISO 8601 timestamp (seconds precision, local time with offset)
  TIMESTAMP=$(date +"%Y-%m-%dT%H:%M:%S")

  # Ensure the provider-neutral state directory and log file exist
  mkdir -p "$STATE_DIR"
  LOG_FILE="$STATE_DIR/mycelium-read-access.log"

  # Append: TIMESTAMP RELATIVE_PATH
  printf '%s %s\n' "$TIMESTAMP" "$RELATIVE_PATH" >> "$LOG_FILE"

} 2>/dev/null || true

exit 0
