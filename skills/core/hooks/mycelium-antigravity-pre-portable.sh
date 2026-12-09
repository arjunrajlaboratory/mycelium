#!/bin/bash
# mycelium-antigravity-pre-portable.sh — Portable Antigravity PreToolUse wrapper.
#
# Observation only: prints exactly {"decision": "allow"} and exits 0 on EVERY
# path, including missing Python 3.11+, invalid MYCELIUM_PYTHON, helper crash,
# or a helper/shim hanging past the hard watchdog bound (~1.8 s).
#
# Usage:
#   /bin/bash ./scripts/mycelium-antigravity-pre.sh [--host <HOST>]

MYCELIUM__PRE_HARD_SECONDS=1.8

mycelium__pre_observe_portable() {
  local host="auto"
  if [[ "${1:-}" == "--host" && -n "${2:-}" ]]; then
    host="$2"
  fi
  local here plugin_root script pid dog _self _self_dir
  _self="${BASH_SOURCE[0]}"
  case "$_self" in
    */*) _self_dir="${_self%/*}" ;;
    *) _self_dir="." ;;
  esac
  here="$(cd "${_self_dir:-/}" 2>/dev/null && pwd)" || return 0
  if [[ -f "$here/../skills/core/scripts/antigravity_hooks.py" ]]; then
    plugin_root="$(cd "$here/.." && pwd)"
  elif [[ -f "$here/../../../skills/core/scripts/antigravity_hooks.py" ]]; then
    plugin_root="$(cd "$here/../../.." && pwd)"
  else
    return 0
  fi
  script="$plugin_root/skills/core/scripts/antigravity_hooks.py"
  [[ -f "$here/mycelium-python.sh" && -f "$script" ]] || return 0

  # Start the watched worker in its own process group (set -m) so the watchdog
  # can SIGKILL the entire tree (resolver subshell, shim, and child processes)
  # without leaking orphans or holding stdout/stderr pipes open.
  exec 3<&0
  set -m
  (
    # shellcheck source=/dev/null
    source "$here/mycelium-python.sh" >/dev/null 2>&1 || exit 0
    python_bin="$(mycelium_resolve_python 2>/dev/null)" || exit 0
    py_dir="${python_bin%/*}"
    [[ -n "$py_dir" ]] || py_dir="/"
    export PATH="${py_dir}:${PATH:-/usr/bin:/bin}:/usr/bin:/bin"
    export MYCELIUM_RESOLVED_PYTHON="$python_bin"
    exec "$python_bin" "$script" --host "$host" PreToolUse
  ) <&3 >/dev/null 2>&1 3<&- &
  pid=$!
  set +m
  exec 3<&-

  (
    PATH="${PATH:-}:/usr/bin:/bin" sleep "$MYCELIUM__PRE_HARD_SECONDS" &
    nap=$!
    trap 'kill "$nap" 2>/dev/null; exit 0' TERM
    wait "$nap"
    kill -KILL -- "-$pid" 2>/dev/null
    kill -KILL "$pid" 2>/dev/null
  ) </dev/null >/dev/null 2>&1 &
  dog=$!
  wait "$pid" 2>/dev/null
  kill "$dog" 2>/dev/null
  wait "$dog" 2>/dev/null
  return 0
}

mycelium__pre_observe_portable "$@"
printf '{"decision": "allow"}\n'
exit 0
