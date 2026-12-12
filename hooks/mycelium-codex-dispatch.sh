#!/usr/bin/env bash
# Stable entrypoint for Mycelium's plugin-bundled Codex hooks.
#
# Codex supplies PLUGIN_ROOT for plugin hooks. Keeping that expansion in the
# bundled hook definition avoids embedding a versioned plugin-cache path into
# every initialized repository. The dispatcher also keeps globally enabled
# plugin hooks silent outside Mycelium repositories.

set -euo pipefail

# Claude Code discovers the same conventional hooks/hooks.json path as Codex.
# Initialized Mycelium projects already register the native Claude hooks in
# .claude/settings.local.json, so decline this Codex adapter when Claude
# cross-loads it. Claude Code documents and exports CLAUDE_PROJECT_DIR to every
# hook process; Codex does not.
if [[ -n "${CLAUDE_PROJECT_DIR:-}" ]]; then
  exit 0
fi

HOOK_NAME="${1:-}"
case "$HOOK_NAME" in
  mycelium-health.sh|mycelium-active-recall.sh|mycelium-auto-lint.sh|mycelium-post-action.sh|mycelium-data-tracker.sh|mycelium-activity-tracker.sh|mycelium-io-observer.sh|mycelium-data-lineage-stop.sh|mycelium-stop-check.sh)
    ;;
  *)
    printf 'Unknown Mycelium Codex hook: %s\n' "$HOOK_NAME" >&2
    exit 64
    ;;
esac

ROOT="${PLUGIN_ROOT:-}"
if [[ -z "$ROOT" ]]; then
  ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi
SCRIPT="$ROOT/skills/core/hooks/$HOOK_NAME"
if [[ ! -x "$SCRIPT" ]]; then
  printf 'Mycelium hook executable not found: %s\n' "$SCRIPT" >&2
  exit 127
fi

_RECALL_OFF=""
if [[ "$HOOK_NAME" == "mycelium-active-recall.sh" && "${MYCELIUM_ACTIVE_RECALL:-1}" != "1" ]]; then
  _RECALL_OFF=1
fi
if [[ "$HOOK_NAME" == "mycelium-auto-lint.sh" && "${MYCELIUM_AUTO_LINT:-1}" != "1" ]]; then
  exit 0
fi

INPUT=$(cat)

# Codex shows the model nothing an accepted Stop says (`systemMessage`), and
# `codex exec` shows the user nothing either, so Stop queues its auto-lint
# summary under the repository's .mycelium/stop-notices/ (stop_notices.py).
# The session's next UserPromptSubmit, which reaches this dispatcher as the
# recall hook, or the project's next SessionStart (the health hook) adds it
# to that hook's context, and the agent tells the user. It is delivered even
# where active recall is off; with nothing queued, that path stays as before:
# no Python, no git.
_NOTICE_EVENT=""
_NOTICE_SID=""
if [[ "$INPUT" =~ \"session_id\"[[:space:]]*:[[:space:]]*\"([A-Za-z0-9._-]{1,128})\" ]]; then
  _NOTICE_SID="${BASH_REMATCH[1]}"
  [[ "$_NOTICE_SID" != . && "$_NOTICE_SID" != .. ]] || _NOTICE_SID=""
fi
if [[ "$HOOK_NAME" == "mycelium-active-recall.sh" && -n "$_NOTICE_SID" ]] \
  && [[ "$INPUT" =~ \"(hook_event_name|hookEventName)\"[[:space:]]*:[[:space:]]*\"UserPromptSubmit\" ]]; then
  _NOTICE_EVENT=UserPromptSubmit
elif [[ "$HOOK_NAME" == "mycelium-health.sh" ]]; then
  _NOTICE_EVENT=SessionStart
fi
# _notice_queued_near DIR: a notice for this session sits in .mycelium/ of DIR
# or a directory above it, up to the first holding .git (a cheap pre-check;
# the delivery itself reads only the Git root's).
_notice_queued_near() {
  local dir="$1" parent=""
  [[ "$dir" == /* ]] || return 1
  while [[ -n "$dir" ]]; do
    [[ -f "$dir/.mycelium/stop-notices/$_NOTICE_SID.txt" ]] && return 0
    [[ -e "$dir/.git" || -L "$dir/.git" || "$dir" == / ]] && return 1
    parent="${dir%/*}"
    [[ -n "$parent" ]] || parent=/
    [[ "$parent" != "$dir" ]] || return 1
    dir="$parent"
  done
  return 1
}
if [[ -n "$_RECALL_OFF" ]]; then
  _NOTICE_CWD="$PWD"
  if [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
    _NOTICE_CWD="${BASH_REMATCH[1]}"
  fi
  if [[ "$_NOTICE_EVENT" != UserPromptSubmit ]] || ! _notice_queued_near "$_NOTICE_CWD"; then
    exit 0
  fi
fi
if [[ "$HOOK_NAME" == "mycelium-auto-lint.sh" ]]; then
  if [[ -z "$INPUT" ]] || ! [[ "$INPUT" =~ \.(py|[Rr])([^A-Za-z0-9_]|$) ]]; then
    exit 0
  fi
fi
if [[ "$HOOK_NAME" == "mycelium-active-recall.sh" ]]; then
  if [[ -z "$INPUT" ]]; then
    exit 0
  fi
  if [[ "$INPUT" =~ \"(hook_event_name|event|hookEventName)\"[[:space:]]*:[[:space:]]*\"PostToolUse\" ]] \
    && ! [[ "$INPUT" =~ \"(hook_event_name|event|hookEventName)\"[[:space:]]*:[[:space:]]*\"PostToolUseFailure\" ]]; then
    if ! [[ "$INPUT" =~ ([Tt]raceback|[Ee][Rr][Rr][Oo][Rr]:|[Ff][Aa][Tt][Aa][Ll]:|[Ee]xception|[Ff][Aa][Ii][Ll][Ee][Dd]|[Pp]ermission[[:space:]]+denied|[Nn]o[[:space:]]+such[[:space:]]+file|command[[:space:]]+not[[:space:]]+found|[Ss]yntax[Ee]rror|[Mm]odule[Nn]ot[Ff]ound[Ee]rror|exit=[1-9][0-9]*|exit_code=[1-9][0-9]*|\"is_error\"[[:space:]]*:[[:space:]]*true|\"exit_code\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*|\"exitCode\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*|\"returncode\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*|\"exit_status\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*) ]]; then
      _FAST_CWD="$PWD"
      _CWD_OK=1
      if [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
        _FAST_CWD="${BASH_REMATCH[1]}"
      elif [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\" ]]; then
        _CWD_OK=0
      fi
      if [[ "$_CWD_OK" == "1" ]]; then
        _CHECK_DIR="$_FAST_CWD"
        _HAS_PENDING=0
        _SID=""
        if [[ "$INPUT" =~ \"(session_id|sessionId)\"[[:space:]]*:[[:space:]]*\"([^\"]+)\" ]]; then
          _SID="${BASH_REMATCH[2]}"
        fi
        while [[ -n "$_CHECK_DIR" && "$_CHECK_DIR" != "/" ]]; do
          if [[ -e "$_CHECK_DIR/.mycelium/.pending-recovery" ]]; then
            if [[ -z "$_SID" ]] || grep -Fq "\"$_SID\"" "$_CHECK_DIR/.mycelium/.pending-recovery" 2>/dev/null; then
              _HAS_PENDING=1
              break
            fi
          fi
          if [[ -e "$_CHECK_DIR/.git" || -L "$_CHECK_DIR/.git" ]] && [[ ! -d "$_CHECK_DIR/.living" ]]; then
            break
          fi
          _NEXT_DIR="${_CHECK_DIR%/*}"
          [[ "$_NEXT_DIR" == "$_CHECK_DIR" ]] && break
          _CHECK_DIR="$_NEXT_DIR"
        done
        if [[ "$_HAS_PENDING" == "0" ]]; then
          exit 0
        fi
      fi
    fi
  fi
fi
# The recall hook's own bash fast path decides an off repository without
# Python, so a plain cwd (no escapes) is read here without starting it either,
# but only when the payload's single "cwd" key sits directly in the top
# object (one more `{` than `}` before it). Otherwise JSON decides, and a
# payload with no top-level cwd falls back to the hook's directory.
_cwd_is_top_level() {
  local prefix opens closes
  [[ "$INPUT" =~ \"cwd\".*\"cwd\" ]] && return 1
  prefix="${INPUT%%\"cwd\"*}"
  [[ "$prefix" != "$INPUT" ]] || return 1
  opens="${prefix//[^\{]/}"
  closes="${prefix//[^\}]/}"
  (( ${#opens} - ${#closes} == 1 ))
}
SESSION_CWD=""
# This decoder is the first python3 the plugin starts for every Codex hook, in
# every project. Its start is bounded (mycelium-python.sh), and the verdict
# goes to the hook in MYCELIUM__PYTHON_STATE, so a python3 that never starts
# costs one limit, not one per call. Only this dispatcher sets that variable.
unset MYCELIUM__PYTHON_STATE
CWD_DECODER='
import json, sys
try:
    value = json.load(sys.stdin)
except Exception:
    value = {}
print(value.get("cwd") or "")
'
if [[ "$HOOK_NAME" == "mycelium-active-recall.sh" ]] && _cwd_is_top_level \
  && [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
  SESSION_CWD="${BASH_REMATCH[1]}"
elif [[ -r "$ROOT/skills/core/hooks/mycelium-python.sh" ]] \
  && source "$ROOT/skills/core/hooks/mycelium-python.sh" 2>/dev/null; then
  _DECODE_STATUS=0
  SESSION_CWD=$(printf '%s' "$INPUT" \
    | mycelium__run_bounded "$(mycelium__python_start_limit)" python3 -c "$CWD_DECODER") \
    || _DECODE_STATUS=$?
  if mycelium__python_start_status "$_DECODE_STATUS"; then
    SESSION_CWD=""
  fi
  if [[ -n "${MYCELIUM__PYTHON_STATE:-}" ]]; then
    export MYCELIUM__PYTHON_STATE
  fi
else
SESSION_CWD=$(printf '%s' "$INPUT" | python3 -c "$CWD_DECODER" 2>/dev/null || true)
fi
if [[ -z "$SESSION_CWD" || ! -d "$SESSION_CWD" ]]; then
  SESSION_CWD=$(pwd)
fi

REPO_ROOT=$(git -C "$SESSION_CWD" rev-parse --show-toplevel 2>/dev/null || true)
# A refused hook still ends a subproject scope this session recorded in
# another checkout of the repository (mycelium_drop_scope_outside). It only
# removes files there; nothing is written in this checkout. Only this
# checkout's own run state, a linked worktree or submodule (`.git` is a
# file), a checkout with linked worktrees, or one inside another repository
# (a submodule cloned in place) can hold such a scope, so a plain repository
# costs a few file tests and nothing else.
_may_hold_a_scope() {
  local dir="$REPO_ROOT"
  [[ -e "$REPO_ROOT/${MYCELIUM_STATE_DIR:-.mycelium}/run/codex" \
    || -f "$REPO_ROOT/.git" || -d "$REPO_ROOT/.git/worktrees" ]] && return 0
  while [[ "$dir" == /*/* ]]; do
    dir="${dir%/*}"
    [[ -e "$dir/.git" ]] && return 0
  done
  return 1
}

_drop_scope_elsewhere() {
  if [[ -n "$REPO_ROOT" && ( "$HOOK_NAME" == mycelium-health.sh \
    || "$HOOK_NAME" == mycelium-stop-check.sh ) ]] && _may_hold_a_scope; then
    (
      INPUT="$INPUT"
      export MYCELIUM_HOOK_HOST=codex
      # shellcheck source=/dev/null
      source "$ROOT/skills/core/hooks/mycelium-hook-lib.sh"
      HOST_SESSION_ID=$(mycelium_json_get_optional_string 'session_id' INPUT) || exit 0
      STATE_DIR="" mycelium_drop_scope_outside "$REPO_ROOT" "$SESSION_CWD"
    ) >/dev/null 2>&1 || true
  fi
}

if [[ -n "$REPO_ROOT" && -L "$REPO_ROOT/.living" && -d "$REPO_ROOT/.living" \
  && "$HOOK_NAME" == mycelium-health.sh ]]; then
  # The opt-in itself is a symlink to a directory: refuse as before (nothing
  # behind it is read or written), but say why at session start instead of
  # going silent. A dangling or non-directory link is not an opt-in at all,
  # so the plugin stays silent there as it does outside Mycelium repos.
  REASON='.living is itself a symlink. Mycelium does not keep lifecycle state in a tree that holds symlinks, so session tracking is off until it is removed or moved out of .living/.'
  printf 'Mycelium: lifecycle tracking is off: %s\n' "$REASON" >&2
  printf '{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "MYCELIUM WARNING: Session lifecycle tracking is off for this session: %s"}}\n' "$REASON"
  _drop_scope_elsewhere
  exit 0
fi
if [[ -z "$REPO_ROOT" || -L "$REPO_ROOT/.living" || ! -d "$REPO_ROOT/.living" ]]; then
  _drop_scope_elsewhere
  exit 0
fi

export MYCELIUM_HOOK_HOST=codex
export MYCELIUM_PLUGIN_ROOT="$ROOT"
cd "$REPO_ROOT"
# _notice_pending: REPO_ROOT holds a notice _NOTICE_EVENT delivers (the
# session's own; at SessionStart any session's). stop_notices.py checks again
# what it reads (owner, file type, size) before it uses or removes anything.
_notice_pending() {
  local dir="$REPO_ROOT/.mycelium/stop-notices"
  [[ -n "$_NOTICE_EVENT" && -n "$_NOTICE_SID" ]] || return 1
  [[ -d "$REPO_ROOT/.mycelium" && ! -L "$REPO_ROOT/.mycelium" && -d "$dir" && ! -L "$dir" ]] || return 1
  if [[ "$_NOTICE_EVENT" != SessionStart ]]; then
    [[ -f "$dir/$_NOTICE_SID.txt" && ! -L "$dir/$_NOTICE_SID.txt" ]]
    return
  fi
  # Only the quoted directory is literal here: a path such as "Project [2024]"
  # must not be read as a pattern.
  local file="" name=""
  for file in "$dir"/*.txt; do
    name="${file##*/}"
    [[ -f "$file" && ! -L "$file" && -O "$file" ]] || continue
    [[ "$name" =~ ^[A-Za-z0-9._-]{1,128}\.txt$ ]] && return 0
  done
  return 1
}
if [[ "${MYCELIUM__PYTHON_STATE:-}" != stalled ]] && _notice_pending; then
  _HOOK_OUT=""
  _HOOK_STATUS=0
  if [[ -z "$_RECALL_OFF" ]]; then
    _HOOK_OUT=$(printf '%s' "$INPUT" | "$SCRIPT") || _HOOK_STATUS=$?
  fi
  if (( _HOOK_STATUS != 0 )); then
    [[ -z "$_HOOK_OUT" ]] || printf '%s\n' "$_HOOK_OUT"
    exit "$_HOOK_STATUS"
  fi
  # The helper answers with the hook's output, with or without the notices.
  # Exactly one of its answer and the unchanged output is written: a helper
  # killed after it answered must not add a second JSON document.
  _DELIVER=(python3 -I "$ROOT/skills/core/scripts/stop_notices.py" deliver
    --root "$REPO_ROOT" --session-id "$_NOTICE_SID" --event "$_NOTICE_EVENT")
  if ! declare -F mycelium__run_bounded >/dev/null \
    && [[ -r "$ROOT/skills/core/hooks/mycelium-python.sh" ]]; then
    # shellcheck source=/dev/null
    source "$ROOT/skills/core/hooks/mycelium-python.sh" 2>/dev/null || true
  fi
  if declare -F mycelium__run_bounded >/dev/null; then
    _DELIVER=(mycelium__run_bounded "$(mycelium__python_start_limit)" "${_DELIVER[@]}")
  fi
  _DELIVERED=""
  if _DELIVERED=$(printf '%s' "$_HOOK_OUT" | "${_DELIVER[@]}") && [[ -n "$_DELIVERED" ]]; then
    printf '%s\n' "$_DELIVERED"
  elif [[ -n "$_HOOK_OUT" ]]; then
    printf '%s\n' "$_HOOK_OUT"
  fi
  exit 0
fi
if [[ -n "$_RECALL_OFF" ]]; then
  exit 0
fi
printf '%s' "$INPUT" | "$SCRIPT"
