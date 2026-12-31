#!/usr/bin/env bash
# Grape Worker 启动脚本（支持崩溃自动重启 daemon 保护）
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/start-worker.sh"
WORKER_DIR="${GRAPE_WORKER_DIR:-$SCRIPT_DIR}"
if [ -z "${GRAPE_WORKER_DIR:-}" ] && [ -f "$SCRIPT_DIR/../quickstart.py" ]; then
  WORKER_DIR="$(dirname "$SCRIPT_DIR")"
fi
PYTHON="${GRAPE_PYTHON:-$WORKER_DIR/.venv/bin/python}"
# runtime.env 位置三口径（写侧事实键 → 脚本位置派生 → 共享家目录）：
# ① GRAPE_WORKER_CONFIG_DIR：安装器注入的专有事实键（安装/自动升级路径；
#   不复用仓内已有别语义消费者的 GRAPE_CONFIG_DIR）。
# ② 脚本位置派生：本脚本在 <install>/start-worker.sh，干净会话手工启动无
#   事实键——<install>/etc/runtime.env 存在即用（自定义 --dir 实例）。
# ③ 共享家目录：默认目录/裸跑形态。与 start-worker.ps1 同口径。
if [ -n "${GRAPE_WORKER_CONFIG_DIR:-}" ]; then
  ENV_FILE="$GRAPE_WORKER_CONFIG_DIR/runtime.env"
elif [ -f "$SCRIPT_DIR/etc/runtime.env" ]; then
  ENV_FILE="$SCRIPT_DIR/etc/runtime.env"
else
  ENV_FILE="$HOME/.grape/runtime.env"
fi
if [ -f "$ENV_FILE" ]; then
  set -a; . "$ENV_FILE"; set +a
fi
# Issue #4758：任务/设备只注入 GRAPE_AUTH_FILE（tk_ 凭据文件）时，启动阶段归一导出
# GRAPE_SESSION_TOKEN，使 grape CLI 与技能 Prerequisites 的 ${GRAPE_SESSION_TOKEN:+ok}
# 口径一致。显式 token 优先；文件不可读/为空 → 明确报错并非零退出。不回显 token。
# 口径（D14）：仅 ASCII 空白（space/tab/CR/LF/VT/FF）视为空白，经 LC_ALL=C tr 处理
# （locale 无关）；Unicode 空白（如 NBSP）不视为空白、保留为显式 token，与 Python /
# PowerShell / shell shim / 生成版一致。空白显式 token 先 unset，避免「已设但空白」。
_grape_explicit_tok="$(printf %s "${GRAPE_SESSION_TOKEN:-}" | LC_ALL=C tr -d '[:space:]')"
if [ -z "$_grape_explicit_tok" ]; then
  unset GRAPE_SESSION_TOKEN
fi
if [ -z "$_grape_explicit_tok" ] && [ -n "${GRAPE_AUTH_FILE:-}" ]; then
  if [ ! -f "$GRAPE_AUTH_FILE" ]; then
    echo "[start-worker] ERROR: GRAPE_AUTH_FILE is not readable: $GRAPE_AUTH_FILE (export GRAPE_SESSION_TOKEN or fix the credential file)" >&2
    exit 1
  fi
  _grape_auth_tok="$(cat "$GRAPE_AUTH_FILE" 2>/dev/null | LC_ALL=C tr -d '[:space:]')"
  if [ -z "$_grape_auth_tok" ]; then
    echo "[start-worker] ERROR: GRAPE_AUTH_FILE is empty: $GRAPE_AUTH_FILE (export GRAPE_SESSION_TOKEN or fix the credential file)" >&2
    exit 1
  fi
  export GRAPE_SESSION_TOKEN="$_grape_auth_tok"
  unset _grape_auth_tok
fi
unset _grape_explicit_tok

MAX_RESTARTS=10
RESTART_WINDOW=3600
RESTART_DELAY=5

if [ "$1" != "--no-daemon" ]; then
  RESTART_COUNT=0
  WINDOW_START=$(date +%s)
  while true; do
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting worker (attempt $((RESTART_COUNT + 1)))..."
    bash "$SCRIPT_PATH" --no-daemon &
    WORKER_PID=$!
    wait $WORKER_PID
    EXIT_CODE=$?
    if [ "$EXIT_CODE" -eq 42 ]; then
      # Credential revoked by server (revoke) - restarting is pointless.
      echo "[$(date '+%Y-%m-%d %H:%M:%S')] Worker exited code=42 (credential revoked by server). Stopping daemon - reinstall with new credential to rejoin."
      exit 42
    fi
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
# #2789：外部 PYTHONPATH（如容器注入 /app）会让 python -m 抢先导入错误 src，
# 报 ModuleNotFoundError: No module named 'src.cli'。启动前清空，以本目录为准。
unset PYTHONPATH
# Issue #4479：外部 PYTHONHOME 指向异版本运行时时，venv 解释器初始化就加载错标准库
# re/_sre（AssertionError: SRE module mismatch），worker 与 agent 里的 grape 全不可用。
# 启动前剥离，后续子进程不再继承。
unset PYTHONHOME
# .venv/bin 前置：agent shell 里的 `grape` 命中安装期生成的净化包装入口（#4479）。
_GRAPE_CLI_PROBE_TIMEOUT_S="${GRAPE_CLI_PROBE_TIMEOUT_S:-10}"
_grape_cli_entry_venv() {
  local _dir=""
  [ -n "$1" ] || return 1
  _dir="$(cd "$(dirname "$1")" 2>/dev/null && pwd)" || return 1
  _dir="$(cd "$_dir/.." 2>/dev/null && pwd)" || return 1
  printf '%s\n' "$_dir"
}
_grape_cli_module_ok() {
  local _py="$1/bin/python"
  [ -n "$1" ] || return 1
  [ -x "$_py" ] || return 0
  (
    unset PYTHONHOME PYTHONPATH
    "$_py" -c 'import grape_cli' >/dev/null 2>&1
  )
}
_grape_cli_entry_ok() {
  local _bin="$1" _out="" _rc=0 _venv=""
  [ -n "$_bin" ] && [ -x "$_bin" ] || return 1
  if command -v timeout >/dev/null 2>&1; then
    _out="$(timeout "$_GRAPE_CLI_PROBE_TIMEOUT_S" "$_bin" --version 2>&1)" || _rc=$?
  else
    _out="$("$_bin" --version 2>&1)" || _rc=$?
  fi
  [ "$_rc" -eq 0 ] || return 1
  case "$_out" in
    *"No module named 'grape_cli'"*|*'No module named "grape_cli"'*|*"No module named grape_cli"*) return 1 ;;
  esac
  _venv="$(_grape_cli_entry_venv "$_bin")" || return 1
  _grape_cli_module_ok "$_venv"
}
_grape_cli_setup_path() {
  local _local="$WORKER_DIR/.venv/bin/grape"
  if [ -e "$_local" ] && ! _grape_cli_entry_ok "$_local"; then
    echo "[start-worker] warning: grape CLI self-check failed at $_local (entry/module mismatch); continuing without auto-repair" >&2
  fi
  export PATH="$WORKER_DIR/.venv/bin:$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:${GRAPE_GO_BIN_DIR:-/usr/local/go/bin}:$PATH"
}
_grape_cli_setup_path
# Issue #4758：凭据归一已在 daemon 分支前完成，runtime.env 亦已加载（见脚本头部）。
unset JWT_SECRET
if [ -d "${PWSH_HOME:-/opt/pwsh}" ]; then
  export PATH="$PATH:${PWSH_HOME:-/opt/pwsh}"
fi
# 单机混合部署可在 runtime.env 设置 OTLP_RELAY_TARGET，由 set -a 导出。
# Issue #5370：每次启动自愈 codearts 安装器 wrapper（codearts 重装/镜像重建会覆盖）。
# 与 install-worker.sh / systemd ExecStartPre 复用同一函数，单一实现：
# scripts/codearts_cli_data_provision.sh。
_CODEARTS_PROVISION="$SCRIPT_DIR/codearts_cli_data_provision.sh"
[ -f "$_CODEARTS_PROVISION" ] || _CODEARTS_PROVISION="$WORKER_DIR/scripts/codearts_cli_data_provision.sh"
if [ -f "$_CODEARTS_PROVISION" ]; then
  # shellcheck source=codearts_cli_data_provision.sh
  . "$_CODEARTS_PROVISION"
  provision_codearts_cli_data_default || \
    echo "[start-worker] warning: codearts KERNEL_DATA_DIR provisioning failed (worker still starts)"
else
  echo "[start-worker] warning: codearts_cli_data_provision.sh missing, skip KERNEL_DATA_DIR provisioning"
fi
_GO_PROBE="$SCRIPT_DIR/go_toolchain_probe.py"
[ -f "$_GO_PROBE" ] || _GO_PROBE="$WORKER_DIR/scripts/go_toolchain_probe.py"
if [ -f "$_GO_PROBE" ]; then
  _GO_PROBE_DIR="${DEVOPS_WORKSPACE_DIR:-$HOME/grape-workspaces}"
  "$PYTHON" "$_GO_PROBE" --dir "$_GO_PROBE_DIR" 2>&1 | sed 's/^/[start-worker] /' || true
fi
_PWSH_PROBE="$SCRIPT_DIR/pwsh_toolchain_probe.sh"
[ -f "$_PWSH_PROBE" ] || _PWSH_PROBE="$WORKER_DIR/scripts/pwsh_toolchain_probe.sh"
if [ -f "$_PWSH_PROBE" ]; then
  . "$_PWSH_PROBE"
  pwsh_toolchain_probe
fi
exec "$PYTHON" -m src.domains.runtime.engine.agent
