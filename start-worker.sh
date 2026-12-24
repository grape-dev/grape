#!/usr/bin/env bash
# Grape Worker 启动脚本（支持崩溃自动重启 daemon 保护）
# 注意：此文件是通用模板，不含任何机器路径——正式安装时 install-worker.sh 会按
# 实际安装目录重新生成（见 scripts/install-worker.sh 内嵌版本）。
# 手动运行时按脚本所在目录定位 worker（GRAPE_WORKER_DIR/GRAPE_PYTHON 可覆盖）。
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/start-worker.sh"
WORKER_DIR="${GRAPE_WORKER_DIR:-$SCRIPT_DIR}"
PYTHON="${GRAPE_PYTHON:-$WORKER_DIR/.venv/bin/python}"
MAX_RESTARTS=10
RESTART_WINDOW=3600
RESTART_DELAY=5

if [ "$1" != "--no-daemon" ]; then
  RESTART_COUNT=0
  WINDOW_START=$(date +%s)
  while true; do
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting worker (attempt $((RESTART_COUNT + 1)))..."
    "$SCRIPT_PATH" --no-daemon &
    WORKER_PID=$!
    wait $WORKER_PID
    EXIT_CODE=$?
    NOW=$(date +%s)
    ELAPSED=$((NOW - WINDOW_START))
    if [ $ELAPSED -gt $RESTART_WINDOW ]; then
      RESTART_COUNT=0
      WINDOW_START=$NOW
    fi
    RESTART_COUNT=$((RESTART_COUNT + 1))
    if [ $RESTART_COUNT -ge $MAX_RESTARTS ]; then
      echo "[$(date '+%Y-%m-%d %H:%M:%S')] CRITICAL: Worker crashed $RESTART_COUNT times, stopping daemon."
      exit 1
    fi
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Worker exited (code=$EXIT_CODE), restarting in ${RESTART_DELAY}s... ($RESTART_COUNT/$MAX_RESTARTS)"
    sleep $RESTART_DELAY
  done
  exit 0
fi

cd "$WORKER_DIR"
export PATH="$WORKER_DIR/.venv/bin:$HOME/.opencode/bin:$HOME/.local/bin:$HOME/.local/npm-global/bin:${GRAPE_GO_BIN_DIR:-/usr/local/go/bin}:$PATH"
ENV_FILE="$HOME/.grape/runtime.env"
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
fi
# Issue #3749：worker trace 中继上游（LGTM OTLP/HTTP 基址，不含 /v1/traces）。
# 远端纯 engine worker 不需要它（中继地址由 RUNTIME_SERVER_URL 推导）；仅本机同时
# 承担主控（单机混合部署）时在 runtime.env 里配置并透传。未配置 = 中继禁用（保持原行为）。
if [ -n "${OTLP_RELAY_TARGET:-}" ]; then export OTLP_RELAY_TARGET; fi
# Issue #5370：每次启动自愈 codearts 安装器 wrapper 的 KERNEL_DATA_DIR 行。
# 单一实现 scripts/codearts_cli_data_provision.sh（install-worker.sh / systemd
# ExecStartPre 复用同一函数）；缺失时只告警，不阻断启动。
if [ -f "$WORKER_DIR/scripts/codearts_cli_data_provision.sh" ]; then
  . "$WORKER_DIR/scripts/codearts_cli_data_provision.sh"
  provision_codearts_cli_data_default || echo "[start-worker] warning: codearts KERNEL_DATA_DIR provisioning failed (worker still starts)"
fi
# 引擎实现在 src/domains/runtime/engine/agent.py；src.runtime.agent 只是给历史安装
# 保留的兼容 shim。这里直接走真实入口，新安装不再经过转发层。
_GO_PROBE="$WORKER_DIR/scripts/go_toolchain_probe.py"
[ -f "$_GO_PROBE" ] || _GO_PROBE="$SCRIPT_DIR/scripts/go_toolchain_probe.py"
if [ -f "$_GO_PROBE" ]; then
  _GO_PROBE_DIR="${DEVOPS_WORKSPACE_DIR:-$HOME/grape-workspaces}"
  "$PYTHON" "$_GO_PROBE" --dir "$_GO_PROBE_DIR" 2>&1 | sed 's/^/[start-worker] /' || true
fi
exec "$PYTHON" -m src.domains.runtime.engine.agent
