#!/usr/bin/env bash
# mycelium-active-recall.sh — Live active-recall hook (off by default; opt in per repo)
#
# Handles UserPromptSubmit, PreToolUse, PostToolUse (errors & exact-command
# crash recovery), PostToolUseFailure, and Stop. Always fails open (exit 0),
# emits no permissionDecision or Stop block, exits in pure bash without
# spawning Python when MYCELIUM_ACTIVE_RECALL=0, in a repository that has not
# opted in (no .living/active-recall.json and MYCELIUM_ACTIVE_RECALL unset) or
# recorded an opt-out there, or on clean passing PostToolUse
# calls when no crash recovery is pending, and records a bounded error
# breadcrumb to .mycelium/last-recall-error.log on unexpected crashes.

set -uo pipefail

if [[ "${MYCELIUM_ACTIVE_RECALL:-1}" != "1" ]]; then
  exit 0
fi

INPUT=$(cat)
if [[ -z "$INPUT" ]]; then
  exit 0
fi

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
    # A nested git checkout inside a Mycelium repository (a vendored tool, a submodule)
    # does not end the search for this session's sentinel: the router continues the
    # session in the enclosing repository that holds its state.
    if [[ -z "$sid" ]] && [[ -e "$dir/.git" || -L "$dir/.git" ]] && [[ ! -d "$dir/.living" ]]; then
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

# Active recall is off by default. A repository that has not opted in (no
# `.living/active-recall.json`, which `active_recall.py install-hooks` writes,
# and MYCELIUM_ACTIVE_RECALL unset) or that recorded an opt-out (as
# `uninstall-hooks` writes it) gets nothing, without starting Python. Codex and
# Antigravity run this hook from the plugin, so a repository cannot unregister
# it there. The walk mirrors the Python router's (payload cwd, else $PWD;
# nearest real .living/, stopping at .git), and the router checks the same
# file, so this only saves the start.
#
# Returns 0 (skip) for a file whose text, whitespace removed, is exactly
# `{"active_recall":false}`, read at most 4 KB, and, unless
# MYCELIUM_ACTIVE_RECALL=1, when no settings file is found. Anything else
# (true, other keys, escapes, a link, a directory, a larger file, a start
# with a `.` or `..` component) returns 1 and the router decides. A relative start is taken against $PWD, as the router takes it, and
# the walk stops when a parent no longer changes, so it always ends.
_repo_opted_out() {
  local dir="$1"
  local parent=""
  local cfg=""
  local text=""
  local absent=1
  [[ "${MYCELIUM_ACTIVE_RECALL:-}" == "1" ]] && absent=0
  [[ -n "$dir" ]] || return 1
  [[ "$dir" == /* ]] || dir="$PWD/$dir"
  # A `.` or `..` component is left to the router, which normalizes it first;
  # walking it literally could stop at a different .living/ than the router's.
  case "/$dir/" in
    */./*|*/../*) return 1 ;;
  esac
  while [[ "$dir" == */ && "$dir" != "/" ]]; do
    dir="${dir%/}"
  done
  while [[ -n "$dir" ]]; do
    if [[ -L "$dir/.living" ]]; then
      return 1
    fi
    if [[ -d "$dir/.living" ]]; then
      cfg="$dir/.living/active-recall.json"
      if [[ ! -e "$cfg" && ! -L "$cfg" ]]; then
        (( absent )) && return 0
        return 1
      fi
      [[ -f "$cfg" && ! -L "$cfg" ]] || return 1
      IFS= read -r -d '' -n 4097 text < "$cfg" 2>/dev/null || true
      (( ${#text} <= 4096 )) || return 1
      text="${text//[[:space:]]/}"
      [[ "$text" == '{"active_recall":false}' ]] && return 0
      return 1
    fi
    if [[ -e "$dir/.git" || -L "$dir/.git" ]]; then
      return 1
    fi
    [[ "$dir" == "/" ]] && return 1
    parent="${dir%/*}"
    [[ -n "$parent" ]] || parent="/"
    [[ "$parent" != "$dir" ]] || return 1
    dir="$parent"
  done
  return 1
}
# _cwd_is_top_level: the payload's only "cwd" key sits directly in the top
# object (one more `{` than `}` before it). A nested one, alone or beside a
# top-level one, is left to the router, which reads the top-level field or
# falls back to the hook's directory.
_cwd_is_top_level() {
  local prefix opens closes
  [[ "$INPUT" =~ \"cwd\".*\"cwd\" ]] && return 1
  prefix="${INPUT%%\"cwd\"*}"
  [[ "$prefix" != "$INPUT" ]] || return 1
  opens="${prefix//[^\{]/}"
  closes="${prefix//[^\}]/}"
  (( ${#opens} - ${#closes} == 1 ))
}
if [[ "$INPUT" =~ \"cwd\" ]] && ! _cwd_is_top_level; then
  :
elif [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
  if [[ -d "${BASH_REMATCH[1]}" ]] && _repo_opted_out "${BASH_REMATCH[1]}"; then
    exit 0
  fi
elif ! [[ "$INPUT" =~ \"cwd\" ]] && _repo_opted_out "$PWD"; then
  exit 0
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROUTER="$HERE/../scripts/active_recall.py"
if [[ ! -f "$ROUTER" ]]; then
  exit 0
fi
# Claude Code registers this hook with a 15 s timeout (init_repo.py), which
# also bounds a python3 that never starts. Codex has no such limit, and the
# router does real work, so there a bare start is bounded first unless the
# dispatcher already decoded the payload (mycelium-python.sh).
if [[ "${MYCELIUM_HOOK_HOST:-}" == codex ]]; then
  # shellcheck source=/dev/null
  if source "$HERE/mycelium-python.sh" 2>/dev/null && mycelium_python_stalled; then
    exit 0
  fi
fi

_ERR_FILE=$(mktemp "${TMPDIR:-/tmp}/mycelium-recall-err.XXXXXX" 2>/dev/null || true)
_RC=0
if [[ "${MYCELIUM_ACTIVE_RECALL_DEBUG:-0}" == "1" ]]; then
  printf '%s' "$INPUT" | python3 -I "$ROUTER" hook || _RC=$?
else
  printf '%s' "$INPUT" | python3 -I "$ROUTER" hook 2>"${_ERR_FILE:-/dev/null}" || _RC=$?
fi

if [[ "$_RC" -ne 0 ]] || [[ -n "$_ERR_FILE" && -s "$_ERR_FILE" ]]; then
  if ! declare -F mycelium_find_repo_root_with_mycelium >/dev/null 2>&1 && [[ -f "$HERE/mycelium-hook-lib.sh" ]]; then
    source "$HERE/mycelium-hook-lib.sh" 2>/dev/null || true
  fi
  _LOG_ROOT=""
  if declare -F mycelium_find_repo_root_with_mycelium >/dev/null 2>&1; then
    if _LOG_ROOT=$(mycelium_find_repo_root_with_mycelium "$PWD"); then
      :
    elif [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
      _LOG_ROOT=$(mycelium_find_repo_root_with_mycelium "${BASH_REMATCH[1]}" || true)
    fi
  else
    for _CAND in "$PWD" "$([[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]] && printf '%s' "${BASH_REMATCH[1]}")"; do
      if [[ -n "$_CAND" && -d "$_CAND/.living" && ! -L "$_CAND/.living" && -d "$_CAND/.mycelium" && ! -L "$_CAND/.mycelium" ]]; then
        _LOG_ROOT="$_CAND"
        break
      fi
    done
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
