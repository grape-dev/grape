#!/usr/bin/env bash
_ANDROID_PREFLIGHT_TIMEOUT="${ANDROID_PREFLIGHT_TIMEOUT:-10}"

android_toolchain_preflight() {
  local role="${1:-}"
  [ "$role" = "worker" ] || return 0
  local app_root="${GRAPE_APP_ROOT:-/app}"
  local check="$app_root/scripts/check_gradle_android_env.py"
  if [ ! -f "$check" ]; then
    echo "[entrypoint] warning: android toolchain preflight missing at $check" >&2
    return 0
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    echo "[entrypoint] warning: android toolchain preflight skipped (python3 not found)" >&2
    return 0
  fi
  local -a cmd=(python3 "$check" --json)
  if command -v timeout >/dev/null 2>&1; then
    cmd=(timeout "$_ANDROID_PREFLIGHT_TIMEOUT" "${cmd[@]}")
  fi
  local out
  if ! out="$("${cmd[@]}" 2>&1)"; then
    echo "[entrypoint] warning: android toolchain preflight failed: $out" >&2
  fi
  return 0
}