#!/bin/bash
# mycelium-antigravity-hook.sh — Portable Antigravity hook launcher.
#
# Resolves Python 3.11+ at runtime (no baked machine-local paths), exports
# MYCELIUM_RESOLVED_PYTHON for the portable python3 shim, and dispatches to
# antigravity_hooks.py with --host auto (or an explicit --host override).
#
# Usage:
#   /bin/bash ./scripts/mycelium-antigravity-hook.sh <Event> [--host <HOST>]

_self="${BASH_SOURCE[0]}"
case "$_self" in
  */*) _self_dir="${_self%/*}" ;;
  *) _self_dir="." ;;
esac
here="$(cd "${_self_dir:-/}" 2>/dev/null && pwd)" || {
  printf 'Mycelium Antigravity: could not locate hook launcher directory.\n' >&2
  printf '{}\n'
  exit 1
}

if [[ -f "$here/../skills/core/scripts/antigravity_hooks.py" ]]; then
  plugin_root="$(cd "$here/.." && pwd)"
elif [[ -f "$here/../../../skills/core/scripts/antigravity_hooks.py" ]]; then
  plugin_root="$(cd "$here/../../.." && pwd)"
else
  printf 'Mycelium Antigravity: could not locate skills/core/scripts/antigravity_hooks.py.\n' >&2
  printf '{}\n'
  exit 1
fi

# shellcheck source=/dev/null
source "$here/mycelium-python.sh" || {
  printf 'Mycelium Antigravity: missing Python resolver helper.\n' >&2
  printf '{}\n'
  exit 1
}

event="${1:-}"
shift 2>/dev/null || true
host="auto"
if [[ "${1:-}" == "--host" && -n "${2:-}" ]]; then
  host="$2"
  shift 2
fi

if [[ -z "$event" || $# -gt 0 ]]; then
  printf 'Mycelium Antigravity: usage: mycelium-antigravity-hook.sh <Event> [--host <HOST>]\n' >&2
  printf '{}\n'
  exit 1
fi

python_bin="$(mycelium_resolve_python)" || {
  printf '{}\n'
  exit 1
}

py_dir="${python_bin%/*}"
[[ -n "$py_dir" ]] || py_dir="/"
case ":${PATH:-}:" in
  ":${py_dir}:"*) ;;
  *) export PATH="${py_dir}:${PATH:-/usr/bin:/bin}" ;;
esac
case ":${PATH}:" in
  *:/usr/bin:*) ;;
  *) export PATH="${PATH}:/usr/bin:/bin" ;;
esac
export MYCELIUM_RESOLVED_PYTHON="$python_bin"

exec "$python_bin" "$plugin_root/skills/core/scripts/antigravity_hooks.py" --host "$host" "$event"
