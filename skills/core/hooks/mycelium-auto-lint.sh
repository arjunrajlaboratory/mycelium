#!/usr/bin/env bash
# mycelium-auto-lint.sh — Diff-scoped auto-scilintr PostToolUse hook (Pillar B)
#
# Runs scilintr on PostToolUse file edits for .py / .R / .r analysis files.
# Always fails open (exit 0), exits in pure bash without spawning Python when
# MYCELIUM_AUTO_LINT != 1, when stdin is empty or mentions no .py/.R/.r file,
# or on obvious non-analysis single-file Edit/Write/NotebookEdit targets.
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

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LINTER="$HERE/../scripts/auto_lint.py"
if [[ ! -f "$LINTER" ]]; then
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
