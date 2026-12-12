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
#
# The same bounded runner keeps the Claude Code and Codex hooks from stalling
# on a `python3` that never starts (mycelium_python_stalled, below). The hook
# library sources this file for it.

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

# mycelium__run_bounded LIMIT COMMAND [ARG...]: runs COMMAND with the
# caller's stdin and stdout, and stderr discarded, for at most LIMIT seconds.
# Its status is COMMAND's, or 137 when time ran out (a COMMAND that SIGKILL
# ended looks the same). It changes no directory: callers that need / cd there.
#
# COMMAND runs as its own process group (set -m). The group's leader runs a
# pipeline of two: a watcher and a wrapper. The watcher starts a system timer
# and waits for it; the wrapper runs COMMAND and SIGKILLs the timer as soon as
# COMMAND exits. Unless the wrapper killed it (the timer ran out, or could not
# run at all), the watcher kills the whole group (kill 0): that reaches a
# shim's children too, which would otherwise hold the output pipe open. If the
# timer was killed, COMMAND finished in time, and the leader's status is the
# wrapper's. Each process is waited for by its own parent (the timer by the
# watcher, COMMAND by the wrapper, both of those by the leader), so a command
# that finishes leaves no zombie even where PID 1 never reaps, and no signal
# handshake can be lost. If the caller is killed first (the PreToolUse
# wrapper's watchdog SIGKILLs its own group, which does not contain this
# group), a hanging COMMAND still dies when the timer runs out. The function
# body is a subshell, so set -m and its stderr never leak.
#
# The group is a background group, so when the hook has a controlling terminal
# a member that touches it would stop the whole group. The leader therefore
# ignores TTIN, TTOU and TSTP before it forks anything, and its children
# inherit that, so a terminal read fails (EIO) instead of stopping. But bash
# gives each child it forks the default action for those signals, and puts
# the ignore back only just before the exec. A stop signal from COMMAND that
# reached the timer's child in that gap stopped the timer for good, and
# COMMAND was never killed. So the wrapper starts COMMAND only once the timer
# is past the gap, which it learns from the pipe: the watcher writes the
# timer's PID and closes its end, and the timer's child closes the last copy
# when it redirects its stdout, after the ignore is back. Nothing else is
# forked while COMMAND runs. Without job control a background job reads
# /dev/null, so COMMAND reads the caller's stdin through fd 9. The timer is a
# system sleep, never one found through PATH. Errexit is off inside, whatever
# the caller set, and the watcher always exits 0, so the pipeline's status is
# the wrapper's under pipefail too.
#
# Known limits, all needing a command that leaves processes behind: a helper
# that moves to another process group (setsid, or setpgid as `set -m` does)
# while holding stdout keeps the caller waiting until it exits; a child left
# running is killed by the final group kill below, which does not run if the
# caller is killed after COMMAND succeeded but before that kill, and such a
# killed child is reparented, so a PID 1 that never reaps keeps its zombie.
mycelium__run_bounded() (
  limit="$1"
  shift
  set +e
  # Job control can report a harmless setpgid race on stderr, and bash
  # reports the killed group.
  exec 2>/dev/null
  exec 9<&0 || exec 9</dev/null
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
      exec "$@" <&9 9<&-
    fi
    {
      "$timer" "$limit" </dev/null >/dev/null 9<&- &
      nap=$!
      printf '%s\n' "$nap"
      exec >&- 9<&-
      # Only the wrapper's SIGKILL (137) means COMMAND finished. 0 means
      # time ran out; any other status means the timer itself failed to run,
      # and an unbounded command is not allowed either way.
      wait "$nap"
      if [[ $? -ne 137 ]]; then
        kill -KILL 0
      fi
      exit 0
    } | (
      # The second read returns at end of file: when the watcher has closed
      # the pipe and the timer's process has replaced its stdout, which bash
      # does after it restored the ignored signals. COMMAND starts only then.
      # Anything else (no PID, a line where end of file belongs, a read cut
      # short) means the timer is not known to be safe, and an unbounded
      # command is not allowed. An inherited TMOUT would time the reads out,
      # and one that cannot be unset (readonly) is refused the same way.
      # A subshell, not a brace group: with lastpipe, a brace group would run
      # in the leader, and its exit would leave the watcher unwaited.
      unset TMOUT 2>/dev/null || kill -KILL 0
      read -r nap
      read -r ready
      if [[ $? -ne 1 || -n "$ready" || -z "$nap" || "$nap" == *[!0-9]* ]]; then
        kill -KILL 0
      fi
      "$@" <&9 9<&-
      status=$?
      kill -KILL "$nap"
      exit "$status"
    )
  ) &
  pid=$!
  set +m
  exec 9<&-
  wait "$pid"
  status=$?
  kill -KILL -- "-$pid"
  exit "$status"
)

# Runs "$1" -I -S -c ... from / with stdin closed, for at most "$2" seconds,
# and prints sys.executable when it is Python 3.11 or newer.
mycelium__run_bounded_probe() (
  cd / || exit 1
  mycelium__run_bounded "$2" "$1" -I -S -c 'import sys; sys.exit(1) if sys.version_info < (3, 11) else print(sys.executable)' </dev/null
)

# The Claude Code and Codex hooks run `python3` from PATH. One that never
# starts (a blocking version-manager shim, an interpreter on a stalled network
# mount) would hold every hook until the host killed it, after ten minutes. So
# each hook bounds the first python3 it starts, which does no writing, and
# exits 0 when that start runs out of time: the payload preload in
# mycelium-hook-lib.sh, or mycelium_python_stalled when nothing was decoded
# first. Later calls do real work and are not bounded, so none is killed half
# way. MYCELIUM__PYTHON_STATE holds the verdict for this process (ok or
# stalled); the Codex dispatcher exports its own verdict to the hook it runs.
# The limit is MYCELIUM__PYTHON_START_SECONDS (internal, default 10, whole
# seconds from 1 to 99). It is far above a working start: a python3 that
# needs that long already makes every hook take several times as long, since
# each later call starts it again. The Antigravity adapter pins the interpreter and
# bounds each hook itself, so none of this applies to its hosts.

# Only the first start in a hook's process tree is bounded. A start that
# answered exports `ok`, so the hooks and phases this hook runs (Stop's
# lineage phase, its re-run, recall) start python3 unbounded, as before: a
# slow but working interpreter there just takes longer, and never turns into a
# Stop block or a lost record. An inherited `ok` can only restore that old
# behaviour. `stalled` is taken only from the Codex dispatcher.
if [[ "${MYCELIUM__PYTHON_STATE:-}" != ok && "${MYCELIUM_HOOK_HOST:-}" != codex ]]; then
  unset MYCELIUM__PYTHON_STATE
fi

mycelium__python_start_bounded() {
  case "${MYCELIUM_HOOK_HOST:-}" in
    antigravity-*) return 1 ;;
  esac
  return 0
}

# Succeeds when this process already found python3 stalled. The hook
# library's payload decoders then fail at once, as when python3 fails,
# instead of starting it again (a hook that keeps going, such as a cleanup
# the Codex dispatcher runs after its own decode stalled).
mycelium__python_known_stalled() {
  mycelium__python_start_bounded && [[ "${MYCELIUM__PYTHON_STATE:-}" == stalled ]]
}

mycelium__python_start_limit() {
  mycelium__limit_seconds "${MYCELIUM__PYTHON_START_SECONDS:-}" 10
}

# Records the status of a bounded python3 start; succeeds when it stalled.
mycelium__python_start_status() {
  case "$1" in
    137)
      MYCELIUM__PYTHON_STATE=stalled
      return 0
      ;;
    0)
      MYCELIUM__PYTHON_STATE=ok
      export MYCELIUM__PYTHON_STATE
      ;;
  esac
  return 1
}

# mycelium_python_stalled: succeeds when `python3` from PATH did not start in
# time, printing why on stderr once. Starts python3 only when no earlier start
# in this process gave a verdict. A python3 that is missing or fails at once is
# not stalled: the hooks keep their old outcome for it.
mycelium_python_stalled() {
  mycelium__python_start_bounded || return 1
  case "${MYCELIUM__PYTHON_STATE:-}" in
    ok) return 1 ;;
    stalled) ;;
    *)
      local status=0 limit
      limit="$(mycelium__python_start_limit)"
      mycelium__run_bounded "$limit" python3 -I -S -c pass </dev/null >/dev/null || status=$?
      mycelium__python_start_status "$status" || return 1
      ;;
  esac
  if [[ "${MYCELIUM__PYTHON_STALL_TOLD:-}" != 1 ]]; then
    MYCELIUM__PYTHON_STALL_TOLD=1
    printf 'Mycelium: python3 did not start within %s seconds, so this hook did nothing.\n' \
      "$(mycelium__python_start_limit)" >&2
  fi
  return 0
}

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
