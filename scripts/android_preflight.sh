#!/usr/bin/env bash
# worker 启动前的 Gradle 8.13 / Android SDK 35 预检调用（Issue #7697）。
#
# 两个 worker 交付镜像的入口共用本文件：deploy/Dockerfile 的
# deploy/hosted/entrypoint.sh 与 Dockerfile（compose.yaml worker）的 docker/entrypoint.sh。
# 入口自身分别在 /usr/local/bin 与 /usr/bin/tini，不能按入口所在目录相对定位，
# 因此脚本位置固定为 $GRAPE_APP_ROOT/scripts（镜像内即 /app/scripts）。
#
# 调用契约：source 后调 android_toolchain_preflight <role>。函数恒返回 0，
# 预检失败只写一行 warning：缺工具链不是启动阻断条件，要的是让任务在预检阶段
# 拿到 env_missing，而不是跑满构建超时才发现。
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