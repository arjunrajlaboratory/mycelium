#!/usr/bin/env bash
# mycelium-auto-lint.sh — Diff-scoped auto-scilintr PostToolUse hook (Pillar B)
#
# Runs scilintr on PostToolUse file edits for .py / .R / .r analysis files.
# Always fails open (exit 0), exits in pure bash without spawning Python when
# MYCELIUM_AUTO_LINT != 1, when stdin is empty or mentions no .py/.R/.r file,
# on obvious non-analysis single-file Edit/Write/NotebookEdit targets, or when
# the repository has certainly not opted in via .living/linters.json.
# Logs unexpected crashes to .mycelium/last-lint-error.log (symlink-safe).

set -uo pipefail

if [[ "${MYCELIUM_AUTO_LINT:-1}" != "1" ]]; then
  exit 0
fi

INPUT=$(cat)
if [[ -z "$INPUT" ]]; then
  exit 0
fi

# Zero-Python fast-path: skip payloads that mention no .py, .R, or .r file.
if ! [[ "$INPUT" =~ \.(py|[Rr])([^A-Za-z0-9_]|$) ]]; then
  exit 0
fi

# Conservative pure-bash skip for single-file Edit/Write/NotebookEdit on
# excluded filenames or repo-relative directories (never skips apply_patch or
# MultiEdit, and never matches generic segments against unstripped host paths).
if [[ "$INPUT" =~ \"(tool_name|toolName)\"[[:space:]]*:[[:space:]]*\"(Edit|Write|NotebookEdit)\" ]]; then
  if [[ "$INPUT" =~ \"(file_path|notebook_path)\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
    _FAST_PATH="${BASH_REMATCH[2]}"
    while [[ "$_FAST_PATH" == ./* ]]; do
      _FAST_PATH="${_FAST_PATH#./}"
    done
    _FAST_BASE="${_FAST_PATH##*/}"
    _FAST_REL=""
    if [[ "$_FAST_PATH" != /* ]]; then
      _FAST_REL="$_FAST_PATH"
    else
      _FAST_CWD="$PWD"
      if [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]+)\" ]]; then
        _FAST_CWD="${BASH_REMATCH[1]}"
      fi
      while [[ "$_FAST_CWD" == */ && "$_FAST_CWD" != "/" ]]; do
        _FAST_CWD="${_FAST_CWD%/}"
      done
      if [[ "$_FAST_CWD" != "/" && "$_FAST_PATH" == "$_FAST_CWD/"* ]]; then
        _FAST_REL="${_FAST_PATH#$_FAST_CWD/}"
      fi
    fi
    if [[ -n "$_FAST_REL" ]]; then
      case "/$_FAST_REL" in
        */.living/*|*/.mycelium/*|*/.git/*|*/.claude/*|*/.codex/*|*/.agents/*|*/_agents/*|*/.agent/*|*/skills/*|*/docs/*|*/tools/*|*/tests/*|*/test/*|*/__pycache__/*|*/site-packages/*)
          exit 0
          ;;
      esac
    fi
    case "$_FAST_BASE" in
      conftest.py|setup.py|test_*.py|*_test.py|test-*.R|test_*.R|test-*.r|test_*.r)
        exit 0
        ;;
    esac
  fi
fi

# Zero-Python opt-in pre-check. On Codex and Antigravity this hook runs in every
# repository the user opens; one that has not opted in via .living/linters.json
# must not pay for a Python start per edit. Find the repository root as
# auto_lint.py does (payload cwd when it is a directory, else the process
# directory; physical path; nearest non-symlink .living/, stopping at .git) and
# exit only when the answer is certainly "not opted in". Anything this cannot
# read exactly (escaped JSON, an ambiguous cwd) goes to Python, which decides.
_optin_root() {
  local dir="$PWD" cand
  if [[ "$INPUT" =~ \"cwd\"[[:space:]]*: ]]; then
    if [[ "$INPUT" =~ \"cwd\"[[:space:]]*:.*\"cwd\"[[:space:]]*: ]]; then
      return 2
    fi
    if ! [[ "$INPUT" =~ \"cwd\"[[:space:]]*:[[:space:]]*\"([^\"\\]*)\" ]]; then
      return 2
    fi
    cand="${BASH_REMATCH[1]}"
    if [[ -n "$cand" ]] && [[ -e "$cand" || -L "$cand" ]]; then
      [[ -d "$cand" ]] || return 2
      dir="$cand"
    fi
  fi
  dir=$(CDPATH='' cd -- "$dir" 2>/dev/null && pwd -P) || return 2
  while :; do
    if [[ -L "$dir/.living" ]]; then
      return 1
    fi
    if [[ -d "$dir/.living" ]]; then
      printf '%s' "$dir"
      return 0
    fi
    if [[ -e "$dir/.git" || -L "$dir/.git" ]]; then
      return 1
    fi
    if [[ -z "$dir" || "$dir" == "/" ]]; then
      return 1
    fi
    dir="${dir%/*}"
    [[ -n "$dir" ]] || dir="/"
  done
}
# 0: certainly no linter enabled; 1: defer to Python. Bytes, not characters.
_optin_disabled() {
  local LC_ALL=C text
  { text=$(<"$1"); } 2>/dev/null || return 1
  [[ "$text" == *\\* ]] && return 1
  [[ "$text" =~ \"scilintr(-r)?\"[[:space:]]*:[[:space:]]*true ]] && return 1
  return 0
}
_OPTIN_RC=0
_OPTIN_ROOT=$(_optin_root) || _OPTIN_RC=$?
if [[ "$_OPTIN_RC" -eq 1 ]]; then
  exit 0  # not in a Mycelium repository
fi
if [[ "$_OPTIN_RC" -eq 0 ]]; then
  [[ "$_OPTIN_ROOT" == "/" ]] && _OPTIN_ROOT=""
  _LINTERS_JSON="$_OPTIN_ROOT/.living/linters.json"
  if [[ ! -e "$_LINTERS_JSON" && ! -L "$_LINTERS_JSON" ]]; then
    exit 0  # undecided: auto-lint stays off
  fi
  if [[ -f "$_LINTERS_JSON" && ! -L "$_LINTERS_JSON" ]] && _optin_disabled "$_LINTERS_JSON"; then
    exit 0  # no linter enabled
  fi
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LINTER="$HERE/../scripts/auto_lint.py"
if [[ ! -f "$LINTER" ]]; then
  exit 0
fi
# The first python3 this hook starts does real work, so a bare start is
# bounded first (mycelium-python.sh).
# shellcheck source=/dev/null
if source "$HERE/mycelium-python.sh" 2>/dev/null && mycelium_python_stalled; then
  exit 0
fi

_ERR_FILE=$(mktemp "${TMPDIR:-/tmp}/mycelium-lint-err.XXXXXX" 2>/dev/null || true)
_RC=0
if [[ "${MYCELIUM_AUTO_LINT_DEBUG:-0}" == "1" ]]; then
  printf '%s' "$INPUT" | python3 -I "$LINTER" hook || _RC=$?
else
  printf '%s' "$INPUT" | python3 -I "$LINTER" hook 2>"${_ERR_FILE:-/dev/null}" || _RC=$?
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
    _LOG_PATH="$_LOG_ROOT/.mycelium/last-lint-error.log"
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
