#!/usr/bin/env bash
pwsh_toolchain_probe() {
  local _preset="${PWSH_HOME:-/opt/pwsh}/pwsh"
  local _bin
  _bin="$(command -v pwsh 2>/dev/null || true)"
  if [ -n "$_bin" ] && [ -x "$_bin" ]; then
    echo "[start-worker] INFO pwsh: found in PATH at $_bin"
  elif [ -e "$_preset" ]; then
    echo "[start-worker] WARN pwsh: $_preset exists but not reachable via PATH; PowerShell cases may skip silently (Issue #7010)"
  fi
  return 0
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -u
  pwsh_toolchain_probe
fi
