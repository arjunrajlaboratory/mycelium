#!/bin/bash
# mycelium-python.sh — Discover a Python 3.11+ interpreter safely at runtime.
#
# Preserves venv launcher symlinks (never resolves away sys.prefix), refuses
# relative or traversal paths, probes version in isolated mode (-I -S) from /,
# and checks standard GUI fallback directories when launched with a minimal PATH.
#
# If MYCELIUM_PYTHON is set, only that exact interpreter is validated (no
# silent fallback to another installation).

mycelium__is_safe_abs_path() {
  local candidate="$1"
  case "$candidate" in
    /*) ;;
    *) return 1 ;;
  esac
  case "/$candidate/" in
    */../*|*/./*) return 1 ;;
  esac
  return 0
}

mycelium__probe_python_311() {
  local candidate="$1"
  mycelium__is_safe_abs_path "$candidate" || return 1
  [[ -f "$candidate" && -x "$candidate" ]] || return 1
  local resolved
  resolved="$(cd / && "$candidate" -I -S -c 'import sys; sys.exit(1) if sys.version_info < (3, 11) else print(sys.executable)' 2>/dev/null)" || return 1
  mycelium__is_safe_abs_path "$resolved" || return 1
  [[ -f "$resolved" && -x "$resolved" ]] || return 1
  printf '%s\n' "$resolved"
}

mycelium_resolve_python() {
  local override="${MYCELIUM_PYTHON:-}"
  local resolved
  if [[ -n "$override" ]]; then
    if resolved="$(mycelium__probe_python_311 "$override")"; then
      printf '%s\n' "$resolved"
      return 0
    fi
    printf 'Mycelium Antigravity: MYCELIUM_PYTHON (%s) is not an executable Python 3.11+ interpreter.\n' "$override" >&2
    return 1
  fi

  local seen=$'\n'
  local names=(python3 python3.14 python3.13 python3.12 python3.11)
  local dirs=()
  local raw_dirs=()
  local dir
  IFS=':' read -r -a raw_dirs <<< "${PATH:-}"
  for dir in "${raw_dirs[@]}"; do
    [[ -n "$dir" ]] || continue
    mycelium__is_safe_abs_path "$dir" || continue
    dirs+=("${dir%/}")
  done

  local name candidate
  for name in "${names[@]}"; do
    for dir in "${dirs[@]}"; do
      candidate="${dir}/${name}"
      case "$seen" in
        *$'\n'"$candidate"$'\n'*) continue ;;
      esac
      seen="${seen}${candidate}"$'\n'
      if resolved="$(mycelium__probe_python_311 "$candidate")"; then
        printf '%s\n' "$resolved"
        return 0
      fi
    done
  done

  local fallback_dirs=(/opt/homebrew/bin /usr/local/bin /usr/bin)
  if [[ -n "${HOME:-}" ]] && mycelium__is_safe_abs_path "${HOME%/}"; then
    fallback_dirs+=("${HOME%/}/.local/bin")
  fi

  for dir in "${fallback_dirs[@]}"; do
    for name in "${names[@]}"; do
      candidate="${dir}/${name}"
      case "$seen" in
        *$'\n'"$candidate"$'\n'*) continue ;;
      esac
      seen="${seen}${candidate}"$'\n'
      if resolved="$(mycelium__probe_python_311 "$candidate")"; then
        printf '%s\n' "$resolved"
        return 0
      fi
    done
  done

  if [[ -n "${HOME:-}" ]] && mycelium__is_safe_abs_path "${HOME%/}"; then
    candidate="${HOME%/}/.pyenv/shims/python3"
    case "$seen" in
      *$'\n'"$candidate"$'\n'*) ;;
      *)
        if resolved="$(mycelium__probe_python_311 "$candidate")"; then
          printf '%s\n' "$resolved"
          return 0
        fi
        ;;
    esac
  fi

  printf 'Mycelium Antigravity: Python 3.11 or newer is required; install Python 3.11+ or set MYCELIUM_PYTHON.\n' >&2
  return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  mycelium_resolve_python
fi
