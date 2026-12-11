#!/bin/bash
# mycelium-python.sh — Discover a Python 3.11+ interpreter safely at runtime.
#
# Preserves venv launcher symlinks (never resolves away sys.prefix), refuses
# relative or traversal paths, probes version in isolated mode (-I -S) from /,
# and checks standard GUI fallback directories when launched with a minimal PATH.
#
# If MYCELIUM_PYTHON is set, only that exact interpreter is validated (no
# silent fallback to another installation).
#
# Discovery is time-bounded so a hook can never stall on it. Each probe is
# killed after MYCELIUM__PYTHON_PROBE_SECONDS (default 3), together with
# everything it started, and the candidate is skipped. The PATH and fallback
# search stops after MYCELIUM__PYTHON_SEARCH_SECONDS (default 10) and then fails
# exactly as when nothing is found. Both knobs are internal (tests shrink them)
# and accept whole seconds from 1 to 99; any other value means the default.
# Known limit: a stat or exec stuck in uninterruptible I/O (a hard-mounted dead
# network share) ignores SIGKILL, so no shell-level bound can end that probe.
# If no system sleep exists (/bin, /usr/bin, or NixOS's system profile), probes
# run unbounded, as they did before.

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

mycelium__limit_seconds() {
  case "$1" in
    [1-9]|[1-9][0-9]) printf '%s\n' "$1" ;;
    *) printf '%s\n' "$2" ;;
  esac
}

# Runs "$1" -I -S -c ... from / with stdin closed, for at most "$2" seconds.
# The probe runs as its own process group (set -m). Its leader starts a system
# timer, then the candidate inside a wrapper that SIGKILLs the timer as soon as
# the candidate exits, and waits for the timer. Unless the wrapper killed it
# (the timer ran out, or could not run at all), the leader kills the whole
# group (kill 0): that reaches a shim's children too, which
# would otherwise hold the output pipe open. If the timer was killed, the
# candidate finished in time and the leader reaps the wrapper. Every process is
# the leader's own child, so a healthy probe leaves no zombie even where PID 1
# never reaps, and no signal handshake can be lost. If the caller is killed
# first (the PreToolUse wrapper's watchdog SIGKILLs its own group, which does
# not contain the probe's group), a hanging candidate still dies when the
# timer runs out. The function body is a subshell, so set -m, cd and its
# stderr never leak.
#
# The group is a background group, so when the hook has a controlling terminal
# a member that touches it would stop the whole group. The leader therefore
# ignores TTIN, TTOU and TSTP before it forks anything, and its children
# inherit that, so a terminal read fails (EIO) instead of stopping. The timer
# is a system sleep, never one found through PATH.
#
# Known limits, all needing a shim that leaves processes behind: a helper that
# moves to another process group (setsid, or setpgid as `set -m` does) while
# holding stdout keeps the probe waiting until it exits; a child a shim leaves
# running is killed by the final group kill below, which does not run if the
# caller is killed after the candidate succeeded but before that kill, and such
# a killed child is reparented, so a PID 1 that never reaps keeps its zombie.
mycelium__run_bounded_probe() (
  candidate="$1"
  limit="$2"
  # Job control can report a harmless setpgid race on stderr.
  exec 2>/dev/null
  cd / || exit 1
  # Only a system timer: any PATH directory may belong to the workspace.
  timer=""
  for t in /bin/sleep /usr/bin/sleep /run/current-system/sw/bin/sleep; do
    if [[ -x "$t" ]]; then
      timer="$t"
      break
    fi
  done
  set -m
  (
    trap '' TTIN TTOU TSTP
    if [[ -z "$timer" ]]; then
      exec "$candidate" -I -S -c 'import sys; sys.exit(1) if sys.version_info < (3, 11) else print(sys.executable)' </dev/null
    fi
    "$timer" "$limit" </dev/null >/dev/null &
    nap=$!
    (
      "$candidate" -I -S -c 'import sys; sys.exit(1) if sys.version_info < (3, 11) else print(sys.executable)' </dev/null
      status=$?
      kill -KILL "$nap"
      exit "$status"
    ) &
    probe=$!
    # Only the wrapper's SIGKILL (137) means the candidate finished. 0 means
    # time ran out; any other status means the timer itself failed to run,
    # and an unbounded probe is not allowed either way.
    wait "$nap"
    if [[ $? -ne 137 ]]; then
      kill -KILL 0
    fi
    wait "$probe"
  ) &
  pid=$!
  set +m
  wait "$pid"
  status=$?
  kill -KILL -- "-$pid"
  exit "$status"
)

mycelium__probe_python_311() {
  local candidate="$1"
  local limit="${2:-3}"
  mycelium__is_safe_abs_path "$candidate" || return 1
  [[ -f "$candidate" && -x "$candidate" ]] || return 1
  local resolved
  resolved="$(mycelium__run_bounded_probe "$candidate" "$limit")" || return 1
  mycelium__is_safe_abs_path "$resolved" || return 1
  [[ -f "$resolved" && -x "$resolved" ]] || return 1
  printf '%s\n' "$resolved"
}

mycelium_resolve_python() {
  local override="${MYCELIUM_PYTHON:-}"
  local resolved
  local probe_limit search_budget
  probe_limit="$(mycelium__limit_seconds "${MYCELIUM__PYTHON_PROBE_SECONDS:-}" 3)"
  search_budget="$(mycelium__limit_seconds "${MYCELIUM__PYTHON_SEARCH_SECONDS:-}" 10)"
  if [[ -n "$override" ]]; then
    if resolved="$(mycelium__probe_python_311 "$override" "$probe_limit")"; then
      printf '%s\n' "$resolved"
      return 0
    fi
    printf 'Mycelium Antigravity: MYCELIUM_PYTHON (%s) is not an executable Python 3.11+ interpreter.\n' "$override" >&2
    return 1
  fi

  # Collect candidates first, in the same order as before: each name across
  # PATH, then the GUI fallback directories, then the pyenv shim.
  local seen=$'\n'
  local candidates=()
  local names=(python3 python3.14 python3.13 python3.12 python3.11)
  local dirs=()
  local raw_dirs=()
  local dir name candidate
  IFS=':' read -r -a raw_dirs <<< "${PATH:-}"
  for dir in "${raw_dirs[@]}"; do
    [[ -n "$dir" ]] || continue
    mycelium__is_safe_abs_path "$dir" || continue
    dirs+=("${dir%/}")
  done
  for name in "${names[@]}"; do
    for dir in "${dirs[@]}"; do
      candidates+=("${dir}/${name}")
    done
  done

  local fallback_dirs=(/opt/homebrew/bin /usr/local/bin /usr/bin)
  if [[ -n "${HOME:-}" ]] && mycelium__is_safe_abs_path "${HOME%/}"; then
    fallback_dirs+=("${HOME%/}/.local/bin")
  fi
  for dir in "${fallback_dirs[@]}"; do
    for name in "${names[@]}"; do
      candidates+=("${dir}/${name}")
    done
  done
  if [[ -n "${HOME:-}" ]] && mycelium__is_safe_abs_path "${HOME%/}"; then
    candidates+=("${HOME%/}/.pyenv/shims/python3")
  fi

  # Bash's SECONDS counts whole seconds, so the search can overrun the budget
  # by under a second. Each probe gets the smaller of its own limit and the
  # time left.
  local started="$SECONDS"
  local remaining limit
  for candidate in "${candidates[@]}"; do
    case "$seen" in
      *$'\n'"$candidate"$'\n'*) continue ;;
    esac
    seen="${seen}${candidate}"$'\n'
    mycelium__is_safe_abs_path "$candidate" || continue
    [[ -f "$candidate" && -x "$candidate" ]] || continue
    remaining=$(( search_budget - (SECONDS - started) ))
    if (( remaining <= 0 )); then
      printf 'Mycelium Antigravity: stopped looking for Python 3.11+ after %s seconds.\n' "$search_budget" >&2
      break
    fi
    limit="$probe_limit"
    if (( remaining < limit )); then
      limit="$remaining"
    fi
    if resolved="$(mycelium__probe_python_311 "$candidate" "$limit")"; then
      printf '%s\n' "$resolved"
      return 0
    fi
  done

  printf 'Mycelium Antigravity: Python 3.11 or newer is required; install Python 3.11+ or set MYCELIUM_PYTHON.\n' >&2
  return 1
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  mycelium_resolve_python
fi
