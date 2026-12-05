#!/usr/bin/env bash
# mycelium-active-recall.sh — Live active-recall hook (on by default for repo memory)
#
# Handles UserPromptSubmit, PreToolUse, PostToolUse (errors & exact-command
# crash recovery), PostToolUseFailure, and Stop. Always fails open (exit 0),
# emits no permissionDecision or Stop block, exits in pure bash without
# spawning Python when MYCELIUM_ACTIVE_RECALL=0 or on clean passing
# PostToolUse calls when no crash recovery is pending, and records a bounded
# error breadcrumb to .mycelium/last-recall-error.log on unexpected crashes.

set -uo pipefail

if [[ "${MYCELIUM_ACTIVE_RECALL:-1}" != "1" ]]; then
  exit 0
fi

INPUT=$(cat)
if [[ -z "$INPUT" ]]; then
  exit 0
fi

_find_repo_root_with_mycelium() {
  local dir="$1"
  local parent=""
  local home_dir="${HOME:-}"
  while [[ "$dir" == */ && "$dir" != "/" ]]; do
    dir="${dir%/}"
  done
  while [[ "$home_dir" == */ && "$home_dir" != "/" ]]; do
    home_dir="${home_dir%/}"
  done
  while [[ -n "$dir" && "$dir" != "/" && "$dir" != "$home_dir" ]]; do
    if [[ -d "$dir/.living" && ! -L "$dir/.living" ]]; then
      if [[ -d "$dir/.mycelium" && ! -L "$dir/.mycelium" ]]; then
        printf '%s' "$dir"
        return 0
      fi
      return 1
    fi
    if [[ -e "$dir/.git" || -L "$dir/.git" ]]; then
      return 1
    fi
    parent="${dir%/*}"
    if [[ "$parent" == "$dir" ]]; then
      break
    fi
    dir="$parent"
  done
  return 1
}

_extract_session_id() {
  if [[ "$INPUT" =~ \"(session_id|sessionId)\"[[:space:]]*:[[:space:]]*\"([^\"]+)\" ]]; then
    printf '%s' "${BASH_REMATCH[2]}"
  fi
}

_has_pending_recovery() {
  local dir="$1"
  local sid="${2:-}"
  local parent=""
  local home_dir="${HOME:-}"
  while [[ "$dir" == */ && "$dir" != "/" ]]; do
    dir="${dir%/}"
  done
  while [[ "$home_dir" == */ && "$home_dir" != "/" ]]; do
    home_dir="${home_dir%/}"
  done
  while [[ -n "$dir" && "$dir" != "/" && "$dir" != "$home_dir" ]]; do
    if [[ -e "$dir/.mycelium/.pending-recovery" ]]; then
      if [[ -n "$sid" ]]; then
        grep -Fq "\"$sid\"" "$dir/.mycelium/.pending-recovery" 2>/dev/null && return 0
      else
        return 0
      fi
    fi
    if [[ -e "$dir/.git" || -L "$dir/.git" ]] && [[ ! -d "$dir/.living" ]]; then
      break
    fi
    parent="${dir%/*}"
    if [[ "$parent" == "$dir" ]]; then
      break
    fi
    dir="$parent"
  done
  return 1
}

# Zero-Python fast-path for clean passing PostToolUse calls:
# Avoid spawning Python on routine non-failing tool completions unless
# an error-recovery sentinel (.mycelium/.pending-recovery) is active.
if [[ "$INPUT" =~ \"(hook_event_name|event|hookEventName)\"[[:space:]]*:[[:space:]]*\"PostToolUse\" ]] \
  && ! [[ "$INPUT" =~ \"(hook_event_name|event|hookEventName)\"[[:space:]]*:[[:space:]]*\"PostToolUseFailure\" ]]; then
  if ! [[ "$INPUT" =~ ([Tt]raceback|[Ee][Rr][Rr][Oo][Rr]:|[Ff][Aa][Tt][Aa][Ll]:|[Ee]xception|[Ff][Aa][Ii][Ll][Ee][Dd]|[Pp]ermission[[:space:]]+denied|[Nn]o[[:space:]]+such[[:space:]]+file|command[[:space:]]+not[[:space:]]+found|[Ss]yntax[Ee]rror|[Mm]odule[Nn]ot[Ff]ound[Ee]rror|exit=[1-9][0-9]*|exit_code=[1-9][0-9]*|\"is_error\"[[:space:]]*:[[:space:]]*true|\"exit_code\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*|\"exitCode\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*|\"returncode\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*|\"exit_status\"[[:space:]]*:[[:space:]]*-?[1-9][0-9]*) ]]; then
    _SID=$(_extract_session_id)
    _pending=0
    if _has_pending_recovery "$PWD" "$_SID"; then
      _pending=1
    elif [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
      if _has_pending_recovery "${BASH_REMATCH[1]}" "$_SID"; then
        _pending=1
      fi
    fi
    if [[ "$_pending" == "0" ]]; then
      exit 0
    fi
  fi
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROUTER="$HERE/../scripts/active_recall.py"
if [[ ! -f "$ROUTER" ]]; then
  exit 0
fi

_ERR_FILE=$(mktemp "${TMPDIR:-/tmp}/mycelium-recall-err.XXXXXX" 2>/dev/null || true)
_RC=0
if [[ "${MYCELIUM_ACTIVE_RECALL_DEBUG:-0}" == "1" ]]; then
  printf '%s' "$INPUT" | python3 -I "$ROUTER" hook || _RC=$?
else
  printf '%s' "$INPUT" | python3 -I "$ROUTER" hook 2>"${_ERR_FILE:-/dev/null}" || _RC=$?
fi

if [[ "$_RC" -ne 0 ]] || [[ -n "$_ERR_FILE" && -s "$_ERR_FILE" ]]; then
  _LOG_ROOT=""
  if _LOG_ROOT=$(_find_repo_root_with_mycelium "$PWD"); then
    :
  elif [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
    _LOG_ROOT=$(_find_repo_root_with_mycelium "${BASH_REMATCH[1]}" || true)
  fi
  if [[ -n "$_LOG_ROOT" ]]; then
    _LOG_PATH="$_LOG_ROOT/.mycelium/last-recall-error.log"
    if [[ ! -L "$_LOG_PATH" ]]; then
      {
        printf '[%s] rc=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)" "$_RC"
        if [[ -n "$_ERR_FILE" && -s "$_ERR_FILE" ]]; then
          tail -c 1800 "$_ERR_FILE" 2>/dev/null || true
          printf '\n'
        fi
      } > "$_LOG_PATH" 2>/dev/null || true
    fi
  fi
fi

if [[ -n "$_ERR_FILE" ]]; then
  rm -f "$_ERR_FILE" 2>/dev/null || true
fi

exit 0
